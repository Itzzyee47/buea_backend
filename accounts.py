"""Who is asking: sign-in with Google, the admin account, and the shared password it replaces.

    1. The site shows Google's button (GOOGLE_CLIENT_ID) and sends the signed answer to /api/auth/google.
    2. Google's signature is checked here. People are known by Google's permanent id, never by their email address.
    3. The browser gets a session cookie that page scripts can't read. Only its hash is stored.

The admin is the first person to sign in with the address in STUDIO_ADMIN_EMAIL; from then on the role belongs to that
Google account. Until that moment STUDIO_TOKEN, the shared password, still works. After it, the password is refused.
Without GOOGLE_CLIENT_ID there are no accounts and everything works with the password, as before.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from flask import g, jsonify, request

import oauth
import store

CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
ADMIN_EMAIL = os.environ.get("STUDIO_ADMIN_EMAIL", "").strip().lower()
# What the admin can change on the Admin page. STUDIO_SIGNUP only says how sign-up starts out.
DEFAULTS = {"signup": os.environ.get("STUDIO_SIGNUP", "").strip().lower() == "open", "approval": True, "levels": 10, "mb": 50}
MOST = {"levels": 1000, "mb": 1000}
TOKEN = os.environ.get("STUDIO_TOKEN")
COOKIE = "buea_session"
SESSION_DAYS = 30


def verify_google(credential: str) -> dict | None:
    """The claims Google signed for this site, or None."""
    from google.auth import exceptions
    from google.auth.transport import requests as transport
    from google.oauth2 import id_token
    try:
        return id_token.verify_oauth2_token(credential, transport.Request(), CLIENT_ID, clock_skew_in_seconds=10)
    except (ValueError, exceptions.GoogleAuthError):
        return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def has_admin(c) -> bool:
    return c.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone() is not None


def identify() -> None:
    """Sets g.user (a row, or None) and g.password (the shared password, or an open local server, gave the rights)."""
    g.user, g.password = None, False
    cookie = request.cookies.get(COOKIE)
    # a session only counts for requests made by the site's own pages (the cookie is SameSite=Lax as well)
    if cookie and CLIENT_ID and request.headers.get("Sec-Fetch-Site") != "cross-site":
        with store.db() as c:
            g.user = c.execute("""SELECT users.* FROM sessions JOIN users ON users.id = user_id
                                  WHERE token_hash = ? AND expires_at > ? AND status = 'active'""",
                               (_hash(cookie), store.now())).fetchone()
    if g.user:
        return
    if TOKEN:
        sent = request.headers.get("Authorization", "")
        if hmac.compare_digest(sent.encode(), f"Bearer {TOKEN}".encode()):
            g.password = password_works()
    elif not CLIENT_ID:
        g.password = True


def settings(c) -> dict:
    return {**DEFAULTS, **(store.get_meta(c, "settings") or {})}


def limits(c) -> dict | None:
    """How many levels and how many MB of models the person may have. None: no limit (the admin)."""
    if is_admin() or not g.user:
        return None
    s = settings(c)
    return {k: s[k] if g.user[f"max_{k}"] is None else g.user[f"max_{k}"] for k in MOST}


def password_works() -> bool:
    if not CLIENT_ID:
        return True
    with store.db() as c:
        return not has_admin(c)


def signed_in() -> bool:
    return bool(g.user) or g.password


def is_admin() -> bool:
    return g.password or bool(g.user and g.user["role"] == "admin")


def owns(owner_id) -> bool:
    return is_admin() or bool(g.user and owner_id == g.user["id"])


def who() -> dict:
    """For the activity record. "claude" is what the level editor says when Claude pressed Save for the person."""
    via = "password" if g.password else "claude" if request.headers.get("X-Studio-Via") == "claude" else "site"
    return {"id": g.user["id"] if g.user else None, "via": via}


def _public(u) -> dict | None:
    return {"name": u["name"], "email": u["email"], "role": u["role"]} if u else None


def register(app) -> None:
    @app.get("/api/auth/me")
    def auth_me():
        with store.db() as c:
            return jsonify({"clientId": CLIENT_ID or None, "user": _public(g.user), "admin": is_admin(), "signup": settings(c)["signup"]})

    @app.post("/api/auth/google")
    def auth_google():
        body = request.get_json(silent=True)
        credential = body.get("credential") if isinstance(body, dict) else None
        if not CLIENT_ID:
            return jsonify({"error": "Accounts are not set up on this server."}), 404
        claims = verify_google(credential) if isinstance(credential, str) and len(credential) < 8000 else None
        if not claims or not claims.get("sub") or not claims.get("email"):
            return jsonify({"error": "Google did not confirm this sign-in. Try again."}), 401
        email = str(claims["email"])[:200]
        name = str(claims.get("name") or email.split("@")[0]).strip()[:60]
        # Google vouches for the address only for its own mail and for organisations it hosts
        vouched = claims.get("email_verified") is True and (email.lower().endswith("@gmail.com") or bool(claims.get("hd")))
        with store.db() as c:
            c.execute("BEGIN IMMEDIATE")                       # two first sign-ins at once must not make two admins
            u = c.execute("SELECT * FROM users WHERE google_sub = ?", (claims["sub"],)).fetchone()
            first_admin = bool(ADMIN_EMAIL) and vouched and email.lower() == ADMIN_EMAIL and not has_admin(c)
            if u and u["status"] != "active":
                return jsonify({"error": "This account is suspended."}), 403
            if not u and not first_admin and not settings(c)["signup"]:
                return jsonify({"error": "Sign-up is not open yet. You can still play every published level."}), 403
            me = {"id": u["id"] if u else None, "via": "site"}
            if u:
                c.execute("UPDATE users SET email = ?, name = ? WHERE id = ?", (email, name, u["id"]))
            else:
                me["id"] = c.execute("INSERT INTO users (google_sub, email, name, created_at) VALUES (?, ?, ?, ?)",
                                     (claims["sub"], email, name, store.now())).lastrowid
                store.log(c, me, "account.create")
            if first_admin:
                c.execute("UPDATE users SET role = 'admin' WHERE id = ?", (me["id"],))
                for table in ("levels", "assets"):             # what was made with the password has no known author
                    c.execute(f"UPDATE {table} SET owner_id = ? WHERE owner_id IS NULL", (me["id"],))
                store.log(c, me, "account.admin")
            store.log(c, me, "account.signin")
            token = secrets.token_urlsafe(32)
            c.execute("DELETE FROM sessions WHERE expires_at <= ?", (store.now(),))
            c.execute("INSERT INTO sessions VALUES (?, ?, ?)", (_hash(token), me["id"], store.ago(days=-SESSION_DAYS)))
            u = c.execute("SELECT * FROM users WHERE id = ?", (me["id"],)).fetchone()
        resp = jsonify({"user": _public(u)})
        resp.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="Lax",
                        secure=oauth.site().startswith("https://"), path="/api")
        return resp

    @app.post("/api/auth/signout")
    def auth_signout():
        cookie = request.cookies.get(COOKIE)
        if cookie:
            with store.db() as c:
                c.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(cookie),))
        resp = jsonify({"ok": True})
        resp.delete_cookie(COOKIE, path="/api")
        return resp

    @app.get("/api/activity")
    def activity():
        """Your own actions, or everyone's for the admin. Newest first; ?before=<id> for the next page.
        ?user=<id>, ?kind=level|asset|account|user|places|settings|backup and ?q=<part of a name> narrow it down."""
        if not signed_in():
            return jsonify({"error": "Sign in first."}), 401
        before = request.args.get("before", type=int) or 2 ** 62
        mine = request.args.get("user", type=int) if is_admin() else g.user["id"]
        kind, q = request.args.get("kind", "")[:20], request.args.get("q", "").strip()[:60]
        with store.db() as c:
            # a person's name is never written in the record itself, so that it is gone once their account is deleted
            rows = c.execute("""SELECT activity.*, users.name AS person, coalesce(about.name, activity.name) AS title
                                FROM activity LEFT JOIN users ON users.id = user_id
                                LEFT JOIN users AS about ON activity.item = 'user/' || about.id
                                WHERE activity.id < ? AND (? IS NULL OR user_id = ?) AND (? = '' OR action LIKE ? || '.%')
                                AND (? = '' OR instr(lower(title), lower(?)) > 0) ORDER BY activity.id DESC LIMIT 51""",
                             (before, mine, mine, kind, kind, q, q)).fetchall()
        return jsonify({"more": len(rows) > 50, "activity": [
            {"id": r["id"], "at": r["at"], "who": r["person"] or "Studio password", "via": r["via"], "action": r["action"],
             "item": r["item"], "name": r["title"], "detail": r["detail"]} for r in rows[:50]]})
