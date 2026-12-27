"""Lets people add the level editor to Claude on the web, desktop or phone as a custom connector, without a terminal.

    1. Claude calls /api/mcp without a key and is told (401) where to sign in.
    2. Claude opens /connect.html on the site, in the person's browser. That page knows the browser's own secret.
    3. The person presses Allow. The page sends the secret to /api/oauth/approve and gets a one-time code for Claude.
    4. Claude trades the code for a key at /api/oauth/token.

The key is the one agent.py already uses: it reaches the level editor open in that person's browser and nothing else, and
"Make a new key" in the editor cancels it. So there are no accounts here and nothing is stored. Codes live for two minutes
in memory, in the same single process as agent.py.

Anyone may start a sign-in, because the answer can only go to Claude: redirects are limited to Claude's own address and
to programs on the person's computer (Claude Code). That is why client registrations don't need to be remembered, and why
a client that names itself with a web address (a Client ID Metadata Document) is accepted without reading that document.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from urllib.parse import urlencode

from flask import jsonify, request

import agent

CLAUDE_CALLBACKS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")
LOCAL_CALLBACK_RE = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?/callback$")
CLIENT_RE = re.compile(r"^(buea-[0-9a-f]{32}|https://claude\.(ai|com)/[\w./-]{1,200})$")
CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,200}(:\d{1,5})?$")
CODE_S = 120
MAX_CODES = 1000

_lock = threading.Lock()
_codes: dict[str, dict] = {}


def site() -> str:
    """The address people see. The site forwards /api here, so the name it was asked for is in X-Forwarded-Host."""
    host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip() or request.host
    if not HOST_RE.match(host):
        host = request.host
    local = host.split(":")[0] in ("localhost", "127.0.0.1")
    return f"{'http' if local else 'https'}://{host}"


def challenge_header() -> str:
    return f'Bearer resource_metadata="{site()}/api/oauth/resource"'


def good_callback(uri) -> bool:
    return isinstance(uri, str) and (uri in CLAUDE_CALLBACKS or bool(LOCAL_CALLBACK_RE.match(uri)))


def register(app) -> None:
    def private(resp):
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def refuse(error, description, status=400):
        return private(jsonify({"error": error, "error_description": description})), status

    @app.get("/api/oauth/resource")
    @app.get("/.well-known/oauth-protected-resource/api/mcp")
    def oauth_resource():
        return private(jsonify({"resource": f"{site()}/api/mcp", "authorization_servers": [f"{site()}/api/oauth"],
                                "bearer_methods_supported": ["header"], "resource_name": "Buea level editor"}))

    @app.get("/.well-known/oauth-authorization-server/api/oauth")
    @app.get("/api/oauth/.well-known/oauth-authorization-server")
    @app.get("/api/oauth/.well-known/openid-configuration")
    def oauth_server():
        s = site()
        return private(jsonify({
            "issuer": f"{s}/api/oauth", "authorization_endpoint": f"{s}/connect.html",
            "token_endpoint": f"{s}/api/oauth/token", "registration_endpoint": f"{s}/api/oauth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "client_id_metadata_document_supported": True, "authorization_response_iss_parameter_supported": True}))

    @app.post("/api/oauth/register")
    def oauth_register():
        body = agent.body_object() or {}
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(good_callback(u) for u in uris):
            return refuse("invalid_redirect_uri", "Only Claude can connect to the level editor.")
        return private(jsonify({"client_id": f"buea-{secrets.token_hex(16)}", "client_id_issued_at": int(time.time()),
                                "redirect_uris": uris, "grant_types": ["authorization_code"], "response_types": ["code"],
                                "token_endpoint_auth_method": "none"})), 201

    @app.post("/api/oauth/approve")
    def oauth_approve():
        """The connect page's answer: where to send the browser next."""
        key, b = agent.tab_key(), agent.body_object() or {}
        if not good_callback(b.get("redirect_uri")) or not CLIENT_RE.match(str(b.get("client_id"))):
            return refuse("invalid_request", "This sign-in did not come from Claude.")
        back = {"iss": f"{site()}/api/oauth"}
        if isinstance(b.get("state"), str):
            back["state"] = b["state"][:2000]
        if b.get("allow") is not True:
            back["error"] = "access_denied"
        elif (b.get("response_type") != "code" or b.get("code_challenge_method") != "S256"
              or not CHALLENGE_RE.match(str(b.get("code_challenge")))):
            back["error"] = "invalid_request"
        elif b.get("resource") and b["resource"] != f"{site()}/api/mcp":
            back["error"] = "invalid_target"
        elif not key:
            return refuse("invalid_request", "Bad connection key.")
        else:
            now = time.monotonic()
            with _lock:
                for c in [c for c, v in _codes.items() if v["until"] < now]:
                    del _codes[c]
                if len(_codes) >= MAX_CODES:
                    return refuse("temporarily_unavailable", "Too many people are connecting. Try again in a minute.", 503)
                back["code"] = secrets.token_urlsafe(32)
                _codes[back["code"]] = {"key": key, "client": b["client_id"], "uri": b["redirect_uri"],
                                        "challenge": b["code_challenge"], "until": now + CODE_S}
        return private(jsonify({"redirect": f"{b['redirect_uri']}?{urlencode(back)}"}))

    @app.post("/api/oauth/token")
    def oauth_token():
        f = request.form
        if f.get("grant_type") != "authorization_code":
            return refuse("unsupported_grant_type", "Only authorization_code.")
        with _lock:
            c = _codes.pop(f.get("code", ""), None)              # a code works once, even if the rest is wrong
        proof = base64.urlsafe_b64encode(hashlib.sha256(f.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
        if (not c or c["until"] < time.monotonic() or f.get("client_id") != c["client"] or f.get("redirect_uri") != c["uri"]
                or not hmac.compare_digest(proof, c["challenge"])):
            return refuse("invalid_grant", "This sign-in has expired. Start again from Claude.")
        return private(jsonify({"access_token": c["key"], "token_type": "Bearer"}))
