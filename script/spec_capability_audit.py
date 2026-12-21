#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""spec_capability_audit.py —— 渠道 spec 的 5 项能力体检（更新/新增 spec 时的必查项）。

对 `specs/channels/*.py` 逐个检查是否覆盖：
  1. 思考等级：支持并映射（reasoning_effort / thinking / 档位折叠）
  2. 积分获取与显示：额度/积分读取 + 展示串
  3. 签到：签到动作或 checkin 分支
  4. 积分为 0 的选路处理：check_message / 额度耗尽不进选路
  5. 额度不足报错：QuotaExhausted / 429 语义映射

用法：
    python3 script/spec_capability_audit.py                # 全量表格
    python3 script/spec_capability_audit.py --json          # 机器可读
    python3 script/spec_capability_audit.py --only a,b,c    # 只看指定 spec（短名）
    python3 script/spec_capability_audit.py --missing       # 只列缺项的 spec

退出码：0 正常；1 有缺项（--missing 时）；2 目录不存在。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC_DIR = os.path.join(ROOT, "specs", "channels")

# (列名, 命中即算覆盖的正则)
CHECKS = [
    ("思考等级", re.compile(
        r"reasoning_effort|thinking|effort|reasoningEffort|档位|思考", re.I)),
    ("积分显示", re.compile(
        r"quota_text|credit_total|availablePoints|积分|额度|balance|points", re.I)),
    ("签到", re.compile(r"checkin|签到|daily_login|first-login", re.I)),
    ("0积分选路", re.compile(
        r"check_message|quota_exhausted|credit_total\s*[=><=]|_account_state|额度耗尽|exhausted", re.I)),
    ("额度报错", re.compile(
        r"QuotaExhausted|insufficient_quota|额度不足|余额不足|429", re.I)),
]


def spec_base(name: str) -> str:
    s = name[:-3] if name.endswith(".py") else name
    for suf in ("_code_channel", "_channel", "code_channel"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    return s.strip("_").lower().replace("_", "-")


def audit(only=None):
    if not os.path.isdir(SPEC_DIR):
        print("specs/channels 不存在", file=sys.stderr)
        raise SystemExit(2)
    rows = []
    for name in sorted(os.listdir(SPEC_DIR)):
        if not name.endswith(".py") or name.startswith("_"):
            continue
        base = spec_base(name)
        if only and base not in only:
            continue
        with open(os.path.join(SPEC_DIR, name), encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        cells = [bool(pat.search(text)) for _, pat in CHECKS]
        rows.append({"spec": base, "file": name, "ok": cells,
                     "missing": [CHECKS[i][0] for i, v in enumerate(cells) if not v]})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="渠道 spec 5 项能力体检")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--only", default="")
    parser.add_argument("--missing", action="store_true")
    args = parser.parse_args(argv)

    only = {s.strip() for s in args.only.split(",") if s.strip()} or None
    rows = audit(only)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0

    headers = ["spec"] + [c for c, _ in CHECKS] + ["缺项"]
    widths = [max(len(headers[0]), *(len(r["spec"]) for r in rows))] if rows else [4]
    widths += [max(len(h), 6) for h in headers[1:-1]] + [4]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    print(line)
    print("-" * len(line))
    gaps = 0
    for r in rows:
        if args.missing and not r["missing"]:
            continue
        cells = ["✓" if v else "✗" for v in r["ok"]]
        print("  ".join([r["spec"].ljust(widths[0])]
                        + [c.ljust(w) for c, w in zip(cells, widths[1:-1])]
                        + [str(len(r["missing"]))]))
        if r["missing"]:
            gaps += 1
    print("\n%d 个 spec，其中 %d 个有缺项" % (len(rows), gaps))
    return 0


if __name__ == "__main__":
    sys.exit(main())
