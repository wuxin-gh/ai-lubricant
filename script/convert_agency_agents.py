"""Convert msitarzewski/agency-agents persona agents into marketplace prompt manifests.

转换核心已挪进 ``monkeycode_compat/marketplace/agency_agents_convert.py``（服务端
同步 ``sync_agency_agents`` 与本脚本共用同一份，两处各写必然漂移）；本脚本只剩
CLI 外壳：拉源/读本地 → 转换 → 校验报告 → 可选写导入包。

agency-agents（https://github.com/msitarzewski/agency-agents）是 270+ 个角色
扮演型 agent 提示词合集：每个 ``<division>/<agent>.md`` 都是 YAML frontmatter
（name / description / color / emoji / vibe，可选 services）加一段 markdown 正文，
**正文本身就是完整提示词**。这和 Agent-Leaderboard 条目（只有仓库元数据）不同：
这里能直接产出可安装的 ``project_prompt`` manifest。

产物可直接走现有导入链路，**不需要改服务端**：

1. 管理端 → 市场管理 → 项目提示词 → 「导入」，选择 ``import-prompts.json``，
   模式选 merge；
2. 或 ``POST /api/v1/marketplace/admin/import``（body 为该文件 JSON + mode=merge）；
3. 或服务端直接 ``POST /api/v1/marketplace/admin/marketplace/agency-agents/sync``
   （走同一份转换核心，merge 进 prompts 池）。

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
import asyncio
import io
import json
import sys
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

from monkeycode_compat.marketplace.agency_agents_convert import (  # noqa: E402
    DEFAULT_PROVIDERS,
    DEFAULT_REF,
    MODULE,
    convert,
    fetch_source,
    load_from_dir,
    write_outputs,
)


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
        files = asyncio.run(fetch_source(ref, args.flush))
        print(f"[source] {ref}（{len(files)} 个文件）", file=sys.stderr)

    divisions_filter = {d.strip() for d in args.division if d.strip()} or None
    if divisions_filter:
        known = {rel.split("/", 1)[0] for rel in files if not rel.endswith("divisions.json")}
        unknown = divisions_filter - known
        if unknown:
            parser.error(f"未知的 division：{', '.join(sorted(unknown))}")

    providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    report = convert(
        files, ref=ref, divisions_filter=divisions_filter,
        version="1.0.0", providers=providers,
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
            f"或 POST /api/v1/marketplace/admin/import（body=该文件内容，mode=merge）；"
            f"或服务端 POST /api/v1/marketplace/admin/marketplace/agency-agents/sync（{MODULE} 模块直接入池）",
            file=sys.stderr,
        )
    else:
        print("[dry-run] 加 --out <dir> 写出文件", file=sys.stderr)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
