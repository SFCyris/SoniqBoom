/* SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
   SPDX-License-Identifier: AGPL-3.0-or-later

   User-guide component kit: tabs, copy buttons, scroll-in reveals, drawers
   that open from a link, and the reference page's filter. No dependencies,
   offline-safe; works without it too (tabs then show their first panel,
   drawers stay plain <details>). */
(function () {
  "use strict";
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } }

  /* ── Tabs ─────────────────────────────────────────────────────────── */
  $$(".tabs").forEach(function (box) {
    var list = box.querySelector(".tablist");
    var tabs = $$('[role="tab"]', list);
    if (!tabs.length) return;
    var ink = document.createElement("span"); ink.className = "ink"; list.appendChild(ink);
    var key = box.dataset.tabs ? "sbguide-tab-" + box.dataset.tabs : null;
    function place(t) { ink.style.width = t.offsetWidth + "px"; ink.style.transform = "translateX(" + (t.offsetLeft - 5) + "px)"; }
    function select(t, focus, animate) {
      tabs.forEach(function (x) {
        var on = x === t, p = document.getElementById(x.getAttribute("aria-controls"));
        x.setAttribute("aria-selected", on ? "true" : "false");
        x.tabIndex = on ? 0 : -1;
        if (!p) return;
        p.hidden = !on;
        if (on && animate && !reduce) { p.classList.remove("enter"); void p.offsetWidth; p.classList.add("enter"); }
        if (on) $$(".term.type, .board, .flow", p).forEach(function (el) { el.classList.add("in"); });
      });
      place(t);
      if (focus) t.focus();
      if (key) store(key, t.id);
    }
    tabs.forEach(function (t, i) {
      t.addEventListener("click", function () { select(t, false, true); });
      t.addEventListener("keydown", function (e) {
        var j = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : null;
        if (j === null) return;
        e.preventDefault(); select(tabs[(j + tabs.length) % tabs.length], true, true);
      });
    });
    var saved = key && store(key), first = tabs[0];
    tabs.forEach(function (t) { if (t.id === saved) first = t; });
    select(first, false, false);
    window.addEventListener("resize", function () { place(tabs.filter(function (t) { return t.getAttribute("aria-selected") === "true"; })[0]); });
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { place(tabs.filter(function (t) { return t.getAttribute("aria-selected") === "true"; })[0]); });
  });

  /* ── Copy buttons on terminals: copy the commands, not the comments ── */
  $$(".term").forEach(function (term) {
    var btn = term.querySelector(".term-copy");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var text = $$(".ln", term).filter(function (l) { return !l.classList.contains("cm"); }).map(function (l) {
        var c = l.cloneNode(true);
        $$(".p, .c, .cursor", c).forEach(function (n) { n.remove(); });
        return c.textContent.replace(/\s+$/, "");
      }).join("\n");
      function done() {
        var label = btn.querySelector("span");
        btn.classList.add("done"); if (label) label.textContent = "Copied";
        setTimeout(function () { btn.classList.remove("done"); if (label) label.textContent = "Copy"; }, 1600);
      }
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, function () {});
      else { var ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0"; document.body.appendChild(ta); ta.select(); try { document.execCommand("copy"); done(); } catch (e) {} ta.remove(); }
    });
  });

  /* ── Stagger indexes + scroll-in reveals ──────────────────────────── */
  $$(".term .ln").forEach(function (l) { var all = $$(".ln", l.parentNode); l.style.setProperty("--i", all.indexOf(l)); });
  $$(".board").forEach(function (b) { $$(".led", b).forEach(function (l, i) { l.style.setProperty("--i", i); }); });
  $$(".flow").forEach(function (f) { var li = $$(":scope > li", f); f.style.setProperty("--n", li.length); li.forEach(function (l, i) { l.style.setProperty("--i", i); }); });
  var watched = $$(".reveal, .term.type, .board, .flow");
  if (reduce || !("IntersectionObserver" in window)) watched.forEach(function (el) { el.classList.add("in"); });
  else {
    var io = new IntersectionObserver(function (es) {
      es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); } });
    }, { rootMargin: "0px 0px -12% 0px", threshold: 0.12 });
    watched.forEach(function (el) { io.observe(el); });
    /* A fast scroll (scrollbar drag, End key, some Firefox builds) can carry an element
       past the viewport between observer checks; reveal anything that is in view or
       already above it, so nothing waits hidden for a return trip. */
    var sweepQueued = false;
    function sweep() {
      sweepQueued = false;
      var limit = window.innerHeight * 0.92, left = 0;
      watched.forEach(function (el) {
        if (el.classList.contains("in")) return;
        left++;
        if (el.getBoundingClientRect().top < limit) { el.classList.add("in"); io.unobserve(el); left--; }
      });
      if (!left) window.removeEventListener("scroll", onSweep);
    }
    function onSweep() { if (!sweepQueued) { sweepQueued = true; requestAnimationFrame(sweep); } }
    window.addEventListener("scroll", onSweep, { passive: true });
    window.addEventListener("load", onSweep);
  }

  /* ── Pause looping animations while their section is off screen ───── */
  if (!reduce && "IntersectionObserver" in window) {
    var idleIo = new IntersectionObserver(function (es) {
      es.forEach(function (e) { e.target.classList.toggle("idle", !e.isIntersecting); });
    }, { rootMargin: "200px 0px 200px 0px" });
    $$("main section, main .hero, main article").forEach(function (s) { idleIo.observe(s); });
  }

  /* ── Drawers: a link to #id opens that drawer (and its group) ─────── */
  function openFromHash() {
    var id = decodeURIComponent(location.hash.slice(1));
    if (!id) return;
    var el = document.getElementById(id);
    if (!el) return;
    var d = el.closest("details");
    while (d) { d.open = true; d = d.parentElement && d.parentElement.closest("details"); }
    if (el.tagName === "DETAILS") {
      el.hidden = false; var g = el.closest(".ref-group"); if (g) g.hidden = false;
      el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash");
      requestAnimationFrame(function () { el.scrollIntoView({ block: "start", behavior: reduce ? "auto" : "smooth" }); });
    }
  }
  window.addEventListener("hashchange", openFromHash);
  openFromHash();
  window.addEventListener("beforeprint", function () { $$("details").forEach(function (d) { d.dataset.wasOpen = d.open ? "1" : ""; d.open = true; }); });
  window.addEventListener("afterprint", function () { $$("details").forEach(function (d) { d.open = d.dataset.wasOpen === "1"; }); });

  /* ── Reference page: filter drawers as you type ───────────────────── */
  var find = document.getElementById("ref-find");
  if (find) {
    var drawers = $$("details.drawer"), groups = $$(".ref-group"), count = document.getElementById("ref-count");
    drawers.forEach(function (d) { d.dataset.text = d.textContent.toLowerCase(); });
    function unmark() { $$("mark.hit").forEach(function (m) { m.replaceWith(document.createTextNode(m.textContent)); }); $$("details.drawer").forEach(function (d) { d.normalize(); }); }
    function mark(root, q) {
      var walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null), nodes = [], n;
      while ((n = walk.nextNode())) if (n.nodeValue.toLowerCase().indexOf(q) >= 0 && !n.parentNode.closest("script,style,mark")) nodes.push(n);
      nodes.slice(0, 60).forEach(function (t) {
        var i = t.nodeValue.toLowerCase().indexOf(q); if (i < 0) return;
        var hit = t.splitText(i); hit.splitText(q.length);
        var m = document.createElement("mark"); m.className = "hit"; m.textContent = hit.nodeValue; hit.replaceWith(m);
      });
    }
    var timer = 0;
    function apply() {
      var q = find.value.trim().toLowerCase(), shown = 0;
      unmark();
      drawers.forEach(function (d) {
        var hit = !q || d.dataset.text.indexOf(q) >= 0;
        d.hidden = !hit; if (hit) shown++;
        if (q && hit) { if (!d.open) { d.open = true; d.dataset.fopen = "1"; } if (q.length > 1) mark(d, q); }
        else if (!q && d.dataset.fopen) { d.open = false; delete d.dataset.fopen; }
      });
      groups.forEach(function (g) { g.hidden = !$$("details.drawer", g).some(function (d) { return !d.hidden; }); });
      if (count) count.textContent = q ? shown + " of " + drawers.length + " topics" : drawers.length + " topics";
    }
    find.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(apply, 120); });
    find.addEventListener("keydown", function (e) { if (e.key === "Escape") { find.value = ""; apply(); } });
    document.addEventListener("keydown", function (e) {
      if (e.key === "/" && document.activeElement !== find && !/input|textarea/i.test((document.activeElement || {}).tagName || "")) { e.preventDefault(); find.focus(); }
    });
    $$("[data-drawers]").forEach(function (b) {
      b.addEventListener("click", function () { var open = b.dataset.drawers === "open"; drawers.forEach(function (d) { if (!d.hidden) d.open = open; }); });
    });
    apply();
  }
})();
