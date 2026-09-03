// AgentScope 平台技能爬取脚本
// 用法：打开 https://platform.agentscope.io/skills（已登录状态），
//       F12 控制台粘贴运行。依赖登录态 httpOnly Cookie，无需手动取 token。
// 结果：每个技能的 zip 下载到本地「下载」目录（浏览器默认行为），
//       同时在控制台打印完整清单，并生成 skills_index.json 供下载。
(async () => {
  const BASE = '';
  const PAGE_SIZE = 20;
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // 1) 分页拉全列表
  const all = [];
  for (let p = 1; ; p++) {
    const res = await fetch(`${BASE}/api/v1/skills?page=${p}&page_size=${PAGE_SIZE}`, { credentials: 'include' });
    if (!res.ok) throw new Error(`列表接口 ${res.status} (page ${p})`);
    const j = await res.json();
    all.push(...j.data.items);
    console.log(`[list] page ${p}: 累计 ${all.length}/${j.data.total}`);
    if (all.length >= j.data.total || j.data.items.length === 0) break;
    await sleep(300);
  }
  console.log(`共 ${all.length} 个技能`);

  // 2) 逐个触发 zip 下载（/api/v1/skills/<id>/download 返回 application/zip）
  const results = [];
  for (const it of all) {
    try {
      const res = await fetch(`${BASE}/api/v1/skills/${it.id}/download`, { credentials: 'include' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `${(it.skill_code || it.id).replace(/[\\/:*?"<>|]/g, '_')}.zip`;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      results.push({ id: it.id, code: it.skill_code, name: it.description, author: it.author_display_name, ok: true });
      console.log(`[dl] ✔ ${it.skill_code} (${blob.size} bytes)`);
    } catch (e) {
      results.push({ id: it.id, code: it.skill_code, name: it.description, author: it.author_display_name, ok: false, err: String(e) });
      console.warn(`[dl] ✘ ${it.skill_code}: ${e}`);
    }
    await sleep(500); // 限速，避免触发风控
  }

  // 3) 导出清单 JSON
  const index = new Blob([JSON.stringify({ total: all.length, fetched_at: new Date().toISOString(), results }, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(index); a.download = 'skills_index.json'; a.click();

  const okN = results.filter(r => r.ok).length;
  console.log(`完成：${okN}/${results.length} 个技能 zip 已触发下载，清单 skills_index.json 已生成`);
  return results;
})();
