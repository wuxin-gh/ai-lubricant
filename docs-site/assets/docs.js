/* Ai Lubricant 文档站 — 渐进增强脚本（无依赖） */
(function () {
  'use strict';

  var root = document.documentElement;
  var stored = localStorage.getItem('docs-theme');
  var prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  root.setAttribute('data-theme', stored || (prefersDark ? 'dark' : 'light'));

  function updateThemeLabel() {
    var btn = document.getElementById('theme-toggle');
    if (btn) btn.textContent = root.getAttribute('data-theme') === 'dark' ? '☀ 浅色' : '☾ 深色';
  }

  document.addEventListener('DOMContentLoaded', function () {
    updateThemeLabel();

    var themeBtn = document.getElementById('theme-toggle');
    if (themeBtn) {
      themeBtn.addEventListener('click', function () {
        var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
        root.setAttribute('data-theme', next);
        localStorage.setItem('docs-theme', next);
        updateThemeLabel();
      });
    }

    var printBtn = document.getElementById('print-page');
    if (printBtn) printBtn.addEventListener('click', function () { window.print(); });

    var navBtn = document.getElementById('nav-toggle');
    var sidebar = document.querySelector('.sidebar');
    if (navBtn && sidebar) {
      navBtn.addEventListener('click', function () {
        var isOpen = sidebar.classList.toggle('open');
        navBtn.setAttribute('aria-expanded', String(isOpen));
      });
    }

    // 按当前文件名高亮侧边栏链接；file:// 与 HTTP 均可用。
    var current = window.location.pathname.split('/').pop() || 'index.html';
    document.querySelectorAll('.sidebar nav a').forEach(function (link) {
      var target = (link.getAttribute('href') || '').split('#')[0];
      if (target === current) link.classList.add('active');
    });

    // 为每个 pre 增加复制按钮。失败时不影响文档阅读。
    document.querySelectorAll('pre').forEach(function (pre) {
      var wrap = document.createElement('div');
      wrap.className = 'code-block';
      pre.parentNode.insertBefore(wrap, pre);
      wrap.appendChild(pre);

      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'copy-btn';
      button.textContent = '复制';
      button.setAttribute('aria-label', '复制代码');
      button.addEventListener('click', function () {
        var text = pre.textContent || '';
        var done = function () {
          button.textContent = '已复制';
          window.setTimeout(function () { button.textContent = '复制'; }, 1400);
        };
        if (navigator.clipboard && window.isSecureContext) {
          navigator.clipboard.writeText(text).then(done).catch(function () {});
        } else {
          var area = document.createElement('textarea');
          area.value = text;
          area.style.position = 'fixed';
          area.style.opacity = '0';
          document.body.appendChild(area);
          area.select();
          try { document.execCommand('copy'); done(); } catch (_) {}
          document.body.removeChild(area);
        }
      });
      wrap.appendChild(button);
    });

    // 标题锚点。
    document.querySelectorAll('h2[id], h3[id]').forEach(function (heading) {
      var link = document.createElement('a');
      link.className = 'anchor';
      link.href = '#' + heading.id;
      link.textContent = '#';
      link.setAttribute('aria-label', '链接到本节');
      heading.appendChild(link);
    });

    initShots();
  });

  // ---- 截图占位与 lightbox -------------------------------------------------
  // 每个 .shot 同时含 <img> 与 .pending 占位。图片能加载 → 移除占位；
  // 加载失败（截图尚未采集）→ 移除图片与放大按钮，只留占位说明。
  // 这样缺图时文档依然可正常发布，补图后无需改 HTML。

  var gallery = [];

  function initShots() {
    document.querySelectorAll('.shot').forEach(function (shot) {
      var img = shot.querySelector('img');
      var pending = shot.querySelector('.pending');
      var opener = shot.querySelector('.shot-open');
      if (!img) return;

      var fail = function () {
        if (opener) opener.remove();
        else img.remove();
      };
      var ok = function () {
        if (pending) pending.remove();
        registerShot(shot, img, opener);
      };

      if (img.complete) {
        // naturalWidth 为 0 表示解码失败/文件不存在。
        if (img.naturalWidth > 0) ok();
        else fail();
      } else {
        img.addEventListener('load', ok, { once: true });
        img.addEventListener('error', fail, { once: true });
      }
    });
  }

  function registerShot(shot, img, opener) {
    if (!opener) return;
    var cap = shot.querySelector('figcaption');
    var entry = { src: img.getAttribute('src'), alt: img.getAttribute('alt') || '', caption: cap ? cap.textContent.trim() : '' };
    gallery.push(entry);
    var index = gallery.length - 1;
    opener.addEventListener('click', function () { openLightbox(index); });
  }

  var lb = null;
  var lbIndex = 0;
  var lastFocus = null;

  function buildLightbox() {
    var box = document.createElement('div');
    box.className = 'lightbox';
    box.hidden = true;
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-label', '截图预览');
    box.innerHTML =
      '<button class="lb-close" type="button" aria-label="关闭预览">✕</button>' +
      '<button class="lb-prev" type="button" aria-label="上一张">‹</button>' +
      '<button class="lb-next" type="button" aria-label="下一张">›</button>' +
      '<img alt=""><div class="lb-cap"></div>';
    document.body.appendChild(box);

    box.addEventListener('click', function (event) {
      if (event.target === box) closeLightbox();
    });
    box.querySelector('.lb-close').addEventListener('click', closeLightbox);
    box.querySelector('.lb-prev').addEventListener('click', function () { step(-1); });
    box.querySelector('.lb-next').addEventListener('click', function () { step(1); });
    return box;
  }

  function renderLightbox() {
    var entry = gallery[lbIndex];
    if (!entry) return;
    var img = lb.querySelector('img');
    img.setAttribute('src', entry.src);
    img.setAttribute('alt', entry.alt);
    lb.querySelector('.lb-cap').textContent = entry.caption;
    var multi = gallery.length > 1;
    lb.querySelector('.lb-prev').hidden = !multi;
    lb.querySelector('.lb-next').hidden = !multi;
  }

  function openLightbox(index) {
    if (!lb) lb = buildLightbox();
    lbIndex = index;
    lastFocus = document.activeElement;
    renderLightbox();
    lb.hidden = false;
    document.body.classList.add('lb-open');
    lb.querySelector('.lb-close').focus();
    document.addEventListener('keydown', onKey);
  }

  function closeLightbox() {
    if (!lb || lb.hidden) return;
    lb.hidden = true;
    document.body.classList.remove('lb-open');
    document.removeEventListener('keydown', onKey);
    if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
  }

  function step(delta) {
    if (!gallery.length) return;
    lbIndex = (lbIndex + delta + gallery.length) % gallery.length;
    renderLightbox();
  }

  function onKey(event) {
    if (event.key === 'Escape') closeLightbox();
    else if (event.key === 'ArrowLeft') step(-1);
    else if (event.key === 'ArrowRight') step(1);
  }
})();
