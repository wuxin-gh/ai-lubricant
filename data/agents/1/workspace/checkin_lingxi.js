// 「林夕」公益站 每日自动签到 payload
// 用法: 在 k40.shengqainbang.cn 任一标签页的页面上下文执行
//   capability_call(cdp-bridge.browser_execute_js, {tab_id: "<tab>", script: <本文件内容>})
// 依赖: 页面 localStorage 里有有效的 auth_token（用户已登录），同源 fetch 自动带 CSP 放行
// 已验证: GET /api/v1/check-in/status 200, POST /api/v1/check-in 200 (2026-08-28)

const API = '/api/v1';
const token = localStorage.getItem('auth_token');
if (!token) {
  return JSON.stringify({ ok: false, stage: 'auth', msg: '未登录：localStorage.auth_token 为空，需要先在浏览器里登录该站点' });
}
const H = { 'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json' };

// 1) 先查状态，已签到就不再 POST
const sr = await fetch(API + '/check-in/status', { headers: H });
if (sr.status === 401) {
  return JSON.stringify({ ok: false, stage: 'status', msg: 'token 已过期/失效(401)，需要重新登录该站点' });
}
const sj = await sr.json();
const st = (sj && sj.data) || {};

if (st.enabled === false) {
  return JSON.stringify({ ok: false, stage: 'status', msg: '站点已关闭签到功能' });
}
if (st.checked_in_today) {
  return JSON.stringify({
    ok: true, action: 'skipped', msg: '今日已签到，无需重复',
    date: st.check_in_date, streak: st.current_streak, today_reward: st.today_reward,
    total_days: st.total_check_in_days, free_balance: st.free_balance, balance: st.balance
  });
}

// 2) 执行签到；turnstile_required 为 true 时无法无人值守完成，直接报告
if (st.turnstile_required) {
  return JSON.stringify({ ok: false, stage: 'turnstile', msg: '站点开启了 Turnstile 人机校验，需要人工点击签到' });
}
const pr = await fetch(API + '/check-in', {
  method: 'POST', headers: H, body: JSON.stringify({ turnstile_token: '' })
});
const pj = await pr.json().catch(() => ({}));
const d = (pj && pj.data) || {};

if (pr.status !== 200 || (pj && pj.code !== 0)) {
  return JSON.stringify({ ok: false, action: 'failed', http: pr.status, code: pj && pj.code, msg: (pj && pj.message) || '签到接口返回异常' });
}
return JSON.stringify({
  ok: true,
  action: d.already_checked_in ? 'already' : 'checked_in',
  msg: d.already_checked_in ? '接口返回今日已签到' : '签到成功',
  date: d.check_in_date, streak: d.current_streak,
  reward_amount: d.reward_amount, pool: d.pool,
  free_balance_after: d.free_balance_after, balance_after: d.balance_after,
  lottery_draws_granted: d.lottery_draws_granted,
  total_days: d.total_check_in_days, total_reward: d.total_reward
});
