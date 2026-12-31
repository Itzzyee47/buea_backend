"""python -m unittest discover tests      (Google itself is replaced by a stand-in; nothing leaves the computer)"""
import base64
import http.server
import importlib
import io
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
MODULES = ("accounts", "admin", "agent", "backup", "oauth", "server", "store")
SETTINGS = ("GOOGLE_CLIENT_ID", "STUDIO_ADMIN_EMAIL", "STUDIO_SIGNUP", "STUDIO_TOKEN", "BACKUP_ENDPOINT", "BACKUP_BUCKET",
            "BACKUP_KEY_ID", "BACKUP_SECRET")
ACCOUNTS = {"GOOGLE_CLIENT_ID": "client", "STUDIO_ADMIN_EMAIL": "Boss@gmail.com", "STUDIO_SIGNUP": "open", "STUDIO_TOKEN": "secret"}
PASSWORD = {"Authorization": "Bearer secret"}


def level(name="A level", entities=0, **kw):
    return {"name": name, "entities": [{"id": f"e{i}", "type": "spawn", "position": [i, None, 0]} for i in range(entities)], **kw}


def glb():
    head = b'{"asset":{"version":"2.0"}}'
    head += b" " * (-len(head) % 4)
    return struct.pack("<4sIIII", b"glTF", 2, 20 + len(head), len(head), 0x4E4F534A) + head


class Case(unittest.TestCase):
    settings = ACCOUNTS

    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data)
        self.start()

    def start(self, **more):
        """(Re)starts the server on the same data."""
        for k in SETTINGS:
            os.environ.pop(k, None)
        os.environ.update(self.settings, STUDIO_DATA=str(self.data), **more)
        for m in MODULES:
            sys.modules.pop(m, None)
        self.server = importlib.import_module("server")
        self.store, self.accounts = sys.modules["store"], sys.modules["accounts"]
        self.accounts.verify_google = lambda c: json.loads(base64.b64decode(c)) if c.startswith("ey") else None

    def visitor(self):
        return self.server.app.test_client()

    def person(self, email, sub=None, status=200, **claims):
        c = self.visitor()
        claims = {"sub": sub or f"id-{email}", "email": email, "email_verified": True, "name": email.split("@")[0], **claims}
        r = c.post("/api/auth/google", json={"credential": base64.b64encode(json.dumps(claims).encode()).decode()})
        self.assertEqual(r.status_code, status, r.text)
        return c

    def put(self, c, level_id, body, status=200, **kw):
        r = c.put(f"/api/levels/buea/{level_id}", json=body, **kw)
        self.assertEqual(r.status_code, status, r.text)
        return r.json

    def ids(self, c):
        return {lv["id"] for lv in c.get("/api/levels/buea").json["levels"]}


class Password(Case):
    """Before accounts are set up, everything works as it did."""
    settings = {"STUDIO_TOKEN": "secret"}

    def test_as_before(self):
        c = self.visitor()
        self.put(c, "x", level(), 401)
        self.put(c, "x", level(), 401, headers={"Authorization": "Bearer wrong"})
        self.put(c, "x", level(), headers=PASSWORD)
        self.assertEqual(self.ids(c), {"main", "x"})                       # public at once
        self.assertEqual(c.get("/api/auth/me").json, {"clientId": None, "user": None, "admin": False, "signup": False})
        self.assertEqual(c.post("/api/auth/google", json={"credential": "ey"}).status_code, 404)

    def test_new_level_does_not_replace(self):
        c = self.visitor()
        saved = self.put(c, "x", level(entities=3), headers=PASSWORD)
        self.put(c, "x", level(), 409, headers=PASSWORD)
        self.assertEqual(len(c.get("/api/levels/buea/x").json["entities"]), 3)
        self.put(c, "x", {**saved, "name": "Renamed"}, headers=PASSWORD)

    def test_history_and_bin(self):
        c = self.visitor()
        lv = self.put(c, "x", level(entities=3), headers=PASSWORD)
        for i in range(25):
            lv = self.put(c, "x", {**lv, "name": f"v{i}", "entities": []}, headers=PASSWORD)
            if i == 4:
                n = c.get("/api/levels/buea/x/versions", headers=PASSWORD).json["versions"][-1]["n"]
                back = c.post("/api/levels/buea/x/restore", json={"version": n}, headers=PASSWORD).json
                self.assertEqual(len(back["entities"]), 3)
        self.assertEqual(c.get("/api/levels/buea/x/versions").status_code, 403)
        self.assertEqual(len(c.get("/api/levels/buea/x/versions", headers=PASSWORD).json["versions"]), 20)
        self.assertEqual(c.delete("/api/levels/buea/x", headers=PASSWORD).status_code, 200)
        self.assertEqual(c.get("/api/levels/buea/x").status_code, 404)
        self.assertEqual(c.get("/api/bin", headers=PASSWORD).json["levels"][0]["name"], "v24")
        self.put(c, "x", level(), 409, headers=PASSWORD)
        self.assertEqual(c.post("/api/levels/buea/x/restore", headers=PASSWORD).json["name"], "v24")
        self.assertEqual(c.get("/api/levels/buea/x").json["name"], "v24")
        self.assertEqual(c.post("/api/levels/buea/x/restore", json={"version": "1"}, headers=PASSWORD).status_code, 400)

    def test_deleted_starter_level_stays_deleted(self):
        c = self.visitor()
        self.assertEqual(c.delete("/api/levels/buea/main", headers=PASSWORD).status_code, 200)
        self.start()
        c = self.visitor()
        self.assertEqual(self.ids(c), set())
        self.assertEqual(c.get("/api/levels/buea/main").json["entities"], [])
        self.put(c, "main", level("Main"), 409, headers=PASSWORD)
        with self.store.db() as db:
            db.execute("UPDATE levels SET deleted_at = '2020-01-01T00:00:00+00:00'")
        self.start()
        self.assertEqual(self.visitor().get("/api/bin", headers=PASSWORD).json["levels"], [])
        self.assertEqual(self.ids(self.visitor()), set())


class Accounts(Case):
    def test_password_ends_with_the_admin(self):
        c = self.visitor()
        self.put(c, "old", level(), headers=PASSWORD)
        self.person("ann@gmail.com")
        self.put(c, "old2", level(), headers=PASSWORD)                     # a builder's sign-in doesn't end it
        boss = self.person("boss@gmail.com")
        self.assertTrue(boss.get("/api/auth/me").json["admin"])
        self.put(c, "old3", level(), 401, headers=PASSWORD)
        self.assertTrue(all(lv["mine"] for lv in boss.get("/api/levels/buea").json["levels"]))
        self.start()                                                       # and it stays that way
        self.put(self.visitor(), "old3", level(), 401, headers=PASSWORD)

    def test_nobody_else_becomes_admin(self):
        def admin(*a, **kw):
            return self.person(*a, **kw).get("/api/auth/me").json["admin"]
        self.assertFalse(admin("boss@gmail.com", "a", email_verified=False))
        self.assertFalse(admin("ann@gmail.com", "b"))
        self.assertTrue(admin("boss@gmail.com", "c"))
        self.assertFalse(admin("boss@gmail.com", "d"))                     # same address, another Google account
        self.assertTrue(admin("renamed@gmail.com", "c"))                   # the account, not the address

    def test_sign_in_and_out(self):
        self.assertEqual(self.visitor().post("/api/auth/google", json={"credential": "nonsense"}).status_code, 401)
        self.assertEqual(self.visitor().post("/api/auth/google", json=[1]).status_code, 401)
        ann = self.person("ann@gmail.com")
        cookie = ann.get_cookie("buea_session", path="/api")
        self.assertTrue(cookie.http_only)
        self.assertEqual(cookie.same_site, "Lax")
        self.put(ann, "x", level(), 401, headers={"Sec-Fetch-Site": "cross-site"})
        with self.store.db() as c:
            self.assertNotIn(cookie.value, str([tuple(r) for r in c.execute("SELECT * FROM sessions")]))
        ann.post("/api/auth/signout")
        ann.set_cookie("buea_session", cookie.value, path="/api")
        self.put(ann, "x", level(), 401)

    def age(self, column, days):
        with self.store.db() as c:
            c.execute(f"UPDATE sessions SET {column} = ?", (self.store.ago(days=days),))

    def me(self, c):
        return (c.get("/api/auth/me").json["user"] or {}).get("name")

    def test_sessions_end(self):
        boss, ann = self.person("boss@gmail.com"), self.person("ann@gmail.com")
        self.age("seen_at", 13)
        self.assertEqual(self.me(ann), "ann")                              # a visit starts the two weeks again
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM sessions WHERE seen_at > ?", (self.store.ago(minutes=1),)).fetchone()[0], 1)
        self.age("seen_at", 15)
        self.assertIsNone(self.me(ann))
        self.put(ann, "x", level(), 401)
        boss, ann = self.person("boss@gmail.com"), self.person("ann@gmail.com")
        self.age("created_at", 29)
        self.assertEqual(self.me(ann), "ann")
        self.age("created_at", 31)                                         # however often they came
        self.assertIsNone(self.me(ann))
        boss, ann = self.person("boss@gmail.com"), self.person("ann@gmail.com")
        self.age("created_at", 3)
        self.assertEqual(boss.put("/api/admin/settings", json={"days": 2}).status_code, 200)
        self.assertIsNone(self.me(ann))                                    # a shorter limit counts at once
        boss = self.person("boss@gmail.com")
        for bad in ({"days": 0}, {"idle": None}, {"days": 366}, {"idle": True}, {"days": 1.5}):
            self.assertEqual(boss.put("/api/admin/settings", json=bad).status_code, 400, bad)

    def test_devices(self):
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
        boss, one, two, three, bob = (self.person(f"{n}@gmail.com") for n in ("boss", "ann", "ann", "ann", "bob"))
        get = lambda c: c.get("/api/auth/sessions").json["sessions"]
        self.assertEqual(self.visitor().get("/api/auth/sessions").status_code, 401)
        self.assertEqual(self.visitor().delete("/api/auth/sessions").status_code, 401)
        self.assertEqual((len(get(one)), [s["current"] for s in get(one)].count(True)), (3, True))
        other = next(s["id"] for s in get(two) if s["current"])
        self.assertEqual(bob.delete(f"/api/auth/sessions/{other}").status_code, 404)           # not Bob's to end
        self.assertEqual(self.me(two), "ann")
        self.assertEqual(one.delete(f"/api/auth/sessions/{other}").status_code, 200)
        self.assertEqual([self.me(c) for c in (one, two, three, bob)], ["ann", None, "ann", "bob"])
        self.assertEqual(one.delete("/api/auth/sessions").json, {"ended": 1})
        self.assertEqual([self.me(c) for c in (one, three, bob)], ["ann", None, "bob"])
        users = {u["name"]: u for u in boss.get("/api/admin/users").json["users"]}
        self.assertEqual(users["ann"]["sessions"], 1)
        self.assertEqual(bob.delete(f"/api/admin/users/{users['ann']['id']}/sessions").status_code, 403)
        self.assertEqual(boss.delete(f"/api/admin/users/{users['ann']['id']}/sessions").json, {"ended": 1})
        self.assertIsNone(self.me(one))
        c = self.visitor()
        body = {"credential": base64.b64encode(json.dumps({"sub": "id-ann@gmail.com", "email": "ann@gmail.com"}).encode()).decode()}
        for _ in range(2):                                                 # signing in again replaces this browser's session
            c.post("/api/auth/google", json=body, headers={"User-Agent": ua})
        self.assertEqual([s["device"] for s in get(c)], ["Chrome on Windows"])
        c.post("/api/auth/signout")
        self.assertIsNone(self.me(c))
        self.assertEqual([a["action"] for a in boss.get("/api/activity?q=ann&kind=user").json["activity"]], ["user.signout"])

    def test_suspended(self):
        ann = self.person("ann@gmail.com")
        with self.store.db() as c:
            c.execute("UPDATE users SET status = 'suspended'")
        self.put(ann, "x", level(), 401)
        self.person("ann@gmail.com", status=403)

    def test_sign_up_closed(self):
        self.settings = {k: v for k, v in ACCOUNTS.items() if k != "STUDIO_SIGNUP"}
        self.start()
        self.person("ann@gmail.com", status=403)
        self.person("boss@gmail.com")

    def test_private_levels(self):
        boss, ann, bob, visitor = self.person("boss@gmail.com"), self.person("ann@gmail.com"), self.person("bob@gmail.com"), self.visitor()
        lv = self.put(ann, "a", level())
        for other in (bob, visitor):
            self.assertNotIn("a", self.ids(other))
            self.assertEqual(other.get("/api/levels/buea/a").status_code, 404)
        self.assertEqual(bob.get("/api/levels/buea/a/versions").status_code, 404)
        self.assertIn("a", self.ids(boss))
        self.put(bob, "a", lv, 403)
        self.put(bob, "main", {**lv}, 403)
        self.assertEqual(bob.delete("/api/levels/buea/a").status_code, 404)
        self.assertEqual(ann.put("/api/levels/buea/a/state", json={"state": "link"}).json["state"], "link")
        self.assertEqual(visitor.get("/api/levels/buea/a").status_code, 200)
        self.assertNotIn("a", self.ids(visitor))
        self.assertEqual(bob.delete("/api/levels/buea/a").status_code, 403)
        self.assertEqual(bob.put("/api/levels/buea/a/state", json={"state": "private"}).status_code, 403)
        self.assertEqual(bob.post("/api/levels/buea/a/restore").status_code, 403)
        self.assertEqual(visitor.put("/api/levels/buea/a/state", json={"state": "private"}).status_code, 401)

    def test_publishing_needs_approval_every_time(self):
        boss, ann, visitor = self.person("boss@gmail.com"), self.person("ann@gmail.com"), self.visitor()
        lv = self.put(ann, "a", level("First"))
        self.assertEqual(ann.put("/api/levels/buea/a/state", json={"state": "published"}).json, {"state": "private", "waiting": True})
        self.assertNotIn("a", self.ids(visitor))
        boss.put("/api/levels/buea/a/state", json={"state": "published"})
        self.assertIn("a", self.ids(visitor))
        for i in range(25):                                                # the approved version outlives the last 20
            lv = self.put(ann, "a", {**lv, "name": f"Rude {i}"})
        self.assertEqual(visitor.get("/api/levels/buea/a").json["name"], "First")
        self.assertEqual([x["name"] for x in visitor.get("/api/levels/buea").json["levels"] if x["id"] == "a"], ["First"])
        self.assertEqual(ann.get("/api/levels/buea/a").json["name"], "Rude 24")
        self.assertTrue(next(x for x in ann.get("/api/levels/buea").json["levels"] if x["id"] == "a")["changed"])
        boss.put("/api/levels/buea/a/state", json={"state": "published"})
        self.assertEqual(visitor.get("/api/levels/buea/a").json["name"], "Rude 24")
        own = self.put(boss, "b", level("Mine"))
        boss.put("/api/levels/buea/b/state", json={"state": "published"})
        self.put(boss, "b", {**own, "name": "Mine 2"})
        self.assertEqual(visitor.get("/api/levels/buea/b").json["name"], "Mine 2")

    def test_models(self):
        _, ann, bob, visitor = self.person("boss@gmail.com"), self.person("ann@gmail.com"), self.person("bob@gmail.com"), self.visitor()

        def models(c, q=""):
            return {a["id"]: a for a in c.get(f"/api/assets{q}").json["assets"]}
        r = ann.post("/api/assets", data={"file": (io.BytesIO(glb()), "stall.glb")})
        self.assertEqual(r.status_code, 201, r.text)
        mine, site = r.json["id"], next(iter(models(visitor)))
        self.assertTrue(models(ann)[mine]["editable"])
        self.assertFalse(models(ann)[site]["editable"])
        self.assertNotIn(mine, models(bob))
        self.assertEqual(ann.delete(f"/api/assets/{site}").status_code, 403)
        self.assertEqual(bob.put(f"/api/assets/{mine}", json={"name": "x"}).status_code, 403)
        lv = level()
        lv["entities"] = [{"id": "p", "type": "prop", "asset": mine, "position": [0, None, 0]}]
        self.put(ann, "a", lv)
        q = "?world=buea&level=a"
        self.assertNotIn(mine, models(visitor, q))                         # a private level gives nothing away
        ann.put("/api/levels/buea/a/state", json={"state": "link"})
        self.assertFalse(models(visitor, q)[mine]["listed"])
        self.assertEqual(ann.delete(f"/api/assets/{mine}").json["usedIn"], ["buea/a"])
        self.assertEqual(ann.delete(f"/api/assets/{mine}?force=1").status_code, 200)
        self.assertNotIn(mine, models(ann))
        self.assertEqual(bob.get("/api/bin").json["assets"], [])
        self.assertEqual(bob.post(f"/api/assets/{mine}/restore").status_code, 403)
        self.assertEqual(ann.post(f"/api/assets/{mine}/restore").status_code, 200)
        self.assertEqual(ann.post(f"/api/assets/{mine}/restore").status_code, 404)
        self.assertIn(mine, models(ann))
        ann.delete(f"/api/assets/{mine}?force=1")
        file = self.data / "custom_assets" / "models" / f"{mine}.glb"
        self.assertTrue(file.exists())
        with self.store.db() as c:
            c.execute("UPDATE assets SET deleted_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (mine,))
        self.server.empty_bin()
        self.assertFalse(file.exists())

    def test_places_are_the_admins(self):
        boss, ann = self.person("boss@gmail.com"), self.person("ann@gmail.com")
        places = ann.get("/api/places/buea").json
        self.assertEqual(ann.put("/api/places/buea", json=places).status_code, 403)
        self.assertEqual(boss.put("/api/places/buea", json=places).status_code, 200)

    def test_activity(self):
        boss, ann = self.person("boss@gmail.com"), self.person("ann@gmail.com")
        self.put(ann, "a", level("Hers"), headers={"X-Studio-Via": "claude"})
        self.assertEqual(self.visitor().get("/api/activity").status_code, 401)
        hers = ann.get("/api/activity").json["activity"]
        self.assertEqual({a["who"] for a in hers}, {"ann"})
        self.assertEqual((hers[0]["action"], hers[0]["via"], hers[0]["name"]), ("level.create", "claude", "Hers"))
        self.assertEqual({a["who"] for a in boss.get("/api/activity").json["activity"]}, {"ann", "boss"})
        with self.assertRaises(sqlite3.IntegrityError), self.store.db() as c:
            c.execute("DELETE FROM activity")
        with self.assertRaises(sqlite3.IntegrityError), self.store.db() as c:
            c.execute("UPDATE activity SET action = 'x'")


class Admin(Case):
    def setUp(self):
        super().setUp()
        self.boss, self.ann = self.person("boss@gmail.com"), self.person("ann@gmail.com")

    def users(self):
        return {u["name"]: u for u in self.boss.get("/api/admin/users").json["users"]}

    def settings_to(self, **kw):
        r = self.boss.put("/api/admin/settings", json=kw)
        self.assertEqual(r.status_code, 200, r.text)

    def ask(self, c, state="published", **kw):
        return c.put("/api/levels/buea/a/state", json={"state": state, **kw}).json

    def test_only_the_admin(self):
        for method, path in (("get", "users"), ("put", "users/1"), ("delete", "users/1"), ("get", "settings"), ("put", "settings")):
            self.assertEqual(getattr(self.ann, method)(f"/api/admin/{path}", json={}).status_code, 403)
            self.assertEqual(getattr(self.visitor(), method)(f"/api/admin/{path}", json={}).status_code, 401)
        boss = self.users()["boss"]["id"]
        self.assertEqual(self.boss.put(f"/api/admin/users/{boss}", json={"status": "suspended"}).status_code, 403)
        self.assertEqual(self.boss.delete(f"/api/admin/users/{boss}").status_code, 403)
        self.assertEqual(self.boss.delete("/api/admin/users/99").status_code, 404)

    def test_suspend(self):
        url = f"/api/admin/users/{self.users()['ann']['id']}"
        self.assertEqual(self.boss.put(url, json={"status": "gone"}).status_code, 400)
        self.boss.put(url, json={"status": "suspended"})
        self.put(self.ann, "a", level(), 401)
        self.person("ann@gmail.com", status=403)
        self.boss.put(url, json={"status": "active"})
        self.put(self.person("ann@gmail.com"), "a", level())

    def test_level_limit(self):
        self.settings_to(levels=1)
        lv = self.put(self.ann, "a", level())
        self.put(self.ann, "b", level(), 403)
        self.put(self.ann, "a", lv)
        self.ann.delete("/api/levels/buea/a")
        self.put(self.ann, "b", level())
        self.assertEqual(self.ann.post("/api/levels/buea/a/restore").status_code, 403)
        self.put(self.ann, "a", lv, 403)
        url = f"/api/admin/users/{self.users()['ann']['id']}"
        self.assertEqual(self.boss.put(url, json={"maxLevels": -1}).status_code, 400)
        self.boss.put(url, json={"maxLevels": 2})
        self.assertEqual(self.ann.post("/api/levels/buea/a/restore").status_code, 200)
        self.assertEqual((self.users()["ann"]["maxLevels"], self.users()["ann"]["levels"]), (2, 2))
        for i in range(3):
            self.put(self.boss, f"x{i}", level())
        self.put(self.ann, "b", {**level(entities=4000), "updatedAt": "x", "description": "x"})
        big = level(entities=4000, updatedAt="x")
        for e in big["entities"]:
            e["props"] = {"text": "x" * 190}
        self.put(self.ann, "b", big, 400)

    def test_model_limit(self):
        def upload(status):
            r = self.ann.post("/api/assets", data={"file": (io.BytesIO(glb()), "m.glb"), "optimize": "0"})
            self.assertEqual(r.status_code, status, r.text)
            return r.json.get("id")
        files = lambda: len(list((self.data / "custom_assets" / "models").glob("*.glb")))
        one = upload(201)
        self.assertEqual((self.users()["ann"]["models"], self.users()["ann"]["bytes"]), (1, len(glb())))
        before = files()
        self.settings_to(mb=0)
        upload(403)
        self.assertEqual(files(), before)                                  # nothing is left behind
        self.ann.delete(f"/api/assets/{one}")
        self.assertEqual(self.ann.post(f"/api/assets/{one}/restore").status_code, 403)

    def test_approval(self):
        self.put(self.ann, "a", level("First"))
        self.ask(self.ann)
        seen = next(x for x in self.boss.get("/api/levels/buea").json["levels"] if x["id"] == "a")
        self.assertEqual(self.ann.post("/api/levels/buea/a/decline", json={"note": "x"}).status_code, 403)
        self.boss.post("/api/levels/buea/a/decline", json={"note": "Add a spawn"})
        mine = next(x for x in self.ann.get("/api/levels/buea").json["levels"] if x["id"] == "a")
        self.assertEqual((mine["waiting"], mine["note"]), (False, "Add a spawn"))
        self.ask(self.ann)
        self.put(self.ann, "a", level("Swapped", updatedAt="x"))           # saved while the admin was looking
        self.ask(self.boss, version=seen["version"])
        self.assertEqual(self.visitor().get("/api/levels/buea/a").json["name"], "First")
        self.assertEqual(self.boss.put("/api/levels/buea/a/state", json={"state": "published", "version": 9999}).status_code, 409)
        self.settings_to(approval=False)
        self.put(self.ann, "a", level("Third", updatedAt="x"))
        self.assertEqual(self.visitor().get("/api/levels/buea/a").json["name"], "Third")

    def test_settings(self):
        for bad in ({"signup": "yes"}, {"levels": None}, {"levels": 1.5}, {"mb": 10 ** 9}, {"levels": True}):
            self.assertEqual(self.boss.put("/api/admin/settings", json=bad).status_code, 400, bad)
        self.settings_to(signup=False)
        self.start()                                                       # kept, whatever STUDIO_SIGNUP says
        self.person("new@gmail.com", status=403)
        self.assertFalse(self.visitor().get("/api/auth/me").json["signup"])
        self.person("ann@gmail.com")

    def test_delete_account(self):
        for keep in (False, True):
            ann = self.person("ann@gmail.com")
            self.put(ann, f"a{int(keep)}", level("Hers"))
            r = ann.post("/api/characters", json={"name": "Her character", "recipe": {"sex": "woman"}})
            self.boss.put(f"/api/levels/buea/a{int(keep)}/state", json={"state": "published"})
            self.boss.delete(f"/api/admin/users/{self.users()['ann']['id']}" + ("?content=keep" if keep else ""))
            self.put(ann, "z", level(), 401)
            self.assertNotIn("ann", self.users())
            self.assertEqual(f"a{int(keep)}" in self.ids(self.visitor()), keep)
            self.assertEqual(r.json["id"] in {a["id"] for a in self.boss.get("/api/assets").json["assets"]}, keep)
            with self.store.db() as c:
                self.assertNotIn("ann@", "".join(c.iterdump()))
        self.assertEqual(self.boss.post("/api/levels/buea/a0/restore").status_code, 200)       # still in the bin, now the admin's
        lines = self.boss.get("/api/activity?kind=user").json["activity"]
        self.assertEqual({(a["action"], a["name"]) for a in lines}, {("user.delete", "Deleted account")})

    def test_activity_filters(self):
        self.put(self.ann, "a", level("Market"))
        self.put(self.boss, "b", level("Harbour"))
        ann = self.users()["ann"]["id"]
        get = lambda q: [a["name"] for a in self.boss.get(f"/api/activity?{q}").json["activity"]]
        self.assertEqual(get("kind=level"), ["Harbour", "Market"])
        self.assertEqual(get("q=mark"), ["Market"])
        self.assertEqual(get(f"kind=level&user={ann}"), ["Market"])
        self.assertEqual({a["who"] for a in self.ann.get("/api/activity?user=1").json["activity"]}, {"ann"})


class Upgrade(Case):
    def test_first_database(self):
        """A database from before limits and notes gets the new columns, and keeps what it has."""
        before = self.person("boss@gmail.com")
        self.put(before, "b", level("Kept"))
        with self.store.db() as c:
            for table, column, _ in self.store.ADDED:
                c.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        self.start()
        again = self.visitor()                                             # who was signed in stays signed in
        again.set_cookie("buea_session", before.get_cookie("buea_session", path="/api").value, path="/api")
        self.assertTrue(again.get("/api/auth/me").json["admin"])
        boss = self.person("boss@gmail.com")
        self.assertIn("b", self.ids(boss))
        self.assertIsNone(boss.get("/api/admin/users").json["users"][0]["maxLevels"])


class Backup(Case):
    def test_download(self):
        self.assertEqual(self.person("ann@gmail.com").get("/api/admin/backup").status_code, 403)
        self.assertEqual(self.visitor().get("/api/admin/backup").status_code, 401)
        boss = self.person("boss@gmail.com")
        self.put(boss, "b", level("Kept"))
        z = zipfile.ZipFile(io.BytesIO(boss.get("/api/admin/backup").data))
        names = z.namelist()
        self.assertIn("levels/buea/b.json", names)
        self.assertEqual(sum(n.endswith(".glb") for n in names), 16)
        self.data = self.data / "restored"                                  # and it starts from the copy
        z.extractall(self.data)
        self.start()
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        self.assertIn("b", self.ids(self.person("boss@gmail.com")))

    def test_nightly(self):
        got, answer = [], [500]

        class Storage(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                got.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["content-length"]))))
                self.send_response(answer[0])
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Storage)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.start(BACKUP_ENDPOINT=f"http://127.0.0.1:{srv.server_port}", BACKUP_BUCKET="b", BACKUP_KEY_ID="k", BACKUP_SECRET="s")
        backup = sys.modules["backup"]
        backup.NIGHT = 0
        boss = self.person("boss@gmail.com")
        backup.nightly(self.data, self.server._lock)
        self.assertIn("500", boss.get("/api/admin/backup/status").json["last"]["error"])
        answer[0] = 200
        backup.nightly(self.data, self.server._lock)
        backup.nightly(self.data, self.server._lock)                        # once a day is enough
        self.assertEqual(len(got), 2)
        self.assertRegex(got[1][0], r"^/b/buea-day-\d\d\.zip$")
        self.assertIsNone(zipfile.ZipFile(io.BytesIO(got[1][2])).testzip())
        self.assertIsNone(boss.get("/api/admin/backup/status").json["last"]["error"])


if __name__ == "__main__":
    unittest.main()
