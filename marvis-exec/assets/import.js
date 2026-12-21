// macOS 登录态导入：Chromium v10 cookie（钥匙串解密）+ beacon 日志里的 36 位 qimei36。
const fs = require('fs')
const path = require('path')
const os = require('os')
const crypto = require('crypto')
const cp = require('child_process')

const DATA = path.join(os.homedir(), 'Library/Application Support/com.tencent.mac.marvis')
const LOGS = path.join(os.homedir(), 'Library/Logs/com.tencent.mac.marvis')
const NAMES = ['accesstoken', 'openid', 'refreshtoken', 'logintype']

function keyHex() {
  const pw = cp.execFileSync('security', ['find-generic-password', '-s', 'Marvis Safe Storage', '-w'],
    { encoding: 'utf8', timeout: 40000 }).trim()
  return crypto.pbkdf2Sync(pw, 'saltysalt', 1003, 16, 'sha1')
}

function dec(enc, k) {
  if (!enc || enc.length < 4 || enc.subarray(0, 3).toString('latin1') !== 'v10') return ''
  const d = crypto.createDecipheriv('aes-128-cbc', k, Buffer.alloc(16, 0x20))
  let out = Buffer.concat([d.update(enc.subarray(3)), d.final()])
  const pad = out[out.length - 1]
  if (pad >= 1 && pad <= 16 && out.subarray(-pad).every((b) => b === pad)) out = out.subarray(0, out.length - pad)
  if (out.length > 32 && out.toString('utf8').includes('\ufffd')) out = out.subarray(32)
  return out.toString('utf8')
}

function readCookies() {
  const src = path.join(DATA, 'Cookies')
  if (!fs.existsSync(src)) throw new Error('没找到客户端 Cookies（这台没装/没登录 Marvis）')
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mvex-'))
  const dst = path.join(dir, 'Cookies')
  fs.copyFileSync(src, dst)
  for (const s of ['-wal', '-shm']) {
    if (fs.existsSync(src + s)) fs.copyFileSync(src + s, dst + s)
  }
  // sqlite3 命令行**不认**「? 占位符 + 额外 argv」——那是数据库 API 的用法。CLI 的签名是
  // sqlite3 [OPTIONS] FILENAME [SQL]，多出来的参数会被当成又一条 SQL 去解析，直接报
  // `Parse error in 4th command line argument: near "accesstoken"` 并以 exit 7 退出
  // （2026-12-08 线上实报：登录好了却一直导入失败）。
  // 名字是我们自己的常量，按字面量内联、单引号按 SQL 规则转义即可。
  const lit = (s) => "'" + String(s).replace(/'/g, "''") + "'"
  const sql = 'select name, value, hex(encrypted_value) from cookies where name in (' +
    NAMES.map(lit).join(',') + ')'
  let out = ''
  try {
    out = cp.execFileSync('sqlite3', ['-json', dst, sql], { encoding: 'utf8', timeout: 20000 })
  } finally {
    // 成功失败都要清临时目录：读到一半抛错时之前会留下 mvex-* 残骸
    fs.rmSync(dir, { recursive: true, force: true })
  }
  const rows = JSON.parse(out || '[]')
  const res = {}
  let k = null
  for (const r of rows) {
    let v = r.value || ''
    if (!v && r['hex(encrypted_value)']) {
      if (!k) k = keyHex()
      v = dec(Buffer.from(r['hex(encrypted_value)'], 'hex'), k)
    }
    if (v) res[r.name] = v
  }
  return res
}

function readQimei36() {
  if (!fs.existsSync(LOGS)) return ''
  const hits = new Map()
  const re = /qimei36\W{0,4}([0-9a-f]{36})\b/gi
  for (const f of fs.readdirSync(LOGS)) {
    if (!f.endsWith('.log') || !f.toLowerCase().includes('beacon')) continue
    let text = ''
    try {
      const st = fs.statSync(path.join(LOGS, f))
      if (st.size > 40 * 1024 * 1024) continue
      text = fs.readFileSync(path.join(LOGS, f), 'utf8').slice(-2000000)
    } catch { continue }
    let m
    while ((m = re.exec(text)) !== null) {
      const v = m[1].toLowerCase()
      hits.set(v, (hits.get(v) || 0) + 1)
    }
  }
  if (!hits.size) return ''
  return [...hits.entries()].sort((a, b) => b[1] - a[1])[0][0]
}

function main() {
  const ck = readCookies()
  const openid = ck.openid || ''
  const token = ck.accesstoken || ''
  if (!openid || !token) throw new Error('Cookies 里没有 openid/accesstoken——先在客户端登录')
  const q36 = readQimei36()
  if (!q36) throw new Error('取不到 36 位 qimei36（客户端日志缺失）——在客户端发一句话后重试')
  const lt = (ck.logintype || '').toUpperCase()
  // device_guid 与 qimei36 在本机客户端上**就是同一个值**（2026-12-10 实测
  // beacon_init 日志：guid=...　qimei36=... 完全相同，keychain 里 q16 与 q36 也相同）。
  // 之前两行分开写看着像笔误，其实是真值，保留但加注释避免以后被误改。
  const out = {
    openid,
    access_token: token,
    refresh_token: ck.refreshtoken || '',
    device_guid: q36,
    qimei36: q36,
    login_type: lt === 'WX' ? 'WX' : 'QC',
    // 导入发生在哪台机器，就是哪台机器的客户端：平台必须跟着走，
    // 否则 Mac 上导入的号会带 clientPlatform=Windows，指纹与真机自相矛盾。
    client_platform: process.platform === 'darwin' ? 'Mac' : 'Windows',
    os_version: process.platform === 'darwin' ? 'Mac OS X 15.5' : 'Windows-10-10.0.26100',
  }
  process.stdout.write(JSON.stringify(out))
}

try { main() } catch (e) { console.error(String((e && e.message) || e)); process.exit(7) }