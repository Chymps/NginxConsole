/* Copy buttons: `data-copy` holds the text, the button says "Copied" for a moment.
 *
 * Progressive: without this file the record is still on screen as text, so the fallback is "select
 * and copy". `navigator.clipboard` needs a secure context — localhost and https both are, which is
 * the only way this app is served.
 */
(function () {
  "use strict";

  var buttons = document.querySelectorAll("[data-copy]");
  for (var i = 0; i < buttons.length; i += 1) { wire(buttons[i]); }

  function wire(button) {
    var label = button.textContent;
    button.addEventListener("click", function () {
      var text = button.getAttribute("data-copy") || "";
      var clipboard = navigator.clipboard;
      if (clipboard && clipboard.writeText) { clipboard.writeText(text); }
      button.textContent = "Copied";
      window.setTimeout(function () { button.textContent = label; }, 1200);
    });
  }
})();
