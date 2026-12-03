/* The site switcher: the quick-nav panel in the sidebar, with "/" and cmd/ctrl-K.
 *
 * One widget per file. Each file under static/js is self-contained, wires itself at the bottom,
 * and may return early — a page without *this* widget cannot affect the others. That is the
 * lesson from the days when all widgets shared one file and a top-level `return` in the job-log
 * section left every dialog's close button unattached (tests/app/app_js.test.mjs pins it).
 */
(function () {
  "use strict";

  var toggle = document.getElementById("switcher-toggle");
  var panel = document.getElementById("switcher");
  var filter = document.getElementById("switcher-filter");
  var label = document.getElementById("switcher-label");
  var list = document.getElementById("switcher-list");
  if (!toggle || !panel) { return; }

  function closePanel() {
    panel.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
  }

  function openPanel() {
    panel.hidden = false;
    toggle.setAttribute("aria-expanded", "true");
    if (filter) { filter.value = ""; applyFilter(""); filter.focus(); }
  }

  function applyFilter(q) {
    if (!list) { return null; }
    q = (q || "").toLowerCase();
    var items = list.querySelectorAll(".sw-item");
    var first = null;
    for (var i = 0; i < items.length; i += 1) {
      var haystack = (items[i].getAttribute("data-search") || items[i].textContent).toLowerCase();
      var hit = haystack.indexOf(q) >= 0;
      items[i].style.display = hit ? "" : "none";
      if (hit && !first) { first = items[i]; }
    }
    return first;
  }

  toggle.addEventListener("click", function (event) {
    event.stopPropagation();
    if (panel.hidden) { openPanel(); } else { closePanel(); }
  });
  document.addEventListener("click", function (event) {
    if (!panel.hidden && !panel.contains(event.target) && event.target !== toggle) {
      closePanel();
    }
  });

  if (filter) {
    filter.addEventListener("input", function () { applyFilter(filter.value); });
    filter.addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        var first = applyFilter(filter.value);
        if (first) { window.location.href = first.getAttribute("href"); }
        event.preventDefault();
      }
      if (event.key === "Escape") { closePanel(); }
    });
  }

  /* open with "/" or cmd/ctrl-k, like the dashboards people are used to */
  document.addEventListener("keydown", function (event) {
    var active = document.activeElement;
    var typing = !!active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName);
    if ((event.key === "/" && !typing) || ((event.metaKey || event.ctrlKey) && event.key === "k")) {
      event.preventDefault();
      openPanel();
    }
  });

  /* the page you are on, shown in the switcher button and highlighted in the list */
  if (label && list) {
    var path = window.location.pathname;
    var current = path.indexOf("/sites/") === 0
      ? list.querySelector('.sw-item[href="' + path + '"]')
      : null;
    if (current) {
      label.textContent = current.querySelector(".sw-name").textContent;
      current.style.background = "rgba(79,142,247,.12)";
    }
  }
})();
