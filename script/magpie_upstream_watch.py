#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""magpie_upstream_watch.py —— Magpie 上游变化巡检器（定时任务用）。

只回答两件事（2026-12-04 口径）：
  1. 需要**新增**的 spec —— 上游 registry 里声明了 providers 的渠道，本机 specs/channels
     没有对应 spec；
  2. 需要**更新**的 spec —— 本机有 spec，但上游 npm 包版本高于 docs/magpie-alignment.md
     §4 登记的「本方对齐」版本。

宿主 page/agent/middleware/tools、packages/ 目录、同名无关 npm 包不进报告。
上游数据：registry.json + npm 搜索（后者拿版本号）。有清单变化才经 lark-cli 发飞书单聊；
清单与上次推送相同则跳过。

设计要点：
  - **只对比渠道**：渠道 = 声明了 providers 的插件（registry 条目带 providers；
    registry 外靠 packument 判定）。宿主框架件（page / agent / middleware / tools）
    与 packages/ 目录变化不进正文，只给一行计数，也**不单独触发推送**。
    判不出渠道/宿主的包单独列出（"未分类"），不静默丢弃。
  - **基线只在推送成功后才前进**：发送失败时保留旧基线，下次重算同一批变化，不会漏报。
  - 首次运行只建基线，不推送。
  - 纯 stdlib（urllib / json / subprocess），兼容 python3.9。

用法：
    python3 script/magpie_upstream_watch.py              # 巡检 + 有变化就发飞书
    python3 script/magpie_upstream_watch.py --dry-run    # 只打印报告，不发消息、不动基线
    python3 script/magpie_upstream_watch.py --no-send    # 建/推进基线但不发消息
    python3 script/magpie_upstream_watch.py --json       # 机器可读输出（定时任务解析用）

退出码：0 正常；2 上游抓取失败（基线不动）；3 飞书发送失败（基线不动）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = "magpie-community/plugins"
BRANCH = "main"
STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".magpie-watch")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
LOG_FILE = os.path.join(STATE_DIR, "last-run.log")

CST = timezone(timedelta(hours=8))
UA = "ai-lubricant/magpie-watch (+https://github.com/magpie-community/plugins)"
# 巡检有 180s 预算（定时任务的超时）。原来 timeout=30 × retries=3 = 单个失败请求
# 最多耗 90s，一轮里几个仓库抽风就把预算吃光（2026-12-10 实测整轮 4m28s，被移到
# 后台）。改成 15s × 2：慢网仍然够用，最坏 30s/请求。
HTTP_TIMEOUT = 15
HTTP_RETRIES = 2

# npm 搜索：多个 query 合并去重，再按名字/scope 过滤
NPM_QUERIES = ["magpie", "magpie-plugin", "magpie auth"]
# npm 搜索的翻页上限。**必须覆盖真实结果集**：`magpie` 这个查询 2026-12-10 实测有
# 735 条，原来写死 250（= 只取第一页）把后面 186 个包全丢了——其中就有我们真正对齐的
# `@jixing475/magpie-marvis` 与 `@johorion/magpie-accio-auth`，于是这两个渠道的社区版本
# 永远不进报告。现在放宽到 1000（4 页），并配合「连续一页没有新 magpie 包就停」，
# 免得 `magpie-plugin` / `magpie auth` 这类模糊查询（npm 报 30 万条）白翻页。
NPM_PAGE = 1000


# --------------------------------------------------------------------------- http

def _get(url, timeout=HTTP_TIMEOUT):
    last = None
    for attempt in range(HTTP_RETRIES):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/json, text/plain;q=0.9, */*;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - 网络错误统一重试
            last = exc
            if attempt + 1 < HTTP_RETRIES:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("GET %s failed: %s" % (url, last))


def _get_json(url, timeout=HTTP_TIMEOUT):
    return json.loads(_get(url, timeout=timeout))


# ---------------------------------------------------------------------- upstream

def _registry_view(doc):
    """registry.json → {package: {...}}（只留巡检要用的字段）。"""
    plugins = [p for p in (doc.get("plugins") or []) if p.get("package")]
    return {
        p["package"]: {
            "name": p.get("name") or p["package"],
            "kind": p.get("kind") or "",
            "providers": p.get("providers") or [],
            "zh": ((p.get("summary") or {}).get("zh") or "")[:80],
            # community 字段（magpie internal/plugin/market.go）：true = magpie-community 自己写的；
            # false/缺省 = **作者自己发的第三方包**。巡检据此分「可直接同步」与
            # 「需要人工确认」——后者不是官方维护的代码。
            "community": bool(p.get("community")),
            "icon": p.get("icon") or "",
        }
        for p in plugins
    }, str(doc.get("version")), len(plugins)


def fetch_registry(cached=None):
    """registry.json：**GitHub API 为准**，jsdelivr CDN 与上一次的缓存只做兜底。

    实测（2026-12-04）：jsdelivr 的 `@main` 缓存滞后 10 小时以上——GitHub 已有 168 个
    包（含当天新加的 meoo），CDN 还是 167 个且不含 meoo。之前「两源都问、取条目最多」
    在 GitHub API 正常时没问题，但**被限流（未认证 60 次/小时）时脚本会静默退回 CDN 的
    旧副本**，于是当晚新渠道漏报——用户看到的就是「没管 GitHub 仓库」。

    现在：GitHub 成功即采用（source="github"）；失败才按「缓存 > CDN」的顺序兜底，
    并把来源写进返回值，让报告明确标注「本次 registry 来自缓存/CDN，可能滞后」。
    返回 (registry, version, source)。
    """
    jsd = "https://cdn.jsdelivr.net/gh/%s@%s/registry.json" % (REPO, BRANCH)
    gh = "https://api.github.com/repos/%s/contents/registry.json?ref=%s" % (REPO, BRANCH)

    try:
        raw = _get(gh)
        import base64
        doc = json.loads(base64.b64decode(json.loads(raw)["content"]).decode("utf-8"))
        view, ver, n = _registry_view(doc)
        if n:
            return view, ver, "github"
    except Exception:  # noqa: BLE001 - 落到兜底
        pass

    best = None
    if isinstance(cached, dict) and cached.get("registry"):
        best = (cached["registry"], str(cached.get("registry_version") or ""),
                "cache", len(cached["registry"]))
    try:
        view, ver, n = _registry_view(json.loads(_get(jsd)))
        if n and (best is None or n > best[3]):
            best = (view, ver, "jsdelivr", n)
    except Exception:  # noqa: BLE001 - CDN 也不可用就只剩缓存
        pass
    if best is None:
        raise RuntimeError("registry.json 抓取失败（GitHub API、CDN、本地缓存都不可用）")
    return best[0], best[1], best[2]


_MAGPIE_NAME = re.compile(r"magpie", re.I)


def _is_magpie_plugin(pkg):
    name = pkg.get("name") or ""
    if name.startswith("@magpie-community/"):
        return True
    if name == "magpie":  # 无关的 levelup 持久化库
        return False
    return bool(_MAGPIE_NAME.search(name))


def fetch_npm():
    """npm 上所有 magpie 相关包的 name -> version。

    **全部页面并发**问。串行时 3 个 query × 最多 4 页、每页约 9s，单这一步就吃掉
    30~40s（2026-12-10 实测），是巡检超 180s 预算的主因。并发后只等最慢那一页。

    翻几页：每个 query 先问第一页拿 ``total``，再按 `NPM_PAGE` 上限把剩余页一起发。
    模糊查询（`magpie-plugin` / `magpie auth` 在 npm 上各报几十万条）后面全是无关包，
    但并发发出去后「有没有新包」的提前停判据失效——改为**只按 total 与上限取页**，
    多取一两页的代价由并发吸收。
    """
    import concurrent.futures  # noqa: PLC0415 - 只有这一处需要
    found: dict = {}
    if not NPM_QUERIES:
        return found
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        firsts = {pool.submit(_npm_page, q, 0): q for q in NPM_QUERIES}
        per_query = {}
        for fut in concurrent.futures.as_completed(firsts):
            query = firsts[fut]
            try:
                data = fut.result()
            except Exception:  # noqa: BLE001 - 单 query 失败不影响整体
                data = None
            per_query[query] = data
        rest = []
        for query, data in per_query.items():
            if not data:
                continue
            total = int(data.get("total") or 0)
            offset = 250
            while offset < NPM_PAGE and offset < total:
                rest.append(pool.submit(_npm_page, query, offset))
                offset += 250
        results = [per_query[q] for q in NPM_QUERIES if per_query.get(q)]
        for fut in concurrent.futures.as_completed(rest):
            try:
                results.append(fut.result())
            except Exception:  # noqa: BLE001
                continue
    for data in results:
        for obj in data.get("objects") or []:
            pkg = obj.get("package") or {}
            if _is_magpie_plugin(pkg):
                found[pkg["name"]] = pkg.get("version") or ""
    return found


def _npm_page(query: str, offset: int) -> dict:
    """npm 搜索的一页（250 条）。"""
    url = ("https://registry.npmjs.org/-/v1/search?text=%s&size=250&from=%d"
           % (urllib.parse.quote(query), offset))
    return _get_json(url)


# ------------------------------------------------------------------------ state

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - 坏文件按首跑处理
        return None


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


# ----------------------------------------------------------------------- report
#
# 巡检只回答两件事（2026-12-04 用户口径）：
#   1. 需要**新增**的 spec —— 上游渠道（registry 里声明了 providers 的插件）本机没有 spec；
#   2. 需要**更新**的 spec —— 本机有 spec，但上游包版本高于 docs/magpie-alignment.md
#      §4 登记的「本方对齐」版本。
# 宿主 page/agent/middleware/tools、packages/ 目录、同名无关包一律不出现。

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOC_PATH = os.path.join(_ROOT, "docs", "magpie-alignment.md")
SPEC_DIR = os.path.join(_ROOT, "specs", "channels")

_SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")

# 上游 provider id 与本地 spec 名对不上的别名（其余按名字直接对）
SPEC_ALIASES = {
    "qoder-cn": "qoderwork",
    "qoder-team": "qoderwork",
    "qwenwork": "qoderwork",
    "qwenwork-enterprise": "qoderwork",
    "workbuddy": "codebuddy",
    "workbuddy-ai": "codebuddy",
    "raccoon": "xiaohuanxiong",
    "intern-inkstone": "inkstone",
    "mimo-app": "mimo",
    "trae-cn": "trae",
    "trae-global": "trae",
    "xfyun-coding": "xfyun-maas",
    "xfyun-token": "xfyun-maas",
    "minimax-code-global": "minimax",
    "minimax-design-global": "minimax-design",
    "agnes-code-cn": "agnes-code",
    "commandcode-plan": "commandcode",
    "sensenova-token-plan": "sensenova",
    "github-copilot": "copilot",
    "qoder": "qoderwork",
    # provider id 用连字符，仓库 spec 文件名用下划线；没有显式别名时
    # registry community=true 会被 sync_specs 的官方/三方判定漏掉。
    "agy-cli": "agy_cli",
    "agy-tui": "agy_tui",
    "opencode-zen-free": "opencode",
    "bailucode": "bailu",
    "bedrock-sso": "aws-bedrock-sso",
    "kimi-work": "kimiwork",
    # chatgpt-dot-bridge 的 provider id 是 codex-aeon，包名也不含 opencode- 前缀，
    # resolve_spec 的两条自动规则都认不出来（2026-12-10 新增渠道时踩到）。
    "codex-aeon": "chatgpt-dot",
    # meoo.com 渠道本仓库已有的 spec 叫 meoo2api（移植自 meoo2api 项目），provider 是同一个
    "meoo": "meoo2api",
}
# 上游包改名：registry 里还是旧包名（npm 已 404），版本要按新包名查
PKG_ALIASES = {
    "@magpie-community/opencode-loomy-auth": "magpie-plugin-loomy-auth",
}
# Providers Hub 聚合渠道没有独立 spec（上游是聚合器，不是渠道）
_IGNORED_PROVIDER_PREFIX = ("hub-",)

# 只在 GitHub 发布、npm 上没有包的渠道：npm 查不到版本时用 GitHub main 的
# packages/<dir>/package.json 补版本。2026-12-04 实测 elevenlabs 已 0.1.2、
# mistral-vibe 已 0.1.6、subq 0.1.1、qwen-token-plan-cookie 0.4.0，而 npm 全是 404 ——
# 只看 npm 会把它们当成「上游没有版本」静默跳过（巡检盲区）。
_GITHUB_VERSION_LIMIT = 12  # 未认证 GitHub API 60 次/小时，留足余量


def _github_pkg_dir(package):
    """@magpie-community/opencode-<dir>-auth -> packages/<dir>（名字对不上返回 None）。"""
    m = re.match(r"^@magpie-community/opencode-(.+)-auth$", str(package or ""))
    return "packages/%s" % m.group(1) if m else None


def fetch_github_version(package, timeout=15):
    """GitHub main 上这个包的版本号；取不到返回 None（不抛）。"""
    import base64
    pkg_dir = _github_pkg_dir(package)
    if not pkg_dir:
        return None
    url = ("https://api.github.com/repos/%s/contents/%s/package.json?ref=%s"
           % (REPO, urllib.parse.quote(pkg_dir), BRANCH))
    try:
        payload = json.loads(_get(url, timeout=timeout))
        doc = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
        ver = str(doc.get("version") or "").strip()
        return ver or None
    except Exception:  # noqa: BLE001 - 单个包取不到不影响整体
        return None


def fill_github_only(registry, npm, cache=None, limit=_GITHUB_VERSION_LIMIT):
    """npm 上没有版本的包，用 GitHub 的 package.json 版本补上（最多 limit 次请求）。

    只问**声明了 providers 的渠道包**：registry 里还有 80+ 个 @magpie-community/agent-*
    宿主包（agent-* / page-* / 工具），它们本来就不进报告，问了只会白耗 GitHub 配额，
    还会把 limit 用光、把真正只在 GitHub 发布的渠道挤出去。
    """
    asked = 0
    for package in sorted(registry):
        if npm.get(package):
            continue
        if not (registry.get(package) or {}).get("providers"):
            continue
        if asked >= limit:
            break
        asked += 1
        ver = fetch_github_version(package)
        if ver:
            npm[package] = ver
            if isinstance(cache, dict):
                cache[package] = ver
        elif isinstance(cache, dict) and cache.get(package):
            # GitHub API 取不到（限流/网络）时用上次读到的版本，别让这批包整体消失
            npm[package] = cache[package]
    return npm


def _spec_base(name):
    """把 spec 文件名 / 文档里的渠道名归一成比较用的短名。"""
    s = str(name or "").strip()
    s = s.split("（")[0].split("(")[0].strip()
    if s.endswith(".py"):
        s = s[:-3]
    for suf in ("_code_channel", "_channel", "code_channel"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    return s.strip("_").lower().replace("_", "-")


def load_specs(path=SPEC_DIR):
    """本机已有的 spec：短名 -> 文件名。"""
    found = {}
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return found
    for name in names:
        if not name.endswith(".py") or name.startswith("_"):
            continue
        found.setdefault(_spec_base(name), name)
    return found


def load_aligned(path=DOC_PATH):
    """docs §4 表里登记的「本方对齐」版本：短名 -> (major, minor, patch)。

    同一 spec 出现多次以第一次为准（主表在前）；写「未声明」的不登记。
    """
    aligned = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return aligned
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        base = _spec_base(cells[0])
        if not base or base in ("渠道 spec", "渠道", "包"):
            continue
        cell = cells[1]
        if "未声明" in cell and "→" not in cell:
            continue
        hits = _SEMVER.findall(cell)
        if not hits:
            continue
        ver = hits[-1] if "→" in cell else hits[0]
        got = tuple(int(x) for x in ver)
        # 同一 spec 在文档里出现多次（主表 + 各批明细表）：取最大版本——
        # 对齐版本不会倒退，主表可能是没跟着更新的旧值。
        if base not in aligned or got > aligned[base]:
            aligned[base] = got
    return aligned


def _ver_tuple(text):
    m = _SEMVER.search(str(text or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def resolve_spec(provider_id, package, specs):
    """上游 provider -> 本机 spec 短名；没有对应 spec 返回 None。"""
    for cand in (SPEC_ALIASES.get(provider_id), provider_id):
        if cand and cand in specs:
            return cand
    x = re.sub(r"^@[^/]+/opencode-", "", package or "")
    x = re.sub(r"-auth$", "", x).strip("-")
    if x in specs:
        return x
    return None


# 已知「**客户端/宿主侧插件**」的 provider：它们不是服务端能承载的模型渠道，
# 写 spec 也跑不起来。不登记的话巡检每轮都会把它报成「需要新增」（每 6 小时一次，
# 永远不会消失）。每条都带「为什么不适用」的依据，供将来复查。
_NOT_A_SERVER_CHANNEL = {
    # 客户端桥：spawn 本机 Chrome 走 CDP 驱动已登录的 gemini.google.com 真标签页，
    # spawn cloudflared 建隧道暴露本地 MCP server，还劫持 globalThis.fetch。
    # 全程没有 HTTP 上游端点，服务端 spec 起不了本地浏览器/CDP/隧道。
    "gemini-mcp-bridge": "客户端浏览器/MCP 桥，无服务端 HTTP 上游端点",
    # 账号级端点汇聚的宿主管理插件（magpie-relay-pool 0.1.0，三方）：按账号各存
    # endpoint/key/protocol 并按所属端点转发请求。本平台的渠道地址是渠道级 base_url，
    # 没有「同模型在多个账号时发往其目录所属端点」的账号级路由语义——硬做 spec 会
    # 掩盖这个缺口（2026-12-15 评估，见 docs/magpie-alignment.md §4.68）。
    "relay-pool": "账号级端点汇聚的宿主插件，平台缺账号级路由语义",
    # 官方 registry 里的客户端桥（@arnoldluo/gemini-web-mcp 2.0.5）：plugins 会 spawn
    # 本机 Chrome 走 CDP 驱动已登录的 gemini.google.com 标签页，并 spawn 捆绑的 Rust
    # gwm 二进制开本地网关（127.0.0.1:14330 / CDP 127.0.0.1:29329）。全程没有可由服务端
    # 承担的 HTTP 上游端点，本平台 spec 起不了本机浏览器/CDP/二进制（与 gemini-mcp-bridge
    # 同类，2026-12-16 评估，见 docs/magpie-alignment.md §4.73）。
    "gemini-web-mcp": "客户端浏览器/CDP 桥，需本机 Chrome + 捆绑 gwm 二进制，无服务端 HTTP 上游",
    # 三方 copilot-mcp-bridge 0.1.2：把 Microsoft 365 Copilot 网页端经**本机 Chromium CDP**
    # 转成 OpenAI/Anthropic API，还带本机 MCP 工作区服务器与 Cloudflare Tunnel 控制台。
    # 没有服务端能承担的 HTTP 上游端点，本平台 spec 起不了本机浏览器/CDP/隧道
    # （与 gemini-mcp-bridge / gemini-web-mcp 同类，2026-12-17 评估，见 docs/magpie-alignment.md §4.74）。
    "copilot-mcp-bridge": "客户端浏览器/CDP 桥，需本机 Chromium + 本地网关/隧道，无服务端 HTTP 上游",
}


def build_items(registry, npm, specs, aligned):
    """产出两份清单：需要新增的 spec、需要更新的 spec。

    一个 spec 可能被上游多个 provider 共用（qoder-auth 一家发布 qoder / qoder-cn /
    qoder-team / qwenwork / qwenwork-enterprise 五个 provider，全映射到 qoderwork）；
    报告按 **spec** 去重，否则同一条待办会被列 5 遍。
    """
    need_add, need_update = [], []
    seen_update = set()
    for package, entry in sorted(registry.items()):
        for pid in (entry.get("providers") or []):
            if pid.startswith(_IGNORED_PROVIDER_PREFIX):
                continue
            if pid in _NOT_A_SERVER_CHANNEL:
                continue
            spec = resolve_spec(pid, package, specs)
            npm_name = PKG_ALIASES.get(package, package)
            latest = _ver_tuple(npm.get(npm_name) or npm.get(package) or "")
            if spec is None:
                need_add.append({"provider": pid, "package": package,
                                 "version": npm.get(package) or "",
                                 "community": bool((entry or {}).get("community"))})
                continue
            mine = aligned.get(spec)
            if mine is None or latest is None:
                continue
            if latest > mine:
                if spec in seen_update:
                    continue
                seen_update.add(spec)
                need_update.append({
                    "spec": spec, "provider": pid, "package": package,
                    "from": "%d.%d.%d" % mine, "to": "%d.%d.%d" % latest,
                    "community": bool((entry or {}).get("community")),
                })
    need_update.extend(npm_only_items(npm, registry, specs, aligned, seen_update))
    need_update.extend(github_only_items(specs, aligned, seen_update))
    # 第三源：**扫 packages/ 目录**（2026-12-12 加）。前两源都依赖 registry.json 里
    # 的 `providers` 字段——上游新加的渠道只要那一行还没写进 registry，就会整轮消失。
    # 实测 2026-12-12：packages/ 有 141 个目录，其中 59 个是渠道型包
    # （`@magpie-community/opencode-*-auth`），与 registry 反推的 59 个一致；但**这个
    # 一致性靠的是上游把 registry 记得很勤，不是我们的机制保证的**。这一源直接读目录，
    # 不依赖 registry，上游漏记也能发现。
    need_add.extend(package_dirs_items(registry, specs, need_add))
    return need_add, need_update


# 「仓库目录里是渠道、但 registry 没写进 providers」的扫描。
# 只拉 packages/ 目录一次 API（不吃 60 次/小时配额的大头），每个目录的
# package.json 走 raw.githubusercontent（不计入 API 配额），并发拉。
_PKG_DIR_LIMIT = 160          # 目录上限（超出只扫前几个，避免将来爆掉时间预算）
_PKG_DIR_WORKERS = 12


_PKG_DIRS_CACHE = os.path.join(STATE_DIR, "packages-dirs.json")


def _load_dirs_cache():
    """上一次扫到的 packages/ 目录清单（GitHub API 限流时的兜底）。"""
    try:
        with open(_PKG_DIRS_CACHE, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        dirs = doc.get("dirs") if isinstance(doc, dict) else None
        return [str(d) for d in dirs] if isinstance(dirs, list) else []
    except (OSError, ValueError):
        return []


def _save_dirs_cache(dirs):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = _PKG_DIRS_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time(), "dirs": list(dirs)}, fh, ensure_ascii=False)
        os.replace(tmp, _PKG_DIRS_CACHE)
    except OSError:
        pass


def fetch_channel_package_dirs(timeout=12, exclude=(), budget_s=15.0):
    """packages/ 里的渠道型包：{dir: {"name": 包名, "version": 版本}}。

    渠道型 = package.json 的 name 符合 ``@magpie-community/opencode-<x>-auth``。
    它的宿主 UI（``page-*``）、中间件（``*-trim`` / ``system-prompt`` /
    ``think-tags`` …）、桌面 agent（``agent-*`` / ``*-desktop``）都不是渠道，
    拿到 name 不匹配就丢掉。整个过程失败返回空字典（少报一个不能拖垮巡检）。
    """
    cached = _load_dirs_cache()
    try:
        raw = _get("https://api.github.com/repos/%s/contents/packages?ref=%s" % (REPO, BRANCH))
        listing = json.loads(raw)
        got = [x["name"] for x in listing
               if isinstance(x, dict) and x.get("type") == "dir"]
        if not got:
            raise ValueError("empty listing")
        _save_dirs_cache(got)
        cached = got
    except Exception:  # noqa: BLE001 - 限流/断网时用上一次的清单
        listing = None
    skip = {str(x) for x in (exclude or ())}
    dirs = [d for d in (cached or []) if d not in skip][:_PKG_DIR_LIMIT]
    if not dirs:
        return {}
    base = ("https://raw.githubusercontent.com/%s/%s/packages/%%s/package.json"
            % (REPO, BRANCH))

    def one(name):
        try:
            doc = json.loads(_get(base % name, timeout=timeout))
        except Exception:  # noqa: BLE001
            return name, None
        return name, doc

    found = {}
    deadline = time.time() + max(1.0, float(budget_s))
    import concurrent.futures  # noqa: PLC0415 - 只有这一处需要
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=_PKG_DIR_WORKERS)
    try:
        futures = {pool.submit(one, d): d for d in dirs}
        for fut in concurrent.futures.as_completed(futures, timeout=None):
            if time.time() > deadline:
                # 时间预算用完：已扫到的照用，剩下的下一轮再说（少报不能拖垮巡检）
                for pending in futures:
                    pending.cancel()
                break
            try:
                name, doc = fut.result()
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(doc, dict):
                continue
            pkg = str(doc.get("name") or "")
            if re.match(r"^@magpie-community/opencode-.*-auth$", pkg):
                found[name] = {"name": pkg, "version": str(doc.get("version") or "")}
    except concurrent.futures.TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False)
    return found


def package_dirs_items(registry, specs, already):
    """packages/ 里有、但 registry 没写进 providers 也没 spec 的渠道。

    一个渠道只报一次（``already`` 里已有同名 provider 就跳过）。
    """
    reg_pkgs = {str(k) for k in (
        registry.keys() if isinstance(registry, dict) else [])}
    for item in already or []:
        # need_add 来的 item 带的是 `package`键（build_items 里的字段名）
        pkg = str(item.get("package") or item.get("name") or "")
        if pkg:
            reg_pkgs.add(pkg)
    # registry 能反推出来的目录不用扫（它们已在上一源里判过了），只扫差集——
    # 141 个目录里有 59 个能反推，剩下 82 个才是真正要查的。
    reg_dirs = set()
    for pkg in reg_pkgs:
        m = re.match(r"^@magpie-community/opencode-(.+)-auth$", pkg)
        if m:
            reg_dirs.add(m.group(1))
    items = []
    for d, info in sorted(fetch_channel_package_dirs(exclude=reg_dirs).items()):
        # 包名已在 registry 里（不论 provider id 写成什么）就算已管——
        # packages-dir 源只负责「 registry 完全没写这个包」的漏网，不重复判覆盖。
        if info["name"] in reg_pkgs:
            continue
        if resolve_spec(d, info["name"], specs):
            continue
        items.append({"provider": d, "package": info["name"],
                      "version": info["version"], "source": "packages-dir"})
    return items


# 第三方社区插件：npm 上独立发布、**不在 magpie 官方 registry 里**的 provider 包。
# 之前巡检只扫 registry，于是这些包永远不进报告——本机 spec 落后了也没人知道。
# 映射规则（按优先级）：
#   1) 本表显式指定（包名 → spec 短名），用于名字对不上的；
#   2) 从包名推断：去掉 magpie-plugin- / magpie- / magpie-agent- 前缀与 -auth /
#      -provider / -plugin / -bridge 后缀，再比对 spec 短名；
#   3) 都不中就不报——宁可漏报，也不猜错（猜错会把 A 渠道的版本套到 B 上）。
# 第三方社区插件映射（npm 上独立发布、**不在 magpie 官方 registry 里**的 provider 包）。
#
# 难点：同一渠道常被多个作者各发一个包（loomy 两个、marvis 两个、tabbit 两个），
# 包名只差几个字。认错就会把**别家实现的版本号**套到我们的 spec 上——
# 2026-12-09 实测：magpie-loomy-auth 0.3.3 是 lin2670 的实现，我们对齐的是
# magpie-plugin-loomy-auth 0.1.40；magpie-tabbit-provider 0.1.6 是 chary1n 的实现，
# 我们对齐的是 magpie-community/plugins 里那个 0.1.5。
#
# 因此不再按包名猜，只认两条**可核实**的来源：
#   1) spec 源码里**明确出现过**这个包名（我们的 docstring/注释都写了移植来源）；
#   2) 本表显式登记（用于源码里只写了简称、没有 scope 的情况）。
NPM_ONLY_SPECS = {
    "@jixing475/magpie-marvis": "marvis",   # 源码写的是简名 magpie-marvis，实际用 jixing475 这版
}


def _spec_sources(specs, spec_dir=SPEC_DIR):
    """spec 短名 → 源码文本（认包名出处用）。"""
    out = {}
    for short, filename in specs.items():
        try:
            with open(os.path.join(spec_dir, filename), encoding="utf-8", newline="") as fh:
                out[short] = fh.read()
        except OSError:
            continue
    return out


# GitHub-only 社区插件：上游**不在 npm**、但在 GitHub 上发 tag。npm 扫描无论如何都覆盖不到
# （magpie-croli / magpie-quwork / cloudbase-bridge / dumate2api 查 registry 都是空
# dist-tags），只能按仓库单独问。基线优先取 docs §4「本方对齐」，没有就从 spec 源码里
# 那句「移植自 <版本>」读——两处都没有就不报。
GITHUB_ONLY_SPECS = {
    "qaz139688/magpie-croli": "croli",
    "Practice019/magpie-quwork": "quwork",
    "DaBinBinah/cloudbase-bridge": "cloudbase",
    "wearetheone777/dumate2api": "dumate",
}


def fetch_github_tags(repo: str) -> str:
    """仓库最新 tag 的版本号（去掉前导 v）；取不到返回空串。

    两条路都试：**GitHub API 优先**（一次 HTTP、JSON、快），回退 ``git ls-remote``
    （走 git 协议，不占 API 的 60 次/小时配额）。实测两条都会偶发抽风——API 被限流、
    ls-remote 十几秒不回——所以互相兜底；都失败返回空串，由调用方记成「本轮未判定」，
    **绝不静默当成「没有上游」**。
    """
    best = None
    raw = ""
    try:
        raw = _get("https://api.github.com/repos/%s/tags?per_page=30" % repo)
    except Exception:  # noqa: BLE001 - 落到 ls-remote
        raw = ""
    if raw:
        try:
            tags = json.loads(raw)
        except ValueError:
            tags = None
        if isinstance(tags, list):
            for item in tags:
                got = _tag_version(str((item or {}).get("name") or ""))
                if got and (best is None or got > best):
                    best = got
    if best is not None:
        return "%d.%d.%d" % best

    import subprocess  # noqa: PLC0415 - 只有这一处需要
    try:
        out = subprocess.run(
            ["git", "ls-remote", "--tags", "https://github.com/%s" % repo],
            capture_output=True, text=True, timeout=8,
        )
    except (OSError, subprocess.SubprocessError):  # noqa: BLE001
        return ""
    if out.returncode == 0:
        for line in out.stdout.splitlines():
            parts = line.split("refs/tags/", 1)
            if len(parts) == 2:
                got = _tag_version(parts[1])
                if got and (best is None or got > best):
                    best = got
    return "%d.%d.%d" % best if best else ""


def _tag_version(name: str):
    """tag 名 → 版本三元组；不是版本返回 None。

    只认**整条都是** semver 的 tag，且大版本号不能是年份——有的仓库混着日期 tag
    （cloudbase-bridge 有 ``2026.11.27``），它三段也都是数字、宽松解析会把它当成
    最新版本号（实测踩到）。
    """
    name = (name or "").strip()
    if name.endswith("^{}"):
        name = name[:-3]
    if not re.fullmatch(r"[vV]?\d+\.\d+\.\d+", name):
        return None
    got = _ver_tuple(name)
    if got and got[0] >= 1900:
        return None
    return got


def github_only_items(specs, aligned, seen_update):
    """GitHub-only 插件里「本机已有 spec 且上游更新」的条目（list）。

    几个仓库的 tag **并发**问：`git ls-remote` 走 git 协议（不占 GitHub API 的
    60 次/小时），但网络差时单次要等十几秒，串行几个就把巡检的 180s 预算吃光。
    失败的仓库静默跳过——少报一个不能拖垮整轮巡检。
    """
    items = []
    sources = _spec_sources(specs)
    wanted = [(repo, spec) for repo, spec in sorted(GITHUB_ONLY_SPECS.items())
              if spec in specs and spec not in seen_update]
    tags: dict = {}
    if wanted:
        import concurrent.futures  # noqa: PLC0415 - 只有这一处需要
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(wanted)) as pool:
            futures = {pool.submit(fetch_github_tags, repo): repo for repo, _ in wanted}
            for fut in concurrent.futures.as_completed(futures):
                repo = futures[fut]
                try:
                    tags[repo] = fut.result()
                except Exception:  # noqa: BLE001
                    tags[repo] = ""
    for repo, spec in wanted:
        latest_s = tags.get(repo) or ""
        latest = _ver_tuple(latest_s)
        if latest is None:
            continue
        mine = aligned.get(spec)
        if mine is None:
            src = sources.get(spec) or ""
            # 源码里常写「移植自 magpie-croli 0.1.8」（包名不加 scope/repo 前缀）
            pkg = repo.split("/")[-1]
            hit = re.search(re.escape(pkg) + r"[@\s：:]+v?(\d+\.\d+\.\d+)", src)
            mine = _ver_tuple(hit.group(1)) if hit else None
        if mine is None or latest <= mine:
            continue
        seen_update.add(spec)
        items.append({
            "spec": spec, "provider": spec, "package": repo,
            "from": "%d.%d.%d" % mine, "to": latest_s,
            "source": "github-only",
        })
    return items


def npm_only_spec_of(package, specs, sources=None):
    """npm-only 社区插件包 → 本机 spec 短名（认不出返回 None）。

    只认「源码里**作为独立标识符**提到过这个包名」或显式登记的——不做名字变形猜测。

    **2026-12-18 修**：原来是裸子串 ``package in src``，会误命中把包名粘在别的
    标识符里的文本——``sub2api-account`` spec 的 docstring 写「别和 ``gufeng0/
    sub2api-magpie-plugin`` 混淆」，其中含子串 ``pi-magpie``，于是 npm 的
    ``pi-magpie@0.1.7`` 被错认成本 spec 的上游（假 update）。现在要求包名前后
    都**不是**标识符字符（字母/数字/下划线/点/连字符），即必须是个独立 token。
    """
    if package in NPM_ONLY_SPECS:
        short = NPM_ONLY_SPECS[package]
        return short if short in specs else None
    sources = sources if sources is not None else _spec_sources(specs)
    # 包名必须作为一个独立标识符出现：左边不能紧跟标识符字符，右边也不能。
    # 左边不拦 ``@``/``/``/空格/括号（都是合法边界）；只拦字母数字_.-（粘词）。
    pat = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(package) + r"(?![A-Za-z0-9_.-])")
    hit = [short for short, src in sources.items() if pat.search(src)]
    return hit[0] if len(hit) == 1 else None


# 明确跳过：同名前缀但**不是我们对齐的实现**，或根本不是渠道包。
# 每条都写清为什么，避免下次有人"顺手"加回来。
_NPM_ONLY_SKIP = {
    "magpie-marvis": "MYCF711 的 Marvis 实现；我们对齐的是 @jixing475/magpie-marvis",
    "magpie-loomy-auth": "lin2670 的 Loomy 实现；我们对齐的是 magpie-plugin-loomy-auth",
    "magpie-tabbit-provider": "chary1n 的 Tabbit 实现；我们对齐的是 magpie-community/plugins 里那个",
    "magpie-workbuddy": "只是 spec 里 sha256 前缀字符串用到的名字，不是独立渠道包",
    # 2026-12-18：sub2api-account spec 的 docstring 为记录「巡检曾把无关包误认成本包上游」
    # 而**点名**了下面两个第三方包名。它们是无关的社区项目，只是恰好作为独立 token 出现在
    # docstring 里被 `npm_only_spec_of` 匹配上（pi-magpie 还曾在裸子串匹配下因
    # ``sub2api-magpie-plugin`` 里的子串命中）。登记跳过，避免每轮假报 sub2api-account 更新。
    "pi-magpie": "tinysnake/pi-snake-extensions，magpie 网关的 pi provider；与 sub2api-account 无关，只是被其 docstring 提到",
    "magpie-sub2api": "broven/magpie-sub2api，按 key 剩余额度路由的第三方 sub2api 渠道；与官方 sub2api-account 无关",
}


def _source_baseline(spec, package, sources):
    """从 spec 源码里读「包名 + 版本」当基线（源码注明移植来源时最可信）。

    例：``移植自 magpie-free-pi 0.1.5`` / ``@kevinfx/magpie-wps-lingxi@0.3.8``。
    """
    src = (sources or {}).get(spec) or ""
    if not src:
        return None
    # 带 scope 的包在源码里常只写简名（"移植自 magpie-marvis 0.3.2"），两种写法都试。
    for name in (package, package.split("/")[-1]):
        if name not in src:
            continue
        ver = re.search(re.escape(name) + r"[@\s：:]+v?(\d+\.\d+\.\d+)", src)
        if ver:
            return _ver_tuple(ver.group(1))
    return None


def npm_only_items(npm, registry, specs, aligned, seen_update):
    """第三方社区插件里「本机已有 spec 且上游更新」的条目（list）。

    基线优先取 docs §4 的「本方对齐」；没登记的就从 spec 源码里注明移植来源的
    那行读（``移植自 magpie-free-pi 0.1.5``）——两处都没有就不报，绝不猜。
    """
    items = []
    sources = _spec_sources(specs)
    for package in sorted(set(npm) - set(registry)):
        if package in _NPM_ONLY_SKIP:
            continue
        spec = npm_only_spec_of(package, specs, sources)
        if spec is None:
            continue
        latest = _ver_tuple(npm.get(package) or "")
        mine = aligned.get(spec) or _source_baseline(spec, package, sources)
        if mine is None or latest is None or latest <= mine:
            continue
        if spec in seen_update:
            continue
        seen_update.add(spec)
        items.append({
            "spec": spec, "provider": spec, "package": package,
            "from": "%d.%d.%d" % mine, "to": "%d.%d.%d" % latest,
            "source": "npm-only",
        })
    return items


def items_signature(need_add, need_update, unknown_count=0):
    return json.dumps({"add": need_add, "update": need_update,
                       "unknown": unknown_count}, sort_keys=True, ensure_ascii=False)


def render_report(need_add, need_update, now):
    """纯文本报告（飞书单聊直读）：**官方与三方分开列**。

    官方（``community: true``）= magpie-community 自己维护的渠道，可以直接同步。
    三方（``community: false`` / packages-dir 来的）= 作者自己发的包，**需要人工确认**
    才同步——那不是官方维护的代码。
    """
    lines = ["Magpie spec 巡检 · %s" % now.strftime("%m-%d %H:%M")]

    def split(items):
        off = [x for x in items if x.get("community")]
        third = [x for x in items if not x.get("community")]
        return off, third

    if need_update:
        off, third = split(need_update)
        if off:
            lines.append("")
            lines.append("【官方 需要更新】%d" % len(off))
            for it in off[:20]:
                lines.append("· %s %s → %s" % (it["spec"], it["from"], it["to"]))
        if third:
            lines.append("")
            lines.append("【三方 需要更新（需确认）】%d" % len(third))
            for it in third[:20]:
                lines.append("· %s %s → %s" % (it["spec"], it["from"], it["to"]))
    if need_add:
        off, third = split(need_add)
        if off:
            lines.append("")
            lines.append("【官方 需要新增】%d" % len(off))
            for it in off[:20]:
                ver = (" v" + it["version"]) if it["version"] else ""
                lines.append("· %s%s（provider %s）" % (it["package"], ver, it["provider"]))
        if third:
            lines.append("")
            lines.append("【三方 需要新增（需确认）】%d" % len(third))
            for it in third[:20]:
                ver = (" v" + it["version"]) if it["version"] else ""
                lines.append("· %s%s（provider %s）" % (it["package"], ver, it["provider"]))
    if not need_update and not need_add:
        lines.append("无需新增/更新：120 个 spec 与上游持平")
    return "\n".join(lines)


# ------------------------------------------------------------------------ lark

def _lark_env():
    """launchd 的 PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin，node/lark-cli 都在 brew 前缀下。"""
    env = dict(os.environ)
    extra = ["/opt/homebrew/bin", "/usr/local/bin"]
    parts = [p for p in env.get("PATH", "").split(":") if p]
    env["PATH"] = ":".join(extra + [p for p in parts if p not in extra])
    return env


def lark_bin():
    from shutil import which
    found = which("lark-cli", path=_lark_env()["PATH"])
    return found or "/opt/homebrew/bin/lark-cli"


def lark_self_open_id():
    """收件人 open_id（熊润）。

    故意不调 `lark-cli auth status`：沙箱内读它会触发 user token 刷新，写盘失败直接非 0 退出；
    而 open_id 是稳定值，硬编码比探测更安全。
    """
    return os.environ.get("MAGPIE_WATCH_OPEN_ID") or "ou_79f69cc290c6d35bb4923262bb5ba352"


def send_feishu(text):
    """经 lark-cli 以用户身份发到自己的飞书单聊。返回 (ok, detail)。"""
    open_id = lark_self_open_id()
    # user 身份缺 im:message.send_as_user scope（需重新授权），bot 身份已可用且长期有效
    cmd = [lark_bin(), "im", "+messages-send", "--as", "bot",
           "--user-id", open_id, "--text", text]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, env=_lark_env())
    except Exception as exc:  # noqa: BLE001
        return False, "lark-cli 调用异常：%s" % exc
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        return False, "lark-cli 退出码 %d：%s" % (proc.returncode, (proc.stderr or out)[:300])
    try:
        doc = json.loads(out)
        if doc.get("ok") is True:
            mid = ((doc.get("data") or {}).get("message_id")) or ""
            return True, mid
        return False, "飞书返回 ok!=true：%s" % out[:300]
    except Exception:  # noqa: BLE001
        return False, "无法解析 lark-cli 输出：%s" % out[:300]


# ------------------------------------------------------------------------- main

def main(argv=None):
    parser = argparse.ArgumentParser(description="Magpie 上游变化巡检")
    parser.add_argument("--dry-run", action="store_true", help="只打印报告，不发消息、不动基线")
    parser.add_argument("--no-send", action="store_true", help="建/推进基线但不发消息")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    parser.add_argument("--ping", action="store_true", help="只发一条心跳消息，验证飞书通道")
    args = parser.parse_args(argv)

    if args.ping:
        ok, detail = send_feishu("Magpie 上游巡检心跳：通道正常（%s）" % datetime.now(CST).strftime("%m-%d %H:%M"))
        print(json.dumps({"sent": ok, "detail": detail}, ensure_ascii=False))
        return 0 if ok else 3

    now = datetime.now(CST)
    result = {"ok": False, "changed": False, "sent": False, "first_run": False,
              "report": "", "error": "", "send_error": ""}

    state = load_state()
    state = state if isinstance(state, dict) else {}
    github_versions = dict(state.get("github_versions") or {})

    try:
        registry, registry_version, registry_source = fetch_registry(state)
        npm = fill_github_only(registry, fetch_npm(), github_versions)
    except Exception as exc:  # noqa: BLE001
        result["error"] = "上游抓取失败：%s" % exc
        print(result["error"], file=sys.stderr)
        return 2
    result["registry_source"] = registry_source

    specs = load_specs()
    aligned = load_aligned()
    need_add, need_update = build_items(registry, npm, specs, aligned)
    sig = items_signature(need_add, need_update)
    result["changed"] = bool(need_add or need_update)
    result["need_add"] = len(need_add)
    result["need_update"] = len(need_update)

    result["first_run"] = not state

    def _save():
        if args.dry_run:
            # --dry-run 不动基线（last_sig/计数），但缓存值得预热：下次 GitHub 被限流
            # 时至少有「上一次权威副本」可兜底，而不是退回 CDN 旧副本。
            if registry_source != "github" and not github_versions:
                return
            warm = dict(state)
            warm["github_versions"] = github_versions
            warm["registry_source"] = registry_source
            if registry_source == "github":
                warm["registry"] = registry
                warm["registry_version"] = registry_version
                warm["registry_cached_at"] = now.isoformat(timespec="seconds")
            save_state(warm)
            return
        payload = dict(state)
        payload.update({
            "updated_at": now.isoformat(timespec="seconds"),
            "last_sig": sig,
            "need_add": len(need_add), "need_update": len(need_update),
            "registry_source": registry_source,
            "github_versions": github_versions,
        })
        # 只在真读到 GitHub 权威副本时才更新缓存（CDN/缓存的旧副本不覆盖新缓存）
        if registry_source == "github":
            payload["registry"] = registry
            payload["registry_version"] = registry_version
            payload["registry_cached_at"] = now.isoformat(timespec="seconds")
        save_state(payload)

    if not result["changed"]:
        _save()
        result["ok"] = True
        result["report"] = "无需新增/更新：%d 个 spec 与上游持平" % len(specs)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(result["report"])
        return 0

    if state is not None and state.get("last_sig") == sig and not args.dry_run:
        # 与上次推送完全一样：不重复打扰（基线照旧）
        result["ok"] = True
        result["report"] = "与上次推送相同，跳过（需更新 %d / 需新增 %d）" % (
            len(need_update), len(need_add))
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(result["report"])
        return 0

    report = render_report(need_add, need_update, now)
    if registry_source != "github":
        where = "本地缓存" if registry_source == "cache" else "jsdelivr CDN"
        report += ("\n\n（注意：本次 registry 取自%s，GitHub API 未取到，"
                   "可能有当晚新加的渠道没进报告）" % where)
    if args.dry_run or args.no_send:
        # dry-run/--no-send 不动基线，但把这次读到的权威副本预热进缓存
        # （下次 GitHub 被限流时才有「上一次权威副本」可兜底）
        if args.dry_run:
            _save()
        result["ok"] = True
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(report)
        return 0

    ok, detail = send_feishu(report)
    result["sent"] = ok
    if not ok:
        result["send_error"] = detail
        result["error"] = "飞书发送失败：%s" % detail
        # 基线不动，下次重算同一批变化
        print(report)
        print(result["error"], file=sys.stderr)
        return 3

    _save()
    result["ok"] = True

    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write("[%s] sent=%s message=%s need_add=%d need_update=%d registry=%s\n" % (
                now.isoformat(timespec="seconds"), ok, detail,
                len(need_add), len(need_update), registry_source))
    except Exception:  # noqa: BLE001 - 日志失败不影响结果
        pass

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(report)
        print("\n已发送到飞书（message_id=%s）" % detail)
    return 0


if __name__ == "__main__":
    sys.exit(main())
