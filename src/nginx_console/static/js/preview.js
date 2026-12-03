/* The preview timeline: one step open at a time, click a step to read its details.
 *
 * Progressive, in the direction that matters: the server renders every step body visible, so with
 * no JavaScript the whole plan is still readable. This file collapses it to one pane and lets a
 * click move between steps.
 */
(function () {
  "use strict";

  var lists = document.querySelectorAll(".timeline");
  for (var l = 0; l < lists.length; l += 1) { wire(lists[l]); }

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

    /* open the first step that needs the user, so the thing they must do is what they see */
    var first = 0;
    for (var j = 0; j < steps.length; j += 1) {
      if ((steps[j].getAttribute("class") || "").indexOf("manual") >= 0) { first = j; break; }
    }
    list.setAttribute("data-js", "1");
    select(first);
  }
})();
