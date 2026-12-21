// 微信主脚本 mock 冒烟（node 直接跑，不进设备）：
//   node user_platform/bot_scripts/wechat_group_bot.smoke.js
// 用假 dc + 合成 TSV 屏幕验证导航/页面判定/角标解析的行为路径。
// 不是全量回归——只覆盖曾经出过 bug 的关键分支；新增行为分支请往这里补。
"use strict";
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const SRC = fs.readFileSync(path.join(__dirname, "wechat_group_bot.js"), "utf8")
  // 去掉入口 main()（它会进死循环），保留所有函数定义。
  .replace(/\nmain\(\);\s*$/, "\n");

// ── TSV 构造 ────────────────────────────────────────────────────────────────
// node: {id, cls, text, desc, res, box:[l,t,r,b], flags, depth}
function tsv(nodes, w, h) {
  const lines = [
    "note:structural-only nodes are omitted from the tree",
    "note:test",
    "note:flags: on=onscreen off=offscreen clk=clickable lclk=longClickable",
    "note:test",
    "app:com.tencent.mm activity:com.tencent.mm.ui.LauncherUI",
    `screen:${w}x${h} density:420 orientation:portrait`,
    "node_id\tclass\ttext\tdesc\tres_id\tbounds\tflags",
  ];
  for (const n of nodes) {
    const t = n.text || "-";
    const d = n.desc || "-";
    const r = n.res || "-";
    lines.push([n.id, n.cls || "android.widget.TextView", t, d, r,
      (n.box || [0, 0, 0, 0]).join(","), n.flags || "on,ena"].join("\t"));
  }
  lines.push("hierarchy:");
  for (const n of nodes) {
    lines.push("  ".repeat(n.depth || 0) + n.id);
  }
  return lines.join("\n");
}

const W = 1080, H = 2400;

function screenList() {
  return tsv([
    { id: "n_root", cls: "android.widget.FrameLayout", depth: 0, box: [0, 0, W, H] },
    { id: "n_search", text: "搜索", depth: 1, box: [66, 120, 400, 180], flags: "on,clk,ena" },
    { id: "n_scroll", cls: "androidx.recyclerview.widget.RecyclerView", depth: 1,
      box: [0, 300, W, 2100], flags: "on,scr,ena" },
    { id: "n_rowA", cls: "android.widget.LinearLayout", depth: 2,
      desc: "微信测试bot，你好，14:20，3条未读", box: [0, 340, W, 520], flags: "on,clk,ena" },
    { id: "n_rowA_name", text: "微信测试bot", depth: 3, box: [150, 360, 700, 420] },
    { id: "n_rowA_msg", text: "你好", depth: 3, box: [150, 430, 700, 480] },
    { id: "n_rowA_time", text: "14:20", depth: 3, box: [900, 360, 1050, 410] },
    { id: "n_rowA_badge", text: "3", depth: 3, box: [990, 430, 1050, 490] },
    { id: "n_rowB", cls: "android.widget.LinearLayout", depth: 2,
      desc: "家庭群，晚上吃啥，13:00", box: [0, 530, W, 710], flags: "on,clk,ena" },
    { id: "n_rowB_name", text: "家庭群", depth: 3, box: [150, 550, 700, 610] },
    { id: "n_rowB_msg", text: "晚上吃啥", depth: 3, box: [150, 620, 700, 670] },
    { id: "n_tab1", text: "微信", depth: 1, box: [40, 2250, 320, 2350], flags: "on,ena" },
    { id: "n_tab2", text: "通讯录", depth: 1, box: [380, 2250, 660, 2350], flags: "on,ena" },
    { id: "n_tab3", text: "发现", depth: 1, box: [720, 2250, 1000, 2350], flags: "on,ena" },
  ], W, H);
}

function screenChat(title, inputText) {
  return tsv([
    { id: "n_root", cls: "android.widget.FrameLayout", depth: 0, box: [0, 0, W, H] },
    { id: "n_title", text: title, depth: 1, box: [400, 100, 700, 180], flags: "on,ena" },
    { id: "n_scroll", cls: "androidx.recyclerview.widget.RecyclerView", depth: 1,
      box: [0, 300, W, 2000], flags: "on,scr,ena" },
    { id: "n_msg1", text: "你好呀", depth: 2, box: [100, 400, 700, 470] },
    { id: "n_input", cls: "android.widget.EditText", depth: 1,
      text: inputText || "-", box: [100, 2150, 900, 2280], flags: "on,clk,edt,ena" },
  ], W, H);
}

// 群资料页：非列表页非聊天页（有"发消息"，无搜索入口/无底部 Tab/无输入框）
function screenProfile(name) {
  return tsv([
    { id: "n_root", cls: "android.widget.FrameLayout", depth: 0, box: [0, 0, W, H] },
    { id: "n_title", text: name, depth: 1, box: [400, 100, 700, 180], flags: "on,ena" },
    { id: "n_sendmsg", cls: "android.widget.Button", text: "发消息", depth: 1,
      box: [60, 400, 1020, 520], flags: "on,clk,ena" },
    { id: "n_member_list", text: "张三", depth: 1, box: [60, 700, 400, 760] },
  ], W, H);
}

function screenSearch(q) {
  const nodes = [
    { id: "n_root", cls: "android.widget.FrameLayout", depth: 0, box: [0, 0, W, H] },
    { id: "n_sinput", cls: "android.widget.EditText", depth: 1,
      text: q || "-", box: [60, 100, 1020, 200], flags: "on,clk,edt,ena" },
  ];
  if (q) {
    nodes.push(
      { id: "n_scroll", cls: "androidx.recyclerview.widget.RecyclerView", depth: 1,
        box: [0, 300, W, 2100], flags: "on,scr,ena" },
      { id: "n_result", cls: "android.widget.LinearLayout", depth: 2,
        desc: q + "，群聊", box: [0, 400, W, 560], flags: "on,clk,ena" },
      { id: "n_result_name", text: q, depth: 3, box: [150, 430, 700, 490] },
    );
  }
  return tsv(nodes, W, H);
}

function screenEmpty() {
  return tsv([], W, H);
}

// ── 假 dc + 屏幕状态机 ───────────────────────────────────────────────────────
function makeWorld(opts) {
  const world = {
    screen: "list",          // list|chat|profile|search|desktop
    title: "微信测试bot",
    searchText: "",
    backs: 0,
    opens: 0,
    taps: [],
    sets: [],
    foreground: "com.tencent.mm",
    a11y: true,
    clock: 1,
    emptyTree: !!(opts && opts.emptyTree),
  };
  world.render = function () {
    if (world.emptyTree) return screenEmpty();
    switch (world.screen) {
      case "list": return screenList();
      case "chat": return screenChat(world.title, "");
      case "profile": return screenProfile(opts && opts.profileTitle || world.title);
      case "search": return screenSearch(world.searchText);
      default: return screenEmpty();
    }
  };
  const dc = {
    log: function () {},
    now: function () { return (world.clock += 50); },
    sleep: function () {},
    args: function () { return "{}"; },
    serverUrl: function () { return "ws://example.test"; },
    accessibilityReady: function () { return world.a11y; },
    screen: { state: function () { return JSON.stringify({ screen: { w: W, h: H }, tree: world.render() }); } },
    action: {
      tap: function (x, y) { world.taps.push(["tap", x, y]); },
      tapNode: function (id) {
        world.taps.push(["node", id]);
        if (world.screen === "list" && id === "n_search") world.screen = "search";
        if (world.screen === "search" && id === "n_result") world.screen = "chat";
        if (world.screen === "profile" && id === "n_sendmsg") world.screen = "chat";
      },
      swipe: function () {},
      typeText: function () {},
      setText: function (id, text) { world.sets.push([id, text]); if (id === "n_sinput") world.searchText = text; },
      pressKey: function () {},
      showKeyboard: function () { return true; },
      paste: function () { return true; },
      back: function () {
        world.backs++;
        if (world.screen === "chat" || world.screen === "profile" || world.screen === "search") {
          world.screen = "list";
        } else if (world.screen === "list") {
          world.screen = "desktop"; // 列表再 back = 退到桌面
        }
      },
      home: function () {},
    },
    app: {
      open: function () { world.opens++; world.screen = "list"; world.emptyTree = false; },
      foreground: function () { return JSON.stringify({ package: world.foreground }); },
    },
    net: { wsConnect: function () { return 1; }, wsSend: function () { return true; },
      wsPoll: function () { return null; }, wsClose: function () {} },
    events: { poll: function () { return null; } },
  };
  return { world, dc };
}

function load(dc) {
  const factory = new Function("dc", SRC +
    "\nreturn {scanOnce, goToList, openGroup, openViaSearch, listRows, isListPage, isChatPage, readScreen, CFG, applyParams};");
  return factory(dc);
}

const results = [];
function run(name, fn) {
  try { fn(); results.push(["PASS", name]); console.log("PASS " + name); }
  catch (e) { results.push(["FAIL", name, e]); console.log("FAIL " + name + "\n  " + (e && e.stack || e)); }
}

// ── 用例 ─────────────────────────────────────────────────────────────────────

run("isListPage：列表页真 / 资料页假 / 聊天页假", function () {
  const { world, dc } = makeWorld();
  const s = load(dc);
  world.screen = "list";
  assert.ok(s.isListPage(readScreenOf(s)), "list page should be recognized");
  world.screen = "profile";
  assert.ok(!s.isListPage(readScreenOf(s)), "profile page must NOT be list");
  world.screen = "chat";
  assert.ok(!s.isListPage(readScreenOf(s)), "chat page must NOT be list");
});

run("goToList：停在群资料页必须按 back（旧版会假成功直接返回）", function () {
  const { world, dc } = makeWorld({ profileTitle: "微信测试bot" });
  const s = load(dc);
  world.screen = "profile";
  const ok = s.goToList();
  assert.strictEqual(ok, true, "should reach list");
  assert.ok(world.backs >= 1, "must press back on non-list page, got " + world.backs);
  assert.strictEqual(world.screen, "list");
});

run("goToList：已在列表页不按 back（防误退到桌面）", function () {
  const { world, dc } = makeWorld();
  const s = load(dc);
  world.screen = "list";
  assert.strictEqual(s.goToList(), true);
  assert.strictEqual(world.backs, 0);
});

run("goToList：空树不按 back，走重启兜底", function () {
  const { world, dc } = makeWorld({ emptyTree: true });
  const s = load(dc);
  // app.open 会把 emptyTree 清掉并回列表——模拟重启后恢复
  const ok = s.goToList();
  assert.strictEqual(ok, true, "restart fallback should recover");
  assert.strictEqual(world.backs, 0, "empty tree must not trigger back presses");
  assert.ok(world.opens >= 1, "restart wechat expected");
});

run("scanOnce：停在不认识的聊天页要退回列表（旧版永久卡死）", function () {
  const { world, dc } = makeWorld();
  const s = load(dc);
  s.applyParams({ groups: ["目标群"], trigger: "all" });
  world.screen = "chat";
  world.title = "别人的群";
  s.scanOnce(fakeWs());
  assert.ok(world.backs >= 1, "unmonitored chat must back out, backs=" + world.backs);
  assert.strictEqual(world.screen, "list");
});

run("listRows：拼接 desc 里的「3条未读」角标能解析出来", function () {
  const { world, dc } = makeWorld();
  const s = load(dc);
  world.screen = "list";
  const rows = s.listRows(readScreenOf(s));
  const target = rows.filter(function (r) { return r.name === "微信测试bot"; })[0];
  assert.ok(target, "row found");
  assert.strictEqual(target.badge, 3, "badge from concatenated desc");
});

run("openViaSearch：从资料页出发 → 回列表 → 搜索 → 进群（全链路）", function () {
  const { world, dc } = makeWorld({ profileTitle: "微信测试bot" });
  const s = load(dc);
  world.screen = "profile";
  const ok = s.openViaSearch("微信测试bot");
  assert.strictEqual(ok, true, "search flow should succeed");
  assert.strictEqual(world.screen, "chat");
  assert.ok(world.sets.some(function (x) { return x[0] === "n_sinput" && x[1] === "微信测试bot"; }),
    "search text typed into search input");
});

run("openGroup：从资料页出发能找到群（回归旧日志的死循环场景）", function () {
  const { world, dc } = makeWorld({ profileTitle: "微信测试bot" });
  const s = load(dc);
  world.screen = "profile";
  const res = s.openGroup("微信测试bot", 0);
  assert.strictEqual(res.ok, true, "openGroup from profile page must succeed");
  assert.strictEqual(world.screen, "chat");
});

// readScreenOf：走脚本自己的 readScreen（dc.screen.state → parseTree）
function readScreenOf(s) { return s.readScreen(); }

function fakeWs() { return { sendRaw: function () { return true; }, outbound: [] }; }

const failed = results.filter(function (r) { return r[0] === "FAIL"; });
console.log("\n" + (results.length - failed.length) + "/" + results.length + " passed");
if (failed.length > 0) process.exit(1);