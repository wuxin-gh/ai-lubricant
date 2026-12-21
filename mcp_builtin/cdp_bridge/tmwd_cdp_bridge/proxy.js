// proxy.js — 浏览器出网代理引擎（类 SwitchyOmega 3 的 Profile 模型）。
//
// 独立于 CDP 桥接的业务逻辑：只负责 chrome.proxy 的配置/还原，不碰 WS 通道。
// 由 background.js importScripts 加载；命令经 handleExtMessage 的 proxy_* 分支进入。
//
// 为什么单独成文件：代理的 Profile 模型 + PAC 编译 + 租约/还原是一套自洽状态机，
// 混进 background.js 会让本已 1700+ 行的桥接逻辑更难维护。这里只依赖
// chrome.proxy / chrome.storage / chrome.alarms / chrome.webRequest 四个扩展 API
// （webRequest 仅观测请求失败，供「添加条件」的数据源，见下方监控段）。
//
// 安全边界：本引擎改的是整台浏览器的全局出网路径，必须可归属、可还原。
// appliedBy 只有 'user'（popup 手动）与 'admin'（管理端下发）两种——**没有 agent**：
// Agent 无权改出网路径（见 docs/browser-proxy-design.md §1）。

const PROXY_STORAGE_KEY = 'proxyEngine';
const PROXY_LEASE_DEFAULT_MS = 30 * 60 * 1000;      // 管理端未给 TTL 时的默认租约
const PROXY_LEASE_MAX_MS = 24 * 60 * 60 * 1000;     // 租约上限，防「永久占着」
const PROXY_LEASE_ALARM = 'tmwd-proxy-lease';
// 正则/通配 pattern 上限与字符白名单：PAC 脚本是扩展要执行的 JS，pattern 来自
// 服务端/用户输入，必须限制长度并拒绝可疑字符，绝不做字符串拼接插值。
const PROXY_PATTERN_MAX = 256;

// ── 状态：profiles 库 + 单一活跃态 ─────────────────────────────────────────
// 真相源在服务端（Phase 2 接入）；此处是扩展本地镜像，保证 SW 重启/离线时
// 仍能还原到一致状态。结构：
//   { profiles: [ProxyProfile], active: {activeProfileId, appliedBy, leaseExpiresAt, appliedAt} | null }
let proxyState = { profiles: [], active: null, deleted: [] };
let proxyStateLoaded = false;

function proxyDefaults() {
  return {
    id: '',
    name: '',
    type: 'direct',          // direct | system | fixed | pac | auto
    fixed: { scheme: 'http', host: '', port: 0, bypass: [] },
    pac: { url: '', data: '' },
    auto: { rules: [], defaultProfileId: '' },
    scope: 'regular',        // regular | incognito_session_only
  };
}

async function loadProxyState() {
  try {
    const stored = await chrome.storage.local.get([PROXY_STORAGE_KEY]);
    const s = stored[PROXY_STORAGE_KEY];
    if (s && typeof s === 'object') {
      proxyState = {
        profiles: Array.isArray(s.profiles) ? s.profiles.map(sanitizeProfile) : [],
        active: s.active && typeof s.active === 'object' ? s.active : null,
        // 删除墓碑：本地删了但还没同步到服务端的 id。同步成功后清空。
        deleted: Array.isArray(s.deleted) ? s.deleted.map(String) : [],
      };
    }
  } catch (_) { /* storage 不可用则用默认空态 */ }
  proxyStateLoaded = true;
  return proxyState;
}

async function saveProxyState() {
  try {
    await chrome.storage.local.set({ [PROXY_STORAGE_KEY]: proxyState });
  } catch (_) { /* 写入失败不致命：下次 load 会回落默认态 */ }
}

// ── Profile 规范化（白名单式，拒绝任何越界字段）────────────────────────────
function sanitizePattern(p) {
  const s = String(p || '');
  if (s.length > PROXY_PATTERN_MAX) return s.slice(0, PROXY_PATTERN_MAX);
  return s;
}

function sanitizeProfile(raw) {
  const d = proxyDefaults();
  const p = { ...d, ...(raw && typeof raw === 'object' ? raw : {}) };
  p.id = String(p.id || '').slice(0, 64);
  p.name = String(p.name || '').slice(0, 128);
  p.type = ['direct', 'system', 'fixed', 'pac', 'auto'].includes(p.type) ? p.type : 'direct';
  p.scope = p.scope === 'incognito_session_only' ? 'incognito_session_only' : 'regular';

  const f = p.fixed && typeof p.fixed === 'object' ? p.fixed : {};
  p.fixed = {
    scheme: ['http', 'https', 'socks4', 'socks5'].includes(f.scheme) ? f.scheme : 'http',
    host: String(f.host || '').slice(0, 255),
    port: Math.max(0, Math.min(65535, Number(f.port) || 0)),
    bypass: Array.isArray(f.bypass) ? f.bypass.map(x => String(x).slice(0, 255)) : [],
    // 代理认证（user/pass）：schema 先留着，实现见 §7 坑 5（需 webRequest）。
    auth: {
      username: String((f.auth && f.auth.username) || '').slice(0, 255),
      password: String((f.auth && f.auth.password) || ''),
    },
  };

  const pac = p.pac && typeof p.pac === 'object' ? p.pac : {};
  p.pac = { url: String(pac.url || '').slice(0, 2048), data: String(pac.data || '').slice(0, 65536) };

  const auto = p.auto && typeof p.auto === 'object' ? p.auto : {};
  const RULE_TYPES = ['hostWildcard', 'hostRegex', 'urlWildcard', 'urlRegex', 'keyword'];
  p.auto = {
    rules: Array.isArray(auto.rules) ? auto.rules.slice(0, 500).map((r) => ({
      condition: {
        type: RULE_TYPES.includes(r && r.condition && r.condition.type) ? r.condition.type : 'hostWildcard',
        pattern: sanitizePattern(r && r.condition && r.condition.pattern),
      },
      profileId: String((r && r.profileId) || ''),
    })) : [],
    defaultProfileId: String(auto.defaultProfileId || ''),
  };
  return p;
}

// ── bypass 注入：桥接 host 与本地恒直连，防「代理自己把自己代理了」 ─────────
// 实测：Chrome 对 loopback 目标永不代理，故 <local>/127.0.0.1 是兜底；桥接若是
// 远程域名（ws://host/...）必须显式进 bypassList，否则 Profile 一设就可能把桥接
// WS 也塞进代理，Clash 规则一变就断桥（见 §7 坑 1）。
function bridgeHostFromUrl(url) {
  try {
    const u = new URL(String(url || ''));
    return u.hostname || '';
  } catch (_) { return ''; }
}

function effectiveBypass(profile) {
  const set = new Set(['<local>', '127.0.0.1', 'localhost']);
  for (const b of (profile.fixed && profile.fixed.bypass) || []) if (b) set.add(b);
  const host = bridgeHostFromUrl(typeof bridgeWsUrl !== 'undefined' ? bridgeWsUrl : '');
  if (host) set.add(host);
  return [...set];
}

// ── 编译：ProxyProfile → chrome.proxy 的 ProxyConfig ───────────────────────
function schemeToPac(scheme) {
  if (scheme === 'socks5') return 'SOCKS5';
  if (scheme === 'socks4') return 'SOCKS';
  return 'PROXY'; // http/https 都是 HTTP 代理
}

// 单个 Profile 在 PAC 里的指令（auto 规则命中后 return 什么）。
function profileDirective(profile) {
  if (!profile) return 'DIRECT';
  if (profile.type === 'fixed' && profile.fixed.host && profile.fixed.port) {
    return `${schemeToPac(profile.fixed.scheme)} ${profile.fixed.host}:${profile.fixed.port}`;
  }
  // direct / system / 不完整的 fixed / pac：PAC 里表达为 DIRECT（system 语义在
  // PAC 中不可达——PAC 本身就是要显式决策，system 由 mode:'system' 承载）。
  return 'DIRECT';
}

// 生成 FindProxyForURL 的源码。所有 pattern 一律 JSON.stringify 注入（防注入），
// 规则表先算出「profileId → 指令」再内联为常量。
function compileAutoPac(profile, profilesById, bypassHosts) {
  const direct = profileDirective(profilesById.get(profile.auto.defaultProfileId));
  const lines = [];
  lines.push('function FindProxyForURL(url, host) {');
  // 桥接/本地 host 恒直连（防自环）。
  if (bypassHosts.length) {
    const list = JSON.stringify(bypassHosts);
    lines.push(`  var BYPASS = ${list};`);
    lines.push('  for (var i = 0; i < BYPASS.length; i++) {');
    lines.push('    if (host === BYPASS[i] || host === "www." + BYPASS[i]) return "DIRECT";');
    lines.push('  }');
    lines.push('  if (isPlainHostName(host) || host === "127.0.0.1" || host === "localhost") return "DIRECT";');
  }
  lines.push(`  var DEFAULT = ${JSON.stringify(direct)};`);
  for (const rule of profile.auto.rules) {
    const t = rule.condition.type;
    const pat = JSON.stringify(rule.condition.pattern);
    const directive = JSON.stringify(profileDirective(profilesById.get(rule.profileId)));
    let cond;
    if (t === 'hostWildcard') cond = `hostWild(host, ${pat})`;
    else if (t === 'urlWildcard') cond = `shExpMatch(url, ${pat})`;
    else if (t === 'keyword') cond = `url.indexOf(${pat}) >= 0`;
    else if (t === 'hostRegex') cond = `safeRe(${pat}).test(host)`;
    else cond = `safeRe(${pat}).test(url)`; // urlRegex
    lines.push(`  if (${cond}) return ${directive};`);
  }
  lines.push('  return DEFAULT;');
  lines.push('}');
  // safeRe：带 try/catch 的正则构造，非法 pattern 退化为永不匹配，避免整个 PAC
  // 抛异常导致所有请求 DIRECT。
  // hostWild：域名通配。**关键**——SwitchyOmega/ZeroOmega 的 '*.example.com' 语义是
  // 「example.com 及其所有子域」，而 PAC 的 shExpMatch 里 '*' 不会补点，故
  // shExpMatch('github.com','*.github.com') === false，裸域会漏匹配、回落到默认直连
  // （实测症状：导入备份后「选了模式却没走代理」）。这里对 '*.x' 形态显式补裸域等值。
  const prelude = [
    'function safeRe(p) { try { return new RegExp(p); } catch (e) { return /$^/; } }',
    'function hostWild(h, p) {',
    '  if (p.length > 2 && p.charCodeAt(0) === 42 && p.charCodeAt(1) === 46 && p.indexOf("*", 2) < 0) {',
    '    return shExpMatch(h, p) || h === p.slice(2);',
    '  }',
    '  return shExpMatch(h, p);',
    '}',
  ].join('\n');
  return prelude + '\n' + lines.join('\n');
}

// ── 匹配预览（代理窗口「匹配测试」）────────────────────────────────────────
// 给定 URL 静态推演 auto Profile：命中哪条规则、最终走什么。
// shExpMatch/hostWild/safeRe 的实现抽到 proxy_match.js（background importScripts
// 与 proxy_window 页面共用），保证「匹配测试的推演」与「真实 PAC 的判定」同一份
// 语义，不会漂移。
function proxyPacPreview(profile, allProfiles, rawUrl) {
  if (!profile || profile.type !== 'auto') return { ok: false, error: '仅自动切换 Profile 支持匹配预览' };
  let u;
  try { u = new URL(String(rawUrl || '')); } catch (_) { return { ok: false, error: 'URL 无法解析' }; }
  const host = String(u.hostname || '').replace(/^\[|\]$/g, '').toLowerCase();
  const fullUrl = String(rawUrl);
  const byId = new Map((allProfiles || []).map(p => [p.id, p]));
  const directiveOf = (id) => profileDirective(byId.get(id) || null);
  // 与 PAC 前置的防自环 bypass 一致：桥接 host /（有桥接 host 时）无点主机名与
  // 本地回环恒直连——同分支同顺序，保证预览与真实 PAC 同判。
  const bh = bridgeHostFromUrl(typeof bridgeWsUrl !== 'undefined' ? bridgeWsUrl : '');
  if (bh) {
    if (host === bh || host === 'www.' + bh) {
      return { ok: true, host, bypass: true, hit: false, result: 'DIRECT', targetName: '', reason: '防自环 bypass：桥接地址恒直连' };
    }
    if (host.indexOf('.') < 0 || host === '127.0.0.1' || host === 'localhost') {
      return { ok: true, host, bypass: true, hit: false, result: 'DIRECT', targetName: '', reason: '防自环 bypass：本地/无点主机名恒直连' };
    }
  }
  const rules = (profile.auto && profile.auto.rules) || [];
  for (let i = 0; i < rules.length; i++) {
    const r = rules[i] || {};
    const t = (r.condition && r.condition.type) || '';
    const pat = String((r.condition && r.condition.pattern) || '');
    let hit = false;
    if (t === 'hostWildcard') hit = proxyHostWild(host, pat);
    else if (t === 'urlWildcard') hit = proxyShExpMatch(fullUrl, pat);
    else if (t === 'keyword') hit = pat !== '' && fullUrl.indexOf(pat) >= 0;
    else if (t === 'hostRegex') hit = proxySafeReTest(pat, host);
    else if (t === 'urlRegex') hit = proxySafeReTest(pat, fullUrl);
    if (hit) {
      const target = byId.get(r.profileId) || null;
      // fixed 缺 host/port 会被 profileDirective 编成 DIRECT：规则命中却静默直连，
      // 这是「配了规则却不走代理」最常见的真因，预览必须明说而不是只报 DIRECT。
      const dead = !!(target && target.type === 'fixed' && (!target.fixed.host || !target.fixed.port));
      return {
        ok: true, host, hit: true, ruleIndex: i,
        condition: { type: t, pattern: pat },
        targetName: target ? (target.name || target.id) : '',
        deadTarget: dead,
        result: directiveOf(r.profileId),
      };
    }
  }
  const defId = String((profile.auto && profile.auto.defaultProfileId) || '');
  const def = byId.get(defId) || null;
  return {
    ok: true, host, hit: false, ruleIndex: -1, condition: null,
    targetName: def ? (def.name || def.id) : '',
    result: directiveOf(defId),
  };
}
// 把 Profile 编译成 chrome.proxy 的 value。失败抛 Error（调用方转成错误回帧）。
function compileProfile(profile, allProfiles) {
  const bypass = effectiveBypass(profile);
  if (profile.type === 'direct') return { mode: 'direct' };
  if (profile.type === 'system') return { mode: 'system' };
  if (profile.type === 'fixed') {
    if (!profile.fixed.host || !profile.fixed.port) throw new Error('fixed 代理缺少 host/port');
    return {
      mode: 'fixed_servers',
      rules: {
        singleProxy: { scheme: profile.fixed.scheme, host: profile.fixed.host, port: profile.fixed.port },
        bypassList: bypass,
      },
    };
  }
  if (profile.type === 'pac') {
    if (profile.pac.data) return { mode: 'pac_script', pacScript: { data: profile.pac.data } };
    if (profile.pac.url) return { mode: 'pac_script', pacScript: { url: profile.pac.url } };
    throw new Error('pac 代理缺少 url/data');
  }
  if (profile.type === 'auto') {
    const byId = new Map((allProfiles || []).map(p => [p.id, p]));
    const bridgeHosts = [];
    const bh = bridgeHostFromUrl(typeof bridgeWsUrl !== 'undefined' ? bridgeWsUrl : '');
    if (bh) bridgeHosts.push(bh);
    const data = compileAutoPac(profile, byId, bridgeHosts);
    return { mode: 'pac_script', pacScript: { data } };
  }
  throw new Error('未知 Profile 类型: ' + profile.type);
}

// ── 应用 / 还原 ────────────────────────────────────────────────────────────
function findProfile(id) {
  return proxyState.profiles.find(p => p.id === id) || null;
}

// 应用某 Profile。appliedBy ∈ {'user','admin'}（无 agent）。leaseMs 仅对 admin 有意义。
async function applyProfile(profileId, { appliedBy = 'user', leaseMs, force = false } = {}) {
  if (!proxyStateLoaded) await loadProxyState();
  const profile = findProfile(profileId);
  if (!profile) throw new Error('Profile 不存在: ' + profileId);

  // 用户手动态（user）优先级最高：admin 不得覆盖，除非显式 force。
  const cur = proxyState.active;
  if (cur && cur.appliedBy === 'user' && appliedBy === 'admin' && !force) {
    throw new Error('当前为用户手动设置，管理端不得覆盖（需 force）');
  }

  const value = compileProfile(profile, proxyState.profiles);
  const scope = profile.scope === 'incognito_session_only' ? 'incognito_session_only' : 'regular';
  await chrome.proxy.settings.set({ value, scope });

  let leaseExpiresAt = 0;
  if (appliedBy === 'admin') {
    const ttl = Math.min(Math.max(Number(leaseMs) || PROXY_LEASE_DEFAULT_MS, 1000), PROXY_LEASE_MAX_MS);
    leaseExpiresAt = Date.now() + ttl;
  }
  proxyState.active = {
    activeProfileId: profile.id,
    appliedBy,
    scope,
    leaseExpiresAt,
    appliedAt: Date.now(),
  };
  await saveProxyState();
  await scheduleLease(leaseExpiresAt);
  return proxyState.active;
}

// 内建项应用（ZeroOmega 风格）：direct / system 不是库里的 Profile，是虚拟内建。
// 用一个内部 id（__direct / __system）标记活跃态，状态回读时据此还原显示名。
const BUILTIN_PROFILES = {
  __direct: { id: '__direct', name: '直接连接', type: 'direct', scope: 'regular' },
  __system: { id: '__system', name: '系统代理', type: 'system', scope: 'regular' },
};

async function applyBuiltin(builtinId, { appliedBy = 'user', leaseMs, force = false } = {}) {
  const profile = BUILTIN_PROFILES[builtinId];
  if (!profile) throw new Error('未知内建代理类型: ' + builtinId);
  if (!proxyStateLoaded) await loadProxyState();
  const cur = proxyState.active;
  if (cur && cur.appliedBy === 'user' && appliedBy === 'admin' && !force) {
    throw new Error('当前为用户手动设置，管理端不得覆盖（需 force）');
  }
  const value = compileProfile(profile, proxyState.profiles);
  await chrome.proxy.settings.set({ value, scope: 'regular' });
  let leaseExpiresAt = 0;
  if (appliedBy === 'admin') {
    const ttl = Math.min(Math.max(Number(leaseMs) || PROXY_LEASE_DEFAULT_MS, 1000), PROXY_LEASE_MAX_MS);
    leaseExpiresAt = Date.now() + ttl;
  }
  proxyState.active = {
    activeProfileId: profile.id,
    appliedBy,
    scope: 'regular',
    leaseExpiresAt,
    appliedAt: Date.now(),
  };
  await saveProxyState();
  await scheduleLease(leaseExpiresAt);
  return proxyState.active;
}

async function scheduleLease(leaseExpiresAt) {
  try {
    await chrome.alarms.clear(PROXY_LEASE_ALARM);
    if (leaseExpiresAt > Date.now()) {
      await chrome.alarms.create(PROXY_LEASE_ALARM, { when: leaseExpiresAt });
    }
  } catch (_) { /* alarms 不可用：租约到期的兜底由 SW 唤醒时的 reconcile 处理 */ }
}

// 还原：清掉本扩展设的代理配置，回到浏览器原有状态。
async function restoreProxy(reason = 'manual') {
  if (!proxyStateLoaded) await loadProxyState();
  const scope = (proxyState.active && proxyState.active.scope) || 'regular';
  try {
    await chrome.proxy.settings.clear({ scope });
  } catch (_) { /* 已清/不可用：继续把本地态清干净 */ }
  proxyState.active = null;
  await saveProxyState();
  try { await chrome.alarms.clear(PROXY_LEASE_ALARM); } catch (_) {}
  return { restored: true, reason };
}

async function getProxyStatus() {
  if (!proxyStateLoaded) await loadProxyState();
  let levelOfControl = '';
  try {
    const got = await chrome.proxy.settings.get({ incognito: false });
    levelOfControl = got.levelOfControl || '';
  } catch (_) {}
  const active = proxyState.active;
  // 活跃项可能是内建（__direct/__system），不在 Profile 库里。
  const profile = active ? (findProfile(active.activeProfileId) || BUILTIN_PROFILES[active.activeProfileId] || null) : null;
  const applied = Boolean(active && levelOfControl === 'controlled_by_this_extension');
  // 冲突：本地记着活跃态但控制权不在本扩展手里——多为另一个代理扩展（原版
  // SwitchyOmega/ZeroOmega）或系统/策略抢占。chrome.proxy 只有一个控制者，此时
  // 我们设的值不生效；必须把 conflict 带给 UI 明示，否则看起来就是「选了没生效」。
  const conflict = Boolean(active && !applied && levelOfControl && levelOfControl !== 'controllable_by_this_extension');
  return {
    applied,
    conflict,
    levelOfControl,
    activeProfileId: active ? active.activeProfileId : '',
    activeName: profile ? profile.name : '',
    activeType: profile ? profile.type : '',
    appliedBy: active ? active.appliedBy : '',
    leaseExpiresAt: active ? active.leaseExpiresAt : 0,
    leaseRemainingMs: active && active.leaseExpiresAt ? Math.max(0, active.leaseExpiresAt - Date.now()) : 0,
  };
}

// ── SW 启动对账 ────────────────────────────────────────────────────────────
// MV3 SW 会被随时杀死、内存态全丢；chrome.proxy 的设置在扩展存活期内是浏览器级
// 持久的，但 SW 重启后我们不知道是否还生效。这里读本地镜像：有活跃态就重放一遍
// （幂等），并重排租约 alarm；租约已过期则直接还原。
async function reconcileProxyOnStartup() {
  await loadProxyState();
  const active = proxyState.active;
  if (!active) return;
  if (active.leaseExpiresAt && active.leaseExpiresAt <= Date.now()) {
    await restoreProxy('lease_expired_on_startup');
    return;
  }
  const profile = findProfile(active.activeProfileId) || BUILTIN_PROFILES[active.activeProfileId];
  if (!profile) { await restoreProxy('profile_missing'); return; }
  try {
    const value = compileProfile(profile, proxyState.profiles);
    await chrome.proxy.settings.set({ value, scope: active.scope || 'regular' });
    await scheduleLease(active.leaseExpiresAt);
  } catch (_) { await restoreProxy('reconcile_failed'); }
}

// 租约到期 alarm 回调（background.js 里注册）。
async function onProxyLeaseAlarm(alarm) {
  if (!alarm || alarm.name !== PROXY_LEASE_ALARM) return false;
  if (!proxyStateLoaded) await loadProxyState();
  const active = proxyState.active;
  if (active && active.leaseExpiresAt && active.leaseExpiresAt <= Date.now()) {
    await restoreProxy('lease_expired');
  }
  return true;
}

// 服务端下发的代理控制帧（经控制通道 /session 到达，data.type === 'proxy_ctl'）。
// action ∈ {activate, restore, sync_profiles}。执行后经代理通道上报 proxy_status。
// 真相源在服务端 Profile 库：activate/sync_profiles 会带完整 Profile 定义，
// 扩展本地镜像 upsert 后按 id 应用，保证「服务端存什么、浏览器生效什么」。
async function handleProxyControl(data) {
  const action = String(data.action || '');
  const profiles = Array.isArray(data.profiles) ? data.profiles.map(sanitizeProfile) : null;
  if (action === 'sync_profiles' && profiles) {
    // 全量覆盖本地镜像（服务端是真相源）：删掉本地有、服务端没有的；服务端有的整组替换。
    const serverIds = new Set(profiles.filter(p => p.id).map(p => p.id));
    proxyState.profiles = profiles.filter(p => p.id);
    // 删除墓碑：服务端既然还在（或已删除），同步回来后清掉与本次全量对齐的墓碑，
    // 避免下次上行又把服务端同步下来的配置误删掉。
    if (Array.isArray(proxyState.deleted)) {
      proxyState.deleted = proxyState.deleted.filter(d => !serverIds.has(d));
    }
    // 若当前活跃 Profile 被同步删掉（服务端已删），则还原出网路径，别留悬空引用。
    if (proxyState.active && proxyState.active.activeProfileId && !serverIds.has(proxyState.active.activeProfileId)) {
      await restoreProxy('profile_removed_by_sync');
    } else {
      // 服务端覆盖了当前生效 Profile 的定义：重放 PAC，否则浏览器还跑着被覆盖
      // 前的旧规则（与服务端「存什么生效什么」的口径一致）。与 proxy_save 同契约。
      const p = proxyState.active ? findProfile(proxyState.active.activeProfileId) : null;
      if (p) {
        try {
          await chrome.proxy.settings.set({ value: compileProfile(p, proxyState.profiles), scope: proxyState.active.scope || 'regular' });
        } catch (_) { /* 重放失败交给 reconcile/状态上报兜底 */ }
      }
    }
    await saveProxyState();
    await reportProxyStatus();
    return;
  }
  if (profiles && profiles.length && action !== 'sync_profiles') {
    // upsert 进本地镜像（activate 带单条）
    for (const p of profiles) {
      if (!p.id) continue;
      const idx = proxyState.profiles.findIndex(x => x.id === p.id);
      if (idx >= 0) proxyState.profiles[idx] = p; else proxyState.profiles.push(p);
    }
    await saveProxyState();
  }
  if (action === 'activate') {
    const profileId = String(data.profileId || '');
    const leaseMs = Number(data.leaseMs) || 0;
    try {
      await applyProfile(profileId, { appliedBy: 'admin', leaseMs, force: data.force === true });
    } catch (e) {
      console.warn('[proxy] activate failed:', e.message || e);
    }
  } else if (action === 'restore') {
    await restoreProxy('server');
  } else {
    return;
  }
  await reportProxyStatus();
}

// 把本地 Profile 全量推上服务端（双向同步的上行）。断连时静默：下次连上会补推。
// deleted 是删除墓碑（本地删了、服务端还没同步的 id），ack 后清空。
async function syncLocalToServer() {
  await loadProxyState();
  const profiles = proxyState.profiles.filter(p => p.id);
  const deleted = Array.isArray(proxyState.deleted) ? proxyState.deleted : [];
  const reqId = 'sync_' + Math.random().toString(36).slice(2, 10);
  const frame = { type: 'proxy_sync', reqId, profiles, deleted, protocol: 2 };
  if (typeof proxySendFrame === 'function') {
    proxySendFrame(frame);
  }
  return reqId;
}

// 服务端 ack：确认已接受 → 清空删除墓碑（否则下次同步会重复删）。
async function onProxySyncAck(data) {
  if (!data || data.ok === false) return;
  await loadProxyState();
  if (Array.isArray(proxyState.deleted) && proxyState.deleted.length) {
    proxyState.deleted = [];
    await saveProxyState();
  }
}

// 「从另一个浏览器导入」第一步的等待方：reqId → resolve(browsers)。
const _proxySourcesWaiters = new Map();

// 拉同 owner 域内的浏览器列表 + 各自 Profile。8s 超时 → 返回空（导入可退回本地文件）。
async function requestProxySources(timeoutMs = 8000) {
  const reqId = 'src_' + Math.random().toString(36).slice(2, 10);
  return new Promise((resolve) => {
    if (typeof proxySendFrame !== 'function' || !proxySendFrame({
      type: 'proxy_sources_request', reqId, protocol: 2,
    })) {
      resolve([]);
      return;
    }
    const timer = setTimeout(() => {
      _proxySourcesWaiters.delete(reqId);
      resolve([]);
    }, timeoutMs);
    _proxySourcesWaiters.set(reqId, (browsers) => {
      clearTimeout(timer);
      resolve(browsers);
    });
  });
}

// 把当前生效态经代理通道上报给服务端。无连接则 no-op。
async function reportProxyStatus() {
  const status = await getProxyStatus();
  const frame = { type: 'proxy_status', status };
  if (typeof proxySendFrame === 'function') {
    proxySendFrame(frame);
  }
}

// ── 代理通道 WS（/ws/proxy，数据面）────────────────────────────────────────
// 独立于控制通道 connectWS：自己的 epoch、重连退避、keepalive alarm。
// 只用一条文本帧 socket 承载 proxy_status 上报 + 后续 proxy_chunk 数据帧。
// 关键：不能复用 socketEpoch / connecting / authenticated 这些控制通道状态，
// 否则代理重连会误判控制通道的连接失效。
let proxyWs = null;
let proxyConnecting = false;
let proxyAuthenticated = false;
let proxyEpoch = 0;
let proxyUrl = '';
const PROXY_KEEPALIVE_ALARM = 'tmwd-proxy-keepalive';
const PROXY_KEEPALIVE_MS = 0.4 * 60 * 1000;  // ~24s，与控制通道同频
const PROXY_RECONNECT_MS = 30000;

// 从控制通道 bridgeUrl 派生代理通道 URL：同 host、路径换 /ws/proxy。
function deriveProxyUrl(bridgeUrl) {
  try {
    const u = new URL(String(bridgeUrl || ''));
    const path = u.pathname.replace(/\/session$/, '/ws/proxy');
    u.pathname = path;
    return u.toString();
  } catch (_) {
    return String(bridgeUrl || '').replace(/\/session$/, '/ws/proxy');
  }
}

function proxySendFrame(frame) {
  if (!proxyWs || proxyWs.readyState !== WebSocket.OPEN || !proxyAuthenticated) return false;
  try { proxyWs.send(JSON.stringify(frame)); return true; } catch (_) { return false; }
}

async function connectProxyWS() {
  if (proxyConnecting || (proxyWs && proxyWs.readyState <= 1)) return;
  await loadBridgeConfig();
  if (!bridgeConfig.bridgeEnabled || !bridgeConfig.clientToken) { proxyConnecting = false; return; }
  proxyConnecting = true;
  const epoch = ++proxyEpoch;
  proxyUrl = deriveProxyUrl(bridgeConfig.bridgeUrl);
  let socket;
  try {
    socket = new WebSocket(proxyUrl);
    proxyWs = socket;
  } catch (_) {
    proxyWs = null;
    proxyConnecting = false;
    scheduleProxyKeepalive(PROXY_RECONNECT_MS);
    return;
  }
  const isCurrent = () => proxyWs === socket && proxyEpoch === epoch;
  socket.onopen = () => {
    if (!isCurrent()) { try { socket.close(); } catch (_) {} return; }
    socket.send(JSON.stringify({ type: 'auth', protocol: 2, token: bridgeConfig.clientToken }));
  };
  socket.onmessage = async (event) => {
    if (!isCurrent()) return;
    try {
      const data = JSON.parse(event.data);
      if (data && data.type === 'auth_ok' && data.protocol === 2) {
        proxyAuthenticated = true;
        proxyConnecting = false;
        scheduleProxyKeepalive(PROXY_KEEPALIVE_MS);
        await reportProxyStatus();  // 连上立刻上报一次当前生效态
        void syncLocalToServer();   // 连上补推本地全量（离线期间的编辑在此落库）
        return;
      }
      if (data && data.type === 'auth_error') {
        proxyAuthenticated = false;
        proxyConnecting = false;
        // 代理通道 auth 失败不弹 already_connected 退避那套（控制通道专属）；
        // 简单退避后重试，失败只影响出口不影响对话。
        scheduleProxyKeepalive(PROXY_RECONNECT_MS);
        return;
      }
      // 服务端下发的代理控制帧（activate/restore/sync_profiles）走代理通道。
      if (data && data.type === 'proxy_ctl') {
        await handleProxyControl(data);
        return;
      }
      // 同步 ack：服务端确认接受 → 清空删除墓碑。
      if (data && data.type === 'proxy_sync_ack') {
        await onProxySyncAck(data);
        return;
      }
      // 「从另一个浏览器导入」的 sources 回帧：唤醒等待方。
      if (data && data.type === 'proxy_sources') {
        const waiter = _proxySourcesWaiters.get(String(data.reqId || ''));
        if (waiter) {
          _proxySourcesWaiters.delete(String(data.reqId || ''));
          waiter(data.browsers || []);
        }
        return;
      }
      // 数据面：服务端要求经这台浏览器出网。
      if (data && data.type === 'proxy_request') {
        void handleProxyRequest(data);
        return;
      }
      if (data && data.type === 'proxy_cancel') {
        handleProxyCancel(data);
        return;
      }
      // 服务端下发（如未来 proxy_result 确认）：Phase 1 无数据面，忽略。
    } catch (_) { /* ignore malformed */ }
  };
  socket.onclose = () => {
    if (!isCurrent()) return;
    proxyAuthenticated = false;
    proxyConnecting = false;
    if (proxyWs === socket) proxyWs = null;
    scheduleProxyKeepalive(PROXY_RECONNECT_MS);
  };
  socket.onerror = () => { /* onclose 兜底 */ };
}

function scheduleProxyKeepalive(delayMs) {
  try { chrome.alarms.create(PROXY_KEEPALIVE_ALARM, { delayInMinutes: delayMs / 60000 }); } catch (_) {}
}

// 配置变更（URL/token）后重连：作废旧 socket 的回调（proxyEpoch++），关旧连接，
// 按新配置重连。与控制通道 socketEpoch 互不干扰。
async function resetProxyConn() {
  const old = proxyWs;
  proxyWs = null;
  proxyEpoch++;
  proxyAuthenticated = false;
  proxyConnecting = false;
  try { if (old) old.close(); } catch (_) {}
  try { await chrome.alarms.clear(PROXY_KEEPALIVE_ALARM); } catch (_) {}
  if (bridgeConfig.bridgeEnabled && bridgeConfig.clientToken) await connectProxyWS();
}

// 代理 keepalive：连上时发 ping 续命并触发重连；未连时按退避重试。
async function onProxyKeepalive() {
  if (proxyWs && proxyWs.readyState === WebSocket.OPEN && proxyAuthenticated) {
    try { proxyWs.send(JSON.stringify({ type: 'ping' })); } catch (_) {}
    scheduleProxyKeepalive(PROXY_KEEPALIVE_MS);
    return;
  }
  // 未连/半开：重试连接
  await connectProxyWS();
}

// ── 数据面（出口请求：服务端 → 扩展 fetch → 流式回传）──────────────────────
// Phase 3：浏览器当代理节点。proxy_request 帧到达后扩展 fetch 并流式回传。
// chunk 用二进制帧（实测 5x 快于 base64+JSON）；自定义小帧头带 proxyId 关联。
//   帧格式：[1 字节 idLen][proxyId UTF-8][chunk bytes]
// 控制帧（proxy_head/proxy_end/proxy_error）仍走 JSON 文本帧。
const _PROXY_ABORTS = new Map();  // proxyId → AbortController

function base64ToBytes(b64) {
  const s = String(b64 || '');
  const bin = atob(s);
  const u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  return u8;
}

function headersToList(h) {
  const list = [];
  if (!h || !h.forEach) return list;
  h.forEach((v, k) => list.push([k, v]));
  return list;
}

function sendProxyBinaryChunk(proxyId, bytes) {
  if (!proxyWs || proxyWs.readyState !== WebSocket.OPEN || !proxyAuthenticated) return false;
  const idBytes = new TextEncoder().encode(proxyId);
  if (idBytes.length > 255 || idBytes.length === 0) return false;
  const out = new Uint8Array(1 + idBytes.length + bytes.length);
  out[0] = idBytes.length;
  out.set(idBytes, 1);
  out.set(bytes, 1 + idBytes.length);
  try { proxyWs.send(out.buffer); return true; } catch (_) { return false; }
}

async function handleProxyRequest(data) {
  const proxyId = String(data.proxyId || '');
  if (!proxyId) return;
  const ctrl = new AbortController();
  _PROXY_ABORTS.set(proxyId, ctrl);
  const timeoutMs = Number(data.timeoutMs) || 60000;
  const timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, timeoutMs);
  try {
    const init = {
      method: String(data.method || 'GET'),
      headers: data.headers || {},
      cache: 'no-store',
      credentials: data.credentials === 'include' ? 'include' : 'omit',
      redirect: 'follow',
      signal: ctrl.signal,
    };
    const bodyB64 = String(data.bodyB64 || '');
    if (bodyB64 && init.method !== 'GET' && init.method !== 'HEAD') {
      init.body = base64ToBytes(bodyB64);
    }
    const resp = await fetch(String(data.url || ''), init);
    proxySendFrame({
      type: 'proxy_head', proxyId,
      status: resp.status,
      headers: headersToList(resp.headers),
    });
    // 流式回传 body：reader.read() 循环，每块走二进制帧。
    if (resp.body && resp.body.getReader) {
      const reader = resp.body.getReader();
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value && value.length) sendProxyBinaryChunk(proxyId, value);
      }
    } else {
      // 没有 body 流（某些响应）：一次读全，二进制回传。
      const buf = new Uint8Array(await resp.arrayBuffer());
      if (buf.length) sendProxyBinaryChunk(proxyId, buf);
    }
    proxySendFrame({ type: 'proxy_end', proxyId });
  } catch (e) {
    proxySendFrame({
      type: 'proxy_error', proxyId,
      code: ctrl.signal.aborted ? 'timeout' : 'fetch_failed',
      message: String((e && e.message) || e).slice(0, 300),
    });
  } finally {
    clearTimeout(timer);
    _PROXY_ABORTS.delete(proxyId);
  }
}

function handleProxyCancel(data) {
  const ctrl = _PROXY_ABORTS.get(String(data.proxyId || ''));
  if (ctrl) { try { ctrl.abort(); } catch (_) {} }
}

// ── SwitchyOmega / ZeroOmega 备份导入 ──────────────────────────────────────
// 只做「能读多少算多少」，不承诺完整映射（见 docs/browser-proxy-design.md §10.3）。
//
// 两种形状都要吃：
//  A. 扁平格式（SwitchyOmega/ZeroOmega 实际导出的 .bak）：顶层键即 Profile，
//     '+' 前缀的是配置（{ profileType:'FixedProfile'|'SwitchProfile'|..., name }），
//     '-' 前缀的是设置项，schemaVersion 是数字——都不是 Profile，跳过。
//     规则用 profileName 引用裸名（如 'proxy'），'direct'/'system' 是内建伪配置，
//     备份里通常不存在 → 解析不到 id，编译时回落 DIRECT（正确语义）。
//  B. 包装格式（我们的历史契约/测试夹具）：{ profiles: { name: {type: ...} } }。
// 内部用 id，导入时按 name 建 name→id 映射。
function extractOmegaProfiles(backup) {
  if (backup && backup.profiles && typeof backup.profiles === 'object') return backup.profiles;
  const out = {};
  if (backup && typeof backup === 'object') {
    for (const [k, v] of Object.entries(backup)) {
      // 只认 '+' 前缀且带类型字段的对象；去掉前缀，用裸名作 key（与 profileName 引用一致）。
      if (k.charCodeAt(0) === 43 /* '+' */ && v && typeof v === 'object' && (v.profileType || v.type)) {
        out[k.slice(1)] = v;
      }
    }
  }
  return out;
}

function importSwitchyOmegaBackup(backup) {
  const profiles = extractOmegaProfiles(backup);
  if (!profiles || !Object.keys(profiles).length) throw new Error('不是有效的 SwitchyOmega 备份（缺 profiles）');

  const COND = {
    HostWildcardCondition: 'hostWildcard',
    HostRegexCondition: 'hostRegex',
    UrlWildcardCondition: 'urlWildcard',
    UrlRegexCondition: 'urlRegex',
    KeywordCondition: 'keyword',
  };
  // name → 新 id（唯一化，避免与既有/同名冲突）。
  const nameToId = new Map();
  const used = new Set(proxyState.profiles.map(p => p.id));
  for (const name of Object.keys(profiles)) {
    const base = ('so_' + String(name).replace(/[^A-Za-z0-9_-]/g, '_')).slice(0, 48) || 'so_profile';
    let id = base, n = 1;
    while (used.has(id)) id = base + '_' + (n++);
    used.add(id);
    nameToId.set(name, id);
  }

  const out = [];
  for (const [name, p] of Object.entries(profiles)) {
    if (!p || typeof p !== 'object') continue;
    const id = nameToId.get(name);
    const t = p.profileType || p.type;  // 扁平格式用 profileType，包装格式用 type
    const prof = { id, name: String(p.name || name).slice(0, 128), type: 'direct', scope: 'regular' };
    if (t === 'FixedProfile') {
      const fp = p.fallbackProxy || {};
      prof.type = 'fixed';
      prof.fixed = {
        scheme: ['http', 'https', 'socks4', 'socks5'].includes(fp.scheme) ? fp.scheme : 'http',
        host: String(fp.host || ''),
        port: Number(fp.port) || 0,
        bypass: (p.bypassList || []).map(b => (typeof b === 'string' ? b : (b && b.pattern) || '')).filter(Boolean),
      };
    } else if (t === 'SystemProfile') {
      prof.type = 'system';
    } else if (t === 'PacProfile') {
      prof.type = 'pac';
      prof.pac = { url: String(p.pacUrl || ''), data: String(p.pacScript || '') };
    } else if (t === 'SwitchProfile') {
      prof.type = 'auto';
      prof.auto = {
        rules: (p.rules || []).map(r => ({
          condition: {
            type: COND[(r.condition && r.condition.conditionType)] || 'hostWildcard',
            pattern: String((r.condition && r.condition.pattern) || ''),
          },
          profileId: nameToId.get(r.profileName) || '',
        })).filter(r => r.condition.pattern),
        defaultProfileId: nameToId.get(p.defaultProfileName) || '',
      };
    } else {
      prof.type = 'direct';  // DirectProfile 及未知类型
    }
    out.push(sanitizeProfile(prof));
  }
  return out;
}

// ── 请求失败监控（「添加条件」的数据源，ZeroOmega WebRequestMonitor 同款）────
// 参考 ZeroOmega omega-target-chromium-extension/src/module/web_request_monitor.coffee：
// 用 chrome.webRequest 观测（非 debugger、不刷新页面、无调试横幅），按 tab 记录
// 当前页面视图里「网络不通」的请求，按域名通配聚合，供弹层勾选后一键写成规则。
// 与 ZeroOmega 的两处差异（都是 MV3 SW 生存期所致）：
//  1) 它靠 1s setInterval 把「5s 未收到响应头」的挂起请求标成 timeout；SW 挂起会
//     杀掉 timer，这里定时器之外再在每个请求事件到达时惰性扫描一遍兜底。
//  2) SW 被杀重启后内存账本全丢——而「站点挂了、页面静止」恰恰是 SW 必死的场景，
//     所以账本镜像到 chrome.storage.session（浏览器关才清），重启后恢复。
const PROXY_MON_TIMEOUT_MS = 5000;            // 5s 未收到响应头 = 挂起超时（ZeroOmega 同值）
const PROXY_MON_MAX_REQUESTS = 1000;          // 每 tab 记账上限（ZeroOmega 同值）
const PROXY_MON_MAX_DOMAINS = 200;            // 每 tab 失败域名上限
const PROXY_MON_IDLE_MAX_MS = 30 * 60 * 1000; // 长连接（SSE/WS）在账时间上限，防 Map 泄漏
const PROXY_MON_STORAGE_KEY = 'proxyReqMonitor';

let _proxyMonStarted = false;
let _proxyMonTimer = null;
let _proxyMonPersistTimer = null;
const _proxyMonTabs = new Map();     // tabId -> { pageUrl, count, domains: Map<pattern, item> }
const _proxyMonInflight = new Map(); // requestId -> { tabId, host, pattern, url, path, startedAt, gotHeaders, timedOut, failureRecorded, failureCode }

let _proxyMonNowFn = () => Date.now();
function proxyMonNow() { return _proxyMonNowFn(); }

// IP 判定（ZeroOmega utils.isIp 同思路）：含冒号视为 IPv6，结尾是数字视为 IPv4。
function proxyMonIsIp(host) {
  if (!host) return false;
  if (host.indexOf(':') >= 0) return true;
  const last = host.charCodeAt(host.length - 1);
  return last >= 48 && last <= 57;
}

// 失败 host 是否可生成条件。不可生成的三类：无点裸主机名（PAC bypass 恒直连）、
// loopback（Chrome 永不代理）、桥接 host（effectiveBypass 强制直连）——记了也生成
// 不出有效规则，还会误导用户。IP（含带端口形态）放行。
function proxyMonHostEligible(hostname) {
  const h = String(hostname || '').replace(/^\[|\]$/g, '');
  if (!h) return false;
  if (proxyMonIsIp(h)) return true;
  if (h.indexOf('.') < 0) return false;
  if (h === 'localhost' || h === '0.0.0.0' || h === '::1' || /^127\./.test(h)) return false;
  const bridge = bridgeHostFromUrl(typeof bridgeWsUrl !== 'undefined' ? bridgeWsUrl : '');
  if (bridge && h.toLowerCase() === String(bridge).toLowerCase()) return false;
  return true;
}

// 路径 → 所在目录前缀：'/v1/users' → '/v1/'；'/a/b/' → '/a/b/'；'/' → '/'。
// 用目录而非全路径当条件粒度：query/随机 id 不该把规则撑爆，同目录的兄弟请求也该一起走。
function proxyMonDirPrefix(pathname) {
  const s = String(pathname || '/');
  const i = s.lastIndexOf('/');
  return i >= 0 ? s.slice(0, i + 1) : '/';
}

// 多个目录前缀的公共前缀，再退回最近 '/' 边界。
// ['/v1/','/v2/'] → '/'（不同版本目录=整站不通，回落整域粒度）。
function proxyMonCommonPrefix(list) {
  const arr = (Array.isArray(list) ? list : []).filter(Boolean);
  if (!arr.length) return '/';
  let pre = arr[0];
  for (const s of arr) {
    let i = 0;
    const n = Math.min(pre.length, s.length);
    while (i < n && pre.charCodeAt(i) === s.charCodeAt(i)) i++;
    pre = pre.slice(0, i);
    if (!pre) return '/';
  }
  const i = pre.lastIndexOf('/');
  return i >= 0 ? pre.slice(0, i + 1) : '/';
}

// host[:port] + 目录前缀 → urlWildcard pattern。
// 长度守 PROXY_PATTERN_MAX：截断只截到 '/' 边界，**结尾 '*' 永不被动**——一旦截掉
// '*'，pattern 从「前缀通配」变成「定值匹配」，规则会静默失效（最难查的那类 bug）。
function proxyMonUrlPattern(hostKey, prefix) {
  const head = '*://' + hostKey;
  const room = PROXY_PATTERN_MAX - head.length - 1;   // 1 = 结尾 '*'
  if (room < 1) return head + '/*';
  let p = String(prefix || '/');
  if (p.length > room) {
    p = p.slice(0, room);
    const i = p.lastIndexOf('/');
    p = i > 0 ? p.slice(0, i + 1) : '/';
  }
  return head + p + '*';
}

// 两段式公共后缀（co.uk / com.cn …）。扩展里没有 PSL 依赖，用一张高频表兜住；
// 未命中的按最后两段取主域。表里只放**真正的**两段公共后缀——错放（如 com.de，
// .de 是单段后缀）会把主域多留一段，规则范围变窄。
const PROXY_MON_MULTI_SUFFIX = new Set([
  'co.uk', 'org.uk', 'ac.uk', 'gov.uk', 'me.uk', 'net.uk', 'sch.uk',
  'com.cn', 'net.cn', 'org.cn', 'gov.cn', 'edu.cn', 'ac.cn',
  'com.au', 'net.au', 'org.au', 'edu.au', 'gov.au',
  'co.jp', 'or.jp', 'ne.jp', 'ac.jp', 'go.jp',
  'co.kr', 'or.kr', 'ne.kr', 'com.tw', 'org.tw', 'net.tw', 'edu.tw', 'gov.tw',
  'com.hk', 'org.hk', 'net.hk', 'edu.hk', 'gov.hk',
  'com.br', 'com.mx', 'com.ar', 'com.tr', 'com.sg', 'com.my', 'com.ph', 'com.vn',
  'com.pk', 'com.eg', 'com.sa', 'com.ua', 'com.ru', 'com.pl', 'com.pt', 'com.es',
  'com.gr', 'com.ro', 'com.hr', 'com.cy', 'com.mt', 'com.lb', 'com.jo', 'com.kw',
  'com.qa', 'com.bh', 'com.om', 'com.np', 'com.bd', 'com.lk', 'com.kh', 'com.mm',
  'com.mo', 'com.tn', 'com.dz', 'com.ng', 'com.gh', 'com.tz', 'com.ug', 'com.ke',
  'com.za', 'com.co', 'com.pe', 'com.ve', 'com.uy', 'com.py', 'com.bo', 'com.ec',
  'co.in', 'co.nz', 'co.za', 'co.id', 'co.th', 'co.il', 'co.ke', 'co.ma', 'co.ve',
  'co.cr', 'co.at', 'or.at', 'co.ug', 'co.tz', 'co.zw', 'co.bw', 'co.mz',
]);

// host → 主域（可注册域）。IP 原样返回；单段/两段直接返回；多段按公共后缀表取
// 主域的最后 N+1 段。用于「整域」条件：www.youtube.com → youtube.com，这样一条
// `*.youtube.com` 同时覆盖 www/m/api 等所有子域与裸域（PAC hostWild 补了裸域等值）。
function proxyMonBaseDomain(hostname) {
  const h = String(hostname || '').replace(/^\[|\]$/g, '').toLowerCase();
  if (!h || proxyMonIsIp(h)) return h;
  const labels = h.split('.').filter(Boolean);
  if (labels.length <= 2) return labels.join('.');
  const last2 = labels.slice(-2).join('.');
  const take = PROXY_MON_MULTI_SUFFIX.has(last2) ? 3 : 2;
  return labels.slice(-take).join('.');
}

// host 的整域 pattern（域名通配）。按主域归一：www.youtube.com → *.youtube.com。
// IP 给精确值（`*.1.2.3.4` 无意义）。
function proxyMonHostPattern(hostname) {
  const h = String(hostname || '').replace(/^\[|\]$/g, '');
  if (!h) return '';
  if (proxyMonIsIp(h)) return h;
  const base = proxyMonBaseDomain(h);
  return base ? '*.' + base : '';
}

// 一条请求 URL → 监控键。非 http(s)/解析失败/不该生成条件 → null。
// 聚合键用 u.host（含端口）：PAC 的 urlWildcard 拿的是完整 URL，端口不一致就不命中。
function proxyMonKeyForUrl(rawUrl) {
  let u;
  try { u = new URL(String(rawUrl || '')); } catch (_) { return null; }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
  const hostname = u.hostname.replace(/^\[|\]$/g, '');
  if (!proxyMonHostEligible(hostname)) return null;
  return {
    host: hostname,
    hostKey: u.host,
    prefix: proxyMonDirPrefix(u.pathname),
    url: u.href,
    path: (u.pathname || '/') + (u.search || ''),
  };
}

// 假阳性过滤（ZeroOmega _requestError 同款）：广告拦截（BLOCKED*）、分块编码收尾、
// 本地文件/内部协议、Firefox 的 NS_ERROR_ABORT。ERR_ABORTED 不在这里——它可能是
// 「挂起后被导航打断」（ZeroOmega timeoutAbort，算失败），在 onError 里区分。
function proxyMonIgnoreError(code, rawUrl) {
  const e = String(code || '');
  if (!e) return true;
  if (e === 'net::ERR_INCOMPLETE_CHUNKED_ENCODING') return true;
  if (e.indexOf('BLOCKED') >= 0) return true;
  if (e.indexOf('net::ERR_FILE_') === 0) return true;
  if (e.indexOf('NS_ERROR_ABORT') === 0) return true;
  if (/^(file|chrome|about|moz-extension|chrome-extension|devtools):/i.test(String(rawUrl || ''))) return true;
  return false;
}

function proxyMonTab(tabId) {
  let t = _proxyMonTabs.get(tabId);
  if (!t) { t = { pageUrl: '', count: 0, domains: new Map() }; _proxyMonTabs.set(tabId, t); }
  return t;
}

// 新 main_frame 导航：清掉该 tab 的在途请求与失败账本（只记当前页面视图，ZeroOmega
// 同语义）。例外：chrome 错误页（chrome-error://）不重置——站点挂了浏览器会跳错误
// 页，此时恰恰要保住「打不开」的证据，否则弹层一开就是空白。
function proxyMonResetTab(tabId, pageUrl) {
  if (String(pageUrl || '').startsWith('chrome-error://')) return;
  for (const [rid, req] of _proxyMonInflight) {
    if (req.tabId === tabId) _proxyMonInflight.delete(rid);
  }
  _proxyMonTabs.set(tabId, { pageUrl: String(pageUrl || ''), count: 0, domains: new Map() });
  proxyMonSchedulePersist();
}

// 记账粒度：按 host[:port] 归组，组内累积失败路径的目录前缀。
// 出摘要时再用公共前缀合成 urlWildcard（见 proxyMonTabSummary）——按域名分组是因为
// 「同一 host 下哪些目录不通」要放在一行里给用户看，而条件本身是路径级的。
function proxyMonIncrement(req, code) {
  const t = proxyMonTab(req.tabId);
  if (t.count >= PROXY_MON_MAX_REQUESTS) return;
  t.count++;
  let item = t.domains.get(req.hostKey);
  if (!item) {
    if (t.domains.size >= PROXY_MON_MAX_DOMAINS) return;
    item = {
      host: req.host, hostKey: req.hostKey, prefix: req.prefix,
      errorCount: 0, codes: new Map(), paths: new Map(), sampleUrl: req.url, samplePath: req.path,
    };
    t.domains.set(req.hostKey, item);
  }
  item.errorCount++;
  item.prefix = proxyMonCommonPrefix([item.prefix, req.prefix]);
  item.paths.set(req.prefix, (item.paths.get(req.prefix) || 0) + 1);
  item.codes.set(code, (item.codes.get(code) || 0) + 1);
  proxyMonSchedulePersist();
}

// 挂起超时误报撤账：请求超时被记账后，响应头/完成事件到达 → 把这条减回去
// （ZeroOmega 的 timeout → ongoing/done 降级）。
function proxyMonRemoveFailure(req) {
  const t = _proxyMonTabs.get(req.tabId);
  if (!t) return;
  const item = t.domains.get(req.hostKey);
  if (!item) return;
  item.errorCount = Math.max(0, item.errorCount - 1);
  const code = req.failureCode || 'timeout';
  const c = item.codes.get(code);
  if (c != null) { if (c <= 1) item.codes.delete(code); else item.codes.set(code, c - 1); }
  const pc = item.paths.get(req.prefix);
  if (pc != null) { if (pc <= 1) item.paths.delete(req.prefix); else item.paths.set(req.prefix, pc - 1); }
  if (item.errorCount <= 0) t.domains.delete(req.hostKey);
  else item.prefix = proxyMonCommonPrefix([...item.paths.keys()]);
  t.count = Math.max(0, t.count - 1);
  proxyMonSchedulePersist();
}

function proxyMonOnStart(d) {
  if (d.tabId == null || d.tabId < 0) return;  // SW 自身发起的 fetch（如桥接数据面）tabId=-1，不入账
  if (d.type === 'main_frame') proxyMonResetTab(d.tabId, d.url);
  const t = _proxyMonTabs.get(d.tabId);
  if (!t || t.count >= PROXY_MON_MAX_REQUESTS) return;
  const key = proxyMonKeyForUrl(d.url);
  if (!key) return;
  _proxyMonInflight.set(String(d.requestId), {
    tabId: d.tabId, requestId: String(d.requestId),
    host: key.host, hostKey: key.hostKey, prefix: key.prefix, url: key.url, path: key.path,
    startedAt: proxyMonNow(), gotHeaders: false, timedOut: false, failureRecorded: false, failureCode: '',
  });
  // 惰性超时扫描：SW 刚被本事件唤醒时，1s timer 未必已经跑过，先扫一遍不漏账。
  proxyMonSweepInflight(proxyMonNow());
}

function proxyMonOnHeaders(d) {
  const req = _proxyMonInflight.get(String(d.requestId));
  if (!req) return;
  req.gotHeaders = true;
  // 挂起超时误报撤账（ZeroOmega 的 timeout → ongoing）。撤完必须清标记：
  // 不清的话，随后 onDone 会对同一 pattern 再减一次，误删别的请求刚记的账。
  if (req.failureRecorded) { proxyMonRemoveFailure(req); req.failureRecorded = false; }
}

function proxyMonOnDone(d) {
  const req = _proxyMonInflight.get(String(d.requestId));
  if (req && req.failureRecorded) { proxyMonRemoveFailure(req); req.failureRecorded = false; }
  _proxyMonInflight.delete(String(d.requestId));
}

function proxyMonOnError(d) {
  const req = _proxyMonInflight.get(String(d.requestId));
  _proxyMonInflight.delete(String(d.requestId));
  if (d.tabId == null || d.tabId < 0) return;
  if (proxyMonIgnoreError(d.error, d.url)) return;
  const key = proxyMonKeyForUrl(d.url);
  if (!key) return;
  // 用户取消/导航打断（ERR_ABORTED）：只有此前已被标过挂起超时才算失败，而那条
  // 账在 tick 时已记，这里不重复记；无在途记录的（SW 重启丢账）也照记——错误本身
  // 是真实证据，宁多勿漏。
  if (String(d.error || '') === 'net::ERR_ABORTED') return;
  if (req && req.failureRecorded) return;  // 超时已记过账，换真实错误码也不重复计数
  proxyMonIncrement({ tabId: d.tabId, host: key.host, hostKey: key.hostKey, prefix: key.prefix, url: key.url, path: key.path }, String(d.error || 'net::ERR_FAILED'));
}

// 5s 无响应头 = 挂起超时，先行记账（真实网络错误可能 30s+ 才来，甚至永远不来——
// 页面被用户关掉只剩 ERR_ABORTED）。ZeroOmega _tick 同逻辑。
function proxyMonSweepInflight(now) {
  for (const [rid, req] of _proxyMonInflight) {
    if (!req.gotHeaders && !req.timedOut && now - req.startedAt >= PROXY_MON_TIMEOUT_MS) {
      req.timedOut = true;
      req.failureRecorded = true;
      req.failureCode = 'timeout';
      proxyMonIncrement(req, 'timeout');
    } else if (req.gotHeaders && now - req.startedAt >= PROXY_MON_IDLE_MAX_MS) {
      _proxyMonInflight.delete(rid);  // SSE/WS 长连接：已收到响应头就不会再失败，到期清账
    }
  }
}
function proxyMonTick() { proxyMonSweepInflight(proxyMonNow()); }

// ── 账本镜像（chrome.storage.session，浏览器关闭才清）─────────────────────
function proxyMonSerialize() {
  const tabs = [];
  for (const [tabId, t] of _proxyMonTabs) {
    if (!t.domains.size && !t.pageUrl) continue;
    const domains = {};
    for (const [hostKey, item] of t.domains) {
      domains[hostKey] = {
        host: item.host, hostKey, prefix: item.prefix, errorCount: item.errorCount,
        codes: Object.fromEntries(item.codes), paths: Object.fromEntries(item.paths),
        sampleUrl: item.sampleUrl, samplePath: item.samplePath,
      };
    }
    tabs.push([tabId, { pageUrl: t.pageUrl, count: t.count, domains }]);
  }
  return { v: 1, tabs };
}

function proxyMonSchedulePersist() {
  if (typeof chrome === 'undefined' || !chrome.storage || !chrome.storage.session) return;
  clearTimeout(_proxyMonPersistTimer);
  _proxyMonPersistTimer = setTimeout(() => {
    try {
      chrome.storage.session.set({ [PROXY_MON_STORAGE_KEY]: proxyMonSerialize() }).catch(() => {});
    } catch (_) { /* session 不可用：账本只在内存，下次 SW 重启重建 */ }
  }, 500);
}

async function proxyMonRestore() {
  if (typeof chrome === 'undefined' || !chrome.storage || !chrome.storage.session) return;
  try {
    const got = await chrome.storage.session.get([PROXY_MON_STORAGE_KEY]);
    const saved = got && got[PROXY_MON_STORAGE_KEY];
    if (!saved || saved.v !== 1 || !Array.isArray(saved.tabs)) return;
    for (const [tabId, t] of saved.tabs) {
      const live = _proxyMonTabs.get(Number(tabId));
      if (live && live.count > 0) continue;  // 重启后已有新账的 tab 以新账为准
      const domains = new Map();
      for (const [hostKey, item] of Object.entries(t.domains || {})) {
        domains.set(hostKey, {
          host: item.host || '', hostKey, prefix: item.prefix || '/',
          errorCount: item.errorCount || 0,
          codes: new Map(Object.entries(item.codes || {})),
          paths: new Map(Object.entries(item.paths || {})),
          sampleUrl: item.sampleUrl || '', samplePath: item.samplePath || '',
        });
      }
      _proxyMonTabs.set(Number(tabId), { pageUrl: t.pageUrl || '', count: t.count || 0, domains });
    }
  } catch (_) { /* 恢复失败不致命：新请求会重建账本 */ }
}

// 弹层摘要：某 tab 当前页面视图的失败域名（失败次数降序）。requestCount 一并带回，
// 让「0 条失败」有可信度（说明确实在记账，而不是根本没记）。
// 条件粒度：失败集中在某子路径（prefix 深于 '/'）→ urlWildcard 按路径前缀（保留具体
// host+端口，`*://*.x/` 这种 glob 会误伤别的 host）；失败在根路径/散布全站 →
// hostWildcard 按**主域**归一（www.youtube.com → `*.youtube.com`，一条覆盖裸域与所有
// 子域）。归一后可能多行撞出同一 pattern（www 与 m 都在根路径挂），按 type+pattern 合并。
function proxyMonTabSummary(tabId) {
  const t = _proxyMonTabs.get(Number(tabId));
  if (!t) return { pageUrl: '', requestCount: 0, errorCount: 0, domains: [] };
  const buckets = new Map();   // type + '|' + pattern -> 合并行
  for (const item of t.domains.values()) {
    const useUrl = Boolean(item.prefix) && item.prefix !== '/';
    const base = proxyMonBaseDomain(item.host);
    const pattern = useUrl
      ? proxyMonUrlPattern(item.hostKey, item.prefix)
      : proxyMonHostPattern(item.host);
    if (!pattern) continue;
    const key = (useUrl ? 'urlWildcard' : 'hostWildcard') + '|' + pattern;
    let b = buckets.get(key);
    if (!b) {
      b = {
        host: base || item.host,
        type: useUrl ? 'urlWildcard' : 'hostWildcard',
        pattern,
        altPattern: useUrl ? (base ? '*.' + base : '') : '',   // 路径级 → 主域整域备选
        errorCount: 0, codes: new Map(),
        sampleUrl: item.sampleUrl, samplePath: item.samplePath,
      };
      buckets.set(key, b);
    }
    b.errorCount += item.errorCount;
    for (const [code, n] of item.codes) b.codes.set(code, (b.codes.get(code) || 0) + n);
  }
  const domains = [];
  for (const b of buckets.values()) {
    const errors = [];
    for (const [code, n] of b.codes) errors.push({ code, count: n });
    errors.sort((a, b2) => b2.count - a.count);
    domains.push({
      host: b.host, type: b.type, pattern: b.pattern, altPattern: b.altPattern,
      errorCount: b.errorCount, errors, sampleUrl: b.sampleUrl, samplePath: b.samplePath,
    });
  }
  domains.sort((a, b) => b.errorCount - a.errorCount || a.pattern.localeCompare(b.pattern));
  let errorCount = 0;
  for (const d of domains) errorCount += d.errorCount;
  return { pageUrl: t.pageUrl, requestCount: t.count, errorCount, domains };
}

// 监听注册：MV3 要求 webRequest 监听在 SW 首轮同步注册（importScripts 即首轮），
// 缺 webRequest 权限（旧版 manifest 未重载）时静默跳过，弹层会显示空账本。
function startProxyRequestMonitor() {
  if (_proxyMonStarted) return;
  if (typeof chrome === 'undefined' || !chrome.webRequest || !chrome.webRequest.onBeforeRequest) return;
  _proxyMonStarted = true;
  const filter = { urls: ['<all_urls>'] };
  try {
    chrome.webRequest.onBeforeRequest.addListener(proxyMonOnStart, filter);
    chrome.webRequest.onHeadersReceived.addListener(proxyMonOnHeaders, filter);
    chrome.webRequest.onCompleted.addListener(proxyMonOnDone, filter);
    chrome.webRequest.onErrorOccurred.addListener(proxyMonOnError, filter);
  } catch (_) { _proxyMonStarted = false; return; }
  try {
    chrome.tabs.onRemoved.addListener((tabId) => { _proxyMonTabs.delete(tabId); proxyMonSchedulePersist(); });
    if (chrome.tabs.onReplaced) chrome.tabs.onReplaced.addListener((_added, removed) => { _proxyMonTabs.delete(removed); });
  } catch (_) { /* tabs 事件不可用：账本随 SW 生命周期 */ }
  if (!_proxyMonTimer) _proxyMonTimer = setInterval(proxyMonTick, 1000);
  void proxyMonRestore();
}
startProxyRequestMonitor();

// 「添加条件」的规则落库（纯函数，Node 可测）。ZeroOmega addCondition 语义：同条件
// 先移除再插到最上方（其 -addConditionsToBottom 默认 false）；同 pattern 同目标的
// 幂等跳过，避免重复点击翻倍。条件类型按前端传的（A 方案默认 urlWildcard，按路径
// 前缀；也支持 hostWildcard 整域）——dedup 按 (type, pattern) 配对。
const PROXY_COND_TYPES = ['hostWildcard', 'hostRegex', 'urlWildcard', 'urlRegex', 'keyword'];
function proxyConditionsUpsert(rules, conditions, targetProfileId) {
  const out = (Array.isArray(rules) ? rules : []).map((r) => ({
    condition: {
      type: String((r && r.condition && r.condition.type) || 'hostWildcard'),
      pattern: String((r && r.condition && r.condition.pattern) || ''),
    },
    profileId: String((r && r.profileId) || ''),
  }));
  let added = 0;
  let updated = 0;
  for (const raw of (Array.isArray(conditions) ? conditions : [])) {
    const type = PROXY_COND_TYPES.includes(raw && raw.type) ? raw.type : 'hostWildcard';
    const pattern = sanitizePattern(String((raw && raw.pattern) || '').trim());
    if (!pattern) continue;
    const idx = out.findIndex((r) => r.condition.type === type && r.condition.pattern === pattern);
    if (idx >= 0) {
      if (out[idx].profileId === targetProfileId) continue;  // 幂等：已在且目标没变
      out.splice(idx, 1);
      updated++;
    } else {
      added++;
    }
    out.unshift({ condition: { type, pattern }, profileId: targetProfileId });
  }
  return { rules: out.slice(0, 500), added, updated };
}

// ── 命令入口（popup / 后续 WS 控制帧共用）─────────────────────────────────
async function handleProxyCommand(msg) {
  if (!proxyStateLoaded) await loadProxyState();
  switch (msg.cmd) {
    case 'proxy_list':
      return { ok: true, data: { profiles: proxyState.profiles, status: await getProxyStatus() } };
    case 'proxy_status_get':
      return { ok: true, data: await getProxyStatus() };
    case 'proxy_save': {
      const p = sanitizeProfile(msg.profile);
      if (!p.id) p.id = 'pp_' + Math.random().toString(36).slice(2, 10);
      const idx = proxyState.profiles.findIndex(x => x.id === p.id);
      if (idx >= 0) proxyState.profiles[idx] = p; else proxyState.profiles.push(p);
      await saveProxyState();
      void syncLocalToServer();   // 本地变更 → 上报服务端
      // 改的正好是当前生效的 Profile（规则/默认目标/代理地址）：必须重放 PAC，
      // 否则新配置只落库不生效——用户看到的就是「改了规则代理没反应」，得再点
      // 一次切换才灵。与 proxy_conditions_add 同一口径（保留 scope/租约不改）。
      let reapplied = false;
      const active = proxyState.active;
      if (active && active.activeProfileId === p.id) {
        try {
          const value = compileProfile(p, proxyState.profiles);
          await chrome.proxy.settings.set({ value, scope: active.scope || 'regular' });
          reapplied = true;
        } catch (e) {
          return { ok: false, error: '配置已保存，但重新生效失败：' + String(e.message || e) };
        }
      }
      return { ok: true, data: p, reapplied };
    }
    case 'proxy_delete': {
      const id = String(msg.profileId || '');
      proxyState.profiles = proxyState.profiles.filter(x => x.id !== id);
      if (id) {
        proxyState.deleted = proxyState.deleted || [];
        if (!proxyState.deleted.includes(id)) proxyState.deleted.push(id);
      }
      // 删的是当前活跃 Profile：直接还原，别留着一个指向不存在配置的代理态。
      if (proxyState.active && proxyState.active.activeProfileId === id) await restoreProxy('profile_deleted');
      await saveProxyState();
      void syncLocalToServer();
      return { ok: true };
    }
    // 两步导入 · 第一步：解析来源为候选列表（不落地）。来源 = 本地文件（SO 备份 /
    // 我们的导出）或"另一个浏览器"（其 Profile 列表由 sources 请求预先拉取后传入）。
    case 'proxy_import_parse': {
      let candidates;
      if (msg.kind === 'browser') {
        candidates = Array.isArray(msg.profiles) ? msg.profiles.map(sanitizeProfile).filter(p => p.id) : [];
      } else {
        try {
          candidates = importSwitchyOmegaBackup(msg.data);
        } catch (e) {
          return { ok: false, error: String(e.message || e) };
        }
      }
      return { ok: true, data: { candidates } };
    }
    // 两步导入 · 第二步：把用户勾选的候选写进本地镜像（并上报服务端）。
    case 'proxy_import_apply': {
      const chosen = Array.isArray(msg.profiles) ? msg.profiles.map(sanitizeProfile) : [];
      let added = 0, updated = 0;
      for (const p of chosen) {
        if (!p.id) p.id = 'pp_' + Math.random().toString(36).slice(2, 10);
        const idx = proxyState.profiles.findIndex(x => x.id === p.id);
        if (idx >= 0) { proxyState.profiles[idx] = p; updated++; } else { proxyState.profiles.push(p); added++; }
      }
      await saveProxyState();
      void syncLocalToServer();
      // 导入覆盖了当前生效的 Profile 时同样要重放（与 proxy_save/proxy_conditions_add
      // 同契约）——否则导入后生效内容仍是旧定义。
      let reapplied = false;
      const active = proxyState.active;
      if (active && chosen.some(p => p.id === active.activeProfileId)) {
        const p = findProfile(active.activeProfileId);
        if (p) {
          try {
            await chrome.proxy.settings.set({ value: compileProfile(p, proxyState.profiles), scope: active.scope || 'regular' });
            reapplied = true;
          } catch (_) { /* 重放失败不阻断导入结果，已在状态里反映 */ }
        }
      }
      return { ok: true, data: { added, updated, total: proxyState.profiles.length, reapplied } };
    }
    case 'proxy_preview_match': {
      // 匹配测试：给定 URL 静态推演（默认测当前生效的 Profile，可显式指定 auto Profile）。
      await loadProxyState();
      let profileId = String(msg.profileId || '');
      if (!profileId) profileId = proxyState.active ? String(proxyState.active.activeProfileId) : '';
      const profile = findProfile(profileId);
      if (!profile) return { ok: false, error: 'Profile 不存在: ' + profileId };
      const prev = proxyPacPreview(profile, proxyState.profiles, msg.url);
      if (!prev.ok) return { ok: false, error: prev.error || '预览失败' };
      return { ok: true, data: prev };
    }
    case 'proxy_apply': {
      try {
        const active = await applyProfile(String(msg.profileId || ''), {
          appliedBy: msg.appliedBy === 'admin' ? 'admin' : 'user',
          leaseMs: msg.leaseMs,
        });
        return { ok: true, data: active };
      } catch (e) { return { ok: false, error: String(e.message || e) }; }
    }
    // 内建项（ZeroOmega 风格）：direct / system 无需在 Profile 库里存在，直接应用。
    case 'proxy_apply_builtin': {
      try {
        const active = await applyBuiltin(String(msg.builtinType || ''), {
          appliedBy: msg.appliedBy === 'admin' ? 'admin' : 'user',
          leaseMs: msg.leaseMs,
        });
        return { ok: true, data: active };
      } catch (e) { return { ok: false, error: String(e.message || e) }; }
    }
    // 「从另一个浏览器导入」第一步的来源拉取（同 owner 域）。
    case 'proxy_fetch_sources': {
      const browsers = await requestProxySources();
      return { ok: true, data: { browsers } };
    }
    // 打开/聚焦代理独立配置窗口（去重：已开就前置，不重复开）。
    case 'proxy_open_window': {
      try {
        if (typeof _proxyWindowId === 'number') {
          try {
            await chrome.windows.get(_proxyWindowId);
            await chrome.windows.update(_proxyWindowId, { focused: true });
            return { ok: true, data: { reused: true } };
          } catch (_) { _proxyWindowId = null; }  // 窗口已关：清掉重新开
        }
        const w = await chrome.windows.create({
          url: chrome.runtime.getURL('proxy_window.html'),
          type: 'popup', width: 880, height: 760,
        });
        _proxyWindowId = (w && typeof w.id === 'number') ? w.id : null;
        return { ok: true, data: { reused: false } };
      } catch (e) { return { ok: false, error: String(e && e.message || e) }; }
    }
    case 'proxy_restore':
      return { ok: true, data: await restoreProxy('user') };
    // 「添加条件」：当前标签页的失败请求账本（域名聚合，失败次数降序）。
    case 'proxy_request_failures_get': {
      const tabId = Number(msg.tabId);
      if (!tabId || !Number.isFinite(tabId) || tabId < 0) return { ok: false, error: 'no tabId' };
      const data = { tabId, ...proxyMonTabSummary(tabId) };
      // 附「当前网站」建议行：面板打开就该能看到当前域名（最高频场景就是给当前站点
      // 加规则），没有失败记录也能直接加整域条件，而不是只会叫人刷新页面。
      try {
        const tab = await chrome.tabs.get(tabId);
        const u = new URL(String(tab.url || ''));
        if (u.protocol === 'http:' || u.protocol === 'https:') {
          const hostname = u.hostname.replace(/^\[|\]$/g, '');
          if (proxyMonHostEligible(hostname)) {
            const base = proxyMonBaseDomain(hostname);
            data.current = {
              host: hostname, base,
              type: 'hostWildcard', pattern: base ? '*.' + base : '',
              altType: 'urlWildcard', altPattern: proxyMonUrlPattern(u.host, '/'),
              url: String(tab.url || ''), title: String(tab.title || ''),
            };
          }
        }
      } catch (_) { /* tab 可能已关：没有建议行而已 */ }
      return { ok: true, data };
    }
    // 「添加条件」：把用户勾选的域名通配写进指定 auto Profile 的规则表（去重、置顶，
    // 同条件换目标=更新，ZeroOmega addCondition 语义）。改的正是当前生效的 Profile 时
    // 重放 chrome.proxy（保留租约与 appliedBy 原样）——不重放的话新条件存了却不生效。
    case 'proxy_conditions_add': {
      await loadProxyState();
      const autoProfileId = String(msg.profileId || '');
      const profile = findProfile(autoProfileId);
      if (!profile || profile.type !== 'auto') return { ok: false, error: '目标必须是自动切换 Profile: ' + autoProfileId };
      let targetProfileId = String(msg.targetProfileId || '');
      if (targetProfileId === profile.id) targetProfileId = '';
      if (targetProfileId) {
        const target = findProfile(targetProfileId);
        if (!target) return { ok: false, error: '条件目标 Profile 不存在: ' + targetProfileId };
        // auto 规则的目标在 PAC 里只有 fixed 是「可代理」的（profileDirective：其余类型
        // 一律落回 DIRECT），直连用空 id 表达。给 pac/auto 当目标只会静默变直连，误导——拒掉。
        if (target.type !== 'fixed') return { ok: false, error: '条件目标只能是固定代理或直连' };
      }
      // 前端传 conditions: [{type,pattern}, ...]（A 方案：urlWildcard 按路径前缀）。
      // 兼容旧调用方的裸字符串数组（等价 hostWildcard）。
      const rawConds = Array.isArray(msg.conditions) ? msg.conditions
        : (Array.isArray(msg.patterns) ? msg.patterns.map(s => ({ type: 'hostWildcard', pattern: s })) : []);
      const up = proxyConditionsUpsert(profile.auto.rules, rawConds, targetProfileId);
      const before = (profile.auto.rules || []).length;
      profile.auto.rules = up.rules;
      const after = profile.auto.rules.length;
      const skipped = rawConds.length - (after - before) - up.updated;
      const idx = proxyState.profiles.findIndex(x => x.id === profile.id);
      if (idx >= 0) proxyState.profiles[idx] = sanitizeProfile(profile); else proxyState.profiles.push(sanitizeProfile(profile));
      await saveProxyState();
      void syncLocalToServer();
      let reapplied = false;
      const active = proxyState.active;
      if (active && active.activeProfileId === profile.id) {
        try {
          const value = compileProfile(profile, proxyState.profiles);
          await chrome.proxy.settings.set({ value, scope: active.scope || 'regular' });
          reapplied = true;
        } catch (e) {
          return { ok: false, error: '条件已保存，但重新生效失败：' + String(e.message || e) };
        }
      }
      return { ok: true, data: {
        added: up.added, updated: up.updated, skipped: Math.max(0, skipped),
        profileId: profile.id, rules: after, reapplied,
      } };
    }
    default:
      return { ok: false, error: 'Unknown proxy cmd: ' + msg.cmd };
  }
}
