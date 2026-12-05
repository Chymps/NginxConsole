/* The native <dialog>s: open, close, Esc, the backdrop, and cleaning up the URL.
 *
 * Progressive by design: every trigger is a link (`?rename=`, `?add=`, `?addblock=`, `?issue=`,
 * `?disable=`, `?enable=`, `?restore=` + host, `?remove=`) and the server renders the dialog
 * `open`, so the
 * link works with JS off. With JS on, a dialog
 * opened that way is promoted to a real modal — it then gets a backdrop, Esc and focus, none of
 * which a server-rendered `open` dialog has.
 */
(function () {
  "use strict";

  /* Query parameters that exist only to open a dialog. They are stripped again once the dialog
   * closes, so a refresh does not reopen it and the URL stays shareable. */
  var OPEN_PARAMS = ["rename", "add", "issue", "addblock", "disable", "enable", "restore", "host",
                     "remove"];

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

  var dialogs = document.querySelectorAll("dialog");
  var i;

  for (i = 0; i < dialogs.length; i += 1) {
    /* Esc, the backdrop click and a form's own close all end up here */
    dialogs[i].addEventListener("close", clearOpenParams);
    dialogs[i].addEventListener("click", onClickBackdrop.bind(null, dialogs[i]));
  }

  /* The server renders `open` on a dialog reached through `?rename=`/`?add=`/... so the link
   * still works with JS off. Such a dialog is not modal: no backdrop, Esc does nothing and the
   * page behind stays live. Promote it to a real modal on load. */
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
})();
