"""Schema 配置转发回归：仅装载实际函数 AST，不初始化 DB/Redis。"""
from __future__ import annotations

import ast
import inspect
import unittest
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]


def load_functions(path, names, namespace):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)


class SchemaConfigForwardingTests(unittest.TestCase):
    def adapter(self, fn):
        ns = {"inspect": inspect, "Callable": Callable,
              "_spec_plain_callable": lambda spec, alias: fn}
        load_functions("providers/code_spec.py",
                       ["_accepts_extra_positional", "_make_account_schema"], ns)
        return type("Adapter", (), {"PROVIDER_NAME": "test",
                    "account_schema": classmethod(ns["_make_account_schema"](object))})

    def admin_schema(self, provider, cfg):
        ns = {"inspect": inspect, "_get_provider_class": lambda name, config: provider,
              "_normalize_account_schema": lambda name, config, schema: schema,
              "logger": type("Logger", (), {"warning": lambda *args: None})()}
        load_functions("server/admin.py", ["_accepts_extra_arg", "_provider_account_schema"], ns)
        return ns["_provider_account_schema"]("test", cfg)

    def test_config_crosses_both_layers(self):
        def schema(cfg=None):
            mode = (cfg or {}).get("channel_config", {}).get("croli_auth_mode", "login")
            return {"auth_start": {"enabled": mode == "login"}}
        provider = self.adapter(schema)
        self.assertFalse(self.admin_schema(provider, {"channel_config": {
            "croli_auth_mode": "key_only"}})["auth_start"]["enabled"])
        self.assertTrue(self.admin_schema(provider, {})["auth_start"]["enabled"])

    def test_zero_argument_spec_stays_compatible(self):
        provider = self.adapter(lambda: {"legacy": True})
        self.assertTrue(self.admin_schema(provider, {"channel_config": {}})["legacy"])

    def test_zero_argument_builtin_stays_compatible(self):
        provider = type("Builtin", (), {"account_schema": staticmethod(lambda: {"builtin": True})})
        self.assertTrue(self.admin_schema(provider, {})["builtin"])

    def test_hook_type_error_is_not_replayed(self):
        calls = []
        def broken(cfg=None):
            calls.append(cfg)
            raise TypeError("inside hook")
        provider = self.adapter(broken)
        self.assertIsNone(self.admin_schema(provider, {}))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
