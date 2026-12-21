"""内置运行时（lubricant 服务）部署到节点的编排。

「安装编辑器」入口对 ``editor == "lubricant"`` 的分支落到这里：不是装一个 CLI，
而是在节点宿主上布置一套**自管**的 Python + 常驻 FastAPI 服务
（``agent_service_v2/lubricant_service.py``，/healthz、/lubricant/run、
/lubricant/cancel，读 LUBRICANT_PORT，默认 8877）。与节点侧 runner 的
``start-lubricant-service.sh``（PATH 上找 python、前台跑、要求宿主已装依赖）
互补：这里是幂等编排——装托管 Python、venv、传服务文件、pip 装依赖、后台拉起、
健康确认，全程经控制面帧（InstallHostTool / HostFileUpload / HostExec）。

LLM 不在部署时配置：服务按 run 请求体 ``spec.llm`` 或环境变量取凭据（两种
模式见 lubricant_service._llm_settings），部署本身零凭据。

文件清单怎么定的：以「``import agent_service_v2.lubricant_service`` 能独立
成功」为准，用真实 import 追踪（sys.modules 差集 + ``-X importtime`` 树）
得到闭源闭包，并用 smoke run（拷进临时目录真跑、打 /healthz 与
/lubricant/run）验证没漏文件——见 tests/test_lubricant_runtime_deploy.py。
第三方依赖清单同样用「全新 venv 只装清单内依赖再跑 smoke」验证过。

服务目录布局刻意镜像仓库语义（而不是平铺）：``server/`` 起源的顶层模块
（message_utils / config / db …）放进 ``<服务根>/server/``，启动时把它塞进
PYTHONPATH —— 这样 ``project_paths`` 从自身位置推仓库根仍指向服务根，
``data/``、``.env`` 等资源定位与主仓一致。
"""
from __future__ import annotations

import asyncio
import base64
import re
import shlex
from pathlib import Path
from typing import Any, Callable

from .install_progress import (
    STAGE_DEPS,
    STAGE_HEALTH,
    STAGE_PYTHON,
    STAGE_QUEUED,
    STAGE_STARTING,
    STAGE_UPLOADING,
    STAGE_VENV,
)

import aiohttp
from loguru import logger

from . import config
from .node_client import RPCError, get_local_node_client
# nodes_service 只会在方法体内惰性 import 本模块（无模块级反向依赖），这里
# 顶层 import 它没有装载顺序问题，还能让编排/构造错误统一走 NodesServiceError。
from .nodes_service import NodesServiceError, nodes_service

# 服务固定回环端口：节点侧 runner（lubricant runner）按契约打 127.0.0.1:8877。
LUBRICANT_PORT = 8877

# 服务根 = <节点 work_root>/services/lubricant。work_root 是节点上报的能力标签
# （节点放会话工作区的地方），在其下开 services/ 不与 envs/（环境 HOME）混居；
# 路径全部经 HostFileUpload 的 validateUploadPath（绝对路径、禁穿越），从
# work_root 派生天然满足。
_SERVICE_DIR_PARTS = ("services", "lubricant")

# venv 内解释器相对路径（Windows venv 布局是 Scripts/，POSIX 是 bin/）。
_VENV_PYTHON_PARTS_UNIX = ("venv", "bin", "python")
_VENV_PYTHON_PARTS_WINDOWS = ("venv", "Scripts", "python.exe")

# pip 依赖检测要逐个 import 的模块 = requirements 清单一一对应
# （python-multipart 的模块名是 python_multipart；orjson/ujson 是 fastapi
# 内部 try-import 的软依赖，不装也能跑——全新 venv smoke 已验证）。
_DEPS_MODULES = ("fastapi", "uvicorn", "aiohttp", "loguru", "python_multipart")

# 与仓库根 requirements.txt 的对应行同版对齐：服务代码是主仓拷贝，依赖漂移
# 会让「主仓测过」和「节点上跑」出现两套行为。
_REQUIREMENTS_LINES = (
    "fastapi==0.115.0",
    "uvicorn[standard]==0.32.0",
    "aiohttp==3.11.10",
    "loguru~=0.7.3",
    "python-multipart==0.0.20",
)

# ── 服务文件清单 ────────────────────────────────────────────────────────────
# (仓库内源路径, 服务目录内目标路径)。目标路径按仓库原布局落位；server/ 起源
# 的模块保持 server/ 前缀（见模块 docstring「为什么放 server/ 子目录」）。
MANIFEST_FILES: tuple[tuple[str, str], ...] = (
    # agent_service_v2 闭包（import 追踪得出）：lubricant_service 直接依赖
    # agent_loop/config/llm_bridge/tools；agent_loop 再拉 context_manager/
    # hooks/repeat_guard，tools 拉 jobs/tool_spill；mcp_http_client 是润滑服务
    # MCP 真挂载（节点侧 HTTP/SSE 客户端）的依赖——注意是 mcp_http_client，
    # 不是 mcp_client（后者是服务端进程内直调网关的实现，节点上没有
    # mcp_runtime/mcp_plugin_store，不能下发）。
    *(
        (f"agent_service_v2/{name}", f"agent_service_v2/{name}")
        for name in (
            "__init__.py", "agent_loop.py", "config.py", "context_manager.py",
            "hooks.py", "repeat_guard.py", "llm_bridge.py", "tools.py",
            "jobs.py", "tool_spill.py", "lubricant_service.py", "mcp_http_client.py",
        )
    ),
    # providers 包：llm_bridge → providers.base；providers/__init__ 恒拉
    # custom/edgeone_ai（顶层 import），custom 再拉 gemini_proto/
    # stream_protocol_sniff/client_instructions。
    *(
        (f"providers/{name}", f"providers/{name}")
        for name in (
            "__init__.py", "base.py", "client_instructions.py", "custom.py",
            "edgeone_ai.py", "gemini_proto.py", "stream_protocol_sniff.py",
        )
    ),
    # limits 包：providers.base → limits（限流状态），__init__ 拉
    # manager/provider_state/rules，manager 拉 backend。
    *(
        (f"limits/{name}", f"limits/{name}")
        for name in ("__init__.py", "backend.py", "manager.py", "provider_state.py", "rules.py")
    ),
    # server/ 起源的顶层模块：llm_bridge/providers.base 顶层 import
    # message_utils/usage_utils/tool_utils/channel；providers.custom 顶层
    # import config（server/config.py）→ config 拉 db/config_store/
    # model_catalog/bootstrap_config；usage_utils 拉 project_paths。
    *(
        (f"server/{name}", f"server/{name}")
        for name in (
            "bootstrap_config.py", "channel.py", "config.py", "config_store.py",
            "db.py", "message_utils.py", "model_catalog.py", "project_paths.py",
            "tool_utils.py", "usage_utils.py",
        )
    ),
)

# HostFileUpload 单文件上限（与 node_client.client._MAX_UPLOAD_TOTAL_BYTES、
# 节点 host_file_upload.go 的 maxUploadTotalBytes 三方一致）。
_MAX_UPLOAD_TOTAL_BYTES = 10 * 1024 * 1024

# host_exec 各阶段的预算：节点硬顶 10 分钟（NODE_HOST_EXEC_MAX_TIMEOUT_MS），
# pip 拉全量依赖给到 9 分钟，其余都是秒级动作。
_TIMEOUT_VENV_MS = 3 * 60 * 1000
_TIMEOUT_PIP_MS = 9 * 60 * 1000
_TIMEOUT_PROBE_MS = 20_000
_TIMEOUT_START_MS = 30_000

# 健康确认轮询：uvicorn 冷启动（venv 首次 import fastapi/agent 闭包）实测 1~2s，
# 稀疏部署的慢盘给到 ~20s 总预算；每轮 HostExec 探针自身也有 20s 预算，逐轮
# 递增间隔（0.5s×3 → 2s×3 → 4s×3）免得在已经起来的情况下多等。
_HEALTH_POLL_DELAYS_S = (0.5, 0.5, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 4.0)


class LubricantAssetError(Exception):
    """Python 发行版资产解析失败。消息面向操作者（镜像配置/代理引导）。"""


# ── 本地源文件 ──────────────────────────────────────────────────────────────

def repo_root() -> Path:
    """user_platform/ 的上一级即仓库根（与部署清单的源路径口径一致）。"""
    return Path(__file__).resolve().parent.parent


def build_requirements_text() -> str:
    """下发到节点的 requirements.txt 内容（部署第 5 步 pip install 的输入）。"""
    return "\n".join(_REQUIREMENTS_LINES) + "\n"


def read_manifest_file(repo_rel: str) -> bytes:
    """读清单内一个源文件（服务端本地）。"""
    return (repo_root() / repo_rel).read_bytes()


# ── Python 发行版资产解析（python-build-standalone） ────────────────────────

# 默认镜像 = python-build-standalone 的 GitHub releases 基址；latest release 的
# sha256sums 是权威清单（一个 release 携带 3.11~3.15 全分支 × 全平台资产），
# 与 Node.js 安装先拉 SHASUMS256.txt 再选归档是同一条「凭真实清单不凭命名
# 规则拼 URL」的纪律。归档下载 URL 用 releases/latest/download/<文件名>——
# GitHub 会 302 到真实 tag 的对象存储，节点下载器跟随重定向即可。
_DEFAULT_PYTHON_MIRROR = "https://github.com/astral-sh/python-build-standalone"


def python_triple_for(os_name: str, arch: str) -> str:
    """节点上报的 os/arch（Go GOOS/GOARCH）→ python-build-standalone 目标三元组。

    与 resolve_nodejs_asset 的平台映射同思路：节点报的是 Go 词表（amd64），
    发行资产用的是各平台自己的命名，直接拼必 404。
    """
    os_key = str(os_name or "").strip().lower()
    arch_key = str(arch or "").strip().lower()
    table = {
        ("windows", "amd64"): "x86_64-pc-windows-msvc",
        ("windows", "386"): "i686-pc-windows-msvc",
        ("windows", "arm64"): "aarch64-pc-windows-msvc",
        ("linux", "amd64"): "x86_64-unknown-linux-gnu",
        ("linux", "arm64"): "aarch64-unknown-linux-gnu",
        ("linux", "arm"): "armv7-unknown-linux-gnueabihf",
        ("darwin", "amd64"): "x86_64-apple-darwin",
        ("darwin", "arm64"): "aarch64-apple-darwin",
    }
    triple = table.get((os_key, arch_key))
    if not triple:
        raise LubricantAssetError(
            f"不支持在 {os_name}/{arch} 节点上安装托管 Python"
            f"（支持：windows/linux/darwin × amd64/arm64/arm/386）"
        )
    return triple


def select_python_asset(sums_text: str, version: str, triple: str) -> dict:
    """从 sha256sums 清单挑出目标归档（纯函数，清单文本作为 fixture 可单测）。

    选中的是 ``cpython-<version>[.<point>]+<build>-<triple>-install_only.tar.gz``
    里 point/build 最新的一个。``install_only`` 是免编译直用布局（解压即
    python.exe + stdlib）；``_stripped`` / ``freethreaded`` / ``debug-full`` /
    源码包等变体由精确后缀天然排除。version 传分支号（"3.12"）或精确版本
    （"3.12.16"）都行。
    """
    wanted = str(version or "").strip().lstrip("v").strip()
    triple = str(triple or "").strip()
    if not wanted or not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", wanted):
        raise LubricantAssetError(f"Python 版本配置无效：{version!r}（应为 3.12 这样的分支号）")
    if not triple:
        raise LubricantAssetError("无法识别节点平台三元组")
    ver_re = re.compile(
        rf"^cpython-{re.escape(wanted)}(?:\.(\d+))?\+"
        rf"(?P<build>\d{{8}})-{re.escape(triple)}-install_only\.tar\.gz$"
    )
    candidates: list[tuple[tuple[int, str], str, str]] = []
    for line in str(sums_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # 标准格式：<sha256>  <文件名>（两列、两个空格，与 SHASUMS256.txt 同构）。
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        sha256, filename = parts[0].lower(), parts[1].strip()
        match = ver_re.match(filename)
        if not match:
            continue
        point = match.group(1) or "0"
        candidates.append(
            (
                (int(point), match.group("build")),
                filename,
                sha256,
            )
        )
    if not candidates:
        raise LubricantAssetError(
            f"latest release 清单里没有 cpython {wanted} 的 {triple} install_only 归档；"
            f"请核对 AI_LUBRICANT_PYTHON_VERSION/MIRROR 配置"
        )
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, filename, sha256 = candidates[0]
    return {"filename": filename, "sha256": sha256}


async def resolve_python_asset(
    mirror: str,
    version: str,
    os_name: str,
    arch: str,
    proxy_fields: dict[str, Any] | None = None,
) -> dict[str, str]:
    """解析归档直链 + sha256：拉 latest 清单（经节点将用的同一条代理路线）。

    返回 ``{"download_url", "sha256"}``，形状与 resolve_nodejs_asset 一致，
    直接拼进 InstallHostTool 的 target 下发。
    """
    triple = python_triple_for(os_name, arch)
    base = str(mirror or _DEFAULT_PYTHON_MIRROR).strip().rstrip("/")
    if not base:
        raise LubricantAssetError("服务端未配置 Python 镜像（AI_LUBRICANT_PYTHON_MIRROR）")
    sums_url = f"{base}/releases/latest/download/sha256sums"

    # 代理三形态与 nodejs 归档解析同款：network=经代理拨出；url_prefix=前缀
    # 改写目标（GitHub 加速镜像）；direct/空=直连。
    fields = proxy_fields or {}
    mode = fields.get("proxy_mode") or ""
    target = sums_url
    request_kwargs: dict[str, Any] = {}
    # url_prefix 只在 base 还是 github 原站时叠加：默认 mirror 本身就是加速前缀
    # （https://gh-proxy.com/https://github.com/...），再叠一层 url_prefix 会得到
    # https://cf.../https://gh-proxy.com/... 的双重前缀，必 404。network（真正
    # 的 http 代理）对任何 URL 都成立，照常生效。
    if mode == "url_prefix" and base.startswith("https://github.com/"):
        prefix = str(fields.get("proxy_url_prefix") or "").rstrip("/")
        target = f"{prefix}/{sums_url.lstrip('/')}"
    elif mode == "network":
        request_kwargs["proxy"] = fields.get("proxy_url")

    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                target, headers={"User-Agent": "ai-lubricant-node-upgrade"}, **request_kwargs
            ) as response:
                if response.status != 200:
                    raise LubricantAssetError(
                        f"Python 镜像 sha256sums 清单拉取失败：HTTP {response.status}"
                        f"（{sums_url}），请核对 AI_LUBRICANT_PYTHON_MIRROR 配置或为节点绑定可用代理"
                    )
                body = await response.text()
    except LubricantAssetError:
        raise
    except Exception as exc:  # noqa: BLE001 - 传输故障统一转可操作错误
        # aiohttp 超时的 str() 是空串，直接 f-string 会拼成「失败：」的空原因；
        # 补上异常类型名，运维才看得到是 TimeoutError 还是 ConnectionError。
        detail = str(exc) or f"{type(exc).__name__}"
        raise LubricantAssetError(
            f"Python 镜像 sha256sums 清单拉取失败：{detail}（{target}），"
            f"请核对 AI_LUBRICANT_PYTHON_MIRROR 配置或为节点绑定可用代理"
        ) from exc

    asset = select_python_asset(body, version, triple)
    return {
        "download_url": f"{base}/releases/latest/download/{asset['filename']}",
        "sha256": asset["sha256"],
    }


# ── 远端命令构造（HostExec 经 unix /bin/sh -c 或 windows cmd.exe /c） ───────

def _looks_absolute(path: str, *, is_windows: bool) -> bool:
    """work_root 能不能直接当上传/执行路径的根。

    HostFileUpload 的 validateUploadPath 只收绝对路径（Windows 还必须有盘符，
    UNC 直接拒绝）；节点默认 work_root 在 ``os.UserCacheDir()`` 失败时会落到
    相对路径 ``./agent-compose-node``——那种节点部署不了服务，必须早报错并
    告诉操作者改启动参数，而不是让第一块上传吃一个看不懂的 "absolute path
    required"。
    """
    value = str(path or "").strip()
    if is_windows:
        return bool(re.match(r"^[A-Za-z]:[\\/]", value))
    return value.startswith("/")


def _join_remote(base: str, *parts: str, is_windows: bool) -> str:
    """按节点平台拼接绝对路径（work_root 决定分隔符风格，混发不安全）。"""
    clean = [p for p in parts if str(p or "").strip()]
    if is_windows:
        joined = str(base or "").rstrip("\\/").replace("/", "\\")
        return "\\".join([joined, *clean]).replace("/", "\\")
    return "/".join([str(base or "").rstrip("/"), *clean])


def _sh_quote(value: str) -> str:
    return shlex.quote(str(value))


def _ps_quote(value: str) -> str:
    """PowerShell 单引号字面量转义（单引号翻倍，无插值风险）。"""
    return "'" + str(value).replace("'", "''") + "'"


def _py_b64(script: str) -> str:
    """python -c 脚本的 base64 载荷：跨 shell 引号安全（b64 只有字母数字+/=）。"""
    return base64.b64encode(script.encode("utf-8")).decode("ascii")


def _python_exec_command(python_path: str, b64_script: str, *, is_windows: bool) -> str:
    """「用某个解释器跑一段 python 代码」的 HostExec 命令。

    Windows 侧：HostExec 在 cmd.exe /c 下执行，所以整条命令包一层 PowerShell
    （EncodedCommand，无引号歧义；与 routes_nodes_files 的文件操作同款）。
    脚本载荷**不能**走 ``python -c 'b64'``：PowerShell 解析 -c 的参数后交给
    python 之前会剥掉引号语义差异，实测 b64 裸串被 python 当表达式解析报
    NameError。改为 PowerShell 先解码 b64 到变量，再 ``& python -c $s`` 传值
    （2026-11-05 真机 PowerShell 验证）。
    unix 侧同理，**必须**在 python 里解码：直接 ``python -c '<b64>'`` 是把
    b64 裸串当表达式解析，必 SyntaxError（2026-11-10 macOS 真机：探针 stdout
    恒空 → 依赖检测既不出 DEPS_OK 也不出 DEPS_MISSING，部署永远误报「依赖
    缺失」，health 探针同病）。``exec(base64.b64decode(...))`` 才等价。
    输出用哨兵行分类，不靠退出码。
    """
    if is_windows:
        return (
            "$s=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
            + _ps_quote(b64_script) + "));& " + _ps_quote(python_path) + " -c $s"
        )
    code = (
        "import base64;exec(base64.b64decode("
        + repr(b64_script) + ").decode('utf-8'))"
    )
    return f"{_sh_quote(python_path)} -c {_sh_quote(code)}"


def _powershell_wrap(body: str) -> str:
    """复用 routes_nodes_files 的 EncodedCommand 包装（懒惰导入防环）。"""
    from .routes_nodes_files import _powershell_command

    return _powershell_command(body)


# 健康探测脚本：127.0.0.1:8877/healthz，不假设节点有 curl（urllib 标准库）。
# 输出哨兵行：LUBPROBE <status> <body> / LUBPROBE_ERR <exc名> <原因>。
_PROBE_SCRIPT = (
    "import urllib.request\n"
    f"try:\n"
    f"    r = urllib.request.urlopen('http://127.0.0.1:{LUBRICANT_PORT}/healthz', timeout=4)\n"
    f"    print('LUBPROBE', r.status, r.read(200).decode('utf-8', 'replace').strip())\n"
    f"except Exception as e:\n"
    f"    print('LUBPROBE_ERR', type(e).__name__, str(e)[:200].replace(chr(10), ' '))\n"
)
_PROBE_B64 = _py_b64(_PROBE_SCRIPT)

# 服务停止命令（force 重部署用）：杀掉监听 8877 的进程。没有优雅停机端点
# （服务只有 /healthz /lubricant/run），强杀即可——服务无持久状态，重启无损。
# unix 用 lsof -ti（macOS/Linux 自带；`pids=$(...)` 兼容 BSD sh，xargs -r 是
# GNU 扩展不碰）；windows 用 Get-NetTCPConnection 找监听者后 Stop-Process。
_STOP_SCRIPT_UNIX = (
    # 双重限定：① -sTCP:LISTEN 只取监听方——裸 `lsof -ti tcp:8877` 会把**连接方**
    # （节点守护探测 healthz 的短连 socket 远端也是 8877）一起列出来；② 命令行
    # 必须含 lubricant_service——防止误杀恰好监听 8877 的其它进程。2026-11-12
    # macOS 真机事故：裸 lsof 的 kill 把 node-execution 守护本身杀了，节点断连
    # 报 "disconnected during host command" 且不自愈。
    'lsof -ti tcp:8877 -sTCP:LISTEN 2>/dev/null | while read pid; do '
    'cmd=$(ps -p "$pid" -o command= 2>/dev/null); '
    'case "$cmd" in *lubricant_service*) kill -9 "$pid" 2>/dev/null;; esac; '
    'done; echo LUBSTOP_DONE'
)
_STOP_SCRIPT_WINDOWS = (
    "$p = Get-NetTCPConnection -LocalPort 8877 -State Listen -ErrorAction SilentlyContinue "
    "| Select-Object -ExpandProperty OwningProcess -Unique; "
    "if ($p) { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue }; "
    "Write-Output LUBSTOP_DONE"
)


def _stop_command(*, is_windows: bool) -> str:
    if is_windows:
        return _powershell_wrap(_STOP_SCRIPT_WINDOWS)
    return _STOP_SCRIPT_UNIX


# 依赖到位检测脚本：requirements 清单一一对应的 import 试装（b64 载荷）。
_DEPS_SCRIPT_B64 = _py_b64(
    "import importlib\n"
    f"missing = []\n"
    f"for m in {list(_DEPS_MODULES)!r}:\n"
    f"    try:\n"
    f"        importlib.import_module(m)\n"
    f"    except Exception:\n"
    f"        missing.append(m)\n"
    f"print('DEPS_OK' if not missing else 'DEPS_MISSING ' + ','.join(missing))\n"
)

# 连接被拒的常见指纹（ConnectionRefusedError / Windows WinError 10061 / OS 文案）
# ——「端口上没人」是幂等部署的正确起点；其它错误一律按「端口被占/状态不明」处理。
_DOWN_MARKERS = ("connectionrefusederror", "10061", "connection refused")


def _probe_verdict(stdout: str) -> str:
    """解析探测 stdout → ours（本服务）/ down（端口空闲）/ busy（被他人占用）/
    unknown（探不动，按 down 处理）。"""
    out = str(stdout or "")
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("LUBPROBE_ERR"):
            lowered = line.lower()
            if any(marker in lowered for marker in _DOWN_MARKERS):
                return "down"
            return "busy"
        if line.startswith("LUBPROBE "):
            rest = line[len("LUBPROBE "):]
            status, _, body = rest.partition(" ")
            if status.startswith("2") and '"ok"' in body.lower().replace(" ", ""):
                return "ours"
            return "busy"
    return "unknown"


async def _exec_host(
    client, node_id: str, command: str, *, timeout_ms: int, max_output_bytes: int = 262_144
) -> dict[str, Any]:
    """HostExec 薄封装：节点离线/帧失败原样抛 RPCError（路由层已有 503/4xx 映射）。"""
    return await client.host_exec(
        node_id, command, cwd="", timeout_ms=timeout_ms, max_output_bytes=max_output_bytes
    )


def _exec_stdout(result: dict[str, Any]) -> str:
    return str(result.get("stdout") or "")


async def _remote_file_exists(client, node_id: str, path: str, *, is_windows: bool) -> bool:
    if is_windows:
        body = (
            "if (Test-Path -LiteralPath " + _ps_quote(path) + ") "
            "{ Write-Output EXIST_OK } else { Write-Output EXIST_NO }"
        )
        result = await _exec_host(client, node_id, _powershell_wrap(body), timeout_ms=_TIMEOUT_PROBE_MS)
    else:
        result = await _exec_host(
            client, node_id, f"[ -e {_sh_quote(path)} ] && echo EXIST_OK || echo EXIST_NO",
            timeout_ms=_TIMEOUT_PROBE_MS,
        )
    return "EXIST_OK" in _exec_stdout(result)


async def _probe_health(
    client, node_id: str, python_path: str, *, is_windows: bool
) -> str:
    result = await _exec_host(
        client,
        node_id,
        _python_exec_command(python_path, _PROBE_B64, is_windows=is_windows),
        timeout_ms=_TIMEOUT_PROBE_MS,
    )
    return _probe_verdict(_exec_stdout(result))


async def _mkdirs(client, node_id: str, dirs: list[str], *, is_windows: bool) -> None:
    if is_windows:
        paths = ",".join(_ps_quote(d) for d in dirs)
        body = f"New-Item -ItemType Directory -Force -Path {paths} | Out-Null;Write-Output MKDIR_OK"
        result = await _exec_host(client, node_id, _powershell_wrap(body), timeout_ms=_TIMEOUT_PROBE_MS)
    else:
        quoted = " ".join(_sh_quote(d) for d in dirs)
        result = await _exec_host(
            client, node_id, f"mkdir -p {quoted} && echo MKDIR_OK", timeout_ms=_TIMEOUT_PROBE_MS
        )
    if "MKDIR_OK" not in _exec_stdout(result):
        raise NodesServiceError(
            "internal", f"在节点上创建服务目录失败：stderr={str(result.get('stderr') or '')[-300:]}"
        )


def _venv_python_path(service_dir: str, *, is_windows: bool) -> str:
    parts = _VENV_PYTHON_PARTS_WINDOWS if is_windows else _VENV_PYTHON_PARTS_UNIX
    return _join_remote(service_dir, *parts, is_windows=is_windows)


def _start_command(
    service_dir: str, venv_python: str, *, is_windows: bool
) -> str:
    """后台拉起命令。cwd=服务根 + ``-m``：``python -m agent_service_v2.lubricant_service``
    会以 __main__ 执行（触发文件尾的 uvicorn.run），且 sys.path[0]=服务根，
    agent_service_v2 包与 server/ 顶层模块（PYTHONPATH）都能解析——比直接跑
    脚本路径可靠（脚本方式 sys.path[0] 是包目录，反向 import 必挂）。

    Windows 用 ``Win32_Process.Create``（WMI）而不是 ``Start-Process``：后者
    给子进程重定向日志时，PowerShell 的 stdout/stderr 命名管道句柄会被子进程
    继承，于是 host_exec 的 ``cmd.Run()`` 要等服务进程退出才返回——常驻服务
    永不退出，节点只能等到 host_exec 超时（2026-11-05 真机最小复现确认）。
    WMI Create 走 DCOM 创建，子进程不继承调用方的管道句柄，命令立即返回
    （实测 0.76s）；cd/环境变量/日志重定向内联进 cmd 命令行（WMI 只接受
    CommandLine，没有工作目录与环境块参数）。真机验证过：命令返回后服务
    在 ~1s 内 /healthz 200 且 /lubricant/run 正常出帧。unix 侧 nohup 落盘
    日志、PID 走 stdout 回传（Windows 回显 WMI 受理的 cmd PID；本部署的
    幂等判定以 /healthz 为准，不依赖 PID 记录）。
    """
    server_dir = _join_remote(service_dir, "server", is_windows=is_windows)
    if is_windows:
        out_log = _join_remote(service_dir, "lubricant-out.log", is_windows=True)
        err_log = _join_remote(service_dir, "lubricant-err.log", is_windows=True)
        # cmd 内联一行（cd + 环境变量 + start /b 后台 + 日志重定向）。不落
        # .cmd 启动器文件：cmd.exe 按系统 ANSI/OEM 代码页读脚本，中文用户名
        # 路径（C:\Users\张三\…）会被写坏的编码打断；CommandLine 以 UTF-16
        # 交付给 WMI，字符串全程无损（2026-11-05 真机验证）。
        inner = (
            "cd /d " + _cmd_quote(service_dir)
            + " & set \"LUBRICANT_PORT=" + str(LUBRICANT_PORT) + "\""
            + " & set \"PYTHONPATH=" + server_dir + "\""
            + " & start \"\" /b " + _cmd_quote(venv_python)
            + " -m agent_service_v2.lubricant_service"
            + " > " + _cmd_quote(out_log) + " 2> " + _cmd_quote(err_log)
        )
        # /S 规则：cmd 剥掉 /C 之后整段的头尾各一个引号，内层引号原样保留。
        return _powershell_wrap(
            "$inner=" + _ps_quote(inner) + ";"
            "$cmdline='cmd.exe /D /S /C \"' + $inner + '\"';"
            "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            "-Arguments @{CommandLine=$cmdline};"
            "if ($r.ReturnValue -ne 0) { Write-Output ('LUBPID_ERR ' + $r.ReturnValue) } "
            "else { Write-Output ('LUBPID ' + $r.ProcessId) }"
        )
    log = _join_remote(service_dir, "lubricant-service.log", is_windows=False)
    return (
        f"(cd {_sh_quote(service_dir)} && exec nohup env "
        f"PYTHONPATH={_sh_quote(server_dir)} LUBRICANT_PORT={_sh_quote(str(LUBRICANT_PORT))} "
        f"{_sh_quote(venv_python)} -m agent_service_v2.lubricant_service "
        f">> {_sh_quote(log)} 2>&1) & echo \"LUBPID $!\""
    )


def _cmd_quote(value: str) -> str:
    """cmd.exe 双引号字面量（路径含空格/特殊字符时安全）。"""
    return '"' + str(value).replace('"', '""') + '"'


def _pip_install_command(
    venv_python: str, requirements_path: str, *, is_windows: bool,
    pip_mirror: str, proxy_url: str,
) -> str:
    """pip 安装命令。镜像注入 -i；出口代理（network 模式解析出的 http 代理）
    经 HTTP(S)_PROXY 环境变量交给 pip——url_prefix 形态对 PyPI 无意义（那是
    给 GitHub 直链改写用的），静默跳过。--timeout/--retries 抗链路瞬断：弱网
    节点直连 PyPI 时下载中断是常态，默认值（15s/5 次）太脆。"""
    mirror = str(pip_mirror or "").strip()
    proxy = str(proxy_url or "").strip()
    args = (
        "-m pip install --disable-pip-version-check "
        "--timeout 30 --retries 10 -r"
    )
    if is_windows:
        body = ""
        if proxy:
            body += "$env:HTTP_PROXY=" + _ps_quote(proxy) + ";$env:HTTPS_PROXY=" + _ps_quote(proxy) + ";"
        body += "& " + _ps_quote(venv_python) + f" {args} " + _ps_quote(requirements_path)
        if mirror:
            body += " -i " + _ps_quote(mirror)
        return _powershell_wrap(body)
    env_prefix = ""
    if proxy:
        env_prefix = f"HTTP_PROXY={_sh_quote(proxy)} HTTPS_PROXY={_sh_quote(proxy)} "
    cmd = f"{env_prefix}{_sh_quote(venv_python)} {args} {_sh_quote(requirements_path)}"
    if mirror:
        cmd += f" -i {_sh_quote(mirror)}"
    return cmd


def _log_tail_command(service_dir: str, *, is_windows: bool) -> str:
    if is_windows:
        out_log = _join_remote(service_dir, "lubricant-out.log", is_windows=True)
        err_log = _join_remote(service_dir, "lubricant-err.log", is_windows=True)
        return _powershell_wrap(
            "Get-Content -Path " + _ps_quote(out_log) + "," + _ps_quote(err_log)
            + " -Tail 40 -ErrorAction SilentlyContinue"
        )
    log = _join_remote(service_dir, "lubricant-service.log", is_windows=False)
    return f"tail -n 40 {_sh_quote(log)} 2>/dev/null || true"


# ── 部署编排 ────────────────────────────────────────────────────────────────

async def deploy_lubricant_runtime(
    node_id: str,
    *,
    proxy_config_id: str = "",
    force: bool = False,
    on_stage: "Callable[[str, str, int], None] | None" = None,
) -> dict:
    """在节点上布置并拉起内置运行时（幂等：healthz 已 200 直接返回已在运行）。

    ``force=True``（升级/重部署）：**跳过 healthz 短路**，先停掉旧服务进程，再推
    全量服务文件、必要时补依赖、重启并等健康确认——服务文件更新后必须重启才
    生效，而幂等短路会让「代码更新了但节点还跑旧文件」永远无法收敛。停服只杀
    监听 8877 的进程（端口被他人占用仍按 busy 拒绝，不误杀）。

    返回形状与编辑器安装对齐：``{node_id, editor: "lubricant",
    action: "install", version: <python_version 或 "ok">, ...}``。
    节点离线 / 端口被他人占用 / pip 失败等按 NodesServiceError 抛出，路由层
    映射为 4xx/5xx；pip/启动失败会把节点上的日志尾截断带回。

    ``on_stage(stage, message, percent)``：可选的阶段回调，供异步安装任务把
    「装 Python → 传文件 → venv → 依赖 → 启动 → 健康确认」实时写进进度快照。
    """

    def stage(name: str, message: str, percent: int) -> None:
        if on_stage is not None:
            try:
                on_stage(name, message, percent)
            except Exception:  # noqa: BLE001 - 进度上报绝不能打断部署
                logger.debug("[lubricant] on_stage callback failed", exc_info=True)

    stage(STAGE_QUEUED, "开始部署内置运行时", 0)
    node = await nodes_service.get_node_if_exists(node_id)
    if node is None:
        raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
    caps = node.get("capabilities") or {}
    os_name = str(caps.get("os") or "").strip()
    arch = str(caps.get("arch") or "").strip()
    if not os_name or not arch:
        raise NodesServiceError("invalid_argument", "节点尚未上报 os/arch，无法部署内置运行时")
    is_windows = os_name.lower() == "windows"
    work_root = str(caps.get("work_root") or "").strip()
    if not work_root:
        raise NodesServiceError(
            "failed_precondition",
            "节点未上报 work_root，没有可部署的服务目录；请升级节点程序后重试",
        )
    if not _looks_absolute(work_root, is_windows=is_windows):
        raise NodesServiceError(
            "failed_precondition",
            f"节点 work_root（{work_root}）不是绝对路径，无法承载服务目录；"
            "请以 --work-root 指定绝对路径后重启节点再试",
        )
    python_version_label = str(caps.get("python_version") or "").strip()
    python_path = str(caps.get("managed_python_path") or "").strip()

    client = get_local_node_client()
    service_dir = _join_remote(work_root, *_SERVICE_DIR_PARTS, is_windows=is_windows)

    # ── 1) 幂等预检：标签里有托管 Python 才探（有托管 Python 是「部署过」的
    # 信号；fresh 节点没有探针解释器，直接走安装链，装完 python 后会再探）。
    # force（升级/重部署）不短路：代码更新后必须重推文件并重启节点侧服务，
    # 否则「节点仍在跑旧文件」。仍然先探一次，只为区分 busy（他人占端口，拒）
    # 与 ours（本服务，稍后停）。
    stop_old_service = False
    if python_path:
        verdict = await _probe_health(client, node_id, python_path, is_windows=is_windows)
        if verdict == "busy":
            raise _port_busy_error()
        if verdict == "ours":
            if not force:
                logger.info("[lubricant] deploy skip: node {} 已在运行（healthz 200）", node_id)
                # 幂等重入也补一次台账：heals 服务一直在跑但台账标签丢了的节点。
                await _record_installed(client, node_id, python_version_label)
                return _deploy_result(
                    node_id, service_dir, python_path, python_version_label, already_running=True
                )
            stop_old_service = True

    # ── 2) 确保托管 Python（nodes_service.install_host_tool 的 python 分支：
    # 解析发行版资产 → InstallHostTool → 刷新标签读 managed_python_path）。
    if python_path and not await _remote_file_exists(
        client, node_id, python_path, is_windows=is_windows
    ):
        # 标签指向的解释器已不在盘上（节点重装/换目录）：按未装处理重装，
        # 不让陈旧标签把后续 venv 全链打挂。
        python_path = ""
    if not python_path:
        stage(STAGE_PYTHON, "安装托管 Python（下载发行版归档并解压）", 5)
        installed = await nodes_service.install_host_tool(
            node_id, "python", proxy_config_id=proxy_config_id
        )
        # install_host_tool 的 python 分支已在 ack 后刷新过标签并带回
        # python_path/python_version；拿不到（刷新失败）才补刷一次。
        python_path = str((installed or {}).get("python_path") or "").strip()
        python_version_label = str((installed or {}).get("python_version") or "").strip()
        if not python_path:
            refreshed = await nodes_service.refresh_node_labels(node_id)
            labels = (refreshed or {}).get("labels") or {}
            python_path = str(labels.get("managed_python_path") or "").strip()
            python_version_label = str(labels.get("python_version") or "").strip()
        if not python_path:
            raise NodesServiceError(
                "failed_precondition",
                "Python 安装 ack 成功但节点未上报 managed_python_path；"
                "节点程序可能过旧（不含 python host tool），请升级节点后重试",
            )
        # 装 Python 前探不了的节点，现在必须补一次端口预检——8877 被别的服务
        # 占着的话，趁早报错，而不是 pip 装完才在启动步炸出难懂的日志。
        verdict = await _probe_health(client, node_id, python_path, is_windows=is_windows)
        if verdict == "ours":
            return _deploy_result(
                node_id, service_dir, python_path, python_version_label, already_running=True
            )
        if verdict == "busy":
            raise _port_busy_error()

    # ── 2.5) force：先把旧服务停掉（推文件覆盖磁盘 + 重启才生效；运行中的旧
    # 进程会继续占用 8877，不杀的话第 6 步健康复检仍命中旧进程、短路跳过重启）。
    # 只杀监听 8877 的进程；节点侧自愈守护（StartLubricantSupervisor）在 healthz
    # 不通时会自己拉起，后面的启动命令是兜底（守护 2 分钟冷却内先于它拿回端口）。
    if stop_old_service:
        stage(STAGE_STARTING, "停止旧的内置运行时进程（准备重启）", 8)
        stopped = await _exec_host(
            client, node_id, _stop_command(is_windows=is_windows), timeout_ms=_TIMEOUT_PROBE_MS
        )
        if "LUBSTOP_DONE" not in _exec_stdout(stopped):
            raise NodesServiceError(
                "internal",
                "停止旧内置运行时失败："
                + str(stopped.get("stderr") or stopped.get("stdout") or "")[-300:],
            )
        # 端口释放需要一点时间（TCP 关闭 → lsof 不再列出）；给守护/系统 1s。
        await asyncio.sleep(1.0)

    # ── 3) 目录 + 服务文件上传（HostFileUpload 不建父目录，先 mkdir）。
    dest_dirs: set[str] = set()
    for _src, dest_rel in MANIFEST_FILES:
        parent = str(Path(dest_rel).parent.as_posix())
        if parent and parent != ".":
            dest_dirs.add(parent)
    remote_dirs = [
        _join_remote(service_dir, *d.split("/"), is_windows=is_windows) for d in sorted(dest_dirs)
    ]
    await _mkdirs(client, node_id, remote_dirs, is_windows=is_windows)

    for idx, (src_rel, dest_rel) in enumerate(MANIFEST_FILES, start=1):
        data = read_manifest_file(src_rel)
        if len(data) > _MAX_UPLOAD_TOTAL_BYTES:
            raise NodesServiceError(
                "internal", f"服务文件 {src_rel} 超过单文件上传上限（{len(data)} 字节）"
            )
        stage(
            STAGE_UPLOADING,
            f"上传服务文件（{idx}/{len(MANIFEST_FILES)}）{dest_rel}",
            10 + int(40 * idx / max(1, len(MANIFEST_FILES))),
        )
        remote_path = _join_remote(service_dir, *dest_rel.split("/"), is_windows=is_windows)
        uploaded = await client.upload_file(node_id, remote_path, data, overwrite=True)
        if not uploaded.get("ok"):
            raise NodesServiceError(
                "internal", f"上传服务文件 {dest_rel} 失败：{uploaded.get('error') or '未知错误'}"
            )
    requirements_path = _join_remote(service_dir, "requirements.txt", is_windows=is_windows)
    uploaded = await client.upload_file(
        node_id, requirements_path, build_requirements_text().encode("utf-8"), overwrite=True
    )
    if not uploaded.get("ok"):
        raise NodesServiceError(
            "internal", f"上传 requirements.txt 失败：{uploaded.get('error') or '未知错误'}"
        )

    # ── 4) venv（已存在则复用——venv 解释器随 managed python 布局固定）。
    venv_python = _venv_python_path(service_dir, is_windows=is_windows)
    if not await _remote_file_exists(client, node_id, venv_python, is_windows=is_windows):
        stage(STAGE_VENV, f"用托管 Python 创建 venv（依赖 Python 环境：{python_path}）", 55)
        venv_dir = _join_remote(service_dir, "venv", is_windows=is_windows)
        if is_windows:
            cmd = _powershell_wrap(
                "& " + _ps_quote(python_path) + " -m venv " + _ps_quote(venv_dir)
                + ";if ($LASTEXITCODE -eq 0) { Write-Output VENV_OK }"
            )
        else:
            cmd = f"{_sh_quote(python_path)} -m venv {_sh_quote(venv_dir)} && echo VENV_OK"
        created = await _exec_host(client, node_id, cmd, timeout_ms=_TIMEOUT_VENV_MS)
        if "VENV_OK" not in _exec_stdout(created):
            raise NodesServiceError(
                "internal",
                "在节点上创建 venv 失败："
                + await _tail_output(client, node_id, service_dir, is_windows=is_windows,
                                     extra=str(created.get("stderr") or "")[-300:]),
            )

    # ── 5) 依赖：已装齐（重部署）就跳过 pip——幂等的关键在「能判定」，不是
    # 「每次重装」。
    deps = await _exec_host(
        client, node_id,
        _python_exec_command(venv_python, _DEPS_SCRIPT_B64, is_windows=is_windows),
        timeout_ms=_TIMEOUT_PROBE_MS,
    )
    deps_out = _exec_stdout(deps)
    if "DEPS_OK" not in deps_out:
        stage(STAGE_DEPS, "pip 安装服务依赖（fastapi/uvicorn/aiohttp…）", 65)
        missing = ""
        for line in deps_out.splitlines():
            if line.strip().startswith("DEPS_MISSING"):
                missing = line.strip()
                break
        # pip 用节点绑定的出口代理（network 模式才有可拨的 http 代理）。
        chosen_proxy_id = (proxy_config_id or "").strip() or str(node.get("proxy_config_id") or "")
        proxy_fields = await nodes_service.resolved_proxy_fields_for(chosen_proxy_id)
        proxy_url = str(proxy_fields.get("proxy_url") or "").strip()
        if str(proxy_fields.get("proxy_mode") or "") != "network":
            proxy_url = ""
        pip_cmd = _pip_install_command(
            venv_python, requirements_path, is_windows=is_windows,
            pip_mirror=config.settings.ai_lubricant_pip_mirror, proxy_url=proxy_url,
        )
        # pip 一次不成不立刻报错：链路瞬断（下载中断/断流）是弱网节点最常见的
        # 失败形态，pip 的 wheel 缓存让重试只补拉缺的包，幂等且便宜。
        installed: dict[str, Any] = {}
        deps_ok = False
        for attempt in (1, 2):
            installed = await _exec_host(client, node_id, pip_cmd, timeout_ms=_TIMEOUT_PIP_MS)
            verify = await _exec_host(
                client, node_id,
                _python_exec_command(venv_python, _DEPS_SCRIPT_B64, is_windows=is_windows),
                timeout_ms=_TIMEOUT_PROBE_MS,
            )
            deps_ok = "DEPS_OK" in _exec_stdout(verify)
            if deps_ok:
                break
            if attempt == 1:
                logger.warning(
                    "[lubricant] node {} pip 第 1 次后依赖仍不齐（{}），重试一次", node_id, missing
                )
        if not deps_ok:
            raise NodesServiceError(
                "internal",
                f"在节点上安装服务依赖失败（{missing or '依赖缺失'}）："
                + await _tail_output(client, node_id, service_dir, is_windows=is_windows,
                                     extra=str(installed.get("stdout") or "")[-400:]
                                     + str(installed.get("stderr") or "")[-300:]),
            )

    # ── 6) 启动（先补一次防并发探测：两个管理员同时点安装时，后者不得再拉起
    # 第二个进程——8877 只有一个，第二个会 bind 失败留下噪音）。
    # force 下不短路：新文件必须重启生效。若端口又出现 ours（节点侧自愈守护在
    # 停服窗口内抢先拉起），再停一次——守护拉起用的也是刚推完的新文件，停它
    # 纯粹是为了让部署自己收口，不存在版本倒退。
    verdict = await _probe_health(client, node_id, venv_python, is_windows=is_windows)
    if verdict == "ours" and force:
        stage(STAGE_STARTING, "重启内置运行时（应用新服务文件）", 88)
        stopped = await _exec_host(
            client, node_id, _stop_command(is_windows=is_windows), timeout_ms=_TIMEOUT_PROBE_MS
        )
        if "LUBSTOP_DONE" not in _exec_stdout(stopped):
            raise NodesServiceError(
                "internal",
                "重启前停止旧内置运行时失败："
                + str(stopped.get("stderr") or stopped.get("stdout") or "")[-300:],
            )
        await asyncio.sleep(1.0)
        verdict = "down"
    if verdict == "ours":
        logger.info("[lubricant] deploy skip: node {} 已在运行（pip 后复检 healthz 200）", node_id)
        await _record_installed(client, node_id, python_version_label)
        return _deploy_result(
            node_id, service_dir, python_path, python_version_label, already_running=True
        )
    if verdict == "busy":
        raise _port_busy_error()
    stage(STAGE_STARTING, "后台拉起内置运行时服务（127.0.0.1:8877）", 90)
    started = await _exec_host(
        client, node_id,
        _start_command(service_dir, venv_python, is_windows=is_windows),
        timeout_ms=_TIMEOUT_START_MS,
    )
    if "LUBPID" not in _exec_stdout(started):
        raise NodesServiceError(
            "internal",
            "在节点上拉起服务失败（未拿到启动 PID）：" + await _tail_output(
                client, node_id, service_dir, is_windows=is_windows,
                extra=str(started.get("stderr") or "")[-300:],
            ),
        )
    logger.info(
        "[lubricant] node {} 服务已下发启动：{}（{}，{}）",
        node_id, _exec_stdout(started).strip()[:120], service_dir, python_path,
    )

    # ── 7) 健康确认：uvicorn 冷启动先快探（0.5s 起步），后拉大间隔；起不来
    # 就把日志尾截回。探测失败的两种坏结局：busy=端口被他人抢了（本进程
    # bind 失败退场），unknown/timeout=进程没起来或还没听。
    stage(STAGE_HEALTH, "等待 /healthz 就绪", 95)
    verdict = "unknown"
    for delay in _HEALTH_POLL_DELAYS_S:
        await asyncio.sleep(delay)
        verdict = await _probe_health(client, node_id, venv_python, is_windows=is_windows)
        if verdict in ("ours", "busy"):
            break
    if verdict == "ours":
        await _record_installed(client, node_id, python_version_label)
        return _deploy_result(
            node_id, service_dir, python_path, python_version_label, already_running=False
        )
    if verdict == "busy":
        raise _port_busy_error()
    raise NodesServiceError(
        "internal",
        "服务已下发启动命令但 /healthz 未就绪（进程可能起后即崩）："
        + await _tail_output(client, node_id, service_dir, is_windows=is_windows),
    )


def _deploy_result(
    node_id: str, service_dir: str, python_path: str, python_version: str, *, already_running: bool
) -> dict:
    """路由返回形状：与编辑器安装的 {node_id, editor, action, version} 同构。"""
    return {
        "node_id": node_id,
        "editor": "lubricant",
        "action": "install",
        "version": python_version or "ok",
        "python_path": python_path,
        "service_dir": service_dir,
        "already_running": already_running,
    }


def _port_busy_error() -> "NodesServiceError":
    return NodesServiceError(
        "failed_precondition",
        f"节点上端口 {LUBRICANT_PORT} 已被其它服务占用，且 /healthz 不是内置运行时；"
        f"请释放该端口（或改掉占用者）后重试",
    )


# 服务目录删除哨兵：双平台同构——目录不存在也算成功（幂等），存在则递归删除。
# unix 用 rm -rf（-f 吞掉「已不存在」的竞态）；windows 用 PowerShell
# Remove-Item -Recurse -Force（Test-Path 先判存在，路径带单引号经 _ps_quote 转义）。
def _delete_service_dir_command(service_dir: str, *, is_windows: bool) -> str:
    if is_windows:
        body = (
            "if (Test-Path -LiteralPath " + _ps_quote(service_dir) + ") "
            "{ Remove-Item -LiteralPath " + _ps_quote(service_dir)
            + " -Recurse -Force -ErrorAction SilentlyContinue }; "
            "Write-Output LUBDELETE_DONE"
        )
        return _powershell_wrap(body)
    return f"rm -rf {_sh_quote(service_dir)}; echo LUBDELETE_DONE"


async def uninstall_lubricant_runtime(node_id: str) -> dict:
    """把内置运行时从节点上拆掉：停服 → 删服务目录 → 清部署台账。

    与 :func:`deploy_lubricant_runtime` 对称的卸载编排。停服复用 force 重部署
    的 `_stop_command`（只杀命令行含 lubricant_service 的 8877 监听者，不误杀）；
    删目录幂等（目录不存在也是成功——目标状态已达成）；托管 Python **保留**：
    它是宿主级共享依赖（其它自管服务可能还在用），不随卸载抹掉。台账经
    UnregisterEditorVersion 清（editor_version_lubricant 标签 + providers 折叠
    一起摘），best-effort——清台账失败不把一次成功的卸载判死。

    返回形状与部署对齐：``{node_id, editor: "lubricant", action: "uninstall", ...}``。
    """
    node = await nodes_service.get_node_if_exists(node_id)
    if node is None:
        raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
    caps = node.get("capabilities") or {}
    os_name = str(caps.get("os") or "").strip()
    if not os_name:
        raise NodesServiceError("invalid_argument", "节点尚未上报 os，无法卸载内置运行时")
    is_windows = os_name.lower() == "windows"
    work_root = str(caps.get("work_root") or "").strip()
    if not work_root:
        raise NodesServiceError(
            "failed_precondition",
            "节点未上报 work_root，找不到已部署的服务目录；若确认从未部署过可忽略",
        )
    service_dir = _join_remote(work_root, *_SERVICE_DIR_PARTS, is_windows=is_windows)
    client = get_local_node_client()

    # 1) 停服：与 force 重部署同一把刀。LUBSTOP_DONE 缺席按失败抛（带输出尾）。
    stopped = await _exec_host(
        client, node_id, _stop_command(is_windows=is_windows), timeout_ms=_TIMEOUT_PROBE_MS
    )
    if "LUBSTOP_DONE" not in _exec_stdout(stopped):
        raise NodesServiceError(
            "internal",
            "停止内置运行时服务失败：" + str(stopped.get("stderr") or stopped.get("stdout") or "")[-300:],
        )

    # 2) 删服务目录（幂等：不存在也过）。
    removed = await _exec_host(
        client, node_id, _delete_service_dir_command(service_dir, is_windows=is_windows),
        timeout_ms=_TIMEOUT_PROBE_MS,
    )
    if "LUBDELETE_DONE" not in _exec_stdout(removed):
        raise NodesServiceError(
            "internal",
            "删除服务目录失败：" + str(removed.get("stderr") or removed.get("stdout") or "")[-300:],
        )

    # 3) 清部署台账（best-effort）：不清的话页面刷新一直显示「已安装」。
    try:
        await client.unregister_editor_version(node_id, "lubricant")
    except Exception:  # noqa: BLE001 - 台账清理失败不判死卸载
        logger.warning(
            "[lubricant] node {} 卸载成功但台账清理失败（页面状态可能滞后）", node_id, exc_info=True
        )
    logger.info("[lubricant] node {} 内置运行时已卸载（{}）", node_id, service_dir)
    return {
        "node_id": node_id,
        "editor": "lubricant",
        "action": "uninstall",
        "version": "",
        "service_dir": service_dir,
    }


async def _record_installed(client, node_id: str, version: str) -> None:
    """部署成功即落台账（editor_version_lubricant + providers 折叠）。

    节点上报的 providers 是**启动时**探测冻结的（见节点端 detectProviders：
    内置服务在部署后才拉起，启动探测里永远没有 lubricant），所以不落台账的话
    页面刷新会一直显示「未安装」（2026-11-10 macOS 实测）。CLI 编辑器靠安装
    ack 里的同款折叠自愈，lubricant 走 HostExec 编排、没有那条 ack，只能显式
    记。best-effort——台账落库失败不该把一次成功的部署判死。
    """
    try:
        await client.record_editor_version(node_id, "lubricant", version or "ok")
    except Exception:  # noqa: BLE001
        logger.warning(
            "[lubricant] node {} 部署成功但台账落库失败（页面状态可能滞后）", node_id, exc_info=True
        )


async def _tail_output(
    client, node_id: str, service_dir: str, *, is_windows: bool, extra: str = ""
) -> str:
    """截取节点上服务日志尾 + 传入的输出尾（总长限幅，防把响应撑爆）。"""
    parts = [extra.strip()] if extra and extra.strip() else []
    try:
        result = await _exec_host(
            client, node_id, _log_tail_command(service_dir, is_windows=is_windows),
            timeout_ms=_TIMEOUT_PROBE_MS,
        )
        tail = _exec_stdout(result).strip()[-600:]
        if tail:
            parts.append(tail)
    except RPCError:
        pass  # 日志截取只是错误信息增益，失败不掩盖原始错误
    return (" | ".join(parts))[:1200] or "（无输出）"
