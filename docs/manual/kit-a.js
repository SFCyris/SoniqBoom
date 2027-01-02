/* SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
   SPDX-License-Identifier: AGPL-3.0-or-later

   Guide kit, package "a": stagger indexes for the search-box mock-up's
   operator chips, so they pop in one after another when it scrolls into
   view (kit-a.css; nothing animates under reduced motion). Loaded after
   kit.js; the page reads fine without it. */
(function () {
  "use strict";
  Array.prototype.forEach.call(document.querySelectorAll(".a-sops"), function (box) {
    Array.prototype.forEach.call(box.children, function (c, i) { c.style.setProperty("--i", i); });
  });
})();
