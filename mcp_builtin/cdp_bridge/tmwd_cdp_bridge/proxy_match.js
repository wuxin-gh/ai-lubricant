// proxy_match.js — PAC 通配/正则匹配语义的唯一实现。
//
// compileAutoPac 生成的 PAC 脚本里有内建的 shExpMatch / hostWild / safeRe；但
// 扩展页面（proxy_window）与 service worker 里这些内建函数不存在。为让「匹配测试」
// 的静态推演与真实 PAC 判定**同一份语义**（不漂移），把这三件套抽到这里：
// 由 background.js（importScripts）与 proxy_window.html（<script>）共用。
//
// 只放纯函数，不碰 chrome.*，方便 Node 打桩直接加载测。

// shExpMatch：glob 语义，* 匹配任意序列、? 匹配单字符，其余字面量转义。
function proxyShExpMatch(str, pat) {
  let re = '';
  for (const ch of String(pat)) {
    if (ch === '*') re += '.*';
    else if (ch === '?') re += '.';
    else re += /[.*+?^${}()|[\]\\]/.test(ch) ? '\\' + ch : ch;
  }
  try { return new RegExp('^' + re + '$').test(String(str)); } catch (_) { return false; }
}

// hostWild：与 PAC prelude 里的 hostWild 同判——'*.example.com' 覆盖裸域 + 子域
//（裸域补等值），其余走纯 shExpMatch。
function proxyHostWild(h, p) {
  if (p.length > 2 && p.charCodeAt(0) === 42 && p.charCodeAt(1) === 46 && p.indexOf('*', 2) < 0) {
    return proxyShExpMatch(h, p) || h === p.slice(2);
  }
  return proxyShExpMatch(h, p);
}

// safeRe：非法 regex 退化为永不匹配（与 PAC prelude 的 safeRe 同语义）。
function proxySafeReTest(pat, s) {
  try { return new RegExp(pat).test(s); } catch (_) { return false; }
}