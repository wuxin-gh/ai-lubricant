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
  d.innerHTML='<span class="ljq-ind-icon"><svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg></span><span class="ljq-ind-dot"></span><span class="ljq-ind-label"><span class="ljq-ind-text">网页 Agent</span><span class="ljq-ind-status">正在连接</span></span>';
  const style=document.createElement('style');
  style.textContent=`
    #ljq-ind{position:fixed;right:20px;bottom:20px;display:inline-flex;align-items:center;justify-content:center;width:52px;height:52px;border-radius:50%;background:linear-gradient(135deg,#0f766e 0%,#0d9488 100%);color:#fff;box-shadow:0 10px 28px rgba(15,118,110,.38),0 4px 10px rgba(15,23,42,.14);z-index:2147483647;cursor:grab;user-select:none;transition:transform .18s ease,box-shadow .18s ease;}
    #ljq-ind:hover{transform:translateY(-2px) scale(1.04);box-shadow:0 14px 34px rgba(15,118,110,.44),0 6px 14px rgba(15,23,42,.16);}
    #ljq-ind:active{transform:scale(1)}
    #ljq-ind .ljq-ind-icon{display:inline-flex;align-items:center;justify-content:center;color:#fff;pointer-events:none}
    #ljq-ind .ljq-ind-dot{position:absolute;right:5px;bottom:5px;width:14px;height:14px;border-radius:50%;background:#94a3b8;border:2.5px solid #fff;box-shadow:0 1px 4px rgba(15,23,42,.25);flex:0 0 auto;}
    #ljq-ind[data-state="connected"] .ljq-ind-dot{background:#10b981;animation:tmwd-pulse 2.4s ease-in-out infinite}
    #ljq-ind[data-state="authenticating"] .ljq-ind-dot{background:#f59e0b}
    #ljq-ind[data-state="disconnected"] .ljq-ind-dot,#ljq-ind[data-state="disabled"] .ljq-ind-dot,#ljq-ind[data-state="auth_error"] .ljq-ind-dot{background:#ef4444}
    #ljq-ind[data-state="unconfigured"] .ljq-ind-dot{background:#94a3b8}
    @keyframes tmwd-pulse{0%,100%{box-shadow:0 0 0 0 rgba(16,185,129,.5),0 1px 4px rgba(15,23,42,.25)}50%{box-shadow:0 0 0 6px rgba(16,185,129,0),0 1px 4px rgba(15,23,42,.25)}}
    #ljq-ind .ljq-ind-label{position:absolute;right:62px;top:50%;transform:translateY(-50%) translateX(10px);display:inline-flex;align-items:center;gap:8px;background:#fff;color:#0f172a;border:1px solid rgba(15,23,42,.08);border-radius:999px;padding:0 14px;height:34px;white-space:nowrap;font:600 12px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;box-shadow:0 8px 22px rgba(15,23,42,.16);opacity:0;pointer-events:none;transition:opacity .18s ease,transform .18s ease}
    #ljq-ind:hover .ljq-ind-label{opacity:1;transform:translateY(-50%) translateX(0)}
    #ljq-ind .ljq-ind-text{white-space:nowrap}
    #ljq-ind .ljq-ind-status{padding-left:8px;border-left:1px solid rgba(15,23,42,.12);color:#64748b;font-size:11px;font-weight:500}
    #ljq-ind[data-state="connected"] .ljq-ind-status{color:#0f766e}
    #ljq-ind[data-state="authenticating"] .ljq-ind-status{color:#b45309}
    #ljq-ind[data-state="disconnected"] .ljq-ind-status,#ljq-ind[data-state="disabled"] .ljq-ind-status,#ljq-ind[data-state="auth_error"] .ljq-ind-status{color:#b91c1c}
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
    const ICON = {
      send: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="M22 2 15 22 11 13 2 9 22 2Z"/></svg>',
      plus: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>',
      list: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></svg>',
      close: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg>',
      refresh: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 4v6h-6M1 20v-6h6"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>',
      eraser: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 21h13M17 5 8.5 13.5a2.12 2.12 0 0 0 0 3L11 19"/><path d="m15 7 4-4 3 3-4 4"/><path d="m5 11 6 6"/></svg>',
      wrench: '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>',
      bot: '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="10" rx="2"/><circle cx="12" cy="5" r="2"/><path d="M12 7v4M8 16h.01M16 16h.01"/></svg>',
      chevron: '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>',
    };
    shadow.innerHTML = `
      <style>
        :host, *{box-sizing:border-box}
        .wrap{position:fixed;top:16px;right:16px;bottom:16px;width:420px;max-width:calc(100vw - 32px);display:flex;flex-direction:column;background:#fff;border:1px solid rgba(15,23,42,.08);border-radius:20px;box-shadow:0 24px 64px rgba(15,23,42,.22),0 8px 20px rgba(15,23,42,.10);transform:translateX(calc(100% + 32px));transition:transform .28s cubic-bezier(.4,0,.2,1);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;color:#0f172a;overflow:hidden;}
        .wrap.open{transform:translateX(0)}
        @media (max-width:480px){.wrap{top:0;right:0;bottom:0;left:0;width:100vw;max-width:100vw;border-radius:0;border:0;height:100vh}}
        header{display:flex;align-items:center;gap:8px;padding:14px 16px;border-bottom:1px solid rgba(15,23,42,.07);background:#fff}
        header .title{font-weight:650;font-size:15px;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .iconbtn{cursor:pointer;border:1px solid rgba(15,23,42,.12);background:#fff;border-radius:8px;height:32px;width:32px;display:grid;place-items:center;color:#475569;padding:0;line-height:1;transition:color .15s ease,background .15s ease,border-color .15s ease}
        .iconbtn:hover{color:#0f172a;background:#f1f5f9;border-color:rgba(15,23,42,.22)}
        .iconbtn:active{transform:translateY(1px)}
        .iconbtn:disabled{opacity:.45;cursor:not-allowed}
        .body{flex:1;overflow-y:auto;overflow-x:hidden;padding:16px;display:flex;flex-direction:column;gap:12px;background:#f8fafc}
        /* 消息气泡（对齐管理后台：用户靠左主色，Agent 靠右浅底）*/
        .msg-row{display:flex;min-width:0}
        .msg-row.user{justify-content:flex-start}
        .msg-row.assistant{justify-content:flex-end}
        .bubble{max-width:82%;min-width:0;display:flex;flex-direction:column;gap:6px;padding:9px 12px;border-radius:14px;font-size:13.5px;line-height:1.55}
        .bubble.user{background:#0f766e;color:#fff}
        .bubble.assistant{background:#fff;color:#0f172a;border:1px solid rgba(15,23,42,.08);box-shadow:0 1px 2px rgba(15,23,42,.04)}
        .bubble.assistant.err{background:#fef2f2;border-color:rgba(185,28,28,.18)}
        .msg-head{display:flex;align-items:center;gap:8px;font-size:10.5px;opacity:.65}
        .msg-head .msg-time{margin-left:auto}
        .msg-text{white-space:pre-wrap;word-break:break-word}
        .bubble.assistant.streaming .msg-text::after{content:'▋';display:inline-block;margin-left:2px;animation:tmwd-blink 1s steps(2,start) infinite;color:#94a3b8}
        @keyframes tmwd-blink{to{opacity:0}}
        .thinking{display:flex;align-items:center;gap:6px;font-size:12px;color:#94a3b8}
        .spinner{width:12px;height:12px;border:2px solid rgba(148,163,184,.35);border-top-color:#64748b;border-radius:50%;animation:tmwd-spin .7s linear infinite;flex:0 0 auto}
        @keyframes tmwd-spin{to{transform:rotate(360deg)}}
        .empty{align-self:center;margin:auto;display:flex;flex-direction:column;align-items:center;gap:12px;color:#94a3b8;text-align:center;font-size:12.5px;max-width:250px}
        .empty-icon{width:48px;height:48px;border-radius:16px;display:grid;place-items:center;background:rgba(15,118,110,.10);color:#0f766e}
        .empty-title{font-size:13.5px;font-weight:600;color:#0f172a}
        /* 工具调用卡片（可折叠）*/
        .tool-card{border:1px solid rgba(15,23,42,.10);border-radius:9px;background:#f8fafc;overflow:hidden;font-size:12px}
        .tool-card .tc-head{display:flex;align-items:center;gap:7px;width:100%;padding:7px 9px;background:transparent;border:0;cursor:pointer;text-align:left;color:#334155}
        .tool-card .tc-icon{color:#64748b;flex:0 0 auto;display:inline-flex}
        .tool-card .tc-name{font-weight:600;color:#0f172a;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .tool-card .tc-status{font-size:9.5px;padding:2px 7px;border-radius:6px;background:#e2e8f0;color:#475569;font-weight:600;flex:0 0 auto}
        .tool-card .tc-status.running{background:#dbeafe;color:#1d4ed8}
        .tool-card .tc-status.done{background:#dcfce7;color:#15803d}
        .tool-card .tc-status.error{background:#fee2e2;color:#b91c1c}
        .tool-card .tc-caret{color:#94a3b8;flex:0 0 auto;display:inline-flex;transition:transform .15s ease}
        .tool-card.open .tc-caret{transform:rotate(180deg)}
        .tool-card .tc-body{display:none;border-top:1px solid rgba(15,23,42,.08);padding:8px 9px;gap:6px;flex-direction:column}
        .tool-card.open .tc-body{display:flex}
        .tool-card .tc-block{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;color:#475569;white-space:pre-wrap;word-break:break-word;max-height:140px;overflow:auto;background:#fff;border:1px solid rgba(15,23,42,.06);border-radius:6px;padding:6px 8px}
        .tool-card .tc-label{font-size:10px;color:#94a3b8;font-weight:600;margin-bottom:2px}
        footer{padding:12px 14px 14px;border-top:1px solid rgba(15,23,42,.07);background:#fff}
        .composer{display:flex;flex-direction:column;gap:8px;border:1px solid rgba(15,23,42,.14);border-radius:14px;padding:8px;background:#fff;transition:border-color .15s ease,box-shadow .15s ease}
        .composer:focus-within{border-color:#0f766e;box-shadow:0 0 0 3px rgba(15,118,110,.10)}
        textarea{width:100%;resize:none;height:52px;min-height:52px;max-height:150px;border:0;outline:none;font:14px inherit;background:transparent;color:#0f172a;line-height:1.5;padding:5px 4px}
        textarea::placeholder{color:#94a3b8}
        .composer-row{display:flex;align-items:center;gap:8px}
        /* Agent 选择器（自定义下拉，替代原生 select） */
        .agent-picker{position:relative;flex:0 1 auto;min-width:0;max-width:180px}
        .agent-trigger{display:flex;align-items:center;gap:6px;height:32px;min-width:0;padding:0 8px;border:1px solid rgba(15,23,42,.14);border-radius:9px;background:#fff;color:#0f172a;font:12px/1 inherit;cursor:pointer;transition:border-color .15s ease,box-shadow .15s ease}
        .agent-trigger:hover{border-color:rgba(15,118,110,.45);background:#f8fafc}
        .agent-trigger.open{border-color:#0f766e;box-shadow:0 0 0 3px rgba(15,118,110,.10)}
        .agent-trigger .at-label{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600;color:#0f172a}
        .agent-trigger .at-label.placeholder{color:#94a3b8;font-weight:500}
        .agent-trigger .at-caret{color:#94a3b8;flex:0 0 auto;display:inline-flex;transition:transform .15s ease}
        .agent-trigger.open .at-caret{transform:rotate(180deg)}
        .agent-menu{position:absolute;bottom:calc(100% + 6px);left:0;min-width:100%;max-width:min(80vw,260px);max-height:280px;overflow-y:auto;background:#fff;border:1px solid rgba(15,23,42,.10);border-radius:10px;box-shadow:0 12px 28px rgba(15,23,42,.16);padding:4px;z-index:5;display:none}
        .agent-menu.open{display:block}
        .agent-opt{display:flex;flex-direction:column;gap:1px;padding:8px 9px;border-radius:7px;cursor:pointer;min-width:0}
        .agent-opt:hover{background:#f1f5f9}
        .agent-opt.active{background:#ecfdf5}
        .agent-opt .ao-name{font-size:12.5px;font-weight:600;color:#0f172a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .agent-opt .ao-desc{font-size:10.5px;color:#94a3b8;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .agent-opt.disabled{opacity:.5;cursor:not-allowed}
        .agent-opt.disabled:hover{background:transparent}
        .composer-row .streaming-tip{display:flex;align-items:center;gap:5px;font-size:11px;color:#94a3b8}
        .composer-row .spacer{margin-left:auto}
        .send{height:32px;width:32px;border:0;border-radius:9px;background:#0f766e;color:#fff;cursor:pointer;display:grid;place-items:center;flex:0 0 auto;transition:background .15s ease,transform .15s ease}
        .send:hover{background:#0b5e50}
        .send:active{transform:translateY(1px)}
        .send:disabled{background:#cbd5e1;cursor:not-allowed}
        .send.stop{background:#dc2626}
        .send.stop:hover{background:#b91c1c}
        .hint{font-size:11px;color:#94a3b8;margin-top:8px;text-align:center}
        /* 会话抽屉 */
        .drawer{position:absolute;inset:0;background:#fff;display:flex;flex-direction:column;transform:translateX(100%);transition:transform .22s ease;z-index:2;border-radius:20px;overflow:hidden}
        .drawer.open{transform:translateX(0)}
        .drawer header{background:#fff}
        .drawer header .title{flex:1}
        .drawer-list{flex:1;overflow-y:auto;padding:10px 12px;display:flex;flex-direction:column;gap:6px;background:#f8fafc}
        .sess{display:flex;align-items:center;gap:10px;padding:11px 12px;border:1px solid rgba(15,23,42,.08);border-radius:10px;cursor:pointer;background:#fff;transition:all .14s ease}
        .sess:hover{background:#f1f5f9;border-color:rgba(15,23,42,.18)}
        .sess.active{border-color:#0f766e;background:#ecfdf5;box-shadow:0 0 0 1px rgba(15,118,110,.12)}
        .sess-main{flex:1;min-width:0}
        .sess-title{font-size:13px;font-weight:600;color:#0f172a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .sess-meta{font-size:10.5px;color:#94a3b8;margin-top:2px}
        .drawer-empty{align-self:center;color:#94a3b8;font-size:12.5px;margin-top:40px}
      </style>
      <div class="wrap" id="wrap">
        <header>
          <span class="title" id="title">网页 Agent 对话</span>
          <button class="iconbtn" id="sessions" title="会话列表" aria-label="会话列表">${ICON.list}</button>
          <button class="iconbtn" id="newChat" title="新建会话" aria-label="新建会话">${ICON.plus}</button>
          <button class="iconbtn" id="close" title="关闭" aria-label="关闭">${ICON.close}</button>
        </header>
        <div class="body" id="body"></div>
        <footer>
          <div class="composer">
            <textarea id="input" rows="1" placeholder="输入消息，Enter 发送，Shift+Enter 换行"></textarea>
            <div class="composer-row">
              <div class="agent-picker" id="agentPicker">
                <button type="button" class="agent-trigger" id="agentTrigger" title="选择绑定的 Agent" aria-haspopup="listbox" aria-expanded="false">
                  <span class="at-label placeholder" id="agentLabel">选择 Agent</span>
                  <span class="at-caret">${ICON.chevron}</span>
                </button>
                <div class="agent-menu" id="agentMenu" role="listbox"></div>
              </div>
              <span class="streaming-tip" id="streamingTip" style="display:none"><span class="spinner"></span>流式中…</span>
              <span class="spacer"></span>
              <button class="iconbtn" id="clearChat" title="清空对话" aria-label="清空对话">${ICON.eraser}</button>
              <button class="send" id="send" title="发送" aria-label="发送">${ICON.send}</button>
            </div>
          </div>
          <div class="hint" id="hint"></div>
        </footer>
        <div class="drawer" id="drawer">
          <header>
            <span class="title">会话列表</span>
            <button class="iconbtn" id="drawerRefresh" title="刷新" aria-label="刷新">${ICON.refresh}</button>
            <button class="iconbtn" id="drawerClose" title="关闭" aria-label="关闭">${ICON.close}</button>
          </header>
          <div class="drawer-list" id="drawerList"></div>
        </div>
      </div>`;
    els.ICON = ICON;
    (document.body || document.documentElement).appendChild(host);
    els.wrap = shadow.getElementById('wrap');
    els.title = shadow.getElementById('title');
    els.agentPicker = shadow.getElementById('agentPicker');
    els.agentTrigger = shadow.getElementById('agentTrigger');
    els.agentLabel = shadow.getElementById('agentLabel');
    els.agentMenu = shadow.getElementById('agentMenu');
    els.body = shadow.getElementById('body');
    els.input = shadow.getElementById('input');
    els.send = shadow.getElementById('send');
    els.streamingTip = shadow.getElementById('streamingTip');
    els.hint = shadow.getElementById('hint');
    els.drawer = shadow.getElementById('drawer');
    els.drawerList = shadow.getElementById('drawerList');
    shadow.getElementById('close').addEventListener('click', () => togglePanel(false));
    shadow.getElementById('drawerClose').addEventListener('click', () => toggleDrawer(false));
    shadow.getElementById('clearChat').addEventListener('click', () => { if (!state.sending) startFreshSession(); });
    els.send.addEventListener('click', onSend);
    const autoGrow = () => { const t = els.input; t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight, 150) + 'px'; };
    els.input.addEventListener('input', autoGrow);
    els.input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); onSend(); } });
    els.agentTrigger.addEventListener('click', (e) => { e.stopPropagation(); toggleAgentMenu(!els.agentMenu.classList.contains('open')); });
    els.agentMenu.addEventListener('click', (e) => {
      const opt = e.target.closest('.agent-opt');
      if (!opt || opt.classList.contains('disabled')) return;
      const id = Number(opt.dataset.id);
      if (!id) return;
      state.selectedAgent = id;
      renderAgentMenu();
      renderAgentTrigger();
      setSending(state.sending);
      if (!state.messages.length) renderMessages();
      toggleAgentMenu(false);
    });
    document.addEventListener('click', (e) => {
      if (!els.agentMenu?.classList.contains('open')) return;
      if (!(e.composedPath?.() || []).includes(els.agentPicker)) toggleAgentMenu(false);
    });
    shadow.getElementById('newChat').addEventListener('click', onNewSession);
    shadow.getElementById('sessions').addEventListener('click', () => toggleDrawer(true));
    shadow.getElementById('drawerRefresh').addEventListener('click', refreshSessions);
  }

  function toggleAgentMenu(open) {
    if (!els.agentMenu) return;
    els.agentMenu.classList.toggle('open', open);
    els.agentTrigger.classList.toggle('open', open);
    els.agentTrigger.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  function renderAgentMenu() {
    if (!els.agentMenu) return;
    els.agentMenu.innerHTML = '';
    for (const a of state.agents) {
      const opt = document.createElement('div');
      opt.className = 'agent-opt' + (a.id === state.selectedAgent ? ' active' : '') + (a.enabled === false ? ' disabled' : '');
      opt.dataset.id = String(a.id);
      opt.setAttribute('role', 'option');
      opt.innerHTML = '<span class="ao-name"></span>' + (a.display_name && a.name && a.display_name !== a.name ? '<span class="ao-desc"></span>' : '');
      opt.querySelector('.ao-name').textContent = a.display_name || a.name || ('Agent #' + a.id);
      const desc = opt.querySelector('.ao-desc');
      if (desc) desc.textContent = a.name;
      els.agentMenu.appendChild(opt);
    }
  }

  function renderAgentTrigger() {
    if (!els.agentLabel) return;
    const a = state.agents.find(x => x.id === state.selectedAgent);
    if (a) {
      els.agentLabel.textContent = a.display_name || a.name || ('Agent #' + a.id);
      els.agentLabel.classList.remove('placeholder');
    } else {
      els.agentLabel.textContent = state.agents.length ? '选择 Agent' : '无可用 Agent';
      els.agentLabel.classList.add('placeholder');
    }
  }

  function togglePanel(open) {
    ensurePanel();
    state.open = open !== undefined ? open : !state.open;
    els.wrap.classList.toggle('open', state.open);
    // 面板打开时隐藏入口气泡，关掉再显示。
    const ind = document.getElementById('ljq-ind');
    if (ind) ind.style.display = state.open ? 'none' : '';
    if (state.open) { refreshAgents(); setTimeout(() => els.input.focus(), 240); }
    else toggleAgentMenu(false);
  }

  async function refreshAgents() {
    const agents = await sendChat('chat_list_agents', {}, () => {});
    state.agents = Array.isArray(agents) ? agents : [];
    renderAgentMenu();
    renderAgentTrigger();
    if (!state.agents.length) {
      els.hint.textContent = '该客户端未绑定 Agent，或未开启对话权限';
      els.send.disabled = true;
      return;
    }
    els.hint.textContent = '';
    if (!(state.selectedAgent && state.agents.some(a => a.id === state.selectedAgent))) {
      state.selectedAgent = state.agents[0].id;
      renderAgentTrigger();
    }
    if (state.sending) setSending(true); else els.send.disabled = false;
  }

  function renderMessages() {
    els.body.innerHTML = '';
    if (!state.messages.length) {
      const agent = state.agents.find(a => a.id === state.selectedAgent);
      const empty = document.createElement('div');
      empty.className = 'empty';
      const icon = document.createElement('div');
      icon.className = 'empty-icon';
      icon.innerHTML = els.ICON.bot;
      const title = document.createElement('div');
      title.className = 'empty-title';
      title.textContent = agent ? ('与 ' + (agent.display_name || agent.name) + ' 开始对话') : '选择一个 Agent';
      const desc = document.createElement('div');
      desc.textContent = '描述你想在当前页面完成的事，Agent 会在这里展示回复与工具调用过程。';
      empty.appendChild(icon);
      empty.appendChild(title);
      empty.appendChild(desc);
      els.body.appendChild(empty);
      return;
    }
    for (const m of state.messages) {
      // 历史 tool 行归入独立卡片行（无宿主气泡时单独展示）。
      if (m.role === 'tool') {
        const row = document.createElement('div');
        row.className = 'msg-row assistant';
        const holder = document.createElement('div');
        holder.className = 'bubble assistant';
        holder.appendChild(renderToolCard(m));
        row.appendChild(holder);
        els.body.appendChild(row);
        continue;
      }
      const isUser = m.role === 'user';
      const row = document.createElement('div');
      row.className = 'msg-row ' + m.role;
      const bubble = document.createElement('div');
      const streaming = !isUser && m.status === 'streaming';
      bubble.className = 'bubble ' + m.role
        + (!isUser && m.status === 'error' ? ' err' : '')
        + (streaming ? ' streaming' : '');

      const head = document.createElement('div');
      head.className = 'msg-head';
      const who = document.createElement('span');
      who.textContent = isUser ? '你' : 'Agent';
      head.appendChild(who);
      if (m.createdAt) {
        const time = document.createElement('span');
        time.className = 'msg-time';
        time.textContent = formatMessageTime(m.createdAt);
        head.appendChild(time);
      }
      bubble.appendChild(head);

      // 工具调用卡片排在正文之前，和管理后台顺序一致。
      if (!isUser && Array.isArray(m.toolCalls)) {
        for (const tc of m.toolCalls) bubble.appendChild(renderToolCard(tc));
      }

      const hasTools = !isUser && Array.isArray(m.toolCalls) && m.toolCalls.length > 0;
      if (m.content) {
        const text = document.createElement('div');
        text.className = 'msg-text';
        text.textContent = m.content;
        bubble.appendChild(text);
      } else if (streaming && !hasTools) {
        const thinking = document.createElement('div');
        thinking.className = 'thinking';
        thinking.innerHTML = '<span class="spinner"></span>思考中…';
        bubble.appendChild(thinking);
      } else if (streaming) {
        const text = document.createElement('div');
        text.className = 'msg-text';
        bubble.appendChild(text);
      }

      row.appendChild(bubble);
      els.body.appendChild(row);
    }
    els.body.scrollTop = els.body.scrollHeight;
  }

  function formatMessageTime(value) {
    const d = value ? new Date(value) : new Date();
    if (isNaN(d.getTime())) return '';
    const now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
    return sameDay
      ? d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
      : d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }

  function renderToolCard(tc) {
    const card = document.createElement('div');
    card.className = 'tool-card';
    const status = tc.status === 'running' ? '运行中' : tc.status === 'error' ? '失败' : '完成';
    const head = document.createElement('button');
    head.type = 'button';
    head.className = 'tc-head';
    head.innerHTML =
      '<span class="tc-icon">' + (tc.status === 'running' ? '<span class="spinner"></span>' : els.ICON.wrench) + '</span>' +
      '<span class="tc-name"></span>' +
      '<span class="tc-status ' + (tc.status || 'done') + '">' + status + '</span>' +
      '<span class="tc-caret">' + els.ICON.chevron + '</span>';
    head.querySelector('.tc-name').textContent = tc.name || '工具';
    head.addEventListener('click', () => card.classList.toggle('open'));
    card.appendChild(head);

    const body = document.createElement('div');
    body.className = 'tc-body';
    if (tc.args) {
      const wrap = document.createElement('div');
      const label = document.createElement('div');
      label.className = 'tc-label';
      label.textContent = '参数';
      const block = document.createElement('div');
      block.className = 'tc-block';
      block.textContent = tc.args;
      wrap.appendChild(label);
      wrap.appendChild(block);
      body.appendChild(wrap);
    }
    if (tc.result !== undefined && tc.result !== null && tc.result !== '') {
      const wrap = document.createElement('div');
      const label = document.createElement('div');
      label.className = 'tc-label';
      label.textContent = '结果';
      const block = document.createElement('div');
      block.className = 'tc-block';
      block.textContent = typeof tc.result === 'string' ? tc.result : JSON.stringify(tc.result);
      wrap.appendChild(label);
      wrap.appendChild(block);
      body.appendChild(wrap);
    }
    if (body.childNodes.length) card.appendChild(body);
    return card;
  }

  function escapeHtml(s) { return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }

  async function onSend() {
    const text = els.input.value.trim();
    if (!text || state.sending || !state.selectedAgent) return;
    const now = new Date().toISOString();
    state.messages.push({ role: 'user', content: text, createdAt: now });
    const assistant = { role: 'assistant', content: '', toolCalls: [], status: 'streaming', createdAt: new Date().toISOString() };
    state.messages.push(assistant);
    els.input.value = ''; els.input.style.height = 'auto'; setSending(true);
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
        assistant.status = 'done'; setSending(false); renderMessages();
      } else if (ev.type === 'error') {
        assistant.status = 'error'; assistant.content = (assistant.content || '') + (ev.message || '出错');
        setSending(false); renderMessages();
      } else if (ev.type === 'aborted') {
        assistant.status = 'error'; assistant.content = (assistant.content || '') + '（已中止）';
        setSending(false); renderMessages();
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
  function setSending(sending) {
    state.sending = sending;
    if (els.send) els.send.disabled = sending || !state.selectedAgent;
    if (els.streamingTip) els.streamingTip.style.display = sending ? 'flex' : 'none';
  }

  function startFreshSession() {
    // 清空当前对话上下文，回到「空会话」态（下一条消息若无 conversationId 会新建）。
    state.conversationId = '';
    state.messages = [];
    setSending(false);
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
      renderAgentTrigger();
      renderAgentMenu();
    }
    // 历史消息（含用户/助手/工具）展平进面板消息流。
    state.messages = [];
    for (const m of (data.messages || [])) {
      if (m.role === 'user' || m.role === 'assistant') {
        const toolCalls = [];
        if (m.role === 'assistant' && Array.isArray(m.tool_calls)) {
          m.tool_calls.forEach((tc, i) => {
            const result = Array.isArray(m.tool_results) ? m.tool_results[i] : undefined;
            toolCalls.push({
              name: tc.name || '',
              args: typeof tc.args === 'string' ? tc.args : JSON.stringify(tc.args || {}),
              status: tc.status || 'done',
              result: result && result.data !== undefined ? result.data : result,
            });
          });
        }
        state.messages.push({
          role: m.role,
          content: m.content || '',
          toolCalls,
          status: m.status || 'done',
          createdAt: m.created_at || m.createdAt || undefined,
        });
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

