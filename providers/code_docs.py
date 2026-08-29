"""代码渠道「使用说明」与样例的数据源。

前端弹框不再把说明硬编码成 JSX——那份说明改一次要改两处、还没法给可粘贴的代码。
这里统一从仓库里的真实文件读：说明是 ``docs/providers/code-channel.md``，样例是
``docs/providers/samples/*.py``（同一份文件既是文档、又是测试用例、又是前端能一键插入
编辑器的源码，三处不会漂）。

admin 端点 ``GET /admin/providers/code-channel/docs`` 直接返回本模块的结果。
文件缺失（例如裁剪过的镜像没带 docs/）不报错，只是该项内容为空 + 记一条 warning。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DOC_FILE = _REPO_ROOT / "docs" / "providers" / "code-channel.md"
_SAMPLE_DIR = _REPO_ROOT / "docs" / "providers" / "samples"

# 样例清单：id / 标题 / 一句话适用场景 / 用到的钩子 / 源文件。
# minimal 那条不读文件——它就是目录预设回填进编辑器的 EchoChannel，真相源在
# channel_catalog._code_entry()，这里引用同一个函数，避免第三处副本。
_SAMPLES: tuple[dict[str, Any], ...] = (
    {
        "id": "minimal",
        "title": "最小可跑：EchoChannel",
        "summary": "原样回吐用户最后一条消息。只写 init_auth / fetch_models / stream_chat，用来验证「贴代码→出渠道」这条链路是通的。",
        "hooks": ["init_auth", "fetch_models", "stream_chat"],
        "file": "",
    },
    {
        "id": "device-auth",
        "title": "OAuth 设备码授权渠道",
        "summary": "上游要 OAuth 设备码登录（Copilot / Atomcode / CodeBuddy 那一类）。声明前端字段 + 授权按钮 + 轮询 + 定时刷新令牌；聊天完全走渠道配置，只用 headers 塞 Authorization。",
        "hooks": ["account_schema", "begin_device_flow", "poll_device_flow", "refresh_auth", "init_auth", "headers"],
        "file": "device_auth_code_channel.py",
    },
    {
        "id": "fx-gateway",
        "title": "OpenAI 兼容反代（fx-gateway-proxy）",
        "summary": "上游已经是标准 /v1/chat/completions（自建反代、网关、聚合站那一类）。聊天一行不写，只用 init_auth + headers 塞访问密码；顺带演示用一个开关控制「经反代」与「直连上游」两种形态。",
        "hooks": ["init_auth", "headers", "payload"],
        "file": "fx_gateway_code_channel.py",
    },
    {
        "id": "eaichat",
        "title": "账密登录抓取型渠道（EaiChat 真实实现）",
        "summary": "上游是网页版、要用账号密码换 ticket 再换 Cookie，SSE 格式也非标。完整生产级实现：登录态存 Redis、失效自愈、thinking / tool_calls 解析、会话发完即删、usage 估算补齐。",
        "hooks": ["init_auth", "check_auth", "fetch_models", "stream_chat", "non_stream_chat", "clear_conversations"],
        "file": "eaichat_code_channel.py",
    },
)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("[code-docs] 文件不存在，返回空内容: {}", path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[code-docs] 读取失败 {}: {}", path, exc)
    return ""


def _minimal_sample_code() -> str:
    """最小样例的源码来自渠道目录预设（与创建渠道时回填编辑器的那份同源）。"""
    try:
        from monkeycode_compat.marketplace.channel_catalog import _code_entry

        return str((_code_entry().get("preset") or {}).get("code") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[code-docs] 取目录预设样例失败: {}", exc)
        return ""


def get_code_channel_docs() -> dict[str, Any]:
    """返回 {"doc": <markdown 正文>, "samples": [{id,title,summary,hooks,code}]}。"""
    samples = []
    for meta in _SAMPLES:
        code = _minimal_sample_code() if not meta["file"] else _read(_SAMPLE_DIR / meta["file"])
        samples.append({
            "id": meta["id"],
            "title": meta["title"],
            "summary": meta["summary"],
            "hooks": list(meta["hooks"]),
            "code": code,
        })
    return {"doc": _read(_DOC_FILE), "samples": samples}
