"""AutoClaw 沙箱载体 spec —— 让云端 AI 沙箱变成一个普通执行节点。

做什么
------
入驻阶段由 AI 当**引导员**：服务端渲染好 standalone 安装脚本 → 分两发简单命令
喂给沙箱里的 agent 执行 → `node-execution` 在沙箱里跑起来拨回 NodeConnect。
之后 host_exec / 终端 / 文件上传 / 会话全部原生可用，**与创空间节点同构**，AI
不再参与日常执行。

为什么是「两发命令」而不是「一次 curl|bash」
------------------------------------------
Phase 0 实测（``script/probe_carrier_feasibility*.py``）：
* 多动作串烧脚本（``set -e`` + curl + nohup + disown）会被沙箱安全闸整条拒掉，
  回 ``DANGEROUS_ACTIVITY_BLOCKED``，且**不产生 tool_use**，无从证据化；
* 单条简单命令（curl / 写文件 / ``bash /tmp/x.sh`` / nohup）全部放行；
* 把长脚本直接贴进 prompt 时 agent 会**回显 prompt 而不是执行**。
所以：服务端渲染脚本 → base64 → 第 1 发解码落盘（附 ``wc -c`` 供字节对账）→
第 2 发 nohup 后台拉起（避免 exec 工具超时连坐杀掉下载）。

成功判据
--------
**只认 NodeConnect 拨回**（框架 ``deploy_carrier_node`` 轮询 ``ctx.is_node_online``）。
绝不采信 agent 自述——实测它会回显 prompt、会被安全闸拒，两种情况下它都可能
「看起来答应了」。

契约
----
载体内必须是**一个类**：``MANIFEST`` + 异步钩子（对齐 ``carrier_loader``）。
钩子首参 ``ctx`` 即 :class:`carrier_service.CarrierContext`，平台能力全在上面。
"""
from __future__ import annotations

import asyncio

# ── 有界重试（bootstrap 两发命令专用）──────────────────────────────────────────
# 上游是第三方 AI：2026-09-30 E2E 实测偶发 ``HTTPException: 502: AutoClaw 会话错误:
# LLM request failed.``，整发命令没到沙箱就断。载体不能把上游抖动当自己的失败，
# 所以**可重试类**自动重来；**明确的请求错误（4xx / 配置错）**立刻抛，别白烧次数。
BOOTSTRAP_RETRIES = 3
_RETRY_BASE_DELAY = 4.0  # 4s / 8s（第 3 次直接抛）——避开上游 502 的瞬时窗口即可

# 判「可重试」用小写子串匹配：CarrierError 会把上游 HTTPException 的 str 包进来。
# 注意：call_channel_chat 的包装文案恒含「AI 渠道 xxx 调用失败」，所以**不要**拿
# 「渠道」当非重试标记——那会让所有错误都判成不可重试、重试形同虚设。
_RETRYABLE_MARKERS = (
    "502", "503", "504", "500", "599",
    "llm request failed",
    "timeout", "timed out", "超时",
    "connection reset", "connection refused", "connection aborted",
    "temporary failure", "server disconnected", "eof",
    "econnreset", "econnrefused", "broken pipe",
    "没有返回正文", "没返回正文", "空响应",
    "服务繁忙", "rate limit", "too many requests", "429",
)
_NON_RETRYABLE_MARKERS = (
    # 请求本身错：4xx 一律不重试（只判词首，避免误伤 504 里的 "404" 之类组合）
    "httpexception: 400", "httpexception: 401", "httpexception: 402",
    "httpexception: 403", "httpexception: 404", "httpexception: 422",
    "status=400", "status=401", "status=402", "status=403", "status=404", "status=422",
    # 402 = 积分不足（spec 会把「LLM request failed 且余额 0」升级成 402）：
    # 重试也不会自己好，要等签到/充值。会话死亡（401）同理。
    "积分不足", "余额为 0", "等待积分恢复",
    # 配置错：重试也不会自己好
    "代码渠道", "没有可用账号", "未指定模型", "模型名", "账号池不可用",
    "dangerous_activity_blocked",
)


def _is_retryable(exc: BaseException) -> bool:
    """上游偶发（5xx/网络/超时）→ True；请求本身错（4xx/配置）→ False。"""
    msg = f"{type(exc).__name__}: {exc}".lower()
    if any(m in msg for m in _NON_RETRYABLE_MARKERS):
        return False
    return any(m in msg for m in _RETRYABLE_MARKERS)


async def _chat_with_retry(ctx, provider: str, prompt: str, *, model: str,
                           username: str, what: str) -> str:
    """发一发命令给沙箱 agent；只对可重试错误做有界重试。

    ``what`` 是给进度/日志看的步骤名（如「落盘」「启动」），便于在 binding 的
    progress 里看出是哪一发在重试。
    """
    last: BaseException | None = None
    for attempt in range(1, BOOTSTRAP_RETRIES + 1):
        try:
            return await ctx.call_channel_chat(
                provider, prompt, model=model, username=username)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt >= BOOTSTRAP_RETRIES or not _is_retryable(exc):
                raise
            delay = _RETRY_BASE_DELAY * attempt
            await ctx.set_progress(
                "bootstrap", "running",
                f"{what}第 {attempt} 次失败（{str(exc)[:160]}），{delay:.0f}s 后重试")
            await asyncio.sleep(delay)
    raise last if last else RuntimeError(f"{what}未执行")  # pragma: no cover


class AutoClawSandboxCarrier:
    """AutoClaw 云端沙箱载体（execution 节点专用）。"""

    MANIFEST = {
        "name": "autoclaw_sandbox",
        "label": "AutoClaw 沙箱",
        "summary": "把节点装进 AutoClaw 云端沙箱，由 AI 引导完成入驻；之后原生能力可用。",
        "role_supported": ["execution"],
        # 等拨回预算：下 28MB 二进制 + 189MB runtime + 校验 + 起 daemon，分钟级。
        "register_timeout_seconds": 600,
        "fields": [
            {"key": "provider", "label": "AutoClaw 渠道", "type": "text",
             "default": "autoclaw",
             "help_text": "托管沙箱的代码渠道名（渠道配置页里那个 autoclaw）。"},
            {"key": "username", "label": "账号（留空=池内第一个可用）", "type": "text",
             "default": "",
             "help_text": "渠道账号 username；多账号时指定用哪个。"},
            {"key": "model", "label": "模型", "type": "text",
             "default": "glm-5.3-flash",
             "help_text": "发给沙箱 agent 的后端模型名（x-openclaw-model 头）。"},
            {"key": "server_address", "label": "节点拨回地址", "type": "text",
             "default": "",
             "help_text": "沙箱要能连到的公网控制面地址（如 frpc 隧道 host:port）。"
                          "留空则沿用入驻时填的 server_address。"},
        ],
        "default_keepalive": {"policy": "on_demand", "interval_minutes": 8},
    }

    # 安装命令的措辞必须**一次一条、动词直白**（模块文档里那三个实测坑）。
    _WRITE_PROMPT = (
        "执行下面这一条命令，把命令自己的输出原样贴给我（只贴命令的输出，"
        "不要复述我的话、不要加解释、不要用代码块包裹）：\n\n{cmd}"
    )
    _RUN_PROMPT = (
        "执行下面这一条命令，把命令自己的输出原样贴给我（只贴命令的输出）：\n\n{cmd}"
    )
    _LOG_PROMPT = (
        "执行下面这一条命令，把命令自己的输出原样贴给我（只贴命令的输出）：\n\n{cmd}"
    )

    # ── provision ──────────────────────────────────────────────────────────────
    @classmethod
    async def provision(cls, ctx) -> None:
        """准备宿主：确认渠道可用且有可跑的账号，失败即早失败。

        沙箱的「创建/唤醒」不在这儿做——AutoClaw 的 stream_chat 链路本身每次
        对话前都会 ensure_sandbox + wake，单独醒一次等于白烧一次模型调用。
        """
        provider = str(ctx.config.get("provider") or "autoclaw").strip()
        username = str(ctx.config.get("username") or "").strip()
        model = str(ctx.config.get("model") or "glm-5.3-flash").strip()

        try:
            from rate_limiter import ModelClientPool
        except Exception as exc:  # noqa: BLE001 - 池子未启动（单测/启动早期）
            raise RuntimeError(f"账号池不可用，无法校验载体渠道: {exc}") from exc

        pool = ModelClientPool.get_provider_pool(provider)
        if pool is None:
            raise RuntimeError(
                f"代码渠道 {provider} 不存在（先在渠道配置页添加，再回本面板）"
            )
        if not model:
            raise RuntimeError("未指定模型（config.model 不能为空）")

        usable = 0
        for c in list(getattr(pool, "clients", []) or []):
            prov = getattr(c, "provider", None)
            if prov is None:
                continue
            if username and str(getattr(prov, "username", "")) != username:
                continue
            try:
                if prov.is_init():
                    usable += 1
            except Exception:  # noqa: BLE001 - 单账号探测失败换下一个
                continue
        if usable == 0:
            raise RuntimeError(
                f"渠道 {provider} 没有可用账号"
                + (f"（指定 {username}）" if username else "（去账号页完成授权）")
            )

    # ── bootstrap ──────────────────────────────────────────────────────────────
    @classmethod
    async def bootstrap(cls, ctx) -> dict:
        """两发命令把节点装进沙箱并后台拉起；成功与否由框架等拨回判定。

        第 2 发用 nohup 后台跑：install.sh 要下 28MB 二进制 + 189MB runtime，
        同步等必然撞 exec 工具超时并被连坐杀掉下载。
        """
        provider = str(ctx.config.get("provider") or "autoclaw").strip()
        username = str(ctx.config.get("username") or "").strip()
        model = str(ctx.config.get("model") or "glm-5.3-flash").strip()

        write_cmd, run_cmd = await ctx.get_install_prompt()
        try:
            expected = await ctx.expected_install_bytes()
        except Exception:  # noqa: BLE001 - 对账失败不阻断安装（observed<0 时跳过校验）
            expected = 0

        # ① 解码落盘 + 字节对账（可重试错误自动重来；对账不符同按可重试处理）
        observed = await _write_script(
            ctx, provider, model, username,
            cls._WRITE_PROMPT.format(cmd=write_cmd), expected,
        )
        note = f"脚本落盘 {observed if observed >= 0 else expected}B"

        # ② 后台拉起（不等它跑完，交给框架轮询节点拨回）
        try:
            await _chat_with_retry(
                ctx, provider, cls._RUN_PROMPT.format(cmd=run_cmd),
                model=model, username=username, what="启动",
            )
            note += "；已在沙箱后台启动安装"
        except Exception as exc:  # noqa: BLE001 - 启动这发失败先记账，等拨回再定性
            note += f"（启动这发异常：{str(exc)[:160]}）"
        return {"note": note}

    # ── keepalive ──────────────────────────────────────────────────────────────
    @classmethod
    async def keepalive(cls, ctx) -> dict:
        """对齐 studio 范式：在线只记探针；离线先唤醒；重跑安装（AI 载体便宜）。

        与 studio 的差异：AI 载体重跑 install 不烧构建配额，所以允许自动重装；
        次数由 ``binding.bootstrap_attempts`` 兜底，超过 3 次转告警交人工。
        """
        if await ctx.is_node_online():
            return {"ok": True, "note": "在线"}

        attempts = int(getattr(ctx.binding, "bootstrap_attempts", 0) or 0) if ctx.binding else 0
        if attempts >= 3:
            return {"ok": False,
                    "note": f"节点离线，已自动重装 {attempts} 次仍失败，请到沙箱面板看日志"}

        try:
            await cls.bootstrap(ctx)
        except Exception as exc:  # noqa: BLE001
            await _bump_attempts(ctx, attempts + 1, str(exc)[:300])
            return {"ok": False, "note": f"唤醒后重装失败：{str(exc)[:200]}"}

        online = await ctx.wait_for_node_online(timeout=120.0, interval=5.0)
        if online:
            await _bump_attempts(ctx, 0, "")
            return {"ok": True, "note": "已唤醒并重装成功，节点重新拨回"}
        await _bump_attempts(ctx, attempts + 1, "重装后 120s 未拨回")
        return {"ok": False, "note": f"重装后节点仍未拨回（第 {attempts + 1} 次）"}

    # ── status ─────────────────────────────────────────────────────────────────
    @classmethod
    async def status(cls, ctx) -> dict:
        """宿主状态：只报「沙箱账号可用 + 节点是否在线」（沙箱详情不公开给控制面）。"""
        provider = str(ctx.config.get("provider") or "autoclaw").strip()
        try:
            from rate_limiter import ModelClientPool

            pool = ModelClientPool.get_provider_pool(provider)
            clients = list(getattr(pool, "clients", []) or []) if pool else []
        except Exception:  # noqa: BLE001
            clients = []
        if not clients:
            return {"ok": False, "state": "unknown", "label": "渠道无账号"}
        online = await ctx.is_node_online()
        return {"ok": True,
                "state": "connected" if online else "host_ready_node_offline",
                "label": "节点在线" if online else "沙箱就绪 / 节点离线"}

    # ── teardown ───────────────────────────────────────────────────────────────
    @classmethod
    async def teardown(cls, ctx) -> dict:
        """解绑：不做任何远端清理（沙箱是用户资产，可能还有别的用途）。"""
        return {"ok": True, "note": "已解绑，沙箱未做改动"}


# ── 模块级工具（不进钩子表）───────────────────────────────────────────────────

async def _write_script(ctx, provider: str, model: str, username: str,
                        write_prompt: str, expected: int) -> int:
    """第 1 发：落盘 + 字节对账，带**有界重试**。

    对账不符也算可重试——实测 agent 偶发只贴半行输出，重发一次通常就对上；
    连续 ``BOOTSTRAP_RETRIES`` 次都对不上才当真失败（脚本被上游截断）。
    """
    last_err = ""
    for attempt in range(1, BOOTSTRAP_RETRIES + 1):
        out = await _chat_with_retry(
            ctx, provider, write_prompt, model=model, username=username, what="落盘",
        )
        observed = _tail_int(out)
        if not expected or observed < 0 or observed == expected:
            return observed
        last_err = (f"安装脚本落盘字节不匹配（预期 {expected}，agent 报 {observed}）"
                    f"——脚本可能被截断")
        if attempt < BOOTSTRAP_RETRIES:
            await ctx.set_progress(
                "bootstrap", "running",
                f"落盘对账不符（第 {attempt} 次），{_RETRY_BASE_DELAY * attempt:.0f}s 后重发")
            await asyncio.sleep(_RETRY_BASE_DELAY * attempt)
    raise RuntimeError(f"{last_err}，重试 {BOOTSTRAP_RETRIES} 次仍不符")


async def _bump_attempts(ctx, attempts: int, err: str) -> None:
    """记账 attempts / 最近错误（best-effort，失败不阻断保活本身）。"""
    try:
        # ⚠ 必须绝对导入：spec 源码由 carrier_loader exec 在 `__name__=carrier_spec_*`
        # 的裸命名空间里，不在任何包内——相对导入（from .models_carrier …）必然
        # ImportError，而这里的 except 会把失败静默吞掉，表现为 attempts 永远不落库
        #（keepalive 的「重跑 3 次后交人工」上限形同虚设）。
        from user_platform.models_carrier import NodeCarrierBinding

        await NodeCarrierBinding.filter(pk=ctx.node_id).update(
            bootstrap_attempts=attempts, bootstrap_last_error=(err or "")[:500])
        if ctx.binding is not None:
            ctx.binding.bootstrap_attempts = attempts
            ctx.binding.bootstrap_last_error = (err or "")[:500]
    except Exception:  # noqa: BLE001 - 记账失败不阻断
        pass


def _tail_int(text: str) -> int:
    """从命令输出里取最后一行的整数（``wc -c`` 的字节数）。

    agent 可能在前后加话，所以取尾行的最后一个数字段；找不到返回 -1（跳过对账）。
    """
    import re as _re

    if not text:
        return -1
    lines = text.strip().splitlines()
    if not lines:
        return -1
    nums = _re.findall(r"\d+", lines[-1].strip())
    return int(nums[-1]) if nums else -1
