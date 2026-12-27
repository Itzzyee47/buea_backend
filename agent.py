"""Connects someone's own Claude to the level editor that is open in their browser.

    Claude --- POST /api/mcp ---> this file <--- POST /api/agent/next, /result --- the editor's tab

The editor does the work: it holds the level, the map and the story rules, and every change shows up in the open tab
with undo. This file only passes tool calls to the tab and answers back, so it stores nothing and never writes a level.

Keys: the browser makes up a secret and polls with it. Claude gets "bwe_" + sha256(secret), which can send calls to that
one tab and nothing else. In Claude Code people paste the key; the Claude apps get it through a sign-in page (oauth.py).
It is not the studio password: saving happens in the tab, with the tab's own password.

Everything lives in memory, in one process (see the Dockerfile: one worker). After a restart the tab polls again and the
same key keeps working. The tools below are run by web page code: src/pages/agent.js in the frontend repository. Change
both together.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
import threading
import time
import uuid

from flask import jsonify, request

MODERN = "2026-07-28"                                   # every request stands alone
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")     # starts with an "initialize" handshake
SERVER = {"name": "buea-level-editor", "title": "Buea level editor", "version": "1.0.0"}

CLAUDE_ORIGINS = ("https://claude.ai", "https://claude.com")
KEY_RE = re.compile(r"^bwe_[0-9a-f]{64}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{40,64}$")
MAX_BODY = 4 * 1024 * 1024
MAX_TABS = 300          # connected editors remembered at once
MAX_POLLS = 36          # polls and calls kept waiting at once. Each holds a thread, so the Dockerfile's thread count
MAX_WAITING = 16        # must stay above the two together
MAX_CALLS = 6           # unanswered calls for one tab
POLL_S = 20             # how long a tab's poll waits for a call
CALL_S = 50             # how long Claude waits for the tab (Claude Code gives up after 60 s by default)
GRACE_S = 10            # a tab that polled this recently is still there
FIND_S = 5              # after a restart: wait this long for the tab to come back
FORGET_S = 600

INSTRUCTIONS = (
    "Tools for the Buea level editor, a 3D model of the real town of Buea, Cameroon. They act on the level that is open "
    "in the user's browser tab; the user sees every change as it happens and can undo it. Read get_guide before the "
    "first change. Find real spots with find_place and look_around instead of guessing coordinates, look at the result "
    "with screenshot, and finish with check_level. Changes are not saved until save_level, or until the user presses "
    "Save. Only save or delete a level when the user asked for it.")


# --------------------------------------------------------------------------- tools
def tool(name, title, description, props=None, required=(), read=False, destructive=False):
    return {"name": name, "title": title, "description": description,
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required),
                            "additionalProperties": False},
            "annotations": {"title": title, "readOnlyHint": read, "destructiveHint": destructive, "openWorldHint": False}}


def _str(d, **kw):
    return {"type": "string", "description": d, **kw}


def _num(d, **kw):
    return {"type": "number", "description": d, **kw}


X = _num("Metres east of the map's centre")
Z = _num("Metres south of the map's centre")
TOOLS = [
    tool("get_guide", "Read the guide",
         "How levels, objects and stories work here, with every field, limit and available model. Read 'start' first, "
         "then 'objects' or 'stories' before writing one.",
         {"topic": _str("Which part", enum=["start", "objects", "stories"])}, ["topic"], read=True),
    tool("list_levels", "List levels", "All saved levels, and which one is open in the editor.", read=True),
    tool("get_level", "Read the open level",
         "The level open in the editor, including unsaved changes. 'summary' lists what is in it; 'objects' and "
         "'stories' give full details.",
         {"part": _str("What to return", enum=["summary", "objects", "stories"]),
          "ids": {"type": "array", "items": {"type": "string"}, "description": "Only these objects or stories"}},
         ["part"], read=True),
    tool("create_level", "Create a level",
         "Start a new, empty level and open it. It exists only in the user's tab until it is saved.",
         {"name": _str("Name shown to players", maxLength=60),
          "description": _str("What the level is about", maxLength=500),
          "discard_unsaved": {"type": "boolean", "description": "Throw away unsaved changes in the level open now. Ask the user first"}},
         ["name"]),
    tool("open_level", "Open a level", "Open a saved level in the editor.",
         {"level": _str("Level id from list_levels"),
          "discard_unsaved": {"type": "boolean", "description": "Throw away unsaved changes in the level open now. Ask the user first"}},
         ["level"]),
    tool("update_level", "Change level settings", "Change the open level's name, description, starting time or weather.",
         {"name": _str("Name shown to players", maxLength=60), "description": _str("What the level is about", maxLength=500),
          "time": _num("Starting hour, for example 17.5 for half past five in the afternoon", minimum=0, maximum=24),
          "weather": _str("Starting weather", enum=["clear", "cloudy", "mist", "rain"])}),
    tool("put_objects", "Place or change objects",
         "Add objects to the open level, or change them: an object with an existing id is updated, and fields you leave "
         "out stay as they are. See get_guide 'objects' for types and fields.",
         {"objects": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"type": "object"}}}, ["objects"]),
    tool("remove_objects", "Remove objects", "Remove objects from the open level.",
         {"ids": {"type": "array", "minItems": 1, "items": {"type": "string"}}}, ["ids"], destructive=True),
    tool("write_story", "Write a story",
         "Add a story to the open level, or replace the one with the same id. Give the whole story. Players start it by "
         "walking into its zone and accepting the offer. See get_guide 'stories' for the format.",
         {"story": {"type": "object"}}, ["story"]),
    tool("delete_story", "Delete a story", "Remove a story from the open level.",
         {"id": _str("Story id")}, ["id"], destructive=True),
    tool("check_level", "Check the level",
         "Everything that would not work in the open level: unfinished stories, people who can't reach a place, objects "
         "inside buildings, and fields the server would refuse.", read=True),
    tool("find_place", "Find a place", "Find named places and streets in Buea and their coordinates.",
         {"query": _str("Part of a name, such as 'Molyko' or 'market'. Empty lists what is nearest to x, z"), "x": X, "z": Z},
         ["query"], read=True),
    tool("look_around", "Describe a spot",
         "What is around a point: the nearest place and streets, buildings, level objects, characters, and free spots "
         "where people can stand off the road.",
         {"x": X, "z": Z, "radius": _num("Metres", minimum=5, maximum=150)}, ["x", "z"], read=True),
    tool("screenshot", "Take a picture",
         "Move the editor's camera to look at a point and return the picture. The user's view moves too.",
         {"x": X, "z": Z,
          "distance": _num("How far away the camera is, in metres (default 25)", minimum=2, maximum=1000),
          "direction": _num("Compass direction the camera looks towards: 0 north, 90 east (default 0)", minimum=0, maximum=360),
          "pitch": _num("Degrees down from level: 90 is straight down (default 25)", minimum=0, maximum=90)},
         ["x", "z"], read=True),
    tool("undo", "Undo", "Undo the last change to objects or stories in the editor, whoever made it."),
    tool("save_level", "Save the level",
         "Save the open level to the site, where every player gets it. Works only if the user allowed it in the editor's "
         "Connect Claude window and has entered the studio password.",
         {"overwrite": {"type": "boolean", "description": "Save even though someone else saved a newer version. Ask the user first"}},
         destructive=True),
    tool("delete_level", "Delete a saved level",
         "Delete a level from the site for good. This can't be undone. Only when the user asked for this level by name.",
         {"level": _str("Level id"), "name": _str("The level's exact name, as confirmation")}, ["level", "name"],
         destructive=True),
]
TOOL_NAMES = {t["name"] for t in TOOLS}


# --------------------------------------------------------------------------- passing calls to the tab
class Refused(Exception):
    """A call that can't be done, in words for Claude."""


class Relay:
    def __init__(self):
        self.cond = threading.Condition()
        self.tabs: dict[str, dict] = {}
        self.polls = 0
        self.waiting = 0

    def _online(self, tab) -> bool:
        return tab is not None and (tab["polling"] or time.monotonic() - tab["seen"] < GRACE_S
                                    or any(c["taken"] and c["answer"] is None for c in tab["calls"].values()))

    def _prune(self):
        old = time.monotonic() - FORGET_S
        for key in [k for k, t in self.tabs.items() if t["seen"] < old and not t["polling"] and not t["calls"]]:
            del self.tabs[key]

    def next(self, key: str, tab_id: str, takeover: bool, wait: bool = True) -> dict:
        """The tab asks for its next call, and waits a while for one. Its first request doesn't wait: it only connects."""
        with self.cond:
            tab = self.tabs.get(key)
            if tab is None:
                self._prune()
                if len(self.tabs) >= MAX_TABS:
                    return {"call": None, "retry": 15}
                tab = self.tabs[key] = {"id": tab_id, "seen": 0.0, "polling": 0, "turn": 0, "calls": {}}
            if tab["id"] != tab_id:
                if not takeover and self._online(tab):
                    return {"call": None, "taken": True}        # another tab of this browser is connected
                tab["id"] = tab_id
                self.cond.notify_all()
            tab["seen"] = time.monotonic()
            tab["turn"] = turn = tab["turn"] + 1                # an older poll must not take a call nobody will read
            self.cond.notify_all()                              # a call may be waiting for the tab to come back
            full = self.polls >= MAX_POLLS
            until = time.monotonic() + (POLL_S if wait and not full else 0)
            self.polls += 1
            tab["polling"] += 1
            try:
                while True:
                    if tab["id"] != tab_id:
                        return {"call": None, "taken": True}
                    if tab["turn"] != turn:
                        return {"call": None}
                    for c in tab["calls"].values():
                        if not c["taken"]:
                            c["taken"] = True
                            return {"call": {"id": c["id"], "tool": c["tool"], "args": c["args"]}}
                    left = until - time.monotonic()
                    if left <= 0:
                        return {"call": None, **({"retry": 3} if full else {})}
                    self.cond.wait(left)
            finally:
                self.polls -= 1
                tab["polling"] -= 1
                if tab["id"] == tab_id and tab["turn"] == turn:
                    tab["seen"] = time.monotonic()

    def leave(self, key: str, tab_id: str) -> None:
        """The tab closed or was disconnected: end its poll, so no call is handed to it."""
        with self.cond:
            tab = self.tabs.get(key)
            if tab and tab["id"] == tab_id:
                tab["turn"] += 1
                tab["seen"] = float("-inf")
                self.cond.notify_all()

    def answer(self, key: str, call_id: str, content: list, is_error: bool) -> bool:
        with self.cond:
            tab = self.tabs.get(key)
            call = tab and tab["calls"].get(call_id)
            if not call or call["answer"] is not None:
                return False
            tab["seen"] = time.monotonic()
            call["answer"] = {"content": content, "isError": is_error}
            self.cond.notify_all()
            return True

    def call(self, key: str, name: str, args: dict) -> dict:
        """Claude calls a tool: hand it to the tab and wait for the answer."""
        with self.cond:
            if self.waiting >= MAX_WAITING:
                raise Refused("The server is busy. Try again in a few seconds.")
            self.waiting += 1
            try:
                self._wait(lambda: self._online(self.tabs.get(key)), FIND_S)
                tab = self.tabs.get(key)
                if not self._online(tab):
                    raise Refused("The level editor is not connected. Ask the user to open the level editor in the browser "
                                  "where they connected Claude, and to check that Connect Claude is on. If they made a new key "
                                  "since, they must connect Claude again.")
                if len(tab["calls"]) >= MAX_CALLS:
                    raise Refused("Too many calls at once. Wait for the earlier ones.")
                call = {"id": uuid.uuid4().hex, "tool": name, "args": args, "taken": False, "answer": None}
                tab["calls"][call["id"]] = call
                self.cond.notify_all()
                try:
                    self._wait(lambda: call["answer"] is not None, CALL_S)
                finally:
                    del tab["calls"][call["id"]]
                if call["answer"] is None:
                    raise Refused("The editor did not answer in time. "
                                  + ("The change may still have been made, so read the level before trying again."
                                     if call["taken"] else "Ask the user to bring the editor's tab to the front."))
                return call["answer"]
            finally:
                self.waiting -= 1

    def _wait(self, ready, seconds: float) -> None:
        until = time.monotonic() + seconds
        while not ready() and (left := until - time.monotonic()) > 0:
            self.cond.wait(min(left, 1))


relay = Relay()


# --------------------------------------------------------------------------- web addresses
def bearer() -> str:
    kind, _, value = request.headers.get("Authorization", "").partition(" ")
    return value.strip() if kind.lower() == "bearer" else ""


def tab_key() -> str | None:
    """The key that belongs to the secret a browser sent."""
    secret = bearer()
    return "bwe_" + hashlib.sha256(secret.encode()).hexdigest() if SECRET_RE.match(secret) else None


def body_object():
    if (request.content_length or 0) > MAX_BODY:
        return None
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def header_name(v: str | None) -> str | None:
    """Mcp-Name, which clients may send as =?base64?...?="""
    if v and v.startswith("=?base64?") and v.endswith("?="):
        try:
            return base64.b64decode(v[9:-2], validate=True).decode()
        except (binascii.Error, UnicodeDecodeError):
            return None
    return v


def clean_content(items) -> list | None:
    """The tab's answer: text and pictures only."""
    if not isinstance(items, list) or not 1 <= len(items) <= 10:
        return None
    out = []
    for c in items:
        if not isinstance(c, dict):
            return None
        if c.get("type") == "text" and isinstance(c.get("text"), str):
            out.append({"type": "text", "text": c["text"]})
        elif c.get("type") == "image" and isinstance(c.get("data"), str) and c.get("mimeType") in ("image/jpeg", "image/png"):
            out.append({"type": "image", "data": c["data"], "mimeType": c["mimeType"]})
        else:
            return None
    return out


def register(app, allowed_origins, sign_in) -> None:
    """sign_in(): the WWW-Authenticate header that tells Claude where people sign in."""
    @app.post("/api/agent/next")
    def agent_next():
        key, body = tab_key(), body_object()
        if not key or body is None or not re.match(r"^[a-z0-9]{8,32}$", str(body.get("tab"))):
            return jsonify({"error": "Bad connection key."}), 400
        if body.get("leave") is True:
            relay.leave(key, body["tab"])
            return jsonify({"call": None})
        return jsonify(relay.next(key, body["tab"], body.get("takeover") is True, body.get("hello") is not True))

    @app.post("/api/agent/result")
    def agent_result():
        key, body = tab_key(), body_object()
        content = clean_content(body.get("content")) if body else None
        if not key or content is None:
            return jsonify({"error": "Bad answer."}), 400
        return jsonify({"ok": relay.answer(key, str(body.get("id")), content, body.get("isError") is True)})

    @app.get("/api/mcp")
    @app.delete("/api/mcp")
    def mcp_no_stream():
        return jsonify({"error": "This address is for Claude. Add it there as a custom connector."}), 405, {"Allow": "POST"}

    @app.post("/api/mcp")
    def mcp():
        def fail(code, message, status=200, data=None, rid=None):
            return jsonify({"jsonrpc": "2.0", "id": rid,
                            "error": {"code": code, "message": message, **({"data": data} if data else {})}}), status

        origin = request.headers.get("Origin")
        if origin and origin not in allowed_origins and origin not in CLAUDE_ORIGINS:   # another site, in somebody's browser
            return fail(-32600, "This address is not for web pages.", 403)
        key = bearer()
        if not KEY_RE.match(key):
            return *fail(-32600, "Not connected. Use Connect Claude in the level editor.", 401), {"WWW-Authenticate": sign_in()}
        msg = body_object()
        if msg is None or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return fail(-32600, "Expected one JSON-RPC message.", 400)
        method, rid = msg["method"], msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if rid is None:
            return "", 202                                      # a notification: nothing to do

        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        wanted = meta.get("io.modelcontextprotocol/protocolVersion")
        modern = wanted is not None
        if modern:
            if wanted != MODERN:
                return fail(-32022, "Unsupported protocol version", 400,
                            {"supported": [MODERN, *LEGACY], "requested": wanted}, rid)
            sent = {"MCP-Protocol-Version": (request.headers.get("MCP-Protocol-Version"), wanted),
                    "Mcp-Method": (request.headers.get("Mcp-Method"), method)}
            if method == "tools/call":
                sent["Mcp-Name"] = (header_name(request.headers.get("Mcp-Name")), params.get("name"))
            for name, (got, want) in sent.items():
                if got != want:
                    return fail(-32020, f"Header mismatch: {name} is missing or does not match the body", 400, None, rid)

        def ok(result, cache=False):
            if modern:
                result = {"resultType": "complete", **result, "_meta": {"io.modelcontextprotocol/serverInfo": SERVER}}
                if cache:
                    result |= {"ttlMs": 300_000, "cacheScope": "public"}
            return jsonify({"jsonrpc": "2.0", "id": rid, "result": result})

        if method == "initialize" and not modern:
            v = params.get("protocolVersion")
            return ok({"protocolVersion": v if v in LEGACY else LEGACY[0], "capabilities": {"tools": {}},
                       "serverInfo": SERVER, "instructions": INSTRUCTIONS})
        if method == "server/discover":
            return ok({"supportedVersions": [MODERN, *LEGACY], "capabilities": {"tools": {}},
                       "instructions": INSTRUCTIONS}, cache=True)
        if method == "ping" and not modern:
            return ok({})
        if method == "tools/list":
            return ok({"tools": TOOLS}, cache=True)
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in TOOL_NAMES or not isinstance(args, dict):
                return fail(-32602, f"Unknown tool: {name}", 200, None, rid)
            try:
                return ok(relay.call(key, name, args))
            except Refused as e:
                return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
        return fail(-32601, "Method not found", 404 if modern else 200, None, rid)
