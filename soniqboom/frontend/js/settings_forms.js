// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_forms.js — unsaved changes in Settings' grouped forms (the ones with
 * their own Save or Apply button: SID options, endings, MIDI synths, engine
 * paths, the HVSC folder, the conversion- and remote-cache sizes, the Discogs
 * token, the IGDB credentials, Watchtower, Sign-in, FTP pools, scrobble tokens).
 * Imported by admin.js only; no DOM lookups of its own (tests:
 * tests/js/settings_forms.test.mjs).
 *
 * A form is a list of fields and the values it was last filled with or saved
 * as (its baseline).  It has unsaved changes while any field differs from the
 * baseline — typing a value back clears them.  A form with unsaved changes is
 * never refilled (``fill`` skips it): a tab switch or a poll that re-reads the
 * server no longer throws away what was typed.  ``restore`` puts the baseline
 * back (Discard), then runs the last fill that was skipped meanwhile, so the
 * form shows what the server holds now.  ``onState(key, dirty)`` is told
 * whenever a form's state flips.
 *
 * A save goes through ``save``: once the server took it, the fields as the
 * save left them are the baseline (a save may empty a secret field or draw
 * the form again) — except a field typed in while it was under way
 * (``noteEdit``) and not rewritten by the save since: its baseline is the
 * value sent, so what was typed stays unsaved.  A Discard while a save is
 * under way waits for its answer: saved, the form shows the baseline the
 * save left; refused, the one from before.  One save of a form at a time: a
 * second ``save`` meanwhile waits for the first, then saves what is still
 * unsaved.  ``whenSaved`` waits for every save under way (Settings' leave
 * question before a restart or a sign-out asks only about what is still
 * unsaved once they answered).
 *
 * A field is anything with ``type`` and ``value`` / ``checked`` (an input, a
 * select, a textarea).  Fields are read in order, so a form re-rendered with
 * the same fields keeps its baseline.
 */

/** A field's value as a string (a checkbox or radio: '1' / '0'). */
export function fieldValue(el) {
  if (!el) return '';
  if (el.type === 'checkbox' || el.type === 'radio') return el.checked ? '1' : '0';
  return String(el.value ?? '');
}

/** Set a field to a value ``fieldValue`` read. */
export function setFieldValue(el, v) {
  if (!el) return;
  if (el.type === 'checkbox' || el.type === 'radio') el.checked = v === '1';
  else el.value = v;
}

/**
 * Settings › Music folders › FTP pools: one card per server, keyed by its
 * label (``host:port``).  When a share's host or port changes, its server is
 * listed under another label: the card a card with unsaved changes moves to
 * is the one server now used by the shares the old card listed (``shareIds``)
 * — null when none or several are, or when that server's card has unsaved
 * changes of its own (``dirtyLabels``).
 */
export function movedPoolLabel(shareIds, servers, dirtyLabels = new Set()) {
  const ids = new Set(shareIds || []);
  if (!ids.size) return null;
  const hits = (servers || []).filter((s) => (s.shares || []).some((sh) => ids.has(sh.share_id)));
  if (hits.length !== 1 || dirtyLabels.has(hits[0].label)) return null;
  return hits[0].label;
}

export class FormGuard {
  constructor({ onState = null } = {}) {
    this.forms = new Map();     // key → { spec, base: string[] | null, dirty: bool }
    this.onState = onState;
  }

  /**
   * ``spec``: { fields: () => field[], label, tab?, save?: async () => bool,
   * afterRestore?: () => void, ...anything the caller keeps with it }.  The baseline is the fields' values now, unless
   * ``baseline: false`` (then the first ``fill`` / ``markClean`` sets it).
   */
  register(key, spec, { baseline = true } = {}) {
    const f = { spec, base: null, dirty: false, skipped: null, saving: null, discard: false };
    this.forms.set(key, f);
    if (baseline) f.base = this._read(f);
    return f;
  }

  unregister(key) {
    const f = this.forms.get(key);
    if (!f) return;
    this.forms.delete(key);
    if (f.dirty && this.onState) this.onState(key, false, f.spec);
  }

  has(key) { return this.forms.has(key); }

  /** The values a form was last filled with or saved as (null: none yet). */
  baseline(key) {
    const f = this.forms.get(key);
    return f && f.base ? [...f.base] : null;
  }
  spec(key) { return this.forms.get(key)?.spec || null; }

  _read(f) {
    let els = [];
    try { els = [...(f.spec.fields() || [])]; } catch (_) { els = []; }
    return els.map(fieldValue);
  }

  /** Does the form differ from its baseline right now?  (Updates its state.) */
  check(key) {
    const f = this.forms.get(key);
    if (!f) return false;
    const now = this._read(f);
    const dirty = !!f.base && (now.length !== f.base.length || now.some((v, i) => v !== f.base[i]));
    if (dirty !== f.dirty) {
      f.dirty = dirty;
      if (this.onState) this.onState(key, dirty, f.spec);
    }
    return dirty;
  }

  isDirty(key) { return this.check(key); }

  /** The first field that differs from the baseline (null: none). */
  firstChanged(key) {
    const f = this.forms.get(key);
    if (!f || !f.base) return null;
    let els = [];
    try { els = [...(f.spec.fields() || [])]; } catch (_) { els = []; }
    return els.find((el, i) => fieldValue(el) !== f.base[i]) || null;
  }

  dirtyKeys() { return [...this.forms.keys()].filter((k) => this.check(k)); }

  anyDirty() { return this.dirtyKeys().length > 0; }

  /** The fields' values become the baseline (after a fill or a save). */
  markClean(key) {
    const f = this.forms.get(key);
    if (!f) return;
    f.skipped = null;
    f.base = this._read(f);
    this.check(key);
  }

  /** The fields' values now (null: no such form). */
  values(key) {
    const f = this.forms.get(key);
    return f ? this._read(f) : null;
  }

  /**
   * Put ``vals`` (a ``values`` result) in the fields — the baseline stays, so
   * values other than the baseline's are unsaved changes.  (An edit carried
   * over to a form drawn again under another key.)
   */
  setValues(key, vals) {
    const f = this.forms.get(key);
    if (!f || !Array.isArray(vals)) return;
    let els = [];
    try { els = [...(f.spec.fields() || [])]; } catch (_) { els = []; }
    if (els.length !== vals.length) return;
    els.forEach((el, i) => setFieldValue(el, vals[i]));
    this.check(key);
  }

  /** Is a save of the form under way? */
  isSaving(key) { return !!this.forms.get(key)?.saving; }

  /** Is a save of any form under way? */
  anySaving() { return [...this.forms.values()].some((f) => !!f.saving); }

  /**
   * Resolves once no save of any form is under way (a save that starts while
   * one is awaited is waited for too) — true, or false when ``ms`` passed
   * first (``ms`` <= 0: no limit).  Each form is then as its save left it: a
   * Discard asked for meanwhile is done (``restore``).
   */
  async whenSaved(ms = 0) {
    const until = ms > 0 ? Date.now() + ms : Infinity;
    for (;;) {
      const pending = [...this.forms.values()].filter((f) => f.saving).map((f) => f.saving.done);
      if (!pending.length) return true;
      const left = until - Date.now();
      if (left <= 0) return false;
      let timer = null;
      const late = Number.isFinite(left)
        ? new Promise((r) => { timer = setTimeout(() => r('late'), left); }) : null;
      const got = await Promise.race([Promise.allSettled(pending), ...(late ? [late] : [])]);
      if (timer != null) clearTimeout(timer);
      if (got === 'late') return !this.anySaving();
    }
  }

  /**
   * A field of ``key`` was typed in or chosen (an 'input' / 'change' event —
   * not a value the code set): noted while a save is under way (``save``).
   */
  noteEdit(key, el) {
    const f = this.forms.get(key);
    if (!f || !f.saving) return;
    let els = [];
    try { els = [...(f.spec.fields() || [])]; } catch (_) { els = []; }
    const i = els.indexOf(el);
    if (i >= 0) f.saving.edited.set(i, fieldValue(el));
  }

  /**
   * Save a form: ``fn()`` sends it (true: the server took it).  Saved, the
   * fields as the save left them are the baseline, but for a field typed in
   * meanwhile (``noteEdit``) that the save did not rewrite: the value sent.
   * A Discard asked for meanwhile (``restore``) is done once it answers.
   * Returns whether it saved.  A second save of the form while one is under
   * way waits for it: refused, its answer; saved, the form is saved again if
   * it still holds changes.  (An unknown key just runs ``fn``.)
   */
  save(key, fn) {
    const f = this.forms.get(key);
    if (!f) return Promise.resolve().then(fn).then((ok) => !!ok);
    if (f.saving) {
      // (one at a time: after it, saved and still holding changes — typed
      // meanwhile — the form is saved again)
      return f.saving.done.then((ok) => (ok && this.forms.get(key) === f && this.check(key)
        ? this.save(key, fn) : ok));
    }
    const sent = this._read(f);
    const token = { edited: new Map(), done: null };     // edited: field index → value typed
    f.saving = token;
    f.discard = false;
    token.done = (async () => {
      let ok = false;
      try {
        ok = !!(await fn());
      } finally {
        const mine = this.forms.get(key) === f && f.saving === token;
        if (f.saving === token) f.saving = null;
        if (mine) {
          const discard = f.discard;
          f.discard = false;
          if (ok) {
            f.skipped = null;           // (a refill skipped meanwhile is older than the save)
            const now = this._read(f);
            f.base = now.map((v, i) => (token.edited.has(i) && token.edited.get(i) === v
              && i < sent.length ? sent[i] : v));
          }
          if (discard) this.restore(key);
          else this.check(key);
        }
      }
      return ok;
    })();
    return token.done;
  }

  /**
   * Fill a form from the server: ``fn()`` runs only while the form has no
   * unsaved changes, and what it filled in becomes the baseline.  Returns
   * whether it ran.  A skipped fill is kept (the last one) for ``restore``.
   * (An unknown key just runs ``fn``.)
   */
  fill(key, fn) {
    if (!this.forms.has(key)) { fn(); return true; }
    if (this.check(key)) { this.forms.get(key).skipped = fn; return false; }
    fn();
    this.markClean(key);
    return true;
  }

  /**
   * Discard: the fields go back to the baseline.  While a save is under way
   * it waits for its answer (``save``): then the baseline the save left, or —
   * refused — the one from before.
   */
  restore(key) {
    const f = this.forms.get(key);
    if (!f) return;
    if (f.saving) { f.discard = true; return; }
    if (!f.base) return;
    let els = [];
    try { els = [...(f.spec.fields() || [])]; } catch (_) { els = []; }
    els.forEach((el, i) => { if (i < f.base.length) setFieldValue(el, f.base[i]); });
    const skipped = f.skipped;
    f.skipped = null;
    if (skipped) {
      try { skipped(); } catch (_) { /* the server's values: as they came */ }
      f.base = this._read(f);
    }
    try { f.spec.afterRestore?.(); } catch (_) { /* the form's own redraw */ }
    this.check(key);
  }
}
