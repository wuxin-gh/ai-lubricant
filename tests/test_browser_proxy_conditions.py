"""请求失败监控 + 添加条件落库契约（proxy.js 请求失败监控段）。

Node 侧以字面量执行 proxy.js 的纯函数与事件处理器（importScripts / chrome.webRequest
在 SW 外不可用，打桩后驱动事件序列），验证 ZeroOmega WebRequestMonitor 同款语义：
- URL → 域名通配 pattern 的映射（IP 精确、裸主机名/loopback/桥接 host 不生成条件）；
- 假阳性过滤（BLOCKED*/ERR_INCOMPLETE_CHUNKED_ENCODING/file/chrome）；
- 5s 无响应头 = 挂起超时记账，响应头/完成到达后撤账且只撤一次；
- ERR_ABORTED 只有超时在先才留账（ZeroOmega timeoutAbort）；
- main_frame 导航重置账本，chrome-error:// 例外（保住「打不开」的证据）；
- proxyConditionsUpsert：去重、置顶、同 pattern 换目标=更新、幂等。
"""
import json
import subprocess
from pathlib import Path

EXT = Path(__file__).resolve().parents[1] / "mcp_builtin" / "cdp_bridge" / "tmwd_cdp_bridge"

# 在 Node 里加载 proxy.js（打桩 chrome / importScripts；webRequest 缺失 → 监听不注册，
# 事件处理器按步骤手动驱动）。set_now 注入假时钟供 startedAt 使用。
MON_LOADER = """
const fs = require('fs');
global.chrome = { storage: { local: { get: async () => ({}), set: async () => {} } }, alarms: { create(){}, clear(){} } };
global.importScripts = () => {};
global.loadBridgeConfig = async () => ({});
let bridgeWsUrl = 'ws://127.0.0.1:8001/mcp/cdp-bridge/session';
const src = fs.readFileSync(process.argv[1], 'utf8');
const api = new Function(src + `; return {
  proxyMonKeyForUrl, proxyMonIgnoreError, proxyConditionsUpsert, proxyMonTabSummary,
  proxyMonOnStart, proxyMonOnHeaders, proxyMonOnDone, proxyMonOnError, proxyMonSweepInflight,
  proxyMonDirPrefix, proxyMonCommonPrefix, proxyMonUrlPattern, proxyMonHostPattern,
  proxyMonBaseDomain,
  __tabs: _proxyMonTabs,
  __setNow: (fn) => { _proxyMonNowFn = fn; },
  __reset: () => { _proxyMonTabs.clear(); _proxyMonInflight.clear(); },
};`)();
const steps = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const results = [];
for (const s of steps) {
  if (s.reset) api.__reset();
  if (s.set_now !== undefined) api.__setNow(() => s.set_now);
  switch (s.op) {
    case 'start': api.proxyMonOnStart(s.d); break;
    case 'headers': api.proxyMonOnHeaders(s.d); break;
    case 'done': api.proxyMonOnDone(s.d); break;
    case 'error': api.proxyMonOnError(s.d); break;
    case 'sweep': api.proxyMonSweepInflight(s.now); break;
    case 'summary': results.push(api.proxyMonTabSummary(s.tabId)); break;
    case 'key': results.push(api.proxyMonKeyForUrl(s.url)); break;
    case 'ignore': results.push(api.proxyMonIgnoreError(s.code, s.url)); break;
    case 'upsert': results.push(api.proxyConditionsUpsert(s.rules, s.conditions, s.target)); break;
    case 'dir': results.push(api.proxyMonDirPrefix(s.path)); break;
    case 'common': results.push(api.proxyMonCommonPrefix(s.list)); break;
    case 'urlpat': results.push(api.proxyMonUrlPattern(s.hostKey, s.prefix)); break;
    case 'hostpat': results.push(api.proxyMonHostPattern(s.host)); break;
    case 'base': results.push(api.proxyMonBaseDomain(s.host)); break;
  }
}
console.log(JSON.stringify(results));
"""


def run_steps(steps: list) -> list:
    # steps 走 stdin（Windows argv 上限 ~32k，510 条 upsert 会炸 WinError 206）。
    out = subprocess.run(
        ["node", "-e", MON_LOADER, str(EXT / "proxy.js")],
        input=json.dumps(steps),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if out.returncode != 0:
        raise AssertionError(f"node 执行失败: {(out.stderr or '').strip()[:400]}")
    return json.loads(out.stdout.strip())


# ── URL → 监控键（A 方案：host + 目录前缀）───────────────────────────────────
def test_key_maps_domain_and_path_prefix():
    k = run_steps([{"op": "key", "url": "https://api.example.com/v1/x?a=1"}])[0]
    assert k["host"] == "api.example.com"
    assert k["hostKey"] == "api.example.com"      # 无端口
    assert k["prefix"] == "/v1/"
    assert k["path"] == "/v1/x?a=1"


def test_key_keeps_port_in_hostkey():
    k = run_steps([{"op": "key", "url": "http://api.example.com:8443/v2/y"}])[0]
    assert k["host"] == "api.example.com"
    assert k["hostKey"] == "api.example.com:8443"  # 聚合键含端口（PAC 拿完整 URL，端口不同则不命中）
    assert k["prefix"] == "/v2/"


def test_key_maps_ip_exactly_and_filters_non_candidates():
    keys = run_steps([
        {"op": "key", "url": "http://1.2.3.4/x"},        # IP → 精确值
        {"op": "key", "url": "http://localhost/x"},      # loopback 恒直连
        {"op": "key", "url": "http://intranet/x"},       # 无点裸主机名恒直连
        {"op": "key", "url": "chrome-extension://abc/y"},  # 非 http(s)
        {"op": "key", "url": "::not-a-url"},             # 解析失败
    ])
    assert keys[0]["host"] == "1.2.3.4"
    assert keys[1] is None and keys[2] is None and keys[3] is None and keys[4] is None


# ── 目录前缀 / 公共前缀 / pattern 合成（A 方案核心）─────────────────────────
def test_dir_prefix_and_common_prefix():
    r = run_steps([
        {"op": "dir", "path": "/v1/users"},       # 文件 → 目录
        {"op": "dir", "path": "/a/b/"},           # 已是目录
        {"op": "dir", "path": "/"},               # 根
        {"op": "common", "list": ["/v1/", "/v1/"]},   # 相同目录
        {"op": "common", "list": ["/v1/", "/v2/"]},   # 不同版本目录 → 回根
        {"op": "common", "list": ["/a/b/c/", "/a/b/d/"]},  # 公共目录
        {"op": "common", "list": []},             # 空列表
    ])
    assert r == ["/v1/", "/a/b/", "/", "/v1/", "/", "/a/b/", "/"]


def test_url_pattern_composition():
    r = run_steps([
        {"op": "urlpat", "hostKey": "api.example.com", "prefix": "/v1/"},
        {"op": "urlpat", "hostKey": "api.example.com:8443", "prefix": "/"},
        {"op": "urlpat", "hostKey": "x.example", "prefix": "/very/long/" + "seg/" * 100},  # 超长截断
        {"op": "hostpat", "host": "api.example.com"},
        {"op": "hostpat", "host": "1.2.3.4"},
    ])
    assert r[0] == "*://api.example.com/v1/*"
    assert r[1] == "*://api.example.com:8443/*"
    # 截断只到 '/' 边界且保住结尾 '*'（截掉 '*' 会把前缀通配静默变成定值匹配）。
    assert r[2].endswith("/*") and r[2].startswith("*://x.example/") and len(r[2]) <= 256
    # 主域归一：www.youtube.com → *.youtube.com（一条覆盖裸域与所有子域）。
    assert r[3] == "*.example.com"
    assert r[4] == "1.2.3.4"


# ── 主域归一（整域条件的核心）─────────────────────────────────────────────
def test_base_domain_normalization():
    r = run_steps([
        {"op": "base", "host": "www.youtube.com"},      # www → youtube.com
        {"op": "base", "host": "m.youtube.com"},        # 子域同样 → youtube.com
        {"op": "base", "host": "youtube.com"},          # 已是主域
        {"op": "base", "host": "api.v2.example.com"},   # 多级子域 → example.com
        {"op": "base", "host": "1.2.3.4"},              # IP 原样
        {"op": "base", "host": "www.example.co.uk"},    # co.uk 两段后缀 → example.co.uk
        {"op": "base", "host": "example.co.uk"},
        {"op": "base", "host": "foo.bar.com.cn"},       # com.cn → bar.com.cn
        {"op": "base", "host": "intranet"},             # 无点 → 原样（hostEligible 早过滤了）
    ])
    assert r[0] == "youtube.com"
    assert r[1] == "youtube.com"
    assert r[2] == "youtube.com"
    assert r[3] == "example.com"
    assert r[4] == "1.2.3.4"
    assert r[5] == "example.co.uk"
    assert r[6] == "example.co.uk"
    assert r[7] == "bar.com.cn"
    assert r[8] == "intranet"


def test_host_pattern_uses_base_domain():
    r = run_steps([
        {"op": "hostpat", "host": "www.youtube.com"},   # → *.youtube.com（不是 *.www.youtube.com）
        {"op": "hostpat", "host": "m.youtube.com"},
        {"op": "hostpat", "host": "api.v2.example.com"},
        {"op": "hostpat", "host": "1.2.3.4"},           # IP 精确值
    ])
    assert r[0] == "*.youtube.com"
    assert r[1] == "*.youtube.com"
    assert r[2] == "*.example.com"
    assert r[3] == "1.2.3.4"


def test_ignore_error_false_positives():
    res = run_steps([
        {"op": "ignore", "code": "net::ERR_BLOCKED_BY_CLIENT", "url": "https://ads.example/x"},
        {"op": "ignore", "code": "net::ERR_INCOMPLETE_CHUNKED_ENCODING", "url": "https://x.example/"},
        {"op": "ignore", "code": "net::ERR_FILE_NOT_FOUND", "url": "https://x.example/"},
        {"op": "ignore", "code": "NS_ERROR_ABORT", "url": "https://x.example/"},
        {"op": "ignore", "code": "net::ERR_ABORTED", "url": "file:///etc/hosts"},
        {"op": "ignore", "code": "net::ERR_CONNECTION_TIMED_OUT", "url": "https://x.example/"},
    ])
    assert res == [True, True, True, True, True, False]


# ── 挂起超时记账 / 撤账 ─────────────────────────────────────────────────────
def test_timeout_recorded_then_headers_undo_once():
    steps = [
        {"set_now": 1000, "op": "start", "d": {"requestId": "p", "tabId": 7, "url": "http://site.example/", "type": "main_frame"}},
        # 两段路径：目录前缀 /api/，首选应是 urlWildcard（A 方案主场景）。
        {"set_now": 1000, "op": "start", "d": {"requestId": "r1", "tabId": 7, "url": "http://a.example.com/api/x", "type": "script"}},
        {"op": "sweep", "now": 6500},  # 5s 无响应头 → timeout 记账（主文档同样在账）
        {"op": "summary", "tabId": 7},
        {"op": "headers", "d": {"requestId": "r1"}},   # 响应头到达 → 撤账
        {"op": "summary", "tabId": 7},
        # 关键回归：撤账后必须清标记，否则 done 再减一次会误删同 hostKey 的其它失败账。
        {"op": "error", "d": {"requestId": "r2", "tabId": 7, "url": "http://a.example.com/api/y", "error": "net::ERR_CONNECTION_RESET"}},
        {"op": "done", "d": {"requestId": "r1"}},      # r1 收尾（已撤过账）
        {"op": "summary", "tabId": 7},
    ]
    res = run_steps(steps)
    by_pattern0 = {d["pattern"]: d for d in res[0]["domains"]}
    assert res[0]["errorCount"] == 2
    # 主文档 '/' → 首选退化为整域，且按主域归一（site.example 本身即主域）。
    assert by_pattern0["*.site.example"]["errors"][0]["code"] == "timeout"
    assert by_pattern0["*.site.example"]["type"] == "hostWildcard"
    # 子路径 /api/ → 首选 urlWildcard（具体主机），备选是主域整域。
    assert by_pattern0["*://a.example.com/api/*"]["errors"][0]["code"] == "timeout"
    assert by_pattern0["*://a.example.com/api/*"]["type"] == "urlWildcard"
    assert by_pattern0["*://a.example.com/api/*"]["altPattern"] == "*.example.com"
    # r1 撤账后只剩主文档的挂起账。
    assert res[1]["errorCount"] == 1
    assert [d["pattern"] for d in res[1]["domains"]] == ["*.site.example"]
    # r2 的账不被 r1 的收尾误删。
    by_pattern2 = {d["pattern"]: d for d in res[2]["domains"]}
    assert res[2]["errorCount"] == 2
    assert by_pattern2["*://a.example.com/api/*"]["errors"][0]["code"] == "net::ERR_CONNECTION_RESET"


def test_single_segment_path_degrades_to_host_wildcard():
    """单段路径（/x）目录前缀是 '/'，首选条件应退化为整域，且按主域归一。"""
    steps = [
        {"reset": True},
        {"set_now": 1000, "op": "start", "d": {"requestId": "p", "tabId": 7, "url": "http://site.example/", "type": "main_frame"}},
        {"set_now": 1000, "op": "start", "d": {"requestId": "r1", "tabId": 7, "url": "http://www.youtube.com/x", "type": "xhr"}},
        {"op": "error", "d": {"requestId": "r1", "tabId": 7, "url": "http://www.youtube.com/x", "error": "net::ERR_CONNECTION_RESET"}},
        {"op": "summary", "tabId": 7},
    ]
    by_pat = {d["pattern"]: d for d in run_steps(steps)[0]["domains"]}
    d = by_pat["*.youtube.com"]  # 关键回归：www.youtube.com → *.youtube.com，不是 *.www.youtube.com
    assert d["type"] == "hostWildcard"
    assert "altPattern" in d and d["altPattern"] == ""  # 整域条件无路径备选


def test_real_error_recorded_and_abort_ignored():
    steps = [
        {"reset": True},
        {"set_now": 1000, "op": "start", "d": {"requestId": "p", "tabId": 7, "url": "http://site.example/", "type": "main_frame"}},
        {"set_now": 1000, "op": "start", "d": {"requestId": "r1", "tabId": 7, "url": "http://b.example.com/api/x", "type": "xhr"}},
        {"op": "error", "d": {"requestId": "r1", "tabId": 7, "url": "http://b.example.com/api/x", "error": "net::ERR_CONNECTION_TIMED_OUT"}},
        # 用户取消（未超时在先）：不算网络不通。
        {"set_now": 2000, "op": "start", "d": {"requestId": "r2", "tabId": 7, "url": "http://c.example.com/x", "type": "xhr"}},
        {"op": "error", "d": {"requestId": "r2", "tabId": 7, "url": "http://c.example.com/x", "error": "net::ERR_ABORTED"}},
        # 超时在先再被导航打断：timeoutAbort 留账（账在 sweep 时已记）。
        {"set_now": 2000, "op": "start", "d": {"requestId": "r3", "tabId": 7, "url": "http://d.example.com/x", "type": "xhr"}},
        {"op": "sweep", "now": 8000},
        {"op": "error", "d": {"requestId": "r3", "tabId": 7, "url": "http://d.example.com/x", "error": "net::ERR_ABORTED"}},
        {"op": "summary", "tabId": 7},
    ]
    s = run_steps(steps)[0]
    patterns = {d["pattern"]: d for d in s["domains"]}
    # 主文档在此场景里也挂了 5s（罗列步骤的第一步就是它），一并留在账上。
    # b.example.com 有子路径 /api/ → urlWildcard 保留具体 host；
    # d.example.com 是根路径 /x → hostWildcard 按主域归一为 *.example.com。
    assert set(patterns) == {"*://b.example.com/api/*", "*.example.com", "*.site.example"}
    assert "*://c.example.com/*" not in patterns  # 用户取消不算
    assert patterns["*://b.example.com/api/*"]["errors"][0]["code"] == "net::ERR_CONNECTION_TIMED_OUT"
    assert patterns["*.example.com"]["errors"][0]["code"] == "timeout"


def test_main_frame_resets_but_chrome_error_page_keeps():
    steps = [
        {"reset": True},
        {"set_now": 1000, "op": "start", "d": {"requestId": "p", "tabId": 7, "url": "http://site.example/", "type": "main_frame"}},
        {"op": "error", "d": {"requestId": "x1", "tabId": 7, "url": "http://site.example/api", "error": "net::ERR_CONNECTION_RESET"}},
        {"op": "summary", "tabId": 7},
        # 正常导航：账本重置。
        {"set_now": 9000, "op": "start", "d": {"requestId": "p2", "tabId": 7, "url": "http://next.example/", "type": "main_frame"}},
        {"op": "summary", "tabId": 7},
        # 站点挂了 → chrome 错误页：不重置，保住证据。
        {"op": "error", "d": {"requestId": "x2", "tabId": 7, "url": "http://next.example/api", "error": "net::ERR_CONNECTION_TIMED_OUT"}},
        {"set_now": 9500, "op": "start", "d": {"requestId": "p3", "tabId": 7, "url": "chrome-error://chromewebdata/", "type": "main_frame"}},
        {"op": "summary", "tabId": 7},
    ]
    res = run_steps(steps)
    assert res[0]["errorCount"] == 1
    assert res[1]["errorCount"] == 0
    assert res[2]["errorCount"] == 1  # chrome-error 页导航没有抹掉失败记录


# ── proxyConditionsUpsert（添加条件落库，A 方案：{type,pattern}）──────────────
EXISTING = [
    {"condition": {"type": "hostWildcard", "pattern": "*.old.com"}, "profileId": "ppA"},
    {"condition": {"type": "keyword", "pattern": "kw"}, "profileId": ""},
]


def test_upsert_adds_new_patterns_on_top():
    r = run_steps([{"op": "upsert", "rules": EXISTING, "conditions": [{"type": "urlWildcard", "pattern": "*://a.example.com/v1/*"}], "target": "ppB"}])[0]
    assert (r["added"], r["updated"]) == (1, 0)
    patterns = [(x["condition"]["type"], x["condition"]["pattern"]) for x in r["rules"]]
    assert patterns == [("urlWildcard", "*://a.example.com/v1/*"), ("hostWildcard", "*.old.com"), ("keyword", "kw")]
    assert r["rules"][0]["profileId"] == "ppB"


def test_upsert_idempotent_same_type_pattern_target():
    r1 = run_steps([{"op": "upsert", "rules": EXISTING, "conditions": [{"type": "urlWildcard", "pattern": "*://a.example.com/v1/*"}], "target": "ppB"}])[0]
    assert (r1["added"], r1["updated"]) == (1, 0)
    r2 = run_steps([{"op": "upsert", "rules": r1["rules"], "conditions": [{"type": "urlWildcard", "pattern": "*://a.example.com/v1/*"}], "target": "ppB"}])[0]
    assert (r2["added"], r2["updated"]) == (0, 0)
    patterns = [(x["condition"]["type"], x["condition"]["pattern"]) for x in r2["rules"]]
    assert patterns == [("urlWildcard", "*://a.example.com/v1/*"), ("hostWildcard", "*.old.com"), ("keyword", "kw")]


def test_upsert_retargets_existing_pattern_to_front():
    r = run_steps([{"op": "upsert", "rules": EXISTING, "conditions": [{"type": "hostWildcard", "pattern": "*.old.com"}], "target": "ppC"}])[0]
    assert (r["added"], r["updated"]) == (0, 1)
    assert r["rules"][0] == {"condition": {"type": "hostWildcard", "pattern": "*.old.com"}, "profileId": "ppC"}
    patterns = [(x["condition"]["type"], x["condition"]["pattern"]) for x in r["rules"]]
    assert patterns == [("hostWildcard", "*.old.com"), ("keyword", "kw")]


def test_upsert_skips_empty_and_keeps_other_types():
    r = run_steps([{"op": "upsert", "rules": EXISTING, "conditions": [{"type": "", "pattern": ""}, {"type": "urlWildcard", "pattern": "*://z.example.com/api/*"}], "target": ""}])[0]
    assert (r["added"], r["updated"]) == (1, 0)
    patterns = [(x["condition"]["type"], x["condition"]["pattern"]) for x in r["rules"]]
    assert patterns == [("urlWildcard", "*://z.example.com/api/*"), ("hostWildcard", "*.old.com"), ("keyword", "kw")]


def test_upsert_caps_rules_at_500():
    conditions = [{"type": "urlWildcard", "pattern": f"*://h{i}.com/{i}"} for i in range(510)]
    r = run_steps([{"op": "upsert", "rules": [], "conditions": conditions, "target": ""}])[0]
    assert len(r["rules"]) == 500
