/* SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
   SPDX-License-Identifier: AGPL-3.0-or-later

   Package "c" additions to the guide kit: scroll-in classes for the ladder,
   keycap groups, family tiles, shuffle deck, tuner dial and meter, and the
   reference page's filterable format matrix (a search box plus family chips;
   ?f=<family> and ?q=<text> in the address preselect them). No dependencies;
   without it the matrix is a plain full table. */
(function () {
  "use strict";
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  /* ── Stagger indexes + scroll-in ──────────────────────────────────── */
  $$(".c-ladder").forEach(function (l) { $$(":scope > li", l).forEach(function (li, i) { li.style.setProperty("--i", i); li.setAttribute("data-n", i + 1); }); });
  $$(".c-kgroup").forEach(function (g) { $$(".c-k", g).forEach(function (k, i) { k.style.setProperty("--i", i); }); });
  $$(".c-tiles").forEach(function (t) { $$(":scope > .c-tile", t).forEach(function (el, i) { el.style.setProperty("--i", i); }); });
  $$(".c-meter").forEach(function (m) { $$("i", m).forEach(function (el, i) { el.style.setProperty("--i", i); }); });
  var watched = $$(".c-ladder, .c-kgroup, .c-tiles, .c-deck, .c-dial, .c-meter");
  if (reduce || !("IntersectionObserver" in window)) watched.forEach(function (el) { el.classList.add("in"); });
  else {
    var io = new IntersectionObserver(function (es) {
      es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); } });
    }, { rootMargin: "0px 0px -10% 0px", threshold: 0.1 });
    watched.forEach(function (el) { io.observe(el); });
  }

  /* ── Format matrix: filter rows by text and family ────────────────── */
  $$(".c-matrix").forEach(function (box) {
    var input = box.querySelector(".c-mfind input");
    var chips = $$(".c-fams button", box);
    var rows = $$("tbody tr", box);
    var count = box.querySelector(".c-mcount");
    var empty = box.querySelector(".c-mempty");
    if (!input || !rows.length) return;
    var fam = "";
    rows.forEach(function (r) {
      r.dataset.t = r.textContent.toLowerCase().replace(/\s+/g, " ");
      // The file names a row lists, bare: ".mod" -> "mod", "mod.*" -> "mod".
      r.dataset.c = " " + $$("td:nth-child(2) code", r).map(function (c) {
        return c.textContent.toLowerCase().replace(/^\./, "").replace(/\.\*$/, "");
      }).join(" ") + " ";
    });
    // Family counts on the chips, from the rows themselves.
    chips.forEach(function (b) {
      var f = b.dataset.f || "", n = f ? rows.filter(function (r) { return r.dataset.f === f; }).length : rows.length;
      var s = document.createElement("span"); s.textContent = " " + n; b.appendChild(s);
    });
    function apply() {
      var q = input.value.trim().toLowerCase().replace(/\s+/g, " "), shown = 0;
      // ".mod" and "mod" both find the suffix: a leading dot is optional.
      var q2 = q.charAt(0) === "." ? q.slice(1) : q;
      // "song.fc13" / "fc13.song": the name before or after the dot also counts.
      var parts = q2.indexOf(".") > 0 && q2.indexOf(" ") < 0 ? q2.split(".").filter(Boolean) : [];
      rows.forEach(function (r) {
        var t = r.dataset.t;
        var txt = !q2 || t.indexOf(q2) >= 0 || parts.some(function (p) { return r.dataset.c.indexOf(" " + p + " ") >= 0; });
        var hit = (!fam || r.dataset.f === fam) && txt;
        r.hidden = !hit; if (hit) shown++;
      });
      chips.forEach(function (b) { b.setAttribute("aria-pressed", (b.dataset.f || "") === fam ? "true" : "false"); });
      if (count) count.textContent = shown === rows.length ? rows.length + " rows" : shown + " of " + rows.length + " rows";
      if (empty) empty.hidden = shown > 0;
    }
    var timer = 0;
    input.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(apply, 100); });
    input.addEventListener("keydown", function (e) { if (e.key === "Escape") { input.value = ""; apply(); } });
    chips.forEach(function (b) { b.addEventListener("click", function () { fam = b.dataset.f || ""; apply(); }); });
    var params = new URLSearchParams(location.search);
    var pf = params.get("f"), pq = params.get("q");
    if (pf && chips.some(function (b) { return b.dataset.f === pf; })) fam = pf;
    if (pq) input.value = pq;
    // The page-wide topic filter searches every row: show them all for it.
    var topic = document.getElementById("ref-find");
    if (topic) topic.addEventListener("input", function () { if (fam) { fam = ""; apply(); } });
    apply();
  });
})();
