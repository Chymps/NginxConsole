/* One file for both behaviours; the CSP is `default-src 'self'`, so nothing inline. */
(function () {
  /* ---------- site switcher (Vercel-style quick nav) ---------- */
  var toggle = document.getElementById("switcher-toggle");
  var panel = document.getElementById("switcher");
  var filter = document.getElementById("switcher-filter");
  var label = document.getElementById("switcher-label");
  var list = document.getElementById("switcher-list");

  function closePanel() {
    if (!panel) { return; }
    panel.hidden = true;
    if (toggle) { toggle.setAttribute("aria-expanded", "false"); }
  }

  function openPanel() {
    if (!panel) { return; }
    panel.hidden = false;
    if (toggle) { toggle.setAttribute("aria-expanded", "true"); }
    if (filter) { filter.value = ""; applyFilter(""); filter.focus(); }
  }

  function applyFilter(q) {
    if (!list) { return; }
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

  if (toggle && panel) {
    toggle.addEventListener("click", function (event) {
      event.stopPropagation();
      if (panel.hidden) { openPanel(); } else { closePanel(); }
    });
    document.addEventListener("click", function (event) {
      if (!panel.hidden && !panel.contains(event.target) && event.target !== toggle) {
        closePanel();
      }
    });
  }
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
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if ((event.key === "/" && !typing) || ((event.metaKey || event.ctrlKey) && event.key === "k")) {
      event.preventDefault();
      openPanel();
    }
  });

  /* the page you are on, shown in the switcher button and highlighted in the list */
  if (label && list) {
    var path = window.location.pathname;
    var current = null;
    if (path.indexOf("/sites/") === 0) {
      current = list.querySelector('.sw-item[href="' + path + '"]');
    }
    if (current) {
      label.textContent = current.querySelector(".sw-name").textContent;
      current.style.background = "rgba(79,142,247,.12)";
    }
  }

  /* ---------- live job output ---------- */
  var log = document.getElementById("log");
  if (!log || !window.EventSource) { return; }
  var job = log.dataset.job;
  var status = log.dataset.status;
  if (status !== "queued" && status !== "running") { return; }

  var source = new EventSource("/jobs/" + job + "/stream");
  var lines = 0;
  source.onmessage = function (event) {
    var payload;
    try { payload = JSON.parse(event.data); } catch (e) { return; }
    if (payload.line !== undefined) {
      if (lines === 0) { log.textContent = ""; }
      log.textContent += payload.line + "\n";
      log.scrollTop = log.scrollHeight;
      lines += 1;
    }
    if (payload.status && ["succeeded", "failed", "cancelled"].indexOf(payload.status) >= 0) {
      source.close();
      window.setTimeout(function () { window.location.reload(); }, 600);
    }
  };
  source.onerror = function () { source.close(); };
  /* ---------- native dialogs (progressive: the trigger is a link without JS) ---------- */
  var openers = document.querySelectorAll("[data-dialog]");
  for (var i = 0; i < openers.length; i += 1) {
    openers[i].addEventListener("click", function (event) {
      var target = document.getElementById(this.getAttribute("data-dialog"));
      if (target && typeof target.showModal === "function") {
        event.preventDefault();
        target.showModal();
        var first = target.querySelector("textarea, input:not([type=hidden])");
        if (first) { first.focus(); }
      }
    });
  }
  var closers = document.querySelectorAll("[data-close]");
  for (var k = 0; k < closers.length; k += 1) {
    closers[k].addEventListener("click", function () {
      var dialog = this.closest("dialog");
      if (dialog) { dialog.close(); }
    });
  }
  if (window.location.hash === "#add-names" || window.location.search.indexOf("add=1") >= 0) {
    var auto = document.getElementById("add-names-dialog");
    if (auto && typeof auto.showModal === "function" && !auto.open) { auto.showModal(); }
  }
})();
