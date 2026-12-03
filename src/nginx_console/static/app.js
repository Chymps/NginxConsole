/* Live job output. Kept in a file, not inline, so the CSP stays `default-src 'self'`. */
(function () {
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
})();
