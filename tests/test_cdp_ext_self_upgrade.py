"""扩展自升级（popup + 独立窗口）静态断言。

CDP 扩展无构建步骤（chrome://extensions 直接加载），改错了没有编译期护栏，
静态断言是它唯一的回归网。钉住四条关键不变量：

1. 版本探测走 bridgeUrl 同源的轻量 /version 接口，探测失败静默（popup）。
2. 升级流程在独立窗口 upgrade.html/upgrade.js——popup 一失焦（目录选择器/
   任何点击）就被 Chrome 销毁，选目录+写文件必须跑在常驻窗口里。
3. 写入前先清理不在新清单里的旧文件（白名单后缀），manifest.json 最后写
   ——中断时版本号不假升，重跑升级即自愈；写完回读 manifest 校验版本。
4. 目录句柄存 IndexedDB（FileSystemDirectoryHandle 只能进 IDB），选中目录先
   校验 manifest.json 的 name，防清理误伤。
"""
from __future__ import annotations

from pathlib import Path

_EXT = (
    Path(__file__).resolve().parent.parent
    / "mcp_builtin" / "cdp_bridge" / "tmwd_cdp_bridge"
)


def _popup_js() -> str:
    return (_EXT / "popup.js").read_text(encoding="utf-8")


def _popup_html() -> str:
    return (_EXT / "popup.html").read_text(encoding="utf-8")


def _upgrade_js() -> str:
    return (_EXT / "upgrade.js").read_text(encoding="utf-8")


def _upgrade_html() -> str:
    return (_EXT / "upgrade.html").read_text(encoding="utf-8")


def _background_js() -> str:
    return (_EXT / "background.js").read_text(encoding="utf-8")


def test_update_check_uses_version_endpoint_and_stays_silent_on_failure():
    src = _popup_js()
    assert "/mcp/services/cdp-bridge/assets/chrome-extension/version" in src
    # 探测失败/未配置：静默返回，不弹错误打扰
    assert "catch (_) { return; }" in src


def test_upgrade_lives_in_dedicated_window_not_popup():
    popup = _popup_js()
    up = _upgrade_js()
    # popup 只做探测 + 开窗，不做文件写入
    assert "ext_upgrade_open" in popup
    assert "createWritable" not in popup
    assert "showDirectoryPicker" not in popup
    # 独立窗口承担完整流程
    assert "/mcp/services/cdp-bridge/assets/chrome-extension/files" in up
    assert "createWritable" in up
    assert "showDirectoryPicker" in up
    assert "chrome.runtime.reload()" in up
    # background 提供开窗命令（windows.create，popup 型独立窗口常驻不失焦）
    bg = _background_js()
    assert "ext_upgrade_open" in bg
    assert "chrome.windows.create" in bg
    # 升级页面 UI 存在
    html = _upgrade_html()
    assert 'id="btn"' in html
    assert 'id="st"' in html


def test_upgrade_writes_manifest_last_and_cleans_stale_files():
    src = _upgrade_js()
    # manifest.json 排序到最后：中断时旧版本号仍在，重跑自愈
    assert "manifest.json" in src
    assert "(a.path === 'manifest.json') - (b.path === 'manifest.json')" in src
    # 清理阶段：不在新清单里的旧文件删除，且跳过 .git/__pycache__
    assert "EXT_UPD_KEEP_DIRS" in src
    assert "EXT_UPD_DEL_EXTS" in src
    assert ".git" in src and "__pycache__" in src
    # 写入用 File System Access 原子写
    assert "createWritable" in src
    # 写完回读 manifest.json 校验版本，防止假升级
    assert "写入后校验失败" in src


def test_dir_handle_persisted_in_idb_and_validated():
    src = _upgrade_js()
    # 句柄复用走 IndexedDB（chrome.storage 存不了结构化克隆对象）
    assert "indexedDB.open" in src
    assert "showDirectoryPicker" in src
    # 选错目录防护：读 manifest.json 校验扩展名
    assert "EXT_MANIFEST_NAME" in src
    assert "name mismatch" in src
    assert "queryPermission" in src and "requestPermission" in src


def test_popup_has_update_card_ui():
    html = _popup_html()
    assert 'id="extUpdCard"' in html
    assert 'id="extUpdBtn"' in html
    assert 'id="extUpdStatus"' in html
    # 打开 popup 即检测
    assert "initExtUpgrade();" in _popup_js()
