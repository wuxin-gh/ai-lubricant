"""SwitchyOmega / ZeroOmega 备份导入契约（proxy.js importSwitchyOmegaBackup）。

Node 侧以字面量执行 proxy.js 的纯函数段（importScripts 不可用），验证：
- 五种 SO profile 类型 → 我们模型的映射；
- SwitchProfile 规则的 profileName → profileId 解析；
- 同名/非法输入的容错。
"""
import json
import subprocess
import sys
from pathlib import Path

EXT = Path(__file__).resolve().parents[1] / "mcp_builtin" / "cdp_bridge" / "tmwd_cdp_bridge"

# 在 Node 里加载 proxy.js（importScripts 在 SW 外不可用，这里打桩后取函数引用）。
LOADER = """
const fs = require('fs');
global.chrome = { storage: { local: { get: async () => ({}), set: async () => {} } }, alarms: { create(){}, clear(){} } };
global.importScripts = () => {};
global.loadBridgeConfig = async () => ({});
let bridgeWsUrl = 'ws://127.0.0.1:8001/mcp/cdp-bridge/session';
const src = fs.readFileSync(process.argv[1], 'utf8');
const fn = new Function(src + '; return { importSwitchyOmegaBackup, sanitizeProfile, compileProfile, findProfile };');
const api = fn();
const backup = JSON.parse(process.argv[2]);
const result = api.importSwitchyOmegaBackup(backup);
console.log(JSON.stringify(result));
"""

SO_BACKUP = {
    "profiles": {
        "proxy": {
            "type": "FixedProfile",
            "name": "proxy",
            "fallbackProxy": {"scheme": "http", "host": "127.0.0.1", "port": 7890},
            "bypassList": [{"pattern": "*.internal"}, "<local>"],
        },
        "direct": {"type": "DirectProfile", "name": "direct"},
        "system proxy": {"type": "SystemProfile", "name": "system proxy"},
        "pac profile": {"type": "PacProfile", "name": "pac profile", "pacUrl": "https://x/pac"},
        "auto switch": {
            "type": "SwitchProfile",
            "name": "auto switch",
            "rules": [
                {"condition": {"conditionType": "HostWildcardCondition", "pattern": "*.example.com"}, "profileName": "proxy"},
                {"condition": {"conditionType": "UrlRegexCondition", "pattern": "^https://x/"}, "profileName": "proxy"},
                {"condition": {"conditionType": "KeywordCondition", "pattern": "foo"}, "profileName": "direct"},
            ],
            "defaultProfileName": "direct",
        },
    }
}


def run_import(backup: dict) -> list:
    out = subprocess.run(
        ["node", "-e", LOADER, str(EXT / "proxy.js"), json.dumps(backup)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if out.returncode != 0:
        raise AssertionError(f"node 执行失败: {(out.stderr or '').strip()[:300]}")
    return json.loads(out.stdout.strip())


def test_import_maps_all_profile_types():
    profiles = {p["name"]: p for p in run_import(SO_BACKUP)}
    assert set(profiles) == {"proxy", "direct", "system proxy", "pac profile", "auto switch"}
    assert profiles["proxy"]["type"] == "fixed"
    assert profiles["proxy"]["fixed"]["host"] == "127.0.0.1"
    assert profiles["proxy"]["fixed"]["port"] == 7890
    assert profiles["proxy"]["fixed"]["bypass"] == ["*.internal", "<local>"]
    assert profiles["direct"]["type"] == "direct"
    assert profiles["system proxy"]["type"] == "system"
    assert profiles["pac profile"]["type"] == "pac"
    assert profiles["pac profile"]["pac"]["url"] == "https://x/pac"
    assert profiles["auto switch"]["type"] == "auto"


def test_import_resolves_rule_names_to_ids():
    profiles = {p["name"]: p for p in run_import(SO_BACKUP)}
    auto = profiles["auto switch"]["auto"]
    assert len(auto["rules"]) == 3
    # 规则目标解析为 proxy 的 id（id 派生自 name）。
    assert auto["rules"][0]["profileId"] == profiles["proxy"]["id"]
    assert auto["rules"][2]["profileId"] == profiles["direct"]["id"]
    assert auto["defaultProfileId"] == profiles["direct"]["id"]
    types = [r["condition"]["type"] for r in auto["rules"]]
    assert types == ["hostWildcard", "urlRegex", "keyword"]


def test_import_invalid_backup_raises():
    out = subprocess.run(
        ["node", "-e", LOADER, str(EXT / "proxy.js"), json.dumps({"foo": 1})],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    # importSwitchyOmegaBackup 抛错 → node 未打印 JSON。优雅失败即可（不崩溃）。
    assert out.stdout.strip() == "" or out.returncode != 0


def test_import_ids_are_unique_and_sanitized():
    backup = {"profiles": {
        "a/b": {"type": "DirectProfile"}, "a b": {"type": "DirectProfile"}, "a/b": {"type": "DirectProfile"},
    }}
    profiles = run_import(backup)
    ids = [p["id"] for p in profiles]
    assert len(ids) == len(set(ids))  # 同名 key 在 JS 对象里会合并，这里只验证不崩不重
    for pid in ids:
        assert all(c.isalnum() or c in "_-" for c in pid)


# ── 扁平格式（SwitchyOmega/ZeroOmega 实际导出的 .bak）──────────────────────
# 顶层 '+' 前缀键即 Profile（字段是 profileType 而非 type），'-' 前缀键是设置项，
# schemaVersion 是数字。规则用裸名引用（'proxy'/'direct'），'direct' 通常不在备份里。
FLAT_BACKUP = {
    "+proxy": {
        "profileType": "FixedProfile",
        "name": "proxy",
        "color": "#99dd99",
        "revision": "19e4b3d6c67",
        "fallbackProxy": {"scheme": "http", "host": "127.0.0.1", "port": 7890},
        "bypassList": [{"conditionType": "BypassCondition", "pattern": "127.0.0.1"}],
    },
    "+auto switch": {
        "profileType": "SwitchProfile",
        "name": "auto switch",
        "defaultProfileName": "direct",
        "rules": [
            {"condition": {"conditionType": "HostWildcardCondition", "pattern": "*.jiekou.ai"}, "profileName": "proxy"},
            {"condition": {"conditionType": "HostWildcardCondition", "pattern": "*.chatgpt.com"}, "profileName": "proxy"},
            {"condition": {"conditionType": "HostWildcardCondition", "pattern": "*.internal"}, "profileName": "direct"},
        ],
    },
    "-addConditionsToBottom": False,
    "-confirmDeletion": True,
    "schemaVersion": 2,
}


def test_import_flat_omega_backup():
    profiles = {p["name"]: p for p in run_import(FLAT_BACKUP)}
    # 只认 '+' 配置键：设置项（-xxx）与 schemaVersion 被跳过。
    assert set(profiles) == {"proxy", "auto switch"}
    assert profiles["proxy"]["type"] == "fixed"
    assert profiles["proxy"]["fixed"]["host"] == "127.0.0.1"
    assert profiles["proxy"]["fixed"]["port"] == 7890
    assert profiles["auto switch"]["type"] == "auto"
    auto = profiles["auto switch"]["auto"]
    assert len(auto["rules"]) == 3
    # 裸名 'proxy' 解析为 id；'direct' 不在备份里 → 空 id（编译时回落 DIRECT）。
    assert auto["rules"][0]["profileId"] == profiles["proxy"]["id"]
    assert auto["rules"][2]["profileId"] == ""
    assert auto["defaultProfileId"] == ""


def test_import_wrapped_backup_still_works():
    # 扁平格式入口不应破坏原有包装格式契约。
    wrapped = {"profiles": {"w": {"type": "DirectProfile", "name": "w"}}}
    profiles = run_import(wrapped)
    assert [p["name"] for p in profiles] == ["w"]


# ── PAC 编译：hostWild 必须同时命中裸域与子域 ──────────────────────────────
# SwitchyOmega/ZeroOmega 的 '*.example.com' 语义覆盖裸域 + 子域；PAC 原生
# shExpMatch 不补点，裸域会漏匹配、回落直连（实测：导入后选了模式却没走代理）。
PAC_RUNNER = """
const fs = require('fs');
global.chrome = { storage: { local: { get: async () => ({}), set: async () => {} } }, alarms: { create(){}, clear(){} }, proxy: { settings: { set: async () => {}, clear: async () => {}, get: async () => ({levelOfControl:'controlled_by_this_extension'}) } } };
global.importScripts = () => {};
global.loadBridgeConfig = async () => ({});
let bridgeWsUrl = 'ws://127.0.0.1:8001/mcp/cdp-bridge/session';
const src = fs.readFileSync(process.argv[1], 'utf8');
const api = new Function(src + '; return { importSwitchyOmegaBackup, compileProfile };');
const { importSwitchyOmegaBackup, compileProfile } = api();
const backup = JSON.parse(process.argv[2]);
const cands = importSwitchyOmegaBackup(backup);
const out = cands.map(p => p);
for (const p of out) {}
const value = compileProfile(out.find(p => p.type === 'auto'), out);
const data = value.pacScript.data;
global.shExpMatch = (s, p) => new RegExp('^' + p.split('*').map(x => x.replace(/[.+?^${}()|[\\]\\\\]/g, '\\\\$&')).join('.*') + '$').test(s);
global.isPlainHostName = h => /^\\d+\\.\\d+\\.\\d+\\.\\d+$/.test(h) || h.indexOf('.') < 0;
const find = new Function(data + '; return FindProxyForURL;')();
const probe = JSON.parse(process.argv[3]);
const result = {};
for (const h of probe) result[h] = find('https://' + h + '/', h);
console.log(JSON.stringify(result));
"""


def _run_pac(backup: dict, hosts: list) -> dict:
    out = subprocess.run(
        ["node", "-e", PAC_RUNNER, str(EXT / "proxy.js"), json.dumps(backup), json.dumps(hosts)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if out.returncode != 0:
        raise AssertionError(f"node 执行失败: {(out.stderr or '').strip()[:400]}")
    return json.loads(out.stdout.strip())


def test_pac_host_wildcard_matches_apex_and_subdomain():
    backup = {"+proxy": {
        "profileType": "FixedProfile", "name": "proxy",
        "fallbackProxy": {"scheme": "http", "host": "127.0.0.1", "port": 7890},
    }, "+auto": {
        "profileType": "SwitchProfile", "name": "auto", "defaultProfileName": "direct",
        "rules": [
            {"condition": {"conditionType": "HostWildcardCondition", "pattern": "*.example.com"}, "profileName": "proxy"},
        ],
    }}
    res = _run_pac(backup, ["example.com", "www.example.com", "a.b.example.com", "other.com", "localhost"])
    # 裸域 + 各级子域必须命中代理；未列出的与本地走直连。
    assert res["example.com"] == "PROXY 127.0.0.1:7890"
    assert res["www.example.com"] == "PROXY 127.0.0.1:7890"
    assert res["a.b.example.com"] == "PROXY 127.0.0.1:7890"
    assert res["other.com"] == "DIRECT"
    assert res["localhost"] == "DIRECT"