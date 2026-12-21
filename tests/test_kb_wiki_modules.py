"""Wiki 业务模块树（mc_wiki_module / kb.module.* / kb.doc.move_to_module）离线测试（不连 PG）。

覆盖四块：

1. ``mc_wiki_module`` DDL/Tortoise Model、``mc_wiki_doc.module_id`` 与旧 folder
   数据的幂等改名迁移 SQL（表改名 + 列改名 + kind 回填）；
2. 方法面注册（kb.module.create/list/update/delete、kb.doc.move_to_module）+ schema 一致性；
3. service 模块 CRUD / 树 / kind 层级推导 / code 唯一 / 级联删除归「未归类」 /
   move_doc（monkeypatch 内存假连接池，同 test_kb_wiki_p0.py 的 FakePool 范式）；
4. 迁移脚本的标题解析（「域 › 模块名」/「域 — 域总览」/无层级）。

语义提醒：这是**业务模块树**（域→功能模块→子模块），不是文件系统目录。
"""
from __future__ import annotations

import importlib.util
import re
import sys
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load_migration_module():
    """按路径加载 script/migrate_wiki_modules.py（script/ 不是包，无 __init__）。"""
    path = _ROOT / "script" / "migrate_wiki_modules.py"
    spec = importlib.util.spec_from_file_location("migrate_wiki_modules", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


# ── 1. DDL / Model / 迁移 SQL ────────────────────────────────────
def test_module_table_ddl_and_model_importable():
    from kb.models import (
        DDL,
        MODULE_KINDS,
        WikiDoc,
        WikiModule,
        _DOC_DDL,
        _INDEX_SQL,
        _MODULE_DDL,
        _MODULE_MIGRATION_SQL,
        _RENAME_FOLDER_TABLE_SQL,
    )

    assert WikiModule._meta.db_table == "mc_wiki_module"
    assert "mc_wiki_module" in _MODULE_DDL
    assert any("mc_wiki_module" in d for d in DDL)
    # 页面表：新库带 module_id；存量库由 _MODULE_MIGRATION_SQL 从 folder_id 改名拷值。
    assert "module_id" in _DOC_DDL
    assert any("ADD COLUMN IF NOT EXISTS module_id" in s for s in _MODULE_MIGRATION_SQL)
    assert any("DROP COLUMN folder_id" in s for s in _MODULE_MIGRATION_SQL)
    assert "module_id" in WikiDoc._meta.fields
    assert any("idx_wiki_doc_module" in s for s in _INDEX_SQL)
    assert any("idx_wiki_module_parent" in s for s in _INDEX_SQL)
    assert any("ux_wiki_module_project_code" in s for s in _INDEX_SQL)  # code 项目内唯一
    # kind 层级：迁移 SQL 按深度回填 domain/module/submodule
    for k in MODULE_KINDS:
        assert k in " ".join(_MODULE_MIGRATION_SQL)
    # 旧表改名守卫：folder 存在且 module 不存在才 RENAME
    assert "mc_wiki_folder" in _RENAME_FOLDER_TABLE_SQL[0]
    assert "RENAME TO mc_wiki_module" in _RENAME_FOLDER_TABLE_SQL[0]


def test_module_kind_hierarchy():
    from kb.models import MODULE_KINDS

    assert MODULE_KINDS == ("domain", "module", "submodule")


# ── 2. 方法面注册 ────────────────────────────────────────────────
def test_module_methods_registered():
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    assert {
        "kb.module.create", "kb.module.list", "kb.module.update", "kb.module.delete",
        "kb.doc.move_to_module",
    } <= names
    # 旧 folder 方法必须已下线
    assert not ({"kb.folder.create", "kb.folder.list", "kb.folder.update",
                 "kb.folder.delete", "kb.doc.move"} & names)


def test_module_method_schema_consistent():
    from testing_platform.surface.methods import get_method

    for name in ("kb.module.create", "kb.module.list", "kb.module.update",
                 "kb.module.delete", "kb.doc.move_to_module"):
        m = get_method(name)
        props = set((m.params_schema or {}).get("properties") or {})
        for req in (m.params_schema or {}).get("required") or []:
            assert req in props, f"{name}: required {req} 不在 properties"


def test_doc_methods_accept_module_id():
    from testing_platform.surface.methods import get_method

    for name in ("kb.doc.create", "kb.doc.update", "kb.doc.list"):
        props = (get_method(name).params_schema or {}).get("properties") or {}
        assert "module_id" in props, f"{name} 缺 module_id 参数"
        assert "folder_id" not in props, f"{name} 仍残留 folder_id"


# ── 3. service（内存假连接池）───────────────────────────────────
class _Tx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakeConn:
    """最小内存实现：只覆盖 kb.service 模块链路用到的 SQL 形态。"""

    def __init__(self, *, projects=("proj-1",), docs=None):
        self.projects = set(projects)
        self.modules: dict[str, dict] = {}
        # doc_id -> {id, project_id, module_id}
        self.docs: dict[str, dict] = docs or {}

    # -- 辅助 ------------------------------------------------------
    def add_module(self, *, project_id="proj-1", name="域", parent_id=None,
                   kind="domain", code=None, order=0) -> str:
        mid = str(uuid.uuid4())
        self.modules[mid] = {
            "id": mid, "project_id": project_id, "parent_id": parent_id,
            "kind": kind, "name": name, "description": None, "code": code, "order": order,
        }
        return mid

    def _module_row(self, mid) -> dict | None:
        m = self.modules.get(str(mid))
        if m is None:
            return None
        doc_count = sum(1 for d in self.docs.values() if str(d.get("module_id")) == str(mid))
        return {**m, "doc_count": doc_count, "created_at": None, "updated_at": None}

    @staticmethod
    def _is(sql: str, *needles: str) -> bool:
        s = " ".join(sql.split())
        return all(n in s for n in needles)

    # -- asyncpg API ----------------------------------------------
    def transaction(self):
        return _Tx(self)

    async def fetchrow(self, sql: str, *args):
        if self._is(sql, "FROM mc_projects WHERE id"):
            return {"id": args[0], "name": "P"} if str(args[0]) in self.projects else None
        if "SELECT f.id, f.project_id, f.parent_id" in sql and "WHERE f.id = $1" in sql:
            return self._module_row(args[0])
        if "SELECT id, project_id, parent_id FROM mc_wiki_module WHERE id = $1" in sql:
            m = self.modules.get(str(args[0]))
            return {k: m[k] for k in ("id", "project_id", "parent_id")} if m else None
        if "SELECT id, project_id, parent_id, kind FROM mc_wiki_module WHERE id = $1" in sql:
            m = self.modules.get(str(args[0]))
            return {k: m[k] for k in ("id", "project_id", "parent_id", "kind")} if m else None
        if "SELECT id, project_id, kind FROM mc_wiki_module WHERE id = $1" in sql:
            m = self.modules.get(str(args[0]))
            return {k: m[k] for k in ("id", "project_id", "kind")} if m else None
        if "SELECT id, parent_id, kind FROM mc_wiki_module WHERE id = $1" in sql:
            m = self.modules.get(str(args[0]))
            return {k: m[k] for k in ("id", "parent_id", "kind")} if m else None
        if "SELECT id, project_id FROM mc_wiki_module WHERE id = $1" in sql:
            m = self.modules.get(str(args[0]))
            return {k: m[k] for k in ("id", "project_id")} if m else None
        if "SELECT id FROM mc_wiki_module WHERE project_id = $1 AND code = $2 AND id <> $3" in sql:
            for m in self.modules.values():
                if m["code"] == args[1] and str(m["id"]) != str(args[2]):
                    return {"id": m["id"]}
            return None
        if "SELECT id FROM mc_wiki_module WHERE project_id = $1 AND code = $2" in sql:
            for m in self.modules.values():
                if m["code"] == args[1]:
                    return {"id": m["id"]}
            return None
        if "SELECT id FROM mc_wiki_module WHERE id = $1" in sql:
            return {"id": args[0]} if str(args[0]) in self.modules else None
        if "INSERT INTO mc_wiki_module" in sql and "RETURNING id" in sql:
            pid, parent, kind, name, desc, code, order = args
            mid = str(uuid.uuid4())
            self.modules[mid] = {
                "id": mid, "project_id": pid, "parent_id": parent, "kind": kind,
                "name": name, "description": desc, "code": code, "order": int(order),
            }
            return {"id": mid}
        if "SELECT id, project_id FROM mc_wiki_doc WHERE id = $1" in sql:
            d = self.docs.get(str(args[0]))
            return {"id": d["id"], "project_id": d["project_id"]} if d else None
        return None

    async def fetch(self, sql: str, *args):
        if "SELECT f.id, f.project_id, f.parent_id" in sql and "WHERE f.project_id = $1" in sql:
            return [
                r for r in (self._module_row(mid) for mid in self.modules)
                if r and str(r["project_id"]) == str(args[0])
            ]
        if "SELECT id, parent_id FROM mc_wiki_module" in sql and "$1" not in sql:
            return [{"id": m["id"], "parent_id": m["parent_id"]} for m in self.modules.values()]
        if "UPDATE mc_wiki_doc SET module_id = NULL" in sql:
            ids = {str(x) for x in args[0]}
            out = []
            for d in self.docs.values():
                if str(d.get("module_id")) in ids:
                    d["module_id"] = None
                    out.append({"id": d["id"]})
            return out
        if "DELETE FROM mc_wiki_module WHERE id = ANY" in sql:
            ids = {str(x) for x in args[0]}
            out = [{"id": mid} for mid in ids if mid in self.modules]
            for mid in ids:
                self.modules.pop(mid, None)
            return out
        return []

    async def fetchval(self, sql: str, *args):
        # 模块链路里 fetchval 只用于 code 查重——命中返回 id，未命中必须 None（不是 0）。
        s = " ".join(sql.split())
        if "SELECT id FROM mc_wiki_module WHERE project_id = $1 AND code = $2" in s:
            exclude_self = "id <> $3" in s
            for m in self.modules.values():
                if m["code"] == args[1] and (not exclude_self or str(m["id"]) != str(args[2])):
                    return m["id"]
        return None

    async def execute(self, sql: str, *args):
        if "UPDATE mc_wiki_module SET" in sql:
            mid = str(args[-1])
            m = self.modules.get(mid)
            if m:
                # 按 SET 子句的列名 ↔ 占位符序号落位（updated_at = now() 无占位符自动跳过）。
                for mt in re.finditer(r'("[a-z]+"|[a-z_]+)\s*=\s*\$(\d+)', sql):
                    m[mt.group(1).strip('"')] = args[int(mt.group(2)) - 1]
        elif "UPDATE mc_wiki_doc SET module_id = $2" in sql:
            d = self.docs.get(str(args[0]))
            if d is not None:
                d["module_id"] = args[1]
        return "OK"


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def _patch(monkeypatch, conn) -> None:
    from kb import service

    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_get_doc(doc_id, with_text=True):
        d = conn.docs.get(str(doc_id))
        if d is None:
            return None
        m = conn.modules.get(str(d.get("module_id") or ""))
        return {
            "id": d["id"], "project_id": d["project_id"], "module_id": d.get("module_id"),
            "module_name": m["name"] if m else None,
            "module_code": m["code"] if m else None,
        }

    monkeypatch.setattr(service, "get_doc", fake_get_doc)


@pytest.mark.asyncio
async def test_create_list_module_tree(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    domain = await service.create_module("proj-1", "内容与社区")
    module = await service.create_module("proj-1", "预售计划列表", parent_id=domain["id"])
    sub = await service.create_module("proj-1", "列表筛选", parent_id=module["id"])
    assert domain["kind"] == "domain" and domain["parent_id"] is None
    assert module["kind"] == "module" and module["parent_id"] == domain["id"]
    assert sub["kind"] == "submodule"  # 子模块可继续嵌套

    listing = await service.list_modules("proj-1")
    assert listing["total"] == 3
    kinds = {f["id"]: f["kind"] for f in listing["items"]}
    assert kinds == {domain["id"]: "domain", module["id"]: "module", sub["id"]: "submodule"}


@pytest.mark.asyncio
async def test_create_module_code_and_description(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    m = await service.create_module("proj-1", "预售", code="MOD-001", description="预售相关页面")
    assert m["code"] == "MOD-001" and m["description"] == "预售相关页面"
    # code 项目内唯一
    with pytest.raises(ValueError):
        await service.create_module("proj-1", "另一个", code="MOD-001")
    # 不同项目同 code 允许
    conn2 = _FakeConn(projects=("proj-2",))
    _patch(monkeypatch, conn2)
    m2 = await service.create_module("proj-2", "预售", code="MOD-001")
    assert m2["code"] == "MOD-001"


@pytest.mark.asyncio
async def test_create_module_kind_validation(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    domain = await service.create_module("proj-1", "域")
    with pytest.raises(ValueError):
        await service.create_module("proj-1", "功能模块", parent_id=domain["id"], kind="domain")
    with pytest.raises(ValueError):
        await service.create_module("proj-1", "x", kind="bogus")
    with pytest.raises(LookupError):
        await service.create_module("nope", "域")
    with pytest.raises(LookupError):
        await service.create_module("proj-1", "子", parent_id=str(uuid.uuid4()))
    with pytest.raises(ValueError):
        await service.create_module("proj-1", "  ")  # name 必填


@pytest.mark.asyncio
async def test_update_module_cycle_guard_and_fields(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    domain = await service.create_module("proj-1", "域")
    module = await service.create_module("proj-1", "模块", parent_id=domain["id"])
    renamed = await service.update_module(module["id"], name="模块 B", description="职责",
                                          code="MOD-9")
    assert renamed["name"] == "模块 B" and renamed["description"] == "职责" and renamed["code"] == "MOD-9"
    # 换父到 domain 下 → kind 重推为 module；提为根 → domain
    moved = await service.update_module(module["id"], parent_id=None)
    assert moved["kind"] == "domain" and moved["parent_id"] is None
    # 防循环：把 domain 挂到 module（其子孙）下会成环——先重建父子再试。
    await service.update_module(module["id"], parent_id=domain["id"])  # module 回到 domain 下
    with pytest.raises(ValueError):
        await service.update_module(domain["id"], parent_id=module["id"])  # 会成环
    with pytest.raises(ValueError):
        await service.update_module(domain["id"], parent_id=domain["id"])


@pytest.mark.asyncio
async def test_delete_module_cascades_and_ungroups_docs(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    domain = await service.create_module("proj-1", "域")
    module = await service.create_module("proj-1", "模块", parent_id=domain["id"])
    sub = await service.create_module("proj-1", "子功能", parent_id=module["id"])
    conn.docs["d1"] = {"id": "d1", "project_id": "proj-1", "module_id": sub["id"]}
    conn.docs["d2"] = {"id": "d2", "project_id": "proj-1", "module_id": module["id"]}

    res = await service.delete_module(domain["id"])
    assert res["deleted"] == 3
    assert res["docs_ungrouped"] == 2
    assert conn.modules == {}
    assert conn.docs["d1"]["module_id"] is None
    assert conn.docs["d2"]["module_id"] is None


@pytest.mark.asyncio
async def test_move_doc_and_cross_project_guard(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    module = await service.create_module("proj-1", "模块")
    conn.docs["d1"] = {"id": "d1", "project_id": "proj-1", "module_id": None}
    moved = await service.move_doc("d1", module["id"])
    assert moved["module_id"] == module["id"]
    assert moved["module_name"] == "模块"
    ungrouped = await service.move_doc("d1", None)
    assert ungrouped["module_id"] is None

    with pytest.raises(LookupError):
        await service.move_doc("missing", module["id"])
    foreign = conn.add_module(project_id="proj-2", name="别项目")
    with pytest.raises(ValueError):
        await service.move_doc("d1", foreign)


@pytest.mark.asyncio
async def test_move_doc_missing_module_raises(monkeypatch):
    conn = _FakeConn()
    _patch(monkeypatch, conn)
    from kb import service

    conn.docs["d1"] = {"id": "d1", "project_id": "proj-1", "module_id": None}
    with pytest.raises(LookupError):
        await service.move_doc("d1", str(uuid.uuid4()))


# ── 4. 迁移脚本：标题解析 ────────────────────────────────────────
def test_migration_parse_title_path():
    mod = _load_migration_module()

    assert mod.parse_title_path("内容与社区 › 预售计划列表") == ("内容与社区", "预售计划列表")
    assert mod.parse_title_path("  内容与社区  ›  首页金刚区显隐配置 ") == ("内容与社区", "首页金刚区显隐配置")
    # 超过两级：只取前两段
    assert mod.parse_title_path("域 › 模块 › 子功能") == ("域", "模块")
    # 域总览页 → 挂一级域模块
    assert mod.parse_title_path("内容与社区 — 域总览") == ("内容与社区", None)
    # 无层级 → 未归类
    assert mod.parse_title_path("iCard Club 需求总索引") is None
    assert mod.parse_title_path(None) is None
    assert mod.parse_title_path("   ") is None


def test_migration_ensure_module_schema_idempotent_sql_order():
    """schema 迁移顺序：folder 表改名必须先于 DDL（否则空表先建，改名无处可去）。"""
    mod = _load_migration_module()
    import inspect

    src = inspect.getsource(mod.ensure_module_schema)
    assert "_RENAME_FOLDER_TABLE_SQL + DDL" in src  # RENAME 拼在 DDL 之前


def test_migration_module_importable_from_script_dir():
    """脚本必须能在 sys.path 带 server/ 的环境下导入（db 在 server/db.py）。"""
    mod = _load_migration_module()
    assert callable(mod.parse_title_path)
    assert callable(mod.migrate_modules)
    assert callable(mod.ensure_module_schema)
