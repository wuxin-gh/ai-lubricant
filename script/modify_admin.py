import re

import os
script_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(script_dir)
with open(os.path.join(project_root, 'static', 'admin.html'), 'r', encoding='utf-8') as f:
    content = f.read()

# ====== 1. Fix showAccountDailyUsage ======
old_usage_func = '''async function showAccountDailyUsage(username, modelQuota, event) {
  event.stopPropagation();
  try {
    const r = await api(`/admin/accounts/${encodeURIComponent(username)}/daily-usage`);
    const usage = r.usage || [];
    const quotaEntries = Object.entries(modelQuota || {});
    let html = '';
    
    // Calculate total usage
    const totalUsed = usage.reduce((sum, u) => sum + (u.count || 0), 0);
    const totalLimit = 2000; // Default total limit if not specified
    
    if (usage.length === 0 && quotaEntries.length === 0) {
      html = '<div style="padding:20px;text-align:center;color:var(--text2)">今日暂无使用记录</div>';
    } else {
      // Show per-model usage with progress bars
      html += `<div style="margin-bottom:16px">
        <div style="font-size:13px;font-weight:600;color:var(--textH);margin-bottom:8px">模型使用统计</div>
        <div style="display:flex;flex-direction:column;gap:10px">
          ${usage.length > 0 ? usage.map(u => {
            const limit = 500; // Default per-model limit
            const pct = limit > 0 ? Math.min((u.count / limit) * 100, 100) : 0;
            const barColor = pct > 80 ? 'var(--red)' : pct > 50 ? 'var(--yellow)' : 'var(--green)';
            return `<div style="display:flex;align-items:center;gap:10px">
              <div style="flex:1">
                <div style="display:flex;justify-content:space-between;margin-bottom:4px">
                  <span style="font-size:12px;color:var(--textH)">${esc(u.model || u.provider || 'unknown')}</span>
                  <span style="font-size:12px;font-family:var(--fontM);color:var(--text2)">${u.count}/${limit}</span>
                </div>
                <div style="height:6px;background:var(--bg);border-radius:3px;overflow:hidden">
                  <div style="height:100%;width:${pct}%;background:${barColor};border-radius:3px;transition:width 0.3s"></div>
                </div>
              </div>
            </div>`;
          }).join('') : '<div style="font-size:12px;color:var(--text2)">暂无模型使用数据</div>'}
        </div>
      </div>`;
      
      // Show total usage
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
    
    if (quotaEntries.length > 0) {
      html += `<div style="font-size:12px;font-weight:600;color:var(--textH);margin:14px 0 8px">模型配额</div>
        <div class="tag-row">${quotaEntries.map(([k,v])=>`<span class="tag-item" title="${escAttr(k)}">${esc(k)}: ${esc(v)}</span>`).join('')}</div>`;
    }
    openModal(`账号使用统计 - ${esc(username)}`, html, null);
  } catch(e) {
    toast('获取使用统计失败: ' + e.message, 'error');
  }
}'''

new_usage_func = '''async function showAccountDailyUsage(username, modelQuota, event) {
  event.stopPropagation();
  try {
    const r = await api(`/admin/accounts/${encodeURIComponent(username)}/daily-usage`);
    const usage = r.usage || [];
    const quotaEntries = Object.entries(modelQuota || {});
    let html = '';
    
    const defaultLimit = 500;
    const totalLimit = 2000;
    
    // Build model stats from quota data (model_daily_remaining passed from caller)
    // modelQuota format: {model_id: remaining_count}
    const modelStats = {};
    
    quotaEntries.forEach(([model, remaining]) => {
      const rem = parseInt(remaining) || 0;
      modelStats[model] = {
        model: model,
        used: defaultLimit - rem,
        limit: defaultLimit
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
          limit: defaultLimit
        };
      }
    });
    
    const statsList = Object.values(modelStats);
    const totalUsed = statsList.reduce((sum, s) => sum + s.used, 0);
    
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
}'''

if old_usage_func in content:
    content = content.replace(old_usage_func, new_usage_func)
    print('1. showAccountDailyUsage FIXED')
else:
    print('1. WARNING: showAccountDailyUsage exact match failed')

# ====== 2. Change 2-column grid to single column in renderProviderDetail ======
content = content.replace(
    'html += `<div style="display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:14px">`;',
    'html += `<div style="display:flex;flex-direction:column;gap:14px;margin-bottom:14px">`;'
)
print('2. Grid layout changed to single column')

# ====== 3. Add .kv-col CSS for vertical layout ======
old_kv_css = '.kv-row{display:flex;align-items:center;gap:12px;padding:9px 0;font-size:13px;border-bottom:1px solid rgba(255,255,255,.03)}'
new_kv_css = '''.kv-row{display:flex;align-items:center;gap:12px;padding:9px 0;font-size:13px;border-bottom:1px solid rgba(255,255,255,.03)}
.kv-col{display:flex;flex-direction:column;gap:6px;padding:12px 0;font-size:13px;border-bottom:1px solid rgba(255,255,255,.03)}
.kv-col .key{font-weight:600;color:var(--blue);margin-bottom:2px}
.kv-col .val{color:var(--textH)}'''
content = content.replace(old_kv_css, new_kv_css)
print('3. Added .kv-col CSS')

# ====== 4. Replace model management card with table-based ======
old_model_mgmt = '''  // 模型管理卡片
  const modelList = p.models || [];
  const isModelScope = p.type === 'modelscope';
  html += `<div class="card"><div class="card-header"><h3>模型管理</h3><span class="meta">${isModelScope ? '' : `白名单 ${(p.model_whitelist||[]).length} 个 · `}别名 ${Object.keys(p.model_aliases||{}).length} 条 · 模型 ${modelList.length} 个</span></div><div class="card-body" style="max-height:500px;overflow-y:auto">
    ${!isModelScope ? `<div style="margin-bottom:14px">
      <div style="font-size:12px;font-weight:600;color:var(--textH);margin-bottom:6px">模型白名单</div>
      <div class="tag-row">${(p.model_whitelist||[]).map(m=>`<span class="tag-item">${m}<span class="remove" onclick="removeWhitelist('${name}','${m.replace(/'/g,"\\'")}')">&times;</span></span>`).join('')||'<span style="font-size:12px;color:var(--text2)">空（不限制模型）</span>'}</div>
      <div style="display:flex;gap:6px;margin-top:8px">
        <input placeholder="添加模型ID..." id="wlInput" style="flex:1;background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:6px 10px;color:var(--textH);font-size:12px;outline:none" onkeydown="if(event.key==='Enter')addWhitelist('${name}')">
        <button class="btn sm" onclick="addWhitelist('${name}')">添加</button>
      </div>
    </div>` : ''}
    <div style="margin-bottom:14px">
      <div style="font-size:12px;font-weight:600;color:var(--textH);margin-bottom:6px">模型别名</div>
      <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px;max-height:150px;overflow-y:auto">
        ${Object.entries(p.model_aliases||{}).map(([k,v])=>`<div style="border:1px solid var(--border);border-radius:var(--radius);padding:8px;background:var(--bg);display:flex;flex-direction:column;gap:5px"><div style="font-family:var(--fontM);color:var(--blue);font-size:11px;word-break:break-all">${esc(k)}</div><div style="color:var(--text2);font-size:11px">↓</div><div style="font-family:var(--fontM);color:var(--textH);font-size:11px;word-break:break-all">${esc(v)}</div><button class="btn sm danger" style="align-self:flex-start" onclick="removeAlias('${name}','${k}')">删除</button></div>`).join('')||'<div style="font-size:12px;color:var(--text2);padding:8px 0">暂无别名</div>'}
      </div>
      <div style="display:flex;gap:6px;margin-top:8px">
        <input placeholder="原始模型名" id="aliasFrom" style="flex:1;background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:6px 10px;color:var(--textH);font-size:12px;outline:none">
        <input placeholder="映射到" id="aliasTo" style="flex:1;background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:6px 10px;color:var(--textH);font-size:12px;outline:none">
        <button class="btn sm" onclick="addAlias('${name}')">添加</button>
      </div>
    </div>
    <div>
      <div style="font-size:12px;font-weight:600;color:var(--textH);margin-bottom:6px">模型列表</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;max-height:150px;overflow-y:auto;margin-bottom:8px">
        ${modelList.map(m => `<span class="tag-item" title="${esc(m.id)}">${esc(m.id)}</span>`).join('') || '<span style="font-size:12px;color:var(--text2)">暂无模型</span>'}
      </div>
      <div style="display:flex;gap:6px">
        <input placeholder="添加模型ID..." id="addModelInput" style="flex:1;background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:6px 10px;color:var(--textH);font-size:12px;outline:none">
        <button class="btn sm" onclick="addCustomModel('${name}')">添加</button>
        ${isModelScope ? `<button class="btn sm primary" onclick="fetchModelListFromAPI('${name}')">获取模型列表</button>` : ''}
      </div>
    </div>
  </div></div>`;'''

new_model_mgmt = '''  // 模型管理卡片 (table-based)
  const modelList = p.models || [];
  const isModelScope = p.type === 'modelscope';
  const aliases = p.model_aliases || {};
  const whitelist = p.model_whitelist || [];
  
  const allModels = new Map();
  modelList.forEach(m => {
    const id = typeof m === 'object' ? (m.id || m.name) : m;
    allModels.set(id, { id, aliasTo: aliases[id] || '', inWhitelist: whitelist.includes(id), source: 'model' });
  });
  Object.entries(aliases).forEach(([k, v]) => {
    if (!allModels.has(k)) {
      allModels.set(k, { id: k, aliasTo: v, inWhitelist: whitelist.includes(k), source: 'alias' });
    } else {
      allModels.get(k).aliasTo = v;
    }
  });
  whitelist.forEach(id => {
    if (!allModels.has(id)) {
      allModels.set(id, { id, aliasTo: aliases[id] || '', inWhitelist: true, source: 'whitelist' });
    }
  });
  
  const modelRows = Array.from(allModels.values());
  
  html += `<div class="card"><div class="card-header"><h3>模型管理</h3><div style="display:flex;gap:6px">
    <button class="btn sm" onclick="addModelRow('${name}')">+ 增加</button>
    <button class="btn sm primary" onclick="saveModelTable('${name}')">保存</button>
    ${isModelScope ? `<button class="btn sm" onclick="fetchModelListFromAPI('${name}')">获取模型列表</button>` : ''}
  </div></div><div class="card-body">
    <div style="overflow-x:auto">
      <table id="modelTable-${name}" style="width:100%;border-collapse:collapse;font-size:12px">
        <thead><tr style="border-bottom:1px solid var(--border)">
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">模型名</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600">原模型名 / 映射到</th>
          <th style="text-align:left;padding:8px;color:var(--textH);font-weight:600;width:100px">操作</th>
        </tr></thead>
        <tbody>
          ${modelRows.map((m, idx) => `<tr style="border-bottom:1px solid rgba(255,255,255,.03)" data-model-id="${escAttr(m.id)}" data-source="${m.source}">
            <td style="padding:8px"><input class="model-input-id" value="${esc(m.id)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none" placeholder="模型ID"></td>
            <td style="padding:8px"><input class="model-input-alias" value="${esc(m.aliasTo)}" style="background:var(--bg);border:1px solid var(--border);border-radius:4px;padding:4px 8px;color:var(--textH);font-size:12px;width:100%;outline:none" placeholder="映射到的模型名（留空则不映射）"></td>
            <td style="padding:8px">
              <button class="btn sm ghost" onclick="copyModelRow(this)" title="复制">📋</button>
              <button class="btn sm danger" onclick="this.closest('tr').remove()" title="删除">×</button>
            </td>
          </tr>`).join('')}
          ${modelRows.length === 0 ? `<tr class="empty-row"><td colspan="3" style="padding:12px;text-align:center;color:var(--text2)">暂无模型，点击"增加"添加</td></tr>` : ''}
        </tbody>
      </table>
    </div>
    ${!isModelScope ? `<div style="margin-top:10px;font-size:11px;color:var(--text2)">提示：模型名填写对外暴露的模型ID；原模型名填写上游实际模型ID（别名映射）。保存时同时更新白名单与别名。</div>` : ''}
  </div></div>`;'''

if old_model_mgmt in content:
    content = content.replace(old_model_mgmt, new_model_mgmt)
    print('4. Model management replaced with table')
else:
    print('4. WARNING: Model management exact match failed')

# ====== 5. Add refresh button to account list ======
old_account_header = '''  // 账号列表
  html += `<div class="card"><div class="card-header"><h3>账号列表</h3><div style="display:flex;gap:6px;align-items:center"><span class="meta" id="accountCount">${p.accounts.length} 个</span><button class="btn primary sm" onclick="showAddAccount('${name}')">+ 添加账号</button><button class="btn sm" onclick="showTestAccounts('${name}')">模型测试</button></div></div><div class="card-body">'''
new_account_header = '''  // 账号列表
  html += `<div class="card"><div class="card-header"><h3>账号列表</h3><div style="display:flex;gap:6px;align-items:center"><span class="meta" id="accountCount">${p.accounts.length} 个</span><button class="btn sm" onclick="refreshAccountList('${name}')">🔄 刷新</button><button class="btn primary sm" onclick="showAddAccount('${name}')">+ 添加账号</button><button class="btn sm" onclick="showTestAccounts('${name}')">模型测试</button></div></div><div class="card-body">'''

if old_account_header in content:
    content = content.replace(old_account_header, new_account_header)
    print('5. Refresh button added')
else:
    print('5. WARNING: Account header exact match failed')

with open(r'D:\code1\auto-move\model-api\static\admin.html', 'w', encoding='utf-8') as f:
    f.write(content)

print('\nDone!')
