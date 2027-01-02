/* SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
   SPDX-License-Identifier: AGPL-3.0-or-later

   Package "g" additions to the guide kit (the history pages): stagger
   indexes for the era timeline, LED bars and family-tree links, scroll-in
   for the storage diagram, and the "Open every history" / "Close all"
   buttons. No dependencies; without it every drawer is a plain <details>
   and the diagrams show at rest. */
(function () {
  "use strict";
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  $$(".g-era").forEach(function (e) { $$("ul > li", e).forEach(function (li, i) { li.style.setProperty("--i", i); }); });
  $$(".g-bars").forEach(function (b) { $$(".t i", b).forEach(function (el, i) { el.style.setProperty("--i", i); }); });
  $$(".g-lane ol").forEach(function (o) { $$(":scope > li", o).forEach(function (li, i) { li.style.setProperty("--i", i); }); });
  $$(".g-tape").forEach(function (t) { $$("i", t).forEach(function (el, i) { el.style.setProperty("--j", i); }); });

  var watched = $$(".g-store");
  if (reduce || !("IntersectionObserver" in window)) watched.forEach(function (el) { el.classList.add("in"); });
  else {
    var io = new IntersectionObserver(function (es) {
      es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); } });
    }, { rootMargin: "0px 0px -10% 0px", threshold: 0.1 });
    watched.forEach(function (el) { io.observe(el); });
  }

  $$("[data-g-drawers]").forEach(function (b) {
    b.addEventListener("click", function () {
      var open = b.getAttribute("data-g-drawers") === "open";
      $$("details.g-more").forEach(function (d) { d.open = open; });
    });
  });
})();
