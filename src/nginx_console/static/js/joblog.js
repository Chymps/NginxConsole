/* Live job output: tails /jobs/{id}/stream into the <pre id="log"> on the job page.
 *
 * Self-contained, like every file under static/js: it finds no #log (or no EventSource) and
 * returns, and nothing else on the page is affected.
 */
(function () {
  "use strict";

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
    if (payload.reset) {
      /* The stored tail rolled over: the server sends the whole window again, so replace
       * rather than append. */
      log.textContent = payload.text || "";
      log.scrollTop = log.scrollHeight;
      lines = 1;
      return;
    }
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
})();
