// background.js - CDP Bridge
try { importScripts('config.js'); } catch (_) {}

const DEFAULT_BRIDGE_CONFIG = {
  bridgeUrl: typeof DEFAULT_BRIDGE_URL !== 'undefined' ? DEFAULT_BRIDGE_URL : 'ws://127.0.0.1:8003/mcp/cdp-bridge/session',
  bridgeToken: typeof DEFAULT_BRIDGE_TOKEN !== 'undefined' ? DEFAULT_BRIDGE_TOKEN : '__default__',
  bridgeEnabled: true,
};
let bridgeConfig = { ...DEFAULT_BRIDGE_CONFIG };
let bridgeWsUrl = normalizeBridgeUrl(bridgeConfig.bridgeUrl);
let connecting = false;

async function loadBridgeConfig() {
  const stored = await chrome.storage.local.get({
    ...DEFAULT_BRIDGE_CONFIG,
    // 兼容旧版 host/port 配置：首次加载时合并成 bridgeUrl 并清理旧键。
    bridgeHost: undefined,
    bridgePort: undefined,
  });
  if (stored.bridgeUrl === undefined) {
    const host = String(stored.bridgeHost || DEFAULT_BRIDGE_CONFIG.bridgeUrl.replace(/^wss?:\/\//, '').replace(/\/+$/, '').split(':')[0] || '');
    const port = Number(stored.bridgePort);
    stored.bridgeUrl = (host && Number.isInteger(port) && port > 0)
      ? `ws://${host}:${port}`
      : DEFAULT_BRIDGE_CONFIG.bridgeUrl;
    delete stored.bridgeHost;
    delete stored.bridgePort;
    await chrome.storage.local.set({ bridgeUrl: stored.bridgeUrl, bridgeToken: stored.bridgeToken, bridgeEnabled: stored.bridgeEnabled });
    await chrome.storage.local.remove(['bridgeHost', 'bridgePort']);
  }
  bridgeConfig = {
    bridgeUrl: normalizeBridgeUrl(stored.bridgeUrl),
    bridgeToken: stored.bridgeToken || DEFAULT_BRIDGE_CONFIG.bridgeToken,
    bridgeEnabled: stored.bridgeEnabled !== false,
  };
  if (!bridgeConfig.bridgeToken) {
    bridgeConfig.bridgeToken = DEFAULT_BRIDGE_CONFIG.bridgeToken;
    await chrome.storage.local.set({ bridgeToken: bridgeConfig.bridgeToken });
  }
  bridgeWsUrl = bridgeConfig.bridgeUrl;
  return bridgeConfig;
}

function normalizeBridgeUrl(url) {
  let u = String(url || DEFAULT_BRIDGE_CONFIG.bridgeUrl).trim();
  if (!u) return DEFAULT_BRIDGE_CONFIG.bridgeUrl;
  if (!/^wss?:\/\//i.test(u)) u = 'ws://' + u;
  return u.replace(/\/+$/, '');
}

function isLocalBridge(url) {
  return /^(ws|wss):\/\/(127\.0\.0\.1|localhost)([:\/]|$)/i.test(String(url || ''));
}

chrome.runtime.onInstalled.addListener(() => {
  console.log('CDP Bridge installed');
  // Strip CSP headers to allow eval/inline scripts
  chrome.declarativeNetRequest.updateDynamicRules({
    removeRuleIds: [9999],
    addRules: [{
      id: 9999, priority: 1,
      action: { type: 'modifyHeaders', responseHeaders: [
        { header: 'content-security-policy', operation: 'remove' },
        { header: 'content-security-policy-report-only', operation: 'remove' }
      ]},
      condition: { urlFilter: '*', resourceTypes: ['main_frame', 'sub_frame'] }
    }]
  });
});

async function handleExtMessage(msg, sender) {
  // 插件页面交互事件
  if (msg.cmd === 'bridge_config_get') return { ok: true, data: await loadBridgeConfig() };
  if (msg.cmd === 'bridge_config_set') {
    const nextConfig = { ...(msg.config || {}) };
    if (!nextConfig.bridgeToken) nextConfig.bridgeToken = DEFAULT_BRIDGE_CONFIG.bridgeToken;
    if (nextConfig.bridgeEnabled === undefined) nextConfig.bridgeEnabled = true;
    await chrome.storage.local.set(nextConfig);
    await loadBridgeConfig();
    // 关闭开关：断开并停止重连；开启开关或地址变更：重连。
    if (!bridgeConfig.bridgeEnabled) {
      if (ws) ws.close();
      ws = null;
      chrome.alarms.clear('tmwd-ws-probe');
    } else {
      if (ws) ws.close();
      ws = null;
      connectWS();
    }
    return { ok: true, data: bridgeConfig };
  }

  // 业务事件

  if (msg.cmd === 'cdp') return await handleCDP(msg, sender);
  if (msg.cmd === 'batch') return await handleBatch(msg, sender);
  if (msg.cmd === 'net_start') return await handleNetStart(msg, sender);
  if (msg.cmd === 'net_get') return handleNetGet(msg, sender);
  if (msg.cmd === 'net_stop') return await handleNetStop(msg, sender);
  if (msg.cmd === 'tabs') {
    try {
      if (msg.method === 'switch') {
        const tab = await chrome.tabs.update(msg.tabId, { active: true });
        await chrome.windows.update(tab.windowId, { focused: true });
        return { ok: true };
      } else {
        const tabs = (await chrome.tabs.query({})).filter(t => isScriptable(t.url));
        const data = tabs.map(t => ({ id: t.id, url: t.url, title: t.title, active: t.active, windowId: t.windowId }));
        return { ok: true, data };
      }
    } catch (e) { return { ok: false, error: e.message }; }
  }
  if (msg.cmd === 'management') {
    try {
      if (msg.method === 'list') {
        const all = await chrome.management.getAll();
        return { ok: true, data: all.map(e => ({ id: e.id, name: e.name, enabled: e.enabled, type: e.type, version: e.version })) };
      }
      if (msg.method === 'reload') {
        chrome.alarms.create('tmwd-self-reload', { when: Date.now() + 200 });
        return { ok: true };
      }
      if (msg.method === 'disable') {
        await chrome.management.setEnabled(msg.extId, false);
        return { ok: true };
      }
      if (msg.method === 'enable') {
        await chrome.management.setEnabled(msg.extId, true);
        return { ok: true };
      }
      return { ok: false, error: 'Unknown method: ' + msg.method };
    } catch (e) { return { ok: false, error: e.message }; }
  }
  if (msg.cmd === 'contentSettings') {
    try {
      const type = msg.type || 'automaticDownloads';
      const setting = msg.setting || 'allow';
      const pattern = msg.pattern || '<all_urls>';
      await chrome.contentSettings[type].set({
        primaryPattern: pattern,
        setting: setting
      });
      return { ok: true };
    } catch (e) { return { ok: false, error: e.message }; }
  }
  // 网页侧对话面板：经已鉴权的 cdp WS 通道代理到服务端 agent。
  if (msg.cmd === 'chat_list_agents' || msg.cmd === 'chat_send' || msg.cmd === 'chat_abort') {
    return await sendChatFrame(msg, sender);
  }

  return { ok: false, error: 'Unknown cmd: ' + msg.cmd };
}

// --- 网页侧 Agent 对话面板（经 WS 通道代理） ---
// reqId 关联请求与回帧；按 reqId → tabId 记录待投递目标，收到回帧时转发给对应标签页。
const _chatReqs = new Map(); // reqId -> tabId

function sendChatFrame(msg, sender) {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    return { ok: false, error: 'bridge websocket not connected' };
  }
  const reqId = String(msg.reqId || ('chat_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8)));
  const tabId = msg.tabId != null ? msg.tabId : (sender.tab && sender.tab.id);
  const frame = {
    type: msg.cmd,
    reqId,
    tabId,
    token: bridgeConfig.bridgeToken,
    url: msg.url || (sender.tab && sender.tab.url) || '',
    title: msg.title || (sender.tab && sender.tab.title) || '',
  };
  if (msg.cmd === 'chat_send') {
    frame.agentId = msg.agentId;
    frame.content = msg.content;
    frame.conversationId = msg.conversationId || '';
    frame.clientName = msg.clientName || '';
    if (msg.maxTurns) frame.maxTurns = msg.maxTurns;
  }
  if (msg.cmd === 'chat_abort') {
    frame.conversationId = msg.conversationId || '';
  }
  if (msg.cmd === 'chat_list_agents') {
    // 仅取 agent 列表，无需 tabId。
  }
  _chatReqs.set(reqId, tabId);
  // 清理过期 reqId（防止 SW 长跑后内存累积）。
  if (_chatReqs.size > 200) {
    const firstKey = _chatReqs.keys().next().value;
    _chatReqs.delete(firstKey);
  }
  ws.send(JSON.stringify(frame));
  return { ok: true, reqId };
}

function forwardChatFrameToTab(data) {
  const tabId = _chatReqs.get(String(data.reqId));
  if (tabId == null) return;
  chrome.tabs.sendMessage(Number(tabId), { cmd: 'chat_frame', data }).catch(() => {
    // 标签页可能已关闭/不可注入，清理即可。
  });
  if (data.type === 'chat_error' || data.type === 'chat_aborted' ||
      (data.type === 'chat_event' && data.event && ['done', 'error'].includes(data.event.type))) {
    _chatReqs.delete(String(data.reqId));
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  handleExtMessage(msg, sender).then(sendResponse);
  return true;
});

const netCaptures = new Map();
const NET_BODY_LIMIT = 1024 * 1024;

function getCapture(tabId) {
  return netCaptures.get(String(tabId));
}

async function attachDebugger(tabId) {
  if (!tabId) throw new Error('no tabId');
  const cap = getCapture(tabId);
  if (cap && cap.attached) return { reused: true };
  await chrome.debugger.attach({ tabId }, '1.3');
  return { reused: false };
}

async function detachDebugger(tabId, attachState) {
  const cap = getCapture(tabId);
  if (cap && cap.attached) return;
  if (!attachState || attachState.reused) return;
  try { await chrome.debugger.detach({ tabId }); } catch (_) {}
}

function publicRequest(req) {
  const copy = { ...req };
  delete copy._finished;
  return copy;
}

function captureSummary(cap) {
  const requests = Array.from(cap.requests.values()).map(publicRequest);
  return {
    capturing: cap.capturing,
    tabId: cap.tabId,
    startedAt: cap.startedAt,
    stoppedAt: cap.stoppedAt || null,
    total: requests.length,
    requests,
  };
}

function notifyCaptureBanner(tabId, action, count) {
  chrome.tabs.sendMessage(tabId, { cmd: 'network_capture_banner', action, count }).catch(() => {});
}

function updateCaptureBanner(tabId, force) {
  const cap = getCapture(tabId);
  if (!cap) return;
  const now = Date.now();
  if (!force && now - cap.lastBannerUpdate < 400) return;
  cap.lastBannerUpdate = now;
  notifyCaptureBanner(Number(tabId), cap.capturing ? 'update' : 'hide', cap.requests.size);
}

function shouldKeepRequest(cap, url) {
  if (!cap.urlPattern) return true;
  return String(url || '').includes(cap.urlPattern);
}

function ensureRequest(cap, requestId) {
  let req = cap.requests.get(requestId);
  if (!req) {
    req = { requestId, events: [] };
    cap.requests.set(requestId, req);
  }
  return req;
}

async function readResponseBody(tabId, cap, requestId) {
  try {
    const body = await chrome.debugger.sendCommand({ tabId }, 'Network.getResponseBody', { requestId });
    const req = cap.requests.get(requestId);
    if (!req) return;
    const text = String(body.body || '');
    req.responseBody = text.length > NET_BODY_LIMIT ? text.slice(0, NET_BODY_LIMIT) : text;
    req.responseBodyBase64Encoded = !!body.base64Encoded;
    req.responseBodyTruncated = text.length > NET_BODY_LIMIT;
  } catch (e) {
    const req = cap.requests.get(requestId);
    if (req) req.responseBodyError = e.message || String(e);
  }
}

function handleDebuggerEvent(source, method, params) {
  const tabId = source.tabId;
  if (!tabId) return;
  const cap = getCapture(tabId);
  if (!cap || !cap.capturing) return;
  const requestId = params && params.requestId;
  if (!requestId) return;

  if (method === 'Network.requestWillBeSent') {
    if (!shouldKeepRequest(cap, params.request && params.request.url)) return;
    const req = ensureRequest(cap, requestId);
    req.events.push(method);
    req.url = params.request.url;
    req.method = params.request.method;
    req.requestHeaders = params.request.headers || {};
    req.type = params.type || req.type;
    req.initiator = params.initiator || null;
    req.wallTime = params.wallTime || null;
    req.startTimestamp = params.timestamp || null;
  } else if (method === 'Network.responseReceived') {
    const req = cap.requests.get(requestId);
    if (!req) return;
    req.events.push(method);
    req.type = params.type || req.type;
    req.responseUrl = params.response && params.response.url;
    req.status = params.response && params.response.status;
    req.statusText = params.response && params.response.statusText;
    req.mimeType = params.response && params.response.mimeType;
    req.protocol = params.response && params.response.protocol;
    req.remoteIPAddress = params.response && params.response.remoteIPAddress;
    req.remotePort = params.response && params.response.remotePort;
    req.responseHeaders = params.response && params.response.headers || {};
    req.responseTimestamp = params.timestamp || null;
  } else if (method === 'Network.loadingFinished') {
    const req = cap.requests.get(requestId);
    if (!req) return;
    req.events.push(method);
    req.endTimestamp = params.timestamp || null;
    req.encodedDataLength = params.encodedDataLength || 0;
    req.durationMs = req.startTimestamp && req.endTimestamp ? Math.round((req.endTimestamp - req.startTimestamp) * 1000) : null;
    req.finished = true;
    if (!req._finished) {
      req._finished = true;
      readResponseBody(Number(tabId), cap, requestId).finally(() => updateCaptureBanner(tabId, true));
    }
  } else if (method === 'Network.loadingFailed') {
    const req = cap.requests.get(requestId);
    if (!req) return;
    req.events.push(method);
    req.endTimestamp = params.timestamp || null;
    req.durationMs = req.startTimestamp && req.endTimestamp ? Math.round((req.endTimestamp - req.startTimestamp) * 1000) : null;
    req.failed = true;
    req.errorText = params.errorText || '';
    req.canceled = !!params.canceled;
  } else {
    return;
  }
  updateCaptureBanner(tabId, false);
}

chrome.debugger.onEvent.addListener(handleDebuggerEvent);
chrome.debugger.onDetach.addListener((source) => {
  const tabId = source && source.tabId;
  if (!tabId) return;
  const cap = getCapture(tabId);
  if (!cap) return;
  cap.capturing = false;
  cap.attached = false;
  cap.stoppedAt = Date.now();
  notifyCaptureBanner(tabId, 'hide', cap.requests.size);
});

async function handleNetStart(msg, sender) {
  const tabId = msg.tabId || sender.tab?.id;
  if (!tabId) return { ok: false, error: 'no tabId' };
  const key = String(tabId);
  const existing = getCapture(tabId);
  if (existing && existing.capturing) {
    notifyCaptureBanner(Number(tabId), 'show', existing.requests.size);
    return { ok: true, data: captureSummary(existing) };
  }
  const cap = {
    tabId: Number(tabId),
    capturing: true,
    attached: false,
    startedAt: Date.now(),
    stoppedAt: null,
    requests: new Map(),
    urlPattern: String(msg.urlPattern || ''),
    lastBannerUpdate: 0,
  };
  netCaptures.set(key, cap);
  try {
    await chrome.debugger.attach({ tabId: Number(tabId) }, '1.3');
    cap.attached = true;
    await chrome.debugger.sendCommand({ tabId: Number(tabId) }, 'Network.enable', {
      maxTotalBufferSize: 100000000,
      maxResourceBufferSize: 10000000,
    });
    notifyCaptureBanner(Number(tabId), 'show', 0);
    return { ok: true, data: captureSummary(cap) };
  } catch (e) {
    netCaptures.delete(key);
    try { await chrome.debugger.detach({ tabId: Number(tabId) }); } catch (_) {}
    notifyCaptureBanner(Number(tabId), 'hide', 0);
    return { ok: false, error: e.message || String(e) };
  }
}

function handleNetGet(msg, sender) {
  const tabId = msg.tabId || sender.tab?.id;
  if (!tabId) return { ok: false, error: 'no tabId' };
  const cap = getCapture(tabId);
  if (!cap) return { ok: true, data: { capturing: false, tabId: Number(tabId), total: 0, requests: [] } };
  return { ok: true, data: captureSummary(cap) };
}

async function handleNetStop(msg, sender) {
  const tabId = msg.tabId || sender.tab?.id;
  if (!tabId) return { ok: false, error: 'no tabId' };
  const cap = getCapture(tabId);
  if (!cap) {
    notifyCaptureBanner(Number(tabId), 'hide', 0);
    return { ok: true, data: { capturing: false, tabId: Number(tabId), total: 0, requests: [] } };
  }
  cap.capturing = false;
  cap.attached = false;
  cap.stoppedAt = Date.now();
  try { await chrome.debugger.sendCommand({ tabId: Number(tabId) }, 'Network.disable'); } catch (_) {}
  try { await chrome.debugger.detach({ tabId: Number(tabId) }); } catch (_) {}
  notifyCaptureBanner(Number(tabId), 'hide', cap.requests.size);
  return { ok: true, data: captureSummary(cap) };
}

async function handleBatch(msg, sender) {
  const R = [];
  let attached = null;
  let attachState = null;
  const resolve$N = (params) => JSON.parse(JSON.stringify(params || {}).replace(/"\$(\d+)\.([^"]+)"/g,
    (_, i, path) => { let v = R[+i]; for (const k of path.split('.')) v = v[k]; return JSON.stringify(v); }));
  try {
    for (const c of msg.commands) {
      if (c.tabId === undefined && msg.tabId !== undefined) c.tabId = msg.tabId;
      if (c.cmd === 'tabs') {
        const tabs = (await chrome.tabs.query({})).filter(t => isScriptable(t.url));
        R.push({ ok: true, data: tabs.map(t => ({ id: t.id, url: t.url, title: t.title, active: t.active, windowId: t.windowId })) });
      } else if (c.cmd === 'cdp') {
        const tabId = c.tabId || msg.tabId || sender.tab?.id;
        if (attached !== tabId) {
          if (attached) { await detachDebugger(attached, attachState); attached = null; attachState = null; }
          attachState = await attachDebugger(tabId);
          attached = tabId;
        }
        R.push(await chrome.debugger.sendCommand({ tabId }, c.method, resolve$N(c.params)));
      } else {
        R.push({ ok: false, error: 'unknown cmd: ' + c.cmd });
      }
    }
    if (attached) await detachDebugger(attached, attachState);
    return { ok: true, results: R };
  } catch (e) {
    if (attached) try { await detachDebugger(attached, attachState); } catch (_) {}
    return { ok: false, error: e.message, results: R };
  }
}

async function handleCDP(msg, sender) {
  const tabId = msg.tabId || sender.tab?.id;
  if (!tabId) return { ok: false, error: 'no tabId' };
  const cap = getCapture(tabId);
  if (cap && cap.attached) {
    try {
      const result = await chrome.debugger.sendCommand({ tabId }, msg.method, msg.params || {});
      return { ok: true, data: result };
    } catch (e) { return { ok: false, error: e.message }; }
  }
  let attachState = null;
  try {
    attachState = await attachDebugger(tabId);
    const result = await chrome.debugger.sendCommand({ tabId }, msg.method, msg.params || {});
    await detachDebugger(tabId, attachState);
    return { ok: true, data: result };
  } catch (e) {
    await detachDebugger(tabId, attachState);
    return { ok: false, error: e.message };
  }
}
// Filter out chrome:// and other internal tabs that can't be scripted
const isScriptable = url => url && /^https?:/.test(url);

// --- Shared page/CDP script builder core ---
function buildExecScript(code, errorHandler) {
  return `(async () => {
    function smartProcessResult(result) {
      if (result === null || result === undefined || typeof result !== 'object') return result;
      try { if (result.window === result && result.document) return '[Window: ' + (result.location?.href || 'about:blank') + ']'; } catch(_){}
      if (typeof jQuery !== 'undefined' && result instanceof jQuery) {
        const elements = []; for (let i = 0; i < result.length; i++) { if (result[i] && result[i].nodeType === 1) elements.push(result[i].outerHTML); } return elements;
      }
      if (result instanceof NodeList || result instanceof HTMLCollection) {
        const elements = []; for (let i = 0; i < result.length; i++) { if (result[i] && result[i].nodeType === 1) elements.push(result[i].outerHTML); } return elements;
      }
      if (result.nodeType === 1) return result.outerHTML;
      if (!Array.isArray(result) && typeof result === 'object' && 'length' in result && typeof result.length === 'number') {
        const firstElement = result[0];
        if (firstElement && firstElement.nodeType === 1) {
          const elements = []; const length = Math.min(result.length, 100);
          for (let i = 0; i < length; i++) { const elem = result[i]; if (elem && elem.nodeType === 1) elements.push(elem.outerHTML); } return elements;
        }
      }
      try { return JSON.parse(JSON.stringify(result, function(key, value) { if (typeof value === 'object' && value !== null) { if (value.nodeType === 1) return value.outerHTML; if (value === window || value === document) return '[Object]'; try { if (value.window === value && value.document) return '[Window]'; } catch(_){} } return value; })); } catch (e) { return '[无法序列化: ' + e.message + ']'; }
    }
    try {
      const jsCode = ${JSON.stringify(code)}.trim();
      const lines = jsCode.split(/\\r?\\n/).filter(l => l.trim());
      const lastLine = lines.length > 0 ? lines[lines.length - 1].trim() : '';
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      let r;
      function _air(c) { const ls = c.split(/\\r?\\n/); let i = ls.length - 1; while (i >= 0 && !ls[i].trim()) i--; if (i < 0) return c; const t = ls[i].trim(); if (/^(return |return;|return$|let |const |var |if |if\\(|for |for\\(|while |while\\(|switch|try |throw |class |function |async |import |export |\\/\\/|})/.test(t)) return c; ls[i] = ls[i].match(/^(\\s*)/)[1] + 'return ' + t; return ls.join('\\n'); }
      if (lastLine.startsWith('return')) {
        r = await (new AsyncFunction(jsCode))();
      } else {
        try { r = eval(jsCode); if (r instanceof Promise) r = await r; } catch (e) {
          if (e instanceof SyntaxError && (/return/i.test(e.message) || /await/i.test(e.message))) { r = await (new AsyncFunction(_air(jsCode)))(); } else throw e;
        }
      }
      return { ok: true, data: smartProcessResult(r) };
    } catch (e) {
      ${errorHandler}
    }
  })()`;
}

function buildPageScript(code) {
  return buildExecScript(code, `
      const errMsg = e.message || String(e);
      return { ok: false, error: { name: e.name || 'Error', message: errMsg, stack: e.stack || '' },
        csp: errMsg.includes('Refused to evaluate') || errMsg.includes('unsafe-eval') || errMsg.includes('Content Security Policy') };
  `);
}

function buildCdpScript(code) {
  return buildExecScript(code, `
      return { ok: false, error: { name: e.name || 'Error', message: e.message || String(e), stack: e.stack || '' } };
  `);
}

// --- WebSocket Client for TMWebDriver ---
let ws = null;

function scheduleProbe() {
  // Use chrome.alarms to survive MV3 service worker suspension
  chrome.alarms.create('tmwd-ws-probe', { delayInMinutes: 0.083 }); // ~5s
}

function scheduleKeepalive() {
  // Keep SW alive while WS is connected (~25s, under 30s SW timeout)
  chrome.alarms.create('tmwd-ws-keepalive', { delayInMinutes: 0.4 }); // ~24s
}

async function isServerAlive() {
  try {
    const config = await loadBridgeConfig();
    if (!isLocalBridge(config.bridgeUrl)) return true;
    // 本地探测：用 http:// 同地址的 host:port 探活。
    const httpUrl = config.bridgeUrl.replace(/^ws:\/\//i, 'http://').replace(/^wss:\/\//i, 'https://');
    const ctrl = new AbortController();
    setTimeout(() => ctrl.abort(), 2000);
    await fetch(httpUrl, { signal: ctrl.signal });
    return true; // Got HTTP response → port is listening
  } catch (e) {
    return false; // Network error (connection refused) or timeout → server not alive
  }
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === 'tmwd-self-reload') {
    chrome.runtime.reload();
    return;
  }
  if (alarm.name === 'tmwd-ws-keepalive') {
    // Keepalive: ping to keep SW alive + detect dead connections
    const config = await loadBridgeConfig();
    if (!config.bridgeEnabled) {
      // 开关已关：停止保活，连接应已断开。
      return;
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify({ type: 'ping' })); } catch (_) {}
      scheduleKeepalive();
    } else {
      // Connection lost, switch to probe mode
      ws = null;
      scheduleProbe();
    }
  }
  if (alarm.name === 'tmwd-ws-probe') {
    const config = await loadBridgeConfig();
    if (!config.bridgeEnabled) return; // 开关已关：不探测、不重连。
    if (ws && ws.readyState <= 1) return; // Already connected/connecting
    if (await isServerAlive()) {
      console.log('[TMWD-WS] Server detected, connecting...');
      connectWS();
    } else {
      scheduleProbe(); // Server not up, keep probing
    }
  }
});

async function handleWsExec(data) {
  const tabId = data.tabId;
  console.log('[TMWD-WS] Exec request', data.id, 'on tab', tabId);
  ws.send(JSON.stringify({ type: 'ack', id: data.id }));
  if (!tabId) {
    ws.send(JSON.stringify({ type: 'error', id: data.id, error: 'No tabId provided' }));
    return;
  }
  // Use onCreated listener to reliably capture new tabs (avoids race condition with query-diff)
  const newTabIds = new Set();
  const onCreated = (tab) => { newTabIds.add(tab.id); };
  chrome.tabs.onCreated.addListener(onCreated);
  try {
    let res;
    try {
      const result = await chrome.scripting.executeScript({
        target: { tabId },
        world: 'MAIN',
        func: async (s) => await eval(s),
        args: [buildPageScript(data.code)]
      });
      res = result[0]?.result;
      if (res === null || res === undefined) {
        console.log('[TMWD-WS] executeScript returned null/undefined, treating as CSP issue');
        res = { ok: false, error: { name: 'Error', message: 'executeScript returned null (possible CSP or context issue)', stack: '' }, csp: true };
      }
    } catch (e) {
      console.log('[TMWD-WS] scripting.executeScript failed:', e.message);
      res = { ok: false, error: { name: e.name || 'Error', message: e.message || String(e), stack: e.stack || '' }, csp: true };
    }
    // CDP fallback for CSP-restricted pages
    if (res && !res.ok && res.csp) {
      console.log('[TMWD-WS] CDP fallback for tab', tabId);
      const wrappedCode = buildCdpScript(data.code);
      try {
        await chrome.debugger.attach({ tabId }, '1.3');
        const cdpRes = await chrome.debugger.sendCommand({ tabId }, 'Runtime.evaluate', {
          expression: wrappedCode, awaitPromise: true, returnByValue: true
        });
        await chrome.debugger.detach({ tabId });
        if (cdpRes.exceptionDetails) {
          const desc = cdpRes.exceptionDetails.exception?.description || 'CDP Error';
          res = { ok: false, error: { name: 'Error', message: desc, stack: desc } };
        } else {
          res = cdpRes.result.value;
        }
      } catch (cdpErr) {
        try { await chrome.debugger.detach({ tabId }); } catch (_) {}
        res = { ok: false, error: { name: 'Error', message: 'CDP fallback failed: ' + cdpErr.message, stack: '' } };
      }
    }
    // Grace period for async tab creation (e.g. link click with target=_blank)
    if (newTabIds.size === 0) await new Promise(r => setTimeout(r, 200));
    chrome.tabs.onCreated.removeListener(onCreated);
    // Get full info for captured new tabs
    const newTabs = [];
    for (const id of newTabIds) {
      try { const t = await chrome.tabs.get(id); newTabs.push({id: t.id, url: t.url, title: t.title}); } catch (_) {}
    }
    if (res?.ok) {
      ws.send(JSON.stringify({ type: 'result', id: data.id, result: res.data, newTabs }));
    } else {
      console.log(res);
      ws.send(JSON.stringify({ type: 'error', id: data.id, error: res?.error || 'Unknown error', newTabs }));
    }
  } catch (e) {
    ws.send(JSON.stringify({ type: 'error', id: data.id, error: { name: e.name || 'Error', message: e.message || String(e), stack: e.stack || '' } }));
  } finally {
    chrome.tabs.onCreated.removeListener(onCreated);
  }
}

async function connectWS() {
  if (connecting || (ws && ws.readyState <= 1)) return; // CONNECTING or OPEN
  await loadBridgeConfig();
  if (!bridgeConfig.bridgeEnabled) {
    // 开关关闭：不连接也不探测。
    connecting = false;
    return;
  }
  connecting = true;
  ws = null;
  console.log('[TMWD-WS] Connecting to', bridgeWsUrl);
  try {
    ws = new WebSocket(bridgeWsUrl);
  } catch (e) {
    console.error('[TMWD-WS] Constructor error:', e);
    ws = null;
    connecting = false;
    scheduleProbe();
    return;
  }
  ws.onopen = async () => {
    connecting = false;
    console.log('[TMWD-WS] Connected!');
    scheduleKeepalive(); // Keep SW alive while connected
    const tabs = (await chrome.tabs.query({})).filter(t => isScriptable(t.url));
    const msg = {
      type: 'ext_ready',
      tabs: tabs.map(t => ({ id: t.id, url: t.url, title: t.title }))
    };
    if (bridgeConfig.bridgeToken) msg.token = bridgeConfig.bridgeToken;
    ws.send(JSON.stringify(msg));
    console.log('[TMWD-WS] Sent ext_ready with', tabs.length, 'tabs');
  };
  ws.onmessage = async (event) => {
    try {
      const data = JSON.parse(event.data);
      // 网页侧对话回帧：转发给发起该对话的标签页。
      if (data && typeof data.type === 'string' && data.type.startsWith('chat_')) {
        forwardChatFrameToTab(data);
        return;
      }
      if (data.id && data.code) {
        let code = data.code;
        // If code is a JSON string representing an object, parse it
        if (typeof code === 'string') {
          try { const p = JSON.parse(code); if (p && typeof p === 'object') code = p; } catch (_) {}
        }
        if (typeof code === 'object' && code !== null && code.cmd) {
          // Custom protocol message → route to handleExtMessage
          if (code.tabId === undefined && data.tabId !== undefined) code.tabId = data.tabId;
          const res = await handleExtMessage(code, {});
          ws.send(JSON.stringify({ type: res.ok ? 'result' : 'error', id: data.id, result: res.data ?? res.results ?? res, error: res.error }));
        } else if (typeof code === 'string') {
          // Plain JS code
          await handleWsExec(data);
        } else if (typeof code === 'object' && code !== null) {
          // Object without cmd → legacy extension message
          const msg = code.tabId === undefined && data.tabId !== undefined ? { ...code, tabId: data.tabId } : code;
          const res = await handleExtMessage(msg, {});
          ws.send(JSON.stringify({ type: res.ok ? 'result' : 'error', id: data.id, result: res.data ?? res.results ?? res, error: res.error }));
        }
      }
    } catch (e) {
      console.error('[TMWD-WS] message parse error', e);
    }
  };
  ws.onclose = async () => {
    console.log('[TMWD-WS] Disconnected');
    connecting = false;
    ws = null;
    // 开关关闭后不再自动重连。
    await loadBridgeConfig();
    if (!bridgeConfig.bridgeEnabled) return;
    scheduleProbe();
  };
  ws.onerror = (e) => {
    console.error('[TMWD-WS] Error:', e);
    // onclose will fire after this, which triggers reconnect
  };
}

// Initial connect + wake-up hooks
connectWS();
chrome.runtime.onStartup.addListener(() => connectWS());
chrome.runtime.onInstalled.addListener(() => connectWS());

// Sync tab list on changes
async function sendTabsUpdate() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const tabs = (await chrome.tabs.query({})).filter(t => isScriptable(t.url) && !/streamlit/i.test(t.title));
  const msg = {
    type: 'tabs_update',
    tabs: tabs.map(t => ({ id: t.id, url: t.url, title: t.title }))
  };
  if (bridgeConfig.bridgeToken) msg.token = bridgeConfig.bridgeToken;
  ws.send(JSON.stringify(msg));
}
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === 'complete') {
    sendTabsUpdate();
    // 整页刷新后内容脚本会重新注入、横幅消失；若该标签页仍在监听，重新提示展示。
    const cap = getCapture(tabId);
    if (cap && cap.capturing) notifyCaptureBanner(tabId, 'show', cap.requests.size);
  }
});
chrome.tabs.onRemoved.addListener((tabId) => {
  // 标签页关闭：摘掉对该页的监听状态，避免内存泄漏与悬挂会话。
  const cap = getCapture(tabId);
  if (cap) {
    cap.capturing = false;
    cap.attached = false;
    cap.stoppedAt = Date.now();
    netCaptures.delete(String(tabId));
  }
  sendTabsUpdate();
});
chrome.tabs.onCreated.addListener(() => sendTabsUpdate());
