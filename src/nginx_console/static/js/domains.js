/* The overview's domains table: filter and page in the browser, never reload.
 *
 * Every domain is already in the page, sorted by expiry server-side, and the section head
 * carries the total. The <form> stays a working GET, so without this file the same filtering
 * still happens on the server; with it, typing narrows the rows and the count line explains how
 * many of the total are showing.
 *
 * Loaded only by the overview page.
 */
(function () {
  "use strict";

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
})();
