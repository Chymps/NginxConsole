/* The timeline: one step open at a time, click a step to read its details.
 *
 * Progressive, in the direction that matters: the server renders every step body visible, so with
 * no JavaScript the whole plan is still readable. This file collapses it to one pane, keeps the
 * step that is *current* open across the page's self-refresh, and lets a click move between steps.
 *
 * "Current" is a state, not a preference: the step that failed first (its reason is what the
 * operator came to read), then the step waiting on the operator (that is the task in progress, and
 * it stays open while the check runs and after it fails), then the first step that has not run yet,
 * and only for a finished chain the first step.
 *
 * This used to look for a `manual` class, which no longer exists — every step rendered as "open the
 * first one", which is the same bug the classes were renamed to avoid.
 */
(function () {
  "use strict";

  var ORDER = ["failed", "waiting", "running", "pending"];

  var lists = document.querySelectorAll(".timeline");
  for (var l = 0; l < lists.length; l += 1) { wire(lists[l]); }

  function states(step) {
    return " " + (step.getAttribute("class") || "") + " ";
  }

  function stateOf(step) {
    var classes = states(step);
    var known = ["running", "waiting", "pending", "done", "failed", "skipped"];
    for (var i = 0; i < known.length; i += 1) {
      if (classes.indexOf(" " + known[i] + " ") >= 0) { return known[i]; }
    }
    return "";
  }

  function currentIndex(steps) {
    for (var o = 0; o < ORDER.length; o += 1) {
      for (var i = 0; i < steps.length; i += 1) {
        if (stateOf(steps[i]) === ORDER[o]) { return i; }
      }
    }
    return 0;
  }

  function wire(list) {
    var steps = list.querySelectorAll(".step");
    if (!steps.length) { return; }

    function select(index) {
      for (var i = 0; i < steps.length; i += 1) {
        var body = steps[i].querySelector(".step-body");
        var head = steps[i].querySelector(".step-head");
        var open = i === index;
        if (body) { body.hidden = !open; }
        if (head) { head.setAttribute("aria-expanded", open ? "true" : "false"); }
        steps[i].setAttribute("data-open", open ? "1" : "0");
      }
    }

    for (var i = 0; i < steps.length; i += 1) {
      (function (index, step) {
        var head = step.querySelector(".step-head");
        if (head) {
          head.addEventListener("click", function () { select(index); });
        }
      }(i, steps[i]));
    }

    list.setAttribute("data-js", "1");
    select(currentIndex(steps));
  }
})();
