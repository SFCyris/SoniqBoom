# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake OpenID Connect provider for the SSO tests: discovery, JWKS (keys
made here with ``cryptography``), an authorization endpoint with a tiny login
form, and a token endpoint that checks the client secret, the redirect URI and
the PKCE verifier.  Used in-process through ``httpx.MockTransport``
(``transport()``) and, for the browser run, as a real HTTP server
(``serve()``)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _int(n: int, size: int | None = None) -> str:
    return b64u(n.to_bytes(size or (n.bit_length() + 7) // 8, "big"))


class FakeIdP:
    def __init__(self, issuer: str, client_id: str = "soniqboom", secret: str = "s3cret"):
        self.issuer = issuer
        self.client_id = client_id
        self.secret = secret
        self.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.ec = ec.generate_private_key(ec.SECP256R1())
        self.rsa_kid, self.ec_kid = "rsa-1", "ec-1"
        self.codes: dict[str, dict] = {}
        self.users = {"alice": {"sub": "sub-alice", "preferred_username": "alice",
                                "email": "alice@example.com", "email_verified": True,
                                "groups": ["users"]}}
        # Per-test overrides of what the next token carries.
        self.alg = "RS256"
        self.kid: "str | None" = None          # None: the key's own kid
        self.claim_overrides: dict = {}
        self.extra_keys: list[dict] = []
        self.jwks_hits = 0
        self.token_requests: list[dict] = []
        self.publish_ec = True

    # ── keys / tokens ───────────────────────────────────────────────────
    def jwks(self) -> dict:
        pn = self.rsa.public_key().public_numbers()
        keys = [{"kty": "RSA", "kid": self.rsa_kid, "use": "sig", "n": _int(pn.n), "e": _int(pn.e)}]
        if self.publish_ec:
            en = self.ec.public_key().public_numbers()
            keys.append({"kty": "EC", "kid": self.ec_kid, "crv": "P-256", "use": "sig",
                         "x": _int(en.x, 32), "y": _int(en.y, 32)})
        return {"keys": keys + self.extra_keys}

    def sign(self, claims: dict, alg: str | None = None, kid: "str | None | bool" = None) -> str:
        alg = alg or self.alg
        hdr = {"alg": alg, "typ": "JWT"}
        k = kid if kid is not None else (self.kid if self.kid is not None else
                                         (self.ec_kid if alg == "ES256" else self.rsa_kid))
        if k is not False:
            hdr["kid"] = k
        si = f"{b64u(json.dumps(hdr).encode())}.{b64u(json.dumps(claims).encode())}".encode()
        if alg == "RS256":
            sig = self.rsa.sign(si, padding.PKCS1v15(), hashes.SHA256())
        elif alg == "PS256":
            sig = self.rsa.sign(si, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                                hashes.SHA256())
        elif alg == "ES256":
            r, s = decode_dss_signature(self.ec.sign(si, ec.ECDSA(hashes.SHA256())))
            sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        elif alg == "HS256":
            # The alg-confusion attack: HMAC keyed with the RSA PUBLIC key.
            pub = self.rsa.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
            sig = hmac.new(pub, si, hashlib.sha256).digest()
        elif alg == "none":
            sig = b""
        else:
            raise ValueError(alg)
        return f"{si.decode()}.{b64u(sig)}"

    def claims_for(self, user: str, nonce: str) -> dict:
        now = int(time.time())
        c = {"iss": self.issuer, "aud": self.client_id, "iat": now, "exp": now + 300,
             "nonce": nonce, **self.users[user]}
        c.update(self.claim_overrides)
        return {k: v for k, v in c.items() if v is not ...}

    # ── endpoints ───────────────────────────────────────────────────────
    def discovery(self) -> dict:
        return {"issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/authorize",
                "token_endpoint": f"{self.issuer}/token",
                "jwks_uri": f"{self.issuer}/jwks",
                "response_types_supported": ["code"],
                "id_token_signing_alg_values_supported": ["RS256", "ES256", "PS256"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"]}

    def issue_code(self, user: str, query: dict) -> str:
        """What the login form does: a code for ``user`` bound to the
        request's nonce, redirect URI and PKCE challenge."""
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"user": user, "nonce": query.get("nonce", ""),
                            "redirect_uri": query.get("redirect_uri"),
                            "challenge": query.get("code_challenge"),
                            "method": query.get("code_challenge_method")}
        return code

    def token(self, form: dict, headers: dict) -> tuple[int, dict]:
        self.token_requests.append({"form": form, "headers": headers})
        auth = headers.get("authorization", "")
        want = "Basic " + base64.b64encode(f"{self.client_id}:{self.secret}".encode()).decode()
        if auth != want:
            return 401, {"error": "invalid_client"}
        rec = self.codes.pop(form.get("code", ""), None)
        if rec is None or form.get("grant_type") != "authorization_code":
            return 400, {"error": "invalid_grant"}
        if form.get("redirect_uri") != rec["redirect_uri"]:
            return 400, {"error": "invalid_grant", "error_description": "redirect_uri"}
        ver = form.get("code_verifier", "")
        if rec["method"] != "S256" or b64u(hashlib.sha256(ver.encode()).digest()) != rec["challenge"]:
            return 400, {"error": "invalid_grant", "error_description": "pkce"}
        return 200, {"access_token": "at", "token_type": "Bearer",
                     "id_token": self.sign(self.claims_for(rec["user"], rec["nonce"]))}

    def login_page(self, query: dict) -> str:
        q = urlencode(query)
        return ("<!doctype html><title>Fake IdP</title><form method=post action='/login?" + q
                + "'><input name=user id=user value=alice><button id=go>Log in</button></form>")

    # ── in-process transport ────────────────────────────────────────────
    def transport(self):
        import httpx

        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            base = urlsplit(self.issuer).path.rstrip("/")
            p = path[len(base):] if path.startswith(base) else path
            if p == "/.well-known/openid-configuration":
                return httpx.Response(200, json=self.discovery())
            if p == "/jwks":
                self.jwks_hits += 1
                return httpx.Response(200, json=self.jwks())
            if p == "/token" and req.method == "POST":
                form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
                st, body = self.token(form, {k.lower(): v for k, v in req.headers.items()})
                return httpx.Response(st, json=body)
            return httpx.Response(404, json={"error": "not found"})
        return httpx.MockTransport(handler)


def serve(idp: FakeIdP, host: str, port: int):
    """``idp`` as a real HTTP server in a thread (the browser run)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body, ctype="application/json", headers=()):
            data = body if isinstance(body, bytes) else (
                json.dumps(body).encode() if ctype == "application/json" else body.encode())
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/.well-known/openid-configuration":
                return self._send(200, idp.discovery())
            if u.path == "/jwks":
                return self._send(200, idp.jwks())
            if u.path == "/authorize":
                return self._send(200, idp.login_page(q), "text/html")
            return self._send(404, {"error": "nf"})

        def do_POST(self):
            u = urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/token":
                st, body = idp.token(form, {k.lower(): v for k, v in self.headers.items()})
                return self._send(st, body)
            if u.path == "/login":
                code = idp.issue_code(form.get("user", "alice"), q)
                loc = q["redirect_uri"] + "?" + urlencode({"code": code, "state": q.get("state", "")})
                return self._send(302, b"", "text/plain", [("Location", loc)])
            return self._send(404, {"error": "nf"})

    srv = ThreadingHTTPServer((host, port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
