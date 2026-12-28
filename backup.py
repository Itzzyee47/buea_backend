"""Copies of everything the studio stores: a zip the admin can download, and one a night to a private bucket.

The nightly copy goes to any S3-compatible storage, such as Cloudflare R2, once the four BACKUP_* settings are there.
It is named after the day of the month, so there are never more than 31. The bucket must be PRIVATE: the copy holds people's
email addresses. To restore: stop the service, unzip into STUDIO_DATA, start it. People then sign in again, because
sessions are left out of the copy.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import store

ENDPOINT, BUCKET, KEY_ID, SECRET = (os.environ.get(f"BACKUP_{k}", "").strip() for k in ("ENDPOINT", "BUCKET", "KEY_ID", "SECRET"))
REGION = os.environ.get("BACKUP_REGION", "auto").strip()
CONFIGURED = bool(ENDPOINT and BUCKET and KEY_ID and SECRET)
FOLDERS = ("custom_assets", "levels", "places")
NIGHT = 2       # not before this hour (UTC)


def make_zip(data: Path, lock, out: Path) -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with lock:                                              # the lists and the database must be of the same moment
            for f in (f for d in FOLDERS for f in (data / d).rglob("*.json")):
                dst = tmp / f.relative_to(data)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst)
            with store.db() as c:
                c.execute("VACUUM INTO ?", (str(tmp / "studio.db"),))
        c = sqlite3.connect(tmp / "studio.db")
        c.execute("DELETE FROM sessions")
        c.commit()
        c.execute("VACUUM")
        c.close()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(tmp.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(tmp))
            for f in sorted((data / "custom_assets" / "models").glob("*.glb")):   # models never change once written
                try:
                    z.write(f, f.relative_to(data), zipfile.ZIP_STORED)
                except FileNotFoundError:
                    pass                                        # left the bin meanwhile


def signed_headers(method: str, url: str, when: datetime) -> dict:
    """AWS Signature Version 4, for one request without a query."""
    u = urlsplit(url)
    stamp, day = when.strftime("%Y%m%dT%H%M%SZ"), when.strftime("%Y%m%d")
    headers = {"host": u.netloc, "x-amz-content-sha256": "UNSIGNED-PAYLOAD", "x-amz-date": stamp}
    names = ";".join(headers)
    canonical = "\n".join([method, u.path, "", *(f"{k}:{v}" for k, v in headers.items()), "", names, "UNSIGNED-PAYLOAD"])
    scope = f"{day}/{REGION}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = f"AWS4{SECRET}".encode()
    for part in (day, REGION, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={KEY_ID}/{scope}, SignedHeaders={names}, Signature={signature}"
    return headers


def upload(path: Path, name: str) -> None:
    url = f"{ENDPOINT.rstrip('/')}/{quote(BUCKET)}/{quote(name)}"
    u = urlsplit(url)
    kind = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = kind(u.netloc, timeout=120)
    try:
        with open(path, "rb") as f:
            conn.request("PUT", u.path, body=f, headers={**signed_headers("PUT", url, datetime.now(timezone.utc)),
                                                         "content-length": str(path.stat().st_size)})
            r = conn.getresponse()
            if r.status != 200:
                raise OSError(f"the storage answered {r.status}: {r.read(300).decode(errors='replace')}")
    finally:
        conn.close()


def nightly(data: Path, lock) -> None:
    """Makes and sends today's copy, unless it is done or it is too early."""
    t = datetime.now(timezone.utc)
    today = t.date().isoformat()
    with store.db() as c:
        last = store.get_meta(c, "backup") or {}
    if not CONFIGURED or t.hour < NIGHT or last.get("ok") == today:
        return
    result = {**last, "tried": store.now(), "error": None}
    try:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "backup.zip"
            make_zip(data, lock, out)
            upload(out, f"buea-day-{t.day:02d}.zip")
            result.update(ok=today, bytes=out.stat().st_size)
    except Exception as e:                                      # tried again in an hour; the Account page shows it
        result["error"] = str(e)[:300]
        print(f"Backup failed: {e}", flush=True)
    with store.db() as c:
        store.set_meta(c, "backup", result)


def start(data: Path, lock, empty_bin) -> None:
    def run():
        while True:
            time.sleep(60)
            for job in (empty_bin, lambda: nightly(data, lock)):
                try:
                    job()
                except Exception as e:
                    print(f"Hourly job failed: {e}", flush=True)
            time.sleep(3540)
    threading.Thread(target=run, daemon=True, name="hourly").start()
