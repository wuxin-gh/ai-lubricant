
// ==================== 工具函数 ====================
const $ = (s, p=document) => p.querySelector(s);
const $$ = (s, p=document) => [...p.querySelectorAll(s)];
function formatCooldownRemaining(seconds) {
  const s = Math.max(0, parseInt(seconds) || 0);
  if (s <= 0) return '0s';
  if (s < 60) return s + 's';
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const r = s % 60;
    return r > 0 ? `${m}m${r}s` : `${m}m`;
  }
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  return `${h}h${m > 0 ? m + 'm' : ''}${r > 0 && m === 0 ? r + 's' : ''}`;
}
// 冷却倒计时自动刷新（每秒更新 .cooldown-tag 元素）
setInterval(() => {
  const now = Math.floor(Date.now() / 1000);
  document.querySelectorAll('.cooldown-tag[data-cooldown-until]').forEach(el => {
    const until = parseInt(el.getAttribute('data-cooldown-until')) || 0;
    const remaining = Math.max(0, until - now);
    if (remaining <= 0) {
      el.textContent = '已恢复';
      el.removeAttribute('data-cooldown-until');
    } else {
      const reason = el.getAttribute('data-cooldown-reason') || '';
      el.textContent = '冷却 ' + formatCooldownRemaining(remaining) + (reason ? ` · ${reason}` : '');
    }
  });
}, 1000);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const escAttr = esc;
function formatCount(n) {
  const v = Number(n) || 0;
  const abs = Math.abs(v);
  if (abs >= 1e9) return (v / 1e9).toFixed(2).replace(/\.?0+$/, '') + 'B';
  if (abs >= 1e6) return (v / 1e6).toFixed(2).replace(/\.?0+$/, '') + 'M';
  if (abs >= 1e3) return (v / 1e3).toFixed(2).replace(/\.?0+$/, '') + 'K';
  return String(v);
}
function formatTokenLimit(n) {
  const v = Number(n) || 0;
  if (!v) return '';
  if (v >= 1000000) return (v / 1000000).toFixed(v % 1000000 ? 1 : 0).replace(/\.0$/, '') + 'M';
  if (v >= 1000) return (v / 1000).toFixed(v % 1000 ? 1 : 0).replace(/\.0$/, '') + 'K';
  return String(v);
}
function providerDisplayName(name) {
  const p = (S.providers || []).find(x => x.name === name);
  return p?.remark || name || '-';
}
function accountDisplayName(providerName, username) {
  const p = (S.providers || []).find(x => x.name === providerName);
  const a = (p?.accounts || []).find(x => x.username === username);
  return a?.remark || a?.name || username || '-';
}
function clientTypeLabel(type) {
  const t = String(type || 'unknown').toLowerCase();
  if (t.includes('claude')) return 'Claude';
  if (t.includes('codex')) return 'Codex';
  if (t.includes('cursor')) return 'Cursor';
  if (t.includes('cline')) return 'Cline';
  if (t.includes('roo')) return 'Roo';
  if (t.includes('gemini')) return 'Gemini';
  if (t === 'unknown' || !t) return '-';
  return type;
}
function providerLinkTag(name, cls='on') {
  if (!name || name === '-') return '<span class="tag off">-</span>';
  const label = providerDisplayName(name);
  const title = label !== name ? `${label} (${name})` : name;
  return `<span class="tag ${cls}" title="${escAttr(title)}" style="font-size:11px;padding:2px 8px;cursor:pointer" onclick="event.stopPropagation();navTo(${escAttr(JSON.stringify(name))})">${esc(label)}</span>`;
}
function providerTypeLabel(p) {
  const type = getChannelViewType(p);
  if (type === 'custom') return '自定义';
  if (type === 'modelscope') return 'ModelScope';
  return '内置';
}
function modelCapabilityTags(m) {
  const tags = [];
  const ctx = formatTokenLimit(m?.max_context_tokens);
  const out = formatTokenLimit(m?.max_tokens);
  if (ctx) tags.push(`ctx ${ctx}`);
  if (out) tags.push(`out ${out}`);
  if (m?.function_calling) tags.push('工具');
  if (m?.auto_thinking) tags.push('思考');
  if (m?.auto_search) tags.push('搜索');
  const mods = [...new Set([...(m?.input_modalities || []), ...(m?.output_modalities || [])])].filter(x => x && x !== 'text');
  tags.push(...mods.slice(0, 3));
  return tags;
}
function renderModelTags(models, limit=8) {
  const list = (models || []).slice(0, limit);
  if (!list.length) return '<span style="color:var(--text2);font-size:12px">暂无模型</span>';
  return list.map(m => {
    const obj = typeof m === 'string' ? {id:m} : (m || {});
    const id = obj.id || obj.model_id || obj.name || '';
    const caps = modelCapabilityTags(obj).slice(0, 2).map(x => `<span class="sub">${esc(x)}</span>`).join('');
    return `<span class="model-tag" title="${escAttr(id)}"><span>${esc(id)}</span>${caps}</span>`;
  }).join('') + ((models || []).length > limit ? `<span class="model-meta-tag">+${(models || []).length - limit}</span>` : '');
}
const jsonText = v => esc(JSON.stringify(v ?? {}, null, 2));
const maskKey = v => {
  const s = String(v || '');
  if (!s) return '';
  return s.length > 12 ? `${s.slice(0, 8)}...${s.slice(-4)}` : s;
};
function renderQuotaDimensions(a, opts={}) {
  const hidden = new Set(opts.hide || []);
  const dims = (a._dimensions || []).filter(d => !hidden.has(d.name || ''));
  if (!dims.length) return '';
  return dims.map(d => {
    const name = d.name || '';
    const limit = d.limit || 0;
    const used = d.used || 0;
    const remaining = d.remaining;
    const pct = limit > 0 ? Math.min((used / limit) * 100, 100) : 0;
    const barColor = pct > 70 ? 'var(--red)' : pct > 40 ? 'var(--yellow)' : 'var(--green)';
    let label = name;
    if (name === 'rpm') label = 'RPM';
    else if (name === 'tpm') label = 'TPM';
    else if (name === 'requests_daily') label = 'RPM';
    else if (name.startsWith('requests_') && name.endsWith('s')) {
      const sec = name.replace('requests_', '').replace('s', '');
      label = sec + '秒额度';
    }
    const valText = limit > 0 ? used + '/' + limit : (remaining !== null && remaining !== undefined ? '剩余 ' + remaining : '');
    const clickAttrs = opts.clickable && name === 'requests_daily'
      ? ' style="display:inline-flex;align-items:center;gap:4px;cursor:pointer" onclick="showAccountDailyUsage(\'' + String(opts.username || '').replace(/'/g,"\\'") + '\', ' + escAttr(JSON.stringify(a.model_daily_remaining || {})) + ', event, \'' + String(opts.providerName || '').replace(/'/g,"\\'") + '\')"'
      : ' style="display:inline-flex;align-items:center;gap:4px"';
    return '<span title="' + escAttr(label) + ': ' + escAttr(valText) + '"' + clickAttrs + '><span style="font-size:10px;color:var(--text2)">' + esc(label) + '</span><span style="display:inline-block;width:40px;height:4px;background:var(--bg3);border-radius:2px;overflow:hidden"><span style="display:block;height:100%;width:' + Math.min(pct,100) + '%;background:' + barColor + ';border-radius:2px"></span></span><span style="font-size:10px;color:var(--text2)">' + esc(valText) + '</span></span>';
  }).join('');
}

function showModelTpmUsage(username, usage, event) {
  if (event) event.stopPropagation();
  const items = usage || [];
  const html = items.length
    ? `<div style="display:flex;flex-direction:column;gap:10px">${items.map(m => {
        const limit = m.limit || 0;
        const used = m.used || 0;
        const pct = limit > 0 ? Math.min((used / limit) * 100, 100) : 0;
        const barColor = pct > 70 ? 'var(--red)' : pct > 40 ? 'var(--yellow)' : 'var(--green)';
        return `<div style="display:flex;align-items:center;gap:10px">
          <div style="flex:1;min-width:0">
            <div style="display:flex;justify-content:space-between;gap:8px;margin-bottom:4px">
              <span style="font-size:12px;color:var(--textH);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(m.model || '')}</span>
              <span style="font-size:12px;font-family:var(--fontM);color:var(--text2);white-space:nowrap">${esc(limit > 0 ? `${used}/${limit}` : `${used}`)}</span>
            </div>
            <div style="height:6px;background:var(--bg3);border-radius:3px;overflow:hidden">
              <div style="height:100%;width:${pct}%;background:${barColor};border-radius:3px"></div>
            </div>
          </div>
        </div>`;
      }).join('')}</div>`
    : `<div style="padding:20px;text-align:center;color:var(--text2)">暂无模型 TPM 用量</div>`;
  openModal(`模型 TPM 用量 - ${esc(username)}`, html, null);
}


// ==================== 全局状态 ====================
const STATIC_PAGES = new Set(['dashboard','main-config','channels','custom-channel-create','balance-methods','relay-sites','request-logs','data-dashboard','api-keys','proxy-pool','model-routing','model-metadata','test-model','usage-guide']);
const S = {token:'',providers:[],providerDetails:{},stats:null,page:'dashboard',filter:'all',search:'',channelFilters:{name:'',status:'',type:'',protocol:''},hideDisabledProviders: localStorage.getItem('hideDisabledProviders')==='1'};

function pageToPath(page) {
  const key = String(page || 'dashboard');
  return STATIC_PAGES.has(key) ? `/admin/page/${encodeURIComponent(key)}` : `/admin/provider/${encodeURIComponent(key)}`;
}

function goHomeUrl() {
  if (location.pathname !== '/admin') history.replaceState({page:'dashboard'}, '', '/admin');
}

function pathToPage() {
  const path = location.pathname.replace(/\/+$/, '');
  if (path === '/admin' || path === '') return 'dashboard';
  const match = path.match(/^\/admin\/(page|provider)\/([^/]+)$/);
  if (!match) return 'dashboard';
  return decodeURIComponent(match[2]);
}

function syncPageUrl(page, replace=false) {
  const url = pageToPath(page);
  if (location.pathname === url) {
    history.replaceState({page}, '', url);
    return;
  }
  const state = {page};
  if (replace) history.replaceState(state, '', url);
  else history.pushState(state, '', url);
}

async function loadProviders() {
  const providers = await api('/admin/providers');
  S.providers = providers.map(p => {
    const cached = S.providerDetails[p.name];
    return cached ? {...cached, ...p, accounts: cached.accounts || []} : p;
  });
  return S.providers;
}

async function loadProviderDetail(name) {
  const [base, accounts, providerModelsResp] = await Promise.all([
    api(`/admin/providers/${encodeURIComponent(name)}/base`),
    api(`/admin/providers/${encodeURIComponent(name)}/accounts`),
    api(`/admin/providers/${encodeURIComponent(name)}/models`).catch(() => ({models: []})),
  ]);
  const summary = S.providers.find(p => p.name === name) || {};
  const detail = {
    ...summary,
    ...base,
    accounts: accounts || [],
    provider_models: (providerModelsResp && providerModelsResp.models) || [],
  };
  S.providerDetails[name] = detail;
  const idx = S.providers.findIndex(p => p.name === name);
  if (idx >= 0) S.providers[idx] = detail;
  else S.providers.push(detail);
  return detail;
}

async function refreshProvidersAndNav() {
  await loadProviders();
  await loadProviderNav(false);
}

async function refreshProviderPage(name) {
  await loadProviders();
  await loadProviderNav(false);
  await renderProviderDetail(name);
}

async function refreshProviderAccounts(name) {
  await loadProviders();
  await loadProviderDetail(name);
  await loadProviderNav(false);
  renderAccountList(name);
}

function applyTheme(){
  const theme = localStorage.getItem('adminTheme') || 'light';
  document.body.classList.remove('light','theme-midnight','theme-slate','theme-light','theme-emerald');
  document.body.classList.add('theme-' + theme);
  document.body.classList.toggle('light', theme === 'light');
  $$('.theme-option').forEach(btn => btn.classList.toggle('active', btn.dataset.theme === theme));
}
function setTheme(theme){
  localStorage.setItem('adminTheme', theme);
  document.getElementById('themeMenu')?.classList.remove('open');
  applyTheme();
  const names = {midnight:'深夜黑', slate:'蓝灰深色', emerald:'墨绿控制台', light:'明亮浅色'};
  toast('已切换到' + (names[theme] || theme) + '主题', 'success');
}
function toggleThemeMenu(e){
  e?.stopPropagation();
  document.getElementById('themeMenu')?.classList.toggle('open');
}
document.addEventListener('click', e => { if (!e.target.closest?.('#themeMenu')) document.getElementById('themeMenu')?.classList.remove('open'); });
function toggleTheme(){
  const seq = ['light','slate','midnight','emerald'];
  const cur = localStorage.getItem('adminTheme') || 'light';
  setTheme(seq[(seq.indexOf(cur) + 1) % seq.length]);
}
applyTheme();

// ==================== HTTP 客户端 ====================
async function api(url, opts={}) {
  opts.headers = opts.headers || {};
  if (S.token) opts.headers['Authorization'] = 'Bearer ' + S.token;
  const r = await fetch(url, opts);
  if (r.status === 401 && S.token) { clearLoginState(); throw new Error('会话过期'); }
  const text = await r.text();
  if (!r.ok) {
    let msg = '';
    if (text) {
      try {
        const j = JSON.parse(text);
        if (j && j.detail !== undefined) {
          msg = (typeof j.detail === 'string') ? j.detail : JSON.stringify(j.detail);
        } else if (j && typeof j === 'object') {
          msg = JSON.stringify(j);
        } else {
          msg = String(j);
        }
      } catch (_) {
        msg = text;
      }
    }
    msg = msg || r.statusText || ('HTTP ' + r.status);
    const err = new Error(msg);
    err.status = r.status;
    err.body = text;
    throw err;
  }
  return text ? JSON.parse(text) : null;
}

// ==================== Toast ====================
function toast(msg, type='success') {
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = msg;
  document.getElementById('toastContainer').appendChild(el);
  setTimeout(() => el.remove(), 2500);
}

// ==================== 弹窗 ====================
function openModal(title, bodyHtml, onSave) {
  const container = document.getElementById('modalContainer');
  const saveBtn = onSave ? '<button class="btn primary" id="modalSaveBtn">保存</button>' : '';
  container.innerHTML = `
    <div class="modal-overlay" onclick="if(event.target===this)closeModal()">
      <div class="modal">
        <div class="modal-header"><h3>${title}</h3><button class="close" onclick="closeModal()">&times;</button></div>
        <div class="modal-body">${bodyHtml}</div>
        <div class="modal-footer">
          <button class="btn" onclick="closeModal()">取消</button>
          ${saveBtn}
        </div>
      </div>
    </div>`;
  const btn = document.getElementById('modalSaveBtn');
  if (btn) btn.onclick = async () => {
    btn.disabled = true;
    try { await onSave(); closeModal(); } catch(e) { toast(e.message, 'error'); }
    btn.disabled = false;
  };
}
function closeModal() { document.getElementById('modalContainer').innerHTML = ''; }

// ==================== 搜索下拉 SearchSelect ====================
// 本地组件：hidden input 保存真实值；可见输入负责显示/筛选；浮层独立挂到 body，鼠标悬停/滚动不受 blur 影响。
function ssNormOptions(options) {
  return (options || []).map(o => (o && typeof o === 'object')
    ? {value: String(o.value), label: String(o.label != null ? o.label : o.value)}
    : {value: String(o), label: String(o)}).filter(o => o.value !== '');
}
function ssEnsureLayer() {
  let layer = document.getElementById('ssLayer');
  if (!layer) {
    layer = document.createElement('div');
    layer.id = 'ssLayer';
    document.body.appendChild(layer);
  }
  return layer;
}
function ssId() { return 'ss_' + Math.random().toString(36).slice(2, 10); }
function searchSelectHtml({id, value='', label='', placeholder='', options=[], mode='single', kind='', container='', style='', valueClass='', onChange='', clearable=false}) {
  const norm = ssNormOptions(options);
  let display = label;
  if (!display && value !== '') {
    const found = norm.find(o => o.value === value);
    display = found ? found.label : value;
  }
  const optionNodes = norm.map(o => `<div class="ss-option" role="option" data-val="${escAttr(o.value)}" data-label="${escAttr(o.label)}">${esc(o.label)}</div>`).join('');
  const clearBtn = clearable ? `<button type="button" class="ss-clear" title="清除" aria-label="清除" style="display:${value!==''?'flex':'none'}">×</button>` : '';
  const hiddenClass = ('ss-val ' + (valueClass || '')).trim();
  return `<div class="ss${clearable?' ss-clearable':''}" data-mode="${mode}" data-kind="${escAttr(kind)}" data-container="${escAttr(container)}" data-value="${escAttr(value)}" data-label="${escAttr(display)}"${onChange?` data-onchange="${escAttr(onChange)}"`:''}${style?` style="${escAttr(style)}"`:''}>`
    + `<input type="hidden" id="${id}" class="${escAttr(hiddenClass)}" value="${escAttr(value)}">`
    + `<div class="ss-box"><input class="ss-input" autocomplete="off" placeholder="${escAttr(placeholder)}" value="${escAttr(display)}" aria-autocomplete="list" aria-expanded="false">${clearBtn}</div>`
    + `<template class="ss-options">${optionNodes}<div class="ss-empty" style="display:none">无匹配项</div></template></div>`;
}
function ssPanel(ss) {
  ss.dataset.ssId ||= ssId();
  const layer = ssEnsureLayer();
  let panel = layer.querySelector(`.ss-panel[data-owner="${ss.dataset.ssId}"]`);
  if (!panel) {
    panel = document.createElement('div');
    panel.className = 'ss-panel';
    panel.dataset.owner = ss.dataset.ssId;
    panel.setAttribute('role', 'listbox');
    panel.innerHTML = ss.querySelector('.ss-options')?.innerHTML || '';
    layer.appendChild(panel);
  }
  return panel;
}
function ssPosition(ss) {
  const input = ss.querySelector('.ss-input');
  const panel = ssPanel(ss);
  const rect = input.getBoundingClientRect();
  const vh = window.innerHeight || document.documentElement.clientHeight;
  const below = vh - rect.bottom;
  const openUp = below < 240 && rect.top > below;
  panel.classList.toggle('above', openUp);
  panel.style.left = rect.left + 'px';
  panel.style.width = rect.width + 'px';
  panel.style.display = 'block';
  if (openUp) { panel.style.top = 'auto'; panel.style.bottom = (vh - rect.top + 6) + 'px'; }
  else { panel.style.bottom = 'auto'; panel.style.top = (rect.bottom + 6) + 'px'; }
}
function ssVisibleOptions(panel) { return [...panel.querySelectorAll('.ss-option:not(.hidden)')]; }
function ssApplyFilter(ss, query) {
  const panel = ssPanel(ss);
  const q = (query || '').trim().toLowerCase();
  let visible = 0;
  panel.querySelectorAll('.ss-option').forEach(opt => {
    const match = !q || opt.dataset.label.toLowerCase().includes(q) || opt.dataset.val.toLowerCase().includes(q);
    opt.classList.toggle('hidden', !match);
    if (match) visible++;
  });
  const empty = panel.querySelector('.ss-empty');
  if (empty) empty.style.display = visible ? 'none' : 'block';
}
function ssSetActive(ss, opt) {
  const panel = ssPanel(ss);
  panel.querySelectorAll('.ss-option.active').forEach(x => x.classList.remove('active'));
  if (opt) { opt.classList.add('active'); opt.scrollIntoView({block:'nearest'}); }
}
function ssOpen(ss, filter='') {
  $$('.ss.open').filter(x => x !== ss).forEach(ssClose);
  ss.classList.add('open');
  ss.querySelector('.ss-input').setAttribute('aria-expanded', 'true');
  ssApplyFilter(ss, filter);
  ssSetActive(ss, null);
  ssPosition(ss);
}
function ssClose(ss) {
  ss.classList.remove('open');
  ss.querySelector('.ss-input')?.setAttribute('aria-expanded', 'false');
  const panel = ss.dataset.ssId ? document.querySelector(`.ss-panel[data-owner="${ss.dataset.ssId}"]`) : null;
  if (panel) panel.style.display = 'none';
}
function ssSetValue(ss, value, label) {
  const hidden = ss.querySelector('.ss-val');
  const input = ss.querySelector('.ss-input');
  hidden.value = value;
  input.value = label;
  ss.dataset.value = value;
  ss.dataset.label = label;
  const clear = ss.querySelector('.ss-clear');
  if (clear) clear.style.display = value !== '' ? 'flex' : 'none';
}
function ssFireChange(ss) {
  const hidden = ss.querySelector('.ss-val');
  const code = ss.dataset.onchange;
  if (code) {
    try { new Function(code).call(hidden); } catch (err) { console.error('ss onChange error', err); }
  }
  hidden.dispatchEvent(new Event('change', {bubbles:true}));
}
function ssCommit(ss, value, label) {
  if (!ss) return;
  if (ss.dataset.mode === 'tag') {
    const hidden = ss.querySelector('.ss-val');
    hidden.value = value;
    addProviderTag(ss.dataset.kind, ss.dataset.container, hidden.id);
    hidden.value = '';
    ss.querySelector('.ss-input').value = '';
    ssApplyFilter(ss, '');
    ssSetActive(ss, null);
    ss.querySelector('.ss-input').focus();
    return;
  }
  ssSetValue(ss, value, label != null ? label : value);
  ssClose(ss);
  ssFireChange(ss);
}
function ssClear(ss) {
  ssSetValue(ss, '', '');
  ssClose(ss);
  ssFireChange(ss);
  ss.querySelector('.ss-input').focus();
}
function ssHandleBlur(ss) {
  if (ss.dataset.pointer === '1') return;
  const input = ss.querySelector('.ss-input');
  const cur = input.value.trim();
  if (ss.dataset.mode === 'tag') { input.value = ''; return; }
  if (cur === '') {
    if (ss.dataset.value !== '') { ssSetValue(ss, '', ''); ssFireChange(ss); }
    ssClose(ss);
    return;
  }
  const match = [...ssPanel(ss).querySelectorAll('.ss-option')].find(o => o.dataset.label === cur || o.dataset.val === cur);
  if (match) { ssSetValue(ss, match.dataset.val, match.dataset.label); ssFireChange(ss); }
  else input.value = ss.dataset.label || '';
  ssClose(ss);
}
function ssOwnerFromPanel(panel) { return document.querySelector(`.ss[data-ss-id="${panel.dataset.owner}"]`); }
function ssWire() {
  if (window._ssWired) return;
  window._ssWired = true;
  document.addEventListener('focusin', e => {
    const input = e.target.closest?.('.ss-input');
    if (!input) return;
    const ss = input.closest('.ss');
    ss.dataset.ssId ||= ssId();
    ssOpen(ss, '');
    input.select();
  });
  document.addEventListener('input', e => {
    const input = e.target.closest?.('.ss-input');
    if (!input) return;
    ssOpen(input.closest('.ss'), input.value);
  });
  document.addEventListener('keydown', e => {
    const input = e.target.closest?.('.ss-input');
    if (!input) return;
    const ss = input.closest('.ss');
    const panel = ssPanel(ss);
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!ss.classList.contains('open')) { ssOpen(ss, input.value); return; }
      const visible = ssVisibleOptions(panel);
      if (!visible.length) return;
      let idx = visible.findIndex(o => o.classList.contains('active'));
      idx = e.key === 'ArrowDown' ? Math.min(visible.length - 1, idx + 1) : Math.max(0, idx - 1);
      ssSetActive(ss, visible[idx < 0 ? 0 : idx]);
    } else if (e.key === 'Enter') {
      const visible = ssVisibleOptions(panel);
      const active = panel.querySelector('.ss-option.active') || (visible.length === 1 ? visible[0] : null);
      if (active) { e.preventDefault(); ssCommit(ss, active.dataset.val, active.dataset.label); }
    } else if (e.key === 'Escape') {
      ssClose(ss);
    }
  });
  document.addEventListener('focusout', e => {
    const input = e.target.closest?.('.ss-input');
    if (!input) return;
    const ss = input.closest('.ss');
    setTimeout(() => ssHandleBlur(ss), 0);
  });
  document.addEventListener('mousedown', e => {
    const clear = e.target.closest?.('.ss-clear');
    if (clear) { e.preventDefault(); ssClear(clear.closest('.ss')); return; }
    const panel = e.target.closest?.('.ss-panel');
    if (panel) {
      const ss = ssOwnerFromPanel(panel);
      if (ss) ss.dataset.pointer = '1';
      const opt = e.target.closest('.ss-option');
      if (opt && ss) { e.preventDefault(); ssCommit(ss, opt.dataset.val, opt.dataset.label); delete ss.dataset.pointer; }
      return;
    }
    if (!e.target.closest?.('.ss')) $$('.ss.open').forEach(ssClose);
  });
  document.addEventListener('mouseup', e => {
    const panel = e.target.closest?.('.ss-panel');
    if (panel) { const ss = ssOwnerFromPanel(panel); if (ss) { delete ss.dataset.pointer; ss.querySelector('.ss-input')?.focus(); } }
  });
  document.addEventListener('mouseover', e => {
    const opt = e.target.closest?.('.ss-option');
    if (!opt) return;
    const ss = ssOwnerFromPanel(opt.closest('.ss-panel'));
    if (ss) ssSetActive(ss, opt);
  });
  window.addEventListener('resize', () => $$('.ss.open').forEach(ssPosition));
  window.addEventListener('scroll', e => {
    if (e.target.closest?.('.ss-panel')) return;
    $$('.ss.open').forEach(ssPosition);
  }, true);
}
ssWire();

// ==================== 开关 html ====================
function toggleHtml(checked, id, cls='') {
  return `<label class="toggle ${cls}" id="${id}"><input type="checkbox" ${checked?'checked':''}><span class="slider"></span></label>`;
}

// ==================== 登录 ====================
const _authChannel = (typeof BroadcastChannel !== 'undefined') ? new BroadcastChannel('admin-auth') : null;

function getStoredToken() {
  return localStorage.getItem('adminToken') || sessionStorage.getItem('adminToken') || '';
}

function _persistToken(token, remember) {
  if (remember) {
    localStorage.setItem('adminToken', token);
    localStorage.setItem('adminRemember', '1');
    sessionStorage.removeItem('adminToken');
  } else {
    localStorage.removeItem('adminToken');
    localStorage.removeItem('adminRemember');
    sessionStorage.setItem('adminToken', token);
  }
}

// 跨 tab：新 tab 没 token 时向其他 tab 要；其他 tab 监听后把自己的 token 推回
function _requestTokenFromPeers(timeoutMs = 300) {
  return new Promise(resolve => {
    if (!_authChannel) return resolve(null);
    let done = false;
    const finish = (payload) => {
      if (done) return;
      done = true;
      _authChannel.removeEventListener('message', handler);
      resolve(payload);
    };
    const handler = (ev) => {
      if (ev?.data?.type === 'token-response' && ev.data.token) {
        finish({token: ev.data.token, remember: !!ev.data.remember});
      }
    };
    _authChannel.addEventListener('message', handler);
    _authChannel.postMessage({type: 'token-request'});
    setTimeout(() => finish(null), timeoutMs);
  });
}

if (_authChannel) {
  _authChannel.addEventListener('message', (ev) => {
    const data = ev?.data;
    if (!data) return;
    if (data.type === 'token-request' && S.token) {
      _authChannel.postMessage({
        type: 'token-response',
        token: S.token,
        remember: localStorage.getItem('adminRemember') === '1',
      });
    } else if (data.type === 'logout') {
      _localClearLoginState();
    } else if (data.type === 'login' && data.token && !S.token) {
      S.token = data.token;
      _persistToken(data.token, !!data.remember);
      enterApp(pathToPage()).catch(() => {});
    }
  });
}

function _localClearLoginState() {
  S.token = '';
  localStorage.removeItem('adminToken');
  localStorage.removeItem('adminRemember');
  sessionStorage.removeItem('adminToken');
  goHomeUrl();
  document.getElementById('loginPage').style.display = 'flex';
  document.getElementById('mainApp').style.display = 'none';
}

function clearLoginState() {
  _localClearLoginState();
  if (_authChannel) _authChannel.postMessage({type: 'logout'});
}

async function enterApp(page=pathToPage(), replaceUrl=true) {
  document.getElementById('loginPage').style.display = 'none';
  document.getElementById('mainApp').style.display = 'flex';
  await loadProviderNav();
  navTo(page, {replaceUrl});
}

async function doLogin() {
  const pwd = document.getElementById('loginPwd').value;
  const remember = document.getElementById('loginRemember').checked;
  const errEl = document.getElementById('loginErr');
  const btn = document.querySelector('#loginPage .btn');
  if (!pwd) { errEl.textContent = '请输入密码'; return; }
  btn.disabled = true; errEl.textContent = '';
  try {
    const r = await fetch('/admin/login', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({password:pwd})
    });
    const data = await r.json();
    if (!r.ok) { errEl.textContent = data.detail || '登录失败'; btn.disabled = false; return; }
    S.token = data.token;
    _persistToken(data.token, remember);
    if (_authChannel) _authChannel.postMessage({type: 'login', token: data.token, remember});
    await enterApp(pathToPage(), false);
  } catch(e) { errEl.textContent = '网络错误: '+e.message; btn.disabled = false; }
}

async function doLogout() {
  const token = S.token;
  try {
    if (token) await fetch('/admin/logout', {method:'POST',headers:{'Authorization':'Bearer '+token}});
  } catch(e) {}
  clearLoginState();
}

// ==================== 修改密码 ====================
function showChangePwd() {
  openModal('修改管理员密码', `
    <div class="form-group"><label>旧密码</label><input type="password" id="cpOld" placeholder="输入当前密码"></div>
    <div class="form-group"><label>新密码</label><input type="password" id="cpNew" placeholder="至少4位"></div>
    <div class="form-group"><label>确认新密码</label><input type="password" id="cpNew2" placeholder="再次输入"></div>
  `, async () => {
    const old = document.getElementById('cpOld').value;
    const n1 = document.getElementById('cpNew').value;
    const n2 = document.getElementById('cpNew2').value;
    if (!old) throw new Error('请输入旧密码');
    if (n1.length < 4) throw new Error('新密码至少4位');
    if (n1 !== n2) throw new Error('两次新密码不一致');
    await api('/admin/change-password', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({old_password:old,new_password:n1})});
    toast('密码修改成功', 'success');
  });
}

window.addEventListener('popstate', () => {
  if (!S.token) return;
  navTo(pathToPage(), {updateUrl:false});
});

// ==================== 导航 ====================
function navTo(page, opts={}) {
  const replaceUrl = !!opts.replaceUrl;
  const updateUrl = opts.updateUrl !== false;
  S.page = page; S.filter = 'all'; S.search = '';
  if (updateUrl) syncPageUrl(page, replaceUrl);
  $$('.nav-item').forEach(e => e.classList.remove('active'));
  const navItem = document.querySelector(`.nav-item[data-page="${page}"]`);
  if (navItem) navItem.classList.add('active');
  const titles = {dashboard:['仪表盘','服务概览 & 渠道状态'],'main-config':['主配置','config.json'],'channels':['渠道','渠道列表、状态与管理'],'custom-channel-create':['创建自定义渠道','创建后会作为独立渠道出现在列表中'],'balance-methods':['余额方式','余额查询方式与解析规则'],'relay-sites':['中转站','签到、余额、分组、Key 与渠道关联'],'request-logs':['请求日志','请求、响应、重试与异常详情'],'data-dashboard':['数据看板','调用与消耗分布'],'api-keys':['API Keys','密钥管理'],'proxy-pool':['代理池','代理服务器管理'],'model-routing':['模型路由/分组','模型专用线路、API Key 线路与模型组'],'model-metadata':['模型广场','模型可用性、渠道映射与元数据管理'],'test-model':['测试模型','选择模型与测试类型进行调用测试'],'usage-guide':['使用方法','接口、入参与可用模型']};
  const [t,s] = titles[page]||[page,''];
  document.getElementById('pageTitle').textContent = t;
  document.getElementById('pageSub').textContent = s;
  switch(page) {
    case 'dashboard': renderDashboard(); break;
    case 'main-config': renderMainConfig(); break;
    case 'channels': renderChannelsPage(); break;
    case 'custom-channel-create': renderCustomCreatePage(); break;
    case 'balance-methods': renderBalanceMethodsPage(); break;
    case 'relay-sites': renderRelaySitesPage(); break;
    case 'request-logs': renderRequestLogsShell(); break;
    case 'data-dashboard': renderDataDashboardPage(); break;
    case 'api-keys': renderApiKeys(); break;
    case 'proxy-pool': renderProxyPoolPage(); break;
    case 'model-routing': renderModelRoutingPage(); break;
    case 'model-metadata': renderModelMetadataPage(); break;
    case 'test-model': renderTestModelPage(); break;
    case 'usage-guide': renderUsageGuidePage(); break;
    default: renderProviderDetail(page);
  }
}

async function loadProviderNav(refresh=true) {
  if (refresh) await loadProviders();
  const nav = document.getElementById('sidebarNav');
  $$('.nav-provider', nav).forEach(e => e.remove());
}

// ==================== 渠道页面 ====================
function channelModelId(model) {
  if (typeof model === 'string') return model;
  if (!model || typeof model !== 'object') return '';
  const value = model.id ?? model.model_id ?? model.name;
  return typeof value === 'string' ? value : '';
}

function channelModelValues() {
  return [...new Set((S.providers || []).flatMap(p => (p.models || []).map(channelModelId).filter(Boolean)))].sort();
}

function channelHasModel(provider, model) {
  if (!model) return true;
  return (provider.models || []).some(m => channelModelId(m) === model);
}

function channelProtocolOptions() {
  return [
    ['openai', 'OpenAI 兼容'],
    ['anthropic', 'Anthropic 兼容'],
    ['responses', 'OpenAI Responses API'],
  ];
}

async function renderChannelsPage() {
  await loadProviders();
  const f = S.channelFilters || {name:'',status:'',type:'',protocol:'',model:'',sortBy:'updated_at',sortDir:'desc'};
  S.channelFilters = f;
  const modelValues = channelModelValues();
  const protocolOptions = channelProtocolOptions();
  document.getElementById('content').innerHTML = `<div class="card"><div class="card-header"><h3>渠道 <span id="channelCount" class="meta" style="margin-left:6px;font-weight:400"></span></h3>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end">
      <button class="btn primary sm" onclick="showQuickCustomChannel()">快捷添加</button>
      <button class="btn primary sm" onclick="navTo('custom-channel-create')">+ 添加自定义渠道</button>
    </div>
  </div><div class="card-body">
    <div class="toolbar-panel">
      <div class="channel-filters">
      <input id="channelNameFilter" placeholder="按名字/备注筛选" value="${escAttr(f.name || '')}" oninput="S.channelFilters.name=this.value;renderChannelCards()">
      <select id="channelStatusFilter" onchange="S.channelFilters.status=this.value;renderChannelCards()">
        <option value="">全部状态</option><option value="ok" ${f.status==='ok'?'selected':''}>正常</option><option value="requesting" ${f.status==='requesting'?'selected':''}>正在请求</option><option value="cooldown" ${f.status==='cooldown'?'selected':''}>冷却</option><option value="error" ${f.status==='error'?'selected':''}>异常</option><option value="disabled" ${f.status==='disabled'?'selected':''}>禁用</option>
      </select>
      <select id="channelTypeFilter" onchange="S.channelFilters.type=this.value;renderChannelCards()">
        <option value="">全部类型</option><option value="builtin" ${f.type==='builtin'?'selected':''}>内置</option><option value="custom" ${f.type==='custom'?'selected':''}>自定义</option><option value="modelscope" ${f.type==='modelscope'?'selected':''}>ModelScope</option>
      </select>
      <select id="channelProtocolFilter" onchange="S.channelFilters.protocol=this.value;renderChannelCards()">
        <option value="">全部自定义协议</option>
        ${protocolOptions.map(([value, label]) => `<option value="${escAttr(value)}" ${f.protocol===value?'selected':''}>${esc(label)}</option>`).join('')}
      </select>
      ${searchSelectHtml({id:'channelModelFilter', value:f.model||'', placeholder:'全部模型', options:modelValues, clearable:true, onChange:'S.channelFilters.model=this.value;renderChannelCards()'})}
      <select id="channelSortBy" onchange="S.channelFilters.sortBy=this.value;renderChannelCards()">
        <option value="updated_at" ${f.sortBy==='updated_at'?'selected':''}>按更新时间</option>
        <option value="name" ${f.sortBy==='name'?'selected':''}>按渠道名称</option>
        <option value="account_count" ${f.sortBy==='account_count'?'selected':''}>按账号总数</option>
        <option value="enabled_account_count" ${f.sortBy==='enabled_account_count'?'selected':''}>按可用账号数</option>
      </select>
      <select id="channelSortDir" onchange="S.channelFilters.sortDir=this.value;renderChannelCards()">
        <option value="desc" ${f.sortDir!=='asc'?'selected':''}>倒序</option>
        <option value="asc" ${f.sortDir==='asc'?'selected':''}>升序</option>
      </select>
      </div>
    </div>
    <div id="channelCards" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px"></div>
  </div></div>`;
  renderChannelCards();
}

function renderChannelCards() {
  const filters = S.channelFilters || {name:'',status:'',type:'',protocol:'',model:'',sortBy:'updated_at',sortDir:'desc'};
  const nameFilter = (filters.name || '').trim().toLowerCase();
  const statusFilter = filters.status || '';
  const typeFilter = filters.type || '';
  const protocolFilter = filters.protocol || '';
  const modelFilter = filters.model || '';
  const sortBy = filters.sortBy || 'updated_at';
  const sortDir = filters.sortDir === 'asc' ? 'asc' : 'desc';
  const statusOf = (p) => {
    if (!p.enabled) return 'disabled';
    if ((p.requesting_account_count || 0) > 0) return 'requesting';
    if ((p.enabled_account_count || 0) > 0 && (p.auth_account_count || 0) === 0) return 'error';
    if ((p.cooldown_account_count || 0) > 0) return 'cooldown';
    return 'ok';
  };
  const sortValue = (p) => {
    if (sortBy === 'name') return (p.name || '').toLowerCase();
    if (sortBy === 'account_count') return Number(p.account_count ?? ((p.enabled_account_count || 0) + (p.disabled_account_count || 0)));
    if (sortBy === 'enabled_account_count') return Number(p.enabled_account_count || 0);
    return Number(p.updated_at_ts || 0);
  };
  const filteredProviders = S.providers.filter(p => {
    const haystack = `${p.name || ''} ${p.remark || ''}`.toLowerCase();
    if (nameFilter && !haystack.includes(nameFilter)) return false;
    if (statusFilter && statusOf(p) !== statusFilter) return false;
    if (typeFilter && getChannelViewType(p) !== typeFilter) return false;
    if (protocolFilter && (getChannelViewType(p) !== 'custom' || (p.protocol || 'openai') !== protocolFilter)) return false;
    if (modelFilter && !channelHasModel(p, modelFilter)) return false;
    return true;
  }).sort((a, b) => {
    const av = sortValue(a);
    const bv = sortValue(b);
    const primaryResult = typeof av === 'string' || typeof bv === 'string' ? String(av).localeCompare(String(bv)) : av - bv;
    if (primaryResult !== 0) return sortDir === 'asc' ? primaryResult : -primaryResult;
    return String(a.name || '').localeCompare(String(b.name || ''));
  });
  const htmlRows = filteredProviders.map(p => {
    const protocol = p.protocol || (getChannelViewType(p) === 'custom' ? 'openai' : '');
    const protocolText = getChannelViewType(p) === 'custom' ? ` · ${esc(protocol)}` : '';
    const authOk = p.auth_account_count || 0;
    const total = p.enabled_account_count || 0;
    const cooldown = p.cooldown_account_count || 0;
    const off = p.disabled_account_count || 0;
    const modelCount = (p.models || []).length;
    const status = statusOf(p);
    const titleCls = status === 'ok' ? 'ok' : 'err';
    const disabledHint = status === 'disabled' ? '<span style="font-size:11px;color:var(--red);font-weight:500;margin-left:6px">已禁用</span>' : status === 'error' ? '' : '';
    const statusBadge = status === 'disabled' ? '<span class="tag off">禁用</span>' : status === 'error' ? '<span class="tag err">异常</span>' : status === 'cooldown' ? '<span class="tag warn">冷却</span>' : status === 'requesting' ? '<span class="tag warn">正在请求</span>' : '<span class="tag on">正常</span>';
    return `<div class="provider-card">
      <div class="card-top">
        <div style="min-width:0">
          <div class="card-title ${titleCls}">${esc(p.remark || p.name)}${disabledHint}</div>
          <div class="card-meta">${p.remark ? esc(p.name) + ' · ' : ''}${providerTypeLabel(p)}${protocolText}</div>
        </div>
        <div class="card-actions">
          <button class="btn sm" onclick="navTo(${escAttr(JSON.stringify(p.name))})">管理</button>
          ${p.custom_channel?`<button class="btn sm danger" onclick="deleteProviderChannel(${escAttr(JSON.stringify(p.name))})">删除</button>`:''}
        </div>
      </div>
      <div class="card-meta" style="display:flex;gap:10px;flex-wrap:wrap;margin-top:10px">
        <span>账号 ${authOk}/${total}</span>
        <span>模型 ${modelCount}</span>
        ${cooldown>0?`<span style="color:var(--yellow)">冷却 ${cooldown}</span>`:''}
        ${off>0?`<span style="color:var(--text2)">停用 ${off}</span>`:''}
      </div>
      <div class="card-models">${renderModelTags(p.models || [], 10)}</div>
    </div>`;
  }).join('');
  const countEl = document.getElementById('channelCount');
  if (countEl) countEl.textContent = `${filteredProviders.length}/${S.providers.length}`;
  const cardsEl = document.getElementById('channelCards');
  if (cardsEl) cardsEl.innerHTML = htmlRows || `<div class="empty">${modelFilter ? '没有支持该模型的渠道' : '无匹配渠道'}</div>`;
}

async function deleteProviderChannel(name) {
  const p = S.providers.find(x => x.name === name) || {name};
  const label = p.remark ? `${p.remark} (${name})` : name;
  if (!confirm(`确定删除渠道 ${label}？\n将同时删除渠道账号、渠道模型列表，并清理相关路由/API Key 过滤引用。此操作不可恢复。`)) return;
  await api(`/admin/providers/${encodeURIComponent(name)}`, {method:'DELETE'});
  toast('渠道已删除', 'success');
  delete S.providerDetails[name];
  await loadProviders();
  await loadProviderNav(false);
  renderChannelsPage();
}

// ==================== 仪表盘 ====================
function toggleHideDisabledProviders(checked) {
  S.hideDisabledProviders = !!checked;
  localStorage.setItem('hideDisabledProviders', checked ? '1' : '0');
  loadProviderNav(false);
  if (S.page === 'channels') renderChannelsPage();
  else renderDashboard();
}

async function renderDashboard() {
  await loadProviders();
  const [stats, mainCfg, logs] = await Promise.all([
    api('/admin/stats'),
    api('/admin/config/main'),
    api('/admin/recent-logs?limit=20'),
  ]);
  S.stats = stats;
  const activeAccounts = S.providers.reduce((s,p) => s + (p.auth_account_count || 0), 0);
  const totalReq = Number(S.stats.total_requests || 0);
  const logRows = logs.map(l => {
    const timeStr = new Date(l.time*1000).toLocaleTimeString();
    let statusTag;
    if (l.status === 'ok') statusTag = '<span class="tag on">OK</span>';
    else if (l.status === 'requesting') statusTag = '<span class="tag warn">请求中</span>';
    else if (l.status === 'cancelled') statusTag = '<span class="tag off">已取消</span>';
    else statusTag = `<span class="tag err">${l.error||l.status}</span>`;
    const shortKey = l.api_key ? l.api_key.slice(0,12)+'...' : '?';
    return `<tr style="font-size:12px;border-bottom:1px solid var(--border)">
      <td style="padding:5px 8px;color:var(--text2);white-space:nowrap">${timeStr}</td>
      <td style="padding:5px 8px;font-family:var(--fontM);font-size:11px">${shortKey}</td>
      <td style="padding:5px 8px;text-align:center"><span class="tag" title="${escAttr(l.client_type || 'unknown')}" style="font-size:10px;padding:1px 6px;background:rgba(105,113,128,.12);color:var(--text2)">${esc(clientTypeLabel(l.client_type || 'unknown'))}</span></td>
      <td style="padding:5px 8px;font-family:var(--fontM);font-size:11px;color:var(--blue)">${l.model||'?'}</td>
      <td style="padding:5px 8px;font-size:11px">${l.endpoint||''}</td>
      <td style="padding:5px 8px">${statusTag}</td>
      <td style="padding:5px 8px;text-align:center;font-family:var(--fontM);font-size:11px">${l.prompt_tokens||0}</td>
      <td style="padding:5px 8px;text-align:center;font-family:var(--fontM);font-size:11px">${l.completion_tokens||0}</td>
    </tr>`;
  }).join('');

  document.getElementById('content').innerHTML = `
    <div class="stat-grid" style="grid-template-columns:repeat(3,1fr)">
      <div class="stat-card"><div class="num" style="color:var(--green)">${activeAccounts}</div><div class="label">可用账号</div></div>
      <div class="stat-card"><div class="num" style="color:#a371f7">${S.stats.models_count}</div><div class="label">模型总数</div></div>
      <div class="stat-card"><div class="num" style="color:var(--yellow)">${totalReq.toLocaleString()}</div><div class="label">累计请求</div></div>
    </div>
    <div class="card" style="margin-top:18px"><div class="card-header"><h3>服务配置概览</h3></div><div class="card-body">
      <div class="kv-row"><span class="key">端口</span><span class="val">${mainCfg.server?.port||8001}</span></div>
      <div class="kv-row"><span class="key">日志级别</span><span class="val">${mainCfg.logging?.level||'DEBUG'}</span></div>
      <div class="kv-row"><span class="key">API Key 验证</span><span class="val">${mainCfg.api_keys?.enabled?'<span class="tag on">● 启用</span>':'<span class="tag off">● 关闭</span>'}</span></div>
      <div class="kv-row"><span class="key">模型刷新</span><span class="val">${mainCfg.model_refresh?.enabled!==false?`<span class="tag on">● 启用 ${mainCfg.model_refresh?.interval_minutes||30}min</span>`:'<span class="tag off">● 关闭</span>'}</span></div>
      <div class="kv-row"><span class="key">消息清理</span><span class="val">${mainCfg.message_delete?.enabled!==false?`<span class="tag on">● 启用 ${mainCfg.message_delete?.interval_minutes||30}min</span>`:'<span class="tag off">● 关闭</span>'}</span></div>
      <div class="kv-row"><span class="key">系统调试</span><span class="val">${mainCfg.system?.debug?'<span class="tag on">● 开启</span>':'<span class="tag off">● 关闭</span>'}</span></div>
    </div></div>
    <div class="card"><div class="card-header"><h3>最近请求日志</h3><span class="meta">最近 ${logs.length} 条</span></div><div class="card-body" style="padding:0;overflow-x:auto">
      <table style="width:100%;border-collapse:collapse">
        <thead><tr style="font-size:11px;color:var(--text2);text-align:center;background:var(--bg3)">
          <th style="padding:7px 8px;font-weight:500">时间</th>
          <th style="padding:7px 8px;font-weight:500">API Key</th>
          <th style="padding:7px 8px;font-weight:500">客户端</th>
          <th style="padding:7px 8px;font-weight:500">模型</th>
          <th style="padding:7px 8px;font-weight:500">端点</th>
          <th style="padding:7px 8px;font-weight:500">状态</th>
          <th style="padding:7px 8px;text-align:center;font-weight:500">输入Token</th>
          <th style="padding:7px 8px;text-align:center;font-weight:500">输出Token</th>
        </tr></thead>
        <tbody>${logRows||'<tr><td colspan="8" style="padding:20px;text-align:center;color:var(--text2)">暂无请求记录</td></tr>'}</tbody>
      </table>
    </div></div>`;
}

// ==================== 渠道详情 ====================
// 渠道类型判断
function getChannelViewType(p) {
  if (p.type === 'modelscope') return 'modelscope';
  if (p.custom_channel) return 'custom';
  return 'builtin';
}

function renderChannelLayout(name, p, viewType, ctx) {
  return `<div class="channel-detail-grid">
    ${renderChannelConfig(name, p, viewType, ctx)}
    ${renderLimitPolicyCard(name, ctx.limitPolicy, ctx.balanceMethods)}
    ${renderModelConfig(name, p, viewType, ctx)}
  </div>`;
}

function renderChannelConfig(name, p, viewType, ctx) {
  const {okAccounts, enabledAccounts, initFailed, statusBadge} = ctx;
  
  switch (viewType) {
    case 'builtin':
      return buildBuiltinChannelConfig(name, p, ctx);
    case 'modelscope':
      return buildModelscopeChannelConfig(name, p, ctx);
    case 'custom':
      return buildCustomChannelConfig(name, p, ctx);
    default:
      return '<div class="card"><div class="card-body">未知渠道类型</div></div>';
  }
}

function buildBuiltinChannelConfig(name, p, ctx) {
  const {okAccounts, enabledAccounts, initFailed, statusBadge} = ctx;
  const cloudflareAutoUpdate = name === 'cloudflare' ? `<div class="kv-col">
      <span class="key">定时更新模型列表<span class="hint-tip" data-tip="开启后定时从 Cloudflare 拉取上游模型列表；关闭后仅使用已配置模型。">?</span></span>
      <div style="margin-top:4px">${toggleHtml(p.auto_update_models === true, 'autoUpdateModelsToggle')}</div>
    </div>` : '';
  return `<div class="card" style="height:100%;width:100%;display:flex;flex-direction:column"><div class="card-header"><h3>渠道配置 ${statusBadge}</h3>
    <div style="display:flex;align-items:center;gap:8px">
      <button class="btn primary sm" onclick="saveChannelConfig('${name}')">保存</button>
      ${toggleHtml(p.enabled, 'provEnabledToggle', 'on')}
      <span style="font-size:12px">${p.enabled?'启用':'禁用'}</span>
    </div>
  </div><div class="card-body provider-summary-grid">
    <div class="kv-col">
      <span class="key">渠道类型</span>
      <span class="val">内置渠道</span>
    </div>
    <div class="kv-col">
      <span class="key">账号状态</span>
      <span class="val">${okAccounts}/${enabledAccounts} 可用 ${initFailed ? '<span class="status-badge err" style="margin-left:8px">初始化失败</span>' : ''}</span>
    </div>
    <div class="kv-col">
      <span class="key">账号默认优先级</span>
      <input type="number" id="prioVal" value="${p.account_priority ?? 0}" style="width:100%;margin-top:4px">
    </div>
    <div class="kv-col">
      <span class="key">账号默认权重</span>
      <input type="number" id="weightVal" value="${p.account_weight ?? 0}" style="width:100%;margin-top:4px">
    </div>
    <div class="kv-col">
      <span class="key">流式支持</span>
      <span class="val">${p.supports_stream === false ? '否' : '是'}</span>
    </div>
    <div class="kv-col">
      <span class="key">自动清理过期对话</span>
      <div style="margin-top:4px">${toggleHtml(p.clear_conversation?.enabled, 'clearConvToggle')}</div>
    </div>
    <div class="kv-col">
      <span class="key">过期对话清理阈值（小时）</span>
      <input type="number" id="clearConvAge" value="${p.clear_conversation?.max_age_hours||2}" style="width:100%;margin-top:4px" placeholder="小时">
    </div>
    ${cloudflareAutoUpdate}
  </div></div>`;
}

function buildModelscopeChannelConfig(name, p, ctx) {
  const {okAccounts, enabledAccounts, initFailed, statusBadge} = ctx;
  return `<div class="card"><div class="card-header"><h3>渠道配置 ${statusBadge}</h3>
    <div style="display:flex;align-items:center;gap:8px">
      <button class="btn primary sm" onclick="saveChannelConfig('${name}')">保存</button>
      ${toggleHtml(p.enabled, 'provEnabledToggle', 'on')}
      <span style="font-size:12px">${p.enabled?'启用':'禁用'}</span>
    </div>
  </div><div class="card-body provider-summary-grid single">
    <div class="kv-col">
      <span class="key">渠道备注</span>
      <span class="val">${esc(p.remark || '-')}</span>
    </div>
    <div class="kv-col">
      <span class="key">协议 / 地址</span>
      <span class="val">${p.protocol ? `${esc(p.protocol)} · ${esc(p.base_url || '')}` : '-'}</span>
    </div>
    <div class="kv-col">
      <span class="key">账号状态</span>
      <span class="val">${okAccounts}/${enabledAccounts} 可用 ${initFailed ? '<span class="status-badge err" style="margin-left:8px">初始化失败</span>' : ''}</span>
    </div>
    <div class="kv-col">
      <span class="key">每日请求限额 (RPM)</span>
      <span class="val" style="font-family:var(--fontM);font-weight:600;color:var(--blue)">2000</span>
      <div style="font-size:11px;color:var(--text2);margin-top:2px">每账号每日请求硬编码限制</div>
    </div>
  </div></div>`;
}

function buildCustomChannelConfig(name, p, ctx) {
  const {okAccounts, enabledAccounts, initFailed, statusBadge} = ctx;
  return `<div class="card"><div class="card-header"><h3>渠道配置 ${statusBadge}</h3>
    <div style="display:flex;align-items:center;gap:8px">
      <button class="btn sm" onclick="showCustomConfig('${name}')">编辑基础配置</button>
      <button class="btn primary sm" onclick="saveChannelConfig('${name}')">保存</button>
      ${toggleHtml(p.enabled, 'provEnabledToggle', 'on')}
      <span style="font-size:12px">${p.enabled?'启用':'禁用'}</span>
    </div>
  </div><div class="card-body provider-summary-grid">
    <div class="kv-col">
      <span class="key">渠道备注</span>
      <span class="val">${esc(p.remark || '-')}</span>
    </div>
    <div class="kv-col">
      <span class="key">账号状态</span>
      <span class="val">${okAccounts}/${enabledAccounts} 可用 ${initFailed ? '<span class="status-badge err" style="margin-left:8px">初始化失败</span>' : ''}</span>
    </div>
    <div class="kv-col">
      <span class="key">协议</span>
      <span class="val">${esc(p.protocol || '-')}</span>
    </div>
    <div class="kv-col">
      <span class="key">上游地址</span>
      <span class="val" title="${escAttr(p.base_url || '')}">${esc(p.base_url || '-')}</span>
    </div>
    <div class="kv-col">
      <span class="key">定时更新模型列表</span>
      <span class="val">${p.auto_update_models === true ? '已开启' : '已关闭'}</span>
    </div>
    <div class="kv-col">
      <span class="key">请求超时时间</span>
      <span class="val">${esc(p.timeout || 600)} 秒</span>
    </div>
    <div class="kv-col">
      <span class="key">余额检查</span>
      <span class="val">${p.balance?.enabled ? '已启用' : '未启用'}</span>
    </div>
    <div class="kv-col">
      <span class="key">健康检查</span>
      <span class="val">${p.health_check?.enabled ? `每 ${esc(p.health_check.interval_minutes || 30)} 分钟` : '未启用'}</span>
    </div>
  </div></div>`;
}

function renderCooldownRows(policy={}, ensureError=true) {
  const normalized = policy && typeof policy === 'object' ? policy : {429:'60', error:'60'};
  const entries = Object.entries(normalized);
  if (ensureError && !entries.some(([k]) => String(k).toLowerCase() === 'error')) entries.push(['error', '60']);
  return entries.map(([codes, seconds]) => `<tr class="cooldown-row">
    <td style="padding:6px"><input class="cooldown-codes" value="${escAttr(codes)}" ${String(codes).toLowerCase()==='error'?'disabled':''} placeholder="429 或 500,502"></td>
    <td style="padding:6px"><input type="number" class="cooldown-seconds" value="${escAttr(seconds)}" placeholder="60 / -1 / -2"><div class="form-hint">-1 当天不可用；-2 禁用账号</div></td>
    <td style="padding:6px;white-space:nowrap">${String(codes).toLowerCase()==='error'?'<span class="tag">必需</span>':'<button class="btn sm danger" onclick="this.closest(\'tr\').remove()">删除</button>'}</td>
  </tr>`).join('');
}

function addCooldownRow() {
  const body = document.getElementById('lpCooldownRows');
  if (!body) return;
  body.insertAdjacentHTML('beforeend', renderCooldownRows({'429':'60'}, false));
}

function collectCooldownPolicy() {
  const rows = Array.from(document.querySelectorAll('#lpCooldownRows .cooldown-row'));
  const policy = {};
  for (const row of rows) {
    const codes = row.querySelector('.cooldown-codes').value.trim().toLowerCase();
    const seconds = row.querySelector('.cooldown-seconds').value.trim() || '0';
    if (!codes) continue;
    if (!/^-?\d+$/.test(seconds)) throw new Error('冷却秒数必须是整数');
    const n = parseInt(seconds, 10);
    if (n < -2) throw new Error('冷却秒数只能为 -2、-1 或大于等于 0');
    policy[codes] = String(n);
  }
  if (!Object.prototype.hasOwnProperty.call(policy, 'error')) policy.error = '60';
  return policy;
}

async function saveLimitPolicyCard(name, refresh=true) {
  const payload = {
    enabled: document.getElementById('lpEnabled').value === 'true',
    account_rpm: parseIntField('lpRpm', 0),
    account_tpm: parseIntField('lpTpm', 0),
    model_tpm: parseIntField('lpModelTpm', 0),
    account_concurrent: parseIntField('lpConcurrent', 0),
    balance_enabled: document.getElementById('lpBalanceEnabled').value === 'true',
    balance_method_id: document.getElementById('lpBalanceMethod').value || null,
    balance_min_value: parseFloat(document.getElementById('lpBalanceMin').value || '0'),
    balance_cache_ttl_seconds: parseIntField('lpBalanceTtl', 300),
    cooldown_policy: collectCooldownPolicy(),
  };
  await api(`/admin/providers/${encodeURIComponent(name)}/limit-policy`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  toast('限制策略已保存', 'success');
  if (refresh) await refreshProviderPage(name);
}

function formatLimitValue(value) {
  const n = Number(value || 0);
  return n > 0 ? String(n) : '不限';
}

function summarizeCooldownPolicy(policy={}) {
  const entries = Object.entries(policy && typeof policy === 'object' ? policy : {});
  if (!entries.length) return '默认';
  return entries.map(([codes, seconds]) => {
    const n = parseInt(seconds, 10);
    const text = n === -2 ? '禁用账号' : (n === -1 ? '当天不可用' : `${Number.isFinite(n) ? n : 0}s`);
    return `${codes}:${text}`;
  }).join(' · ');
}

function renderLimitSummaryItem(label, value, hint='', cls='') {
  return `<div class="limit-summary-item ${escAttr(cls)}"><div class="label">${label}</div><div class="value" title="${escAttr(value)}">${esc(value)}</div>${hint ? `<div class="hint">${esc(hint)}</div>` : ''}</div>`;
}

function renderLimitPolicyEditor(policy, methods=[]) {
  const methodOptions = ['<option value="">不选择</option>'].concat((methods || []).map(m => `<option value="${escAttr(m.id)}" ${String(policy.balance_method_id || '')===String(m.id)?'selected':''}>${esc(m.name)} (${esc(m.type)})</option>`)).join('');
  const cooldownRows = renderCooldownRows(policy.cooldown_policy || {429:'60', error:'60'});
  return `<div class="policy-editor-grid">
    <div class="form-group"><label>启用策略</label><select id="lpEnabled"><option value="true" ${policy.enabled!==false?'selected':''}>启用</option><option value="false" ${policy.enabled===false?'selected':''}>关闭</option></select></div>
    <div class="form-group"><label>账号 RPM</label><input type="number" id="lpRpm" value="${policy.account_rpm || 0}"></div>
    <div class="form-group"><label>账号 TPM</label><input type="number" id="lpTpm" value="${policy.account_tpm || 0}"></div>
    <div class="form-group"><label>模型 TPM</label><input type="number" id="lpModelTpm" value="${policy.model_tpm || 0}"></div>
    <div class="form-group"><label>账号并发</label><input type="number" id="lpConcurrent" value="${policy.account_concurrent || 0}"></div>
    <div class="form-group"><label>余额限制</label><select id="lpBalanceEnabled"><option value="false" ${policy.balance_enabled!==true?'selected':''}>关闭</option><option value="true" ${policy.balance_enabled===true?'selected':''}>开启</option></select></div>
    <div class="form-group wide"><label>余额方式</label><select id="lpBalanceMethod">${methodOptions}</select><div class="form-hint">可在左侧“余额方式”页面维护。</div></div>
    <div class="form-group"><label>最低余额 / remaining</label><input type="number" id="lpBalanceMin" value="${policy.balance_min_value ?? 0}"></div>
    <div class="form-group"><label>余额检查缓存时间（秒）</label><input type="number" id="lpBalanceTtl" value="${policy.balance_cache_ttl_seconds || 300}"><div class="form-hint">缓存余额检查结果；未过期时不会重复查询余额，默认 300 秒。</div></div>
    <div class="form-group full"><label>冷却策略</label><div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr style="color:var(--text2);border-bottom:1px solid var(--border)"><th style="padding:6px;text-align:left">状态码组合</th><th style="padding:6px;text-align:left">冷却秒数</th><th style="padding:6px;text-align:left">操作</th></tr></thead><tbody id="lpCooldownRows">${cooldownRows}</tbody></table></div><button class="btn sm" style="margin-top:8px" onclick="addCooldownRow()">+ 添加状态码组</button><div class="form-hint">状态码可写 429 或 500,502；error 不可删除，未命中状态码或异常时使用 error；-1 表示当天不可用；-2 表示直接禁用账号。</div></div>
  </div>`;
}

function renderLimitPolicyCard(name, policy, methods=[]) {
  if (!policy) {
    return `<div class="card"><div class="card-header"><h3>限制策略</h3></div><div class="card-body"><div class="empty">限制策略加载失败</div></div></div>`;
  }
  const balanceText = policy.balance_enabled === true ? '开启' : '关闭';
  const cooldownText = summarizeCooldownPolicy(policy.cooldown_policy || {429:'60', error:'60'});
  return `<div class="card"><div class="card-header"><h3>限制策略</h3><button class="btn sm" onclick="showLimitPolicy(${escAttr(JSON.stringify(name))})">编辑</button></div><div class="card-body">
    <div class="limit-summary-grid">
      ${renderLimitSummaryItem('策略状态', policy.enabled!==false?'启用':'关闭')}
      ${renderLimitSummaryItem('账号 RPM', formatLimitValue(policy.account_rpm))}
      ${renderLimitSummaryItem('账号 TPM', formatLimitValue(policy.account_tpm))}
      ${renderLimitSummaryItem('模型 TPM', formatLimitValue(policy.model_tpm))}
      ${renderLimitSummaryItem('账号并发', formatLimitValue(policy.account_concurrent))}
      ${renderLimitSummaryItem('余额限制', balanceText)}
      ${renderLimitSummaryItem('冷却策略', cooldownText, '', 'wide')}
    </div>
  </div></div>`;
}

async function showLimitPolicy(name) {
  const p = S.providers.find(x => x.name === name) || await loadProviderDetail(name);
  const [policy, methods] = await Promise.all([
    api(`/admin/providers/${encodeURIComponent(name)}/limit-policy`),
    api('/admin/balance-methods').catch(() => []),
  ]);
  openModal(`限制策略 - ${esc(p?.remark || name)}`, renderLimitPolicyEditor(policy, methods), async () => saveLimitPolicyCard(name, true));
}

function balanceMethodForm(m={}) {
  const type = m.type || 'headers';
  return `<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px">
    <div class="form-group"><label>名称</label><input id="bmName" value="${escAttr(m.name || '')}" ${m.builtin?'disabled':''}></div>
    <div class="form-group"><label>类型</label><select id="bmType" ${m.builtin?'disabled':''} onchange="updateBalanceMethodHints()"><option value="headers" ${type==='headers'?'selected':''}>Headers 映射</option><option value="json_path" ${type==='json_path'?'selected':''}>JSON Path</option><option value="usage" ${type==='usage'?'selected':''}>/v1/usage</option><option value="subscription" ${type==='subscription'?'selected':''}>Billing Subscription</option></select><div class="form-hint">Headers 读取响应头；JSON Path 读取响应体字段。</div></div>
    <div class="form-group"><label>启用</label><select id="bmEnabled" ${m.builtin?'disabled':''}><option value="true" ${m.enabled!==false?'selected':''}>启用</option><option value="false" ${m.enabled===false?'selected':''}>关闭</option></select></div>
    <div class="form-group"><label>请求方法</label><select id="bmMethod" ${m.builtin?'disabled':''}><option value="GET" ${(m.method||'GET')==='GET'?'selected':''}>GET</option><option value="POST" ${(m.method||'GET')==='POST'?'selected':''}>POST</option></select></div>
    <div class="form-group" style="grid-column:1/-1"><label>URL</label><input id="bmUrl" value="${escAttr(m.url || '')}" placeholder="{{base_url}}/v1/usage" ${m.builtin?'disabled':''}></div>
    <div class="form-group"><label>超时（秒）</label><input type="number" id="bmTimeout" value="${m.timeout_seconds || 20}" ${m.builtin?'disabled':''}></div>
    <div class="form-group"><label>变量</label><div class="form-hint" style="margin-top:8px;font-family:var(--fontM)">{{base_url}} {{username}} {{password}} {{api_key}}</div></div>
    <div class="form-group"><label>请求 Headers JSON</label><textarea id="bmHeaders" style="width:100%;min-height:110px;font-family:var(--fontM)" ${m.builtin?'disabled':''}>${esc(JSON.stringify(m.headers || {}, null, 2))}</textarea></div>
    <div class="form-group"><label>请求 Body JSON</label><textarea id="bmBody" style="width:100%;min-height:110px;font-family:var(--fontM)" ${m.builtin?'disabled':''}>${esc(JSON.stringify(m.body || null, null, 2))}</textarea></div>
    <div class="form-group"><label>Parser JSON</label><textarea id="bmParser" style="width:100%;min-height:130px;font-family:var(--fontM)" ${m.builtin?'disabled':''}>${esc(JSON.stringify(m.parser || {headers_mapping:{remaining:'x-ratelimit-remaining-requests'}}, null, 2))}</textarea><div id="bmParserHint" class="form-hint"></div></div>
    <div class="form-group"><label>Result Mapping JSON</label><textarea id="bmMapping" style="width:100%;min-height:130px;font-family:var(--fontM)" ${m.builtin?'disabled':''}>${esc(JSON.stringify(m.result_mapping || {}, null, 2))}</textarea><div class="form-hint">可映射 balance、remaining、is_valid、unit、usage、model_stats。</div></div>
  </div>`;
}

function updateBalanceMethodHints() {
  const type = document.getElementById('bmType')?.value || 'headers';
  const hint = document.getElementById('bmParserHint');
  if (!hint) return;
  hint.textContent = type === 'headers'
    ? '示例：{"headers_mapping":{"remaining":"x-ratelimit-remaining-requests"}}'
    : '示例：{"paths":{"balance":"data.balance","remaining":"data.remaining","is_valid":"data.valid"}}';
}

function collectBalanceMethodForm(id=null) {
  const parseJson = (el, fallback) => {
    const text = document.getElementById(el).value.trim();
    if (!text) return fallback;
    return JSON.parse(text);
  };
  return {
    ...(id ? {id} : {}),
    name: document.getElementById('bmName').value.trim(),
    type: document.getElementById('bmType').value || 'headers',
    enabled: document.getElementById('bmEnabled').value === 'true',
    method: document.getElementById('bmMethod').value,
    url: document.getElementById('bmUrl').value.trim(),
    timeout_seconds: parseIntField('bmTimeout', 20),
    headers: parseJson('bmHeaders', {}),
    body: parseJson('bmBody', null),
    parser: parseJson('bmParser', {}),
    result_mapping: parseJson('bmMapping', {}),
  };
}

async function renderBalanceMethodsPage() {
  const methods = await api('/admin/balance-methods');
  document.getElementById('content').innerHTML = `<div class="card"><div class="card-header"><h3>余额方式</h3><button class="btn primary sm" onclick="showBalanceMethodEditor()">+ 新增余额方式</button></div><div class="card-body" style="overflow-x:auto">
    <div class="form-hint" style="margin-bottom:12px">共 ${methods.length} 个余额查询方式；内置方式仅支持测试。</div>
    <table class="table-modern"><thead><tr><th>名称</th><th>类型</th><th>URL</th><th>状态</th><th>操作</th></tr></thead><tbody>
    ${methods.map(m => {
      const actions = m.builtin
        ? `<button class="btn sm" onclick="showBalanceMethodTest(${m.id})">测试</button> <span class="tag" style="color:var(--text2)">内置不可删除</span>`
        : `<button class="btn sm" onclick='showBalanceMethodEditor(${JSON.stringify(m).replace(/'/g,"&#39;")})'>编辑</button> <button class="btn sm" onclick="showBalanceMethodTest(${m.id})">测试</button> <button class="btn sm danger" onclick="deleteBalanceMethod(${m.id})">删除</button>`;
      return `<tr><td>${esc(m.name)}${m.builtin?' <span class="tag on">内置</span>':''}</td><td style="font-family:var(--fontM)">${esc(m.type)}</td><td style="font-family:var(--fontM);max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(m.url || '')}</td><td>${m.enabled?'<span class="tag on">启用</span>':'<span class="tag off">关闭</span>'}</td><td style="white-space:nowrap">${actions}</td></tr>`;
    }).join('') || '<tr><td colspan="5" class="empty">暂无余额方式</td></tr>'}
    </tbody></table></div></div>`;
}

function showBalanceMethodEditor(method=null) {
  const m = method || {};
  openModal(method ? `编辑余额方式 - ${esc(m.name)}` : '新增余额方式', balanceMethodForm(m), async () => {
    const payload = collectBalanceMethodForm(m.id || null);
    if (!payload.name) throw new Error('请填写名称');
    const url = m.id ? `/admin/balance-methods/${m.id}` : '/admin/balance-methods';
    await api(url, {method: m.id ? 'PUT' : 'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    toast('余额方式已保存', 'success');
    await renderBalanceMethodsPage();
  });
  updateBalanceMethodHints();
}

async function deleteBalanceMethod(id) {
  if (!confirm('确定删除这个余额方式？')) return;
  await api(`/admin/balance-methods/${id}`, {method:'DELETE'});
  toast('余额方式已删除', 'success');
  await renderBalanceMethodsPage();
}

async function showBalanceMethodTest(id) {
  await loadProviders();
  const providerOptions = S.providers.map(p => `<option value="${escAttr(p.name)}">${esc(p.name)}</option>`).join('');
  const html = `<div class="form-group"><label>渠道</label><select id="bmTestProvider">${providerOptions}</select></div><div class="form-group"><label>账号（可空，默认第一个）</label><input id="bmTestUsername" placeholder="username"></div><pre id="bmTestResult" style="background:var(--bg);padding:10px;border-radius:8px;max-height:260px;overflow:auto"></pre>`;
  openModal('测试余额方式', html, async () => {
    const provider_name = document.getElementById('bmTestProvider').value;
    const username = document.getElementById('bmTestUsername').value.trim();
    const r = await api(`/admin/balance-methods/${id}/test`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({provider_name, username})});
    document.getElementById('bmTestResult').textContent = JSON.stringify(r, null, 2);
    throw new Error('测试已完成，结果已显示');
  });
}

async function refreshAccountBalance(name, username) {
  const r = await api(`/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}/check-balance`, {method:'POST'});
  toast(r.ok ? '余额检测通过' : '余额不足或检测失败', r.ok ? 'success' : 'error');
  await refreshProviderAccounts(name);
}

async function clearAccountBalanceCache(name, username) {
  await api(`/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}/balance-cache`, {method:'DELETE'});
  toast('余额缓存已清除', 'success');
}

<<<<<<< HEAD
function providerModelThinkingOptions(mode = '') {
  return `
    <option value="" ${mode===''?'selected':''}>不设置</option>
    <option value="none" ${mode==='none'?'selected':''}>不思考</option>
    <option value="auto" ${mode==='auto'?'selected':''}>自动</option>
    <option value="thinking" ${mode==='thinking'?'selected':''}>思考</option>`;
}

function providerModelExtraSummary(row = {}) {
  const parts = [];
  if (parseInt(row.max_tokens || 0) > 0) parts.push(`max ${parseInt(row.max_tokens)}`);
  if (parseInt(row.account_tpm || row.tpm_per_account || 0) > 0) parts.push(`TPM ${parseInt(row.account_tpm || row.tpm_per_account)}`);
  if (row.thinking_mode) parts.push(`思考 ${row.thinking_mode}`);
  if (parseInt(row.thinking_max_tokens || row.max_thinking_tokens || 0) > 0) parts.push(`思考Token ${parseInt(row.thinking_max_tokens || row.max_thinking_tokens)}`);
  return parts.join(' · ');
}

function providerModelHiddenInputs(row = {}) {
  return `<input type="hidden" class="model-input-max-tokens" value="${escAttr(row.max_tokens || '')}">
    <input type="hidden" class="model-input-account-tpm" value="${escAttr(row.account_tpm || row.tpm_per_account || '')}">
    <input type="hidden" class="model-input-thinking-mode" value="${escAttr(row.thinking_mode || '')}">
    <input type="hidden" class="model-input-thinking-max-tokens" value="${escAttr(row.thinking_max_tokens || row.max_thinking_tokens || '')}">`;
}

function providerModelRowHtml(row = {}, custom = false) {
  const upstream = row.upstream_model_id || row.id || '';
  const effectiveModelId = row.model_id || upstream;
  const aliasDisplay = (effectiveModelId && effectiveModelId !== upstream) ? effectiveModelId : '';
  const removeAction = custom ? 'removeCcModelRow(this)' : "this.closest('tr').remove()";
  const copyAction = custom ? 'copyCcModelRow(this)' : 'copyModelRow(this)';
  const countHandler = custom ? ' oninput="updateCcModelCount()"' : '';
  const rowClass = custom ? ' class="cc-model-row"' : '';
  const extraSummary = providerModelExtraSummary(row);
  return `<tr${rowClass} style="border-bottom:1px solid rgba(255,255,255,.03)" data-upstream-id="${escAttr(upstream)}">
    <td style="padding:8px"><input class="model-input-id" value="${escAttr(upstream)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="上游模型 ID"${countHandler}></td>
    <td style="padding:4px 0;text-align:center;font-size:14px;color:var(--blue)">→</td>
    <td style="padding:8px"><input class="model-input-alias" value="${escAttr(aliasDisplay)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="模型 ID（留空 = 与上游同名）"${countHandler}></td>
    <td style="padding:8px;white-space:nowrap">
      ${providerModelHiddenInputs(row)}
      <button class="btn sm" onclick="editProviderModelExtra(this)" title="额外配置">配置</button>
      ${extraSummary ? `<span class="meta model-extra-summary" style="font-size:10px;margin:0 4px">${esc(extraSummary)}</span>` : '<span class="meta model-extra-summary"></span>'}
      <button class="btn sm ghost" onclick="${copyAction}" title="复制">📋</button>
      <button class="btn sm danger" onclick="${removeAction}" title="删除">×</button>
    </td>
  </tr>`;
}

function readProviderModelRow(tr) {
  const upstream = tr.querySelector('.model-input-id')?.value.trim();
  const aliasVal = tr.querySelector('.model-input-alias')?.value.trim();
  return {
    upstream_model_id: upstream,
    model_id: aliasVal || upstream,
    max_tokens: parseInt(tr.querySelector('.model-input-max-tokens')?.value) || null,
    account_tpm: parseInt(tr.querySelector('.model-input-account-tpm')?.value) || null,
    thinking_mode: tr.querySelector('.model-input-thinking-mode')?.value || '',
    thinking_max_tokens: parseInt(tr.querySelector('.model-input-thinking-max-tokens')?.value) || null,
  };
}

function editProviderModelExtra(btn) {
  const tr = btn.closest('tr');
  if (!tr) return;
  const row = readProviderModelRow(tr);
  openModal('模型额外配置', `
    <div class="form-row">
      <div class="form-group"><label>max_tokens</label><input type="number" id="pmMaxTokens" value="${escAttr(row.max_tokens || '')}" placeholder="不设置"></div>
      <div class="form-group"><label>每账号 TPM</label><input type="number" id="pmAccountTpm" value="${escAttr(row.account_tpm || '')}" placeholder="不设置"></div>
    </div>
    <div class="form-row">
      <div class="form-group"><label>思考等级</label><select id="pmThinkingMode">${providerModelThinkingOptions(row.thinking_mode)}</select></div>
      <div class="form-group"><label>最大思考 max_token</label><input type="number" id="pmThinkingMaxTokens" value="${escAttr(row.thinking_max_tokens || '')}" placeholder="不设置"></div>
    </div>
    <div class="form-hint">设置后渠道会按这里的值覆盖客户端参数。</div>
  `, async () => {
    tr.querySelector('.model-input-max-tokens').value = parseInt(document.getElementById('pmMaxTokens').value) || '';
    tr.querySelector('.model-input-account-tpm').value = parseInt(document.getElementById('pmAccountTpm').value) || '';
    tr.querySelector('.model-input-thinking-mode').value = document.getElementById('pmThinkingMode').value || '';
    tr.querySelector('.model-input-thinking-max-tokens').value = parseInt(document.getElementById('pmThinkingMaxTokens').value) || '';
    const summary = tr.querySelector('.model-extra-summary');
    if (summary) summary.textContent = providerModelExtraSummary(readProviderModelRow(tr));
  });
=======
function thinkingLevelOptions(selected='') {
  const options = [
    ['', '默认'],
    ['fast', '关闭 / Fast'],
    ['low', '低 / Low'],
    ['medium', '中 / Medium'],
    ['high', '高 / High'],
    ['auto', '自动 / Auto'],
  ];
  return options.map(([value, label]) => `<option value="${escAttr(value)}" ${String(selected||'').toLowerCase()===value?'selected':''}>${esc(label)}</option>`).join('');
>>>>>>> worktree-default-params-openai-transform
}

function renderModelConfig(name, p, viewType, ctx) {
  const rows = Array.isArray(p.provider_models) ? p.provider_models : [];
  const runtimeModels = (p.models || []).length ? (p.models || []) : rows.map(r => ({id: r.model_id || r.upstream_model_id || '', upstream_model_id: r.upstream_model_id || ''})).filter(m => m.id);
  const runtimeById = new Map((p.models || []).map(m => [m.id || m.model_id || m.name, m]));
  return `<div class="card provider-model-card" style="height:100%;width:100%;display:flex;flex-direction:column;min-width:0"><div class="card-header" style="align-items:flex-start;gap:12px"><h3 style="white-space:nowrap">渠道模型列表</h3><div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;align-items:center">
    <button class="btn sm" onclick="addModelRow('${name}')">+ 添加一行</button>
    <button class="btn sm" onclick="fetchModelListFromAPI('${name}')">从上游同步</button>
    <button class="btn sm danger" onclick="clearAllProviderModels('${name}')">清空</button>
    <button class="btn primary sm" onclick="saveModelTable('${name}')">保存</button>
  </div></div><div class="card-body">
    <div class="model-table-scroll">
      <table id="modelTable-${name}" class="model-config-table">
        <colgroup>
<<<<<<< HEAD
          <col style="width:46%">
          <col style="width:24px">
          <col style="width:24%">
          <col style="width:170px">
=======
          <col style="width:30%">
          <col style="width:24px">
          <col style="width:30%">
          <col style="width:110px">
          <col style="width:130px">
          <col style="width:110px">
>>>>>>> worktree-default-params-openai-transform
        </colgroup>
        <thead><tr style="border-bottom:1px solid var(--border)">
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">上游模型 ID</th>
          <th></th>
<<<<<<< HEAD
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">模型 ID</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">操作</th>
        </tr></thead>
        <tbody>
          ${rows.map(r => providerModelRowHtml(r)).join('')}
          ${rows.length === 0 ? `<tr class="empty-row"><td colspan="4" style="padding:12px;text-align:center;color:var(--text2)">暂无模型，点击"添加一行"或"从上游同步"</td></tr>` : ''}
=======
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">对外模型 ID（重命名，留空 = 同上游）</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">max_tokens</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">思考等级</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">操作</th>
        </tr></thead>
        <tbody>
          ${rows.map(r => {
            const upstream = r.upstream_model_id || '';
            const modelId = r.model_id || upstream;
            const aliasDisplay = (modelId !== upstream) ? modelId : '';
            const maxTokens = Number(r.max_tokens || 0) || '';
            const thinkingLevel = r.thinking_level || '';
            return `<tr style="border-bottom:1px solid rgba(255,255,255,.03)" data-upstream-id="${escAttr(upstream)}">
              <td style="padding:8px"><input class="model-input-id" value="${esc(upstream)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="上游模型 ID"></td>
              <td style="padding:4px 0;text-align:center;font-size:14px;color:var(--blue)">→</td>
              <td style="padding:8px"><input class="model-input-alias" value="${esc(aliasDisplay)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="对外模型 ID（留空 = 与上游同名）"></td>
              <td style="padding:8px"><input class="model-input-max-tokens" type="number" min="0" value="${escAttr(maxTokens)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="默认"></td>
              <td style="padding:8px"><select class="model-input-thinking-level" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box">
                ${thinkingLevelOptions(thinkingLevel)}
              </select></td>
              <td style="padding:8px;white-space:nowrap">
                <button class="btn sm ghost" onclick="copyModelRow(this)" title="复制">📋</button>
                <button class="btn sm danger" onclick="this.closest('tr').remove()" title="删除">×</button>
              </td>
            </tr>`;
          }).join('')}
          ${rows.length === 0 ? `<tr class="empty-row"><td colspan="6" style="padding:12px;text-align:center;color:var(--text2)">暂无模型，点击"添加一行"或"从上游同步"</td></tr>` : ''}
>>>>>>> worktree-default-params-openai-transform
        </tbody>
      </table>
    </div>
  </div></div>`;
}

async function saveChannelConfig(name) {
  const p = S.providers.find(x => x.name === name);
  if (!p) { toast('渠道不存在', 'error'); return; }
  const viewType = getChannelViewType(p);
  toast('正在保存...', 'success');
  await doSaveChannelConfig(name, viewType);
  await refreshProviderPage(name);
}

async function doSaveChannelConfig(name, viewType) {
  try {
    if (viewType === 'builtin') {
      const prio = parseInt(document.getElementById('prioVal')?.value) || 0;
      const weight = parseInt(document.getElementById('weightVal')?.value) || 0;
      const cfg = await api(`/admin/config/providers/${name}`);
      cfg.account_priority = prio;
      cfg.account_weight = weight;
      const autoUpdateToggle = document.getElementById('autoUpdateModelsToggle');
      if (autoUpdateToggle) cfg.auto_update_models = autoUpdateToggle.querySelector('input')?.checked === true;
      await api(`/admin/providers/${name}/custom`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});

      const clearToggle = document.getElementById('clearConvToggle');
      if (clearToggle) {
        const enabled = clearToggle.querySelector('input')?.checked || false;
        const age = parseInt(document.getElementById('clearConvAge')?.value) || 2;
        await api(`/admin/providers/${name}/clear-conversation?enabled=${enabled}&max_age_hours=${age}`, {method:'PUT'});
      }
    } else {
      const cfg = await api(`/admin/config/providers/${name}`);
      await api(`/admin/providers/${name}/custom`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});
    }
    const modelRows = collectProviderModels(name);
    if (modelRows !== null) {
      await api(`/admin/providers/${name}/models`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({models: modelRows})});
    }
    toast('配置已保存', 'success');
  } catch(e) {
    toast(`保存失败: ${e.message}`, 'error');
    throw e;
  }
}

function collectProviderModels(name) {
  const tbody = document.querySelector(`#modelTable-${name} tbody`);
  if (!tbody) return null;
  const rows = [];
  const seen = new Set();
  tbody.querySelectorAll('tr:not(.empty-row)').forEach(tr => {
<<<<<<< HEAD
    const row = readProviderModelRow(tr);
    const upstream = row.upstream_model_id;
    if (!upstream || seen.has(upstream)) return;
    seen.add(upstream);
    rows.push(row);
=======
    const idInput = tr.querySelector('.model-input-id');
    const aliasInput = tr.querySelector('.model-input-alias');
    const maxTokensInput = tr.querySelector('.model-input-max-tokens');
    const thinkingInput = tr.querySelector('.model-input-thinking-level');
    const upstream = idInput?.value.trim();
    if (!upstream || seen.has(upstream)) return;
    seen.add(upstream);
    const aliasVal = aliasInput?.value.trim();
    const maxTokens = parseInt(maxTokensInput?.value || '0', 10) || 0;
    const thinkingLevel = (thinkingInput?.value || '').trim();
    rows.push({upstream_model_id: upstream, model_id: aliasVal || upstream, max_tokens: maxTokens, thinking_level: thinkingLevel});
>>>>>>> worktree-default-params-openai-transform
  });
  return rows;
}

async function renderProviderDetail(name) {
  let p;
  try {
    p = await loadProviderDetail(name);
  } catch(e) {
    document.getElementById('content').innerHTML = '<div class="empty">渠道不存在</div>';
    return;
  }

  document.getElementById('pageTitle').textContent = `渠道: ${name}`;
  document.getElementById('pageSub').textContent = p.custom_channel ? `自定义渠道 · 共 ${p.accounts.length} 个账号` : `共 ${p.accounts.length} 个账号`;

  let limitPolicy = null;
  let balanceMethods = [];
  try {
    [limitPolicy, balanceMethods] = await Promise.all([
      api(`/admin/providers/${encodeURIComponent(name)}/limit-policy`),
      api('/admin/balance-methods').catch(() => []),
    ]);
  } catch(e) {
    limitPolicy = null;
    balanceMethods = [];
  }

  let html = '';
  const okAccounts = (p.accounts||[]).filter(a=>a.switch!==false && a.auth).length;
  const enabledAccounts = (p.accounts||[]).filter(a=>a.switch!==false).length;
  const initFailed = enabledAccounts > 0 && okAccounts === 0;
  const statusBadge = initFailed ? '<span class="status-badge err">初始化失败</span>' : (p.enabled ? '<span class="status-badge ok">运行中</span>' : '<span class="status-badge warn">已禁用</span>');
  const viewType = getChannelViewType(p);

  // 渠道配置 + 限制策略 + 模型管理
  html += renderChannelLayout(name, p, viewType, {okAccounts, enabledAccounts, initFailed, statusBadge, limitPolicy, balanceMethods});

  // 账号列表
  html += `<div class="card"><div class="card-header"><h3>账号列表</h3><div style="display:flex;gap:6px;align-items:center"><span class="meta" id="accountCount">${p.accounts.length} 个</span><button class="btn sm" onclick="checkAllAccounts('${name}')">🔍 检查账号状态</button><button class="btn sm" onclick="refreshAccountList('${name}')">🔄 刷新</button><button class="btn primary sm" onclick="showAddAccount('${name}')">+ 添加账号</button><button class="btn sm" onclick="showTestAccounts('${name}')">模型测试</button><button class="btn sm" onclick="showDuplicateTokens(${escAttr(JSON.stringify(name))})">检测重复秘钥</button></div></div><div class="card-body">
    <div class="accounts-toolbar">
      <input class="search" placeholder="搜索用户名..." oninput="filterAccounts('${name}')" id="accountSearch">
      <button class="filter-btn ${S.filter==='all'?'active':''}" onclick="setFilter('${name}','all')">全部</button>
      <button class="filter-btn ${S.filter==='abnormal'?'active':''}" onclick="setFilter('${name}','abnormal')">异常</button>
      <button class="filter-btn ${S.filter==='unavailable'?'active':''}" onclick="setFilter('${name}','unavailable')">不可用</button>
      <button class="filter-btn ${S.filter==='off'?'active':''}" onclick="setFilter('${name}','off')">已停用</button>
      <button class="filter-btn ${S.filter==='cooldown'?'active':''}" onclick="setFilter('${name}','cooldown')">冷却中</button>
    </div>
    <div id="accountList"></div>
  </div></div>`;

  document.getElementById('content').innerHTML = html;

  // 绑定渠道开关事件
  setTimeout(() => {
    const t = document.getElementById('provEnabledToggle');
    if (t) t.querySelector('input').onchange = (e) => toggleProviderEnabled(name, e.target.checked);
  }, 50);

  renderAccountList(name);
}

// ==================== 账号列表渲染 ====================
function accountDomKey(username) {
  return String(username || '').replace(/[^a-zA-Z0-9_-]/g, '_');
}

function renderAccountList(name) {
  const p = S.providers.find(x => x.name === name);
  if (!p) return;
  const search = (document.getElementById('accountSearch')?.value || '').toLowerCase();

  let accounts = p.accounts;
  if (search) {
    accounts = accounts.filter(a => a.username.toLowerCase().includes(search));
  }
  if (S.filter === 'abnormal') {
    accounts = accounts.filter(a => a.switch && (!a.auth || a.cooldown));
  } else if (S.filter === 'unavailable') {
    accounts = accounts.filter(a => !a.switch || !a.auth || a.cooldown);
  } else if (S.filter === 'off') {
    accounts = accounts.filter(a => !a.switch);
  } else if (S.filter === 'cooldown') {
    accounts = accounts.filter(a => a.cooldown);
  }

  document.getElementById('accountCount').textContent = `${accounts.length} 个`;

  if (accounts.length === 0) {
    document.getElementById('accountList').innerHTML = `<div class="empty">无匹配账号</div>`;
    return;
  }

  document.getElementById('accountList').innerHTML = accounts.map((a, i) => {
    let avatarClass = 'off', emoji = '?';
    if (a.switch && a.auth && !a.cooldown) { avatarClass = 'ok'; emoji = '✓'; }
    else if (a.switch && !a.auth && !a.cooldown) { avatarClass = 'warn'; emoji = '…'; }
    else if (a.switch && a.cooldown) { avatarClass = 'err'; emoji = '!'; }
    else { avatarClass = 'off'; emoji = '—'; }

    const rpmPct = a.rpm_limit > 0 ? (a.rpm_used / a.rpm_limit * 100) : 0;
    const barClass = rpmPct > 70 ? 'high' : rpmPct > 40 ? 'mid' : 'low';
    const tpmPct = a.tpm_limit > 0 ? (a.tpm_used / a.tpm_limit * 100) : 0;
    const tpmBarClass = tpmPct > 70 ? 'high' : tpmPct > 40 ? 'mid' : 'low';
    const concurrentLimit = a.concurrent_limit || 0;
    const concurrentUsed = a.concurrent_used || 0;

    return `<div class="account-card">
      <div class="a-left">
        <div class="avatar ${avatarClass}">${emoji}</div>
        <div class="a-info">
          <div class="a-name ${a.switch?'':'off'}">${a.username}</div>
          <div class="a-meta">
            ${a.switch
              ? (a.auth === true ? (a.cooldown ? '<span class="tag warn">冷却中</span>' : '<span class="tag on"><span class="dot-sm green"></span>正常</span>') : a.auth === false ? (a.auth_error ? `<span class="tag warn" title="${a.auth_error.replace(/"/g,'&quot;')}"><span class="dot-sm yellow"></span>${a.auth_error.slice(0,30)}</span>` : '<span class="tag warn"><span class="dot-sm yellow"></span>未认证</span>') : '<span class="tag" style="color:var(--text2)"><span class="dot-sm gray"></span>待检查</span>')
              : '<span class="tag off"><span class="dot-sm gray"></span>已停用</span>'}
            ${a.auth_checked_at ? `<span style="font-size:10px;color:var(--text2)" title="上次检查">${new Date(a.auth_checked_at*1000).toLocaleString()}</span>` : ''}
            <span>优先级 ${a.priority ?? '-'} / 权重 ${a.weight ?? '-'}</span>
            ${concurrentLimit > 0 ? `<span title="并发: ${concurrentUsed}/${concurrentLimit}" style="display:inline-flex;align-items:center;gap:4px"><span style="font-size:10px;color:var(--text2)">并发</span><span style="font-size:10px;color:${concurrentUsed>=concurrentLimit?'var(--red)':'var(--text2)'}">${concurrentUsed}/${concurrentLimit}</span></span>` : ''}
            ${p.type !== 'modelscope' && a.rpm_limit > 0 ? `<span title="RPM: ${a.rpm_used || 0}/${a.rpm_limit}" style="display:inline-flex;align-items:center;gap:4px"><span style="font-size:10px;color:var(--text2)">RPM</span><span style="display:inline-block;width:40px;height:4px;background:var(--bg3);border-radius:2px;overflow:hidden"><span style="display:block;height:100%;width:${Math.min(rpmPct,100)}%;background:${rpmPct>70?'var(--red)':rpmPct>40?'var(--yellow)':'var(--green)'};border-radius:2px"></span></span><span style="font-size:10px;color:var(--text2)">${a.rpm_used || 0}/${a.rpm_limit}</span></span>` : ''}
            ${(a.tpm_limit > 0 || (p.type === 'modelscope' && (a.model_tpm_usage || []).length)) ? `<span title="TPM: ${a.tpm_used || 0}/${a.tpm_limit || 0}" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer" onclick="showModelTpmUsage('${a.username.replace(/'/g,"\\'")}', ${JSON.stringify(a.model_tpm_usage || []).replace(/"/g,'&quot;')}, event)"><span style="font-size:10px;color:var(--text2)">TPM</span><span style="display:inline-block;width:40px;height:4px;background:var(--bg3);border-radius:2px;overflow:hidden"><span style="display:block;height:100%;width:${Math.min(tpmPct,100)}%;background:${tpmPct>70?'var(--red)':tpmPct>40?'var(--yellow)':'var(--green)'};border-radius:2px"></span></span><span style="font-size:10px;color:var(--text2)">${a.tpm_limit > 0 ? `${a.tpm_used || 0}/${a.tpm_limit}` : '模型'}</span></span>` : ''}
            ${renderQuotaDimensions(a, p.type === 'modelscope' ? {hide:['rpm','tpm'], clickable:true, username:a.username, providerName:name} : {})}
            ${a.token_expires_at ? `<span style="font-size:10px;color:${Date.now()/1000 < a.token_expires_at ? 'var(--green)' : 'var(--red)'};">Token ${Date.now()/1000 < a.token_expires_at ? '有效' : '已过期'} ${new Date(a.token_expires_at*1000).toLocaleString()}</span>` : ''}
            ${a.has_cookies && !a.token_expires_at ? `<span style="font-size:10px;color:var(--green);">Cookie 已配置</span>` : ''}
            ${a.last_balance !== null && a.last_balance !== undefined ? `<span>余额 ${a.last_balance}</span>` : ''}
            ${a.balance_disabled ? '<span class="tag err">余额禁用</span>' : ''}
            ${a.disable_reason ? `<span class="truncate-tooltip freeze-reason" title="${escAttr(a.disable_reason)}">冻结原因：${esc(a.disable_reason)}</span>` : ''}
            ${a.cooldown ? `<span class="cooldown-tag truncate-tooltip" style="max-width:260px;color:var(--yellow);cursor:pointer;text-decoration:underline" data-cooldown-until="${a.cooldown_until || (Math.floor(Date.now()/1000) + (a.cooldown_remaining || 0))}" data-cooldown-reason="${escAttr(a.cooldown_reason || '')}" title="${escAttr(((a.cooldown_reason || '点击解冻') + ' · 点击解冻'))}" onclick="clearCooldown('${name}','${a.username.replace(/'/g,"\\'")}')">冷却 ${formatCooldownRemaining(a.cooldown_remaining)}${a.cooldown_reason ? ' · ' + esc(a.cooldown_reason) : ''}</span>` : ''}
          </div>
        </div>
      </div>
      <div class="a-actions">
        ${toggleHtml(a.switch, `sw_${i}_${accountDomKey(a.username)}`, 'on')}
        ${p.custom_channel || p.type === 'modelscope' ? '' : `<button class="btn sm ghost" title="初始化/重新认证" onclick="initAccount('${name}','${a.username.replace(/'/g,"\\'")}')">🔄</button>`}
        <button class="btn sm" onclick="editAccount('${name}','${a.username.replace(/'/g,"\\'")}')">编辑</button>
        <button class="btn sm" onclick="showTestAccounts('${name}','${a.username.replace(/'/g,"\\'")}')">测试</button>
        <button class="btn sm" onclick="refreshAccountBalance('${name}','${a.username.replace(/'/g,"\\'")}')">余额</button>
        <button class="btn sm ghost" onclick="clearAccountBalanceCache('${name}','${a.username.replace(/'/g,"\\'")}')">清缓存</button>
        <button class="btn sm danger" onclick="deleteAccount('${name}','${a.username.replace(/'/g,"\\'")}')">删除</button>
      </div>
    </div>`;
  }).join('');

  // 绑定开关事件
  accounts.forEach((a, i) => {
    const sw = document.getElementById(`sw_${i}_${accountDomKey(a.username)}`);
    if (sw) sw.querySelector('input').onchange = (e) => toggleAccountSwitch(name, a.username, e.target.checked);
  });
}

function setFilter(name, filter) {
  S.filter = filter;
  document.getElementById('accountSearch').value = '';
  $$('.filter-btn').forEach(b => b.classList.remove('active'));
  document.querySelector(`.filter-btn[onclick*="'${filter}'"]`)?.classList.add('active');
  renderAccountList(name);
}

function filterAccounts(name) {
  renderAccountList(name);
}

async function showDuplicateTokens(name) {
  try {
    const result = await api(`/admin/providers/${encodeURIComponent(name)}/accounts/duplicate-tokens`);
    const duplicates = result.duplicates || [];
    const html = duplicates.length ? duplicates.map(group => `
      <div class="account-card" style="align-items:flex-start">
        <div class="a-left">
          <div class="avatar warn">!</div>
          <div class="a-info">
            <div class="a-name">${esc(group.token_masked || '')}</div>
            <div class="a-meta"><span>重复 ${group.count || 0} 个账号</span></div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px">
              ${(group.accounts || []).map(account => `<span class="tag ${account.enabled ? 'on' : 'off'}">${esc(account.username || '-')} · ${account.enabled ? '启用' : '停用'}</span>`).join('')}
            </div>
          </div>
        </div>
      </div>
    `).join('') : '<div class="empty">未发现重复秘钥</div>';
    openModal('重复秘钥检测', html, null);
  } catch (e) {
    openModal('重复秘钥检测', `<div class="empty">检测失败：${esc(e.message || String(e))}</div>`, null);
  }
}

async function showAccountDailyUsage(username, modelQuota, event, providerName='') {
  event.stopPropagation();
  try {
    const providerParam = providerName ? `?provider_name=${encodeURIComponent(providerName)}` : '';
    const r = await api(`/admin/accounts/${encodeURIComponent(username)}/daily-usage${providerParam}`);
    const usage = r.usage || [];
    const quotaEntries = Object.entries(modelQuota || {});
    const quotaModelLimits = {};
    Object.entries(r.model_daily_quota || {}).forEach(([model, q]) => {
      quotaModelLimits[model] = Number(q?.limit || 0);
    });
    const dailyLimit = r.daily_limit ?? 2000;
    const dailyRemaining = r.daily_remaining ?? dailyLimit;
    let html = '';

    const defaultLimit = 500;
    const totalLimit = dailyLimit;

    const modelStats = {};

    quotaEntries.forEach(([model, remaining]) => {
      const rem = parseInt(remaining) || 0;
      const limit = quotaModelLimits[model] || defaultLimit;
      modelStats[model] = {
        model: model,
        used: Math.max(0, limit - rem),
        limit: limit
      };
    });

    // Update with actual usage if available
    usage.forEach(u => {
      const model = u.model || u.provider || 'unknown';
      if (modelStats[model]) {
        modelStats[model].used = u.count || 0;
      } else {
        modelStats[model] = {
          model: model,
          used: u.count || 0,
          limit: quotaModelLimits[model] || defaultLimit
        };
      }
    });

    const statsList = Object.values(modelStats);
    const totalUsed = dailyLimit - dailyRemaining;

    if (statsList.length === 0) {
      html = '<div style="padding:20px;text-align:center;color:var(--text2)">今日暂无使用记录</div>';
    } else {
      html += `<div style="margin-bottom:16px">
        <div style="font-size:13px;font-weight:600;color:var(--textH);margin-bottom:8px">模型使用统计</div>
        <div style="display:flex;flex-direction:column;gap:10px">
          ${statsList.map(s => {
            const pct = s.limit > 0 ? Math.min((s.used / s.limit) * 100, 100) : 0;
            const barColor = pct > 80 ? 'var(--red)' : pct > 50 ? 'var(--yellow)' : 'var(--green)';
            return `<div style="display:flex;align-items:center;gap:10px">
              <div style="flex:1">
                <div style="display:flex;justify-content:space-between;margin-bottom:4px">
                  <span style="font-size:12px;color:var(--textH)">${esc(s.model)}</span>
                  <span style="font-size:12px;font-family:var(--fontM);color:var(--text2)">${s.used}/${s.limit}</span>
                </div>
                <div style="height:6px;background:var(--bg);border-radius:3px;overflow:hidden">
                  <div style="height:100%;width:${pct}%;background:${barColor};border-radius:3px;transition:width 0.3s"></div>
                </div>
              </div>
            </div>`;
          }).join('')}
        </div>
      </div>`;

      html += `<div style="padding:12px;background:var(--bg);border-radius:var(--radius);margin-top:12px">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <span style="font-size:13px;font-weight:600;color:var(--textH)">总计</span>
          <span style="font-size:13px;font-family:var(--fontM);color:var(--blue)">${totalUsed}/${totalLimit}</span>
        </div>
        <div style="height:6px;background:var(--bg3);border-radius:3px;overflow:hidden;margin-top:8px">
          <div style="height:100%;width:${Math.min((totalUsed/totalLimit)*100, 100)}%;background:var(--blue);border-radius:3px"></div>
        </div>
      </div>`;
    }

    openModal(`账号使用统计 - ${esc(username)}`, html, null);
  } catch(e) {
    toast('获取使用统计失败: ' + e.message, 'error');
  }
}

// ==================== 渠道操作 ====================
async function toggleProviderEnabled(name, enabled) {
  await api(`/admin/providers/${name}/enabled?enabled=${enabled}`, {method:'PUT'});
  toast(`渠道 ${name} 已${enabled?'启用':'禁用'}`, 'success');
  await refreshProviderPage(name);
}

async function updateRateLimits(name) {
  const rpm = parseInt(document.getElementById('rpmVal')?.value) || 0;
  const tpm = parseInt(document.getElementById('tpmVal')?.value) || 0;
  const tpmModel = parseInt(document.getElementById('tpmModelVal')?.value) || 0;
  const cfg = await api(`/admin/config/providers/${name}`);
  cfg.rate_limit = {
    ...(cfg.rate_limit || {}),
    rpm_per_account: rpm,
    tpm_per_account: tpm,
    tpm_per_model: tpmModel
  };
  await api(`/admin/providers/${name}/custom`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});
  toast(`速率限制已更新: RPM=${rpm} TPM=${tpm} 每模型TPM=${tpmModel}`, 'success');
  await refreshProviderPage(name);
}

async function updatePriorityWeight(name) {
  const p = parseInt(document.getElementById('prioVal').value) || 0;
  const w = parseInt(document.getElementById('weightVal').value) || 0;
  await api(`/admin/providers/${name}/custom`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({account_priority:p,account_weight:w})});
  toast('优先级/权重已更新', 'success');
  await refreshProviderAccounts(name);
}

async function updateClearConv(name) {
  const enabled = document.getElementById('clearConvToggle').querySelector('input').checked;
  const age = parseInt(document.getElementById('clearConvAge').value) || 2;
  await api(`/admin/providers/${name}/clear-conversation?enabled=${enabled}&max_age_hours=${age}`, {method:'PUT'});
  toast('对话清理配置已更新', 'success');
}

async function addWhitelist(name) {
  const input = document.getElementById('wlInput');
  const mid = input?.value.trim();
  if (!mid) return;
  await api(`/admin/providers/${name}/models`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({upstream_model_id: mid, model_id: mid})});
  toast(`已添加: ${mid}`, 'success');
  await refreshProviderPage(name);
}

async function removeWhitelist(name, mid) {
  await api(`/admin/providers/${name}/models/${encodeURIComponent(mid)}`, {method:'DELETE'});
  toast(`已移除: ${mid}`, 'success');
  await refreshProviderPage(name);
}

async function addAlias(name) {
  const from = document.getElementById('aliasFrom')?.value.trim();
  const to = document.getElementById('aliasTo')?.value.trim();
  if (!from||!to) { toast('请填写完整', 'error'); return; }
  await api(`/admin/providers/${name}/models`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({upstream_model_id: to, model_id: from})});
  toast(`已添加: ${to} → ${from}`, 'success');
  await refreshProviderPage(name);
}

async function removeAlias(name, key) {
  // key 之前是 alias 的 key（对外名）；新结构里 alias 已并入行，直接按上游 id 删
  const p = S.providers.find(x=>x.name===name);
  const row = (p?.provider_models || []).find(r => r.model_id === key);
  const upstreamId = row?.upstream_model_id || key;
  await api(`/admin/providers/${name}/models/${encodeURIComponent(upstreamId)}`, {method:'DELETE'});
  toast(`已删除: ${key}`, 'success');
  await refreshProviderPage(name);
}

async function healthCheckProvider(name) {
  toast('正在检测渠道...', 'success');
  const r = await api(`/admin/providers/${name}/health-check`, {method:'POST'});
  const ok = (r.accounts || []).filter(a => a.ok).length;
  toast(`检测完成：${ok}/${(r.accounts || []).length} 可用`, ok ? 'success' : 'error');
  await refreshProviderPage(name);
}

async function refreshProviderModels(name) {
  const r = await api(`/admin/providers/${name}/refresh-models`, {method:'POST'});
  toast(`模型已刷新，共 ${r.models?.length || 0} 个`, 'success');
  if (S.page === name) await refreshProviderPage(name);
  else if (S.page === 'dashboard') await renderDashboard();
  else await loadProviders();
}

// ==================== 中转站 ====================
async function renderRelaySitesPage() {
  const sites = await api('/admin/relay-sites');
  window._relaySites = sites || [];
  const cards = window._relaySites.map(site => {
    const checkin = site.last_checkin || {};
    const balance = site.last_balance || {};
    const taskMap = Object.fromEntries((site.tasks || []).map(t => [t.task_type, t]));
    const balData = balance.data || {};
    const balText = balData.quota !== undefined || balData.used_quota !== undefined ? `额度 ${balData.quota ?? '-'} / 已用 ${balData.used_quota ?? '-'}` : (balance.ok === false ? balance.error : '-');
    const relayTime = ts => ts ? new Date(ts * 1000).toLocaleString() : '-';
    return `<div class="provider-card">
      <div class="card-top"><div style="min-width:0"><div class="card-title">${esc(site.name)}</div><div class="card-meta">${esc(site.framework || 'generic')} · ${esc(site.base_url || '')}</div></div><span class="tag ${site.enabled!==false?'on':'off'}">${site.enabled!==false?'启用':'禁用'}</span></div>
      <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:10px 0;font-size:12px">
        <div class="log-content-block"><b>签到</b><div style="color:var(--text2);margin-top:4px">${relayTime(checkin.checked_at)} · ${checkin.ok===false ? esc(checkin.error||'失败') : (checkin.ok ? '成功' : '-')}</div><div class="form-hint">定时：${taskMap.checkin?.enabled ? `${taskMap.checkin.interval_minutes} 分钟` : '关闭'}</div></div>
        <div class="log-content-block"><b>余额</b><div style="color:var(--text2);margin-top:4px">${esc(balText)}</div><div class="form-hint">定时：${taskMap.balance?.enabled ? `${taskMap.balance.interval_minutes} 分钟` : '关闭'}</div></div>
      </div>
      <div class="card-actions">
        <button class="btn sm" onclick="openRelaySite(${site.id})">编辑</button>
        <button class="btn sm" onclick="relayAction(${site.id}, 'login-test')">登录测试</button>
        <button class="btn sm" onclick="relayAction(${site.id}, 'checkin')">签到</button>
        <button class="btn sm" onclick="relayAction(${site.id}, 'check-balance')">查余额</button>
        <button class="btn sm" onclick="showRelayGroups(${site.id})">分组</button>
        <button class="btn sm" onclick="showRelayTokens(${site.id})">令牌</button>
        <button class="btn sm" onclick="openRelayCreateKey(${site.id})">创建 Key</button>
        <button class="btn primary sm" onclick="openRelayLinkChannel(${site.id})">关联渠道</button>
        <button class="btn danger sm" onclick="deleteRelaySite(${site.id})">删除</button>
      </div>
    </div>`;
  }).join('');
  document.getElementById('content').innerHTML = `<div class="content-inner"><div class="card"><div class="card-header"><h3>中转站</h3><button class="btn primary" onclick="openRelaySite()">+ 新增中转站</button></div><div class="card-body"><div class="routing-card-grid">${cards || '<div class="routing-empty">暂无中转站</div>'}</div></div></div></div>`;
}

function relayTaskValue(site, type, key, fallback) {
  const t = (site.tasks || []).find(x => x.task_type === type) || {};
  return t[key] !== undefined ? t[key] : fallback;
}

function openRelaySite(id) {
  const site = id ? (window._relaySites || []).find(x => x.id === id) : {enabled:true, framework:'newapi', tasks:[{task_type:'checkin',enabled:false,interval_minutes:1440},{task_type:'balance',enabled:false,interval_minutes:60}], config:{}};
  openModal(id ? '编辑中转站' : '新增中转站', `
    <div class="form-row"><div class="form-group"><label>名称</label><input id="rsName" value="${escAttr(site.name || '')}"></div><div class="form-group"><label>框架</label><select id="rsFramework"><option value="newapi" ${site.framework==='newapi'?'selected':''}>NewAPI</option><option value="sub2api" ${site.framework==='sub2api'?'selected':''}>sub2api</option><option value="generic" ${site.framework==='generic'?'selected':''}>Generic</option></select></div></div>
    <div class="form-group"><label>Base URL</label><input id="rsBaseUrl" value="${escAttr(site.base_url || '')}" placeholder="https://relay.example.com"></div>
    <div class="form-row"><div class="form-group"><label>用户名</label><input id="rsUsername" value="${escAttr(site.username || '')}"></div><div class="form-group"><label>密码</label><input type="password" id="rsPassword" value="${id ? '********' : ''}" placeholder="账号密码登录"></div></div>
    <div class="form-row"><label><input type="checkbox" id="rsEnabled" ${site.enabled!==false?'checked':''}> 启用站点</label><label><input type="checkbox" id="rsCheckinEnabled" ${relayTaskValue(site,'checkin','enabled',false)?'checked':''}> 定时签到</label><label><input type="checkbox" id="rsBalanceEnabled" ${relayTaskValue(site,'balance','enabled',false)?'checked':''}> 定时余额</label></div>
    <div class="form-row"><div class="form-group"><label>签到间隔（分钟）</label><input type="number" id="rsCheckinInterval" value="${relayTaskValue(site,'checkin','interval_minutes',1440)}"></div><div class="form-group"><label>余额间隔（分钟）</label><input type="number" id="rsBalanceInterval" value="${relayTaskValue(site,'balance','interval_minutes',60)}"></div></div>
    <div class="form-group"><label>高级配置 JSON（路径覆盖、parser、channel_base_url 等）</label><textarea id="rsConfig" rows="8">${esc(JSON.stringify(site.config || {}, null, 2))}</textarea><div class="form-hint">可覆盖 endpoints.login/checkin/balance/groups/create_api_key。</div></div>
  `, async () => {
    const payload = {name:document.getElementById('rsName').value.trim(), framework:document.getElementById('rsFramework').value, base_url:document.getElementById('rsBaseUrl').value.trim(), username:document.getElementById('rsUsername').value.trim(), password:document.getElementById('rsPassword').value, enabled:document.getElementById('rsEnabled').checked, config:parseJson('rsConfig', {}), tasks:[{task_type:'checkin', enabled:document.getElementById('rsCheckinEnabled').checked, interval_minutes:parseIntField('rsCheckinInterval',1440)}, {task_type:'balance', enabled:document.getElementById('rsBalanceEnabled').checked, interval_minutes:parseIntField('rsBalanceInterval',60)}]};
    if (id) await api(`/admin/relay-sites/${id}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    else await api('/admin/relay-sites', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    toast('中转站已保存', 'success');
    await renderRelaySitesPage();
  });
}

async function relayAction(id, action) {
  const r = await api(`/admin/relay-sites/${id}/${action}`, {method:'POST'});
  toast(r.ok ? '操作成功' : (r.result?.error || '操作失败'), r.ok ? 'success' : 'error');
  await renderRelaySitesPage();
}

async function showRelayGroups(id) {
  const r = await api(`/admin/relay-sites/${id}/groups`);
  const rows = (r.groups || []).map(g => `<tr><td style="padding:7px">${esc(g.id || '')}</td><td style="padding:7px">${esc(g.name || '')}</td><td style="padding:7px">${esc(g.ratio ?? '')}</td></tr>`).join('');
  openModal('中转站分组', `<table style="width:100%;border-collapse:collapse"><thead><tr><th style="padding:7px;text-align:left">ID</th><th style="padding:7px;text-align:left">名称</th><th style="padding:7px;text-align:left">倍率</th></tr></thead><tbody>${rows || '<tr><td colspan="3" style="padding:16px;color:var(--text2)">暂无分组或接口不支持</td></tr>'}</tbody></table>`, null);
}

async function showRelayTokens(id) {
  const r = await api(`/admin/relay-sites/${id}/api-keys?page=1&size=50`);
  if (!r.ok) { toast(r.result?.error || '读取令牌失败', 'error'); return; }
  const tokens = r.tokens || [];
  const rows = tokens.map(t => `<tr style="border-top:1px solid var(--border)">
    <td style="padding:7px;font-family:var(--fontM)">${esc(t.id ?? '')}</td>
    <td style="padding:7px">${esc(t.name || '')}<div class="form-hint">${esc(t.key || '')}</div></td>
    <td style="padding:7px">${esc(t.group || '')}</td>
    <td style="padding:7px">${t.unlimited_quota ? '不限' : esc(t.remain_quota ?? '')}</td>
    <td style="padding:7px">${esc(t.used_quota ?? '')}</td>
    <td style="padding:7px;text-align:right"><button class="btn sm" onclick="openRelayEditToken(${id}, ${t.id}, ${escAttr(JSON.stringify(t))})">编辑</button><button class="btn danger sm" onclick="deleteRelayToken(${id}, ${t.id})">删除</button></td>
  </tr>`).join('');
  openModal('中转站令牌', `<div class="form-hint" style="margin-bottom:8px">NewAPI 列表里的 key 通常是脱敏值；关联渠道需要粘贴完整 API Key。</div><table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr><th style="padding:7px;text-align:left">ID</th><th style="padding:7px;text-align:left">名称 / Key</th><th style="padding:7px;text-align:left">分组</th><th style="padding:7px;text-align:left">剩余额度</th><th style="padding:7px;text-align:left">已用</th><th style="padding:7px;text-align:right">操作</th></tr></thead><tbody>${rows || '<tr><td colspan="6" style="padding:16px;color:var(--text2)">暂无令牌</td></tr>'}</tbody></table>`, null);
}

function relayTokenPayloadFromForm() {
  return {
    name: document.getElementById('rtName').value.trim(),
    group: document.getElementById('rtGroup').value.trim() || 'default',
    remain_quota: parseIntField('rtRemainQuota', 0),
    remain_amount: parseIntField('rtRemainAmount', 0),
    expired_time: parseIntField('rtExpiredTime', -1),
    unlimited_quota: document.getElementById('rtUnlimited').checked,
    model_limits_enabled: document.getElementById('rtModelLimitsEnabled').checked,
    model_limits: document.getElementById('rtModelLimits').value.trim(),
    cross_group_retry: document.getElementById('rtCrossGroupRetry').checked,
    allow_ips: document.getElementById('rtAllowIps').value.trim(),
  };
}

function relayTokenFormHtml(token={}) {
  return `<div class="form-row"><div class="form-group"><label>名称</label><input id="rtName" value="${escAttr(token.name || 'model-api')}"></div><div class="form-group"><label>分组</label><input id="rtGroup" value="${escAttr(token.group || 'default')}"></div></div>
    <div class="form-row"><div class="form-group"><label>剩余额度 remain_quota</label><input type="number" id="rtRemainQuota" value="${escAttr(token.remain_quota ?? 0)}"></div><div class="form-group"><label>金额 remain_amount</label><input type="number" id="rtRemainAmount" value="${escAttr(token.remain_amount ?? 0)}"></div></div>
    <div class="form-row"><div class="form-group"><label>过期时间 expired_time</label><input type="number" id="rtExpiredTime" value="${escAttr(token.expired_time ?? -1)}"><div class="form-hint">-1 表示不过期。</div></div><div class="form-group"><label>允许 IP</label><input id="rtAllowIps" value="${escAttr(token.allow_ips || '')}" placeholder="空表示不限"></div></div>
    <div class="form-row"><label><input type="checkbox" id="rtUnlimited" ${token.unlimited_quota !== false ? 'checked' : ''}> 不限额度</label><label><input type="checkbox" id="rtModelLimitsEnabled" ${token.model_limits_enabled ? 'checked' : ''}> 启用模型限制</label><label><input type="checkbox" id="rtCrossGroupRetry" ${token.cross_group_retry ? 'checked' : ''}> 跨分组重试</label></div>
    <div class="form-group"><label>模型限制</label><textarea id="rtModelLimits" rows="3">${esc(token.model_limits || '')}</textarea></div>`;
}

function openRelayEditToken(siteId, tokenId, token) {
  openModal('编辑中转站令牌', relayTokenFormHtml(token || {}), async () => {
    const r = await api(`/admin/relay-sites/${siteId}/api-keys/${tokenId}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(relayTokenPayloadFromForm())});
    toast(r.ok ? '令牌已更新' : (r.result?.error || '更新失败'), r.ok ? 'success' : 'error');
    if (r.ok) await showRelayTokens(siteId);
  });
}

async function deleteRelayToken(siteId, tokenId) {
  if (!confirm(`确认删除中转站令牌 ${tokenId}？`)) return;
  const r = await api(`/admin/relay-sites/${siteId}/api-keys/${tokenId}`, {method:'DELETE'});
  toast(r.ok ? '令牌已删除' : (r.result?.error || '删除失败'), r.ok ? 'success' : 'error');
  if (r.ok) await showRelayTokens(siteId);
}

function openRelayCreateKey(id) {
  openModal('创建中转站 API Key', relayTokenFormHtml({name:'model-api', group:'default', unlimited_quota:true, expired_time:-1}), async () => {
    const r = await api(`/admin/relay-sites/${id}/api-keys`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(relayTokenPayloadFromForm())});
    const key = r.result?.data?.api_key || '';
    const msg = r.result?.data?.message || '';
    toast(r.ok ? (key ? `创建成功 ${key.slice(0,12)}...` : `创建成功。${msg || '如需关联渠道，请在中转站复制完整 Key 后粘贴。'}`) : (r.result?.error || '创建失败'), r.ok ? 'success' : 'error');
  });
}

function openRelayLinkChannel(id) {
  const site = (window._relaySites || []).find(x => x.id === id) || {};
  openModal('创建/关联渠道', `<div class="form-row"><div class="form-group"><label>渠道名</label><input id="rlProvider" value="${escAttr(site.linked_provider_name || ('relay-' + id))}"></div><div class="form-group"><label>账号名</label><input id="rlAccount" value="${escAttr(site.username || 'relay')}"></div></div><div class="form-group"><label>已有 API Key（留空则自动创建）</label><input id="rlKey" placeholder="sk-..."></div><div class="form-row"><div class="form-group"><label>分组</label><input id="rlGroup" placeholder="可选"></div><div class="form-group"><label>渠道 Base URL 覆盖</label><input id="rlBaseUrl" placeholder="默认使用中转站 URL"></div></div>`, async () => {
    const payload = {provider_name:document.getElementById('rlProvider').value.trim(), account_username:document.getElementById('rlAccount').value.trim(), api_key:document.getElementById('rlKey').value.trim(), group:document.getElementById('rlGroup').value.trim(), base_url:document.getElementById('rlBaseUrl').value.trim()};
    const r = await api(`/admin/relay-sites/${id}/link-channel`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    toast(r.ok ? `渠道已${r.created?'创建':'关联'}：${r.provider_name}` : (r.result?.error || '关联失败'), r.ok ? 'success' : 'error');
    await loadProviders();
    await renderRelaySitesPage();
  });
}

async function deleteRelaySite(id) {
  if (!confirm('确认删除该中转站？定时任务也会删除。')) return;
  await api(`/admin/relay-sites/${id}`, {method:'DELETE'});
  toast('中转站已删除', 'success');
  await renderRelaySitesPage();
}

function parseJson(id, fallback) {
  const raw = document.getElementById(id)?.value.trim();
  if (!raw) return fallback;
  try { return JSON.parse(raw); } catch(e) { throw new Error(`${id} JSON 格式错误: ${e.message}`); }
}

function parseIntField(id, fallback=0) {
  const n = parseInt(document.getElementById(id)?.value);
  return Number.isFinite(n) ? n : fallback;
}
function parseRateLimitCodes(raw, fallback=[429]) {
  if (raw === undefined || raw === null) return fallback.slice();
  const codes = [];
  String(raw).split(/[\s,，;；]+/).forEach(part => {
    const n = parseInt(part.trim(), 10);
    if (Number.isFinite(n) && n >= 100 && n <= 599 && !codes.includes(n)) codes.push(n);
  });
  return codes.length ? codes : fallback.slice();
}
function setOptionalNumber(data, key, id) {
  const raw = document.getElementById(id)?.value.trim();
  if (raw !== '') data[key] = parseInt(raw, 10) || 0;
}
function setOptionalText(data, key, id) {
  const raw = document.getElementById(id)?.value;
  if (raw !== undefined && raw !== '') data[key] = raw;
}

function parseAliasLines(id) {
  const raw = document.getElementById(id)?.value.trim();
  if (!raw) return {};
  if (raw.startsWith('{')) return JSON.parse(raw);
  const result = {};
  raw.split('\n').map(x => x.trim()).filter(Boolean).forEach(line => {
    const idx = line.indexOf('=');
    if (idx <= 0) throw new Error('模型重定向格式应为：对外模型名=上游真实模型名');
    result[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
  });
  return result;
}

function jsArg(value) {
  return escAttr(JSON.stringify(value));
}

async function renderModelRoutingPage() {
  const pageTitle = '模型路由 / 分组';
  const saveModeLabel = '独立保存';
  const data = await api('/admin/model-routing');
  window._modelRoutingMeta = data;
  window._modelRoutes = (data.model_routes?.routes || []).map(r => ({...r, entries: Array.isArray(r.entries) ? r.entries : [{provider:r.provider||'', account:r.account||r.username||''}]}));
  window._modelGroups = {...(data.model_groups?.groups || {})};
  renderModelRoutingDashboard(pageTitle, saveModeLabel);
}

function routingKeyLabel(item) {
  return item?.use_all_api_keys === false ? ((item.api_key_ids || []).length + (item.api_key_names || []).length + ' 个 API Key') : '全部 API Key';
}

function routingEntrySummary(entries) {
  const rows = (entries || []).map(e => `${e.provider || '-'} / ${e.account || '任意账号'}`);
  return rows.length ? rows.join('\n') : '暂无线路项';
}

function routingGroupSummary(group) {
  const models = group.models || [];
  return models.length ? models.join('、') : '暂无模型';
}

function routeCardHtml(route, i) {
  const entryCount = (route.entries || []).length;
  return `<div class="routing-card">
    <div class="routing-card-title"><span class="name">${esc(route.remark || route.model || '未选择模型')}</span><label class="toggle on" title="线路状态"><input type="checkbox" ${route.enabled!==false?'checked':''} onchange="toggleModelRouteEnabled(${i}, this.checked)"><span class="slider"></span></label></div>
    <div class="routing-card-sub">模型：${esc(route.model || '-')} · ${esc(routingKeyLabel(route))}</div>
    <div class="routing-chip-row"><span class="routing-chip">${entryCount} 个顺序项</span><span class="routing-chip ${route.enabled!==false?'':'muted'}">${route.enabled!==false?'启用':'禁用'}</span></div>
    <div class="routing-summary">${esc(routingEntrySummary(route.entries))}</div>
    <div class="routing-card-actions"><span><button class="btn sm" onclick="openRouteDetail(${i})">详情</button><button class="btn danger sm" onclick="deleteModelRoute(${i})">删除</button></span></div>
  </div>`;
}

function groupCardHtml(name, group) {
  const models = group.models || [];
  const filters = [];
  if ((group.provider_whitelist || []).length) filters.push('白名单 ' + group.provider_whitelist.length);
  if ((group.provider_blacklist || []).length) filters.push('黑名单 ' + group.provider_blacklist.length);
  return `<div class="routing-card">
    <div class="routing-card-title"><span class="name">${esc(group.remark || name)}</span><label class="toggle on"><input type="checkbox" ${group.enabled!==false?'checked':''} onchange="toggleModelGroupEnabled(${jsArg(name)}, this.checked)"><span class="slider"></span></label></div>
    <div class="routing-card-sub">组名：${esc(name)} · ${esc(routingKeyLabel(group))}</div>
    <div class="routing-chip-row"><span class="routing-chip">${models.length} 个模型</span><span class="routing-chip ${filters.length?'warn':'muted'}">${esc(filters.join(' / ') || '不限渠道')}</span><span class="routing-chip ${group.enabled!==false?'':'muted'}">${group.enabled!==false?'启用':'禁用'}</span></div>
    <div class="routing-summary">${esc(routingGroupSummary(group))}</div>
    <div class="routing-card-actions"><span><button class="btn sm" onclick="openGroupDetail(${jsArg(name)})">详情</button><button class="btn sm" onclick="openCopyModelGroup(${jsArg(name)})">复制</button><button class="btn danger sm" onclick="deleteModelGroup(${jsArg(name)})">删除</button></span></div>
  </div>`;
}

function renderModelRoutingDashboard(pageTitle='模型路由 / 分组', saveModeLabel='独立保存') {
  const routes = window._modelRoutes || [];
  const groups = window._modelGroups || {};
  const enabledRoutes = routes.filter(r => r.enabled !== false).length;
  const enabledGroups = Object.values(groups).filter(g => g.enabled !== false).length;
  const routeCards = routes.map(routeCardHtml).join('') || '<div class="routing-empty">暂无模型专用线路，点击新增线路开始配置。</div>';
  const groupCards = Object.entries(groups).map(([name, group]) => groupCardHtml(name, group)).join('') || '<div class="routing-empty">暂无模型组，点击新增模型组开始配置。</div>';
  document.getElementById('content').innerHTML = `<div class="routing-dashboard">
    <div class="routing-hero"><div><h2 style="color:var(--textH);font-size:20px;margin-bottom:6px">${esc(pageTitle)}</h2><div class="routing-card-sub">每张卡片${esc(saveModeLabel)}，编辑详情或切换启用状态后仅提交当前项目。</div></div><div style="display:flex;gap:10px;flex-wrap:wrap"><div class="metric-card routing-stat"><div class="num">${routes.length}</div><div class="label">专用线路</div></div><div class="metric-card routing-stat"><div class="num">${enabledRoutes}</div><div class="label">启用线路</div></div><div class="metric-card routing-stat"><div class="num">${Object.keys(groups).length}</div><div class="label">模型组</div></div><div class="metric-card routing-stat"><div class="num">${enabledGroups}</div><div class="label">启用分组</div></div></div></div>
    <section><div class="routing-section-head"><div><h3>模型专用线路</h3><div class="meta">按请求模型匹配上游渠道顺序</div></div><button class="btn sm" onclick="addModelRouteRow()">+ 增加线路</button></div><div class="routing-card-grid">${routeCards}</div></section>
    <section><div class="routing-section-head"><div><h3>模型组</h3><div class="meta">为多个模型配置统一范围与渠道过滤</div></div><button class="btn sm" onclick="addModelGroupRow()">+ 增加模型组</button></div><div class="routing-card-grid">${groupCards}</div></section>
  </div>`;
}

function modelOptionList() {
  return ((window._modelRoutingMeta || {}).models || []).map(m => m.id).filter(Boolean);
}

function apiKeyScopeHtml(item) {
  const keys = ((window._modelRoutingMeta || {}).api_keys || []);
  const selectedIds = new Set((item.api_key_ids || []).map(String));
  return `<div class="api-key-scope form-group" style="grid-column:span 2"><label>可使用 API Key</label><div class="api-key-scope-actions"><select id="scopeKeys" multiple size="6" ${item.use_all_api_keys!==false?'disabled':''}>${keys.map(k => `<option value="${escAttr(k.id)}" ${selectedIds.has(String(k.id))?'selected':''}>${esc(k.label || k.name || k.id)}</option>`).join('')}</select></div><div class="form-hint">勾选"全部"时此处禁用。名称为空时显示脱敏 Key。</div></div>`;
}

function readApiKeyScope() {
  const useAll = document.getElementById('scopeAll').value === 'true';
  return {use_all_api_keys: useAll, api_key_ids: useAll ? [] : [...document.getElementById('scopeKeys').selectedOptions].map(o => o.value)};
}

function moveRouteEntry(btn, dir) {
  const row = btn.closest('tr');
  const sibling = dir < 0 ? row.previousElementSibling : row.nextElementSibling;
  if (sibling) row.parentNode.insertBefore(dir < 0 ? row : sibling, dir < 0 ? sibling : row);
}

function pinRouteEntry(btn) {
  const row = btn.closest('tr');
  const tbody = row.parentNode;
  if (!tbody || row === tbody.firstElementChild) return;
  tbody.insertBefore(row, tbody.firstElementChild);
  tbody.querySelectorAll('.route-channel-row').forEach((r, idx) => {
    if (idx === 0) {
      const pin = r.querySelector('.route-channel-pin');
      if (pin) pin.remove();
    } else {
      if (!r.querySelector('.route-channel-pin')) {
        const btnEl = document.createElement('button');
        btnEl.className = 'btn sm route-channel-pin';
        btnEl.onclick = () => pinRouteEntry(btnEl);
        btnEl.title = '置顶到首位';
        btnEl.style.cssText = 'padding:2px 6px;font-size:13px';
        btnEl.textContent = '📌';
        r.querySelector('td').insertBefore(btnEl, r.querySelector('td').firstChild);
      }
    }
  });
}

function providerSupportsModel(provider, model) {
  if (!model) return false;
  return (provider.models || []).some(m => channelModelId(m) === model);
}

function routeChannelRows(route) {
  const providers = ((window._modelRoutingMeta || {}).providers || []);
  const model = route.model || '';
  const supportedProviders = providers.filter(p => providerSupportsModel(p, model));
  const entries = Array.isArray(route.entries) ? route.entries : [];
  const enabledNames = new Set(entries.map(e => e.provider).filter(Boolean));
  const accountByProvider = new Map();
  entries.forEach(entry => {
    if (entry && entry.provider && !accountByProvider.has(entry.provider)) accountByProvider.set(entry.provider, entry.account || '');
  });
  const byName = new Map(supportedProviders.map(p => [p.name, p]));
  const ordered = [];
  entries.forEach(entry => {
    const provider = byName.get(entry.provider);
    if (provider && !ordered.some(p => p.name === provider.name)) ordered.push(provider);
  });
  supportedProviders.forEach(provider => {
    if (!ordered.some(p => p.name === provider.name)) ordered.push(provider);
  });
  route.__defaultAllChannels = entries.length === 0;
  return ordered.map((provider, index) => {
    const enabled = route.__defaultAllChannels || enabledNames.has(provider.name);
    const accountCount = (provider.accounts || []).length;
    const existingAccount = accountByProvider.get(provider.name) || '';
    const accountText = `账号 ${accountCount}${existingAccount ? ` · 指定账号 ${esc(existingAccount)}` : ''}`;
    const pinCell = index === 0 ? '' : `<button class="btn sm route-channel-pin" onclick="pinRouteEntry(this)" title="置顶到首位" style="padding:2px 6px;font-size:13px">📌</button>`;
    return `<tr class="route-channel-row" data-provider="${escAttr(provider.name)}" data-account="${escAttr(existingAccount)}" style="border-bottom:1px solid var(--border)">
      <td style="padding:7px;white-space:nowrap">${pinCell}<button class="btn sm" onclick="moveRouteEntry(this,-1)">↑</button><button class="btn sm" onclick="moveRouteEntry(this,1)">↓</button></td>
      <td style="padding:7px">${toggleHtml(enabled, `routeChannelEnabled_${index}`, 'on')}<input class="route-channel-enabled" type="hidden" value="${enabled ? 'true' : 'false'}"></td>
      <td style="padding:7px;font-family:var(--fontM)">${esc(provider.name)}</td>
      <td style="padding:7px;color:var(--text2)">${accountText}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="4" class="empty">没有支持该模型的渠道</td></tr>';
}

function refreshRouteChannelBody(route) {
  const body = document.getElementById('routeChannelBody');
  const modelInput = document.getElementById('rdModel');
  if (!body || !modelInput) return;
  const userEdited = body.dataset.userEdited === 'true';
  const entries = route.__defaultAllChannels && !userEdited ? [] : collectRouteChannelEntries();
  const draft = {
    ...route,
    model: modelInput.value.trim(),
    entries,
  };
  body.innerHTML = routeChannelRows(draft);
  if (userEdited) body.dataset.userEdited = 'true';
  else delete body.dataset.userEdited;
  bindRouteChannelSwitches();
}

function bindRouteChannelSwitches() {
  const body = document.getElementById('routeChannelBody');
  document.querySelectorAll('#routeChannelBody .route-channel-row').forEach(row => {
    const checkbox = row.querySelector('.toggle input');
    const hidden = row.querySelector('.route-channel-enabled');
    if (checkbox && hidden) checkbox.onchange = () => {
      if (body) body.dataset.userEdited = 'true';
      hidden.value = checkbox.checked ? 'true' : 'false';
    };
  });
}

function collectRouteChannelEntries() {
  return [...document.querySelectorAll('#routeChannelBody .route-channel-row')]
    .filter(row => row.querySelector('.route-channel-enabled')?.value === 'true')
    .map(row => ({provider: row.dataset.provider, account: row.dataset.account || ''}))
    .filter(entry => entry.provider);
}

function openRouteDetail(i) {
  const isNew = i === null || i === undefined;
  const route = isNew ? {enabled:true, model:'', entries:[], use_all_api_keys:true, api_key_ids:[]} : window._modelRoutes[i];
  openModal(isNew ? '新增模型专用线路' : '模型专用线路详情', `<div class="form-row"><div class="form-group"><label>请求模型</label>${searchSelectHtml({id:'rdModel', value:route.model||'', placeholder:'输入或选择模型', options:modelOptionList()})}</div><div class="form-group"><label>备注名</label><input id="rdRemark" value="${escAttr(route.remark || '')}" placeholder="可选：用于列表展示的说明文字"></div></div><div class="form-row"><div class="form-group"><label>启用</label><select id="rdEnabled"><option value="true" ${route.enabled!==false?'selected':''}>启用</option><option value="false" ${route.enabled===false?'selected':''}>禁用</option></select></div><div class="form-group"><label>可使用 API Key</label><select id="scopeAll" onchange="document.getElementById('scopeKeys').disabled=this.value==='true'"><option value="true" ${route.use_all_api_keys!==false?'selected':''}>全部</option><option value="false" ${route.use_all_api_keys===false?'selected':''}>指定</option></select></div></div>${apiKeyScopeHtml(route)}<div class="form-group"><label>支持该模型的渠道</label><div style="max-height:340px;overflow-y:auto;border:1px solid var(--border);border-radius:var(--radius)"><table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr style="position:sticky;top:0;background:var(--bg2)"><th style="padding:7px;width:90px">排序</th><th style="padding:7px;width:70px">启用</th><th style="padding:7px">渠道</th><th style="padding:7px;width:100px">账号数</th></tr></thead><tbody id="routeChannelBody">${routeChannelRows(route)}</tbody></table></div></div>`, async () => {
    const nextRoute = {...route, enabled: document.getElementById('rdEnabled').value === 'true', model: document.getElementById('rdModel').value.trim(), remark: document.getElementById('rdRemark').value.trim(), entries: collectRouteChannelEntries(), ...readApiKeyScope()};
    if (isNew) window._modelRoutes.push(nextRoute); else window._modelRoutes[i] = nextRoute;
    await saveModelRouteDetail(isNew ? window._modelRoutes.length - 1 : i);
    toast('模型专用线路已保存', 'success');
    await renderModelRoutingPage();
  });
  setTimeout(() => {
    const modelInput = document.getElementById('rdModel');
    if (modelInput) {
      modelInput.onchange = () => refreshRouteChannelBody(route);
    }
    bindRouteChannelSwitches();
  }, 0);
}

async function toggleModelRouteEnabled(i, enabled) {
  window._modelRoutes[i].enabled = enabled;
  await saveModelRouteDetail(i);
  toast('模型专用线路已保存', 'success');
  await renderModelRoutingPage();
}

async function setModelRouteEnabled(i, value) {
  await toggleModelRouteEnabled(i, value === 'true');
}async function saveModelRouteDetail(i) {
  const route = window._modelRoutes[i];
  if (route.id) {
    return await api(`/admin/model-routes/${encodeURIComponent(route.id)}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(route)});
  }
  return await api('/admin/model-routes', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(route)});
}

function addModelRouteRow() {
  openRouteDetail(null);
}
async function deleteModelRoute(i) {
  const route = window._modelRoutes[i];
  if (!route || !route.id) return;
  if (!confirm(`确认删除模型专用线路 ${route.model || route.id}？`)) return;
  await api(`/admin/model-routes/${encodeURIComponent(route.id)}`, {method:'DELETE'});
  toast('模型专用线路已删除', 'success');
  await renderModelRoutingPage();
}

function groupModelRow(model='', isFirst=false) {
  const pinBtn = isFirst ? '' : '<button class="btn sm group-model-pin" onclick="pinGroupModel(this)" title="置顶到首位" style="padding:2px 6px;font-size:13px">📌</button>';
  return `<tr style="border-bottom:1px solid var(--border)"><td style="padding:7px;white-space:nowrap">${pinBtn}<button class="btn sm" onclick="moveRouteEntry(this,-1)">↑</button><button class="btn sm" onclick="moveRouteEntry(this,1)">↓</button></td><td style="padding:7px">${searchSelectHtml({id:'gm_' + Math.random().toString(36).slice(2, 9), value:model, placeholder:'选择模型', options:modelOptionList(), valueClass:'gm-model', clearable:true})}</td><td style="padding:7px;text-align:right"><button class="btn danger sm" onclick="this.closest('tr').remove()">删除</button></td></tr>`;
}

function pinGroupModel(btn) {
  const row = btn.closest('tr');
  const tbody = row.parentNode;
  if (!tbody || row === tbody.firstElementChild) return;
  tbody.insertBefore(row, tbody.firstElementChild);
  tbody.querySelectorAll('tr').forEach((r, idx) => {
    if (idx === 0) {
      const pin = r.querySelector('.group-model-pin');
      if (pin) pin.remove();
    } else {
      if (!r.querySelector('.group-model-pin')) {
        const btnEl = document.createElement('button');
        btnEl.className = 'btn sm group-model-pin';
        btnEl.onclick = () => pinGroupModel(btnEl);
        btnEl.title = '置顶到首位';
        btnEl.style.cssText = 'padding:2px 6px;font-size:13px';
        btnEl.textContent = '📌';
        r.querySelector('td').insertBefore(btnEl, r.querySelector('td').firstChild);
      }
    }
  });
}

function appendGroupModelRow() {
  const tbody = document.getElementById('groupModelBody');
  if (!tbody) return;
  tbody.insertAdjacentHTML('beforeend', groupModelRow('', false));
}

function openGroupDetail(name) {
  const isNew = name === null || name === undefined;
  const group = isNew ? {enabled:true, name:'', remark:'', hidden_in_admin:false, extra_cache:false, models:[], use_all_api_keys:true, api_key_ids:[], provider_whitelist:[], provider_blacklist:[], selection_strategy: 'sequential'} : (window._modelGroups[name] || {enabled:true, models:[], use_all_api_keys:true, provider_whitelist:[], provider_blacklist:[], selection_strategy: 'sequential'});
  const providerOptions = ((window._modelRoutingMeta || {}).providers || []).map(p => ({value: p.name, label: providerDisplayName(p.name)}));
  const whitelistTags = (group.provider_whitelist || []).map(p => providerTagHtml(p, 'wl')).join('');
  const blacklistTags = (group.provider_blacklist || []).map(p => providerTagHtml(p, 'bl')).join('');
  const copyAction = isNew ? '' : `<div style="display:flex;justify-content:flex-end;margin-bottom:10px"><button class="btn sm" onclick="openCopyModelGroup(${jsArg(name)})">复制模型组</button></div>`;
  openModal(isNew ? '新增模型组' : '模型组详情', `${copyAction}<div class="form-row"><div class="form-group"><label>组名</label><input id="gdName" value="${escAttr(isNew ? '' : name)}" ${isNew ? '' : 'readonly'}></div><div class="form-group"><label>备注名</label><input id="gdRemark" value="${escAttr(group.remark || group.display_name || '')}" placeholder="首页/客户端列表展示名，不影响调用模型名"></div></div><div class="form-row"><div class="form-group"><label>启用</label><select id="gdEnabled"><option value="true" ${group.enabled!==false?'selected':''}>启用</option><option value="false" ${group.enabled===false?'selected':''}>禁用</option></select></div><div class="form-group"><label>可使用 API Key</label><select id="scopeAll" onchange="document.getElementById('scopeKeys').disabled=this.value==='true'"><option value="true" ${group.use_all_api_keys!==false?'selected':''}>全部</option><option value="false" ${group.use_all_api_keys===false?'selected':''}>指定</option></select></div></div><div class="form-group"><label>选择策略</label><select id="gdSelectionStrategy"><option value="sequential" ${(group.selection_strategy||'sequential')==='sequential'?'selected':''}>顺序（按成员列表逐个尝试）</option><option value="random_member" ${group.selection_strategy==='random_member'?'selected':''}>渠道随机（随机抽成员，成员内按现状）</option><option value="random_all" ${group.selection_strategy==='random_all'?'selected':''}>全部随机（随机抽成员 + 渠道 + 账号）</option></select><div class="form-hint">仅影响本组内成员 / 账号选择顺序；成员内账号权重 / 限流逻辑不变。</div></div><div class="form-row"><label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="gdHidden" ${group.hidden_in_admin||group.extra_cache?'checked':''}> 管理端模型列表隐藏</label><label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="gdExtraCache" ${group.extra_cache?'checked':''}> 额外缓存模型（/v1/models 与发送消息可用）</label></div>${apiKeyScopeHtml(group)}<div class="form-group"><label>组内模型</label><table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr><th style="padding:7px;width:90px">排序</th><th style="padding:7px">模型</th><th style="padding:7px;width:80px">操作</th></tr></thead><tbody id="groupModelBody">${(group.models || []).map((m, idx) => groupModelRow(m, idx === 0)).join('') || groupModelRow('', true)}</tbody></table><button class="btn sm" style="margin-top:8px" onclick="appendGroupModelRow()">+ 增加模型</button></div><div class="form-row"><div class="form-group"><label>渠道白名单 <span class="form-hint" style="display:inline">不设置则不限，设置后仅允许指定渠道</span></label><div id="whitelistTags" style="display:flex;flex-wrap:wrap;gap:4px;min-height:28px;padding:4px;border:1px solid var(--border);border-radius:4px">${whitelistTags}</div>${searchSelectHtml({id:'wlInput', placeholder:'输入或选择渠道', options:providerOptions, mode:'tag', kind:'wl', container:'whitelistTags', style:'margin-top:4px'})}</div><div class="form-group"><label>渠道黑名单 <span class="form-hint" style="display:inline">设置后禁止指定渠道</span></label><div id="blacklistTags" style="display:flex;flex-wrap:wrap;gap:4px;min-height:28px;padding:4px;border:1px solid var(--border);border-radius:4px">${blacklistTags}</div>${searchSelectHtml({id:'blInput', placeholder:'输入或选择渠道', options:providerOptions, mode:'tag', kind:'bl', container:'blacklistTags', style:'margin-top:4px'})}</div></div>`, async () => {
    const nextName = isNew ? document.getElementById('gdName').value.trim() : name;
    if (!nextName) throw new Error('模型组名称不能为空');
    const whitelist = [...document.querySelectorAll('#whitelistTags .prov-tag')].map(el => el.dataset.name);
    const blacklist = [...document.querySelectorAll('#blacklistTags .prov-tag')].map(el => el.dataset.name);
    const nextGroup = {...group, name: nextName, enabled: document.getElementById('gdEnabled').value === 'true', remark: document.getElementById('gdRemark').value.trim(), hidden_in_admin: document.getElementById('gdHidden').checked, extra_cache: document.getElementById('gdExtraCache').checked, models: [...document.querySelectorAll('#groupModelBody .gm-model')].map(x => x.value.trim()).filter(Boolean), provider_whitelist: whitelist, provider_blacklist: blacklist, ...readApiKeyScope(), selection_strategy: document.getElementById('gdSelectionStrategy').value};
    window._pendingModelGroup = nextGroup;
    window._modelGroups[nextName] = nextGroup;
    await saveModelGroupDetail(isNew ? null : name);
    toast('模型组已保存', 'success');
    await renderModelRoutingPage();
  });
}

function nextCopyGroupName(sourceName) {
  const groups = window._modelGroups || {};
  let candidate = `${sourceName}-copy`;
  let index = 2;
  while (groups[candidate]) {
    candidate = `${sourceName}-copy-${index}`;
    index += 1;
  }
  return candidate;
}

function validateCopyModelGroupName() {
  const input = document.getElementById('copyGroupName');
  const error = document.getElementById('copyGroupNameError');
  const confirm = document.getElementById('copyModelGroupConfirm');
  const name = (input?.value || '').trim();
  let message = '';
  if (!name) message = '模型组名称不能为空';
  else if ((window._modelGroups || {})[name]) message = '模型组名称已存在';
  if (error) error.textContent = message;
  if (confirm) confirm.disabled = !!message;
  return !message;
}

function openCopyModelGroup(sourceName) {
  const source = (window._modelGroups || {})[sourceName];
  if (!source) { toast('模型组不存在', 'error'); return; }
  const candidate = nextCopyGroupName(sourceName);
  openModal('复制模型组', `<div class="form-group"><label>来源组</label><input value="${escAttr(sourceName)}" readonly></div><div class="form-group"><label>新组名</label><input id="copyGroupName" value="${escAttr(candidate)}" oninput="validateCopyModelGroupName()"><div class="form-hint">将复制组内模型、渠道过滤、缓存和 API Key 范围。</div><div class="time-range-error" id="copyGroupNameError"></div></div>`, async () => {
    if (!validateCopyModelGroupName()) throw new Error(document.getElementById('copyGroupNameError')?.textContent || '模型组名称无效');
    await copyModelGroup(sourceName, document.getElementById('copyGroupName').value.trim());
  });
  setTimeout(() => {
    const confirm = document.querySelector('.modal-footer .btn.primary');
    if (confirm) confirm.id = 'copyModelGroupConfirm';
    validateCopyModelGroupName();
  }, 0);
}

async function copyModelGroup(sourceName, nextName) {
  const source = (window._modelGroups || {})[sourceName];
  if (!source) throw new Error('模型组不存在');
  const copy = JSON.parse(JSON.stringify(source));
  copy.name = nextName;
  copy.enabled = source.enabled !== false;
  copy.remark = source.remark || '';
  copy.models = [...(source.models || [])];
  copy.provider_whitelist = [...(source.provider_whitelist || [])];
  copy.provider_blacklist = [...(source.provider_blacklist || [])];
  copy.use_all_api_keys = source.use_all_api_keys !== false;
  copy.api_key_ids = [...(source.api_key_ids || [])];
  copy.api_key_names = [...(source.api_key_names || [])];
  copy.hidden_in_admin = !!source.hidden_in_admin;
  copy.extra_cache = !!source.extra_cache;
  copy.selection_strategy = source.selection_strategy || 'sequential';
  const previousGroup = window._modelGroups[nextName];
  window._modelGroups[nextName] = copy;
  try {
    await saveModelRouting();
  } catch (error) {
    if (previousGroup === undefined) delete window._modelGroups[nextName];
    else window._modelGroups[nextName] = previousGroup;
    throw error;
  }
  toast('模型组已复制', 'success');
  await renderModelRoutingPage();
}

async function toggleModelGroupEnabled(name, enabled) {
  window._modelGroups[name].enabled = enabled;
  window._modelGroups[name].name = window._modelGroups[name].name || name;
  await saveModelGroupDetail(name);
  toast('模型组已保存', 'success');
  await renderModelRoutingPage();
}

async function saveModelGroupDetail(name) {
  const group = name ? window._modelGroups[name] : window._pendingModelGroup;
  if (!group) throw new Error('模型组不存在');
  if (name) {
    if (!group.name) group.name = name;
    return await api(`/admin/model-groups/${encodeURIComponent(name)}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(group)});
  }
  return await api('/admin/model-groups', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(group)});
}

function addModelGroupRow() {
  openGroupDetail(null);
}
async function deleteModelGroup(name) {
  if (!confirm(`确认删除模型组 ${name}？`)) return;
  await api(`/admin/model-groups/${encodeURIComponent(name)}`, {method:'DELETE'});
  toast('模型组已删除', 'success');
  await renderModelRoutingPage();
}

function providerTagHtml(name, kind) {
  return `<span class="prov-tag" data-name="${escAttr(name)}" title="${escAttr(name)}" style="display:inline-flex;align-items:center;gap:4px;padding:2px 8px;background:var(--bg3);border-radius:12px;font-size:11px">${esc(providerDisplayName(name))}<button class="btn xs ghost" style="padding:0 4px" onclick="this.parentElement.remove()">×</button></span>`;
}
function addProviderTag(kind, containerId, inputId) {
  const inp = document.getElementById(inputId);
  const container = document.getElementById(containerId);
  const v = (inp.value || '').trim();
  if (!v) return;
  if ([...container.querySelectorAll('.prov-tag')].some(el => el.dataset.name === v)) {
    inp.value = '';
    return;
  }
  container.insertAdjacentHTML('beforeend', providerTagHtml(v, kind));
  inp.value = '';
}

function normalizeRoutesForSave(routes) {
  return (routes || []).map(route => {
    const entries = Array.isArray(route.entries) ? route.entries.filter(e => e && e.provider) : [];
    return {...route, entries};
  });
}

function validateRoutesForSave(routes) {
  const invalid = (routes || []).find(route => route.enabled !== false && (!(route.model || '').trim() || !Array.isArray(route.entries) || route.entries.filter(e => e && e.provider).length === 0));
  if (invalid) {
    toast('请先打开模型专用线路详情，选择模型并确认支持渠道后再保存', 'error');
    return false;
  }
  return true;
}

async function saveModelRouting() {
  const routes = normalizeRoutesForSave(window._modelRoutes || []);
  if (!validateRoutesForSave(routes)) return;
  await api('/admin/model-routing', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({model_routes:{routes},model_groups:{groups:window._modelGroups || {}}})});
  window._modelRoutes = routes;
  toast('模型路由/分组已保存', 'success');
  await renderModelRoutingPage();
}

async function showCustomConfig(name) {
  const cfg = await api(`/admin/config/providers/${name}`);
  openModal(`编辑自定义渠道 - ${name}`, `
    <div class="config-panel">
      <div class="config-panel-title"><h4>基础信息</h4><span class="meta">展示名称与协议类型</span></div>
      <div class="form-group"><label>渠道备注</label><input id="ccRemark" value="${escAttr(cfg.remark || '')}" placeholder="如：DeepSeek 官方渠道"></div>
      <div class="form-row">
        <div class="form-group"><label>协议</label><select id="ccProtocol" onchange="syncCcChatPath()"><option value="openai" ${(cfg.protocol||'openai')==='openai'?'selected':''}>OpenAI 兼容</option><option value="anthropic" ${cfg.protocol==='anthropic'?'selected':''}>Anthropic 兼容</option><option value="responses" ${cfg.protocol==='responses'?'selected':''}>OpenAI Responses API</option></select></div>
        <div class="form-group"><label>客户端伪装<span class="hint-tip" data-tip="为出向请求注入对应客户端的 User-Agent 等标识。">?</span></label><select id="ccClientPreset">${[['none','不伪装'],['claude-code','Claude Code'],['codex-cli','Codex CLI'],['cursor','Cursor'],['cline','Cline'],['roo-code','Roo Code'],['gemini-cli','Gemini CLI']].map(([v,l]) => `<option value="${v}" ${(cfg.client_preset||'none')===v?'selected':''}>${l}</option>`).join('')}</select></div>
      </div>
    </div>
    <div class="config-panel">
      <div class="config-panel-title"><h4>接口配置</h4><span class="meta">上游地址与请求路径</span></div>
      <div class="form-group"><label>服务地址<span class="hint-tip" data-tip="填写上游 API 的基础地址，不需要填写鉴权请求头。">?</span></label><input id="ccBaseUrl" value="${escAttr(cfg.base_url || '')}" placeholder="https://api.example.com"></div>
      <div class="form-row">
        <div class="form-group"><label>聊天接口路径</label><input id="ccChatPath" value="${escAttr(cfg.chat_path || '')}" placeholder="/v1/chat/completions、/v1/messages 或 /v1/responses"></div>
        <div class="form-group"><label>模型接口路径</label><input id="ccModelsPath" value="${escAttr(cfg.models_path || '/v1/models')}"></div>
      </div>
      <div class="form-row">
        <div class="form-group"><label>图片生成路径</label><input id="ccImagePath" value="${escAttr(cfg.image_path || '/v1/images/generations')}" placeholder="/v1/images/generations"></div>
        <div class="form-group"><label>视频生成路径</label><input id="ccVideoPath" value="${escAttr(cfg.video_path || '/v1/videos/generations')}" placeholder="/v1/videos/generations"></div>
      </div>
      <div class="form-row">
        <div class="form-group"><label>定时更新模型列表<span class="hint-tip" data-tip="关闭后只跳过周期性自动刷新；模型管理卡的&quot;获取模型列表&quot;按钮仍可手动从上游拉取。">?</span></label><select id="ccAutoUpdateModels"><option value="false" ${cfg.auto_update_models!==true?'selected':''}>关闭</option><option value="true" ${cfg.auto_update_models===true?'selected':''}>开启</option></select></div>
        <div class="form-group"><label>请求超时（秒）<span class="hint-tip" data-tip="上游请求的整体超时，含连接、读取与流式响应；默认 600s。">?</span></label><input id="ccTimeout" type="number" min="1" value="${cfg.timeout||600}"></div>
      </div>
    </div>
    <div class="config-panel">
      <div class="config-panel-title"><h4>账号默认值</h4><span class="meta">新账号和未单独配置账号使用</span></div>
      <div class="form-row">
        <div class="form-group"><label>账号默认优先级<span class="hint-tip" data-tip="数字越小越优先。">?</span></label><input type="number" id="ccPriority" value="${cfg.account_priority ?? 100}"></div>
        <div class="form-group"><label>账号默认权重</label><input type="number" id="ccWeight" value="${cfg.account_weight ?? 1}"></div>
      </div>
    </div>
    <div class="config-panel">
      <div class="config-panel-title"><h4>检测配置</h4><span class="meta">自动健康检查</span></div>
      <div class="form-row">
        <div class="form-group"><label>自动测试</label><select id="ccHealthEnabled"><option value="false" ${(cfg.health_check||{}).enabled!==true?'selected':''}>关闭</option><option value="true" ${(cfg.health_check||{}).enabled===true?'selected':''}>开启</option></select></div>
        <div class="form-group"><label>测试模型</label><input id="ccHealthModel" value="${escAttr((cfg.health_check||{}).test_model || '')}" placeholder="留空则使用第一个模型"></div>
        <div class="form-group"><label>间隔(分钟)</label><input type="number" id="ccHealthInterval" value="${(cfg.health_check||{}).interval_minutes || 30}"></div>
      </div>
      <div class="form-group"><label>测试提示词</label><input id="ccHealthPrompt" value="${escAttr((cfg.health_check||{}).test_prompt || 'hi')}"></div>
    </div>
  `, async () => {
    const data = {
      remark: document.getElementById('ccRemark').value.trim(),
      protocol: document.getElementById('ccProtocol').value,
      auto_update_models: document.getElementById('ccAutoUpdateModels')?.value === 'true',
      timeout: parseInt(document.getElementById('ccTimeout')?.value) || 600,
      base_url: document.getElementById('ccBaseUrl').value.trim(),
      chat_path: document.getElementById('ccChatPath').value.trim(),
      models_path: document.getElementById('ccModelsPath').value.trim(),
      image_path: document.getElementById('ccImagePath')?.value.trim() || '/v1/images/generations',
      video_path: document.getElementById('ccVideoPath')?.value.trim() || '/v1/videos/generations',
      account_priority: parseIntField('ccPriority', 100),
      account_weight: parseIntField('ccWeight', 1),
      health_check: {
        enabled: document.getElementById('ccHealthEnabled').value === 'true',
        interval_minutes: parseIntField('ccHealthInterval', 30),
        test_model: document.getElementById('ccHealthModel').value.trim(),
        test_prompt: document.getElementById('ccHealthPrompt').value || 'hi',
      },
      client_preset: document.getElementById('ccClientPreset').value,
    };
    await api(`/admin/providers/${name}/custom`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast('自定义渠道配置已保存', 'success');
    await refreshProviderPage(name);
  });
}

// ==================== 账号操作 ====================
function formatDateTimeLocal(ts) {
  const d = new Date(ts * 1000);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function timeRangeFilterHtml({prefix, startLabel='开始时间', endLabel='结束时间'}) {
  const startId = `${prefix}Start`;
  const endId = `${prefix}End`;
  const errorId = `${prefix}TimeError`;
  const summaryId = `${prefix}TimeSummary`;
  const panelId = `${prefix}TimePanel`;
  return `<div class="form-group time-range-filter" data-time-prefix="${escAttr(prefix)}">
    <label>时间范围</label>
    <button type="button" class="btn ghost time-range-trigger" onclick="toggleTimeRangePanel('${escAttr(prefix)}')">
      <span class="time-range-summary" id="${escAttr(summaryId)}">请选择时间范围</span>
      <span>▾</span>
    </button>
    <div class="time-range-panel hidden" id="${escAttr(panelId)}">
      <div>
        <div class="time-range-panel-title">快捷选择</div>
        <div class="time-shortcuts">
          <button type="button" class="btn ghost" data-range="1h" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','1h')">近1小时</button>
          <button type="button" class="btn ghost" data-range="2h" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','2h')">近2小时</button>
          <button type="button" class="btn ghost" data-range="3h" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','3h')">近3小时</button>
          <button type="button" class="btn ghost" data-range="6h" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','6h')">近6小时</button>
          <button type="button" class="btn ghost" data-range="12h" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','12h')">近12小时</button>
          <button type="button" class="btn ghost" data-range="24h" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','24h')">近24小时</button>
          <button type="button" class="btn ghost" data-range="today" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','today')">今天</button>
          <button type="button" class="btn ghost" data-range="yesterday" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','yesterday')">昨天</button>
          <button type="button" class="btn ghost" data-range="default" onclick="applyTimeRangeShortcut('${escAttr(prefix)}','default')">恢复默认</button>
        </div>
      </div>
      <div>
        <div class="time-range-panel-title">自定义范围</div>
        <div class="time-range-fields">
          <div class="form-group"><label>${esc(startLabel)}</label><input class="date-input" id="${escAttr(startId)}" placeholder="选择开始时间"></div>
          <div class="form-group"><label>${esc(endLabel)}</label><input class="date-input" id="${escAttr(endId)}" placeholder="选择结束时间"></div>
        </div>
        <div class="time-range-error" id="${escAttr(errorId)}"></div>
        <div class="time-range-actions">
          <button type="button" class="btn ghost" onclick="cancelTimeRange('${escAttr(prefix)}')">取消</button>
          <button type="button" class="btn primary" onclick="confirmTimeRange('${escAttr(prefix)}')">确定</button>
        </div>
      </div>
    </div>
  </div>`;
}
function initDateTimePicker(id, options={}) {
  const el = document.getElementById(id);
  if (!el || typeof flatpickr === 'undefined') return null;
  if (el._flatpickr) el._flatpickr.destroy();
  return flatpickr(el, {
    enableTime: true,
    time_24hr: true,
    minuteIncrement: 1,
    dateFormat: 'Y-m-d H:i',
    locale: flatpickr.l10ns?.zh || 'zh',
    allowInput: true,
    disableMobile: true,
    ...options,
  });
}
function initDateTimePickers(...ids) { ids.forEach(id => initDateTimePicker(id)); }

function defaultTimeRange() {
  const now = Math.floor(Date.now()/1000);
  return {start: now - 86400, end: now + 7200};
}

function timeRangeInputIds(prefix) {
  return {startId: `${prefix}Start`, endId: `${prefix}End`, errorId: `${prefix}TimeError`, summaryId: `${prefix}TimeSummary`, panelId: `${prefix}TimePanel`};
}

function setTimeRangeError(prefix, message='') {
  const el = document.getElementById(timeRangeInputIds(prefix).errorId);
  if (el) el.textContent = message;
}

function setTimeRangeInputs(prefix, range) {
  const {startId, endId} = timeRangeInputIds(prefix);
  const startEl = document.getElementById(startId);
  const endEl = document.getElementById(endId);
  const startValue = formatDateTimeLocal(range.start);
  const endValue = formatDateTimeLocal(range.end);
  if (startEl?._flatpickr) startEl._flatpickr.setDate(startValue, false, 'Y-m-d H:i');
  else if (startEl) startEl.value = startValue;
  if (endEl?._flatpickr) endEl._flatpickr.setDate(endValue, false, 'Y-m-d H:i');
  else if (endEl) endEl.value = endValue;
  setTimeRangeError(prefix, '');
  syncTimeRangeLimits(prefix);
}

function syncTimeRangeLimits(prefix) {
  const {startId, endId} = timeRangeInputIds(prefix);
  const startEl = document.getElementById(startId);
  const endEl = document.getElementById(endId);
  const startDate = startEl?.value ? new Date(startEl.value) : null;
  const endDate = endEl?.value ? new Date(endEl.value) : null;
  if (endEl?._flatpickr) endEl._flatpickr.set('minDate', startDate && !Number.isNaN(startDate.getTime()) ? startDate : null);
  if (startEl?._flatpickr) startEl._flatpickr.set('maxDate', endDate && !Number.isNaN(endDate.getTime()) ? endDate : null);
}

function updateTimeRangeSummary(prefix, range) {
  const el = document.getElementById(timeRangeInputIds(prefix).summaryId);
  if (el) el.textContent = `${formatDateTimeLocal(range.start)} ~ ${formatDateTimeLocal(range.end)}`;
}

function timeRangeCurrentRange(prefix) {
  return window._timeRangeDrafts?.[prefix] || window[`_${prefix}TimeRange`] || defaultTimeRange();
}

function showTimeRangePanel(prefix) {
  const panel = document.getElementById(timeRangeInputIds(prefix).panelId);
  if (panel) panel.classList.remove('hidden');
}

function hideTimeRangePanel(prefix) {
  const panel = document.getElementById(timeRangeInputIds(prefix).panelId);
  if (panel) panel.classList.add('hidden');
}

function openTimeRangePanel(prefix) {
  const range = timeRangeCurrentRange(prefix);
  window._timeRangeDrafts ||= {};
  window._timeRangeDrafts[prefix] = {...range};
  setTimeRangeInputs(prefix, range);
  updateTimeRangeSummary(prefix, range);
  setTimeRangeError(prefix, '');
  showTimeRangePanel(prefix);
}

function toggleTimeRangePanel(prefix) {
  const panel = document.getElementById(timeRangeInputIds(prefix).panelId);
  if (!panel) return;
  if (panel.classList.contains('hidden')) openTimeRangePanel(prefix);
  else hideTimeRangePanel(prefix);
}

function closeTimeRangePanel(prefix) {
  hideTimeRangePanel(prefix);
}

function applyTimeRangeShortcut(prefix, shortcut) {
  const range = rangeForShortcut(shortcut);
  window._timeRangeDrafts ||= {};
  window._timeRangeDrafts[prefix] = range;
  setTimeRangeInputs(prefix, range);
  updateTimeRangeSummary(prefix, range);
  setTimeRangeError(prefix, '');
}

function readTimeRangeFilter(prefix) {
  const {startId, endId} = timeRangeInputIds(prefix);
  const startInput = document.getElementById(startId)?.value;
  const endInput = document.getElementById(endId)?.value;
  const startDate = startInput ? new Date(startInput) : null;
  const endDate = endInput ? new Date(endInput) : null;
  const start = startDate ? Math.floor(startDate.getTime()/1000) : null;
  const end = endDate ? Math.floor(endDate.getTime()/1000) : null;
  if (start === null || end === null || Number.isNaN(start) || Number.isNaN(end)) {
    setTimeRangeError(prefix, '请选择有效时间');
    return null;
  }
  if (start > end) {
    setTimeRangeError(prefix, '开始时间不能晚于结束时间');
    return null;
  }
  setTimeRangeError(prefix, '');
  return {start, end};
}

function confirmTimeRange(prefix) {
  const range = readTimeRangeFilter(prefix);
  if (!range) return;
  window._timeRangeDrafts ||= {};
  window._timeRangeDrafts[prefix] = range;
  if (prefix === 'rl') window._rlTimeRange = range;
  if (prefix === 'dd') window._ddTimeRange = range;
  updateTimeRangeSummary(prefix, range);
  hideTimeRangePanel(prefix);
}

function cancelTimeRange(prefix) {
  const range = timeRangeCurrentRange(prefix);
  setTimeRangeInputs(prefix, range);
  updateTimeRangeSummary(prefix, range);
  setTimeRangeError(prefix, '');
  hideTimeRangePanel(prefix);
}

function initTimeRangeFilter(prefix, range) {
  const {startId, endId} = timeRangeInputIds(prefix);
  initDateTimePicker(startId, {onChange: () => { setTimeRangeError(prefix, ''); syncTimeRangeLimits(prefix); }});
  initDateTimePicker(endId, {onChange: () => { setTimeRangeError(prefix, ''); syncTimeRangeLimits(prefix); }});
  window._timeRangeDrafts ||= {};
  if (range) {
    window._timeRangeDrafts[prefix] = {...range};
    setTimeRangeInputs(prefix, range);
    updateTimeRangeSummary(prefix, range);
  }
  syncTimeRangeLimits(prefix);
}

function rangeForShortcut(shortcut) {
  const nowDate = new Date();
  const now = Math.floor(nowDate.getTime()/1000);
  if (shortcut === '1h') return {start: now - 3600, end: now};
  if (shortcut === '2h') return {start: now - 2 * 3600, end: now};
  if (shortcut === '3h') return {start: now - 3 * 3600, end: now};
  if (shortcut === '6h') return {start: now - 6 * 3600, end: now};
  if (shortcut === '12h') return {start: now - 12 * 3600, end: now};
  if (shortcut === '24h') return {start: now - 86400, end: now};
  if (shortcut === 'today') {
    const start = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate(), 0, 0, 0);
    return {start: Math.floor(start.getTime()/1000), end: now};
  }
  if (shortcut === 'yesterday') {
    const start = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() - 1, 0, 0, 0);
    const end = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() - 1, 23, 59, 0);
    return {start: Math.floor(start.getTime()/1000), end: Math.floor(end.getTime()/1000)};
  }
  return defaultTimeRange();
}

function requestLogFilterOptions() {
  const providers = [...new Set((S.providers || []).map(p => p.name).filter(Boolean))];
  const models = [...new Set((S.providers || []).flatMap(p => (p.models || []).map(m => m.id || m).filter(Boolean)))];
  return {providers, models};
}

function requestLogFilterHtml(provider='', model='', success='') {
  const {providers, models} = requestLogFilterOptions();
  return `<div class="card"><div class="card-header"><h3>筛选</h3></div><div class="card-body">
    <div class="toolbar-panel">
      ${timeRangeFilterHtml({prefix:'rl'})}
      <div class="form-row" style="flex:1;margin-bottom:0">
        <div class="form-group"><label>渠道</label>${searchSelectHtml({id:'rlProvider', value:provider, placeholder:'输入或选择渠道', options:providers})}</div>
        <div class="form-group"><label>模型</label>${searchSelectHtml({id:'rlModel', value:model, placeholder:'输入或选择模型', options:models})}</div>
        <div class="form-group"><label>状态</label><select id="rlSuccess"><option value="">全部</option><option value="true" ${success==='true'?'selected':''}>成功</option><option value="false" ${success==='false'?'selected':''}>失败</option></select></div>
      </div>
      <button type="button" class="btn primary toolbar-query-btn" onclick="renderRequestLogsPage(1)">查询</button>
    </div>
  </div></div>`;
}

function renderRequestLogsShell() {
  window._rlTimeRange = defaultTimeRange();
  document.getElementById('content').innerHTML = requestLogFilterHtml() + '<div class="card"><div class="card-body"><div class="empty">设置筛选条件后点击查询加载请求日志</div></div></div>';
  initTimeRangeFilter('rl', window._rlTimeRange);
  renderRequestLogsPage(1, window._rlPageSize || 20);
}

function formatRequestLogModel(r) {
  const requested = r.requested_model || r.model || '-';
  const actual = r.actual_model || r.model || '';
  if (actual && actual !== requested) return `<span class="table-stack" style="gap:2px;color:var(--blue)"><span>${esc(requested)}</span><span class="tag" style="font-size:10px;padding:1px 6px;background:rgba(77,140,247,.12);color:var(--blue)" title="实际 ${escAttr(actual)}">实际 ${esc(actual)}</span></span>`;
  return `<span style="color:var(--blue)">${esc(requested)}</span>`;
}

async function renderRequestLogsPage(page=1, pageSize=20, refreshLatest=false) {
  window._rlPage = page;
  window._rlPageSize = pageSize;
  if (!window._rlTimeRange || refreshLatest) {
    window._rlTimeRange = defaultTimeRange();
    initTimeRangeFilter('rl', window._rlTimeRange);
  }
  const range = readTimeRangeFilter('rl');
  if (!range) return;
  const {start, end} = range;
  window._rlTimeRange = {start, end};
  const provider = document.getElementById('rlProvider')?.value.trim() || '';
  const model = document.getElementById('rlModel')?.value.trim() || '';
  const success = document.getElementById('rlSuccess')?.value || '';
  const offset = (page - 1) * pageSize;
  const qs = new URLSearchParams({limit:String(pageSize), offset:String(offset), start_time:String(start), end_time:String(end)});
  if (provider) qs.set('provider_name', provider);
  if (model) qs.set('model', model);
  if (success) qs.set('success', success);
  const data = await api('/admin/request-logs?' + qs.toString());
  const rows = data.rows || [];
  const total = data.total || 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  const attemptValue = (x, keys, fallback='') => {
    for (const key of keys) {
      if (x && x[key] !== undefined && x[key] !== null && x[key] !== '') return x[key];
    }
    return fallback;
  };
  const finalAttempt = (r) => null;
  const attemptError = (r) => formatLogError(r.error_preview || '');
  const requestLogCell = (html, extra='') => `<td style="padding:7px 8px;text-align:center;vertical-align:middle;${extra}">${html}</td>`;
  const mkErrorPreview = (text, maxWidth='150px') => {
    const value = String(text || '');
    if (!value) return '';
    const widthStyle = maxWidth === '196px' ? 'width:196px;max-width:196px' : (maxWidth === '180px' ? 'width:180px;max-width:180px' : `width:${maxWidth};max-width:${maxWidth}`);
    return `<div title="${escAttr(value)}" style="font-size:11px;color:var(--red);margin:2px auto 0;${widthStyle};display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;white-space:normal;word-break:break-word;text-align:center">${esc(value)}</div>`;
  };
  const mkRequestIdTags = (r) => {
    const parent = r.parent_log_id != null ? `<span class="tag" style="font-family:var(--fontM);font-size:10px;background:rgba(77,140,247,.15);color:var(--blue)" title="所属主行 DB #${esc(r.parent_log_id)}">父 #${esc(r.parent_log_id)}</span>` : '';
    return `<div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center">
      <span class="tag" style="font-family:var(--fontM);font-size:10px">${esc(r.request_id || '-')}</span>
      ${parent}
    </div>`;
  };
  const mkRetryTags = (r) => {
    return mkRequestIdTags(r);
  };
  const mkTimeCell = (r) => {
    const fmtSec = v => v != null ? `${(Number(v) / 1000).toFixed(2)}s` : '-';
    const dur = fmtSec(r.duration_ms);
    let ttft = '-';
    if (!r.stream || !r.success) ttft = '-';
    else if (!r.first_token_ms) ttft = '-';
    else ttft = fmtSec(r.first_token_ms);
    const streamTag = r.stream ? '<span class="tag on" style="font-size:10px;padding:1px 5px;margin-left:4px">流式</span>' : '';
    return `<div><span style="font-weight:500">${dur}</span><span style="color:var(--text2);font-size:11px;margin-left:4px">/ ${ttft}</span>${streamTag}</div>`;
  };
  const mkTokenCell = (r) => {
    const total = (r.prompt_tokens||0) + (r.completion_tokens||0) + (r.cached_tokens||0) + (r.cache_creation_tokens||0);
    if (!total) return '<span style="color:var(--text2);font-size:11px">-</span>';
    return `<div style="display:flex;flex-direction:column;gap:3px;align-items:center">
      <div class="token-main-row" style="display:flex;gap:4px;align-items:center;justify-content:center;flex-wrap:wrap">
        <span class="tag on" style="font-size:10px;padding:1px 5px">入 ${r.prompt_tokens||0}</span>
        <span class="tag" style="font-size:10px;padding:1px 5px;background:rgba(77,140,247,.15);color:var(--blue)">出 ${r.completion_tokens||0}</span>
      </div>
      <div class="token-cache-row" style="display:flex;gap:4px;align-items:center;justify-content:center;flex-wrap:wrap">
        ${(r.cached_tokens||0)>0?'<span class="tag" style="font-size:10px;padding:1px 5px;background:rgba(105,113,128,.15);color:var(--text2)">缓存读 '+r.cached_tokens+'</span>':''}
        ${(r.cache_creation_tokens||0)>0?'<span class="tag" style="font-size:10px;padding:1px 5px;background:rgba(255,165,0,.15);color:#f39c12">写 '+r.cache_creation_tokens+'</span>':''}
      </div>
    </div>`;
  };
  const mkStatusCell = (r) => {
    if (r.success) return '<span class="status-badge ok"><span class="dot-sm green"></span>成功</span>';
    if (r.status === 'requesting') return '<span class="status-badge warn"><span class="dot-sm yellow"></span>请求中</span>';
    if (r.status === 'cancelled') return '<span class="status-badge off"><span class="dot-sm gray"></span>已取消</span>';
    if (r.status === 'empty_non_stream') return '<span class="status-badge warn"><span class="dot-sm yellow"></span>空响应</span>';
    return '<span class="status-badge err"><span class="dot-sm red"></span>失败</span>';
  };
  const mkErrorCell = (r) => mkErrorPreview(attemptError(r), '180px') || '<span style="color:var(--text2);font-size:11px">-</span>';
  const mkProviderCell = (r) => {
    const last = finalAttempt(r);
    const provider = attemptValue(last, ['provider', 'provider_name', 'channel'], r.provider_name || '-');
    const account = attemptValue(last, ['account', 'account_username', 'username'], r.account_username || '-');
    const accountLabel = accountDisplayName(provider, account);
    return `<div class="table-stack">${providerLinkTag(provider)}<span class="tag" title="${escAttr(account)}" style="font-size:11px;padding:2px 8px;background:rgba(105,113,128,.12);color:var(--text2);margin-top:4px">${esc(accountLabel)}</span></div>`;
  };
  const mkClientCell = (r) => `<span class="tag" title="${escAttr(r.client_type || 'unknown')}" style="font-size:10px;padding:1px 6px;background:rgba(105,113,128,.12);color:var(--text2)">${esc(clientTypeLabel(r.client_type || 'unknown'))}</span>`;

  const tableRows = rows.map(r => `<tr style="font-size:12px;border-bottom:1px solid var(--border)">
    <td style="padding:7px 8px;white-space:nowrap;text-align:center;vertical-align:middle">${new Date(r.time*1000).toLocaleString()}</td>
    ${requestLogCell(mkClientCell(r))}
    ${requestLogCell(mkProviderCell(r))}
    ${requestLogCell(esc(r.api_key_name||'-'))}
    <td style="padding:7px 8px;font-family:var(--fontM)">${formatRequestLogModel(r)}</td>
    ${requestLogCell(mkTimeCell(r))}
    ${requestLogCell(mkTokenCell(r))}
    ${requestLogCell(mkRetryTags(r))}
    ${requestLogCell(mkStatusCell(r))}
    ${requestLogCell(mkErrorCell(r))}
    ${requestLogCell(`<button class="btn sm" onclick="showRequestLogDetail(${r.id})">详情</button>`)}
  </tr>`).join('');

  let pageBtns = '';
  for (let i = 1; i <= totalPages; i++) {
    if (i === 1 || i === totalPages || (i >= page - 2 && i <= page + 2)) {
      pageBtns += `<button class="${i===page?'active':''}" onclick="renderRequestLogsPage(${i},${pageSize})">${i}</button>`;
    } else if (i === page - 3 || i === page + 3) {
      pageBtns += '<button disabled>...</button>';
    }
  }
  const startIdx = total > 0 ? offset + 1 : 0;
  const endIdx = Math.min(offset + pageSize, total);

  const filterHtml = requestLogFilterHtml(provider, model, success);

  document.getElementById('content').innerHTML = filterHtml + `<div class="card"><div class="card-header"><h3>请求日志</h3><span class="meta">${total} 条</span></div><div class="card-body" style="padding:0"><div style="overflow:auto;max-height:calc(100vh - 320px)"><table style="width:100%;min-width:1080px;border-collapse:collapse;table-layout:fixed"><colgroup><col style="width:150px"><col style="width:82px"><col style="width:130px"><col style="width:110px"><col style="width:145px"><col style="width:105px"><col style="width:135px"><col style="width:150px"><col style="width:82px"><col style="width:196px"><col style="width:70px"></colgroup><thead><tr style="font-size:11px;color:var(--text2);text-align:center;background:var(--bg3)"><th style="padding:7px 8px">时间</th><th style="padding:7px 8px;text-align:center;width:74px">客户端</th><th style="padding:7px 8px">渠道/账号</th><th style="padding:7px 8px">API Key</th><th style="padding:7px 8px;width:145px">模型</th><th style="padding:7px 8px;text-align:center">用时/首字</th><th style="padding:7px 8px;text-align:center">输入/输出</th><th style="padding:7px 8px">请求路径</th><th style="padding:7px 8px">结果</th><th style="padding:7px 8px;width:196px">异常内容</th><th style="padding:7px 8px">操作</th></tr></thead><tbody>${tableRows||'<tr><td colspan="11" class="empty">暂无日志</td></tr>'}</tbody></table></div>
  <div class="pagination">
    <div class="info">显示 ${startIdx}-${endIdx} / ${total} 条</div>
    <div class="pages">
      <button ${page<=1?'disabled':''} onclick="renderRequestLogsPage(${page-1},${pageSize})">上一页</button>
      ${pageBtns}
      <button ${page>=totalPages?'disabled':''} onclick="renderRequestLogsPage(${page+1},${pageSize})">下一页</button>
    </div>
    <div style="display:flex;align-items:center;gap:6px">
      <span style="color:var(--text2)">每页</span>
      <select onchange="renderRequestLogsPage(1,this.value)" style="background:var(--bg3);border:1px solid var(--border);border-radius:var(--radius);color:var(--textH);padding:3px 6px;font-size:12px">
        <option value="10" ${pageSize==10?'selected':''}>10</option>
        <option value="20" ${pageSize==20?'selected':''}>20</option>
        <option value="50" ${pageSize==50?'selected':''}>50</option>
        <option value="100" ${pageSize==100?'selected':''}>100</option>
      </select>
    </div>
  </div></div></div>`;
  document.getElementById('rlStart').value = formatDateTimeLocal(start);
  document.getElementById('rlEnd').value = formatDateTimeLocal(end);
  initTimeRangeFilter('rl', window._rlTimeRange);
}

function renderJsonTree(obj, key='', level=0) {
  if (obj === null) return `<span class="null">null</span>`;
  if (typeof obj === 'boolean') return `<span class="bool">${obj}</span>`;
  if (typeof obj === 'number') return `<span class="number">${obj}</span>`;
  if (typeof obj === 'string') return `<span class="string">"${esc(obj)}"</span>`;
  if (Array.isArray(obj)) {
    if (obj.length === 0) return '<span>[]</span>';
    const id = 'jt_' + Math.random().toString(36).slice(2);
    const items = obj.map((v,i) => `<div style="margin-left:16px"><span class="number">${i}</span>: ${renderJsonTree(v, '', level+1)}</div>`).join('');
    return `<span><span class="collapsible" onclick="toggleJsonTree('${id}')">[</span><span class="nested" id="${id}">${items}</span><span class="collapsible" onclick="toggleJsonTree('${id}')">]</span></span>`;
  }
  if (typeof obj === 'object') {
    const keys = Object.keys(obj);
    if (keys.length === 0) return '<span>{}</span>';
    const id = 'jt_' + Math.random().toString(36).slice(2);
    const items = keys.map(k => `<div style="margin-left:16px"><span class="key">"${esc(k)}"</span>: ${renderJsonTree(obj[k], k, level+1)}</div>`).join('');
    return `<span><span class="collapsible" onclick="toggleJsonTree('${id}')">{</span><span class="nested" id="${id}">${items}</span><span class="collapsible" onclick="toggleJsonTree('${id}')">}</span></span>`;
  }
  return esc(String(obj));
}
function toggleJsonTree(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.toggle('expanded');
  const expanded = el.classList.contains('expanded');
  [el.previousElementSibling, el.nextElementSibling].forEach(btn => {
    if (btn?.classList?.contains('collapsible')) btn.classList.toggle('expanded', expanded);
  });
}

function parseLogJsonValue(value, fallback) {
  if (value === null || value === undefined) return fallback;
  if (typeof value === 'string') {
    try { return JSON.parse(value); } catch { return fallback; }
  }
  return value;
}
function renderLogJson(obj) {
  return `<div class="json-tree" style="background:var(--bg);padding:10px;border-radius:var(--radius);overflow-x:auto">${renderJsonTree(obj ?? {})}</div>`;
}
function formatRawLogValue(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) {
    return value.map(v => typeof v === 'string' ? v : JSON.stringify(v, null, 2)).join('');
  }
  if (typeof value === 'object' && Array.isArray(value.events)) {
    return value.events.map(v => typeof v === 'string' ? v : JSON.stringify(v, null, 2)).join('');
  }
  try { return JSON.stringify(value, null, 2); } catch { return String(value); }
}
function renderRawLogText(text) {
  if (text === null || text === undefined || text === '') return '<span style="color:var(--text2);font-size:12px">空</span>';
  return `<pre style="white-space:pre-wrap;margin:0;font-family:var(--fontM);font-size:12px;color:var(--text);background:var(--bg3);padding:8px;border-radius:var(--radius);overflow:auto">${esc(String(text))}</pre>`;
}
function renderRawLogTree(value) {
  if (value === null || value === undefined) return '<span style="color:var(--text2);font-size:12px">无</span>';
  if (typeof value === 'string') return renderRawLogText(value);
  if (typeof value === 'boolean') return `<span class="bool">${value}</span>`;
  if (typeof value === 'number') return `<span class="number">${value}</span>`;
  if (Array.isArray(value)) {
    if (value.length === 0) return '<span>[]</span>';
    const id = 'raw_' + Math.random().toString(36).slice(2);
    const items = value.map((v,i) => `<div style="margin-left:16px"><span class="number">${i}</span>: ${renderRawLogTree(v)}</div>`).join('');
    return `<span><span class="collapsible" onclick="toggleJsonTree('${id}')">[</span><span class="nested" id="${id}">${items}</span><span class="collapsible" onclick="toggleJsonTree('${id}')">]</span></span>`;
  }
  if (typeof value === 'object') {
    const keys = Object.keys(value);
    if (keys.length === 0) return '<span>{}</span>';
    const id = 'raw_' + Math.random().toString(36).slice(2);
    const items = keys.map(k => `<div style="margin-left:16px"><span class="key">"${esc(k)}"</span>: ${renderRawLogTree(value[k])}</div>`).join('');
    return `<span><span class="collapsible" onclick="toggleJsonTree('${id}')">{</span><span class="nested" id="${id}">${items}</span><span class="collapsible" onclick="toggleJsonTree('${id}')">}</span></span>`;
  }
  return renderRawLogText(String(value));
}
function renderRawLogValue(value) {
  if (value === null || value === undefined || formatRawLogValue(value) === '') return '';
  return `<div class="json-tree" style="background:var(--bg);padding:10px;border-radius:var(--radius);overflow-x:auto">${renderRawLogTree(value)}</div>`;
}
function _copyBtnHtml(copyText) {
  if (copyText == null || copyText === '') return '';
  return `<button class="btn sm ghost" style="font-size:11px;padding:1px 8px;margin-left:6px" onclick="event.stopPropagation();copyLogText(this)" data-copy="${escAttr(copyText)}" title="复制">复制</button>`;
}
function renderLogSection(title, html, copyText=null) {
  const copyBtn = _copyBtnHtml(copyText);
  const labelInner = copyBtn
    ? `<span style="display:flex;align-items:center;justify-content:space-between"><span>${esc(title)}</span>${copyBtn}</span>`
    : esc(title);
  return `<div class="form-group"><label>${labelInner}</label><div class="log-block">${html || '<span style="color:var(--text2);font-size:12px">无</span>'}</div></div>`;
}
function renderScrollableLogSection(title, html, maxHeight='320px', copyText=null) {
  const copyBtn = _copyBtnHtml(copyText);
  const labelInner = copyBtn
    ? `<span style="display:flex;align-items:center;justify-content:space-between"><span>${esc(title)}</span>${copyBtn}</span>`
    : esc(title);
  return `<div class="form-group"><label>${labelInner}</label><div class="log-block" style="overflow:auto;max-height:${maxHeight}">${html || '<span style="color:var(--text2);font-size:12px">无</span>'}</div></div>`;
}
function renderCollapsibleLogSection(title, html, open=false, copyText=null) {
  const id = 'logsec_' + Math.random().toString(36).slice(2);
  const body = html || '<span style="color:var(--text2);font-size:12px">无</span>';
  const copyBtn = _copyBtnHtml(copyText);
  return `<div class="form-group">
    <label style="display:flex;align-items:center;justify-content:space-between;cursor:pointer" onclick="document.getElementById('${id}')?.classList.toggle('expanded')">
      <span>${esc(title)}</span><span style="display:inline-flex;align-items:center;gap:6px"><span class="tag" style="font-size:11px;padding:1px 6px">展开/收起</span>${copyBtn}</span>
    </label>
    <div id="${id}" class="nested ${open?'expanded':''} log-block">${body}</div>
  </div>`;
}
function toCopyText(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  try { return JSON.stringify(value, null, 2); } catch { return String(value); }
}
function copyLogText(btn) {
  const text = btn.dataset.copy || '';
  const original = btn.innerHTML;
  const finish = () => {
    btn.innerHTML = '已复制';
    setTimeout(() => { btn.innerHTML = original; }, 1200);
  };
  const fallback = () => {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      finish();
    } catch (e) {}
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(finish).catch(fallback);
  } else {
    fallback();
  }
}
function renderStatusCodeBadge(code) {
  const text = String(code ?? '').trim();
  if (!text) return '';
  const n = parseInt(text, 10);
  let cls = 'tag';
  if (!isNaN(n)) {
    if (n >= 200 && n < 300) cls = 'tag on';
    else if (n >= 300 && n < 400) cls = 'tag warn';
    else if (n >= 400) cls = 'tag err';
  }
  return `<span class="${cls}">${esc(text)}</span>`;
}
function formatLogError(raw) {
  if (raw === null || raw === undefined) return '';
  let text = typeof raw === 'string' ? raw : (() => { try { return JSON.stringify(raw); } catch (_) { return String(raw); } })();
  let statusPrefix = '';
  const m = text.match(/^\s*(\d{3})\s*:\s*/);
  if (m) { statusPrefix = `[${m[1]}] `; text = text.slice(m[0].length); }
  const unwrap = (val, depth) => {
    if (depth > 6) return val;
    if (typeof val === 'string') {
      const trimmed = val.trim();
      if ((trimmed.startsWith('{') && trimmed.endsWith('}')) || (trimmed.startsWith('[') && trimmed.endsWith(']'))) {
        try { return unwrap(JSON.parse(trimmed), depth + 1); } catch (_) { return val; }
      }
      return val;
    }
    if (Array.isArray(val)) return val.map(v => unwrap(v, depth + 1));
    if (val && typeof val === 'object') {
      const out = {};
      for (const k of Object.keys(val)) out[k] = unwrap(val[k], depth + 1);
      return out;
    }
    return val;
  };
  const parsed = unwrap(text, 0);
  const pickMessage = (obj) => {
    if (typeof obj === 'string') return obj;
    if (!obj || typeof obj !== 'object') return '';
    if (obj.error && typeof obj.error === 'object') {
      const inner = pickMessage(obj.error);
      if (inner) return inner;
    }
    if (obj.message !== undefined && obj.message !== null) {
      if (typeof obj.message === 'object') {
        const deeper = pickMessage(obj.message);
        if (deeper) return deeper;
      } else if (typeof obj.message === 'string' && obj.message) {
        const deeper = pickMessage(unwrap(obj.message, 0));
        return deeper || obj.message;
      }
    }
    if (typeof obj.detail === 'string' && obj.detail) return obj.detail;
    if (typeof obj.error === 'string') return obj.error;
    return '';
  };
  const message = pickMessage(parsed);
  if (message) return statusPrefix + message;
  if (typeof parsed === 'string') return statusPrefix + parsed;
  try { return statusPrefix + JSON.stringify(parsed); } catch (_) { return statusPrefix + text; }
}
function renderAttemptsPath(attempts, requestId, currentLogId=null) {
  if (!Array.isArray(attempts) || !attempts.length) {
    return `<div class="empty">请求 ID ${esc(requestId || '-')} 没有记录渠道请求路径</div>`;
  }
  const header = `<div class="kv-row"><span class="key">请求 ID</span><span class="val" style="font-family:var(--fontM)">${esc(requestId || '-')}</span></div>`;
  const items = attempts.map((item, i) => {
    const logId = item.id;
    const provider = item.provider_name || '-';
    const account = item.account_username || '-';
    const model = item.model || '-';
    const ok = !!item.success;
    const status = ok ? '成功' : (item.status || '失败');
    const duration = ((item.duration_ms || 0) / 1000).toFixed(2);
    const ttft = item.first_token_ms ? `${(item.first_token_ms / 1000).toFixed(2)}s` : '-';
    const promptTokens = item.prompt_tokens || 0;
    const completionTokens = item.completion_tokens || 0;
    const cachedTokens = item.cached_tokens || 0;
    const cacheCreationTokens = item.cache_creation_tokens || 0;
    const totalTokens = promptTokens + completionTokens;
    const arrow = i > 0 ? '<span style="color:var(--text2);margin-right:6px">→</span>' : '';
    const same = String(logId) === String(currentLogId);
    const logBtn = same
      ? `<span class="tag" style="font-family:var(--fontM);font-size:11px">DB #${esc(logId)}</span>`
      : `<button class="btn sm ghost" style="font-family:var(--fontM);font-size:11px;padding:1px 6px" onclick="event.stopPropagation();showRequestLogDetail(${Number(logId) || 0})">DB #${esc(logId)}</button>`;
    const cacheTags = `${cachedTokens > 0 ? `<span class="tag" style="font-size:10px;background:rgba(105,113,128,.15);color:var(--text2)">缓存读 ${cachedTokens}</span>` : ''}${cacheCreationTokens > 0 ? `<span class="tag" style="font-size:10px;background:rgba(255,165,0,.15);color:#f39c12">缓存写 ${cacheCreationTokens}</span>` : ''}`;
    const errorHtml = !ok && item.error_preview ? `<div style="font-size:12px;color:var(--red);margin-top:6px">${esc(formatLogError(item.error_preview))}</div>` : '';
    return `<div class="log-block" style="padding:10px;border-radius:10px;background:var(--bg3)">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px">
        ${arrow}${logBtn}
        <span class="tag ${ok ? 'on' : 'err'}">${esc(status)}</span>
        <span class="tag">${esc(provider)} / ${esc(account)} / ${esc(model)}</span>
      </div>
      <div style="font-size:12px;color:var(--text2);display:flex;flex-wrap:wrap;gap:6px;align-items:center">
        <span>用时 ${duration}s</span><span>· TTFT ${ttft}</span><span>· Token ${totalTokens}（入 ${promptTokens} / 出 ${completionTokens}）</span>
        ${cacheTags}
      </div>
      ${errorHtml}
    </div>`;
  }).join('');
  return `<div style="display:flex;flex-direction:column;gap:8px">${header}${items}</div>`;
}
function compactLogContent(content) {
  if (content === null || content === undefined) return '';
  if (typeof content === 'string') return content;
  if (typeof content === 'number' || typeof content === 'boolean') return String(content);
  if (Array.isArray(content)) return content.map(x => {
    if (typeof x === 'string') return x;
    if (x?.type === 'text') return compactLogContent(x.text ?? x.content ?? '');
    if (x?.type === 'tool_use') return `[工具调用] ${x.name || x.id || 'tool_use'}`;
    if (x?.type === 'tool_result') return `[工具结果] ${compactLogContent(x.content)}`;
    return JSON.stringify(x, null, 2);
  }).join('\n');
  return JSON.stringify(content, null, 2);
}
function contentPreview(content) {
  return compactLogContent(content).replace(/\s+/g, ' ').slice(0, 120);
}
function renderRequestParams(body) {
  const keys = ['model','stream','max_tokens','temperature','top_p','tool_choice','thinking','reasoning','thinking_enabled','thinking_mode'];
  const rows = keys.filter(k => body && body[k] !== undefined).map(k => `<div class="kv-row"><span class="key">${esc(k)}</span><span class="val">${esc(typeof body[k] === 'object' ? JSON.stringify(body[k]) : body[k])}</span></div>`).join('');
  return rows ? `<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">${rows}</div>` : '';
}
function renderLogItem(title, meta, body, open=false, preview='') {
  const id = 'logitem_' + Math.random().toString(36).slice(2);
  return `<div class="log-card">
    <div class="log-card-head" onclick="document.getElementById('${id}')?.classList.toggle('expanded')">
      <div class="log-card-title">${title}${preview ? `<span class="log-card-preview">${esc(preview)}</span>` : ''}</div>
      <div style="display:flex;gap:6px;align-items:center;flex-shrink:0">${meta || ''}<span class="tag" style="font-size:11px;padding:1px 6px">展开/收起</span></div>
    </div>
    <div id="${id}" class="log-card-body ${open?'expanded':''}">${body || '<span style="color:var(--text2);font-size:12px">无</span>'}</div>
  </div>`;
}
function renderContentBlock(block, index) {
  if (typeof block === 'string') {
    return `<div class="log-content-block"><div class="log-content-title"><span class="tag">${index+1}</span><span class="tag on">text</span></div><pre style="white-space:pre-wrap;margin:0;font-family:var(--fontM);font-size:12px;color:var(--text)">${esc(block)}</pre></div>`;
  }
  if (!block || typeof block !== 'object') {
    return `<div class="log-content-block"><div class="log-content-title"><span class="tag">${index+1}</span><span class="tag">value</span></div><pre style="white-space:pre-wrap;margin:0;font-family:var(--fontM);font-size:12px;color:var(--text)">${esc(compactLogContent(block))}</pre></div>`;
  }
  if (block.type === 'text') {
    return `<div class="log-content-block"><div class="log-content-title"><span class="tag">${index+1}</span><span class="tag on">text</span></div><pre style="white-space:pre-wrap;margin:0;font-family:var(--fontM);font-size:12px;color:var(--text)">${esc(compactLogContent(block.text ?? block.content ?? ''))}</pre></div>`;
  }
  if (block.type === 'tool_use') {
    return `<div class="log-content-block"><div class="log-content-title"><span class="tag">${index+1}</span><span class="tag on">tool_use</span><span class="tag">${esc(block.name || 'tool')}</span><span class="tag">${esc(block.id || '')}</span></div>${renderLogJson(block.input ?? block)}</div>`;
  }
  if (block.type === 'tool_result') {
    const result = Array.isArray(block.content) ? block.content : [block.content];
    const content = result.map((x, i) => renderContentBlock(x, i)).join('');
    return `<div class="log-content-block"><div class="log-content-title"><span class="tag">${index+1}</span><span class="tag ${block.is_error?'err':'on'}">tool_result</span><span class="tag">${esc(block.tool_use_id || '')}</span></div>${content || renderLogJson(block)}</div>`;
  }
  return `<div class="log-content-block"><div class="log-content-title"><span class="tag">${index+1}</span><span class="tag">${esc(block.type || 'object')}</span></div>${renderLogJson(block)}</div>`;
}
function renderLogMessages(messages) {
  if (!Array.isArray(messages) || !messages.length) return '';
  return messages.map((m,i) => {
    const parts = Array.isArray(m.content) ? m.content : [m.content];
    const body = parts.map((part, idx) => renderContentBlock(part, idx)).join('');
    const meta = `<span class="tag">${parts.length} 段</span>`;
    return renderLogItem(`<span class="tag">${i+1}</span><span class="tag on">${esc(m.role || 'unknown')}</span>`, meta, body, false, contentPreview(m.content));
  }).join('');
}
function renderClientTools(tools) {
  if (!Array.isArray(tools) || !tools.length) return '';
  return tools.map((t,i) => {
    const fn = t.function || t;
    const schema = fn.parameters || fn.input_schema || t.input_schema || {};
    const desc = fn.description ? `<div style="color:var(--text2);font-size:12px;margin-bottom:6px">${esc(fn.description)}</div>` : '';
    return renderLogItem(`<span class="tag">${i+1}</span><span class="tag on">${esc(fn.name || t.name || 'tool')}</span>`, `<span class="tag">${esc(t.type || 'function')}</span>`, desc + renderLogJson(schema), false, fn.description || '');
  }).join('');
}
function parseSseDataEvents(events) {
  if (!Array.isArray(events)) return [];
  const parsed = [];
  for (const event of events) {
    if (typeof event !== 'string') {
      parsed.push(event);
      continue;
    }
    let eventType = '';
    for (const part of event.split('\n\n')) {
      if (!part.trim()) continue;
      let data = '';
      for (const line of part.split('\n')) {
        if (line.startsWith('event:')) eventType = line.slice(6).trim();
        if (line.startsWith('data:')) data += line.slice(5).trim();
      }
      if (!data || data === '[DONE]') continue;
      try {
        const obj = JSON.parse(data);
        if (eventType) obj._event = eventType;
        parsed.push(obj);
      } catch {}
    }
  }
  return parsed;
}
function mergeStreamToolCalls(toolDeltas) {
  const byIndex = new Map();
  for (const tc of toolDeltas) {
    const key = tc.index ?? tc.id ?? byIndex.size;
    const cur = byIndex.get(key) || {id: tc.id || '', type: tc.type || 'function', function: {name: '', arguments: ''}};
    if (tc.id) cur.id = tc.id;
    if (tc.type) cur.type = tc.type;
    const fn = tc.function || {};
    if (fn.name) cur.function.name = fn.name;
    if (fn.arguments) cur.function.arguments += fn.arguments;
    byIndex.set(key, cur);
  }
  return [...byIndex.values()];
}
function extractServerToolCalls(resp) {
  if (!resp) return [];
  if (Array.isArray(resp.tool_calls)) return resp.tool_calls;
  const choices = resp.choices || [];
  const openaiCalls = choices.flatMap(c => c?.message?.tool_calls || []);
  if (openaiCalls.length) return openaiCalls;
  const content = resp.content || [];
  if (Array.isArray(content)) {
    const calls = content.filter(x => x?.type === 'tool_use');
    if (calls.length) return calls;
  }
  const events = parseSseDataEvents(resp.events);
  if (events.length) {
    const openaiDeltas = events.flatMap(e => e.choices?.flatMap(c => c?.delta?.tool_calls || []) || []);
    if (openaiDeltas.length) return mergeStreamToolCalls(openaiDeltas);
    const anthropicCalls = [];
    const byIndex = new Map();
    for (const event of events) {
      if (event.type === 'content_block_start' && event.content_block?.type === 'tool_use') {
        byIndex.set(event.index, {...event.content_block, input_json: ''});
      } else if (event.type === 'content_block_delta' && event.delta?.type === 'input_json_delta' && byIndex.has(event.index)) {
        byIndex.get(event.index).input_json += event.delta.partial_json || '';
      } else if (event.type === 'content_block_stop' && byIndex.has(event.index)) {
        const call = byIndex.get(event.index);
        let input = call.input_json;
        try { input = input ? JSON.parse(input) : call.input || {}; } catch {}
        anthropicCalls.push({id: call.id, name: call.name, input});
        byIndex.delete(event.index);
      }
    }
    if (anthropicCalls.length) return anthropicCalls;
  }
  return [];
}
function renderServerToolCalls(calls) {
  if (!Array.isArray(calls) || !calls.length) return '';
  return calls.map((tc,i) => {
    const fn = tc.function || tc;
    const args = fn.arguments !== undefined ? fn.arguments : (tc.input !== undefined ? tc.input : {});
    const body = `<pre style="white-space:pre-wrap;margin:0;font-family:var(--fontM);font-size:12px;color:var(--text)">${esc(typeof args === 'string' ? args : JSON.stringify(args, null, 2))}</pre>`;
    return renderLogItem(`<span class="tag">${i+1}</span><span class="tag on">${esc(fn.name || tc.name || 'tool_call')}</span>`, `<span class="tag">${esc(tc.id || '')}</span>`, body, false, typeof args === 'string' ? args.slice(0, 120) : JSON.stringify(args).slice(0, 120));
  }).join('');
}
function extractAssistantContent(resp) {
  if (!resp) return '';
  if (resp.stream_summary) return resp.content_preview || '';
  const msg = resp.choices?.[0]?.message;
  if (msg) {
    const parts = [];
    const reasoning = compactLogContent(msg.reasoning_content || msg.thinking || '');
    const content = compactLogContent(msg.content || '');
    if (reasoning) parts.push(`[Reasoning]\n${reasoning}`);
    if (content) parts.push(`[Content]\n${content}`);
    return parts.join('\n\n');
  }
  if (Array.isArray(resp.content)) {
    const parts = [];
    const thinking = resp.content.filter(x => x?.type === 'thinking').map(x => x.thinking || '').filter(Boolean).join('\n');
    const text = resp.content.filter(x => x?.type !== 'tool_use' && x?.type !== 'thinking').map(x => x.text || x.content || '').filter(Boolean).join('\n');
    if (thinking) parts.push(`[Reasoning]\n${thinking}`);
    if (text) parts.push(`[Content]\n${text}`);
    return parts.join('\n\n');
  }
  const events = parseSseDataEvents(resp.events);
  if (events.length) {
    const reasoning = events.map(e => e.choices?.[0]?.delta?.reasoning_content || e.choices?.[0]?.delta?.reasoning || e.choices?.[0]?.delta?.thinking || e.delta?.thinking || e.delta?.thinking_delta || '').filter(Boolean).join('');
    const content = events.map(e => e.choices?.[0]?.delta?.content || e.delta?.text || '').filter(Boolean).join('');
    const parts = [];
    if (reasoning) parts.push(`[Reasoning]\n${reasoning}`);
    if (content) parts.push(`[Content]\n${content}`);
    return parts.join('\n\n');
  }
  return '';
}
function extractUsage(resp) {
  if (resp?.usage) return resp.usage;
  const events = parseSseDataEvents(resp?.events);
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i]?.usage) return events[i].usage;
    if (events[i]?.message?.usage) return events[i].message.usage;
  }
  return {};
}
function usageModelFromValue(value) {
  if (!value || typeof value !== 'object') return '';
  if (typeof value.model === 'string' && value.model.trim()) return value.model.trim();
  if (value.response && typeof value.response === 'object' && typeof value.response.model === 'string' && value.response.model.trim()) return value.response.model.trim();
  if (value.message && typeof value.message === 'object' && typeof value.message.model === 'string' && value.message.model.trim()) return value.message.model.trim();
  return '';
}
function extractUpstreamReturnedModel(resp, fallback='') {
  if (fallback) return fallback;
  const direct = usageModelFromValue(resp);
  if (direct) return direct;
  const events = parseSseDataEvents(resp?.events);
  for (let i = events.length - 1; i >= 0; i--) {
    const model = usageModelFromValue(events[i]);
    if (model) return model;
  }
  return '';
}

async function showRequestLogDetail(id) {
  const r = await api(`/admin/request-logs/${id}`);
  const req = parseLogJsonValue(r.request_body, {});
  const resp = parseLogJsonValue(r.response_body, {});
  const reqHeaders = parseLogJsonValue(r.request_headers, {});
  const routerReqHeaders = parseLogJsonValue(r.router_request_headers, {});
  const routerReq = parseLogJsonValue(r.router_request_body, {});
  const routerResp = parseLogJsonValue(r.router_response_body, {});
  const respHeaders = parseLogJsonValue(r.response_headers, {});
  const attempts = Array.isArray(r.attempts) ? r.attempts : [];
  const attemptsSorted = [...attempts].sort((a, b) => (a.time || 0) - (b.time || 0));
  const pathHtml = renderAttemptsPath(attemptsSorted, r.request_id, id);
  const duration = ((r.duration_ms||0)/1000).toFixed(2);
  const ttft = r.first_token_ms ? ((r.first_token_ms)/1000).toFixed(2) : '-';
  const messagesHtml = renderLogMessages(req.messages);
  const clientToolsHtml = renderClientTools(req.tools);
  const assistantHtml = extractAssistantContent(resp);
  const serverToolCallsHtml = renderServerToolCalls(extractServerToolCalls(resp));
  const usageHtml = Object.keys(extractUsage(resp)).length ? renderLogJson(extractUsage(resp)) : '';
  const totalTokens = (r.prompt_tokens||0) + (r.completion_tokens||0);
  const tokenHtml = totalTokens ? `<div class="kv-row"><span class="key">Token</span><span class="val">
      <span class="tag on">输入 ${r.prompt_tokens||0}</span>
      <span class="tag" style="background:rgba(77,140,247,.15);color:var(--blue)">输出 ${r.completion_tokens||0}</span>
      ${(r.cached_tokens||0)>0?'<span class="tag" style="background:rgba(105,113,128,.15);color:var(--text2)">缓存读 '+r.cached_tokens+'</span>':''}
      ${(r.cache_creation_tokens||0)>0?'<span class="tag" style="background:rgba(255,165,0,.15);color:var(--orange,#f39c12)">缓存写入 '+r.cache_creation_tokens+'</span>':''}
    </span></div>` : '';
  const upstreamStatus = r.upstream_status || (respHeaders && respHeaders[':status']) || '';
  const upstreamReturnedModel = extractUpstreamReturnedModel(resp, r.upstream_returned_model || '');
  const upstreamReturnedModelHtml = upstreamReturnedModel ? `<div class="kv-row"><span class="key">上游返回模型</span><span class="val" style="font-family:var(--fontM);color:var(--blue)">${esc(upstreamReturnedModel)}</span></div>` : '';
  const statusCodeInlineHtml = upstreamStatus ? `<span style="display:inline-flex;align-items:center;gap:6px;margin-left:8px"><span style="color:var(--text2);font-size:12px">渠道状态码</span>${renderStatusCodeBadge(upstreamStatus)}</span>` : '';
  const clientType = r.client_type || req.client_type || 'unknown';
  const clientHtml = `<div class="kv-row"><span class="key">客户端</span><span class="val"><span class="tag" title="${escAttr(clientType)}" style="background:rgba(105,113,128,.12);color:var(--text2)">${esc(clientTypeLabel(clientType))}</span></span></div>`;
  openModal(`请求详情 #${id}`, `<div style="max-height:60vh;overflow-y:auto;padding-right:8px">
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px">
    <div class="kv-row"><span class="key">ID</span><span class="val" style="font-family:var(--fontM)">#${esc(r.id ?? id)}</span></div>
    <div class="kv-row" style="min-width:0"><span class="key">请求 ID</span><span class="val" style="font-family:var(--fontM);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0" title="${escAttr(r.request_id||'-')}">${esc(r.request_id||'-')}</span></div>
    <div class="kv-row"><span class="key">父日志 DB</span><span class="val">${r.parent_log_id != null ? `<button class="btn sm ghost" onclick="showRequestLogDetail(${r.parent_log_id})">#${esc(r.parent_log_id)}</button>` : '<span style="color:var(--text2)">顶层</span>'}</span></div>
    <div class="kv-row"><span class="key">渠道</span><span class="val">${providerLinkTag(r.provider_name || '-')}</span></div>
    <div class="kv-row"><span class="key">账号</span><span class="val"><span class="tag" title="${escAttr(r.account_username||'-')}">${esc(accountDisplayName(r.provider_name, r.account_username))}</span></span></div>
    ${clientHtml}
    <div class="kv-row"><span class="key">模型</span><span class="val" style="color:var(--blue)">${formatRequestLogModel(r)}</span></div>
    ${upstreamReturnedModelHtml}
    <div class="kv-row" style="min-width:0"><span class="key">Endpoint</span><span class="val" style="font-family:var(--fontM);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0" title="${escAttr(r.endpoint||'-')}">${esc(r.endpoint||'-')}</span></div>
    <div class="kv-row"><span class="key">API Key</span><span class="val">${esc(r.api_key_name||'-')}</span></div>
    <div class="kv-row"><span class="key">用时</span><span class="val">${duration}s (TTFT ${ttft}s)</span></div>
    <div class="kv-row"><span class="key">流式</span><span class="val">${r.stream?'<span class="tag on">是</span>':'<span class="tag off">否</span>'}</span></div>
    ${tokenHtml}
    <div class="kv-row"><span class="key">状态</span><span class="val" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">${r.success?'<span class="status-badge ok">成功</span>':r.status==='requesting'?'<span class="status-badge warn">请求中</span>':r.status==='cancelled'?'<span class="status-badge off">已取消</span>':r.status==='empty_non_stream'?'<span class="status-badge warn">空响应</span>':'<span class="status-badge err">失败: '+esc(formatLogError(r.error).slice(0,400))+'</span>'}${statusCodeInlineHtml}</span></div>
  </div>
  ${pathHtml ? renderCollapsibleLogSection('请求路径', pathHtml, false, toCopyText({request_id: r.request_id, attempts: attemptsSorted})) : ''}
  ${renderCollapsibleLogSection('请求参数', renderLogJson(req), false, toCopyText(r.request_body))}
  ${renderScrollableLogSection('消息体', messagesHtml, '360px', toCopyText(req.messages))}
  ${renderScrollableLogSection('请求工具定义', clientToolsHtml, '360px', toCopyText(req.tools))}
  ${renderCollapsibleLogSection('发送给渠道的请求体', renderLogJson(routerReq), false, toCopyText(r.router_request_body))}
  ${renderCollapsibleLogSection('发送给渠道的 Headers', renderLogJson(routerReqHeaders), false, toCopyText(r.router_request_headers))}
  ${renderScrollableLogSection('渠道返回的消息体', renderRawLogValue(r.router_response_body), '360px', formatRawLogValue(r.router_response_body))}
  ${renderCollapsibleLogSection('渠道响应 Headers', renderLogJson(respHeaders), false, toCopyText(r.response_headers))}
  ${renderCollapsibleLogSection('请求 Headers', renderLogJson(reqHeaders), false, toCopyText(r.request_headers))}
  ${renderLogSection('Assistant 内容 / Stream Preview', assistantHtml ? `<pre style="white-space:pre-wrap;margin:0;font-family:var(--fontM);font-size:12px;color:var(--text)">${esc(assistantHtml)}</pre>` : '', assistantHtml)}
  ${renderLogSection('服务端工具调用', serverToolCallsHtml, toCopyText(extractServerToolCalls(resp)))}
  ${renderCollapsibleLogSection('Usage', usageHtml, false, toCopyText(extractUsage(resp)))}
  ${renderCollapsibleLogSection('Raw Response', renderRawLogValue(r.response_body), false, formatRawLogValue(r.response_body))}
  </div>`, async()=>{});
  document.getElementById('modalSaveBtn').style.display = 'none';
}

function formatDashboardChartValue(value, decimals = 0) {
  const n = Number(value || 0);
  const abs = Math.abs(n);
  if (abs >= 1000000) return `${(n / 1000000).toFixed(abs >= 10000000 ? 0 : 1).replace(/\.0$/, '')}M`;
  if (abs >= 1000) return `${(n / 1000).toFixed(abs >= 10000 ? 0 : 1).replace(/\.0$/, '')}K`;
  return n.toFixed(decimals).replace(decimals ? /\.0+$/ : /\.0$/, '');
}

async function renderDataDashboardPage(forceRefresh = true) {
  if (!window._ddTimeRange) window._ddTimeRange = defaultTimeRange();
  let range = readTimeRangeFilter('dd');
  if (!range) {
    const hasInputs = document.getElementById('ddStart') && document.getElementById('ddEnd');
    if (hasInputs) {
      if (!range) return;
    }
    range = window._ddTimeRange;
  }
  const {start, end} = range;
  window._ddTimeRange = {start, end};
  const grain = document.getElementById('ddGrain')?.value || 'hour';
  const provider = document.getElementById('ddProvider')?.value.trim() || '';
  const model = document.getElementById('ddModel')?.value.trim() || '';
  const qs = new URLSearchParams({start:String(start), end:String(end), grain, section:'all'});
  if (provider) qs.set('provider', provider);
  if (model) qs.set('model', model);
  const cacheKey = qs.toString();
  const providerValues = [...new Set((S.providers || []).map(p => p.name).filter(Boolean))].sort();
  const modelValues = [...new Set((S.providers || []).flatMap(p => (p.models || []).map(m => m.id || m).filter(Boolean)))].sort();
  document.getElementById('content').innerHTML = `
    <div class="card"><div class="card-header"><h3>筛选</h3></div><div class="card-body">
      <div class="toolbar-panel">
        ${timeRangeFilterHtml({prefix:'dd'})}
        <div class="form-row" style="flex:1;margin-bottom:0">
          <div class="form-group"><label>时间颗粒</label><select id="ddGrain"><option value="hour">小时</option><option value="day">天</option><option value="week">周</option></select></div>
          <div class="form-group"><label>渠道</label>${searchSelectHtml({id:'ddProvider', value:provider, placeholder:'全部渠道', options:providerValues, clearable:true})}</div>
          <div class="form-group"><label>模型</label>${searchSelectHtml({id:'ddModel', value:model, placeholder:'全部模型', options:modelValues, clearable:true})}</div>
        </div>
        <button type="button" class="btn primary toolbar-query-btn" onclick="renderDataDashboardPage(true)">查询</button>
      </div>
    </div></div>
    <div id="ddDashboardBody" class="card"><div class="card-body"><div class="empty">正在加载数据看板...</div></div></div>`;
  initTimeRangeFilter('dd', window._ddTimeRange);
  document.getElementById('ddGrain').value = grain;
  if (forceRefresh || !window._ddCache || window._ddCache.key !== cacheKey) {
    window._ddCache = {key: cacheKey, data: await api('/admin/dashboard-stats?' + qs.toString()), filters: {start, end, grain, provider, model}};
  } else {
    window._ddCache.filters = {start, end, grain, provider, model};
  }
  renderDashboardBody();
}

function dashboardCharts() {
  return {
    provider_token_distribution: '渠道 token 消耗分布',
    provider_call_distribution: '渠道调用次数分布',
    model_call_distribution: '模型调用次数分布',
    model_token_distribution: '模型 token 消耗分布',
    exception_distribution: '异常问题分布',
    provider_response_average: '渠道响应柱状图',
    model_response_average: '模型响应柱状图',
  };
}

function setDashboardChart(chart) {
  window._ddChart = chart;
  renderDashboardChartArea();
}

function renderDashboardBody() {
  const data = window._ddCache?.data || {};
  const s = data.summary || {};
  const chart = window._ddChart || 'provider_token_distribution';
  const chartButtons = Object.entries(dashboardCharts()).map(([key,label]) => `<button class="btn sm ${chart===key?'primary':'ghost'}" onclick="setDashboardChart('${key}')">${label}</button>`).join('');
  document.getElementById('ddDashboardBody').outerHTML = `
    <div id="ddDashboardBody">
      <div class="stat-grid" style="grid-template-columns:repeat(3,1fr)">
        <div class="stat-card"><div style="font-size:22px">📊</div><div class="num">${formatCount(s.requests||0)}</div><div class="label">请求数 · ${formatCount(s.total_tokens||0)} tokens<br><span style="font-size:11px;color:var(--text2)">入 ${formatCount(s.prompt_tokens||0)} · 出 ${formatCount(s.completion_tokens||0)} · 读 ${formatCount(s.cached_tokens||0)} · 写 ${formatCount(s.cache_creation_tokens||0)}</span></div></div>
        <div class="stat-card"><div style="font-size:22px">⚡</div><div class="num">${formatCount((s.avg_tpm||0).toFixed(0))}</div><div class="label">平均 TPM</div></div>
        <div class="stat-card"><div style="font-size:22px">⏱</div><div class="num">${((s.avg_duration_ms||0)/1000).toFixed(2)}s</div><div class="label">错误 ${s.error_count||0} · 重试 ${s.retry_count||0}</div></div>
      </div>
      <div class="card" style="margin-top:18px"><div class="card-header"><h3>数据分析</h3></div><div class="card-body">
        <div id="ddChartButtons" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">${chartButtons}</div>
        <div id="ddChartArea"></div>
      </div></div>
    </div>`;
  renderDashboardChartArea();
}

function renderDashboardChartArea() {
  const data = window._ddCache?.data || {};
  const series = data.series || {};
  const filters = window._ddCache?.filters || window._ddTimeRange || {};
  const start = filters.start;
  const end = filters.end;
  const grain = filters.grain || 'hour';
  const chart = window._ddChart || 'provider_token_distribution';
  const charts = dashboardCharts();
  const area = document.getElementById('ddChartArea');
  if (!area) return;
  const colorOf = (name) => {
    const colors = ['#4d8cf7','#26b752','#e8a828','#e5484d','#8b5cf6','#06b6d4','#f97316','#14b8a6','#ec4899','#84cc16'];
    let hash = 0;
    String(name || '').split('').forEach(ch => { hash = ((hash << 5) - hash + ch.charCodeAt(0)) | 0; });
    return colors[Math.abs(hash) % colors.length];
  };
  const bucketLabel = (bucket) => {
    const d = new Date(bucket * 1000);
    if (grain === 'week') return `${d.getMonth()+1}/${d.getDate()}周`;
    if (grain === 'day') return `${d.getMonth()+1}/${d.getDate()}`;
    return `${String(d.getMonth()+1).padStart(2,'0')}/${String(d.getDate()).padStart(2,'0')} ${String(d.getHours()).padStart(2,'0')}:00`;
  };
  const alignBucket = (ts) => {
    const d = new Date(ts * 1000);
    if (grain === 'week') { d.setHours(0,0,0,0); d.setDate(d.getDate() - ((d.getDay() + 6) % 7)); }
    else if (grain === 'day') d.setHours(0,0,0,0);
    else d.setMinutes(0,0,0);
    return Math.floor(d.getTime() / 1000);
  };
  const buildBucketGroups = () => {
    const step = grain === 'week' ? 7 * 86400 : grain === 'day' ? 86400 : 3600;
    const buckets = [];
    for (let t = alignBucket(start); t <= alignBucket(end); t += step) buckets.push(t);
    const labelStep = buckets.length > 8 ? Math.ceil(buckets.length / 8) : 1;
    return buckets.map((bucket, index) => ({key: bucket, buckets: [bucket], label: bucketLabel(bucket), showLabel: index % labelStep === 0 || index === buckets.length - 1}));
  };
  const renderStackedBars = (rows, opts={}) => {
    const bucketMap = new Map();
    const bucketKeyByValue = new Map();
    const names = new Set();
    (opts.bucketGroups || []).forEach(group => {
      bucketMap.set(String(group.key), {bucket: group.key, label: group.label, showLabel: group.showLabel, values: new Map(), total: 0});
      group.buckets.forEach(bucket => bucketKeyByValue.set(Number(bucket), String(group.key)));
    });
    (rows || []).forEach(r => {
      const bucketValue = Number(r.bucket || 0);
      const key = bucketKeyByValue.get(bucketValue) || String(bucketValue);
      const name = opts.problem ? `${r.name || 'unknown'} · ${r.problem || 'unknown'}` : (r.name || 'unknown');
      names.add(name);
      if (!bucketMap.has(key)) bucketMap.set(key, {bucket: bucketValue, label: bucketLabel(bucketValue), showLabel: true, values: new Map(), total: 0});
      const bucket = bucketMap.get(key);
      const value = Number(r.value || 0);
      bucket.values.set(name, (bucket.values.get(name) || 0) + value);
      bucket.total += value;
    });
    const allNames = [...names].sort();
    window._ddHiddenSeriesByChart ||= {};
    window._ddHiddenSeriesByChart[chart] ||= {};
    const hidden = window._ddHiddenSeriesByChart[chart];
    const visibleNames = allNames.filter(name => !hidden[name]);
    const buckets = [...bucketMap.values()].sort((a,b)=>a.bucket-b.bucket);
    const max = Math.max(1, ...buckets.map(b => visibleNames.reduce((sum, name) => sum + (b.values.get(name) || 0), 0)));
    const formatValue = (value) => formatDashboardChartValue(value, opts.decimals ?? 0);
    const tooltipPayload = (b, seriesRows) => escAttr(JSON.stringify({title: b.label, rows: seriesRows.filter(x => x.value > 0).map(x => ({...x, value: formatValue(x.value)}))}));
    const bars = buckets.map(b => {
      const seriesRows = visibleNames.map(name => ({name, color: colorOf(name), value: b.values.get(name) || 0}));
      const total = seriesRows.reduce((sum, item) => sum + item.value, 0);
      const payload = tooltipPayload(b, seriesRows);
      if (total <= 0) return `<div class="bar-item" style="justify-content:flex-end"><div style="width:100%;display:flex;flex-direction:column-reverse;justify-content:flex-start;height:154px;border-radius:4px 4px 0 0;overflow:hidden"><div data-dd-tooltip="${payload}" style="height:3px;background:var(--text2);opacity:.25;border-top:1px solid rgba(255,255,255,.15)"></div></div></div>`;
      const segs = seriesRows.map(item => item.value <= 0 ? '' : `<div data-dd-tooltip="${payload}" style="height:${Math.max(3, item.value / max * 150)}px;background:${item.color};opacity:1;border-top:1px solid rgba(255,255,255,.15)"></div>`).join('');
      return `<div class="bar-item" style="justify-content:flex-end"><div style="width:100%;display:flex;flex-direction:column-reverse;justify-content:flex-start;height:154px;border-radius:4px 4px 0 0;overflow:hidden">${segs}</div></div>`;
    }).join('');
    const controls = allNames.map(name => `<label class="dd-series-toggle ${hidden[name]?'':'checked'}" style="margin:2px"><input type="checkbox" data-dd-series="${escAttr(name)}" ${hidden[name]?'':'checked'}><span class="check">✓</span><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${colorOf(name)}"></span>${esc(name)}</label>`).join('');
    const controlsHtml = allNames.length ? `<div class="dd-series-controls"><button class="btn sm ghost" id="ddSeriesAll">全选</button><button class="btn sm ghost" id="ddSeriesNone">全不选</button>${controls}</div>` : '';
    const labels = buckets.map(b => `<span class="bar-label" title="${escAttr(b.label)}">${b.showLabel ? esc(b.label) : '&nbsp;'}</span>`).join('');
    return `<div class="chart-bar">${bars || '<div class="empty">暂无数据</div>'}</div><div class="chart-time-labels">${labels}</div>${controlsHtml}`;
  };
  const rawRows = series[chart] || [];
  const activeRows = chart.includes('response') ? rawRows.map(r => ({...r, value: Number(r.value || 0) / 1000})) : rawRows;
  area.innerHTML = renderStackedBars(activeRows, {problem: chart === 'exception_distribution', decimals: chart.includes('response') ? 2 : 0, bucketGroups: buildBucketGroups()});
  const chartButtons = document.getElementById('ddChartButtons');
  if (chartButtons) chartButtons.innerHTML = Object.entries(charts).map(([key,label]) => `<button class="btn sm ${chart===key?'primary':'ghost'}" onclick="setDashboardChart('${key}')">${label}</button>`).join('');
  const hiddenState = window._ddHiddenSeriesByChart ||= {};
  hiddenState[chart] ||= {};
  area.querySelectorAll('[data-dd-series]').forEach(input => {
    input.onchange = () => {
      const name = input.dataset.ddSeries;
      if (input.checked) delete hiddenState[chart][name]; else hiddenState[chart][name] = true;
      renderDashboardChartArea();
    };
  });
  area.querySelector('#ddSeriesAll')?.addEventListener('click', () => { hiddenState[chart] = {}; renderDashboardChartArea(); });
  area.querySelector('#ddSeriesNone')?.addEventListener('click', () => {
    area.querySelectorAll('[data-dd-series]').forEach(input => { hiddenState[chart][input.dataset.ddSeries] = true; });
    renderDashboardChartArea();
  });
  bindDashboardTooltip(area);
}

function bindDashboardTooltip(root) {
  const tooltip = document.getElementById('ddTooltip') || document.createElement('div');
  tooltip.id = 'ddTooltip';
  tooltip.className = 'dd-tooltip';
  if (!tooltip.parentNode) document.body.appendChild(tooltip);
  const moveTooltip = (e) => {
    const pad = 14;
    tooltip.style.left = `${Math.min(e.clientX + pad, window.innerWidth - tooltip.offsetWidth - pad)}px`;
    tooltip.style.top = `${Math.min(e.clientY + pad, window.innerHeight - tooltip.offsetHeight - pad)}px`;
  };
  root.querySelectorAll('[data-dd-tooltip]').forEach(el => {
    el.addEventListener('mouseenter', e => {
      const data = JSON.parse(el.dataset.ddTooltip || '{}');
      const rows = data.rows || [];
      tooltip.innerHTML = `<div class="title">${esc(data.title || '')}</div>` + (rows.length ? rows.map(r => `<div class="row"><span class="name"><span class="dot" style="background:${escAttr(r.color)}"></span><span>${esc(r.name)}</span></span><span class="value">${esc(r.value)}</span></div>`).join('') : '<div class="row"><span class="name">暂无非 0 数据</span></div>');
      tooltip.style.display = 'block';
      moveTooltip(e);
    });
    el.addEventListener('mousemove', moveTooltip);
    el.addEventListener('mouseleave', () => { tooltip.style.display = 'none'; });
  });
}

function proxyOptionValue(p) { return p.id || p.url || p.name || ''; }
function proxyOptionLabel(p) { return `${p.name || proxyOptionValue(p)} — ${p.url || ''}${p.username ? ' · 认证' : ''}`; }
function proxyOptionsHtml(proxies, selected='') {
  const selectedValue = String(selected || '');
  return (proxies || []).map(p => {
    const value = proxyOptionValue(p);
    const isSelected = selectedValue && [p.id, p.url, p.name].includes(selectedValue);
    return `<option value="${escAttr(value)}" ${isSelected?'selected':''}>${esc(proxyOptionLabel(p))}</option>`;
  }).join('');
}
function proxyNameByRef(ref, proxies=[]) {
  const value = String(ref || '');
  if (!value) return '-';
  const p = proxies.find(x => [x.id, x.url, x.name].includes(value));
  return p ? (p.name || p.url || value) : value;
}

async function showAddAccount(name, preset=null) {
  const proxies = await api('/admin/config/proxies');
  const proxyOpts = proxyOptionsHtml(proxies, preset?.proxy_id || preset?.proxy);
  const tabbitFields = name === 'tabbit' ? `
    <div class="section-title">Tabbit Token</div>
    <div class="form-row">
      <div class="form-group"><label>client_id</label><input id="acClientId" placeholder="Tabbit client_id"></div>
      <div class="form-group"><label>client_secret</label><input id="acClientSecret" placeholder="Tabbit client_secret"></div>
    </div>
    <div class="form-group"><label>refresh_token</label><input id="acRefreshToken" placeholder="用于刷新 access_token"></div>
    <div class="form-group"><label>access_token</label><input id="acAccessToken" placeholder="可选；通常由 refresh_token 自动刷新"><div class="form-hint">refresh_token 会持久化并用于刷新 access_token。</div></div>
  ` : '';
  const cloudflareFields = name === 'cloudflare' ? `
    <div class="form-group"><label>Account ID *</label><input id="acAccountId" placeholder="Cloudflare Account ID"><div class="form-hint">用于拼接 Workers AI API 地址；API Key 仍填写到密码字段。</div></div>
  ` : '';
  const edgeoneFields = name === 'edgeone-ai' ? `
    <div class="form-group"><label>二级域名 name *</label><input id="acEdgeoneName" placeholder="如 abc，对应 https://abc.edgeone.dev"><div class="form-hint">只填写 edgeone.dev 前面的二级域名。</div></div>
    <div class="form-group"><label>模型名 model_name *</label><input id="acEdgeoneModelName" value="deepseek-v4-flash" placeholder="deepseek-v4-flash"><div class="form-hint">填写本系统的模型名。</div></div>
  ` : '';
  const passwordLabel = name === 'cloudflare' ? 'API Key' : (name === 'edgeone-ai' ? '密码 / API Key（可空）' : 'API Key / 密码');
  const passwordPlaceholder = name === 'cloudflare' ? 'Cloudflare API Token' : (name === 'edgeone-ai' ? 'EdgeOne 当前不需要可留空' : 'sk-... 或密码');
  openModal(`添加账号 - ${name}`, `
    <div class="account-modal-grid">
      <div class="form-group"><label>用户名 / Key 名称 *</label><input id="acUser" value="${escAttr(preset?.username || '')}" placeholder="如 key-1"></div>
      ${cloudflareFields}
      ${edgeoneFields}
      <div class="form-group span-2"><label>${passwordLabel}</label><input id="acPass" value="${escAttr(preset?.password || '')}" placeholder="${passwordPlaceholder}"></div>
      <div class="form-group"><label>优先级</label><input type="number" id="acPriority" value="${escAttr(preset?.priority ?? '')}" placeholder="留空使用渠道默认"><div class="form-hint">数字越小越优先。</div></div>
      <div class="form-group"><label>权重</label><input type="number" id="acWeight" value="${escAttr(preset?.weight ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>每账号并发</label><input type="number" id="acConcurrent" value="${escAttr(preset?.concurrent_limit ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>RPM 覆盖</label><input type="number" id="acRpm" value="${escAttr(preset?.rpm_limit ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>TPM 覆盖</label><input type="number" id="acTpm" value="${escAttr(preset?.tpm_limit ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>备注</label><input id="acPriceRemark" value="${escAttr(preset?.price_remark || '')}" placeholder="账号用途、价格、额度等备注"></div>
      <div class="form-group full"><label>代理（可选）</label>
        <select id="acProxy"><option value="">不使用代理</option>${proxyOpts}</select>
        <div class="form-hint">仅可从代理池选择；如需新增代理，请先到代理池维护。</div>
      </div>
    </div>
    ${tabbitFields}
  `, async () => {
    const data = {switch:true};
    const user = document.getElementById('acUser').value.trim();
    if (!user) throw new Error('用户名必填');
    data.username = user;
    const pass = document.getElementById('acPass').value;
    if (pass || name === 'edgeone-ai') data.password = pass;
    if (name === 'cloudflare') {
      const accountId = document.getElementById('acAccountId').value.trim();
      if (!accountId) throw new Error('Account ID 必填');
      data.account_id = accountId;
    }
    if (name === 'edgeone-ai') {
      const edgeoneName = document.getElementById('acEdgeoneName').value.trim();
      const modelName = document.getElementById('acEdgeoneModelName').value.trim();
      if (!edgeoneName) throw new Error('二级域名 name 必填');
      if (!modelName) throw new Error('模型名 model_name 必填');
      data.name = edgeoneName;
      data.model_name = modelName;
    }
    setOptionalNumber(data, 'priority', 'acPriority');
    setOptionalNumber(data, 'weight', 'acWeight');
    setOptionalNumber(data, 'rpm_limit', 'acRpm');
    setOptionalNumber(data, 'tpm_limit', 'acTpm');
    setOptionalNumber(data, 'concurrent_limit', 'acConcurrent');
    const priceRemark = document.getElementById('acPriceRemark').value.trim();
    if (priceRemark) data.price_remark = priceRemark;
    const proxy = document.getElementById('acProxy').value;
    if (proxy) data.proxy_id = proxy;
    if (name === 'tabbit') {
      setOptionalText(data, 'client_id', 'acClientId');
      setOptionalText(data, 'client_secret', 'acClientSecret');
      setOptionalText(data, 'refresh_token', 'acRefreshToken');
      setOptionalText(data, 'access_token', 'acAccessToken');
    }
    await api(`/admin/providers/${name}/accounts/add`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast(`账号 ${user} 已添加`, 'success');
    await refreshProviderPage(name);
  });
}

async function editAccount(name, username) {
  const p = S.providers.find(x => x.name === name);
  const isModelScope = p && p.type === 'modelscope';
  const isCloudflare = name === 'cloudflare';
  const isEdgeOne = name === 'edgeone-ai';
  const fullCfg = await api(`/admin/config/providers/${name}`);
  const acc = (fullCfg.accounts||[]).find(a => a.username === username);
  if (!acc) { toast('账号不存在', 'error'); return; }

  const proxies = await api('/admin/config/proxies');
  const proxyOpts = proxyOptionsHtml(proxies, acc.proxy_id || acc.proxy);
  const expiry = acc._access_token_expires_at || acc.expires_at || acc.token_expires_at || 0;
  const expiryText = expiry ? new Date(Number(expiry) * 1000).toLocaleString() : '无';
  const handled = new Set(['switch','username','password','account_id','name','model_name','priority','weight','rpm_limit','tpm_limit','concurrent_limit','proxy','proxy_id','price_remark','client_id','client_secret','refresh_token','access_token','expires_at','token_expires_at','_access_token_expires_at']);
  const passwordLabel = isCloudflare ? 'API Key' : (isEdgeOne ? '密码 / API Key（可空）' : 'API Key / 密码');
  const passwordField = isModelScope ? '' : `<div class="form-group" style="margin-bottom:0"><label>${passwordLabel}</label><input id="ef_password" value="${escAttr(acc.password || '')}"></div>`;
  const cloudflareFields = isCloudflare ? `<div class="form-group"><label>Account ID *</label><input id="ef_account_id" value="${escAttr(acc.account_id || acc.username || '')}"><div class="form-hint">用于拼接 Workers AI API 地址；API Key 仍存到 password 字段。</div></div>` : '';
  const edgeoneFields = isEdgeOne ? `<div class="form-group"><label>二级域名 name *</label><input id="ef_edgeone_name" value="${escAttr(acc.name || '')}"><div class="form-hint">只填写 edgeone.dev 前面的二级域名。</div></div><div class="form-group"><label>模型名 model_name *</label><input id="ef_edgeone_model_name" value="${escAttr(acc.model_name || 'deepseek-v4-flash')}"><div class="form-hint">填写本系统的模型名。</div></div>` : '';
  const tabbitFields = name === 'tabbit' ? `
    <div class="section-title">Tabbit Token</div>
    <div class="form-row">
      <div class="form-group"><label>client_id</label><input id="ef_client_id" value="${escAttr(acc.client_id || '')}"></div>
      <div class="form-group"><label>client_secret</label><input id="ef_client_secret" value="${escAttr(acc.client_secret || '')}"></div>
    </div>
    <div class="form-group"><label>refresh_token</label><input id="ef_refresh_token" value="${escAttr(acc.refresh_token || '')}"><div class="form-hint">refresh_token 会持久化并用于刷新 access_token。</div></div>
    <div class="form-group"><label>access_token</label><input id="ef_access_token" value="${escAttr(acc.access_token || '')}"></div>
    <div class="form-group"><label>Token 过期时间</label><input value="${escAttr(expiryText)}" readonly></div>
  ` : '';
  let extraFields = '';
  Object.entries(acc).forEach(([k,v]) => {
    if (handled.has(k) || (isModelScope && k === 'password')) return;
    const sv = typeof v === 'object' && v !== null ? JSON.stringify(v, null, 2) : String(v ?? '');
    const label = esc(k);
    if (sv.length > 80 || sv.includes('\n')) {
      extraFields += `<div class="form-group"><label>${label}</label><textarea id="ef_${escAttr(k)}" rows="3">${esc(sv)}</textarea></div>`;
    } else {
      extraFields += `<div class="form-group"><label>${label}</label><input id="ef_${escAttr(k)}" value="${escAttr(sv)}"></div>`;
    }
  });

  openModal(`编辑账号 - ${esc(username)}`, `
    <div class="account-modal-grid">
      <div class="form-group"><label>用户名 / Key 名称 *</label><input id="ef_username" value="${escAttr(acc.username || '')}"></div>
      ${cloudflareFields}
      ${edgeoneFields}
      ${passwordField ? `<div class="span-2">${passwordField}</div>` : ''}
      <div class="form-group"><label>优先级</label><input type="number" id="ef_priority" value="${escAttr(acc.priority ?? '')}" placeholder="留空使用渠道默认"><div class="form-hint">数字越小越优先。</div></div>
      <div class="form-group"><label>权重</label><input type="number" id="ef_weight" value="${escAttr(acc.weight ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>每账号并发</label><input type="number" id="ef_concurrent_limit" value="${escAttr(acc.concurrent_limit ?? acc.concurrent_per_account ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>RPM 覆盖</label><input type="number" id="ef_rpm_limit" value="${escAttr(acc.rpm_limit ?? acc.rpm_per_account ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>TPM 覆盖</label><input type="number" id="ef_tpm_limit" value="${escAttr(acc.tpm_limit ?? acc.tpm_per_account ?? '')}" placeholder="留空使用渠道默认"></div>
      <div class="form-group"><label>备注</label><input id="ef_price_remark" value="${escAttr(acc.price_remark || '')}" placeholder="账号用途、价格、额度等备注"></div>
      <div class="form-group full"><label>代理（可选）</label>
        <select id="ef_proxy"><option value="">不使用代理</option>${proxyOpts}</select>
        <div class="form-hint">仅可从代理池选择；如需新增代理，请先到代理池维护。</div>
      </div>
    </div>
    ${tabbitFields}
    ${extraFields}
  `, async () => {
    const data = {switch: acc.switch};
    const nextUsername = document.getElementById('ef_username').value.trim();
    if (!nextUsername) throw new Error('用户名必填');
    data.username = nextUsername;
    if (isModelScope) data.password = acc.password;
    else setOptionalText(data, 'password', 'ef_password');
    if (isCloudflare) {
      const accountId = document.getElementById('ef_account_id').value.trim();
      if (!accountId) throw new Error('Account ID 必填');
      data.account_id = accountId;
    }
    if (isEdgeOne) {
      const edgeoneName = document.getElementById('ef_edgeone_name').value.trim();
      const modelName = document.getElementById('ef_edgeone_model_name').value.trim();
      if (!edgeoneName) throw new Error('二级域名 name 必填');
      if (!modelName) throw new Error('模型名 model_name 必填');
      data.name = edgeoneName;
      data.model_name = modelName;
    }
    setOptionalNumber(data, 'priority', 'ef_priority');
    setOptionalNumber(data, 'weight', 'ef_weight');
    setOptionalNumber(data, 'rpm_limit', 'ef_rpm_limit');
    setOptionalNumber(data, 'tpm_limit', 'ef_tpm_limit');
    setOptionalNumber(data, 'concurrent_limit', 'ef_concurrent_limit');
    data.price_remark = document.getElementById('ef_price_remark').value.trim();
    const proxy = document.getElementById('ef_proxy').value;
    if (proxy) data.proxy_id = proxy;
    if (name === 'tabbit') {
      setOptionalText(data, 'client_id', 'ef_client_id');
      setOptionalText(data, 'client_secret', 'ef_client_secret');
      setOptionalText(data, 'refresh_token', 'ef_refresh_token');
      setOptionalText(data, 'access_token', 'ef_access_token');
    }
    Object.keys(acc).forEach(k => {
      if (handled.has(k) || (isModelScope && k === 'password')) return;
      const el = document.getElementById('ef_'+k);
      if (!el) return;
      const oldValue = acc[k];
      if (typeof oldValue === 'number') data[k] = Number(el.value) || 0;
      else if (typeof oldValue === 'boolean') data[k] = el.value === 'true';
      else if (typeof oldValue === 'object' && oldValue !== null) data[k] = parseJson('ef_'+k, oldValue);
      else data[k] = el.value;
    });
    await api(`/admin/providers/${name}/accounts/${encodeURIComponent(username)}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast(`账号 ${nextUsername} 已更新`, 'success');
    await refreshProviderPage(name);
  });
}

async function showTestAccounts(name, preselectedUsername='') {
  const p = S.providers.find(x => x.name === name);
  if (!p) return;

  const accounts = p.accounts || [];
  const accountOpts = accounts.map(a => `<option value="${escAttr(a.username)}" ${a.username === preselectedUsername ? 'selected' : ''}>${esc(a.username)}</option>`).join('');
  // 优先使用 provider_models（含 upstream_model_id 与对外 model_id）；缺失时退回到 p.models
  const providerModels = Array.isArray(p.provider_models) ? p.provider_models : [];
  let modelEntries;
  if (providerModels.length > 0) {
    modelEntries = providerModels
      .map(r => {
        const upstream = (r.upstream_model_id || '').trim();
        const display = (r.model_id || upstream || '').trim();
        return upstream ? {upstream, display: display || upstream, model: display || upstream} : null;
      })
      .filter(Boolean);
  } else {
    modelEntries = (p.models || [])
      .map(m => {
        const id = (m && (m.id || m)) || '';
        return id ? {upstream: id, display: id, model: id} : null;
      })
      .filter(Boolean);
  }
  
  const bodyHtml = `
    <div style="display:flex;gap:12px;margin-bottom:16px">
      <div class="form-group" style="flex:1;margin-bottom:0">
        <label>选择账号</label>
        <select id="taAccount">
          ${accountOpts}
        </select>
      </div>
      <div class="form-group" style="flex:1;margin-bottom:0">
        <label>测试类型</label>
        <select id="taType">
          <option value="chat">聊天</option>
          <option value="stream">流式</option>
          <option value="health">连通性</option>
        </select>
      </div>
    </div>
    <div style="border:1px solid var(--border);border-radius:var(--radius);overflow:hidden">
      <table style="width:100%;border-collapse:collapse">
        <thead>
          <tr style="background:var(--bg);font-size:12px;color:var(--text2)">
            <th style="padding:8px 12px;text-align:left;width:40px"><input type="checkbox" id="taCheckAll" onclick="toggleCheckAllModels()"></th>
            <th style="padding:8px 12px;text-align:left">模型名</th>
            <th style="padding:8px 12px;text-align:left;width:250px">测试结果</th>
            <th style="padding:8px 12px;text-align:right;width:60px">操作</th>
          </tr>
        </thead>
        <tbody>
          ${modelEntries.length > 0 ? modelEntries.map((m, i) => `
            <tr style="border-top:1px solid var(--border);font-size:13px" data-model="${escAttr(m.model)}" data-upstream="${escAttr(m.upstream)}" data-display="${escAttr(m.display)}" data-idx="${i}">
              <td style="padding:8px 12px"><input type="checkbox" class="ta-model-check" value="${escAttr(m.model)}" data-upstream="${escAttr(m.upstream)}" data-idx="${i}" data-display="${escAttr(m.display)}"></td>
              <td style="padding:8px 12px">${esc(m.display)}${m.display !== m.upstream ? `<div style="font-size:11px;color:var(--text2);margin-top:2px">上游：${esc(m.upstream)}</div>` : ''}</td>
              <td style="padding:8px 12px" class="ta-result-cell" data-idx="${i}"><span style="color:var(--text2)">-</span></td>
              <td style="padding:8px 12px;text-align:right"><button class="btn sm" onclick="testSingleModel('${name}', '${escAttr(m.model)}', ${i})">测试</button></td>
            </tr>
          `).join('') : '<tr><td colspan="4" style="padding:20px;text-align:center;color:var(--text2)">暂无模型</td></tr>'}
        </tbody>
      </table>
    </div>
  `;
  
  openModal(`模型测试 - ${name}`, bodyHtml, async () => {
    const checked = [...document.querySelectorAll('.ta-model-check:checked')].map(cb => cb.value);
    if (checked.length === 0) { toast('请至少选择一个模型', 'error'); return; }
    await runBatchTest(name, checked);
  });
  
  // 修改底部按钮
  setTimeout(() => {
    const footer = document.querySelector('.modal-footer');
    if (footer) {
      footer.innerHTML = `
        <button class="btn" onclick="closeModal()">取消测试</button>
        <button class="btn" onclick="testCheckedModels('${name}')">测试勾选的模型</button>
        <button class="btn primary" onclick="batchTestAll('${name}')">批量测试</button>
      `;
    }
  }, 50);
}

function toggleCheckAllModels() {
  const all = document.getElementById('taCheckAll').checked;
  document.querySelectorAll('.ta-model-check').forEach(cb => cb.checked = all);
}

async function testSingleModel(name, model, idx) {
  const account = document.getElementById('taAccount')?.value || '';
  const type = document.getElementById('taType')?.value || 'chat';
  await runTestAndShowResult(name, model, account, type, idx);
  refreshProviderAccountsSilent(name);
}

let _testAbortController = null;

async function testCheckedModels(name) {
  const checked = [...document.querySelectorAll('.ta-model-check:checked')];
  if (checked.length === 0) { toast('请至少选择一个模型', 'error'); return; }
  await runBatchTestConcurrent(name, checked.map(cb => ({ model: cb.value, idx: parseInt(cb.dataset.idx) })));
}

async function batchTestAll(name) {
  const cbs = [...document.querySelectorAll('.ta-model-check')];
  if (cbs.length === 0) { toast('没有可测试的模型', 'error'); return; }
  await runBatchTestConcurrent(name, cbs.map(cb => ({ model: cb.value, idx: parseInt(cb.dataset.idx) })));
}

async function runBatchTest(name, checkedModels) {
  const items = [];
  for (const model of checkedModels) {
    const cb = [...document.querySelectorAll('.ta-model-check')].find(x => x.value === model);
    items.push({ model, idx: cb ? parseInt(cb.dataset.idx) : null });
  }
  await runBatchTestConcurrent(name, items);
}

async function runBatchTestConcurrent(name, items) {
  if (_testAbortController) _testAbortController.abort();
  _testAbortController = new AbortController();
  const signal = _testAbortController.signal;

  // 更新按钮为停止
  const footer = document.querySelector('.modal-footer');
  if (footer) {
    const oldPrimary = footer.querySelector('.btn.primary');
    if (oldPrimary) {
      oldPrimary.textContent = '停止测试';
      oldPrimary.onclick = () => { if (_testAbortController) _testAbortController.abort(); };
      oldPrimary.classList.add('danger');
      oldPrimary.classList.remove('primary');
    }
  }

  const account = document.getElementById('taAccount')?.value || '';
  const type = document.getElementById('taType')?.value || 'chat';
  const CONCURRENCY = 5;

  async function runOne(item) {
    if (signal.aborted) return;
    await runTestAndShowResult(name, item.model, account, type, item.idx, signal);
  }

  const queue = [...items];
  const workers = Array.from({ length: CONCURRENCY }, async () => {
    while (queue.length > 0 && !signal.aborted) {
      const item = queue.shift();
      await runOne(item);
    }
  });
  await Promise.all(workers);
  refreshProviderAccountsSilent(name);

  // 恢复按钮
  if (footer) {
    const btn = footer.querySelector('.btn.danger');
    if (btn) {
      btn.textContent = '批量测试';
      btn.onclick = () => batchTestAll(name);
      btn.classList.add('primary');
      btn.classList.remove('danger');
    }
  }
  _testAbortController = null;
}

async function runTestAndShowResult(name, model, username, testType, idx, signal) {
  if (signal?.aborted) return;
  const cell = idx !== null ? document.querySelector(`.ta-result-cell[data-idx="${idx}"]`) : null;
  if (cell) {
    cell.innerHTML = `<span style="color:var(--text2)">正在测试...</span>`;
  }

  try {
    const body = { username, model, test_type: testType };
    const r = await api(`/admin/providers/${name}/accounts/test`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if (signal?.aborted) return;
    const result = (r.results || [])[0];
    if (cell) {
      const elapsed = result && result.duration_ms != null ? `${result.duration_ms}ms` : '-';
      if (result && result.ok) {
        const preview = result.preview ? `<br><span style="color:var(--text2);font-size:11px;word-break:break-all">${esc(result.preview)}</span>` : '';
        cell.innerHTML = `<span style="color:var(--green)">✓ 可用 · ${elapsed}</span>${preview}`;
      } else {
        const statusCode = result && result.status_code ? `[${result.status_code}] ` : '';
        const error = result && result.error ? formatLogError(result.error) : '未知错误';
        cell.innerHTML = `<span style="color:var(--red)">✗ 失败 · ${elapsed}</span><br><span style="color:var(--text2);font-size:11px;word-break:break-all">${esc(statusCode + error)}</span>`;
      }
    }
  } catch(e) {
    if (signal?.aborted) return;
    if (cell) {
      cell.innerHTML = `<span style="color:var(--red)">✗ 失败</span><br><span style="font-size:11px;word-break:break-all">${esc(e.message)}</span>`;
    }
  }
}

async function addCustomModel(name) {
  const input = document.getElementById('addModelInput');
  const modelId = input?.value.trim();
  if (!modelId) { toast('请输入模型ID', 'error'); return; }

  try {
    await api(`/admin/providers/${name}/models`, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({upstream_model_id: modelId, model_id: modelId})});
    toast(`模型 ${modelId} 已添加`, 'success');
    await refreshProviderPage(name);
  } catch(e) {
    toast(`添加失败: ${e.message}`, 'error');
  }
}

async function fetchModelListFromAPI(name) {
  try {
    toast('正在获取上游模型列表...', 'success');
    const r = await api(`/admin/providers/${name}/upstream-models`);
    const upstreamModels = r.upstream_models || [];
    if (upstreamModels.length === 0) {
      toast('未获取到上游模型列表', 'error');
      return;
    }

    const modelOpts = upstreamModels.map((m, i) => {
      const upstream = m.upstream_model_id || m.id || '';
      const tracked = !!m.tracked;
      const currentModelId = m.current_model_id || upstream;
      const renamed = currentModelId !== upstream;
      const labelExtra = tracked
        ? ` <span class="meta" style="color:var(--green);font-size:11px">已添加${renamed ? ' · 已重命名' : ''}</span>`
        : '';
      return `
      <div class="fetch-model-row" data-id="${escAttr(String(upstream).toLowerCase())}" style="display:flex;align-items:center;gap:8px;padding:8px;border-bottom:1px solid var(--border)">
        <input type="checkbox" id="fetchModel_${i}" value="${escAttr(upstream)}" ${name !== 'cloudflare' && tracked ? 'checked' : ''} style="accent-color:var(--blue)">
        <label for="fetchModel_${i}" style="flex:1;font-size:13px;color:var(--textH);cursor:pointer">${esc(upstream)}${labelExtra}</label>
        <input placeholder="对外模型 ID（可选，留空与上游同名）" id="fetchAlias_${i}" value="${escAttr(renamed ? currentModelId : '')}" style="width:240px;padding:4px 8px;background:var(--bg);border:1px solid var(--border);border-radius:4px;color:var(--textH);font-size:12px;outline:none">
      </div>
    `;
    }).join('');

    openModal(`从上游同步模型 - ${name}`, `
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
        <input id="fetchModelFilter" placeholder="输入关键字筛选（不区分大小写）" style="flex:1;padding:6px 10px;background:var(--bg);border:1px solid var(--border);border-radius:var(--radius);color:var(--textH);font-size:13px;outline:none"
          oninput="filterFetchedModels()">
        <button class="btn sm" onclick="toggleFetchedModelsSelection(true)">全选可见</button>
        <button class="btn sm" onclick="toggleFetchedModelsSelection(false)">全不选</button>
        <span id="fetchModelCount" class="meta" style="font-size:12px">${upstreamModels.length}/${upstreamModels.length}</span>
      </div>
      <div id="fetchModelListBox" style="max-height:400px;overflow-y:auto;border:1px solid var(--border);border-radius:var(--radius)">
        ${modelOpts}
      </div>
    `, async () => {
      const selected = [];
      upstreamModels.forEach((m, i) => {
        const cb = document.getElementById(`fetchModel_${i}`);
        if (cb && cb.checked) {
          const aliasInput = document.getElementById(`fetchAlias_${i}`);
          const upstream = m.upstream_model_id || m.id;
          const aliasVal = aliasInput?.value.trim();
          selected.push({upstream_model_id: upstream, model_id: aliasVal || upstream});
        }
      });

      if (selected.length === 0) { toast('请至少选择一个模型', 'error'); return; }

      await api(`/admin/providers/${name}/models`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({models: selected})});
      toast(`已保存 ${selected.length} 个模型`, 'success');
      await refreshProviderPage(name);
    });
  } catch(e) {
    toast(`获取失败: ${e.message}`, 'error');
  }
}

// "选择要添加的模型"弹窗：关键字筛选（不区分大小写）
function filterFetchedModels() {
  const kw = (document.getElementById('fetchModelFilter')?.value || '').trim().toLowerCase();
  const rows = document.querySelectorAll('#fetchModelListBox .fetch-model-row');
  let visible = 0;
  rows.forEach(row => {
    const id = row.dataset.id || '';
    const match = !kw || id.includes(kw);
    row.style.display = match ? '' : 'none';
    if (match) visible++;
  });
  const counter = document.getElementById('fetchModelCount');
  if (counter) counter.textContent = `${visible}/${rows.length}`;
}

function toggleFetchedModelsSelection(checked) {
  const rows = document.querySelectorAll('#fetchModelListBox .fetch-model-row');
  rows.forEach(row => {
    if (row.style.display === 'none') return; // 只动可见行
    const cb = row.querySelector('input[type="checkbox"]');
    if (cb) cb.checked = !!checked;
  });
}

// ====== 模型表格操作 ======
function addModelRow(name) {
  const tbody = document.querySelector(`#modelTable-${name} tbody`);
  if (!tbody) return;
  const emptyRow = tbody.querySelector('.empty-row');
  if (emptyRow) emptyRow.remove();
<<<<<<< HEAD
  tbody.insertAdjacentHTML('beforeend', providerModelRowHtml({}));
=======
  const tr = document.createElement('tr');
  tr.style.cssText = 'border-bottom:1px solid rgba(255,255,255,.03)';
  tr.innerHTML = `
    <td style="padding:8px"><input class="model-input-id" value="" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="上游模型 ID"></td>
    <td style="padding:4px 0;text-align:center;font-size:14px;color:var(--blue)">→</td>
    <td style="padding:8px"><input class="model-input-alias" value="" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="对外模型 ID（留空 = 与上游同名）"></td>
    <td style="padding:8px"><input class="model-input-max-tokens" type="number" min="0" value="" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="默认"></td>
    <td style="padding:8px"><select class="model-input-thinking-level" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box">${thinkingLevelOptions('')}</select></td>
    <td style="padding:8px;white-space:nowrap">
      <button class="btn sm ghost" onclick="copyModelRow(this)" title="复制">📋</button>
      <button class="btn sm danger" onclick="this.closest('tr').remove()" title="删除">×</button>
    </td>
  `;
  tbody.appendChild(tr);
>>>>>>> worktree-default-params-openai-transform
}

function copyModelRow(btn) {
  const tr = btn.closest('tr');
  if (!tr) return;
  const idInput = tr.querySelector('.model-input-id');
  const aliasInput = tr.querySelector('.model-input-alias');
  const maxTokensInput = tr.querySelector('.model-input-max-tokens');
  const thinkingInput = tr.querySelector('.model-input-thinking-level');
  const tbody = tr.parentElement;
  const newTr = document.createElement('tr');
  newTr.style.cssText = 'border-bottom:1px solid rgba(255,255,255,.03)';
  newTr.innerHTML = `
    <td style="padding:8px"><input class="model-input-id" value="${idInput ? idInput.value : ''}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="上游模型 ID"></td>
    <td style="padding:4px 0;text-align:center;font-size:14px;color:var(--blue)">→</td>
<<<<<<< HEAD
    <td style="padding:8px"><input class="model-input-alias" value="${aliasInput ? aliasInput.value : ''}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="模型 ID（留空 = 与上游同名）"></td>
=======
    <td style="padding:8px"><input class="model-input-alias" value="${aliasInput ? aliasInput.value : ''}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="对外模型 ID（留空 = 与上游同名）"></td>
    <td style="padding:8px"><input class="model-input-max-tokens" type="number" min="0" value="${maxTokensInput ? maxTokensInput.value : ''}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box" placeholder="默认"></td>
    <td style="padding:8px"><select class="model-input-thinking-level" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none;box-sizing:border-box">${thinkingLevelOptions(thinkingInput ? thinkingInput.value : '')}</select></td>
>>>>>>> worktree-default-params-openai-transform
    <td style="padding:8px;white-space:nowrap">
      <button class="btn sm ghost" onclick="copyModelRow(this)" title="复制">📋</button>
      <button class="btn sm danger" onclick="this.closest('tr').remove()" title="删除">×</button>
    </td>
  `;
  tr.after(newTr);
}

async function clearAllProviderModels(name) {
  if (!confirm(`确定清空 ${name} 的所有模型行？`)) return;
  try {
    await api(`/admin/providers/${name}/models`, {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({models: []}),
    });
    toast(`${name} 模型列表已清空`, 'success');
    await refreshProviderPage(name);
  } catch(e) {
    toast(`清空失败: ${e.message}`, 'error');
  }
}

async function saveModelTable(name) {
  try {
    const rows = collectProviderModels(name);
    if (rows === null) return;
    await api(`/admin/providers/${name}/models`, {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({models: rows}),
    });
    toast(`已保存 ${rows.length} 个模型`, 'success');
    await refreshProviderPage(name);
  } catch(e) {
    toast(`保存失败: ${e.message}`, 'error');
  }
}

async function refreshAccountList(name) {
  toast('正在刷新账号列表...', 'success');
  await refreshProviderPage(name);
  toast('账号列表已刷新', 'success');
}

async function refreshProviderAccountsSilent(name) {
  try {
    await refreshProviderAccounts(name);
  } catch (e) { /* 静默刷新失败不打断测试流程 */ }
}

async function toggleAccountSwitch(name, username, sw) {
  await api(`/admin/providers/${name}/accounts/${encodeURIComponent(username)}/switch?switch=${sw}`, {method:'PUT'});
  toast(`账号 ${username} ${sw?'启用':'停用'}`, 'success');
  await refreshProviderAccounts(name);
}

async function deleteAccount(name, username) {
  if (!confirm(`确定删除账号 "${username}"？此操作不可恢复。`)) return;
  await api(`/admin/providers/${name}/accounts/${encodeURIComponent(username)}`, {method:'DELETE'});
  toast(`账号 ${username} 已删除`, 'success');
  await refreshProviderPage(name);
}

async function initAccount(name, username) {
  const btn = event.target.closest('button');
  if (btn) btn.disabled = true;
  try {
    const r = await api(`/admin/providers/${name}/accounts/${encodeURIComponent(username)}/init`, {method:'POST'});
    toast(`账号 ${username} ${r.ok?'初始化成功':'初始化失败'}`, r.ok?'success':'error');
    await refreshProviderAccounts(name);
  } catch(e) {
    toast(`初始化失败: ${e.message}`, 'error');
  }
  if (btn) btn.disabled = false;
}

async function checkAllAccounts(name) {
  toast('正在检查账号状态...', 'success');
  await api(`/admin/providers/${name}/check-accounts`, {method:'POST'});
  // 等几秒让后台检查跑完
  await new Promise(r => setTimeout(r, 3000));
  await refreshProviderAccounts(name);
  toast('账号状态检查完成', 'success');
}

async function clearCooldown(name, username) {
  if (!confirm(`确定要解冻账号 "${username}" 吗？这将清除其冷却状态。`)) return;
  await api(`/admin/providers/${name}/accounts/${encodeURIComponent(username)}/clear-cooldown`, {method:'POST'});
  toast(`账号 ${username} 已解冻`, 'success');
  await refreshProviderAccounts(name);
}


// ==================== 主配置 ====================
async function renderMainConfig() {
  const cfg = await api('/admin/config/main');
  const retry = cfg.retry || {};
  const stream = cfg.stream || {};
  const rateLimit = cfg.rate_limit || {};

  const html = `<div class="global-config-grid">
    <div id="basicSettingsCard"></div>
    <div class="card"><div class="card-header"><h3>定时任务</h3></div><div class="card-body">
      <div class="kv-row"><span class="key">模型刷新</span>${toggleHtml(cfg.model_refresh?.enabled!==false,'mrToggle')} <input type="number" id="mrInterval" value="${cfg.model_refresh?.interval_minutes||30}" style="width:60px"> 分钟</div>
      <div class="kv-row"><span class="key">消息清理</span>${toggleHtml(cfg.message_delete?.enabled!==false,'mdToggle')} <input type="number" id="mdInterval" value="${cfg.message_delete?.interval_minutes||30}" style="width:60px"> 分钟</div>
      <div class="kv-row"><span class="key">请求日志保留</span><input type="number" id="lrEntries" value="${cfg.log_retention?.max_entries||200}" style="width:80px"> 条</div>
      <button class="btn primary" onclick="saveMainTimers()">保存定时任务</button>
    </div></div>
    <div class="card"><div class="card-header"><h3>全局重试</h3></div><div class="card-body">
      <div class="kv-row"><span class="key">最大重试次数</span><input type="number" id="globalRetry" min="0" max="10" value="${retry.max_retries ?? 3}" style="width:80px"> 次</div>
      <div class="form-hint">所有渠道使用该全局重试次数，范围 0-10。</div>
      <button class="btn primary" onclick="saveMainRetry()">保存全局重试</button>
    </div></div>
    <div class="card"><div class="card-header"><h3>流式响应完整性</h3><span class="meta">客户端自动重试</span></div><div class="card-body">
      <div class="kv-row"><span class="key">未完整结束时返回异常</span>${toggleHtml(stream.incomplete_error_enabled !== false, 'streamIncompleteErrorToggle')}</div>
      <div class="form-hint">上游流未收到 [DONE] / finish_reason，或 stop 完整结束但无输出时返回流式错误。</div>
      <button class="btn primary" onclick="saveMainStream()">保存流式配置</button>
    </div></div>
    <div class="card"><div class="card-header"><h3>全局限频</h3><span class="meta">所有渠道生效</span></div><div class="card-body">
      <div class="kv-row"><span class="key">限频状态码</span><input id="globalRateLimitCodes" value="${escAttr((rateLimit.status_codes || [429]).join(','))}" style="flex:1" placeholder="429,529"></div>
      <div class="kv-row"><span class="key">冷却秒数</span><input type="number" id="globalRateLimitCooldown" min="0" value="${rateLimit.cooldown_seconds ?? 60}" style="width:120px"> 秒</div>
      <div class="kv-row"><span class="key">异常冷却秒数</span><input type="number" id="globalExceptionCooldown" min="0" value="${rateLimit.exception_cooldown_seconds ?? 30}" style="width:120px"> 秒</div>
      <div class="form-hint">限频命中后账号进入冷却；非限频异常可单独设置冷却时间。</div>
      <button class="btn primary" onclick="saveMainRateLimit()">保存全局限频</button>
    </div></div>
  </div>`;

  document.getElementById('content').innerHTML = html;
  renderBasicSettings(cfg);
}

async function renderProxyPoolPage() {
  const proxies = await api('/admin/config/proxies');

  let rows = '';
  if (proxies.length === 0) {
    rows = '<div class="empty">暂无代理配置</div>';
  } else {
    proxies.forEach((p, i) => {
      const auth = p.username ? `<span class="tag on">认证 ${esc(p.username)}</span>` : '<span class="tag off">无认证</span>';
      rows += `<div class="account-card">
        <div class="a-left">
          <div class="avatar ok">🌐</div>
          <div class="a-info">
            <div class="a-name">${esc(p.name)}</div>
            <div class="a-meta"><span style="font-family:var(--fontM);font-size:11px">${esc(p.url)}</span> ${auth}</div>
          </div>
        </div>
        <div class="a-actions">
          <button class="btn sm" onclick="editProxy(${i})">编辑</button>
          <button class="btn sm danger" onclick="deleteProxy(${i})">删除</button>
        </div>
      </div>`;
    });
  }

  document.getElementById('content').innerHTML = `<div class="card"><div class="card-header"><h3>代理池</h3><div style="display:flex;align-items:center;gap:8px"><span class="meta">${proxies.length} 个</span><button class="btn primary sm" onclick="showAddProxy()">+ 添加代理</button></div></div><div class="card-body">${rows}</div></div>`;
}

function proxyEditorHtml(p) {
  p = p || {};
  return `<div class="form-group"><label>名称 *</label><input id="pxName" value="${escAttr(p.name || '')}" placeholder="如: 本地代理1"></div>
    <div class="form-group"><label>URL *</label><input id="pxUrl" value="${escAttr(p.url || '')}" placeholder="http://127.0.0.1:7890"></div>
    <div class="form-row">
      <div class="form-group"><label>用户名</label><input id="pxUsername" value="${escAttr(p.username || '')}" placeholder="代理认证用户名"></div>
      <div class="form-group"><label>密码</label><input id="pxPassword" value="${escAttr(p.password || '')}" placeholder="代理认证密码"></div>
    </div>
    <div class="form-hint">用户名/密码会在运行时自动拼入代理 URL；账号只能从代理池绑定代理。</div>`;
}

function collectProxyEditor(existing={}) {
  const name = document.getElementById('pxName').value.trim();
  const url = document.getElementById('pxUrl').value.trim();
  if (!name || !url) throw new Error('名称和URL不能为空');
  return {...existing, name, url, username: document.getElementById('pxUsername').value.trim(), password: document.getElementById('pxPassword').value};
}

async function showAddProxy() {
  openModal('添加代理', proxyEditorHtml(), async () => {
    const proxies = await api('/admin/config/proxies');
    const proxy = collectProxyEditor({});
    proxies.push(proxy);
    await api('/admin/config/proxies', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(proxies)});
    toast(`代理 ${proxy.name} 已添加`, 'success');
    renderProxyPoolPage();
  });
}

async function editProxy(idx) {
  const proxies = await api('/admin/config/proxies');
  const p = proxies[idx];
  if (!p) { toast('代理不存在', 'error'); return; }
  openModal('编辑代理', proxyEditorHtml(p), async () => {
    proxies[idx] = collectProxyEditor(p);
    await api('/admin/config/proxies', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(proxies)});
    toast('代理已更新', 'success');
    renderProxyPoolPage();
  });
}

async function deleteProxy(idx) {
  if (!confirm('确定删除此代理？')) return;
  const proxies = await api('/admin/config/proxies');
  proxies.splice(idx, 1);
  await api('/admin/config/proxies', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(proxies)});
  toast('代理已删除', 'success');
  renderProxyPoolPage();
}

// ==================== 模型广场 ====================
const MM = {data:null, search:'', providers:[], status:'available', maxMin:0, maxMax:200000, tokenCap:200000, page:1, pageSize:24};

function _mmUnifiedList(metaModels, runtimeModels) {
  const byMid = {};
  for (const entry of runtimeModels || []) {
    const obj = typeof entry === 'string' ? {model_id: entry, routes: [], providers: []} : (entry || {});
    const mid = obj.model_id || obj.id || '';
    if (!mid) continue;
    byMid[mid] = {
      model_id: mid,
      _runtime: true,
      _hasMeta: !!obj.has_metadata,
      _available: !!obj.available,
      _routes: obj.routes || [],
      _providers: obj.providers || [],
      _reason: obj.reason || null,
      ...(obj.metadata || {}),
    };
  }
  for (const m of metaModels || []) {
    const mid = m.model_id || m.id || '';
    if (!mid) continue;
    const cur = byMid[mid] || {model_id: mid, _runtime: false, _routes: [], _providers: []};
    byMid[mid] = Object.assign(cur, m, {_hasMeta: true, _available: cur._runtime ? true : false, model_id: mid});
  }
  return Object.values(byMid);
}

function _mmOriginalSource(m) {
  const routes = m._routes || [];
  const first = routes.find(r => r && (r.provider || r.upstream_model_id)) || null;
  if (!first) return null;
  return {
    provider: first.provider || '',
    upstream_model_id: first.upstream_model_id || first.routed_model || m.model_id || '',
  };
}

function _mmOriginalImportBtn(mid, m) {
  const source = _mmOriginalSource(m);
  if (!source || !source.upstream_model_id) return '<button class="btn sm" disabled title="没有可用的原渠道路由">原渠道</button>';
  return `<button class="btn sm" onclick="showImportPickerOriginal(${jsArg(mid)}, ${jsArg(source.provider)}, ${jsArg(source.upstream_model_id)})" title="按自定义模型原渠道 ${escAttr(source.provider || '-')} / ${escAttr(source.upstream_model_id)} 自动匹配导入">原渠道</button>`;
}

function _mmMaxTokenCap(list) {
  const max = Math.max(0, ...list.map(m => Number(m.max_tokens || 0)).filter(Number.isFinite));
  return Math.max(1, Math.ceil(max / 1024) * 1024);
}

function _mmTokenPct(value) {
  return Math.max(0, Math.min(100, (Number(value || 0) / MM.tokenCap) * 100));
}

function setModelMarketTokenRange(kind, value) {
  const n = Math.max(0, Math.min(MM.tokenCap, parseInt(value) || 0));
  if (kind === 'min') MM.maxMin = Math.min(n, MM.maxMax);
  else MM.maxMax = Math.max(n, MM.maxMin);
  MM.page = 1;
  const text = document.getElementById('mmTokenRangeText');
  if (text) text.textContent = `${formatCount(MM.maxMin)} - ${formatCount(MM.maxMax)}`;
  const fill = document.getElementById('mmTokenRangeFill');
  if (fill) {
    fill.style.left = `${_mmTokenPct(MM.maxMin).toFixed(2)}%`;
    fill.style.right = `${(100 - _mmTokenPct(MM.maxMax)).toFixed(2)}%`;
  }
  renderModelMetadataDebounced();
}

function _mmFilter(list, search) {
  const s = (search||'').toLowerCase();
  return list.filter(m => {
    const mid = (m.model_id||'').toLowerCase();
    const providers = (m._providers || []).join(' ').toLowerCase();
    const upstreams = (m._routes || []).map(r => r.upstream_model_id || '').join(' ').toLowerCase();
    const searchHit = !s || mid.includes(s)
      || (m.name||'').toLowerCase().includes(s)
      || providers.includes(s)
      || upstreams.includes(s);
    if (!searchHit) return false;
    if (MM.providers.length && !(m._providers || []).some(p => MM.providers.includes(p))) return false;
    if (MM.status === 'available' && (!m._hasMeta || !m._runtime)) return false;
    if (MM.status === 'missing' && m._hasMeta) return false;
    if (MM.status === 'runtime' && !m._runtime) return false;
    if (MM.status === 'no-route' && m._runtime) return false;
    const maxTokens = Number(m.max_tokens || 0);
    if (maxTokens < MM.maxMin || maxTokens > MM.maxMax) return false;
    return true;
  });
}

function _mmSort(list) {
  // 未配置元数据的排在最前；其余按 model_id 字母序
  return list.slice().sort((a, b) => {
    const aw = a._hasMeta ? 1 : 0;
    const bw = b._hasMeta ? 1 : 0;
    if (aw !== bw) return aw - bw;
    return (a.model_id||'').localeCompare(b.model_id||'');
  });
}

function _mmCard(m) {
  const mid = m.model_id;
  const hasMeta = !!m._hasMeta;
  const modal = Array.isArray(m.multimodal) ? m.multimodal.join('/') : (m.input_modalities||[]).join('/');
  const routes = m._routes || [];
  const providers = m._providers || [];
  const statusTag = hasMeta
    ? '<span class="tag on" style="background:rgba(34,197,94,.12);color:#22c55e">可用</span>'
    : '<span class="tag" style="background:rgba(239,68,68,.12);color:#ef4444">未配置</span>';
  const providerTags = providers.length
    ? providers.map(p => `<button class="tag" style="border:0;cursor:pointer;background:rgba(96,165,250,.10);color:#60a5fa" onclick="event.stopPropagation();navTo('${escAttr(p)}')">${esc(p)}</button>`).join('')
    : '<span style="color:var(--text2);font-size:11px">无渠道</span>';
  const caps = [
    m.function_calling ? '<span class="tag on">FC</span>' : '',
    m.auto_thinking ? '<span class="tag on" style="background:rgba(167,139,250,.12);color:#a78bfa">Think</span>' : '',
    m.auto_search ? '<span class="tag on" style="background:rgba(96,165,250,.12);color:#60a5fa">Search</span>' : '',
  ].filter(Boolean).join('');
  const otherMeta = hasMeta ? esc(JSON.stringify({capabilities:m.capabilities||{}, icon_url:m.icon_url||'', object:m.object||'', created:m.created||''}, null, 2)) : '';
  const importBtns = `${_mmOriginalImportBtn(mid, m)}<button class="btn sm" onclick="showImportPickerOpenRouter('${escAttr(mid)}')">OR 导入</button><button class="btn sm" onclick="showImportPickerModelsDev('${escAttr(mid)}')">dev 导入</button>`;
  const editBtns = hasMeta
    ? `<button class="btn sm" onclick="showEditMetadataModal('${escAttr(mid)}')">编辑</button><button class="btn sm danger" onclick="deleteMetadataEntry('${escAttr(mid)}')">删除</button>`
    : `<button class="btn primary sm" onclick="showAddMetadataModal('${escAttr(mid)}')">创建元数据</button>`;

  return `<div class="card" style="margin:0;border-color:${hasMeta?'var(--border)':'rgba(239,68,68,.35)'};background:${hasMeta?'var(--bg2)':'rgba(239,68,68,.04)'}">
    <div class="card-body" style="display:flex;flex-direction:column;gap:10px;height:100%">
      <div style="display:flex;justify-content:flex-end;gap:6px;flex-wrap:wrap;order:0">${importBtns}${editBtns}</div>
      <div style="display:flex;justify-content:space-between;gap:8px;align-items:flex-start">
        <div style="min-width:0">
          <div style="font-family:var(--fontM);font-size:13px;color:${hasMeta?'var(--textH)':'#ef4444'};font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escAttr(mid)}">${esc(mid)}</div>
          <div style="font-size:12px;color:var(--text2);margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${hasMeta ? esc(m.name || '-') : '未配置元数据，不会出现在 /v1/models'}</div>
        </div>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:4px;min-height:22px">${providerTags}</div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:11px;color:var(--text2)">
        <div><div>context</div><b style="color:var(--textH);font-family:var(--fontM)">${formatCount(m.max_context_tokens||0)}</b></div>
        <div><div>max_tokens</div><b style="color:var(--textH);font-family:var(--fontM)">${formatCount(m.max_tokens||0)}</b></div>
        <div><div>owned_by</div><b style="color:var(--textH)">${esc(m.owned_by || '-')}</b></div>
        <div><div>模态</div><b style="color:var(--textH)">${esc(modal || '-')}</b></div>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:4px;min-height:22px">${caps || '<span style="font-size:11px;color:var(--text2)">无能力标记</span>'}</div>
      ${hasMeta ? `<details><summary style="cursor:pointer;color:var(--text2);font-size:11px">其他参数</summary><pre style="max-height:120px;overflow:auto;white-space:pre-wrap;font-size:10px;color:var(--text2);font-family:var(--fontM)">${otherMeta}</pre></details>` : ''}
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:auto;padding-top:8px;border-top:1px solid rgba(255,255,255,.04)">
        <span style="font-size:11px;color:var(--text2)">状态</span>
        ${statusTag}
      </div>
    </div>
  </div>`;
}

function _mmRow(m) {
  const mid = m.model_id;
  const hasMeta = !!m._hasMeta;
  const runtime = !!m._runtime;
  const modal = Array.isArray(m.multimodal) ? m.multimodal.join('/') : (m.input_modalities||[]).join('/');
  const fc = m.function_calling ? '<span class="tag on" style="font-size:10px;padding:1px 6px">FC</span>' : '';
  const think = m.auto_thinking ? '<span class="tag on" style="font-size:10px;padding:1px 6px;background:rgba(167,139,250,.12);color:#a78bfa">Think</span>' : '';
  const srch = m.auto_search ? '<span class="tag on" style="font-size:10px;padding:1px 6px;background:rgba(96,165,250,.12);color:#60a5fa">Search</span>' : '';
  const statusTag = hasMeta
    ? '<span class="tag on" style="font-size:10px;padding:1px 6px;background:rgba(34,197,94,.12);color:#22c55e">可用</span>'
    : '<span class="tag" style="font-size:10px;padding:1px 6px;background:rgba(239,68,68,.12);color:#ef4444">未配置元数据，不可调用</span>';
  const routes = m._routes || [];
  const providers = m._providers || [];
  const providerTags = providers.length
    ? providers.map(p => `<span class="tag" style="font-size:10px;padding:1px 6px;background:rgba(96,165,250,.10);color:#60a5fa">${esc(p)}</span>`).join('')
    : '<span style="color:var(--text2);font-size:11px">无渠道</span>';
  const routeLines = routes.length
    ? routes.map(r => `<div style="font-family:var(--fontM);font-size:10px;color:var(--text2);white-space:nowrap"><span style="color:#60a5fa">${esc(r.provider||'')}</span> / ${esc(r.upstream_model_id||'')}</div>`).join('')
    : '';
  const otherMeta = hasMeta ? esc(JSON.stringify({capabilities:m.capabilities||{}, icon_url:m.icon_url||'', object:m.object||'', created:m.created||''}, null, 2)) : '';
  const midColor = hasMeta ? 'var(--textH)' : '#ef4444';
  const nameCell = hasMeta ? esc(m.name||'') : '<span style="color:#ef4444;font-style:italic">未配置元数据</span>';
  const rowStyle = hasMeta ? '' : 'background:rgba(239,68,68,.06);';

  const importBtns = `
    ${_mmOriginalImportBtn(mid, m)}
    <button class="btn sm" onclick="showImportPickerOpenRouter('${escAttr(mid)}')" title="从 OpenRouter 导入">OR 导入</button>
    <button class="btn sm" onclick="showImportPickerModelsDev('${escAttr(mid)}')" title="从 models.dev 导入">dev 导入</button>`;
  const editBtns = hasMeta
    ? `<button class="btn sm" onclick="showEditMetadataModal('${escAttr(mid)}')">编辑</button>
       <button class="btn sm danger" onclick="deleteMetadataEntry('${escAttr(mid)}')">删除</button>`
    : `<button class="btn primary sm" onclick="showAddMetadataModal('${escAttr(mid)}')">创建元数据</button>`;

  return `<tr style="border-bottom:1px solid rgba(255,255,255,.04);${rowStyle}">
    <td style="padding:8px 10px;color:${midColor};font-family:var(--fontM);font-size:12px;font-weight:${hasMeta?'400':'600'}">
      <div>${esc(mid)}</div><div style="margin-top:4px">${statusTag}</div>
    </td>
    <td style="padding:8px 10px">${nameCell}</td>
    <td style="padding:8px 10px"><div style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:4px">${providerTags}</div>${routeLines}</td>
    <td style="padding:8px 10px;color:var(--text2)">${esc(m.owned_by || '')}</td>
    <td style="padding:8px 10px;text-align:right;font-family:var(--fontM);font-size:12px">${(m.max_context_tokens||0).toLocaleString()}</td>
    <td style="padding:8px 10px;text-align:right;font-family:var(--fontM);font-size:12px">${(m.max_tokens||0).toLocaleString()}</td>
    <td style="padding:8px 10px;color:var(--text2);font-size:11px">${esc(modal||'')}</td>
    <td style="padding:8px 10px"><div style="display:flex;flex-wrap:wrap;gap:4px">${fc}${think}${srch}</div>${hasMeta?`<details style="margin-top:6px"><summary style="cursor:pointer;color:var(--text2);font-size:10px">其他参数</summary><pre style="max-width:260px;white-space:pre-wrap;font-size:10px;color:var(--text2);font-family:var(--fontM)">${otherMeta}</pre></details>`:''}</td>
    <td style="padding:8px 10px;white-space:nowrap;text-align:right">
      ${importBtns}
      ${editBtns}
    </td>
  </tr>`;
}

function toggleModelMarketProvider(provider) {
  const i = MM.providers.indexOf(provider);
  if (i >= 0) MM.providers.splice(i, 1);
  else MM.providers.push(provider);
  MM.page = 1;
  renderModelMetadataPage();
}

function _mmPageNumbers(totalPages) {
  const pages = [];
  const add = p => { if (p >= 1 && p <= totalPages && !pages.includes(p)) pages.push(p); };
  add(1); add(2);
  for (let p = MM.page - 1; p <= MM.page + 1; p++) add(p);
  add(totalPages - 1); add(totalPages);
  pages.sort((a,b)=>a-b);
  const out = [];
  let prev = 0;
  for (const p of pages) {
    if (prev && p - prev > 1) out.push('...');
    out.push(p);
    prev = p;
  }
  return out.map(p => p === '...'
    ? `<span style="padding:4px 2px;color:var(--text2)">...</span>`
    : `<button class="btn sm ${p===MM.page?'primary':''}" onclick="MM.page=${p};renderModelMetadataDebounced()" style="min-width:32px">${p}</button>`
  ).join('');
}

function _mmRenderPageItems(items, total) {
  const totalPages = Math.max(1, Math.ceil(total / MM.pageSize));
  if (MM.page > totalPages) MM.page = totalPages;
  const start = (MM.page - 1) * MM.pageSize;
  const pageItems = items.slice(start, start + MM.pageSize);
  const cards = pageItems.length
    ? pageItems.map(m => _mmCard(m)).join('')
    : `<div class="card" style="grid-column:1/-1;margin:0"><div class="card-body" style="padding:28px;text-align:center;color:var(--text2)">${MM.search?'无匹配模型':'暂无模型'}</div></div>`;
  const pager = `<div style="display:flex;justify-content:center;align-items:center;gap:8px;margin-top:18px;color:var(--text2);font-size:12px;flex-wrap:wrap">
    <button class="btn sm" ${MM.page<=1?'disabled':''} onclick="MM.page--;renderModelMetadataDebounced()">上一页</button>
    ${_mmPageNumbers(totalPages)}
    <button class="btn sm" ${MM.page>=totalPages?'disabled':''} onclick="MM.page++;renderModelMetadataDebounced()">下一页</button>
    <select onchange="MM.pageSize=parseInt(this.value)||24;MM.page=1;renderModelMetadataDebounced()" style="width:100px;margin-left:8px">
      ${[12,24,48,96].map(n => `<option value="${n}" ${MM.pageSize===n?'selected':''}>${n}/页</option>`).join('')}
    </select>
    <span>共 ${total} 个</span>
  </div>`;
  return `<div id="mmCards" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px">${cards}</div>${pager}`;
}

async function renderModelMetadataPage() {
  const data = await api('/admin/model-metadata');
  MM.data = data;
  const search = MM.search || '';
  const unified = _mmUnifiedList(data.models || [], data.runtime_models || []);
  const tokenCap = _mmMaxTokenCap(unified);
  if (MM.tokenCap !== tokenCap) {
    MM.tokenCap = tokenCap;
    MM.maxMin = Math.min(MM.maxMin, tokenCap);
    MM.maxMax = Math.min(MM.maxMax, tokenCap);
    if (MM.maxMax <= 0 || MM.maxMax === 200000 || MM.maxMax > tokenCap) MM.maxMax = tokenCap;
  }
  const providers = [...new Set(unified.flatMap(m => m._providers || []))].sort();
  const providerLabel = (name) => {
    const cfg = S.providers.find(p => p.name === name);
    return cfg?.remark || name;
  };
  const filtered = _mmSort(_mmFilter(unified, search));
  const missingCount = data.summary?.missing_metadata_count ?? unified.filter(x => !x._hasMeta && x._runtime).length;
  const metaCount = data.summary?.metadata_model_count ?? (data.models || []).length;
  const runtimeCount = data.summary?.runtime_model_count ?? (data.runtime_models || []).length;
  const routeCount = data.summary?.route_count ?? unified.reduce((n, x) => n + ((x._routes || []).length), 0);
  const configuredCount = unified.filter(x => x._hasMeta).length;
  const availableCount = unified.filter(x => x._hasMeta && x._runtime).length;
  const noRouteCount = unified.filter(x => !x._runtime).length;


  document.getElementById('content').innerHTML = `
    <div style="display:grid;grid-template-columns:320px minmax(0,1fr);gap:14px;align-items:stretch;min-height:calc(100vh - 112px)">
      <div class="card mm-filter-card">
        <div class="card-header"><h3>筛选</h3><button class="btn sm" onclick="showTokenizerRulesModal()">Tokenizer 规则</button></div>
        <div class="card-body" style="display:flex;flex-direction:column;gap:14px">
          <div class="form-group" style="margin:0"><label>搜索</label><input id="mmSearch" placeholder="model_id / name / upstream" value="${escAttr(search)}" oninput="MM.search=this.value;MM.page=1;renderModelMetadataDebounced()"></div>
          <div class="form-group" style="margin:0">
            <label>最大输出 tokens 区间 <span id="mmTokenRangeText" style="font-family:var(--fontM);color:var(--blue);font-weight:400">${formatCount(MM.maxMin)} - ${formatCount(MM.maxMax)}</span></label>
            <div class="mm-range">
              <div class="track"></div>
              <div id="mmTokenRangeFill" class="range-fill" style="left:${_mmTokenPct(MM.maxMin).toFixed(2)}%;right:${(100 - _mmTokenPct(MM.maxMax)).toFixed(2)}%"></div>
              <input type="range" min="0" max="${MM.tokenCap}" step="1" value="${MM.maxMin}" oninput="setModelMarketTokenRange('min', this.value)">
              <input type="range" min="0" max="${MM.tokenCap}" step="1" value="${MM.maxMax}" oninput="setModelMarketTokenRange('max', this.value)">
            </div>
          </div>
          <div class="form-group" style="margin:0">
            <label>是否配置</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <button class="mm-chip ${MM.status==='available'?'active':''}" onclick="MM.status='available';MM.page=1;renderModelMetadataPage()">已配置</button>
              <button class="mm-chip ${MM.status==='missing'?'active':''}" onclick="MM.status='missing';MM.page=1;renderModelMetadataPage()">缺元数据</button>
              <button class="mm-chip ${MM.status==='no-route'?'active':''}" onclick="MM.status='no-route';MM.page=1;renderModelMetadataPage()">无渠道</button>
              <button class="mm-chip ${MM.status==='all'?'active':''}" onclick="MM.status='all';MM.page=1;renderModelMetadataPage()">全部</button>
            </div>
          </div>
          <div class="form-group mm-provider-filter" style="margin:0">
            <label>渠道</label>
            <div class="mm-provider-filter-list">
              ${providers.map(p => `<button class="mm-chip ${MM.providers.includes(p)?'active':''}" title="${escAttr(p)}" onclick="toggleModelMarketProvider('${escAttr(p)}')">${esc(providerLabel(p))}</button>`).join('') || '<span style="font-size:12px;color:var(--text2)">暂无渠道</span>'}
            </div>
          </div>
        </div>
      </div>
      <div class="mm-market-main">
        <div class="mm-market-stats" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:14px">
          <div class="stat-card"><div class="num" style="color:var(--blue)">${runtimeCount}</div><div class="label">模型数</div></div>
          <div class="stat-card"><div class="num" style="color:#ef4444">${missingCount}</div><div class="label">未配置</div></div>
          <div class="stat-card"><div class="num" style="color:var(--green)">${availableCount}</div><div class="label">可用模型</div></div>
          <div class="stat-card"><div class="num" style="color:#a78bfa">${providers.length}</div><div class="label">渠道数</div></div>
        </div>
        <div class="card mm-list-card">
          <div class="card-header"><h3>模型列表 <span class="meta">${filtered.length}/${unified.length}</span></h3><div style="display:flex;gap:8px"><button class="btn sm" onclick="showDefaultMetadataModal()">默认值</button><button class="btn primary sm" onclick="showAddMetadataModal()">+ 手动新增</button></div></div>
          <div class="card-body" id="mmListBody">
          </div>
        </div>
      </div>
    </div>`;
  document.getElementById('mmListBody').innerHTML = _mmRenderPageItems(filtered, filtered.length);
}

let _mmDebounceTimer = null;
function renderModelMetadataDebounced() {
  clearTimeout(_mmDebounceTimer);
  _mmDebounceTimer = setTimeout(() => {
    if (!MM.data) return;
    const search = MM.search || '';
    const unified = _mmUnifiedList(MM.data.models || [], MM.data.runtime_models || []);
    const filtered = _mmSort(_mmFilter(unified, search));
    const body = document.getElementById('mmListBody');
    if (!body) { renderModelMetadataPage(); return; }
    body.innerHTML = _mmRenderPageItems(filtered, filtered.length);
  }, 120);
}

async function showTokenizerRulesModal() {
  const data = await api('/admin/config/main/tokenizer-rules');
  const rules = data.rules || [];
  const example = rules.length ? rules : [];
  const placeholder = JSON.stringify([
    {name:'业务 GPT 别名', enabled:true, pattern:'^gpt-5\\.5$', type:'chars', chars_per_token:2}
  ], null, 2);
  const html = `
    <div class="form-hint" style="margin-bottom:8px">这里只保存自定义规则；内置默认规则不入库：OpenAI-like 使用 tiktoken:cl100k_base，最终兜底使用 chars:2。</div>
    <textarea id="tokenizerRulesJson" rows="14" placeholder="${escAttr(placeholder)}" style="width:100%;font-family:var(--fontM);font-size:12px">${esc(JSON.stringify(example, null, 2))}</textarea>
  `;
  openModal('Tokenizer 规则', html, async () => {
    let rules;
    try { rules = JSON.parse(document.getElementById('tokenizerRulesJson').value || '[]'); }
    catch(e) { throw new Error('Tokenizer 规则不是合法 JSON'); }
    await api('/admin/config/main/tokenizer-rules', {
      method:'PUT',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({rules})
    });
    toast('Tokenizer 规则已保存', 'success');
  });
}

function _metadataFormHtml(model, opts={}) {
  const m = model || {};
  const lockId = !!opts.lockId;
  const mid = m.model_id || m.id || '';
  const modalities = (arr) => Array.isArray(arr) ? arr.join(',') : (arr || '');
  return `
    <div class="form-group"><label>model_id *<span style="color:var(--text2);font-size:11px;margin-left:6px">model_id（与 /v1/models 暴露的 id 一致）</span></label><input id="mmId" value="${escAttr(mid)}" ${lockId?'disabled':''} placeholder="qwen3-max"></div>
    <div class="form-group"><label>显示名称</label><input id="mmName" value="${escAttr(m.name||'')}" placeholder="Qwen3-Max"></div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
      <div class="form-group"><label>owned_by</label><input id="mmOwnedBy" value="${escAttr(m.owned_by||'')}" placeholder="qwen / openai..."></div>
      <div class="form-group"><label>object</label><input id="mmObject" value="${escAttr(m.object||'model')}"></div>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
      <div class="form-group"><label>max_context_tokens</label><input type="number" id="mmCtx" value="${m.max_context_tokens||''}" placeholder="1000000"></div>
      <div class="form-group"><label>max_tokens (输出)</label><input type="number" id="mmMax" value="${m.max_tokens||''}" placeholder="65536"></div>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px">
      <div class="form-group"><label>input_modalities</label><input id="mmIn" value="${escAttr(modalities(m.input_modalities))}" placeholder="text,image"></div>
      <div class="form-group"><label>output_modalities</label><input id="mmOut" value="${escAttr(modalities(m.output_modalities))}" placeholder="text"></div>
      <div class="form-group"><label>multimodal</label><input id="mmMulti" value="${escAttr(modalities(m.multimodal))}" placeholder="text,image"></div>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:14px;margin:6px 0 12px">
      <label style="display:flex;align-items:center;gap:6px;font-size:13px"><input type="checkbox" id="mmFC" ${m.function_calling?'checked':''}> function_calling</label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px"><input type="checkbox" id="mmThink" ${m.auto_thinking?'checked':''}> auto_thinking</label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px"><input type="checkbox" id="mmAutoSearch" ${m.auto_search?'checked':''}> auto_search</label>
    </div>
    <div class="form-group"><label>icon_url</label><input id="mmIcon" value="${escAttr(m.icon_url||'')}" placeholder="https://..."></div>
    <details><summary style="cursor:pointer;color:var(--text2);font-size:12px;margin-bottom:6px">capabilities (JSON, 可选)</summary>
      <textarea id="mmCaps" rows="4" style="width:100%;font-family:var(--fontM);font-size:12px">${esc(JSON.stringify(m.capabilities||{}, null, 2))}</textarea>
    </details>
  `;
}

function _collectMetadataForm() {
  const parseList = v => v.split(',').map(x => x.trim()).filter(Boolean);
  let capsObj = {};
  const capsRaw = (document.getElementById('mmCaps').value || '').trim();
  if (capsRaw) {
    try { capsObj = JSON.parse(capsRaw); } catch(e) { throw new Error('capabilities 不是合法 JSON'); }
  }
  const body = {
    name: document.getElementById('mmName').value.trim(),
    owned_by: document.getElementById('mmOwnedBy').value.trim(),
    object: document.getElementById('mmObject').value.trim() || 'model',
    max_context_tokens: parseInt(document.getElementById('mmCtx').value) || 0,
    max_tokens: parseInt(document.getElementById('mmMax').value) || 0,
    input_modalities: parseList(document.getElementById('mmIn').value),
    output_modalities: parseList(document.getElementById('mmOut').value),
    multimodal: parseList(document.getElementById('mmMulti').value),
    function_calling: document.getElementById('mmFC').checked,
    auto_thinking: document.getElementById('mmThink').checked,
    auto_search: document.getElementById('mmAutoSearch').checked,
    capabilities: capsObj,
  };
  const icon = document.getElementById('mmIcon').value.trim();
  if (icon) body.icon_url = icon;
  return body;
}

function showAddMetadataModal(id='') {
  openModal(id ? `创建模型元数据 - ${id}` : '新增模型元数据', _metadataFormHtml({model_id:id, object:'model'}, {lockId:!!id}), async () => {
    const id = document.getElementById('mmId').value.trim();
    if (!id) throw new Error('model_id 必填');
    const body = _collectMetadataForm();
    await api(`/admin/model-metadata/${encodeURIComponent(id)}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    toast('已新增 ' + id, 'success');
    renderModelMetadataPage();
  });
}

function showEditMetadataModal(id) {
  const m = (MM.data?.models || []).find(x => (x.model_id||x.id) === id);
  if (!m) { toast('模型不存在', 'error'); return; }
  openModal('编辑模型元数据 - ' + id, _metadataFormHtml(m, {lockId:true}), async () => {
    const body = _collectMetadataForm();
    await api(`/admin/model-metadata/${encodeURIComponent(id)}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    toast('已保存', 'success');
    renderModelMetadataPage();
  });
}

async function deleteMetadataEntry(id) {
  if (!confirm(`确定删除模型 ${id} 的元数据？`)) return;
  await api(`/admin/model-metadata/${encodeURIComponent(id)}`, {method:'DELETE'});
  toast('已删除', 'success');
  renderModelMetadataPage();
}

function showDefaultMetadataModal() {
  const d = MM.data?.default || {};
  const html = `
    <div style="color:var(--text2);font-size:12px;margin-bottom:10px">默认值用于未单独配置元数据的模型。</div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
      <div class="form-group"><label>max_context_tokens</label><input type="number" id="dfCtx" value="${d.max_context_tokens||4096}"></div>
      <div class="form-group"><label>max_tokens</label><input type="number" id="dfMax" value="${d.max_tokens||4096}"></div>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px">
      <div class="form-group"><label>input_modalities</label><input id="dfIn" value="${escAttr((d.input_modalities||['text']).join(','))}"></div>
      <div class="form-group"><label>output_modalities</label><input id="dfOut" value="${escAttr((d.output_modalities||['text']).join(','))}"></div>
      <div class="form-group"><label>multimodal</label><input id="dfMulti" value="${escAttr((d.multimodal||['text']).join(','))}"></div>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:14px;margin:6px 0 12px">
      <label style="display:flex;align-items:center;gap:6px;font-size:13px"><input type="checkbox" id="dfFC" ${d.function_calling?'checked':''}> function_calling</label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px"><input type="checkbox" id="dfThink" ${d.auto_thinking?'checked':''}> auto_thinking</label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px"><input type="checkbox" id="dfSearch" ${d.auto_search?'checked':''}> auto_search</label>
    </div>
  `;
  openModal('默认元数据', html, async () => {
    const parseList = v => v.split(',').map(x=>x.trim()).filter(Boolean);
    const body = {
      max_context_tokens: parseInt(document.getElementById('dfCtx').value) || 4096,
      max_tokens: parseInt(document.getElementById('dfMax').value) || 4096,
      input_modalities: parseList(document.getElementById('dfIn').value),
      output_modalities: parseList(document.getElementById('dfOut').value),
      multimodal: parseList(document.getElementById('dfMulti').value),
      function_calling: document.getElementById('dfFC').checked,
      auto_thinking: document.getElementById('dfThink').checked,
      auto_search: document.getElementById('dfSearch').checked,
      capabilities: d.capabilities || {},
    };
    await api('/admin/model-metadata/default', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    toast('默认值已更新', 'success');
    renderModelMetadataPage();
  });
}

// ============== 单选导入：原渠道自动匹配 ==============

async function showImportPickerOriginal(targetModelId, providerName, upstreamModelId) {
  const providerKey = (providerName || '').toLowerCase();
  const sourceId = upstreamModelId || targetModelId;
  const preferModelsDev = ['anthropic','openai','google','gemini','mistral','groq','xai','cohere'].some(x => providerKey.includes(x));
  const pickFromModelsDev = async () => {
    let catalog = MM._mdCatalog;
    if (!catalog) {
      catalog = await api('/admin/model-metadata/modelsdev/fetch');
      MM._mdCatalog = catalog;
    }
    const items = catalog.items || [];
    const sourceLower = sourceId.toLowerCase();
    const providerLower = providerKey;
    let idx = items.findIndex(it => (it.provider || '').toLowerCase() === providerLower && (it.id || '').toLowerCase() === sourceLower);
    if (idx < 0) idx = items.findIndex(it => (it.id || '').toLowerCase() === sourceLower);
    if (idx < 0) idx = items.findIndex(it => sourceLower.endsWith('/' + (it.id || '').toLowerCase()) || (it.id || '').toLowerCase().endsWith('/' + sourceLower.split('/').pop()));
    if (idx < 0) return false;
    MM._mdPickItems = items;
    MM._mdPickTarget = targetModelId;
    await pickModelsDevForImport(idx, {skipConfirm:true, close:false});
    return true;
  };
  const pickFromOpenRouter = async () => {
    let catalog = MM._orCatalog;
    if (!catalog) {
      catalog = await api('/admin/model-metadata/openrouter/fetch');
      MM._orCatalog = catalog;
    }
    const items = catalog.items || [];
    const sourceLower = sourceId.toLowerCase();
    let idx = items.findIndex(it => (it.id || '').toLowerCase() === sourceLower);
    if (idx < 0) idx = items.findIndex(it => (it.id || '').toLowerCase().endsWith('/' + sourceLower.split('/').pop()));
    if (idx < 0) return false;
    MM._orPickItems = items;
    MM._orPickTarget = targetModelId;
    await pickOpenRouterForImport(idx, {skipConfirm:true, close:false});
    return true;
  };
  if (!confirm(`按原渠道 ${providerName || '-'} / ${sourceId} 自动匹配并覆盖 ${targetModelId} 的元数据？`)) return;
  try {
    const ok = preferModelsDev ? (await pickFromModelsDev() || await pickFromOpenRouter()) : (await pickFromOpenRouter() || await pickFromModelsDev());
    if (!ok) throw new Error(`未找到原渠道模型：${sourceId}`);
    toast(`已按原渠道为 ${targetModelId} 导入元数据`, 'success');
    closeModal();
    renderModelMetadataPage();
  } catch(e) {
    toast(e.message || String(e), 'error');
  }
}

// ============== 单选导入：OpenRouter ==============

async function showImportPickerOpenRouter(targetModelId) {
  openModal(`从 OpenRouter 导入 - ${targetModelId}`,
    `<div id="orPickStatus" style="text-align:center;padding:30px;color:var(--text2)">正在拉取 OpenRouter 模型列表...</div>`,
    null);
  const modalEl = document.querySelector('.modal');
  if (modalEl) modalEl.style.width = '1100px';

  let catalog = MM._orCatalog;
  if (!catalog) {
    try {
      catalog = await api('/admin/model-metadata/openrouter/fetch');
      MM._orCatalog = catalog;
    } catch(e) {
      const s = document.getElementById('orPickStatus');
      if (s) s.innerHTML = `<div style="color:var(--red)">拉取失败：${esc(e.message)}</div>`;
      return;
    }
  }
  const items = catalog.items || [];
  MM._orPickItems = items;
  MM._orPickTarget = targetModelId;
  const initFilter = (targetModelId.split('/').pop() || '').toLowerCase();

  const rows = items.map((it, idx) => `<tr data-idx="${idx}" style="border-bottom:1px solid rgba(255,255,255,.04)">
      <td style="padding:6px 8px;color:var(--textH);font-family:var(--fontM);font-size:12px">${esc(it.id)}</td>
      <td style="padding:6px 8px;color:var(--text2);font-size:11px">${esc(it.name||'')}</td>
      <td style="padding:6px 8px;color:var(--text2);font-size:11px;white-space:nowrap">${(it.context_length||0).toLocaleString()}</td>
      <td style="padding:6px 8px;text-align:right">
        <button class="btn primary sm" onclick="pickOpenRouterForImport(${idx})">选择并覆盖</button>
      </td>
    </tr>`).join('');

  document.getElementById('orPickStatus').outerHTML = `
    <div style="color:var(--text2);font-size:12px;margin-bottom:8px">为 <b style="color:var(--textH)">${esc(targetModelId)}</b> 选择 OpenRouter 元数据来源（导入将覆盖现有配置）。</div>
    <div style="display:flex;gap:8px;margin-bottom:8px;align-items:center;flex-wrap:wrap">
      <input id="orPickFilter" placeholder="过滤 id / name..." style="width:260px" value="${escAttr(initFilter)}" oninput="filterOrPickModels()">
      <span id="orPickCount" style="margin-left:auto;font-size:12px;color:var(--text2)"></span>
    </div>
    <div style="max-height:55vh;overflow:auto;border:1px solid var(--border);border-radius:6px">
      <table style="width:100%;border-collapse:collapse;font-size:12px">
        <thead><tr style="background:var(--bg3);color:var(--text2);text-align:left;position:sticky;top:0">
          <th style="padding:8px">OpenRouter ID</th>
          <th style="padding:8px">名称</th>
          <th style="padding:8px;width:90px">context</th>
          <th style="padding:8px;width:120px;text-align:right">操作</th>
        </tr></thead>
        <tbody id="orPickTbody">${rows || '<tr><td colspan="4" style="padding:18px;text-align:center;color:var(--text2)">OpenRouter 暂无模型</td></tr>'}</tbody>
      </table>
    </div>
    <div style="display:flex;justify-content:flex-end;margin-top:12px;gap:8px">
      <button class="btn" onclick="closeModal()">取消</button>
    </div>
  `;
  filterOrPickModels();
}

function filterOrPickModels() {
  const q = (document.getElementById('orPickFilter')?.value || '').toLowerCase();
  let visible = 0;
  document.querySelectorAll('#orPickTbody tr[data-idx]').forEach(tr => {
    const idx = +tr.dataset.idx;
    const it = (MM._orPickItems||[])[idx];
    if (!it) return;
    const hit = !q || it.id.toLowerCase().includes(q) || (it.name||'').toLowerCase().includes(q);
    tr.style.display = hit ? '' : 'none';
    if (hit) visible++;
  });
  const c = document.getElementById('orPickCount');
  if (c) c.textContent = `匹配 ${visible} 个`;
}

async function pickOpenRouterForImport(idx, opts={}) {
  const it = (MM._orPickItems||[])[idx];
  if (!it) return;
  const mid = MM._orPickTarget;
  if (!opts.skipConfirm && !confirm(`确定用 OpenRouter《${it.id}》的元数据覆盖 ${mid} ?`)) return;
  try {
    const res = await api('/admin/model-metadata/openrouter/sync', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({targets: [{openrouter_id: it.id, model_id: mid}]}),
    });
    const r = (res.results || [])[0];
    if (r && !r.ok) throw new Error(r.error || '导入失败');
    if (!opts.skipConfirm) toast(`已为 ${mid} 导入元数据`, 'success');
    if (opts.close !== false) closeModal();
    if (opts.close !== false) renderModelMetadataPage();
  } catch(e) {
    if (opts.skipConfirm) throw e;
    toast(e.message, 'error');
  }
}

// ============== 单选导入：models.dev ==============

async function showImportPickerModelsDev(targetModelId) {
  openModal(`从 models.dev 导入 - ${targetModelId}`,
    `<div id="mdPickStatus" style="text-align:center;padding:30px;color:var(--text2)">正在拉取 models.dev 模型列表...</div>`,
    null);
  const modalEl = document.querySelector('.modal');
  if (modalEl) modalEl.style.width = '1100px';

  let catalog = MM._mdCatalog;
  if (!catalog) {
    try {
      catalog = await api('/admin/model-metadata/modelsdev/fetch');
      MM._mdCatalog = catalog;
    } catch(e) {
      const s = document.getElementById('mdPickStatus');
      if (s) s.innerHTML = `<div style="color:var(--red)">拉取失败：${esc(e.message)}</div>`;
      return;
    }
  }
  const items = catalog.items || [];
  MM._mdPickItems = items;
  MM._mdPickTarget = targetModelId;
  const initFilter = (targetModelId.split('/').pop() || '').toLowerCase();
  const providerOpts = (catalog.providers || []).map(p => `<option value="${escAttr(p)}">${esc(p)}</option>`).join('');

  const rows = items.map((it, idx) => {
    const ctx = it.context_length ? it.context_length.toLocaleString() : '-';
    const out = it.output_limit ? it.output_limit.toLocaleString() : '-';
    return `<tr data-idx="${idx}" data-provider="${escAttr(it.provider)}" style="border-bottom:1px solid rgba(255,255,255,.04)">
      <td style="padding:6px 8px;color:#a78bfa;font-family:var(--fontM);font-size:11px">${esc(it.provider)}</td>
      <td style="padding:6px 8px;color:var(--textH);font-family:var(--fontM);font-size:12px">${esc(it.id)}</td>
      <td style="padding:6px 8px;color:var(--text2);font-size:11px">${esc(it.name||'')}</td>
      <td style="padding:6px 8px;color:var(--text2);font-size:11px;white-space:nowrap">${ctx}/${out}</td>
      <td style="padding:6px 8px;text-align:right">
        <button class="btn primary sm" onclick="pickModelsDevForImport(${idx})">选择并覆盖</button>
      </td>
    </tr>`;
  }).join('');

  document.getElementById('mdPickStatus').outerHTML = `
    <div style="color:var(--text2);font-size:12px;margin-bottom:8px">为 <b style="color:var(--textH)">${esc(targetModelId)}</b> 选择 models.dev 元数据来源（导入将覆盖现有配置）。</div>
    <div style="display:flex;gap:8px;margin-bottom:8px;align-items:center;flex-wrap:wrap">
      <input id="mdPickFilter" placeholder="过滤 id / name..." style="width:220px" value="${escAttr(initFilter)}" oninput="filterMdPickModels()">
      <select id="mdPickProvider" style="width:160px" onchange="filterMdPickModels()">
        <option value="">所有渠道商</option>
        ${providerOpts}
      </select>
      <span id="mdPickCount" style="margin-left:auto;font-size:12px;color:var(--text2)"></span>
    </div>
    <div style="max-height:55vh;overflow:auto;border:1px solid var(--border);border-radius:6px">
      <table style="width:100%;border-collapse:collapse;font-size:12px">
        <thead><tr style="background:var(--bg3);color:var(--text2);text-align:left;position:sticky;top:0">
          <th style="padding:8px;width:90px">渠道商</th>
          <th style="padding:8px">源 ID</th>
          <th style="padding:8px">名称</th>
          <th style="padding:8px;width:120px">ctx/out</th>
          <th style="padding:8px;width:120px;text-align:right">操作</th>
        </tr></thead>
        <tbody id="mdPickTbody">${rows || '<tr><td colspan="5" style="padding:18px;text-align:center;color:var(--text2)">models.dev 暂无模型</td></tr>'}</tbody>
      </table>
    </div>
    <div style="display:flex;justify-content:flex-end;margin-top:12px;gap:8px">
      <button class="btn" onclick="closeModal()">取消</button>
    </div>
  `;
  filterMdPickModels();
}

function filterMdPickModels() {
  const q = (document.getElementById('mdPickFilter')?.value || '').toLowerCase();
  const prov = document.getElementById('mdPickProvider')?.value || '';
  let visible = 0;
  document.querySelectorAll('#mdPickTbody tr[data-idx]').forEach(tr => {
    const idx = +tr.dataset.idx;
    const it = (MM._mdPickItems||[])[idx];
    if (!it) return;
    const hit = (!q || it.id.toLowerCase().includes(q) || (it.name||'').toLowerCase().includes(q))
      && (!prov || it.provider === prov);
    tr.style.display = hit ? '' : 'none';
    if (hit) visible++;
  });
  const c = document.getElementById('mdPickCount');
  if (c) c.textContent = `匹配 ${visible} 个`;
}

async function pickModelsDevForImport(idx, opts={}) {
  const it = (MM._mdPickItems||[])[idx];
  if (!it) return;
  const mid = MM._mdPickTarget;
  if (!opts.skipConfirm && !confirm(`确定用 models.dev《${it.provider}/${it.id}》的元数据覆盖 ${mid} ?`)) return;
  try {
    const res = await api('/admin/model-metadata/modelsdev/sync', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({targets: [{provider: it.provider, source_id: it.id, model_id: mid}]}),
    });
    const r = (res.results || [])[0];
    if (r && !r.ok) throw new Error(r.error || '导入失败');
    if (!opts.skipConfirm) toast(`已为 ${mid} 导入元数据`, 'success');
    if (opts.close !== false) closeModal();
    if (opts.close !== false) renderModelMetadataPage();
  } catch(e) {
    if (opts.skipConfirm) throw e;
    toast(e.message, 'error');
  }
}


async function renderBasicSettings(cfg) {
  try {
    const ac = await api('/admin/config/admin');
    document.getElementById('basicSettingsCard').innerHTML = `
      <div class="card"><div class="card-header"><h3>基础配置</h3></div><div class="card-body">
        <div class="kv-row">
          <span class="key">登录有效期</span>
          <input type="number" id="sessionDuration" value="${ac.session_duration_hours}" style="width:90px" min="1" max="720">
          <span>小时</span>
        </div>
        <div class="kv-row"><span class="key">系统调试开关</span>${toggleHtml(cfg.system?.debug === true, 'systemDebugToggle')}</div>
        <div class="form-hint">开启调试后记录完整上游响应，不再截断条数和单条长度。</div>
        <button class="btn primary" onclick="saveBasicSettings()">保存基础配置</button>
      </div></div>`;
  } catch(e) {}
}

async function saveBasicSettings() {
  const h = parseInt(document.getElementById('sessionDuration').value) || 24;
  const debug = document.getElementById('systemDebugToggle').querySelector('input').checked;
  await api(`/admin/config/admin/session?duration_hours=${h}`, {method:'PUT'});
  await api(`/admin/config/main/system?debug=${debug}`, {method:'PUT'});
  toast('基础配置已保存', 'success');
}

async function saveSessionDuration() {
  const h = parseInt(document.getElementById('sessionDuration').value) || 24;
  await api(`/admin/config/admin/session?duration_hours=${h}`, {method:'PUT'});
  toast(`登录有效期已更新为 ${h} 小时`, 'success');
}

async function saveMainServer() {
  const debug = document.getElementById('systemDebugToggle').querySelector('input').checked;
  await api(`/admin/config/main/system?debug=${debug}`, {method:'PUT'});
  toast('系统调试配置已保存', 'success');
}

async function saveMainDb() {
  const host = document.getElementById('dbHost').value;
  const port = document.getElementById('dbPort').value;
  const user = document.getElementById('dbUser').value;
  const password = document.getElementById('dbPass').value;
  const database = document.getElementById('dbName').value;
  await api(`/admin/config/main/postgres?host=${encodeURIComponent(host)}&port=${port}&user=${encodeURIComponent(user)}&password=${encodeURIComponent(password)}&database=${encodeURIComponent(database)}`, {method:'PUT'});
  toast('数据库配置已保存（重启后生效）', 'success');
}

async function saveMainTimers() {
  const mr = document.getElementById('mrToggle').querySelector('input').checked;
  const md = document.getElementById('mdToggle').querySelector('input').checked;
  const lr = parseInt(document.getElementById('lrEntries').value) || 200;
  await api(`/admin/config/main/model-refresh?enabled=${mr}&interval_minutes=${document.getElementById('mrInterval').value}`, {method:'PUT'});
  await api(`/admin/config/main/message-delete?enabled=${md}&interval_minutes=${document.getElementById('mdInterval').value}`, {method:'PUT'});
  await api(`/admin/config/main/log-retention?max_entries=${lr}`, {method:'PUT'});
  toast('定时任务配置已保存', 'success');
}

async function saveMainRedis() {
  const data = {
    host: document.getElementById('redisHost').value,
    port: parseInt(document.getElementById('redisPort').value) || 6379,
    db: parseInt(document.getElementById('redisDb').value) || 0,
    password: document.getElementById('redisPassword').value,
    prefix_key: document.getElementById('redisPrefix').value,
    max_connections: parseInt(document.getElementById('redisMaxConn').value) || 500,
    decode_responses: true
  };
  await api('/admin/config/main/redis', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
  toast('Redis 配置已保存（重启后生效）', 'success');
}

async function saveMainRetry() {
  const count = parseInt(document.getElementById('globalRetry').value) || 0;
  await api(`/admin/config/main/retry?max_retries=${count}`, {method:'PUT'});
  toast(`全局重试次数已更新为 ${count}`, 'success');
}

async function saveMainStream() {
  const enabled = document.getElementById('streamIncompleteErrorToggle')?.querySelector('input')?.checked !== false;
  await api('/admin/config/main/stream', {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({incomplete_error_enabled: enabled}),
  });
  toast('流式响应完整性配置已保存', 'success');
}

async function saveMainRateLimit() {
  const codes = parseRateLimitCodes(document.getElementById('globalRateLimitCodes')?.value);
  const cooldown = parseInt(document.getElementById('globalRateLimitCooldown')?.value);
  const cooldownSec = Number.isFinite(cooldown) && cooldown >= 0 ? cooldown : 60;
  const exceptionCooldown = parseInt(document.getElementById('globalExceptionCooldown')?.value);
  const exceptionCooldownSec = Number.isFinite(exceptionCooldown) && exceptionCooldown >= 0 ? exceptionCooldown : 30;
  await api('/admin/config/main/rate-limit', {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({status_codes: codes, cooldown_seconds: cooldownSec, exception_cooldown_seconds: exceptionCooldownSec}),
  });
  toast('全局限频已保存', 'success');
}

// ==================== API Keys ====================
function apiKeyLimitValue(rateLimit, key, fallback = 0) {
  return rateLimit?.[key] ?? fallback;
}
function apiKeyLimitInput(id, label, value, hint = '0 为不限制') {
  return `<div class="form-group"><label>${label}</label><input type="number" id="${id}" value="${value ?? 0}" min="0"><div class="form-hint">${hint}</div></div>`;
}
function collectApiKeyRateLimit() {
  return {
    requests_per_minute: parseInt(document.getElementById('akRpm')?.value) || 0,
    requests_per_5h: parseInt(document.getElementById('akRp5h')?.value) || 0,
    requests_per_day: parseInt(document.getElementById('akRpd')?.value) || 0,
    requests_per_week: parseInt(document.getElementById('akRpw')?.value) || 0,
    tokens_per_minute: parseInt(document.getElementById('akTpm')?.value) || 0,
    tokens_per_day: parseInt(document.getElementById('akTpd')?.value) || 0,
    tokens_per_week: parseInt(document.getElementById('akTpw')?.value) || 0,
    concurrent_requests: parseInt(document.getElementById('akConcurrent')?.value) || 0
  };
}
function apiKeyLimitForm(rateLimit = {}) {
  return `<div class="form-row">
      ${apiKeyLimitInput('akRpm', 'RPM', apiKeyLimitValue(rateLimit, 'requests_per_minute', 6000), '每分钟请求数')}
      ${apiKeyLimitInput('akConcurrent', '并发', apiKeyLimitValue(rateLimit, 'concurrent_requests', 0), '同时处理中的请求数')}
    </div>
    <div class="form-row">
      ${apiKeyLimitInput('akRp5h', '5小时请求', apiKeyLimitValue(rateLimit, 'requests_per_5h', 0))}
      ${apiKeyLimitInput('akRpd', '每日请求', apiKeyLimitValue(rateLimit, 'requests_per_day', 10000000))}
    </div>
    <div class="form-row">
      ${apiKeyLimitInput('akRpw', '每周请求', apiKeyLimitValue(rateLimit, 'requests_per_week', 0))}
      ${apiKeyLimitInput('akTpm', 'TPM', apiKeyLimitValue(rateLimit, 'tokens_per_minute', 0), '每分钟 token')}
    </div>
    <div class="form-row">
      ${apiKeyLimitInput('akTpd', '每日 Token', apiKeyLimitValue(rateLimit, 'tokens_per_day', 0))}
      ${apiKeyLimitInput('akTpw', '每周 Token', apiKeyLimitValue(rateLimit, 'tokens_per_week', 0))}
    </div>`;
}

// API Key 可使用渠道（白/黑名单）。空集合 = 不限制。
function apiKeyProviderScopeForm(whitelist = [], blacklist = []) {
  const allProviders = (S.providers || []).map(p => ({value: p.name, label: providerDisplayName(p.name)})).filter(o => o.value);
  const wlTags = (whitelist || []).map(p => providerTagHtml(p, 'wl')).join('');
  const blTags = (blacklist || []).map(p => providerTagHtml(p, 'bl')).join('');
  return `<div class="section-title" style="margin-top:12px">可使用渠道</div>
    <div class="form-row">
      <div class="form-group"><label>渠道白名单 <span class="form-hint" style="display:inline">留空不限，设置后仅允许这些渠道</span></label>
        <div id="akWhitelistTags" style="display:flex;flex-wrap:wrap;gap:4px;min-height:28px;padding:4px;border:1px solid var(--border);border-radius:4px">${wlTags}</div>
        ${searchSelectHtml({id:'akWlInput', placeholder:'输入或选择渠道', options:allProviders, mode:'tag', kind:'wl', container:'akWhitelistTags', style:'margin-top:4px'})}
      </div>
      <div class="form-group"><label>渠道黑名单 <span class="form-hint" style="display:inline">设置后这些渠道被禁止</span></label>
        <div id="akBlacklistTags" style="display:flex;flex-wrap:wrap;gap:4px;min-height:28px;padding:4px;border:1px solid var(--border);border-radius:4px">${blTags}</div>
        ${searchSelectHtml({id:'akBlInput', placeholder:'输入或选择渠道', options:allProviders, mode:'tag', kind:'bl', container:'akBlacklistTags', style:'margin-top:4px'})}
      </div>
    </div>`;
}

function collectApiKeyProviderScope() {
  return {
    provider_whitelist: [...document.querySelectorAll('#akWhitelistTags .prov-tag')].map(el => el.dataset.name),
    provider_blacklist: [...document.querySelectorAll('#akBlacklistTags .prov-tag')].map(el => el.dataset.name),
  };
}

function apiKeyThinkingForm(thinking = {}) {
  const enabled = thinking.enabled === true;
  const mode = thinking.thinking_mode || thinking.mode || (enabled ? 'thinking' : '');
  const maxThinkingTokens = thinking.max_thinking_tokens || thinking.budget_tokens || 1024;
  return `<div class="section-title" style="margin-top:12px">思考配置</div>
    <div class="form-row">
      <div class="form-group"><label>思考类型</label><select id="akThinkingMode">
        <option value="" ${mode===''?'selected':''}>不启用</option>
        <option value="thinking" ${mode==='thinking'?'selected':''}>思考</option>
        <option value="auto" ${mode==='auto'?'selected':''}>自动</option>
        <option value="none" ${mode==='none'?'selected':''}>不思考</option>
      </select><div class="form-hint">按 API Key 覆盖思考模式；不启用表示不改写客户端请求。</div></div>
      <div class="form-group"><label>最大思考 Token</label><input type="number" id="akMaxThinkingTokens" value="${escAttr(maxThinkingTokens)}" min="1"><div class="form-hint">发送给上游的最大思考 token；不支持该参数的上游会忽略或按协议转换。</div></div>
    </div>`;
}

function collectApiKeyThinkingConfig() {
  const mode = document.getElementById('akThinkingMode')?.value || '';
  const maxThinkingTokens = parseInt(document.getElementById('akMaxThinkingTokens')?.value) || 1024;
  return mode ? {enabled: true, thinking_mode: mode, max_thinking_tokens: maxThinkingTokens, budget_tokens: maxThinkingTokens} : {};
}

function renderApiKeyLimitMetric(label, used, limit) {
  used = used || 0;
  limit = limit || 0;
  const pct = limit > 0 ? used / limit * 100 : 0;
  const cls = pct > 70 ? 'high' : pct > 40 ? 'mid' : 'low';
  const text = limit > 0 ? `${used.toLocaleString()}/${limit.toLocaleString()}` : `${used.toLocaleString()}/不限`;
  return `<span>${label}: <span style="color:${pct>90?'var(--red)':pct>60?'var(--yellow)':'var(--green)'}">${text}</span>
    ${limit > 0 ? `<span class="bar" style="display:inline-flex;vertical-align:middle;margin-left:4px"><span class="bar-bg" style="width:45px"><span class="bar-fill ${cls}" style="width:${Math.min(100,pct)}%"></span></span></span>` : ''}
  </span>`;
}
async function renderApiKeys() {
  const ak = await api('/admin/config/api-keys');
  const keys = ak.keys || [];
  // 获取实时速率使用
  const usageData = await api('/admin/config/api-keys/usage');
  const usageMap = {};
  usageData.forEach(u => { usageMap[u.key] = u.usage; });


  let html = `<div class="card"><div class="card-header"><h3>API Key 验证</h3>
    <div style="display:flex;align-items:center;gap:8px">
      ${toggleHtml(ak.enabled, 'akToggle', 'on')}
      <span style="font-size:12px">${ak.enabled?'已启用':'已关闭'}</span>
    </div>
  </div></div>`;

  html += `<div class="card"><div class="card-header"><h3>密钥列表</h3><div style="display:flex;align-items:center;gap:8px"><span class="meta">${keys.length} 个</span><button class="btn sm" onclick="renderApiKeys()">刷新</button><button class="btn primary sm" onclick="showAddApiKey()">+ 添加 Key</button></div></div><div class="card-body">`;

  keys.forEach((k, i) => {
    const disabled = k.disabled === true;
    const usage = usageMap[k.key] || {};

    const rpmPct = usage.rpm_limit > 0 ? (usage.rpm_used / usage.rpm_limit * 100) : 0;
    const rpdPct = usage.rpd_limit > 0 ? (usage.rpd_used / usage.rpd_limit * 100) : 0;
    const rpmBarClass = rpmPct > 70 ? 'high' : rpmPct > 40 ? 'mid' : 'low';
    const rpdBarClass = rpdPct > 70 ? 'high' : rpdPct > 40 ? 'mid' : 'low';

    const avatarClass = disabled ? 'off' : 'ok';
    const avatarIcon = disabled ? '✕' : '🔑';
    const displayName = (k.name || '').trim() || maskKey(k.key) || `Key #${k.id}`;
    const displayKey = maskKey(k.key);

    html += `<div class="account-card" style="${disabled?'opacity:.5':''}">
      <div class="a-left">
        <div class="avatar ${avatarClass}">${avatarIcon}</div>
        <div class="a-info" style="flex:1">
          <div class="a-name ${disabled?'off':''}">${esc(displayName)} ${disabled?'<span class="tag off">已禁用</span>':''}</div>
          <div class="a-meta" style="flex-wrap:wrap;gap:4px 14px">
            <span class="tag" style="font-size:10px;background:rgba(77,140,247,.12);color:var(--blue)">DB</span>
            <span style="font-family:var(--fontM);font-size:11px;color:var(--text)">${esc(displayKey)}</span>
            <button class="btn sm" title="复制完整 API Key" data-copy="${escAttr(k.key)}" onclick="copyLogText(this)" style="padding:1px 6px;font-size:11px;line-height:1.4">复制</button>
            ${renderApiKeyLimitMetric('RPM', usage.rpm_used, usage.rpm_limit)}
            ${renderApiKeyLimitMetric('5H', usage.rp5h_used, usage.rp5h_limit)}
            ${renderApiKeyLimitMetric('RPD', usage.rpd_used, usage.rpd_limit)}
            ${renderApiKeyLimitMetric('RPW', usage.rpw_used, usage.rpw_limit)}
            ${renderApiKeyLimitMetric('TPM', usage.tpm_used, usage.tpm_limit)}
            ${renderApiKeyLimitMetric('TPD', usage.tpd_used, usage.tpd_limit)}
            ${renderApiKeyLimitMetric('TPW', usage.tpw_used, usage.tpw_limit)}
            ${renderApiKeyLimitMetric('并发', usage.concurrent_used, usage.concurrent_limit)}
          </div>
        </div>
      </div>
      <div class="a-actions">
        ${toggleHtml(!disabled, 'aksw_'+k.id, 'on')}
        <button class="btn sm" onclick="editApiKey(${k.id}, '${escAttr(k.key)}')">编辑</button>
        <button class="btn sm danger" onclick="deleteApiKey(${k.id})">删除</button>
      </div>
    </div>`;
  });

  if (keys.length === 0) html += '<div class="empty">暂无 API Key</div>';
  html += `</div></div>`;

  document.getElementById('content').innerHTML = html;

  // 绑定开关
  setTimeout(() => {
    const t = document.getElementById('akToggle');
    if (t) t.querySelector('input').onchange = (e) => toggleApiKeyEnabled(e.target.checked);
    keys.forEach((k) => {
      const sw = document.getElementById('aksw_'+k.id);
      if (sw) sw.querySelector('input').onchange = (e) => toggleApiKeyDisabled(k.id, !e.target.checked);
    });
  }, 50);
}

async function toggleApiKeyEnabled(enabled) {
  await api(`/admin/config/api-keys/enabled?enabled=${enabled}`, {method:'PUT'});
  toast(`API Key 验证${enabled?'启用':'关闭'}`, 'success');
}

async function toggleApiKeyDisabled(keyId, disabled) {
  await api(`/admin/config/api-keys/${keyId}/disable?disabled=${disabled}`, {method:'PUT'});
  toast(`API Key ${disabled?'已禁用':'已启用'}`, 'success');
}

async function showAddApiKey() {
  openModal('添加 API Key', `
    <div class="form-group"><label>名称</label><input id="akName" placeholder="标识（可选）"></div>
    <div class="form-row">
      <div class="form-group"><label>RPM (每分钟)</label><input type="number" id="akRpm" value="6000"></div>
      <div class="form-group"><label>RPD (每天)</label><input type="number" id="akRpd" value="10000000"></div>
    </div>
  `, async () => {
    const data = {name:document.getElementById('akName').value||'default',rate_limit:{requests_per_minute:parseInt(document.getElementById('akRpm').value)||6000,requests_per_day:parseInt(document.getElementById('akRpd').value)||10000000}};
    const res = await api('/admin/config/api-keys/add', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast(`API Key 已生成：${maskKey(res.key?.key || '')}`, 'success');
    renderApiKeys();
  });
}

async function editApiKey(keyId, keyStr) {
  const ak = await api('/admin/config/api-keys');
  const k = (ak.keys||[]).find(x => x.id === keyId);
  if (!k) { toast('Key 不存在', 'error'); return; }

  openModal('编辑 API Key', `
    <div class="form-group"><label>名称</label><input id="akName" value="${k.name||''}"></div>
    <div class="form-row">
      <div class="form-group"><label>RPM</label><input type="number" id="akRpm" value="${k.rate_limit?.requests_per_minute||6000}"></div>
      <div class="form-group"><label>RPD</label><input type="number" id="akRpd" value="${k.rate_limit?.requests_per_day||10000000}"></div>
    </div>
  `, async () => {
    const data = {name:document.getElementById('akName').value||'default',rate_limit:{requests_per_minute:parseInt(document.getElementById('akRpm').value)||6000,requests_per_day:parseInt(document.getElementById('akRpd').value)||10000000}};
    await api(`/admin/config/api-keys/${keyId}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast('API Key 已更新', 'success');
    renderApiKeys();
  });
}

async function showAddApiKey() {
  openModal('添加 API Key', `
    <div class="form-group"><label>名称</label><input id="akName" placeholder="标识（可选）"></div>
    ${apiKeyLimitForm({requests_per_minute:6000, requests_per_day:10000000})}
    ${apiKeyProviderScopeForm([], [])}
    ${apiKeyThinkingForm({})}
  `, async () => {
    const data = {
      name: document.getElementById('akName').value || 'default',
      rate_limit: collectApiKeyRateLimit(),
      ...collectApiKeyProviderScope(),
      thinking_config: collectApiKeyThinkingConfig(),
    };
    const res = await api('/admin/config/api-keys/add', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast(`API Key 已生成：${maskKey(res.key?.key || '')}`, 'success');
    renderApiKeys();
  });
}

async function editApiKey(keyId, keyStr) {
  const ak = await api('/admin/config/api-keys');
  const k = (ak.keys||[]).find(x => x.id === keyId);
  if (!k) { toast('Key 不存在', 'error'); return; }
  openModal('编辑 API Key', `
    <div class="form-group"><label>名称</label><input id="akName" value="${escAttr(k.name||'')}"></div>
    ${apiKeyLimitForm(k.rate_limit || {})}
    ${apiKeyProviderScopeForm(k.provider_whitelist || [], k.provider_blacklist || [])}
    ${apiKeyThinkingForm(k.thinking_config || {})}
  `, async () => {
    const data = {
      name: document.getElementById('akName').value || 'default',
      rate_limit: collectApiKeyRateLimit(),
      ...collectApiKeyProviderScope(),
      thinking_config: collectApiKeyThinkingConfig(),
    };
    await api(`/admin/config/api-keys/${keyId}`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    toast('API Key 已更新', 'success');
    renderApiKeys();
  });
}

async function deleteApiKey(keyId) {
  if (!confirm('确定删除此 API Key？')) return;
  await api(`/admin/config/api-keys/${keyId}`, {method:'DELETE'});
  toast('API Key 已删除', 'success');
  renderApiKeys();
}

// ==================== 定时刷新 ====================
setInterval(async () => {
  if (!S.token) return;
  if (S.page === 'dashboard') {
    await renderDashboard();
    return;
  }
  if (S.providers.some(p => p.name === S.page)) {
    await refreshProviderAccounts(S.page);
  }
}, 20000);

// ==================== 自定义渠道重构 ====================
let _quickCcState = {parsed:null, duplicateProviders:[], fetchedModels:[]};

function normalizeQuickBaseUrl(url) {
  const value = String(url || '').trim();
  return (value.endsWith('/') ? value.slice(0, -1) : value).toLowerCase();
}

function parseQuickCustomChannelInput(raw) {
  const lines = String(raw || '').split(/\r?\n/).map(x => x.trim()).filter(Boolean);
  const urls = lines.filter(line => /^https?:\/\//i.test(line));
  const keys = lines.filter(line => !/^https?:\/\//i.test(line));
  if (!urls.length) throw new Error('请至少输入一行 base_url，例如 https://api.example.com');
  if (!keys.length) throw new Error('请至少输入一个 API Key，支持多行 sk');
  const baseUrl = urls[0].replace(/\/+$/, '');
  let hostname = '';
  try { hostname = new URL(baseUrl).hostname; } catch(e) { throw new Error('base_url 格式不正确'); }
  const slug = hostname.replace(/^api\./, '').split('.')[0].toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '') || 'custom';
  const uniqueKeys = [...new Set(keys)];
  return {
    base_url: baseUrl,
    name: slug.length >= 2 ? slug : `cc-${slug}`,
    remark: hostname,
    accounts: uniqueKeys.map((key, i) => ({username: `key-${i + 1}`, password: key, switch: true})),
  };
}

function quickProtocolDefaults(protocol) {
  if (protocol === 'anthropic') return {chat_path:'/v1/messages', models_path:'/v1/models'};
  if (protocol === 'responses') return {chat_path:'/v1/responses', models_path:'/v1/models'};
  return {chat_path:'/v1/chat/completions', models_path:'/v1/models'};
}

function quickCustomChannelPayload() {
  const parsed = _quickCcState.parsed || {};
  const protocol = 'openai';
  const defaults = quickProtocolDefaults(protocol);
  return {
    name: parsed.name || '',
    remark: parsed.remark || '',
    protocol,
    base_url: parsed.base_url || '',
    chat_path: defaults.chat_path,
    models_path: defaults.models_path,
    image_path: '/v1/images/generations',
    video_path: '/v1/videos/generations',
    supports_stream: true,
    auto_update_models: false,
    timeout: 600,
    accounts: (parsed.accounts || []).map(a => ({...a})),
  };
}

async function detectQuickCustomChannelInput(raw) {
  return await api('/admin/custom-providers/detect', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({raw})});
}

async function runQuickCustomChannelDetect() {
  const raw = document.getElementById('quickCcRaw')?.value || '';
  const btn = document.getElementById('quickCcDetectBtn');
  if (btn) btn.disabled = true;
  try {
    const parsed = await detectQuickCustomChannelInput(raw);
    _quickCcState.parsed = parsed;
    _quickCcState.duplicateProviders = parsed.duplicate_providers || [];
    closeModal();
    if (_quickCcState.duplicateProviders.length) {
      const provider = _quickCcState.duplicateProviders[0];
      const account = (parsed.accounts || [])[0] || {};
      toast(`已存在对应渠道：${provider.remark || provider.name}，正在打开账号添加窗口`, 'success');
      await navTo(provider.name);
      setTimeout(() => showAddAccount(provider.name, account), 150);
      return;
    }
    window._quickCustomCreatePreset = {data: quickCustomChannelPayload()};
    toast('识别为新渠道，正在打开自定义渠道创建页并获取模型', 'success');
    navTo('custom-channel-create');
  } catch(e) {
    const result = document.getElementById('quickCcDetectResult');
    if (result) result.innerHTML = `<div class="time-range-error">${esc(e.message)}</div>`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function showQuickCustomChannel() {
  _quickCcState = {parsed:null, duplicateProviders:[], fetchedModels:[]};
  openModal('快捷添加自定义渠道', `
    <div class="form-group"><label>粘贴 NewAPI 连接、base_url 和 API Key</label><textarea id="quickCcRaw" rows="7" style="width:100%;font-family:var(--fontM)" placeholder='{"_type":"newapi_channel_conn","key":"sk-...","url":"https://api.example.com"}&#10;&#10;或：&#10;https://api.example.com&#10;sk-...&#10;sk-...'></textarea><div class="form-hint">支持 NewAPI 连接 JSON、JSON 数组、JSON Lines，也支持 URL + 多行 sk；base_url 只会去掉最后一个 /，路径会保留。</div></div>
    <div id="quickCcDetectResult" class="form-hint" style="margin-bottom:12px">点击“识别”后，如果已有渠道会直接打开添加账号；如果是新渠道会跳转到自定义渠道页面并填入参数。</div>
  `, null);
  const footer = document.querySelector('#modalContainer .modal-footer');
  if (footer) footer.insertAdjacentHTML('afterbegin', '<button id="quickCcDetectBtn" class="btn primary" onclick="runQuickCustomChannelDetect()">识别</button>');
}

async function fetchQuickModelsForCustomPage(payload) {
  try {
    const r = await api('/admin/custom-providers/upstream-models', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const seen = new Set();
    const rows = (r.upstream_models || r.models || []).map(m => {
      const upstream = String(m?.upstream_model_id || m?.id || m?.name || '').trim();
      return {upstream_model_id: upstream, model_id: upstream};
    }).filter(row => {
      if (!row.upstream_model_id || seen.has(row.upstream_model_id)) return false;
      seen.add(row.upstream_model_id);
      return true;
    });
    if (rows.length) {
      setCcModelRows(rows);
      renderCcModelList();
      toast(`已识别并填入 ${rows.length} 个模型`, 'success');
    } else {
      toast('未获取到上游模型列表，请手动添加模型', 'error');
    }
  } catch(e) {
    toast(`获取模型列表失败，请手动添加模型: ${e.message}`, 'error');
  }
}

function applyQuickCustomPresetToCreatePage() {
  const preset = window._quickCustomCreatePreset;
  if (!preset) return;
  window._quickCustomCreatePreset = null;
  const data = preset.data || {};
  document.getElementById('ccName').value = data.name || '';
  document.getElementById('ccRemark').value = data.remark || '';
  document.getElementById('ccProtocol').value = data.protocol || 'openai';
  document.getElementById('ccBaseUrl').value = data.base_url || '';
  document.getElementById('ccChatPath').value = data.chat_path || quickProtocolDefaults(data.protocol || 'openai').chat_path;
  document.getElementById('ccModelsPath').value = data.models_path || '/v1/models';
  document.getElementById('ccStream').value = data.supports_stream === false ? 'false' : 'true';
  document.getElementById('ccAutoUpdateModels').value = data.auto_update_models === false ? 'false' : 'true';
  document.getElementById('ccTimeout').value = data.timeout || 600;
  _ccAccounts = (data.accounts || []).map(a => ({...a}));
  renderCcAccounts();
  fetchQuickModelsForCustomPage(data);
}

let _ccAccounts = [];
let _ccModelRedirects = {};
let _ccModelExtras = {};
let _ccFetchedModels = [];
let _ccCustomModels = [];

async function renderCustomCreatePage() {
  window._ccProxies = await api('/admin/config/proxies');
  _ccAccounts = [];
  _ccModelRedirects = {};
  _ccModelExtras = {};
  _ccFetchedModels = [];
  _ccCustomModels = [];
  document.getElementById('content').innerHTML = `<div class="custom-create-grid">
    <div class="card custom-create-card"><div class="card-body">
      <div class="custom-create-top-row">
        <div class="custom-create-fields">
          <div class="form-group inline-field"><label>渠道名<span class="req-star">*</span><span class="hint-tip" data-tip="只能包含字母、数字、下划线、中划线，长度 2-50。">?</span></label><input id="ccName" placeholder="如 deepseek-official"></div>
          <div class="form-group inline-field"><label>渠道备注<span class="req-star">*</span><span class="hint-tip" data-tip="用于列表展示，例如 DeepSeek 官方渠道。">?</span></label><input id="ccRemark" placeholder="如：DeepSeek 官方渠道"></div>
        </div>
        <div class="custom-create-actions"><button class="btn" onclick="navTo('dashboard')">取消</button><button class="btn primary" onclick="createCustomChannelFromPage()">创建渠道</button></div>
      </div>
    </div></div>
    <div class="card custom-create-service-card"><div class="card-header"><h3>服务配置</h3></div><div class="card-body">
      <div class="form-group"><label>服务地址<span class="req-star">*</span></label><input id="ccBaseUrl" placeholder="https://api.example.com"><div class="form-hint">填写上游 API 的基础地址。</div></div>
      <div class="form-row">
        <div class="form-group"><label>协议</label><select id="ccProtocol" onchange="syncCcChatPath()"><option value="openai">OpenAI 兼容</option><option value="anthropic">Anthropic 兼容</option><option value="responses">OpenAI Responses API</option></select></div>
        <div class="form-group"><label>Stream</label><select id="ccStream"><option value="true">是</option><option value="false">否</option></select></div>
        <div class="form-group"><label>客户端伪装</label><select id="ccClientPreset"><option value="none" selected>不伪装</option><option value="claude-code">Claude Code</option><option value="codex-cli">Codex CLI</option><option value="cursor">Cursor</option><option value="cline">Cline</option><option value="roo-code">Roo Code</option><option value="gemini-cli">Gemini CLI</option></select></div>
      </div>
      <div class="form-row">
        <div class="form-group"><label>聊天接口路径<span class="req-star">*</span></label><input id="ccChatPath" value="/v1/chat/completions" placeholder="/v1/chat/completions、/v1/messages 或 /v1/responses"></div>
        <div class="form-group"><label>模型接口路径</label><input id="ccModelsPath" value="/v1/models"></div>
      </div>
      <div class="form-row">
        <div class="form-group"><label>图片生成路径</label><input id="ccImagePath" value="/v1/images/generations" placeholder="/v1/images/generations"></div>
        <div class="form-group"><label>视频生成路径</label><input id="ccVideoPath" value="/v1/videos/generations" placeholder="/v1/videos/generations"></div>
      </div>
      <div class="form-row">
        <div class="form-group"><label>定时更新模型列表</label><select id="ccAutoUpdateModels"><option value="false" selected>关闭</option><option value="true">开启</option></select></div>
        <div class="form-group"><label>请求超时（秒）</label><input id="ccTimeout" type="number" min="1" value="600"></div>
      </div>
    </div></div>
    <div class="card custom-create-policy-card"><div class="card-header"><h3>渠道与检测配置</h3><span class="meta">默认值与健康检查</span></div><div class="card-body">
      <div class="config-panel"><div class="config-panel-title"><h4>渠道配置</h4></div><div class="form-row">
        <div class="form-group"><label>优先级</label><input type="number" id="ccPriority" value="0"><div class="form-hint">数字越小越优先。</div></div>
        <div class="form-group"><label>权重</label><input type="number" id="ccWeight" value="0"><div class="form-hint">0 表示使用默认权重。</div></div>
      </div></div>
      <div class="config-panel"><div class="config-panel-title"><h4>检测配置</h4><span class="meta">默认关闭</span></div>
        <div class="form-row">
          <div class="form-group"><label>自动测试</label><select id="ccHealthEnabled"><option value="false" selected>关闭</option><option value="true">开启</option></select></div>
          <div class="form-group"><label>测试模型</label><input id="ccHealthModel" placeholder="留空则使用第一个模型"></div>
          <div class="form-group"><label>间隔(分钟)</label><input type="number" id="ccHealthInterval" value="30"></div>
        </div>
        <div class="form-group"><label>测试提示词</label><input id="ccHealthPrompt" value="hi"></div>
      </div>
    </div></div>
    <div>${renderCcModelConfigCard()}</div>
    <div class="card custom-create-account-card"><div class="card-header"><h3>账号配置</h3><button class="btn primary sm" onclick="addCcAccount()">+ 添加账号</button></div><div class="card-body"><div id="ccAccountsList"></div></div></div>
  </div>`;
  renderCcAccounts();
  applyQuickCustomPresetToCreatePage();
}

function onCcModelSourceChange() {
  // 已移除"模型来源"切换，保留空函数以兼容旧调用
}

// 协议切换时把"聊天接口路径"调成该协议的默认值
// 已经填了非默认路径（用户手动改过）就不覆盖
function syncCcChatPath() {
  const proto = document.getElementById('ccProtocol')?.value || 'openai';
  const defaults = {openai: '/v1/chat/completions', anthropic: '/v1/messages', responses: '/v1/responses'};
  const target = defaults[proto] || '/v1/chat/completions';
  const inp = document.getElementById('ccChatPath');
  if (!inp) return;
  const current = (inp.value || '').trim();
  const allDefaults = Object.values(defaults);
  if (current === '' || allDefaults.includes(current)) {
    inp.value = target;
  }
}

async function fetchCcModels() {
  let payload;
  try {
    flushCcAccountsFromDom();
    collectCcModelRowsFromDom();
    payload = readCustomChannelForm(false);
  } catch (e) {
    toast(e.message || '表单读取失败', 'error');
    return;
  }
  if (!payload.base_url) { toast('请先填写服务地址', 'error'); return; }
  if (!payload.accounts || payload.accounts.length === 0) { toast('请先添加至少一个账号', 'error'); return; }
  try {
    const r = await api('/admin/custom-providers/upstream-models', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const seen = new Set();
    _ccFetchedModels = (r.upstream_models || r.models || []).map(m => {
      const id = typeof m === 'string' ? m.trim() : String(m?.upstream_model_id || m?.id || m?.name || '').trim();
      return {id, name: (typeof m === 'string' ? m : (m?.name || id))};
    }).filter(m => {
      if (!m.id || seen.has(m.id)) return false;
      seen.add(m.id);
      return true;
    });
    if (_ccFetchedModels.length === 0) {
      toast('未获取到上游模型列表', 'error');
      renderCcModelList();
      return;
    }

    const existing = new Map(ccModelRowsFromState().map(row => [row.upstream_model_id, row]));
    const modelOpts = _ccFetchedModels.map((m, i) => {
      const upstream = m.id;
      const existingRow = existing.get(upstream);
      const tracked = !!existingRow;
      const currentModelId = existingRow?.model_id || upstream;
      const renamed = currentModelId !== upstream;
      const labelExtra = tracked
        ? ` <span class="meta" style="color:var(--green);font-size:11px">已添加${renamed ? ' · 已重命名' : ''}</span>`
        : '';
      return `<div class="fetch-model-row" data-id="${escAttr(String(upstream).toLowerCase())}" style="display:flex;align-items:center;gap:8px;padding:8px;border-bottom:1px solid var(--border)">
        <input type="checkbox" id="fetchModel_${i}" value="${escAttr(upstream)}" ${tracked ? 'checked' : ''} style="accent-color:var(--blue)">
        <label for="fetchModel_${i}" style="flex:1;font-size:13px;color:var(--textH);cursor:pointer;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escAttr(upstream)}">${esc(upstream)}${labelExtra}</label>
        <input placeholder="对外模型 ID（可选，留空与上游同名）" id="fetchAlias_${i}" value="${escAttr(renamed ? currentModelId : '')}" style="width:240px;padding:4px 8px;background:var(--bg);border:1px solid var(--border);border-radius:4px;color:var(--textH);font-size:12px;outline:none">
      </div>`;
    }).join('');

    openModal('从上游同步模型 - 自定义渠道', `
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
        <input id="fetchModelFilter" placeholder="输入关键字筛选（不区分大小写）" style="flex:1;padding:6px 10px;background:var(--bg);border:1px solid var(--border);border-radius:var(--radius);color:var(--textH);font-size:13px;outline:none" oninput="filterFetchedModels()">
        <button class="btn sm" onclick="toggleFetchedModelsSelection(true)">全选可见</button>
        <button class="btn sm" onclick="toggleFetchedModelsSelection(false)">全不选</button>
        <span id="fetchModelCount" class="meta" style="font-size:12px">${_ccFetchedModels.length}/${_ccFetchedModels.length}</span>
      </div>
      <div id="fetchModelListBox" style="max-height:400px;overflow-y:auto;border:1px solid var(--border);border-radius:var(--radius)">${modelOpts}</div>
    `, async () => {
      const selected = [];
      _ccFetchedModels.forEach((m, i) => {
        const cb = document.getElementById(`fetchModel_${i}`);
        if (cb && cb.checked) {
          const aliasInput = document.getElementById(`fetchAlias_${i}`);
          const upstream = m.id;
          const aliasVal = aliasInput?.value.trim();
          selected.push({...(existing.get(upstream) || {}), upstream_model_id: upstream, model_id: aliasVal || upstream});
        }
      });
      if (selected.length === 0) { toast('请至少选择一个模型', 'error'); return; }
      setCcModelRows(selected);
      renderCcModelList();
      toast(`已选择 ${selected.length} 个模型`, 'success');
    });
    toast(`已获取 ${_ccFetchedModels.length} 个模型`, 'success');
  } catch(e) {
    toast('获取模型列表失败: ' + e.message, 'error');
  }
}

function ccModelRowsFromState() {
  const rows = [];
  const seen = new Set();
  (_ccCustomModels || []).forEach(id => {
    const upstream = String(id || '').trim();
    if (!upstream || seen.has(upstream)) return;
    seen.add(upstream);
    const alias = String((_ccModelRedirects || {})[upstream] || '').trim();
    rows.push({upstream_model_id: upstream, model_id: alias || upstream, ...((_ccModelExtras || {})[upstream] || {})});
  });
  return rows;
}

function setCcModelRows(rows) {
  _ccCustomModels = [];
  _ccModelRedirects = {};
  _ccModelExtras = {};
  const seen = new Set();
  (rows || []).forEach(row => {
    const upstream = String(row?.upstream_model_id || row?.id || '').trim();
    if (!upstream || seen.has(upstream)) return;
    seen.add(upstream);
    const modelId = String(row?.model_id || upstream).trim() || upstream;
    _ccCustomModels.push(upstream);
    if (modelId !== upstream) _ccModelRedirects[upstream] = modelId;
    _ccModelExtras[upstream] = {
      max_tokens: parseInt(row?.max_tokens || 0) || 0,
      tpm_per_account: parseInt(row?.tpm_per_account || 0) || 0,
      thinking_mode: row?.thinking_mode || '',
      max_thinking_tokens: parseInt(row?.max_thinking_tokens || 0) || 0,
    };
  });
}

function ccModelEmptyRowHtml() {
  return `<tr class="empty-row"><td colspan="4" style="padding:12px;text-align:center;color:var(--text2)">暂无模型，点击"添加一行"或"从上游同步"</td></tr>`;
}

function ccModelTableRowHtml(rowOrUpstream='', modelId='') {
  const row = typeof rowOrUpstream === 'object' && rowOrUpstream !== null
    ? rowOrUpstream
    : {upstream_model_id: rowOrUpstream, model_id: modelId || rowOrUpstream};
  return providerModelRowHtml(row, true);
}

function renderCcModelConfigCard() {
  const rows = ccModelRowsFromState();
  return `<div class="card model-config-card custom-create-model-card"><div class="card-header" style="align-items:flex-start;gap:12px"><div><h3 style="white-space:nowrap">渠道模型列表</h3><span id="ccModelCount" class="meta">${rows.length} 个模型</span></div><div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;align-items:center">
    <button class="btn sm" onclick="addCcModelRow()">+ 添加一行</button>
    <button class="btn sm" onclick="fetchCcModels()">从上游同步</button>
    <button class="btn sm danger" onclick="clearAllCcProviderModels()">清空</button>
  </div></div><div class="card-body">
    <div class="model-table-scroll">
      <table id="ccModelTable" class="model-config-table">
        <colgroup>
          <col style="width:46%">
          <col style="width:24px">
          <col style="width:24%">
          <col style="width:170px">
        </colgroup>
        <thead><tr style="border-bottom:1px solid var(--border)">
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">上游模型 ID</th>
          <th></th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">对外模型 ID</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">操作</th>
        </tr></thead>
        <tbody>${rows.length ? rows.map(r => ccModelTableRowHtml(r)).join('') : ccModelEmptyRowHtml()}</tbody>
      </table>
    </div>
  </div></div>`;
}

function updateCcModelCount() {
  const countEl = document.getElementById('ccModelCount');
  if (!countEl) return;
  const tbody = document.querySelector('#ccModelTable tbody');
  if (!tbody) {
    countEl.textContent = `${ccModelRowsFromState().length} 个模型`;
    return;
  }
  const seen = new Set();
  tbody.querySelectorAll('tr:not(.empty-row) .model-input-id').forEach(input => {
    const upstream = input.value.trim();
    if (upstream) seen.add(upstream);
  });
  countEl.textContent = `${seen.size} 个模型`;
}

function collectCcModelRowsFromDom() {
  const tbody = document.querySelector('#ccModelTable tbody');
  if (!tbody) return ccModelRowsFromState();
  const rows = [];
  const seen = new Set();
  tbody.querySelectorAll('tr:not(.empty-row)').forEach(tr => {
    const upstreamInput = tr.querySelector('.model-input-id');
    const aliasInput = tr.querySelector('.model-input-alias');
    const upstream = upstreamInput?.value.trim();
    const aliasVal = aliasInput?.value.trim();
    const row = {
      upstream_model_id: upstream,
      model_id: aliasVal || upstream,
      max_tokens: readProviderModelRow(tr).max_tokens,
      account_tpm: readProviderModelRow(tr).account_tpm,
      thinking_mode: readProviderModelRow(tr).thinking_mode,
      thinking_max_tokens: readProviderModelRow(tr).thinking_max_tokens,
    };
    if (!upstream || seen.has(upstream)) return;
    seen.add(upstream);
    rows.push(row);
  });
  setCcModelRows(rows);
  updateCcModelCount();
  return rows;
}

function ensureCcModelEmptyRow() {
  const tbody = document.querySelector('#ccModelTable tbody');
  if (!tbody) return;
  if (!tbody.querySelector('tr:not(.empty-row)')) tbody.innerHTML = ccModelEmptyRowHtml();
  updateCcModelCount();
}

function renderCcModelList() {
  const tbody = document.querySelector('#ccModelTable tbody');
  if (!tbody) return;
  const rows = ccModelRowsFromState();
  tbody.innerHTML = rows.length ? rows.map(r => ccModelTableRowHtml(r)).join('') : ccModelEmptyRowHtml();
  updateCcModelCount();
}

function addCcModelRow() {
  const tbody = document.querySelector('#ccModelTable tbody');
  if (!tbody) return;
  const emptyRow = tbody.querySelector('.empty-row');
  if (emptyRow) emptyRow.remove();
  tbody.insertAdjacentHTML('beforeend', ccModelTableRowHtml('', ''));
}

function copyCcModelRow(btn) {
  const tr = btn.closest('tr');
  if (!tr) return;
  tr.insertAdjacentHTML('afterend', ccModelTableRowHtml(readProviderModelRow(tr)));
  collectCcModelRowsFromDom();
}

function removeCcModelRow(btn) {
  const tr = btn.closest('tr');
  if (!tr) return;
  tr.remove();
  collectCcModelRowsFromDom();
  ensureCcModelEmptyRow();
}

function clearAllCcProviderModels() {
  if (!confirm('确定清空当前自定义渠道的所有模型行？')) return;
  setCcModelRows([]);
  renderCcModelList();
}

function renderCcRedirectOptions() {
  // 兼容旧调用：模型重定向已经内联到渠道模型列表的“对外模型 ID”列。
  renderCcModelList();
}

function addCcRedirect() {
  toast('请直接在模型表格的“对外模型 ID”列填写重定向名', 'success');
}

function removeCcRedirect(src) {
  delete _ccModelRedirects[src];
  renderCcModelList();
}

function renderCcRedirects() {
  renderCcModelList();
}

function flushCcAccountsFromDom() {
  // 账号现在通过弹窗写入 _ccAccounts，页面内没有可编辑账号表单。
}

function addCcAccount() {
  showCcAccountModal(null);
}

function editCcAccount(idx) {
  showCcAccountModal(idx);
}

function removeCcAccount(idx) {
  _ccAccounts.splice(idx, 1);
  renderCcAccounts();
}

async function testCcAccount(idx) {
  const acc = _ccAccounts[idx];
  if (!acc?.username || !acc?.password) { toast('请先填写账号信息', 'error'); return; }
  toast('测试功能需要后端支持单独账号测试', 'error');
}

function showCcAccountModal(idx=null) {
  const isEdit = idx !== null && idx !== undefined;
  const acc = isEdit ? (_ccAccounts[idx] || {}) : {};
  const proxyOpts = proxyOptionsHtml(window._ccProxies || [], acc.proxy_id || acc.proxy);
  openModal(isEdit ? `编辑账号 - ${esc(acc.username || '')}` : '添加账号', `
    <div class="form-row">
      <div class="form-group"><label>用户名 / Key 名称 *</label><input id="ccAccUser" value="${escAttr(acc.username || '')}" placeholder="如 key-1"></div>
      <div class="form-group"><label>API Key / 密码 *</label><input id="ccAccPass" value="${escAttr(acc.password || '')}" placeholder="sk-..."></div>
    </div>
    <div class="form-row">
      <div class="form-group"><label>优先级</label><input type="number" id="ccAccPriority" value="${escAttr(acc.priority ?? '')}" placeholder="默认"></div>
      <div class="form-group"><label>权重</label><input type="number" id="ccAccWeight" value="${escAttr(acc.weight ?? '')}" placeholder="默认"></div>
      <div class="form-group"><label>并发</label><input type="number" id="ccAccConcurrent" value="${escAttr(acc.concurrent_limit ?? '')}" placeholder="默认"></div>
    </div>
    <div class="form-row">
      <div class="form-group"><label>RPM</label><input type="number" id="ccAccRpm" value="${escAttr(acc.rpm_limit ?? '')}" placeholder="默认"></div>
      <div class="form-group"><label>TPM</label><input type="number" id="ccAccTpm" value="${escAttr(acc.tpm_limit ?? '')}" placeholder="默认"></div>
      <div class="form-group"><label>代理（可选）</label><select id="ccAccProxy"><option value="">不使用代理</option>${proxyOpts}</select><div class="form-hint">仅可从代理池选择。</div></div>
    </div>
  `, async () => {
    const next = {switch: true};
    const username = document.getElementById('ccAccUser').value.trim();
    const password = document.getElementById('ccAccPass').value;
    if (!username) throw new Error('用户名必填');
    if (!password) throw new Error('API Key / 密码必填');
    next.username = username;
    next.password = password;
    setOptionalNumber(next, 'priority', 'ccAccPriority');
    setOptionalNumber(next, 'weight', 'ccAccWeight');
    setOptionalNumber(next, 'rpm_limit', 'ccAccRpm');
    setOptionalNumber(next, 'tpm_limit', 'ccAccTpm');
    setOptionalNumber(next, 'concurrent_limit', 'ccAccConcurrent');
    const proxy = document.getElementById('ccAccProxy').value;
    if (proxy) next.proxy_id = proxy;
    if (isEdit) _ccAccounts[idx] = next;
    else _ccAccounts.push(next);
    renderCcAccounts();
  });
}

function renderCcAccounts() {
  const el = document.getElementById('ccAccountsList');
  if (!el) return;
  if (_ccAccounts.length === 0) {
    el.innerHTML = '<div class="empty" style="padding:18px;font-size:12px">暂无账号，点击“添加账号”</div>';
    return;
  }
  el.innerHTML = _ccAccounts.map((a,i) => {
    const proxyLabel = proxyNameByRef(a.proxy_id || a.proxy, window._ccProxies || []);
    return `<div class="account-card">
      <div class="a-left">
        <div class="avatar ok">${esc((a.username || '?').slice(0,1).toUpperCase())}</div>
        <div class="a-info">
          <div class="a-name">${esc(a.username || '-')}</div>
          <div class="a-meta"><span>代理 ${esc(proxyLabel)}</span><span>优先级 ${esc(a.priority ?? '默认')}</span><span>权重 ${esc(a.weight ?? '默认')}</span><span>RPM ${esc(a.rpm_limit ?? '默认')}</span><span>TPM ${esc(a.tpm_limit ?? '默认')}</span><span>并发 ${esc(a.concurrent_limit ?? '默认')}</span></div>
        </div>
      </div>
      <div class="a-actions"><button class="btn sm" onclick="editCcAccount(${i})">编辑</button><button class="btn sm" onclick="testCcAccount(${i})">测试</button><button class="btn sm danger" onclick="removeCcAccount(${i})">删除</button></div>
    </div>`;
  }).join('');
}

function readCustomChannelForm(requireName=false) {
  const data = {
    remark: document.getElementById('ccRemark').value.trim(),
    protocol: document.getElementById('ccProtocol').value,
    base_url: document.getElementById('ccBaseUrl').value.trim(),
    chat_path: document.getElementById('ccChatPath').value.trim(),
    models_path: document.getElementById('ccModelsPath').value.trim(),
    image_path: document.getElementById('ccImagePath')?.value.trim() || '/v1/images/generations',
    video_path: document.getElementById('ccVideoPath')?.value.trim() || '/v1/videos/generations',
    supports_stream: document.getElementById('ccStream').value === 'true',
    auto_update_models: document.getElementById('ccAutoUpdateModels')?.value === 'true',
    timeout: parseInt(document.getElementById('ccTimeout')?.value) || 600,
    account_priority: parseInt(document.getElementById('ccPriority')?.value) || 0,
    account_weight: parseInt(document.getElementById('ccWeight')?.value) || 0,
    health_check: {
      enabled: document.getElementById('ccHealthEnabled').value === 'true',
      interval_minutes: parseInt(document.getElementById('ccHealthInterval')?.value) || 30,
      test_model: document.getElementById('ccHealthModel')?.value.trim() || '',
      test_prompt: document.getElementById('ccHealthPrompt')?.value || 'hi',
    },
    client_preset: document.getElementById('ccClientPreset')?.value || 'none',
  };
  if (requireName) {
    data.name = document.getElementById('ccName').value.trim();
    if (!data.name) throw new Error('渠道名必填');
    if (!data.remark) throw new Error('渠道备注必填');
    if (!data.base_url) throw new Error('服务地址必填');
    if (!data.chat_path) throw new Error('聊天接口路径必填');
  }
  const accounts = _ccAccounts.map(a => ({...a})).filter(a => a.username && a.password);
  if (requireName && accounts.length === 0) throw new Error('必须至少添加一个账号');
  data.accounts = accounts;
  return data;
}

async function createCustomChannelFromPage() {
  let data;
  let modelRows = [];
  try {
    data = readCustomChannelForm(true);
    modelRows = collectCcModelRowsFromDom();
  } catch (e) {
    toast(e.message || '表单读取失败', 'error');
    return;
  }
  let modelSaveError = null;
  try {
    await api('/admin/custom-providers', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  } catch (e) {
    toast(`创建失败${e.status ? ' (' + e.status + ')' : ''}: ${e.message}`, 'error');
    return;
  }
  if (Array.isArray(modelRows) && modelRows.length > 0) {
    try {
      await api(`/admin/providers/${encodeURIComponent(data.name)}/models`, {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({models: modelRows})});
    } catch (e) {
      modelSaveError = e;
    }
  }
  if (modelSaveError) toast(`渠道已创建，但模型列表保存失败: ${modelSaveError.message}`, 'error');
  else toast('自定义渠道已创建', 'success');
  await refreshProvidersAndNav();
  navTo(data.name);
}

async function renderTestModelPage() {
  const [modelsRes, ak] = await Promise.all([api('/v1/models'), api('/admin/config/api-keys')]);
  const rawModels = modelsRes.data || [];
  const models = rawModels.map(m => m.id).filter(Boolean).sort();
  const modelOptions = models;
  const defaultModel = modelOptions.includes('gpt-5.5') ? 'gpt-5.5' : (modelOptions[0] || '');
  window._tmModelMeta = Object.fromEntries(rawModels.filter(m => m?.id).map(m => [m.id, m]));
  const keyOptions = (ak.keys||[]).filter(k=>!k.disabled).map(k=>({value:k.key, label:k.name||k.key.slice(0,12)}));
  const defaultKey = keyOptions[0]?.value || '';
  window._tmMessages = [];
  document.getElementById('content').innerHTML = `
    <div class="card"><div class="card-header"><h3>模型测试</h3><span class="meta">测试聊天、图片生成和视频生成</span></div><div class="card-body">
      <div class="tm-shell">
        <div class="tm-config">
          <div class="form-row" style="flex:1;margin-bottom:0">
            <div class="form-group"><label>模型</label>${searchSelectHtml({id:'tmModel', value:defaultModel, placeholder:'选择模型...', options:modelOptions, clearable:false, onChange:'tmSyncMode()'})}</div>
            <div class="form-group"><label>API Key</label>${searchSelectHtml({id:'tmApiKey', value:defaultKey, placeholder:'选择 API Key...', options:keyOptions, clearable:false})}</div>
          </div>
        </div>
        <div class="tm-chat">
          <div id="tmHistory" class="tm-history"></div>
          <div class="tm-composer">
            <div class="tm-composer-main">
              <div class="form-group" style="flex:1"><label id="tmPromptLabel">消息</label><textarea id="tmPrompt" rows="3" placeholder="输入测试消息，Ctrl/Cmd + Enter 发送" onkeydown="if((event.ctrlKey||event.metaKey)&&event.key==='Enter'){event.preventDefault();runTestModel()}">请介绍下自己</textarea></div>
            </div>
            <details id="tmMediaSettings" class="tm-media-settings">
              <summary>参数设置</summary>
              <div id="tmMediaOptions" class="tm-media-options">
                <div class="form-group"><label>尺寸 <span class="form-help" data-tip="图片常用 1024x1024（方图）、1024x1792（竖图）、1792x1024（横图）；视频常用 1280x720（横屏）或 720x1280（竖屏）。">?</span></label><input id="tmMediaSize" value="1024x1024"></div>
                <div class="form-group"><label>数量 <span class="form-help" data-tip="一次返回几个结果；数量越大越慢，也更容易消耗额度。">?</span></label><input id="tmMediaN" type="number" min="1" value="1"></div>
                <div class="form-group" id="tmMediaFormatWrap"><label>返回格式 <span class="form-help" data-tip="url 返回图片链接，适合直接打开/预览；b64_json 返回 base64 原始内容，适合客户端自己保存或展示。">?</span></label><select id="tmMediaFormat"><option value="url">url</option><option value="b64_json">b64_json</option></select></div>
                <div class="form-group" id="tmVideoSecondsWrap" style="display:none"><label>视频秒数 <span class="form-help" data-tip="生成视频的目标时长，越长越慢、消耗越高。">?</span></label><input id="tmVideoSeconds" type="number" min="1" value="8"></div>
              </div>
            </details>
            <div class="tm-composer-actions">
              <div class="tm-composer-left">
                <div class="tm-role-toggle" id="tmRoleToggle">
                  <input type="hidden" id="tmRole" value="user">
                  <button type="button" class="active" onclick="tmSetRole('user')">用户</button>
                  <button type="button" onclick="tmSetRole('system')">系统</button>
                </div>
              </div>
              <div class="tm-composer-right">
                <div class="tm-upload">
                  <label class="tm-upload-btn" for="tmFile" title="上传文件">+</label>
                  <input type="file" id="tmFile" onchange="tmUpdateFileLabel()">
                  <span id="tmFileName" class="tm-upload-name">添加附件</span>
                </div>
                <button class="btn" onclick="tmClearMessages()">清空</button>
                <button class="btn primary" onclick="runTestModel()">发送测试</button>
              </div>
            </div>
          </div>
        </div>
        <div id="tmResult" class="tm-result" style="display:none">等待发送测试...</div>
      </div>
    </div></div>`;
  tmSyncMode();
  tmRenderHistory();
}

function tmSelectedModelMeta(){
  const model = document.getElementById('tmModel')?.value || '';
  return window._tmModelMeta?.[model] || {};
}
function tmOutputModalities(meta){
  return Array.isArray(meta?.output_modalities) ? meta.output_modalities.map(x => String(x).toLowerCase()) : [];
}
function tmCapabilities(meta){
  return meta?.capabilities && typeof meta.capabilities === 'object' ? meta.capabilities : {};
}
function tmCurrentMode(){
  const meta = tmSelectedModelMeta();
  const model = document.getElementById('tmModel')?.value || meta?.id || meta?.name || '';
  const out = tmOutputModalities(meta);
  const caps = tmCapabilities(meta);
  const hasImage = out.includes('image') || caps.image_generation === true;
  const hasVideo = out.includes('video') || caps.video_generation === true;
  if (hasVideo && (!hasImage || String(model).toLowerCase().includes('video'))) return 'video';
  if (hasImage) return 'image';
  return 'chat';
}
function tmSetDisplay(id, show, display=''){
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.toggle('hidden', !show);
  el.style.display = show ? display : 'none';
}
function tmSyncMode(){
  const mode = tmCurrentMode();
  tmSetDisplay('tmMediaSettings', mode !== 'chat');
  const roleToggle = document.getElementById('tmRoleToggle');
  if (roleToggle) roleToggle.style.display = mode === 'chat' ? '' : 'none';
  tmSetDisplay('tmVideoSecondsWrap', mode === 'video');
  tmSetDisplay('tmMediaFormatWrap', mode === 'image');
  const size = document.getElementById('tmMediaSize');
  if (size && mode === 'video' && size.value === '1024x1024') size.value = '1280x720';
  if (size && mode === 'image' && size.value === '1280x720') size.value = '1024x1024';
  const label = document.getElementById('tmPromptLabel');
  if (label) label.textContent = mode === 'chat' ? '消息' : '提示词';
  tmRenderHistory();
}

function tmRenderMarkdown(text){
  const codeBlocks = [];
  let s = String(text || '').replace(/```([\s\S]*?)```/g, (_, code) => {
    const token = `@@CODE${codeBlocks.length}@@`;
    codeBlocks.push(`<pre><code>${esc(code.replace(/^\n|\n$/g,''))}</code></pre>`);
    return token;
  });
  s = esc(s);
  s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
  s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/__([^_]+)__/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
  s = s.replace(/(^|[^_])_([^_\n]+)_/g, '$1<em>$2</em>');
  s = s.replace(/^###\s+(.+)$/gm, '<strong>$1</strong>');
  s = s.replace(/^##\s+(.+)$/gm, '<strong>$1</strong>');
  s = s.replace(/^#\s+(.+)$/gm, '<strong>$1</strong>');
  s = s.replace(/(^|\n)([-*]\s+[^\n]+(?:\n[-*]\s+[^\n]+)*)/g, (_, pre, block) => {
    const items = block.split('\n').map(line => line.replace(/^[-*]\s+/, '')).map(x => `<li>${x}</li>`).join('');
    return `${pre}<ul>${items}</ul>`;
  });
  codeBlocks.forEach((html, i) => { s = s.replace(`@@CODE${i}@@`, html); });
  return s;
}

function tmRenderHistory(){
  const el=document.getElementById('tmHistory'); if(!el) return;
  el.innerHTML=(window._tmMessages||[]).map((m,i)=>{
    const status=m.status||'';
    const role=m.role||'user';
    const tagClass=status==='error'?'err':role==='user'?'on':role==='assistant'?'':'off';
    const content=status==='pending'?'...':status==='submitted'&&!m.content?'...':status==='streaming'&&!m.content?'...':(m.content||'');
    const statusText=m.statusText?`<div class="tm-msg-status ${escAttr(status)}"><span class="dot-sm"></span>${esc(m.statusText)}</div>`:'';
    const meta=m.meta?`<div class="tm-msg-meta">${esc(m.meta)}</div>`:'';
    const raw=m.raw?`<details class="tm-msg-meta"><summary style="cursor:pointer;color:var(--text2);margin-bottom:6px">上游原始返回</summary><div class="tm-msg-body raw">${esc(m.raw)}</div></details>`:'';
    const retry=m.canRetry?`<div class="tm-msg-tools"><button class="btn sm primary" onclick="tmRetryLastRequest()">重试</button></div>`:'';
    return `<div class="tm-msg ${escAttr(role)} ${escAttr(status)}"><div class="tm-msg-head"><span class="tag ${tagClass}">${esc(role)}</span><button class="btn ghost sm" onclick="window._tmMessages.splice(${i},1);tmRenderHistory()">删除</button></div>${statusText}<div class="tm-msg-body">${tmRenderMarkdown(content)}</div>${meta}${raw}${retry}</div>`;
  }).join('')||'<div class="empty">暂无消息</div>';
  el.scrollTop=el.scrollHeight;
}

function tmBuildRequestBody(){
  const model=document.getElementById('tmModel')?.value||'';
  const messages=(window._tmMessages||[])
    .filter(m=>!m.status || m.status==='done')
    .filter(m=>['system','user','assistant'].includes(m.role) && (m.content||'').trim())
    .map(({role,content})=>({role,content}));
  return {model,messages,stream:true};
}

function tmUpdateFileLabel(){
  const file=document.getElementById('tmFile')?.files?.[0];
  const label=document.getElementById('tmFileName');
  if(label) label.textContent=file?`${file.name} (${file.size} bytes)`:'添加附件';
}
function tmSetRole(role){
  const input=document.getElementById('tmRole');
  if(input) input.value=role;
  document.querySelectorAll('.tm-role-toggle button').forEach(btn=>btn.classList.toggle('active', btn.textContent === (role==='system'?'系统':'用户')));
}
function tmAddMessage(){
  const role=document.getElementById('tmRole').value;
  let content=document.getElementById('tmPrompt').value||'';
  const file=document.getElementById('tmFile')?.files?.[0];
  if(file) content += `\n\n[文件] ${file.name} (${file.size} bytes)`;
  if(!content.trim()){toast('消息不能为空','error');return false;}
  window._tmMessages.push({role,content});
  document.getElementById('tmPrompt').value='';
  const fileInput=document.getElementById('tmFile');
  if(fileInput) fileInput.value='';
  tmUpdateFileLabel();
  tmRenderHistory();
  return true;
}
function tmClearMessages(){ window._tmMessages=[]; tmRenderHistory(); }

async function runTestModel() {
  const model = document.getElementById('tmModel').value;
  const apiKey = document.getElementById('tmApiKey').value;
  const mode = tmCurrentMode();
  if (!model) { toast('请选择模型', 'error'); return; }
  if (!apiKey) { toast('请选择 API Key', 'error'); return; }
  if (mode !== 'chat') {
    await runMediaTestModel(mode, model, apiKey);
    return;
  }
  const prompt = document.getElementById('tmPrompt')?.value || '';
  const file = document.getElementById('tmFile')?.files?.[0];
  if (prompt.trim() || file) tmAddMessage();
  if ((window._tmMessages||[]).filter(m=>!m.status).length===0) { toast('请先输入消息', 'error'); return; }
  const body = tmBuildRequestBody();
  window._tmLastRequest = {apiKey, body};
  await tmSendStreamRequest(apiKey, body);
}

async function runMediaTestModel(mode, model, apiKey) {
  const prompt = document.getElementById('tmPrompt')?.value || '';
  if (!prompt.trim()) { toast('请输入提示词', 'error'); return; }
  const body = {
    model,
    prompt,
    size: document.getElementById('tmMediaSize')?.value || (mode === 'video' ? '1280x720' : '1024x1024'),
    n: parseInt(document.getElementById('tmMediaN')?.value) || 1,
    response_format: document.getElementById('tmMediaFormat')?.value || 'url',
  };
  if (mode === 'video') body.seconds = parseInt(document.getElementById('tmVideoSeconds')?.value) || 8;
  window._tmMessages.push({role:'user', content:prompt});
  const pending = {role:'assistant',content:'',status:'pending',statusText:'等待提交...',raw:'',meta:''};
  window._tmMessages.push(pending);
  tmRenderHistory();
  const endpoint = mode === 'video' ? '/v1/videos/generations' : '/v1/images/generations';
  window._tmLastRequest = {apiKey, body, mode};
  try {
    const r = await fetch(endpoint, {method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+apiKey},body:JSON.stringify(body)});
    pending.status = 'submitted';
    pending.statusText = '已提交';
    const text = await r.text();
    pending.raw = text;
    if (!r.ok) throw new Error(text || r.statusText);
    let data;
    try { data = JSON.parse(text); } catch { data = text; }
    pending.status = 'done';
    pending.statusText = '完成';
    const items = Array.isArray(data?.data) ? data.data : [];
    pending.content = items.length ? items.map((item, i) => item.url || item.b64_json ? `${i + 1}. ${item.url || '[b64_json]'}` : JSON.stringify(item)).join('\n') : JSON.stringify(data, null, 2);
    document.getElementById('tmPrompt').value = '';
    tmRenderHistory();
  } catch(e) {
    pending.status='error';
    pending.statusText='请求失败';
    pending.content='测试失败: ' + e.message;
    pending.canRetry=true;
    tmRenderHistory();
  }
}

async function tmRetryLastRequest(){
  const req = window._tmLastRequest;
  if (!req) { toast('没有可重试的请求', 'error'); return; }
  if (req.mode && req.mode !== 'chat') {
    await runMediaTestModel(req.mode, req.body.model, req.apiKey);
    return;
  }
  await tmSendStreamRequest(req.apiKey, req.body);
}

function tmUsageMeta(usage){
  if(!usage) return '';
  const inTok = usage.prompt_tokens ?? usage.input_tokens ?? 0;
  const outTok = usage.completion_tokens ?? usage.output_tokens ?? 0;
  const cached = usage.cached_tokens ?? usage.cache_read_input_tokens ?? usage.prompt_cache_hit_tokens ?? usage.cache_read_tokens ?? 0;
  const write = usage.cache_creation_tokens ?? usage.cache_creation_input_tokens ?? usage.prompt_cache_miss_tokens ?? usage.cache_write_tokens ?? 0;
  const thinking = usage.thinking_tokens ?? usage.reasoning_tokens ?? usage.reasoning_output_tokens ?? usage.output_tokens_details?.reasoning_tokens ?? usage.completion_tokens_details?.reasoning_tokens ?? 0;
  const total = usage.total_tokens ?? (inTok + outTok);
  const parts = [`总 ${total}`, `入 ${inTok}`, `出 ${outTok}`];
  if(cached) parts.push(`缓存读 ${cached}`);
  if(write) parts.push(`缓存写 ${write}`);
  if(thinking) parts.push(`思考 ${thinking}`);
  return `Token：${parts.join(' / ')}`;
}

function tmExtractStreamDelta(data){
  const choice=data?.choices?.[0]||{};
  const delta=choice.delta||{};
  if(typeof delta.content==='string') return delta.content;
  if(Array.isArray(delta.content)) return delta.content.map(x=>typeof x==='string'?x:(x.text||'')).join('');
  if(typeof choice.text==='string') return choice.text;
  if(data?.type==='content_block_delta' && data.delta?.text) return data.delta.text;
  if(data?.type==='content_block_start' && data.content_block?.text) return data.content_block.text;
  if(data?.delta?.text) return data.delta.text;
  if(data?.message?.content && typeof data.message.content==='string') return data.message.content;
  return '';
}

function tmExtractUsage(data){
  return data?.usage || data?.message?.usage || data?.response?.usage || null;
}

async function tmSendStreamRequest(apiKey, body){
  const pending = {role:'assistant',content:'',status:'pending',statusText:'等待提交...',raw:'',meta:''};
  window._tmMessages.push(pending);
  tmRenderHistory();
  try {
    const r = await fetch('/v1/chat/completions', {method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+apiKey},body:JSON.stringify(body)});
    pending.status='submitted';
    pending.statusText='已提交';
    tmRenderHistory();
    if (!r.ok) throw new Error(await r.text() || r.statusText);
    if (!r.body) throw new Error('浏览器未返回可读取的流');
    const reader = r.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let usage = null;
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream:true});
      const parts = buffer.split(/\r?\n/);
      buffer = parts.pop() || '';
      for (const line of parts) tmHandleStreamLine(line, pending, u => { usage = u; });
      pending.meta = tmUsageMeta(usage);
      tmRenderHistory();
    }
    if (buffer.trim()) tmHandleStreamLine(buffer, pending, u => { usage = u; });
    pending.status='done';
    pending.statusText='完成';
    pending.meta = tmUsageMeta(usage);
    if(!pending.content.trim() && pending.raw.trim()) pending.content='[无文本输出，请查看上游原始返回]';
    tmRenderHistory();
  } catch(e) {
    pending.status='error';
    pending.statusText='请求失败';
    pending.content='测试失败: ' + e.message;
    pending.canRetry=true;
    tmRenderHistory();
  }
}

function tmHandleStreamLine(line, pending, setUsage){
  const rawLine = line.trimEnd();
  if(!rawLine.trim()) return;
  pending.raw += rawLine + '\n';
  let payload = rawLine;
  if(payload.startsWith('data:')) payload = payload.slice(5).trim();
  else return;
  if(payload === '[DONE]') return;
  try {
    const data = JSON.parse(payload);
    const delta = tmExtractStreamDelta(data);
    if(delta) {
      pending.status='streaming';
      pending.statusText='输出中';
      pending.content += delta;
    }
    const usage = tmExtractUsage(data);
    if(usage) setUsage(usage);
  } catch(e) {
    pending.status='streaming';
    pending.statusText='输出中';
  }
}

async function renderUsageGuidePage() {
  let models = [];
  try {
    const res = await api('/v1/models');
    models = (res.data || []).map(m => m.id).filter(Boolean).sort();
  } catch(e) {
    toast('可用模型加载失败: ' + e.message, 'error');
  }
  const chatBody = {
    model: models[0] || 'your-model',
    messages: [{role: 'user', content: '你好，请介绍一下你自己'}],
    stream: false,
    temperature: 0.7,
    max_tokens: 1024
  };
  const anthropicBody = {
    model: models[0] || 'your-model',
    max_tokens: 1024,
    messages: [{role: 'user', content: '你好，请介绍一下你自己'}],
    stream: false
  };
  const curlChat = `curl -X POST ${location.origin}/v1/chat/completions \\\n  -H "Authorization: Bearer YOUR_API_KEY" \\\n  -H "Content-Type: application/json" \\\n  -d '${JSON.stringify(chatBody, null, 2)}'`;
  const curlAnthropic = `curl -X POST ${location.origin}/v1/messages \\\n  -H "x-api-key: YOUR_API_KEY" \\\n  -H "anthropic-version: 2023-06-01" \\\n  -H "Content-Type: application/json" \\\n  -d '${JSON.stringify(anthropicBody, null, 2)}'`;
  const endpointRows = [
    ['/v1/chat/completions', 'POST', 'OpenAI Chat Completions 兼容接口，支持非流式和流式。'],
    ['/v1/messages', 'POST', 'Anthropic Messages 兼容接口，支持 x-api-key 鉴权。'],
    ['/v1/models', 'GET', '获取当前可用模型列表。'],
  ].map(([path, method, desc]) => `<tr style="border-bottom:1px solid var(--border)"><td style="padding:10px;font-family:var(--fontM)">${path}</td><td style="padding:10px"><span class="tag on">${method}</span></td><td style="padding:10px">${desc}</td></tr>`).join('');
  const modelTags = models.slice(0, 160).map(m => `<span class="model-tag">${esc(m)}</span>`).join('') || '<span style="color:var(--text2)">暂无可用模型</span>';
  document.getElementById('content').innerHTML = `
    <div class="card"><div class="card-header"><h3>接口列表</h3><span class="meta">鉴权使用占位 API Key，不展示真实密钥</span></div><div class="card-body" style="padding:0;overflow-x:auto">
      <table style="width:100%;border-collapse:collapse;font-size:13px"><thead><tr style="background:var(--bg3);color:var(--text2)"><th style="padding:10px">接口</th><th style="padding:10px;width:100px">方法</th><th style="padding:10px">说明</th></tr></thead><tbody>${endpointRows}</tbody></table>
    </div></div>
    <div class="card"><div class="card-header"><h3>OpenAI Chat Completions</h3></div><div class="card-body">
      <div class="form-row">
        <div class="form-group"><label>鉴权</label><div class="form-hint">Header: <code>Authorization: Bearer YOUR_API_KEY</code></div></div>
        <div class="form-group"><label>核心入参</label><div class="form-hint"><code>model</code>、<code>messages</code>、<code>stream</code>、<code>temperature</code>、<code>max_tokens</code>、<code>tools</code></div></div>
      </div>
      <pre style="background:var(--bg);border:1px solid var(--border);border-radius:var(--radius);padding:12px;white-space:pre-wrap;font-size:12px;overflow:auto">${esc(curlChat)}</pre>
    </div></div>
    <div class="card"><div class="card-header"><h3>Anthropic Messages</h3></div><div class="card-body">
      <div class="form-row">
        <div class="form-group"><label>鉴权</label><div class="form-hint">Header: <code>x-api-key: YOUR_API_KEY</code></div></div>
        <div class="form-group"><label>核心入参</label><div class="form-hint"><code>model</code>、<code>messages</code>、<code>max_tokens</code>、<code>stream</code>、<code>system</code>、<code>tools</code></div></div>
      </div>
      <pre style="background:var(--bg);border:1px solid var(--border);border-radius:var(--radius);padding:12px;white-space:pre-wrap;font-size:12px;overflow:auto">${esc(curlAnthropic)}</pre>
    </div></div>
    <div class="card"><div class="card-header"><h3>可用模型</h3><span class="meta">共 ${models.length} 个</span></div><div class="card-body"><div class="tag-row">${modelTags}</div>${models.length > 160 ? `<div class="form-hint" style="margin-top:10px">仅展示前 160 个模型，可通过 /v1/models 获取完整列表。</div>` : ''}</div></div>`;
}

// ==================== 初始化 ====================
(async () => {
  let token = getStoredToken();

  // 本地没 token → 问其他已登录的 tab 要
  if (!token) {
    const peer = await _requestTokenFromPeers();
    if (peer && peer.token) {
      token = peer.token;
      S.token = token;
      _persistToken(token, peer.remember);
    }
  }

  if (token) {
    S.token = token;
    try {
      const r = await fetch('/admin/check-auth', {headers:{'Authorization':'Bearer '+token}});
      if (!r.ok) throw new Error('会话过期');
      await enterApp(pathToPage());
    } catch(e) {
      clearLoginState();
    }
  }
})();

