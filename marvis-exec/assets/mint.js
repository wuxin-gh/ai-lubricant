// uskey 出票：加载客户端自带的 beacon_napi.node，按 bus_info 现签。
// 参数: node mint.js <module> <appKey> <appVer> <busId> <busInfo>
const [modPath, appKey, appVer, busId, busInfo] = process.argv.slice(2)
let mod
try {
  mod = require(modPath)
} catch (e) {
  console.error("require: " + e.message)
  process.exit(3)
}
const rc = mod.init(appKey, appVer)
if (rc !== 0 && rc !== undefined) {
  console.error("init rc=" + rc)
  process.exit(4)
}
const out = mod.getUskey(busId, busInfo)
const s = out == null ? '' : String(out)
if (!s || s === 'null') {
  console.error("uskey empty")
  process.exit(5)
}
process.stdout.write(s)