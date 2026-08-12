"""市场配置（DB 全局配置优先 / env.ini 回退 / 内置默认）。

市场仓库地址同时决定市场展示、渠道目录同步、节点程序版本下载 —— 这三件事共用
同一个 GitHub 仓库，所以只有这一份配置。优先级：

1. **DB 主配置 ``marketplace`` key**（管理端「资源中心 → 配置」写，热更新，无需重启）
2. 环境变量 / ``env.ini [marketplace]`` 段（首次部署或运维兜底）
3. 内置默认仓库 ``https://github.com/wuxin-gh/ai-lubricant-marketplace``

因此全新部署不配任何东西也能看市场；只有要代管写入才需要额外配 token。
GitHub 写入 token 只保存在服务端，前端与消费侧从不接触。

两级开关，对应「看市场」与「管市场」两件事：

- ``enabled``  —— 只要能解析出 owner/repo（含内置默认）。读公开仓库 raw 不需要凭据。
- ``writable`` —— 额外要求 github_token。只有代管写入 GitHub 才需要，因此只有
  市场管理员需要配 token；未配时市场照常可看，只是管理页不出现。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from ..config import _ini, _resolve, _resolve_first
from .source_config import DEFAULT_REPO_URL, get_source_config

_DEFAULT_MODULES = ("mcp", "plugins", "skills", "channels", "prompts", "node-versions")

# 仓库名允许的字符（GitHub 规则），顺带剥掉结尾的 .git
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_repo_url(raw: str) -> tuple[str, str, str]:
    """从仓库地址解析 ``(owner, repo, branch)``；解析不出返回三个空串。

    尽量宽容，让人怎么复制都能用：

    - ``https://github.com/owner/repo``（最常见，浏览器地址栏直接复制）
    - 结尾带 ``/``、``.git``、``/tree/main`` 或更深的子路径
    - ``git@github.com:owner/repo.git``（SSH 形态）
    - ``github.com/owner/repo`` / ``owner/repo``（省略协议或裸写）

    ``/tree/<branch>`` 会被识别成 branch 一并返回，这样贴非默认分支的页面地址也对。
    """
    text = (raw or "").strip()
    if not text:
        return "", "", ""

    # SSH 形态先归一成 path，避免 urlparse 把 host 当 scheme
    if text.startswith("git@"):
        text = text.split(":", 1)[-1] if ":" in text else text
        path = text
    else:
        if "://" in text:
            path = urlparse(text).path
        else:
            # github.com/owner/repo 或 owner/repo：没协议时 urlparse 会把整串当 path，
            # 但 host 段会混进来，这里手动剥掉已知 host 前缀。
            path = text
            for host in ("github.com/", "www.github.com/"):
                if path.lower().startswith(host):
                    path = path[len(host):]
                    break

    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return "", "", ""

    owner, repo = parts[0], parts[1]
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not _REPO_NAME_RE.match(owner) or not _REPO_NAME_RE.match(repo):
        return "", "", ""

    # .../tree/<branch>：贴分支页地址时顺带认出分支
    branch = ""
    if len(parts) >= 4 and parts[2] in ("tree", "blob"):
        branch = parts[3]
    return owner, repo, branch


@dataclass(frozen=True)
class MarketplaceSettings:
    """已解析的市场配置。

    ``repo_url`` 是用户填的原文（回显用），``github_owner``/``github_repo``/
    ``github_branch`` 是从它解析出来的结果，内部一律用后者。
    """

    repo_url: str
    github_owner: str
    github_repo: str
    github_branch: str
    github_token: str
    modules: tuple[str, ...]
    index_name: str

    @property
    def enabled(self) -> bool:
        """市场是否可用（消费侧）。

        只要仓库地址能解析出 owner/repo 就为真：读公开仓库的 raw 不需要任何凭据，
        前端拿到 owner/repo/branch 就能直读市场。token 只跟写入有关，见 ``writable``。
        """
        return bool(self.github_owner and self.github_repo)

    @property
    def writable(self) -> bool:
        """市场管理页是否可用（写入侧）。

        额外要求 github_token：只有代管写入 GitHub 才需要它，因此只有市场管理员
        需要配这一项。未配则市场照常可看，只是管理页不出现、管理接口不可写。
        """
        return self.enabled and bool(self.github_token)


def load_settings() -> MarketplaceSettings:
    """DB 全局配置优先；env/ini 兜底；内置默认仓库兜底。

    管理端在「资源中心 → 配置」改的值会写进主配置 ``marketplace`` key，这里同步读
    到即可生效；env.ini 的 ``[marketplace]`` 仍保留是为了首次部署或运维兜底。
    """
    mp = _ini("marketplace")
    modules_raw = _resolve("MARKETPLACE_MODULES", mp, "modules", "")
    modules = tuple(m.strip() for m in modules_raw.split(",") if m.strip()) or _DEFAULT_MODULES

    # DB 全局配置（已归一；未配字符串项为空串，下面回落到 env/ini/默认）。
    source = get_source_config()

    # 主配置项：整条仓库地址。repo_url / url / github_repo_url 都认，容忍手写差异。
    repo_url = source.get("repo_url") or _resolve_first(
        ("MARKETPLACE_REPO_URL", "MARKETPLACE_GITHUB_REPO_URL"),
        mp,
        ("repo_url", "url", "github_repo_url"),
        DEFAULT_REPO_URL,
    )
    owner, repo, url_branch = parse_repo_url(repo_url)

    # 兼容旧的拆字段写法：填了 repo_url 就以它为准，否则回落到 owner/repo。
    if not (owner and repo):
        owner = _resolve("MARKETPLACE_GITHUB_OWNER", mp, "github_owner", "")
        repo = _resolve("MARKETPLACE_GITHUB_REPO", mp, "github_repo", "")

    # 分支优先级：DB 配置 > env/ini > 地址里的 /tree/<branch> > main
    branch = (
        source.get("github_branch")
        or _resolve("MARKETPLACE_GITHUB_BRANCH", mp, "github_branch", "")
        or url_branch
        or "main"
    )

    # token 优先级：DB > env/ini。空串表示未配（不可写，但仍可看）。
    token = source.get("github_token") or _resolve(
        "MARKETPLACE_GITHUB_TOKEN", mp, "github_token", ""
    )

    # modules / index_name 同样允许 DB 覆盖。
    if source.get("modules"):
        modules = tuple(m.strip() for m in str(source["modules"]).split(",") if m.strip()) or _DEFAULT_MODULES
    index_name = source.get("index_name") or _resolve(
        "MARKETPLACE_INDEX_NAME", mp, "index_name", "index.json"
    )

    return MarketplaceSettings(
        repo_url=repo_url,
        github_owner=owner,
        github_repo=repo,
        github_branch=branch,
        github_token=token,
        modules=modules,
        index_name=index_name,
    )


@dataclass(frozen=True)
class MarketplaceConsumerSettings:
    """消费侧 GitHub raw 坐标；不包含任何写权限凭据。"""

    repo_url: str
    github_owner: str
    github_repo: str
    github_branch: str
    modules: tuple[str, ...]
    index_name: str

    @property
    def enabled(self) -> bool:
        return bool(self.github_owner and self.github_repo)


def load_consumer_settings(producer: MarketplaceSettings | None = None) -> MarketplaceConsumerSettings:
    producer = producer or load_settings()
    section = _ini("marketplace.consumer")
    repo_url = _resolve_first(
        ("MARKETPLACE_CONSUMER_REPO_URL",),
        section,
        ("repo_url", "url", "github_repo_url"),
        "",
    )
    owner, repo, url_branch = parse_repo_url(repo_url)
    if not (owner and repo):
        owner = _resolve("MARKETPLACE_CONSUMER_GITHUB_OWNER", section, "github_owner", "") or producer.github_owner
        repo = _resolve("MARKETPLACE_CONSUMER_GITHUB_REPO", section, "github_repo", "") or producer.github_repo
    branch = _resolve("MARKETPLACE_CONSUMER_GITHUB_BRANCH", section, "github_branch", "") or url_branch or producer.github_branch or "main"
    modules_raw = _resolve("MARKETPLACE_CONSUMER_MODULES", section, "modules", "")
    modules = tuple(m.strip() for m in modules_raw.split(",") if m.strip()) or producer.modules or _DEFAULT_MODULES
    index_name = _resolve("MARKETPLACE_CONSUMER_INDEX_NAME", section, "index_name", producer.index_name)
    return MarketplaceConsumerSettings(repo_url, owner, repo, branch, modules, index_name)


settings = load_settings()
consumer_settings = load_consumer_settings(settings)


def reload_settings() -> MarketplaceSettings:
    """Re-read config and rebind module-level producer/consumer settings."""
    global settings, consumer_settings
    settings = load_settings()
    consumer_settings = load_consumer_settings(settings)
    return settings


def reload_consumer_settings() -> MarketplaceConsumerSettings:
    global consumer_settings
    consumer_settings = load_consumer_settings(settings)
    return consumer_settings
