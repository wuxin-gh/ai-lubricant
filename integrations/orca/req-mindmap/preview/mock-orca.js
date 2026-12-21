// 预览 harness 的 mock `window.orca`：按 preview/snapshot.json 回放真实 worker 响应。
// 必须作为普通 <script> 在 panel.bundle.js 之前加载。
;(function () {
  var params = new URLSearchParams(location.search)
  var theme = params.get('theme') === 'light' ? 'light' : 'dark'
  document.documentElement.dataset.theme = theme
  document.documentElement.classList.toggle('light', theme === 'light')
  document.documentElement.classList.toggle('dark', theme === 'dark')

  var themeHandlers = []
  var requestLog = []
  var snapshotPromise = fetch('./snapshot.json')
    .then(function (r) {
      if (!r.ok) throw new Error('snapshot HTTP ' + r.status)
      return r.json()
    })
    .then(function (snap) {
      window.__previewSnapshotMeta = snap.meta
      return snap
    })
    .catch(function (err) {
      window.__previewSnapshotError = String(err)
      throw err
    })

  function lookup(snap, name, input) {
    var h = snap.handlers
    var key = name + '|' + JSON.stringify(input === undefined ? null : input)
    if (Object.prototype.hasOwnProperty.call(h, key)) return h[key]
    // 宽容匹配：忽略未传的 input / search 的 limit
    if (name === 'stats' && h['stats|null']) return h['stats|null']
    if (name === 'tree.root' && input == null && h['tree.root|null']) return h['tree.root|null']
    if (name === 'search' && input && typeof input.q === 'string') {
      var k2 = 'search|' + JSON.stringify({ q: input.q, limit: 30 })
      if (h[k2]) return h[k2]
    }
    return {
      ok: false,
      error: {
        code: 'snapshot_miss',
        message: '预览快照未包含该请求：' + name + ' ' + JSON.stringify(input || null) + '（请运行 node scripts/export-preview.mjs 重新导出）'
      }
    }
  }

  // 预览环境不真写工作区：open.editor 返回一个合成的「已打开」结果，让侧栏按钮在预览里也能演示。
  var OPEN_EDITOR_MOCK = {
    ok: true,
    opened: true,
    workspaceId: 'preview',
    workspacePath: '/Users/wuxin/Desktop/work',
    relativePath: '.reqmind.reqmap',
    path: '/Users/wuxin/Desktop/work/.reqmind.reqmap',
    created: false
  }

  window.orca = {
    plugin: {
      request: function (name, input) {
        if (name === 'open.editor') return Promise.resolve(OPEN_EDITOR_MOCK)

        var started = performance.now()
        return snapshotPromise.then(function (snap) {
          var response = lookup(snap, name, input)
          var took = Math.round((performance.now() - started) * 10) / 10
          requestLog.push({ name: name, input: input, tookMs: took, ok: !!response.ok })
          return response
        })
      }
    },
    on: function (event, handler) {
      if (event === 'theme' && typeof handler === 'function') {
        themeHandlers.push(handler)
        setTimeout(function () {
          handler({ colorScheme: theme })
        }, 0)
      }
      return function () {}
    },
    __requests: requestLog,
    __theme: theme
  }

  // 模拟自定义编辑器 frame：Orca 在 editor frame 会注入 orca.document（面板没有）。
  //   ?editor=1   编辑区全宽模式（面板隐藏「在编辑区打开」，显示「全宽模式」徽标）
  //   ?sidebar=1  强制侧栏面板（即使窗口很宽也走紧凑尺寸）
  var editorMode = params.get('editor') === '1' && params.get('sidebar') !== '1'
  if (editorMode) {
    var docHandlers = []
    window.orca.document = {
      get: function () {
        return Promise.resolve({ path: '.reqmind.reqmap', text: '{"reqMindmap":1}\n', language: 'json' })
      },
      onDidChange: function (handler) {
        docHandlers.push(handler)
        return function () {
          var i = docHandlers.indexOf(handler)
          if (i >= 0) docHandlers.splice(i, 1)
        }
      }
    }
    window.orca.__documentHandlers = docHandlers
  }
})()
