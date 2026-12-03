/* A one-time code field: accept it however it arrives, and only let the form go when it is complete.
 *
 * Codes arrive as `594046`, `594 046` or `594-046` depending on the authenticator, so this file
 * never truncates or rewrites what you type — it counts the *digits* and normalises them at submit.
 * That is what used to go wrong: `maxlength="6"` cut a pasted "594 046" down to "594 04", the
 * digit stripper then left five digits, and the button stayed disabled as if the paste had failed.
 *
 * Progressive and one-way: the server renders the button enabled, so the form still works with
 * JavaScript off, and the server validates the code regardless.
 */
(function () {
  "use strict";

  var inputs = document.querySelectorAll('input[name="totp"]');
  for (var i = 0; i < inputs.length; i += 1) { wire(inputs[i]); }

  function digitsOf(value) {
    return (value || "").replace(/\D+/g, "");
  }

  function wire(input) {
    var form = input.closest ? input.closest("form") : null;
    if (!form) { return; }
    var buttons = form.querySelectorAll('button:not([type="button"])');
    var note = form.querySelector ? form.querySelector(".otp-note") : null;

    function sync() {
      var digits = digitsOf(input.value);
      var ready = digits.length === 6;
      for (var b = 0; b < buttons.length; b += 1) { buttons[b].disabled = !ready; }
      if (note) {
        /* Say why it is not accepted, instead of looking like it ignored the paste. */
        note.hidden = ready || !input.value || digits.length === input.value.trim().length;
      }
    }

    input.addEventListener("input", sync);
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && digitsOf(input.value).length !== 6) {
        event.preventDefault();
      }
    });
    form.addEventListener("submit", function () {
      /* "594 046" is a valid code; submit it as "594046". */
      if (digitsOf(input.value).length === 6) { input.value = digitsOf(input.value); }
    });
    sync();
  }
})();
