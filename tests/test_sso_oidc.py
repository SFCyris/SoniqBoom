# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""OpenID Connect sign-in (core/sso.py, api/sso.py) against an in-process
fake provider (tests/_sso_fake_idp.py through httpx.MockTransport): the
happy path, and every refusal — state, binding, replay, iss, aud, azp, exp,
nonce, alg none / HS256 / unknown kid, unverified email, disabled account,
auto-create off/on, the admin group, offline mode, the password-hidden
option, and the client secret at rest.  In-process, no server, no network."""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from _sso_fake_idp import FakeIdP
from soniqboom.core import sso
from soniqboom.core import users as users_mod
from soniqboom.core.users import UserStore

PW = "Admin-pass-123!"
BASE = "http://127.0.0.1:8471"
ISS = "https://idp.example.test"


@pytest.fixture
def env(tmp_data_dir, monkeypatch):
    from soniqboom.main import app
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "0")
    st = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", st)
    admin = st.create("admin", PW, "admin")
    conf = {"oidc": {"enabled": True, "label": "Fake", "issuer": ISS,
                     "client_id": "soniqboom", "groups_claim": "groups",
                     # (name linking is off by default; most tests here link by name)
                     "auto_create": False, "link_by_username": True}, "share_base_url": BASE}

    def _read():
        d = json.loads(json.dumps({k: v for k, v in conf.items() if k != "share_base_url"}))
        d["_share_base_url"] = conf["share_base_url"]
        return d

    def _write(fn):
        cur = json.loads(json.dumps({k: v for k, v in conf.items() if k != "share_base_url"}))
        c = {"share_base_url": conf["share_base_url"]}
        fn(cur, c)
        conf.clear()
        conf.update(cur)
        conf["share_base_url"] = c["share_base_url"]
    monkeypatch.setattr(sso, "_read_conf", _read)
    monkeypatch.setattr(sso, "_write_conf", _write)
    idp = FakeIdP(ISS)
    monkeypatch.setattr(sso, "_transport", idp.transport())
    sso.invalidate()
    sso.forget_provider_cache()
    sso._pending.clear()
    # the client secret, encrypted the way the settings page stores it
    from soniqboom.core.credentials import encrypt
    conf["oidc"]["client_secret_enc"] = encrypt(idp.secret)
    sso.invalidate()

    class E:
        pass
    E.store, E.admin, E.idp, E.conf, E.app = st, admin, idp, conf, app

    def set_oidc(**kw):
        conf["oidc"].update(kw)
        sso.invalidate()
    E.set_oidc = staticmethod(set_oidc)

    def client():
        return TestClient(app, base_url=BASE, follow_redirects=False)
    E.client = staticmethod(client)

    def start(c, ui="desktop"):
        r = c.get(f"/api/auth/oidc/start?ui={ui}")
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith(ISS + "/authorize?"), loc
        return {k: v[0] for k, v in parse_qs(urlsplit(loc).query).items()}
    E.start = staticmethod(start)

    def finish(c, q, user="alice"):
        code = idp.issue_code(user, q)
        return c.get(f"/api/auth/oidc/callback?code={code}&state={q['state']}")
    E.finish = staticmethod(finish)

    def flow(user="alice", ui="desktop"):
        c = client()
        r = E.finish(c, E.start(c, ui), user)
        return c, r
    E.flow = staticmethod(flow)
    yield E
    sso.invalidate()
    sso.forget_provider_cache()


def _err(r):
    assert r.status_code == 303
    q = parse_qs(urlsplit(r.headers["location"]).query)
    return q.get("sso_error", [None])[0]


def _me(c):
    r = c.get("/api/auth/me")
    return r.json()["user"]["username"] if r.status_code == 200 else None


# ── happy path ───────────────────────────────────────────────────────────

def test_auth_request_carries_pkce_state_nonce_and_the_configured_redirect(env):
    c = env.client()
    q = env.start(c)
    assert q["response_type"] == "code" and q["client_id"] == "soniqboom"
    assert q["redirect_uri"] == f"{BASE}/api/auth/oidc/callback"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert len(q["state"]) >= 40 and len(q["nonce"]) >= 40
    assert set(q["scope"].split()) == {"openid", "profile", "email"}
    assert c.cookies.get("sb_oidc")


def test_redirect_uri_ignores_the_host_header(env):
    c = env.client()
    r = c.get("/api/auth/oidc/start", headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
    loc = r.headers["location"]
    assert "evil" not in loc
    assert parse_qs(urlsplit(loc).query)["redirect_uri"] == [f"{BASE}/api/auth/oidc/callback"]


def test_linked_by_username_signs_in(env):
    env.store.create("alice", PW, "edit")
    c, r = env.flow()
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert _me(c) == "alice"
    u = env.store.get_by_username("alice")
    assert (u.oidc_iss, u.oidc_sub) == (ISS, "sub-alice")
    # the token request: basic auth, PKCE verifier, the same redirect URI
    tr = env.idp.token_requests[-1]
    assert tr["headers"]["authorization"].startswith("Basic ")
    assert len(tr["form"]["code_verifier"]) >= 43
    # second sign-in goes by sub — even after a rename of the IdP's username
    env.idp.users["alice"]["preferred_username"] = "alice-renamed"
    c2, r2 = env.flow()
    assert _me(c2) == "alice"


def test_phone_ui_returns_to_m(env):
    env.store.create("alice", PW, "readonly")
    c, r = env.flow(ui="m")
    assert r.headers["location"] == "/m" and _me(c) == "alice"


def test_ps256_and_es256_tokens_verify(env):
    env.store.create("alice", PW, "readonly")
    for alg in ("PS256", "ES256"):
        env.idp.alg = alg
        c, r = env.flow()
        assert _me(c) == "alice", alg


# ── state / binding ──────────────────────────────────────────────────────

def test_wrong_state_is_refused(env):
    env.store.create("alice", PW, "readonly")
    c = env.client()
    q = env.start(c)
    code = env.idp.issue_code("alice", q)
    r = c.get(f"/api/auth/oidc/callback?code={code}&state=forged-state")
    assert _err(r) == "state" and _me(c) is None


def test_state_is_single_use(env):
    env.store.create("alice", PW, "readonly")
    c = env.client()
    q = env.start(c)
    assert env.finish(c, q).headers["location"] == "/"
    c.cookies.delete("sb_session")
    c.cookies.set("sb_oidc", "x", path="/api/auth/oidc/")
    r = env.finish(c, q)
    assert _err(r) == "state" and _me(c) is None


def test_state_from_another_browser_is_refused_and_burnt(env):
    env.store.create("alice", PW, "readonly")
    victim = env.client()
    q = env.start(victim)                         # the attacker's own flow …
    other = env.client()                          # … completed in another browser
    r = env.finish(other, q)
    assert _err(r) == "state" and _me(other) is None
    assert _err(env.finish(victim, q)) == "state"  # single use, even refused


def test_expired_state_is_refused(env, monkeypatch):
    env.store.create("alice", PW, "readonly")
    c = env.client()
    q = env.start(c)
    sso._pending[q["state"]]["exp"] = time.monotonic() - 1
    assert _err(env.finish(c, q)) == "state"


def test_provider_error_is_reported(env):
    c = env.client()
    q = env.start(c)
    r = c.get(f"/api/auth/oidc/callback?error=access_denied&state={q['state']}")
    assert _err(r) == "denied"


# ── ID token checks ──────────────────────────────────────────────────────

@pytest.mark.parametrize("over, why", [
    ({"iss": "https://evil.example.test"}, "iss"),
    ({"aud": "someone-else"}, "aud"),
    ({"aud": ["soniqboom", "other"]}, "azp missing with several audiences"),
    ({"aud": ["soniqboom", "other"], "azp": "other"}, "azp of another client"),
    ({"exp": int(time.time()) - 3600}, "expired"),
    ({"iat": int(time.time()) + 3600}, "issued in the future"),
    ({"nbf": int(time.time()) + 3600}, "not valid yet"),
    ({"nonce": "not-the-nonce"}, "nonce"),
    ({"nonce": ...}, "nonce missing"),
    ({"exp": ...}, "exp missing"),
    ({"sub": ""}, "empty sub"),
])
def test_bad_claims_are_refused(env, over, why):
    env.store.create("alice", PW, "readonly")
    env.idp.claim_overrides = over
    c, r = env.flow()
    assert _err(r) == "token", why
    assert _me(c) is None, why


def test_several_audiences_with_our_azp_pass(env):
    env.store.create("alice", PW, "readonly")
    env.idp.claim_overrides = {"aud": ["soniqboom", "other"], "azp": "soniqboom"}
    c, r = env.flow()
    assert _me(c) == "alice"


@pytest.mark.parametrize("alg", ["none", "HS256"])
def test_alg_none_and_hs256_with_the_public_key_are_refused(env, alg):
    env.store.create("alice", PW, "readonly")
    env.idp.alg = alg
    c, r = env.flow()
    assert _err(r) == "token" and _me(c) is None


@pytest.mark.parametrize("alg", ["none", "HS256", "RS384", "EdDSA", None])
def test_the_alg_allowlist_refuses_before_any_key_is_tried(alg):
    # The allowlist is the first line; the key and signature checks behind it
    # also refuse these, so pin the allowlist's own refusal.
    import base64

    def b64(o):
        return base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    hdr = {"typ": "JWT"} if alg is None else {"alg": alg, "typ": "JWT"}
    tok = f"{b64(hdr)}.{b64({'sub': 'x'})}.c2ln"
    with pytest.raises(sso.SsoError) as ei:
        sso.verify_signature(tok, [{"kty": "RSA", "kid": "k", "n": "AQAB", "e": "AQAB"}])
    assert "not allowed" in ei.value.detail


def test_unknown_kid_refetches_jwks_once_then_refuses(env):
    env.store.create("alice", PW, "readonly")
    env.idp.kid = "rotated-away"
    c, r = env.flow()
    assert _err(r) == "token"
    hits = env.idp.jwks_hits
    assert hits == 2                      # the cached read + one refetch
    c, r = env.flow()                     # within a minute: no further refetch
    assert _err(r) == "token" and env.idp.jwks_hits == hits


def test_a_new_kid_is_picked_up_by_the_refetch(env):
    env.store.create("alice", PW, "readonly")
    env.idp.publish_ec = False
    env.idp.alg = "RS256"
    c, r = env.flow()                     # caches the JWKS without the EC key
    assert _me(c) == "alice"
    env.idp.publish_ec = True             # the provider adds a key …
    env.idp.alg = "ES256"                 # … and signs with it
    c, r = env.flow()
    assert _me(c) == "alice"


def test_signature_of_another_key_is_refused(env):
    env.store.create("alice", PW, "readonly")
    from cryptography.hazmat.primitives.asymmetric import rsa
    env.idp.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sso._jwks.clear()
    c, r = env.flow()                     # (the JWKS now serves the new key)
    assert _me(c) == "alice"
    good = env.idp.jwks()
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    env.idp.rsa = other                   # signs with a key the JWKS won't have …
    real_jwks = env.idp.jwks
    env.idp.jwks = lambda: good           # … since the provider still serves the old one
    c, r = env.flow()
    assert _err(r) == "token"
    env.idp.jwks = real_jwks


def test_verify_signature_unit_refusals():
    idp = FakeIdP(ISS)
    keys = idp.jwks()["keys"]
    claims = {"iss": ISS, "sub": "x"}
    assert sso.verify_signature(idp.sign(claims), keys)["sub"] == "x"
    with pytest.raises(sso.SsoError):     # a key's "alg" pins it
        sso.verify_signature(idp.sign(claims, "PS256"), [dict(keys[0], alg="RS256")])
    with pytest.raises(sso.SsoError):     # an "enc" key never verifies
        sso.verify_signature(idp.sign(claims), [dict(keys[0], use="enc")])
    with pytest.raises(sso.UnknownKid):
        sso.verify_signature(idp.sign(claims, kid="zz"), keys)
    tok = idp.sign(claims)
    h, p, s = tok.split(".")
    with pytest.raises(sso.SsoError):     # a payload changed after signing
        sso.verify_signature(f"{h}.{p[:-2]}AA.{s}", keys)
    with pytest.raises(sso.SsoError):
        sso.verify_signature("a.b", keys)
    import base64
    crit = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "kid": "rsa-1", "crit": ["x"]}).encode()).rstrip(b"=").decode()
    with pytest.raises(sso.SsoError):
        sso.verify_signature(f"{crit}.{p}.{s}", keys)


# ── accounts ─────────────────────────────────────────────────────────────

def test_unknown_user_refused_when_auto_create_is_off(env):
    c, r = env.flow()
    assert _err(r) == "no_account" and env.store.get_by_username("alice") is None


def test_auto_create_makes_a_default_role_account_with_no_known_password(env):
    env.set_oidc(auto_create=True, default_role="edit")
    c, r = env.flow()
    assert _me(c) == "alice"
    u = env.store.get_by_username("alice")
    assert u.role == "edit" and u.auth_source == "oidc" and u.oidc_sub == "sub-alice"
    assert u.email == "alice@example.com"
    assert u.subsonic_password == ""      # token sign-in off until an app password
    # its random password is nobody's: a password sign-in fails
    assert env.client().post("/api/auth/login", json={"username": "alice", "password": ""}).status_code in (401, 422)


def test_admin_group_makes_an_admin_and_its_loss_demotes_an_sso_account(env):
    env.set_oidc(auto_create=True, admin_group="sb-admins")
    env.idp.users["alice"]["groups"] = ["users", "sb-admins"]
    c, r = env.flow()
    assert env.store.get_by_username("alice").role == "admin"
    env.idp.users["alice"]["groups"] = ["users"]
    c, r = env.flow()
    assert _me(c) == "alice"
    assert env.store.get_by_username("alice").role == "readonly"


def test_admin_group_never_demotes_a_password_account_or_the_last_admin(env):
    env.store.create("alice", PW, "admin")             # made by an administrator
    env.set_oidc(admin_group="sb-admins")
    env.idp.users["alice"]["groups"] = ["sb-admins"]   # (linked as a group member)
    env.flow()
    env.idp.users["alice"]["groups"] = ["users"]
    c, r = env.flow()
    assert _me(c) == "alice" and env.store.get_by_username("alice").role == "admin"


def test_an_admin_account_is_never_linked_by_name_alone(env):
    # A provider that lets anyone pick a name: "mallory" calls herself Admin.
    env.idp.users["mallory"] = {"sub": "sub-mallory", "preferred_username": "Admin",
                                "groups": ["users"]}
    c, r = env.flow("mallory")
    assert _err(r) == "admin_link" and _me(c) is None
    assert env.store.get_by_username("admin").oidc_sub is None
    # with an admin group set but not held: still refused
    env.set_oidc(admin_group="sb-admins")
    c, r = env.flow("mallory")
    assert _err(r) == "admin_link"
    # a member of the admin group links it
    env.idp.users["mallory"]["groups"] = ["sb-admins"]
    c, r = env.flow("mallory")
    assert _me(c) == "admin"
    # a verified email links an admin account without the group
    env.store.create("root2", PW, "admin")
    env.store.set_sso_fields(env.store.get_by_username("root2").id, email="r2@example.com")
    env.set_oidc(link_by_email=True, admin_group="")
    env.idp.users["r2"] = {"sub": "sub-r2", "preferred_username": "someone",
                           "email": "r2@example.com", "email_verified": True}
    c, r = env.flow("r2")
    assert _me(c) == "root2"


def test_a_name_outside_the_user_name_rules_never_links(env):
    env.store.create("kevin", PW, "readonly")
    # the Kelvin sign lower-cases to "k"
    env.idp.users["k2"] = {"sub": "sub-k2", "preferred_username": "\u212aevin"}
    c, r = env.flow("k2")
    assert _err(r) == "no_account" and _me(c) is None
    assert env.store.get_by_username("kevin").oidc_sub is None


def test_auto_created_accounts_never_claim_a_restored_backups_data(env):
    from soniqboom.core.user_data import claim_accounts
    env.set_oidc(auto_create=True)
    c, r = env.flow()
    assert _me(c) == "alice"
    assert "alice" not in claim_accounts(env.store.list_users())


def test_a_start_flood_from_one_address_keeps_other_sign_ins(env, monkeypatch):
    monkeypatch.setattr(sso, "_PENDING_MAX", 100)
    env.store.create("alice", PW, "readonly")
    victim = env.client()
    q = env.start(victim)
    flood = TestClient(env.app, base_url=BASE, follow_redirects=False,
                       client=("203.0.113.66", 5000))
    for _ in range(150):
        flood.get("/api/auth/oidc/start")
    assert sum(1 for r in sso._pending.values() if r["client"] == "203.0.113.66") <= 30
    r = env.finish(victim, q)
    assert _me(victim) == "alice", _err(r)


def test_a_failed_discovery_is_not_fetched_again_on_every_click(env, monkeypatch):
    import httpx
    hits = []

    def down(req):
        hits.append(1)
        return httpx.Response(503, json={})
    monkeypatch.setattr(sso, "_transport", httpx.MockTransport(down))
    sso.forget_provider_cache()
    for _ in range(5):
        r = env.client().get("/api/auth/oidc/start")
        assert _err(r) == "provider"
    assert len(hits) == 1


def test_every_server_message_has_a_sign_in_page_text():
    import pathlib
    import re as _re
    js = (pathlib.Path(__file__).resolve().parent.parent
          / "soniqboom/frontend/js/auth.js").read_text()
    block = js[js.index("const _SSO_ERRORS"):]
    block = block[:block.index("};")]
    keys = set(_re.findall(r"^\s*([a-z_]+):", block, _re.M))
    assert keys == set(sso.MESSAGES)


def test_admin_group_promotes_a_linked_account(env):
    env.store.create("alice", PW, "readonly")
    env.set_oidc(admin_group="sb-admins")
    env.idp.users["alice"]["groups"] = ["sb-admins"]
    env.flow()
    assert env.store.get_by_username("alice").role == "admin"


def test_disabled_account_is_refused(env):
    u = env.store.create("alice", PW, "readonly")
    env.store.update(u.id, enabled=False)
    c, r = env.flow()
    assert _err(r) == "disabled" and _me(c) is None


def test_disabled_linked_account_is_refused(env):
    u = env.store.create("alice", PW, "readonly")
    env.flow()                                           # linked now
    env.store.update(u.id, enabled=False)
    c, r = env.flow()
    assert _err(r) == "disabled"


def test_account_linked_to_another_sub_is_not_taken_over(env):
    u = env.store.create("alice", PW, "readonly")
    env.store.set_sso_fields(u.id, oidc_iss=ISS, oidc_sub="someone-else")
    c, r = env.flow()
    assert _err(r) == "linked_elsewhere" and _me(c) is None


def test_link_by_username_can_be_turned_off(env):
    env.store.create("alice", PW, "readonly")
    env.set_oidc(link_by_username=False)
    c, r = env.flow()
    assert _err(r) == "no_account"


def test_link_by_username_is_off_when_never_set(env):
    env.store.create("alice", PW, "readonly")
    env.conf["oidc"].pop("link_by_username")
    sso.invalidate()
    assert sso.oidc_conf().link_by_username is False
    c, r = env.flow()
    assert _err(r) == "no_account" and _me(c) is None
    assert env.store.get_by_username("alice").oidc_sub is None
    # the settings page reads the default too
    a = env.client()
    a.post("/api/auth/login", json={"username": "admin", "password": PW})
    assert a.get("/api/auth/sso/settings").json()["oidc"]["link_by_username"] is False
    # turned on, the same sign-in links
    env.set_oidc(link_by_username=True)
    c, r = env.flow()
    assert _me(c) == "alice"


def test_email_link_needs_email_verified_true(env):
    u = env.store.create("bob", PW, "readonly")
    env.store.set_sso_fields(u.id, email="Alice@Example.com")
    env.set_oidc(link_by_email=True, link_by_username=False)
    for bad in (False, "true", None):
        env.idp.users["alice"]["email_verified"] = bad
        c, r = env.flow()
        assert _err(r) == "no_account", bad
    env.idp.users["alice"]["email_verified"] = True
    c, r = env.flow()
    assert _me(c) == "bob"
    assert env.store.get_by_username("bob").oidc_sub == "sub-alice"


def test_email_link_is_off_by_default(env):
    u = env.store.create("bob", PW, "readonly")
    env.store.set_sso_fields(u.id, email="alice@example.com")
    env.set_oidc(link_by_username=False)
    c, r = env.flow()
    assert _err(r) == "no_account"


def test_existing_session_of_another_user_is_replaced(env):
    env.store.create("alice", PW, "readonly")
    c = env.client()
    old = c.post("/api/auth/login", json={"username": "admin", "password": PW}).cookies.get("sb_session")
    assert _me(c) == "admin"
    env.finish(c, env.start(c))
    assert _me(c) == "alice"
    assert env.store.lookup_session(old) is None


# ── availability ─────────────────────────────────────────────────────────

def test_offline_mode_makes_oidc_unavailable_with_a_message(env, monkeypatch):
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "1")
    c = env.client()
    st = c.get("/api/auth/status").json()["sso"]["oidc"]
    assert st["available"] is False and "Offline mode" in st["reason"]
    r = c.get("/api/auth/oidc/start")
    assert _err(r) == "offline"


def test_offline_mode_keeps_a_provider_on_the_local_network(env, monkeypatch):
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "1")
    env.set_oidc(issuer="http://127.0.0.1:9")
    assert sso.oidc_state()[0] is True


def test_no_public_address_means_unavailable(env):
    env.conf["share_base_url"] = ""
    sso.invalidate()
    st = env.client().get("/api/auth/status").json()["sso"]["oidc"]
    assert st["available"] is False
    assert _err(env.client().get("/api/auth/oidc/start")) == "unavailable"


def test_status_without_oidc(env):
    env.set_oidc(enabled=False)
    st = env.client().get("/api/auth/status").json()["sso"]
    assert st["oidc"] is None and st["password_hidden"] is False


def test_hidden_password_refuses_non_admins_but_never_admins(env):
    env.store.create("carol", PW, "edit")
    env.set_oidc(hide_password=True)
    c = env.client()
    assert c.get("/api/auth/status").json()["sso"]["password_hidden"] is True
    assert c.get("/api/auth/status").json()["registration_open"] is False
    r = c.post("/api/auth/login", json={"username": "carol", "password": PW})
    assert r.status_code == 401 and "Sign in with Fake" in r.json()["detail"]
    # the same answer for a wrong password: nothing tells the two apart
    w = c.post("/api/auth/login", json={"username": "carol", "password": "nope-nope-1A!"})
    assert (w.status_code, w.json()) == (r.status_code, r.json())
    r = c.post("/api/auth/login", json={"username": "admin", "password": PW})
    assert r.status_code == 200
    # offline (provider unavailable): the password works for everyone again
    env.set_oidc(issuer="https://idp.example.test", enabled=False)
    assert env.client().post("/api/auth/login", json={"username": "carol", "password": PW}).status_code == 200


# ── admin settings ───────────────────────────────────────────────────────

def _admin_client(env):
    c = env.client()
    assert c.post("/api/auth/login", json={"username": "admin", "password": PW}).status_code == 200
    return c


def test_settings_are_admin_only(env):
    env.store.create("dave", PW, "edit")
    c = env.client()
    assert c.get("/api/auth/sso/settings").status_code == 401
    c.post("/api/auth/login", json={"username": "dave", "password": PW})
    assert c.get("/api/auth/sso/settings").status_code == 403
    assert c.put("/api/auth/sso/settings", json={"oidc": {"enabled": False}}).status_code == 403


def test_client_secret_is_encrypted_and_never_returned(env):
    c = _admin_client(env)
    r = c.put("/api/auth/sso/settings", json={"oidc": {"client_secret": "brand-new-secret"}})
    assert r.status_code == 200
    body = r.text
    assert "brand-new-secret" not in body and r.json()["oidc"]["client_secret_set"] is True
    stored = env.conf["oidc"]["client_secret_enc"]
    assert "brand-new-secret" not in stored and stored
    assert sso.oidc_conf().client_secret() == "brand-new-secret"
    assert "brand-new-secret" not in c.get("/api/auth/sso/settings").text
    # omitted: kept; "": removed
    c.put("/api/auth/sso/settings", json={"oidc": {"label": "X"}})
    assert sso.oidc_conf().client_secret() == "brand-new-secret"
    c.put("/api/auth/sso/settings", json={"oidc": {"client_secret": ""}})
    assert sso.oidc_conf().client_secret() == ""


@pytest.mark.parametrize("bad", [
    {"oidc": {"issuer": "ftp://x"}},
    {"oidc": {"issuer": "https://x/?a=1"}},
    {"oidc": {"default_role": "admin"}},
    {"oidc": {"scopes": "openid \"bad"}},
    {"proxy": {"trusted": "0.0.0.0/0"}},
    {"proxy": {"trusted": "10.0.0.0/8"}},
    {"proxy": {"trusted": "::/0"}},
    {"proxy": {"trusted": "not-an-ip"}},
    {"proxy": {"user_header": "Bad Header"}},
    {"public_base_url": "javascript:alert(1)"},
])
def test_invalid_settings_are_refused(env, bad):
    c = _admin_client(env)
    before = json.dumps(env.conf, sort_keys=True)
    r = c.put("/api/auth/sso/settings", json=bad)
    assert r.status_code in (400, 422), r.text
    assert json.dumps(env.conf, sort_keys=True) == before


def test_settings_cross_origin_put_is_refused(env):
    c = _admin_client(env)
    r = c.put("/api/auth/sso/settings", json={"oidc": {"enabled": False}},
              headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert env.conf["oidc"]["enabled"] is True


def test_oidc_test_endpoint_reads_discovery(env):
    c = _admin_client(env)
    r = c.post("/api/auth/sso/oidc/test")
    assert r.status_code == 200 and r.json()["issuer"] == ISS and r.json()["keys"] == 2


def test_account_email_and_unlink(env):
    u = env.store.create("alice", PW, "readonly")
    env.flow()
    c = _admin_client(env)
    assert c.put(f"/api/auth/sso/accounts/{u.id}", json={"email": "nope"}).status_code == 400
    assert c.put(f"/api/auth/sso/accounts/{u.id}", json={"email": "a@b.example"}).json()["user"]["email"] == "a@b.example"
    r = c.delete(f"/api/auth/sso/accounts/{u.id}/oidc")
    assert r.status_code == 200 and r.json()["user"]["oidc_sub"] is None
    assert c.delete("/api/auth/sso/accounts/nope/oidc").status_code == 404


def test_api_key_for_an_sso_account_needs_a_fresh_provider_sign_in(env, monkeypatch):
    env.set_oidc(auto_create=True)
    c, r = env.flow()
    r = c.post("/api/me/api-keys", json={"name": "app", "current_password": ""})
    assert r.status_code == 200 and r.json()["key"]
    # an old session (or a cookie used elsewhere) can't mint one
    monkeypatch.setattr(sso, "_PROOF_SEC", -1.0)
    r = c.post("/api/me/api-keys", json={"name": "app2", "current_password": ""})
    assert r.status_code == 403


def test_without_an_enabled_admin_a_sign_on_never_creates_or_promotes_one(env):
    """(Security review N3.)  Accounts but no enabled administrator: the
    first administrator comes from the setup code or the CLI only — an OIDC
    sign-in in the admin group neither promotes a linked account nor creates
    one (the proxy header already returned early)."""
    env.store._users[env.admin.id].enabled = False
    assert not env.store.has_any_admin()
    env.set_oidc(admin_group="sb-admins", auto_create=True)
    env.idp.users["alice"]["groups"] = ["sb-admins"]
    # no account yet: not created
    c, r = env.flow()
    assert _err(r) == "not_set_up" and env.store.get_by_username("alice") is None
    # a linked readonly account: signs in, stays readonly
    env.store.create("alice", PW, "readonly")
    c, r = env.flow()
    assert _me(c) == "alice"
    assert env.store.get_by_username("alice").role == "readonly"
    assert not env.store.has_any_admin()
