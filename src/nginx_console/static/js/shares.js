/* Shared certificates: hovering the link icon highlights every block that uses the same lineage.
 *
 * Progressive: the icon's `title` already names them, so with no JavaScript the reader still knows
 * which blocks share the certificate. This only adds the visual link between them.
 */
(function () {
  "use strict";

  var links = document.querySelectorAll(".share-link");
  for (var i = 0; i < links.length; i += 1) { wire(links[i]); }

  function wire(link) {
    var names = (link.getAttribute("data-shares") || "").split("|");
    var cards = [];
    var all = document.querySelectorAll(".blockcard");
    for (var c = 0; c < all.length; c += 1) {
      var name = all[c].getAttribute("data-block") || "";
      if (names.indexOf(name) >= 0) { cards.push(all[c]); }
    }
    if (!cards.length) { return; }

    function mark(on) {
      for (var i = 0; i < cards.length; i += 1) {
        /* classList, not className: the card's classes are the server's own. */
        cards[i].classList.toggle("highlight", on);
      }
    }

    link.addEventListener("mouseenter", function () { mark(true); });
    link.addEventListener("mouseleave", function () { mark(false); });
    link.addEventListener("focus", function () { mark(true); });
    link.addEventListener("blur", function () { mark(false); });
  }
})();
