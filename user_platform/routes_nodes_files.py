"""Node host file browser backed by the structured host exec channel.

Two surfaces over one implementation:

* **Admin** ``/api/v1/admin/nodes/{node_id}/files*`` — platform administrators,
  any node in any state (an offline node can still be inspected for triage).
* **User** ``/api/v1/teams/my-nodes/{node_id}/files*`` — the signed-in user may
  only touch a node one of their groups was granted, and only while that node is
  an approved, online, real client. This mirrors the user terminal WebSocket
  gate in :mod:`.routes_nodes_terminal` — the file browser lives inside that
  terminal, so it must not be reachable where the terminal itself is refused.

The path parsing, command construction and response decoding are shared; only
the authorization differs. Writes on the user surface are audited.
"""
from __future__ import annotations

import base64
import binascii
import json
import ntpath
import posixpath
import re
import shlex
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from .deps import client_meta, get_current_user
from .models import User
from .node_client import get_local_node_client

router = APIRouter(prefix="/api/v1/admin/nodes", tags=["user-platform-nodes-admin"])
team_router = APIRouter(prefix="/api/v1/teams/my-nodes", tags=["user-platform-nodes-team"])

# File operations that change the node host filesystem — audited on the user
# surface (reads are not: listing a directory is not a state change).
_MUTATING_OPS = {"mkdir", "write", "rename", "delete"}

_WINDOWS_PATH_RE = re.compile(r"^/([A-Za-z]):(?:/(.*))?$")
_MAX_READ_BYTES = 1024 * 1024
_MAX_WINDOWS_WRITE_BYTES = 1024
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Git-repo scan (environment adoption): bounded by depth, result count and a
# prune list — a scan is a user click, not a filesystem walk. The prune list is
# dependency/build output only; a real checkout never lives inside one.
_GIT_REPO_SCAN_MAX_DEPTH = 5
_GIT_REPO_SCAN_DEFAULT_DEPTH = 3
_GIT_REPO_SCAN_MAX_REPOS = 50
_SCAN_PRUNE_DIRS = (
    "node_modules", ".venv", "venv", ".tox", "__pycache__", "site-packages",
    ".cache", "target", "dist", "build",
)

# Editors we know how to enumerate projects for. Each one keeps its own record
# of the directories it has been run in, and only that record is authoritative:
# scanning a generic ``~/projects`` would list directories no editor ever
# opened, and would show a Claude project while the user picked Codex.
_SCAN_PROVIDERS = ("claude", "codex", "opencode", "cursor", "gemini", "dsh")


class HostFileRequest(BaseModel):
    path: str = "/"
    operation: str = "list"
    content: str = Field(default="", max_length=2_000_000)
    destination: str = ""


def _path(value: str) -> str:
    raw = (value or "/").replace("\\", "/")
    if "\x00" in raw or any(part == ".." for part in raw.split("/")):
        raise HTTPException(status_code=400, detail="非法路径")
    clean = posixpath.normpath("/" + raw.lstrip("/"))
    if clean == "." or clean.startswith("/../") or clean == "/..":
        raise HTTPException(status_code=400, detail="非法路径")
    return clean


def _windows_path(value: str) -> tuple[str, str | None]:
    raw = value or "/"
    if "\x00" in raw or "\\" in raw or any(part == ".." for part in raw.split("/")):
        raise HTTPException(status_code=400, detail="非法 Windows 路径")
    if raw == "/":
        return "/", None
    match = _WINDOWS_PATH_RE.fullmatch(raw)
    if match is None:
        raise HTTPException(status_code=400, detail="Windows 路径必须为 /C:/... 格式")
    drive = match.group(1).upper()
    raw_tail_parts = (match.group(2) or "").split("/")
    tail_parts = [part for part in raw_tail_parts if part not in ("", ".")]
    if any(
        ":" in part or part.rstrip(". ") in {"", ".", ".."} or part != part.rstrip(". ")
        for part in tail_parts
    ):
        raise HTTPException(status_code=400, detail="非法 Windows 路径")
    virtual = f"/{drive}:" + (f"/{'/'.join(tail_parts)}" if tail_parts else "")
    native = f"{drive}:\\" + "\\".join(tail_parts)
    return virtual, native


def _native_to_windows_path(value: str) -> str:
    drive, tail = ntpath.splitdrive(value)
    if not re.fullmatch(r"[A-Za-z]:", drive) or not tail.startswith(("\\", "/")):
        raise ValueError("invalid Windows absolute path")
    parts = [part for part in tail.replace("\\", "/").split("/") if part]
    return f"/{drive[0].upper()}:" + (f"/{'/'.join(parts)}" if parts else "")


def _ps_data(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _powershell_command(body: str) -> str:
    prelude = (
        "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';"
        "$utf8=[Text.UTF8Encoding]::new($false);"
        "$OutputEncoding=$utf8;[Console]::OutputEncoding=$utf8;"
    )
    encoded = base64.b64encode((prelude + body).encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand {encoded}"


def _ps_path_assignment(native_path: str, name: str = "p") -> str:
    return (
        f"${name}=[Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{_ps_data(native_path)}'));"
    )


def _windows_command(op: str, native_path: str | None, content: str, destination: str | None) -> str:
    if op == "list" and native_path is None:
        return _powershell_command(
            "$entries=@(Get-PSDrive -PSProvider FileSystem | ForEach-Object {"
            "[pscustomobject]@{name=($_.Name+':');path=($_.Name+':\\');is_dir=$true;size=0}"
            "});[pscustomobject]@{entries=$entries}|ConvertTo-Json -Depth 4 -Compress"
        )
    if native_path is None:
        raise HTTPException(status_code=400, detail="不能修改文件系统根目录")

    assign = _ps_path_assignment(native_path)
    if op == "list":
        body = assign + (
            "if (-not (Test-Path -LiteralPath $p -PathType Container)){throw 'directory not found'};"
            "$entries=@(Get-ChildItem -LiteralPath $p -Force | ForEach-Object {"
            "[pscustomobject]@{name=$_.Name;path=$_.FullName;is_dir=$_.PSIsContainer;"
            "size=$(if ($_.PSIsContainer){0}else{$_.Length})}"
            "});[pscustomobject]@{entries=$entries}|ConvertTo-Json -Depth 4 -Compress"
        )
    elif op == "read":
        body = assign + (
            "if (-not (Test-Path -LiteralPath $p -PathType Leaf)){throw 'file not found'};"
            "$s=[IO.File]::OpenRead($p);try{$b=New-Object byte[] 1048576;"
            "$n=$s.Read($b,0,$b.Length);$data=[Convert]::ToBase64String($b,0,$n);"
            "$truncated=$s.Length -gt 1048576}finally{$s.Dispose()};"
            "[pscustomobject]@{data=$data;truncated=$truncated}|ConvertTo-Json -Compress"
        )
    elif op == "mkdir":
        body = assign + "[IO.Directory]::CreateDirectory($p)|Out-Null"
    elif op == "write":
        body = assign + f"$data=[Convert]::FromBase64String('{_ps_data(content)}');[IO.File]::WriteAllBytes($p,$data)"
    elif op == "rename":
        if destination is None:
            raise HTTPException(status_code=400, detail="缺少目标路径")
        body = assign + _ps_path_assignment(destination, "d") + "Move-Item -LiteralPath $p -Destination $d"
    else:
        body = assign + "if (-not (Test-Path -LiteralPath $p)){throw 'path not found'};Remove-Item -LiteralPath $p -Recurse -Force"
    return _powershell_command(body)


def _host_exec_error(result: dict[str, Any]) -> str | None:
    error = str(result.get("error") or "").strip()
    if error:
        return error
    exit_code = result.get("exitCode", result.get("exit_code", 0))
    try:
        failed_exit = int(exit_code) != 0
    except (TypeError, ValueError):
        return "节点返回了无效退出码"
    if failed_exit or ("success" in result and result.get("success") is False):
        return str(result.get("stderr") or "文件操作失败")
    return None


def _json_output(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("stdoutTruncated") or result.get("stdout_truncated"):
        raise HTTPException(status_code=502, detail="节点文件操作响应被截断")
    try:
        payload = json.loads(result.get("stdout") or "")
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=502, detail="节点返回了无效文件数据") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="节点返回了无效文件数据")
    return payload


def _windows_entries(result: dict[str, Any]) -> list[dict[str, Any]]:
    payload = _json_output(result)
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise HTTPException(status_code=502, detail="节点返回了无效目录数据")
    entries = []
    for item in raw_entries:
        if not isinstance(item, dict):
            raise HTTPException(status_code=502, detail="节点返回了无效目录项")
        try:
            entry_path = _native_to_windows_path(str(item.get("path") or ""))
            size = int(item.get("size") or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=502, detail="节点返回了无效目录项") from exc
        entries.append({
            "name": str(item.get("name") or entry_path.rsplit("/", 1)[-1]),
            "path": entry_path,
            "is_dir": bool(item.get("is_dir")),
            "size": size,
        })
    entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return entries


def _require_admin(user: User = Depends(get_current_user)) -> User:
    if user is None or user.role != "admin" or user.is_deleted or user.is_blocked or user.status != "active":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


async def _require_node_access(node_id: str, user: User = Depends(get_current_user)) -> User:
    """User-surface gate: a granted node, in a state that supports host access.

    Same two checks the user terminal WebSocket makes (see
    ``routes_nodes_terminal.user_node_terminal``): the caller must hold a
    GroupNode grant for this node, and the node must be an approved, online,
    real client. A grouping container (``is_passive``) has no host to browse.

    Kept intentionally strict — unlike the admin surface, a user may not reach
    into an offline or unapproved node.
    """
    from .nodes_service import nodes_service

    if await nodes_service.user_can_use_node(str(user.id), node_id) is None:
        raise HTTPException(status_code=403, detail="无权访问该节点")
    live = (await nodes_service._live_node_map()).get(node_id)
    if live is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    online = live.get("online") if "online" in live else live.get("connected")
    if live.get("is_passive") or live.get("status") != "approved" or not online:
        raise HTTPException(status_code=409, detail="节点未审批、离线或不支持文件浏览")
    return user


async def _audit_user_file_op(
    request: Request,
    user: User,
    node_id: str,
    operation: str,
    payload: dict[str, Any],
) -> None:
    """Record a user-surface host filesystem write (best-effort).

    Mirrors the terminal audit: host-grade actions are always recorded, and a
    failure here never fails an operation that already happened.
    """
    try:
        from .deps import resolve_team_id
        from .team_users_service import team_users_service

        ip, ua = client_meta(request)
        await team_users_service.record_audit(
            await resolve_team_id(str(user.id)),
            str(user.id),
            f"node.file_{operation}",
            request={"node_id": node_id, **payload},
            response={"ok": True},
            source_ip=ip,
            user_agent=ua,
        )
    except Exception:  # noqa: BLE001 - audit must never break the file action
        return


async def _node_is_windows(node_id: str) -> tuple[Any, bool]:
    """Resolve the live node client + whether the target node runs Windows."""
    client = get_local_node_client()
    try:
        nodes = await client.list_nodes()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    node = next((item for item in nodes if item.get("node_id") == node_id), None)
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    return client, str((node.get("capabilities") or {}).get("os") or "").lower() == "windows"


async def _do_host_file(node_id: str, req: HostFileRequest) -> dict[str, Any]:
    """Run one host file operation. Authorization is the caller's job."""
    op = (req.operation or "list").strip().lower()
    if op not in {"home", "list", "read", "mkdir", "write", "rename", "delete"}:
        raise HTTPException(status_code=400, detail="不支持的文件操作")

    client, is_windows = await _node_is_windows(node_id)

    if is_windows:
        if op == "home":
            path, native_path = "/", None
            command = _powershell_command("[Console]::Out.Write((Get-Location).Path)")
            cwd = ""
        else:
            path, native_path = _windows_path(req.path)
            destination = None
            if op == "rename":
                _, destination = _windows_path(req.destination)
                if destination is None:
                    raise HTTPException(status_code=400, detail="不能重命名到文件系统根目录")
            if op in {"write", "mkdir", "rename", "delete"} and native_path is None:
                raise HTTPException(status_code=400, detail="不能修改文件系统根目录")
            if op in {"rename", "delete"} and path.count("/") == 1:
                raise HTTPException(status_code=400, detail="不能修改驱动器根目录")
            if op == "write" and len(req.content.encode("utf-8")) > _MAX_WINDOWS_WRITE_BYTES:
                raise HTTPException(status_code=400, detail="Windows 节点单次写入最多支持 1 KiB")
            command = _windows_command(op, native_path, req.content, destination)
            cwd = ""
    else:
        if op == "home":
            path = "/"
            command = "printf '%s' \"$HOME\""
        else:
            path = _path(req.path)
            qpath = shlex.quote(path)
            if op == "list":
                # 纯 POSIX 实现：GNU find 的 -printf 是 Linux 专属，macOS/BSD find
                # 直接报 "unknown primary or operator"。cd 进目录用内置 [ ] 判类型、
                # wc -c 取字节数（FIFO 等特殊文件不打开内容，避免 wc 挂死等写入端），
                # 输出仍是「类型\t字节数\t绝对路径」，解析协议不变。
                command = (
                    f"if [ -d {qpath} ]; then cd {qpath} || exit 2; "
                    f'for name in .* *; do case "$name" in .|..) continue;; esac; '
                    f'[ -e "$name" ] || [ -L "$name" ] || continue; '
                    f'if [ -d "$name" ]; then printf \'d\\t0\\t%s\\n\' "${{PWD%/}}/$name"; '
                    f'elif [ -f "$name" ]; then printf \'f\\t%s\\t%s\\n\' "$(wc -c < "$name")" "${{PWD%/}}/$name"; '
                    f'else printf \'f\\t0\\t%s\\n\' "${{PWD%/}}/$name"; fi; '
                    f"done; else exit 2; fi"
                )
            elif op == "read":
                command = f"if [ -f {qpath} ]; then head -c {_MAX_READ_BYTES} {qpath}; else exit 2; fi"
            elif op == "mkdir":
                command = f"mkdir -p {qpath}"
            elif op == "write":
                # 不走 base64：macOS base64 解码是 -D（-d 是 GNU 专有）。内容经
                # shlex.quote 进单引号不做任何展开；NUL 穿不过 argv，明确拒绝。
                if "\x00" in req.content:
                    raise HTTPException(status_code=400, detail="仅支持写入 UTF-8 文本内容")
                command = f"printf %s {shlex.quote(req.content)} > {qpath}"
            elif op == "rename":
                destination_path = _path(req.destination)
                command = f"mv {qpath} {shlex.quote(destination_path)}"
            else:
                command = f"rm -rf -- {qpath}"
        cwd = "/"

    try:
        result = await client.host_exec(node_id, command, cwd=cwd, max_output_bytes=2_000_000)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if error := _host_exec_error(result):
        raise HTTPException(status_code=400, detail=error)

    if op == "home":
        try:
            if is_windows:
                raw_home = str(result.get("stdout") or "").strip()
                home_path = _native_to_windows_path(raw_home)
            else:
                raw_home = str(result.get("stdout") or "").strip()
                if not raw_home.startswith("/"):
                    raise ValueError("home path is not absolute")
                home_path = _path(raw_home)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=502, detail="节点返回了无效用户目录") from exc
        return {"path": home_path}

    if op == "read":
        if is_windows:
            payload = _json_output(result)
            try:
                raw = base64.b64decode(str(payload.get("data") or ""), validate=True)
                content = raw.decode("utf-8")
            except (binascii.Error, UnicodeDecodeError) as exc:
                raise HTTPException(status_code=400, detail="仅支持预览 UTF-8 文本文件") from exc
            return {"path": path, "content": content, "truncated": bool(payload.get("truncated"))}
        return {"path": path, "content": result.get("stdout", ""), "truncated": result.get("stdoutTruncated", False)}
    if op == "list":
        if is_windows:
            entries = _windows_entries(result)
        else:
            entries = []
            for line in (result.get("stdout") or "").splitlines():
                kind, size, entry_path = (line.split("\t", 2) + ["", "", ""])[:3]
                if entry_path:
                    entries.append({"name": entry_path.rsplit("/", 1)[-1], "path": entry_path, "is_dir": kind == "d", "size": int(size or 0)})
            entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
        return {"path": path, "entries": entries}
    return {"ok": True, "path": path, "operation": op}


@router.post("/{node_id}/files")
async def node_host_file(
    node_id: str, req: HostFileRequest, user: User = Depends(_require_admin)
) -> dict[str, Any]:
    del user  # 管理端不需要调用者身份，鉴权已由依赖完成
    return await _do_host_file(node_id, req)


def _scan_prune_expression() -> str:
    """The ``-name a -o -name b`` chain shared by both scan commands."""
    return " -o ".join(f"-name {shlex.quote(name)}" for name in _SCAN_PRUNE_DIRS)


# ── 编辑器自己的项目记录 ─────────────────────────────────────────────────────
#
# 「节点上已有哪些项目」这件事，只有编辑器自己知道：每个编辑器都留了一份它
# 在哪些目录里跑过的记录。所以扫描读的是那份记录，不是去猜 ~/projects 之类的
# 通用目录（那会列出没人打开过的目录），也不是反解 slug（那有歧义）。
#
# 各编辑器的记录位置（本仓库实测）：
#
#   claude   ~/.claude.json 的 ``projects`` 键 —— 真实路径，正斜杠形式
#   codex    ~/.codex/sessions/**/rollout-*.jsonl 首行 payload.cwd
#   opencode ~/.local/share/opencode/opencode.db 的 project.worktree（sqlite）
#   cursor   ~/.cursor/projects/<slug>/          —— 只有转义目录名，本机无实例
#   gemini   无项目历史（只有 settings.json）
#   dsh      $DSH_HOME（默认 ~/.dsh），暂无已知格式
#
# 拿不到真实路径的（cursor/gemini/dsh）返回空列表，由前端引导去「浏览目录」，
# 而不是拿一个转义目录名冒充路径——那会存进环境、派发时才发现跑不了。

# 每个编辑器的 POSIX 提取命令：输出逐行一个绝对路径。
# ``HOOME`` 占位由调用方替换成已 quote 的 HOME，避免每个片段自己拼引号。
_EDITOR_PROJECT_COMMANDS_POSIX: dict[str, str] = {
    # claude：全局配置里的 projects 键就是真实路径，纯文本即可取出；不读
    # projects/<slug>/（那是转义目录名，反解有歧义），也不读取其中的 jsonl。
    "claude": (
        r"""grep -oE '"(/[A-Za-z][^"]*|[A-Za-z]:[\\/][^"]*)"[[:space:]]*:[[:space:]]*\{' """
        r"""__HOME__/.claude.json 2>/dev/null | sed 's/"//g; s/[[:space:]]*:[[:space:]]*{$//'"""
    ),
    # codex：session 记录首行的 payload.cwd。临时目录是噪音，过滤掉。
    "codex": (
        r"""grep -rhoE '"cwd":"[^"]*"' __HOME__/.codex/sessions 2>/dev/null """
        r"""| sed 's/^"cwd":"//; s/"$//; s#\\\\#/#g' """
        r"""| grep -vE '/(Temp|tmp)/|/var/folders/' """
    ),
    # opencode：项目表在 sqlite 里。节点上通常没有 sqlite3 命令，故用 node 的
    # 内置 node:sqlite（v22+）读——节点自己就跑 node，一定有。
    "opencode": (
        r"""node -e 'const{DatabaseSync}=require("node:sqlite");"""
        r"""const p=process.env.HOME+"/.local/share/opencode/opencode.db";"""
        r"""try{const d=new DatabaseSync(p);"""
        r"""for(const r of d.prepare("SELECT worktree FROM project WHERE worktree IS NOT NULL").all())"""
        r"""if(r.worktree&&r.worktree!=="/")console.log(r.worktree)}catch(e){}' 2>/dev/null"""
    ),
}

# 每个编辑器的 Windows 提取命令（PowerShell）。
_EDITOR_PROJECT_COMMANDS_WINDOWS: dict[str, str] = {
    # claude：与 POSIX 同一套正则，直接从原文提取 projects 的键。**不能用
    # ConvertFrom-Json**：Windows 路径只差大小写（D:/x 与 d:/x），而 PowerShell
    # 的 JSON 解析是大小写不敏感的，会把它们当重复键抛
    # DuplicateKeysInJsonString，整个命令以退出码 1 失败——实测踩过。
    # Sort-Object -Unique 默认也是大小写不敏感，正好把这类重复合并掉。
    "claude": (
        "$f=Join-Path $env:USERPROFILE '.claude.json';"
        "if(Test-Path -LiteralPath $f){"
        "[regex]::Matches([IO.File]::ReadAllText($f),"
        "'\"(/[A-Za-z][^\"]*|[A-Za-z]:[\\\\/\"][^\"]*)\"\\s*:\\s*\\{')"
        "|ForEach-Object{$_.Groups[1].Value.Replace('\\\\','\\').Replace('/','/')}"
        "|Sort-Object -Unique}"
    ),
    # codex：扫 session 记录的 cwd 字段。
    "codex": (
        "$root=Join-Path $env:USERPROFILE '.codex\\sessions';"
        "if(Test-Path -LiteralPath $root){"
        "Get-ChildItem -LiteralPath $root -Recurse -Filter 'rollout-*.jsonl' -ErrorAction SilentlyContinue"
        "|ForEach-Object{"
        "$m=[regex]::Match((Get-Content -LiteralPath $_.FullName -TotalCount 1 -ErrorAction SilentlyContinue),"
        "'\"cwd\":\"([^\"]*)\"');"
        "if($m.Success){$m.Groups[1].Value.Replace('\\\\','\\')}}"
        "|Where-Object{$_ -notmatch '\\\\(Temp|tmp)\\\\'}"
        "|Sort-Object -Unique}"
    ),
    # opencode：同样读 sqlite，用 node:sqlite。
    "opencode": (
        "node -e \"const{DatabaseSync}=require('node:sqlite');"
        "const p=process.env.USERPROFILE+'\\\\.local\\\\share\\\\opencode\\\\opencode.db';"
        "try{const d=new DatabaseSync(p);"
        "for(const r of d.prepare('SELECT worktree FROM project WHERE worktree IS NOT NULL').all())"
        "if(r.worktree&&r.worktree!=='/')console.log(r.worktree)}catch(e){}\" 2>$null"
    ),
}


def _editor_project_command(provider: str, *, is_windows: bool, home: str) -> str | None:
    """该编辑器列出「它开过哪些项目目录」的命令；不认识编辑器时返回 None。

    ``home`` 是节点上的用户目录（POSIX 形式或原生 Windows 形式），由调用方先
    探测——各编辑器的记录都挂在它下面。
    """
    table = _EDITOR_PROJECT_COMMANDS_WINDOWS if is_windows else _EDITOR_PROJECT_COMMANDS_POSIX
    template = table.get(str(provider or "").strip().lower())
    if template is None:
        return None
    if is_windows:
        return _powershell_command(template)
    return template.replace("__HOME__", shlex.quote(home))


def _posix_git_repo_scan_command(roots: list[str], depth: int) -> str:
    """List git working trees under each of ``roots``, bounded and pruned.

    ``-prune`` on the dependency directories keeps the walk off
    ``node_modules``-shaped trees (the difference between milliseconds and
    minutes). ``.git`` itself is pruned too so its object store is never
    enumerated, and it is printed whether it is a directory (a normal clone)
    or a file (a worktree/submodule checkout) — either way its parent is a
    working tree worth listing. find 接受多个起点，不存在的起点报错但已被
    ``2>/dev/null`` 吞掉，所以缺目录的标准位置不会变成一次失败。

    GNU/BSD 都支持的写法：不用 ``-printf``（macOS find 没有）；``-maxdepth``
    两者皆有；``\\( ... \\)`` 分组加显式 ``-print``（出现显式动作后 find 不再
    隐式打印）。超时由调用方给的 ``timeout_ms`` 兜底。
    """
    qroots = " ".join(shlex.quote(r) for r in roots)
    prune = _scan_prune_expression()
    return (
        f"find {qroots} -maxdepth {depth} "
        f"\\( -type d \\( {prune} \\) \\) -prune -o -name .git -prune -print 2>/dev/null"
    )


def _windows_git_repo_scan_command(roots: list[str], depth: int) -> str:
    """PowerShell equivalent of :func:`_posix_git_repo_scan_command`.

    Enumerates ``.git`` entries (dir or file — a worktree's ``.git`` is a file)
    with a depth-bounded manual walk, pruning the same dependency directories.
    ``-Force`` is required or hidden entries like ``.git`` are skipped. 多个起
    点逐个解码进 ``$roots`` 后依次 Walk；不存在的起点 Get-ChildItem 静默报错，
    不影响其他起点。
    """
    prune = ",".join(f"'{name}'" for name in _SCAN_PRUNE_DIRS)
    decode_roots = "".join(
        "$roots+=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
        f"{_ps_data(root)}'));"
        for root in roots
    )
    body = (
        f"$roots=@();{decode_roots}"
        + f"$max={depth};$prune=@({prune});$out=New-Object System.Collections.ArrayList;"
        + "function Walk([string]$d,[int]$level){"
        + "if($level -gt $max){return};"
        + "$items=@(Get-ChildItem -LiteralPath $d -Force -ErrorAction SilentlyContinue);"
        + "foreach($i in $items){"
        + "if($i.Name -eq '.git'){[void]$out.Add($d);continue};"
        + "if($i.PSIsContainer -and ($prune -notcontains $i.Name)){Walk $i.FullName ($level+1)}"
        + "}};"
        + "foreach($r in $roots){Walk $r 0};"
        + "[pscustomobject]@{repos=@($out)}|ConvertTo-Json -Depth 4 -Compress"
    )
    return _powershell_command(body)


def _parse_posix_scan(stdout: str) -> list[str]:
    """Turn ``find``'s ``.../.git`` lines into the parent working-tree paths."""
    repos: list[str] = []
    for line in (stdout or "").splitlines():
        entry = line.strip()
        if not entry.endswith("/.git"):
            continue
        parent = entry[: -len("/.git")]
        if parent:
            repos.append(parent)
    return repos


def _parse_windows_scan(result: dict[str, Any]) -> list[str]:
    payload = _json_output(result)
    raw = payload.get("repos")
    if not isinstance(raw, list):
        return []
    repos: list[str] = []
    for item in raw:
        try:
            repos.append(_native_to_windows_path(str(item or "")))
        except (TypeError, ValueError):
            continue
    return repos


class GitRepoScanReq(BaseModel):
    """Scan parameters.

    ``provider`` is the editor whose own project record is read — that record is
    what makes the list meaningful (and what keeps a Codex pick from listing
    Claude's projects). ``root`` empty means "list what that editor has opened";
    a non-empty ``root`` scans exactly that directory instead, which is what the
    directory browser sends once the user navigates somewhere specific.
    """

    provider: str = ""
    root: str = ""
    depth: int = _GIT_REPO_SCAN_DEFAULT_DEPTH


def _normalize_scanned_path(raw: str, *, is_windows: bool) -> str | None:
    """Normalize one path a node reported into the virtual form we hand back.

    Both editors record native paths (``D:/code/x`` or ``C:\\code\\x``); the API
    speaks the virtual form (``/D:/code/x``). Anything that is not an absolute
    path is dropped rather than guessed at.
    """
    value = (raw or "").strip().strip('"')
    if not value:
        return None
    try:
        if is_windows:
            return _native_to_windows_path(value.replace("/", "\\"))
        return _path(value)
    except (HTTPException, TypeError, ValueError):
        return None


async def _do_git_repo_scan(node_id: str, req: GitRepoScanReq) -> dict[str, Any]:
    """List the project directories an editor has opened on a node.

    Authorization is the caller's job. With a ``provider`` this reads that
    editor's own record of the directories it ran in — the only authoritative
    source, and the thing that makes the result editor-specific. Without one (or
    for an editor with no usable record) the result is empty and the caller
    should fall back to browsing the filesystem.

    A non-empty ``root`` short-circuits all of that: scan exactly that directory
    for git working trees, which is what the directory browser asks for.
    """
    client, is_windows = await _node_is_windows(node_id)
    depth = max(1, min(int(req.depth or _GIT_REPO_SCAN_DEFAULT_DEPTH), _GIT_REPO_SCAN_MAX_DEPTH))

    root = (req.root or "").strip()
    if root:
        if is_windows:
            native = _windows_path(root)[1] or "C:\\"
            virtual = _windows_path(root)[0]
            command = _windows_git_repo_scan_command([native], depth)
        else:
            virtual = _path(root)
            command = _posix_git_repo_scan_command([virtual], depth)
        try:
            result = await client.host_exec(
                node_id, command, cwd="", timeout_ms=60_000, max_output_bytes=1_000_000
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if error := _host_exec_error(result):
            raise HTTPException(status_code=400, detail=error)
        repos = (
            _parse_windows_scan(result)
            if is_windows
            else _parse_posix_scan(str(result.get("stdout") or ""))
        )
        return {
            "root": virtual,
            "depth": depth,
            "repos": _dedupe_nested(repos),
            "truncated": False,
            "source": "directory",
        }

    provider = str(req.provider or "").strip().lower()
    if provider not in _SCAN_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"不支持的编辑器：{provider or '(空)'}")

    # 各编辑器的记录都挂在用户目录下，先探测它。探测失败不报错——多数编辑器
    # 的记录本来就可能不存在（没跑过），空列表才是正确结果。
    try:
        home_res = await client.host_exec(
            node_id,
            _powershell_command("[Console]::Out.Write($env:USERPROFILE)")
            if is_windows
            else "printf '%s' \"$HOME\"",
            cwd="",
            max_output_bytes=8192,
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    raw_home = str(home_res.get("stdout") or "").strip()
    if not raw_home:
        raise HTTPException(status_code=502, detail="节点返回了空用户目录")
    if is_windows:
        try:
            virtual_home = _native_to_windows_path(ntpath.normpath(raw_home))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=502, detail="节点返回了无效用户目录") from exc
    else:
        virtual_home = _path(raw_home)

    command = _editor_project_command(provider, is_windows=is_windows, home=virtual_home)
    if command is None:
        # 该编辑器没有已知的项目记录格式（cursor/gemini/dsh 目前如此）。空列表 +
        # 让前端引导去浏览目录，好过拿转义目录名冒充路径。
        return {
            "root": virtual_home,
            "depth": depth,
            "repos": [],
            "truncated": False,
            "source": "editor",
        }

    try:
        result = await client.host_exec(
            node_id, command, cwd="", timeout_ms=60_000, max_output_bytes=1_000_000
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # 退出码在这里没有意义，只看 stdout：
    #   * grep 找不到东西时退出 1——而"该编辑器没在这台节点上开过项目"正是靠这个
    #     表达的，那是正常的空，不是失败；
    #   * node 的 sqlite 是实验特性，会把警告写到 stderr 并带非 0 码，但 stdout
    #     的数据是好的。
    # 所以记录读不到 = 空列表。若把它当错误，前端只会看到一片空，分不清是
    # "没有记录"还是"读失败了"。
    stdout = str(result.get("stdout") or "")
    candidates = [line for line in stdout.splitlines() if line.strip()]
    repos: list[str] = []
    for raw in candidates:
        normalized = _normalize_scanned_path(raw, is_windows=is_windows)
        if normalized:
            repos.append(normalized)
    unique = _dedupe_nested(repos)
    truncated = len(unique) > _GIT_REPO_SCAN_MAX_REPOS
    return {
        "root": virtual_home,
        "depth": depth,
        "repos": unique[:_GIT_REPO_SCAN_MAX_REPOS],
        "truncated": truncated,
        "source": "editor",
    }


def _dedupe_nested(paths: list[str]) -> list[str]:
    """Unique paths, dropping any that sits under another listed path.

    A repo nested inside another repo's tree would otherwise be listed twice;
    the shallowest is the one worth adopting.
    """
    unique = sorted(set(paths))
    top: list[str] = []
    for path in unique:
        if any(path != other and path.startswith(other.rstrip("/") + "/") for other in unique):
            continue
        top.append(path)
    return top


@router.post("/{node_id}/git-repos")
async def node_git_repo_scan(
    node_id: str, req: GitRepoScanReq, user: User = Depends(_require_admin)
) -> dict[str, Any]:
    """List git working trees under a node directory (admin surface)."""
    del user
    return await _do_git_repo_scan(node_id, req)


@team_router.post("/{node_id}/files")
async def user_node_host_file(
    node_id: str,
    req: HostFileRequest,
    request: Request,
    user: User = Depends(_require_node_access),
) -> dict[str, Any]:
    """Host file operation on a node the signed-in user is authorized to use."""
    result = await _do_host_file(node_id, req)
    op = (req.operation or "list").strip().lower()
    if op in _MUTATING_OPS:
        await _audit_user_file_op(
            request, user, node_id, op, {"path": req.path, "destination": req.destination or ""}
        )
    return result


@team_router.post("/{node_id}/git-repos")
async def user_node_git_repo_scan(
    node_id: str,
    req: GitRepoScanReq,
    user: User = Depends(_require_node_access),
) -> dict[str, Any]:
    """List git working trees under a node directory (user surface).

    Read-only: nothing is written, so it is not audited. The caller must hold a
    grant for this node and the node must be approved, online and a real client
    — the same gate the file browser and terminal use, since a scan reads the
    node's disk just as the file browser does.
    """
    return await _do_git_repo_scan(node_id, req)


def _upload_destination(is_windows: bool, directory: str, filename: str) -> tuple[str, str]:
    """Resolve (virtual_path, node_native_path) for uploading ``filename`` into
    ``directory``. The filename is validated as a single path segment — no
    separators, no traversal, no drive letter — so it cannot escape the chosen
    directory or smuggle in an absolute path."""
    name = (filename or "").strip()
    if not name or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="非法文件名")
    if "/" in name or "\\" in name or "\x00" in name or ":" in name:
        raise HTTPException(status_code=400, detail="文件名不能包含路径分隔符")
    if is_windows:
        virtual, native = _windows_path(directory)
        if native is None:
            raise HTTPException(status_code=400, detail="不能上传到文件系统根目录")
        # Reuse the strict segment checks by validating the full joined path.
        joined_virtual = f"{virtual.rstrip('/')}/{name}"
        _, joined_native = _windows_path(joined_virtual)
        if joined_native is None:  # pragma: no cover - defensive
            raise HTTPException(status_code=400, detail="非法 Windows 路径")
        return joined_virtual, joined_native
    directory_path = _path(directory)
    joined = posixpath.normpath(f"{directory_path.rstrip('/')}/{name}")
    if joined in {"/", "."} or ".." in joined.split("/"):
        raise HTTPException(status_code=400, detail="非法路径")
    return joined, joined


async def _do_host_file_upload(
    node_id: str, path: str, file: UploadFile, overwrite: bool
) -> dict[str, Any]:
    """Upload one file to a node host directory. Authorization is the caller's job."""
    data = await file.read(_MAX_UPLOAD_BYTES + 1)
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件不能超过 10 MiB")

    client, is_windows = await _node_is_windows(node_id)

    virtual_path, native_path = _upload_destination(is_windows, path, file.filename or "")
    try:
        result = await client.upload_file(node_id, native_path, data, overwrite=bool(overwrite))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "上传失败")
    return {
        "ok": True,
        "path": virtual_path,
        "bytes_written": int(result.get("bytes_written") or 0),
    }


@router.post("/{node_id}/files/upload")
async def node_host_file_upload(
    node_id: str,
    path: str = Form(...),
    file: UploadFile = File(...),
    overwrite: bool = Form(False),
    user: User = Depends(_require_admin),
) -> dict[str, Any]:
    """Upload a binary file to a node host directory via chunked HostFileUpload.

    ``path`` is the target directory (virtual form: ``/`` for POSIX, ``/C:/..``
    for Windows). The uploaded part's filename becomes the destination name; the
    node writes to a temp file and atomically renames on the final chunk.
    """
    del user  # 管理端不需要调用者身份，鉴权已由依赖完成
    return await _do_host_file_upload(node_id, path, file, overwrite)


@team_router.post("/{node_id}/files/upload")
async def user_node_host_file_upload(
    node_id: str,
    request: Request,
    path: str = Form(...),
    file: UploadFile = File(...),
    overwrite: bool = Form(False),
    user: User = Depends(_require_node_access),
) -> dict[str, Any]:
    """Upload to a node the signed-in user is authorized to use (audited)."""
    result = await _do_host_file_upload(node_id, path, file, overwrite)
    await _audit_user_file_op(
        request, user, node_id, "upload", {"path": result.get("path") or path}
    )
    return result
