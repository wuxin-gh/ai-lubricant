#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deploy_spec.py —— 把本地 spec 源码下发到生产渠道（走平台接口 `/platform/v1`）。

凭据：**平台接口密钥**（`plt_…`，需带 `channels:write` scope）。密钥只从文件读，
不从命令行/环境变量读，也不打印：

    ~/.dsh/secrets/ai-lubricant-platform-key      （600，内容是一行 plt_…）
    # 或用 DEPLOY_KEY_FILE 指定别的路径

流程（任何一步不过就不下发）：
  1. 本地 spec 文件过 `providers.code_loader.load_code_provider_class` 编译校验；
  2. 算 sha256，读生产当前 code 的 sha256（`GET /channels/{name}` 回读）；
  3. 相同 → 什么都不做；不同 → `PUT /channels/{name} {"code": …}`（只这一个字段）；
  4. 下发后回读，确认 sha256 与本地一致，否则报错（revision 表可回滚）。

用法：
    python3 script/deploy_spec.py --provider loomy              # 下发
    python3 script/deploy_spec.py --provider loomy --dry-run    # 只校验 + 比差异
    python3 script/deploy_spec.py --spec specs/channels/x.py --provider x
    python3 script/deploy_spec.py --list                        # 生产渠道列表
    python3 script/deploy_spec.py --check loomy                 # 看差异与当前版本

环境变量：PLATFORM_URL（默认取 ~/.dsh/secrets/ai-lubricant-platform-url）、DEPLOY_KEY_FILE。
退出码：0 成功/无需变更；2 本地校验失败；3 接口失败；4 下发后校验不一致。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC_DIR = os.path.join(ROOT, "specs", "channels")

SECRETS = os.path.expanduser("~/.dsh/secrets")
DEFAULT_KEY_FILE = os.environ.get(
    "DEPLOY_KEY_FILE", os.path.join(SECRETS, "ai-lubricant-platform-key"))
DEFAULT_URL_FILE = os.path.join(SECRETS, "ai-lubricant-platform-url")


# ------------------------------------------------------------------ 凭据

def read_secret(path: str, *, what: str) -> str:
    """读凭据文件：必须存在、权限 600、非空。错误信息绝不包含文件内容。"""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise SystemExit(f"{what} 文件不存在：{path}")
    if st.st_mode & 0o077:
        raise SystemExit(f"{what} 文件权限过宽（{oct(st.st_mode & 0o777)}），请 chmod 600 {path}")
    with open(path, encoding="utf-8") as fh:
        value = fh.read().strip()
    if not value:
        raise SystemExit(f"{what} 文件为空：{path}")
    return value


def resolve_url(cli_value: str | None) -> str:
    if cli_value:
        return cli_value.rstrip("/")
    env = os.environ.get("PLATFORM_URL")
    if env:
        return env.rstrip("/")
    if os.path.exists(DEFAULT_URL_FILE):
        return read_secret(DEFAULT_URL_FILE, what="平台地址").rstrip("/")
    raise SystemExit(
        "缺少平台地址：用 --url 指定，或设 PLATFORM_URL，"
        f"或写入 {DEFAULT_URL_FILE}")


# ------------------------------------------------------------------ 接口

def api(url: str, key: str, method: str, path: str, payload=None):
    """打平台 API。path 里的渠道名要按 URL 段编码——中文名/空格原样拼进去会
    在 urllib 里抛 UnicodeEncodeError / InvalidURL（2026-12-09 实测
    「WorkBuddy国际站」直接报「平台不可达：UnicodeEncodeError」）。"""
    path = urllib.parse.quote(path, safe="/?&=%")
    data = None
    headers = {"X-API-Key": key, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{url}/platform/v1{path}", data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return exc.code, {"detail": raw[:300]}
    except Exception as exc:  # noqa: BLE001
        return 0, {"detail": f"平台不可达：{type(exc).__name__}"}


# ------------------------------------------------------------------ 本地

def json_dumps(obj) -> str:
    """统一的中文友好 JSON（供 sync_specs 复用）。"""
    return json.dumps(obj, ensure_ascii=False)


def sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def read_spec(path: str) -> str:
    """按字节读 spec：``newline=""`` 保留原始 \r\n。

    spec 里有 CRLF 渠道（cursor / agy / opendesign 等）。文本模式读会把 ``\r\n``
    规范成 ``\n``，哈希随之变化 —— 下发时等于把生产源码整份改写（行尾全变，diff 全红）。
    """
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def compile_spec(path: str, provider: str) -> str:
    """用框架自己的加载器编译校验；失败就是不下发，绝不降级成「照发」。"""
    sys.path.insert(0, ROOT)
    sys.path.insert(0, os.path.join(ROOT, "server"))  # 与 main.py 同口径（server/ 也在 import 路径上）
    from providers.code_loader import load_code_provider_class, CodeChannelError  # noqa: PLC0415
    src = read_spec(path)
    try:
        load_code_provider_class(provider, src)
    except CodeChannelError as exc:
        raise SystemExit(f"本地编译失败，未下发：{exc}")
    return src


def guess_spec(provider: str) -> str:
    stem = provider.replace("-", "_")
    for name in (f"{stem}_code_channel.py", f"{stem}.py",
                 f"{provider}_code_channel.py", f"{provider}.py"):
        path = os.path.join(SPEC_DIR, name)
        if os.path.exists(path):
            return path
    raise SystemExit(f"找不到 {provider} 的 spec 文件（试过 {stem}_code_channel.py 等）；用 --spec 指定")


def spec_version(src: str) -> str:
    """从 docstring 头部抓**当前**对齐版本号，用于展示（抓不到就空串）。

    优先认「对齐到 X」这一句——历史上的增量段（如「2026-11-08 对齐 0.2.62」）
    会把旧版本当最新版本，必须跳过。
    """
    import re
    # 只在「对齐 / 增量」这类台账行里找版本号，取最大者。用首个匹配会被历史段
    # （如「2026-11-08 对齐 0.2.62」）骗到，比实际对齐版本旧。
    found = []
    for line in src.splitlines():
        if "对齐" in line or "增量" in line:
            found += [v for v in re.findall(r"\bv?(\d+\.\d+\.\d+)\b", line)]
    found = [tuple(int(x) for x in v.split(".")) for v in found]
    if found:
        return ".".join(str(x) for x in max(found))
    return ""


# ------------------------------------------------------------------ 动作

def cmd_list(url: str, key: str) -> int:
    status, data = api(url, key, "GET", "/channels")
    if status != 200:
        print(json.dumps({"ok": False, **data}, ensure_ascii=False))
        return 3
    rows = []
    for ch in data.get("channels") or []:
        rows.append({
            "name": ch.get("name"),
            "enabled": ch.get("enabled"),
            "builtin_type": ch.get("builtin_type"),
            "models": len(ch.get("models") or []),
        })
    print(json.dumps({"ok": True, "count": len(rows), "channels": rows},
                     ensure_ascii=False, indent=1))
    return 0


def cmd_check(url: str, key: str, provider: str, spec_path: str | None) -> int:
    """看本地与生产是否一致（不下发）。"""
    src = compile_spec(spec_path or guess_spec(provider), provider)
    local = sha16(src)
    status, cur = api(url, key, "GET", f"/channels/{provider}")
    if status != 200:
        print(json.dumps({"ok": False, "provider": provider, **cur}, ensure_ascii=False))
        return 3
    remote_src = cur.get("code") or ""
    print(json.dumps({
        "ok": True,
        "provider": provider,
        "local_sha256": local,
        "remote_sha256": sha16(remote_src) if remote_src else "",
        "remote_code_bytes": len(remote_src.encode("utf-8")),
        "same": bool(remote_src) and sha16(remote_src) == local,
        "builtin_type": cur.get("builtin_type"),
        "enabled": cur.get("enabled"),
        "spec_version": spec_version(src),
    }, ensure_ascii=False, indent=1))
    return 0


def cmd_deploy(url: str, key: str, provider: str, spec_path: str | None,
               dry_run: bool) -> int:
    src = compile_spec(spec_path or guess_spec(provider), provider)
    local = sha16(src)

    status, cur = api(url, key, "GET", f"/channels/{provider}")
    if status != 200:
        print(json.dumps({"ok": False, "where": "read", "provider": provider, **cur},
                         ensure_ascii=False))
        return 3
    if str(cur.get("builtin_type") or "") != "code":
        print(json.dumps({"ok": False, "provider": provider,
                          "error": f"不是代码渠道（builtin_type={cur.get('builtin_type')!r}），拒绝下发"},
                         ensure_ascii=False))
        return 3

    remote_src = cur.get("code") or ""
    remote = sha16(remote_src) if remote_src else ""
    if remote and remote == local:
        print(json.dumps({"ok": True, "provider": provider, "changed": False,
                          "sha256": local, "spec_version": spec_version(src)},
                         ensure_ascii=False))
        return 0
    if dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "provider": provider,
                          "local_sha256": local, "remote_sha256": remote,
                          "code_bytes": len(src.encode("utf-8")),
                          "spec_version": spec_version(src)},
                         ensure_ascii=False, indent=1))
        return 0

    status, put = api(url, key, "PUT", f"/channels/{provider}", {"code": src})
    if status != 200:
        print(json.dumps({"ok": False, "where": "put", "status": status, "provider": provider,
                          **put}, ensure_ascii=False))
        return 3

    status, after = api(url, key, "GET", f"/channels/{provider}")
    after_src = (after.get("code") or "") if status == 200 else ""
    verified = bool(after_src) and sha16(after_src) == local
    print(json.dumps({
        "ok": verified,
        "provider": provider,
        "changed": True,
        "sha256": local,
        "remote_after": sha16(after_src) if after_src else "",
        "code_bytes": len(src.encode("utf-8")),
        "spec_version": spec_version(src),
        "note": "已下发并回读一致" if verified else "已下发但回读不一致，去管理端看 revision",
    }, ensure_ascii=False, indent=1))
    return 0 if verified else 4


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="下发 spec 到生产（平台接口 /platform/v1）")
    parser.add_argument("--provider")
    parser.add_argument("--spec")
    parser.add_argument("--url", default=None)
    parser.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--check", metavar="PROVIDER")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    url = resolve_url(args.url)
    key = read_secret(args.key_file, what="平台接口密钥")

    if args.list:
        return cmd_list(url, key)
    if args.check:
        return cmd_check(url, key, args.check, args.spec)
    if not args.provider:
        parser.error("需要 --provider（或用 --list / --check）")
    return cmd_deploy(url, key, args.provider, args.spec, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
