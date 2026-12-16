#!/usr/bin/env python3
"""Spark Swapper — a calm, one-click model switcher for the DGX Spark.

HTTPS on :8999 with a self-signed cert. Multi-user: the first visitor creates
the admin login (one time only); admin can add/remove other users and reset
their passwords. Every user can see the running model, swap it, and grab
connection credentials. Standard library only, so it runs on the stock
Ubuntu python3 with nothing to install.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import signal
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import crashlog  # noqa: E402
import engine  # noqa: E402
import hardware  # noqa: E402
import hfmodels  # noqa: E402
import media  # noqa: E402
import tokens as tokens_mod  # noqa: E402
import storage  # noqa: E402
import winplat  # noqa: E402
from engine import Engine, NotInstalled  # noqa: E402
from installer import Installer  # noqa: E402
from updater import Updater  # noqa: E402

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
# The page's files go out with these types, not the system's guesses: Windows takes them from the registry, where
# another program can have set .js to text/plain, and with "nosniff" the browser then refuses the script (a blank page).
STATIC_TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
                ".png": "image/png", ".ico": "image/x-icon", ".webmanifest": "application/manifest+json",
                ".json": "application/json", ".woff2": "font/woff2", ".txt": "text/plain"}
# The Windows edition (Strix Halo PCs) keeps everything in the user's own %LOCALAPPDATA%\Spark Swapper, installed per
# user by the MSI with nothing to run as administrator; the Linux one in /etc and /var/lib, as a root service.
WINDOWS = winplat.IS_WINDOWS
if WINDOWS:
    CONF_DIR = Path(os.environ.get("SWAPPER_CONF") or winplat.app_home() / "config")
    STATE_DIR = Path(os.environ.get("SWAPPER_STATE") or winplat.app_home() / "state")
else:
    CONF_DIR = Path(os.environ.get("SWAPPER_CONF", "/etc/spark-swapper"))
    STATE_DIR = Path(os.environ.get("SWAPPER_STATE", "/var/lib/spark-swapper"))
PORT = int(os.environ.get("SWAPPER_PORT", "8999"))
BIND = os.environ.get("SWAPPER_BIND", "127.0.0.1" if WINDOWS else "0.0.0.0")
DEMO = os.environ.get("SWAPPER_DEMO", "") == "1"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
# On Windows the page is this PC's own, on the loopback address: plain HTTP, with no certificate to trust (nothing
# leaves the PC). Bound to the network it needs tls.crt and tls.key in the config folder, as on Linux.
PLAIN_HTTP = WINDOWS and BIND in LOOPBACK
SESSION_DAYS = 30

CERT = CONF_DIR / "tls.crt"
KEY = CONF_DIR / "tls.key"

VERSION = engine.app_version()

# In-memory (demo) or on-disk auth database: {username: {salt, hash, role, created}}
_users: dict[str, dict] | None = None
_users_lock = threading.RLock()   # reentrant: mutators hold it, then _load_users() re-acquires
_auth_lock = threading.Lock()


# ─────────────────────────────── auth (multi-user) ────────────────────────

def _secret() -> bytes:
    if not SECRET_FILE.exists():
        SECRET_FILE.write_bytes(secrets.token_bytes(32))
        SECRET_FILE.chmod(0o600)
    return SECRET_FILE.read_bytes()


SECRET_FILE = CONF_DIR / "secret.key"
AUTH_FILE = CONF_DIR / "users.json"
TOKENS = tokens_mod.TokenStore(CONF_DIR / "tokens.json", persist=not DEMO)

# Routes an app token may not use: it acts as its user for everything else. An admin's app connection may add a
# model from Hugging Face (/api/hf/inspect, /api/hf/add) — Vision Server's Models page does — but never with extra
# launch arguments or remote code (TOKEN_UNSAFE_HF), and it can't set the Hugging Face token.
TOKEN_FORBIDDEN = ("/api/users", "/api/tokens", "/api/updates", "/api/password", "/api/setup",
                   "/api/hf/token", "/api/models/delete", "/api/storage", "/api/ngc/token", "/api/voice/remove",
                   "/api/media/install", "/api/media/remove", "/api/diagnostics")
# POST /api/media/generate may carry a picture to start a video from (a data URL): read after sign-in, up to this
MEDIA_BODY_MAX = 32 * 1024 * 1024
_MEDIA_JOB = re.compile(r"/api/media/jobs/([0-9a-f]{12})(/content)?")
NGC_KEY = re.compile(r"[A-Za-z0-9_\-=+/.:]{20,400}")
# a crash log kept in state_dir/exports: only these names are ever served (from crashlog.list_exports), never a path
_EXPORT_NAME = re.compile(r"spark-swapper-crashlog-[A-Za-z0-9.-]+-\d{8}T\d{6}Z\.tar\.gz")
_export_lock = threading.Lock()     # one bundle at a time: each runs journalctl and docker for tens of seconds
TOKEN_UNSAFE_HF = ("extra_args", "trust_remote_code")


def _hash(password: str, salt: bytes) -> str:
    try:
        return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1,
                              maxmem=64 * 1024 * 1024, dklen=32).hex()
    except (AttributeError, ValueError):
        # Some libressl/OpenSSL builds lack scrypt; PBKDF2-HMAC-SHA256 is a
        # solid fallback. (The two are never mixed for one password.)
        return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000, dklen=32).hex()


def _load_users() -> dict:
    global _users
    with _users_lock:
        if _users is not None:
            return _users
        if DEMO:
            salt = secrets.token_bytes(16)
            _users = {"admin": {"salt": salt.hex(), "hash": _hash("admin", salt),
                                "role": "admin", "created": time.time()}}
            return _users
        try:
            _users = json.loads(AUTH_FILE.read_text())
        except (OSError, ValueError):
            _users = {}
        return _users


def _save_users():
    if DEMO:
        return
    tmp = AUTH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_users))
    tmp.chmod(0o600)
    tmp.replace(AUTH_FILE)


def any_user() -> bool:
    return bool(_load_users())


def get_user(username: str) -> dict | None:
    return _load_users().get(username)


def user_role(username: str) -> str:
    u = get_user(username)
    return u["role"] if u else ""


def add_user(username: str, password: str, role: str = "user") -> None:
    salt = secrets.token_bytes(16)
    with _users_lock:
        _load_users()[username] = {"salt": salt.hex(), "hash": _hash(password, salt),
                                   "role": role, "created": time.time()}
        _save_users()


def remove_user(username: str) -> None:
    with _users_lock:
        _load_users().pop(username, None)
        _save_users()
    TOKENS.revoke_user(username)


def set_password(username: str, password: str) -> None:
    salt = secrets.token_bytes(16)
    with _users_lock:
        u = _load_users().get(username)
        if not u:
            return
        u["salt"] = salt.hex()
        u["hash"] = _hash(password, salt)
        u["epoch"] = u.get("epoch", 1) + 1
        _save_users()


def check_password(username: str, password: str) -> bool:
    u = _load_users().get(username)
    if not u:
        # constant-ish time: still hash to prevent user-enumeration timing
        _hash(password, b"0" * 16)
        return False
    return hmac.compare_digest(_hash(password, bytes.fromhex(u["salt"])), u["hash"])


def note_login(username: str) -> None:
    """When `username` last signed in to the page (shown on the Users tab)."""
    with _users_lock:
        u = _load_users().get(username)
        if u:
            u["last_login"] = time.time()
            _save_users()


def list_users() -> list[dict]:
    out = []
    for name, u in _load_users().items():
        out.append({"username": name, "role": u.get("role", "user"),
                    "created": u.get("created", 0), "last_login": u.get("last_login")})
    out.sort(key=lambda x: (x["role"] != "admin", x["username"]))
    return out


def make_session(username: str) -> str:
    u = _load_users().get(username) or {}
    exp = int(time.time()) + SESSION_DAYS * 86400
    payload = f"{username}|{u.get('role', 'user')}|{u.get('epoch', 1)}|{exp}"
    sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode()).decode()


def read_session(cookie: str | None) -> dict | None:
    """Return {username, role} or None."""
    if not cookie:
        return None
    try:
        raw = base64.urlsafe_b64decode(cookie.encode()).decode()
        username, role, epoch, exp, sig = raw.rsplit("|", 4)
    except (ValueError, UnicodeDecodeError):
        return None
    payload = f"{username}|{role}|{epoch}|{exp}"
    good = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, good):
        return None
    if int(exp) < time.time():
        return None
    u = get_user(username)
    if not u:
        return None
    if str(u.get("epoch", 1)) != epoch:
        return None
    return {"username": username, "role": u.get("role", "user")}


class Throttle:
    """Slow down password guessing: after 5 misses from an address, lock it
    out for a doubling interval (30s, 60s, 120s … capped at 1h)."""

    def __init__(self):
        self.fails: dict[str, tuple[int, float]] = {}
        self.lock = threading.Lock()

    def wait_for(self, ip: str) -> int:
        with self.lock:
            n, until = self.fails.get(ip, (0, 0))
            return max(0, int(until - time.time()))

    def fail(self, ip: str):
        with self.lock:
            n, _ = self.fails.get(ip, (0, 0))
            n += 1
            until = time.time() + min(3600, 30 * 2 ** (n - 5)) if n >= 5 else 0
            self.fails[ip] = (n, until)

    def ok(self, ip: str):
        with self.lock:
            self.fails.pop(ip, None)


throttle = Throttle()
setup_lock = threading.Lock()


# ─────────────────────────────── http ────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = f"SparkSwapper/{VERSION}"
    timeout = 30
    sys_version = ""
    engine: Engine
    installer: Installer
    updater: Updater

    def log_message(self, fmt, *args):  # quieter journal
        if not self.path.startswith("/api/status"):
            sys.stderr.write(f"{self.client_address[0]} {fmt % args}\n")

    # ── plumbing ──
    def _headers(self, code: int, ctype: str, length: int, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                         "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _json(self, code: int, obj, extra: dict | None = None):
        body = json.dumps(obj).encode()
        self._headers(code, "application/json", len(body), extra)
        self.wfile.write(body)

    def _cookie(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "swapper_session":
                return v
        return None

    def _bearer(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip()
        return None

    def _user(self) -> dict | None:
        """{username, role, via} from the session cookie or an app token."""
        token = self._bearer()
        if token:
            t = TOKENS.verify(token)
            if not t:
                return None
            u = get_user(t["user"])
            if not u:
                return None
            return {"username": t["user"], "role": u.get("role", "user"), "via": "token", "token_id": t["id"]}
        s = read_session(self._cookie())
        return {**s, "via": "cookie"} if s else None

    def _token_blocked(self, user: dict, path: str) -> bool:
        return user.get("via") == "token" and path.startswith(TOKEN_FORBIDDEN)

    def _host(self) -> str | None:
        return self.headers.get("Host")

    def _length(self) -> int | None:
        """Content-Length as a whole number of bytes, or None when it isn't one ("-1", "abc").

        rfile.read(-1) would wait for the client to hang up, so a length that isn't a plain
        count is never read: the request gets an empty body (or a 400 where it carries one)."""
        raw = (self.headers.get("Content-Length") or "0").strip()
        return int(raw) if raw.isascii() and raw.isdigit() else None

    def _body(self, limit: int = 64 * 1024) -> dict:
        n = self._length()
        if n is None or n > limit:
            return {}
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def _same_origin(self) -> bool:
        # Every state change is a JSON POST carrying our custom header, which a
        # cross-site form cannot send; the cookie is also SameSite=Strict.
        if self.headers.get("X-Swapper") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != (self.headers.get("Host") or ""):
            return False
        return True

    # "Secure" cookies are for HTTPS; the Windows edition's page is plain HTTP on the loopback address
    _SECURE = "" if PLAIN_HTTP else " Secure;"

    def _set_session(self, username: str) -> dict:
        tok = make_session(username)
        return {"Set-Cookie": f"swapper_session={tok}; Path=/; HttpOnly;{self._SECURE} SameSite=Strict; "
                              f"Max-Age={SESSION_DAYS * 86400}"}

    def _logout_cookie(self) -> dict:
        return {"Set-Cookie": f"swapper_session=; Path=/; HttpOnly;{self._SECURE} SameSite=Strict; Max-Age=0"}

    # ── routes ──
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/cert.crt":
            # Self-signed certificate download, so users can add it to their
            # trust store (browser, macOS Keychain, Windows, or AWS EC2).
            try:
                data = CERT.read_bytes()
            except OSError:
                return self._json(404, {"error": "No certificate yet."})
            self._headers(200, "application/x-pem-file", len(data),
                          {"Content-Disposition": 'attachment; filename="spark-swapper.crt"'})
            self.wfile.write(data)
            return
        if path == "/api/session":
            u = self._user()
            return self._json(200, {
                "setup_needed": not any_user(),
                "user": u["username"] if u else None,
                "role": u["role"] if u else None,
                "via": u["via"] if u else None,
                "demo": DEMO,
                "version": VERSION,
                "released": self.updater.released,    # the day VERSION came out, "2026-12-08"; None if it isn't a date
                "edition": "windows" if WINDOWS else "linux",
                "platform": self.engine.platform,
                "platform_label": self.engine.platform_label,
                "platform_short": self.engine.platform_short,
                "hostname": self.engine.hostname(),
            })
        user = self._user()
        if not user:
            if self._bearer():
                return self._json(401, {"error": "This app connection is no longer valid (it was revoked, or the "
                                                 "Swapper was reset). Create a new connection code."})
            return self._json(401, {"error": "Please sign in."})
        if self._token_blocked(user, path):
            return self._json(403, {"error": "Not available to app connections."})
        is_admin = user["role"] == "admin"
        if path == "/api/status":
            st = self.engine.status()
            job = self.engine.job
            ijob = self.installer.job
            self.installer.storage.touch()
            upd = self.updater.info() if is_admin else None
            return self._json(200, {
                **st,
                "job": job.to_dict() if job else None,
                "install_job": ijob.to_dict() if ijob and (ijob.state == "running" or
                                                            time.time() - (ijob.finished or 0) < 600) else None,
                "update": {"available": upd["available"], "latest": upd["latest"],
                           "auto_install": upd["auto_install"]} if upd else None,
                "pictures": self.engine.pictures_status(),
                "voice": self.voice_contract(),
                "media": self.media_contract(),
            })
        if path == "/api/pictures":
            # the checks, the service's own log and what changed lately
            return self._json(200, self.engine.pictures_status(log=True))
        if path == "/api/voice":
            return self._json(200, self.engine.voice.status())
        if path == "/api/media":
            return self._json(200, media.overview(self.engine))
        if path.startswith("/api/media/jobs/"):
            return self._media_job(path)
        if path == "/api/memory":
            # the Memory tab: the map, the containers, the processes, an hour of points after ?since= and the events
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if (q.get("boot") or [""])[0] == "prev":
                # the boot before this one, from the ring on disk: its last hour, up to the end
                return self._json(200, crashlog.previous_boot_memory(self.engine))
            try:
                since = float((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0.0
            report = self.engine.memwatch.start().report(since)
            crash = self.engine.crash_status()
            return self._json(200, {**report, "last_crash": crash["last_crash"], "guard_stop": crash["guard_stop"],
                                    "critical": crash["critical"],
                                    "previous_boot": bool(self.engine.crashlog.boots._verdict_for or
                                                          self.engine.last_crash or DEMO)})
        if path == "/api/activity":
            return self._json(200, {"lines": self.engine.activity_tail(200)})
        if path.startswith("/api/diagnostics"):
            # Settings ▸ Diagnostics: an admin signed in to the page (app tokens are refused above, TOKEN_FORBIDDEN)
            if not is_admin or user.get("via") != "cookie":
                return self._json(403, {"error": "Admin only."})
            if path == "/api/diagnostics":
                return self._json(200, crashlog.diagnostics(self.engine))
            if path == "/api/diagnostics/export":
                return self._export(user["username"])
            return self._json(404, {"error": "not found"})
        if path == "/api/credentials":
            return self._json(200, self.engine.credentials(self._host()))
        if path == "/api/connect":
            return self._json(200, self.engine.connect_info(CERT, PORT, self._host()))
        if path == "/api/connect/test":
            return self._json(200, self.engine_front_test())
        if path == "/api/provisioning":
            return self._json(200, self.installer.report())
        if path == "/api/provisioning/job":
            job = self.installer.job
            return self._json(200, {"job": job.to_dict() if job else None})
        if path == "/api/storage":
            query = urllib.parse.parse_qs(self.path.partition("?")[2])
            return self._json(200, {**self.installer.storage.snapshot(fresh="fresh" in query and is_admin),
                                    "busy": bool(self.installer.job and self.installer.job.state == "running")})
        if path == "/api/storage/plan":
            if not is_admin:
                return self._json(403, {"error": "Admin only."})
            key = urllib.parse.parse_qs(self.path.partition("?")[2]).get("key", [""])[0]
            try:
                return self._json(200, self.installer.storage.plan_delete(key))
            except storage.StorageError as e:
                return self._json(404, {"error": str(e)})
        if path == "/api/hf/token":
            if not is_admin:
                return self._json(403, {"error": "Admin only."})
            _, source = self.engine.hf_token_source()
            return self._json(200, {"set": bool(source), "source": source})
        if path == "/api/ngc/token":
            if not is_admin:
                return self._json(403, {"error": "Admin only."})
            _, source = self.engine.ngc_key_source()
            return self._json(200, {"set": bool(source), "source": source})
        if path == "/api/tokens":
            return self._json(200, {"tokens": TOKENS.list(None if is_admin else user["username"])})
        if path == "/api/updates":
            if not is_admin:
                return self._json(403, {"error": "Admin only."})
            return self._json(200, self.updater.info())
        if path == "/api/users":
            if is_admin:
                return self._json(200, {"users": list_users()})
            return self._json(403, {"error": "Admin only."})
        return self._json(404, {"error": "not found"})

    def voice_contract(self) -> dict | None:
        """The "voice" block of /api/status, which Vision Server follows. A problem here never breaks the status."""
        try:
            return self.engine.voice.for_vision()
        except Exception as e:  # noqa: BLE001
            print(f"voice status failed: {type(e).__name__}: {e}", file=sys.stderr)
            return None

    def media_contract(self) -> dict:
        """The "media" block of /api/status: the picture ("image") and video ("video") servers Vision Server can use,
        each None when there's none. A problem here never breaks the status."""
        out = {}
        for section in media.SECTIONS:
            try:
                out[media.ROLE[section]] = getattr(self.engine, section).for_vision()
            except Exception as e:  # noqa: BLE001
                print(f"{section} status failed: {type(e).__name__}: {e}", file=sys.stderr)
                out[media.ROLE[section]] = None
        return out

    def _media_section(self, body: dict):
        """The Images, Video or Music tab a POST names ({"section": "images"|"videos"|"music"}), or None."""
        section = body.get("section")
        return getattr(self.engine, section) if section in media.SECTIONS else None

    def _media_error(self, e: Exception):
        """A refused or failed picture/video request, with what the page needs to offer a way out."""
        if isinstance(e, media.MediaError):
            out = {"error": str(e), "reason": e.reason}
            if e.instead:
                out["instead"] = True
            if e.license:
                out["license"] = e.license
            if e.offload:
                out["offload"] = e.offload
            return self._json(400 if e.reason == "license" else 502 if e.reason == "upstream" else 409, out)
        if isinstance(e, ValueError):
            return self._json(400, {"error": str(e)})
        return self._json(409, {"error": str(e)})

    def _media_job(self, path: str):
        """GET /api/media/jobs/<id> (a video being made) and …/content (the finished video, from this origin)."""
        m = _MEDIA_JOB.fullmatch(path)
        if not m:
            return self._json(404, {"error": "not found"})
        jid = m.group(1)
        tabs = [self.engine.videos, self.engine.music, self.engine.threed]
        if not m.group(2):
            job = next((j for j in (t.video_job(jid) for t in tabs) if j), None)
            return self._json(200, job) if job else self._json(404, {"error": "No such video or song."})
        got = next((g for g in (t.job_content(jid) for t in tabs) if g), None)
        if not got:
            return self._json(404, {"error": "That video isn't done (or is gone)."})
        f, mime = got
        try:
            size = f.stat().st_size
            fh = open(f, "rb")
        except OSError:
            return self._json(404, {"error": "That video is gone."})
        with fh:
            self._headers(200, mime, size,
                          {"Content-Disposition": f'inline; filename="{"song" if mime.startswith("audio/") else "model" if mime.startswith("model/") else "video"}-{jid}{f.suffix}"'})
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _export(self, who: str):
        """GET /api/diagnostics/export?hours=6 builds a crash log into state_dir/exports and sends it; ?name= sends
        one kept there (a name crashlog.list_exports gives, never a path)."""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        name = (q.get("name") or [""])[0]
        if name:
            kept = {e["name"] for e in crashlog.list_exports(self.engine.state_dir)}
            if not _EXPORT_NAME.fullmatch(name) or name not in kept:
                return self._json(404, {"error": "No such crash log."})
            f = Path(self.engine.state_dir) / "exports" / name
        else:
            try:
                hours = min(48.0, max(0.25, float((q.get("hours") or ["6"])[0])))
            except ValueError:
                return self._json(400, {"error": "hours is a number (1, 6 or 24)."})
            if not _export_lock.acquire(blocking=False):
                return self._json(409, {"error": "A crash log is being made already; try again in a minute."})
            try:
                made = crashlog.build_bundle(self.engine, hours=hours)
            except Exception as e:  # noqa: BLE001 — say why, never a half-written file
                return self._json(500, {"error": f"Couldn't make the crash log: {type(e).__name__}: {e}"})
            finally:
                _export_lock.release()
            f = Path(made["path"])
            self.engine.activity(f"{who} exported a crash log ({f.name}, the last {hours:g} h)")
        try:
            size = f.stat().st_size
            fh = open(f, "rb")
        except OSError:
            return self._json(404, {"error": "That crash log is gone."})
        with fh:
            self._headers(200, "application/gzip", size, {"Content-Disposition": f'attachment; filename="{f.name}"'})
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def engine_front_test(self) -> dict:
        """Ask the :11443 front for /v1/models with and without the key."""
        if self.engine.windows_edition:
            return self._local_api_test()
        ng = self.engine.cfg.get("nginx_port", 11443)
        url = f"https://127.0.0.1:{ng}/v1/models"
        if DEMO:
            st = self.engine.status()
            active = st["models"].get(st["active"] or "") or {}
            return {"port": ng, "with_key": 200, "without_key": 401, "enforces_key": True,
                    "models": [active["served_id"]] if active else []}
        with_key = engine.http_status(url, self.engine.key)
        without = engine.http_status(url, None)
        listing = engine.http_json(url, self.engine.key, timeout=5) or {}
        return {"port": ng, "with_key": with_key, "without_key": without,
                "models": [m.get("id") for m in listing.get("data") or []],
                "enforces_key": without == 401}

    def _local_api_test(self) -> dict:
        """The Windows edition's model API is llama-server itself on 127.0.0.1. Its model list is open to anyone
        (llama-server never asks a key for /v1/models or /health), so whether it checks the key is asked of /props."""
        port = self.engine.api_port
        base = f"http://127.0.0.1:{port}"
        if DEMO:
            st = self.engine.status()
            active = st["models"].get(st["active"] or "") or {}
            return {"port": port, "with_key": 200, "without_key": 401, "enforces_key": True, "local": True,
                    "models": [active["served_id"]] if active else []}
        with_key = engine.http_status(f"{base}/props", self.engine.key)
        without = engine.http_status(f"{base}/props", None)
        listing = engine.http_json(f"{base}/v1/models", self.engine.key, timeout=5) or {}
        return {"port": port, "with_key": with_key, "without_key": without, "local": True,
                "models": [m.get("id") for m in listing.get("data") or []],
                "enforces_key": without == 401}

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._same_origin():
            return self._json(403, {"error": "Cross-site request refused."})
        ip = self.client_address[0]
        body = self._body() if path != "/api/media/generate" else {}   # that one is read once signed in

        if path == "/api/setup":
            with setup_lock:
                if any_user():
                    return self._json(409, {"error": "The admin login already exists."})
                u = str(body.get("username", "")).strip()
                p = str(body.get("password", ""))
                if not (1 <= len(u) <= 64) or any(c in u for c in "|\n\r"):
                    return self._json(400, {"error": "Choose a username (letters, numbers, up to 64 characters)."})
                if len(p) < 8:
                    return self._json(400, {"error": "Use a password of at least 8 characters."})
                add_user(u, p, role="admin")
            return self._json(200, {"ok": True, "user": u}, self._set_session(u))

        if path == "/api/login":
            wait = throttle.wait_for(ip)
            if wait:
                return self._json(429, {"error": f"Too many attempts. Try again in {wait}s."})
            u = str(body.get("username", "")).strip()
            p = str(body.get("password", ""))
            if u and check_password(u, p):
                throttle.ok(ip)
                note_login(u)
                return self._json(200, {"ok": True, "user": u, "role": user_role(u)}, self._set_session(u))
            throttle.fail(ip)
            time.sleep(0.6)
            return self._json(401, {"error": "That username and password don't match."})

        if path == "/api/logout":
            return self._json(200, {"ok": True}, self._logout_cookie())

        user = self._user()
        if not user:
            return self._json(401, {"error": "Please sign in."})
        if self._token_blocked(user, path):
            return self._json(403, {"error": "Not available to app connections."})
        me, role = user["username"], user["role"]

        if path == "/api/swap":
            target = str(body.get("target", ""))
            try:
                job = self.engine.begin_swap(target)
            except NotInstalled as e:
                return self._json(400, {"error": str(e), "not_installed": True})
            except ValueError:
                return self._json(400, {"error": "Unknown model."})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path == "/api/pictures":
            who = f"{me} on the page" if user["via"] == "cookie" else f"{me}'s app connection"
            try:
                return self._json(200, {"ok": True, **self.engine.set_pictures(bool(body.get("enabled")), by=who)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})

        if path == "/api/voice":
            who = f"{me} on the page" if user["via"] == "cookie" else f"{me}'s app connection"
            try:
                return self._json(200, {"ok": True, **self.engine.voice.choose(str(body.get("role", "")),
                                                                                str(body.get("key", "")), by=who)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except engine.SwapFailed as e:
                return self._json(409, {"error": str(e)})

        if path == "/api/voice/install":
            # like a model's install: anyone signed in; only an admin on the page may install Docker for it
            try:
                job = self.engine.voice.begin_install(self.installer, str(body.get("key", "")),
                                                      allow_infra=role == "admin" and user.get("via") == "cookie")
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except (RuntimeError, engine.SwapFailed) as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path in ("/api/media/start", "/api/media/stop", "/api/media/instead", "/api/media/generate"):
            # the Images and Video tabs (media.py): anyone signed in, like a model switch
            if path == "/api/media/generate":
                n = self._length()
                if n is None:
                    return self._json(400, {"error": "That request's length isn't a number of bytes."})
                if n > MEDIA_BODY_MAX:
                    return self._json(413, {"error": "That's too big: a picture to start from is 24 MB at most."})
                body = self._body(MEDIA_BODY_MAX)
            tab = self._media_section(body)
            if tab is None:
                return self._json(400, {"error": "Say which tab: images, videos, music or threed."})
            who = f"{me} on the page" if user["via"] == "cookie" else f"{me}'s app connection"
            try:
                if path == "/api/media/start":
                    return self._json(200, {"ok": True, **tab.start(str(body.get("key", "")), by=who,
                                                                    make_room=bool(body.get("make_room")))})
                if path == "/api/media/stop":
                    return self._json(200, {"ok": True, **tab.stop(by=who)})
                if path == "/api/media/instead":
                    job = tab.begin_instead(str(body.get("key", "")), by=who)
                    return self._json(202, {"ok": True, "job": job.to_dict()})
                if tab.section == "images":
                    return self._json(200, {"ok": True, **tab.generate_image(body)})
                if tab.section == "music":
                    return self._json(202, {"ok": True, **tab.begin_music(body, by=who)})
                if tab.section == "threed":
                    return self._json(202, {"ok": True, **tab.begin_3d(body, by=who)})
                return self._json(202, {"ok": True, **tab.begin_video(body, by=who)})
            except (ValueError, RuntimeError, engine.SwapFailed) as e:
                return self._media_error(e)

        if path == "/api/context":
            key = str(body.get("key", ""))
            try:
                tokens = int(body.get("tokens"))
            except (TypeError, ValueError):
                return self._json(400, {"error": "Say how many tokens: 262144 (256K) or 524288 (512K)."})
            try:
                job = self.engine.begin_context(key, tokens)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            if job is None:   # saved for next time, or already serving that window
                return self._json(200, {"ok": True, "restarting": False,
                                        "context": self.engine.models[key]["context"]})
            return self._json(202, {"ok": True, "restarting": True, "job": job.to_dict()})

        if path == "/api/swap/cancel":
            who = f"{me} on the page" if user["via"] == "cookie" else f"{me}'s app connection"
            try:
                job = self.engine.cancel_job(who)
            except ValueError as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path == "/api/stop" and WINDOWS:
            # the Windows edition's "Stop it": the PC gets its GPU memory back, and the model stays stopped
            try:
                title = self.engine.stop_serving()
            except ValueError as e:
                return self._json(409, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            return self._json(200, {"ok": True, "stopped": title})

        if path == "/api/quit" and WINDOWS:
            # the Windows edition runs in the background with no window: this is how it's closed (the model it
            # serves keeps running; the Start menu starts the page again)
            if role != "admin" or user["via"] != "cookie":
                return self._json(403, {"error": "Admin only."})
            print(f"{me} quit Spark Swapper from the page.", flush=True)
            threading.Timer(0.5, lambda: os._exit(0)).start()
            return self._json(200, {"ok": True})

        if path == "/api/measure":
            who = f"{me} on the page" if user["via"] == "cookie" else f"{me}'s app connection"
            try:
                key = self.engine.begin_measure(by=who)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "measuring": key})

        if path == "/api/settings":
            # A card's build, window and switches together:
            # {key, build?: name, context?: tokens, switches?: {name: bool}}.
            key = str(body.get("key", ""))
            context = body.get("context")
            if context is not None and (isinstance(context, bool) or not isinstance(context, int)):
                return self._json(400, {"error": "context is a number of tokens."})
            build = body.get("build")
            if build is not None and not (isinstance(build, str) and 0 < len(build) <= 64):
                return self._json(400, {"error": "build is the name of one of the card's builds."})
            switches = body.get("switches")
            if switches is not None and not (isinstance(switches, dict) and len(switches) <= 16
                                             and all(isinstance(k, str) and isinstance(v, bool)
                                                     for k, v in switches.items())):
                return self._json(400, {"error": "switches maps each setting's name to true or false."})
            m = self.engine.models.get(key)
            guarded = [s.get("label", s["name"]) for s in (self.engine.switches_of(m) if m else [])
                       if s.get("admin_only") and (switches or {}).get(s["name"]) is True]
            if guarded and (role != "admin" or user.get("via") == "token"):
                # e.g. the abliterated weights: a setting that changes what the model will answer, not how fast
                return self._json(403, {"error": f"Only an admin signed in to this page can turn on "
                                                 f"{', '.join(guarded)}."})
            try:
                job = self.engine.begin_settings(key, context=context, switches=switches, build=build)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            if job is None:
                m = self.engine.models[key]
                return self._json(200, {"ok": True, "restarting": False, "context": m["context"],
                                        "switches": m.get("switches_on") or {}, "build": m.get("build")})
            return self._json(202, {"ok": True, "restarting": True, "job": job.to_dict()})

        if path in ("/api/install", "/api/models/install"):
            action = str(body.get("action", "")) if path == "/api/install" else f"model:{body.get('key', '')}"
            if path == "/api/models/install" and body.get("variant"):
                action += f"@{body.get('variant')}"   # a card's other build (checked against ACTIONS below)
            if action not in self.installer.ACTIONS:
                return self._json(400, {"error": "Unknown action."})
            # Infrastructure installs change the host (packages, nginx, boot settings):
            # admins only, and not through app tokens. Anyone signed in may install a model.
            if not action.startswith("model:") and (role != "admin" or user.get("via") == "token"):
                return self._json(403, {"error": "Only an admin signed in to this page can run provisioning."})
            try:
                job = self.installer.begin(action, allow_infra=role == "admin" and user.get("via") == "cookie")
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path == "/api/tokens/create":
            label = str(body.get("label", "") or "Vision").strip()[:80]
            token, info = TOKENS.create(me, label)
            connect = self.engine.connect_info(CERT, PORT, self._host())
            return self._json(201, {"ok": True, "id": info["id"], "token": token, "label": info["label"],
                                    "code": tokens_mod.connection_code(connect, token, me), "connect": connect})

        if path == "/api/tokens/revoke":
            tid = str(body.get("id", ""))
            ok = TOKENS.revoke(tid, None if role == "admin" else me)
            return self._json(200 if ok else 404, {"ok": ok} if ok else {"error": "No such connection."})

        if path == "/api/password":
            if not check_password(me, str(body.get("current", ""))):
                return self._json(401, {"error": "Current password is wrong."})
            new = str(body.get("new", ""))
            if len(new) < 8:
                return self._json(400, {"error": "Use a password of at least 8 characters."})
            set_password(me, new)
            TOKENS.revoke_user(me)   # a new password ends every other sign-in, app connections included
            return self._json(200, {"ok": True}, self._set_session(me))

        # ── admin-only ──
        if role != "admin":
            return self._json(403, {"error": "Admin only."})

        if path.startswith("/api/diagnostics/") and user.get("via") != "cookie":
            return self._json(403, {"error": "Admin only."})

        if path == "/api/diagnostics/ack":
            # dismiss the banner of the last boot's crash ({"what": "crash"}) or of the low-memory guard's stop
            what = "guard" if body.get("what") == "guard" else "crash"
            return self._json(200, {"ok": self.engine.ack_crash(what)})

        if path == "/api/diagnostics/journal":
            # keep the journal across reboots and sync it every 15 s (crashlog.fix_journald)
            if DEMO or WINDOWS:
                return self._json(409, {"error": "The demo doesn't change the host's journal settings." if DEMO else
                                        "The Windows edition has no systemd journal."})
            ok, said = crashlog.fix_journald()
            self.engine.activity(f"{me} set the journal to keep the minutes before a crash: {said}")
            self.engine.crashlog._health = None
            return self._json(200 if ok else 500, {"ok": ok, "detail": said} if ok else {"error": said})

        if path == "/api/updates/check":
            return self._json(200, self.updater.check())

        if path == "/api/updates/install":
            try:
                self.updater.install()
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True})

        if path == "/api/updates/settings":
            self.updater.set_settings(check=body.get("check"), auto_install=body.get("auto_install"))
            return self._json(200, self.updater.info())

        if path == "/api/models/delete":
            try:
                job = self.installer.begin_delete(str(body.get("key", "")))
            except ValueError:
                return self._json(400, {"error": "Unknown model."})
            except (RuntimeError, storage.StorageError) as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path == "/api/storage/remove":
            try:
                job = self.installer.begin_remove_other(str(body.get("kind", "")), str(body.get("name", "")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path == "/api/hf/inspect":
            try:
                return self._json(200, hfmodels.inspect(self.engine, str(body.get("url", ""))))
            except hfmodels.ModelError as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/hf/add":
            options = body if user.get("via") != "token" else {k: v for k, v in body.items() if k not in TOKEN_UNSAFE_HF}
            try:
                key, entry = hfmodels.build(self.engine, str(body.get("url", "")), options)
                self.engine.add_custom_model(key, entry)
            except (hfmodels.ModelError, ValueError) as e:
                return self._json(400, {"error": str(e)})
            try:
                job = self.installer.begin(f"model:{key}", allow_infra=True)
            except RuntimeError as e:
                return self._json(409, {"error": f"Added {entry['title']}, but it can't install right now: {e} "
                                                 "Press Install on its card when the other job has finished.",
                                        "key": key, "added": True})
            return self._json(202, {"ok": True, "key": key, "job": job.to_dict()})

        if path == "/api/voice/remove":
            try:
                job = self.engine.voice.begin_remove(self.installer, str(body.get("key", "")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except (RuntimeError, engine.SwapFailed) as e:
                return self._json(409, {"error": str(e)})
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path in ("/api/media/install", "/api/media/remove"):
            # a picture or video model's install (with its license accepted, where it asks) or removal: admins only
            tab = self._media_section(body)
            if tab is None:
                return self._json(400, {"error": "Say which tab: images, videos, music or threed."})
            key = str(body.get("key", ""))
            try:
                if path == "/api/media/install":
                    job = tab.begin_install(self.installer, key, accept_license=body.get("accept_license") is True,
                                            by=me, allow_infra=user.get("via") == "cookie")
                else:
                    job = tab.begin_remove(self.installer, key)
            except (ValueError, RuntimeError, engine.SwapFailed) as e:
                return self._media_error(e)
            return self._json(202, {"ok": True, "job": job.to_dict()})

        if path == "/api/ngc/token":
            key = str(body.get("key", "")).strip()
            if key and not NGC_KEY.fullmatch(key):
                return self._json(400, {"error": "That doesn't look like an NGC API key. Paste the key itself "
                                                 "(it often starts with nvapi-), from org.ngc.nvidia.com/setup/api-keys."})
            self.engine.save_state(ngc_api_key=key or None)
            _, source = self.engine.ngc_key_source()
            return self._json(200, {"set": bool(source), "source": source})

        if path == "/api/hf/token":
            tok = str(body.get("token", "")).strip()
            if tok and not re.fullmatch(r"hf_[A-Za-z0-9]{20,200}", tok):
                return self._json(400, {"error": "That doesn't look like a Hugging Face token (it starts with hf_)."})
            self.engine.save_state(hf_token=tok or None)
            _, source = self.engine.hf_token_source()
            return self._json(200, {"set": bool(source), "source": source})

        if path == "/api/users/add":
            with _auth_lock:
                u = str(body.get("username", "")).strip()
                p = str(body.get("password", ""))
                r = "admin" if str(body.get("role", "")) == "admin" else "user"
                if not (1 <= len(u) <= 64) or any(c in u for c in "|\n\r"):
                    return self._json(400, {"error": "Choose a username (letters, numbers, up to 64 characters)."})
                if get_user(u):
                    return self._json(409, {"error": f"{u!r} already exists."})
                if len(p) < 8:
                    return self._json(400, {"error": "Use a password of at least 8 characters."})
                add_user(u, p, r)
            # (No session cookie here: the admin stays signed in as themselves.)
            return self._json(201, {"ok": True, "user": u})

        if path == "/api/users/reset":
            with _auth_lock:
                u = str(body.get("username", "")).strip()
                p = str(body.get("password", ""))
                if not get_user(u):
                    return self._json(404, {"error": f"{u!r} not found."})
                if len(p) < 8:
                    return self._json(400, {"error": "Use a password of at least 8 characters."})
                set_password(u, p)
                TOKENS.revoke_user(u)
            return self._json(200, {"ok": True, "user": u})

        if path == "/api/users/remove":
            with _auth_lock:
                u = str(body.get("username", "")).strip()
                if u == me:
                    return self._json(400, {"error": "You cannot remove yourself."})
                target = get_user(u)
                admins = [x for x in list_users() if x["role"] == "admin"]
                if not target:
                    return self._json(404, {"error": f"{u!r} not found."})
                if target["role"] == "admin" and len(admins) <= 1:
                    return self._json(400, {"error": "Cannot remove the last admin."})
                remove_user(u)
            return self._json(200, {"ok": True, "user": u})

        return self._json(404, {"error": "not found"})

    def _static(self, name: str):
        f = (WEB / name).resolve()
        if WEB.resolve() not in f.parents or not f.is_file():
            return self._json(404, {"error": "not found"})
        data = f.read_bytes()
        ctype = STATIC_TYPES.get(f.suffix.lower(), "application/octet-stream")
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._headers(200, ctype, len(data))
        self.wfile.write(data)


class TLSServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR would let a second server take the same port (and half the requests): there the port
    # is held exclusively instead, so a second start finds it taken
    allow_reuse_address = not winplat.ON_WINDOWS

    def server_bind(self):
        import socket
        if winplat.ON_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # Browsers probing a self-signed cert drop connections mid-handshake; not worth a traceback.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def _gen_cert():
    """Generate a self-signed cert if none exists (10 years, with SANs)."""
    import subprocess
    import socket
    # os.uname is POSIX-only; the demo (and its API tests) also run on a developer's Windows or macOS machine
    host = os.uname().nodename if hasattr(os, "uname") else socket.gethostname()
    san = [f"DNS:localhost", f"DNS:{host}", "IP:127.0.0.1"]
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5)
        for ip in out.stdout.split():
            if ":" not in ip:
                san.append(f"IP:{ip}")
    except (OSError, subprocess.SubprocessError):
        pass
    cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
           "-keyout", str(KEY), "-out", str(CERT),
           "-subj", f"/CN=Spark Swapper ({host})",
           "-addext", f"subjectAltName={','.join(san)}"]
    subprocess.run(cmd, check=False, capture_output=True)
    try:
        KEY.chmod(0o600)
    except OSError:
        pass
    print(f"Generated self-signed cert at {CERT}", flush=True)


def _demo_config(base: Path) -> Path:
    """Demo mode runs off the template with placeholders filled, so the UI
    shows a coherent (if synthetic) host."""
    import tempfile
    raw = base.read_text()
    ip = "127.0.0.1"
    tmp = Path(tempfile.mkdtemp(prefix="swapper-demo-"))
    cfg = tmp / "models.json"
    cfg.write_text(raw.replace("{{USER}}", "demo")
                   .replace("{{PUBLIC_HOST}}", ip)
                   .replace("{{OPENCLAW_BIN}}", "/usr/local/bin/openclaw"))
    return cfg


def _windows_site(path: Path) -> None:
    """The Windows edition's first start writes this PC's site config (install.sh renders it on Linux). The API key
    is the PC's own: llama-server listens on 127.0.0.1, where a web page open in a browser could reach it with a key
    everyone knows."""
    site = {
        "_comment": "This PC's Spark Swapper settings (the Windows edition), written on its first start and never "
                    "overwritten. The models come from catalog.json, which ships with every release; an entry with the "
                    "same key under \"models\" here is merged over the catalog's, and \"hidden_models\" hides catalog "
                    "models. \"runtime_dir\" holds llama.cpp and the model files: to keep them on another drive, quit "
                    "Spark Swapper, move the folder and change it here. Restart Spark Swapper after editing this file.",
        "api_port": 8888,
        "api_key": "sk-local-" + secrets.token_urlsafe(24),
        "public_host": "127.0.0.1",
        "boot_autostart": True,
        "platform": "auto",
        "hidden_models": [],
        "runtime_dir": str(winplat.app_home() / "runtime"),
        # no OpenClaw on Windows; the section stays because the config's loader asks for it
        "openclaw": {"enabled": False, "user": os.environ.get("USERNAME") or "user", "home": str(Path.home()),
                     "bin": "", "unit": ""},
        "credential_sources": [],
        "models": {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(site, indent=2), encoding="utf-8")
    tmp.replace(path)


def _make_httpd():
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and not DEMO:
        try:
            os.chmod(CONF_DIR, 0o700)
        except OSError:
            pass
    if not PLAIN_HTTP and not (CERT.exists() and KEY.exists()):
        if WINDOWS and not DEMO:
            raise RuntimeError(f"Spark Swapper is set to listen on {BIND}, beyond this PC, which needs a "
                               f"certificate: put tls.crt and tls.key in {CONF_DIR}, or remove SWAPPER_BIND so it "
                               "serves this PC only.")
        _gen_cert()
    cfg = CONF_DIR / "models.json"
    if WINDOWS and not DEMO and not cfg.exists():
        _windows_site(cfg)
    if not cfg.exists():
        cfg = ROOT / "models.json"
    if DEMO:
        cfg = _demo_config(cfg)
    eng = Engine(cfg, STATE_DIR, catalog_path=ROOT / "catalog.json", conf_dir=CONF_DIR)
    ins = Installer(eng)
    upd = Updater(eng, ins)
    Handler.engine = eng
    Handler.installer = ins
    Handler.updater = upd
    if not WINDOWS:
        eng.crashlog.note_boot()        # this boot in boots.json; reconcile_at_boot judges the one before
    if not DEMO:
        threading.Thread(target=eng.reconcile_at_boot, daemon=True).start()
        threading.Thread(target=upd.loop, daemon=True).start()
    eng.memwatch.start()        # the Memory tab's hour of history starts with the service
    if not DEMO and not WINDOWS:
        eng.lowmem.start()      # the last-resort low-memory guard, beside it

    httpd = TLSServer((BIND, PORT), Handler)
    if PLAIN_HTTP:
        return httpd, eng
    if DEMO and os.environ.get("SWAPPER_DEMO_HTTP") == "1" and BIND in LOOPBACK:
        # Local UI previews only: plain HTTP on loopback, never with real data.
        return httpd, eng
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(CERT, KEY)
    # Handshake lazily in the worker thread so a slow client can't stall accept().
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
    return httpd, eng


def sigterm_handler(eng):
    """What SIGTERM does: note in the boot record that the service stopped (every time: a boot whose journal is lost
    and whose service was stopped before it ended isn't judged a crash), mark this boot clean when the host itself is
    going down, then exit. A service restart (an update, `systemctl restart spark-swapper`) leaves the boot running
    (the next start clears the stop), so a later hard crash is still judged unclean."""
    def on_sigterm(_signum, _frame):
        try:
            try:
                eng.crashlog.mark_stopped()
            except Exception:  # noqa: BLE001 — never keeps the service from stopping
                pass
            if crashlog.shutting_down():
                eng.crashlog.mark_clean()
        finally:
            raise SystemExit(0)
    return on_sigterm


def main():
    if WINDOWS and not DEMO:
        return main_windows()
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    httpd, eng = _make_httpd()
    scheme = "http" if PLAIN_HTTP else "https"
    print(f"Spark Swapper {VERSION} listening on {scheme}://{BIND}:{PORT}  ({eng.platform_label}: "
          f"{eng.platform_evidence}; config {eng.config_path}, demo={DEMO})", flush=True)
    signal.signal(signal.SIGTERM, sigterm_handler(eng))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


# ─────────────────────────────── the Windows edition ───────────────────────────────

def page_url() -> str:
    host = "127.0.0.1" if BIND in ("0.0.0.0", "") or BIND in LOOPBACK else BIND
    return f"{'http' if PLAIN_HTTP else 'https'}://{host}:{PORT}/"


def _windows_log() -> Path:
    """pythonw has no console: what the Linux service prints to its journal goes to state\\logs\\spark-swapper.log
    (the previous one is kept as .old once it passes 5 MB)."""
    logs = STATE_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / "spark-swapper.log"
    try:
        if log.stat().st_size > 5 * 2**20:
            log.replace(log.with_name(log.name + ".old"))
    except OSError:
        pass
    if sys.stdout is None or sys.stderr is None:
        fh = open(log, "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    return log


def _already_serving() -> bool:
    """Is a Spark Swapper already serving this PC's page (an earlier start, from the Start menu or at sign-in)?"""
    st = engine.http_json(page_url() + "api/session", timeout=3)
    return isinstance(st, dict) and "setup_needed" in st and "version" in st


def _open_page():
    import webbrowser
    try:
        webbrowser.open(page_url())
    except Exception as e:  # noqa: BLE001 — the page is still there to open by hand
        print(f"Couldn't open the browser: {e}", flush=True)


def main_windows() -> int:
    """The Windows edition: one Spark Swapper per user, started from the Start menu (--open: and show the page) or
    at sign-in. A second start only opens the page of the one that runs."""
    log = _windows_log()
    show = "--open" in sys.argv[1:]
    if engine.port_open(PORT):
        if _already_serving():
            if show:
                _open_page()
            return 0
        winplat.message_box(f"Another program on this PC already uses port {PORT}, so Spark Swapper can't start.\n\n"
                            "Close that program, or set SWAPPER_PORT to a free port, then start Spark Swapper again.")
        return 1
    try:
        httpd, eng = _make_httpd()
    except Exception as e:  # noqa: BLE001 — say why, then stop
        import traceback
        traceback.print_exc()
        winplat.message_box(f"Spark Swapper couldn't start:\n\n{e}\n\nDetails are in {log}")
        return 1
    print(f"Spark Swapper {VERSION} (Windows edition) on {page_url()}  ({eng.platform_label}: "
          f"{eng.platform_evidence}; config {eng.config_path})", flush=True)
    if show:
        threading.Timer(0.3, _open_page).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def setup_front() -> int:
    """`app.py --setup-front` (installed as /usr/local/sbin/spark-swapper-front): set up the
    :11443 HTTPS front the way Provisioning ▸ HTTPS front does, from a shell — for install.sh
    and for Vision's Spark guide, which run before anyone has signed in to the page."""
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    if not (CERT.exists() and KEY.exists()):
        _gen_cert()
    cfg = CONF_DIR / "models.json"
    if not cfg.exists():
        cfg = ROOT / "models.json"
    eng = Engine(cfg, STATE_DIR, catalog_path=ROOT / "catalog.json", conf_dir=CONF_DIR)
    job = engine.Job("install:ssl", None, ["run"])
    job.say = lambda msg: print(engine.ANSI.sub("", msg or "").rstrip(), flush=True) if (msg or "").strip() else None
    try:
        Installer(eng)._do_ssl(job)
        return 0
    except Exception as e:  # noqa: BLE001 — report it and fail the command
        print(f"✗ {e}", file=sys.stderr, flush=True)
        return 1


def stop_models() -> int:
    """`app.py --stop-models`: stop the llama-server processes the Windows edition started (the uninstaller runs it,
    so no model is left holding the GPU's memory). Only processes recorded in processes.json are touched."""
    import procs
    runner = procs.ProcessRunner(STATE_DIR)
    left = [unit for unit in sorted(runner.active()) if not runner.stop(unit, timeout=30)]
    for unit in left:
        print(f"{unit} didn't stop.", file=sys.stderr)
    return 1 if left else 0


if __name__ == "__main__":
    if "--setup-front" in sys.argv[1:]:
        sys.exit(setup_front())
    if "--stop-models" in sys.argv[1:]:
        sys.exit(stop_models())
    sys.exit(main())
