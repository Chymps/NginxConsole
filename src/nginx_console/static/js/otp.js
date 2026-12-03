/* A form that asks for a one-time code cannot be submitted until it has six digits.
 *
 * Progressive, and deliberately one-way: the server renders the button enabled, so the form still
 * works with JavaScript off (the server validates the code anyway). With this file the button
 * starts disabled and turns on the moment a complete code is typed — a wrong code is refused by
 * the server, but an empty field never reaches it.
 */
(function () {
  "use strict";

  var inputs = document.querySelectorAll('input[name="totp"]');
  for (var i = 0; i < inputs.length; i += 1) { wire(inputs[i]); }

  function wire(input) {
    var form = input.closest ? input.closest("form") : null;
    if (!form) { return; }
    var buttons = form.querySelectorAll('button:not([type="button"])');
    if (!buttons.length) { return; }

    function sync() {
      var digits = (input.value || "").replace(/\D+/g, "").slice(0, 6);
      if (digits !== input.value) { input.value = digits; }
      var ready = digits.length === 6;
      for (var b = 0; b < buttons.length; b += 1) { buttons[b].disabled = !ready; }
    }

    input.addEventListener("input", sync);
    input.addEventListener("keydown", function (event) {
      /* Enter must not slip past a half-typed code either. */
      if (event.key === "Enter" && !/^\d{6}$/.test(input.value || "")) { event.preventDefault(); }
    });
    sync();
  }
})();
