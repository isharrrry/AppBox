/* ============================================================================
   ui.js：控制台浏览器侧通用交互（零延迟悬停提示）。
   只做与框架无关的 DOM 辅助，主题与品牌由 apphub-theme 插件负责。
   ========================================================================== */
(function () {
  'use strict';

  /**
   * 0 延迟悬停提示。
   *
   * 为什么不用 CSS 的 ::after：侧栏是 overflow-y:auto 的滚动容器，按规范
   * 另一轴会被算成 auto，绝对定位的提示会被裁在侧栏里，还会撑出横向滚动条。
   * 这里把提示做成挂在 body 上的 position:fixed 元素，用视口坐标定位，
   * 不受任何滚动容器裁剪，也不参与侧栏的宽高计算。
   *
   * 两类来源：
   *   1. [data-tip]：收纳态图标、图标按钮等显式提示；展开态文字已可见，不重复弹。
   *   2. td / th / Element Plus 的 .cell：只有内容真的被裁掉（scrollWidth 或
   *      scrollHeight 超出可视区）才提示，能完整显示就不打扰。
   */
  var tipEl = null;
  var tipTarget = null;

  function ensureTip() {
    if (tipEl) return tipEl;
    tipEl = document.createElement('div');
    tipEl.className = 'as-tip';
    tipEl.setAttribute('role', 'tooltip');
    document.body.appendChild(tipEl);
    return tipEl;
  }

  /** 取单元格被裁掉后看不到的文字；没有裁切返回空串。 */
  function clippedText(el) {
    var clipped = el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
    if (!clipped) return '';
    var text = (el.textContent || '').replace(/\s+/g, ' ').trim();
    // 超长文本截断：提示是辅助，不是正文阅读器，避免一屏放不下。
    return text.length > 400 ? text.slice(0, 400) + '…' : text;
  }

  function tipText(el) {
    var explicit = el.getAttribute('data-tip');
    if (explicit) {
      // 展开态的文字本来就看得见，再弹一次只会挡住右边的内容。
      var aside = el.closest('.sidebar');
      if (aside && !aside.classList.contains('is-collapsed')) return '';
      return explicit;
    }
    if (el.matches('td, th, .el-table .cell')) return clippedText(el);
    return '';
  }

  /** 默认放右边；右边放不下改左边；两边都放不下就放下方并夹在视口内。 */
  function place(el) {
    var r = el.getBoundingClientRect();
    var tip = ensureTip();
    var tw = tip.offsetWidth;
    var th = tip.offsetHeight;
    var gap = 8;
    var x = r.right + gap;
    var y = r.top + (r.height - th) / 2;

    if (x + tw > window.innerWidth - 8) x = r.left - tw - gap;
    if (x < 8) {
      x = Math.min(Math.max(8, r.left), Math.max(8, window.innerWidth - tw - 8));
      y = r.bottom + 6;
    }
    if (y < 8) y = 8;
    if (y + th > window.innerHeight - 8) y = window.innerHeight - th - 8;

    tip.style.left = x + 'px';
    tip.style.top = y + 'px';
  }

  function showTip(el) {
    var text = tipText(el);
    if (!text) { hideTip(); return; }
    tipTarget = el;
    var tip = ensureTip();
    tip.textContent = text;
    tip.classList.add('is-on');
    // 先显示再量尺寸：display:none 时 offsetWidth 为 0，定位会算错。
    place(el);
  }

  function hideTip() {
    tipTarget = null;
    if (tipEl) tipEl.classList.remove('is-on');
  }

  function tipCandidate(node) {
    return node && node.closest
      ? node.closest('[data-tip], td, th, .el-table .cell')
      : null;
  }

  // 用事件委托：页面重渲染和切页都会替换 DOM，不值得逐个绑定。
  document.addEventListener('mouseover', function (e) {
    var el = tipCandidate(e.target);
    if (el === tipTarget) return;
    if (el) showTip(el); else hideTip();
  });

  document.addEventListener('mouseout', function (e) {
    var el = tipCandidate(e.target);
    if (!el) return;
    // 在单元格内部从文字移到图标不算离开，否则提示会闪。
    if (e.relatedTarget && el.contains(e.relatedTarget)) return;
    hideTip();
  });

  document.addEventListener('focusin', function (e) {
    var el = tipCandidate(e.target);
    if (el) showTip(el);
  });
  document.addEventListener('focusout', hideTip);
  // 滚动或改窗口大小时元素位置已经变了，宁可先收起，不要留一条错位的提示。
  document.addEventListener('scroll', hideTip, true);
  window.addEventListener('resize', hideTip);

  window.ASTip = { hide: hideTip };
})();
