async (page) => {
  const fulfill = (route, data) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) });
  await page.route('**/*', async (route) => {
    const url = route.request().url();
    if (url.includes('/admin/providers')) {
      if (/\/admin\/providers$/.test(url)) return fulfill(route, [
        { name: 'openai-main', remark: '主渠道', enabled: true, type: 'custom', protocol: 'openai', base_url: 'https://api.openai.com/v1', models: ['gpt-4o','gpt-4.1','o3-mini'], total_accounts: 3, enabled_account_count: 2, auth_account_count: 2, cooldown_account_count: 1, disabled_account_count: 1, updated_at: '2026-06-17 22:00:00' },
        { name: 'anthropic-backup', remark: '备用渠道', enabled: false, type: 'builtin', protocol: 'anthropic', base_url: 'https://api.anthropic.com', models: ['claude-3-7-sonnet','claude-3-5-sonnet'], total_accounts: 1, enabled_account_count: 0, auth_account_count: 1, cooldown_account_count: 0, disabled_account_count: 1, updated_at: '2026-06-17 20:00:00' }
      ]);
      if (/\/base/.test(url)) return fulfill(route, { name: 'openai-main', remark: '主渠道', enabled: true, type: 'custom', protocol: 'openai', base_url: 'https://api.openai.com/v1', models: ['gpt-4o','gpt-4.1','o3-mini'], total_accounts: 3, enabled_account_count: 2, auth_account_count: 2, cooldown_account_count: 1, disabled_account_count: 1, updated_at: '2026-06-17 22:00:00' });
      if (/\/accounts/.test(url)) return fulfill(route, [{ username: 'acc-1', remark: '主账号', enabled: true, auth_status: 'ok', cooldown: false, proxy: 'proxy-a', model_count: 12, priority: 10, weight: 100 }]);
      if (/\/models/.test(url)) return fulfill(route, [{ model_id: 'gpt-4o' }, { model_id: 'gpt-4.1' }]);
    }
    if (url.includes('/admin/config/providers/')) return fulfill(route, { api_key: '***', timeout: 60 });
    if (url.includes('/admin/request-logs')) {
      if (/\/admin\/request-logs$/.test(url.split('?')[0])) return fulfill(route, { items: [
        { id: 1, time: 1718630000, client_type: 'claude', provider_name: 'openai-main', account_username: 'acc-1', api_key_name: 'team-key', model: 'gpt-4o', actual_model: 'gpt-4o', duration_ms: 1820, first_token_ms: 420, stream: true, prompt_tokens: 123, completion_tokens: 456, cached_tokens: 0, cache_creation_tokens: 0, request_id: 'req_abc123', parent_log_id: null, success: true, status: 'success', error_preview: '', endpoint: '/v1/chat/completions' },
        { id: 2, time: 1718631000, client_type: 'cursor', provider_name: 'anthropic-backup', account_username: 'acc-2', api_key_name: 'dev-key', model: 'claude-3-7-sonnet', actual_model: 'claude-3-7-sonnet', duration_ms: 2540, first_token_ms: 610, stream: true, prompt_tokens: 88, completion_tokens: 220, cached_tokens: 32, cache_creation_tokens: 0, request_id: 'req_def456', parent_log_id: 1, success: false, status: 'failed', error_preview: 'rate limit exceeded', endpoint: '/v1/messages' }
      ], total: 2 });
      return fulfill(route, { id: 1, request_id: 'req_abc123', provider_name: 'openai-main', account_username: 'acc-1', client_type: 'claude', model: 'gpt-4o', endpoint: '/v1/chat/completions', api_key_name: 'team-key', duration_ms: 1820, first_token_ms: 420, stream: true, prompt_tokens: 123, completion_tokens: 456, cached_tokens: 0, success: true, status: 'success', upstream_status: 200, request_body: { messages: [{ role: 'user', content: '你好' }] }, response_body: { id: 'chatcmpl_x' }, router_request_body: { provider: 'openai-main' }, router_response_body: { ok: true }, request_headers: { authorization: 'Bearer ***' }, router_request_headers: { 'x-route': 'openai-main' }, response_headers: { 'content-type': 'application/json' }, attempts: [] });
    }
    if (url.includes('/admin/dashboard-stats')) return fulfill(route, { summary: { requests: 3200, total_tokens: 950000, prompt_tokens: 300000, completion_tokens: 620000, cached_tokens: 20000, cache_creation_tokens: 10000, avg_tpm: 12500, avg_duration_ms: 1850, error_count: 21, retry_count: 56 }, series: { provider_token_distribution: [{ bucket: 1718629200, name: 'openai-main', value: 120000 }, { bucket: 1718629200, name: 'anthropic-backup', value: 70000 }, { bucket: 1718632800, name: 'openai-main', value: 160000 }], provider_call_distribution: [{ bucket: 1718629200, name: 'openai-main', value: 400 }], model_call_distribution: [{ bucket: 1718629200, name: 'gpt-4o', value: 310 }], model_token_distribution: [{ bucket: 1718629200, name: 'gpt-4o', value: 180000 }], exception_distribution: [{ bucket: 1718629200, name: 'openai-main', problem: 'rate limit', value: 6 }], provider_response_average: [{ bucket: 1718629200, name: 'openai-main', value: 1850 }], model_response_average: [{ bucket: 1718629200, name: 'gpt-4o', value: 1600 }] } });
    if (url.includes('/admin/model-metadata')) return fulfill(route, { default: { name: '默认模型', owned_by: 'default', object: 'model', max_context_tokens: 128000, max_tokens: 8192, input_modalities: ['text'], output_modalities: ['text'], function_calling: true, auto_thinking: false, auto_search: false, icon_url: '', capabilities: {} }, models: [{ model_id: 'gpt-4o', name: 'GPT-4o', owned_by: 'openai', object: 'model', max_context_tokens: 128000, max_tokens: 8192, input_modalities: ['text','image'], output_modalities: ['text'], function_calling: true, auto_thinking: false, auto_search: true, icon_url: '', capabilities: {} }], runtime_models: [{ model_id: 'gpt-4o', providers: ['openai-main'], available: true, routes: ['openai-main'] }, { model_id: 'claude-3-7-sonnet', providers: ['anthropic-backup'], available: false, routes: [], reason: '缺元数据' }], summary: { total_models: 2, configured_models: 1, available_models: 1, provider_count: 2 } });
    if (url.includes('/admin/config/api-keys')) return fulfill(route, { enabled: true, keys: [{ id: 1, name: 'team-key', key: 'sk-***', enabled: true }] });
    if (url.includes('/admin/stats')) return fulfill(route, { total_requests: 3200, total_tokens: 950000, active_models: 12, providers: 2 });
    if (url.includes('/admin/config/main')) return fulfill(route, { title: 'Model API', default_model: 'gpt-4o' });
    if (url.includes('/admin/recent-logs')) return fulfill(route, []);
    if (url.includes('/v1/models')) return fulfill(route, { data: [{ id: 'gpt-4o' }, { id: 'claude-3-7-sonnet' }] });
    if (url.includes('/v1/chat/completions')) return fulfill(route, { choices: [{ message: { content: 'mock response' } }], usage: { prompt_tokens: 10, completion_tokens: 20, total_tokens: 30 } });
    return route.continue();
  });
  await page.addInitScript(() => {
    localStorage.setItem('admin_access_token', 'mock_token');
    localStorage.setItem('auth_token', JSON.stringify({ state: { token: 'mock_token', isAuthenticated: true }, version: 0 }));
  });
  const pages = [
    ['channels', '/channels'],
    ['request-logs', '/request-logs'],
    ['data-dashboard', '/data-dashboard'],
    ['test-model', '/test-model'],
    ['usage-guide', '/usage-guide'],
    ['model-metadata', '/model-metadata']
  ];
  const results = [];
  for (const [name, path] of pages) {
    await page.goto('http://127.0.0.1:5173' + path, { waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(800);
    await page.screenshot({ path: `qa-${name}.png`, fullPage: true });
    results.push({ name, url: page.url(), title: await page.title(), bodyText: (await page.locator('body').innerText()).slice(0, 500) });
  }
  return results;
}
