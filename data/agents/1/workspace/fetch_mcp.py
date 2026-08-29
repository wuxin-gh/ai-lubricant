#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetch_mcp.py — 抓取 agentskills.media 的 MCP 仓库数据

数据源:
    https://agentskills.media/data/mcp_data.json   (官方发布的 MCP 数据集，min_stars>=50)

输出:
    mcp_data.json        原始 JSON（完整下载，约 1-2MB）
    mcp_repos.csv        仓库明细表（每个 repo 一行，核心字段）
    mcp_summary.txt      统计摘要（分类、用例、Top 仓库等）

用法:
    python fetch_mcp.py                 # 默认下载数据并生成全部输出
    python fetch_mcp.py --no-download   # 仅处理已存在的 mcp_data.json，不重新下载
    python fetch_mcp.py --top 50        # Top 仓库列表数量，默认 30
    python fetch_mcp.py --output-dir ./out   # 自定义输出目录
"""

import argparse
import csv
import json
import os
import sys
import urllib.request
from collections import Counter

BASE_URL = "https://agentskills.media/data/mcp_data.json"
UA = "Mozilla/5.0 (fetch_mcp.py)"

# CSV 导出的核心字段（repo 内的字段，缺失则留空）
CSV_FIELDS = [
    "full_name", "url", "description", "stars", "forks", "language",
    "category", "categories", "use_cases", "topics",
    "created_at", "updated_at", "id",
]


def download(url, dest):
    print(f"[下载] {url}")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    with open(dest, "wb") as f:
        f.write(data)
    print(f"[下载完成] {len(data)} bytes -> {dest}")
    return data


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_csv(repos, path):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_FIELDS)
        for r in repos:
            writer.writerow([
                r.get("full_name", ""),
                r.get("url", ""),
                r.get("description", ""),
                r.get("stars", ""),
                r.get("forks", ""),
                r.get("language", ""),
                r.get("category", ""),
                "|".join(r.get("categories", []) or []),
                "|".join(r.get("use_cases", []) or []),
                "|".join(r.get("topics", []) or []),
                r.get("created_at", ""),
                r.get("updated_at", ""),
                r.get("id", ""),
            ])
    print(f"[CSV] {len(repos)} 行 -> {path}")


def write_summary(data, path, top_n=30):
    repos = data.get("repos", [])
    meta = data.get("meta", {})
    cats = data.get("categories", {})
    ucs = data.get("use_case_stats", {})

    lines = []
    lines.append("=" * 60)
    lines.append("MCP 数据摘要 (agentskills.media)")
    lines.append("=" * 60)
    lines.append(f"更新时间 : {meta.get('updated_at','')}")
    lines.append(f"最低星标 : {meta.get('min_stars','')}")
    lines.append(f"类型     : {meta.get('type','')}")
    lines.append(f"仓库总数 : {meta.get('total','')} (实际 repos={len(repos)})")
    lines.append("")
    lines.append("--- 分类分布 ---")
    for cid, c in sorted(cats.items(), key=lambda x: x[1].get("count", 0), reverse=True):
        lines.append(f"{c.get('label',cid)} ({cid}): {c.get('count',0)}")
    lines.append("")
    lines.append("--- 用例分布 ---")
    for name, cnt in sorted(ucs.items(), key=lambda x: x[1], reverse=True):
        lines.append(f"{name}: {cnt}")
    lines.append("")
    lines.append(f"--- Top {top_n} 仓库 (按 stars) ---")
    top = sorted(repos, key=lambda r: r.get("stars", 0), reverse=True)[:top_n]
    for i, r in enumerate(top, 1):
        lines.append(f"{i:>3}. {r.get('full_name','')}  ⭐{r.get('stars',0)}  fork{r.get('forks',0)}  [{r.get('category','')}]")
        desc = (r.get("description", "") or "").strip().replace("\n", " ")
        if len(desc) > 90:
            desc = desc[:90] + "…"
        if desc:
            lines.append(f"     {desc}")
        lines.append(f"     {r.get('url','')}")
    lines.append("")
    # 语言分布
    lang = Counter((r.get("language") or "").strip() or "未标注" for r in repos)
    lines.append("--- 语言分布 (Top 10) ---")
    for name, cnt in lang.most_common(10):
        lines.append(f"{name}: {cnt}")

    text = "\n".join(lines)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"[摘要] -> {path}")
    print("\n" + text)


def main():
    ap = argparse.ArgumentParser(description="抓取 agentskills.media 的 MCP 数据")
    ap.add_argument("--no-download", action="store_true", help="不重新下载，仅处理已有 mcp_data.json")
    ap.add_argument("--top", type=int, default=30, help="Top 仓库数量 (默认 30)")
    ap.add_argument("--output-dir", default=".", help="输出目录 (默认当前目录)")
    args = ap.parse_args()

    out_dir = args.output_dir
    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, "mcp_data.json")
    csv_path = os.path.join(out_dir, "mcp_repos.csv")
    sum_path = os.path.join(out_dir, "mcp_summary.txt")

    if not args.no_download:
        download(BASE_URL, json_path)
    elif not os.path.exists(json_path):
        print(f"错误: 未找到 {json_path}，请去掉 --no-download 先下载", file=sys.stderr)
        sys.exit(1)

    data = load_json(json_path)
    repos = data.get("repos", [])
    write_csv(repos, csv_path)
    write_summary(data, sum_path, top_n=args.top)


if __name__ == "__main__":
    main()
