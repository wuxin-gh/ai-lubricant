// upgrade.js — 扩展自升级（独立窗口，从 popup 移出）。
//
// 升级流程必须跑在独立窗口里，不能在 popup：popup 一失焦（系统目录选择器
// 弹出、或随便点一下别处）就会被 Chrome 直接销毁，JS 停摆——尤其写 N 个文件
// 需要数秒，popup 根本撑不到 manifest.json 写完。独立窗口（chrome.windows
// type:'popup'）是常驻窗口，失焦不死，选择器正常工作，写完再 reload。
//
// 流程：①目录句柄（手势内拿/授权）→ ②拉 /files 全量清单（base64）→
// ③清理不在新清单里的旧产物（白名单后缀）→ ④逐个写入（manifest.json 最后，
// 中断时版本号不假升，重跑自愈）→ ⑤chrome.runtime.reload()，窗口随之关闭。

const EXT_UPD_DIR_KEY = 'extDir';
const EXT_MANIFEST_NAME = '灵枢 浏览器助手';
// 清理旧文件的白名单后缀 + 保留目录：用户可能从仓库/源码目录加载扩展
// （.git、__pycache__ 不是扩展产物），全删会误伤，白名单只覆盖扩展文件形态。
const EXT_UPD_DEL_EXTS = new Set(['.js', '.mjs', '.json', '.html', '.css', '.png', '.svg', '.webmanifest']);
const EXT_UPD_KEEP_DIRS = new Set(['.git', '__pycache__', 'node_modules']);

let curVer = '';
let latestVer = '';

async function extHttpBase() {
  // 直接读 background 配置：独立窗口没绑定 popup 的输入框。
  // ws(s)://host:port/path → http(s)://host:port（版本接口挂在同一服务端）。
  const resp = await chrome.runtime.sendMessage({ cmd: 'bridge_config_get' }).catch(() => null);
  const url = String((resp && resp.data && resp.data.bridgeUrl) || '').trim();
  if (!url) return '';
  try { return new URL(url.replace(/^ws/i, 'http')).origin; } catch (_) { return ''; }
}

function cmpVersion(a, b) {
  const pa = String(a || '').split('.'), pb = String(b || '').split('.');
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const x = parseInt(pa[i], 10) || 0, y = parseInt(pb[i], 10) || 0;
    if (x !== y) return x < y ? -1 : 1;
  }
  return 0;
}

function setSt(kind, text) {
  const el = document.getElementById('st');
  el.className = 'st' + (kind ? ' ' + kind : '');
  el.textContent = text || '';
}

async function checkVersion() {
  try { curVer = chrome.runtime.getManifest().version; } catch (_) { curVer = ''; }
  document.getElementById('verCur').textContent = curVer ? 'v' + curVer : '未知';
  const base = await extHttpBase();
  if (!base) { setSt('err', '未配置桥接地址，无法探测版本。先在 popup 填好地址并连上服务端。'); return; }
  try {
    const resp = await fetch(base + '/mcp/services/cdp-bridge/assets/chrome-extension/version', { cache: 'no-store' });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    latestVer = String((await resp.json()).version || '');
  } catch (e) {
    setSt('err', '探测版本失败：' + (e && e.message ? e.message : e));
    return;
  }
  document.getElementById('verLatest').textContent = latestVer ? 'v' + latestVer : '未知';
  if (cmpVersion(curVer, latestVer) >= 0) {
    setSt('ok', '已是最新版本');
    document.getElementById('btn').disabled = true;
  } else {
    setSt('', '发现新版本，点「升级」开始。');
  }
}

// 简易 IndexedDB kv：FileSystemDirectoryHandle 是结构化克隆对象，只能存 IDB
//（chrome.storage 只收 JSON 基本类型）。扩展 reload 不会清 IDB，句柄跨升级复用。
function extUpdIdb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open('tmwd-ext-upgrade', 1);
    req.onupgradeneeded = () => req.result.createObjectStore('kv');
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}
async function extUpdIdbGet(key) {
  const db = await extUpdIdb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('kv', 'readonly');
    const r = tx.objectStore('kv').get(key);
    r.onsuccess = () => resolve(r.result || null);
    r.onerror = () => reject(r.error);
  });
}
async function extUpdIdbSet(key, value) {
  const db = await extUpdIdb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('kv', 'readwrite');
    tx.objectStore('kv').put(value, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

async function ensureExtDirHandle() {
  let handle = await extUpdIdbGet(EXT_UPD_DIR_KEY).catch(() => null);
  if (handle) {
    const perm = await handle.queryPermission({ mode: 'readwrite' });
    if (perm !== 'granted') {
      // requestPermission 需要用户手势：调用链从「升级」click 直接进来，此时仍在
      // 手势窗口内（先拿目录再下载，顺序故意如此——别白拉一遍 1MB 清单）。
      const granted = await handle.requestPermission({ mode: 'readwrite' });
      if (granted !== 'granted') return null;
    }
    return handle;
  }
  handle = await window.showDirectoryPicker({ mode: 'readwrite' });
  // 校验选中的确实是本扩展目录：读 manifest.json 比对 name，防止选错目录
  // 之后清理步骤把别人的文件删了。
  try {
    const mf = await (await handle.getFileHandle('manifest.json')).getFile();
    const meta = JSON.parse(await mf.text());
    if (meta.name !== EXT_MANIFEST_NAME) throw new Error('name mismatch');
  } catch (_) {
    throw new Error('所选目录不是本扩展的目录（未找到匹配的 manifest.json），请选择解压后的扩展文件夹');
  }
  await extUpdIdbSet(EXT_UPD_DIR_KEY, handle);
  return handle;
}

// 递归收集目录下现有文件（相对路径），按白名单后缀筛出可清理项。
async function collectExtDirFiles(dir, prefix, out) {
  for await (const [name, handle] of dir.entries()) {
    const rel = prefix ? prefix + '/' + name : name;
    if (handle.kind === 'directory') {
      if (EXT_UPD_KEEP_DIRS.has(name)) continue;
      await collectExtDirFiles(handle, rel, out);
    } else if (EXT_UPD_DEL_EXTS.has(name.slice(name.lastIndexOf('.')).toLowerCase())) {
      out.push(rel);
    }
  }
}

async function runExtUpgrade() {
  const btn = document.getElementById('btn');
  btn.disabled = true;
  try {
    // ① 目录句柄（手势内完成授权/选择）
    setSt('', '准备扩展目录…');
    let dir;
    try {
      dir = await ensureExtDirHandle();
    } catch (e) {
      setSt('err', (e && e.message) ? e.message : '未能获取扩展目录');
      btn.disabled = false;
      return;
    }
    if (!dir) { setSt('err', '未授予目录写入权限，升级取消'); btn.disabled = false; return; }
    // ② 拉全量文件清单
    setSt('', '下载新版本文件…');
    const base = await extHttpBase();
    if (!base) throw new Error('桥接地址丢失');
    const resp = await fetch(base + '/mcp/services/cdp-bridge/assets/chrome-extension/files', { cache: 'no-store' });
    if (!resp.ok) throw new Error('获取更新清单失败（HTTP ' + resp.status + '）');
    const data = await resp.json();
    const files = Array.isArray(data.files) ? data.files : [];
    if (!files.length) throw new Error('更新清单为空，服务端可能未就绪');
    const targetVer = String(data.version || latestVer || '');
    // ③ 清理旧文件：新清单里没有的（且在白名单后缀内）删掉，避免残留旧 js 继续
    //    被 Chrome 加载。
    setSt('', '清理旧文件…');
    const stale = [];
    await collectExtDirFiles(dir, '', stale);
    const incoming = new Set(files.map((f) => f.path));
    for (const rel of stale) {
      if (incoming.has(rel)) continue;
      try { await dir.removeEntry(rel); } catch (_) { /* 已不存在/只读：忽略 */ }
    }
    // ④ 逐个写入；manifest.json 排最后——中断时版本号不假升，重跑升级即自愈。
    setSt('', '写入新版本文件…（' + files.length + ' 个，请稍候）');
    const ordered = files.slice().sort((a, b) => (a.path === 'manifest.json') - (b.path === 'manifest.json'));
    for (const f of ordered) {
      const parts = String(f.path).split('/');
      const name = parts.pop();
      let d = dir;
      for (const seg of parts) d = await d.getDirectoryHandle(seg, { create: true });
      const fh = await d.getFileHandle(name, { create: true });
      const bin = atob(String(f.content || ''));
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      const w = await fh.createWritable();
      await w.write(bytes);
      await w.close();
    }
    // 校验：回读 manifest.json 的 version，确认写进去的就是目标版本。
    try {
      const mf = await (await dir.getFileHandle('manifest.json')).getFile();
      const meta = JSON.parse(await mf.text());
      if (targetVer && String(meta.version || '') !== targetVer) {
        throw new Error('写入版本 ' + meta.version + ' ≠ 目标 ' + targetVer);
      }
    } catch (e) {
      throw new Error('写入后校验失败：' + (e && e.message ? e.message : e));
    }
    // ⑤ 重载扩展：本窗口随之关闭，磁盘新代码即刻生效。
    setSt('ok', '升级完成（v' + targetVer + '），正在重载扩展…');
    setTimeout(() => { try { chrome.runtime.reload(); } catch (_) {} }, 800);
  } catch (e) {
    setSt('err', (e && e.message) ? e.message : '升级失败，请重试');
    btn.disabled = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('btn').addEventListener('click', () => void runExtUpgrade());
  void checkVersion();
});
