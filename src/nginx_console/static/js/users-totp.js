/* User admin forms: ask for the TOTP code in one dialog, then submit the original action.
 *
 * The page is rendered with the code field already in the dialog and each action form marked
 * `data-totp="1"` (only while the 20-minute change window is closed). Submitting such a form is
 * intercepted: its fields become hidden inputs in the dialog's form, which is then posted to the
 * same URL. With the window open the forms are ordinary and this file is not even loaded.
 */
(function () {
  "use strict";

  var dialog = document.getElementById("totp-dialog");
  var target = document.getElementById("totp-form");
  if (!dialog || !target) { return; }
  if (typeof dialog.showModal !== "function") { return; }

  var what = document.getElementById("totp-what");
  var fields = document.getElementById("totp-fields");
  var code = target.querySelector('input[name="totp"]');
  var forms = document.querySelectorAll('form[data-totp="1"]');
  var i;

  function open(form) {
    var action = form.getAttribute("action");
    if (!action) { return; }
    target.setAttribute("action", action);
    fields.innerHTML = "";
    new FormData(form).forEach(function (value, name) {
      if (name === "totp") { return; }
      var hidden = document.createElement("input");
      hidden.type = "hidden";
      hidden.name = name;
      hidden.value = value;
      fields.appendChild(hidden);
    });
    what.textContent = form.getAttribute("data-totp-label") || "Confirm this change";
    code.value = "";
    dialog.showModal();
    code.focus();
  }

  for (i = 0; i < forms.length; i += 1) {
    (function (form) {
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        open(form);
      });
    }(forms[i]));
  }
})();
