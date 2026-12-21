"""内置运行时（lubricant 服务）部署编排的回归。

三层证据：
1. **资产解析**（fixture 驱动）：python-build-standalone latest release 的
   sha256sums 清单按 os/arch 挑出 install_only 归档直链 + sha256，平台映射、
   变体排除（stripped/freethreaded/debug-full）、代理三形态路由；
2. **清单完整性**：MANIFEST_FILES 的每个源文件真实存在；第三方 import 静态
   扫描必须被 requirements 清单覆盖（谁往闭包里加 `import pandas` 就挂）；
3. **smoke run**（真跑）：把清单拷进临时目录，用 `-m` 方式真起服务
   （LUBRICANT_FAKE_LLM=1），/healthz 200 且 /lubricant/run 以合法 NDJSON
   收口——这是「清单没漏文件」的行为证据（纯 import 成功不够，还要主循环
   与帧映射真跑通）。

不落网络（资产解析打桩；smoke 全程 127.0.0.1）。
"""
from __future__ import annotations

import ast
import asyncio
import base64
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

import user_platform.lubricant_runtime_deploy as deploy
from user_platform import config
from user_platform.lubricant_runtime_deploy import (
    LubricantAssetError,
    MANIFEST_FILES,
    build_requirements_text,
    python_triple_for,
    resolve_python_asset,
    select_python_asset,
)
from user_platform.nodes_service import NodesServiceError, nodes_service

# ── fixture：摘自 python-build-standalone release 20261026 的 sha256sums（实测）──
# 含 install_only / install_only_stripped / freethreaded-install_only /
# debug-full(.tar.zst) / x86_64_v2 等变体，防止选择器误挑。
_SUMS_BODY = "\n".join(
    [
        "cba3455e18516fbe8668cff2820c9b6a53447c552d612443c2b2fb60d390a908  cpython-3.11.18+20261026-aarch64-apple-darwin-install_only.tar.gz",
        "a87ee63646c8f8438b7af3954b2135ed2af91d033c631f12a8f20af903046d06  cpython-3.11.18+20261026-x86_64-unknown-linux-gnu-install_only.tar.gz",
        "75cb501dc11c7b55c6b447c58e4910bce5b1f609f1017328b4f3a858dfaf5428  cpython-3.11.18+20261026-x86_64-pc-windows-msvc-install_only.tar.gz",
        "b3bf776fdbb816b1b80295d9d7f1971525a57a6c38859201bf91876aac968507  cpython-3.11.18+20261026-aarch64-apple-darwin-debug-full.tar.zst",
        "fbf4afef53c2a6b72bb741bc06d5671a9dfaf87bd84e5aa73ac9b3d0d589f14e  cpython-3.12.16+20261026-aarch64-apple-darwin-install_only.tar.gz",
        "a945427411dc6851a1393533b74a4a1ac434321ae397f2ec69897a9b4fde032b  cpython-3.12.16+20261026-aarch64-unknown-linux-gnu-install_only.tar.gz",
        "a962e47df522889eaa7ff0d6a56203f1079f68aabb65ffdbe8455f362bc769f3  cpython-3.12.16+20261026-x86_64-apple-darwin-install_only.tar.gz",
        "590dfcbe3a34c07301e6332e13e2188b98655cd072b08afa45a7998dc4c22bc5  cpython-3.12.16+20261026-x86_64-pc-windows-msvc-install_only.tar.gz",
        "1f2ab53880fc67ea323398c6388e05af28addc99a8e389209f08a51fdff4b149  cpython-3.12.16+20261026-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "6a79e922e50006b601f29e688407659da1c2b86ebcd4e9c7254cf234be8b89de  cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only.tar.gz",
        "9a28a18e372d90f7975aa391e333439571e980819acc7da01a89a21f36850baf  cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-debug-full.tar.zst",
        "024f15554a02c0cb33559ce3ba8397913efd9827f33e7f3c87c04fde686db451  cpython-3.12.16+20261026-x86_64_v2-unknown-linux-gnu-install_only.tar.gz",
        "3723d67da16bfa9d79ece864ca1ac0c385314c844ddb29cf025f2b6c2355b553  cpython-3.13.18+20261026-aarch64-apple-darwin-freethreaded-install_only.tar.gz",
        "e5af2fde6a937a0e0c795a0c595c4efb70578d57463a2657c819992b9b9acbac  cpython-3.13.18+20261026-aarch64-apple-darwin-install_only.tar.gz",
    ]
)


# ── 1) 资产解析 ─────────────────────────────────────────────────────────────

def test_triple_mapping_covers_all_node_platforms() -> None:
    assert python_triple_for("linux", "amd64") == "x86_64-unknown-linux-gnu"
    assert python_triple_for("linux", "arm64") == "aarch64-unknown-linux-gnu"
    assert python_triple_for("linux", "arm") == "armv7-unknown-linux-gnueabihf"
    assert python_triple_for("windows", "amd64") == "x86_64-pc-windows-msvc"
    assert python_triple_for("windows", "386") == "i686-pc-windows-msvc"
    assert python_triple_for("windows", "arm64") == "aarch64-pc-windows-msvc"
    assert python_triple_for("darwin", "amd64") == "x86_64-apple-darwin"
    assert python_triple_for("darwin", "arm64") == "aarch64-apple-darwin"
    with pytest.raises(LubricantAssetError):
        python_triple_for("freebsd", "amd64")


def test_select_picks_newest_point_of_requested_branch() -> None:
    asset = select_python_asset(_SUMS_BODY, "3.12", "x86_64-unknown-linux-gnu")
    assert asset == {
        "filename": "cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only.tar.gz",
        "sha256": "6a79e922e50006b601f29e688407659da1c2b86ebcd4e9c7254cf234be8b89de",
    }


def test_select_excludes_stripped_freethreaded_and_debug_variants() -> None:
    # windows 有 install_only 与 install_only_stripped 两行：必须选中前者。
    asset = select_python_asset(_SUMS_BODY, "3.12", "x86_64-pc-windows-msvc")
    assert asset["filename"].endswith("-install_only.tar.gz")
    assert "stripped" not in asset["filename"]
    # darwin/aarch64 有 freethreaded 变体：不能挑到它。
    asset = select_python_asset(_SUMS_BODY, "3.13", "aarch64-apple-darwin")
    assert asset["filename"] == "cpython-3.13.18+20261026-aarch64-apple-darwin-install_only.tar.gz"


def test_select_exact_version_and_branch_both_accepted() -> None:
    by_branch = select_python_asset(_SUMS_BODY, "3.11", "x86_64-pc-windows-msvc")
    by_exact = select_python_asset(_SUMS_BODY, "3.11.18", "x86_64-pc-windows-msvc")
    assert by_branch == by_exact


def test_select_missing_platform_names_the_triple() -> None:
    with pytest.raises(LubricantAssetError) as excinfo:
        select_python_asset(_SUMS_BODY, "3.12", "riscv64-unknown-linux-gnu")
    assert "riscv64-unknown-linux-gnu" in str(excinfo.value)
    assert "3.12" in str(excinfo.value)


def test_select_rejects_bad_version_config() -> None:
    with pytest.raises(LubricantAssetError):
        select_python_asset(_SUMS_BODY, "latest", "x86_64-unknown-linux-gnu")


class _FakeResponse:
    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body
        self.status = status

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def text(self) -> str:
        return self._body


class _FakeSession:
    """按目标 URL 精确路由 GET；未登记目标抛 KeyError（模拟传输故障）。"""

    def __init__(self) -> None:
        self.routes: dict[str, _FakeResponse] = {}
        self.calls: list[tuple[str, dict]] = []

    def get(self, target: str, **kwargs) -> _FakeResponse:
        self.calls.append((target, kwargs))
        return self.routes[target]


@pytest.fixture
def fake_aiohttp(monkeypatch: pytest.MonkeyPatch) -> _FakeSession:
    session = _FakeSession()

    class _ClientSession:
        async def __aenter__(self) -> _FakeSession:
            return session

        async def __aexit__(self, *_exc) -> None:
            return None

    monkeypatch.setattr(deploy.aiohttp, "ClientSession", lambda *args, **kwargs: _ClientSession())
    return session


@pytest.mark.asyncio
async def test_resolve_builds_latest_download_url(fake_aiohttp: _FakeSession) -> None:
    mirror = "https://github.com/astral-sh/python-build-standalone"
    sums_url = f"{mirror}/releases/latest/download/sha256sums"
    fake_aiohttp.routes[sums_url] = _FakeResponse(_SUMS_BODY)

    asset = await resolve_python_asset(mirror, "3.12", "linux", "amd64", {})

    # download_url 同样走 releases/latest/download/<文件名>，GitHub 302 到真实 tag。
    assert asset["download_url"] == (
        f"{mirror}/releases/latest/download/"
        "cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only.tar.gz"
    )
    assert asset["sha256"] == "6a79e922e50006b601f29e688407659da1c2b86ebcd4e9c7254cf234be8b89de"


@pytest.mark.asyncio
async def test_resolve_routes_through_proxy_like_archive_download(
    fake_aiohttp: _FakeSession,
) -> None:
    mirror = "https://github.com/astral-sh/python-build-standalone"
    sums_url = f"{mirror}/releases/latest/download/sha256sums"
    fake_aiohttp.routes[sums_url] = _FakeResponse(_SUMS_BODY)

    await resolve_python_asset(
        mirror, "3.12", "linux", "amd64",
        {"proxy_mode": "network", "proxy_url": "http://127.0.0.1:7890"},
    )
    target, kwargs = fake_aiohttp.calls[-1]
    assert target == sums_url
    assert kwargs.get("proxy") == "http://127.0.0.1:7890"

    prefixed = "https://gh.example.com/" + sums_url
    fake_aiohttp.routes[prefixed] = _FakeResponse(_SUMS_BODY)
    await resolve_python_asset(
        mirror, "3.12", "linux", "amd64",
        {"proxy_mode": "url_prefix", "proxy_url_prefix": "https://gh.example.com/"},
    )
    assert fake_aiohttp.calls[-1][0] == prefixed


@pytest.mark.asyncio
async def test_resolve_http_failure_mentions_mirror_config(fake_aiohttp: _FakeSession) -> None:
    mirror = "https://github.com/astral-sh/python-build-standalone"
    fake_aiohttp.routes[
        f"{mirror}/releases/latest/download/sha256sums"
    ] = _FakeResponse("", status=404)
    with pytest.raises(LubricantAssetError) as excinfo:
        await resolve_python_asset(mirror, "3.12", "linux", "amd64", {})
    assert "404" in str(excinfo.value)
    assert "AI_LUBRICANT_PYTHON_MIRROR" in str(excinfo.value)


@pytest.mark.asyncio
async def test_resolve_transport_failure_is_actionable(fake_aiohttp: _FakeSession) -> None:
    with pytest.raises(LubricantAssetError) as excinfo:
        await resolve_python_asset(
            "https://github.com/astral-sh/python-build-standalone",
            "3.12", "linux", "amd64", {},
        )
    assert "sha256sums" in str(excinfo.value)


# ── 2) 清单完整性 ───────────────────────────────────────────────────────────

def test_manifest_sources_exist_in_repo() -> None:
    root = deploy.repo_root()
    for src_rel, dest_rel in MANIFEST_FILES:
        assert (root / src_rel).is_file(), f"清单源文件缺失：{src_rel}"


def test_manifest_dest_paths_are_upload_safe() -> None:
    for _src, dest in MANIFEST_FILES:
        assert not dest.startswith(("/", "\\")), dest
        assert ".." not in Path(dest).parts, dest


def test_requirements_text_is_wellformed() -> None:
    text = build_requirements_text()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert lines, "requirements 不能为空"
    for line in lines:
        assert all(c.isalnum() or c in "[]_.=~-!" for c in line), line


def test_third_party_imports_covered_by_requirements() -> None:
    """闭包内每个第三方顶层 import 必须被 requirements 覆盖或在白名单。

    白名单只收「节点上永不触发（或有守卫降级）」的惰性 import，逐项核实过：
    - asyncpg：db.py 函数内才 import，lubricant 服务不连库；
    - rd：config_store 的 redis 垫片，try/except 守卫，缺失即禁用缓存；
    - json_repair：tool_utils 顶部 try/except，缺失走正则降级；
    - tiktoken / tokenizers：usage_utils 函数内 + ImportError 分支回退估算；
    - attachment_store：context_manager/tools 里 try/except 或工具错误返回，
      依赖 DB 模型链，不值得为节点拖进来（模型误调附件工具得到明确报错）；
    - main：GatewayLLMBridge 的同进程网关回落（llm_bridge 三个函数内
      import main）——节点部署约定走 HTTP 桥（spec.llm / LUBRICANT_GATEWAY_URL），
      永不触达；本清单装不了 main（会拖全仓）；
    - runtime_sync / rate_limiter / limit_policy_store / request_payload_store /
      mcp_builtin：服务端网关派发/限流策略层，只在 providers.* 方法体内触发，
      lubricant 的 agent_loop + HTTP 桥运行路径不调用（grep 过 llm_bridge/
      agent_loop/tools/context_manager 零引用）。
    新增真依赖请加进 _REQUIREMENTS_LINES 而不是白名单。
    """
    repo_local = {
        "agent_service_v2", "providers", "limits",
        "message_utils", "usage_utils", "tool_utils", "channel", "config",
        "db", "config_store", "model_catalog", "project_paths", "bootstrap_config",
        # user_platform：server/db.py 函数体内惰性 import（agent_git 表迁移助手），
        # 只在主服务进程触达；节点闭包无 agents 表迁移路径，永不调用。仓库本地
        # 包，不是第三方依赖（不进 requirements）。
        "user_platform",
    }
    requirements_map = {
        "fastapi": "fastapi",
        "aiohttp": "aiohttp",
        "loguru": "loguru",
        "uvicorn": "uvicorn[standard]",
        "python_multipart": "python-multipart",
        "multipart": "python-multipart",
    }
    whitelist = {
        "asyncpg", "rd", "json_repair", "tiktoken", "tokenizers",
        "attachment_store", "main", "runtime_sync", "rate_limiter",
        "limit_policy_store", "request_payload_store", "mcp_builtin",
    }
    third_party: set[str] = set()
    for src_rel, _dest in MANIFEST_FILES:
        tree = ast.parse((deploy.repo_root() / src_rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names or top in repo_local:
                    continue
                third_party.add(top)
    uncovered = third_party - set(requirements_map) - whitelist
    assert not uncovered, f"闭包引入了 requirements 未覆盖的第三方依赖：{sorted(uncovered)}"
    # 反向对账：映射里的每一项都要真的出现在 requirements 文本里。
    text = build_requirements_text()
    for pkg in set(requirements_map.values()):
        assert pkg.split("[")[0] in text.lower(), f"requirements 缺少 {pkg}"


# ── 命令构造（发给 HostExec 的字符串） ───────────────────────────────────────

def test_join_remote_respects_platform_separator() -> None:
    assert deploy._join_remote("/data/work", "services", "lubricant", is_windows=False) == \
        "/data/work/services/lubricant"
    assert deploy._join_remote("D:\\data\\work", "services", "lubricant", is_windows=True) == \
        "D:\\data\\work\\services\\lubricant"


def test_probe_verdict_classification() -> None:
    assert deploy._probe_verdict('LUBPROBE 200 {"ok":true}') == "ours"
    assert deploy._probe_verdict("LUBPROBE 200 {\"hello\":1}") == "busy"
    assert deploy._probe_verdict(
        "LUBPROBE_ERR URLError <urlopen error [WinError 10061] 由于目标计算机积极拒绝，无法连接。>"
    ) == "down"
    assert deploy._probe_verdict("LUBPROBE_ERR TimeoutError timed out") == "busy"
    assert deploy._probe_verdict("no probe ran here") == "unknown"


def test_start_command_carries_module_and_port() -> None:
    unix = deploy._start_command("/data/work/services/lubricant",
                                 "/data/work/services/lubricant/venv/bin/python", is_windows=False)
    assert "-m agent_service_v2.lubricant_service" in unix
    assert "LUBRICANT_PORT=8877" in unix
    assert "PYTHONPATH=/data/work/services/lubricant/server" in unix
    assert "LUBPID" in unix
    win = deploy._start_command("D:\\work\\services\\lubricant",
                                "D:\\work\\services\\lubricant\\venv\\Scripts\\python.exe",
                                is_windows=True)
    # Windows 侧走 WMI Create（EncodedCommand）：解码后断言关键片段，并校验
    # 该 PowerShell 文本可被 scriptblock 编译（语法级证明，不真正执行）。
    encoded = win.rsplit(" ", 1)[-1]
    body = base64.b64decode(encoded).decode("utf-16le")
    assert "Invoke-CimMethod" in body
    assert "Win32_Process" in body
    assert "agent_service_v2.lubricant_service" in body
    assert "8877" in body
    assert "D:\\work\\services\\lubricant\\server" in body
    assert 'start "" /b' in body  # cmd 后台启动 + 日志重定向
    check = subprocess.run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
         "[void][scriptblock]::Create([Console]::In.ReadToEnd());Write-Output SYNTAX_OK"],
        input=body, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert "SYNTAX_OK" in (check.stdout or ""), check.stderr


def test_pip_command_injects_mirror_and_proxy_env() -> None:
    unix_plain = deploy._pip_install_command(
        "/srv/venv/bin/python", "/srv/requirements.txt", is_windows=False,
        pip_mirror="", proxy_url="",
    )
    assert "-m pip install" in unix_plain and "-i " not in unix_plain
    # 弱网抗瞬断：超时/重试参数恒在（默认 15s/5 次在弱网节点上太脆）。
    assert "--timeout 30" in unix_plain and "--retries 10" in unix_plain
    unix_full = deploy._pip_install_command(
        "/srv/venv/bin/python", "/srv/requirements.txt", is_windows=False,
        pip_mirror="https://pypi.tuna.tsinghua.edu.cn/simple", proxy_url="http://10.0.0.2:7890",
    )
    assert "-i https://pypi.tuna.tsinghua.edu.cn/simple" in unix_full
    assert "HTTPS_PROXY=http://10.0.0.2:7890" in unix_full


def test_python_exec_command_unix_really_runs_script() -> None:
    """unix 分支曾把 b64 裸串直接当 ``python -c`` 的代码传下去——必 SyntaxError，
    探针 stdout 恒空（2026-11-10 macOS 真机：部署永远误报「依赖缺失」，health
    探针同病）。行为级锁定：拆出真实 argv 交给本机解释器执行，必须出哨兵行。"""
    b64 = deploy._py_b64("print('SENTINEL_OK')")
    cmd = deploy._python_exec_command(sys.executable, b64, is_windows=False)
    out = subprocess.run(
        shlex.split(cmd), capture_output=True, text=True, timeout=60,
        encoding="utf-8", errors="replace",
    )
    assert "SENTINEL_OK" in (out.stdout or ""), (out.stdout, out.stderr)


# ── 服务编排接线（nodes_service → deploy） ───────────────────────────────────

class _FakeClient:
    """替身节点客户端：list_nodes / install_host_tool / refresh_node_labels。"""

    def __init__(self, node: dict, labels: dict) -> None:
        self.node = node
        self.labels = labels
        self.install_calls: list[tuple[str, str, dict]] = []

    async def list_nodes(self, status: str | None = None) -> list[dict]:
        return [self.node]

    async def install_host_tool(self, node_id: str, tool: str, *, target: dict | None = None) -> dict:
        self.install_calls.append((node_id, tool, dict(target or {})))
        return {"node_id": node_id, "tool": tool, "target_version": str((target or {}).get("target_version") or "")}

    async def refresh_node_labels(self, node_id: str) -> dict:
        return {"node_id": node_id, "labels": self.labels}

    async def unregister_editor_version(self, node_id: str, editor: str) -> dict:
        return {"node_id": node_id, "editor": editor}


def _fake_node() -> dict:
    return {
        "node_id": "node-1",
        "capabilities": {"os": "linux", "arch": "amd64", "work_root": "/data/work"},
        "proxy_config_id": "",
    }


@pytest.mark.asyncio
async def test_install_host_tool_python_resolves_asset_and_refreshes_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(_fake_node(), {"managed_python_path": "/opt/py/bin/python3", "python_version": "Python 3.12.16"})
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    captured: list[tuple[str, str, str, str, dict]] = []

    async def fake_resolve(mirror, version, os_name, arch, proxy_fields=None):
        captured.append((mirror, version, os_name, arch, dict(proxy_fields or {})))
        return {"download_url": f"{mirror}/releases/latest/download/c.tar.gz", "sha256": "ab" * 32}

    monkeypatch.setattr(deploy, "resolve_python_asset", fake_resolve)

    result = await nodes_service.install_host_tool("node-1", "python")

    assert client.install_calls[0][1] == "python"
    target = client.install_calls[0][2]
    assert target["download_url"].endswith("/releases/latest/download/c.tar.gz")
    assert target["sha256"] == "ab" * 32
    assert target["target_version"] == "3.12"  # 配置默认分支号
    # 解析走的是配置的镜像与节点 os/arch。
    assert captured[0][1] == "3.12" and captured[0][2] == "linux" and captured[0][3] == "amd64"
    # ack 之后必须当次刷新标签：managed_python_path 是后续编排的输入。
    assert result["python_path"] == "/opt/py/bin/python3"
    assert result["python_version"] == "Python 3.12.16"


@pytest.mark.asyncio
async def test_install_host_tool_python_asset_error_maps_to_invalid_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(_fake_node(), {})
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)

    async def failing_resolve(*_args, **_kwargs):
        raise LubricantAssetError("清单里没有该平台归档")

    monkeypatch.setattr(deploy, "resolve_python_asset", failing_resolve)

    with pytest.raises(NodesServiceError) as excinfo:
        await nodes_service.install_host_tool("node-1", "python")
    assert excinfo.value.reason == "invalid_argument"
    assert client.install_calls == []  # 解析失败不向节点派发


@pytest.mark.asyncio
async def test_manage_editor_lubricant_routes_to_deploy(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[tuple[str, bool]] = []

    async def fake_deploy(node_id, *, proxy_config_id="", force=False):
        called.append((node_id, force))
        return {"node_id": node_id, "editor": "lubricant", "action": "install", "version": "ok"}

    monkeypatch.setattr(deploy, "deploy_lubricant_runtime", fake_deploy)

    result = await nodes_service.manage_editor("node-9", "lubricant", "install")
    assert result["editor"] == "lubricant"
    # install 幂等短路（force=False）；upgrade 强制重部署（force=True）——
    # 服务文件更新后只有重启节点侧服务才生效。
    await nodes_service.manage_editor("node-9", "lubricant", "upgrade")
    assert called == [("node-9", False), ("node-9", True)]


@pytest.mark.asyncio
async def test_manage_editor_real_editor_still_uses_manage_editor_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """既有编辑器安装行为一行不动：claude 仍走 ManageEditor 帧，不进部署编排；
    国内镜像模式时命令携带服务端下发的 registry（节点不再依赖安装时烘焙的
    NPM_CONFIG_REGISTRY）。"""
    calls: list[tuple[str, str, str, str]] = []

    class _EditorClient(_FakeClient):
        async def manage_editor(
            self, node_id: str, editor: str, action: str, registry: str = ""
        ) -> dict:
            calls.append((node_id, editor, action, registry))
            return {"node_id": node_id, "editor": editor, "action": action, "version": "1.0"}

    monkeypatch.setattr(
        "user_platform.nodes_service.get_local_node_client",
        lambda: _EditorClient(_fake_node(), {}),
    )
    async def _forbid_deploy(*_args, **_kwargs):
        raise AssertionError("普通编辑器不得进入 lubricant 部署编排")

    monkeypatch.setattr(deploy, "deploy_lubricant_runtime", _forbid_deploy)

    result = await nodes_service.manage_editor("node-1", "claude", "install")
    assert result["editor"] == "claude"
    # registry 取自 mirror_settings：cn 模式 = npmmirror，海外 = 空（不注入）。
    expected_registry = str(config.settings.mirror_settings().get("npm_registry") or "")
    assert calls == [("node-1", "claude", "install", expected_registry)]


# ── 路由层契约（前端拿到的形状与状态码） ─────────────────────────────────────

def _route_client():
    """只挂 team_router + 伪造登录用户的 TestClient（与 test_team_node_runtime_routes 同款）。"""
    import uuid as _uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from user_platform import routes_nodes
    from user_platform.deps import get_current_user
    from user_platform.models import User

    app = FastAPI()
    app.include_router(routes_nodes.team_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        id=_uuid.uuid4(), email="t@example.com", password_hash="x", role="user"
    )
    return TestClient(app), routes_nodes


def _fake_node_present(monkeypatch, routes_nodes, *, connected: bool = True) -> None:
    """让 start_editor_install 的在线预检通过（布局见 NodesService.start_editor_install）。"""

    async def fake_node(node_id):
        return {"node_id": node_id, "connected": connected, "role": "execution"}

    monkeypatch.setattr(routes_nodes.nodes_service, "get_node_if_exists", fake_node)


def test_team_route_lubricant_install_accepts_and_reports_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """异步受理契约：POST 立即返回 accepted；进度经 install-status 轮询，
    真实部署在后台任务跑（同步长请求会被网关掐断——2026-11 实测）。"""
    import time

    client, routes_nodes = _route_client()

    async def fake_can_use(user_id, node_id):
        return object()

    async def fake_deploy(node_id, *, proxy_config_id="", on_stage=None):
        if on_stage is not None:
            on_stage("python", "安装托管 Python", 5)
        return {
            "node_id": node_id, "editor": "lubricant", "action": "install",
            "version": "Python 3.12.16", "python_path": "/opt/py/bin/python3",
            "service_dir": "/data/work/services/lubricant", "already_running": False,
        }

    monkeypatch.setattr(routes_nodes.nodes_service, "user_can_use_node", fake_can_use)
    _fake_node_present(monkeypatch, routes_nodes)
    monkeypatch.setattr(deploy, "deploy_lubricant_runtime", fake_deploy)

    resp = client.post("/api/v1/teams/nodes/node-7/editors/lubricant/install")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["accepted"] is True
    assert body["editor"] == "lubricant"

    # 后台任务在同一事件循环上执行；短暂轮询直到终态。
    status: dict = {}
    for _ in range(50):
        status = client.get(
            "/api/v1/teams/nodes/node-7/editors/lubricant/install-status"
        ).json()
        if status.get("status") in ("completed", "failed"):
            break
        time.sleep(0.02)
    assert status.get("status") == "completed", status
    assert status.get("version") == "Python 3.12.16"


def test_team_route_lubricant_install_failure_lands_in_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署失败不再是 POST 的 412：受理成功，失败原因折进进度快照（前端看得到）。"""
    import time

    client, routes_nodes = _route_client()

    async def fake_can_use(user_id, node_id):
        return object()

    async def deploy_busy(node_id, *, proxy_config_id="", on_stage=None):
        raise NodesServiceError("failed_precondition", "端口 8877 已被其它服务占用")

    monkeypatch.setattr(routes_nodes.nodes_service, "user_can_use_node", fake_can_use)
    _fake_node_present(monkeypatch, routes_nodes)
    monkeypatch.setattr(deploy, "deploy_lubricant_runtime", deploy_busy)

    resp = client.post("/api/v1/teams/nodes/node-7/editors/lubricant/install")
    assert resp.status_code == 200, resp.text
    assert resp.json()["accepted"] is True

    status: dict = {}
    for _ in range(50):
        status = client.get(
            "/api/v1/teams/nodes/node-7/editors/lubricant/install-status"
        ).json()
        if status.get("status") in ("completed", "failed"):
            break
        time.sleep(0.02)
    assert status.get("status") == "failed", status
    assert "8877" in status.get("error", "")


def test_team_route_lubricant_install_permission_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    client, routes_nodes = _route_client()

    async def no_permission(user_id, node_id):
        return None

    monkeypatch.setattr(routes_nodes.nodes_service, "user_can_use_node", no_permission)
    resp = client.post("/api/v1/teams/nodes/node-7/editors/lubricant/install")
    assert resp.status_code == 403


def test_admin_route_lubricant_install_delegates_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """管理端安装路由没有编辑器白名单：lubricant 走异步受理（后台部署编排）。"""
    import uuid as _uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from user_platform import routes_nodes
    from user_platform.models import User

    app = FastAPI()
    app.include_router(routes_nodes.admin_router)

    async def _admin() -> User:
        return User(id=_uuid.uuid4(), email="a@example.com", password_hash="x", role="admin")

    app.dependency_overrides[routes_nodes._require_admin] = _admin
    client = TestClient(app)
    seen: list[tuple[str, str]] = []

    async def fake_start(node_id, editor):
        seen.append((node_id, editor))
        return {"node_id": node_id, "editor": editor, "accepted": True}

    monkeypatch.setattr(routes_nodes.nodes_service, "start_editor_install", fake_start)
    resp = client.post("/api/v1/admin/nodes/node-3/editors/lubricant/install")
    assert resp.status_code == 200, resp.text
    assert resp.json()["accepted"] is True
    assert seen == [("node-3", "lubricant")]


# ── 编排状态机（脚本化假节点：按命令内容回执） ────────────────────────────────

class _ScriptedNodeClient:
    """按 HostExec 命令内容分发的假节点；上传/安装/刷新全部记账。

    命令里嵌的是 base64 载荷（探测/依赖检测），用 deploy 模块的同一常量匹配；
    shell 命令按关键子串匹配（mkdir/-m venv/pip install/-m agent_service_v2…）。
    """

    def __init__(
        self,
        node: dict,
        *,
        labels: dict,
        existing_paths: set[str],
        probe_script: str = "down",
        deps: str = "missing",
    ) -> None:
        self.node = node
        self.labels = labels
        self.existing = set(existing_paths)
        self._probe_script = probe_script
        self._deps = deps
        self.commands: list[str] = []
        self.uploads: list[str] = []
        self.installs: list[tuple[str, dict]] = []
        self._started = False

    async def list_nodes(self, status: str | None = None) -> list[dict]:
        return [self.node]

    async def install_host_tool(self, node_id: str, tool: str, *, target: dict | None = None) -> dict:
        self.installs.append((tool, dict(target or {})))
        return {"node_id": node_id, "tool": tool}

    async def refresh_node_labels(self, node_id: str) -> dict:
        return {"node_id": node_id, "labels": self.labels}

    async def upload_file(self, node_id: str, path: str, data: bytes, *, overwrite: bool = False) -> dict:
        self.uploads.append(path)
        self.existing.add(path)
        return {"ok": True, "bytes_written": len(data), "path": path, "error": ""}

    async def host_exec(self, node_id: str, command: str, *, cwd: str = "", timeout_ms: int = 0,
                        max_output_bytes: int = 0) -> dict:
        self.commands.append(command)
        reply = {"stdout": "", "stderr": "", "exitCode": 0}
        if deploy._PROBE_B64 in command:
            if self._probe_script == "down":
                reply["stdout"] = "LUBPROBE_ERR ConnectionRefusedError refused"
            elif self._probe_script == "ours":
                reply["stdout"] = 'LUBPROBE 200 {"ok":true}'
            elif self._probe_script == "busy":
                reply["stdout"] = 'LUBPROBE 200 {"unrelated":1}'
            # 启动成功后模拟服务就绪（步骤 7 的下一次探测）。
            if self._started:
                reply["stdout"] = 'LUBPROBE 200 {"ok":true}'
            return reply
        if deploy._DEPS_SCRIPT_B64 in command:
            reply["stdout"] = "DEPS_OK" if self._deps == "ok" else "DEPS_MISSING fastapi"
            if "pip install" in " ".join(self.commands):
                reply["stdout"] = "DEPS_OK"
            return reply
        if "mkdir -p" in command:
            reply["stdout"] = "MKDIR_OK"
            return reply
        if "[ -e" in command:
            path = command.split("[ -e ", 1)[1].split(" ]")[0].strip("'")
            reply["stdout"] = "EXIST_OK" if path in self.existing else "EXIST_NO"
            return reply
        if "-m venv" in command:
            self.existing.add(deploy._venv_python_path(self.service_dir, is_windows=False))
            reply["stdout"] = "VENV_OK"
            return reply
        if "pip install" in command:
            self._deps = "ok"
            reply["stdout"] = "Successfully installed fastapi-0.115.0"
            return reply
        if "-m agent_service_v2.lubricant_service" in command:
            self._started = True
            reply["stdout"] = "LUBPID 4242"
            return reply
        if "tail -n 40" in command:
            reply["stdout"] = "uvicorn bind failed: address already in use"
            return reply
        return reply

    @property
    def service_dir(self) -> str:
        return deploy._join_remote(self.node["capabilities"]["work_root"], "services", "lubricant", is_windows=False)


def _deploy_node(**caps: dict) -> dict:
    base = {"os": "linux", "arch": "amd64", "work_root": "/data/work"}
    base.update(caps)
    return {"node_id": "node-1", "capabilities": base, "proxy_config_id": ""}


@pytest.mark.asyncio
async def test_deploy_fresh_node_full_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    """全新节点：装 Python → 传 34 个文件 → venv → pip → 启动 → 健康 200。"""
    monkeypatch.setattr(deploy, "_HEALTH_POLL_DELAYS_S", (0, 0))
    node = _deploy_node()  # 没有任何 python 标签
    client = _ScriptedNodeClient(node, labels={
        "managed_python_path": "/opt/py/bin/python3", "python_version": "Python 3.12.16",
    }, existing_paths=set())
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    async def fake_resolve(mirror, version, os_name, arch, proxy_fields=None):
        return {"download_url": f"{mirror}/releases/latest/download/c.tar.gz", "sha256": "cd" * 32}

    monkeypatch.setattr(deploy, "resolve_python_asset", fake_resolve)

    result = await deploy.deploy_lubricant_runtime("node-1")

    assert result["editor"] == "lubricant" and result["action"] == "install"
    assert result["already_running"] is False
    assert result["version"] == "Python 3.12.16"
    assert result["python_path"] == "/opt/py/bin/python3"
    assert [t for t, _ in client.installs] == ["python"]
    # 34 个上传 = 33 清单文件 + requirements.txt；路径都落在服务根下。
    assert len(client.uploads) == len(MANIFEST_FILES) + 1
    prefix = client.service_dir + "/"
    assert all(u.startswith(prefix) for u in client.uploads), client.uploads[:3]
    assert prefix + "server/message_utils.py" in client.uploads
    assert prefix + "requirements.txt" in client.uploads
    # 关键阶段命令都下过：mkdir / venv / pip / 启动。
    joined = "\n".join(client.commands)
    assert "mkdir -p" in joined and "-m venv" in joined and "pip install" in joined
    assert "-m agent_service_v2.lubricant_service" in joined


@pytest.mark.asyncio
async def test_deploy_already_running_returns_early(monkeypatch: pytest.MonkeyPatch) -> None:
    """幂等：healthz 已 200（本服务）→ 不上传、不装、不启动，直接「已在运行」。"""
    node = _deploy_node(managed_python_path="/opt/py/bin/python3", python_version="Python 3.12.16")
    client = _ScriptedNodeClient(node, labels={}, existing_paths={"/opt/py/bin/python3"}, probe_script="ours")
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    result = await deploy.deploy_lubricant_runtime("node-1")

    assert result["already_running"] is True
    assert result["version"] == "Python 3.12.16"
    assert client.uploads == [] and client.installs == []


@pytest.mark.asyncio
async def test_deploy_busy_port_raises_precondition(monkeypatch: pytest.MonkeyPatch) -> None:
    """端口被非本服务占用：预检即报 failed_precondition（路由映射 412），不做任何下发。"""
    node = _deploy_node(managed_python_path="/opt/py/bin/python3")
    client = _ScriptedNodeClient(node, labels={}, existing_paths={"/opt/py/bin/python3"}, probe_script="busy")
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    with pytest.raises(NodesServiceError) as excinfo:
        await deploy.deploy_lubricant_runtime("node-1")
    assert excinfo.value.reason == "failed_precondition"
    assert "8877" in str(excinfo.value)
    assert client.uploads == [] and client.installs == []


@pytest.mark.asyncio
async def test_deploy_stale_label_reinstalls_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """标签指向的解释器不在盘上（节点重装）：按未装处理，重装后再走全链。"""
    monkeypatch.setattr(deploy, "_HEALTH_POLL_DELAYS_S", (0, 0))
    node = _deploy_node(managed_python_path="/opt/py/bin/python3")
    client = _ScriptedNodeClient(node, labels={
        "managed_python_path": "/opt/py/bin/python3", "python_version": "Python 3.12.16",
    }, existing_paths=set())  # /opt/py/bin/python3 不存在 → EXIST_NO

    async def fake_resolve(mirror, version, os_name, arch, proxy_fields=None):
        return {"download_url": "https://m/releases/latest/download/c.tar.gz", "sha256": "cd" * 32}

    monkeypatch.setattr(deploy, "resolve_python_asset", fake_resolve)
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    result = await deploy.deploy_lubricant_runtime("node-1")

    assert [t for t, _ in client.installs] == ["python"]
    assert result["already_running"] is False


@pytest.mark.asyncio
async def test_deploy_pip_failure_carries_log_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """pip 装完依赖仍缺失：internal 错误 + 节点日志尾截回（不裸抛、不静默）。"""
    node = _deploy_node(managed_python_path="/opt/py/bin/python3")
    client = _ScriptedNodeClient(node, labels={}, existing_paths={"/opt/py/bin/python3"}, deps="missing")
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    async def pip_never_works(node_id: str, command: str, **_kw):
        reply = {"stdout": "", "stderr": "no matching distribution", "exitCode": 1}
        if deploy._DEPS_SCRIPT_B64 in command:
            reply["stdout"] = "DEPS_MISSING fastapi"
            return reply
        if "mkdir -p" in command:
            reply["stdout"] = "MKDIR_OK"
            return reply
        if "[ -e" in command:
            path = command.split("[ -e ", 1)[1].split(" ]")[0].strip("'")
            reply["stdout"] = "EXIST_OK" if path == "/opt/py/bin/python3" else "EXIST_NO"
            if path == "/opt/py/bin/python3":
                return reply
            return reply
        if "-m venv" in command:
            reply["stdout"] = "VENV_OK"
            return reply
        if "tail -n 40" in command:
            reply["stdout"] = "ERROR: Could not find a version that satisfies the requirement fastapi"
            return reply
        return reply

    monkeypatch.setattr(client, "host_exec", pip_never_works)

    with pytest.raises(NodesServiceError) as excinfo:
        await deploy.deploy_lubricant_runtime("node-1")
    assert excinfo.value.reason == "internal"
    assert "依赖" in str(excinfo.value)
    assert "Could not find a version" in str(excinfo.value)


@pytest.mark.asyncio
async def test_deploy_rejects_relative_work_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """work_root 是相对路径的节点：早报 failed_precondition，不派发任何帧。"""
    node = _deploy_node(work_root="./agent-compose-node", managed_python_path="/opt/py/bin/python3")
    client = _ScriptedNodeClient(node, labels={}, existing_paths={"/opt/py/bin/python3"})
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    with pytest.raises(NodesServiceError) as excinfo:
        await deploy.deploy_lubricant_runtime("node-1")
    assert excinfo.value.reason == "failed_precondition"
    assert "work_root" in str(excinfo.value)
    assert client.commands == [] and client.uploads == []


@pytest.mark.asyncio
async def test_deploy_rejects_missing_work_root(monkeypatch: pytest.MonkeyPatch) -> None:
    node = _deploy_node()
    node["capabilities"].pop("work_root")
    client = _ScriptedNodeClient(node, labels={}, existing_paths=set())
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "get_local_node_client", lambda: client)

    with pytest.raises(NodesServiceError) as excinfo:
        await deploy.deploy_lubricant_runtime("node-1")
    assert excinfo.value.reason == "failed_precondition"


def test_looks_absolute_per_platform() -> None:
    assert deploy._looks_absolute("/home/u/work", is_windows=False) is True
    assert deploy._looks_absolute("./work", is_windows=False) is False
    assert deploy._looks_absolute("D:\\work", is_windows=True) is True
    assert deploy._looks_absolute("D:/work", is_windows=True) is True
    assert deploy._looks_absolute("\\\\server\\share", is_windows=True) is False  # UNC 被上传层拒绝
    assert deploy._looks_absolute("work", is_windows=True) is False
    assert deploy._looks_absolute("/home/u/work", is_windows=True) is False  # 无盘符


# ── 3) smoke run：清单拷进临时目录真跑服务 ───────────────────────────────────

def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _materialize_service_tree(root: Path) -> None:
    for src_rel, dest_rel in MANIFEST_FILES:
        dest = root / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(deploy.repo_root() / src_rel, dest)
    (root / "requirements.txt").write_text(build_requirements_text(), encoding="utf-8")


def test_smoke_manifest_runs_real_service_and_speaks_protocol(tmp_path: Path) -> None:
    """行为证据：只拷清单内的文件，服务必须能起、能应、能按 NDJSON 收口。

    这条跑的是「部署到节点后的同一布局」（服务根 + server/ 顶层模块 +
    PYTHONPATH），进程用 `-m agent_service_v2.lubricant_service` 拉起——与
    _start_command 生成的远端命令一字不差地同构。
    """
    service_root = tmp_path / "services" / "lubricant"
    service_root.mkdir(parents=True)
    _materialize_service_tree(service_root)

    port = _free_port()
    env = dict(os.environ)
    env["LUBRICANT_FAKE_LLM"] = "1"
    env["LUBRICANT_PORT"] = str(port)
    env["PYTHONPATH"] = str(service_root / "server")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_service_v2.lubricant_service"],
        cwd=str(service_root), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        healthz_ok = False
        for _ in range(60):
            time.sleep(0.5)
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                    assert resp.status == 200
                    assert json.loads(resp.read().decode()) == {"ok": True}
                    healthz_ok = True
                    break
            except Exception:  # noqa: BLE001 - 还没起好，继续等
                continue
        assert healthz_ok, (
            "服务未在预期时间内就绪——多半是清单漏了文件；进程输出：\n"
            + (proc.stdout.read() if proc.stdout else "")[-2000:]
        )

        body = json.dumps({"runId": "smoke-manifest", "prompt": "hello", "max_turns": 3}).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/lubricant/run",
            data=body, headers={"Content-Type": "application/json"},
        )
        frames = []
        with urllib.request.urlopen(request, timeout=90) as resp:
            for line in resp:
                line = line.strip()
                if line:
                    frames.append(json.loads(line))

        # NDJSON 契约：item 帧顺序发出，末行 result 收口。
        types = [f.get("type") for f in frames]
        assert frames and types[-1] == "result", f"协议未以 result 收口：{types}"
        result = frames[-1]
        assert result.get("stopReason") == "completed"
        assert "FakeLLM" in str(result.get("finalText") or "")

        message_items = [
            f["item"] for f in frames
            if f.get("type") == "agent_event" and f.get("item", {}).get("type") == "agent_message"
        ]
        tool_items = [
            f["item"] for f in frames
            if f.get("type") == "agent_event" and f.get("item", {}).get("type") == "tool_call"
        ]
        assert message_items, "没有 agent_message 帧（桩桥第二轮文本没映射出来）"
        assert tool_items, "没有 tool_call 帧（桩桥第一轮 no_tool 没映射出来）"
        assert any(f.get("type") == "usage_update" for f in frames), "缺 usage_update 帧"
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=10)
        except Exception:  # noqa: BLE001
            proc.kill()
            proc.communicate(timeout=10)


@pytest.mark.asyncio
async def test_manage_editor_lubricant_uninstall_routes_to_uninstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """manage_editor(uninstall) 对 lubricant 分流到卸载编排（不走部署）。"""
    called: list[str] = []

    async def fake_uninstall(node_id):
        called.append(node_id)
        return {"node_id": node_id, "editor": "lubricant", "action": "uninstall", "version": ""}

    monkeypatch.setattr(deploy, "uninstall_lubricant_runtime", fake_uninstall)

    result = await nodes_service.manage_editor("node-9", "lubricant", "uninstall")
    assert result["action"] == "uninstall"
    assert called == ["node-9"]


@pytest.mark.asyncio
async def test_uninstall_lubricant_runtime_stops_deletes_and_unregisters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """卸载编排行为：停服 → 删目录 → 清台账，三步哨兵齐全才算成功。"""
    client = _FakeClient(_fake_node(), {})
    commands: list[str] = []

    async def fake_exec(cl, node_id, command, *, timeout_ms, max_output_bytes=262_144):
        commands.append(command)
        if "lsof" in command or "Get-NetTCPConnection" in command:
            return {"stdout": "LUBSTOP_DONE"}
        if "rm -rf" in command or "Remove-Item" in command:
            return {"stdout": "LUBDELETE_DONE"}
        return {"stdout": ""}

    monkeypatch.setattr("user_platform.lubricant_runtime_deploy.get_local_node_client", lambda: client)
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "_exec_host", fake_exec)
    unregistered: list[tuple[str, str]] = []

    async def fake_unregister(node_id, editor):
        unregistered.append((node_id, editor))
        return {"node_id": node_id, "editor": editor}

    monkeypatch.setattr(client, "unregister_editor_version", fake_unregister)

    result = await deploy.uninstall_lubricant_runtime("node-1")
    assert result["action"] == "uninstall"
    assert result["service_dir"].endswith("services/lubricant")
    # 三步齐全：停服命令 + 删目录命令 + 台账清理。
    assert any("lsof" in c or "Get-NetTCPConnection" in c for c in commands)
    assert any("rm -rf" in c for c in commands)
    assert unregistered == [("node-1", "lubricant")]


@pytest.mark.asyncio
async def test_uninstall_lubricant_runtime_fails_when_stop_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停服哨兵缺席 = 失败（不删目录、不清台账——半拆状态比不拆更难排查）。"""
    client = _FakeClient(_fake_node(), {})

    async def fake_exec(cl, node_id, command, *, timeout_ms, max_output_bytes=262_144):
        return {"stdout": "", "stderr": "kill failed"}

    monkeypatch.setattr("user_platform.lubricant_runtime_deploy.get_local_node_client", lambda: client)
    monkeypatch.setattr("user_platform.nodes_service.get_local_node_client", lambda: client)
    monkeypatch.setattr(deploy, "_exec_host", fake_exec)

    with pytest.raises(NodesServiceError) as excinfo:
        await deploy.uninstall_lubricant_runtime("node-1")
    assert "停止内置运行时服务失败" in str(excinfo.value)
