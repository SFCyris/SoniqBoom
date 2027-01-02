/* SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
   SPDX-License-Identifier: AGPL-3.0-or-later

   Package "h" (use-cases.html): stagger the steps of each .h-steps stepper as
   it scrolls into view. Without this script, or with reduced motion, every
   step simply shows. Loaded after kit.js. */
(function () {
  "use strict";
  var lists = Array.prototype.slice.call(document.querySelectorAll("ol.h-steps"));
  lists.forEach(function (ol) {
    Array.prototype.slice.call(ol.children).forEach(function (li, i) { li.style.setProperty("--i", i); });
  });
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduce || !("IntersectionObserver" in window)) return;
  var io = new IntersectionObserver(function (es) {
    es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); } });
  }, { rootMargin: "0px 0px -10% 0px", threshold: 0 });
  lists.forEach(function (ol) { io.observe(ol); });
})();
