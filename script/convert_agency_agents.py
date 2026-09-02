"""Convert msitarzewski/agency-agents persona agents into marketplace prompt manifests.

agency-agents（https://github.com/msitarzewski/agency-agents）是 270+ 个角色
扮演型 agent 提示词合集：每个 ``<division>/<agent>.md`` 都是 YAML frontmatter
（name / description / color / emoji / vibe，可选 services）加一段 markdown 正文，
**正文本身就是完整提示词**。这和 Agent-Leaderboard 条目（只有仓库元数据）不同：
这里能直接产出可安装的 ``project_prompt`` manifest。

转换口径：

- frontmatter 的 ``name`` → ``display_name``；``description`` → ``summary``。
- ``color`` / ``emoji`` / ``vibe`` / ``services`` 是 agency-agents 展示层元数据，
  prompts manifest 没有对应字段，转换即丢弃（来源信息在 ``source_url`` 里）。
- 正文逐字保留（含 ``# 标题``，正文的自我陈述是提示词的一部分）。
- ``id = agency-agents.<division>.<文件名去 .md>``；``publisher = agency-agents``；
  ``category`` = divisions.json 里该 division 的 label。
- 只导 ``divisions.json`` 声明的 division 目录；``integrations/``（convert.sh 的
  生成产物）、``strategy/``（playbook，无 frontmatter）等非 agent 源一律跳过。

产物可直接走现有导入链路，**不需要改服务端**：

1. 管理端 → 市场管理 → 项目提示词 → 「导入」，选择 ``import-prompts.json``，
   模式选 merge；
2. 或 ``POST /api/v1/marketplace/admin/import``（body 为该文件 JSON + mode=merge）。

默认 dry-run：只拉源、转换、用线上 prompts 模块 validator 校验并打印报告；
``--out DIR`` 才写文件。源按 ref 缓存在 ``data/agency-agents-src/``（commit sha
内容不可变，缓存永久有效；分支 ref 一小时 TTL），``--flush`` 强制重拉。

Usage::

    python script/convert_agency_agents.py                     # dry-run 全量
    python script/convert_agency_agents.py --out data/agency-agents-prompts
    python script/convert_agency_agents.py --division engineering --division gis
    python script/convert_agency_agents.py --from-dir ../agency-agents --out ...
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# Windows consoles commonly use GBK; force stdout/stderr so JSON reports are
# portable when redirected or consumed by other tools. (Same convention as
# fetch_agent_leaderboard.py / publish_channel_templates.py.)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# python script/convert_agency_agents.py 需要把仓库根目录放上 sys.path 才能
# import monkeycode_compat 的线上 validator——校验用真 validator 而不是复刻一份，
# 复刻必然与导入时的校验漂移。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from monkeycode_compat.marketplace.validator import (  # noqa: E402
    MARKET_EXPORT_SCHEMA,
    validate_manifest,
)

SOURCE_OWNER = "msitarzewski"
SOURCE_REPO = "agency-agents"
# 用户指定的基线 commit；换基线用 --ref。
DEFAULT_REF = "3c9588880b7cafaec325a104899fd8bbe27e7d72"
MODULE = "prompts"

# CONTRIBUTING.md：divisions.json 是 division 集合的唯一真相源。非 division 的
# 顶层目录（convert 产物 / playbook / 示例 / CI 脚本）不是 agent 源，全部跳过。
NON_DIVISION_DIRS = frozenset({".github", "examples", "integrations", "scripts", "strategy"})

CACHE_DIR = ROOT / "data" / "agency-agents-src"
# 分支 ref 的缓存 TTL；commit sha 的内容不可变，命中即永久复用。
TTL_SECONDS = 3600

DEFAULT_VERSION = "1.0.0"
DEFAULT_PROVIDERS = ["claude", "codex", "opencode", "cursor"]

UserAgent = "ai-lubricant-agency-convert/1.0"

_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
# frontmatter 只取顶层单行 key: value。缩进行 / 列表项（services 的嵌套结构）
# 属于被丢弃的展示层元数据，不解析。
_FRONT_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):[ \t]*(.*)$")
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")


# ── 源获取：tarball 一次拿全仓，逐文件 raw 要 270+ 个请求 ──────────────────

def _is_agent_path(rel: str) -> bool:
    """division 目录下的非 README ``.md``。

    多数 agent 直接放在 division 根下，但 ``game-development/`` 按引擎再分了一层
    （``unity/`` ``godot/`` ``unreal-engine/`` …）。所以这里只认「首段是 division、
    末段不是 README」，不限层数——限死一层会静默漏掉那 15 个引擎 agent。
    """
    if not rel.endswith(".md") or ".." in rel:
        return False
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] in NON_DIVISION_DIRS or parts[0].startswith("."):
        return False
    return parts[-1].lower() != "readme.md"


def _fetch_tarball(ref: str) -> bytes:
    """整仓 tarball。codeload 主路，api.github 备路；网络抖动各重试 3 次。"""
    urls = [
        f"https://codeload.github.com/{SOURCE_OWNER}/{SOURCE_REPO}/tar.gz/{ref}",
        f"https://api.github.com/repos/{SOURCE_OWNER}/{SOURCE_REPO}/tar/{ref}",
    ]
    last_err: Exception | None = None
    for url in urls:
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UserAgent})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                # 404 = ref 不存在，重试没有意义，换下一条 URL。
                last_err = exc
                if exc.code == 404:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"拉取 {SOURCE_OWNER}/{SOURCE_REPO}@{ref} 失败: {last_err}")


def _extract_source(data: bytes) -> dict[str, str]:
    """从 tarball 里挑出 divisions.json + 全部 agent .md（路径→文本）。

    不用 extractall（tar 路径不可信），逐 member 读取后按白名单过滤；
    tarball 根目录是 ``<repo>-<ref>/``，剥掉首段。
    """
    files: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            _, _, rel = member.name.partition("/")
            if not rel or ".." in rel:
                continue
            if rel != "divisions.json" and not _is_agent_path(rel):
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            files[rel] = handle.read().decode("utf-8", "replace")
    if "divisions.json" not in files:
        raise RuntimeError("tarball 里没有 divisions.json")
    return files


def _cache_file(ref: str) -> Path:
    safe = _SLUG_RE.sub("-", ref.lower()).strip("-") or "ref"
    return CACHE_DIR / f"{safe}.json"


def fetch_source(ref: str, flush: bool) -> dict[str, str]:
    """带缓存的源读取。sha ref 永久复用；分支 ref 一小时内复用。"""
    cache = _cache_file(ref)
    if not flush and cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            age = time.time() - float(cached.get("_fetched_at") or 0)
            if _SHA_RE.match(ref) or 0 <= age < TTL_SECONDS:
                return cached["files"]
        except (ValueError, KeyError, OSError):
            pass  # 缓存坏了就当没有，重新拉
    data = _fetch_tarball(ref)
    files = _extract_source(data)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps({"_fetched_at": time.time(), "ref": ref, "files": files}, ensure_ascii=False),
        encoding="utf-8",
    )
    return files


def load_from_dir(directory: Path) -> dict[str, str]:
    """离线模式：直接读本地 clone / 解开的 tarball 目录。"""
    files: dict[str, str] = {}
    divisions_path = directory / "divisions.json"
    if divisions_path.exists():
        files["divisions.json"] = divisions_path.read_text(encoding="utf-8", errors="replace")
    for path in sorted(directory.rglob("*.md")):
        rel = path.relative_to(directory).as_posix()
        if _is_agent_path(rel):
            files[rel] = path.read_text(encoding="utf-8", errors="replace")
    if "divisions.json" not in files:
        print("[warn] 本地目录没有 divisions.json，division 集合将从文件路径推导", file=sys.stderr)
    return files


# ── frontmatter / manifest 转换 ────────────────────────────────────────────

def parse_frontmatter(text: str) -> tuple[dict, str] | None:
    """极简 frontmatter 解析：只取顶层 ``key: value`` 单行。

    返回 (meta, 正文)。没有 ``---`` 开头或 name/description 缺失返回 None
    （strategy/ 下的 playbook 就长这样——没有 frontmatter 本来也不该被当 agent）。
    """
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    meta: dict[str, str] = {}
    end = -1
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = i
            break
        if line.startswith((" ", "\t", "-")):
            continue  # 嵌套值（services 列表）是丢弃项
        m = _FRONT_KEY_RE.match(line)
        if m:
            value = m.group(2).strip()
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            meta[m.group(1)] = value
    if end < 0:
        return None
    if not meta.get("name", "").strip() or not meta.get("description", "").strip():
        return None
    return meta, "\n".join(lines[end + 1 :])


def slugify(value: str) -> str:
    """收敛成 validator 认的安全字符（字母数字点下划线连字符）。"""
    normalized = _SLUG_RE.sub("-", value.lower()).strip("-")
    return normalized or hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def build_manifest(
    *,
    division: str,
    division_label: str,
    rel_path: str,
    meta: dict,
    body: str,
    ref: str,
    version: str,
    providers: list[str],
    tags: list[str],
) -> dict:
    """agent .md → prompts manifest。字段映射见模块 docstring。"""
    content = body.replace("\r\n", "\n").strip()
    # id 用整条相对路径（去 .md）而不是只用文件名：game-development 下按引擎再分了
    # 一层，只取文件名会让 unity/godot 的同名 agent 撞成一个 id。
    segments = [slugify(part) for part in rel_path[: -len(".md")].split("/")]
    base = slugify(Path(rel_path).stem)
    display_name = meta.get("name", "").strip()
    return {
        "id": "agency-agents." + ".".join(segments),
        "kind": "project_prompt",
        "name": base,
        "display_name": display_name or base,
        "summary": meta.get("description", "").strip(),
        "publisher": "agency-agents",
        "category": division_label or division,
        "tags": list(tags),
        "version": version,
        "status": "published",
        "source_url": f"https://github.com/{SOURCE_OWNER}/{SOURCE_REPO}/blob/{ref}/{rel_path}",
        # digest 是内容变更检测依据：换 ref 重跑后能看出哪些 agent 正文变了。
        "digest": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "resource": {
            "type": "project_prompt",
            "content": content,
            "providers": list(providers),
        },
    }


def convert(
    files: dict[str, str],
    *,
    ref: str,
    divisions_filter: set[str] | None,
    version: str,
    providers: list[str],
) -> dict[str, dict]:
    """转换全部 agent 文件。返回 report dict（不走异常通道，逐文件记录失败）。"""
    divisions: dict[str, dict] = {}
    try:
        divisions = json.loads(files.get("divisions.json") or "{}").get("divisions") or {}
    except ValueError:
        pass

    manifest_by_id: dict[str, dict] = {}
    failed: list[dict] = []
    skipped: list[dict] = []
    per_division: dict[str, int] = {}

    for rel in sorted(files):
        if rel == "divisions.json" or not _is_agent_path(rel):
            continue
        division = rel.split("/", 1)[0]
        if divisions_filter and division not in divisions_filter:
            continue

        meta_body = parse_frontmatter(files[rel])
        if meta_body is None:
            skipped.append({"path": rel, "reason": "无 frontmatter 或缺 name/description"})
            continue
        meta, body = meta_body
        label = str((divisions.get(division) or {}).get("label") or division)
        # game-development 下的引擎子目录（unity / godot / …）是真实分类信息，
        # 进 tags 供管理端筛选；division 根下的 agent 没有这一段。
        subdir = rel.split("/")[1] if rel.count("/") > 1 else ""
        tags = [t for t in dict.fromkeys([division, label, subdir, "agency-agents"]) if t]

        manifest = build_manifest(
            division=division,
            division_label=label,
            rel_path=rel,
            meta=meta,
            body=body,
            ref=ref,
            version=version,
            providers=providers,
            tags=tags,
        )
        # id 去重：同名文件 slug 撞车时加序号，保证导入 merge 的 upsert 键稳定。
        item_id = manifest["id"]
        suffix = 2
        while item_id in manifest_by_id:
            item_id = f"{manifest['id']}-{suffix}"
            suffix += 1
        manifest["id"] = item_id

        errors = validate_manifest(MODULE, manifest)
        if errors:
            failed.append({"path": rel, "id": item_id, "errors": errors})
            continue
        manifest_by_id[item_id] = manifest
        per_division[division] = per_division.get(division, 0) + 1

    return {
        "divisions": per_division,
        "converted": len(manifest_by_id),
        "failed": failed,
        "skipped": skipped,
        "manifests": manifest_by_id,
    }


def write_outputs(out_dir: Path, manifest_by_id: dict[str, dict]) -> dict[str, Path]:
    """写导入包 + 单条 manifest 文件（便于抽查 / 选择性导入）。"""
    manifests_dir = out_dir / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    for item_id, manifest in manifest_by_id.items():
        (manifests_dir / f"{item_id}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    # 与 /admin/export 的导出包同构（normalize_import_body 第一分支直接认）。
    package = {
        "schema": MARKET_EXPORT_SCHEMA,
        "exported_modules": [MODULE],
        "modules": {MODULE: {"manifests": manifest_by_id}},
    }
    package_path = out_dir / "import-prompts.json"
    package_path.write_text(json.dumps(package, ensure_ascii=False), encoding="utf-8")
    return {"package": package_path, "manifests_dir": manifests_dir}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="转换 agency-agents 的角色 agent 为市场项目提示词 manifest",
    )
    parser.add_argument("--ref", default=DEFAULT_REF, help=f"源 ref，默认 {DEFAULT_REF}")
    parser.add_argument(
        "--division", action="append", default=[],
        help="只转指定 division（可重复），如 --division engineering",
    )
    parser.add_argument(
        "--out", type=Path, default=None,
        help="输出目录；缺省 dry-run 只打印报告。写入 <out>/import-prompts.json 与 <out>/manifests/",
    )
    parser.add_argument("--from-dir", type=Path, default=None, help="跳过网络，直接读本地目录（clone / 解包）")
    parser.add_argument("--flush", action="store_true", help="忽略缓存强制重拉")
    parser.add_argument("--version", default=DEFAULT_VERSION, help=f"manifest 版本号，默认 {DEFAULT_VERSION}")
    parser.add_argument(
        "--providers", default=",".join(DEFAULT_PROVIDERS),
        help="逗号分隔的编辑器 provider 列表（claude/codex/opencode/cursor）",
    )
    args = parser.parse_args()

    if args.from_dir:
        ref = args.ref
        files = load_from_dir(args.from_dir)
        print(f"[source] 本地目录 {args.from_dir}（{len(files)} 个文件）", file=sys.stderr)
    else:
        ref = args.ref
        files = fetch_source(ref, args.flush)
        print(f"[source] {SOURCE_OWNER}/{SOURCE_REPO}@{ref}（{len(files)} 个文件）", file=sys.stderr)

    divisions_filter = {d.strip() for d in args.division if d.strip()} or None
    if divisions_filter:
        known = {rel.split("/", 1)[0] for rel in files if _is_agent_path(rel)}
        unknown = divisions_filter - known
        if unknown:
            parser.error(f"未知的 division：{', '.join(sorted(unknown))}；可选：{', '.join(sorted(known))}")

    providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    report = convert(
        files, ref=ref, divisions_filter=divisions_filter,
        version=args.version, providers=providers,
    )

    manifest_by_id = report.pop("manifests")
    for division, count in sorted(report["divisions"].items()):
        print(f"  {division:<20} {count}", file=sys.stderr)
    print(
        f"[convert] 成功 {report['converted']} 条；"
        f"校验失败 {len(report['failed'])}；跳过 {len(report['skipped'])}",
        file=sys.stderr,
    )
    for row in report["failed"][:10]:
        print(f"  [fail] {row['path']}: {'；'.join(row['errors'])}", file=sys.stderr)
    for row in report["skipped"][:10]:
        print(f"  [skip] {row['path']}: {row['reason']}", file=sys.stderr)

    if args.out:
        paths = write_outputs(args.out, manifest_by_id)
        print(f"[out] 导入包 {paths['package']}（{len(manifest_by_id)} 条）", file=sys.stderr)
        print(f"[out] 单条 manifest {paths['manifests_dir']}/", file=sys.stderr)
        print(
            "[out] 导入：管理端 → 市场管理 → 项目提示词 → 「导入」选择 import-prompts.json，模式 merge；"
            "或 POST /api/v1/marketplace/admin/import（body=该文件内容，mode=merge）",
            file=sys.stderr,
        )
    else:
        print("[dry-run] 加 --out <dir> 写出文件", file=sys.stderr)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
