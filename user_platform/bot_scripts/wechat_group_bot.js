// ============================================================
// 微信群 Bot 主脚本（系统脚本 v1，纯文本收发）
//
// 运行在 device-control App 的无障碍脚本运行时（Rhino，ES5 语法）。
// 职责：把微信 UI 变成 bot 通道——扫会话列表找未读群 → 打开群 → 解析可见
// 消息 → 上报服务端；收到服务端 send 帧 → 在微信里输入并发送 → 校验 → ack。
//
// 业务逻辑全部在脚本侧；App 是哑执行器（dc.* 桥接 + watchdog）。
// 设备链路协议（服务端 /api/v1/users/bots/wechat_a11y/link）：
//   脚本→服务端: hello / inbound / ack / status
//   服务端→脚本: config（连接后下发参数）/ send（出站消息）
// 连接地址：args.server_url（显式覆盖）→ dc.serverUrl()（设备侧现成 origin，
//   未配对返回空串）；拼接前统一规范化（去尾斜杠、http(s)→ws(s)）。
//
// 关键约束（来自运行时实现，勿改）：
//  - 心跳：watchdog 按 2×heartbeat_ms 判假死；本脚本每个循环都有 dc 调用
//    （wsPoll/sleep 均按 100ms 切片刷新心跳戳），manifest heartbeat_ms=15000 很安全；
//  - boot 续跑传【空 args】（ScriptRuntimeManager.autostartInstalled 用空 JsonObject
//    start）——此时 server_url/bot_token 缺失，脚本必须【干净退出】（status=exited），
//    由服务端对账层拿到 args 后重新 start；
//  - screen.state() 的 tree 文本单节点 100 字符截断（"...truncated"），
//    超长消息只能拿到截断文本（README 里记了这条限制）。
// ============================================================

// ── 常量 ─────────────────────────────────────────────────────────────────────

var WECHAT_PKG = "com.tencent.mm";
var WS_QUEUE_CAP = 100;      // 服务端 send 帧积压上限（超出直接 ack 失败）
var SCAN_MAX_GROUPS = 3;     // 单轮扫描最多处理的群数（控制单轮时长）
var MSG_BACKWARD_CAP = 20;   // 一次最多回溯上报的新消息数
var RECENT_TTL_MS = 10 * 60 * 1000;   // 近期指纹 TTL（防重复上报的第二道防线）
var SENT_ECHO_TTL_MS = 120 * 1000;    // 自己刚发过的文本，短窗内不当作入站
var SELF_LEFT_RATIO = 0.40;  // 气泡左边界 > 40% 屏宽 ≈ 自己的消息（右对齐）
var SENDER_MAX_LEN = 24;     // 疑似「发送者昵称」的最大长度
var SENDER_GAP_MAX = 60;     // 昵称紧贴其下方消息的垂直间距上限(px)；气泡间距通常更大
var SENDER_HEIGHT_MAX = 90;  // 昵称行高上限(px)
var SENDER_LABEL_GAP_MAX = 200;

// ── 基础工具 ─────────────────────────────────────────────────────────────────

function log(msg) { try { dc.log(String(msg)); } catch (e) { /* log 权限缺失时静默 */ } }
function nowMs() { return dc.now(); }
function sleep(ms) { dc.sleep(ms); }

function safeParse(s, fallback) {
  try { return JSON.parse(s); } catch (e) { return fallback; }
}

function clampInt(v, def, min, max) {
  var n = parseInt(v, 10);
  if (isNaN(n)) n = def;
  if (n < min) n = min;
  if (n > max) n = max;
  return n;
}

function trimStr(s) {
  return String(s == null ? "" : s).replace(/^\s+|\s+$/g, "");
}

// encodeURIComponent 在 Rhino safe 标准对象里可用；防御性兜底一份
function urlEncode(s) {
  if (typeof encodeURIComponent === "function") return encodeURIComponent(s);
  var out = "";
  var hex = "0123456789ABCDEF";
  for (var i = 0; i < s.length; i++) {
    var c = s.charAt(i);
    if (/[A-Za-z0-9-_.~]/.test(c)) { out += c; }
    else {
      var code = s.charCodeAt(i);
      if (code < 128) {
        out += "%" + hex[(code >> 4) & 0xf] + hex[code & 0xf];
      } else {
        // 多字节 UTF-8 编码
        var bytes = [];
        if (code < 0x800) { bytes = [0xc0 | (code >> 6), 0x80 | (code & 0x3f)]; }
        else { bytes = [0xe0 | (code >> 12), 0x80 | ((code >> 6) & 0x3f), 0x80 | (code & 0x3f)]; }
        for (var b = 0; b < bytes.length; b++) out += "%" + hex[(bytes[b] >> 4) & 0xf] + hex[bytes[b] & 0xf];
      }
    }
  }
  return out;
}

// ── 配置 ─────────────────────────────────────────────────────────────────────

// 默认参数（args.params 与服务端 config 帧都按这里合并）
var CFG = {
  serverUrl: "",          // 连接地址：args.server_url（显式覆盖）→ dc.serverUrl()（设备侧现成地址）；纯 origin
  token: "",              // args.bot_token
  groups: [],             // 监听群名列表；空 = 只扫有未读角标的群
  trigger: "mention",     // mention=仅 @bot_name 触发；all=全部新消息
  botName: "",            // @提及匹配用的 bot 昵称
  pollIntervalMs: 1500,   // 会话列表扫描节奏
  sendRateLimitMs: 1500,  // 两次发送最小间隔
  fullScanIntervalMs: 30000, // 配置群全量轮巡间隔（兜未读角标不可见的静音群）
  inputMode: "auto",      // auto=setText→paste→typeText 三级回退；settext/paste/ime 单通道（setText/paste 失败可回退 ime）
  showKeyboard: false     // true=每个输入动作前先唤起系统键盘（旧 app 无该桥接函数时忽略）
};

function applyParams(params) {
  if (!params || typeof params !== "object") return;
  if (params.groups !== undefined) {
    var arr = [];
    if (Object.prototype.toString.call(params.groups) === "[object Array]") {
      for (var i = 0; i < params.groups.length; i++) {
        var g = trimStr(params.groups[i]);
        if (g) arr.push(g);
      }
    }
    CFG.groups = arr;
  }
  if (params.trigger !== undefined) CFG.trigger = params.trigger === "all" ? "all" : "mention";
  if (params.bot_name !== undefined) CFG.botName = trimStr(params.bot_name);
  if (params.poll_interval_ms !== undefined) CFG.pollIntervalMs = clampInt(params.poll_interval_ms, 1500, 300, 60000);
  if (params.send_rate_limit_ms !== undefined) CFG.sendRateLimitMs = clampInt(params.send_rate_limit_ms, 1500, 0, 60000);
  if (params.full_scan_interval_ms !== undefined) CFG.fullScanIntervalMs = clampInt(params.full_scan_interval_ms, 30000, 5000, 3600000);
  if (params.input_mode !== undefined) {
    var im = String(params.input_mode).toLowerCase();
    CFG.inputMode = (im === "settext" || im === "paste" || im === "ime") ? im : "auto";
  }
  if (params.show_keyboard !== undefined) {
    CFG.showKeyboard = params.show_keyboard === true || params.show_keyboard === "true" || params.show_keyboard === 1;
  }
  if (CFG.trigger === "mention" && !CFG.botName) {
    log("config: trigger=mention 但 bot_name 为空，退化为 all");
    CFG.trigger = "all";
  }
  log("config applied: groups=" + CFG.groups.length + " trigger=" + CFG.trigger +
      " bot=" + CFG.botName + " poll=" + CFG.pollIntervalMs +
      " input=" + CFG.inputMode + " keyboard=" + CFG.showKeyboard);
}

// ── 屏幕解析（CompactTreeFormatter TSV，见 core/accessibility/CompactTreeFormatter.kt）──

// screen.state() → {"screen":{w,h,density,orientation},"tree":"<TSV>"}
function readScreen() {
  var raw = dc.screen.state();
  var obj = safeParse(raw, null);
  if (!obj || !obj.tree) return null;
  return parseTree(obj);
}

function parseTree(obj) {
  var lines = String(obj.tree).split("\n");
  var headerIdx = -1;
  for (var i = 0; i < lines.length; i++) {
    if (lines[i].indexOf("node_id\t") === 0) { headerIdx = i; break; }
  }
  if (headerIdx < 0) return null;

  var nodes = [];
  var byId = {};
  var hierIdx = -1;
  for (var j = headerIdx + 1; j < lines.length; j++) {
    var line = lines[j];
    if (line === "hierarchy:") { hierIdx = j; break; }
    if (!line) continue;
    var cols = line.split("\t");
    if (cols.length < 7) continue;
    var b = String(cols[5]).split(",");
    var n = {
      id: cols[0],
      cls: cols[1],
      text: cols[2],
      desc: cols[3],
      res: cols[4],
      left: parseInt(b[0], 10) || 0,
      top: parseInt(b[1], 10) || 0,
      right: parseInt(b[2], 10) || 0,
      bottom: parseInt(b[3], 10) || 0,
      flags: cols[6] || "",
      parent: null,
      depth: 0
    };
    nodes.push(n);
    byId[n.id] = n;
  }
  // hierarchy 块：按 2 空格缩进恢复父子关系（前序遍历）
  if (hierIdx >= 0) {
    var stack = [];
    for (var h = hierIdx + 1; h < lines.length; h++) {
      var l = lines[h];
      if (!l) continue;
      var depth = 0, p = 0;
      while (p + 1 < l.length && l.charAt(p) === " " && l.charAt(p + 1) === " ") { depth++; p += 2; }
      var id = l.substring(p).replace(/^\s+|\s+$/g, "");
      var nd = byId[id];
      if (!nd) continue;
      nd.depth = depth;
      nd.parent = (depth > 0 && stack[depth - 1]) ? byId[stack[depth - 1]] : null;
      stack[depth] = id;
      stack.length = depth + 1;
    }
  }
  return { nodes: nodes, byId: byId, screen: obj.screen || {} };
}

function hasFlag(n, f) {
  return ("," + n.flags + ",").indexOf("," + f + ",") >= 0;
}

function nodeText(n) {
  if (n.text && n.text !== "-") return n.text;
  if (n.desc && n.desc !== "-") return n.desc;
  return "";
}

function isInside(n, container) {
  if (!container) return true;
  var cur = n;
  while (cur) {
    if (cur.id === container.id) return true;
    cur = cur.parent;
  }
  return false;
}

// 可滚动容器：取最浅深度的可见 scr 节点（消息列表/会话列表都在它里面）
function findScrollContainer(p) {
  var best = null;
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (hasFlag(n, "scr") && hasFlag(n, "on")) {
      if (!best || n.depth < best.depth) best = n;
    }
  }
  return best;
}

// 聊天输入框：可见 edt 且在屏幕下半部（区分主界面顶部搜索框）
function findChatInput(p) {
  var h = (p.screen && p.screen.h) || 2000;
  var best = null;
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (hasFlag(n, "edt") && hasFlag(n, "on") && n.top > h * 0.5) {
      if (!best || n.top > best.top) best = n;
    }
  }
  return best;
}

function findSearchInput(p) {
  var h = (p.screen && p.screen.h) || 2000;
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (hasFlag(n, "edt") && hasFlag(n, "on") && n.top < h * 0.3) return n;
  }
  return null;
}

function isChatPage(p) { return findChatInput(p) !== null; }

/** 判定当前是否微信的会话列表页。
 *  ① 有搜索入口（顶部 "搜索" 或放大镜 desc）且
 *  ② 可滚动容器内至少有一个可点击行（clickable 祖先）或者首屏可见 "通讯录"/
 *     "发现" Tab（底部工具栏）——三者有其一即判定为列表页。
 *  写到"只判断第一条可点击行"就是为了不依赖节点样式和版本，不猜名字长什么样。
 */
function isListPage(p) {
  var hasSearch = false;
  var hasListRow = false;
  var container = findScrollContainer(p);
  var h = (p.screen && p.screen.h) || 2000;

  // 底部工具栏 Tab（"微信"/"通讯录"/"发现"）常驻且深度很浅，用文本精确匹配。
  var tabSet = { "微信": true, "通讯录": true, "发现": true };
  var hasTab = false;

  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    var t = nodeText(n);

    // 搜索入口：顶部 30% 屏高的可见节点，文本 "搜索" 或 desc 含搜/放大镜（不论是否 clickable）
    if (n.top < h * 0.3) {
      if (t === "搜索" || ((n.desc || "").indexOf("搜") >= 0)) hasSearch = true;
    }

    // 底部 Tab
    if (n.top > h * 0.85 && tabSet[t]) hasTab = true;

    // 可点击行在列表容器内
    if (!hasListRow && container && isInside(n, container) && hasFlag(n, "clk")) {
      hasListRow = true;
    }
  }
  return (hasSearch && (hasListRow || hasTab));
}

// 聊天页标题：滚动容器上方的可见文本节点里最靠下的那个（标题栏）
function findChatTitle(p, container) {
  var best = null;
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    if (container && n.top >= container.top) continue;
    var t = nodeText(n);
    if (!t) continue;
    if (/^\d{1,2}:\d{2}/.test(t)) continue; // 状态栏时间
    if (!best || n.top > best.top) best = n;
  }
  return best ? nodeText(best) : "";
}

// ── 文本分类启发式 ───────────────────────────────────────────────────────────

function isTimeText(t) {
  return /^(\d{1,2}:\d{2}|昨天|前天|今天|星期[一二三四五六日天]|\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月\d{1,2}日|上午|下午|晚上|凌晨|中午)/.test(t);
}

function isDividerText(t) {
  return /以下为新消息|以下是新消息/.test(t);
}

function isNoiseText(t) {
  return /查看更多消息|以上是打招呼的内容|你已添加了|开启了朋友验证|撤回了一条消息|加入了群聊|退出了群聊|被移出了群聊|该消息类型暂不支持查看|消息已发出，但被对方拒收了/.test(t);
}

// ── 消息抽取 ─────────────────────────────────────────────────────────────────

// 在滚动容器内抽取可见消息（启发式，字段实测校准见 README）：
//  - 按纵坐标排序候选文本节点；时间戳/系统提示/divider 剔除；
//  - 右对齐（left > 40% 屏宽）= 自己发的，剔除；
//  - 短文本且紧贴下一条文本上方 → 视为「发送者昵称」，挂到下一条消息上。
function extractMessages(p, container) {
  var w = (p.screen && p.screen.w) || 1080;
  var cands = [];
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    if (hasFlag(n, "edt")) continue;
    if (!isInside(n, container)) continue;
    var t = nodeText(n);
    if (!t) continue;
    cands.push({ node: n, text: t });
  }
  cands.sort(function (a, b) {
    if (a.node.top !== b.node.top) return a.node.top - b.node.top;
    return a.node.left - b.node.left;
  });

  var out = [];
  var lastSender = null; // {text, bottom}
  for (var c = 0; c < cands.length; c++) {
    var it = cands[c];
    var n2 = it.node, t2 = it.text;
    if (isDividerText(t2)) { out.push({ sender: "", text: "", isDivider: true }); lastSender = null; continue; }
    if (isNoiseText(t2) || isTimeText(t2)) { lastSender = null; continue; }
    if (n2.left > w * SELF_LEFT_RATIO) { lastSender = null; continue; } // 自己的消息

    var isShort = t2.length <= SENDER_MAX_LEN;
    var next = cands[c + 1];
    var gapToNext = next ? (next.node.top - n2.bottom) : 9999;
    var height = n2.bottom - n2.top;
    var looksLikeSender = isShort &&
        height <= SENDER_HEIGHT_MAX &&
        gapToNext >= 0 && gapToNext <= SENDER_GAP_MAX &&
        !/[。！？.!?,，;；:：]$/.test(t2);

    if (looksLikeSender && lastSender === null) {
      lastSender = { text: t2, bottom: n2.bottom };
      continue;
    }
    var sender = "";
    if (lastSender && (n2.top - lastSender.bottom) <= SENDER_LABEL_GAP_MAX) {
      sender = lastSender.text;
    }
    lastSender = null;
    out.push({ sender: sender, text: t2, isDivider: false });
  }
  return out;
}

// ── 去重（滚动窗口安全的两级防线，见 README「去重策略」） ─────────────────────

function fpOf(m) { return (m.sender || "") + "|" + m.text; }

function GroupState() {
  this.baseline = false;     // 首次访问基线（历史消息不上报）
  this.badgeCount = 0;       // 从列表行带来的未读数（首访参考）
  this.snapshot = null;      // 上一快照指纹集合
  this.recent = {};          // fp → 上次见到的时间
  this.recentOrder = [];
}

function markRecent(st, fps) {
  var t = nowMs();
  for (var i = 0; i < fps.length; i++) {
    if (st.recent[fps[i]] === undefined) st.recentOrder.push(fps[i]);
    st.recent[fps[i]] = t;
  }
  while (st.recentOrder.length > 300) {
    var old = st.recentOrder.shift();
    delete st.recent[old];
  }
}

function isRecentFp(st, fp) {
  var t = st.recent[fp];
  if (t === undefined) return false;
  if (nowMs() - t > RECENT_TTL_MS) { delete st.recent[fp]; return false; }
  return true;
}

function buildSnapshot(messages) {
  var counts = {};
  var fps = [];
  var set = {};
  for (var i = 0; i < messages.length; i++) {
    var k = fpOf(messages[i]);
    counts[k] = (counts[k] || 0) + 1;
    var fk = k + "#" + counts[k];
    fps.push(fk);
    set[fk] = true;
  }
  return { fps: fps, set: set };
}

// 返回本轮真正的新消息（只含 isDivider=false 项）
function selectNew(st, messages) {
  var snap = buildSnapshot(messages);
  var out = [];

  if (!st.baseline) {
    // 首访基线：优先「以下为新消息」分隔线，其次列表未读角标数，否则全部当已读
    var startIdx = -1;
    for (var i = 0; i < messages.length; i++) {
      if (messages[i].isDivider) { startIdx = i; break; }
    }
    if (startIdx >= 0) {
      for (var j = startIdx + 1; j < messages.length; j++) {
        if (!messages[j].isDivider && messages[j].text) out.push(messages[j]);
      }
    } else if (st.badgeCount > 0) {
      var from = Math.max(0, messages.length - Math.min(st.badgeCount, 10));
      for (var k = from; k < messages.length; k++) {
        if (!messages[k].isDivider && messages[k].text) out.push(messages[k]);
      }
    }
    st.baseline = true;
    st.badgeCount = 0;
    st.snapshot = snap;
    var fps1 = [];
    for (var a = 0; a < out.length; a++) fps1.push(fpOf(out[a]));
    markRecent(st, fps1);
    return out;
  }

  // 后缀比对：从末尾向前回溯，直到命中上一快照（滚动窗口整体位移也稳）
  for (var p = messages.length - 1; p >= 0; p--) {
    if (messages[p].isDivider) continue;
    if (st.snapshot && st.snapshot.set[snap.fps[p]]) break;
    out.unshift(messages[p]);
    if (out.length >= MSG_BACKWARD_CAP) break;
  }
  // 近期指纹兜底（窗口整体替换导致的重复上报）
  var filtered = [];
  for (var q = 0; q < out.length; q++) {
    if (!isRecentFp(st, fpOf(out[q]))) filtered.push(out[q]);
  }
  st.snapshot = snap;
  var fps2 = [];
  for (var r = 0; r < filtered.length; r++) fps2.push(fpOf(filtered[r]));
  markRecent(st, fps2);
  return filtered;
}

// ── 设备链路 WS 客户端 ───────────────────────────────────────────────────────

// 统一成 ws(s):// 基址：去尾斜杠；http(s):// 换 ws(s)://；已是 ws/wss 不动。
function normalizeBase(url) {
  var u = trimStr(url).replace(/\/+$/, "");
  if (/^https:\/\//i.test(u)) u = "wss://" + u.substring(8);
  else if (/^http:\/\//i.test(u)) u = "ws://" + u.substring(7);
  return u;
}

function WsClient() {
  this.id = null;
  this.connected = false;
  this.backoff = 1000;
  this.lastAttempt = 0;
  this.outbound = [];  // 服务端 send 帧队列
  this.linkPath = "/api/v1/users/bots/wechat_a11y/link";
}

WsClient.prototype.url = function () {
  var base = normalizeBase(CFG.serverUrl);
  var sep = base.indexOf("?") >= 0 ? "&" : "?";
  return base + this.linkPath + sep + "token=" + urlEncode(CFG.token);
};

WsClient.prototype.tryConnect = function () {
  var t = nowMs();
  if (t - this.lastAttempt < this.backoff) return;
  this.lastAttempt = t;
  try {
    if (this.id !== null) { try { dc.net.wsClose(this.id); } catch (e2) { } this.id = null; }
    this.id = dc.net.wsConnect(this.url(), { "x-script-id": "wechat_group_bot" });
    this.connected = true;
    this.sendRaw({ type: "hello" });
    this.sendRaw({ type: "status", state: "running" });
    log("ws connected id=" + this.id);
  } catch (e) {
    log("ws connect fail: " + e);
    this.connected = false;
    this.id = null;
    this.backoff = Math.min(this.backoff * 2, 60000);
  }
};

WsClient.prototype.sendRaw = function (obj) {
  if (this.id === null || !this.connected) return false;
  var ok = false;
  try { ok = dc.net.wsSend(this.id, JSON.stringify(obj)); } catch (e) { ok = false; }
  if (!ok) { this.markDead("send failed"); }
  return ok;
};

WsClient.prototype.markDead = function (why) {
  if (!this.connected) return;
  log("ws dead: " + why);
  this.connected = false;
  this.backoff = 1000;
  if (this.id !== null) { try { dc.net.wsClose(this.id); } catch (e) { } this.id = null; }
};

// 非阻塞泵一次服务端帧；timeoutMs>0 时最多等到该时长
WsClient.prototype.poll = function (timeoutMs) {
  if (this.id === null || !this.connected) return;
  var res = null;
  try { res = dc.net.wsPoll(this.id, timeoutMs); } catch (e) { this.markDead("poll error " + e); return; }
  if (res === null) return;
  var obj = safeParse(res, null);
  if (!obj) return;
  if (obj.closed) { this.markDead("closed by peer code=" + obj.code); return; }
  if (obj.msg === undefined || obj.msg === null) return;
  var frame = safeParse(obj.msg, null);
  if (!frame || typeof frame !== "object") { log("ws bad frame: " + String(obj.msg).substring(0, 120)); return; }
  // 收到任何有效帧都重置退避
  this.backoff = 1000;
  try {
    this.handleFrame(frame);
  } catch (e) {
    // 单帧处理异常不影响连接和后续帧（ack 丢失服务端会超时重试或丢弃）。
    log("frame handler error (" + String(frame.type || "?") + "): " + e);
  }
};

WsClient.prototype.handleFrame = function (frame) {
  var type = String(frame.type || "");
  if (type === "config") {
    applyParams(frame.params);
    return;
  }
  if (type === "send") {
    var item = {
      id: String(frame.id || ""),
      peer: trimStr(frame.peer || ""),
      text: String(frame.text || "")
    };
    if (!item.text) {
      this.sendRaw({ type: "ack", id: item.id, ok: false, error: "empty text" });
      return;
    }
    if (this.outbound.length >= WS_QUEUE_CAP) {
      log("send queue overflow, drop id=" + item.id);
      this.sendRaw({ type: "ack", id: item.id, ok: false, error: "queue overflow" });
      return;
    }
    this.outbound.push(item);
    return;
  }
  // 未知帧忽略（前向兼容）
};

// ── 微信 UI 操作 ─────────────────────────────────────────────────────────────

var recentSent = {};     // 刚发过的文本 → 时间（防自身回声）
var recentSentOrder = [];
var lastSendAt = 0;

function rememberSent(text) {
  var t = nowMs();
  recentSent[text] = t;
  recentSentOrder.push(text);
  while (recentSentOrder.length > 50) {
    var old = recentSentOrder.shift();
    delete recentSent[old];
  }
}

function isRecentSent(text) {
  var t = recentSent[text];
  if (t === undefined) return false;
  if (nowMs() - t > SENT_ECHO_TTL_MS) { delete recentSent[text]; return false; }
  return true;
}

function tapWithFallback(n) {
  try {
    dc.action.tapNode(n.id);
    return;
  } catch (e) {
    log("tapNode fail " + n.id + " (" + n.cls + "): " + e + ", fallback to coordinate");
  }
  var cx = Math.round((n.left + n.right) / 2);
  var cy = Math.round((n.top + n.bottom) / 2);
  dc.action.tap(cx, cy);
}

function clickableAncestor(n) {
  var cur = n;
  while (cur) {
    if (hasFlag(cur, "clk")) return cur;
    cur = cur.parent;
  }
  return null;
}

// ── 统一输入链（搜索框与聊天发送共用） ───────────────────────────────────────
//
// 通道顺序由 CFG.inputMode 决定：
//   auto    = settext → paste → ime（三级回退）
//   settext = 仅 settext（失败回退 ime，日志说明）
//   paste   = 仅 paste  （失败回退 ime，日志说明）
//   ime     = 仅 ime
// CFG.showKeyboard=true 时，先调 dc.action.showKeyboard()（旧 app 无此函数则忽略）。
// 每个通道都做回显校验：输入框里能看到文本前缀才算成功——微信部分输入框接受
// ACTION_SET_TEXT 但界面不回显，不校验会把「假成功」当成功。
// locate(p) 传入输入框查找函数（findChatInput / findSearchInput）。
// 返回 null=成功，否则失败原因。
function inputInto(node, text, locate) {
  if (CFG.showKeyboard) {
    if (typeof dc.action.showKeyboard === "function") {
      var kb = false;
      try { kb = !!dc.action.showKeyboard(); } catch (eKb) { kb = false; log("showKeyboard error: " + eKb); }
      log("showKeyboard -> " + kb);
    } else {
      log("showKeyboard: bridge not available (old app), ignored");
    }
  }

  tapWithFallback(node);
  sleep(250);

  var order;
  if (CFG.inputMode === "settext") order = ["settext", "ime"];
  else if (CFG.inputMode === "paste") order = ["paste", "ime"];
  else if (CFG.inputMode === "ime") order = ["ime"];
  else order = ["settext", "paste", "ime"];

  var lastError = "";
  for (var i = 0; i < order.length; i++) {
    var ch = order[i];
    var err = tryInputChannel(ch, node, text, locate);
    if (err === null) {
      if (i > 0) log("input ok via " + ch + " (fallback)");
      return null;
    }
    lastError = ch + ": " + err;
    log("input channel " + ch + " failed: " + err);
  }
  return lastError || "input failed";
}

function tryInputChannel(ch, node, text, locate) {
  try {
    if (ch === "settext") {
      dc.action.setText(node.id, text);
    } else if (ch === "paste") {
      if (typeof dc.action.paste !== "function") return "bridge paste not available (old app)";
      if (!dc.action.paste(text)) return "paste returned false";
    } else {
      dc.action.typeText(text);
    }
  } catch (e) {
    return String(e);
  }
  sleep(ch === "paste" ? 600 : 400);
  // 回显校验（查两次，给微信渲染留时间；树节点 100 字符截断，用前 20 字符比对）
  var probe = text.substring(0, 20);
  for (var v = 0; v < 2; v++) {
    var p = readScreen();
    if (p) {
      var inp = locate ? locate(p) : null;
      var cur = inp ? nodeText(inp) : "";
      if (cur && (cur.indexOf(probe) >= 0 || probe.indexOf(cur) === 0)) return null;
    }
    if (v === 0) sleep(400);
  }
  return "echo verify failed";
}

var fgFailStreak = 0;
var fgLastLogAt = 0;
var fgFailLogAt = 0;

function ensureForeground() {
  var fg = {};
  try { fg = safeParse(dc.app.foreground(), {}) || {}; } catch (e) { fg = {}; }
  if (fg.package === WECHAT_PKG) { fgFailStreak = 0; return true; }
  // 限流日志：旧版 app 前台探测不可靠时会每轮都到这里，别把日志环刷满。
  var now = nowMs();
  if (now - fgLastLogAt >= 10000) {
    fgLastLogAt = now;
    log("foreground=" + (fg.package || "?") + ", opening wechat (fail streak=" + fgFailStreak + ")");
  }
  try {
    dc.app.open(WECHAT_PKG);
  } catch (e) {
    fgFailStreak++;
    // fail 日志独立限流（每 10s 一条汇总+连续失败次数），避免刷满日志环；
    // 首个 fail 立即可见（fgFailLogAt 初值 0），用户不用等 10 秒才知道出错。
    if (now - fgFailLogAt >= 10000) {
      fgFailLogAt = now;
      log("open wechat fail x" + fgFailStreak + ": " + e
        + (fgFailStreak >= 3 ? "（请把设备控制 App 升级到 0.3.10+，旧版前台探测会误判）" : ""));
    }
    return false;
  }
  fgFailStreak = 0;
  // 冷启动可达数秒（安卓 16 + ColorOS 尤慢）：轮询等真在前台，最多 8s
  for (var i = 0; i < 16; i++) {
    sleep(500);
    try { fg = safeParse(dc.app.foreground(), {}) || {}; } catch (e2) { fg = {}; }
    if (fg.package === WECHAT_PKG) return true;
  }
  log("wechat not foreground after 8s");
  return false;
}

/** 等待出现聊天页（底部输入框）——点行/点搜索结果后用，替代裸 sleep(1000)。 */
function waitChatPage(maxMs) {
  var deadline = nowMs() + (maxMs || 5000);
  while (nowMs() < deadline) {
    var p = readScreen();
    if (p && isChatPage(p)) return p;
    sleep(400);
  }
  return null;
}

/** 安卓 14+ 后台拉起可能先弹 BAL 确认窗（「已打开后台活动」等）。发现即点确认。 */
function dismissBalDialog(p) {
  if (!p) return false;
  var labels = ["允许", "确定", "知道了", "仅本次允许", "打开"];
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on") || !hasFlag(n, "clk")) continue;
    var t = nodeText(n);
    if (!t) continue;
    for (var j = 0; j < labels.length; j++) {
      if (t === labels[j]) { tapWithFallback(n); log("dismiss BAL dialog: " + t); return true; }
    }
  }
  return false;
}

// 回到会话列表：反复 back 直到 isListPage 为真。
// 旧实现只判"没有聊天输入框"就当回列表——停在群资料页/设置页等非聊天页时
// 第一轮就"假成功"返回，后续搜索/找行全在错误页面上空转。现在以 isListPage
// （正向锚点）为准；树为空视为读取失败不按 back（防把列表页误退成桌面）。
// back 6 次仍不在列表页（弹层/特殊页面）→ 重启微信兜底。
function goToList() {
  for (var i = 0; i < 6; i++) {
    var p = readScreen();
    if (!p) return false;
    if (p.nodes.length === 0) { sleep(800); continue; } // 树空：可能灭屏/未渲染，别乱按
    if (isListPage(p)) return true;
    try { dc.action.back(); } catch (e) { log("back fail: " + e); return false; }
    sleep(700);
  }
  var pEnd = readScreen();
  if (pEnd && isListPage(pEnd)) return true;
  log("back x6 not on list page; restart wechat");
  try { dc.app.open(WECHAT_PKG); } catch (e) { log("restart wechat fail: " + e); return false; }
  for (var j = 0; j < 8; j++) {
    sleep(800);
    var p2 = readScreen();
    if (p2 && p2.nodes.length > 0 && isListPage(p2)) return true;
  }
  return false;
}

// 从列表打开指定群；badgeCount 供首访基线用。
// 线性流程（搜索兜底必须可达）：当前聊天页→标题吻合直接用/退列表 →
// 可见列表找行（试 2 次，中间滚动一屏）→ 搜索兜底。
// 返回 {ok, badgeCount}；失败原因写日志。
function openGroup(name, badgeCount) {
  if (!ensureForeground()) return { ok: false };
  var p = readScreen();
  if (!p) return { ok: false };

  // 已在某个聊天页：标题吻合直接用；否则退回列表再找
  if (isChatPage(p)) {
    var container0 = findScrollContainer(p);
    var title = findChatTitle(p, container0);
    if (title && title.indexOf(name) >= 0) return { ok: true, badgeCount: badgeCount || 0 };
    if (!goToList()) return { ok: false };
    p = readScreen();
    if (!p) return { ok: false };
  }

  // 不在列表页（群资料页/设置页等）：先回列表再谈搜索和找行。
  if (!isListPage(p)) {
    if (!goToList()) return { ok: false };
    p = readScreen();
    if (!p || !isListPage(p)) return { ok: false };
  }

  // 主路径：搜索直达（列表行匹配易受截断/角标干扰，搜索最稳）
  if (openViaSearch(name)) return { ok: true, badgeCount: badgeCount || 0 };

  // 搜索失败回落可见列表找行：第一次直接找，没有就滚动一屏再找一次
  for (var attempt = 0; attempt < 2; attempt++) {
    p = readScreen();
    if (!p) return { ok: false };
    if (isChatPage(p)) break; // 滚动误触进了聊天？交给下一轮主循环处理
    var row = findListRow(p, name);
    if (row) {
      tapWithFallback(row.tapTarget);
      var p2 = waitChatPage(5000);
      if (p2) return { ok: true, badgeCount: badgeCount || 0 };
      var pTmp = readScreen();
      if (pTmp && dismissBalDialog(pTmp)) p2 = waitChatPage(5000);
      if (p2) return { ok: true, badgeCount: badgeCount || 0 };
      // 可能落在群资料页：找「发消息」二跳
      pTmp = readScreen();
      if (pTmp) {
        var sendMsg = findNodeByText(pTmp, "发消息", true);
        if (sendMsg) {
          tapWithFallback(sendMsg);
          if (waitChatPage(5000)) return { ok: true, badgeCount: badgeCount || 0 };
        }
      }
      log("open group tap miss: " + name);
      if (!goToList()) return { ok: false };
      break; // 点了行但没进群：不再滚动，直接走搜索
    }
    if (attempt === 0) {
      if (!scrollList(p)) break; // 到底了
      sleep(600);
    }
  }

  log("group not found anywhere: " + name);
  return { ok: false };
}

/**
 * 宽松群名匹配：配置名与节点文本互相包含即算命中（截断/人数后缀「（123）」/
 * 「群聊」标记都兜住）。返回相似度，多命中时挑最高的。
 */
function matchName(candidate, name) {
  var c = trimStr(String(candidate || ""));
  var n = trimStr(String(name || ""));
  if (!c || !n) return -1;
  if (c === n) return 1000;
  if (c.indexOf(n) >= 0) return 500 + n.length;      // 节点文本比配置名长（带后缀）
  if (n.indexOf(c) >= 0) return 300 + c.length;      // 节点被截断（长群名）
  return -1;
}

// 在会话列表里找目标群行：宽松匹配 + 多命中取相似度最高的（平手取更靠上）
function findListRow(p, name) {
  var container = findScrollContainer(p);
  var best = null, bestScore = -1, bestTop = 1e9;
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    if (container && !isInside(n, container)) continue;
    var t = nodeText(n);
    if (!t) continue;
    var score = matchName(t, name);
    if (score < 0) continue;
    if (score > bestScore || (score === bestScore && n.top < bestTop)) {
      bestScore = score; bestTop = n.top; best = n;
    }
  }
  if (!best) return null;
  var anc = clickableAncestor(best);
  return { tapTarget: anc || best, nameNode: best };
}

// 会话列表滚动一屏；返回 false = 到底/无容器
function scrollList(p) {
  var container = findScrollContainer(p);
  if (!container) return false;
  var h = (p.screen && p.screen.h) || 2000;
  var cx = Math.round((container.left + container.right) / 2);
  var y1 = container.bottom - Math.round((container.bottom - container.top) * 0.2);
  var y2 = container.top + Math.round((container.bottom - container.top) * 0.2);
  if (y1 - y2 < 100) return false;
  try {
    dc.action.swipe(cx, y1, cx, y2, 400);
  } catch (e) {
    log("swipe fail: " + e);
    return false;
  }
  return true;
}

function findNodeByText(p, text, exact) {
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    var t = nodeText(n);
    if (!t) continue;
    if (exact ? t === text : t.indexOf(text) >= 0) return n;
  }
  return null;
}

// 搜索入口节点：isListPage 同口径（顶部 30% 屏高，文本"搜索"/desc 含"搜"）。
// 与 findNodeByText("搜索") 的区别：不要求节点文本恰为"搜索"——放大镜图标的
// contentDescription 形如"搜索"，很多版本文本节点根本没有。
function findSearchEntry(p) {
  var h = (p.screen && p.screen.h) || 2000;
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    if (n.top >= h * 0.3) continue;
    if (nodeText(n) === "搜索" || (n.desc || "").indexOf("搜") >= 0) return n;
  }
  return null;
}

// 搜索兜底：列表首页点「搜索」→ 输入群名 → 点结果（可能先到资料页再点「发消息」）
function openViaSearch(name) {
  var p = readScreen();
  if (!p || isChatPage(p)) return false;
  if (!isListPage(p)) {
    // 兜底调用方可能没先回列表（例如发送路径重试）。
    if (!goToList()) return false;
    p = readScreen();
    if (!p || isChatPage(p) || !isListPage(p)) return false;
  }
  var search = findNodeByText(p, "搜索", false) || findSearchEntry(p);
  if (!search) { log("search entry not found"); return false; }
  tapWithFallback(clickableAncestor(search) || search);
  sleep(900);

  var p2 = readScreen();
  if (!p2) return false;
  var input = findSearchInput(p2);
  if (!input) {
    // 有些版本要点一下搜索框才出输入焦点
    var hint = findNodeByText(p2, "搜索", false);
    if (hint) { tapWithFallback(clickableAncestor(hint) || hint); sleep(700); p2 = readScreen(); input = p2 ? findSearchInput(p2) : null; }
  }
  if (!input) { log("search input not found"); goToList(); return false; }
  var inErr = inputInto(input, name, findSearchInput);
  if (inErr) {
    log("search input fail: " + inErr + "（检查无障碍 IME 是否可用）");
    goToList();
    return false;
  }
  sleep(800);

  var p3 = readScreen();
  if (!p3) { goToList(); return false; }
  var hit = findListRow(p3, name) || null;
  if (!hit) {
    // 结果行可能不可点击祖先缺失：退化为精确文本节点
    var t = findNodeByText(p3, name, true);
    if (t) hit = { tapTarget: clickableAncestor(t) || t };
  }
  if (!hit) { log("search result not found: " + name); goToList(); return false; }
  tapWithFallback(hit.tapTarget);
  var p4 = waitChatPage(5000);
  if (p4) return true;
  var pTmp2 = readScreen();
  if (pTmp2 && dismissBalDialog(pTmp2)) {
    if (waitChatPage(5000)) return true;
  }
  pTmp2 = readScreen();
  if (pTmp2) {
    var sm = findNodeByText(pTmp2, "发消息", true);
    if (sm) {
      tapWithFallback(sm);
      if (waitChatPage(5000)) return true;
    }
  }
  log("search open miss: " + name);
  goToList();
  return false;
}

// ── 发送 ─────────────────────────────────────────────────────────────────────

function singleLine(text) {
  return trimStr(String(text).replace(/[\r\n]+/g, " "));
}

// 在当前聊天页发送一条文本；返回 null=成功，否则失败原因
function sendInCurrentChat(text) {
  var p = readScreen();
  if (!p) return "screen read failed";
  var input = findChatInput(p);
  if (!input) return "chat input not found";

  var inErr = inputInto(input, text, findChatInput);
  if (inErr) return "input fail (" + inErr + ")";

  // 发送按钮在文本输入后出现（WeChat 输入非空时「发送」替换「+」）
  var p2 = readScreen();
  if (!p2) return "screen read failed (after setText)";
  var btn = null;
  for (var i = 0; i < p2.nodes.length; i++) {
    var n = p2.nodes[i];
    if (!hasFlag(n, "on")) continue;
    var t = nodeText(n);
    if (t === "发送") { btn = n; break; }
  }
  if (btn) {
    tapWithFallback(btn);
  } else {
    // 兜底：IME 回车（部分版本/输入法可用）
    log("send button not found, fallback pressKey enter");
    try { dc.action.pressKey("enter"); } catch (e) { return "no send button and enter fail: " + e; }
  }
  sleep(500);

  // 校验：消息列表出现这条文本且输入框已清空（3 秒内轮询）
  for (var v = 0; v < 6; v++) {
    var p3 = readScreen();
    if (p3) {
      var input2 = findChatInput(p3);
      var container = findScrollContainer(p3);
      var found = false;
      if (container) {
        for (var m = 0; m < p3.nodes.length; m++) {
          var mn = p3.nodes[m];
          if (!hasFlag(mn, "on") || hasFlag(mn, "edt")) continue;
          if (!isInside(mn, container)) continue;
          var mt = nodeText(mn);
          if (!mt) continue;
          // 树里单节点 100 字符截断：比较前 40 字符前缀即可，避免长消息误判重发
          var probe = text.substring(0, 40);
          if (mt === text || mt.indexOf(probe) >= 0 || probe.indexOf(mt) === 0) { found = true; break; }
        }
      }
      var cleared = !input2 || !nodeText(input2) || nodeText(input2) === "-" || nodeText(input2).indexOf(text) < 0;
      if (found && cleared) return null;
    }
    sleep(500);
  }
  return "sent but not verified in message list";
}

function processOutbound(ws) {
  while (ws.outbound.length > 0) {
  try {
    var item = ws.outbound[0];
    var text = singleLine(item.text);
    if (!text) {
      ws.sendRaw({ type: "ack", id: item.id, ok: false, error: "empty text" });
      ws.outbound.shift();
      continue;
    }
    // 发送限速
    var gap = CFG.sendRateLimitMs - (nowMs() - lastSendAt);
    if (gap > 0) sleep(gap);

    var result = null;
    var opened = openGroup(item.peer, 0);
    if (!opened.ok) {
      result = "open group failed: " + item.peer;
    } else {
      result = sendInCurrentChat(text);
      if (result === null) {
        rememberSent(text);
        lastSendAt = nowMs();
      }
      if (!goToList()) log("goToList after send failed");
    }
    if (result === null) {
      ws.sendRaw({ type: "ack", id: item.id, ok: true });
    } else {
      log("send fail id=" + item.id + ": " + result);
      // 失败重试一次（同一条消息只重试一次）
      var retry = null;
      var opened2 = openGroup(item.peer, 0);
      if (opened2.ok) {
        retry = sendInCurrentChat(text);
        if (retry === null) { rememberSent(text); lastSendAt = nowMs(); if (!goToList()) log("goToList after retry failed"); }
      } else {
        retry = "open group failed again: " + item.peer;
      }
      if (retry === null) {
        ws.sendRaw({ type: "ack", id: item.id, ok: true });
      } else {
        ws.sendRaw({ type: "ack", id: item.id, ok: false, error: String(retry).substring(0, 200) });
      }
    }
    ws.outbound.shift();
    } catch (e) {
      // 单条消息处理异常：ack 失败并丢弃，不让一条毒消息卡死整个出站队列。
      log("outbound item error: " + e);
      try { ws.sendRaw({ type: "ack", id: ws.outbound[0] ? ws.outbound[0].id : "", ok: false, error: String(e).substring(0, 150) }); } catch (e2) { }
      ws.outbound.shift();
    }
  }
}

// ── 扫描（入站方向） ─────────────────────────────────────────────────────────

var groupStates = {};      // 群名 → GroupState
var lastFullScanAt = 0;

function stateFor(name) {
  if (!groupStates[name]) groupStates[name] = new GroupState();
  return groupStates[name];
}

// 会话列表行解析：clickable 祖先聚类 → 每行 [群名, 预览, 时间, 未读角标?]
function listRows(p) {
  var container = findScrollContainer(p);
  var w = (p.screen && p.screen.w) || 1080;
  var byClk = {};
  var rows = [];
  for (var i = 0; i < p.nodes.length; i++) {
    var n = p.nodes[i];
    if (!hasFlag(n, "on")) continue;
    if (container && !isInside(n, container)) continue;
    var descT = (n.desc && n.desc !== "-") ? n.desc : "";
    var t = nodeText(n);
    if (!t && !descT) continue;
    var anc = clickableAncestor(n);
    if (!anc) continue;
    var key = anc.id;
    if (!byClk[key]) { byClk[key] = { node: anc, texts: [], badge: 0, top: n.top }; rows.push(byClk[key]); }
    var row0 = byClk[key];
    // 未读角标：desc 是拼接串（"群名，预览，时间，3条未读"），数字不一定在
    // 开头——匹配串内任意位置的「N条」；其次右缘的 1-3 位纯数字文本。
    var bm = descT.match(/(\d{1,3})\s*条/);
    if (bm) { row0.badge = parseInt(bm[1], 10) || 1; continue; }
    if (/^\d{1,3}$/.test(t) && n.left > w * 0.7) { row0.badge = parseInt(t, 10) || 1; continue; }
    if (/未读/.test(descT)) { row0.badge = row0.badge || -1; continue; }
    if (!t) continue;
    byClk[key].texts.push({ text: t, top: n.top });
  }
  // 行内文本按纵坐标排序；第一非时间文本 = 群名
  for (var r = 0; r < rows.length; r++) {
    rows[r].texts.sort(function (a, b) { return a.top - b.top; });
    var name = "";
    for (var x = 0; x < rows[r].texts.length; x++) {
      if (!isTimeText(rows[r].texts[x].text)) { name = rows[r].texts[x].text; break; }
    }
    rows[r].name = name;
  }
  rows.sort(function (a, b) { return a.top - b.top; });
  return rows;
}

function shouldForward(msg) {
  if (!msg.text) return false;
  if (isRecentSent(msg.text)) return false; // 自身回声
  if (CFG.trigger === "mention") {
    return CFG.botName && msg.text.indexOf("@" + CFG.botName) >= 0;
  }
  return true;
}

function forwardMessages(ws, peer, msgs) {
  var sent = 0;
  for (var i = 0; i < msgs.length; i++) {
    var m = msgs[i];
    if (m.isDivider || !m.text) continue;
    if (!shouldForward(m)) continue;
    var line = m.sender ? (m.sender + ": " + m.text) : m.text;
    var ok = ws.sendRaw({ type: "inbound", peer: peer, text: line });
    if (ok) sent++; else { log("inbound send failed, stop forward"); break; }
  }
  return sent;
}

// 处理当前聊天页（假定已在目标群）；处理完退回列表
function harvestCurrentChat(ws, peer, badgeCount) {
  var st = stateFor(peer);
  st.badgeCount = badgeCount || st.badgeCount || 0;
  var p = readScreen();
  if (!p) return false;
  var container = findScrollContainer(p);
  if (!container) { log("no scroll container on chat page: " + peer); return false; }
  var msgs = extractMessages(p, container);
  var fresh = selectNew(st, msgs);
  if (fresh.length > 0) {
    var n = forwardMessages(ws, peer, fresh);
    log("harvest " + peer + ": fresh=" + fresh.length + " forwarded=" + n);
  }
  st.badgeCount = 0;
  return true;
}

function scanOnce(ws) {
  if (!ensureForeground()) return;
  var p = readScreen();
  if (!p) return;

  // ── 页面定位（v2 修正）────────────────────────────────────────────
  // 之前仅用 isChatPage（有无底部输入框）分辨"聊天页 vs 非聊天页"，
  // 会把微信的任意非聊天页（设置/通讯录/发现/小程序…）当作列表页，
  // 随后 listRows 解析不到会话行、静默无操作，脚本看起来像"卡死"。
  //
  // 现在分三态，每一步都有明确的回归路径回列表：

  // ① 聊天页（底部有输入框）
  if (isChatPage(p)) {
    var container0 = findScrollContainer(p);
    var title = findChatTitle(p, container0);
    if (title && isMonitored(title)) {
      harvestCurrentChat(ws, title, 0);
    }
    // 监听群就回去继续扫；不是监听群也必须回去——停在别人的聊天页上
    // 整个脚本就永久卡在这一页了。
    goToList();
    return;
  }

  // ② 不在聊天页也不在列表页——必然在某个非预期的微信子页面。
  //    goToList 会按 back 直到 isListPage（含重启微信兜底）；回来后再复验一次，
  //    拿不到列表页就放弃本轮，别拿着错误页面往下解析。
  if (!isListPage(p)) {
    if (!goToList()) { log("cannot reach chat list this round"); return; }
    p = readScreen();
    if (!p || !isListPage(p)) return;
  }

  // ③ 列表页：处理有未读角标的行
  var rows = listRows(p);
  var handled = 0;
  for (var i = 0; i < rows.length && handled < SCAN_MAX_GROUPS; i++) {
    var row = rows[i];
    if (!row.badge || !row.name) continue;
    if (CFG.groups.length > 0 && CFG.groups.indexOf(row.name) < 0) continue;
    var opened = openGroup(row.name, row.badge < 0 ? 1 : row.badge);
    if (opened.ok) {
      harvestCurrentChat(ws, row.name, opened.badgeCount);
      if (!goToList()) log("goToList failed after " + row.name);
      handled++;
    }
  }
  if (handled > 0) return;

  // 配置群全量轮巡（兜静音群无角标）：每 fullScanIntervalMs 一轮，每轮最多 2 个群
  if (CFG.groups.length > 0 && CFG.fullScanIntervalMs > 0 && nowMs() - lastFullScanAt >= CFG.fullScanIntervalMs) {
    lastFullScanAt = nowMs();
    for (var g = 0; g < CFG.groups.length && g < 2; g++) {
      var name = CFG.groups[g];
      var opened2 = openGroup(name, 0);
      if (opened2.ok) {
        harvestCurrentChat(ws, name, 0);
        if (!goToList()) log("goToList failed after fullscan " + name);
      }
    }
  }
}

function isMonitored(title) {
  if (CFG.groups.length === 0) return true; // 未配置 = 任意聊天页都看
  for (var i = 0; i < CFG.groups.length; i++) {
    if (matchName(title, CFG.groups[i]) >= 0) return true;
  }
  return false;
}

// ── 主循环 ───────────────────────────────────────────────────────────────────

function parseArgs() {
  var raw = "";
  try { raw = dc.args(); } catch (e) { raw = ""; }
  var obj = safeParse(raw, null);
  return (obj && typeof obj === "object") ? obj : {};
}

/** 无障碍就绪查询：旧 app 无此桥接时按就绪处理（不阻塞主循环）。 */
function a11yReadyNow() {
  if (typeof dc.accessibilityReady !== "function") return true;
  try { return !!dc.accessibilityReady(); } catch (e) { return true; }
}

function main() {
  var args = parseArgs();
  CFG.token = trimStr(args.bot_token || "");
  // 连接地址：显式 args.server_url 优先；否则取设备侧桥接现成地址
  // （app 已配对连接时返回纯 origin ws://或wss://；未配对为空串）。
  CFG.serverUrl = trimStr(args.server_url || "");
  if (!CFG.serverUrl && typeof dc.serverUrl === "function") {
    try { CFG.serverUrl = trimStr(dc.serverUrl() || ""); } catch (e) { CFG.serverUrl = ""; }
  }
  applyParams(args.params);

  if (!CFG.serverUrl || !CFG.token) {
    // 地址来源：args.server_url 或 dc.serverUrl() 都为空（未配对/未下发）时，
    // 干净退出（status=exited），服务端对账层拿到 args 或设备配对后重新 start。
    log("no server_url (args or dc.serverUrl())/bot_token; exit cleanly");
    return;
  }
  log("server base: " + normalizeBase(CFG.serverUrl));

  var ws = new WsClient();
  ws.tryConnect();
  var lastScanAt = 0;
  var lastAliveAt = 0;
  var lastA11yWarnAt = 0;
  var consecutiveScanErrors = 0;

  while (true) {
    try {
      // 1) 泵服务端帧（200ms 内无帧即返回，循环节奏 ~5Hz）
      if (ws.connected) {
        ws.poll(200);
        // 2) 出站优先（无障碍未就绪时暂不发送——留在队列里，恢复后自动发出）
        if (ws.outbound.length > 0 && a11yReadyNow()) processOutbound(ws);
      }

      // 3) 入站扫描（限速 + 断连暂停）
      if (ws.connected) {
        var t = nowMs();
        // 无障碍未就绪（开关关/服务未绑定）：跳过本轮扫描与出站操作，WS 保持、
        // 服务端交互不受影响；每 30s 记一条日志避免刷屏。恢复后下一轮自动继续。
        if (!a11yReadyNow()) {
          {
            if (t - lastA11yWarnAt >= 30000) {
              lastA11yWarnAt = t;
              log("accessibility not ready; skip scan (WS alive, resume when enabled)");
            }
            if (t - lastScanAt >= CFG.pollIntervalMs) lastScanAt = t;
            continue;
          }
        }
        if (t - lastAliveAt >= 60000) {
          lastAliveAt = t;
          try {
            var fgNow = safeParse(dc.app.foreground(), {}) || {};
            var pNow = readScreen();
            var rowsNow = pNow ? listRows(pNow) : [];
            var badgeN = 0;
            for (var bi = 0; bi < rowsNow.length; bi++) { if (rowsNow[bi].badge) badgeN++; }
            log("alive fg=" + (fgNow.package || "?") + " chatPage=" + (pNow ? isChatPage(pNow) : "no-screen") + " listRows=" + rowsNow.length + " badgeRows=" + badgeN);
          } catch (eAlive) { log("alive probe error: " + eAlive); }
        }
        if (t - lastScanAt >= CFG.pollIntervalMs) {
          lastScanAt = t;
          try {
            scanOnce(ws);
            consecutiveScanErrors = 0;
          } catch (e) {
            consecutiveScanErrors++;
            log("scan error x" + consecutiveScanErrors + ": " + e);
            if (consecutiveScanErrors >= 5) {
              // 连续失败：退避休息，别在坏状态里打转
              sleep(Math.min(30000, 2000 * consecutiveScanErrors));
            }
          }
        }
      } else {
        // 断连：退避重连（扫到的消息没法上报，先不扫）
        sleep(500);
        ws.tryConnect();
      }
    } catch (e) {
      // 任何未捕获异常：记录并继续——脚本自我治愈，别把整个进程炸掉
      log("loop error: " + e);
      sleep(1000);
    }
  }
}

main();
