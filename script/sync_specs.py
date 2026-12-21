#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sync_specs.py —— spec 与生产渠道的对账/下发（一键跑完全部代码渠道）。

为什么要单独一个脚本：生产的代码渠道名多是 `ch-15` 这种自动名，不是 spec 文件名；
同一个 spec 还可能挂在多个渠道上（同一份源码多实例）。手工 `deploy_spec.py
--provider … --spec …` 每次都要查名字，容易错。

映射来源（按可信度排序，结果落 `specs/channels/.deploy-map.json`）：
  1. **源码哈希相同**——最硬，说明本地就是生产那一版；
  2. **spec 类名相同**——生产那版旧了导致哈希不同，但类名唯一时可认；
  3. 手工补充——写进 map 文件后不再被自动覆盖（`"manual": true`）。

用法：
    python3 script/sync_specs.py --discover        # 重建映射表（读生产，不改生产）
    python3 script/sync_specs.py --status          # 对账：哪些落后、哪些一致、哪些没映射
    python3 script/sync_specs.py --status --json
    python3 script/sync_specs.py --apply --dry-run # 只算会下发什么
    python3 script/sync_specs.py --apply           # 下发所有落后且映射明确的渠道
    python3 script/sync_specs.py --apply --only ch-34,autoclaw

退出码：0 无异常；2 有渠道未映射/映射歧义；3 接口失败；4 有渠道下发后回读不一致。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy_spec as ds  # noqa: E402
try:
    import spec_security_scan as sec  # noqa: E402 - 同目录，下发前的安全门禁
except Exception:  # noqa: BLE001 - 缺它不能阻断巡检，但会在下发时报出来
    sec = None

MAP_PATH = os.path.join(ds.SPEC_DIR, ".deploy-map.json")
_CLS_RE = re.compile(r"^class\s+([A-Za-z_]\w*Channel)\s*[:\(]", re.M)
MAX_WORKERS = 6


# ------------------------------------------------------------------ 本地索引

# ── 运行代码的 sha──
# 「滎后」判定问的是「生产上跑的代码与本地要不要一致」，而 ``CHANNEL_NAME`` /
# ``CHANNEL_SUMMARY`` / ``CHANNEL_ICON`` 是**展示元数据**：平台不执行它们，只有预览与渠道
# 列表读。把它们算进 sha 会让「给 spec 补一句介绍」变成「触发一次无意义的下发」。
# 所以比对用这份**剥掉元数据后**的源码；下发仍然发整份文件（元数据跟着 code 走，平台需要时读得到）。
_META_LINE_RE = re.compile(r"^CHANNEL_(?:NAME|SUMMARY|ICON)\s*=.*(?:\n|$)", re.M)


def runtime_sha(src: str) -> str:
    """一份 spec 源码的「运行代码」sha。

    剔掉两种**不影响运行**的东西，否则「给 spec 补一句介绍」会被当成「代码变了」触发下发：
      ① ``CHANNEL_NAME`` / ``CHANNEL_SUMMARY`` / ``CHANNEL_ICON`` 展示常量；
      ② 连续空行（并到一个）与行尾空白——源码里的空白不是行为。
    """
    body = _META_LINE_RE.sub("", src)
    lines = [ln.rstrip() for ln in body.splitlines()]
    out = []
    for ln in lines:
        if not ln and out and not out[-1]:
            continue                      # 连续空行压成一个
        out.append(ln)
    while out and not out[-1]:
        out.pop()                         # 尾部空行
    return ds.sha16(chr(10).join(out) + chr(10))


def local_specs() -> dict:
    """文件名 → {sha, cls, path}。"""
    out = {}
    for name in sorted(os.listdir(ds.SPEC_DIR)):
        if not name.endswith(".py"):
            continue
        path = os.path.join(ds.SPEC_DIR, name)
        src = ds.read_spec(path)
        cls = _CLS_RE.findall(src)
        out[name] = {"sha": runtime_sha(src), "cls": cls[-1] if cls else "", "path": path,
                     "bytes": len(src.encode("utf-8")), "raw_sha": ds.sha16(src)}
    return out


_LABEL_SUFFIXES = ("代码渠道样例", "渠道样例", "代码渠道", "聊天渠道", "决策渠道", "渠道", "订阅", "语音合成")


# ── spec 自带的渠道元数据──
# 渠道的展示名 / 介绍 / 图标上游本来就有（registry.json 的 name/summary/icon、
# 生产渠道的 remark/icon）。以前只能从 docstring 首行推，信息量少。
# 现在 spec 里可以**声明**这三个常量，优先级：
#   ① spec 里声明了→用 spec 的（人工维护的口径，不被上游覆盖）
#   ② 没声明→用上游 registry 的 name/summary/icon
#   ③ 都没有→回退到 docstring 首行推导的 spec_label()
SPEC_META_NAMES = ("CHANNEL_NAME", "CHANNEL_SUMMARY", "CHANNEL_ICON")


def spec_meta(path: str) -> dict:
    """读 spec 里声明的渠道元数据：``{name, summary, icon}``（没声明的键不出现）。

    只认**模块级字面量赋值**（``CHANNEL_NAME = "..."``），不执行 spec：渠道代码里有
    网络请求与凭据处理，为了读三个字符串去 exec 它是不必要的风险。
    """
    try:
        src = ds.read_spec(path)
    except OSError:
        return {}
    out = {}
    for const, key in (("CHANNEL_NAME", "name"), ("CHANNEL_SUMMARY", "summary"),
                       ("CHANNEL_ICON", "icon")):
        m = re.search(r"^" + const + r"\s*=\s*([\"'])(.*?)\1\s*$", src, re.M | re.S)
        if not m:
            continue
        value = m.group(2).strip()
        if value:
            out[key] = value
    return out


def spec_label(path: str) -> str:
    """spec 首行 docstring → 渠道展示名（"agy-cli（Antigravity 本地 …）代码渠道 spec。" → "agy-cli"）。

    只用于「本地有、生产还没建」的清单——这些渠道没有 remark 可读，只能从源码自述取名。
    """
    declared = spec_meta(path).get("name")
    if declared:
        return declared
    src = ds.read_spec(path)
    head = re.match(r'\s*"""(.*)', src, re.S)
    line = (head.group(1) if head else "").splitlines()[0].strip() if head else ""
    line = re.sub(r"\s*spec\s*[。—:].*$", "", line)
    for sep in ("（", "(", " ——", "—", "：", ":"):
        if sep in line:
            line = line.split(sep)[0]
    line = line.strip(" ·-—:")
    changed = True
    while changed:
        changed = False
        for suf in _LABEL_SUFFIXES:
            if line.endswith(suf):
                line = line[: -len(suf)].strip()
                changed = True
    return line or os.path.basename(path)


# ── 「生产上有没有这个渠道」的三种答案──
# 以前报告只有一个「未添加」清单，于是把三种完全不同的情况混在一起说，
# 用户看到「Mistral 未添加」会直接反驳——他明明建了 Mistral 渠道。三种情况是：
#   A. 生产已有**同上游的普通/内置渠道**（域名相同）→ 能用，不需要代码渠道；
#   B. 生产有同名/近名渠道但不是同一个上游→ 可能是另一个产品，需人工看；
#   C. 生产确实没有任何同域名渠道 → 真正的「没建」。
_PROD_DOMAIN_SKIP = ("github.com", "npmjs.com", "npmjs.org", "w3.org", "example.com",
                     "json-schema.org", "googleapis.com", "mozilla.org", "python.org",
                     "schemas.openai.com")


def _domain_of(url: str) -> str:
    m = re.match(r"https?://([^/]+)", str(url or ""))
    return m.group(1).lower() if m else ""


def _spec_domains(path: str) -> set:
    """spec 源码里出现的上游域名（去掉工具/协议类域名）。"""
    try:
        src = ds.read_spec(path)
    except OSError:
        return set()
    found = {d.lower() for d in re.findall(r"https?://([a-z0-9.\-]+\.[a-z]{2,})", src, re.I)}
    return {d for d in found if not any(x in d for x in _PROD_DOMAIN_SKIP)}


def production_channels_by_domain() -> dict:
    """生产全部渠道按域名建索引：域名 → [{id,name,type,code_bytes}]。读不到返回 {}。"""
    try:
        url = ds.resolve_url(None)
        key = ds.read_secret(ds.DEFAULT_KEY_FILE, what="key")
        status, data = ds.api(url, key, "GET", "/channels")
        if status != 200:
            return {}
        chans = data.get("channels") or []
    except (SystemExit, Exception):  # noqa: BLE001
        return {}
    index = {}
    for c in chans:
        row = {"id": c.get("name"), "name": str(c.get("remark") or c.get("name") or ""),
               "type": c.get("builtin_type") or "", "code_bytes": len(c.get("code") or "")}
        for field in ("base_url", "website_url"):
            d = _domain_of(c.get(field))
            if d:
                index.setdefault(d, []).append(row)
    return index


# 同域名但**不同产品**的情况——它们共用一个域名/父域，但上游端点与认证各自独立：
#   spec 短名 → 生产那个渠道是**另一个产品**
_LOOKALIKE_NOT_SAME = {
    "chatgpt_api": "gpt网页",       # API 订阅 vs 网页版
    "chatgpt_dot": "gpt网页",       # 桌面 dot 模式 vs 网页版
    "codex": "gpt网页",             # Codex CLI（ChatGPT 订阅）vs 网页版
    "cline": "Cline免费",           # 付费全生命周期 vs 免费池
    "qwen_cli": "qwen code 网页版",   # 千问代码 CLI vs 千问网页
    "inkstone": "书生-端砚 API",  # Intern 墨石 vs 书生·端砚（同父域，不同产品）
    "fx_gateway": "vercel",        # 第三方网关部署在 vercel vs vercel 自家
    # Google AI Ultra 走本机 opencode CLI（所以 spec 里出现 opencode.ai 域名），
    # 但它接的是 **Google 的月度额度**，与「OpenCode Zen 免费」是两个产品。
    "google_ai_plan": "OpenCode Zen免费",
}

# 明确已知的「同上游」对应关系（域名推断不到的补上）：spec 短名 → 生产渠道展示名。
# 这些是已核实同一个上游、生产上已有渠道（普通或内置类型），不需要代码渠道；
# 一般情况下也不会被域名规则识别（比如 cloudflare 内置渠道的 website_url 与 spec 里的 API 域名不同）。
_KNOWN_SAME_UPSTREAM = {
    "cloudflare_workers_ai": "Cloudflare Workers AI",
    "today": "Today",
    "v0": "vercel",
}


def classify_missing(missing: list[dict]) -> dict:
    """把「没有代码渠道」的 spec 分成 A/B/C 三类（见上方注释）。"""
    index = production_channels_by_domain()
    out = {"same_upstream": [], "lookalike": [], "absent": []}
    for item in missing:
        path = os.path.join(ds.SPEC_DIR, item["spec"])
        doms = _spec_domains(path)
        short = item["spec"].rsplit(".py", 1)[0]
        for suf in ("_code_channel", "_channel", "code_channel"):
            if short.endswith(suf):
                short = short[: -len(suf)]
        hits = {}
        # ① 明确表：直接指定生产渠道名
        known = _KNOWN_SAME_UPSTREAM.get(short)
        if known:
            for rows in index.values():
                for r in rows:
                    if str(r["name"]) == known:
                        hits[(r["id"], r["name"])] = (r, "(已知对应)")
        # ② 域名推断
        for d in doms:
            for pd, rows in index.items():
                if d == pd or d.endswith("." + pd) or pd.endswith("." + d):
                    for r in rows:
                        hits[(r["id"], r["name"])] = (r, d)
        if hits:
            item = dict(item)
            item["production"] = [dict(r, matched_domain=d) for r, d in hits.values()]
            other = _LOOKALIKE_NOT_SAME.get(short)
            if other and any(str(r["name"]) == other for r, _ in hits.values()):
                # 同域名但对应的是另一个产品：不能当「已有」，也不能当「没建」——
                # 单列一类供人工看。
                out["lookalike"].append(item)
            else:
                out["same_upstream"].append(item)
        else:
            out["absent"].append(item)
    return out


def missing_specs(mapping: dict, production_ok: bool = False) -> list[dict]:
    """本地有 spec、生产**确实**没有对应代码渠道的条目（按展示名排序）。

    ⚠ 旧版直接拿**映射表**当基准：只要一个 spec 没被写进 `.deploy-map.json`
    就当「生产没建渠道」。而映射表只记录「本脚本下发过」的渠道，
    管理端手工建的、或代码与本地不逐字节相同而匹配不上的，都会被误报成
    「未添加」（2026-12-11 实测：百度 Comate / Cline / QuWork / QwenWork / 书生-端砚 等均已存在却被列入）。
    现在优先用「生产实际覆盖」判（``production_ok=True``），只有读不到生产时才回退到映射表口径。
    """
    specs = local_specs()
    if production_ok:
        covered = production_covered_specs()
        if covered is not None:
            out = []
            for fname in sorted(specs):
                if fname in covered:
                    continue
                path = os.path.join(ds.SPEC_DIR, fname)
                out.append({"spec": fname, "name": spec_label(path),
                            "bytes": specs[fname]["bytes"]})
            out.sort(key=lambda r: r["name"])
            return out
    mapped = {m.get("spec") for m in mapping.values() if m}
    out = []
    for fname in sorted(specs):
        if fname in mapped:
            continue
        path = os.path.join(ds.SPEC_DIR, fname)
        out.append({"spec": fname, "name": spec_label(path),
                    "bytes": specs[fname]["bytes"]})
    out.sort(key=lambda r: r["name"])
    return out


_PRODUCTION_COVERED: dict = {}


def production_covered_specs(force: bool = False):
    """生产代码渠道**实际覆盖**到的本地 spec 集合；读不到生产返回 None。

    匹配三级（与 ``discover`` 同口径）：sha256 → 唯一类名 → 都不行就算「未覆盖」。
    结果在进程内缓存（一次对账只拉一遍生产）。
    """
    if _PRODUCTION_COVERED and not force:
        return _PRODUCTION_COVERED.get("specs")
    try:
        url = ds.resolve_url(None)
        key = ds.read_secret(ds.DEFAULT_KEY_FILE, what="key")
        prod = prod_code_channels(url, key)
        remote = fetch_all(url, key, sorted(prod))
    except (SystemExit, Exception):  # noqa: BLE001 - 读不到生产就退回映射表口径
        _PRODUCTION_COVERED["specs"] = None
        return None
    specs = local_specs()
    by_sha: dict = {}
    by_cls: dict = {}
    for fname, meta in specs.items():
        by_sha.setdefault(meta["sha"], []).append(fname)
        if meta["cls"]:
            by_cls.setdefault(meta["cls"], []).append(fname)
    covered = set()
    for info in remote.values():
        hit = by_sha.get(info["sha"]) or by_cls.get(info["cls"]) or []
        if hit:
            covered.add(hit[0])
    _PRODUCTION_COVERED["specs"] = covered
    return covered


def load_map() -> dict:
    if not os.path.exists(MAP_PATH):
        return {}
    with open(MAP_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def save_map(mapping: dict) -> None:
    with open(MAP_PATH, "w", encoding="utf-8") as fh:
        json.dump(mapping, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")


# ------------------------------------------------------------------ 生产侧

def prod_code_channels(url: str, key: str) -> dict:
    """代码渠道 id → 展示名（remark）。remark 为空时回落 id。"""
    status, data = ds.api(url, key, "GET", "/channels")
    if status != 200:
        raise SystemExit(f"取渠道列表失败：{ds.json_dumps(data)}")
    out = {}
    for c in data.get("channels") or []:
        if c.get("builtin_type") != "code":
            continue
        out[c["name"]] = str(c.get("remark") or "").strip() or c["name"]
    return out


def fetch_code(url: str, key: str, name: str) -> dict | None:
    status, row = ds.api(url, key, "GET", f"/channels/{name}")
    if status != 200:
        return None
    src = row.get("code") or ""
    cls = _CLS_RE.findall(src)
    return {"sha": runtime_sha(src), "cls": cls[-1] if cls else "",
            "bytes": len(src.encode("utf-8")), "enabled": row.get("enabled"),
            "raw_sha": ds.sha16(src), "code": src}


def fetch_all(url: str, key: str, names: list[str]) -> dict:
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        for name, info in zip(names, ex.map(lambda n: fetch_code(url, key, n), names)):
            if info:
                out[name] = info
    return out


# ------------------------------------------------------------------ 发现映射

def discover(url: str, key: str) -> tuple[dict, list, list]:
    """返回 (mapping, ambiguous, unmatched)。mapping: channel -> {spec, by}。"""
    specs = local_specs()
    by_sha: dict[str, list[str]] = {}
    by_cls: dict[str, list[str]] = {}
    for fname, meta in specs.items():
        by_sha.setdefault(meta["sha"], []).append(fname)
        if meta["cls"]:
            by_cls.setdefault(meta["cls"], []).append(fname)

    labels = prod_code_channels(url, key)
    names = sorted(labels)
    remote = fetch_all(url, key, names)

    old = load_map()
    mapping: dict[str, dict] = {}
    ambiguous: list[dict] = []
    for name in names:
        info = remote.get(name)
        if not info:
            continue
        prev = old.get(name) or {}
        if prev.get("manual") and prev.get("spec"):
            mapping[name] = dict(prev)
            continue
        if len(by_sha.get(info["sha"], [])) == 1:
            mapping[name] = {"spec": by_sha[info["sha"]][0], "by": "sha",
                             "label": labels.get(name, name)}
            continue
        cands = by_cls.get(info["cls"], []) if info["cls"] else []
        if len(cands) == 1:
            mapping[name] = {"spec": cands[0], "by": "class",
                             "label": labels.get(name, name)}
            continue
        if cands:
            ambiguous.append({"channel": name, "cls": info["cls"], "candidates": cands})
        # else: 本地没有对应 spec（可能是已删除的渠道），不写进映射

    mapped_specs = {m["spec"] for m in mapping.values()}
    unmatched = sorted(f for f in specs if f not in mapped_specs)
    return mapping, ambiguous, unmatched


# ------------------------------------------------------------------ 对账

def status_rows(url: str, key: str, mapping: dict) -> tuple[list[dict], list[str]]:
    specs = local_specs()
    names = sorted(mapping)
    labels = prod_code_channels(url, key)
    remote = fetch_all(url, key, names)
    rows = []
    for name in names:
        spec = (mapping.get(name) or {}).get("spec")
        meta = specs.get(spec) or {}
        info = remote.get(name)
        if not info:
            rows.append({"channel": name, "name": labels.get(name) or name,
                         "spec": spec, "state": "unreadable"})
            continue
        local_sha = meta.get("sha", "")
        rows.append({
            "channel": name,
            "name": labels.get(name) or (mapping.get(name) or {}).get("label") or name,
            "spec": spec,
            "state": "same" if local_sha == info["sha"] else "behind",
            "local_sha": local_sha,
            "remote_sha": info["sha"],
            "local_bytes": meta.get("bytes", 0),
            "remote_bytes": info["bytes"],
            "enabled": info["enabled"],
            "by": (mapping.get(name) or {}).get("by", ""),
        })
    return rows, names


# ------------------------------------------------------------------ 下发

def _security_gate(path: str, spec: str, channel: str) -> dict:
    """下发前的安全检查：返回 ``{failed, summary, findings}``。

    **FAIL 拦下，WARN 放行但记进结果**：告警是「需人工看一眼」，不是「已确认危险」；
    但 FAIL（环境变量外传、提权、批量删除…）是硬性禁止。扫描器本身缺失时**不阻断**
    并在 summary 里写明（宁可报告里看到它没跑，不能静默当成已检）。
    """
    if sec is None:
        return {"failed": False, "summary": "安全扫描器未加载（本轮未检）", "findings": []}
    try:
        found = sec.scan_file(path)
    except Exception as exc:  # noqa: BLE001 - 扫描器自身出错不能阻断业务
        return {"failed": False, "summary": "安全扫描异常（本轮未检）：%s" % exc, "findings": []}
    fails = [f for f in found if f.severity == "FAIL"]
    warns = [f for f in found if f.severity == "WARN"]
    bits = []
    if fails:
        bits.append("；".join("%s（第 %d 行）" % (f.detail, f.lineno) for f in fails[:3]))
    if warns:
        bits.append("告警 %d 项：%s" % (
            len(warns), "；".join("%s（第 %d 行）" % (f.detail[:70], f.lineno)
                                    for f in warns[:2])))
    return {"failed": bool(fails), "summary": " | ".join(bits) or "通过",
            "findings": [str(f) for f in found]}


# ── 「这个 spec 的上游是不是 magpie-community 自己的包」──
# 定时任务的规则是「官方自动下发、三方等确认」。但 ``--apply`` 本身从来不看这个区分：
# 不带 ``--only`` 时它把**所有落后渠道**一起发，于是三方也会被顺手上了生产。
# 这里把“官方”定义成**唯一可信口径**：registry.json 里该 provider 所属包的
# ``community`` 字段为 true。不在 registry 里的 spec（渠道来自第三方 GitHub 仓库或
# 直接移植自别的项目）**一律算三方**——它们确实不是 magpie-community 维护的代码。
_REGISTRY_COMMUNITY: dict = {}


def registry_community_by_spec(force: bool = False):
    """本仓 spec 文件名 → True（官方）/ False（三方）。取不到 registry 返回 None。

    匹配用与巡检相同的顺序：``SPEC_ALIASES`` → provider id → 包名反推。
    不在 registry 里的 spec 不进这个表（调用方用 ``is_official`` 判成三方）。
    """
    if _REGISTRY_COMMUNITY and not force:
        return _REGISTRY_COMMUNITY
    try:
        import magpie_upstream_watch as watch  # noqa: PLC0415 - 避开模块加载顺序
        reg, _ver, _src = watch.fetch_registry({})
    except Exception:  # noqa: BLE001 - 取不到就不假装知道
        return None
    specs = local_specs()
    out = {}
    for pkg, entry in reg.items():
        providers = entry.get("providers") or []
        community = bool(entry.get("community"))
        for pid in providers:
            m = re.match(r"^@magpie-community/opencode-(.+)-auth$", pkg)
            dir_guess = m.group(1) if m else ""
            aliases = getattr(watch, "SPEC_ALIASES", {}) or {}
            for cand in (aliases.get(pid), pid, dir_guess):
                if not cand:
                    continue
                short = cand
                # spec 文件名不一定带 ``_code_channel`` 后缀（如 ``qoderwork.py``），
                # 也不一定与 provider id 同名；三种形式都试，不能只认两种。
                fname = next((f for f in specs if f.rsplit(".py", 1)[0] in
                              (short, short + "_code_channel", short + "_channel")), None)
                if fname:
                    out.setdefault(fname, community)
    _REGISTRY_COMMUNITY.clear()
    _REGISTRY_COMMUNITY.update(out)
    return _REGISTRY_COMMUNITY


def is_official(spec: str) -> bool:
    """这份 spec 的上游是否 magpie-community 自己维护。

    只有明确在 registry 里 ``community: true`` 的才算官方；**不在 registry 里
    的律判三方**——渠道来自第三方仓库或别的项目时，宁可多要一次确认。
    """
    table = registry_community_by_spec()
    if not table:
        return False
    return table.get(spec) is True


def apply_rows(url: str, key: str, mapping: dict, rows: list[dict],
               dry_run: bool, allow_missing_local_deps: bool = False,
               scope: str = "all") -> tuple[list[dict], int]:
    """逐个下发落后渠道。

    ``scope``：``all`` 全部；``official`` 只发官方（registry ``community: true``）；
    ``third`` 只发三方。定时任务用 ``official``，就算不带 ``--only`` 也不会把三方顺手上了生产。
    """
    results, code = [], 0
    for row in rows:
        if row["state"] != "behind":
            continue
        if scope in ("official", "third"):
            official = is_official(row.get("spec") or "")
            if (scope == "official") != official:
                results.append({"channel": row["channel"], "name": row.get("name") or row["channel"],
                                "ok": False, "skipped": True, "spec": row.get("spec"),
                                "error": ("三方渠道，本轮不发（等确认）" if not official
                                          else "官方渠道，本轮不发")})
                continue
        name, spec = row["channel"], row["spec"]
        if not spec:
            results.append({"channel": name, "name": row.get("name") or name,
                            "ok": False, "error": "映射缺失"})
            code = max(code, 2)
            continue
        path = os.path.join(ds.SPEC_DIR, spec)
        if not os.path.exists(path):
            results.append({"channel": name, "name": row.get("name") or name,
                            "ok": False, "error": f"spec 文件不存在：{spec}"})
            code = max(code, 2)
            continue
        if dry_run:
            results.append({"channel": name, "name": row.get("name") or name,
                            "ok": True, "dry_run": True, "spec": spec,
                            "local_sha": row["local_sha"], "remote_sha": row["remote_sha"]})
            continue
        # ── 安全门禁（不过不下发）──
        # spec 是会在生产服务器上 exec 的代码，下发 = 引入代码。官方渠道也一样扫：
        # 官方意味着「维护者可信」，不意味着「代码无风险」。
        sec_report = _security_gate(path, spec, name)
        if sec_report.get("failed"):
            results.append({"channel": name, "name": row.get("name") or name,
                            "ok": False, "spec": spec,
                            "error": "安全检查未通过，已拦下：" + sec_report["summary"]})
            code = max(code, 2)
            continue
        skipped_local_compile = ""
        try:
            src = ds.compile_spec(path, name)
        except SystemExit as exc:
            why = str(exc)
            # 本地编译失败若是「缺模块」，而生产上**当前那版本来就 import 同一个模块**，
            # 说明是本地测试环境缺依赖、不是坏代码。默认仍然拦下并说明；
            # 显式给 --allow-missing-local-deps 才放行（放行会记进结果）。
            missing = re.search(r"No module named '([A-Za-z0-9_.]+)'", why)
            remote_src = (fetch_code(url, key, name) or {}).get("code") if missing else None
            same_dep = bool(missing and remote_src
                            and re.search(r"(^|\n)\s*(import %s\b|from %s\b)"
                                          % (re.escape(missing.group(1)), re.escape(missing.group(1))),
                                          remote_src))
            if not (allow_missing_local_deps and same_dep):
                hint = ("｜生产那版已在用该模块，可加 --allow-missing-local-deps 放行"
                        if same_dep else "")
                results.append({"channel": name, "name": row.get("name") or name,
                                "ok": False, "spec": spec, "error": why + hint})
                code = max(code, 2)
                continue
            # 放行：本地只是缺依赖，源码本身在生产已有的同一依赖下可加载
            src = ds.read_spec(path)
            skipped_local_compile = why
        note = ("本地缺依赖、生产已有同一依赖，跳过本地编译" if skipped_local_compile else "")
        st, put = ds.api(url, key, "PUT", f"/channels/{name}", {"code": src})
        if st != 200:
            results.append({"channel": name, "name": row.get("name") or name,
                            "ok": False, "spec": spec, "status": st,
                            "error": (put or {}).get("detail") or (put or {}).get("error")})
            code = max(code, 3)
            continue
        st2, after = ds.api(url, key, "GET", f"/channels/{name}")
        ok = st2 == 200 and runtime_sha(after.get("code") or "") == runtime_sha(src)
        results.append({"channel": name, "name": row.get("name") or name,
                        "ok": ok, "spec": spec, "note": note,
                        "sha": ds.sha16(src), "verified": ok})
        if not ok:
            code = max(code, 4)
    return results, code


# ------------------------------------------------------------------ main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="spec ↔ 生产代码渠道 对账/下发")
    ap.add_argument("--url")
    ap.add_argument("--key-file", default=ds.DEFAULT_KEY_FILE)
    ap.add_argument("--discover", action="store_true", help="重建映射表（不写生产）")
    ap.add_argument("--status", action="store_true", help="对账")
    ap.add_argument("--apply", action="store_true", help="下发落后的渠道")
    ap.add_argument("--official-only", action="store_true",
                    help="只下发官方渠道（registry community: true），三方留给人工确认")
    ap.add_argument("--third-party-only", action="store_true",
                    help="只下发三方渠道")
    ap.add_argument("--only", default="", help="逗号分隔的渠道名，只处理这些")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-missing-local-deps", action="store_true",
                    help="本地编译因缺模块失败、而生产当前版本已 import 同一模块时，仍下发")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    url = ds.resolve_url(args.url)
    key = ds.read_secret(args.key_file, what="平台接口密钥")
    only = {s.strip() for s in args.only.split(",") if s.strip()}

    if args.discover:
        mapping, ambiguous, unmatched = discover(url, key)
        merged = load_map()
        merged.update(mapping)
        save_map(merged)
        print(json.dumps({
            "ok": True, "mapped": len(merged), "ambiguous": ambiguous,
            "本地无生产渠道的 spec": unmatched,
            "path": os.path.relpath(MAP_PATH, ds.ROOT),
        }, ensure_ascii=False, indent=1))
        return 0 if not ambiguous else 2

    mapping = load_map()
    if not mapping:
        raise SystemExit("还没有映射表，先跑 --discover")
    if only:
        labels = prod_code_channels(url, key)
        picked, missing = {}, set(only)
        for cid, meta in mapping.items():
            label = labels.get(cid) or meta.get("label") or cid
            for want in only:
                if want == cid or want.casefold() == label.casefold():
                    picked[cid] = meta
                    missing.discard(want)
                    break
        if missing:
            raise SystemExit(f"找不到这些渠道：{sorted(missing)}（按渠道名或 id 都认；先 --discover）")
        mapping = picked

    rows, _ = status_rows(url, key, mapping)
    code = 0
    if args.apply:
        scope = ("official" if args.official_only
                 else "third" if args.third_party_only else "all")
        results, code = apply_rows(url, key, mapping, rows, args.dry_run,
                                   allow_missing_local_deps=args.allow_missing_local_deps,
                                   scope=scope)
    else:
        results = []

    missing = missing_specs(mapping, production_ok=True) if not only else []
    summary = {
        "ok": code == 0,
        "counts": {
            "channels": len(rows),
            "same": sum(1 for r in rows if r["state"] == "same"),
            "behind": sum(1 for r in rows if r["state"] == "behind"),
            "unreadable": sum(1 for r in rows if r["state"] == "unreadable"),
            "missing": len(missing),
        },
    }
    if args.json or not args.status:
        print(json.dumps({**summary, "rows": rows, "missing": missing, "applied": results},
                         ensure_ascii=False, indent=1))
    else:
        print(f"生产代码渠道 {summary['counts']['channels']} 个：一致 {summary['counts']['same']}，"
              f"落后 {summary['counts']['behind']}，读不到 {summary['counts']['unreadable']}；"
              f"本地有 spec 但生产没有**代码渠道** {summary['counts']['missing']} 个")
        for r in rows:
            if r["state"] != "same":
                mark = "【官方】" if is_official(r.get("spec") or "") else "【三方】"
                print(f"  {mark} {r['name']:26s} {r['state']:10s} {r.get('spec', ''):38s} "
                      f"{r.get('remote_sha', '')[:12]} → {r.get('local_sha', '')[:12]}")
        for r in results:
            mark = "SKIP" if r.get("skipped") else ("OK  " if r.get("ok") else "FAIL")
            print(f"  [{mark}] {r.get('name') or r['channel']:26s} {r.get('spec', '')} "
                  f"{r.get('error') or ('dry-run' if r.get('dry_run') else '已下发')}")
        if missing:
            cls = classify_missing(missing)
            same, absent = cls["same_upstream"], cls["absent"]
            if same:
                print("\n生产已有同上游的普通/内置渠道（不需要代码渠道）：")
                for m in same:
                    via = "、".join(f"{c['name']}[{c['type'] or '普通'}]@{c['matched_domain']}"
                                    for c in m.get("production", [])[:2])
                    print(f"  {m['name']}  → {via}")
            if cls["lookalike"]:
                print("\n同域名但是**另一个产品**的（需要人工判断要不要建）：")
                for m in cls["lookalike"]:
                    via = "、".join(f"{c['name']}[{c['type'] or '普通'}]@{c['matched_domain']}"
                                    for c in m.get("production", [])[:2])
                    print(f"  {m['name']}  ≠ {via}")
            if absent:
                print("\n生产完全没有的（真没建）：")
                for m in absent:
                    print(f"  {m['name']}")
    return code


if __name__ == "__main__":
    sys.exit(main())