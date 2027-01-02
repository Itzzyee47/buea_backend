"""Buea World Studio backend: asset library, levels and places (3D labels).

    python server.py                      # http://127.0.0.1:8000, API only (use `npm run dev` in web/ for the pages)
    python server.py --host 0.0.0.0       # reachable from phones on your LAN
    STUDIO_TOKEN=secret python server.py  # require `Authorization: Bearer secret` for every write
    GOOGLE_CLIENT_ID=... python server.py # accounts instead of the shared password (accounts.py)

If web/dist exists (npm run build), the built pages are served too, so `python server.py` alone runs the studio.
JSON files on disk hold the content (data/custom_assets, data/levels, data/places); writes are atomic and serialised.
Owners, earlier versions and the activity record are in data/studio.db (store.py).
This is a local authoring tool, not a game server: it never decides gameplay outcomes.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, g, jsonify, request, send_file, send_from_directory

import accounts
import admin
import agent
import backup
import oauth
import store

ROOT = Path(__file__).resolve().parent
SEED = ROOT / "data"
# STUDIO_DATA points the store at a persistent disk in production (Render: /var/data); default is ./data.
DATA = Path(os.environ.get("STUDIO_DATA") or SEED).resolve()
ASSET_ROOT = DATA / "custom_assets"
MODEL_DIR = ASSET_ROOT / "models"
ASSET_MANIFEST = ASSET_ROOT / "assets.json"
LEVEL_ROOT = DATA / "levels"
PLACE_ROOT = DATA / "places"
EXPORT = ROOT / "export"
DIST = ROOT / "web" / "dist"
OPTIMIZER = ROOT / "web" / "tools" / "optimize.mjs"

MAX_UPLOAD_MB = 25
MAX_BUILDER_LEVEL = 1024 * 1024       # bytes; 20 versions of each level are kept
MAX_BUILDER_ASSETS = 200
MAX_ENTITIES = 5000
MAX_PLACES = 5000
MAX_REMOVED_BUILDINGS = 5000
ASSET_CATEGORIES = ("prop", "building", "vehicle", "vegetation", "sign", "character", "other")
ENTITY_TYPES = ("prop", "label", "spawn", "trigger", "builtin")
# The level whose looks, objects and building changes are in every other level too (web/src/engine/base.js). Only the admin saves it.
BASE = "world-base"
BASE_NAME = "World base"
NEAR_BASE = 10                      # m between a new shared object and something a level uses, for the admin's warning
WEATHER = ("clear", "cloudy", "mist", "rain")
# Generated world assets a level may swap or hide (see web/src/engine/overrides.js -> DEFAULT_ASSETS).
DEFAULT_ASSETS = ("tree_broadleaf", "tree_palm", "pole", "kiosk", "vendor_table", "market_stall", "taxi", "okada",
                  "banana", "water_tank")
OVERRIDE_MODES = ("hide", "mix", "original", "default", "prefab", "asset")   # default/prefab/asset: single-model (older files)
VARIANT_MODES = ("default", "prefab", "asset")
MAX_VARIANTS = 8
CHUNK_RE = re.compile(r"^c_\d{2,3}_\d{2,3}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
WORLD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

def seed_data_dir() -> None:
    """First boot on an empty disk: copy the levels, places and models shipped with the code.

    Files that already exist are never overwritten: after the first deploy the disk is the source of truth.
    """
    if DATA == SEED.resolve() or not SEED.is_dir():
        return
    for sub in ("custom_assets", "levels", "places"):
        src = SEED / sub
        if not src.is_dir():
            continue
        for f in src.rglob("*"):
            dst = DATA / sub / f.relative_to(src)
            if f.is_file() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst)


seed_data_dir()
for d in (MODEL_DIR, LEVEL_ROOT, PLACE_ROOT):
    d.mkdir(parents=True, exist_ok=True)
store.init(DATA / "studio.db")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
_lock = threading.Lock()
OPEN_POSTS = ("/api/mcp", "/api/agent/next", "/api/agent/result", "/api/check/level",
              "/api/oauth/register", "/api/oauth/approve", "/api/oauth/token",
              "/api/auth/google", "/api/auth/signout", "/api/auth/invite")
ALLOWED_ORIGINS = {o for o in os.environ.get("STUDIO_ORIGINS", "").split(",") if o}


# --------------------------------------------------------------------------- helpers
class BadRequest(Exception):
    pass


@app.errorhandler(BadRequest)
def _bad_request(e):
    return jsonify({"error": str(e)}), 400


class Refused(Exception):
    """Not yours to change (403), or in the way of something else (409)."""

    def __init__(self, message: str, status: int = 403):
        super().__init__(message)
        self.status = status


@app.errorhandler(Refused)
def _refused(e):
    return jsonify({"error": str(e)}), e.status


@app.errorhandler(413)
def _too_large(_e):
    return jsonify({"error": f"Upload too large (max {MAX_UPLOAD_MB} MB)."}), 413


@app.after_request
def _headers(resp):
    origin = request.headers.get("Origin")
    if origin and origin in ALLOWED_ORIGINS:  # pages are normally same-origin (Vite proxy / served dist)
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        resp.headers["Vary"] = "Origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if request.path.startswith("/api/"):                      # answers differ from person to person
        resp.headers.setdefault("Cache-Control", "private, no-store")
    return resp


@app.before_request
def _auth():
    accounts.identify()
    if request.path in OPEN_POSTS:      # these never write content
        return None
    if request.path.startswith("/api/admin/") and not accounts.is_admin():
        return jsonify({"error": "Only the admin can do this."}), 403 if accounts.signed_in() else 401
    if request.method in ("POST", "PUT", "DELETE") and not accounts.signed_in():
        return jsonify({"error": "Sign in to save." if accounts.CLIENT_ID else "Missing or wrong studio token."}), 401
    return None


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    """Atomic write: never leaves a half-written file if the process dies mid-save."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def num(v, name: str, lo: float = -1e6, hi: float = 1e6) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be a number") from None
    if not math.isfinite(f) or not lo <= f <= hi:
        raise BadRequest(f"{name} out of range [{lo}, {hi}]")
    return round(f, 3)


def text(v, name: str, maxlen: int = 80, required: bool = False) -> str:
    s = "" if v is None else str(v).strip()
    if required and not s:
        raise BadRequest(f"{name} is required")
    if len(s) > maxlen:
        raise BadRequest(f"{name} longer than {maxlen} characters")
    return s


def vec3(v, name: str, lo=-1e5, hi=1e5) -> list[float]:
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        raise BadRequest(f"{name} must be [x, y, z]")
    return [num(c, f"{name}[{i}]", lo, hi) for i, c in enumerate(v)]


def body_dict() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def check_world(world: str) -> str:
    if not WORLD_RE.match(world):
        abort(404)
    return world


def check_id(i: str) -> str:
    if not ID_RE.match(i):
        raise BadRequest("ids are lowercase letters, digits, - and _ (max 48)")
    return i


# --------------------------------------------------------------------------- GLB inspection
def glb_stats(path: Path) -> dict:
    """Validate the GLB container and return triangle count + local bounds (from accessor min/max)."""
    with open(path, "rb") as f:
        head = f.read(20)
        if len(head) < 20:
            raise BadRequest("File is not a GLB (too short).")
        magic, version, _length, chunk_len, chunk_type = struct.unpack("<4sIIII", head)
        if magic != b"glTF" or version != 2 or chunk_type != 0x4E4F534A:
            raise BadRequest("File is not a binary glTF 2.0 (.glb).")
        try:
            gltf = json.loads(f.read(chunk_len))
        except json.JSONDecodeError:
            raise BadRequest("GLB JSON chunk is corrupt.") from None
    acc = gltf.get("accessors", [])
    tris, lo, hi = 0, [math.inf] * 3, [-math.inf] * 3
    for mesh in gltf.get("meshes", []):
        for prim in mesh.get("primitives", []):
            if prim.get("mode", 4) != 4:
                continue
            idx = prim.get("indices")
            pos = prim.get("attributes", {}).get("POSITION")
            count = acc[idx]["count"] if idx is not None and idx < len(acc) else (acc[pos]["count"] if pos is not None else 0)
            tris += count // 3
            if pos is not None and pos < len(acc) and "min" in acc[pos]:
                lo = [min(a, b) for a, b in zip(lo, acc[pos]["min"])]
                hi = [max(a, b) for a, b in zip(hi, acc[pos]["max"])]
    bounds = {"min": lo, "max": hi} if math.isfinite(lo[0]) else None
    ext = sorted(set(gltf.get("extensionsUsed", [])))
    return {"tris": tris, "bounds": bounds, "extensions": ext}


def optimize_glb(src: Path, dst: Path) -> bool:
    """Meshopt-compress with the same tool as the city pipeline. Falls back to the original on any failure."""
    node = shutil.which("node")
    if not node or not OPTIMIZER.exists():
        return False
    try:
        r = subprocess.run([node, str(OPTIMIZER), str(src), str(dst), "meshopt"], cwd=OPTIMIZER.parent.parent,
                           capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0 and dst.exists() and dst.stat().st_size > 0


# --------------------------------------------------------------------------- assets
def load_assets() -> dict:
    data = read_json(ASSET_MANIFEST, {"assets": []})
    if not isinstance(data, dict):
        data = {"assets": []}
    return migrate_legacy_assets(data)


def migrate_legacy_assets(data: dict) -> dict:
    """v0 builder stored a position per asset plus a loose `placements` list. Move both into level `main`."""
    legacy = [a for a in data.get("assets", []) if "position" in a] + data.get("placements", [])
    if not legacy:
        return data
    level_path = LEVEL_ROOT / "buea" / "main.json"
    level = read_json(level_path, None) or new_level("main", "Main", "buea")
    by_file = {a["file"]: a for a in data.get("assets", []) if "file" in a}
    for p in legacy:
        asset = by_file.get(p.get("file"))
        if not asset:
            continue
        pos = p.get("position", {})
        rot = p.get("rotation", {})
        level["entities"].append({
            "id": uuid.uuid4().hex[:8], "type": "prop", "name": p.get("name") or asset["name"], "asset": asset["id"],
            "position": [pos.get("x", 0), pos.get("y"), pos.get("z", 0)],
            "rotation": [rot.get("x", 0), rot.get("y", 0), rot.get("z", 0)],
            "scale": p.get("scale", 1), "props": {"snap": pos.get("y") is None},
        })
    write_json(level_path, level)
    for a in data.get("assets", []):
        for k in ("position", "rotation", "scale"):
            a.pop(k, None)
        a.setdefault("category", "prop")
        path = MODEL_DIR / a["file"]
        if path.exists() and "tris" not in a:
            try:
                a.update(glb_stats(path))
            except BadRequest:
                pass
            a["bytes"] = path.stat().st_size
    data.pop("placements", None)
    write_json(ASSET_MANIFEST, data)
    return data


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "assets": len(load_assets()["assets"]), "auth": bool(accounts.TOKEN or accounts.CLIENT_ID)})


def asset_owners(c) -> dict:
    """Model id -> its owner's id. The admin's models, and those without a known author, are the site's (None)."""
    return {r["id"]: r["owner_id"] for r in c.execute(
        "SELECT assets.id, owner_id FROM assets JOIN users ON users.id = owner_id WHERE role != 'admin'")}


@app.get("/api/assets")
def list_assets():
    """The site's models and your own. ?world=&level= adds what that level uses, whoever made it."""
    with _lock:
        data = load_assets()
    with store.db() as c:
        owners = asset_owners(c)
        world, level_id = request.args.get("world", ""), request.args.get("level", "")
        needed = set()
        if owners and WORLD_RE.match(world) and ID_RE.match(level_id):
            needed = level_assets(readable_level(c, store.level_row(c, world, level_id)) or {})
    out = []
    for a in data["assets"]:
        owner = owners.get(a["id"])
        if owner is None or accounts.owns(owner) or a["id"] in needed:
            out.append({**a, "editable": accounts.owns(owner), "listed": owner is None or accounts.owns(owner)})
    return jsonify({**data, "assets": out})


def stored_bytes(c, data: dict, user_id: int) -> tuple[int, int, int]:
    """Somebody's models: how many, their bytes, and the bytes of those in the bin."""
    rows = {r["id"]: r["entry"] for r in c.execute("SELECT id, entry FROM assets WHERE owner_id = ?", (user_id,))}
    live = [a.get("bytes", 0) for a in data["assets"] if a["id"] in rows]
    return len(live), sum(live), sum(json.loads(e).get("bytes", 0) for e in rows.values() if e)


def check_room(c, data: dict, asset: dict) -> None:
    """Refuses a model that goes over the person's limit. The bin may hold as much again, since it takes space too."""
    limit = accounts.limits(c)
    if not limit:
        return
    count, live, binned = stored_bytes(c, data, g.user["id"])
    size, most = asset.get("bytes", 0), limit["mb"] * 1024 * 1024
    if live + size > most:
        raise Refused(f"Your models may take up {limit['mb']} MB in all. Delete one you don't need first.")
    if live + binned + size > 2 * most:
        raise Refused("Your bin is full. Models leave it 30 days after you delete them.")
    if count >= MAX_BUILDER_ASSETS:
        raise Refused(f"You can have up to {MAX_BUILDER_ASSETS} models and characters. Delete one you don't need first.")


def add_asset(asset: dict, action: str) -> None:
    with _lock:
        data = load_assets()
        with store.db() as c:
            who = accounts.who()
            check_room(c, data, asset)
            c.execute("INSERT INTO assets (id, owner_id) VALUES (?, ?)", (asset["id"], who["id"]))
            store.log(c, who, action, f"asset/{asset['id']}", asset["name"])
            data["assets"].append(asset)
            write_json(ASSET_MANIFEST, data)


def own_asset(c, data: dict, asset_id: str) -> dict:
    asset = next((a for a in data["assets"] if a["id"] == asset_id), None)
    if not asset:
        abort(404)
    if not accounts.owns(asset_owners(c).get(asset_id)):
        raise Refused("This model is not yours to change.")
    return asset


@app.get("/api/assets/file/<path:filename>")
def get_asset_file(filename: str):
    if not re.match(r"^[a-f0-9]{8}\.glb$", filename):
        abort(404)
    resp = send_from_directory(MODEL_DIR, filename, mimetype="model/gltf-binary")
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"  # ids are never reused
    return resp


@app.post("/api/assets")
def create_asset():
    up = request.files.get("file")
    if not up or not up.filename:
        raise BadRequest("Choose a .glb file.")
    if not up.filename.lower().endswith(".glb"):
        raise BadRequest("Only .glb files are supported (export glTF Binary from Blender).")
    name = text(request.form.get("name") or up.filename.rsplit(".", 1)[0], "name", 60) or "asset"
    category = request.form.get("category", "prop")
    if category not in ASSET_CATEGORIES:
        raise BadRequest(f"category must be one of {ASSET_CATEGORIES}")

    asset_id = uuid.uuid4().hex[:8]
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "upload.glb"
        up.save(raw)
        original_bytes = raw.stat().st_size
        stats = glb_stats(raw)  # also rejects non-GLB before running anything on it
        out = Path(td) / "opt.glb"
        optimized = request.form.get("optimize", "1") != "0" and optimize_glb(raw, out)
        final = out if optimized and out.stat().st_size < original_bytes else raw
        # bounds/tris come from the original: quantized accessors report int16 ranges, not metres
        stats["extensions"] = glb_stats(final)["extensions"]
        shutil.copy(final, MODEL_DIR / f"{asset_id}.glb")

    asset = {"id": asset_id, "name": name, "category": category, "file": f"{asset_id}.glb",
             "bytes": (MODEL_DIR / f"{asset_id}.glb").stat().st_size, "originalBytes": original_bytes,
             "optimized": final is not raw, **stats, "createdAt": now()}
    try:
        add_asset(asset, "asset.upload")
    except Refused:
        (MODEL_DIR / asset["file"]).unlink(missing_ok=True)
        raise
    return jsonify(asset), 201


RECIPE_KEY_RE = re.compile(r"^[a-z][a-zA-Z0-9]{0,23}$")
RECIPE_TEXT_RE = re.compile(r"^(#[0-9a-fA-F]{6}|[a-z0-9_-]{1,32})$")          # a colour, or the name of a part


def clean_recipe(r) -> dict:
    """A character made in the asset library: body, hair and clothes. The parts themselves belong to the pages
    (web/src/engine/recipe.js), which also ignore names they don't know; here it only has to be small and harmless."""
    def clean(o, name: str, deep: bool) -> dict:
        if not isinstance(o, dict) or not 1 <= len(o) <= 40:
            raise BadRequest(f"{name} must be a small object")
        out = {}
        for k, v in o.items():
            if not RECIPE_KEY_RE.match(k):
                raise BadRequest(f"{name}: bad key {k[:40]!r}")
            if v is None or isinstance(v, bool):
                out[k] = v
            elif isinstance(v, (int, float)):
                out[k] = num(v, f"{name}.{k}", -10, 10)
            elif isinstance(v, str) and RECIPE_TEXT_RE.match(v):
                out[k] = v
            elif isinstance(v, dict) and deep:
                out[k] = clean(v, f"{name}.{k}", False)
            else:
                raise BadRequest(f"{name}.{k} must be a number, a colour or the name of a part")
        return out
    return clean(r, "recipe", True)


@app.post("/api/characters")
def create_character():
    """An asset without a file: the pages build the model from its recipe."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise BadRequest("character must be an object")
    asset = {"id": uuid.uuid4().hex[:8], "name": text(body.get("name"), "name", 60, required=True), "category": "character",
             "recipe": clean_recipe(body.get("recipe")), "createdAt": now()}
    add_asset(asset, "asset.character")
    return jsonify(asset), 201


@app.put("/api/assets/<asset_id>")
def update_asset(asset_id: str):
    body = request.get_json(silent=True) or {}
    with _lock:
        data = load_assets()
        with store.db() as c:
            asset = own_asset(c, data, asset_id)
        if "name" in body:
            asset["name"] = text(body["name"], "name", 60, required=True)
        if "category" in body:
            if body["category"] not in ASSET_CATEGORIES:
                raise BadRequest("bad category")
            if "recipe" in asset and body["category"] != "character":
                raise BadRequest("a character made here stays in the character category")
            asset["category"] = body["category"]
        if "recipe" in body:
            if "recipe" not in asset:
                raise BadRequest("this model was uploaded: it has no recipe")
            asset["recipe"] = clean_recipe(body["recipe"])
        write_json(ASSET_MANIFEST, data)
        with store.db() as c:
            store.log(c, accounts.who(), "asset.update", f"asset/{asset_id}", asset["name"])
    return jsonify(asset)


@app.delete("/api/assets/<asset_id>")
def delete_asset(asset_id: str):
    """Into the bin. The file stays until the bin is emptied."""
    with _lock, store.db() as c:
        data = load_assets()
        asset = own_asset(c, data, asset_id)
        used, others = [], 0
        for row in c.execute("SELECT * FROM levels WHERE deleted_at IS NULL ORDER BY world, id").fetchall():
            if any(asset_id in level_assets(lv or {}) for lv in (current_level(row), public_level(c, row))):
                if row["id"] == BASE:
                    raise Refused("Every level uses this model, because it is in the World base. Take it out there first.", 409)
                if accounts.owns(row["owner_id"]):
                    used.append(f"{row['world']}/{row['id']}")
                else:
                    others += 1
        if (used or others) and request.args.get("force") != "1":
            names = used + ([f"{others} by other people"] if others else [])
            return jsonify({"error": f"Asset is used in level(s): {', '.join(names)}", "usedIn": names}), 409
        bin_asset(c, data, asset)
        write_json(ASSET_MANIFEST, data)
    return jsonify({"ok": True})


def bin_asset(c, data: dict, asset: dict) -> None:
    data["assets"].remove(asset)
    c.execute("""INSERT INTO assets (id, entry, deleted_at) VALUES (?, ?, ?)
                 ON CONFLICT (id) DO UPDATE SET entry = excluded.entry, deleted_at = excluded.deleted_at""",
              (asset["id"], json.dumps(asset), now()))
    store.log(c, accounts.who(), "asset.delete", f"asset/{asset['id']}", asset["name"])


@app.post("/api/assets/<asset_id>/restore")
def restore_asset(asset_id: str):
    with _lock, store.db() as c:
        row = c.execute("SELECT * FROM assets WHERE id = ? AND entry IS NOT NULL", (asset_id,)).fetchone()
        if not row:
            abort(404)
        if not accounts.owns(row["owner_id"]):
            raise Refused("This model is not yours to change.")
        asset, data = json.loads(row["entry"]), load_assets()
        limit = accounts.limits(c)
        if limit and stored_bytes(c, data, g.user["id"])[1] + asset.get("bytes", 0) > limit["mb"] * 1024 * 1024:
            raise Refused(f"Your models may take up {limit['mb']} MB in all. Delete one you don't need first.")
        data["assets"].append(asset)
        write_json(ASSET_MANIFEST, data)
        c.execute("UPDATE assets SET entry = NULL, deleted_at = NULL WHERE id = ?", (asset_id,))
        store.log(c, accounts.who(), "asset.restore", f"asset/{asset_id}", asset["name"])
    return jsonify(asset)


# --------------------------------------------------------------------------- levels
def new_level(level_id: str, name: str, world: str) -> dict:
    return {"version": 1, "id": level_id, "name": name, "world": world, "description": "",
            "environment": {"time": 10.0, "weather": "cloudy"}, "entities": [],
            "overrides": {"assets": {}, "buildings": []}, "updatedAt": now()}


def clean_entity(e: dict) -> dict:
    if not isinstance(e, dict):
        raise BadRequest("entity must be an object")
    t = e.get("type")
    if t not in ENTITY_TYPES:
        raise BadRequest(f"entity type must be one of {ENTITY_TYPES}")
    pos = e.get("position")
    if not isinstance(pos, list) or len(pos) != 3:
        raise BadRequest("entity position must be [x, y, z]")
    out = {
        "id": check_id(str(e.get("id", ""))),
        "type": t,
        "name": text(e.get("name"), "name", 60),
        "position": [num(pos[0], "x"), None if pos[1] is None else num(pos[1], "y"), num(pos[2], "z")],
        "rotation": vec3(e.get("rotation", [0, 0, 0]), "rotation", -720, 720),
        "scale": num(e.get("scale", 1), "scale", 0.01, 1000),
    }
    if t == "prop":
        out["asset"] = text(e.get("asset"), "asset", 16, required=True)
    if t == "builtin":
        out["prefab"] = text(e.get("prefab"), "prefab", 32, required=True)
    props = e.get("props") or {}
    if not isinstance(props, dict) or len(json.dumps(props)) > 4000:
        raise BadRequest("entity props must be a small object")
    clean = {}
    for k, v in props.items():
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$", k):
            raise BadRequest(f"bad prop key {k!r}")
        if isinstance(v, (bool, int, float)) and not (isinstance(v, float) and not math.isfinite(v)):
            clean[k] = v
        elif isinstance(v, str):
            clean[k] = text(v, k, 200)
        elif isinstance(v, list) and len(v) <= 3 and all(isinstance(x, (int, float)) for x in v):
            clean[k] = [num(x, k) for x in v]
        elif v is not None:
            raise BadRequest(f"prop {k!r} must be a string, number, bool or short number list")
    out["props"] = clean
    return out


def clean_overrides(o) -> dict:
    """Level changes to the generated world: swapped/hidden default assets and removed/moved generated buildings."""
    if o is None:
        return {"assets": {}, "buildings": []}
    if not isinstance(o, dict):
        raise BadRequest("overrides must be an object")
    assets = {}
    for k, v in (o.get("assets") or {}).items():
        if k not in DEFAULT_ASSETS:
            raise BadRequest(f"unknown default asset {k!r}; one of {DEFAULT_ASSETS}")
        if not isinstance(v, dict) or v.get("mode") not in OVERRIDE_MODES:
            raise BadRequest(f"override {k!r} needs mode in {OVERRIDE_MODES}")
        mode = v["mode"]
        if mode in ("hide", "original"):                    # original: as the city came, whatever the World base says
            assets[k] = {"mode": mode}
            continue
        # a single model is stored as a one-variant mix
        raw = v.get("variants") if mode == "mix" else [{**v, "weight": 100}]
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_VARIANTS:
            raise BadRequest(f"override {k!r} needs 1-{MAX_VARIANTS} variants")
        variants = []
        for x in raw:
            if not isinstance(x, dict) or x.get("mode") not in VARIANT_MODES:
                raise BadRequest(f"override {k!r}: variant mode must be one of {VARIANT_MODES}")
            out = {"mode": x["mode"], "weight": num(x.get("weight", 1), "weight", 0, 1000),
                   "scale": num(x.get("scale", 1), "scale", 0.01, 100)}
            if x["mode"] == "prefab":
                out["prefab"] = text(x.get("prefab"), "prefab", 32, required=True)
            if x["mode"] == "asset":
                out["asset"] = text(x.get("asset"), "asset", 16, required=True)
                # library models are auto-fitted to the slot (pivot, axis, size) unless fit is false
                out["fit"] = x.get("fit", True) is not False
                turn = x.get("turn", 0)
                if turn not in (0, 90, 180, 270):
                    raise BadRequest(f"override {k!r}: turn must be 0, 90, 180 or 270")
                out["turn"] = turn
            variants.append(out)
        if not any(x["weight"] > 0 for x in variants):
            raise BadRequest(f"override {k!r}: at least one variant needs a weight above 0")
        # amount (street life): 0..3 x the default number (traffic counts / share of roadside spots)
        amount = num(v.get("amount", 1), "amount", 0, 3)
        assets[k] = {"mode": "mix", "variants": variants}
        if amount != 1:
            assets[k]["amount"] = amount
    blds = o.get("buildings") or []
    if not isinstance(blds, list) or len(blds) > MAX_REMOVED_BUILDINGS:
        raise BadRequest(f"overrides.buildings must be a list of at most {MAX_REMOVED_BUILDINGS}")
    buildings, seen = [], set()
    for b in blds:
        if not isinstance(b, dict) or not CHUNK_RE.match(str(b.get("chunk", ""))):
            raise BadRequest("changed building needs a chunk id like c_12_06")
        i = b.get("i")
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < 1_000_000:
            raise BadRequest("changed building index must be a non-negative integer")
        key = (b["chunk"], i)
        if key in seen:
            continue
        seen.add(key)
        entry = {"chunk": b["chunk"], "i": i, "x": num(b.get("x", 0), "x"), "z": num(b.get("z", 0), "z")}
        has_x, has_z = b.get("toX") is not None, b.get("toZ") is not None
        if has_x != has_z:
            raise BadRequest("moved building needs both toX and toZ")
        if has_x:
            entry["toX"] = num(b["toX"], "toX", -100000, 100000)
            entry["toZ"] = num(b["toZ"], "toZ", -100000, 100000)
        buildings.append(entry)
    return {"assets": assets, "buildings": buildings}


# Traffic plan (web/src/engine/trafficplan.js, the Traffic page). Field ranges mirror the JS block definitions.
TRAFFIC_GROUPS = ("main", "tertiary", "minor", "service")
TRAFFIC_QUALITIES = ("low", "medium", "high")
TRAFFIC_PIECES = ("police", "lights", "stop", "closed")
TRAFFIC_CONDITIONS = {
    "day": {"days": ("days",)},
    "time": {"from": ("hour",), "to": ("hour",)},
    "queue": {"at": ("ref",), "n": ("num", 1, 60), "for": ("num", 0, 600)},
    "slow": {"in": ("ref",), "kmh": ("num", 1, 60), "for": ("num", 0, 600)},
    "busy": {"n": ("num", 1, 300), "in": ("ref",)},
    "stuck": {"in": ("ref",), "s": ("num", 5, 600)},
}
TRAFFIC_ACTIONS = {
    "police": {"at": ("ref",)},
    "priority": {"at": ("ref",), "who": ("pick", "busiest", "side", "main")},
    "density": {"in": ("ref",), "pct": ("num", 0, 300)},
    "limit": {"in": ("ref",), "kmh": ("num", 5, 80)},
    "close": {"road": ("ref",)},
    "open": {"road": ("ref",)},
    "clear": {"s": ("num", 3, 120)},
    "unjam": {"s": ("num", 3, 60)},
}
TRAFFIC_LIMITS = {"zones": 40, "pieces": 120, "rules": 40, "blocks": 8, "days": 8}
REF_RE = re.compile(r"^[\w*-]{0,40}$")
DAYS_RE = re.compile(r"^[01]{7}$")          # one 0/1 per day of the week, Monday first


def days_field(v, name: str) -> str:
    if not isinstance(v, str) or not DAYS_RE.match(v):
        raise BadRequest(f"{name} must be 7 characters of 0/1 (Monday first)")
    return v


def clean_block(b, defs: dict, where: str) -> dict:
    if not isinstance(b, dict) or b.get("type") not in defs:
        raise BadRequest(f"{where}: type must be one of {tuple(defs)}")
    out = {"type": b["type"]}
    for k, spec in defs[b["type"]].items():
        name = f"{where}.{k}"
        if spec[0] == "hour":
            out[k] = num(b.get(k), name, 0, 24)
        elif spec[0] == "num":
            out[k] = num(b.get(k), name, spec[1], spec[2])
        elif spec[0] == "pick":
            if b.get(k) not in spec[1:]:
                raise BadRequest(f"{name} must be one of {spec[1:]}")
            out[k] = b[k]
        elif spec[0] == "days":
            out[k] = days_field(b.get(k), name)
        else:
            ref = text(b.get(k), name, 40)
            if not REF_RE.match(ref):
                raise BadRequest(f"{name} is not a hotspot or piece id")
            out[k] = ref
    return out


def clean_traffic(t) -> dict | None:
    """A level's traffic plan: budgets, densities, limits, busy hours, hotspots, map pieces and rule blocks."""
    if t is None:
        return None
    if not isinstance(t, dict):
        raise BadRequest("traffic must be an object")

    def table(key, keys, lo, hi):
        v = t.get(key) or {}
        if not isinstance(v, dict):
            raise BadRequest(f"traffic.{key} must be an object")
        return {k: num(v.get(k), f"traffic.{key}.{k}", lo, hi) for k in keys}

    def items(key):
        v = t.get(key) or []
        if not isinstance(v, list) or len(v) > TRAFFIC_LIMITS[key]:
            raise BadRequest(f"traffic.{key} must be a list of at most {TRAFFIC_LIMITS[key]}")
        return v

    def ident(v, name):
        s = text(v, name, 24, required=True)
        if not REF_RE.match(s) or s == "*":
            raise BadRequest(f"{name} must be letters, digits, - or _")
        return s

    def curve(hours, name):
        if not isinstance(hours, list) or len(hours) != 24:
            raise BadRequest(f"{name} must be 24 numbers")
        return [num(h, f"{name}[{i}]", 0, 3) for i, h in enumerate(hours)]

    out = {"version": 1, "budget": table("budget", TRAFFIC_QUALITIES, 0, 200),
           "okadaShare": num(t.get("okadaShare"), "traffic.okadaShare", 0, 100),
           "density": table("density", TRAFFIC_GROUPS, 0, 60), "limits": table("limits", TRAFFIC_GROUPS, 5, 80),
           "speed": table("speed", ("car", "okada"), 30, 200)}
    # day types (24 busy-ness values each) and which one each day of the week uses; a plan from before the weekly
    # schedule (one "hours" curve) becomes one "Every day" type
    raw_days = t.get("days")
    if raw_days is None and t.get("hours") is not None:
        raw_days = [{"id": "everyday", "name": "Every day", "hours": t["hours"]}]
    if not isinstance(raw_days, list) or not 1 <= len(raw_days) <= TRAFFIC_LIMITS["days"]:
        raise BadRequest(f"traffic.days must be a list of 1-{TRAFFIC_LIMITS['days']} day types")
    days = []
    for d in raw_days:
        if not isinstance(d, dict):
            raise BadRequest("traffic day type must be an object")
        days.append({"id": ident(d.get("id"), "day type id"), "name": text(d.get("name"), "day type name", 48),
                     "hours": curve(d.get("hours"), "day type hours")})
    ids = [d["id"] for d in days]
    if len(set(ids)) != len(ids):
        raise BadRequest("traffic day type ids must be unique")
    week = t.get("week") or [ids[0]] * 7
    if not isinstance(week, list) or len(week) != 7 or any(w not in ids for w in week):
        raise BadRequest("traffic.week must name a day type for each of the 7 days")
    out["days"], out["week"] = days, list(week)
    zones = []
    for z in items("zones"):
        if not isinstance(z, dict):
            raise BadRequest("traffic zone must be an object")
        zones.append({"id": ident(z.get("id"), "zone id"), "name": text(z.get("name"), "zone name", 48),
                      "x": num(z.get("x"), "zone x", -1e5, 1e5), "z": num(z.get("z"), "zone z", -1e5, 1e5),
                      "r": num(z.get("r"), "zone radius", 30, 3000), "mult": num(z.get("mult"), "zone strength", 0, 5),
                      "from": num(z.get("from"), "zone from", 0, 24), "to": num(z.get("to"), "zone to", 0, 24),
                      "limit": num(z.get("limit", 0), "zone speed limit", 0, 80),
                      "days": days_field(z.get("days", "1111111"), "zone days")})
    out["zones"] = zones
    pieces = []
    for p in items("pieces"):
        if not isinstance(p, dict) or p.get("type") not in TRAFFIC_PIECES:
            raise BadRequest(f"traffic piece type must be one of {TRAFFIC_PIECES}")
        o = {"id": ident(p.get("id"), "piece id"), "type": p["type"], "name": text(p.get("name"), "piece name", 48),
             "x": num(p.get("x"), "piece x", -1e5, 1e5), "z": num(p.get("z"), "piece z", -1e5, 1e5)}
        for k in ("node", "edge"):
            if p.get(k) is not None:
                if not isinstance(p[k], int) or isinstance(p[k], bool) or not 0 <= p[k] < 2**53:
                    raise BadRequest(f"piece {k} must be a road-graph id")
                o[k] = p[k]
        if p["type"] == "lights":
            o["green"] = num(p.get("green", 20), "lights green time", 5, 90)
        if p["type"] == "closed":
            o["rulesOnly"] = p.get("rulesOnly") is True
        pieces.append(o)
    out["pieces"] = pieces
    rules = []
    for r in items("rules"):
        if not isinstance(r, dict):
            raise BadRequest("traffic rule must be an object")
        when, do = r.get("when") or [], r.get("do") or []
        if not isinstance(when, list) or not isinstance(do, list) or len(when) > 8 or len(do) > 8:
            raise BadRequest("a rule has at most 8 WHEN and 8 DO blocks")
        rules.append({"id": ident(r.get("id"), "rule id"), "name": text(r.get("name"), "rule name", 48),
                      "on": r.get("on") is not False, "hold": num(r.get("hold", 30), "rule hold", 0, 3600),
                      "when": [clean_block(b, TRAFFIC_CONDITIONS, "WHEN block") for b in when],
                      "do": [clean_block(b, TRAFFIC_ACTIONS, "DO block") for b in do]})
    out["rules"] = rules
    for key in ("zones", "pieces", "rules"):
        ids = [x["id"] for x in out[key]]
        if len(set(ids)) != len(ids):
            raise BadRequest(f"traffic {key} ids must be unique")
    return out


# Story (web/src/engine/story.js, the level editor's Story mode). Fields and ranges mirror the JS definitions.
STORY_LIMITS = {"stories": 20, "cast": 60, "scenes": 60, "steps": 60}
STORY_TEAMS = ("civilian", "friend", "enemy")
STORY_CLIP_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")          # an animation or character name
STORY_REF_RE = re.compile(r"^(@(enemy|friend|civilian)|[A-Za-z0-9_-]{0,24})$")   # a team, a cast member or "player"
STORY_CONDITIONS = {
    "start": {},
    "after": {"scene": ("ref",)},
    "reach": {"at": ("place",), "r": ("num", 1, 200)},
    "meet": {"who": ("ref",), "r": ("num", 1, 100)},
    "arrive": {"who": ("ref",), "at": ("place",), "r": ("num", 1, 100)},
    "down": {"who": ("ref",)},
    "drive": {},
    "time": {"s": ("num", 0, 3600)},
    "playerdown": {},
}
STORY_STEPS = {
    "say": {"who": ("ref",), "text": ("text", 200), "s": ("num", 0, 60)},
    "act": {"who": ("ref",), "clip": ("clip",), "s": ("num", 0.5, 600)},
    "face": {"who": ("ref",), "target": ("ref",)},
    "move": {"who": ("ref",), "at": ("place",), "run": ("bool",)},
    "follow": {"who": ("ref",), "target": ("ref",)},
    "stay": {"who": ("ref",)},
    "enter": {"who": ("ref",)},
    "leave": {"who": ("ref",)},
    "attack": {"who": ("ref",), "target": ("ref",)},
    "guard": {"who": ("ref",), "at": ("place",), "r": ("num", 2, 100)},
    "cease": {"who": ("ref",)},
    "goal": {"text": ("text", 120), "until": ("cond",), "limit": ("num", 0, 3600)},
    "message": {"text": ("text", 200), "s": ("num", 0.5, 60)},
    "wait": {"s": ("num", 0, 600)},
    "weather": {"time": ("num", 0, 24), "weather": ("pick", *WEATHER)},
    "win": {"text": ("text", 200)},
    "fail": {"text": ("text", 200)},
}


def clean_story_block(b, defs: dict, where: str) -> dict:
    """One condition or step. Unfinished ones (no place or person chosen yet) are kept, so work can be saved."""
    if not isinstance(b, dict) or str(b.get("type")) not in defs:
        raise BadRequest(f"{where}: type must be one of {tuple(defs)}")
    out = {"type": str(b["type"])}
    for k, spec in defs[out["type"]].items():
        name, v = f"{where}.{k}", b.get(k)
        if spec[0] == "num":
            out[k] = num(v, name, spec[1], spec[2])
        elif spec[0] == "text":
            out[k] = text(v, name, spec[1])
        elif spec[0] == "bool":
            out[k] = v is True
        elif spec[0] == "pick":
            if v not in spec[1:]:
                raise BadRequest(f"{name} must be one of {spec[1:]}")
            out[k] = v
        elif spec[0] == "place":
            if v is not None and not isinstance(v, dict):
                raise BadRequest(f"{name} must be a place {{x, z}} or null")
            out[k] = v and {"x": num(v.get("x"), f"{name}.x", -1e5, 1e5), "z": num(v.get("z"), f"{name}.z", -1e5, 1e5)} or None
        elif spec[0] == "cond":
            out[k] = clean_story_block(v, STORY_CONDITIONS, name)
        else:
            out[k] = story_name(v or "", name, STORY_CLIP_RE if spec[0] == "clip" else STORY_REF_RE)
    return out


def story_name(v, name: str, pattern: re.Pattern) -> str:
    if not isinstance(v, str) or not pattern.match(v):
        raise BadRequest(f"{name} is not a valid name")
    return v


def story_items(v, key: str, where: str) -> list:
    v = v or []
    if not isinstance(v, list) or len(v) > STORY_LIMITS[key] or not all(isinstance(x, dict) for x in v):
        raise BadRequest(f"{where} must be a list of at most {STORY_LIMITS[key]} objects")
    ids = [story_name(x.get("id") or "@", f"{where} id", ID_RE) for x in v]
    if len(set(ids)) != len(ids):
        raise BadRequest(f"{where} ids must be unique")
    return v


def clean_stories(body: dict) -> list:
    """A level's stories. A level from before there could be several has one "story", without an id."""
    old = body.get("story")
    if body.get("stories") is None and old is not None:
        if not isinstance(old, dict):
            raise BadRequest("story must be an object")
        if not old.get("cast") and not old.get("scenes"):
            return []
        cast = [c for c in old.get("cast") or [] if isinstance(c, dict)]
        first = next((c for c in cast if not c.get("hidden")), cast[0] if cast else None)     # its zone: around the first person
        zone = {"at": first and {"x": first.get("x"), "z": first.get("z")}, "r": 6}
        return [clean_story({"id": "story", "name": "Story", "zone": zone, **old})]
    return [clean_story(s) for s in story_items(body.get("stories"), "stories", "stories")]


def clean_story(s: dict) -> dict:
    """One story: the zone where it is offered to the player, its cast, and scenes that start on a condition."""
    items = story_items
    zone = s.get("zone") or {}
    if not isinstance(zone, dict) or not isinstance(zone.get("at") or {}, dict):
        raise BadRequest("story zone must be {at: {x, z} or null, r}")
    at = zone.get("at")
    cast = []
    for c in items(s.get("cast"), "cast", "story.cast"):
        if c.get("team") not in STORY_TEAMS:
            raise BadRequest(f"story character team must be one of {STORY_TEAMS}")
        if c["id"] == "player" or len(c["id"]) > 24:
            raise BadRequest("story character ids are at most 24 characters and can't be 'player'")
        cast.append({"id": c["id"], "name": text(c.get("name"), "character name", 40),
                     "look": story_name(c.get("look"), "character look", STORY_CLIP_RE), "team": c["team"],
                     "x": num(c.get("x"), "character x", -1e5, 1e5), "z": num(c.get("z"), "character z", -1e5, 1e5),
                     "yaw": num(c.get("yaw", 0), "character yaw", -720, 720),
                     "idle": story_name(c.get("idle", "idle"), "character idle", STORY_CLIP_RE),
                     "armed": c.get("armed") is True, "health": num(c.get("health", 100), "character health", 1, 10000),
                     "hidden": c.get("hidden") is True})
    scenes = []
    for sc in items(s.get("scenes"), "scenes", "story.scenes"):
        steps = []
        for st in items(sc.get("steps"), "steps", "scene steps"):
            step = {"id": st["id"], **clean_story_block(st, STORY_STEPS, "story step")}
            if st.get("with") is True:
                step["with"] = True
            steps.append(step)
        scenes.append({"id": sc["id"], "name": text(sc.get("name"), "scene name", 60),
                       "start": clean_story_block(sc.get("start"), STORY_CONDITIONS, "scene start"), "steps": steps})
    return {"id": s["id"], "name": text(s.get("name"), "story name", 60),
            "zone": {"at": {"x": num(at.get("x"), "story zone x", -1e5, 1e5), "z": num(at.get("z"), "story zone z", -1e5, 1e5)} if at else None,
                     "r": num(zone.get("r", 6), "story zone radius", 2, 100)},
            "offer": text(s.get("offer"), "story offer", 300), "cast": cast, "scenes": scenes}


def level_assets(lv: dict) -> set:
    used = {e.get("asset") for e in lv.get("entities", [])}
    for v in (lv.get("overrides") or {}).get("assets", {}).values():
        used |= {v.get("asset")} | {x.get("asset") for x in v.get("variants", [])}
    # people in a story who look like a character made in the library: look "own_<asset id>"
    looks = {c.get("look") for s in lv.get("stories") or [] for c in s.get("cast") or []}
    return used | {x[4:] for x in looks if isinstance(x, str) and x.startswith("own_")}


def clean_level(body: dict, level_id: str, world: str) -> dict:
    if not isinstance(body, dict):
        raise BadRequest("level must be an object")
    ents = body.get("entities", [])
    if not isinstance(ents, list) or len(ents) > MAX_ENTITIES:
        raise BadRequest(f"entities must be a list of at most {MAX_ENTITIES}")
    entities = [clean_entity(e) for e in ents]
    if len({e["id"] for e in entities}) != len(entities):
        raise BadRequest("entity ids must be unique")
    env = body.get("environment") or {}
    weather = env.get("weather", "cloudy")
    if weather not in WEATHER:
        raise BadRequest(f"weather must be one of {WEATHER}")
    environment = {"time": num(env.get("time", 10), "time", 0, 24), "weather": weather}
    if env.get("minutesPerHour") is not None:
        # running clock in Play: real minutes per game hour (0 = the time stays put)
        environment["minutesPerHour"] = num(env["minutesPerHour"], "minutesPerHour", 0, 120)
    if env.get("day") is not None:
        # day of the week Play starts on (0 = Monday); absent = the player's real day
        d = env["day"]
        if not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6:
            raise BadRequest("environment.day must be 0 (Monday) to 6 (Sunday)")
        environment["day"] = d
    if level_id == BASE and any(e["type"] in ("spawn", "trigger") for e in entities):
        raise BadRequest("The World base can't have a player spawn or a trigger zone. Those belong to a level.")
    out = {"version": 1, "id": level_id, "name": text(body.get("name") or level_id, "name", 60, required=True),
           "world": world, "description": text(body.get("description"), "description", 500),
           "environment": environment, "entities": entities, "overrides": clean_overrides(body.get("overrides")),
           "updatedAt": now()}
    if level_id == BASE:                                    # only what stands in the city; no traffic plan, no stories
        return {**out, "name": BASE_NAME, "description": ""}
    traffic = clean_traffic(body.get("traffic"))
    if traffic is not None:
        out["traffic"] = traffic
    stories = clean_stories(body)
    if stories:
        out["stories"] = stories
    return out


@app.post("/api/check/level")
def check_level():
    """What saving would say about a level, without saving it: the cleaned level, or the reason it is refused."""
    if (request.content_length or 0) > agent.MAX_BODY:
        raise BadRequest("level is too large to check")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise BadRequest("level must be an object")
    return jsonify(clean_level(body, check_id(str(body.get("id", ""))), check_world(str(body.get("world", "")))))


def level_path(world: str, level_id: str) -> Path:
    return LEVEL_ROOT / world / f"{level_id}.json"


def current_level(row) -> dict | None:
    """The level as its owner last saved it."""
    return None if row["deleted_at"] else read_json(level_path(row["world"], row["id"]), None)


def public_level(c, row) -> dict | None:
    """The level as everyone else gets it: the approved version if it is published, the last one if shared by link."""
    if row["deleted_at"] or row["state"] == "private":
        return None
    if row["state"] == "published":
        v = store.version(c, "level", row["world"], row["id"], row["published_n"])
        return json.loads(v["content"]) if v else None
    return current_level(row)


def readable_level(c, row) -> dict | None:
    if row is None:
        return None
    return current_level(row) if accounts.owns(row["owner_id"]) else public_level(c, row)


def own_level(c, world: str, level_id: str):
    check_world(world)
    check_id(level_id)
    row = store.level_row(c, world, level_id)
    if row is None or not (accounts.owns(row["owner_id"]) or public_level(c, row)):
        abort(404)
    if not accounts.owns(row["owner_id"]):
        raise Refused("This level belongs to somebody else.")
    return row


def check_level_count(c) -> None:
    """Before a level is made or comes back from the bin."""
    limit = accounts.limits(c)
    if limit and c.execute("SELECT count(*) FROM levels WHERE owner_id = ? AND deleted_at IS NULL",
                           (g.user["id"],)).fetchone()[0] >= limit["levels"]:
        raise Refused(f"You can have up to {limit['levels']} levels. Delete one you don't need first.")


def write_level(c, level: dict, action: str, detail: str = "") -> None:
    """Every way a level changes ends here: the file, a version, and a line in the activity record."""
    who, key = accounts.who(), (level["world"], level["id"])
    n = store.add_version(c, who, "level", *key, level)
    c.execute("UPDATE levels SET deleted_at = NULL WHERE world = ? AND id = ?", key)
    if accounts.is_admin() or not accounts.settings(c)["approval"]:     # otherwise a builder's change waits for the admin
        c.execute("UPDATE levels SET published_n = ? WHERE world = ? AND id = ? AND state = 'published'", (n, *key))
    store.log(c, who, action, "level/" + "/".join(key), level["name"], detail)
    write_json(level_path(*key), level)


def not_base(level_id: str) -> None:
    if level_id == BASE:
        raise Refused("The World base is always there for every level. Empty it in the level editor instead.")


def adopt_models(c, level: dict) -> None:
    """Models that builders made and the World base uses: the site takes a copy, so nobody else can change or delete what
    everyone sees. The level then uses the copies."""
    data, owners, new = load_assets(), asset_owners(c), {}
    by_id = {a["id"]: a for a in data["assets"]}
    for old in sorted(x for x in level_assets(level) if x in owners and x in by_id):
        a = by_id[old]
        have = next((x for x in data["assets"] if x.get("copyOf") == old and x["id"] not in owners and x.get("recipe") == a.get("recipe")), None)
        if have:
            new[old] = have["id"]
            continue
        new[old] = asset_id = uuid.uuid4().hex[:8]
        copy = {**a, "id": asset_id, "copyOf": old, "createdAt": now()}
        if "file" in a:
            copy["file"] = f"{asset_id}.glb"
            shutil.copy(MODEL_DIR / a["file"], MODEL_DIR / copy["file"])
        data["assets"].append(copy)
        c.execute("INSERT INTO assets (id, owner_id) VALUES (?, ?)", (asset_id, accounts.who()["id"]))
        store.log(c, accounts.who(), "asset.adopt", f"asset/{asset_id}", a["name"])
    if not new:
        return
    for x in [*level["entities"], *(v for o in level["overrides"]["assets"].values() for v in o.get("variants", []))]:
        if x.get("asset") in new:
            x["asset"] = new[x["asset"]]
    write_json(ASSET_MANIFEST, data)


def spots(o):
    """Every place on the map in a level's objects and stories."""
    if isinstance(o, list):
        for x in o:
            yield from spots(x)
    elif isinstance(o, dict):
        p = o.get("position")
        if isinstance(p, list):
            yield p[0], p[2]
        elif isinstance(o.get("x"), (int, float)) and isinstance(o.get("z"), (int, float)):
            yield o["x"], o["z"]
        for v in o.values():
            if isinstance(v, (dict, list)) and v is not p:
                yield from spots(v)


@app.post("/api/admin/base/<world>/check")
def check_base(world: str):
    """Before the World base is saved: which published levels use a place close to what is new in it."""
    base = clean_level(body_dict(), BASE, check_world(world))
    def solid(lv):
        out = {(e.get("asset") or e.get("prefab"), e["position"][0], e["position"][2]) for e in lv["entities"] if e["type"] in ("prop", "builtin")}
        return out | {("building", b["toX"], b["toZ"]) for b in lv["overrides"]["buildings"] if "toX" in b}
    near = []
    with store.db() as c:
        row = store.level_row(c, world, BASE)
        added = solid(base) - (solid({"entities": [], "overrides": {"buildings": []}, **(current_level(row) or {})}) if row else set())
        rows = c.execute("""SELECT levels.*, users.name AS owner FROM levels LEFT JOIN users ON users.id = owner_id
                            WHERE world = ? AND state = 'published' AND deleted_at IS NULL AND levels.id != ?""", (world, BASE)).fetchall()
        for r in rows if added else ():
            lv = public_level(c, r)
            used = list(spots([lv.get("entities"), lv.get("stories")])) if lv else []
            n = sum(any(math.hypot(x - a, z - b) < NEAR_BASE for a, b in used) for _, x, z in added)
            if n:
                near.append({"id": r["id"], "name": lv["name"], "owner": r["owner"], "objects": n})
    return jsonify({"near": near})


@app.get("/api/levels/<world>")
def list_levels(world: str):
    """The published levels, and your own."""
    check_world(world)
    out = []
    with store.db() as c:
        for row in c.execute("""SELECT levels.*, users.name AS owner FROM levels LEFT JOIN users ON users.id = owner_id
                                WHERE world = ? AND deleted_at IS NULL ORDER BY levels.id""", (world,)).fetchall():
            editable = accounts.owns(row["owner_id"])
            if row["id"] == BASE and not accounts.is_admin():       # not a level to play
                continue
            lv = readable_level(c, row) if editable or row["state"] == "published" else None
            if not lv:
                continue
            entry = {"id": lv["id"], "name": lv["name"], "entities": len(lv.get("entities", [])),
                     "updatedAt": lv.get("updatedAt"), "state": row["state"], "editable": editable}
            if editable:
                last = store.latest(c, "level", world, row["id"])
                entry.update(waiting=bool(row["waiting"]), note=row["note"], version=last and last["n"], ownerId=row["owner_id"], mine=bool(g.user and row["owner_id"] == g.user["id"]), owner=row["owner"],
                             changed=row["state"] == "published" and bool(last) and last["n"] != row["published_n"])
            if row["id"] == BASE:
                entry["base"] = True
            out.append(entry)
    return jsonify({"levels": out})


@app.get("/api/levels/<world>/<level_id>")
def get_level(world: str, level_id: str):
    check_world(world)
    check_id(level_id)
    with store.db() as c:
        row = store.level_row(c, world, level_id)
        lv = readable_level(c, row)
    if lv is None:
        if level_id == "main" and (row is None or row["deleted_at"]):   # every world has an (initially empty) main level
            return jsonify(new_level("main", "Main", world))
        if level_id == BASE and row is None:
            return jsonify(new_level(BASE, BASE_NAME, world))
        abort(404)
    return jsonify(lv)


@app.put("/api/levels/<world>/<level_id>")
def put_level(world: str, level_id: str):
    check_world(world)
    check_id(level_id)
    body = request.get_json(silent=True)
    level = clean_level(body, level_id, world)
    if not accounts.is_admin() and len(json.dumps(level)) > MAX_BUILDER_LEVEL:
        raise BadRequest("This level is too large to save. Remove some objects or stories.")
    with _lock, store.db() as c:
        row = store.level_row(c, world, level_id)
        if level_id == BASE:
            if not accounts.is_admin():
                raise Refused("Only the admin can change the World base.")
            adopt_models(c, level)
        if row is None or (row["deleted_at"] and accounts.owns(row["owner_id"])):
            check_level_count(c)
        if row is None:
            if level_id == "main" and not accounts.is_admin():
                raise Refused("Only the admin can save the Main level.")
            # with accounts, a new level is its maker's alone until they share it
            state = "published" if g.password or level_id == BASE else "private"
            c.execute("INSERT INTO levels (world, id, owner_id, state, created_at) VALUES (?, ?, ?, ?, ?)",
                      (world, level_id, accounts.who()["id"], state, now()))
        else:
            if not accounts.owns(row["owner_id"]):
                raise Refused("This level belongs to somebody else. Create your own with the + button.")
            # a level that was opened before it was saved knows when it was last saved. One that doesn't is a new level
            old = store.latest(c, "level", world, level_id)
            if old and json.loads(old["content"]).get("updatedAt") and not body.get("updatedAt"):
                raise Refused("There is already a level with this name. Choose another name." if not row["deleted_at"]
                              else "A level with this name is in the bin. Choose another name, or restore it.", 409)
        write_level(c, level, "level.save" if row else "level.create")
    return jsonify(level)


@app.put("/api/levels/<world>/<level_id>/state")
def put_level_state(world: str, level_id: str):
    """{"state": "private" | "link" | "published"}. From a builder, "published" asks the admin to approve it.
    The admin can add "version": the one they looked at, in case the builder has saved again since."""
    state, seen = body_dict().get("state"), body_dict().get("version")
    not_base(level_id)
    if state not in store.STATES:
        raise BadRequest(f"state must be one of {store.STATES}")
    with _lock, store.db() as c:
        row = own_level(c, world, level_id)
        level = current_level(row)
        if not level:
            abort(404)
        asks = state == "published" and not accounts.is_admin() and accounts.settings(c)["approval"]
        if asks:
            c.execute("UPDATE levels SET waiting = 1, note = NULL WHERE world = ? AND id = ?", (world, level_id))
        else:
            v = state == "published" and (store.version(c, "level", world, level_id, seen) if isinstance(seen, int)
                                          else store.latest(c, "level", world, level_id))
            if v is None:
                raise Refused("That version is no longer kept. Look at the level again.", 409)
            n = v["n"] if v else None
            c.execute("UPDATE levels SET state = ?, published_n = ?, waiting = 0, note = NULL WHERE world = ? AND id = ?", (state, n, world, level_id))
        store.log(c, accounts.who(), "level.ask" if asks else "level.state", f"level/{world}/{level_id}", level["name"], "" if asks else state)
        row = store.level_row(c, world, level_id)
    return jsonify({"state": row["state"], "waiting": bool(row["waiting"])})


@app.post("/api/levels/<world>/<level_id>/decline")
def decline_level(world: str, level_id: str):
    """The admin sends a level that waits for approval back to its owner, with a note."""
    if not accounts.is_admin():
        raise Refused("Only the admin can do this.")
    note = text(body_dict().get("note"), "note", 500)
    with _lock, store.db() as c:
        level = current_level(own_level(c, world, level_id))
        if not level:
            abort(404)
        c.execute("UPDATE levels SET waiting = 0, note = ? WHERE world = ? AND id = ?", (note or None, world, level_id))
        store.log(c, accounts.who(), "level.decline", f"level/{world}/{level_id}", level["name"], note)
    return jsonify({"ok": True})


@app.get("/api/levels/<world>/<level_id>/versions")
def list_versions(world: str, level_id: str):
    with store.db() as c:
        row = own_level(c, world, level_id)
        rows = c.execute("""SELECT versions.*, users.name AS person FROM versions LEFT JOIN users ON users.id = user_id
                            WHERE kind = 'level' AND world = ? AND item = ? ORDER BY n DESC""", (world, level_id)).fetchall()
    out = []
    for v in rows:
        lv = json.loads(v["content"])
        out.append({"n": v["n"], "at": v["at"], "who": v["person"] or ("Before history was kept" if v["via"] == "start" else "Studio password"),
                    "via": v["via"], "name": lv["name"], "entities": len(lv.get("entities", [])), "stories": len(lv.get("stories") or []),
                    "public": row["state"] == "published" and v["n"] == row["published_n"]})
    return jsonify({"versions": out})


@app.post("/api/levels/<world>/<level_id>/restore")
def restore_level(world: str, level_id: str):
    """{"version": n} brings back that version; without it, a deleted level as it was."""
    n = body_dict().get("version")
    if n is not None and (not isinstance(n, int) or isinstance(n, bool)):
        raise BadRequest("version must be a whole number")
    with _lock, store.db() as c:
        if own_level(c, world, level_id)["deleted_at"]:
            check_level_count(c)
        v = store.version(c, "level", world, level_id, n) if n is not None else store.latest(c, "level", world, level_id)
        if not v:
            abort(404)
        level = {**json.loads(v["content"]), "updatedAt": now()}
        write_level(c, level, "level.restore", f"as of {v['at']}")
    return jsonify(level)


def bin_level(c, row) -> None:
    level = current_level(row)
    c.execute("UPDATE levels SET deleted_at = ?, waiting = 0 WHERE world = ? AND id = ?", (now(), row["world"], row["id"]))
    store.log(c, accounts.who(), "level.delete", f"level/{row['world']}/{row['id']}", level["name"] if level else row["id"])
    level_path(row["world"], row["id"]).unlink(missing_ok=True)


@app.delete("/api/levels/<world>/<level_id>")
def delete_level(world: str, level_id: str):
    """Into the bin. Its versions stay until the bin is emptied."""
    not_base(level_id)
    with _lock, store.db() as c:
        row = own_level(c, world, level_id)
        if not current_level(row):
            abort(404)
        bin_level(c, row)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- the bin, and copies of everything
@app.get("/api/bin")
def list_bin():
    if not accounts.signed_in():
        return jsonify({"error": "Sign in first."}), 401
    levels, assets = [], []
    with store.db() as c:
        for row in c.execute("SELECT * FROM levels WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC").fetchall():
            v = accounts.owns(row["owner_id"]) and store.latest(c, "level", row["world"], row["id"])
            if v:
                levels.append({"world": row["world"], "id": row["id"], "name": json.loads(v["content"])["name"], "deletedAt": row["deleted_at"]})
        for row in c.execute("SELECT * FROM assets WHERE entry IS NOT NULL ORDER BY deleted_at DESC").fetchall():
            if accounts.owns(row["owner_id"]):
                assets.append({"id": row["id"], "name": json.loads(row["entry"])["name"], "deletedAt": row["deleted_at"]})
    return jsonify({"levels": levels, "assets": assets, "days": store.BIN_DAYS})


def empty_bin() -> None:
    old = store.ago(days=store.BIN_DAYS)
    with _lock, store.db() as c:
        # the level's own line stays, so that a starter level deleted here is not copied back at the next start
        c.execute("""DELETE FROM versions WHERE kind = 'level' AND EXISTS (SELECT 1 FROM levels
                     WHERE levels.world = versions.world AND levels.id = versions.item AND deleted_at < ?)""", (old,))
        for row in c.execute("SELECT * FROM assets WHERE entry IS NOT NULL AND deleted_at < ?", (old,)).fetchall():
            file = json.loads(row["entry"]).get("file")
            if file:
                (MODEL_DIR / file).unlink(missing_ok=True)
            c.execute("DELETE FROM assets WHERE id = ?", (row["id"],))
        c.execute("DELETE FROM invites WHERE expires_at < ? AND (used_at IS NULL OR used_at < ?)", (old, old))


@app.get("/api/admin/backup")
def get_backup():
    td = tempfile.TemporaryDirectory()
    out = Path(td.name) / "backup.zip"
    backup.make_zip(DATA, _lock, out)
    resp = send_file(out, mimetype="application/zip", as_attachment=True, download_name=f"buea-{now()[:10]}.zip")
    resp.call_on_close(td.cleanup)
    with store.db() as c:
        store.log(c, accounts.who(), "backup.download")
    return resp


@app.get("/api/admin/backup/status")
def backup_status():
    with store.db() as c:
        return jsonify({"configured": backup.CONFIGURED, "last": store.get_meta(c, "backup")})


def adopt_files() -> None:
    """At every start: levels that are only files get an owner line and a first version, and deleted ones stay deleted."""
    start = {"id": None, "via": "start"}
    load_assets()                                               # may still move old placements into a level
    with _lock, store.db() as c:
        for p in sorted(LEVEL_ROOT.glob("*/*.json")):
            world, level_id, lv = p.parent.name, p.stem, read_json(p, None)
            if not isinstance(lv, dict) or not lv.get("id") or not lv.get("name"):
                continue
            row = store.level_row(c, world, level_id)
            if row and row["deleted_at"]:
                p.unlink()
            elif not row:
                n = store.add_version(c, start, "level", world, level_id, lv)
                owner = c.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()
                c.execute("INSERT INTO levels (world, id, owner_id, state, published_n, created_at) VALUES (?, ?, ?, 'published', ?, ?)",
                          (world, level_id, owner and owner["id"], n, now()))
        for p in sorted(PLACE_ROOT.glob("*.json")):
            if not store.latest(c, "places", p.stem, "all"):
                store.add_version(c, start, "places", p.stem, "all", read_json(p, {}))


# --------------------------------------------------------------------------- places (3D labels)
PLACE_KINDS = ("landmark", "district", "street", "poi", "custom")
DISTRICT_TAGS = {"city", "town", "suburb", "village", "locality", "neighbourhood", "quarter", "hamlet", "farm"}


def seed_places(world: str) -> dict:
    """First load: every named pipeline landmark becomes a place. Street names are derived client-side."""
    lm = read_json(EXPORT / world / "landmarks.json", {}).get("landmarks", [])
    places, seen = [], set()
    for e in lm:
        if not e.get("name") or e["name"] in seen:
            continue
        seen.add(e["name"])
        cat = e.get("kind", "")
        kind = ("district" if cat.split("=")[-1] in DISTRICT_TAGS else "poi") if cat.startswith("place=") else "landmark"
        places.append({"id": e["id"].lower(), "name": e["name"], "kind": kind, "category": cat, "x": e["x"], "z": e["z"],
                       "height": 30 if kind == "district" else 8, "visible": True, "source": "osm"})
    return {"version": 1, "world": world, "showStreets": True, "places": places, "updatedAt": now()}


def clean_place(p: dict) -> dict:
    if not isinstance(p, dict):
        raise BadRequest("place must be an object")
    kind = p.get("kind", "custom")
    if kind not in PLACE_KINDS:
        raise BadRequest(f"place kind must be one of {PLACE_KINDS}")
    return {"id": check_id(str(p.get("id", ""))), "name": text(p.get("name"), "name", 120, required=True), "kind": kind,
            "category": text(p.get("category"), "category", 60), "x": num(p.get("x"), "x"), "z": num(p.get("z"), "z"),
            "height": num(p.get("height", 8), "height", 0, 500), "visible": bool(p.get("visible", True)),
            "source": "osm" if p.get("source") == "osm" else "custom"}


@app.get("/api/places/<world>")
def get_places(world: str):
    check_world(world)
    path = PLACE_ROOT / f"{world}.json"
    with _lock:
        data = read_json(path, None)
        if data is None:
            data = seed_places(world)
            if data["places"]:
                write_json(path, data)
    return jsonify(data)


@app.put("/api/places/<world>")
def put_places(world: str):
    check_world(world)
    if not accounts.is_admin():
        raise Refused("Place names are shared by every level, so only the admin can change them.")
    body = request.get_json(silent=True) or {}
    places = body.get("places", [])
    if not isinstance(places, list) or len(places) > MAX_PLACES:
        raise BadRequest(f"places must be a list of at most {MAX_PLACES}")
    cleaned = [clean_place(p) for p in places]
    if len({p["id"] for p in cleaned}) != len(cleaned):
        raise BadRequest("place ids must be unique")
    data = {"version": 1, "world": world, "showStreets": bool(body.get("showStreets", True)), "places": cleaned,
            "updatedAt": now()}
    with _lock, store.db() as c:
        store.add_version(c, accounts.who(), "places", world, "all", data)
        store.log(c, accounts.who(), "places.save", f"places/{world}", "Place names", f"{len(cleaned)} places")
        write_json(PLACE_ROOT / f"{world}.json", data)
    return jsonify(data)


# The finish of the picture, for every player: {name: (lowest, highest)}. The defaults and the meaning are in the pages (src/engine/look.js).
LOOK = {"glow": (0, 3), "spread": (0.2, 0.95), "edge": (0.8, 4), "corners": (0, 0.8), "exposure": (0.5, 2), "contrast": (0, 1),
        "colour": (0, 2), "warmth": (-1, 1)}
LOOK_EFFECTS = ("off", "computers", "everyone")


@app.get("/api/look/<world>")
def get_look(world: str):
    """{"look": null} until the admin has saved one: the pages then use their own."""
    with store.db() as c:
        return jsonify({"look": store.get_meta(c, f"look/{check_world(world)}")})


@app.put("/api/admin/look/<world>")
def put_look(world: str):
    """{"look": every value, or null for the original}."""
    check_world(world)
    sent, look = body_dict().get("look", 0), None
    if sent is not None:
        if not isinstance(sent, dict) or sent.get("effects") not in LOOK_EFFECTS:
            raise BadRequest(f"effects must be one of {LOOK_EFFECTS}")
        look = {"effects": sent["effects"], **{k: num(sent.get(k), k, *most) for k, most in LOOK.items()}}
    with _lock, store.db() as c:
        store.set_meta(c, f"look/{world}", look)
        store.log(c, accounts.who(), "look.save", f"look/{world}", "Look of the world", "" if look else "the original look")
    return jsonify({"look": look})


accounts.register(app)                                          # /api/auth and /api/activity
agent.register(app, ALLOWED_ORIGINS, oauth.challenge_header)    # /api/mcp and /api/agent: Claude and the level editor
oauth.register(app)                                             # /api/oauth: signing in from the Claude apps


# --------------------------------------------------------------------------- for the admin: people and settings
def empty_account(c, user_id: int) -> None:
    """Everything an account made goes to the bin."""
    for row in c.execute("SELECT * FROM levels WHERE owner_id = ? AND deleted_at IS NULL", (user_id,)).fetchall():
        bin_level(c, row)
    data = load_assets()
    theirs = {r["id"] for r in c.execute("SELECT id FROM assets WHERE owner_id = ?", (user_id,))}
    for asset in [a for a in data["assets"] if a["id"] in theirs]:
        bin_asset(c, data, asset)
    write_json(ASSET_MANIFEST, data)


admin.register(app, _lock, DATA, load_assets, stored_bytes, empty_account)
adopt_files()
empty_bin()
backup.start(DATA, _lock, empty_bin)


# --------------------------------------------------------------------------- static (production build)
@app.get("/")
@app.get("/<path:path>")
def static_site(path: str = "index.html"):
    if path.startswith("api/"):
        abort(404)
    for base in (DIST, EXPORT):  # built pages first, then exported world data (/buea/manifest.json ...)
        f = (base / path).resolve()
        if base.exists() and f.is_file() and base.resolve() in f.parents:
            return send_from_directory(base, path)
    if not DIST.exists() and path == "index.html":
        return ("Studio API running. Build the pages with `cd web && npm run build`, "
                "or use `npm run dev` and open http://localhost:5173/"), 200
    abort(404)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Buea World Studio backend")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other devices on your network")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--debug", action="store_true", help="Flask reloader + debugger (never with --host 0.0.0.0)")
    a = ap.parse_args()
    if a.debug and a.host not in ("127.0.0.1", "localhost"):
        raise SystemExit("Refusing --debug on a public interface: the Werkzeug debugger allows code execution.")
    if a.host not in ("127.0.0.1", "localhost") and not (accounts.TOKEN or accounts.CLIENT_ID):
        print("WARNING: listening on the network without STUDIO_TOKEN; anyone on it can edit levels and upload files.")
    app.run(host=a.host, port=a.port, debug=a.debug, threaded=True)
