/* One file for every behaviour; the CSP is `default-src 'self'`, so nothing inline.
 *
 * Each widget is an init function called from the bottom of this file. Never `return`
 * from the top level: a page without one widget (no job log, no switcher) must still
 * get the others wired. That is exactly how the dialogs once came to lose their close
 * buttons on every page except the job page.
 */
(function () {
  "use strict";

  /* ---------- site switcher (Vercel-style quick nav) ---------- */
  function initSwitcher() {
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
      var current = null;
      if (path.indexOf("/sites/") === 0) {
        current = list.querySelector('.sw-item[href="' + path + '"]');
      }
      if (current) {
        label.textContent = current.querySelector(".sw-name").textContent;
        current.style.background = "rgba(79,142,247,.12)";
      }
    }
  }

  /* ---------- live job output ---------- */
  function initJobLog() {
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
  }

  /* ---------- native dialogs (progressive: the trigger is a link without JS) ---------- */
  /* Query parameters that exist only to open a dialog. They are stripped again once the
   * dialog closes, so a refresh does not reopen it and the URL stays shareable. */
  var OPEN_PARAMS = ["rename", "add", "issue", "addblock"];

  function clearOpenParams() {
    if (!window.history || !window.history.replaceState) { return; }
    var search = window.location.search || "";
    if (search.length < 2) { return; }
    var parts = search.slice(1).split("&");
    var kept = [];
    var seen = 0;
    for (var i = 0; i < parts.length; i += 1) {
      if (!parts[i]) { continue; }
      seen += 1;
      var key = decodeURIComponent(parts[i].split("=")[0]);
      if (OPEN_PARAMS.indexOf(key) < 0) { kept.push(parts[i]); }
    }
    if (kept.length === seen) { return; }
    var url = window.location.pathname + (kept.length ? "?" + kept.join("&") : "");
    window.history.replaceState(null, "", url + (window.location.hash || ""));
  }

  function openDialog(dialog) {
    if (dialog.open) { return; }
    dialog.showModal();
    var first = dialog.querySelector("textarea, input:not([type=hidden])");
    if (first) { first.focus(); }
  }

  function closeDialog(dialog) {
    if (typeof dialog.close === "function") { dialog.close(); }
    else { dialog.removeAttribute("open"); }
    clearOpenParams();
  }

  /* A click on the dialog element itself, outside its box, is a click on the backdrop. */
  function onClickBackdrop(dialog, event) {
    if (event.target !== dialog || typeof dialog.getBoundingClientRect !== "function") { return; }
    var box = dialog.getBoundingClientRect();
    var inside = event.clientX >= box.left && event.clientX <= box.right &&
                 event.clientY >= box.top && event.clientY <= box.bottom;
    if (!inside) { closeDialog(dialog); }
  }

  function initDialogs() {
    var dialogs = document.querySelectorAll("dialog");
    var i;

    for (i = 0; i < dialogs.length; i += 1) {
      /* Esc, the backdrop click and a form's own close all end up here */
      dialogs[i].addEventListener("close", clearOpenParams);
      dialogs[i].addEventListener("click", onClickBackdrop.bind(null, dialogs[i]));
    }

    /* The server renders `open` on a dialog reached through `?rename=`/`?add=`/... so the
     * link still works with JS off. Such a dialog is not modal: no backdrop, Esc does
     * nothing and the page behind stays live. Promote it to a real modal on load. */
    for (i = 0; i < dialogs.length; i += 1) {
      if (dialogs[i].open && typeof dialogs[i].showModal === "function") {
        dialogs[i].removeAttribute("open");
        dialogs[i].showModal();
      }
    }

    var openers = document.querySelectorAll("[data-dialog]");
    for (i = 0; i < openers.length; i += 1) {
      openers[i].addEventListener("click", function (event) {
        var dialog = document.getElementById(this.getAttribute("data-dialog"));
        if (!dialog || typeof dialog.showModal !== "function") { return; }
        event.preventDefault();
        openDialog(dialog);
      });
    }

    var closers = document.querySelectorAll("[data-close]");
    for (i = 0; i < closers.length; i += 1) {
      closers[i].addEventListener("click", function (event) {
        var dialog = this.closest ? this.closest("dialog") : null;
        if (!dialog) { return; }
        event.preventDefault();
        closeDialog(dialog);
      });
    }
  }

  /* ---------- overview: the domains table (filter and page locally, never reload) ---------- */
  /* Every domain is already in the page, sorted by expiry server-side. Filtering and the
     15-row page happen here; the form stays a working GET so it still narrows without JS. */
  function initDomainTable() {
    var body = document.getElementById("domains-body");
    var input = document.getElementById("domain-filter");
    var count = document.getElementById("domain-count");
    var form = document.getElementById("domain-filter-form");
    if (!body || !input) { return; }

    var rows = body.querySelectorAll("tr");
    var PAGE = 15;

    function render() {
      var query = (input.value || "").trim().toLowerCase();
      var total = rows.length;
      var matched = 0;
      var shown = 0;
      for (var i = 0; i < rows.length; i += 1) {
        var haystack = (rows[i].getAttribute("data-search") || "").toLowerCase();
        var hit = !query || haystack.indexOf(query) >= 0;
        if (hit) { matched += 1; }
        var visible = hit && shown < PAGE;
        if (visible) { shown += 1; }
        rows[i].hidden = !visible;
      }
      if (!count) { return; }
      if (matched === 0) {
        count.textContent = "\u201c" + query + "\u201d matches no domain";
      } else if (!query) {
        count.textContent = total > PAGE
          ? "showing the first " + PAGE + " of " + total + " domains \u2014 filter to narrow it"
          : total + " domain" + (total === 1 ? "" : "s") + ", soonest expiry first";
      } else if (matched > PAGE) {
        count.textContent = "showing the first " + PAGE + " of " + matched +
          " matches \u2014 narrow the filter";
      } else {
        count.textContent = matched + " of " + total + " domains match \u201c" + query + "\u201d";
      }
    }

    input.addEventListener("input", render);
    if (form) {
      /* Enter in the filter must not reload the page: the filtering is already local. */
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        render();
      });
    }
    render();
  }

  initSwitcher();
  initJobLog();
  initDialogs();
  initDomainTable();
})();
