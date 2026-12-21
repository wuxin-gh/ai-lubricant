"""proxy_save 编辑生效契约：保存当前生效 Profile 必须就地重放 PAC。

用户在代理窗口改规则/代理地址后点保存，如果 Profile 正是生效中的那个而只落库
不重放 chrome.proxy，就会出现「改了规则代理没反应」（实测症状）。与
proxy_conditions_add 同口径：active 命中 → settings.set 重放；非 active → 不动。

Node 侧以字面量执行 proxy.js（chrome.storage/proxy/alarms 打桩），驱动
handleProxyCommand 的 proxy_save / proxy_apply 序列断言 settings.set 的次数。
"""
import json
import subprocess
from pathlib import Path

EXT = Path(__file__).resolve().parents[1] / "mcp_builtin" / "cdp_bridge" / "tmwd_cdp_bridge"

SEED = {
    "profiles": [
        {"id": "ppA", "name": "备用", "type": "fixed",
         "fixed": {"scheme": "http", "host": "127.0.0.1", "port": 7890, "bypass": [], "auth": {"username": "", "password": ""}}},
        {"id": "ppB", "name": "自动切换", "type": "auto",
         "auto": {"rules": [{"condition": {"type": "hostWildcard", "pattern": "*.old.com"}, "profileId": "ppA"}],
                  "defaultProfileId": ""}},
    ],
    # ppB 是生效中的 Profile
    "active": {"activeProfileId": "ppB", "appliedBy": "user", "scope": "regular",
               "leaseExpiresAt": 0, "appliedAt": 123},
    "deleted": [],
}

RUNNER = """
const fs = require('fs');
global.__calls = [];
// 模拟真实 chrome.storage.local：set 写入的内容 get 要能读回来（save 后
// syncLocalToServer 里 loadProxyState 会重读存储，桩里丢写会掩盖内存编辑）。
const store = { proxyEngine: JSON.parse(process.argv[2]) };
global.chrome = {
  storage: { local: {
    get: async () => ({ proxyEngine: store.proxyEngine }),
    set: async (v) => { Object.assign(store, v); },
  } },
  alarms: { create() {}, clear() {} },
  proxy: { settings: {
    set: async (arg) => { global.__calls.push(arg); },
    clear: async () => {},
    get: async () => ({ levelOfControl: 'controlled_by_this_extension' }),
  } },
};
global.importScripts = () => {};
global.loadBridgeConfig = async () => ({});
let bridgeWsUrl = 'ws://127.0.0.1:8001/mcp/cdp-bridge/session';
const src = fs.readFileSync(process.argv[1], 'utf8');
const msrc = fs.readFileSync(process.argv[1].replace(/proxy\\.js$/, 'proxy_match.js'), 'utf8');
const api = new Function(msrc + '\\n' + src + '; return { handleProxyCommand };')();
const steps = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const results = [];
// 顶层 await 会让 node -e 按 ESM 解析（与 require 冲突），包一层异步 IIFE。
(async () => {
  for (const s of steps) {
    global.__calls.length = 0;
    const r = await api.handleProxyCommand(s);
    results.push({
      ok: r.ok === true,
      reapplied: r.reapplied === true,
      setCalls: global.__calls.length,
      pac: global.__calls.length ? String(JSON.stringify(global.__calls[0])) : null,
      error: r.error || null,
      preview: r.data && s.cmd === 'proxy_preview_match' ? r.data : null,
    });
  }
  console.log(JSON.stringify(results));
})();
"""


def _run(steps: list) -> list:
    out = subprocess.run(
        ["node", "-e", RUNNER, str(EXT / "proxy.js"), json.dumps(SEED)],
        input=json.dumps(steps), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
    )
    if out.returncode != 0:
        raise AssertionError(f"node 执行失败: {(out.stderr or '').strip()[:600]}")
    return json.loads(out.stdout.strip())


def test_save_active_profile_reapplies_pac():
    ppB_edited = {
        "id": "ppB", "name": "自动切换", "type": "auto",
        "auto": {"rules": [
            {"condition": {"type": "hostWildcard", "pattern": "*.new.com"}, "profileId": "ppA"},
        ], "defaultProfileId": ""},
    }
    [r] = _run([{"cmd": "proxy_save", "profile": ppB_edited}])
    assert r["ok"] and r["reapplied"] and r["setCalls"] == 1
    # 重放的是编译后的 PAC，且包含新规则
    assert r["pac"] and "*.new.com" in r["pac"]


def test_save_inactive_profile_does_not_touch_proxy():
    ppA_edited = {
        "id": "ppA", "name": "备用", "type": "fixed",
        "fixed": {"scheme": "http", "host": "127.0.0.1", "port": 7897, "bypass": [], "auth": {"username": "", "password": ""}},
    }
    [r] = _run([{"cmd": "proxy_save", "profile": ppA_edited}])
    assert r["ok"] and not r["reapplied"] and r["setCalls"] == 0


def test_proxy_apply_still_applies_after_edit():
    # 反向序列：先改非 active 的 ppA（不动 PAC），再切到 ppA（apply 触发一次 set）。
    ppA_edited = {
        "id": "ppA", "name": "备用", "type": "fixed",
        "fixed": {"scheme": "http", "host": "127.0.0.1", "port": 7897, "bypass": [], "auth": {"username": "", "password": ""}},
    }
    r1, r2 = _run([
        {"cmd": "proxy_save", "profile": ppA_edited},
        {"cmd": "proxy_apply", "profileId": "ppA", "appliedBy": "user"},
    ])
    assert r1["ok"] and r1["setCalls"] == 0
    assert r2["ok"] and r2["setCalls"] == 1
    assert r2["pac"] and "7897" in r2["pac"]


def test_preview_match_hits_saved_rule():
    # 匹配测试命令：默认测当前生效 Profile；*.new.com 应命中 ppA 的 PROXY 指令。
    ppB_edited = {
        "id": "ppB", "name": "自动切换", "type": "auto",
        "auto": {"rules": [
            {"condition": {"type": "hostWildcard", "pattern": "*.new.com"}, "profileId": "ppA"},
        ], "defaultProfileId": ""},
    }
    r1, r2, r3, r4 = _run([
        {"cmd": "proxy_save", "profile": ppB_edited},
        {"cmd": "proxy_preview_match", "url": "https://a.new.com/x"},
        {"cmd": "proxy_preview_match", "url": "https://other.com/"},
        {"cmd": "proxy_preview_match", "url": "not a url"},
    ])
    assert r1["ok"]
    assert r2["ok"] and r2["preview"]["hit"] is True
    assert r2["preview"]["result"] == "PROXY 127.0.0.1:7890"
    assert r2["preview"]["condition"]["pattern"] == "*.new.com"
    # 未命中 → 默认（直连）
    assert r3["ok"] and r3["preview"]["hit"] is False and r3["preview"]["result"] == "DIRECT"
    # 坏 URL → 明确报错，不猜
    assert not r4["ok"] and r4["error"]


def test_preview_flags_dead_target_fixed_proxy():
    # 规则指向「没填地址」的固定代理：命中后 profileDirective 编成 DIRECT，
    # 匹配测试必须把它标出来（deadTarget），而不是含糊报直连。
    ppD = {"id": "ppD", "name": "空代理", "type": "fixed",
           "fixed": {"scheme": "http", "host": "", "port": 0, "bypass": [], "auth": {"username": "", "password": ""}}}
    ppC = {"id": "ppC", "name": "死链", "type": "auto",
           "auto": {"rules": [{"condition": {"type": "hostWildcard", "pattern": "*.dead.com"}, "profileId": "ppD"}], "defaultProfileId": ""}}
    r1, r2, r3 = _run([
        {"cmd": "proxy_save", "profile": ppD},
        {"cmd": "proxy_save", "profile": ppC},
        {"cmd": "proxy_preview_match", "profileId": "ppC", "url": "https://x.dead.com/"},
    ])
    assert r3["ok"] and r3["preview"]["hit"] is True
    assert r3["preview"]["deadTarget"] is True
    assert r3["preview"]["result"] == "DIRECT"
