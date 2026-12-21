"""Concrete workflow step executors — bridge engine steps to platform abilities.

The engine stays dependency-free; this module wires each step kind to the real
platform. A workflow is **agent-independent** — everything here resolves from
the run's owner identity (a user), never from an agent binding:

- ``code_run`` / ``file_read`` / ``file_write`` → the sandbox: subprocess run in
  the workflow's own workspace dir, file IO guarded by :class:`WorkspaceSecurity`.
  No approval coordinator — a workflow IS the pre-approved human artifact (the
  user built and saved this graph deliberately); unattended scheduled runs are
  the same picture.
- ``web`` / ``run_mcp`` → the platform MCP stack, called with a **user identity
  token** (``issue_token("user", owner)``): the gateway's identity branch natively
  authorizes user-owned callers (sse/custom via can_use_service, builtin tools
  via plugin owner-path narrowing). The browser a ``web`` step drives is chosen
  by that step's own ``client_id`` — forwarded verbatim, and the plugin rejects
  any id outside the token owner's clients. No agent in the loop.
- ``run_session`` → a fresh ``GenericAgent`` run with the step's ``sop`` text as
  the prompt (an SOP-like task description); ``agent_id`` picks the agent
  (``"any"``/empty = the first enabled agent of the owner). Unattended: there is
  no conversation to answer an approval card, so in-session code_run/越界写入
  fail closed.
- ``cache`` → :data:`JdbcClient.redis` (the platform Redis), keys forced under
  the fixed ``wf:`` prefix (before the global ``prefix_key`` the wrapper adds).
- ``http`` → one outbound HTTP request through the shared proxy manager
  (``get_proxy_manager().request``): ``proxy`` picks the outbound route (empty =
  direct, a proxy-pool id = that entry, ``$input.<key>`` = a proxy-typed input's
  value). Same routing the channel providers use — no new credentials.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from loguru import logger

from agent_service_v2.workflow_schema import (
    CACHE_KEY_PREFIX,
    MAX_NODE_OUTPUT_CHARS,
    NodeExecutors,
    WorkflowContext,
)


class WorkflowStepExecutors(NodeExecutors):
    """Concrete executors backed by the platform's sandbox/MCP/agent stack.

    One instance per workflow run. ``owner`` is the user the run is attributed
    to (a C-side user id, or None = admin) — it decides file-sandbox roots,
    the MCP identity token, and run_session's agent pick.
    """

    def __init__(
        self,
        *,
        owner: str | None,
        workspace_root: str = "",
    ) -> None:
        # owner 为 None（历史数据/系统 def 缺 user_id）：MCP 服务面在 _ensure_mcp
        # 收紧为拒绝（网关 identity 分支对 user_id=None 曾全量放行）。正常路径
        # owner = def.user_id 非空，不受影响。
        self._owner = owner
        # Every workflow run owns its own workspace dir (data/workflows/<id>/):
        # file_write/code_run land there; never inside an agent's tree.
        self._workspace_root = workspace_root
        # Lazily-built MCP stack (identity token + manager + capability index).
        self._mcp_ready = False
        self._mcp_manager = None
        self._capability_index: list[dict] = []
        self._browser_entry: dict | None = None

    # ── code_run ─────────────────────────────────────────────────────────────

    # python 步骤的包装：`data` = 解析后的 input_mapping（stdin JSON 注入），代码在
    # 模块层执行并给 `result` 赋值，包装器把 result 以 JSON 打到 stdout 的标记后，
    # 由执行器解析回图变量。不在服务进程内 eval——独立解释器让崩溃/死循环都伤不到
    # runner（与旧 code 节点同一契约）。
    _CODE_WRAPPER = '''import json, sys
data = json.loads(sys.stdin.read())
{code}
print("__WF_RESULT__" + json.dumps(result, ensure_ascii=False, default=str))
'''

    async def run_code_run(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        code_type = str(params.get("type") or "python").lower()
        timeout = int(params.get("timeout") or 60)
        started = time.monotonic()
        run_dir = self._ensure_run_dir()
        # input_mapping 深解析过的上游值，作为 `data` 注入 python 步骤。
        inputs = params.get("input_mapping") or {}
        if not isinstance(inputs, dict):
            inputs = {}
        code = str(params.get("code") or "")

        if code_type == "shell":
            import sys
            cmd = ["cmd", "/c", code] if sys.platform == "win32" else ["/bin/sh", "-c", code]
        elif code_type == "powershell":
            import shutil
            pwsh = shutil.which("pwsh") or "powershell"
            cmd = [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", code]
        else:
            import sys
            wrapped = self._CODE_WRAPPER.format(code=code)
            cmd = [sys.executable, "-X", "utf8", "-c", wrapped]

        result = await self._run_subprocess(cmd, run_dir, timeout, started, stdin=json.dumps(inputs, ensure_ascii=False))

        # python：解析 __WF_RESULT__ 标记 → result 作为本步输出（下游 $node 引用它）。
        if code_type not in ("shell", "powershell"):
            marker = "__WF_RESULT__"
            stdout = str(result.get("stdout") or "")
            if marker in stdout:
                try:
                    return json.loads(stdout.rsplit(marker, 1)[1])
                except ValueError:
                    raise RuntimeError("code_run step: __WF_RESULT__ 后不是合法 JSON") from None
            if result.get("exit_code") == 0:
                raise RuntimeError(
                    "code_run step produced no __WF_RESULT__ output (python 步骤必须给 `result` 赋值)"
                )
        return result

    def _ensure_run_dir(self):
        from pathlib import Path
        d = Path(self._workspace_root or "data/workflows").resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _run_subprocess(self, cmd: list, run_dir, timeout: int, started: float, stdin: str = "") -> dict:
        """Run a step subprocess (async, loop-friendly) and return a uniform dict."""
        import sys
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if stdin else None,
            cwd=str(run_dir),
            start_new_session=sys.platform != "win32",
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin.encode("utf-8") if stdin else None), timeout=timeout,
            )
        except asyncio.TimeoutError:
            await self._kill_tree(proc)
            raise RuntimeError(f"code_run step timed out ({timeout}s)") from None
        except asyncio.CancelledError:
            # Stop/shutdown mid-run: take the child down detached (Windows
            # taskkill takes ~1s; blocking the cancel on it is sluggish).
            await self._kill_tree(proc, await_finish=False)
            raise
        stdout = (stdout_b or b"").decode("utf-8", errors="replace")[:10000]
        stderr = (stderr_b or b"").decode("utf-8", errors="replace")[:10000]
        return {
            "status": "ok" if proc.returncode == 0 else "error",
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": proc.returncode,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    @staticmethod
    async def _kill_tree(proc, await_finish: bool = True) -> None:
        import sys
        if proc.returncode is not None:
            return
        try:
            if sys.platform == "win32":
                # Windows: taskkill walks the tree; it must fire BEFORE proc.kill
                # (once the direct child is gone taskkill cannot find the group).
                detached = asyncio.create_subprocess_exec(
                    "taskkill", "/T", "/F", "/PID", str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                if await_finish:
                    try:
                        await asyncio.wait_for(detached.wait(), timeout=3)
                    except asyncio.TimeoutError:
                        pass
            else:
                import os
                import signal
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        if await_finish:
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    def _security(self):
        """Sandbox guard for this workflow's own workspace dir.

        file_read/file_write resolve relative paths here and nowhere else — the
        workflow is not an agent, so it has no data/agents/<id>/ tree; code_run
        runs in the same dir (see _ensure_run_dir), so a step's产物是下一步可读的
        真实文件。
        """
        from agent_service_v2.config import AgentConfig
        from agent_service_v2.tools import WorkspaceSecurity

        root = self._workspace_root or "data/workflows"
        return WorkspaceSecurity(AgentConfig(workspace_root=root, allowed_roots=[root]))

    # ── file_read / file_write ────────────────────────────────────────────────

    async def run_file_read(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        path = self._security().resolve_path(str(params.get("path") or ""))
        if not path.exists():
            raise RuntimeError(f"file_read: file not found: {path}")
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        total = len(lines)
        keyword = str(params.get("keyword") or "").strip()
        start = int(params.get("start") or 1)
        count = int(params.get("count") or 200)
        if keyword:
            hit = next((i for i, line in enumerate(lines) if keyword.casefold() in line.casefold()), None)
            if hit is None:
                return {"status": "ok", "content": "", "lines": 0, "total_lines": total, "truncated": False}
            begin, end = hit, hit + count
        else:
            begin, end = max(0, start - 1), max(0, start - 1) + count
        return {
            "status": "ok",
            "content": "".join(lines[begin:end]),
            "lines": len(lines[begin:end]),
            "total_lines": total,
            "truncated": end < total,
        }

    async def run_file_write(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        path = self._security().resolve_path(str(params.get("path") or ""))
        content = str(params.get("content") or "")
        mode = str(params.get("mode") or "overwrite")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        if mode == "append":
            with path.open("ab") as handle:
                handle.write(data)
        else:
            path.write_bytes(data)
        return {"status": "ok", "bytes_written": len(data), "path": str(path)}

    # ── web / run_mcp（MCP stack, user identity token）───────────────────────

    async def _ensure_mcp(self) -> None:
        """Build the run's MCP stack once: user identity token + manager + index.

        Token: ``issue_token("user", owner)`` — the gateway's identity branch
        authorizes user-owned callers (can_use_service for sse/custom, builtin
        plugin owner-path for cdp-bridge/mail). Services the owner cannot use
        simply 403 at call time; discovery itself is not permission-gated.

        The browser boundary is the **step's own** ``client_id``: the plugin
        narrows instances to the token owner's clients, and ``client_id`` selects
        within them — exactly how the agent-side ``web`` tool works, with no
        agent in the loop.
        """
        if self._mcp_ready:
            return
        self._mcp_ready = True
        # 无 owner = 无主体：MCP 服务面收紧为拒绝（原来 owner=None 时网关
        # can_use_service 对 user_id=None 全量放行，匿名 run 能直连任何服务）。
        # 正常路径 owner = def.user_id（非空），不受影响。
        if not self._owner:
            raise RuntimeError(
                "workflow MCP step: run has no owner (user_id) — anonymous runs "
                "are not allowed to use MCP services"
            )

        import mcp_plugin_store

        try:
            services = [s for s in await mcp_plugin_store.list_services() if s.get("enabled")]
        except Exception as exc:  # noqa: BLE001 — MCP 不可用不炸 run，步骤自会报错
            logger.warning("[workflow] list_services failed: %s", exc)
            services = []

        BROWSER_PRIMITIVES = {
            "evaluate_script", "navigate", "capture_screenshot",
            "capturescreenshot", "click", "get_url", "set_url",
            "list_tabs", "get_tabs", "screenshot",
            "browser_execute_js", "browser_navigate", "browser_scan",
            "browser_get_tabs", "browser_screenshot", "browser_switch_tab",
        }
        index: list[dict] = []
        for svc in services:
            name = str(svc.get("name") or "")
            if not name:
                continue
            methods = await self._service_methods(svc)
            entry = {
                "service": name,
                "methods": methods,
                "method_names": [m["name"] for m in methods],
                "browser": bool({str(m["name"]).lower() for m in methods} & BROWSER_PRIMITIVES),
            }
            index.append(entry)
            if entry["browser"] and self._browser_entry is None:
                self._browser_entry = entry
        self._capability_index = index

        # 一个用户身份 token 通吃所有服务（网关 identity 分支按用户判权）。
        token = ""
        token_issued_at: float | None = None
        if self._owner:
            try:
                import builtin_tool_store
                import time as _time

                _row, token = await builtin_tool_store.issue_token(
                    "user", str(self._owner), display_token=False,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=6),
                )
                token_issued_at = _time.time()
            except Exception as exc:  # noqa: BLE001 — token 失败降级为 401，不炸 run
                logger.warning("[workflow] issue user identity token failed: %s", exc)
        # 记下签发时刻与 target：长 run（等待/循环）超过 6h 的票要在过期前重签
        # （_ensure_owner_token_fresh），以及 403 token 过期时同源重签重试。
        self._mcp_token_issued_at = token_issued_at
        self._mcp_token_ttl_s = 6 * 3600
        self._mcp_token = token

        from agent_service_v2.mcp_client import MCPManager

        # 不给 run 级客户端白名单：浏览器由每步自己的 client_id 选，实例范围由插件
        # 按 token owner 收窄（与 agent 链路同口径）。
        self._mcp_manager = MCPManager(
            service_tokens={entry["service"]: token for entry in index if token},
            cdp_session_id="",
            identity_target=("user", str(self._owner)) if self._owner else None,
            token_issued_at=token_issued_at,
            token_ttl_s=self._mcp_token_ttl_s,
        )

    async def _ensure_owner_token_fresh(self) -> None:
        """长 run 的 6h 身份票：剩余 TTL <30min 时预先重签并热换进 manager。

        MCPManager 自己也有同样的调用前检查（mcp_client._ensure_token_fresh），
        这里是 run 级兜底：TTL 记账在 manager 里，工作流层不必重复实现；但若
        manager 的 identity_target 因构造参数丢失（老路径），run 仍能自愈。
        """
        if not self._owner or self._mcp_manager is None:
            return
        import time as _time

        issued = getattr(self, "_mcp_token_issued_at", None)
        if issued is None:
            return
        ttl = float(getattr(self, "_mcp_token_ttl_s", 6 * 3600) or 6 * 3600)
        if (ttl - (_time.time() - issued)) >= 30 * 60:
            return
        try:
            import builtin_tool_store

            _row, token = await builtin_tool_store.issue_token(
                "user", str(self._owner), display_token=False,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=6),
            )
        except Exception as exc:  # noqa: BLE001 — 重签失败仍靠 403 兜底
            logger.warning("[workflow] reissue user identity token failed: %s", exc)
            return
        self._mcp_token = token
        self._mcp_token_issued_at = _time.time()
        tokens_map = getattr(self._mcp_manager, "_service_tokens", None)
        if isinstance(tokens_map, dict):
            for entry in self._capability_index:
                tokens_map[entry["service"]] = token
        if hasattr(self._mcp_manager, "_token_issued_at"):
            self._mcp_manager._token_issued_at = self._mcp_token_issued_at

    @staticmethod
    async def _service_methods(svc: dict) -> list[dict]:
        """One service's methods: ``tools_cache`` first, gateway ``tools/list`` fallback."""
        cache = svc.get("tools_cache")
        methods: list[dict] = []
        if isinstance(cache, list) and cache:
            for entry in cache:
                if isinstance(entry, dict) and entry.get("name"):
                    methods.append({
                        "name": entry["name"],
                        "description": entry.get("description") or "",
                        "input_schema": entry.get("input_schema") or {},
                    })
            if methods:
                return methods
        # tools_cache 缺失/为空：进程内直调网关 tools/list（与 agent 链路同一入口）。
        try:
            from mcp_runtime.sse_gateway import _handle_rpc

            payload = await _handle_rpc(str(svc.get("name") or ""), {
                "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
            }, "")
        except Exception:  # noqa: BLE001 — 单服务发现失败只让它不可用，不炸 run
            return []
        tools = (payload or {}).get("result", {}).get("tools") if isinstance(payload, dict) else None
        out: list[dict] = []
        for item in tools or []:
            if isinstance(item, dict) and item.get("name"):
                out.append({
                    "name": item["name"],
                    "description": item.get("description") or "",
                    "input_schema": item.get("inputSchema") or item.get("input_schema") or {},
                })
        return out

    async def run_web(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        await self._ensure_mcp()
        operation = str(params.get("operation") or "read_page").strip().lower()

        # read_page (legacy op name: scan) without a tab: plain HTTP — no browser and
        # no MCP needed. Every other operation (and read_page with a tab) goes through
        # the browser MCP.
        if operation in ("read_page", "scan") and not str(params.get("tab") or "").strip():
            return await self._http_scan(params, operation=operation)

        entry = self._browser_entry
        if entry is None:
            raise RuntimeError("web step: no browser MCP service available")
        from agent_service_v2.tools import _BROWSER_OPERATIONS, _WEB_FORWARD_ARGS, _WEB_TAB_ARGS

        spec = _BROWSER_OPERATIONS.get(operation)
        if spec is None:
            raise RuntimeError(f"web step: unsupported operation {operation!r}")
        advertised = {str(n).lower(): str(n) for n in entry.get("method_names", [])}
        canonical, alias_names, fallback_tab_arg = spec
        method = advertised.get(canonical) or next((advertised[n] for n in alias_names if n in advertised), None)
        if method is None:
            raise RuntimeError(f"web step: browser MCP does not offer {canonical}")

        # 与 agent 侧 web 工具同一套转发规则：只有显式给了的参数才转发（保留方法
        # 自己的默认值），client_id 在转发列表里——它就是「这一步自选的浏览器」，
        # 服务端按 token owner 的实例范围校验，越界即拒。
        forward: dict[str, Any] = {}
        for key in _WEB_FORWARD_ARGS:
            if params.get(key) is not None:
                forward[key] = params[key]
        tab = str(params.get("tab") or "").strip()
        if tab:
            forward[_WEB_TAB_ARGS.get(method.lower(), fallback_tab_arg) or "tab"] = tab
        # fill_credential 的凭据类型在 MCP 那一侧就叫 `kind`，但这个名字是引擎的
        # **节点类型字段**（node_params 已把它剔除，永远进不了参数包）。图上的写法
        # 是 `credential_kind`，在这里映射回 MCP 的 `kind`。值本身从不经过工作流：
        # password 由扩展按 entryId 自己取，otp 走「服务端→扩展→DOM」，回执无明文。
        if operation == "fill_credential":
            cred_kind = str(params.get("credential_kind") or "").strip().lower()
            if cred_kind not in ("otp", "password"):
                raise RuntimeError(
                    "web step fill_credential: credential_kind must be 'otp' or 'password' "
                    "(the field 'kind' names the step type and cannot carry the credential kind)"
                )
            forward["kind"] = cred_kind
        result = await self._call_mcp(entry["service"], method, forward)
        if isinstance(result, dict):
            result.setdefault("operation", operation)
        return result

    async def _http_scan(self, params: dict, *, operation: str = "read_page") -> Any:
        """read_page without a browser: aiohttp fetch + semantic text extraction."""
        import html as html_mod
        import re

        import aiohttp

        url = str(params.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise RuntimeError(f"web step read_page: bad URL {url!r}")
        max_chars = int(params.get("max_chars") or 8000)
        timeout = int(params.get("timeout") or 20)
        session_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=session_timeout) as sess:
            async with sess.get(url) as resp:
                charset = resp.charset or "utf-8"
                raw = await resp.content.read(2 * 1024 * 1024)
        text = raw.decode(charset, errors="replace")
        title_match = re.search(r"(?is)<title\b[^>]*>(.*?)</title>", text)
        title = title_match.group(1).strip() if title_match else ""
        text = re.sub(r"(?is)<script\b.*?</script>", " ", text)
        text = re.sub(r"(?is)<style\b.*?</style>", " ", text)
        text = re.sub(r"(?is)<noscript\b.*?</noscript>", " ", text)
        text = re.sub(r"(?s)<!--.*?-->", " ", text)
        text = re.sub(r"(?is)<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
                      lambda m: f" {m.group(2)} ({m.group(1)}) ", text)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = html_mod.unescape(text)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\s*\n\s*", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return {"status": "ok", "operation": operation, "url": url, "title": title[:200],
                "content": text[:max_chars], "chars": min(len(text), max_chars),
                "truncated": len(text) > max_chars}

    async def run_mcp(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """Call one MCP method: ``service`` + ``method`` + ``args``."""
        await self._ensure_mcp()
        service = str(params.get("service") or "").strip()
        method = str(params.get("method") or "").strip()
        if not service or not method:
            raise RuntimeError("run_mcp step: service and method are required")
        call_args = params.get("args")
        if not isinstance(call_args, dict):
            call_args = {}
        return await self._call_mcp(service, method, call_args)

    async def _call_mcp(self, service: str, method: str, call_args: dict) -> Any:
        """Call one MCP method through the run's manager.

        The manager already sets the CDP session/client ContextVars per call; a
        workflow run leaves them empty so the plugin resolves instances from the
        token owner, and a ``web`` step's ``client_id`` argument does the picking
        (validated by the plugin against that owner's clients).
        """
        if self._mcp_manager is None:
            raise RuntimeError("MCP stack not ready")
        # 6h 一次性票：长 run 在过期前重签（间隔轮询/wait 节点的 run 会跑很久）。
        await self._ensure_owner_token_fresh()
        result = await self._mcp_manager.call_tool(f"{service}__{method}", call_args)
        if isinstance(result, dict) and result.get("status") == "error":
            raise RuntimeError(str(result.get("msg") or f"{service}.{method} failed"))
        return result

    # ── run_session ───────────────────────────────────────────────────────────

    async def run_session(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """Launch a bounded agent run whose prompt is the step's ``sop`` text.

        ``agent_id`` picks the agent (a number, or ``"any"``/empty = first
        enabled agent of the run's owner); ``max_turns`` bounds the loop.
        ``model`` (optional) overrides the run's model — usually written as
        ``$input.<key>`` so the launch method picks it (a ``model``-typed input,
        a fixed literal, or a per-parameter value). The bridge reuses the
        agent's own key (``fork(model=...)``), exactly like the scheduled-task
        path — no new credentials are introduced.
        Unattended by design: there is no conversation to answer an approval
        card, so code_run/file_write inside the session fail closed (denied) —
        same picture as an unattended scheduled run. The SOP text should stick
        to read/probe/API work, or the workflow's own deterministic steps.
        """
        sop = str(params.get("sop") or "").strip()
        if not sop:
            raise RuntimeError("run_session step: sop is required")
        agent_want = str(params.get("agent_id") or "").strip()
        agent_id = await self._pick_agent(agent_want)
        max_turns = int(params.get("max_turns") or 0) or None
        model_want = str(params.get("model") or "").strip()

        from agent_service_v2.agent_main import GenericAgent

        agent = GenericAgent(agent_id=agent_id) if agent_id else GenericAgent()
        llm = None
        if model_want:
            # 只换模型、复用该 Agent 自己的 key（fork 的既有语义），失败不让整步崩：
            # 桥建不起来时回落 Agent 主模型继续跑，并在输出里记一句。
            try:
                bridge = await agent._ensure_llm()
                llm = bridge.fork(model=model_want)
            except Exception as exc:  # noqa: BLE001 — 模型解析失败不该静默吞
                logger.warning("[workflow] run_session model=%s 解析失败，回落主模型: %s", model_want, exc)
        outputs = await agent.run_task(sop, max_turns=max_turns, llm=llm)
        return _session_result(outputs, agent_id)

    async def _pick_agent(self, want: str) -> int | None:
        """Resolve the step's agent: explicit id, or the first enabled agent
        visible to the run's owner (``any``)."""
        from db import PostgresClient

        if want and want not in ("any", "*"):
            try:
                return int(want)
            except ValueError:
                raise RuntimeError(f"run_session: bad agent_id {want!r}") from None
        if not PostgresClient.pool:
            raise RuntimeError("run_session: database unavailable, cannot pick an agent")
        async with PostgresClient.pool.acquire() as conn:
            if self._owner:
                row = await conn.fetchrow(
                    "SELECT id FROM agents WHERE user_id=$1 AND enabled=TRUE ORDER BY id LIMIT 1",
                    str(self._owner),
                )
            else:
                row = await conn.fetchrow(
                    "SELECT id FROM agents WHERE enabled=TRUE ORDER BY id LIMIT 1",
                )
        if not row:
            raise RuntimeError("run_session: no enabled agent available")
        return int(row["id"])

    # ── task（WorkTask 操作节点，docs/refactor/03-workflow.md §3.4）────────────
    # 连接点：工作流层 → 任务层。建任务 → 派会话 → 可选等状态（人工门=in_review）。
    # 只调 user_platform/service_work_task.py 的公开接口，不改那个文件（A2 领地）。

    async def run_task(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """Create a WorkTask, optionally dispatch it, and optionally wait for a
        target status.

        Params:
        - ``type`` / ``title`` / ``description``: the task template (title may
          carry ``{$ref}`` templates resolved by the engine).
        - ``assignee_type``: member | agent | squad; ``assignee_id`` the
          member/agent/squad id.
        - ``dispatch``: whether to trigger the assignee (default: dispatch when
          an assignee is present — ``member`` assignees just own the follow-up,
          ``agent`` spawns a session, ``squad`` wakes the leader).
        - ``wait_for``: optional status to wait for before the node completes
          (``in_review`` = the human review gate; empty = fire-and-forget).
        - ``wait_timeout_s``: cap on the wait (default 1800; 30s 粗粒度轮询——
          长等待会占用 worker 并发槽，interrupt 化见 _wait_task_status 注释).
        """
        from user_platform.service_work_task import WorkTaskService, TaskError

        title = str(params.get("title") or "").strip()
        if not title:
            raise RuntimeError("task node: title is required")
        assignee_type = str(params.get("assignee_type") or "").strip().lower()
        assignee_id = str(params.get("assignee_id") or "").strip()
        wait_for = str(params.get("wait_for") or "").strip().lower()
        dispatch = params.get("dispatch")
        dispatch = True if dispatch is None else bool(dispatch)
        wait_timeout_s = float(params.get("wait_timeout_s") or 1800)
        poll_interval_s = float(params.get("poll_interval_s") or 30.0)

        service = WorkTaskService()
        owner = str(self._owner) if self._owner else ""
        if not owner:
            raise RuntimeError("task node: workflow run has no owner (user_id) to create the task under")
        try:
            task = await service.create(
                user_id=owner,
                title=title,
                description=str(params.get("description") or "") or None,
                project_id=str(params.get("project_id") or "") or None,
                priority=int(params.get("priority") or 2),
                assignee_type=assignee_type or None,
                assignee_id=assignee_id or None,
                labels=params.get("labels") if isinstance(params.get("labels"), list) else None,
                # 本节点自己负责派发（下面 dispatch_existing）——系统生命周期 run
                # 会再派一次（双会话），这里关掉 created 触发。
                start_lifecycle=False,
            )
        except TaskError as exc:
            raise RuntimeError(f"task node: create failed: {exc}") from exc

        task_id = str(task.get("id") or "")
        dispatch_note = ""
        if dispatch and assignee_type:
            # 派发语义：agent→起会话、squad→leader 路由、member→仅归属。
            # dispatch_existing 不就绪则落 pending 不崩（任务本体已创建，人可手动推进）；
            # 派发真正失败（含 squad 路由失败）必须抛 RuntimeError 让节点 failed——
            # 原来吞成 dispatch_note 字符串，run 照常 ok，下游拿不到「派没派成」的信号。
            dispatch_fn = getattr(service, "dispatch_existing", None)
            if dispatch_fn is None:
                dispatch_note = "dispatch_pending (service_not_implemented)"
            else:
                try:
                    sub = await dispatch_fn(user_id=owner, task_id=task_id)
                except NotImplementedError:
                    dispatch_note = "dispatch_pending (service_not_implemented)"
                except TaskError as exc:
                    await self._record_dispatch_last_error(task_id, str(exc))
                    raise RuntimeError(
                        f"task node: dispatch failed for task {task_id}: {exc}"
                    ) from exc
                action = str(sub.get("action") or "")
                if action == "route_to_squad":
                    # squad 派发不路由：原实现只记 dispatch_note，leader 从未被唤醒
                    # ——任务永远停在 todo。这里真正调 service_squad.assign_to_squad
                    # （与任务生命周期派发同一入口）唤醒 leader 做路由。
                    assignee_id_value = str(sub.get("assignee_id") or assignee_id or "").strip()
                    if not assignee_id_value:
                        await self._record_dispatch_last_error(task_id, "route_to_squad: missing squad id")
                        raise RuntimeError(
                            f"task node: squad dispatch for task {task_id} has no squad id"
                        )
                    from user_platform import service_squad as service_squad_mod

                    try:
                        squad_sub = await service_squad_mod.assign_to_squad(
                            squad_id=assignee_id_value,
                            task_id=task_id,
                            requester_id=owner,
                            actor=owner,
                        )
                    except Exception as exc:  # noqa: BLE001 — 派发失败上抛让 run failed
                        await self._record_dispatch_last_error(task_id, f"route_to_squad: {exc}")
                        # 绝不吞异常：把失败显式落到任务行——转 blocked + 页面显示原因。
                        try:
                            await service.mark_dispatch_failed(
                                task_id=str(task_id),
                                message=f"{type(exc).__name__}: {exc}",
                            )
                        except Exception as nerr:  # noqa: BLE001
                            logger.debug("[workflow] mark squad dispatch failure skipped: %s", nerr)
                        raise RuntimeError(
                            f"task node: squad dispatch failed for task {task_id}: {exc}"
                        ) from exc
                    dispatch_note = "route_to_squad"
                    if squad_sub.get("session_id"):
                        dispatch_note = f"route_to_squad(session={squad_sub['session_id']})"
                else:
                    # 兼容「只返回 session_id」与「返回 action 信封」两种形状。
                    dispatch_note = action or (
                        "start_session" if sub.get("session_id") else ""
                    )

        waited = ""
        if wait_for:
            reached = await self._wait_task_status(service, owner, task_id, wait_for, wait_timeout_s, poll_interval_s)
            waited = wait_for if reached else ""
            if not reached:
                raise RuntimeError(
                    f"task node: task {task_id} did not reach {wait_for!r} within {wait_timeout_s}s"
                )

        return {
            "task_id": task_id,
            "code": task.get("code") or "",
            "status": task.get("status") or "",
            "dispatched": dispatch_note,
            "waited_for": waited,
        }

    async def _record_dispatch_last_error(self, task_id: str, error: str) -> None:
        """把派发失败写进 ``WorkTask.custom_props.system_dispatch.last_error``。

        字段形状与 ``task_service._writeback_issue_dispatch_error`` 同口径：
        ``{status: blocked, reason: …, error: […300 字], at: iso}``；进度页
        ``collect_blockers`` 读它展示派发错误。best-effort：回写失败只记日志，
        不影响调用方抛 RuntimeError（节点仍要 failed）。
        """
        try:
            from user_platform.models_work_task import WorkTask
            from user_platform.service_work_task import _utcnow

            row = await WorkTask.get_or_none(id=str(task_id))
            if row is None:
                return
            for _ in range(3):
                cp = dict(row.custom_props or {})
                prev = dict(cp.get("system_dispatch") or {})
                prev["last_error"] = {
                    "status": "blocked",
                    "reason": "workflow_task_dispatch_failed",
                    "error": (error or "")[:300],
                    "at": _utcnow().isoformat(),
                }
                cp["system_dispatch"] = prev
                updated = await WorkTask.filter(id=row.id, version=row.version).update(
                    custom_props=cp, version=row.version + 1, updated_at=_utcnow(),
                )
                if updated:
                    return
                row = await WorkTask.get_or_none(id=row.id)
                if row is None:
                    return
        except Exception as exc:  # noqa: BLE001 — 回写是增强，失败不改派发失败的结论
            logger.warning("[workflow] writeback system_dispatch.last_error failed task=%s: %s", task_id, exc)

    async def _wait_task_status(
        self, service: Any, owner: str, task_id: str, target: str, timeout_s: float, poll_interval_s: float = 30.0
    ) -> bool:
        """Poll the task until it reaches ``target`` (人工门语义：轮询而非长连)。

        30s 间隔轮询——工作流层等的是「人审批/任务流转」，实时性以分钟计；原来的
        5s 轮询把一个 worker 并发槽按小时钉死（wait_timeout_s 默认 3600 时最坏
        720 次 DB 读）。更彻底的 interrupt 化（wait 节点 + 唤醒扫描）是后续方向。
        """
        deadline = asyncio.get_event_loop().time() + timeout_s
        while asyncio.get_event_loop().time() < deadline:
            try:
                task = await service.get(user_id=owner, task_id=task_id)
            except Exception:  # noqa: BLE001 — 读失败按未达处理，下一轮再试
                task = None
            if task and str(task.get("status") or "").lower() == target:
                return True
            await asyncio.sleep(poll_interval_s)
        return False

    # ── 平台级节点（docs/refactor/03-workflow.md）──────────────────────────────
    # 让工作流能编排「人员 / agent / 平台」的完整链路，而不止基础操作。
    # 统一复用 run_task 已建立的模式：从 run 的 owner 身份出发调 platform service，
    # 不绑定 agent（工作流是 agent 无关的）。

    async def run_assign_agent(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """选 agent/环境 + 建会话派活（assign_agent）。

        Params:
        - ``content``: 派给 agent 的任务内容（可含 ``$ref`` 模板）。
        - ``env_id``: 环境 id（智能体=环境）；空则按 owner 解析默认环境。
        - ``assignee_type``: agent|squad（空=按环境建普通会话）。
        - ``assignee_id``: agent id / squad id。
        - ``title``: 可选会话标题。
        """
        from user_platform import task_service

        owner = str(self._owner) if self._owner else ""
        if not owner:
            raise RuntimeError("assign_agent node: workflow run has no owner (user_id)")
        content = str(params.get("content") or "").strip()
        if not content:
            raise RuntimeError("assign_agent node: content is required")
        env_id = str(params.get("env_id") or "").strip() or None
        req: dict[str, Any] = {"content": content, "env_id": env_id}
        title = str(params.get("title") or "").strip()
        if title:
            req["title"] = title
        session = await task_service.create_task(owner, req, defer_dispatch=True)
        session_id = str(session.get("id") or "")
        return {"session_id": session_id, "env_id": env_id, "content": content}

    async def run_publish_wiki(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """把上游产出发布成 wiki 页面（草稿→发布，进检索池）。

        Params:
        - ``project_id``: 目标项目 UUID（必填——wiki 直接绑项目，无「知识库」容器）。
        - ``title``: 页面标题（必填，可模板）。
        - ``text``: 页面纯文本（必填，可模板）。
        """
        from kb import service as kb_service

        owner = str(self._owner) if self._owner else None
        project_id = str(params.get("project_id") or "").strip()
        if not project_id:
            raise RuntimeError("publish_wiki node: project_id 必填（wiki 绑项目）")
        title = str(params.get("title") or "").strip()
        text = str(params.get("text") or "").strip()
        if not title or not text:
            raise RuntimeError("publish_wiki node: title 和 text 都必填")
        # summary 必填（检索索引核心字段）：从正文确定性派生首段，不调 AI。
        from kb.service import _first_paragraph_backfill as _fp
        # 需求体系（2026-11）：可带版本/模块/来源/标签——这些是检索条件，缺了页面
        # 在组合检索里隐身。工作流传了就落库；没传按普通页落（agent 可在页面里补）。
        doc = await kb_service.create_doc(
            project_id, title=title, summary=_fp(text) or text[:120], text=text, created_by=owner,
            version_id=params.get("version_id") or None,
            module_id=params.get("module_id") or None,
            tags=params.get("tags"),
            source=params.get("source"),
        )
        doc_id = str(doc.get("id") or "")
        published = await kb_service.publish_doc(doc_id, created_by=owner) if doc_id else {}
        # 发布后向量生成是异步的（status generating→published）；下游 search_kb 只读
        # published 的 doc，所以这里等生成落地（轮询 + 超时兜底，生成失败不炸工作流）。
        if doc_id:
            for _ in range(60):  # ~30s 上限
                await asyncio.sleep(0.5)
                d = await kb_service.get_doc(doc_id, with_text=False)
                if d and d.get("status") != "generating":
                    break
        return {
            "project_id": project_id, "doc_id": doc_id,
            "title": title, "published_version": published.get("published_version") or doc.get("doc_version"),
        }

    async def run_search_kb(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """检索项目 wiki，命中片段供下游节点用（search_kb）。

        Params:
        - ``project_id``: 项目 UUID（必填）。
        - ``query``: 检索词（必填，可模板）。
        - ``top_k``: 返回条数（默认 8）。
        """
        from kb import service as kb_service

        project_id = str(params.get("project_id") or "").strip()
        if not project_id:
            raise RuntimeError("search_kb node: project_id 必填（wiki 绑项目）")
        query = str(params.get("query") or "").strip()
        if not query:
            raise RuntimeError("search_kb node: query is required")
        top_k = int(params.get("top_k") or 8)
        hits = await kb_service.search(project_id, query, top_k=top_k)
        # 元数据检索契约（2026-11）：结果带 summary/matched/module_path，不再有 chunk 片段。
        return {
            "project_id": project_id, "query": query,
            "hits": [
                {
                    "doc_id": h.get("doc_id"), "doc_title": h.get("doc_title"),
                    "summary": h.get("summary"), "score": h.get("score"),
                    "matched": h.get("matched"), "module_path": h.get("module_path"),
                }
                for h in hits
            ],
            "count": len(hits),
        }

    async def run_notify(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """发通知 / 进收件箱（notify）。

        Params:
        - ``task_id``: 关联任务 id（收件箱订阅基于任务；空则不落收件箱，只记日志）。
        - ``event_type``: 事件类型（默认 ``workflow.notify``）。
        - ``title``: 通知标题（必填，可模板）。
        - ``message``: 通知正文（可模板）。
        - ``to_status``: 状态变更事件（collab.status_changed）的流转目标态，
          落进通知 metadata['to_status'] 供收件箱筛选（无则不带）。
        """
        from user_platform.service_collab import activity_notify

        owner = str(self._owner) if self._owner else None
        title = str(params.get("title") or "").strip()
        if not title:
            raise RuntimeError("notify node: title is required")
        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            # 无关联任务：不落收件箱（订阅是以任务为锚的），只记一条日志。
            logger.info("[workflow] notify node (no task): {}", title)
            return {"notified": 0, "title": title}
        count = await activity_notify(
            task_id=task_id,
            event_type=str(params.get("event_type") or "workflow.notify"),
            title=title,
            message=str(params.get("message") or ""),
            actor_user_id=owner,
            to_status=str(params.get("to_status") or "") or None,
        )
        return {"notified": count, "task_id": task_id, "title": title}

    async def run_create_subtask(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """在父任务下建子任务（fan-out）。配合 foreach/prepare 批量展开。

        Params: ``parent_task_id``（必填）、``title``（必填）、``description``、
        ``assignee_type``/``assignee_id``、``stage``、``priority``。
        """
        from user_platform.service_work_task import WorkTaskService, TaskError

        owner = str(self._owner) if self._owner else ""
        if not owner:
            raise RuntimeError("create_subtask node: workflow run has no owner (user_id)")
        parent_task_id = str(params.get("parent_task_id") or "").strip()
        title = str(params.get("title") or "").strip()
        if not parent_task_id or not title:
            raise RuntimeError("create_subtask node: parent_task_id 和 title 都必填")
        service = WorkTaskService()
        try:
            sub = await service.dispatch_subtask(
                user_id=owner,
                parent_task_id=parent_task_id,
                title=title,
                description=str(params.get("description") or "") or None,
                assignee_type=str(params.get("assignee_type") or "") or None,
                assignee_id=str(params.get("assignee_id") or "") or None,
                stage=int(params["stage"]) if params.get("stage") is not None else None,
                priority=int(params.get("priority") or 2),
            )
        except TaskError as exc:
            raise RuntimeError(f"create_subtask node: {exc}") from exc
        return {"subtask_id": str(sub.get("id") or ""), "parent_task_id": parent_task_id, "title": title}

    async def run_transition_task(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """推进关联任务状态（transition_task）。人工门=in_review、完成=done。

        Params: ``task_id``（必填）、``to_status``（必填）、``reason``（可选批注）。
        """
        from user_platform.service_work_task import WorkTaskService, TaskError

        owner = str(self._owner) if self._owner else ""
        if not owner:
            raise RuntimeError("transition_task node: workflow run has no owner (user_id)")
        task_id = str(params.get("task_id") or "").strip()
        to_status = str(params.get("to_status") or "").strip().lower()
        if not task_id or not to_status:
            raise RuntimeError("transition_task node: task_id 和 to_status 都必填")
        service = WorkTaskService()
        try:
            result = await service.transition(
                user_id=owner, task_id=task_id, to_status=to_status,
                # actor_id 不传：工作流节点是机器驱动流转，传 owner 会让
                # human_actor 恒真、每轮清空唤醒防环链（2026-11-19 修，与
                # agent/workflow_exec.py 同口径）。
                reason=str(params.get("reason") or "") or None,
            )
        except TaskError as exc:
            raise RuntimeError(f"transition_task node: {exc}") from exc
        return {
            "task_id": task_id,
            "status": (result.get("task") or result).get("status") if isinstance(result, dict) else to_status,
            "dispatch": result.get("dispatch") if isinstance(result, dict) else None,
        }

    async def run_dispatch_task(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """系统工作流专用：派发一个**已存在**的 WorkTask。

        真逻辑收在 :mod:`agent.system_workflows`：executor 只做薄桥，保证普通用户图
        没有机会把 run owner 当成任务 owner（系统 def 由 API owner 闸保护）。
        """
        from agent_service_v2.system_workflows import dispatch_task_for_issue

        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            raise RuntimeError("dispatch_task node: task_id is required")
        return await dispatch_task_for_issue(
            task_id=task_id,
            event=str(params.get("event") or ""),
        )

    async def run_wait_condition(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """等条件满足（wait_condition）——**任务唤醒的底层**。

        **默认走 LangGraph interrupt（唤醒）**：抛 ``interrupt(payload)`` 把图停在
        检查点（run 落 ``waiting``，不占工作进程并发槽），由唤醒扫描器在条件达成时
        用 ``Command(resume=…)`` 续跑——值从这里返回，节点继续。

        ``mode="poll"``（显式轮询，兼容旧定义/短等待）：在本进程内 sleep 轮询。它
        会**占住一个并发槽**直到条件满足，长等待请用默认 interrupt 模式。

        四种条件：
        - ``task_status`` + ``target_status``: 等某任务到某状态（终态/人工门）。
        - ``all_subtasks_done`` + ``parent_task_id``: 等该父任务的所有子任务进终态。
        - ``time`` + ``seconds``: 等固定时长（interrupt 模式 = 记唤醒时刻，扫描器到点
          续跑；poll 模式 = sleep）。
        - ``task_state_change`` + ``task_id``: 等任务**离开当前状态**（系统工作流的
          多状态等待——扫描器只支持「离开某个状态」的判据，故「等任一状态」= 每次
          按当下状态重新停车）。带 ``owner_id`` 时把真实归属写进停车载荷
          （``__owner__``），让扫描器能用任务主人的身份读到状态——系统 def 的 run
          owner 是平台哨兵，读不到任何人的任务。
        """
        cond = str(params.get("condition") or "").strip().lower()
        mode = str(params.get("mode") or "interrupt").strip().lower()
        timeout_s = float(params.get("timeout_s") or 86400)
        poll_interval_s = float(params.get("poll_interval_s") or 5.0)
        owner = str(self._owner) if self._owner else ""
        terminal = ("done", "cancelled")
        deadline = asyncio.get_event_loop().time() + timeout_s
        from user_platform.service_work_task import WorkTaskService

        # ── 唤醒模式（默认）：把「等什么」编码成 interrupt 载荷，交扫描器 ──────
        if mode != "poll":
            if cond == "task_state_change":
                return await self._wait_state_change(params, timeout_s, owner)
            spec = self._wait_spec(cond, params, timeout_s)
            if spec is None:
                raise RuntimeError(f"wait_condition node: 未知条件 {cond!r}")
            from langgraph.types import interrupt

            # interrupt() 首跑抛出（图暂停），续跑时返回 Command(resume=…) 的载荷。
            resolved = interrupt(spec)
            # 到这里 = 已被唤醒。把扫描器给的解析结果并进输出（含实际观测值）。
            out = {"condition": cond, "waited": True, "wake": resolved}
            out.update({k: v for k, v in (resolved or {}).items() if k in ("status", "task_id", "parent_task_id")})
            return out

        # ── 轮询模式（显式）────────────────────────────────────────────────
        if cond == "time":
            seconds = float(params.get("seconds") or 0)
            # 睡眠不超过 deadline（timeout 只是上限护栏，time 条件自身就是 sleep）。
            await asyncio.sleep(min(seconds, timeout_s))
            return {"condition": "time", "waited_seconds": seconds}

        if cond == "task_state_change":
            # 轮询口径：等状态**变化**（不是变化到某个值）——与 interrupt 模式同语义，
            # 只是占槽轮询。start_status 取建单时刻的状态。
            task_id = str(params.get("task_id") or "").strip()
            if not task_id:
                raise RuntimeError("wait_condition node: task_state_change 需要 task_id")
            start_status = str(params.get("pending_status") or "").strip().lower()
            while asyncio.get_event_loop().time() < deadline:
                try:
                    task = await self._read_lifecycle_task(task_id)
                    if not start_status:
                        start_status = str(task.get("status") or "").lower()
                        continue
                    st = str(task.get("status") or "").lower()
                except Exception:  # noqa: BLE001 — 读失败按未变处理
                    st = ""
                if st and st != start_status:
                    return {"condition": cond, "task_id": task_id, "to": st, "from": start_status}
                await asyncio.sleep(poll_interval_s)
            raise RuntimeError(f"wait_condition node: task {task_id} 未在 {timeout_s}s 内离开 {start_status!r}")

        if cond == "task_status":
            target = str(params.get("target_status") or "").strip().lower()
            task_id = str(params.get("task_id") or "").strip()
            if not task_id or not target:
                raise RuntimeError("wait_condition node: task_status 需要 task_id 和 target_status")
            service = WorkTaskService()
            while asyncio.get_event_loop().time() < deadline:
                try:
                    task = await service.get(user_id=owner, task_id=task_id)
                except Exception:  # noqa: BLE001 — 读失败按未达处理
                    task = None
                if task and str(task.get("status") or "").lower() == target:
                    return {"condition": "task_status", "task_id": task_id, "status": target}
                await asyncio.sleep(poll_interval_s)
            raise RuntimeError(f"wait_condition node: task {task_id} 未在 {timeout_s}s 内到 {target!r}")

        if cond == "all_subtasks_done":
            parent_task_id = str(params.get("parent_task_id") or "").strip()
            if not parent_task_id:
                raise RuntimeError("wait_condition node: all_subtasks_done 需要 parent_task_id")
            service = WorkTaskService()
            while asyncio.get_event_loop().time() < deadline:
                try:
                    listed = await service.list(user_id=owner, parent_task_id=parent_task_id, limit=500)
                except Exception:  # noqa: BLE001
                    listed = None
                subs = (listed or {}).get("items") or []
                if subs and all(str(s.get("status") or "").lower() in terminal for s in subs):
                    return {"condition": "all_subtasks_done", "parent_task_id": parent_task_id, "count": len(subs)}
                await asyncio.sleep(poll_interval_s)
            raise RuntimeError(f"wait_condition node: {parent_task_id} 的子任务未在 {timeout_s}s 内全部完成")

        raise RuntimeError(f"wait_condition node: 未知条件 {cond!r}")

    @staticmethod
    def _wait_spec(cond: str, params: dict, timeout_s: float) -> dict | None:
        """把 wait_condition 的条件编码成 interrupt 载荷（扫描器据此判定何时唤醒）。

        载荷是**纯数据**（JSON 可存），落进 run 的 ``wait_spec`` 列，与检查点解耦：
        扫描器不必反序列化 LangGraph 状态就能判定条件。未知条件 → None（调用方报错）。

        公共字段 ``deadline``（epoch 秒）= 建单时刻 + timeout_s：扫描器据此判超时
        失败，不管哪种条件。``time`` 条件另有 ``wake_at`` = 唤醒时刻。
        """
        import time as _time

        now = _time.time()
        deadline = now + timeout_s
        if cond == "time":
            seconds = float(params.get("seconds") or 0)
            return {
                "kind": "time",
                "wake_at": now + min(seconds, timeout_s),
                "deadline": deadline,
                "timeout_s": timeout_s,
            }
        if cond == "task_status":
            task_id = str(params.get("task_id") or "").strip()
            target = str(params.get("target_status") or "").strip().lower()
            if not task_id or not target:
                raise RuntimeError("wait_condition node: task_status 需要 task_id 和 target_status")
            return {"kind": "task_status", "task_id": task_id,
                    "target_status": target, "deadline": deadline, "timeout_s": timeout_s}
        if cond == "all_subtasks_done":
            parent_task_id = str(params.get("parent_task_id") or "").strip()
            if not parent_task_id:
                raise RuntimeError("wait_condition node: all_subtasks_done 需要 parent_task_id")
            return {"kind": "all_subtasks_done", "parent_task_id": parent_task_id,
                    "deadline": deadline, "timeout_s": timeout_s}
        return None

    async def _read_lifecycle_task(self, task_id: str) -> dict:
        """按 run 归属读任务（**跨租户安全闸**）。

        普通用户的图只能等**自己名下**的任务（走带归属校验的 ``get``）；系统 def
        （``is_system=true``，user_id=NULL → run 的 owner/caller 都是 None）才用
        ``get_unscoped`` 反查真实主人——系统 def 由 API 的 is_system 闸保护，普通
        用户建不出这种 def。owner 哨兵 ``'__system__'``（历史口径）同样走 unscoped，
        存量 run 信封里还带着它。"""
        from user_platform.service_work_task import WorkTaskService

        svc = WorkTaskService()
        owner = str(self._owner or "")
        if owner and owner != "__system__":
            return await svc.get(user_id=owner, task_id=task_id)
        return await svc.get_unscoped(task_id)

    async def _wait_state_change(self, params: dict, timeout_s: float, owner: str) -> dict:
        """``task_state_change`` 的 interrupt 实现：等任务**离开当前状态**。

        扫描器（workflow_service._eval_wait_spec，冻结）只为 ``task_review_leave``
        提供了「任务非空且已离开 pending」的判据——这正好是「任意状态变化」：每次
        重入按**当下**状态重建 ``pending_status``，唤醒载荷的 ``to`` 就是新状态，
        图据此分流（终态→END / in_review、blocked→通知后再等 / 其余→重等）。

        ``__owner__``：扫描器只在缺它时回填 def owner；系统 def 的 def owner 是哨兵，
        所以这里把**任务真实主人**写进载荷，否则永远读不到状态、永不唤醒。
        """
        import time as _time

        from langgraph.types import interrupt

        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            raise RuntimeError("wait_condition node: task_state_change 需要 task_id")
        try:
            task = await self._read_lifecycle_task(task_id)
        except Exception as exc:  # noqa: BLE001 — 任务读不到（被删/坏参数/非本人）按节点失败处理，
            # 不许它挂一条 30 天才超时的 run（失败是数据，图上正常收口）。
            raise RuntimeError(f"wait_condition node: task {task_id} unreadable: {exc}") from exc
        if task and task.get("status") in ("done", "cancelled"):
            # 已终态：不必停车（避免刚建就终态的任务挂一条永不被唤醒的 run）。
            return {"condition": "task_state_change", "task_id": task_id,
                    "waited": False, "to": task.get("status")}
        start_status = str((task or {}).get("status") or "").lower()
        spec = {
            "kind": "task_review_leave",
            "task_id": task_id,
            "pending_status": start_status,
            "deadline": _time.time() + timeout_s,
            "timeout_s": timeout_s,
        }
        real_owner = str((task or {}).get("user_id") or "") or owner
        if real_owner:
            spec["__owner__"] = real_owner
        resolved = interrupt(spec)
        to_status = str((resolved or {}).get("to") or "").strip().lower()
        if not to_status:
            raise RuntimeError(f"wait_condition node: task {task_id} 的状态变化唤醒未携带新状态")
        return {"condition": "task_state_change", "task_id": task_id,
                "waited": True, "from": start_status, "to": to_status, "wake": resolved}

    async def run_wait_review(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """人工审批门（wait_review）：等人推进任务状态才继续。

        **默认走 LangGraph interrupt（唤醒）**：把「等哪个任务的哪个状态门」编码成
        interrupt 载荷，图停在检查点（run 落 ``waiting``）；扫描器观测到任务**进入
        待审态后又离开**（= 人做了动作：批准→done / 打回→in_progress）时用
        ``Command(resume=…)`` 续跑，人做的选择从这里返回——节点以**人做了什么**收口。

        ``mode="poll"``（显式轮询，兼容旧定义）：本进程内两阶段轮询。

        Params: ``task_id``（必填）、``pending_status``（默认 in_review）、
        ``approved_status``（默认 done）、``timeout_s``、``mode``。
        """
        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            raise RuntimeError("wait_review node: task_id is required")
        pending = str(params.get("pending_status") or "in_review").strip().lower()
        approved = str(params.get("approved_status") or "done").strip().lower()
        timeout_s = float(params.get("timeout_s") or 86400)
        poll_interval_s = float(params.get("poll_interval_s") or 5.0)
        mode = str(params.get("mode") or "interrupt").strip().lower()

        # ── 唤醒模式（默认）────────────────────────────────────────────────
        if mode != "poll":
            from langgraph.types import interrupt

            # 两个单一条件的 interrupt（LangGraph 多中断重放：第一个续跑后节点从头
            # 重入，第一个 ``interrupt`` 从检查点回放其值不再暂停，第二个才暂停）。
            # 拆成两段是为了让**扫描器每个条件只看一个判据**——否则「等离开 pending」
            # 会在任务从未进过 pending（如还在 todo）时被误判为「已离开」而误唤醒。
            import time as _time

            deadline = _time.time() + timeout_s
            interrupt({
                "kind": "task_review_reach",
                "task_id": task_id,
                "pending_status": pending,
                "deadline": deadline,
                "timeout_s": timeout_s,
            })
            resolved = interrupt({
                "kind": "task_review_leave",
                "task_id": task_id,
                "pending_status": pending,
                "approved_status": approved,
                "deadline": deadline,
                "timeout_s": timeout_s,
            })
            to_status = str((resolved or {}).get("to") or "").strip().lower()
            if not to_status:
                # 唤醒了但没给出结论（扫描器异常）：按超时失败，不给下游暧昧信号。
                raise RuntimeError(f"wait_review node: task {task_id} 的审批唤醒未携带结论")
            return {"task_id": task_id, "from": pending, "to": to_status,
                    "approved": to_status == approved}

        # ── 轮询模式（显式）────────────────────────────────────────────────
        from user_platform.service_work_task import WorkTaskService

        owner = str(self._owner) if self._owner else ""
        service = WorkTaskService()
        deadline = asyncio.get_event_loop().time() + timeout_s

        async def _status() -> str:
            try:
                task = await service.get(user_id=owner, task_id=task_id)
            except Exception:  # noqa: BLE001
                return ""
            return str(task.get("status") or "").lower() if task else ""

        # 阶段一：等进入待审（agent 交出）。
        while asyncio.get_event_loop().time() < deadline:
            if await _status() == pending:
                break
            await asyncio.sleep(poll_interval_s)
        else:
            raise RuntimeError(f"wait_review node: task {task_id} 未在 {timeout_s}s 内进入 {pending!r}")

        # 阶段二：等人推进（批准→approved / 打回→其它）。
        while asyncio.get_event_loop().time() < deadline:
            st = await _status()
            if st and st != pending:
                return {"task_id": task_id, "from": pending, "to": st, "approved": st == approved}
            await asyncio.sleep(poll_interval_s)
        raise RuntimeError(f"wait_review node: task {task_id} 在 {pending!r} 停留超时（无人推进）")

    # ── cache ─────────────────────────────────────────────────────────────────

    async def run_cache(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """Read/write/delete Redis under the fixed ``wf:`` prefix.

        The user-facing key is always the text after ``wf:``; the platform's
        global ``prefix_key`` (REDIS_PREFIX_KEY) is added on top by the Redis
        wrapper itself, so a stored key reads ``<prefix>:wf:<key>``.
        """
        action = str(params.get("action") or "").strip().lower()
        key = str(params.get("key") or "").strip()
        if not key.startswith(CACHE_KEY_PREFIX):
            # Defense in depth — the store layer validated this at save time.
            raise RuntimeError(f"cache step: key must start with the fixed prefix {CACHE_KEY_PREFIX!r}")
        redis_key = key[len(CACHE_KEY_PREFIX):]
        from rd import JdbcClient

        redis = JdbcClient.redis
        if redis is None:
            raise RuntimeError("cache step: Redis is not available")
        if action == "get":
            value = await redis.get(redis_key)
            return {"status": "ok", "key": key, "value": _redis_json(value), "found": value is not None}
        if action == "set":
            value = params.get("value")
            ttl = int(params.get("ttl") or 0)
            payload = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
            if ttl > 0:
                await redis.set(redis_key, payload, ex=ttl)
            else:
                await redis.set(redis_key, payload)
            return {"status": "ok", "key": key, "value": value, "ttl": ttl or None}
        if action == "delete":
            deleted = await redis.delete(redis_key)
            return {"status": "ok", "key": key, "deleted": bool(deleted)}
        raise RuntimeError(f"cache step: unsupported action {action!r}")

    # ── select（分支取值：按 $item/上游值选一组常量）─────────────────────────

    async def run_select(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """Pick the first case whose ``when`` holds, output its ``set`` object.

        ``when`` is evaluated against the *raw* node cases (same as an edge
        predicate — it references ``$item`` / ``$node.field`` and must not be
        interpolated first), while the chosen ``set`` comes from the already
        interpolated ``params`` so its values may carry ``$ref``s. No case
        matches → ``default`` (validate_def requires a default whenever there
        are cases). Picks between branches for one run — per-element iteration is
        the outer fan-out (one run per account), not a graph node.
        """
        from agent_service_v2.workflow_schema import eval_predicate

        cases_raw = node.get("cases") or []
        cases_val = params.get("cases") or []
        for i, case in enumerate(cases_raw):
            when = str((case or {}).get("when") or "").strip()
            try:
                hit = eval_predicate(when, ctx) if when else True
            except Exception as exc:  # noqa: BLE001 - 条件不可判定 = 不命中（与边 when 同口径）
                logger.warning("[workflow] select case %d when not evaluable: %s", i, exc)
                hit = False
            if hit and i < len(cases_val):
                return cases_val[i].get("set")
        return params.get("default") or node.get("default") or {}

    # ── http（发送请求，走代理池）────────────────────────────────────────────

    async def run_http(self, node: dict, ctx: WorkflowContext, params: dict) -> Any:
        """One outbound HTTP request through the shared proxy manager.

        ``proxy`` is the outbound route (already interpolated by the engine):
        ``""`` = direct, a proxy-pool id = that entry, ``$input.<key>`` resolved
        to a proxy-typed input's value = that entry. Exactly the routing the
        channel providers use — no new credentials.

        The response body/headers land in the node output as-is (downstream
        steps and the AI may need them); the log line deliberately carries no
        headers/body — only status and size.
        """
        url = str(params.get("url") or "").strip()
        if not url:
            raise RuntimeError("http step: url is required")
        method = str(params.get("method") or "GET").strip().upper()
        headers = params.get("headers")
        if not isinstance(headers, dict) or not headers:
            headers = None
        body = params.get("body")
        body_text = str(body) if body is not None else ""
        timeout_s = int(params.get("timeout") or 0) or 60
        proxy_id = str(params.get("proxy") or "").strip()

        import aiohttp

        from providers.proxy_manager import get_proxy_manager

        manager = get_proxy_manager()
        try:
            resp = await manager.request(
                url=url,
                method=method,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_s),
                proxy_config_id=proxy_id,
                data=body_text if body_text else None,
            )
        except Exception as exc:
            # 网络层失败是节点数据（引擎标 failed），日志只带 status 不带原文——
            # 上游 URL/代理认证可能就在异常文案里。
            logger.warning("[workflow] http step failed status=exception type=%s", type(exc).__name__)
            raise
        async with resp:
            text = await resp.text()
            truncated = len(text) > MAX_NODE_OUTPUT_CHARS
            return {
                "status": resp.status,
                "headers": dict(resp.headers) if resp.headers else {},
                "body": text[:MAX_NODE_OUTPUT_CHARS],
                "truncated": truncated,
                "proxy": proxy_id or "direct",
            }


def _redis_json(value: Any) -> Any:
    """Decode a Redis string back to JSON when it parses; raw text otherwise."""
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _session_result(outputs: list[dict], agent_id: int | None) -> dict:
    """Uniform run_session output: final text + per-item tail for debugging."""
    final = ""
    for item in reversed(outputs or []):
        if isinstance(item, dict) and item.get("result") == "CURRENT_TASK_DONE":
            data = item.get("data")
            if isinstance(data, str) and data.strip():
                final = data
                break
    if not final and outputs:
        last = outputs[-1]
        final = str(last.get("data") or "") if isinstance(last, dict) else str(last)
    return {"status": "ok", "agent_id": agent_id, "result": final}


__all__ = ["WorkflowStepExecutors", "_session_result"]
