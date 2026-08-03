;(function(){ if (/streamlit/i.test(document.title)) return;

// Remove meta CSP tags
document.querySelectorAll('meta[http-equiv="Content-Security-Policy"]').forEach(e => e.remove());

// Indicator badge at bottom-right (userscript style)
(function(){
  if(window.self!==window.top)return;
  if(document.getElementById('ljq-ind'))return;
  const d=document.createElement('div');
  d.id='ljq-ind';
  d.setAttribute('role','button');
  d.setAttribute('aria-label','CDP Bridge 正在检查连接状态');
  d.title='CDP Bridge 正在检查连接状态';
  d.dataset.state='authenticating';
  d.innerHTML='<span class="ljq-ind-dot"></span><span class="ljq-ind-text">CDP Bridge</span><span class="ljq-ind-status">正在连接</span>';
  const style=document.createElement('style');
  style.textContent=`
    #ljq-ind{position:fixed;right:14px;bottom:14px;display:inline-flex;align-items:center;gap:7px;height:28px;padding:0 11px;border:1px solid rgba(18,24,38,.10);border-radius:999px;background:rgba(255,255,255,.92);color:#182033;font:500 12px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;letter-spacing:0;box-shadow:0 6px 18px rgba(18,24,38,.12);z-index:2147483647;cursor:grab;user-select:none;opacity:.82;backdrop-filter:saturate(140%) blur(10px);-webkit-backdrop-filter:saturate(140%) blur(10px);transition:opacity .16s ease, transform .16s ease, box-shadow .16s ease, border-color .16s ease;}
    #ljq-ind:hover{opacity:1;transform:translateY(-1px);border-color:rgba(23,122,92,.22);box-shadow:0 10px 24px rgba(18,24,38,.16);}
    #ljq-ind:active{transform:translateY(0);box-shadow:0 4px 12px rgba(18,24,38,.14);}
    #ljq-ind .ljq-ind-dot{width:7px;height:7px;border-radius:50%;background:#9aa3af;box-shadow:0 0 0 3px rgba(154,163,175,.14);flex:0 0 auto;}
    #ljq-ind[data-state="connected"] .ljq-ind-dot{background:#18a058;box-shadow:0 0 0 3px rgba(24,160,88,.14);}
    #ljq-ind[data-state="authenticating"] .ljq-ind-dot{background:#d99a18;box-shadow:0 0 0 3px rgba(217,154,24,.14);}
    #ljq-ind[data-state="disconnected"] .ljq-ind-dot,#ljq-ind[data-state="disabled"] .ljq-ind-dot,#ljq-ind[data-state="auth_error"] .ljq-ind-dot{background:#d14b4b;box-shadow:0 0 0 3px rgba(209,75,75,.12);}
    #ljq-ind[data-state="unconfigured"] .ljq-ind-dot{background:#9aa3af;box-shadow:0 0 0 3px rgba(154,163,175,.14);}
    #ljq-ind .ljq-ind-text{white-space:nowrap;}
    #ljq-ind .ljq-ind-status{margin-left:1px;padding-left:7px;border-left:1px solid rgba(18,24,38,.12);color:#697386;font-size:11px;white-space:nowrap;}
    #ljq-ind[data-state="connected"] .ljq-ind-status{color:#178454;}
    #ljq-ind[data-state="authenticating"] .ljq-ind-status{color:#a66f08;}
    #ljq-ind[data-state="disconnected"] .ljq-ind-status,#ljq-ind[data-state="disabled"] .ljq-ind-status,#ljq-ind[data-state="auth_error"] .ljq-ind-status{color:#b33f3f;}
  `;
  function setBridgeStatus(status){
    const state=status&&status.state||'disconnected';
    const labels={connected:'已监控',authenticating:'正在认证',auth_error:'认证失败',unconfigured:'未配置',disabled:'已关闭',disconnected:'未连接'};
    const label=labels[state]||labels.disconnected;
    d.dataset.state=state;
    d.title='CDP Bridge '+label;
    d.setAttribute('aria-label','CDP Bridge '+label);
    const statusEl=d.querySelector('.ljq-ind-status');
    if(statusEl)statusEl.textContent=label;
  }
  function showBridgeNotice(message,title){
    if(!document.getElementById('tmwd-bridge-notice-style')){
      const s=document.createElement('style');
      s.id='tmwd-bridge-notice-style';
      s.textContent=`
        .tmwd-bridge-notice{position:fixed;right:14px;bottom:52px;z-index:2147483647;width:min(360px,calc(100vw - 28px));display:grid;grid-template-columns:26px 1fr;gap:10px;align-items:start;padding:12px 13px;border:1px solid rgba(18,24,38,.10);border-radius:12px;background:rgba(255,255,255,.95);color:#182033;box-shadow:0 10px 28px rgba(18,24,38,.14);font:400 13px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;letter-spacing:0;opacity:0;transform:translateY(6px);transition:opacity .18s ease,transform .18s ease;backdrop-filter:saturate(140%) blur(10px);-webkit-backdrop-filter:saturate(140%) blur(10px);}
        .tmwd-bridge-notice.is-visible{opacity:1;transform:translateY(0);}
        .tmwd-bridge-notice-icon{width:26px;height:26px;border-radius:50%;display:grid;place-items:center;background:#eef8f3;color:#168456;font:700 13px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;}
        .tmwd-bridge-notice-title{color:#182033;font-weight:650;margin:0 0 3px;}
        .tmwd-bridge-notice-message{color:#4c566a;margin:0;max-height:96px;overflow:hidden;word-break:break-word;}
      `;
      (document.head||document.documentElement).appendChild(s);
    }
    document.querySelectorAll('.tmwd-bridge-notice').forEach(n=>n.remove());
    const n=document.createElement('div');
    n.className='tmwd-bridge-notice';
    n.innerHTML='<div class="tmwd-bridge-notice-icon">i</div><div><div class="tmwd-bridge-notice-title"></div><p class="tmwd-bridge-notice-message"></p></div>';
    n.querySelector('.tmwd-bridge-notice-title').textContent=title||'CDP Bridge';
    n.querySelector('.tmwd-bridge-notice-message').textContent=message;
    (document.body||document.documentElement).appendChild(n);
    requestAnimationFrame(()=>n.classList.add('is-visible'));
    setTimeout(()=>n.classList.remove('is-visible'),3200);
    setTimeout(()=>n.remove(),3450);
  }
  // Drag support — make the badge draggable
  let _dragging=false,_hasDragged=false,_sX,_sY,_sL,_sT;
  function _start(cx,cy,e){
    _dragging=true;_hasDragged=false;
    const r=d.getBoundingClientRect();
    _sX=cx;_sY=cy;_sL=r.left;_sT=r.top;
    e.preventDefault();
  }
  function _move(cx,cy){
    if(!_dragging)return;
    const dx=cx-_sX,dy=cy-_sY;
    if(!_hasDragged&&(Math.abs(dx)>3||Math.abs(dy)>3)){
      _hasDragged=true;
      d.style.left=_sL+'px';d.style.top=_sT+'px';
      d.style.right='auto';d.style.bottom='auto';
      d.style.cursor='grabbing';d.style.transition='none';
    }
    if(_hasDragged){d.style.left=(_sL+dx)+'px';d.style.top=(_sT+dy)+'px';}
  }
  function _end(){
    if(!_dragging)return;
    _dragging=false;
    if(_hasDragged){d.style.cursor='grab';d.style.transition='';d._preventClick=true;}
  }
  d.addEventListener('mousedown',e=>{if(e.button===0)_start(e.clientX,e.clientY,e);});
  d.addEventListener('touchstart',e=>{const t=e.touches[0];_start(t.clientX,t.clientY,e);},{passive:false});
  document.addEventListener('mousemove',e=>_move(e.clientX,e.clientY));
  document.addEventListener('touchmove',e=>{const t=e.touches[0];_move(t.clientX,t.clientY);},{passive:false});
  document.addEventListener('mouseup',_end);
  document.addEventListener('touchend',_end);
  d._setBridgeStatus=setBridgeStatus;
  d._showBridgeNotice=showBridgeNotice;
  (document.head||document.documentElement).appendChild(style);
  (document.body||document.documentElement).appendChild(d);
})();

// --- 网络监听顶部通栏横幅 ---
(function(){
  if (window.self !== window.top) return; // 仅顶层框架显示
  const BANNER_ID = 'tmwd-net-capture-banner';

  function ensureBannerStyle(){
    if (document.getElementById(BANNER_ID + '-style')) return;
    const s = document.createElement('style');
    s.id = BANNER_ID + '-style';
    s.textContent = `
      #${BANNER_ID}{position:fixed;top:0;left:0;right:0;z-index:2147483647;display:flex;align-items:center;justify-content:center;gap:10px;height:34px;padding:0 14px;background:linear-gradient(90deg,#b32020,#d13333);color:#fff;font:600 13px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;letter-spacing:.2px;box-shadow:0 2px 10px rgba(179,32,32,.35);transform:translateY(-100%);transition:transform .2s ease;}
      #${BANNER_ID}.is-visible{transform:translateY(0);}
      #${BANNER_ID} .tmwd-net-dot{width:9px;height:9px;border-radius:50%;background:#fff;box-shadow:0 0 0 0 rgba(255,255,255,.7);animation:tmwd-net-pulse 1.4s infinite;flex:0 0 auto;}
      @keyframes tmwd-net-pulse{0%{box-shadow:0 0 0 0 rgba(255,255,255,.6);}70%{box-shadow:0 0 0 7px rgba(255,255,255,0);}100%{box-shadow:0 0 0 0 rgba(255,255,255,0);}}
      #${BANNER_ID} .tmwd-net-count{font-variant-numeric:tabular-nums;opacity:.92;font-weight:500;}
      #${BANNER_ID} .tmwd-net-stop{margin-left:6px;height:22px;padding:0 12px;border:1px solid rgba(255,255,255,.55);border-radius:999px;background:rgba(255,255,255,.14);color:#fff;font:600 12px/1 inherit;cursor:pointer;transition:background .15s ease,border-color .15s ease;}
      #${BANNER_ID} .tmwd-net-stop:hover{background:rgba(255,255,255,.26);border-color:#fff;}
    `;
    (document.head || document.documentElement).appendChild(s);
  }

  function showBanner(count){
    ensureBannerStyle();
    let b = document.getElementById(BANNER_ID);
    if (!b){
      b = document.createElement('div');
      b.id = BANNER_ID;
      b.setAttribute('role', 'status');
      b.innerHTML = '<span class="tmwd-net-dot"></span>'
        + '<span class="tmwd-net-label">正在监听网络请求</span>'
        + '<span class="tmwd-net-count"></span>'
        + '<button type="button" class="tmwd-net-stop">停止监听</button>';
      (document.body || document.documentElement).appendChild(b);
      b.querySelector('.tmwd-net-stop').addEventListener('click', () => {
        b.querySelector('.tmwd-net-stop').textContent = '停止中…';
        chrome.runtime.sendMessage({ cmd: 'net_stop' }).catch(() => {});
      });
    }
    b.querySelector('.tmwd-net-count').textContent = '· 已捕获 ' + (count || 0) + ' 条';
    requestAnimationFrame(() => b.classList.add('is-visible'));
  }

  function hideBanner(){
    const b = document.getElementById(BANNER_ID);
    if (!b) return;
    b.classList.remove('is-visible');
    setTimeout(() => b.remove(), 220);
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.cmd !== 'network_capture_banner') return;
    if (msg.action === 'hide') hideBanner();
    else showBanner(msg.count); // 'show' | 'update'
  });
})();

new MutationObserver(muts => {
  for (const m of muts) for (const n of m.addedNodes) {
    if (n.id === TID || (n.querySelector && n.querySelector('#' + TID))) {
      const el = n.id === TID ? n : n.querySelector('#' + TID);
      handle(el);
    }
  }
}).observe(document.documentElement, { childList: true, subtree: true });

async function handle(el) {
  try {
    const text = el.textContent.trim();
    if (!text) { el.textContent = JSON.stringify({ ok: false, error: 'empty request' }); return; }
    const req = JSON.parse(text);
    const cmd = req.cmd;
    let resp;
    if (cmd === 'cdp') {
      resp = await chrome.runtime.sendMessage({ cmd: 'cdp', method: req.method, params: req.params || {}, tabId: req.tabId });
    } else if (cmd === 'batch') {
      resp = await chrome.runtime.sendMessage({ cmd: 'batch', commands: req.commands, tabId: req.tabId });
    } else if (cmd === 'tabs') {
      resp = await chrome.runtime.sendMessage({ cmd: 'tabs', method: req.method, tabId: req.tabId });
    } else {
      resp = { ok: false, error: 'unknown cmd: ' + cmd };
    }
    el.textContent = JSON.stringify(resp);
  } catch (e) {
    el.textContent = JSON.stringify({ ok: false, error: e.message });
  }
}
})();

// --- 网页侧 Agent 对话面板 ---
(function () {
  if (window.self !== window.top) return; // 仅顶层框架挂面板

  const PANEL_ID = 'tmwd-chat-panel';
  const reqListeners = new Map(); // reqId -> callback(event)
  let statusQueryPending = false;

  function updateBridgeIndicator(status) {
    const ind = document.getElementById('ljq-ind');
    if (ind && typeof ind._setBridgeStatus === 'function') ind._setBridgeStatus(status);
  }

  function showBridgeUnavailable(status) {
    const ind = document.getElementById('ljq-ind');
    if (!ind || typeof ind._showBridgeNotice !== 'function') return;
    const errorLabels={invalid:'客户端 Token 无效',invalid_token:'客户端 Token 无效或已撤销',disabled:'客户端已停用',permission_denied:'没有连接权限',already_connected:'客户端已在其他浏览器连接',protocol_required:'服务端要求认证协议 2',revoked:'客户端授权已撤销'};
    let message;
    if(status&&status.state==='disabled') message='Bridge 已关闭，请先在扩展设置中启用';
    else if(status&&status.state==='unconfigured') message='尚未配置客户端 Token，请在扩展设置中粘贴管理端生成的 Token';
    else if(status&&status.state==='auth_error') message=errorLabels[status.error&&status.error.code]||(status.error&&status.error.message)||'客户端认证失败';
    else if(status&&status.state==='authenticating') message='Bridge 已连接，正在等待客户端认证完成';
    else message='尚未连接服务器，请检查 CDP Bridge 服务与客户端 Token';
    ind._showBridgeNotice(message, 'CDP Bridge 未连接');
  }

  function getBridgeStatus() {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage({ cmd: 'bridge_status_get' }, (resp) => {
        if (chrome.runtime.lastError || !resp || !resp.ok || !resp.data) {
          resolve({ connected: false, authenticated: false, enabled: true, state: 'disconnected', error: null });
          return;
        }
        resolve(resp.data);
      });
    });
  }

  // 接收 background 转发的对话回帧。
  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.cmd !== 'chat_frame' || !msg.data) return;
    const cb = reqListeners.get(String(msg.data.reqId));
    if (cb) cb(msg.data);
  });

  function sendChat(cmd, payload, onEvent) {
    return new Promise((resolve) => {
      const reqId = 'chat_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8);
      let settled = false;
      const done = (value) => { if (!settled) { settled = true; reqListeners.delete(reqId); resolve(value); } };
      reqListeners.set(reqId, (frame) => {
        if (frame.type === 'chat_event' && frame.event) {
          onEvent(frame.event);
          if (frame.event.type === 'done' || frame.event.type === 'error') done(frame.event);
        } else if (frame.type === 'chat_error') {
          onEvent({ type: 'error', message: frame.message || '对话出错' });
          done({ type: 'error', message: frame.message });
        } else if (frame.type === 'chat_aborted') {
          onEvent({ type: 'aborted' });
          done({ type: 'aborted' });
        } else if (frame.type === 'chat_agents') {
          done(frame.agents || []);
        } else if (frame.type === 'chat_conversations') {
          done({ conversations: frame.conversations || [] });
        } else if (frame.type === 'chat_conversation_created') {
          done({ conversation: frame.conversation || null });
        } else if (frame.type === 'chat_conversation_loaded') {
          done({ conversation: frame.conversation || null, messages: frame.messages || [] });
        }
      });
      // 不带 tabId：background 用 sender.tab.id 即当前标签页。
      chrome.runtime.sendMessage({ cmd, reqId, ...payload }, (resp) => {
        if (!resp || !resp.ok) {
          onEvent({ type: 'error', message: (resp && resp.error) || '桥接通道未连接，请检查 CDP Bridge 服务与 token' });
          done({ type: 'error', message: (resp && resp.error) || 'channel unavailable' });
        }
      });
    });
  }

  let state = {
    open: false,
    agents: [],
    selectedAgent: null,
    conversationId: '',
    sending: false,
    currentReqId: null,
    messages: [], // {role:'user'|'assistant', content, toolCalls:[{name,args,status,result}], status}
    sessions: [], // 会话列表摘要 {id,title,agent_id,updated_at}
    drawerOpen: false,
    loadingSessions: false,
  };

  // 懒加载面板 DOM（含 Shadow DOM 隔离页面样式）。
  let host, shadow, els = {};
  function ensurePanel() {
    if (host) return;
    host = document.createElement('div');
    host.id = PANEL_ID;
    host.style.cssText = 'all:initial;position:fixed;top:0;right:0;width:0;height:100vh;z-index:2147483646;';
    shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = `
      <style>
        :host, *{box-sizing:border-box}
        .wrap{position:fixed;top:0;right:0;height:100vh;width:380px;display:flex;flex-direction:column;background:#fff;border-left:1px solid rgba(18,24,38,.10);box-shadow:-12px 0 32px rgba(18,24,38,.12);transform:translateX(100%);transition:transform .22s ease;font:13px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;color:#182033;}
        .wrap.open{transform:translateX(0)}
        header{display:flex;align-items:center;gap:6px;padding:12px 14px;border-bottom:1px solid rgba(18,24,38,.08);background:#fbfcfd}
        header .title{font-weight:650;font-size:14px;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        header select{height:28px;border:1px solid rgba(18,24,38,.14);border-radius:7px;padding:0 6px;font:12px inherit;background:#fff;max-width:130px}
        .iconbtn{cursor:pointer;border:1px solid rgba(18,24,38,.14);background:#fff;border-radius:7px;height:28px;width:28px;display:grid;place-items:center;color:#5f6b7a;padding:0;font-size:15px;line-height:1}
        .iconbtn:hover{color:#182033;background:#f1f3f5}
        header .close{cursor:pointer;border:0;background:transparent;font-size:18px;color:#6b7280;padding:0 4px;line-height:1}
        header .close:hover{color:#182033}
        .body{flex:1;overflow-y:auto;padding:12px 14px;display:flex;flex-direction:column;gap:10px;background:#fff}
        .msg{max-width:88%;padding:8px 11px;border-radius:11px;font-size:13px;white-space:pre-wrap;word-break:break-word}
        .msg.user{align-self:flex-end;background:#182033;color:#fff;border-bottom-right-radius:4px}
        .msg.assistant{align-self:flex-start;background:#f1f3f5;color:#182033;border-bottom-left-radius:4px}
        .msg.tool{align-self:flex-start;background:#eef8f3;color:#168456;font-size:11px;border-radius:8px;border:1px solid rgba(22,132,86,.18)}
        .msg.system{align-self:center;background:#fff7ed;color:#9a3412;font-size:11px;border:1px solid rgba(154,52,18,.15)}
        .msg.err{align-self:center;background:#fef2f2;color:#b32020;font-size:12px;border:1px solid rgba(179,32,32,.18)}
        .empty{align-self:center;color:#9aa3af;font-size:12px;margin-top:24px;text-align:center}
        .tool-name{font-weight:600}
        .tool-args{color:#5f6b7a;font-family:ui-monospace,monospace;font-size:10px;display:block;max-height:60px;overflow:auto}
        .tool-status{font-size:10px;opacity:.7}
        footer{padding:10px 12px;border-top:1px solid rgba(18,24,38,.08);background:#fbfcfd}
        .input-row{display:flex;gap:8px;align-items:flex-end}
        textarea{flex:1;resize:none;height:60px;max-height:140px;border:1px solid rgba(18,24,38,.14);border-radius:9px;padding:8px 10px;font:13px inherit;background:#fff;color:#182033}
        button{height:34px;border:0;border-radius:9px;padding:0 14px;background:#182033;color:#fff;font:600 12px inherit;cursor:pointer}
        button:hover{background:#263047}
        button:disabled{opacity:.5;cursor:not-allowed}
        button.abort{background:#b32020}
        .hint{font-size:11px;color:#9aa3af;margin-top:6px;text-align:center}
        /* 会话抽屉 */
        .drawer{position:absolute;inset:0;background:rgba(255,255,255,.98);display:flex;flex-direction:column;transform:translateX(100%);transition:transform .2s ease;z-index:2}
        .drawer.open{transform:translateX(0)}
        .drawer header .title{flex:1}
        .drawer-list{flex:1;overflow-y:auto;padding:8px 10px;display:flex;flex-direction:column;gap:6px}
        .sess{display:flex;align-items:center;gap:8px;padding:9px 11px;border:1px solid rgba(18,24,38,.10);border-radius:9px;cursor:pointer;background:#fff}
        .sess:hover{background:#f6f7f9;border-color:rgba(18,24,38,.18)}
        .sess.active{border-color:#168456;background:#eef8f3}
        .sess-main{flex:1;min-width:0}
        .sess-title{font-size:12.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .sess-meta{font-size:10.5px;color:#9aa3af;margin-top:2px}
        .drawer-empty{align-self:center;color:#9aa3af;font-size:12px;margin-top:24px}
      </style>
      <div class="wrap" id="wrap">
        <header>
          <span class="title" id="title">网页 Agent 对话</span>
          <select id="agentSelect" title="选择绑定的 Agent"></select>
          <button class="iconbtn" id="sessions" title="会话列表">&#9776;</button>
          <button class="iconbtn" id="newChat" title="新建会话">+</button>
          <span class="close" id="close">&times;</span>
        </header>
        <div class="body" id="body"></div>
        <footer>
          <div class="input-row">
            <textarea id="input" placeholder="描述你想让 Agent 在当前页面做的事…"></textarea>
            <button id="send">发送</button>
          </div>
          <div class="hint" id="hint"></div>
        </footer>
        <div class="drawer" id="drawer">
          <header>
            <span class="title">会话列表</span>
            <button class="iconbtn" id="drawerRefresh" title="刷新">&#8635;</button>
            <span class="close" id="drawerClose">&times;</span>
          </header>
          <div class="drawer-list" id="drawerList"></div>
        </div>
      </div>`;
    (document.body || document.documentElement).appendChild(host);
    els.wrap = shadow.getElementById('wrap');
    els.title = shadow.getElementById('title');
    els.agentSelect = shadow.getElementById('agentSelect');
    els.body = shadow.getElementById('body');
    els.input = shadow.getElementById('input');
    els.send = shadow.getElementById('send');
    els.hint = shadow.getElementById('hint');
    els.drawer = shadow.getElementById('drawer');
    els.drawerList = shadow.getElementById('drawerList');
    shadow.getElementById('close').addEventListener('click', () => togglePanel(false));
    els.send.addEventListener('click', onSend);
    els.input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); onSend(); } });
    els.agentSelect.addEventListener('change', () => { state.selectedAgent = Number(els.agentSelect.value) || null; });
    shadow.getElementById('newChat').addEventListener('click', onNewSession);
    shadow.getElementById('sessions').addEventListener('click', () => toggleDrawer(true));
    shadow.getElementById('drawerClose').addEventListener('click', () => toggleDrawer(false));
    shadow.getElementById('drawerRefresh').addEventListener('click', refreshSessions);
  }

  function togglePanel(open) {
    ensurePanel();
    state.open = open !== undefined ? open : !state.open;
    els.wrap.classList.toggle('open', state.open);
    if (state.open) { refreshAgents(); setTimeout(() => els.input.focus(), 240); }
  }

  async function refreshAgents() {
    const agents = await sendChat('chat_list_agents', {}, () => {});
    state.agents = Array.isArray(agents) ? agents : [];
    els.agentSelect.innerHTML = '';
    if (!state.agents.length) {
      const opt = document.createElement('option'); opt.value = ''; opt.textContent = '无可用 Agent'; els.agentSelect.appendChild(opt);
      els.agentSelect.disabled = true;
      els.hint.textContent = '该客户端未绑定 Agent，或未开启对话权限';
      els.send.disabled = true;
      return;
    }
    els.agentSelect.disabled = false; els.send.disabled = false; els.hint.textContent = '';
    for (const a of state.agents) {
      const opt = document.createElement('option');
      opt.value = a.id; opt.textContent = a.display_name || a.name;
      els.agentSelect.appendChild(opt);
    }
    if (state.selectedAgent && state.agents.some(a => a.id === state.selectedAgent)) {
      els.agentSelect.value = String(state.selectedAgent);
    } else {
      state.selectedAgent = state.agents[0].id;
      els.agentSelect.value = String(state.selectedAgent);
    }
  }

  function renderMessages() {
    els.body.innerHTML = '';
    if (!state.messages.length) {
      const empty = document.createElement('div'); empty.className = 'empty';
      empty.textContent = '选择一个 Agent，告诉它要在当前页面做什么';
      els.body.appendChild(empty); return;
    }
    for (const m of state.messages) {
      const el = document.createElement('div'); el.className = 'msg ' + m.role;
      if (m.role === 'assistant' && m.status === 'streaming') el.classList.add('streaming');
      if (m.role === 'tool') {
        el.innerHTML = `<span class="tool-name">🔧 ${escapeHtml(m.name)}</span>` +
          `<span class="tool-args">${escapeHtml(m.args || '')}</span>` +
          `<span class="tool-status">${m.status}${m.result ? ' · ' + escapeHtml(String(m.result).slice(0, 80)) : ''}</span>`;
      } else {
        el.textContent = m.content || (m.status === 'streaming' ? '…' : '');
      }
      els.body.appendChild(el);
    }
    els.body.scrollTop = els.body.scrollHeight;
  }

  function escapeHtml(s) { return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }

  async function onSend() {
    const text = els.input.value.trim();
    if (!text || state.sending || !state.selectedAgent) return;
    state.messages.push({ role: 'user', content: text });
    const assistant = { role: 'assistant', content: '', toolCalls: [], status: 'streaming' };
    state.messages.push(assistant);
    els.input.value = ''; els.send.disabled = true;
    state.sending = true;
    renderMessages();

    const onEvent = (ev) => {
      if (ev.type === 'conversation') { state.conversationId = ev.conversation_id || state.conversationId; return; }
      if (ev.type === 'content') { assistant.content += ev.text || ''; renderMessages(); }
      else if (ev.type === 'tool_call') {
        assistant.toolCalls.push({ name: ev.name, args: typeof ev.args === 'string' ? ev.args : JSON.stringify(ev.args), status: 'running' });
        renderMessages();
      } else if (ev.type === 'tool_result') {
        const tc = assistant.toolCalls[assistant.toolCalls.length - 1];
        if (tc) { tc.status = 'done'; tc.result = ev.data; }
        renderMessages();
      } else if (ev.type === 'done') {
        assistant.status = 'done'; state.sending = false; els.send.disabled = false; renderMessages();
      } else if (ev.type === 'error') {
        assistant.status = 'error'; assistant.content = (assistant.content || '') + (ev.message || '出错');
        state.sending = false; els.send.disabled = false; renderMessages();
      } else if (ev.type === 'aborted') {
        assistant.status = 'error'; assistant.content = (assistant.content || '') + '（已中止）';
        state.sending = false; els.send.disabled = false; renderMessages();
      }
    };
    sendChat('chat_send', {
      agentId: state.selectedAgent,
      content: text,
      conversationId: state.conversationId,
      url: location.href,
      title: document.title,
    }, onEvent);
  }

  // --- 会话管理：新建 / 列表 / 载入 ---
  function startFreshSession() {
    // 清空当前对话上下文，回到「空会话」态（下一条消息若无 conversationId 会新建）。
    state.conversationId = '';
    state.messages = [];
    state.sending = false;
    if (els.send) els.send.disabled = !state.selectedAgent;
    renderMessages();
  }

  async function onNewSession() {
    if (state.sending) return;
    if (!state.selectedAgent) { startFreshSession(); return; }
    // 先本地进入空会话态，避免等待网络；服务端建好后回填 conversationId。
    startFreshSession();
    const res = await sendChat('chat_new_conversation', {
      agentId: state.selectedAgent,
      title: '',
    }, () => {});
    const conv = res && res.conversation;
    if (conv && conv.id) state.conversationId = conv.id;
    // 抽屉若开着，刷新列表反映新会话。
    if (state.drawerOpen) refreshSessions();
  }

  function toggleDrawer(open) {
    state.drawerOpen = open !== undefined ? open : !state.drawerOpen;
    els.drawer.classList.toggle('open', state.drawerOpen);
    if (state.drawerOpen) refreshSessions();
  }

  async function refreshSessions() {
    if (state.loadingSessions) return;
    state.loadingSessions = true;
    els.drawerList.innerHTML = '<div class="drawer-empty">加载中…</div>';
    const res = await sendChat('chat_list_conversations', {}, () => {});
    state.loadingSessions = false;
    state.sessions = (res && Array.isArray(res.conversations)) ? res.conversations : [];
    renderSessions();
  }

  function renderSessions() {
    els.drawerList.innerHTML = '';
    if (!state.sessions.length) {
      const empty = document.createElement('div'); empty.className = 'drawer-empty';
      empty.textContent = '还没有会话，发送消息或点“+”新建';
      els.drawerList.appendChild(empty); return;
    }
    for (const s of state.sessions) {
      const el = document.createElement('div');
      el.className = 'sess' + (s.id === state.conversationId ? ' active' : '');
      el.innerHTML = `<div class="sess-main">` +
        `<div class="sess-title">${escapeHtml(s.title || '未命名会话')}</div>` +
        `<div class="sess-meta">${escapeHtml(formatTime(s.updated_at))}</div></div>`;
      el.addEventListener('click', () => loadSession(s.id));
      els.drawerList.appendChild(el);
    }
  }

  function formatTime(value) {
    if (!value) return '';
    const d = new Date(value);
    if (isNaN(d.getTime())) return String(value);
    return d.toLocaleString();
  }

  async function loadSession(convId) {
    if (state.sending || !convId) return;
    const data = await sendChat('chat_load_conversation', { conversationId: convId }, () => {});
    if (!data || !data.conversation) return;
    state.conversationId = data.conversation.id || convId;
    // Agent 跟随会话，避免历史会话与当前所选 agent 错配。
    if (data.conversation.agent_id && state.agents.some(a => a.id === data.conversation.agent_id)) {
      state.selectedAgent = data.conversation.agent_id;
      els.agentSelect.value = String(state.selectedAgent);
    }
    // 历史消息（含用户/助手/工具）展平进面板消息流。
    state.messages = [];
    for (const m of (data.messages || [])) {
      if (m.role === 'user' || m.role === 'assistant') {
        state.messages.push({ role: m.role, content: m.content || '', toolCalls: [], status: m.status || 'done' });
        // 助手消息附带的工具调用作为 tool 气泡补充展示。
        if (m.role === 'assistant' && Array.isArray(m.tool_calls)) {
          m.tool_calls.forEach((tc, i) => {
            const result = Array.isArray(m.tool_results) ? m.tool_results[i] : undefined;
            state.messages.push({
              role: 'tool',
              name: tc.name || '',
              args: typeof tc.args === 'string' ? tc.args : JSON.stringify(tc.args || {}),
              status: tc.status || 'done',
              result: result && result.data !== undefined ? result.data : result,
            });
          });
        }
      }
    }
    renderMessages();
    renderSessions();
    toggleDrawer(false);
  }

  // 徽标点击前从 background 查询实时 WS 状态；未连接时不创建聊天面板。
  document.addEventListener('click', async (e) => {
    const ind = e.target && e.target.closest && e.target.closest('#ljq-ind');
    if (!ind) return;
    if (ind._preventClick) { ind._preventClick = false; return; } // 拖拽后不触发
    e.preventDefault(); e.stopPropagation();
    if (statusQueryPending) return;
    statusQueryPending = true;
    try {
      const status = await getBridgeStatus();
      updateBridgeIndicator(status);
      if (!status.connected) {
        if (state.open) togglePanel(false);
        showBridgeUnavailable(status);
        return;
      }
      togglePanel();
    } finally {
      statusQueryPending = false;
    }
  }, true);

  getBridgeStatus().then(updateBridgeIndicator);

  // 暴露给其它脚本/调试用。
  window.__tmwdChatPanel = { toggle: togglePanel };
})();

