// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * auth.js — login / register overlay + signed-in user state.
 *
 * Boot order:
 *   1. ``Auth.boot()`` runs before the rest of the app.  It calls
 *      ``GET /api/auth/me`` to see if a session cookie is already valid.
 *   2. If yes, ``Auth.user`` is set and the rest of ``app.js`` proceeds
 *      normally.
 *   3. If no, the login overlay is shown.  When the user signs in (or
 *      creates an account), ``Auth.user`` is populated and the overlay
 *      closes — ``app.js`` is then allowed to finish booting.
 *
 * Session is stored in an HTTP-only cookie set by the server, so this
 * module never touches credentials directly after the login POST.
 */

import { Toast } from './utils.js';
import { passwordHint, passwordProblem } from './password-rule.js';

const STATE = {
  user: null,                    // { id, username, role, ... } | null
  authStatus: null,              // server-reported auth status
  _readyResolve: null,
  ready: null,                   // Promise that resolves once the user is known
};

STATE.ready = new Promise(res => { STATE._readyResolve = res; });

// ── DOM ─────────────────────────────────────────────────────────────────────

function _ensureOverlay() {
  let el = document.getElementById('auth-overlay');
  if (el) return el;
  el = document.createElement('div');
  el.id = 'auth-overlay';
  el.className = 'auth-overlay hidden';
  el.setAttribute('role', 'dialog');
  el.setAttribute('aria-modal', 'true');
  el.setAttribute('aria-labelledby', 'auth-title');
  el.innerHTML = `
    <div class="auth-card">
      <div class="auth-brand">
        <span class="auth-brand-icon" aria-hidden="true">🔊</span>
        <span class="auth-brand-name">SoniqBoom</span>
      </div>
      <h2 id="auth-title" class="auth-title">Sign in</h2>
      <div id="auth-sso" class="auth-sso" hidden>
        <button type="button" id="auth-sso-btn" class="auth-submit auth-sso-btn">Sign in</button>
        <div id="auth-sso-error" class="auth-error" role="alert" aria-live="assertive" hidden></div>
        <div id="auth-sso-note" class="auth-sso-note" hidden></div>
        <div id="auth-sso-or" class="auth-sso-or" aria-hidden="true"><span>or</span></div>
        <button type="button" id="auth-pw-reveal" class="auth-link" hidden>
          Administrator sign-in with a password
        </button>
      </div>
      <form id="auth-form" class="auth-form" autocomplete="on">
        <p id="auth-setup-intro" class="auth-setup-intro" hidden></p>
        <label class="auth-field auth-field-code" for="auth-setup-code" hidden>
          <span id="auth-setup-code-label">Setup code</span>
          <input id="auth-setup-code" type="text" autocomplete="off"
                 aria-labelledby="auth-setup-code-label"
                 autocapitalize="characters" autocorrect="off" spellcheck="false"
                 maxlength="64">
        </label>
        <label class="auth-field" for="auth-username">
          <span id="auth-username-label">Username</span>
          <input id="auth-username" type="text" autocomplete="username"
                 aria-labelledby="auth-username-label"
                 autocapitalize="off" autocorrect="off" spellcheck="false"
                 inputmode="text"
                 required minlength="2" maxlength="64"
                 pattern="[A-Za-z0-9._\\-]+">
        </label>
        <label class="auth-field auth-field-password" for="auth-password">
          <span><span id="auth-password-label">Password</span> <em id="auth-pw-rule" hidden></em></span>
          <input id="auth-password" type="password"
                 aria-labelledby="auth-password-label" aria-describedby="auth-pw-rule"
                 autocomplete="current-password"
                 required>
          <button type="button" id="auth-pw-toggle" class="auth-pw-toggle"
                  aria-label="Show password" title="Show password">👁</button>
        </label>
        <label class="auth-field auth-field-display" for="auth-display-name" hidden>
          <span id="auth-display-name-label">Display name <em>(optional)</em></span>
          <input id="auth-display-name" type="text" maxlength="64"
                 aria-labelledby="auth-display-name-label"
                 autocomplete="nickname">
        </label>
        <button id="auth-submit" type="submit" class="auth-submit">Sign in</button>
        <div id="auth-error" class="auth-error" role="alert" aria-live="assertive" hidden></div>
      </form>
      <div class="auth-switch">
        <button type="button" id="auth-mode-register" class="auth-link" hidden>
          Create an account
        </button>
        <button type="button" id="auth-mode-setup"    class="auth-link" hidden>
          Create the first administrator
        </button>
        <button type="button" id="auth-mode-login"    class="auth-link" hidden>
          ← Back to sign in
        </button>
      </div>
      <div class="auth-bootstrap-hint" id="auth-bootstrap-hint" hidden>
        <div id="auth-setup-where" hidden>
          <div id="auth-setup-where-lead"></div>
          <div class="auth-cmd" id="auth-setup-where-row" hidden>
            <code id="auth-setup-where-cmd"></code>
            <button type="button" class="auth-copy" data-copy="auth-setup-where-cmd"
                    aria-label="Copy the command that shows the setup code">Copy</button>
          </div>
        </div>
        <div id="auth-bootstrap-cli">
          <div id="auth-bootstrap-lead">No admin exists yet.  On the server, run:</div>
          <div class="auth-cmd">
            <code id="auth-bootstrap-cmd">soniqboom-setadm --setup-admin</code>
            <button type="button" class="auth-copy" data-copy="auth-bootstrap-cmd"
                    aria-label="Copy the command">Copy</button>
          </div>
          <div id="auth-bootstrap-alt" hidden>
            <div id="auth-bootstrap-alt-lead"></div>
            <div class="auth-cmd">
              <code id="auth-bootstrap-cmd2"></code>
              <button type="button" class="auth-copy" data-copy="auth-bootstrap-cmd2"
                      aria-label="Copy the other command">Copy</button>
            </div>
          </div>
          <div id="auth-bootstrap-datadir" class="auth-bootstrap-datadir"></div>
          <div>Then
            <button type="button" id="auth-bootstrap-retry" class="auth-link"
                    style="display:inline;padding:0">re-check</button>
            — no reload needed.
          </div>
        </div>
        <div id="auth-bootstrap-retry-msg" style="margin-top:6px;color:#ffb0b0" hidden></div>
      </div>
    </div>`;
  document.body.appendChild(el);
  return el;
}

// ── Mode toggle (login vs register) ─────────────────────────────────────────

let _mode = 'login';

function _applyMode() {
  const overlay = document.getElementById('auth-overlay');
  if (!overlay) return;
  const title   = overlay.querySelector('#auth-title');
  const submit  = overlay.querySelector('#auth-submit');
  const pwd     = overlay.querySelector('#auth-password');
  const display = overlay.querySelector('.auth-field-display');
  const toReg   = overlay.querySelector('#auth-mode-register');
  const toLogin = overlay.querySelector('#auth-mode-login');
  const toSetup = overlay.querySelector('#auth-mode-setup');
  const err     = overlay.querySelector('#auth-error');
  err.hidden = true;
  err.textContent = '';
  const canRegister = !!STATE.authStatus?.registration_open;
  // "Create the first administrator" (setup code): while the server offers it.
  const canSetup = _setupOpen();
  if (_mode === 'setup' && !canSetup) _mode = 'login';
  const setup = _mode === 'setup';
  const code = overlay.querySelector('#auth-setup-code');
  overlay.querySelector('.auth-field-code').hidden = !setup;
  // (accounts exist, none an enabled administrator: a recovery setup)
  const accounts = STATE.authStatus?.has_any_user === true;
  const intro = overlay.querySelector('#auth-setup-intro');
  intro.hidden = !setup;
  intro.textContent = (accounts ? 'No account is an enabled administrator. Create one'
    : 'Create the first administrator')
    + ' with the one-time setup code the server wrote to its log when it started.';
  code.required = setup;
  if (!setup) code.value = '';
  toSetup.hidden = setup || !canSetup;
  toSetup.textContent = accounts ? 'Create an administrator with the setup code'
    : 'Create the first administrator';
  // New accounts: show the password rule ("Require strong passwords").
  const rule = overlay.querySelector('#auth-pw-rule');
  const hint = passwordHint(!!STATE.authStatus?.strong_passwords);
  rule.hidden = _mode === 'login' || !hint;
  rule.textContent = hint ? `(${hint})` : '';
  // (the rule describes the password field only while it is shown)
  if (rule.hidden) pwd.removeAttribute('aria-describedby'); else pwd.setAttribute('aria-describedby', 'auth-pw-rule');
  _applySso(overlay);
  if (_mode === 'login') {
    title.textContent  = 'Sign in';
    submit.textContent = 'Sign in';
    pwd.autocomplete   = 'current-password';
    display.hidden     = true;
    toReg.hidden   = !canRegister;
    toLogin.hidden = true;
  } else if (setup) {
    title.textContent  = 'Set up SoniqBoom';
    submit.textContent = 'Create administrator';
    pwd.autocomplete   = 'new-password';
    display.hidden     = false;
    toReg.hidden   = true;
    // (back to the sign-in form only when there is an account to sign in to)
    toLogin.hidden = STATE.authStatus?.has_any_user === false;
    submit.disabled = false;
  } else {
    title.textContent  = 'Create account';
    submit.textContent = 'Create account';
    pwd.autocomplete   = 'new-password';
    display.hidden     = false;
    toReg.hidden   = true;
    toLogin.hidden = false;
  }
}

function _setupOpen() {
  const st = STATE.authStatus;
  return !!(st && st.browser_setup && !st.has_any_admin && !st.recovery_required);
}

// ── Single sign-on (api/sso.py) ─────────────────────────────────────────────
// "Sign in with <provider>" (OIDC), the password form for administrators only
// when the server says so, and why a sign-on was refused: the provider's
// redirect back carries ``?sso_error=<code>`` (taken off the address at once;
// only these fixed texts are shown), a refused proxy header comes in the
// status (``sso.proxy_refused``).
const _SSO_ERRORS = {
  unavailable: "Single sign-on isn't set up on this server.",
  offline: "Offline mode is on: the sign-in provider can't be reached.",
  provider: 'The sign-in provider couldn\u2019t be reached or answered with an error.',
  denied: 'The sign-in was cancelled at the provider.',
  state: 'That sign-in expired or was started in another browser \u2014 try again.',
  token: "The sign-in provider's answer couldn't be verified.",
  no_account: 'There is no SoniqBoom account for you \u2014 ask an administrator.',
  disabled: 'Your SoniqBoom account is disabled.',
  linked_elsewhere: 'That SoniqBoom account is linked to another sign-in.',
  username_taken: 'The user name your provider gives is already taken here \u2014 ask an administrator.',
  bad_name: "The user name your provider gives isn't valid here (2\u201364 letters, digits, . _ -).",
  ambiguous: 'More than one account has your email address \u2014 ask an administrator.',
  restarting: 'The server is restarting \u2014 sign in again in a moment.',
  admin_link: "An administrator's account isn't linked by user name \u2014 sign in with your password, or ask for the admin group at your provider.",
  proxy_header: 'The sign-in proxy sent its user or groups header more than once \u2014 ask an administrator.',
  not_set_up: 'SoniqBoom has no administrator yet \u2014 create one with the setup code from the server log, then sign in.',
};
let _ssoError = null;
let _pwRevealed = false;
try {
  const u = new URL(location.href);
  const code = u.searchParams.get('sso_error');
  if (code !== null) {
    _ssoError = _SSO_ERRORS[code] || _SSO_ERRORS.provider;
    u.searchParams.delete('sso_error');
    history.replaceState(history.state, '', u.pathname + u.search + u.hash);
  }
} catch { /* no URL API */ }

// The setup link the server logs with the first-run setup code
// (``http://localhost:<port>/#setup=CODE``, core/setup_code.setup_url): taken
// off the address at once (only that fragment; the path and query stay), and
// the code put in the setup form when the overlay shows it (``_show``).
// [auth-setup-hash:begin] — tests/js/auth_setup_hash.test.mjs runs this region as is
// The code in ``hash`` ("#setup=…"), as setup_code.normalize keeps it but
// with its dashes: upper case, no white space; null when the fragment is no
// setup link or holds anything but base32 letters, digits 2–7 and dashes.
function parseSetupHash(hash) {
  const m = /^#?setup=(.*)$/s.exec(typeof hash === 'string' ? hash : '');
  if (!m) return null;
  let raw = m[1];
  try { raw = decodeURIComponent(raw); } catch { return null; }
  const code = raw.toUpperCase().replace(/\s+/g, '');
  if (!code || code.length > 64 || !/^[A-Z2-7-]+$/.test(code) || !/[A-Z2-7]/.test(code)) return null;
  return code;
}
// [auth-setup-hash:end]
let _setupFromLink = null;
try {
  if (/^#setup=/.test(location.hash)) {
    _setupFromLink = parseSetupHash(location.hash);
    history.replaceState(history.state, '', location.pathname + location.search);
  }
} catch { /* no history API */ }

function _ssoUi() {
  const p = location.pathname;
  if (p === '/m' || p.startsWith('/m/')) return 'm';
  if (p === '/multiroom' || p.startsWith('/multiroom/')) return 'multiroom';
  return 'desktop';
}

function _applySso(overlay) {
  const sso = STATE.authStatus?.sso || null;
  const oidc = sso?.oidc || null;
  const box = overlay.querySelector('#auth-sso');
  const btn = overlay.querySelector('#auth-sso-btn');
  const note = overlay.querySelector('#auth-sso-note');
  const errEl = overlay.querySelector('#auth-sso-error');
  const or = overlay.querySelector('#auth-sso-or');
  const reveal = overlay.querySelector('#auth-pw-reveal');
  const form = overlay.querySelector('#auth-form');
  const login = _mode === 'login';
  const msg = _ssoError || sso?.proxy_refused || '';
  // Non-admins sign in with the provider only; the form stays a click away
  // for administrators (their password is the way in when the provider fails).
  const pwHidden = login && !!sso?.password_hidden && !!oidc?.available && !_pwRevealed;
  box.hidden = !login || !(oidc || msg);
  btn.hidden = !oidc;
  if (oidc) {
    btn.textContent = `Sign in with ${oidc.label}`;
    btn.disabled = !oidc.available;
  }
  note.hidden = !(oidc && !oidc.available && oidc.reason);
  note.textContent = note.hidden ? '' : oidc.reason;
  errEl.hidden = !msg;
  errEl.textContent = msg;
  or.hidden = !oidc || pwHidden;
  reveal.hidden = !pwHidden;
  form.hidden = pwHidden;
  if (pwHidden) overlay.querySelector('#auth-mode-register').hidden = true;
}

function _wireSso(el) {
  el.querySelector('#auth-sso-btn').addEventListener('click', (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.classList.add('busy');
    _ssoError = null;
    location.assign(`/api/auth/oidc/start?ui=${_ssoUi()}`);
  });
  el.querySelector('#auth-pw-reveal').addEventListener('click', () => {
    _pwRevealed = true;
    _applyMode();
    el.querySelector('#auth-username').focus();
  });
}

// ── Submit handler ──────────────────────────────────────────────────────────

async function _handleSubmit(e) {
  e.preventDefault();
  const overlay = document.getElementById('auth-overlay');
  const submit  = overlay.querySelector('#auth-submit');
  const err     = overlay.querySelector('#auth-error');
  err.hidden = true;
  err.textContent = '';

  const username = overlay.querySelector('#auth-username').value.trim();
  const password = overlay.querySelector('#auth-password').value;
  const display  = overlay.querySelector('#auth-display-name').value.trim();
  if (_mode !== 'login') {
    const problem = passwordProblem(password, !!STATE.authStatus?.strong_passwords);
    if (problem) {
      err.textContent = problem;
      err.hidden = false;
      overlay.querySelector('#auth-password').focus();
      return;
    }
  }
  const setup    = _mode === 'setup';
  const codeEl   = overlay.querySelector('#auth-setup-code');
  const endpoint = _mode === 'login' ? '/api/auth/login'
    : setup ? '/api/auth/setup' : '/api/auth/register';
  const body     = _mode === 'login'
    ? { username, password }
    : { username, password, display_name: display || null };
  if (setup) body.code = codeEl.value.trim();

  // Show the busy state — visible feedback that the request is in flight,
  // and prevents double-submits via Enter / impatient clicks.
  submit.classList.add('busy');
  submit.disabled = true;
  try {
    const res = await fetch(endpoint, {
      method:      'POST',
      credentials: 'same-origin',
      headers:     { 'Content-Type': 'application/json' },
      body:        JSON.stringify(body),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      const e = new Error(typeof data.detail === 'string' ? data.detail
        : `Request failed (${res.status})`);
      e.status = res.status;
      throw e;
    }
    const data = await res.json();
    STATE.user = data.user;
    _syncUserChip();
    // The password leaves the page with the sign-in: nothing keeps it in the
    // DOM (an extension, a later script, devtools) once it was sent.
    _clearPassword(overlay);
    if (setup) {
      // (the code is spent; an admin exists now: the next card is a sign-in)
      codeEl.value = '';
      _mode = 'login';
      if (STATE.authStatus) {
        STATE.authStatus = { ...STATE.authStatus, has_any_user: true, has_any_admin: true,
                             browser_setup: false, install_kind: null };
      }
    }
    _hide();
    _crossSignal();
    STATE._readyResolve?.(data.user);
    STATE._readyResolve = null;
  } catch (ex) {
    err.textContent = String(ex.message || ex);
    err.hidden = false;
    if (setup && (ex.status === 409 || ex.status === 403 && !/setup code/i.test(err.textContent))) {
      // An administrator exists meanwhile (or recovery): the card follows the server.
      _refreshStatus();
    }
    // Re-focus the field to correct: the code after a wrong code (403) or too
    // many (429), else the password.
    const fix = setup && (ex.status === 403 || ex.status === 429) && /setup code/i.test(err.textContent)
      ? codeEl : overlay.querySelector('#auth-password');
    fix.focus();
    fix.select?.();
  } finally {
    submit.classList.remove('busy');
    submit.disabled = false;
  }
}

function _clearPassword(overlay) {
  const pw = overlay?.querySelector('#auth-password');
  if (!pw) return;
  pw.value = '';
  if (pw.type !== 'password') {
    pw.type = 'password';
    const t = overlay.querySelector('#auth-pw-toggle');
    if (t) {
      t.textContent = '👁';
      t.title = 'Show password';
      t.setAttribute('aria-label', t.title);
    }
  }
}

function _wireOverlayControls(el) {
  // Password visibility toggle — eye icon on the password field.
  const pwInput  = el.querySelector('#auth-password');
  const pwToggle = el.querySelector('#auth-pw-toggle');
  pwToggle?.addEventListener('click', () => {
    const showing = pwInput.type === 'text';
    pwInput.type = showing ? 'password' : 'text';
    pwToggle.textContent  = showing ? '👁' : '🙈';
    pwToggle.title        = showing ? 'Show password' : 'Hide password';
    pwToggle.setAttribute('aria-label', pwToggle.title);
  });

  // Bootstrap "re-check" — after the admin runs the CLI, this lets them
  // refresh status without a full page reload.  We call /auth/reload
  // which forces the server to re-read users.json from disk so the new
  // admin is visible to the running process.
  el.querySelector('#auth-bootstrap-retry')?.addEventListener('click', () => _refreshStatus(true));

  // Copy (the setup hint's commands): the command's text, then "Copied".
  el.querySelectorAll('.auth-copy').forEach((btn) => btn.addEventListener('click', async () => {
    const src = el.querySelector(`#${btn.dataset.copy}`);
    const ok = src ? await _copyText(src.textContent) : false;
    btn.textContent = ok ? 'Copied' : 'Select and copy';
    clearTimeout(btn._sbT);
    btn._sbT = setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
    if (!ok && src) {
      const range = document.createRange();
      range.selectNodeContents(src);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
  }));
  el.querySelector('#auth-mode-setup')?.addEventListener('click', () => {
    _mode = 'setup';
    _applyMode();
    el.querySelector('#auth-setup-code').focus();
  });
}

// "re-check" (after the admin was made on the server), and a setup refused
// because the server's state changed: read the status again and let the card
// follow it.  ``reload``: ask the server to re-read users.json first.
async function _refreshStatus(reload = false) {
  const el = document.getElementById('auth-overlay');
  if (!el) return;
  const msgEl = el.querySelector('#auth-bootstrap-retry-msg');
  msgEl.hidden = true;
  try {
    let r = reload ? await fetch('/api/auth/reload', {
      method: 'POST', credentials: 'same-origin',
    }) : null;
    // 403 = an admin exists now, or no account is loaded yet (fresh install,
    // recovery): then the server re-reads users.json only for the CLI —
    // which already told it about the new account — and picks a restored
    // users.json up by itself.  Just read the status.
    if (!r || r.status === 403) {
      r = await fetch('/api/auth/status', { credentials: 'same-origin' });
    }
    if (!r.ok) throw new Error(`status ${r.status}`);
    STATE.authStatus = await r.json();
  } catch (e) {
    if (!reload) return;
    msgEl.textContent = "Couldn't reach the server — check it's running and try again.";
    msgEl.hidden = false;
    // Don't clobber the previous status — leave the overlay state as-is.
    return;
  }
  const errText = reload ? '' : el.querySelector('#auth-error').textContent;
  el.querySelector('#auth-bootstrap-hint').hidden = !!STATE.authStatus?.has_any_admin;
  _refreshBootstrapHint();
  _applyMode();
  if (_mode !== 'setup') el.querySelector('#auth-submit').disabled = !STATE.authStatus?.has_any_user;
  if (errText) {                                // (the refusal stays readable)
    el.querySelector('#auth-error').textContent = errText;
    el.querySelector('#auth-error').hidden = false;
  }
  if (reload && STATE.authStatus?.has_any_user) {
    el.querySelector('#auth-username').focus();
  }
}

async function _copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    // (no Clipboard API on plain http from another machine)
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
    document.getElementById('auth-overlay').appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
    ta.remove();
    return ok;
  }
}

// [auth-setup:begin] — tests/js/auth_overlay.test.mjs runs this region as is
// What the setup hint says for this server (``/api/auth/status``: the install
// kind and, for a request from the server's own host, the data dir — both sent
// only while no admin exists).  ``where``: where the setup code is and a
// command that shows it (null while setup in the browser is not open);
// ``cli``: the command that creates the first administrator on the server
// (it asks for the name and password — no password on a command line), with
// ``alt`` another way to run it; ``cli`` is null where the install has no such
// command (the macOS app).
function _shellQuote(s) {
  return /^[A-Za-z0-9_./:@%+=,-]+$/.test(s) ? s : `'${s.replace(/'/g, "'\\''")}'`;
}
function _setupHint(st) {
  const kind = String(st?.install_kind || '');
  const docker = kind.startsWith('docker');
  const recovery = !!st?.recovery_required;
  const dd = String(st?.data_dir || '').replace(/\/+$/, '');
  const grepCode = 'grep "First-run setup code"';
  let where = null;
  if (st?.browser_setup && !recovery) {
    if (docker) {
      where = { lead: 'The setup code is in the container\u2019s log. Show it with:',
                cmd: `docker logs soniqboom 2>&1 | ${grepCode} | tail -n 1` };
    } else if (dd) {
      where = { lead: 'The setup code is in the server log. Show it with:',
                cmd: `${grepCode} ${_shellQuote(dd + '/log/soniqboom.log')} | tail -n 1` };
    } else {
      where = { lead: 'The setup code is in the server log: log/soniqboom.log in the '
                  + 'server\u2019s data folder (the line \u201cFirst-run setup code\u201d).',
                cmd: '' };
    }
  }
  let cli = 'soniqboom-setadm --setup-admin', alt = null, cliLead;
  if (docker) {
    cli = 'docker compose exec soniqboom soniqboom-setadm --setup-admin';
    alt = { lead: 'Without Compose:', cmd: 'docker exec -it soniqboom soniqboom-setadm --setup-admin' };
  } else if (kind === 'git' || kind === 'zip') {
    cli = 'bash setup-admin.sh';
  } else if (kind === 'app') {
    cli = null;
  }
  if (recovery) {
    cliLead = 'The user accounts file (users.json) could not be read, so sign-in is '
      + 'locked.  Restore users.json from a backup into the data dir, or create an '
      + 'admin on the server' + (kind === 'git' || kind === 'zip' ? ', in the SoniqBoom folder:' : ':');
  } else if (where) {
    cliLead = 'Or create the administrator on the server'
      + (kind === 'git' || kind === 'zip' ? ', in the SoniqBoom folder:' : ':');
  } else {
    cliLead = (st?.has_any_user ? 'No account is an enabled administrator.'
      : 'No admin exists yet.') + '  On the server'
      + (kind === 'git' || kind === 'zip' ? ', in the SoniqBoom folder,' : ',') + ' run:';
  }
  if (where && st?.has_any_user) where.lead = 'No account is an enabled administrator. ' + where.lead;
  if (!cli && (recovery || !where)) cli = 'soniqboom-setadm --setup-admin';
  if (!cli) alt = null;
  return { where, cli, cliLead, alt };
}
// [auth-setup:end]

function _refreshBootstrapHint() {
  const el = document.getElementById('auth-overlay');
  if (!el) return;
  const st = STATE.authStatus || {};
  const h = _setupHint(st);
  el.querySelector('#auth-setup-where').hidden = !h.where;
  if (h.where) {
    el.querySelector('#auth-setup-where-lead').textContent = h.where.lead;
    el.querySelector('#auth-setup-where-row').hidden = !h.where.cmd;
    el.querySelector('#auth-setup-where-cmd').textContent = h.where.cmd;
  }
  el.querySelector('#auth-bootstrap-cli').hidden = !h.cli;
  if (h.cli) {
    el.querySelector('#auth-bootstrap-lead').textContent = h.cliLead;
    el.querySelector('#auth-bootstrap-cmd').textContent = h.cli;
    el.querySelector('#auth-bootstrap-alt').hidden = !h.alt;
    if (h.alt) {
      el.querySelector('#auth-bootstrap-alt-lead').textContent = h.alt.lead;
      el.querySelector('#auth-bootstrap-cmd2').textContent = h.alt.cmd;
    }
  }
  const dd = el.querySelector('#auth-bootstrap-datadir');
  if (dd) dd.textContent = st.data_dir ? `(Server data dir: ${st.data_dir})` : '';
}

// ── Show / hide ─────────────────────────────────────────────────────────────

function _show() {
  const el = _ensureOverlay();
  const firstTime = !el.dataset.wired;
  el.classList.remove('hidden');
  document.body.classList.add('auth-blocked');
  // Take the background app out of the keyboard tab order while the
  // overlay is up.  ``inert`` was widely supported by 2023 (Chrome 102+,
  // Safari 15.5+, Firefox 112+) and is the modern replacement for
  // manually setting tabindex=-1 on every focusable descendant.
  _inertBackground(el, true);
  if (firstTime) {
    el.querySelector('#auth-form').addEventListener('submit', _handleSubmit);
    el.querySelector('#auth-mode-register')
      .addEventListener('click', () => { _mode = 'register'; _applyMode(); });
    el.querySelector('#auth-mode-login')
      .addEventListener('click', () => { _mode = 'login';    _applyMode(); });
    _wireOverlayControls(el);
    _wireSso(el);
    _installFocusTrap(el);
    el.dataset.wired = '1';
  }

  // Bootstrap hint visible only when no admin exists yet.
  const hint = el.querySelector('#auth-bootstrap-hint');
  hint.hidden = !!STATE.authStatus?.has_any_admin;
  _refreshBootstrapHint();

  // No account at all and the server offers it: "Create the first
  // administrator" (setup code) is the card — and so it is after the setup
  // link (``#setup=``), which brings its code: filled in, once.
  const fromLink = _setupOpen() ? _setupFromLink : null;
  const stale = !fromLink && _setupFromLink !== null && !!STATE.authStatus?.has_any_admin;
  if (STATE.authStatus) _setupFromLink = null;      // (used, or no setup to fill)
  if (fromLink) _mode = 'setup';
  if (_setupOpen() && STATE.authStatus?.has_any_user === false && _mode === 'login') _mode = 'setup';
  _applyMode();
  if (fromLink && _mode === 'setup') el.querySelector('#auth-setup-code').value = fromLink;
  if (stale) {                                      // (the link of a setup that is done)
    const err = el.querySelector('#auth-error');
    err.textContent = 'SoniqBoom is set up already: an administrator exists. Sign in.';
    err.hidden = false;
  }
  // No account to sign in to (a fresh install, or recovery — users.json
  // can't be read): "Sign in" stays off however the overlay came up (at
  // boot, or a session ending mid-use), until re-check finds an account.
  el.querySelector('#auth-submit').disabled = STATE.authStatus?.has_any_user === false
    && _mode !== 'setup';
  // Focus where the user can act: the setup code, Username — or, while the
  // server can't be reached (Sign in off), the Retry button.
  setTimeout(() => {
    const retry = el.querySelector('#auth-retry-network');
    const codeEl = el.querySelector('#auth-setup-code');
    const target = retry && !retry.hidden ? retry
      : el.querySelector(_mode === 'setup' && !(fromLink && codeEl.value) ? '#auth-setup-code'
        : '#auth-username');
    try { target.focus(); } catch (_) { /* gone */ }
  }, 50);
}

// [auth-trap:begin] — tests/js/auth_overlay.test.mjs runs this region as is
// The controls Tab can reach in ``modal``: enabled, and shown — an element
// inside a ``hidden`` ancestor (the register link, the setup hint's re-check)
// or with no box is skipped.
const _TRAP_SEL = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), '
  + 'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
function _trapFocusables(modal) {
  return [...modal.querySelectorAll(_TRAP_SEL)].filter((el) =>
    !el.closest('[hidden], [inert]') && !el.disabled
    && (typeof el.getClientRects !== 'function' || el.getClientRects().length > 0));
}
// Tab / Shift+Tab: the next / previous control, wrapping at both ends; focus
// that is outside the list (on the card, or lost) goes to the first / last.
function _trapStep(list, active, back) {
  if (!list.length) return null;
  const i = list.indexOf(active);
  if (i < 0) return back ? list[list.length - 1] : list[0];
  return list[(i + (back ? list.length - 1 : 1)) % list.length];
}
// [auth-trap:end]

function _installFocusTrap(modal) {
  // Tab/Shift+Tab cycle focus inside ``modal`` — every press is handled here,
  // so focus never leaves for the page behind (also when the overlay's
  // controls change: Sign in disabled, Retry added, the register link shown).
  modal.addEventListener('keydown', (e) => {
    if (e.key !== 'Tab') return;
    const next = _trapStep(_trapFocusables(modal), document.activeElement, e.shiftKey);
    e.preventDefault();
    if (next) next.focus();
  });
}

function _hide() {
  const el = document.getElementById('auth-overlay');
  if (el) el.classList.add('hidden');
  document.body.classList.remove('auth-blocked');
  _stopAutoRetry();
  _signedInOnce = true;
  // (the next time the card shows for a sign-in, it shows no stale Retry)
  const retry = el && el.querySelector('#auth-retry-network');
  if (retry) retry.hidden = true;
  _inertBackground(el, false);
}

// The page behind the overlay is out of reach (``inert``: no Tab, no click,
// not read out) — on the desktop page and the phone's page alike: every element
// of <body> except the overlay itself and the toasts (a live region).
function _inertBackground(overlay, on) {
  for (const n of document.body.children) {
    if (n === overlay || n.matches('script, audio, .sb-toast-host')) continue;
    if (on) {
      if (n.hasAttribute('inert')) continue;           // (inert for another reason: left alone)
      n.setAttribute('inert', '');
      n.setAttribute('aria-hidden', 'true');
      n.dataset.authInert = '1';
    } else if (n.dataset.authInert) {
      n.removeAttribute('inert');
      n.removeAttribute('aria-hidden');
      delete n.dataset.authInert;
    }
  }
}

// The server can't be reached, or answers 503 (``restarting``: the source
// install's restart refuses requests until the new process is up): the overlay
// says so and offers Retry — never the setup hint (nothing is known about the
// accounts) and never an enabled Sign in.
// [auth-unavailable:begin] — tests/js/auth_overlay.test.mjs runs this region as is
// What the card says while the server can't be reached.  (No "click": the page
// tries again by itself, and on a phone nothing is clicked.)
function _unavailableText(restarting) {
  return restarting
    ? 'SoniqBoom is restarting. This page reconnects by itself as soon as it is back.'
    : 'Can’t reach the SoniqBoom server. Check your connection — this page keeps trying to reconnect.';
}
// The pause before try ``n`` (0, 1, …) to reach the server again: every 2 s
// for the first five tries (a restart takes a few seconds), then longer, at
// most 15 s.
function _retryDelayMs(n) { return Math.min(15000, Math.round(2000 * Math.pow(1.5, Math.max(0, n - 4)))); }
// [auth-unavailable:end]

// While the card shows, the server is asked again on its own (_retryDelayMs);
// Retry asks at once.  Back up: a page that never got past start-up (no
// sign-in on it yet) loads again; a session that ended mid-use
// (_promptReauth) gets the sign-in form back — or, when its sign-in is still
// valid, simply carries on.
let _retryTimer = null, _retryTry = 0, _retrying = false, _signedInOnce = false;
function _stopAutoRetry() { clearTimeout(_retryTimer); _retryTimer = null; _retryTry = 0; }
function _scheduleAutoRetry() {
  clearTimeout(_retryTimer);
  _retryTimer = setTimeout(_retryNow, _retryDelayMs(_retryTry++));
}
async function _retryNow() {
  if (_retrying) return;
  _retrying = true;
  clearTimeout(_retryTimer); _retryTimer = null;
  let me = null, st = null;
  try {
    [me, st] = await Promise.all([
      fetch('/api/auth/me',     { credentials: 'same-origin' }),     // (/api answers are no-store)
      fetch('/api/auth/status', { credentials: 'same-origin' }),
    ]);
  } catch { me = st = null; }
  _retrying = false;
  const el = document.getElementById('auth-overlay');
  if (!el || el.classList.contains('hidden')) return;          // signed in meanwhile
  const down = !me || !st || [502, 503, 504].includes(me.status) || [502, 503, 504].includes(st.status);
  if (down) {
    const restarting = !!((me && me.status === 503) || (st && st.status === 503));
    const err = el.querySelector('#auth-error');
    const text = _unavailableText(restarting);
    if (err.textContent !== text) err.textContent = text;      // (announced only when it changes)
    _scheduleAutoRetry();
    return;
  }
  _stopAutoRetry();
  if (!_signedInOnce) { location.reload(); return; }
  STATE.authStatus = await st.json().catch(() => ({}));
  if (me.ok) {
    const user = (await me.json().catch(() => ({}))).user;
    if (user) {
      STATE.user = user;
      _syncUserChip();
      _hide();
      STATE._readyResolve?.(user);
      STATE._readyResolve = null;
      return;
    }
  }
  // The server is back and wants a sign-in: the ordinary form.
  const retryBtn = el.querySelector('#auth-retry-network');
  if (retryBtn) retryBtn.hidden = true;
  _show();
}

function _showUnavailable(restarting) {
  _show();
  const el = document.getElementById('auth-overlay');
  const submit = el.querySelector('#auth-submit');
  const err = el.querySelector('#auth-error');
  submit.disabled = true;
  el.querySelector('#auth-bootstrap-hint').hidden = true;
  err.textContent = _unavailableText(restarting);
  err.hidden = false;
  // Replace the submit affordance with an inline "Retry connection"
  // button.  We re-append rather than recreate the element so the
  // existing styles + focus state survive.
  let retryBtn = el.querySelector('#auth-retry-network');
  if (!retryBtn) {
    retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.id = 'auth-retry-network';
    retryBtn.className = 'auth-submit';
    retryBtn.textContent = 'Retry connection';
    retryBtn.style.marginTop = '8px';
    retryBtn.addEventListener('click', () => _retryNow());
    submit.insertAdjacentElement('afterend', retryBtn);
  }
  retryBtn.hidden = false;
  _retryTry = 0;
  _scheduleAutoRetry();
}

// ── Boot ────────────────────────────────────────────────────────────────────

// A page that shows its own "can't reach the server" state at start-up (the
// phone page's banner, js/mobile/offline_shell.js) sets a handler: a server
// boot() can't reach (not one restarting) is then the handler's to show — no
// card.  The page calls boot() again to try again.
let _onUnreachable = null;
function setUnreachableHandler(fn) { _onUnreachable = typeof fn === 'function' ? fn : null; }

/**
 * Resolve the auth state at startup.
 *
 * Boot timing contract:
 *   * On a fresh hit, callers ``await Auth.boot()`` *before* registering
 *     any Player/Library listeners that read ``Auth.user`` — see app.js
 *     top-of-file, which awaits boot() and then ``Auth.ready`` before
 *     wiring any Player.on(...) handlers.  Otherwise the first
 *     ``trackchange`` could fire before ``STATE.user`` is populated and
 *     downstream modules (Library, TrackInfo, Admin) would see ``null``.
 *   * ``boot()`` resolves the ``Auth.ready`` promise on success (valid
 *     session cookie) **before returning** — so any code that awaits
 *     ``Auth.ready`` after boot resolves is guaranteed to see a non-null
 *     ``STATE.user``.
 *   * On failure (no session, network error), the promise stays pending
 *     until the user signs in via the overlay; sign-in resolves
 *     ``Auth.ready`` via the submit handler.
 *   * A network error with an unreachable handler set
 *     (``setUnreachableHandler``, the phone page) shows no card: the handler
 *     is called and boot() returns null; its two requests then give up after
 *     8 s (a host that drops them).
 */
async function boot() {
  let networkOk = true;
  let restarting = false;
  // (with a handler: a host that drops the requests counts as unreachable after 8 s)
  const signal = _onUnreachable && typeof AbortSignal !== 'undefined' && AbortSignal.timeout
    ? AbortSignal.timeout(8000) : undefined;
  try {
    const [me, st] = await Promise.all([
      fetch('/api/auth/me',     { credentials: 'same-origin', signal }),
      fetch('/api/auth/status', { credentials: 'same-origin', signal }),
    ]);
    // 503: the server is restarting (it answers nothing else meanwhile) —
    // the same affordance as an unreachable server, not the setup hint.
    if (me.status === 503 || st.status === 503) { restarting = true; throw new Error('restarting'); }
    // (a reverse proxy's 502 / 504 while the server is down or starting)
    if ([502, 504].includes(me.status) || [502, 504].includes(st.status)) throw new Error('unreachable');
    STATE.authStatus = await st.json().catch(() => ({}));
    if (me.ok) {
      STATE.user = (await me.json()).user;
      _syncUserChip();
      _signedInOnce = true;
      _crossSignal();                    // (every start-up signed in — a single sign-on too: the other tabs look)
      STATE._readyResolve?.(STATE.user);
      STATE._readyResolve = null;
      return STATE.user;
    }
  } catch {
    // Both probes failed — server is unreachable.  Show the overlay
    // with an explicit "can't reach server" affordance so the user
    // knows to check the connection / retry, instead of staring at a
    // login form that won't resolve.
    networkOk = false;
  }
  if (!networkOk) {
    if (_onUnreachable && !restarting) { _onUnreachable(); return null; }
    _showUnavailable(restarting);
    return null;
  }

  // No valid session.  If the server reports there's not a single user
  // yet (fresh install, no admin bootstrap), don't trap the user inside
  // a login overlay with no way out — show the bootstrap hint with a
  // "re-check" affordance so they can refresh status after running the
  // CLI without a full page reload.
  if (STATE.authStatus && STATE.authStatus.has_any_user === false) {
    _show();
    const el = document.getElementById('auth-overlay');
    el.querySelector('#auth-submit').disabled = _mode !== 'setup';
    el.querySelector('#auth-bootstrap-hint').hidden = false;
    return null;
  }
  _show();
  // Make sure submit is enabled in the regular re-auth case (e.g. after
  // a successful bootstrap → fresh login attempt).
  const el = document.getElementById('auth-overlay');
  el.querySelector('#auth-submit').disabled = false;
  return null;
}

// ── Re-auth on session expiry ───────────────────────────────────────────────
// Wrap the global ``fetch`` so any 401 from a same-origin /api call
// re-shows the login overlay.  The user keeps their app state — the
// overlay re-resolves ``Auth.ready`` once they sign back in and the
// triggering caller can retry.  Auth endpoints themselves (login,
// register, status, me) are skipped — they're allowed to 401 as part
// of their own flow.

let _reauthInFlight = null;

function _isAuthRoute(u) {
  // Routes that handle their own 401s — must NOT trigger the global
  // re-login overlay (would create double-modal / confusing UX).
  //   * login/register/status/me/reload — overlay's own probes
  //   * logout — by definition a 401 is "already signed out", no need to re-prompt
  //   * change-password — has its own inline error path; bad current
  //     password returns 401 but we want to show "wrong current password",
  //     not boot the user back to the login screen.
  return /\/api\/auth\/(login|register|setup|status|me|reload|logout|change-password)\b/.test(u);
}

// [auth-reauth:begin] — tests/js/auth_reauth.test.mjs runs this region as is
function _promptReauth() {
  // Synchronous in-flight guard — set the promise *before* awaiting
  // anything so concurrent 401s that race past the first call see a
  // non-null _reauthInFlight on their first check and bail out.
  if (_reauthInFlight) return _reauthInFlight;
  // Nobody has signed in on this page yet: the boot still waits on the
  // STATE.ready it made, and its card is up (or comes up with the boot's own
  // check).  A 401 from an early request then only waits for that sign-in:
  // it keeps the promise the boot awaits and doesn't show the card again
  // (which would take the focus from the field being typed in).
  if (!_signedInOnce && STATE._readyResolve) {
    const bootResolve = STATE._readyResolve;
    _reauthInFlight = new Promise(resolve => {
      STATE._readyResolve = (user) => {
        bootResolve(user);
        _reauthInFlight = null;
        resolve(user);
      };
    });
    return _reauthInFlight;
  }
  _reauthInFlight = (async () => {
    // (a resolver still waiting from before: answered too, never dropped)
    const bootResolve = STATE._readyResolve;
    STATE.user = null;
    _syncUserChip();
    STATE.ready = new Promise(res => { STATE._readyResolve = res; });
    // Capture the focused element so we can restore focus after sign-in.
    const focusedBefore = document.activeElement;
    // Refresh server-reported status (registration_open may have changed
    // since the user signed in, e.g. an admin closed signups).
    let restarting = false;
    try {
      const st = await fetch('/api/auth/status', { credentials: 'same-origin' });
      if (st.status === 503) restarting = true;
      else STATE.authStatus = await st.json().catch(() => ({}));
    } catch { /* network */ }
    return await new Promise(resolve => {
      if (restarting) _showUnavailable(true);
      else _show();
      // Hijack _readyResolve so the *original* resolver (from boot) doesn't
      // double-fire — only the reauth caller awaits this promise.
      const original = STATE._readyResolve;
      STATE._readyResolve = (user) => {
        original?.(user);
        bootResolve?.(user);
        _reauthInFlight = null;
        // Restore focus to whatever the user was interacting with before
        // the session expired, so they pick up exactly where they left off.
        if (focusedBefore && typeof focusedBefore.focus === 'function'
            && document.contains(focusedBefore)) {
          try { focusedBefore.focus(); } catch { /* ignore */ }
        }
        resolve(user);
      };
    });
  })();
  return _reauthInFlight;
}
// [auth-reauth:end]

// [auth-replay:begin] — tests/js/settings_set5.test.mjs runs this region as is
const _origFetch = window.fetch.bind(window);
window.fetch = async function _interceptedFetch(input, init) {
  const url = typeof input === 'string' ? input : (input?.url || '');
  const sentAs = _lastUserKey;           // (the account the request goes out for)
  const res = await _origFetch(input, init);
  if (res.status === 401 && url.startsWith('/api') && !_isAuthRoute(url)) {
    // (another account signed in while it was on its way: the 401 is the old
    // session's — no card, nothing sent again)
    if (sentAs !== null && _lastUserKey !== sentAs) return res;
    // Session expired mid-use.  Show the login overlay and, once the
    // user signs in, *replay* the original request so the caller sees a
    // fresh response instead of the stale 401.  This means clicking a
    // track and getting hit with re-auth no longer requires a second
    // click — the play continues automatically after sign-in.
    await _promptReauth();
    // (another account signed in: a request made for one account is never
    // sent again as another's — the caller gets the 401)
    if (sentAs !== null && _lastUserKey !== sentAs) return res;
    try {
      return await _origFetch(input, init);
    } catch (e) {
      // Replay failed (network / aborted) — fall back to the original 401
      // so callers can surface the failure themselves.
      return res;
    }
  }
  return res;
};
// [auth-replay:end]

async function logout() {
  // Unsaved Settings forms are asked about first (admin.js, once Settings has
  // been opened): "Keep editing" stays signed in.
  const leave = typeof window !== 'undefined' ? window.__sbSettingsLeave : null;
  if (typeof leave === 'function' && !(await leave('sign-out'))) return;
  // While the server restarts it answers 503 (Retry-After): the sign-out is
  // sent again until it lands, so the session never outlives the restart.
  // Given up (still restarting / unreachable after ~30 s): the page stays
  // signed in and says so, rather than reloading into a session that is
  // still valid.
  const deadline = Date.now() + 30000;
  let redirect = null;
  for (;;) {
    let res = null;
    try {
      res = await fetch('/api/auth/logout', {
        method:      'POST',
        credentials: 'same-origin',
      });
    } catch { /* network — retried below */ }
    if (res && res.status !== 503) {
      // Signed in through a reverse proxy: its logout address, else the
      // proxy would sign this browser in again at once.
      const j = res.ok ? await res.json().catch(() => ({})) : {};
      if (typeof j.redirect === 'string' && /^https?:\/\//i.test(j.redirect)) redirect = j.redirect;
      break;
    }
    if (Date.now() >= deadline) {
      Toast.error("Couldn't sign out — the server isn't answering. Try again in a moment.");
      return;
    }
    const after = Number(res?.headers.get('Retry-After')) || 2;
    await new Promise(r => setTimeout(r, Math.min(Math.max(after, 1), 5) * 1000));
  }
  STATE.user = null;
  _syncUserChip();
  _crossSignal();
  if (redirect) location.assign(redirect);
  else location.reload();
}

async function changePassword(currentPassword, newPassword) {
  const res = await fetch('/api/auth/change-password', {
    method:      'POST',
    credentials: 'same-origin',
    headers:     { 'Content-Type': 'application/json' },
    body:        JSON.stringify({
      current_password: currentPassword,
      new_password:     newPassword,
    }),
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.detail || `HTTP ${res.status}`);
  }
  Toast.ok('Password updated.');
}

// [auth-user-change:begin] — tests/js/settings_set5.test.mjs runs this region as is
// The last account signed in on this page (user name and role; null: none
// yet).  Another one signing in — the re-auth card after a session ended —
// is announced with ``sb:user-changed`` (admin.js: Settings drawn for the old
// one closes), before the requests the sign-in waited for go on.
let _lastUserKey = null;
function _noteUser(u) {
  if (!u) return;
  const key = `${u.username}\u0000${u.role}`;
  const changed = _lastUserKey !== null && key !== _lastUserKey;
  _lastUserKey = key;
  if (changed) {
    try { document.dispatchEvent(new CustomEvent('sb:user-changed', { detail: { user: u } })); }
    catch (e) { console.warn('[auth] user change', e); }
  }
}
// [auth-user-change:end]

// [auth-cross-tab:begin] — tests/js/settings_set6.test.mjs runs this region as is
// Another tab of this browser shares the session cookie: when it signs in as
// someone else, this page's requests already go out as that account, but the
// page (Settings above all) still shows the old one.  So the page asks the
// server who is signed in when it comes back into view (at most every
// _CROSS_MIN_MS) and at once when another tab says it signed in or out (a
// ``storage`` signal; no polling).
//   * Another account (or role) → the same path as the re-auth card
//     (_syncUserChip → _noteUser → ``sb:user-changed``).
//   * A 401 → the sign-in card, as for any request.
//   * The sign-in card up here and a session there (the other tab signed in)
//     → the card closes for it, as a sign-in on the card would (a page that
//     never got past its start-up loads again instead).
//   * An answer to a question asked before this tab signed in or out, or
//     before its card came or went, is dropped.
// Nothing is asked while the start-up check is on its way (no card, nobody
// signed in yet) or while a check is on its way.
const _CROSS_MIN_MS = 5000;
const _CROSS_KEY = 'sb_auth_signal';
let _crossAt = 0, _crossBusy = false, _crossDue = false;
const _cardUp = () => {
  const card = document.getElementById('auth-overlay');
  return !!card && !card.classList.contains('hidden');
};
async function _crossCheck(force) {
  if (_crossBusy) { if (force) _crossDue = true; return; }   // (asked again when it answers)
  if (!_cardUp() && (!STATE.user || !_signedInOnce)) return;
  const now = Date.now();
  if (!force && !_crossDue && now - _crossAt < _CROSS_MIN_MS) return;
  _crossAt = now; _crossDue = false; _crossBusy = true;
  // (what this tab knew when it asked: an answer that comes back after this
  // tab signed in or out itself, or after its card came or went, is stale)
  const askedAs = _lastUserKey, askedUp = _cardUp(), askedUser = STATE.user;
  let res = null;
  try { res = await fetch('/api/auth/me', { credentials: 'same-origin' }); }
  catch { res = null; }                               // (offline: asked again next time)
  finally {
    _crossBusy = false;
    // (another tab signed in while this answer was on its way)
    if (_crossDue && document.visibilityState === 'visible') setTimeout(() => _crossCheck(true), 0);
  }
  if (!res) return;
  if (_lastUserKey !== askedAs || _cardUp() !== askedUp || STATE.user !== askedUser) return;
  if (_cardUp()) {
    // (the card stays for a 401: it is already asking for a sign-in)
    const user = res.ok ? (await res.json().catch(() => ({}))).user : null;
    if (!user || !_cardUp()) return;
    // (a page that never got past its start-up loads again, as _retryNow does:
    // its start-up never read the server's sign-in status)
    if (!_signedInOnce) { location.reload(); return; }
    STATE.user = user;
    _syncUserChip();
    _clearPassword(document.getElementById('auth-overlay'));
    _hide();
    STATE._readyResolve?.(user);
    STATE._readyResolve = null;
    return;
  }
  if (!STATE.user || _reauthInFlight) return;
  if (res.status === 401) { _promptReauth(); return; }
  if (!res.ok) return;                                // (503 restarting, a proxy's 502: no news)
  const user = (await res.json().catch(() => ({}))).user;
  if (!user || STATE.user !== askedUser || _cardUp()) return;
  const was = STATE.user;
  if (user.username === was.username && user.role === was.role
      && user.display_name === was.display_name) return;
  STATE.user = user;
  _syncUserChip();
}
// Tell the other tabs (they hear it through ``storage``; this tab doesn't).
function _crossSignal() {
  try { localStorage.setItem(_CROSS_KEY, `${Date.now()}.${Math.random().toString(36).slice(2, 8)}`); }
  catch { /* storage off: they find out when they come into view */ }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') _crossCheck(false);
});
window.addEventListener('storage', (e) => {
  if (e.key !== _CROSS_KEY) return;
  if (document.visibilityState === 'visible') _crossCheck(true);
  else _crossDue = true;                              // (checked when it shows)
});
// [auth-cross-tab:end]

// The header's "signed in as" chip (index.html #user-chip): follows every
// change of the signed-in user — the start, a sign-in, a sign-out, a session
// that ended.  Hidden while nobody is signed in.
function _syncUserChip() {
  _noteUser(STATE.user);
  const chip = document.getElementById('user-chip');
  const name = document.getElementById('user-chip-name');
  if (!chip || !name) return;
  const u = STATE.user;
  chip.hidden = !u;
  name.textContent = u ? (u.display_name || u.username) : '—';
  chip.title = u ? `Signed in as ${u.username} (${u.role})` : '';
}
document.getElementById('user-chip-logout')?.addEventListener('click', () => logout());

export { parseSetupHash };

export const Auth = {
  boot,
  setUnreachableHandler,
  logout,
  changePassword,
  get user()       { return STATE.user; },
  get isAdmin()    { return STATE.user?.role === 'admin'; },
  // "Password sign-in for administrators only" in force (non-admins' account
  // password signs in nowhere — apps need an app password or an API key).
  get passwordHidden() { return !!STATE.authStatus?.sso?.password_hidden; },
  get canEdit()    { return STATE.user?.role === 'admin' || STATE.user?.role === 'edit'; },
  get ready()      { return STATE.ready; },
};

// Convenience: a single ``window.__sbAuth`` handle for modules that don't
// import directly (kept tiny — full API is the ES module).
window.__sbAuth = Auth;
