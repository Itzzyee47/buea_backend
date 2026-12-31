"""What only the admin can do: look after people's accounts, and the site's settings. server.py refuses everybody else
for every address under /api/admin/."""
from __future__ import annotations

import secrets
import shutil

from flask import g, jsonify, request

import accounts
import store


def _limit(v, key: str):
    """A limit as sent: a whole number, or None for "the same as everybody"."""
    if v is not None and (not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= accounts.MOST[key]):
        raise ValueError(f"The limit must be a whole number from 0 to {accounts.MOST[key]}.")
    return v


def register(app, lock, data_dir, load_assets, stored_bytes, empty_account) -> None:
    def refuse(message, status=400):
        return jsonify({"error": message}), status

    def sent() -> dict:
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    def builder(c, user_id):
        """The account, or why it can't be changed here."""
        u = c.execute("SELECT * FROM users WHERE id = ? AND google_sub NOT LIKE ?", (user_id, f"{store.DELETED}%")).fetchone()
        if not u:
            return None, refuse("There is no such account.", 404)
        if u["role"] == "admin":
            return None, refuse("The admin account can't be changed here.", 403)
        return u, None

    @app.get("/api/admin/users")
    def admin_users():
        with lock, store.db() as c:
            data, out = load_assets(), []
            for u in c.execute("""SELECT users.*, (SELECT max(at) FROM activity WHERE user_id = users.id) AS seen,
                    (SELECT count(*) FROM levels WHERE owner_id = users.id AND deleted_at IS NULL) AS levels,
                    (SELECT count(*) FROM levels WHERE owner_id = users.id AND deleted_at IS NULL AND state = 'published') AS published
                    FROM users WHERE google_sub NOT LIKE ? ORDER BY role = 'admin' DESC, id DESC""", (f"{store.DELETED}%",)).fetchall():
                count, live, _ = stored_bytes(c, data, u["id"])
                out.append({"id": u["id"], "name": u["name"], "email": u["email"], "role": u["role"], "status": u["status"],
                            "createdAt": u["created_at"], "seenAt": u["seen"], "levels": u["levels"], "published": u["published"],
                            "models": count, "bytes": live, "maxLevels": u["max_levels"], "maxMb": u["max_mb"],
                            "sessions": len(accounts.live_sessions(c, u["id"]))})
        return jsonify({"users": out})

    @app.put("/api/admin/users/<int:user_id>")
    def admin_user(user_id: int):
        """{"status": "active" | "suspended"} and/or {"maxLevels", "maxMb"}: a number, or null for the site's own limit."""
        body = sent()
        with lock, store.db() as c:
            u, no = builder(c, user_id)
            if no:
                return no
            item = f"user/{user_id}"
            if "maxLevels" in body or "maxMb" in body:
                try:
                    new = (_limit(body.get("maxLevels", u["max_levels"]), "levels"), _limit(body.get("maxMb", u["max_mb"]), "mb"))
                except ValueError as e:
                    return refuse(str(e))
                c.execute("UPDATE users SET max_levels = ?, max_mb = ? WHERE id = ?", (*new, user_id))
                store.log(c, accounts.who(), "user.limits", item, detail=", ".join(
                    f"{'usual' if n is None else n} {what}" for n, what in zip(new, ("levels", "MB"))))
            if "status" in body:
                if body["status"] not in ("active", "suspended"):
                    return refuse("status must be active or suspended.")
                c.execute("UPDATE users SET status = ? WHERE id = ?", (body["status"], user_id))
                c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                store.log(c, accounts.who(), "user.suspend" if body["status"] == "suspended" else "user.allow", item)
        return jsonify({"ok": True})

    @app.delete("/api/admin/users/<int:user_id>/sessions")
    def admin_end_sessions(user_id: int):
        """Signs the person out on every device. They can sign in again."""
        with lock, store.db() as c:
            u, no = builder(c, user_id)
            if no:
                return no
            n = c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,)).rowcount
            store.log(c, accounts.who(), "user.signout", f"user/{user_id}")
        return jsonify({"ended": n})

    @app.delete("/api/admin/users/<int:user_id>")
    def admin_delete_user(user_id: int):
        """Forgets the person. ?content=keep gives their levels and models to the admin; otherwise they go to the bin."""
        with lock, store.db() as c:
            u, no = builder(c, user_id)
            if no:
                return no
            keep = request.args.get("content") == "keep"
            if not keep:
                empty_account(c, user_id)
            boss = g.user["id"] if g.user else None
            for table in ("levels", "assets"):
                c.execute(f"UPDATE {table} SET owner_id = ? WHERE owner_id = ?", (boss, user_id))
            c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            c.execute("UPDATE invites SET note = '' WHERE user_id = ?", (user_id,))        # it may say who it was for
            # the line stays, without anything that says who it was, because the activity record points to it
            c.execute("UPDATE users SET google_sub = ?, email = '', name = 'Deleted account', status = 'suspended' WHERE id = ?",
                      (f"{store.DELETED}{user_id}", user_id))
            store.log(c, accounts.who(), "user.delete", f"user/{user_id}", detail="content kept" if keep else "content deleted")
        return jsonify({"ok": True})

    @app.get("/api/admin/invites")
    def admin_invites():
        """Every invitation that is open, and those that were used or ran out in the last 30 days."""
        with store.db() as c:
            rows = c.execute("""SELECT invites.*, users.name AS person FROM invites LEFT JOIN users ON users.id = user_id
                                ORDER BY used_at IS NOT NULL, invites.id DESC""").fetchall()
        return jsonify({"invites": [{"id": r["id"], "note": r["note"], "createdAt": r["created_at"], "expiresAt": r["expires_at"],
                                     "usedAt": r["used_at"], "usedBy": r["person"], "open": not r["used_at"] and r["expires_at"] > store.now()}
                                    for r in rows]})

    @app.post("/api/admin/invites")
    def admin_invite():
        """{"note": who it is for, "days": 1-30}. The answer holds the link's secret, which can't be read again later."""
        body = sent()
        note, days = body.get("note", ""), body.get("days", 7)
        if not isinstance(note, str) or len(note) > 60:
            return refuse("The note may have up to 60 characters.")
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 30:
            return refuse("An invitation can last from 1 to 30 days.")
        if not accounts.CLIENT_ID:
            return refuse("Accounts are not set up on this server.", 404)
        token = secrets.token_urlsafe(24)
        with lock, store.db() as c:
            if c.execute("SELECT count(*) FROM invites WHERE used_at IS NULL AND expires_at > ?", (store.now(),)).fetchone()[0] >= 100:
                return refuse("There are 100 open invitations. Cancel one first.", 403)
            n = c.execute("INSERT INTO invites (token_hash, note, created_at, expires_at) VALUES (?, ?, ?, ?)",
                          (accounts._hash(token), note.strip(), store.now(), store.ago(days=-days))).lastrowid
            store.log(c, accounts.who(), "invite.create", f"invite/{n}", detail=f"for {days} day{'' if days == 1 else 's'}")
        return jsonify({"id": n, "token": token}), 201

    @app.delete("/api/admin/invites/<int:invite_id>")
    def admin_cancel_invite(invite_id: int):
        with lock, store.db() as c:
            if not c.execute("DELETE FROM invites WHERE id = ? AND used_at IS NULL", (invite_id,)).rowcount:
                return refuse("This invitation was already used or cancelled.", 404)
            store.log(c, accounts.who(), "invite.cancel", f"invite/{invite_id}")
        return jsonify({"ok": True})

    @app.get("/api/admin/settings")
    def admin_settings():
        disk = shutil.disk_usage(data_dir)
        with store.db() as c:
            return jsonify({**accounts.settings(c), "most": accounts.MOST, "disk": {"used": disk.used, "total": disk.used + disk.free}})

    @app.put("/api/admin/settings")
    def admin_save_settings():
        """Any of {"signup": bool, "approval": bool, "levels": number, "mb": number, "days": number, "idle": number}."""
        body, new = sent(), {}
        for k in ("signup", "approval"):
            if k in body:
                if not isinstance(body[k], bool):
                    return refuse(f"{k} must be true or false.")
                new[k] = body[k]
        for k in accounts.MOST:
            if k in body:
                try:
                    if body[k] is None:
                        raise ValueError("The limit must be a number.")
                    new[k] = _limit(body[k], k)
                except ValueError as e:
                    return refuse(str(e))
        for k in ("days", "idle"):
            if k in body:
                if not isinstance(body[k], int) or isinstance(body[k], bool) or not 1 <= body[k] <= accounts.MOST_DAYS:
                    return refuse(f"The number of days must be a whole number from 1 to {accounts.MOST_DAYS}.")
                new[k] = body[k]
        with lock, store.db() as c:
            old = accounts.settings(c)
            new = {k: v for k, v in new.items() if old[k] != v}
            if new:
                store.set_meta(c, "settings", {**old, **new})
                words = {"signup": ("sign-up closed", "sign-up open"), "approval": ("no approval needed", "approval needed")}
                numbers = {"levels": "{} levels per person", "mb": "{} MB per person", "days": "sessions end after {} days",
                           "idle": "sessions end after {} days without a visit"}
                store.log(c, accounts.who(), "settings.save", "settings", "Settings", ", ".join(
                    words[k][v] if k in words else numbers[k].format(v) for k, v in new.items()))
            return jsonify(accounts.settings(c))
