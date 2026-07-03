async (page) => {
  const fulfill = (route, data) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) });
  await page.route('**/*', async (route) => {
    const url = route.request().url();
    if (url.includes('/admin/login')) return fulfill(route, { token: 'mock_token', expires_in: 86400 });
    if (url.includes('/admin/model-routing')) {
      if (route.request().method() === 'GET') return fulfill(route, {
        model_routes: { routes: [
          { id: 1, model: 'gpt-4o', remark: '主路由', enabled: true, selection_strategy: 'sequential', entries: [{ provider: 'openai-main', account: 'acc-1', weight: 1, priority: 0 }] }
        ] },
        model_groups: { groups: {
          'fast-models': { name: 'fast-models', remark: '快速组', enabled: true, models: ['gpt-4o','claude-3-7'], selection_strategy: 'sequential', hidden_in_admin: false, extra_cache: false, provider_whitelist: [], provider_blacklist: [], use_all_api_keys: true }
        } },
        providers: [{ name: 'openai-main', remark: '主渠道', enabled: true, models: ['gpt-4o','gpt-4.1'] }],
        models: ['gpt-4o','gpt-4.1','claude-3-7'],
        api_keys: [{ id: 1, name: 'team-key' }]
      });
      return fulfill(route, {});
    }
    if (url.includes('/admin/model-routes')) return fulfill(route, {});
    if (url.includes('/admin/model-groups')) return fulfill(route, {});
    if (url.includes('/admin/providers')) {
      if (/\/admin\/providers$/.test(url)) return fulfill(route, [
        { name: 'openai-main', remark: '主渠道', enabled: true, type: 'custom', protocol: 'openai', base_url: 'https://api.openai.com/v1', models: ['gpt-4o'], total_accounts: 2, enabled_account_count: 1, auth_account_count: 2, cooldown_account_count: 0, disabled_account_count: 1, updated_at: '2026-06-18 10:00:00' }
      ]);
      if (/\/base/.test(url)) return fulfill(route, { name: 'openai-main', remark: '主渠道', enabled: true, type: 'custom', protocol: 'openai', base_url: 'https://api.openai.com/v1', models: ['gpt-4o'], total_accounts: 2, auto_update_models: true });
      if (/\/accounts/.test(url)) return fulfill(route, [{ username: 'acc-1', remark: '主账号', switch: true, auth: true, cooldown: false, proxy: '', priority: 10, weight: 100, rpm_limit: 60, tpm_limit: 100000 }]);
      if (/\/models/.test(url)) return fulfill(route, [{ model_id: 'gpt-4o', upstream_model_id: 'gpt-4o' }]);
      if (/\/limit-policy/.test(url)) return fulfill(route, { enabled: false, account_rpm: 0, account_tpm: 0, model_tpm: 0, account_concurrent: 0, cooldown_policy: {}, freeze_policy: [] });
    }
    if (url.includes('/admin/config/providers/')) return fulfill(route, { api_key: '***', timeout: 60 });
    if (url.includes('/admin/model-metadata')) return fulfill(route, {
      default: { name: '默认', owned_by: 'default', object: 'model', max_context_tokens: 128000, max_tokens: 8192, input_modalities: ['text'], output_modalities: ['text'], function_calling: true, auto_thinking: false, auto_search: false, icon_url: '', capabilities: {} },
      models: [{ model_id: 'gpt-4o', name: 'GPT-4o', owned_by: 'openai', object: 'model', max_context_tokens: 128000, max_tokens: 8192, input_modalities: ['text','image'], output_modalities: ['text'], multimodal: ['text','image'], function_calling: true, auto_thinking: false, auto_search: true, icon_url: '', capabilities: {} }],
      runtime_models: [{ model_id: 'gpt-4o', providers: ['openai-main'], available: true, routes: [{ provider: 'openai-main', upstream_model_id: 'gpt-4o' }], has_metadata: true, metadata: null, reason: null }],
      summary: { runtime_model_count: 1, route_count: 1, metadata_model_count: 1, missing_metadata_count: 0 }
    });
    if (url.includes('/admin/config/api-keys')) return fulfill(route, { enabled: true, keys: [{ id: 1, name: 'team-key', key: 'sk-***', enabled: true }] });
    if (url.includes('/admin/config/main')) return fulfill(route, { admin: { session_duration_hours: 24 }, system: { debug: false }, model_refresh: { interval_minutes: 60 }, retry: { max_retries: 3 }, stream: { incomplete_error_enabled: false }, rate_limit: { cooldown_seconds: 60 } });
    if (url.includes('/admin/stats')) return fulfill(route, { total_requests: 100, total_tokens: 50000, active_models: 5, providers: 1 });
    if (url.includes('/admin/recent-logs')) return fulfill(route, []);
    if (url.includes('/admin/request-logs')) return fulfill(route, { items: [], total: 0 });
    if (url.includes('/admin/dashboard-stats')) return fulfill(route, { summary: { requests: 0, total_tokens: 0, avg_tpm: 0, avg_duration_ms: 0, error_count: 0, retry_count: 0 }, series: {} });
    if (url.includes('/v1/models')) return fulfill(route, { data: [{ id: 'gpt-4o' }] });
    if (url.includes('/v1/chat/completions')) return fulfill(route, { choices: [{ message: { content: 'ok' } }], usage: { prompt_tokens: 5, completion_tokens: 5, total_tokens: 10 } });
    return route.continue();
  });
  await page.addInitScript(() => {
    localStorage.setItem('admin_access_token', 'mock_token');
    localStorage.setItem('auth_token', JSON.stringify({ state: { token: 'mock_token', isAuthenticated: true }, version: 0 }));
  });
  const pages = [
    ['login', '/login'],
    ['main-config', '/main-config'],
    ['channels', '/channels'],
    ['model-routing', '/model-routing'],
    ['model-metadata', '/model-metadata'],
  ];
  const results = [];
  for (const [name, path] of pages) {
    await page.goto('http://127.0.0.1:5174' + path, { waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(1000);
    await page.screenshot({ path: `qa2-${name}.png`, fullPage: true });
    const text = await page.locator('body').innerText();
    results.push({ name, url: page.url(), ok: !text.includes('Unexpected Application Error'), preview: text.slice(0, 400) });
  }
  return results;
}
