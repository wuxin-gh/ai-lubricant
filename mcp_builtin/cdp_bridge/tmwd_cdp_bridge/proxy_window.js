// proxy_window.js — 出网代理的独立配置窗口。
// 两个视图互斥切换：列表页（listView）↔ 编辑页（editView）。编辑/新增/导入都进
// editView，保存/取消/删除按钮放在顶部操作栏；分流规则在一个独立滚动区里，搜索框
// 与「+ 添加规则」都在滚动区上方。

const TYPE_LABELS = { direct: '直连', system: '系统代理', fixed: '固定代理', pac: 'PAC 脚本', auto: '自动切换' };
const PROFILE_ICON = {
  direct: { ic: '⊘', color: '#6b7280' },
  system: { ic: '🖥', color: '#0ea5e9' },
  fixed: { ic: '🌐', color: '#337ab7' },
  pac: { ic: '📄', color: '#a855f7' },
  auto: { ic: '🔀', color: '#f59e0b' },
};
const COND_LABELS = [
  ['hostWildcard', '域名通配'],
  ['hostRegex', '域名正则'],
  ['urlWildcard', 'URL 通配'],
  ['urlRegex', 'URL 正则'],
  ['keyword', '关键字'],
];
const LEVEL_HINT = {
  controlled_by_other_extensions: '其它代理扩展占用',
  controlled_by_system: '系统代理占用',
};

let _proxyProfiles = [];
let _proxyTimer = null;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
function fieldEl(labelText, node, help) {
  const f = el('div', 'pf');
  f.appendChild(el('label', null, labelText));
  f.appendChild(node);
  if (help) f.appendChild(el('div', 'help', help));
  return f;
}
function makeSelect(options, value) {
  const s = el('select');
  for (const [v, t] of options) {
    const o = el('option', null, t);
    o.value = v;
    s.appendChild(o);
  }
  s.value = value;
  return s;
}
function targetOptions(selfId) {
  return _proxyProfiles
    .filter(q => q.id !== selfId)
    .map(q => [q.id, `${q.name || q.id}（${TYPE_LABELS[q.type] || q.type}）`]);
}

let _toastTimer = null;
function toast(msg, ms = 2600) {
  const t = document.getElementById('proxyToast');
  if (!t) return;
  t.textContent = msg;
  t.classList.add('on');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => t.classList.remove('on'), ms);
}

function proxyProfileSummary(p) {
  if (p.type === 'fixed') {
    // fixed 缺 host/port = 断链：profileDirective 会把不完整的 fixed 编成 DIRECT，
    // 规则/应用全链看起来正常、实际静默直连。列表里红字标出来，别让用户猜。
    if (!p.fixed?.host || !p.fixed?.port) return '⚠ 未配置代理地址（命中它会静默直连）';
    return `${p.fixed?.scheme || 'http'}://${p.fixed?.host || ''}:${p.fixed?.port || ''}`;
  }
  if (p.type === 'auto') {
    // auto 规则/默认目标指向不完整 fixed 同样是静默直连断链，数出来提示。
    const dead = (p.auto?.rules || []).filter(r => {
      if (!r.profileId) return false;
      const t = _proxyProfiles.find(q => q.id === r.profileId);
      return t && t.type === 'fixed' && (!t.fixed?.host || !t.fixed?.port);
    }).length;
    const defDead = (() => {
      if (!p.auto?.defaultProfileId) return false;
      const t = _proxyProfiles.find(q => q.id === p.auto.defaultProfileId);
      return t && t.type === 'fixed' && (!t.fixed?.host || !t.fixed?.port);
    })();
    return `自动切换（${(p.auto?.rules || []).length} 条规则）` + (dead || defDead ? ' ⚠ 有规则指向未配置地址的固定代理' : '');
  }
  if (p.type === 'pac') return p.pac?.url ? `PAC：${p.pac.url}` : 'PAC 脚本';
  return { direct: '直连', system: '系统代理' }[p.type] || p.type;
}

async function refreshProxySection() {
  const resp = await chrome.runtime.sendMessage({ cmd: 'proxy_list' }).catch(() => null);
  if (!resp || !resp.ok) return;
  _proxyProfiles = (resp.data && resp.data.profiles) || [];
  renderProxySection(resp.data || {});
}

function renderProxySection({ profiles = [], status = {} }) {
  const stateEl = document.getElementById('proxyState');
  const textEl = document.getElementById('proxyStateText');
  const whoEl = document.getElementById('proxyStateWho');
  if (status.applied) {
    stateEl.classList.add('on');
    const lease = status.leaseRemainingMs > 0
      ? ` · ${Math.ceil(status.leaseRemainingMs / 60000)} 分钟后还原`
      : '';
    textEl.textContent = `生效：${status.activeName || status.activeProfileId}（${TYPE_LABELS[status.activeType] || status.activeType}）${lease}`;
    whoEl.textContent = status.appliedBy === 'admin' ? '管理端下发' : '手动设置';
    stateEl.title = '';
  } else if (status.conflict) {
    stateEl.classList.remove('on');
    textEl.textContent = `未生效：出网代理被其它扩展/系统占用（${LEVEL_HINT[status.levelOfControl] || status.levelOfControl || '未知'}）`;
    whoEl.textContent = '请先禁用其它代理扩展';
    stateEl.title = 'chrome.proxy 同一时刻只能有一个控制者。请禁用原版 SwitchyOmega/ZeroOmega 等代理扩展后重试。';
  } else {
    stateEl.classList.remove('on');
    textEl.textContent = '未启用（跟随浏览器默认）';
    whoEl.textContent = '';
    stateEl.title = '';
  }
  // 编辑页开着时不重画列表（列表页已被编辑页顶掉）。
  if (!document.getElementById('editView').hidden) return;
  const list = document.getElementById('proxyList');
  list.replaceChildren();
  if (!profiles.length) {
    const empty = el('div', 'proxy-empty', '还没有代理配置。点「＋ 新增配置」创建，或「导入」SwitchyOmega / ZeroOmega 备份。');
    list.appendChild(empty);
    return;
  }
  for (const p of profiles) {
    const meta = PROFILE_ICON[p.type] || PROFILE_ICON.direct;
    const row = el('div', 'proxy-row' + (status.applied && status.activeProfileId === p.id ? ' active' : ''));
    const ic = el('div', 'ic', meta.ic); ic.style.color = meta.color;
    const info = el('div', 'meta');
    info.appendChild(el('div', 'u', p.name || p.id));
    info.appendChild(el('div', 'd', proxyProfileSummary(p)));
    row.appendChild(ic); row.appendChild(info);

    const acts = el('div', 'acts');
    const editBtn = el('button', null, '编辑');
    editBtn.addEventListener('click', () => openProxyEditor(p));
    acts.appendChild(editBtn);

    const active = status.applied && status.activeProfileId === p.id;
    const applyBtn = el('button', active ? 'apply busy' : 'apply', active ? '使用中' : '应用');
    applyBtn.disabled = active;
    applyBtn.addEventListener('click', async () => {
      applyBtn.disabled = true;
      const resp = await chrome.runtime.sendMessage({ cmd: 'proxy_apply', profileId: p.id, appliedBy: 'user' }).catch(() => null);
      if (resp && resp.ok === false) {
        applyBtn.disabled = false;
        alert('应用失败：' + (resp.error || '未知错误'));
        return;
      }
      await refreshProxySection();
    });
    acts.appendChild(applyBtn);
    row.appendChild(acts);
    list.appendChild(row);
  }
}

// ── 视图切换：列表页 ↔ 编辑页 ─────────────────────────────────────────────
function openEditView(title) {
  document.getElementById('listView').hidden = true;
  document.getElementById('editView').hidden = false;
  document.getElementById('editTitle').textContent = title || '';
  document.getElementById('editBody').replaceChildren();
  document.getElementById('editActions').replaceChildren();
  window.scrollTo({ top: 0 });
  return {
    body: document.getElementById('editBody'),
    actions: document.getElementById('editActions'),
  };
}

function closeEditView() {
  document.getElementById('editView').hidden = true;
  document.getElementById('listView').hidden = false;
  document.getElementById('editBody').replaceChildren();
  document.getElementById('editActions').replaceChildren();
}

function openProxyEditor(profile) {
  const isNew = !profile;
  const p = profile ? JSON.parse(JSON.stringify(profile)) : {
    id: '', name: '', type: 'fixed', scope: 'regular',
    fixed: { scheme: 'http', host: '127.0.0.1', port: 7890, bypass: [] },
    pac: { url: '', data: '' }, auto: { rules: [], defaultProfileId: '' },
  };
  const { body, actions } = openEditView(isNew ? '新增代理配置' : `编辑：${p.name || p.id}`);

  // 顶部操作栏：保存 / 取消 / 删除。
  const save = el('button', 'primary', '保存');
  const cancel = el('button', null, '取消');
  cancel.addEventListener('click', closeEditView);
  if (!isNew) {
    const del = el('button', 'danger', '删除');
    del.addEventListener('click', async () => {
      if (!confirm(`删除代理「${p.name || p.id}」？`)) return;
      await chrome.runtime.sendMessage({ cmd: 'proxy_delete', profileId: p.id });
      closeEditView(); await refreshProxySection();
    });
    actions.appendChild(del);
  }
  actions.appendChild(cancel);
  actions.appendChild(save);

  const nameIn = el('input');
  nameIn.value = p.name || '';
  nameIn.placeholder = '例如 Clash 7890';
  body.appendChild(fieldEl('名称', nameIn));

  const seg = el('div', 'type-seg');
  const typeWrap = el('div', 'pf');
  typeWrap.appendChild(el('label', null, '类型'));
  typeWrap.appendChild(seg);
  body.appendChild(typeWrap);
  let currentType = p.type;
  const typeBtns = {};
  for (const [v, t] of Object.entries(TYPE_LABELS)) {
    const b = el('button', v === currentType ? 'on' : '', t);
    b.type = 'button';
    b.addEventListener('click', () => {
      if (currentType === v) return;
      currentType = v;
      for (const [k, x] of Object.entries(typeBtns)) x.classList.toggle('on', k === v);
      renderBody();
    });
    typeBtns[v] = b;
    seg.appendChild(b);
  }

  const bodyHost = el('div');
  body.appendChild(bodyHost);
  let collect = () => ({ ...p, type: currentType, name: nameIn.value.trim() });

  function renderBody() {
    bodyHost.replaceChildren();
    const t = currentType;
    if (t === 'fixed') {
      const scheme = makeSelect([['http', 'HTTP'], ['https', 'HTTPS'], ['socks4', 'SOCKS4'], ['socks5', 'SOCKS5']], p.fixed?.scheme || 'http');
      const port = el('input'); port.type = 'number'; port.value = p.fixed?.port || ''; port.placeholder = '7890'; port.min = '1'; port.max = '65535';
      const host = el('input'); host.value = p.fixed?.host || ''; host.placeholder = '127.0.0.1';
      const bypass = el('input'); bypass.value = (p.fixed?.bypass || []).join(', '); bypass.placeholder = '*.internal, 10.0.0.0/8';
      const row = el('div', 'pf-3');
      row.appendChild(fieldEl('协议', scheme));
      row.appendChild(fieldEl('端口', port));
      bodyHost.appendChild(fieldEl('主机地址', host));
      bodyHost.appendChild(row);
      bodyHost.appendChild(fieldEl('绕过列表（bypass）', bypass, '逗号分隔；本地地址与桥接域名已自动直连，无需重复填写。'));
      collect = () => ({
        ...p, type: 'fixed', name: nameIn.value.trim(),
        fixed: {
          scheme: scheme.value, host: host.value.trim(), port: Number(port.value) || 0,
          bypass: bypass.value.split(',').map(s => s.trim()).filter(Boolean),
        },
      });
    } else if (t === 'pac') {
      const url = el('input'); url.value = p.pac?.url || ''; url.placeholder = 'https://example.com/proxy.pac';
      const data = el('textarea'); data.value = p.pac?.data || ''; data.placeholder = 'function FindProxyForURL(url, host) { ... }';
      bodyHost.appendChild(fieldEl('PAC 地址', url, '填 URL 或下面直接写脚本，二选一。'));
      bodyHost.appendChild(fieldEl('PAC 脚本内容', data));
      collect = () => ({ ...p, type: 'pac', name: nameIn.value.trim(), pac: { url: url.value.trim(), data: data.value } });
    } else if (t === 'auto') {
      const rules = (p.auto?.rules || []).map(r => ({ ...r }));
      const targets = targetOptions(p.id);
      const rulesBox = el('div', 'rule-list');

      // 顶部工具行：搜索 + 计数 + 添加（都在滚动区上方）。
      const toolbar = el('div', 'rules-toolbar');
      const searchIn = el('input', 'rule-search-input');
      searchIn.type = 'search';
      searchIn.placeholder = '搜索规则：域名 / 类型 / 目标…';
      const searchCount = el('span', 'rule-search-count');
      const addRule = el('button', 'rule-add', '+ 添加规则');
      addRule.type = 'button';
      toolbar.appendChild(searchIn); toolbar.appendChild(searchCount); toolbar.appendChild(addRule);

      function renderRules() {
        const kw = searchIn.value.trim().toLowerCase();
        const targetOf = (id) => {
          if (!id) return '直连';
          const t = targets.find(([tid]) => tid === id);
          return t ? t[1] : '直连';
        };
        const match = (r) => !kw
          || (r.condition?.pattern || '').toLowerCase().includes(kw)
          || (r.condition?.type || '').toLowerCase().includes(kw)
          || (TYPE_LABELS[r.condition?.type] || '').toLowerCase().includes(kw)
          || targetOf(r.profileId).toLowerCase().includes(kw);
        const shown = rules.map((r, i) => [r, i]).filter(([r]) => match(r));
        searchCount.textContent = kw ? `${shown.length} / ${rules.length} 条` : (rules.length ? `${rules.length} 条` : '');
        rulesBox.replaceChildren();
        if (!rules.length) {
          rulesBox.appendChild(el('div', 'rule-empty', '还没有规则。命中以下规则的请求走指定代理，其余走默认。'));
          return;
        }
        if (!shown.length) {
          rulesBox.appendChild(el('div', 'rule-empty', `没有匹配「${searchIn.value.trim()}」的规则。`));
          return;
        }
        for (const [r, idx] of shown) {
          const row = el('div', 'rule-row');
          row.appendChild(el('span', 'idx', String(idx + 1)));
          const ctype = makeSelect(COND_LABELS, r.condition?.type || 'hostWildcard');
          ctype.className = 'rtype';
          const pat = el('input', 'rpat'); pat.value = r.condition?.pattern || ''; pat.placeholder = '*.example.com';
          row.appendChild(ctype); row.appendChild(pat);
          row.appendChild(el('span', 'rarrow', '→'));
          const tgt = makeSelect([['', '直连（DIRECT）'], ...targets], r.profileId || '');
          tgt.className = 'rtgt';
          const del = el('button', 'rc-del', '×'); del.type = 'button'; del.title = '删除此规则';
          row.appendChild(tgt); row.appendChild(del);
          // 裸 TLD 通配提示：「*.google」这类 *.<单段> 的域名通配只匹配以 .google
          // 结尾的主机（及裸 google）——google.com / accounts.google.com 都不命中，
          // 会整站回落默认直连。命中主域+子域请写 *.google.com（引擎补了裸域等值）。
          // 挂在行下方常显，输入命中即出，无需等保存。
          const wrap = el('div', 'rule-row-wrap');
          wrap.appendChild(row);
          const hint = el('div', 'rule-warn');
          hint.hidden = true;
          wrap.appendChild(hint);
          const syncHint = () => {
            const t = ctype.value, p = pat.value.trim();
            const bad = t === 'hostWildcard' && /^\*\.[^.]+$/.test(p);
            // 目标 fixed 缺 host/port 时，命中该规则会回退直连（profileDirective 语义）
            // ——静默断链最难查，选中即提示，别等用户以为规则没生效。
            const id = tgt.value;
            const tq = id ? _proxyProfiles.find(x => x.id === id) : null;
            const dead = tq && tq.type === 'fixed' && (!tq.fixed?.host || !tq.fixed?.port) ? (tq.name || tq.id) : null;
            if (bad) {
              hint.textContent = `「${p}」只匹配以 ${p.slice(1)} 结尾的主机；要匹配 ${p.slice(2)}.com 及其子域请写「${p}.com」`;
            } else if (dead) {
              hint.textContent = `目标「${dead}」还没填代理地址（host/port），这条命中后会回退直连。先去编辑该固定代理。`;
            }
            hint.hidden = !bad && !dead;
          };
          ctype.addEventListener('change', () => { r.condition.type = ctype.value; syncHint(); });
          pat.addEventListener('input', () => { r.condition.pattern = pat.value; syncHint(); });
          tgt.addEventListener('change', () => { r.profileId = tgt.value; syncHint(); });
          del.addEventListener('click', () => {
            rules.splice(idx, 1);
            renderRules();
          });
          syncHint();
          rulesBox.appendChild(wrap);
        }
      }
      searchIn.addEventListener('input', renderRules);
      renderRules();

      const rulesSection = el('div', 'pf');
      rulesSection.appendChild(el('label', null, '分流规则'));
      rulesSection.appendChild(toolbar);
      const scroll = el('div', 'rules-scroll');
      scroll.appendChild(rulesBox);
      rulesSection.appendChild(scroll);
      bodyHost.appendChild(rulesSection);

      addRule.addEventListener('click', () => {
        rules.unshift({ condition: { type: 'hostWildcard', pattern: '' }, profileId: '' });
        searchIn.value = ''; // 新增后清空搜索，确保新规则可见
        renderRules();
        scroll.scrollTop = 0; // 新规则插到最上方，把规则区滚回顶对齐
        const firstPat = rulesBox.querySelector('.rule-row .rpat'); // 聚焦新行的匹配框，直接开敲
        if (firstPat) firstPat.focus();
      });

      const defSel = makeSelect([['', '直连（DIRECT）'], ...targets], p.auto?.defaultProfileId || '');
      const defWrap = fieldEl('默认（无命中）', defSel);
      defWrap.style.marginTop = '14px';
      bodyHost.appendChild(defWrap);
      bodyHost.appendChild(el('div', 'pf-hint', '规则按顺序匹配，命中第一条即生效。目标只能是本机已有的其它配置。'));

      // 匹配测试：编辑中的规则（含未保存的改动）对给定 URL 静态推演——命中哪条、
      // 走代理还是直连。排查「设了通配为什么不生效」不再需要保存+切换+试访问。
      // 用的是编辑态 rules/默认目标，不是库里已存的定义；结果区一行给出判定。
      const testSec = el('div', 'pf');
      testSec.appendChild(el('label', null, '匹配测试'));
      const testUrl = el('input'); testUrl.placeholder = 'https://accounts.google.com/';
      const testBtn = el('button', 'rule-add', '测试');
      testBtn.type = 'button';
      const testRow = el('div', 'rules-toolbar');
      testRow.appendChild(testUrl); testRow.appendChild(testBtn);
      const testOut = el('div', 'pf-hint');
      testSec.appendChild(testRow); testSec.appendChild(testOut);
      testUrl.style.flex = '1 1 auto';
      testBtn.addEventListener('click', () => {
        const url = testUrl.value.trim();
        if (!url) { testOut.textContent = ''; return; }
        // 与真实 PAC 同语义的静态推演（proxy_match.js 三件套 + 同一套规则遍历）。
        // 输入 URL 解析失败直接报，不猜。
        const host = (() => { try { return new URL(url).hostname.replace(/^\[|\]$/g, '').toLowerCase(); } catch (_) { return ''; } })();
        if (!host) { testOut.textContent = 'URL 无法解析'; return; }
        const targetName = (id) => {
          if (!id) return '直连';
          const t = targets.find(([tid]) => tid === id);
          return t ? t[1] : '直连';
        };
        const directive = (id) => {
          if (!id) return 'DIRECT';
          const t = _proxyProfiles.find(q => q.id === id);
          if (t && t.type === 'fixed' && t.fixed && t.fixed.host && t.fixed.port) {
            return `${(t.fixed.scheme === 'socks5' ? 'SOCKS5 ' : t.fixed.scheme === 'socks4' ? 'SOCKS ' : 'PROXY ') + t.fixed.host}:${t.fixed.port}`;
          }
          // fixed 缺 host/port：profileDirective 编成 DIRECT——这条就是「规则全对
          // 却静默直连」的断链。匹配测试必须把这个真相说出来，而不是含糊地报直连。
          if (t && t.type === 'fixed') return 'DIRECT（目标固定代理未配置地址）';
          return 'DIRECT';
        };
        let verdict = null;
        const rulesNow = rules.filter(r => r.condition.pattern);
        for (let i = 0; i < rulesNow.length; i++) {
          const r = rulesNow[i];
          const ty = r.condition.type, pat = r.condition.pattern;
          let hit = false;
          if (ty === 'hostWildcard') hit = proxyHostWild(host, pat);
          else if (ty === 'urlWildcard') hit = proxyShExpMatch(url, pat);
          else if (ty === 'keyword') hit = pat !== '' && url.indexOf(pat) >= 0;
          else if (ty === 'hostRegex') hit = proxySafeReTest(pat, host);
          else if (ty === 'urlRegex') hit = proxySafeReTest(pat, url);
          if (hit) { verdict = { i, ty, pat, dir: directive(r.profileId), tgt: targetName(r.profileId) }; break; }
        }
        if (!verdict) verdict = { i: -1, dir: directive(defSel.value), tgt: targetName(defSel.value) };
        const where = verdict.i >= 0 ? `第 ${verdict.i + 1} 条规则（${COND_LABELS.find(([k]) => k === verdict.ty)?.[1] || verdict.ty}「${verdict.pat}」）` : '默认（无命中）';
        const proxyHit = verdict.dir !== 'DIRECT';
        testOut.textContent = `主机 ${host} → ${where} → ${proxyHit ? '走代理 ' + verdict.dir : '直连'}${verdict.tgt ? '（' + verdict.tgt + '）' : ''}`;
        testOut.style.color = proxyHit ? '#168456' : '#b45309';
      });
      bodyHost.appendChild(testSec);
      const onTestKey = (e) => { if (e.key === 'Enter') testBtn.click(); };
      testUrl.addEventListener('keydown', onTestKey);

      collect = () => ({
        ...p, type: 'auto', name: nameIn.value.trim(),
        auto: { rules: rules.filter(r => r.condition.pattern), defaultProfileId: defSel.value },
      });
    } else {
      const note = el('div', 'pf-hint', t === 'direct' ? '直连：不使用任何代理，所有请求直接出网。' : '系统代理：跟随操作系统的代理设置。');
      bodyHost.appendChild(note);
      collect = () => ({ ...p, type: t, name: nameIn.value.trim() });
    }
  }
  renderBody();

  save.addEventListener('click', async () => {
    const prof = collect();
    if (!prof.name) { alert('请填写名称'); nameIn.focus(); return; }
    if (!prof.id) prof.id = 'pp_' + Math.random().toString(36).slice(2, 10);
    save.disabled = true;
    const resp = await chrome.runtime.sendMessage({ cmd: 'proxy_save', profile: prof });
    save.disabled = false;
    if (resp && resp.ok) {
      // 改的是当前生效的 Profile：已就地重放 PAC，提示「已生效」而不是让用户
      // 以为还得再点一次切换。
      toast(resp.reapplied ? '已保存并生效' : '已保存');
      closeEditView(); await refreshProxySection();
    }
    else alert('保存失败：' + ((resp && resp.error) || '未知错误'));
  });
}

// ── 两步导入向导（进编辑页，不弹框）───────────────────────────────────────
async function openImportWizard(candidates) {
  if (!candidates) {
    const { body, actions } = openEditView('导入代理配置');
    body.appendChild(el('div', 'pf-hint', '选择从哪里导入。导入只会新增/覆盖同名配置，不会影响当前生效的代理。'));
    const fileInput = document.getElementById('proxyImportFile');

    const rowLocal = el('div', 'imp-src');
    rowLocal.appendChild(el('div', 'ic', '📄'));
    const lm = el('div', 'meta');
    lm.appendChild(el('div', 'u', '本地文件'));
    lm.appendChild(el('div', 'd', 'SwitchyOmega / ZeroOmega 备份（.bak）或导出的 JSON'));
    rowLocal.appendChild(lm);
    rowLocal.appendChild(el('div', 'chev', '›'));
    rowLocal.addEventListener('click', () => { closeEditView(); fileInput.click(); });
    body.appendChild(rowLocal);

    const rowBrowser = el('div', 'imp-src');
    rowBrowser.appendChild(el('div', 'ic', '🌐'));
    const bm = el('div', 'meta');
    bm.appendChild(el('div', 'u', '另一个浏览器'));
    bm.appendChild(el('div', 'd', '从你名下的其它 CDP 浏览器导入配置'));
    rowBrowser.appendChild(bm);
    rowBrowser.appendChild(el('div', 'chev', '›'));
    rowBrowser.addEventListener('click', async () => {
      rowBrowser.style.opacity = '.6';
      const resp = await chrome.runtime.sendMessage({ cmd: 'proxy_fetch_sources' }).catch(() => null);
      rowBrowser.style.opacity = '';
      const browsers = (resp && resp.ok && resp.data.browsers) || [];
      const others = browsers.filter(b => !b.self && (b.profiles || []).length);
      if (!others.length) {
        alert(resp && resp.ok ? '没有其它浏览器可导入（需先在管理端给本浏览器连上同账号的另一台 CDP 浏览器）。' : ('加载失败：' + ((resp && resp.error) || '未知错误')));
        return;
      }
      openImportWizardSourcePicker(others);
    });
    body.appendChild(rowBrowser);

    const cancel = el('button', null, '取消');
    cancel.addEventListener('click', closeEditView);
    actions.appendChild(cancel);
    return;
  }

  const { body, actions } = openEditView('选择要导入的配置');
  if (!candidates.length) {
    body.appendChild(el('div', 'rule-empty', '没有可导入的配置。'));
    const close = el('button', null, '关闭');
    close.addEventListener('click', closeEditView);
    actions.appendChild(close);
    return;
  }

  const chosen = new Set(candidates.map(c => c.id));
  const toolbar = el('div');
  toolbar.style.cssText = 'display:flex;align-items:center;gap:10px;margin-bottom:12px;font-size:13px;color:#6b7280;';
  const countLabel = el('span');
  const upd = () => { countLabel.textContent = `已选 ${chosen.size} / ${candidates.length} 项`; };
  toolbar.appendChild(countLabel);
  const selAll = el('button', null, '全选');
  selAll.style.cssText = 'height:30px;padding:0 12px;font-size:12px;background:#eef1f5;border-radius:7px;margin-left:auto;border:none;cursor:pointer;';
  selAll.addEventListener('click', () => {
    chosen.clear(); for (const c of candidates) chosen.add(c.id);
    for (const cb of list.querySelectorAll('input')) cb.checked = true;
    for (const it of list.querySelectorAll('.imp-item')) it.classList.add('on');
    upd();
  });
  toolbar.appendChild(selAll);
  body.appendChild(toolbar);

  const list = el('div', 'rule-list');
  for (const c of candidates) {
    const item = el('label', 'imp-item on');
    const cb = el('input'); cb.type = 'checkbox'; cb.checked = true;
    const meta = el('div', 'meta');
    meta.appendChild(el('div', 'u', c.name || c.id));
    meta.appendChild(el('div', 'd', proxyProfileSummary(c)));
    const badge = el('span', 'imp-badge ' + c.type, TYPE_LABELS[c.type] || c.type);
    item.appendChild(cb); item.appendChild(meta); item.appendChild(badge);
    cb.addEventListener('change', () => {
      cb.checked ? chosen.add(c.id) : chosen.delete(c.id);
      item.classList.toggle('on', cb.checked);
      upd();
    });
    list.appendChild(item);
  }
  body.appendChild(list);
  upd();

  const cancel = el('button', null, '取消');
  cancel.addEventListener('click', closeEditView);
  const doImport = el('button', 'primary', `导入选中（${candidates.length}）`);
  doImport.addEventListener('click', async () => {
    const picked = candidates.filter(c => chosen.has(c.id));
    if (!picked.length) { alert('请至少勾选一条'); return; }
    doImport.disabled = true; doImport.textContent = '导入中…';
    const resp = await chrome.runtime.sendMessage({ cmd: 'proxy_import_apply', profiles: picked });
    doImport.disabled = false;
    if (resp && resp.ok) {
      const d = resp.data;
      closeEditView();
      await refreshProxySection();
      toast(`导入完成：新增 ${d.added} 条，更新 ${d.updated} 条`);
    } else {
      doImport.textContent = '导入选中';
      alert('导入失败：' + ((resp && resp.error) || '未知错误'));
    }
  });
  actions.appendChild(cancel);
  actions.appendChild(doImport);
}

function openImportWizardSourcePicker(browsers) {
  const { body, actions } = openEditView('选择来源浏览器');
  const list = el('div', 'rule-list');
  for (const b of browsers) {
    const item = el('div', 'imp-src');
    item.appendChild(el('div', 'ic', '💻'));
    const meta = el('div', 'meta');
    meta.appendChild(el('div', 'u', b.name || b.client_id));
    meta.appendChild(el('div', 'd', `${(b.profiles || []).length} 条配置`));
    item.appendChild(meta);
    item.appendChild(el('div', 'chev', '›'));
    item.addEventListener('click', () => openImportWizard(b.profiles || []));
    list.appendChild(item);
  }
  body.appendChild(list);
  const back = el('button', null, '返回');
  back.addEventListener('click', () => openImportWizard(null));
  actions.appendChild(back);
}

// ── 入口 ────────────────────────────────────────────────────────────────
function init() {
  document.getElementById('proxyRestore').addEventListener('click', async () => {
    const resp = await chrome.runtime.sendMessage({ cmd: 'proxy_restore' });
    if (resp && resp.ok === false) { toast('还原失败：' + (resp.error || '未知错误')); return; }
    await refreshProxySection();
  });
  document.getElementById('proxyNewBtn').addEventListener('click', () => openProxyEditor(null));
  document.getElementById('proxyImportBtn').addEventListener('click', () => openImportWizard(null));
  const fileInput = document.getElementById('proxyImportFile');
  fileInput.addEventListener('change', async () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      let data;
      try { data = JSON.parse(text); }
      catch (_) { alert('不是有效的配置备份：请选择 SwitchyOmega / ZeroOmega 的 OmegaOptions.bak，或导出的 JSON。'); return; }
      const parseResp = await chrome.runtime.sendMessage({ cmd: 'proxy_import_parse', kind: 'file', data });
      if (!parseResp || !parseResp.ok) { alert('解析失败：' + ((parseResp && parseResp.error) || '未知错误')); return; }
      await openImportWizard(parseResp.data.candidates);
    } catch (e) {
      alert('导入失败：' + (e.message || e));
    } finally {
      fileInput.value = '';
    }
  });
  refreshProxySection();
  _proxyTimer = setInterval(refreshProxySection, 1500);
  window.addEventListener('unload', () => clearInterval(_proxyTimer), { once: true });
}

document.addEventListener('DOMContentLoaded', init);