// Verify the Capy cloud actually has this device registered & connected.
// Usage: CAPY_LOGIN='<Copy all as cURL 整段>' node check-device.ts
//
// It runs the SAME flow as the verified spec (_ensure_device_locked): derive login
// (Clerk JWT -> org -> capy_ key), then GET /orgs/{orgId}/devices and print every
// device Capy sees — id, name, connected — so we can see whether our device is there.
import { deriveLogin, mintJwt, appRequest } from '../capy/src/login.ts'

const loginBlob = (process.env.CAPY_LOGIN ?? '').trim()
if (!loginBlob) {
  console.error('请设置 CAPY_LOGIN（Copy all as cURL 整段）')
  process.exit(2)
}

const derived = await deriveLogin(loginBlob)
const jwt = await mintJwt(derived.clientJwt, derived.sessionId)
console.log('账号:', derived.accountId)
console.log('orgId:', derived.orgId)

const raw = await appRequest(jwt, 'GET', `/orgs/${encodeURIComponent(derived.orgId)}/devices`)
const items = Array.isArray(raw)
  ? raw
  : raw && typeof raw === 'object' && Array.isArray((raw as { items?: unknown }).items)
    ? (raw as { items: unknown[] }).items
    : []

console.log(`\nGET /orgs/{org}/devices => ${items.length} 台设备`)
if (items.length === 0) {
  console.log('（云端没有任何已配对设备）')
  console.log('原始响应:', JSON.stringify(raw).slice(0, 600))
}
for (const item of items) {
  if (!item || typeof item !== 'object') continue
  const rec = item as Record<string, unknown>
  console.log(`  - id=${String(rec.id ?? '')}  name=${String(rec.name ?? rec.hostname ?? '')}  connected=${String(rec.connected)}${rec.status ? `  status=${String(rec.status)}` : ''}`)
}
