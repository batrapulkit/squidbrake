"""
Squidbrake Insights: see how pilot users use Squidbrake, without ever seeing what their agents did.

  /start/<code>        the page you send a founder: their install commands, with their pilot code filled in
  /install.ps1 | .sh   one-line installers (pipx + squidbrake)
  /admin               your dashboard (sign in with your password, or INSIGHTS_ADMIN_KEY): pilots, activity, blocks
  /team                a form for teams that want help setting Squidbrake up (linked from `connect all` and the
                       dashboard): the only way to hear from installs that aren't pilots, since nothing is tracked
  POST /v1/pilot/join  an install joins with a code (squidbrake pilot join)
  POST /v1/ping        an install's usage counts (every 2 minutes while they change)

Run:  INSIGHTS_ADMIN_KEY=... uvicorn app:app --port 8090      (data in INSIGHTS_DB, default ./data/insights.db)
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from urllib.parse import quote, urlencode, urlsplit
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
DB = Path(os.getenv("INSIGHTS_DB", HERE / "data" / "insights.db"))
ADMIN_KEY = os.getenv("INSIGHTS_ADMIN_KEY", "")
PUBLIC_URL = os.getenv("INSIGHTS_PUBLIC_URL", "").rstrip("/")
CONTACT = os.getenv("INSIGHTS_CONTACT", "")
CHECKOUT_URL = os.getenv("INSIGHTS_CHECKOUT_URL", "")
PAID_PLANS = ("starter", "pro", "crew", "crewplus", "crewmax", "team", "scale")   # squidbrake.com/pricing; license.py
TRIAL_PLANS = ("crew", "crewplus", "crewmax", "team", "scale")   # PLANS says what each unlocks. Trial: 14 days, no card
# The names on the pricing page (license.py NAMES), $ a month, and actions a month (more are billed, never blocked)
PLAN_NAMES = {"free": "Watch", "starter": "Brake", "pro": "Brake Pro", "crew": "Crew", "crewplus": "Crew Plus",
              "crewmax": "Crew Max", "team": "Fleet", "scale": "Fleet Max"}
PLAN_PRICES = {"starter": 9, "pro": 19, "crew": 49, "crewplus": 99, "crewmax": 199, "team": 299, "scale": 499}
PLAN_ACTIONS = {"free": 2_000, "starter": 5_000, "pro": 10_000, "crew": 25_000, "crewplus": 100_000,
                "crewmax": 250_000, "team": 250_000, "scale": 500_000}
PAY_FIRST = ("starter", "pro")      # no dashboard until paid: the start page asks for the card, the webhook starts it
# A Stripe Payment Link per plan, "starter=https://buy.stripe.com/...,pro=...,team=...,scale=...".
# INSIGHTS_CHECKOUT_URL on its own is the Team plan's (as before plans). Default: the live links ($9, $19, $299, $499).
# INSIGHTS_CHECKOUT_URLS adds plans or replaces them one by one (insights/stripe_setup.py prints the new ones).
CHECKOUT_URLS = {k.strip(): v.strip() for k, _, v in (x.partition("=") for x in (
                 "starter=https://buy.stripe.com/28EfZh1Lq7Zy0S05zr3Ru0f,pro=https://buy.stripe.com/3cI6oHahW1Ba6ck7Hz3Ru0g,"
                 "team=https://buy.stripe.com/cNi9ATeyc7Zy7go1jb3Ru0h,scale=https://buy.stripe.com/4gM8wP0Hm0x60S03rj3Ru0i,"
                 + os.getenv("INSIGHTS_CHECKOUT_URLS", "")).split(",")) if k.strip() in PAID_PLANS and v.strip()}


def checkout_url(plan: str | None) -> str:
    return CHECKOUT_URLS.get(plan or "") or (CHECKOUT_URL if plan == "team" else "")
# Signs paid plan licenses (license.py in the gateway checks them with the public half). Hex, 32 bytes; only here.
LICENSE_SECRET = os.getenv("INSIGHTS_LICENSE_SECRET", "")


def issue_license(org: str, expires: str, plan: str = "team") -> str | None:
    """The same format as license.issue in the gateway: base64url(JSON) "." base64url(Ed25519 signature)."""
    if not LICENSE_SECRET:
        return None
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    body = json.dumps({"org": org, "plan": plan, "expires": expires}, separators=(",", ":")).encode()
    sig = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(LICENSE_SECRET)).sign(body)
    enc = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    return enc(body) + "." + enc(sig)


def _license_for(p) -> str | None:
    """A hosted gateway's license. Paying: its plan, a year from today (renewed as long as it runs). A Team or Scale
    trial: until the trial ends. Free, or Starter/Pro not paid yet: none, so it only watches (server.py
    hosted_watch_only). A pilot set up by hand (no plan): the Team plan, as before plans."""
    org = p["company"] or p["code"]
    year = (datetime.now(timezone.utc).date() + timedelta(days=365)).isoformat()
    paying = "mrr" in p.keys() and (p["mrr"] or 0) > 0
    plan = p["plan"]
    if not plan:
        return issue_license(org, year if paying or not p["trial_ends"] else p["trial_ends"])
    if plan not in PAID_PLANS:
        return None
    if paying:
        return issue_license(org, year, plan)
    return issue_license(org, p["trial_ends"], plan) if plan in TRIAL_PLANS and p["trial_ends"] else None  # where a Team plan is paid (e.g. a Stripe payment link)           # shown on start pages, e.g. "WhatsApp +91..., you@x.com"
CODE_RE = re.compile(r"^[a-z0-9-]{3,40}$")
SUB_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")     # one DNS label: a hosted pilot's <subdomain>

app = FastAPI(title="Squidbrake Insights", docs_url=None, redoc_url=None)
# the site's pages went out uncompressed (the homepage is ~170 KB of HTML); curl's install lines ask for none
app.add_middleware(GZipMiddleware, minimum_size=1000)
# squidbrake.com is a static site: its "Book a demo" form posts here (/v1/team-request), from the browser
app.add_middleware(CORSMiddleware, allow_origin_regex=r"https://([a-z0-9-]+\.)?(squidbrake\.com|onrender\.com)",
                   allow_methods=["POST"], allow_headers=["Content-Type"])
_lock = threading.Lock()


# INSIGHTS_DATABASE_URL set (your Supabase project, see pg.py): everything is kept there. Not set: a SQLite file (INSIGHTS_DB).
DATABASE_URL = os.getenv("INSIGHTS_DATABASE_URL", "")
if DATABASE_URL:
    import pg
    _pg = pg.pool(DATABASE_URL, os.getenv("INSIGHTS_PG_SCHEMA", "squidbrake"))


def db() -> sqlite3.Connection:
    if DATABASE_URL:
        return pg.Conn(_pg)
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


with db() as _c:
    _c.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS pilots (code TEXT PRIMARY KEY, company TEXT NOT NULL, contact TEXT, note TEXT,
        created_at TEXT NOT NULL, page_views INTEGER NOT NULL DEFAULT 0, first_view TEXT, last_view TEXT);
    CREATE TABLE IF NOT EXISTS installs (install_id TEXT PRIMARY KEY, code TEXT NOT NULL, joined_at TEXT NOT NULL,
        left_at TEXT, last_seen TEXT, version TEXT, os TEXT, mode TEXT, rules INTEGER, agents TEXT,
        rules_hit TEXT, total_events INTEGER, first_event TEXT);
    CREATE TABLE IF NOT EXISTS days (install_id TEXT NOT NULL, day TEXT NOT NULL, counts TEXT NOT NULL,
        PRIMARY KEY (install_id, day));
    CREATE TABLE IF NOT EXISTS catches (install_id TEXT NOT NULL, t TEXT NOT NULL, data TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS catches_install ON catches (install_id);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS install_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        code TEXT, os TEXT, step TEXT, installer TEXT, log TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS team_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        name TEXT NOT NULL, email TEXT NOT NULL, company TEXT, team_size TEXT, agents TEXT, note TEXT, source TEXT,
        done INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS link_clicks (channel TEXT NOT NULL, day TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (channel, day));
    CREATE TABLE IF NOT EXISTS app_links (id_hash TEXT PRIMARY KEY, code TEXT NOT NULL, device TEXT NOT NULL,
        created_at TEXT NOT NULL, state TEXT NOT NULL, agent_key TEXT, key_name TEXT, error TEXT);
    CREATE TABLE IF NOT EXISTS registrations (id TEXT PRIMARY KEY, email TEXT NOT NULL, name TEXT NOT NULL,
        company TEXT, version TEXT, os TEXT, ref TEXT, agents TEXT, install TEXT, created_at TEXT NOT NULL,
        last_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS devices (token_hash TEXT PRIMARY KEY, code TEXT NOT NULL, name TEXT NOT NULL,
        key_name TEXT, created_at TEXT NOT NULL, last_seen TEXT, version TEXT, os TEXT);
    CREATE TABLE IF NOT EXISTS daily_sent (code TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY (code, day));
    """)
    if "ref" not in {r[1] for r in _c.execute("PRAGMA table_info(installs)")}:
        _c.execute("ALTER TABLE installs ADD COLUMN ref TEXT")           # where they heard about it (telemetry.py)
    # hosted pilots: their own gateway at <subdomain>.<HOSTED_DOMAIN>, started by provision.py on the server
    if "connected" not in {r[1] for r in _c.execute("PRAGMA table_info(installs)")}:
        _c.execute("ALTER TABLE installs ADD COLUMN connected TEXT")     # agents with Squidbrake's hook, as JSON
    if "latency" not in {r[1] for r in _c.execute("PRAGMA table_info(installs)")}:
        _c.execute("ALTER TABLE installs ADD COLUMN latency TEXT")       # decision time p50/p95/p99 ms, as JSON
    _have = {r[1] for r in _c.execute("PRAGMA table_info(pilots)")}
    for _col, _type in (("hosted", "INTEGER NOT NULL DEFAULT 0"), ("subdomain", "TEXT"), ("state", "TEXT"),
                        ("admin_key", "TEXT"), ("agent_key", "TEXT"), ("keys_revealed_at", "TEXT"), ("error", "TEXT"),
                        ("mrr", "INTEGER NOT NULL DEFAULT 0"), ("paying_since", "TEXT"),
                        # self-serve signups (/signup): who, and which agents they said they use
                        ("email", "TEXT"), ("uses_agents", "TEXT"), ("plan", "TEXT"), ("trial_ends", "TEXT"),
                        # Stripe (/v1/stripe/webhook): who pays, and one-time payments such as a paid pilot
                        ("stripe_customer", "TEXT"), ("paid_once", "INTEGER NOT NULL DEFAULT 0"),
                        # New keys asked for (a founder lost theirs): provision.py makes them, then this goes back to 0
                        ("rekey", "INTEGER NOT NULL DEFAULT 0"),
                        # when its hosted gateway was asked to start (sign-up, or its turn in line): unused ones are freed
                        ("started_at", "TEXT"),
                        # when it joined the line for a hosted slot, to the microsecond: first in, first out
                        ("queued_at", "TEXT"),
                        # when the founder first took keys; unlike keys_revealed_at, new keys never clear it
                        ("keys_first_shown_at", "TEXT"),
                        # when an unused hosted gateway was put to sleep (_reclaim_unused), and why
                        ("slept_at", "TEXT"), ("slept_why", "TEXT"),
                        # the founder said "stop these daily emails" (daily-off link in the email)
                        ("daily_off", "INTEGER NOT NULL DEFAULT 0"),
                        # the founder's time zone, from their browser on the start page: the daily email goes at 7 pm there
                        ("tz", "TEXT"),
                        # where a website sign-up came from: the ?from= word, and first touch (utm tags, referring
                        # site, first page) as JSON, from site/assets/touch.js (_attribution)
                        ("source", "TEXT"), ("attribution", "TEXT")):
        if _col not in _have:
            _c.execute(f"ALTER TABLE pilots ADD COLUMN {_col} {_type}")
            if _col == "keys_first_shown_at":   # dashboards whose keys were already taken stay that way
                _c.execute("UPDATE pilots SET keys_first_shown_at=keys_revealed_at WHERE keys_revealed_at IS NOT NULL")

    if "attribution" not in {r[1] for r in _c.execute("PRAGMA table_info(team_requests)")}:
        _c.execute("ALTER TABLE team_requests ADD COLUMN attribution TEXT")   # first touch, as for pilots

# Every install that says yes to the first-run question (telemetry.py) joins this code. It has gone missing from the
# database twice (deleted with the other test links), and then every one of those joins was refused with a 404 that
# nobody sees: so it is put back on every start, and it can't be deleted.
COMMUNITY_CODE = os.getenv("INSIGHTS_COMMUNITY_CODE", "community-opt-in-ins-a42929")


def seed_community() -> None:
    with db() as c:
        c.execute("INSERT OR IGNORE INTO pilots (code, company, note, created_at) VALUES (?, ?, ?, ?)",
                  (COMMUNITY_CODE, "Community (opted in)", "everyone who said yes on first run; can't be deleted",
                   datetime.now(timezone.utc).isoformat(timespec="seconds")))


seed_community()

HOSTED_DOMAIN = os.getenv("HOSTED_DOMAIN", "")        # e.g. app.squidbrake.com (with a *.app wildcard DNS record)
HOSTED_MAX = int(os.getenv("HOSTED_MAX", "6"))         # each hosted gateway uses ~50-100 MB of memory
LIVE = "hosted=1 AND state NOT IN ('deleting', 'waiting', 'sleeping')"   # takes a hosted slot (waiting: in line for one)
# /signup offers "On my computer" next to the hosted setup (and says what we see of a local install) when this is 1
SIGNUP_LOCAL = os.getenv("INSIGHTS_SIGNUP_LOCAL", "") == "1"
# A hosted dashboard from a free sign-up that nobody uses goes back to the line, so junk or abandoned sign-ups can't
# hold the HOSTED_MAX slots: keys not taken within RECLAIM_KEYS_MINUTES of its start, or no agent action within
# RECLAIM_IDLE_HOURS. Never one made from the admin, or one that paid. 0 turns either off.
# Such a gateway is put to SLEEP, never deleted: provision.py stops its container (container, data volume and logs
# all kept) and its slot is free. Opening the start page or the dashboard address wakes it (_wake): it goes to the
# front of the line and starts again as it was, keys included. Only Delete in the admin removes one for good.
RECLAIM_KEYS_MINUTES = int(os.getenv("INSIGHTS_RECLAIM_KEYS_MINUTES", "30"))
RECLAIM_IDLE_HOURS = int(os.getenv("INSIGHTS_RECLAIM_IDLE_HOURS", "24"))
RECLAIMABLE = "note LIKE 'signup%' AND COALESCE(mrr, 0) = 0 AND COALESCE(paid_once, 0) = 0"

# Where you hear about a hosted request or a demo request: an ntfy.sh topic URL (push to your phone), or a Slack or
# Discord webhook. Unset: they only show on the admin page.
NOTIFY_URL = os.getenv("INSIGHTS_NOTIFY_URL", "")


def notify(text: str) -> None:
    if not NOTIFY_URL:
        return

    def send():
        try:
            if "ntfy" in NOTIFY_URL:
                req = urllib.request.Request(NOTIFY_URL, data=text.encode(), method="POST")
            else:
                req = urllib.request.Request(NOTIFY_URL, data=json.dumps({"text": text, "content": text}).encode(),
                                             headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10).close()
        except Exception:                                   # noqa: BLE001  (the request is on the admin page anyway)
            pass
    threading.Thread(target=send, daemon=True).start()


def _subdomain(c, slug: str) -> str:
    taken = {r[0] for r in c.execute("SELECT subdomain FROM pilots WHERE subdomain IS NOT NULL")}
    return slug if slug not in taken and slug not in ("www", "admin", "pilots", "app") else f"{slug}-{secrets.token_hex(2)}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- admin sign-in
# The dashboard signs in with a password you set (hashed here) and gets a 30-day session token; the password itself is
# never stored in the browser. INSIGHTS_ADMIN_KEY (from the server's .env) also works: provision.py uses it, and it's
# how you sign in the first time and set the password.

SESSION_DAYS = 30
_failures: dict[str, list[float]] = {}        # ip -> recent failed sign-ins


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 300_000)
    return f"pbkdf2_sha256$300000${salt.hex()}${digest.hex()}"


def _password_ok(password: str) -> bool:
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='admin_password'").fetchone()
    if not row or not password:
        return False
    _, rounds, salt, digest = row[0].split("$")
    got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
    return hmac.compare_digest(got, digest)


def _key_ok(key: str) -> bool:
    return bool(ADMIN_KEY) and bool(key) and hmac.compare_digest(key, ADMIN_KEY)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_sessions_seen: dict[str, float] = {}       # token hash -> when the database last said it was valid


def _session_ok(token: str) -> bool:
    """A remote database makes every check a round trip: one seen valid in the last minute isn't asked again
    (sign-out and a new password clear this; one process, so it can't go stale elsewhere)."""
    if not token:
        return False
    h = _token_hash(token)
    if time.time() - _sessions_seen.get(h, 0) < 60:
        return True
    with db() as c:
        ok = bool(c.execute("SELECT 1 FROM sessions WHERE token_hash=? AND expires_at > ?", (h, now())).fetchone())
    if ok:
        _sessions_seen[h] = time.time()
    return ok


def _throttle(ip: str) -> None:
    recent = [t for t in _failures.get(ip, []) if time.time() - t < 900]
    _failures[ip] = recent
    if len(recent) >= 8:
        raise HTTPException(429, "too many failed sign-ins: try again in 15 minutes")


def _failed(ip: str) -> None:
    _failures.setdefault(ip, []).append(time.time())


def admin(request: Request, x_admin_key: str = Header(default="")) -> None:
    if _key_ok(x_admin_key) or _session_ok(x_admin_key):
        return
    raise HTTPException(401, "sign in required")


class LoginIn(BaseModel):
    password: str = Field(max_length=200)


@app.post("/v1/admin/login")
def login(body: LoginIn, request: Request):
    ip = request.client.host if request.client else "?"
    _throttle(ip)
    if not (_password_ok(body.password) or _key_ok(body.password)):
        _failed(ip)
        raise HTTPException(401, "wrong password")
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    with _lock, db() as c:
        c.execute("DELETE FROM sessions WHERE expires_at <= ?", (now(),))
        c.execute("INSERT INTO sessions (token_hash, created_at, expires_at) VALUES (?,?,?)", (_token_hash(token), now(), expires))
        has_password = bool(c.execute("SELECT 1 FROM settings WHERE key='admin_password'").fetchone())
    return {"token": token, "expires": expires, "has_password": has_password}


@app.post("/v1/admin/logout")
def logout(x_admin_key: str = Header(default="")):
    with _lock, db() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(x_admin_key),))
    _sessions_seen.pop(_token_hash(x_admin_key), None)
    return {"ok": True}


class PasswordIn(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(min_length=10, max_length=200)


@app.post("/v1/admin/password", dependencies=[Depends(admin)])
def set_password(body: PasswordIn, request: Request):
    """Set or change the admin password. Needs the current password (or the server key the first time)."""
    ip = request.client.host if request.client else "?"
    _throttle(ip)
    if not (_password_ok(body.current) or _key_ok(body.current)):
        _failed(ip)
        raise HTTPException(403, "the current password (or server key) is wrong")
    with _lock, db() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('admin_password', ?)", (_hash_password(body.new),))
        c.execute("DELETE FROM sessions")                     # every browser signs in again with the new password
    _sessions_seen.clear()
    return {"ok": True}


@app.get("/v1/admin/me", dependencies=[Depends(admin)])
def admin_me():
    with db() as c:
        has_password = bool(c.execute("SELECT 1 FROM settings WHERE key='admin_password'").fetchone())
    return {"has_password": has_password}


def public_url(request: Request) -> str:
    return PUBLIC_URL or str(request.base_url).rstrip("/")


# --------------------------------------------------------------------------- installs report in

class JoinIn(BaseModel):
    code: str = Field(max_length=40)
    install_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    version: str = Field(default="", max_length=40)
    os: str = Field(default="", max_length=80)
    ref: str = Field(default="", pattern=r"^([a-z0-9][a-z0-9-]{0,29})?$")
    # the work email given on the first run (telemetry.py): a community install with one gets its own pilot row
    email: str = Field(default="", max_length=254, pattern=r"^([^@\s]{1,64}@[^@\s]+\.[^@\s]{2,})?$")
    name: str = Field(default="", max_length=120)


class PingIn(BaseModel):
    code: str = Field(max_length=40)
    install_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    usage: dict


async def _ping_body(request: Request) -> bytes:
    raw = await request.body()
    if len(raw) > 64_000:
        raise HTTPException(413, "too large")
    return raw


# A pilot code is the only secret on a start page (and, for a hosted pilot, the way to its keys once), so guessing
# codes is slowed down: an address that asks for 30 codes that don't exist in 10 minutes waits.
_misses: dict[str, list[float]] = {}


def _ip(request: Request | None) -> str:
    return (request.client.host if request and request.client else "") or "?"


def _guessing(request: Request | None) -> None:
    ip = _ip(request)
    recent = [t for t in _misses.get(ip, []) if time.time() - t < 600]
    if len(_misses) > 10_000:                          # many addresses: keep only the ones still counting
        for k in [k for k, v in _misses.items() if not v or time.time() - v[-1] > 600]:
            _misses.pop(k, None)
    _misses[ip] = recent
    if len(recent) >= 30:
        raise HTTPException(429, "too many unknown pilot codes from here: try again in 10 minutes")


def _missed(request: Request | None) -> None:
    _misses.setdefault(_ip(request), []).append(time.time())


def _pilot(c, code: str, request: Request | None = None):
    _guessing(request)
    row = c.execute("SELECT * FROM pilots WHERE code=?", (code.lower(),)).fetchone()
    if not row:
        _missed(request)
        raise HTTPException(404, "unknown pilot code: check the link you were sent")
    return row


# The community code ships in the package, so anyone can join with it: a few joins per address and hour keep one
# script from inventing installs, and a `ref` is kept only if it's a word from the first-run list (telemetry.py) or a
# channel someone has clicked a named link for.
JOINS_PER_HOUR = 20
REF_WORDS = {"linkedin", "github", "hn-reddit", "community", "friend", "search", "other"}
_joins: dict[str, list[float]] = {}


def _rate(bucket: dict, request: Request | None, limit: int, window: float = 3600) -> bool:
    """True while this address is under `limit` in the last `window` seconds (and counts this one)."""
    ip, t = _ip(request), time.time()
    if len(bucket) > 20_000:
        for k in [k for k, v in bucket.items() if not v or t - v[-1] > window]:
            bucket.pop(k, None)
    recent = [x for x in bucket.get(ip, []) if t - x < window]
    bucket[ip] = recent + [t]
    return len(recent) < limit


@app.post("/v1/pilot/join")
def join(j: JoinIn, request: Request):
    if not _rate(_joins, request, JOINS_PER_HOUR):
        raise HTTPException(429, "too many joins from here: try again in an hour")
    with _lock, db() as c:
        p = _pilot(c, j.code, request)
        ref = j.ref if j.ref in REF_WORDS or (j.ref and c.execute(
            "SELECT 1 FROM link_clicks WHERE channel=? LIMIT 1", (j.ref,)).fetchone()) else ""
        j = j.model_copy(update={"ref": ref})
        if p["code"] == COMMUNITY_CODE and j.email:
            p = _own_pilot(c, j.email.lower(), j.name)
        c.execute("""INSERT INTO installs (install_id, code, joined_at, version, os, ref) VALUES (?,?,?,?,?,?)
                     ON CONFLICT(install_id) DO UPDATE SET code=excluded.code, left_at=NULL, version=excluded.version,
                     os=excluded.os, ref=COALESCE(excluded.ref, installs.ref)""",
                  (j.install_id, p["code"], now(), j.version, j.os, j.ref or None))
    return {"company": p["company"], "code": p["code"]}


def _own_pilot(c, email: str, name: str):
    """The pilot of someone who gave their email on the first run: the same row for every computer they install on."""
    row = c.execute("SELECT * FROM pilots WHERE email=? AND note='first run' ORDER BY created_at LIMIT 1", (email,)).fetchone()
    if row:
        return row
    slug = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0])[:20].strip("-") or "user"
    code = f"{slug}-{secrets.token_hex(6)}"
    c.execute("INSERT INTO pilots (code, company, contact, note, created_at, email) VALUES (?,?,?,?,?,?)",
              (code, email, name or None, "first run", now(), email))   # company=email: join echoes it, never the name
    return c.execute("SELECT * FROM pilots WHERE code=?", (code,)).fetchone()


# --------------------------------------------------------------------------- pip installs say who they are
# A pip install outside a named pilot gives its name and work email once, before it runs (telemetry.py,
# require_registration). One row per computer (its random usage id); the admin page groups them by email.

class RegisterIn(BaseModel):
    id: str = Field(pattern=r"^[0-9a-fA-F-]{32,36}$")
    email: str = Field(max_length=254, pattern=r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
    name: str = Field(min_length=1, max_length=120)
    company: str = Field(default="", max_length=160)
    version: str = Field(default="", max_length=40)
    os: str = Field(default="", max_length=80)
    ref: str = Field(default="", pattern=r"^([a-z0-9][a-z0-9-]{0,29})?$")
    agents: list[str] = Field(default_factory=list, max_length=20)
    install: str = Field(default="", pattern=r"^(pip|source)?$")


REGISTERS_PER_HOUR = 20
_registers: dict[str, list[float]] = {}


@app.post("/v1/register")
def register(r: RegisterIn, request: Request):
    if not _rate(_registers, request, REGISTERS_PER_HOUR):
        raise HTTPException(429, "too many from here: try again in an hour")
    agents = json.dumps(sorted({a[:40] for a in r.agents}))
    with _lock, db() as c:
        c.execute("""INSERT INTO registrations (id, email, name, company, version, os, ref, agents, install, created_at, last_at)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET email=excluded.email, name=excluded.name,
                     company=COALESCE(excluded.company, registrations.company), version=excluded.version, os=excluded.os,
                     ref=COALESCE(excluded.ref, registrations.ref), agents=excluded.agents, install=excluded.install,
                     last_at=excluded.last_at""",
                  (r.id.lower(), r.email.strip().lower(), r.name.strip(), r.company.strip() or None, r.version, r.os,
                   r.ref or None, agents, r.install or None, now(), now()))
    return {"ok": True}


@app.get("/v1/admin/registrations", dependencies=[Depends(admin)])
def registrations():
    """Everyone who registered a pip install, newest first, one entry per email: their computers, and how much the
    installs sharing counts under their email (the first-run pilot, _own_pilot) have done."""
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM registrations ORDER BY created_at")]
        usage = {r["email"]: dict(r) for r in c.execute(
            "SELECT p.email, p.code, MAX(i.last_seen) AS last_seen, SUM(COALESCE(i.total_events, 0)) AS actions, "
            "SUM(CASE WHEN i.install_id IS NOT NULL AND i.left_at IS NULL THEN 1 ELSE 0 END) AS sharing "
            "FROM pilots p LEFT JOIN installs i ON i.code = p.code WHERE p.note = 'first run' GROUP BY p.email, p.code")}
    people: dict[str, dict] = {}
    for r in rows:
        e = people.setdefault(r["email"], {"email": r["email"], "name": r["name"], "company": r["company"],
                                           "first": r["created_at"], "computers": 0, "agents": set(), "os": set(),
                                           "versions": set(), "ref": r["ref"], "install": r["install"]})
        e["computers"] += 1
        e["name"], e["company"] = r["name"] or e["name"], r["company"] or e["company"]   # the latest one given
        e["ref"] = e["ref"] or r["ref"]
        e["agents"] |= set(json.loads(r["agents"] or "[]"))
        e["os"].add((r["os"] or "").split(" ")[0] or "unknown")
        if r["version"]:
            e["versions"].add(r["version"])
        e["last"] = r["last_at"]
    out = []
    for e in people.values():
        u = usage.get(e["email"]) or {}
        out.append({**e, "agents": sorted(e["agents"]), "os": sorted(e["os"]), "versions": sorted(e["versions"], key=_version),
                    "pilot_code": u.get("code"), "sharing": u.get("sharing") or 0, "actions": u.get("actions") or 0,
                    "last_seen": u.get("last_seen")})
    out.sort(key=lambda e: e["first"], reverse=True)
    return {"people": out, "total": len(out), "computers": len(rows),
            "this_week": sum(1 for e in out if e["first"][:10] >= (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat())}


_EMAIL_IN = re.compile(r"[^@\s<>(),;·]+@[^@\s<>(),;·]+\.[a-z]{2,}", re.I)


@app.get("/v1/admin/people", dependencies=[Depends(admin)])
def people():
    """Everyone we know by email, one row each, from every way in: a pip install's registration, a website sign-up
    (hosted or local), a pilot made from the admin, and a demo request. Per person: who they are, how they came (the
    ?from= word or install link, and the website's first touch), what they signed up for, and what their installs and
    hosted gateway have done, as counts (pilot.py): never commands, files or prompts."""
    week = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    out: dict[str, dict] = {}

    def person(email: str, at: str) -> dict:
        e = out.setdefault(email, {"email": email, "name": None, "company": None, "ways": [], "first": at, "last": at,
                                   "source": None, "attribution": None, "agents": set(), "codes": [], "plan": None,
                                   "state": None, "hosted": None, "mrr": 0, "paid": False, "trial_ends": None,
                                   "computers": 0, "os": set(), "version": None, "devices": 0, "page_views": 0,
                                   "notes": []})
        e["first"], e["last"] = min(e["first"], at), max(e["last"], at)
        return e

    def way(e, w):
        if w not in e["ways"]:
            e["ways"].append(w)

    with db() as c:
        for r in c.execute("SELECT * FROM registrations ORDER BY created_at"):
            e = person(r["email"], r["created_at"])
            way(e, "pip")
            e["name"], e["company"] = r["name"] or e["name"], r["company"] or e["company"]
            e["source"] = e["source"] or r["ref"]
            e["agents"] |= set(json.loads(r["agents"] or "[]"))
            e["computers"] += 1
            e["os"].add((r["os"] or "").split(" ")[0] or "unknown")
            e["version"] = r["version"] or e["version"]
            e["last"] = max(e["last"], r["last_at"] or "")
        pilots = [dict(r) for r in c.execute("SELECT * FROM pilots WHERE code != ? ORDER BY created_at", (COMMUNITY_CODE,))]
        for p in pilots:
            m = _EMAIL_IN.search(p["contact"] or "")
            email = (p["email"] or (m.group(0) if m else "")).strip().lower()
            if not email:
                continue
            e = person(email, p["created_at"])
            note = p["note"] or ""
            if note == "first run":
                way(e, "pip")
                e["name"] = e["name"] or p["contact"]
            else:
                way(e, ("hosted" if p["hosted"] else "signup") if note.startswith("signup") else "pilot")
                contact = (p["contact"] or "").split(" · ")[0].strip()
                e["name"] = e["name"] or (contact if contact and "@" not in contact else None)
                e["company"] = e["company"] or p["company"]
                if not note.startswith("signup") and note:
                    e["notes"].append(note)
            e["codes"].append(p["code"])
            e["source"] = e["source"] or p.get("source")
            e["attribution"] = e["attribution"] or (json.loads(p["attribution"]) if p.get("attribution") else None)
            e["agents"] |= set(json.loads(p["uses_agents"] or "[]"))
            e["plan"] = p["plan"] or e["plan"]
            e["state"] = p["state"] or e["state"]
            e["hosted"] = p["subdomain"] or e["hosted"]
            e["mrr"] += p["mrr"] or 0
            e["paid"] = e["paid"] or bool(p["paid_once"] or p["paying_since"] or p["mrr"])
            e["trial_ends"] = p["trial_ends"] or e["trial_ends"]
            e["page_views"] += p["page_views"] or 0
            if p["last_view"]:
                e["last"] = max(e["last"], p["last_view"])
        for r in c.execute("SELECT * FROM team_requests ORDER BY created_at"):
            email = (r["email"] or "").strip().lower()
            if not email:
                continue
            e = person(email, r["created_at"])
            way(e, "demo request")
            e["name"], e["company"] = e["name"] or r["name"], e["company"] or r["company"]
            e["source"] = e["source"] or r["source"] or None
            e["attribution"] = e["attribution"] or (json.loads(r["attribution"]) if r["attribution"] else None)
            if r["team_size"]:
                e["notes"].append(f"team of {r['team_size']}")
            if r["note"]:
                e["notes"].append(r["note"])
        # what their installs did: every install under one of their pilot codes (a hosted gateway is one)
        code_of = {code: email for email, e in out.items() for code in e["codes"]}
        installs = [dict(r) for r in c.execute("SELECT install_id, code, last_seen, total_events, connected, left_at "
                                                "FROM installs")]
        mine = {i["install_id"]: code_of[i["code"]] for i in installs if i["code"] in code_of}
        for i in installs:
            if i["install_id"] not in mine:
                continue
            e = out[mine[i["install_id"]]]
            e["actions"] = e.get("actions", 0) + (i["total_events"] or 0)
            e["sharing"] = e.get("sharing", 0) + (i["left_at"] is None)
            if i["last_seen"]:
                e["last_active"] = max(e.get("last_active") or "", i["last_seen"])
                e["last"] = max(e["last"], i["last_seen"])
            e["agents"] |= set(json.loads(i["connected"] or "[]") if (i["connected"] or "").startswith("[") else [])
        for iid, day, counts in c.execute("SELECT install_id, day, counts FROM days WHERE day >= ?", (week,)):
            if iid in mine:
                n = json.loads(counts)
                e = out[mine[iid]]
                e["actions_7d"] = e.get("actions_7d", 0) + _int(n.get("events"))
                e["held_7d"] = e.get("held_7d", 0) + _int(n.get("held"))
                e["blocked_7d"] = e.get("blocked_7d", 0) + _int(n.get("blocked")) + _int(n.get("rejected"))
                if _int(n.get("events")):
                    e["active_days_7d"] = e.get("active_days_7d", 0) + 1
        for d in c.execute("SELECT code, last_seen FROM devices"):
            if d["code"] in code_of:
                e = out[code_of[d["code"]]]
                e["devices"] += 1
                if d["last_seen"]:
                    e["last"] = max(e["last"], d["last_seen"])
    rows = []
    for e in out.values():
        rows.append({**e, "agents": sorted(a for a in e["agents"] if isinstance(a, str)), "os": sorted(e["os"]),
                     "actions": e.get("actions", 0), "actions_7d": e.get("actions_7d", 0), "held_7d": e.get("held_7d", 0),
                     "blocked_7d": e.get("blocked_7d", 0), "active_days_7d": e.get("active_days_7d", 0),
                     "sharing": e.get("sharing", 0), "last_active": e.get("last_active")})
    rows.sort(key=lambda e: e["first"], reverse=True)
    return {"people": rows, "total": len(rows), "paying": sum(1 for e in rows if e["paid"]),
            "active_7d": sum(1 for e in rows if e["actions_7d"]),
            "new_7d": sum(1 for e in rows if e["first"][:10] >= week)}


@app.post("/v1/pilot/leave")
def leave(j: PingIn | JoinIn):
    with _lock, db() as c:
        c.execute("UPDATE installs SET left_at=? WHERE install_id=?", (now(), j.install_id))
    return {"ok": True}


def _int(v) -> int:
    try:
        return max(0, min(int(v), 10 ** 9))
    except (TypeError, ValueError):
        return 0


@app.post("/v1/ping")
def ping(request: Request, raw: bytes = Depends(_ping_body)):
    p = PingIn.model_validate_json(raw)
    u = p.usage
    # the 14 days the dashboard shows (and tomorrow, for a clock ahead), each count capped: a gateway sends 7 days
    today = datetime.now(timezone.utc).date()
    window = {(today - timedelta(days=i)).isoformat() for i in range(-1, 15)}
    raw_days = u.get("days") if isinstance(u.get("days"), dict) else {}
    days = {d: {str(k)[:30]: min(_int(v), DAY_CAP) for k, v in list(cnt.items())[:30]} for d, cnt in raw_days.items()
            if str(d) in window and isinstance(cnt, dict)}
    clip = lambda m, n=30: json.dumps({str(k)[:60]: _int(v) for k, v in list((m or {}).items())[:n]})
    with _lock, db() as c:
        _pilot(c, p.code, request)
        if not c.execute("SELECT 1 FROM installs WHERE install_id=? AND left_at IS NULL", (p.install_id,)).fetchone():
            raise HTTPException(403, "this install hasn't joined (or has left) the pilot")
        connected = u.get("connected")
        connected = json.dumps([str(a)[:40] for a in connected[:20]]) if isinstance(connected, list) else None
        lat = u.get("latency_ms") if isinstance(u.get("latency_ms"), dict) else {}
        lat = json.dumps({k: float(lat[k]) for k in ("p50", "p95", "p99", "n")
                          if isinstance(lat.get(k), (int, float))}) if lat else None
        c.execute("UPDATE installs SET latency=? WHERE install_id=?", (lat, p.install_id))
        c.execute("""UPDATE installs SET last_seen=?, version=?, os=?, mode=?, rules=?, agents=?, rules_hit=?,
                     total_events=?, first_event=?, connected=? WHERE install_id=?""",
                  (now(), str(u.get("version", ""))[:40], str(u.get("os", ""))[:80], str(u.get("mode", ""))[:20],
                   _int(u.get("rules")), clip(u.get("agents")), clip(u.get("rules_hit")), _int(u.get("total_events")),
                   str(u.get("first_event", ""))[:10], connected, p.install_id))
        for d, cnt in days.items():
            c.execute("INSERT OR REPLACE INTO days (install_id, day, counts) VALUES (?,?,?)", (p.install_id, d, json.dumps(cnt)))
        if isinstance(u.get("catches"), list):
            c.execute("DELETE FROM catches WHERE install_id=?", (p.install_id,))
            c.executemany("INSERT INTO catches (install_id, t, data) VALUES (?,?,?)",
                          [(p.install_id, x["t"], json.dumps(x)) for x in map(_catch, u["catches"][:60]) if x])
        lead = lead_check(c, p.install_id)
    if lead:
        notify(lead)
    return {"ok": True}


# A lead the product found on its own: an install used on LEAD_DAYS of the last 14 days, with LEAD_ACTIONS agent
# actions in the last 7. It becomes a card in the CRM (lane "Product leads") and a message to you, once per install.
LEAD_DAYS = int(os.getenv("INSIGHTS_LEAD_DAYS", "5"))
LEAD_ACTIONS = int(os.getenv("INSIGHTS_LEAD_ACTIONS", "100"))


def lead_check(c, install_id: str) -> str | None:
    if c.execute("SELECT 1 FROM settings WHERE key=?", (f"lead:{install_id}",)).fetchone():
        return None
    today = datetime.now(timezone.utc).date()
    two_weeks, week = (today - timedelta(days=13)).isoformat(), (today - timedelta(days=6)).isoformat()
    active = actions = 0
    for day, counts in c.execute("SELECT day, counts FROM days WHERE install_id=? AND day >= ?", (install_id, two_weeks)):
        n = _int(json.loads(counts).get("events"))
        active += n > 0
        actions += n if day >= week else 0
    if active < LEAD_DAYS or actions < LEAD_ACTIONS:
        return None
    i = c.execute("SELECT i.code, i.ref, i.agents, p.company, p.contact, p.email FROM installs i "
                  "LEFT JOIN pilots p ON p.code = i.code WHERE i.install_id=?", (install_id,)).fetchone()
    community = i["code"] == COMMUNITY_CODE
    who = f"An install from {i['ref'] or 'an unknown source'}" if community else (i["contact"] or i["company"])
    name = f"Active install {install_id[:6]}" if community else (i["company"] or who)
    said = (f"Used on {active} of the last 14 days, {actions} agent actions in the last 7. "
            f"Agents: {', '.join(json.loads(i['agents'] or '{}')) or 'not reported'}.")
    import pipeline
    pipeline.upsert(c, name, {"name": name, "org": (who if not community else "")[:160], "lane": "Product leads",
                              "stage": "Active on its own", "signal": "using", "said": said,
                              "next": "Reach out: ask how the team uses it and offer the Team plan.",
                              "pilot_code": "" if community else i["code"], "talked": 0}, "product", now())
    c.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (f"lead:{install_id}", now()))
    return f"Squidbrake lead: {who} ({name}) is using it on its own: {said} See {PUBLIC_URL}/admin#crm"


# ---- the funnel: from sign-up to paying, last N days
@app.get("/v1/admin/funnel", dependencies=[Depends(admin)])
def funnel(days: int = 30):
    days = max(1, min(days, 365))
    today = datetime.now(timezone.utc).date()
    since, week = (today - timedelta(days=days - 1)).isoformat(), (today - timedelta(days=6)).isoformat()
    with db() as c:
        signups = c.execute("SELECT COUNT(*) FROM pilots WHERE created_at >= ? AND note LIKE 'signup%'", (since,)).fetchone()[0]
        invited = c.execute("SELECT COUNT(*) FROM pilots WHERE created_at >= ? AND note LIKE '%from invite%'", (since,)).fetchone()[0]
        joined = {r[0]: r[1] for r in c.execute("SELECT install_id, joined_at FROM installs WHERE joined_at >= ?", (since,))}
        first_catch = {iid: t for iid, t in c.execute("SELECT install_id, MIN(t) FROM catches GROUP BY install_id")
                       if iid in joined}
        when = lambda t: datetime.fromisoformat(str(t).replace("Z", "+00:00")).replace(tzinfo=timezone.utc)
        quick = sum(1 for iid, t in first_catch.items() if when(t) - when(joined[iid][:19]) <= timedelta(days=1))
        # every step below is about the installs that joined in these days, so each is a share of the one before
        used = {iid for iid, counts in c.execute("SELECT install_id, counts FROM days") if iid in joined
                and _int(json.loads(counts).get("events"))}
        active = {iid for iid, counts in c.execute("SELECT install_id, counts FROM days WHERE day >= ?", (week,))
                  if iid in joined and _int(json.loads(counts).get("events"))}
        trials = c.execute("SELECT COUNT(*) FROM pilots WHERE plan='team' AND COALESCE(mrr, 0) = 0").fetchone()[0]
        paying, mrr = c.execute("SELECT COUNT(*), COALESCE(SUM(mrr), 0) FROM pilots WHERE mrr > 0").fetchone()
        leads = {k[5:] for (k,) in c.execute("SELECT key FROM settings WHERE key LIKE 'lead:%'")} & active
    # sign-ups are pilots, not installs, and Team trials and payers are teams: counted apart, not as funnel steps
    return {"days": days, "signups": signups, "first_catch_within_a_day": quick, "invited": invited, "trials": trials,
            "paying": paying, "steps": [
        {"step": "Installed", "n": len(joined)}, {"step": "Used it", "n": len(used | active)},
        {"step": "Active this week", "n": len(active)}, {"step": "Became a lead", "n": len(leads)}], "mrr": mrr}


DAY_CAP = 100_000      # actions in one day from one install: far above real use, low enough not to swamp the totals
CATCH_TEXT = {"agent": 40, "tool": 60, "program": 30, "category": 20, "rule": 80, "why": 100, "outcome": 20}


def _catch(x) -> dict | None:
    """Only the fields a gateway is meant to send (pilot.py), each short: nothing else is stored."""
    if not isinstance(x, dict) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", str(x.get("t", ""))):
        return None
    out = {"t": x["t"]} | {k: str(x[k])[:n] for k, n in CATCH_TEXT.items() if x.get(k) not in (None, "")}
    if isinstance(x.get("decide_s"), int) and 0 <= x["decide_s"] < 10**7:
        out["decide_s"] = x["decide_s"]
    saved = x.get("saved") if isinstance(x.get("saved"), dict) else {}
    out["saved"] = {str(k)[:20]: _int(v) for k, v in list(saved.items())[:5] if re.fullmatch(r"[a-z ]{1,20}", str(k))}
    return out


# --------------------------------------------------------------------------- admin

class PilotIn(BaseModel):
    company: str = Field(min_length=1, max_length=80)
    contact: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=500)
    hosted: bool = False


def _hosted_slot(c, slug: str, full: str) -> str:
    """A subdomain for a new hosted gateway (provision.py starts it), if the server has room for one."""
    if not HOSTED_DOMAIN:
        raise HTTPException(400, "hosted pilots need HOSTED_DOMAIN set on the insights server")
    if c.execute(f"SELECT COUNT(*) FROM pilots WHERE {LIVE}").fetchone()[0] >= HOSTED_MAX:
        raise HTTPException(409, full)
    return _subdomain(c, slug)


def dashboard_url(subdomain: str | None) -> str | None:
    return f"https://{subdomain}.{HOSTED_DOMAIN}" if subdomain and HOSTED_DOMAIN else None


@app.post("/v1/admin/pilots", dependencies=[Depends(admin)])
def create_pilot(p: PilotIn, request: Request):
    slug = re.sub(r"[^a-z0-9]+", "-", p.company.lower()).strip("-")[:20].strip("-") or "pilot"
    code = f"{slug}-{secrets.token_hex(6)}"         # 48 random bits: the company's name is easy to guess, this isn't
    with _lock, db() as c:
        sub = _hosted_slot(c, slug, f"all {HOSTED_MAX} hosted slots are in use: delete one, or raise HOSTED_MAX "
                                    "if the server has the memory") if p.hosted else None
        c.execute("INSERT INTO pilots (code, company, contact, note, created_at, hosted, subdomain, state) VALUES (?,?,?,?,?,?,?,?)",
                  (code, p.company, p.contact, p.note, now(), int(p.hosted), sub, "requested" if p.hosted else None))
    return {"code": code, "link": f"{public_url(request)}/start/{code}", "dashboard": dashboard_url(sub)}


def _forget(c, code: str) -> None:
    """A deleted pilot goes, with its keys and computers. What its agents did stays: the day counts and catches are
    history (counts and program names only), so the all-time totals don't shrink when a pilot is deleted. Its installs
    are marked as left, so nothing counts them as in use."""
    c.execute("UPDATE installs SET left_at=COALESCE(left_at, ?) WHERE code=?", (now(), code))
    c.execute("DELETE FROM app_links WHERE code=?", (code,))
    c.execute("DELETE FROM devices WHERE code=?", (code,))
    c.execute("DELETE FROM daily_sent WHERE code=?", (code,))
    c.execute("DELETE FROM pilots WHERE code=?", (code,))


@app.delete("/v1/admin/pilots/{code}", dependencies=[Depends(admin)])
def delete_pilot(code: str):
    if code == COMMUNITY_CODE:
        raise HTTPException(400, "that's the code every opted-in install joins; it can't be deleted")
    with _lock, db() as c:
        p = c.execute("SELECT hosted FROM pilots WHERE code=?", (code,)).fetchone()
        if p and p["hosted"]:   # provision.py removes its gateway first, then the row goes
            c.execute("UPDATE pilots SET state='deleting', admin_key=NULL, agent_key=NULL WHERE code=?", (code,))
            return {"deleting": code}
        _forget(c, code)
    return {"deleted": code}


def _connected(c, code: str) -> bool:
    """An agent's action has reached this pilot's gateway (its counts arrive with the gateway's pings)."""
    return bool(c.execute("SELECT 1 FROM installs WHERE code=? AND COALESCE(total_events, 0) > 0", (code,)).fetchone())


def _app_alive(c, code: str) -> bool:
    """The Squidbrake app (desktop.py) on one of their computers checked in recently: it is installed and waiting for
    their agent, so the dashboard must stay up (asleep, their agent's actions would wait until it wakes)."""
    hours = RECLAIM_IDLE_HOURS or 24
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return bool(c.execute("SELECT 1 FROM devices WHERE code=? AND last_seen > ?", (code, since)).fetchone())


def _reclaim_unused(c) -> None:
    """Free the slot of a sign-up's hosted dashboard nobody used (see RECLAIM_KEYS_MINUTES): it goes to sleep."""
    t = datetime.now(timezone.utc)
    for p in c.execute(f"SELECT code, company, email, started_at, keys_revealed_at, keys_first_shown_at, rekey FROM pilots "
                       f"WHERE hosted=1 AND state='running' AND started_at IS NOT NULL AND {RECLAIMABLE}").fetchall():
        if p["rekey"] or _connected(c, p["code"]) or _app_alive(c, p["code"]):
            continue        # new keys on the way, an agent has used it, or the Squidbrake app is running: someone's there
        age = (t - datetime.fromisoformat(p["started_at"])).total_seconds()
        # Only a dashboard whose keys were NEVER taken: new keys (lost ones, or from the admin) clear keys_revealed_at
        # so the start page shows them, and must not make a dashboard in use look abandoned.
        never_taken = not p["keys_revealed_at"] and not p["keys_first_shown_at"]
        why = ("its keys weren't taken" if RECLAIM_KEYS_MINUTES and never_taken
               and age > RECLAIM_KEYS_MINUTES * 60 else
               "no agent connected" if RECLAIM_IDLE_HOURS and age > RECLAIM_IDLE_HOURS * 3600
               and not _connected(c, p["code"]) else "")
        if why:
            # its keys stay here (not yet taken: the start page still offers them after it wakes)
            c.execute("UPDATE pilots SET state='sleeping', slept_at=?, slept_why=? WHERE code=? AND state='running'",
                      (now(), why, p["code"]))
            notify(f"Squidbrake: put the hosted dashboard of {p['company']} ({p['email']}) to sleep: {why}. "
                   "Nothing is deleted; it wakes when they open their link.")


def _wake(c, code: str) -> bool:
    """A sleeping dashboard someone came back to: to the FRONT of the line (they're waiting on a page right now), so it
    starts on the next free slot, as it was. _start_waiting gives it a new started_at, so the reclaim timers start
    over. -> whether it was asleep."""
    woke = c.execute("UPDATE pilots SET state='waiting', queued_at=?, slept_at=NULL, slept_why=NULL "
                     "WHERE code=? AND hosted=1 AND state='sleeping'", (_front_of_line(c), code)).rowcount
    if woke:
        _start_waiting(c)                   # a free slot: starting now, not on provision.py's next round
    return bool(woke)


def _front_of_line(c) -> str:
    """A queued_at ahead of everyone in line: for someone waiting on a page right now (woken, or just paid)."""
    first = c.execute("SELECT MIN(queued_at) FROM pilots WHERE hosted=1 AND state='waiting' AND queued_at IS NOT NULL"
                      ).fetchone()[0]
    return ((datetime.fromisoformat(first) - timedelta(microseconds=1)) if first else datetime.now(timezone.utc)).isoformat()


def _awaiting_payment(p) -> bool:
    """A Starter/Pro sign-up whose dashboard waits for the first payment (not in line until then)."""
    return p["state"] == "waiting" and not p["queued_at"] and p["plan"] in PAY_FIRST and not p["mrr"]


def _start_waiting(c) -> None:
    """Hosted sign-ups that came in while every slot was taken: start the oldest ones as slots free up (nobody approves
    them by hand). Run each time provision.py asks what to do, so a freed slot is used on its next round (10 s).
    Only those in line (queued_at): a request from before self-serve sign-up (no queued_at) was never approved, and
    its email never proven, so it stays until you delete it or put it in line from the admin."""
    free = HOSTED_MAX - c.execute(f"SELECT COUNT(*) FROM pilots WHERE {LIVE}").fetchone()[0]
    if free <= 0:
        return
    for r in c.execute("SELECT code FROM pilots WHERE hosted=1 AND state='waiting' AND queued_at IS NOT NULL "
                       "ORDER BY queued_at LIMIT ?", (free,)).fetchall():
        c.execute("UPDATE pilots SET state='requested', started_at=? WHERE code=? AND state='waiting'", (now(), r["code"]))


@app.post("/v1/admin/pilots/{code}/queue", dependencies=[Depends(admin)])
def queue_old_request(code: str):
    """An old hosted request (from before self-serve sign-up) you decided to keep: it joins the end of the line."""
    with _lock, db() as c:
        last = c.execute("SELECT MAX(queued_at) FROM pilots").fetchone()[0]
        t = datetime.now(timezone.utc).isoformat()
        if last and t <= last:                      # strictly after the last one in line (see signup)
            t = (datetime.fromisoformat(last) + timedelta(microseconds=1)).isoformat()
        if not c.execute("UPDATE pilots SET queued_at=? WHERE code=? AND hosted=1 AND state='waiting' AND queued_at IS NULL",
                         (t, code)).rowcount:
            raise HTTPException(404, "no old hosted request with that code")
    return {"ok": True}


@app.post("/v1/admin/pilots/{code}/wake", dependencies=[Depends(admin)])
def admin_wake(code: str):
    """Wake a sleeping hosted dashboard from the admin (e.g. before a call with them)."""
    with _lock, db() as c:
        if not _wake(c, code):
            raise HTTPException(409, "that dashboard isn't asleep")
    return {"ok": True}


@app.post("/v1/admin/pilots/{code}/new-keys", dependencies=[Depends(admin)])
def new_keys(code: str):
    """A founder lost their keys: provision.py makes new ones, and their start page shows them once more."""
    with _lock, db() as c:
        if not c.execute("UPDATE pilots SET rekey=1 WHERE code=? AND hosted=1 AND state='running'", (code,)).rowcount:
            raise HTTPException(409, "only a hosted pilot whose dashboard is running can get new keys")
    return {"ok": True}


# ---- what Docker really has on the server (provision.py reports it every minute), for the admin's Container column

class ContainerIn(BaseModel):
    name: str = Field(max_length=80)
    pilot: str = Field(default="", max_length=60)
    state: str = Field(default="", max_length=20)       # running / exited / created / restarting / dead
    status: str = Field(default="", max_length=80)      # "Up 2 days", "Exited (0) 3 hours ago"
    created: str = Field(default="", max_length=60)
    mem: str = Field(default="", max_length=40)         # "84.2MiB / 192MiB"


class ContainersIn(BaseModel):
    containers: list[ContainerIn] = Field(default_factory=list, max_length=2000)


@app.post("/v1/admin/containers", dependencies=[Depends(admin)])
def containers_report(b: ContainersIn):
    with _lock, db() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('containers', ?)",
                  (json.dumps({"reported_at": now(), "containers": [x.model_dump() for x in b.containers]}),))
        # removals asked for that are done (the container is gone) are forgotten
        names = {x.name for x in b.containers}
        asked = [n for n in _remove_asked(c) if n in names]
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('remove_containers', ?)", (json.dumps(asked),))
    return {"ok": True}


def _containers(c) -> dict:
    row = c.execute("SELECT value FROM settings WHERE key='containers'").fetchone()
    return json.loads(row[0]) if row else {}


def _remove_asked(c) -> list[str]:
    row = c.execute("SELECT value FROM settings WHERE key='remove_containers'").fetchone()
    return json.loads(row[0]) if row else []


def _container_of(p: dict, report: dict) -> dict | None:
    """This hosted pilot's container as Docker last reported it, and whether that is what it should be."""
    if not p.get("hosted") or not p.get("subdomain") or not report:
        return None
    name = "sbp-" + p["subdomain"]
    got = next((x for x in report.get("containers", []) if x["name"] == name), None)
    want = {"running": "running", "requested": "running", "failed": "running", "sleeping": "exited",
            "waiting": None, "deleting": None}.get(p.get("state"), "running")
    ok = (got is None) if want is None else bool(got and got["state"] == want)
    return {**(got or {}), "name": name, "exists": bool(got), "ok": ok}


def _orphans(pilots: list[dict], report: dict) -> list[dict]:
    """Containers of hosted dashboards that no pilot has any more: nothing else would ever remove them."""
    mine = {"sbp-" + p["subdomain"] for p in pilots if p.get("hosted") and p.get("subdomain")}
    return [x for x in report.get("containers", []) if x["name"] not in mine]


@app.post("/v1/admin/containers/{name}/remove", dependencies=[Depends(admin)])
def remove_container(name: str):
    """A leftover container (no pilot has it): provision.py removes it and its data volume on its next round."""
    with _lock, db() as c:
        pilots = [dict(r) for r in c.execute("SELECT hosted, subdomain FROM pilots")]
        if not any(x["name"] == name for x in _orphans(pilots, _containers(c))):
            raise HTTPException(409, "that container belongs to a pilot (delete the pilot instead) or isn't there")
        asked = _remove_asked(c)
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('remove_containers', ?)",
                  (json.dumps(sorted(set(asked) | {name})),))
    return {"ok": True}


# ---- hosted gateways: provision.py (on the server, with Docker) asks what to do and reports back

@app.get("/v1/admin/provision", dependencies=[Depends(admin)])
def provision_queue():
    with _lock, db() as c:
        _reclaim_unused(c)
        _start_waiting(c)
        # keys_ready: the keys arrived here (and may since have been shown to the founder and forgotten)
        rows = c.execute("SELECT code, company, subdomain, state, plan, trial_ends, mrr, rekey, "
                         "(admin_key IS NOT NULL OR keys_revealed_at IS NOT NULL) AS keys_ready "
                         "FROM pilots WHERE hosted=1").fetchall()
        minting: dict[str, list] = {}
        for r in c.execute("SELECT id_hash, code, device FROM app_links WHERE state='minting'").fetchall():
            minting.setdefault(r["code"], []).append({"id": r["id_hash"], "device": r["device"]})
        remove = _remove_asked(c)
    return {"domain": HOSTED_DOMAIN, "remove_containers": remove,
            "pilots": [dict(r) | {"keys_ready": bool(r["keys_ready"]), "rekey": bool(r["rekey"]),
                                                          "app_links": minting.get(r["code"], []),
                                                          "dashboard": dashboard_url(r["subdomain"]),
                                                          "license": _license_for(r)} for r in rows]}


@app.post("/v1/admin/pilots/{code}/license", dependencies=[Depends(admin)])
def pilot_license(code: str, days: int = Query(365, ge=1, le=1100)):
    """A Team plan license for a pilot's own (self-hosted) gateway: `squidbrake license set LICENSE`."""
    with db() as c:
        p = c.execute("SELECT company FROM pilots WHERE code=?", (code,)).fetchone()
    if not p:
        raise HTTPException(404)
    expires = (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()
    token = issue_license(p["company"], expires)
    if not token:
        raise HTTPException(400, "set INSIGHTS_LICENSE_SECRET on the server to issue licenses")
    return {"license": token, "org": p["company"], "expires": expires}


class ProvisionedIn(BaseModel):
    code: str
    state: str = Field(pattern="^(running|failed|deleted)$")
    admin_key: str | None = Field(default=None, max_length=120)
    agent_key: str | None = Field(default=None, max_length=120)
    error: str | None = Field(default=None, max_length=1000)


@app.post("/v1/admin/provisioned", dependencies=[Depends(admin)])
def provisioned(p: ProvisionedIn):
    with _lock, db() as c:
        if p.state == "deleted":
            _forget(c, p.code)
        elif p.state == "running":
            # New keys (a recreated gateway) replace the old ones, so the start page shows them again
            c.execute("UPDATE pilots SET state='running', error=NULL, admin_key=COALESCE(?, admin_key), "
                      "agent_key=COALESCE(?, agent_key), keys_revealed_at=CASE WHEN ? IS NULL THEN keys_revealed_at END, "
                      "rekey=CASE WHEN ? IS NULL THEN rekey ELSE 0 END "
                      "WHERE code=? AND state != 'deleting'", (p.admin_key, p.agent_key, p.admin_key, p.admin_key, p.code))
        else:
            c.execute("UPDATE pilots SET state='failed', error=? WHERE code=?", (p.error, p.code))
    return {"ok": True}


@app.get("/v1/caddy/ask")
def caddy_ask(domain: str = ""):
    """Caddy asks before getting a certificate for <sub>.HOSTED_DOMAIN: only for hosted pilots that exist."""
    sub = domain.removesuffix("." + HOSTED_DOMAIN) if HOSTED_DOMAIN and domain.endswith("." + HOSTED_DOMAIN) else None
    with db() as c:
        ok = bool(sub) and c.execute("SELECT 1 FROM pilots WHERE subdomain=? AND state IN ('requested','running','sleeping')",
                                     (sub,)).fetchone()
    if not ok:
        raise HTTPException(404)
    return {"ok": True}


@app.get("/v1/pilot/{code}/status")
def pilot_status(code: str, request: Request):
    """Polled by the start page while a hosted dashboard is being set up."""
    _guessing(request)
    with db() as c:
        p = c.execute("SELECT state, admin_key, keys_revealed_at, rekey, COALESCE(queued_at, created_at) AS q, queued_at, "
                      "plan, mrr FROM pilots WHERE code=? AND hosted=1", (code,)).fetchone()
        if not p:
            _missed(request)
            raise HTTPException(404)
        ahead = c.execute("SELECT COUNT(*) FROM pilots WHERE hosted=1 AND state='waiting' AND "
                          "queued_at IS NOT NULL AND queued_at < ?", (p["q"],)).fetchone()[0] if p["state"] == "waiting" else 0
        connected = _connected(c, code)
        apps = [r[0] for r in c.execute("SELECT name FROM devices WHERE code=? ORDER BY created_at", (code,))]
    return {"state": p["state"], "keys_ready": bool(p["admin_key"]), "keys_shown": bool(p["keys_revealed_at"]),
            "rekey": bool(p["rekey"]), "connected": connected, "ahead": ahead, "apps": apps,
            "pay_first": _awaiting_payment(p)}


@app.post("/v1/pilot/{code}/wake")
def pilot_wake(code: str, request: Request):
    """The start page, opened again for a dashboard that went to sleep: wake it."""
    _guessing(request)
    with _lock, db() as c:
        if not c.execute("SELECT 1 FROM pilots WHERE code=? AND hosted=1", (code,)).fetchone():
            _missed(request)
            raise HTTPException(404)
        _wake(c, code)
    return pilot_status(code, request)


def _by_subdomain(c, sub: str):
    return c.execute("SELECT code, state, subdomain, COALESCE(queued_at, created_at) AS q FROM pilots "
                     "WHERE subdomain=? AND hosted=1", (sub.lower(),)).fetchone() if SUB_RE.match(sub or "") else None


@app.post("/v1/wake/{sub}")
def wake_by_address(sub: str, request: Request):
    """Someone opened <sub>.HOSTED_DOMAIN while its gateway sleeps (Caddy sends them to /wake/<sub>): wake it.
    The address is public anyway (DNS, its certificate), so this only says how far along it is: never a key or the
    start link. Waking a dashboard nobody uses costs a slot until the reclaim timers put it back to sleep."""
    _guessing(request)
    with _lock, db() as c:
        p = _by_subdomain(c, sub)
        if not p:
            _missed(request)
            raise HTTPException(404)
        _wake(c, p["code"])
        p = _by_subdomain(c, sub)
        ahead = c.execute("SELECT COUNT(*) FROM pilots WHERE hosted=1 AND state='waiting' AND queued_at IS NOT NULL "
                          "AND queued_at < ?", (p["q"],)).fetchone()[0] if p["state"] == "waiting" else 0
    return {"state": p["state"], "ahead": ahead, "dashboard": dashboard_url(p["subdomain"])}


@app.get("/wake/{sub}", include_in_schema=False)
def wake_page(sub: str):
    return HTMLResponse(PAGE("wake.html"), headers={"Cache-Control": "no-store"})


@app.post("/v1/pilot/{code}/wake")
def pilot_wake(code: str, request: Request):
    """The start page, opened again for a dashboard that went to sleep: wake it."""
    _guessing(request)
    with _lock, db() as c:
        if not c.execute("SELECT 1 FROM pilots WHERE code=? AND hosted=1", (code,)).fetchone():
            _missed(request)
            raise HTTPException(404)
        _wake(c, code)
    return pilot_status(code, request)


def _by_subdomain(c, sub: str):
    return c.execute("SELECT code, state, subdomain, COALESCE(queued_at, created_at) AS q FROM pilots "
                     "WHERE subdomain=? AND hosted=1", (sub.lower(),)).fetchone() if SUB_RE.match(sub or "") else None


@app.post("/v1/wake/{sub}")
def wake_by_address(sub: str, request: Request):
    """Someone opened <sub>.HOSTED_DOMAIN while its gateway sleeps (Caddy sends them to /wake/<sub>): wake it.
    The address is public anyway (DNS, its certificate), so this only says how far along it is: never a key or the
    start link. Waking a dashboard nobody uses costs a slot until the reclaim timers put it back to sleep."""
    _guessing(request)
    with _lock, db() as c:
        p = _by_subdomain(c, sub)
        if not p:
            _missed(request)
            raise HTTPException(404)
        _wake(c, p["code"])
        p = _by_subdomain(c, sub)
        ahead = c.execute("SELECT COUNT(*) FROM pilots WHERE hosted=1 AND state='waiting' AND queued_at IS NOT NULL "
                          "AND queued_at < ?", (p["q"],)).fetchone()[0] if p["state"] == "waiting" else 0
    return {"state": p["state"], "ahead": ahead, "dashboard": dashboard_url(p["subdomain"])}


@app.get("/wake/{sub}", include_in_schema=False)
def wake_page(sub: str):
    return HTMLResponse(PAGE("wake.html"), headers={"Cache-Control": "no-store"})


PREVIEW_BOTS = re.compile(r"bot|crawl|spider|preview|facebookexternalhit|slack|whatsapp|telegram|discord|skype|"
                          r"linkedin|embedly|headless|lighthouse|python-|curl|wget|go-http|okhttp", re.I)


class SeenIn(BaseModel):
    tz: str = Field(default="", max_length=64)    # the browser's time zone, e.g. "Asia/Kolkata"


def valid_tz(tz: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}", tz or ""):
        return None
    try:
        ZoneInfo(tz)
        return tz
    except Exception:                                   # noqa: BLE001  (unknown name, or no time zone data)
        return None


@app.post("/v1/pilot/{code}/seen")
def pilot_seen(code: str, request: Request, s: SeenIn | None = None):
    """The start page, open in a browser: one view, and the time zone the daily email goes out in. Link previews and
    scanners don't run the page, or say what they are."""
    if not CODE_RE.match(code) or PREVIEW_BOTS.search(request.headers.get("user-agent", "")):
        return {"ok": False}
    tz = valid_tz(s.tz) if s else None
    with _lock, db() as c:
        c.execute("UPDATE pilots SET page_views=page_views+1, first_view=COALESCE(first_view, ?), last_view=?, "
                  "tz=COALESCE(?, tz) WHERE code=?", (now(), now(), tz, code))
    return {"ok": True}


# Lost keys, asked for by the person themselves: NEW_KEYS_PER_HOUR per pilot, only after signing in again with the
# email on file (/signup?new_keys=1, Supabase). The start page link alone is never enough: anyone it was forwarded to
# could otherwise take over the dashboard. Without Supabase sign-in, you make new keys from the admin.
# provision.py then makes a new admin key (the old ones stop working) and adds an agent key (connected agents keep
# working), and the start page shows them once.
NEW_KEYS_PER_HOUR = int(os.getenv("INSIGHTS_NEW_KEYS_PER_HOUR", "3"))
_rekeys: dict[str, list[float]] = {}


def _ask_new_keys(c, code: str) -> None:
    t = time.time()
    recent = [x for x in _rekeys.get(code, []) if t - x < 3600]
    if len(recent) >= NEW_KEYS_PER_HOUR:
        raise HTTPException(429, f"new keys were made {NEW_KEYS_PER_HOUR} times in the last hour: try again later, "
                                 "or write to pulkit@squidbrake.com")
    if not c.execute("UPDATE pilots SET rekey=1 WHERE code=? AND hosted=1 AND state='running' AND admin_key IS NULL",
                     (code,)).rowcount:
        raise HTTPException(409, "your dashboard isn't running yet, or your keys are still waiting on your start page")
    _rekeys[code] = recent + [t]


@app.post("/v1/pilot/{code}/keys")
def reveal_keys(code: str, request: Request):
    """The founder's keys for their hosted gateway, shown once on their start page and then forgotten here."""
    _guessing(request)
    with _lock, db() as c:
        p = c.execute("SELECT * FROM pilots WHERE code=? AND hosted=1", (code,)).fetchone()
        if not p:
            _missed(request)
            raise HTTPException(404)
        if not p["admin_key"]:
            raise HTTPException(409, "already shown" if p["keys_revealed_at"] else "your dashboard is still being set up")
        c.execute("UPDATE pilots SET admin_key=NULL, agent_key=NULL, keys_revealed_at=?, "
                  "keys_first_shown_at=COALESCE(keys_first_shown_at, ?) WHERE code=?", (now(), now(), code))
    return {"dashboard": dashboard_url(p["subdomain"]), "admin_key": p["admin_key"], "agent_key": p["agent_key"]}


# Lost keys, one click: the start page asks, and Supabase emails a sign-in link to the address on file (never one the
# request names). Opening it lands on /signup?new_keys=1, which proves the email and asks for new keys (_ask_new_keys).
# By the start page's code only: by dashboard address, anyone could have mail sent to its owner.
_recovers: dict[str, list[float]] = {}


@app.post("/v1/recover")
def recover(request: Request, code: str = Query(max_length=60)):
    if not SUPABASE_URL:
        raise HTTPException(409, "write to pulkit@squidbrake.com and we'll make new keys for you")
    if not _rate(_recovers, request, 5):
        raise HTTPException(429, "too many tries from here: try again in an hour")
    with db() as c:
        p = c.execute("SELECT code, email FROM pilots WHERE hosted=1 AND email IS NOT NULL AND email != '' AND code=?",
                      (code,)).fetchone()
    if not p:
        return {"ok": True}
    _limit(_rekeys, "mail:" + p["code"], NEW_KEYS_PER_HOUR, 3600, "emails for this dashboard")   # one inbox, not a mail cannon
    back = quote(f"{public_url(request)}/signup?new_keys=1", safe="")
    if _supabase_post(f"/auth/v1/otp?redirect_to={back}", {"email": p["email"], "create_user": True}) is None:
        raise HTTPException(502, "couldn't send the email just now: try again in a minute, or write to pulkit@squidbrake.com")
    return {"ok": True}


# --------------------------------------------------------------------------- monthly usage (for plan limits)

def _month_ok(m: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m))


def monthly_usage(c, months: int) -> list[dict]:
    """Real actions (pilot.py is_real) per pilot and calendar month (UTC), from the daily counts its installs send
    (a hosted gateway is an install too). Counts from a gateway older than the "real" count are its actions of any
    kind, and say so (estimated)."""
    today = datetime.now(timezone.utc).date()
    y, m0 = divmod(today.year * 12 + today.month - 1 - (months - 1), 12)
    since = f"{y:04d}-{m0 + 1:02d}-01"
    out: dict[str, dict] = {}
    for r in c.execute("SELECT code, company, email, hosted, plan, mrr FROM pilots").fetchall():
        out[r["code"]] = {"code": r["code"], "company": r["company"], "email": r["email"], "hosted": bool(r["hosted"]),
                          "plan": r["plan"], "mrr": r["mrr"], "allowance": PLAN_ACTIONS.get(r["plan"] or ""), "months": {}}
    for code, day, counts in c.execute(
            "SELECT i.code, d.day, d.counts FROM days d JOIN installs i ON i.install_id = d.install_id "
            "WHERE d.day >= ?", (since,)).fetchall():
        month = day[:7]
        if code not in out or not _month_ok(month):
            continue
        try:
            cnt = json.loads(counts)
        except ValueError:
            continue
        m = out[code]["months"].setdefault(month, {"real": 0, "events": 0, "held": 0, "blocked": 0, "estimated": False})
        m["real"] += _int(cnt.get("real", cnt.get("events")))
        m["estimated"] |= "real" not in cnt
        for k in ("events", "held", "blocked"):
            m[k] += _int(cnt.get(k))
    for p in out.values():                  # extra actions are billed, never blocked: how many this month went over
        for m in p["months"].values() if p["allowance"] else ():
            m["over"] = max(0, m["real"] - p["allowance"])
    return [p for p in out.values() if p["months"]]


@app.get("/v1/admin/usage/monthly", dependencies=[Depends(admin)])
def usage_monthly(months: int = Query(6, ge=1, le=24)):
    with db() as c:
        pilots = monthly_usage(c, months)
    this = datetime.now(timezone.utc).strftime("%Y-%m")
    pilots.sort(key=lambda p: -p["months"].get(this, {}).get("real", 0))
    return {"this_month": this, "pilots": pilots}


SUMS = ("events", "allowed", "held", "approved", "rejected", "blocked", "timed_out", "failed", "would_block", "would_hold",
        "paused", "legit", "real")
# Blocks from an emergency stop a person switched on: not something a rule caught, so never counted as "stopped"
PAUSE_RULES = ("emergency-stop", "session-stop")


def _paused(x: dict) -> bool:
    return x.get("rule") in PAUSE_RULES


def _version(v: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", v or "")[:3]) or (0,)


def rule_approvals(caught: list[dict]) -> list[dict]:
    """Per rule: how many holds a person decided, and how many they approved. A rule whose 5+ holds were all
    approved is holding routine work: suggest letting it run."""
    by: dict[str, dict] = {}
    for x in caught:
        if x.get("outcome") in ("approved", "rejected") and x.get("rule") and not _paused(x):
            r = by.setdefault(x["rule"], {"rule": x["rule"], "decided": 0, "approved": 0})
            r["decided"] += 1
            r["approved"] += x["outcome"] == "approved"
    out = []
    for r in sorted(by.values(), key=lambda r: -r["decided"]):
        r["approve_pct"] = round(100 * r["approved"] / r["decided"])
        r["always_allowed"] = r["decided"] >= 5 and r["approved"] == r["decided"]
        out.append(r)
    return out


DELETED_PILOTS = "deleted-pilots"      # all_time's row for the counts of pilots that were deleted


@app.get("/v1/admin/all-time", dependencies=[Depends(admin)])
def all_time():
    """Every day's counts ever received, per pilot and in total (the overview shows the last 14 days)."""
    with db() as c:
        pilots = [dict(r) for r in c.execute("SELECT code, company FROM pilots")]
        code_of = dict(c.execute("SELECT install_id, code FROM installs"))
        days = c.execute("SELECT install_id, day, counts FROM days").fetchall()
    per: dict[str, dict] = {p["code"]: {"code": p["code"], "company": p["company"], "community": p["code"] == COMMUNITY_CODE,
                                        "days": set(), **{k: 0 for k in SUMS}} for p in pilots}
    by_day: dict[str, int] = {}
    for iid, day, counts in days:
        code = code_of.get(iid)
        if code is None:
            continue
        # a deleted pilot's days still count, together, as one row
        row = per.get(code) or per.setdefault(DELETED_PILOTS, {"code": DELETED_PILOTS, "company": "Deleted pilots",
                                                              "community": False, "days": set(), **{k: 0 for k in SUMS}})
        cnt = json.loads(counts)
        if row["code"] != COMMUNITY_CODE:
            by_day[day] = by_day.get(day, 0) + cnt.get("events", 0)
        for k in SUMS:
            row[k] += cnt.get(k, 0)
        if cnt.get("events"):
            row["days"].add(day)
    rows = []
    for r in per.values():
        active = sorted(r.pop("days"))
        rows.append({**r, "active_days": len(active), "first_day": active[0] if active else None,
                     "last_day": active[-1] if active else None})
    rows.sort(key=lambda r: -r["events"])
    total = lambda rs: {k: sum(r[k] for r in rs) for k in SUMS}
    named = [r for r in rows if not r["community"]]
    daily = []
    if by_day:      # every day from the first to today, quiet days as 0
        first, today = datetime.fromisoformat(min(by_day)).date(), datetime.now(timezone.utc).date()
        daily = [[(first + timedelta(days=i)).isoformat(), by_day.get((first + timedelta(days=i)).isoformat(), 0)]
                 for i in range((today - first).days + 1)]
    return {"pilots": rows, "pilots_total": total(named), "individuals_total": total([r for r in rows if r["community"]]),
            "pilots_daily": daily,
            "since": min((r["first_day"] for r in rows if r["first_day"]), default=None)}


def _monday(day: str) -> str:
    d = datetime.fromisoformat(day).date()
    return (d - timedelta(days=d.weekday())).isoformat()


@app.get("/v1/admin/retention", dependencies=[Depends(admin)])
def retention(unit: str = Query("pilots", pattern="^(pilots|individuals)$")):
    """Do they come back? Read-only, from the days table: a pilot (or, for individuals, an install) is active on a day
    its agents did at least one action. Weeks start on Monday (UTC); the current week is still running."""
    today = datetime.now(timezone.utc).date().isoformat()
    with db() as c:
        names = dict(c.execute("SELECT code, company FROM pilots"))
        code_of = dict(c.execute("SELECT install_id, code FROM installs"))
        days = c.execute("SELECT install_id, day, counts FROM days").fetchall()
    active: dict[str, set] = {}                  # unit -> its active days
    for iid, day, counts in days:
        code = code_of.get(iid)
        if code is None or code not in names or day > today or (code == COMMUNITY_CODE) != (unit == "individuals"):
            continue
        try:
            if not json.loads(counts).get("events"):
                continue
            _monday(day)
        except (ValueError, AttributeError):
            continue
        active.setdefault(iid if unit == "individuals" else code, set()).add(day)
    this_week = _monday(today)
    if not active:
        return {"unit": unit, "weeks": [], "current_week": this_week, "cohorts": [], "curve": [], "accounting": [],
                "units": [], "summary": {"ever_active": 0}}
    first = min(min(s) for s in active.values())
    weeks, w = [], datetime.fromisoformat(_monday(first)).date()
    while w.isoformat() <= this_week:
        weeks.append(w.isoformat()); w += timedelta(days=7)
    at = {wk: i for i, wk in enumerate(weeks)}
    week_days = {u: {} for u in active}          # unit -> week index -> days active that week
    for u, ds in active.items():
        for d in ds:
            i = at[_monday(d)]
            week_days[u][i] = week_days[u].get(i, 0) + 1
    start = {u: min(wd) for u, wd in week_days.items()}
    last = len(weeks) - 1                        # the current, unfinished week

    # cohorts: units by the week of their first action; then how many were active k weeks later
    cohorts = []
    for ci, wk in enumerate(weeks):
        members = [u for u in active if start[u] == ci]
        if members:
            cohorts.append({"week": wk, "size": len(members),
                            "active": [sum(1 for u in members if ci + k in week_days[u]) for k in range(last - ci + 1)]})
    # the curve: across cohorts, the share active k weeks after their first, finished weeks only
    curve = []
    for k in range(last):
        eligible = [u for u in active if start[u] + k < last]
        if not eligible:
            break
        back = sum(1 for u in eligible if start[u] + k in week_days[u])
        curve.append({"week": k, "pct": round(100 * back / len(eligible)), "active": back, "of": len(eligible)})
    # each week's actives: new, back from last week, back after a gap; and last week's actives that didn't come back
    accounting, prev = [], set()
    for i, wk in enumerate(weeks):
        now_on = {u for u in active if i in week_days[u]}
        new = {u for u in now_on if start[u] == i}
        days_on = sum(week_days[u][i] for u in now_on)
        accounting.append({"week": wk, "active": len(now_on), "new": len(new), "retained": len(now_on & prev),
                           "resurrected": len(now_on - prev - new), "churned": len(prev - now_on),
                           "days_per_active": round(days_on / len(now_on), 1) if now_on else 0})
        prev = now_on
    lifetimes = sorted(max(wd) - min(wd) + 1 for wd in week_days.values())
    summary = {"ever_active": len(active), "active_this_week": accounting[-1]["active"],
               "active_last_week": accounting[-2]["active"] if len(accounting) > 1 else 0,
               "week1": curve[1] if len(curve) > 1 else None, "week4": curve[4] if len(curve) > 4 else None,
               "median_weeks": lifetimes[len(lifetimes) // 2], "since": first}
    units = []                                   # per pilot only: individual installs stay anonymous (no names, no ids)
    if unit == "pilots":
        span = range(max(0, last - 11), last + 1)
        for u, ds in active.items():
            units.append({"name": names.get(u) or u, "first_day": min(ds), "last_day": max(ds), "active_days": len(ds),
                          "weeks": [week_days[u].get(i, 0) for i in span]})
        units.sort(key=lambda r: (r["last_day"], r["active_days"]), reverse=True)
    return {"unit": unit, "weeks": weeks, "current_week": this_week, "cohorts": cohorts, "curve": curve,
            "accounting": accounting, "units": units, "units_weeks": weeks[max(0, last - 11):], "summary": summary}


@app.get("/v1/admin/overview", dependencies=[Depends(admin)])
def overview(request: Request):
    today = datetime.now(timezone.utc).date()
    span = [(today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    with db() as c:
        pilots = [dict(r) for r in c.execute("SELECT * FROM pilots ORDER BY created_at DESC")]
        apps: dict[str, list[str]] = {}         # computers with the Squidbrake app, per pilot
        for r in c.execute("SELECT code, name FROM devices ORDER BY created_at"):
            apps.setdefault(r["code"], []).append(r["name"])
        report = _containers(c)
        installs = [dict(r) for r in c.execute("SELECT * FROM installs")]
        days = c.execute("SELECT install_id, day, counts FROM days WHERE day >= ?", (span[0],)).fetchall()
        caught: dict[str, list] = {}
        for iid, data in c.execute("SELECT install_id, data FROM catches"):
            caught.setdefault(iid, []).append(json.loads(data))
    by_install: dict[str, dict] = {}
    for iid, day, counts in days:
        by_install.setdefault(iid, {})[day] = json.loads(counts)
    latest = oss_numbers().get("latest_version") or ""
    t = datetime.now(timezone.utc)
    seen_within = lambda s, h: bool(s) and t - datetime.fromisoformat(s) < timedelta(hours=h)
    out, totals = [], {k: 0 for k in SUMS}
    for p in pilots:
        mine = [i for i in installs if i["code"] == p["code"]]
        daily = {d: {k: 0 for k in SUMS} for d in span}
        agents, hits = {}, {}
        for i in mine:
            for d, cnt in by_install.get(i["install_id"], {}).items():
                if d in daily:
                    for k in SUMS: daily[d][k] += cnt.get(k, 0)
            for k, v in json.loads(i["agents"] or "{}").items(): agents[k] = agents.get(k, 0) + v
            for k, v in json.loads(i["rules_hit"] or "{}").items(): hits[k] = hits.get(k, 0) + v
        week = {k: sum(daily[d][k] for d in span[-7:]) for k in SUMS}
        for k in SUMS: totals[k] += week[k]
        active = [i for i in mine if not i["left_at"]]
        known = [json.loads(i["connected"]) for i in active if i.get("connected")]
        connected = sorted({a for k in known for a in k}) if known else None
        active_days = [d for d in span if daily[d]["events"]]
        days_this_week = sum(1 for d in active_days if d in span[-7:])
        days_last_week = len(active_days) - days_this_week
        last = max((i["last_seen"] or "" for i in active), default="")
        ever_acted = sum(i["total_events"] or 0 for i in mine) > 0
        stage = ("left" if mine and not active else "active" if seen_within(last, 48) and week["events"] else
                 "quiet" if last and ever_acted else
                 "installed · agent not connected" if active and connected == [] else
                 "agent connected" if active and connected else
                 "installed" if active else "opened link" if p["page_views"] else "link sent")
        keys_waiting = bool(p.pop("admin_key", None)); p.pop("agent_key", None)   # never sent to the browser
        if p["hosted"]:
            # a hosted gateway reports on its own from the start, so the founder's progress is: opened the link ->
            # took their keys -> their agent's actions arrive
            ever = sum(i["total_events"] or 0 for i in mine)
            if p["state"] != "running":
                stage = {"requested": "setting up", "failed": "setup failed", "deleting": "deleting",
                         "sleeping": f"asleep ({p.get('slept_why') or 'unused'})",
                         "waiting": "in line for a slot" if p.get("queued_at") else
                         "waiting for payment" if p.get("plan") in PAY_FIRST else "old hosted request"}.get(p["state"], stage)
            elif not ever and apps.get(p["code"]):
                stage = "app signed in"
            elif not p["keys_revealed_at"]:
                stage = "opened link" if p["page_views"] else "link sent"
            elif not ever:
                stage = "keys taken"
        mine_caught = sorted((x for i in mine for x in caught.get(i["install_id"], [])), key=lambda x: x["t"], reverse=True)
        stopped = [x for x in mine_caught if x.get("outcome") in ("rejected", "blocked") and not _paused(x)]
        paused = sum(1 for x in mine_caught if _paused(x) and x.get("t", "") >= span[-7])
        if not any("paused" in by_install.get(i["install_id"], {}).get(d, {}) for i in mine for d in span[-7:]):
            # a gateway from before 0.8 counts emergency-stop blocks as "blocked": take them out here
            week["blocked"] = max(0, week["blocked"] - paused)
            totals["blocked"] -= min(paused, totals["blocked"])
        week["paused"] = max(week["paused"], paused)
        saved: dict[str, int] = {}
        for x in stopped:
            for k, v in (x.get("saved") or {}).items():
                saved[k] = saved.get(k, 0) + v
        waits = sorted(x["decide_s"] for x in mine_caught if isinstance(x.get("decide_s"), int))
        last_day = max((d for d in span if daily[d]["events"]), default=None)
        idle = (today - datetime.fromisoformat(last_day).date()).days if last_day else None
        prev = sum(daily[d]["events"] for d in span[:7])
        health = ("not started" if last_day is None else "active" if idle <= 2 else "at risk" if idle <= 6 else "churned")
        if stage == "active" and health in ("at risk", "churned"):
            stage = "quiet"           # reporting in, but its agents haven't done anything for 3+ days
        out.append({**p, "community": p["code"] == COMMUNITY_CODE, "dashboard": dashboard_url(p["subdomain"]), "keys_waiting": keys_waiting,
                    "catches": mine_caught[:25], "stopped": len(stopped), "paused": week["paused"], "saved": saved,
                    "connected": connected, "rule_approvals": rule_approvals(mine_caught),
                    "outdated": bool(latest) and any(_version(v) < _version(latest) for v in
                                                     {i["version"] for i in active if i["version"]}),
                    "decide_median_s": waits[len(waits) // 2] if waits else None, "health": health,
                    "latency_ms": next((json.loads(i["latency"]) for i in sorted(active, key=lambda i: i["last_seen"] or "",
                                        reverse=True) if i["latency"]), None),
                    "idle_days": idle, "trend": (None if not prev else round(100 * (week["events"] - prev) / prev)),
                    "link": f"{public_url(request)}/start/{p['code']}", "stage": stage, "installs": len(active),
                    "apps": apps.get(p["code"], []),
                    "container": _container_of(p, report),
                    "last_seen": last or None, "versions": sorted({i["version"] for i in active if i["version"]}),
                    "modes": sorted({i["mode"] for i in active if i["mode"]}), "agents": agents,
                    "rules_hit": dict(sorted(hits.items(), key=lambda kv: -kv[1])[:6]), "week": week,
                    "daily": [daily[d]["events"] for d in span], "total_events": sum(i["total_events"] or 0 for i in mine),
                    "active_today": bool(daily[span[-1]]["events"]), "days_this_week": days_this_week,
                    "days_last_week": days_last_week})
    totals["paused"] = sum(p["paused"] for p in out)     # per pilot, incl. ones read from older gateways' catches
    # pilots and individual installs are read apart: `week` and `installs` stay the sum of both (older readers),
    # the scorecard and `pilots_week` are pilots only, and `community` is the individual installs' own rollup
    named = [p for p in out if not p["community"]]
    pilots_week = {k: sum(p["week"][k] for p in named) for k in SUMS}
    community = next((p for p in out if p["community"]), None)
    return {"containers": {"reported_at": report.get("reported_at"), "orphans": _orphans(pilots, report)},
            "span": span, "pilots": out, "week": totals, "pilots_week": pilots_week, "latest_version": latest or None,
            **{k: v for k, v in all_time().items() if k in ("pilots_total", "pilots_daily")},
            "pilots_all_time": None,
            "active_pilots": sum(1 for p in named if p["stage"] == "active"),
            "installs": sum(p["installs"] for p in out), "scorecard": scorecard(named, pilots_week),
            "community": community_block(community, [i for i in installs if i["code"] == COMMUNITY_CODE], by_install, span, latest)}


def community_block(entry: dict | None, mine: list[dict], by_install: dict, span: list[str], latest: str) -> dict:
    """Individual installs (pip, stats on by default; telemetry.py), rolled up on their own: how many, how many
    used it, and who they are as counts (version, OS, where they heard of it, agents). Never a name or an id."""
    from collections import Counter
    week = span[-7:]
    active = [i for i in mine if not i["left_at"]]
    actions = {i["install_id"]: sum(cnt.get("events", 0) for d, cnt in by_install.get(i["install_id"], {}).items() if d in week)
               for i in active}
    used = sorted(n for n in actions.values() if n)
    family = lambda s: {"darwin": "macOS"}.get((s or "").split(" ")[0].lower(), (s or "").split(" ")[0] or "unknown")
    tally = lambda f: sorted(Counter(f(i) for i in active).items(), key=lambda kv: (-kv[1], kv[0]))
    connected = Counter(a for i in active for a in json.loads(i["connected"] or "[]"))
    versions = [[v, n, bool(latest) and _version(v) < _version(latest)] for v, n in tally(lambda i: i["version"] or "unknown")]
    zero = {k: 0 for k in SUMS}
    e = entry or {}
    return {"installs": len(active), "left": len(mine) - len(active),
            "new_this_week": sum(1 for i in active if (i["joined_at"] or "")[:10] >= week[0]),
            "reporting_this_week": sum(1 for i in active if (i["last_seen"] or "")[:10] >= week[0]),
            "used_this_week": len(used), "median_actions": used[len(used) // 2] if used else 0,
            "versions": versions, "os": tally(lambda i: family(i["os"])), "refs": tally(lambda i: i["ref"] or "not said"),
            "connected": sorted(connected.items(), key=lambda kv: (-kv[1], kv[0])),
            "outdated": any(v[2] for v in versions),
            "week": e.get("week", zero), "daily": e.get("daily", [0] * len(span)), "trend": e.get("trend"),
            "agents": e.get("agents", {}), "rules_hit": e.get("rules_hit", {}), "catches": e.get("catches", []),
            "stopped": e.get("stopped", 0), "paused": e.get("paused", 0), "saved": e.get("saved", {}),
            "rule_approvals": e.get("rule_approvals", []), "decide_median_s": e.get("decide_median_s"),
            "total_events": e.get("total_events", 0)}


def scorecard(pilots: list[dict], week: dict) -> dict:
    """The numbers that say whether pilots use it, week over week, week over week."""
    last_week = [p for p in pilots if p["days_last_week"]]
    decided = week["approved"] + week["rejected"]
    return {
        "active_today": sum(1 for p in pilots if p["active_today"]),
        "active_this_week": sum(1 for p in pilots if p["days_this_week"]),
        "active_3_plus_days": sum(1 for p in pilots if p["days_this_week"] >= 3),
        "retained": sum(1 for p in last_week if p["days_this_week"]), "active_last_week": len(last_week),
        "actions": week["events"], "held": week["held"], "blocked": week["blocked"],
        "approved": week["approved"], "rejected": week["rejected"],
        # most holds approved means the rules hold things people are fine with: noise that gets Squidbrake switched off
        "approve_rate": round(100 * week["approved"] / decided) if decided else None,
        "at_risk": sum(1 for p in pilots if p.get("health") == "at risk"),
        "churned": sum(1 for p in pilots if p.get("health") == "churned"),
        "stopped": sum(p.get("stopped", 0) for p in pilots),
        "paused": sum(p.get("paused", 0) for p in pilots),
        "saved": {k: sum((p.get("saved") or {}).get(k, 0) for p in pilots)
                  for k in sorted({k for p in pilots for k in (p.get("saved") or {})})},
    }


# --------------------------------------------------------------------------- traction
# Does anyone activate, come back, get value and pay; and is the open source growing.

class RevenueIn(BaseModel):
    mrr: int = Field(ge=0, le=1_000_000)       # dollars a month; 0 = not paying


@app.post("/v1/admin/pilots/{code}/revenue", dependencies=[Depends(admin)])
def set_revenue(code: str, r: RevenueIn):
    with _lock, db() as c:
        if not c.execute("SELECT 1 FROM pilots WHERE code=?", (code,)).fetchone():
            raise HTTPException(404)
        c.execute("UPDATE pilots SET mrr=?, paying_since=CASE WHEN ?>0 THEN COALESCE(paying_since, ?) END WHERE code=?",
                  (r.mrr, r.mrr, now(), code))
    return {"ok": True}


OSS_REPO = os.getenv("OSS_REPO", "batrapulkit/squidbrake")
OSS_PACKAGE = os.getenv("OSS_PACKAGE", "squidbrake")


def _fetch_json(url: str):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "squidbrake-insights"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read() or b"null"), r.headers


_oss_refreshing = threading.Event()
_oss_mem: dict = {}


def oss_numbers() -> dict:
    """GitHub stars, forks and contributors, PyPI downloads last week: cached for an hour, kept if a fetch fails.
    A stale cache is returned at once and refreshed in the background: the admin page never waits on GitHub or PyPI."""
    if not (cached := _oss_mem):                        # kept in memory too: no database round trip per page
        with db() as c:
            row = c.execute("SELECT value FROM settings WHERE key='oss_cache'").fetchone()
        cached = json.loads(row[0]) if row else {}
        _oss_mem.update(cached)
    if not cached:                      # the very first time: nothing to show yet, so wait for it once
        return _oss_fetch(cached)
    if time.time() - cached.get("at", 0) >= 3600 and not _oss_refreshing.is_set():
        _oss_refreshing.set()
        threading.Thread(target=_oss_refresh, args=(cached,), daemon=True).start()
    return cached


def _oss_refresh(cached: dict) -> None:
    try:
        _oss_fetch(cached)
    finally:
        _oss_refreshing.clear()


def _oss_fetch(cached: dict) -> dict:
    fresh = dict(cached)
    try:
        repo, _ = _fetch_json(f"https://api.github.com/repos/{OSS_REPO}")
        fresh.update(stars=repo.get("stargazers_count"), forks=repo.get("forks_count"))
        _, h = _fetch_json(f"https://api.github.com/repos/{OSS_REPO}/contributors?per_page=1&anon=1")
        m = re.search(r'page=(\d+)>; rel="last"', h.get("Link") or "")
        fresh["contributors"] = int(m.group(1)) if m else 1
    except Exception:
        pass
    try:
        pkg, _ = _fetch_json(f"https://pypi.org/pypi/{OSS_PACKAGE}/json")
        fresh["latest_version"] = (pkg.get("info") or {}).get("version")
    except Exception:
        pass
    try:
        dl, _ = _fetch_json(f"https://pypistats.org/api/packages/{OSS_PACKAGE}/recent")
        fresh["downloads_last_week"] = (dl.get("data") or {}).get("last_week")
    except Exception:
        pass
    fresh["at"] = time.time()
    with _lock, db() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('oss_cache', ?)", (json.dumps(fresh),))
    _oss_mem.update(fresh)
    return fresh


def _median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def _pct(a, b):
    return None if not b else round(100 * (a - b) / b)


@app.get("/v1/admin/traction", dependencies=[Depends(admin)])
def traction():
    today = datetime.now(timezone.utc).date()
    with db() as c:
        pilots = [dict(r) for r in c.execute(
            "SELECT code, company, created_at, page_views, keys_revealed_at, mrr, paying_since FROM pilots "
            "WHERE COALESCE(state, '') != 'deleting' AND code != ?", (COMMUNITY_CODE,))]   # pip users aren't a pilot
        installs = [dict(r) for r in c.execute("SELECT install_id, code, left_at, agents, connected, total_events "
                                               "FROM installs")]
        since = (today - timedelta(days=63)).isoformat()
        days = c.execute("SELECT install_id, day, counts FROM days WHERE day >= ?", (since,)).fetchall()
        # each install's first active day after its pilot was created, from all history (a day is only sent when
        # something happened): a pilot older than the 63 days above still gets its real first action
        firsts = c.execute("SELECT d.install_id, MIN(d.day) FROM days d JOIN installs i ON i.install_id = d.install_id "
                           "JOIN pilots p ON p.code = i.code WHERE d.day >= substr(p.created_at, 1, 10) "
                           "GROUP BY d.install_id").fetchall()
        # only this week's are read below
        raw_caught = c.execute("SELECT install_id, data FROM catches WHERE t >= ?",
                               ((today - timedelta(days=7)).isoformat(),)).fetchall()
        asks = [r[0] for r in c.execute("SELECT created_at FROM team_requests")]
    code_of = {i["install_id"]: i["code"] for i in installs}
    caught = [json.loads(d) for iid, d in raw_caught if code_of.get(iid) != COMMUNITY_CODE]   # pilots only, like the rest
    events_by: dict[str, dict] = {}                 # pilot code -> {day: actions}
    for iid, day, counts in days:
        n = json.loads(counts).get("events", 0)
        if n and iid in code_of:
            d = events_by.setdefault(code_of[iid], {})
            d[day] = d.get(day, 0) + n
    window = lambda w: {(today - timedelta(days=7 * w + i)).isoformat() for i in range(7)}   # w=0: the last 7 days
    active_in = lambda code, w: any(d in window(w) for d in events_by.get(code, {}))
    weeks = [{"week_ending": (today - timedelta(days=7 * w)).isoformat(),
              "active_pilots": sum(1 for p in pilots if active_in(p["code"], w)),
              "actions": sum(n for p in pilots for d, n in events_by.get(p["code"], {}).items() if d in window(w))}
             for w in range(7, -1, -1)]
    this, last = weeks[-1], weeks[-2]
    # first action after the pilot was created (a gateway can also report days from before it joined)
    first_action = {}
    listed = {p["code"] for p in pilots}
    for iid, day in firsts:
        if (code := code_of.get(iid)) in listed and (code not in first_action or day < first_action[code]):
            first_action[code] = day
    set_up = {i["code"] for i in installs} | {p["code"] for p in pilots if p["keys_revealed_at"]}
    # an agent is connected when the gateway says a hook is in place, or once any action has arrived
    connected_codes = {i["code"] for i in installs if json.loads(i["connected"] or "[]") or (i["total_events"] or 0)} \
        | set(first_action)
    days_this_week = {p["code"]: sum(1 for d in events_by.get(p["code"], {}) if d in window(0)) for p in pilots}
    # each step counts the pilots that got at least that far, so it never goes up: a hosted pilot is set up without
    # anyone opening the link, and it still opened it as far as the funnel is concerned
    reached = [{p["code"] for p in pilots}, {p["code"] for p in pilots if p["page_views"]},
               {p["code"] for p in pilots if p["code"] in set_up}, {p["code"] for p in pilots if p["code"] in connected_codes},
               set(first_action) & listed]
    for i in range(len(reached) - 2, 0, -1):
        reached[i] |= reached[i + 1]
    funnel = list(zip(("Pilots created", "Opened the link", "Set up (keys or install)", "Agent connected", "First action"),
                      map(len, reached)))
    funnel += [("Active 3+ days this week", sum(1 for c, v in days_this_week.items() if v >= 3 and c in reached[-1])),
               ("Paying", sum(1 for p in pilots if (p["mrr"] or 0) > 0))]
    ttfa = [(datetime.fromisoformat(first_action[p["code"]]).date() - datetime.fromisoformat(p["created_at"]).date()).days
            for p in pilots if p["code"] in first_action]
    then4 = [p for p in pilots if active_in(p["code"], 4)]
    cut = (today - timedelta(days=7)).isoformat()
    week_caught = [x for x in caught if x.get("t", "") >= cut]
    stopped = [x for x in week_caught if x.get("outcome") in ("rejected", "blocked") and not _paused(x)]
    paused = sum(1 for x in week_caught if _paused(x))
    decided = [x for x in week_caught if x.get("outcome") in ("approved", "rejected") and not _paused(x)]
    saved: dict[str, int] = {}
    for x in stopped:
        for k, v in (x.get("saved") or {}).items():
            saved[k] = saved.get(k, 0) + _int(v)
    active_codes = {p["code"] for p in pilots if active_in(p["code"], 0)}
    agents_per = [len(json.loads(i["agents"] or "{}")) for i in installs if i["code"] in active_codes and not i["left_at"]]
    mrr = sum(p["mrr"] or 0 for p in pilots)
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    return {
        "funnel": [{"step": s, "count": n} for s, n in funnel],
        "median_days_to_first_action": _median(ttfa),
        "weeks": weeks,
        "active_pilots_wow": _pct(this["active_pilots"], last["active_pilots"]),
        "actions_wow": _pct(this["actions"], last["actions"]),
        "retention_w1": None if not last["active_pilots"] else round(
            100 * sum(1 for p in pilots if active_in(p["code"], 1) and active_in(p["code"], 0)) / last["active_pilots"]),
        "retention_w4": None if not then4 else round(100 * sum(1 for p in then4 if active_in(p["code"], 0)) / len(then4)),
        "actions_per_active_pilot": round(this["actions"] / this["active_pilots"]) if this["active_pilots"] else 0,
        "agents_per_active_install": round(sum(agents_per) / len(agents_per), 1) if agents_per else 0,
        "stopped_this_week": len(stopped), "paused_this_week": paused, "saved_this_week": saved,
        "approve_rate": round(100 * sum(1 for x in decided if x["outcome"] == "approved") / len(decided)) if decided else None,
        "median_seconds_to_decide": _median([x["decide_s"] for x in week_caught if isinstance(x.get("decide_s"), int)]),
        "mrr": mrr, "arr": mrr * 12,
        "paying": [{"code": p["code"], "company": p["company"], "mrr": p["mrr"], "since": p["paying_since"]}
                   for p in pilots if (p["mrr"] or 0) > 0],
        "inbound_total": len(asks), "inbound_this_week": sum(1 for a in asks if a >= week_ago),
        "oss": oss_numbers(),
    }


# --------------------------------------------------------------------------- teams asking for help
# Someone who installed Squidbrake on their own fills this in to get help rolling it out to a team. It stores only
# what they typed (no IP address); `source` says which link they followed (cli, dashboard), not who they are.

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
SOURCES = ("cli", "dashboard", "github", "site")
_requests: dict[str, list[float]] = {}


class TeamRequestIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    email: str = Field(max_length=200)
    company: str = Field(default="", max_length=120)
    team_size: str = Field(default="", max_length=20)
    agents: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=1000)
    source: str = Field(default="", max_length=20)
    website: str = Field(default="", max_length=200)   # a field people don't see: bots fill it in
    attribution: dict = Field(default_factory=dict)     # first touch on the site (_attribution)


# First touch on squidbrake.com, kept by site/assets/touch.js and sent with a sign-up or demo request: the link's
# utm tags, the ?from= word, the site that sent them (no query string) and the first page they opened. Only these
# keys, as short text: anything else, or anything that isn't text, is dropped, so a bad value never stops a sign-up.
TOUCH_KEYS = {"utm_source": 100, "utm_medium": 100, "utm_campaign": 150, "utm_term": 100, "utm_content": 100,
              "from": 30, "referrer": 200, "landing": 200, "first_seen": 40}


def _attribution(a: dict | None) -> str | None:
    out = {}
    for k, cap in TOUCH_KEYS.items():
        v = (a or {}).get(k)
        if not isinstance(v, str) or not v.strip():
            continue
        v = v.strip()
        if k == "referrer":                     # where they came from, never what was in its address bar
            u = urlsplit(v)
            if u.scheme not in ("http", "https") or not u.hostname:
                continue
            v = f"{u.scheme}://{u.hostname}{u.path}"
        if k == "landing":
            v = urlsplit(v).path or "/"
        out[k] = "".join(ch for ch in v if ch.isprintable())[:cap]
    return json.dumps(out) if out else None


@app.post("/v1/team-request")
def team_request(t: TeamRequestIn, request: Request):
    ip = request.client.host if request.client else ""
    recent = [x for x in _requests.get(ip, []) if time.time() - x < 3600]
    if len(recent) >= 5:
        raise HTTPException(429, "too many requests from here: try again in an hour")
    _requests[ip] = recent + [time.time()]
    if not EMAIL_RE.match(t.email.strip()):
        raise HTTPException(422, "that email address doesn't look right")
    if t.website:                                       # a bot: say thanks, keep nothing
        return {"ok": True}
    with _lock, db() as c:
        c.execute("INSERT INTO team_requests (created_at, name, email, company, team_size, agents, note, source, "
                  "attribution) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (now(), t.name.strip(), t.email.strip(), t.company.strip(), t.team_size.strip(), t.agents.strip(),
                   t.note.strip(), t.source if t.source in SOURCES else "", _attribution(t.attribution)))
    notify(f"Squidbrake demo request: {t.name.strip()} ({t.email.strip()}), {t.company.strip() or 'no company'}. "
           f"See {PUBLIC_URL}/admin")
    return {"ok": True}


# A call booked on Calendly from the website (site/assets/booking.js): kept with the demo requests and sent to you.
# With INSIGHTS_CALENDLY_TOKEN (Calendly > Integrations > API & Webhooks > personal access token) the booking is
# looked up at Calendly, so its name, email and time are Calendly's, not the page's; without it, what the page had.
CALENDLY_TOKEN = os.getenv("INSIGHTS_CALENDLY_TOKEN", "")
CALENDLY_API = "https://api.calendly.com/"


class BookingIn(BaseModel):
    event: str = Field(default="", max_length=300)
    invitee: str = Field(default="", max_length=300)
    page: str = Field(default="", max_length=60)
    name: str = Field(default="", max_length=80)
    email: str = Field(default="", max_length=200)
    company: str = Field(default="", max_length=120)
    attribution: dict = Field(default_factory=dict)     # first touch on the site (_attribution)


def calendly_get(uri: str) -> dict:
    # Calendly's firewall refuses Python's default User-Agent (error 1010)
    req = urllib.request.Request(uri, headers={"Authorization": f"Bearer {CALENDLY_TOKEN}", "User-Agent": "squidbrake.com"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read()).get("resource") or {}


@app.post("/v1/booking")
def booking(b: BookingIn, request: Request):
    if not b.invitee.startswith(CALENDLY_API) or (b.event and not b.event.startswith(CALENDLY_API)):
        raise HTTPException(422, "not a Calendly booking")
    if not _rate(_requests, request, 5):
        raise HTTPException(429, "too many requests from here: try again in an hour")
    name, email, company, when = b.name.strip(), b.email.strip().lower(), b.company.strip(), ""
    if CALENDLY_TOKEN:
        try:
            inv = calendly_get(b.invitee)
            name, email = inv.get("name") or name, (inv.get("email") or email).lower()
            when = (calendly_get(b.event).get("start_time") or "")[:16].replace("T", " ") if b.event else ""
        except Exception:                                   # noqa: BLE001  (an unknown booking: not saved)
            raise HTTPException(422, "Calendly doesn't know this booking") from None
    with _lock, db() as c:
        if c.execute("SELECT 1 FROM settings WHERE key=?", (f"booking:{b.invitee}",)).fetchone():
            return {"ok": True}                              # the same booking, sent twice
        c.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (f"booking:{b.invitee}", now()))
        c.execute("INSERT INTO team_requests (created_at, name, email, company, team_size, agents, note, source, "
                  "attribution) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (now(), name or "Booked a call", email, company, "", "",
                   (f"Call booked for {when} UTC" if when else "Call booked") + f" on Calendly from {b.page or 'the site'}. "
                   + ("" if CALENDLY_TOKEN else "Name and email as typed on the page; details in Calendly."), "calendly",
                   _attribution(b.attribution)))
    notify(f"Squidbrake call booked: {name or 'someone'}{f' ({email})' if email else ''}"
           f"{f', {company}' if company else ''}{f', at {when} UTC' if when else ''}. See {PUBLIC_URL}/admin")
    return {"ok": True}


# Sign-in by email link (Supabase Auth), so a sign-up's email is really theirs and they can sign in again for their
# link. Both empty: the form signs people up straight away, on the email they typed.
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")      # the public (anon / publishable) key, never the service one


def supabase_user(token: str) -> dict | None:
    """The signed-in Supabase user for an access token, or None (bad, expired, or Supabase unreachable)."""
    req = urllib.request.Request(SUPABASE_URL + "/auth/v1/user",
                                 headers={"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read())
    except Exception:
        return None


# ---- the Squidbrake app (desktop.py): sign in with an email code, get this computer's agent key, no keys to copy
#
#  POST /v1/app/code     {email}                 Supabase emails a 6-digit code (the same email as the sign-in link)
#  POST /v1/app/connect  {email, code, device}   the code checked by Supabase -> a link the app polls
#  GET  /v1/app/link/ID                          how far along: waking / waiting (ahead) / starting / connecting, then
#                                                once: {dashboard, agent_key, device_token}; the agent key is the one
#                                                still waiting for the start page, or (taken already) one provision.py
#                                                makes for this computer, named after it (Team page: remove it there)
#  POST /v1/app/heartbeat {token}                the app checking in: wakes a sleeping dashboard, keeps it awake
#
# Only ever an AGENT key: it can't approve or sign in to the dashboard, so a code typed on someone else's computer
# never hands out control. The start page and the install commands keep working as before.
# Where the start page's "App" tab downloads the installers from. Unset: on its own, as soon as the newest GitHub
# release really has the app's installers (native.yml attaches them some minutes after the release, and releases
# before APP_FIRST_VERSION have no app in them); until then only the install commands show. "off": never.
# Any other value: that download address, as it is.
APP_DOWNLOADS = os.getenv("INSIGHTS_APP_DOWNLOADS", "").rstrip("/")
APP_REPO = os.getenv("INSIGHTS_APP_REPO", "batrapulkit/squidbrake")
APP_FIRST_VERSION = (0, 14, 22)
APP_FILES = ("squidbrake-macos-arm64.pkg", "squidbrake-windows-x64.msi")
_app_release = {"checked": 0.0, "url": ""}


def _version_tuple(tag: str) -> tuple:
    try:
        return tuple(int(x) for x in tag.lstrip("v").split(".")[:3])
    except ValueError:
        return ()


def app_downloads() -> str:
    """The App tab's download address, or "" (no App tab). Checked against GitHub at most every 10 minutes."""
    if APP_DOWNLOADS:
        return "" if APP_DOWNLOADS.lower() == "off" else APP_DOWNLOADS
    if time.time() - _app_release["checked"] < 600:
        return _app_release["url"]
    _app_release["checked"] = time.time()
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{APP_REPO}/releases/latest",
                                     headers={"Accept": "application/vnd.github+json", "User-Agent": "squidbrake-insights"})
        with urllib.request.urlopen(req, timeout=5) as r:
            rel = json.loads(r.read())
        names = {a.get("name") for a in rel.get("assets") or []}
        ready = _version_tuple(rel.get("tag_name") or "") >= APP_FIRST_VERSION and all(f in names for f in APP_FILES)
        _app_release["url"] = f"https://github.com/{APP_REPO}/releases/latest/download" if ready else ""
    except Exception:
        pass                    # GitHub unreachable: keep the last answer
    return _app_release["url"]
APP_LINK_MINUTES = 30
APP_CODES_PER_HOUR = int(os.getenv("INSIGHTS_APP_CODES_PER_HOUR", "5"))      # codes emailed to one address
APP_TRIES_PER_10_MIN = 8                                                      # wrong codes for one address
_app_codes: dict[str, list[float]] = {}
_app_tries: dict[str, list[float]] = {}
DEVICE_RE = re.compile(r"[^A-Za-z0-9 ._'-]+")


def _limit(seen: dict[str, list[float]], key: str, n: int, seconds: int, what: str) -> None:
    t = time.time()
    recent = [x for x in seen.get(key, []) if t - x < seconds]
    if len(recent) >= n:
        raise HTTPException(429, f"too many {what}: try again in {max(1, seconds // 60)} minutes")
    seen[key] = recent + [t]


def _supabase_post(path: str, body: dict) -> dict | None:
    req = urllib.request.Request(SUPABASE_URL + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"apikey": SUPABASE_ANON_KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or b"{}")
    except Exception:
        return None


def supabase_send_code(email: str) -> bool:
    """Supabase's sign-in email (its template shows the 6-digit {{ .Token }} next to the link)."""
    return _supabase_post("/auth/v1/otp", {"email": email, "create_user": True}) is not None


def supabase_check_code(email: str, code: str) -> dict | None:
    """The Supabase user for a right code, or None."""
    r = _supabase_post("/auth/v1/verify", {"type": "email", "email": email, "token": code})
    return (r or {}).get("user")


class AppCodeIn(BaseModel):
    email: str = Field(max_length=200)


class AppConnectIn(BaseModel):
    email: str = Field(max_length=200)
    code: str = Field(min_length=6, max_length=10)
    device: str = Field(default="", max_length=80)


class HeartbeatIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    version: str = Field(default="", max_length=40)
    os: str = Field(default="", max_length=40)


def _app_ready() -> None:
    if not SUPABASE_URL:
        raise HTTPException(503, "sign-in by email isn't set up on this server: use the install command on your "
                                 "start page instead")


@app.post("/v1/app/code")
def app_code(b: AppCodeIn, request: Request):
    _app_ready()
    email = b.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "that email address doesn't look right")
    _limit(_app_codes, email, APP_CODES_PER_HOUR, 3600, "codes for this email")
    _limit(_app_codes, "ip:" + _ip(request), APP_CODES_PER_HOUR * 4, 3600, "codes from here")
    if not supabase_send_code(email):
        raise HTTPException(502, "couldn't send the email just now: try again in a minute")
    return {"ok": True}          # the same answer with or without a dashboard: who signed up isn't given away here


@app.post("/v1/app/connect")
def app_connect(b: AppConnectIn, request: Request):
    _app_ready()
    email = b.email.strip().lower()
    _limit(_app_tries, email, APP_TRIES_PER_10_MIN, 600, "tries for this email")
    user = supabase_check_code(email, b.code.strip())
    if not user or (user.get("email") or "").lower() != email or not user.get("email_confirmed_at"):
        raise HTTPException(401, "that code isn't right, or it expired: ask for a new one")
    device = DEVICE_RE.sub("", b.device).strip()[:40] or "computer"
    with _lock, db() as c:
        p = c.execute("SELECT code, company FROM pilots WHERE lower(email)=? AND hosted=1 ORDER BY created_at DESC",
                      (email,)).fetchone()
        if not p:
            raise HTTPException(404, f"there's no hosted dashboard for {email} yet: sign up first at "
                                     f"{public_url(request)}/signup")
        link = secrets.token_urlsafe(32)
        c.execute("INSERT INTO app_links (id_hash, code, device, created_at, state) VALUES (?,?,?,?, 'pending')",
                  (_token_hash(link), p["code"], device, now()))
        out = _app_link(c, _token_hash(link))
    notify(f"Squidbrake: {p['company']} ({email}) signed in to the app on {device}.")
    return {"link": link, **out}


@app.get("/v1/app/link/{link}")
def app_link(link: str, request: Request):
    _guessing(request)
    with _lock, db() as c:
        if not c.execute("SELECT 1 FROM app_links WHERE id_hash=?", (_token_hash(link),)).fetchone():
            _missed(request)
            raise HTTPException(404, "sign in again")
        return _app_link(c, _token_hash(link))


def _app_link(c, h: str) -> dict:
    """Move a sign-in along as far as it can go now, and say where it is."""
    ln = c.execute("SELECT * FROM app_links WHERE id_hash=?", (h,)).fetchone()
    p = c.execute("SELECT * FROM pilots WHERE code=?", (ln["code"],)).fetchone()
    expired = datetime.now(timezone.utc) - datetime.fromisoformat(ln["created_at"]) > timedelta(minutes=APP_LINK_MINUTES)
    if not p or ln["state"] == "done" or (expired and ln["state"] != "ready"):
        c.execute("DELETE FROM app_links WHERE id_hash=?", (h,))
        raise HTTPException(410, "that sign-in is over: sign in again")
    dashboard = dashboard_url(p["subdomain"])
    if ln["state"] == "ready":                  # the key, once: this computer is now one of theirs
        token = secrets.token_urlsafe(32)
        c.execute("INSERT INTO devices (token_hash, code, name, key_name, created_at, last_seen) VALUES (?,?,?,?,?,?)",
                  (_token_hash(token), ln["code"], ln["device"], ln["key_name"], now(), now()))
        c.execute("UPDATE app_links SET state='done', agent_key=NULL WHERE id_hash=?", (h,))
        return {"state": "connected", "dashboard": dashboard, "agent_key": ln["agent_key"], "device_token": token,
                "company": p["company"]}
    if p["state"] == "sleeping":
        _wake(c, p["code"])
        p = c.execute("SELECT * FROM pilots WHERE code=?", (ln["code"],)).fetchone()
    if p["state"] == "waiting":
        ahead = c.execute("SELECT COUNT(*) FROM pilots WHERE hosted=1 AND state='waiting' AND queued_at IS NOT NULL "
                          "AND queued_at < ?", (p["queued_at"] or p["created_at"],)).fetchone()[0]
        return {"state": "waiting", "ahead": ahead, "dashboard": dashboard}
    if p["state"] != "running" or not (p["admin_key"] or p["keys_revealed_at"]):
        return {"state": "starting", "dashboard": dashboard}
    if ln["state"] == "pending":
        if p["agent_key"]:                      # the start page's agent key, not taken yet: this computer gets it
            c.execute("UPDATE pilots SET agent_key=NULL, keys_first_shown_at=COALESCE(keys_first_shown_at, ?) "
                      "WHERE code=?", (now(), p["code"]))
            c.execute("UPDATE app_links SET state='ready', agent_key=?, key_name='agent' WHERE id_hash=?",
                      (p["agent_key"], h))
            return _app_link(c, h)
        c.execute("UPDATE app_links SET state='minting' WHERE id_hash=?", (h,))   # provision.py makes one (~10 s)
    return {"state": "connecting", "dashboard": dashboard}


class AppKeyIn(BaseModel):
    id: str = Field(max_length=100)
    key: str | None = Field(default=None, max_length=120)
    key_name: str | None = Field(default=None, max_length=64)
    error: str | None = Field(default=None, max_length=500)


@app.post("/v1/admin/app-key", dependencies=[Depends(admin)])
def app_key_made(b: AppKeyIn):
    """provision.py made (and checked) an agent key for a computer signing in to the app."""
    with _lock, db() as c:
        if b.key:
            c.execute("UPDATE app_links SET state='ready', agent_key=?, key_name=?, error=NULL "
                      "WHERE id_hash=? AND state='minting'", (b.key, b.key_name, b.id))
        else:
            c.execute("UPDATE app_links SET error=? WHERE id_hash=?", (b.error, b.id))
    return {"ok": True}


@app.post("/v1/app/heartbeat")
def app_heartbeat(b: HeartbeatIn, request: Request):
    _guessing(request)
    with _lock, db() as c:
        d = c.execute("SELECT code FROM devices WHERE token_hash=?", (_token_hash(b.token),)).fetchone()
        if not d:
            _missed(request)
            raise HTTPException(401, "this computer was signed out: sign in again")
        c.execute("UPDATE devices SET last_seen=?, version=?, os=? WHERE token_hash=?",
                  (now(), b.version[:40], b.os[:40], _token_hash(b.token)))
        p = c.execute("SELECT state, subdomain FROM pilots WHERE code=?", (d["code"],)).fetchone()
        if not p:
            raise HTTPException(410, "this dashboard was deleted")
        if p["state"] == "sleeping":           # their agent would be waiting on it: wake it
            _wake(c, d["code"])
            p = c.execute("SELECT state, subdomain FROM pilots WHERE code=?", (d["code"],)).fetchone()
    return {"state": p["state"], "dashboard": dashboard_url(p["subdomain"])}


@app.post("/v1/app/signout")
def app_signout(b: HeartbeatIn):
    with _lock, db() as c:
        c.execute("DELETE FROM devices WHERE token_hash=?", (_token_hash(b.token),))
    return {"ok": True}


class SignupIn(BaseModel):
    name: str = Field(default="", max_length=80)
    email: str = Field(default="", max_length=200)
    company: str = Field(default="", max_length=80)
    agents: list[str] = Field(default_factory=list, max_length=12)
    website: str = Field(default="", max_length=200)   # a field people don't see: bots fill it in
    setup: str = Field(default="local", pattern="^(local|hosted)$")   # on their computer, or a gateway on our server
    plan: str = Field(default="", pattern="^(|free|starter|pro|crew|crewplus|crewmax|team|scale)$")   # a hosted plan
                                                                                   # (TRIAL_PLANS: 14 days free)
    source: str = Field(default="", pattern="^[a-z0-9-]{0,30}$")        # e.g. "invite" from the dashboard's Team page
    new_keys: bool = False     # signed in again because they lost their hosted keys: make new ones (Supabase only)
    attribution: dict = Field(default_factory=dict)     # first touch on the site (_attribution)


HOSTED_PER_IP_DAY = int(os.getenv("INSIGHTS_HOSTED_PER_IP_DAY", "2"))   # hosted sign-ups a day from one address, without
_hosted_ips: dict[str, list[float]] = {}                                 # sign-in by email


@app.post("/v1/signup")
def signup(s: SignupIn, request: Request, authorization: str = Header(default="")):
    """The public sign-up: a pilot code whose start page has the local install line. The install joins with it, so
    its counts and what was held or blocked (program and rule only, see pilot.py) reach the admin page."""
    ip = request.client.host if request.client else ""
    recent = [x for x in _requests.get(ip, []) if time.time() - x < 3600]
    if len(recent) >= 5:
        raise HTTPException(429, "too many sign-ups from here: try again in an hour")
    _requests[ip] = recent + [time.time()]
    if s.website:                                       # a bot: say thanks, keep nothing
        return {"ok": True}
    email = s.email.strip().lower()
    if SUPABASE_URL:
        user = supabase_user(authorization.removeprefix("Bearer ").strip()) if authorization.startswith("Bearer ") else None
        if not user or not user.get("email") or not user.get("email_confirmed_at"):
            raise HTTPException(401, "please sign in with the link we emailed you")
        email = user["email"].strip().lower()           # the verified address, not what the page says
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "that email address doesn't look right")
    agents = [a.strip().lower()[:30] for a in s.agents if a.strip()]
    slug = re.sub(r"[^a-z0-9]+", "-", s.company.lower()).strip("-")[:20].strip("-") or "team"
    code = f"{slug}-{secrets.token_hex(6)}"
    with _lock, db() as c:
        had = c.execute("SELECT code FROM pilots WHERE lower(email)=?", (email,)).fetchone()
        if had and SUPABASE_URL:                        # signed in again: the same setup page as before
            if s.new_keys:     # lost keys: the verified email is proof enough; provision.py makes new ones
                try:
                    _ask_new_keys(c, had["code"])
                except HTTPException as e:
                    if e.status_code != 409:     # nothing to renew (keys still waiting there): just their page
                        raise
            return {"ok": True, "link": f"{public_url(request)}/start/{had['code']}"}
        if had:
            raise HTTPException(409, "this email already signed up: use your setup link from last time, or write to "
                                     "pulkit@squidbrake.com")
        if not s.name.strip() or not s.company.strip():
            raise HTTPException(422, "please add your name and company")
        # hosted: starts at once while a slot is free, otherwise waits in line and starts on its own when one frees
        # up (nobody approves it by hand). Unused ones are freed again (_reclaim_unused), and without sign-in by email
        # one address gets HOSTED_PER_IP_DAY of them a day, so junk sign-ups can't hold the slots.
        setup = "hosted" if s.plan else s.setup
        if setup == "hosted" and HOSTED_DOMAIN and not SUPABASE_URL:
            day = [x for x in _hosted_ips.get(ip, []) if time.time() - x < 86400]
            if len(day) >= HOSTED_PER_IP_DAY:
                raise HTTPException(429, "too many dashboards from here today: try again tomorrow, or write to "
                                         "pulkit@squidbrake.com")
            _hosted_ips[ip] = day + [time.time()]
        sub = _subdomain(c, slug) if setup == "hosted" and HOSTED_DOMAIN else None
        # Starter/Pro: nothing starts until the first payment (stripe_webhook puts it in line), so a paid plan is never
        # used for free. Only with a checkout link to pay with; without one it starts like any sign-up.
        pay_first = bool(sub) and s.plan in PAY_FIRST and bool(checkout_url(s.plan))
        auto = bool(sub) and not pay_first and c.execute(f"SELECT COUNT(*) FROM pilots WHERE {LIVE}").fetchone()[0] < HOSTED_MAX
        trial = (datetime.now(timezone.utc).date() + timedelta(days=14)).isoformat() if s.plan in TRIAL_PLANS else None
        plan = (s.plan or "free") if sub else (s.plan or None)       # a hosted one always has a plan: Free only watches
        queued = None
        if sub and not auto and not pay_first:     # strictly after the last one in line: a coarse clock (Windows) can repeat a time
            queued = datetime.now(timezone.utc)
            last = c.execute("SELECT MAX(queued_at) FROM pilots").fetchone()[0]
            if last and datetime.fromisoformat(last) >= queued:
                queued = datetime.fromisoformat(last) + timedelta(microseconds=1)
            queued = queued.isoformat()
        c.execute("INSERT INTO pilots (code, company, contact, note, created_at, email, uses_agents, hosted, subdomain, "
                  "state, plan, trial_ends, started_at, queued_at, source, attribution) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (code, s.company.strip(), f"{s.name.strip()} · {email}",
                   f"signup ({s.plan or setup})" + (f" from {s.source}" if s.source else "") + " · agents: "
                   + (", ".join(agents) or "-"), now(), email, json.dumps(agents),
                   int(bool(sub)), sub, ("requested" if auto else "waiting") if sub else None, plan, trial,
                   now() if auto else None, queued, s.source or None, _attribution(s.attribution)))
    if sub:
        notify(f"Squidbrake {PLAN_NAMES.get(s.plan or 'free', s.plan)} sign-up: {s.name.strip()} ({email}), {s.company.strip()}. "
               + ("It starts when they pay." if pay_first else f"It started on its own; see {PUBLIC_URL}/admin" if auto else
                  f"All {HOSTED_MAX} hosted slots are in use, so it's in line and starts when one frees up "
                  f"(delete one, or raise HOSTED_MAX if the server has the memory)."))
    return {"ok": True, "link": f"{public_url(request)}/start/{code}"}


@app.api_route("/signup", methods=["GET", "HEAD"], response_class=HTMLResponse)
def signup_page():
    config = {"supabase_url": SUPABASE_URL, "supabase_key": SUPABASE_ANON_KEY,
              "hosted": bool(HOSTED_DOMAIN), "offer_local": SIGNUP_LOCAL}
    return HTMLResponse(PAGE("signup.html").replace("__CONFIG__", json.dumps(config).replace("</", "<\\/")))


@app.get("/v1/admin/team-requests", dependencies=[Depends(admin)])
def team_requests():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM team_requests ORDER BY id DESC LIMIT 200")]


class DoneIn(BaseModel):
    done: bool


@app.post("/v1/admin/team-requests/{rid}", dependencies=[Depends(admin)])
def team_request_done(rid: int, d: DoneIn):
    with _lock, db() as c:
        if not c.execute("UPDATE team_requests SET done=? WHERE id=?", (int(d.done), rid)).rowcount:
            raise HTTPException(404)
    return {"ok": True}


# ---- installs that failed: the installer asks first ([y/N]), shows what it sends, and sends the last lines of what
# pip / uv / Python printed (home folder already replaced with ~ on the computer). Keys, tokens and email addresses
# are taken out again here, in case a line had one.

SCRUB = [(re.compile(r"gw_[A-Za-z0-9_-]{6,}"), "gw_..."),
         (re.compile(r"(?i)(bearer|token|key|password|secret)([=: ]+)\S+"), r"\1\2..."),
         (re.compile(r"[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}"), "...@..."),
         (re.compile(r"(?i)([a-z]:[\\/]users[\\/])[^\\/\r\n]+"), r"\1..."),       # Windows names can have spaces
         (re.compile(r"(?i)(/users/|/home/)[^/\s]+"), r"\1...")]
_reports: dict[str, list[float]] = {}


def scrub(text: str) -> str:
    for rx, to in SCRUB:
        text = rx.sub(to, text)
    return text


@app.post("/v1/install-report")
async def install_report(request: Request, code: str = "", os_name: str = Query("", alias="os"), step: str = "",
                         installer: str = ""):
    ip = _ip(request)
    recent = [x for x in _reports.get(ip, []) if time.time() - x < 3600]
    if len(recent) >= 5:
        raise HTTPException(429, "too many reports from here: try again in an hour")
    _reports[ip] = recent + [time.time()]
    if len(_reports) > 10_000:
        _reports.clear()
    raw = (await request.body())[:16_000].decode("utf-8", errors="replace")
    log = scrub("\n".join(raw.splitlines()[-40:]))[:6000]
    if not log.strip():
        raise HTTPException(422, "nothing to report")
    with _lock, db() as c:
        known = code and c.execute("SELECT 1 FROM pilots WHERE code=?", (code.lower(),)).fetchone()
        c.execute("INSERT INTO install_reports (created_at, code, os, step, installer, log) VALUES (?, ?, ?, ?, ?, ?)",
                  (now(), code.lower() if known else None, scrub(os_name)[:80], scrub(step)[:200],
                   installer if installer in ("ps1", "sh") else "", log))
    return {"ok": True}


@app.get("/v1/admin/install-reports", dependencies=[Depends(admin)])
def install_reports():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT r.*, p.company FROM install_reports r LEFT JOIN pilots p ON p.code = r.code "
                                           "ORDER BY r.id DESC LIMIT 100")]


@app.post("/v1/admin/install-reports/{rid}", dependencies=[Depends(admin)])
def install_report_done(rid: int, d: DoneIn):
    with _lock, db() as c:
        if not c.execute("UPDATE install_reports SET done=? WHERE id=?", (int(d.done), rid)).rowcount:
            raise HTTPException(404)
    return {"ok": True}


# --------------------------------------------------------------------------- pages

PAGE = lambda name: (HERE / name).read_text(encoding="utf-8")


@app.get("/start/{code}", response_class=HTMLResponse)
def start_page(code: str, request: Request):
    if not CODE_RE.match(code):
        raise HTTPException(404)
    _guessing(request)
    with _lock, db() as c:
        p = c.execute("SELECT * FROM pilots WHERE code=?", (code,)).fetchone()
        if not p:
            _missed(request)
            return HTMLResponse(PAGE("start.html").replace("__DATA__", json.dumps({"missing": True})), status_code=404)
        connected = _connected(c, code) if p["hosted"] else False
    # Not counted here: LinkedIn, Slack, WhatsApp and mail scanners fetch a link the moment it's pasted, to draw a
    # preview. The page counts a view itself (/seen) once it runs in a browser.
    data = {"company": p["company"], "code": code, "server": public_url(request), "contact": CONTACT,
            "hosted": bool(p["hosted"]), "dashboard": dashboard_url(p["subdomain"]), "state": p["state"],
            "keys_ready": bool(p["admin_key"]), "keys_shown": bool(p["keys_revealed_at"]), "rekey": bool(p["rekey"]),
            "self_serve_keys": bool(SUPABASE_URL),
            "app_downloads": app_downloads() if SUPABASE_URL and p["hosted"] else "",
            "connected": connected,
            "reclaim": {"keys_minutes": RECLAIM_KEYS_MINUTES, "idle_hours": RECLAIM_IDLE_HOURS}
                       if p["hosted"] and (p["note"] or "").startswith("signup") and not (p["mrr"] or p["paid_once"]) else None,
            "plan": p["plan"], "trial_ends": p["trial_ends"], "paying": bool(p["mrr"]),
            "pay_first": bool(p["hosted"]) and _awaiting_payment(p),
            "checkout": checkout_link(checkout_url(p["plan"]), code, p["email"], p["plan"])
                        if p["plan"] in PAID_PLANS and not p["mrr"] else ""}
    return HTMLResponse(PAGE("start.html").replace("__DATA__", json.dumps(data).replace("</", "<\\/")))


# --------------------------------------------------------------------------- where people come from
# A link you post somewhere names its channel: https://pilots.squidbrake.com/go/linkedin. A click is counted per
# channel and day (no IP address, no cookie) and lands on /get, whose install commands carry SQUIDBRAKE_REF=linkedin;
# installs that say yes to stats report that word (telemetry.py). Others pick where they heard about it from a list.

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")


_clicks: dict[str, list[float]] = {}


@app.get("/go/{channel}")
def go(channel: str, request: Request):
    channel = channel.lower()
    if not CHANNEL_RE.match(channel):
        raise HTTPException(404)
    # link previews (LinkedIn, WhatsApp, Slack, X, Product Hunt) and scanners fetch the link too: not people
    if PREVIEW_BOTS.search(request.headers.get("user-agent", "")) or not _rate(_clicks, request, 10):
        return RedirectResponse(f"/get?ref={channel}", status_code=302)
    with _lock, db() as c:
        c.execute("INSERT INTO link_clicks (channel, day, n) VALUES (?, ?, 1) ON CONFLICT(channel, day) DO UPDATE SET n=link_clicks.n+1",
                  (channel, datetime.now(timezone.utc).date().isoformat()))
    return RedirectResponse(f"/get?ref={channel}", status_code=302)


@app.get("/get", response_class=HTMLResponse)
def get_page(request: Request, ref: str = ""):
    ref = ref.lower() if CHANNEL_RE.match(ref.lower()) else ""
    data = {"ref": ref, "server": public_url(request)}
    return HTMLResponse(PAGE("get.html").replace("__DATA__", json.dumps(data).replace("</", "<\\/")))


@app.get("/v1/admin/sources", dependencies=[Depends(admin)])
def sources(days: int = 30):
    """Per channel: link clicks -> installs that share stats -> used this week -> stopped something, and website
    sign-ups and demo requests (their ?from= word, else the utm source of their first touch, else "website")."""
    days = max(1, min(days, 365))
    since = (datetime.now(timezone.utc).date() - timedelta(days=days - 1)).isoformat()
    week = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    with db() as c:
        clicks = dict(c.execute("SELECT channel, SUM(n) FROM link_clicks WHERE day >= ? GROUP BY channel", (since,)).fetchall())
        installs = c.execute("SELECT install_id, code, ref, joined_at FROM installs WHERE left_at IS NULL").fetchall()
        used = {iid for iid, counts in c.execute("SELECT install_id, counts FROM days WHERE day >= ?", (week,))
                if _int(json.loads(counts).get("events"))}
        stopped: dict[str, int] = {}
        for iid, data in c.execute("SELECT install_id, data FROM catches"):
            if json.loads(data).get("outcome") in ("rejected", "blocked"):
                stopped[iid] = stopped.get(iid, 0) + 1
        web = [tuple(r) for r in c.execute("SELECT source, attribution FROM pilots WHERE note LIKE 'signup%' AND created_at >= ?",
                                           (since,))]
        web += [tuple(r) for r in c.execute("SELECT source, attribution FROM team_requests WHERE created_at >= ?", (since,))]
    rows: dict[str, dict] = {}
    blank = {"clicks": 0, "installs": 0, "new": 0, "used_this_week": 0, "stopped": 0, "signups": 0}
    for iid, code, ref, joined in installs:
        ch = ref or ("pilot" if code != COMMUNITY_CODE else "not said")
        r = rows.setdefault(ch, {"channel": ch, **blank})
        r["installs"] += 1
        r["new"] += (joined or "") >= since
        r["used_this_week"] += iid in used
        r["stopped"] += stopped.get(iid, 0)
    for ch, n in clicks.items():
        rows.setdefault(ch, {"channel": ch, **blank})["clicks"] = n
    for source, touch in web:
        utm = (json.loads(touch).get("utm_source") or "") if touch else ""
        ch = (source or re.sub(r"[^a-z0-9-]+", "-", utm.lower()).strip("-")[:30] or "website")
        rows.setdefault(ch, {"channel": ch, **blank})["signups"] += 1
    return {"days": days, "rows": sorted(rows.values(), key=lambda r: (-r["installs"] - r["signups"], -r["clicks"], r["channel"]))}


@app.get("/team", response_class=HTMLResponse)
def team_page():
    return HTMLResponse(PAGE("team.html").replace("__CONTACT__", json.dumps(CONTACT).replace("</", "<\\/")))


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(PAGE("admin.html"))


@app.get("/install.ps1", response_class=PlainTextResponse)
def install_ps1():
    return PlainTextResponse(PAGE("install.ps1"), media_type="text/plain; charset=utf-8")


@app.get("/install.sh", response_class=PlainTextResponse)
def install_sh():
    return PlainTextResponse(PAGE("install.sh"), media_type="text/plain; charset=utf-8")


# every person you talk to about Squidbrake: synced from a private repo, edited here, or read from a pasted conversation
import pipeline  # noqa: E402
pipeline.setup(app, db, admin, now)


# --------------------------------------------------------------------------- Stripe
# A payment on a Stripe Payment Link reaches the pilot it was for: the link carries the pilot's code
# (client_reference_id), else the email they paid with is matched. A subscription sets the pilot's MRR (so its hosted
# gateway's license runs a year), a one-time payment (the paid pilot) is added to what they paid, and a cancelled
# subscription sets MRR back to 0. Each sends you a message.
#   Stripe > Developers > Webhooks: https://squidbrake.com/v1/stripe/webhook, events checkout.session.completed and
#   customer.subscription.deleted; its signing secret goes in INSIGHTS_STRIPE_WEBHOOK_SECRET.
STRIPE_SECRET = os.getenv("INSIGHTS_STRIPE_WEBHOOK_SECRET", "")


def checkout_link(url: str, code: str, email: str | None = None, plan: str | None = None) -> str:
    """A Payment Link that says which pilot is paying for which plan ("code__plan": Stripe allows letters, digits,
    - and _ there), and fills in their email."""
    if not url:
        return ""
    from urllib.parse import quote
    ref = f"{code}__{plan}" if plan else code
    return f"{url}{'&' if '?' in url else '?'}client_reference_id={quote(ref)}" + \
        (f"&prefilled_email={quote(email)}" if email else "")


def stripe_signed(payload: bytes, header: str, secret: str, now_s: float | None = None) -> bool:
    """Stripe's signature: v1 = HMAC-SHA256(secret, "<t>.<payload>"), within 5 minutes."""
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    sigs = [p.split("=", 1)[1] for p in header.split(",") if p.startswith("v1=")]
    try:
        t = int(parts.get("t", ""))
    except ValueError:
        return False
    if abs((now_s or time.time()) - t) > 300:
        return False
    want = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(want, s) for s in sigs)


@app.post("/v1/stripe/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    if not STRIPE_SECRET or not stripe_signed(payload, request.headers.get("stripe-signature", ""), STRIPE_SECRET):
        raise HTTPException(400, "bad signature")
    ev = json.loads(payload)
    obj = (ev.get("data") or {}).get("object") or {}
    told = None
    with _lock, db() as c:
        if ev.get("type") == "checkout.session.completed":
            code, _, bought = (obj.get("client_reference_id") or "").partition("__")
            email = ((obj.get("customer_details") or {}).get("email") or "").strip().lower()
            p = c.execute("SELECT code, company FROM pilots WHERE code=?", (code,)).fetchone() if code else None
            p = p or (c.execute("SELECT code, company FROM pilots WHERE lower(email)=?", (email,)).fetchone()
                      if email else None)
            amount = _int(obj.get("amount_total")) // 100
            who = p["company"] if p else (email or "someone")
            if p and obj.get("mode") == "subscription":
                c.execute("UPDATE pilots SET mrr=?, paying_since=COALESCE(paying_since, ?), stripe_customer=? WHERE code=?",
                          (amount, now(), obj.get("customer"), p["code"]))
                if bought in PAID_PLANS:     # the plan they paid for: its license reaches the gateway (_license_for)
                    c.execute("UPDATE pilots SET plan=? WHERE code=?", (bought, p["code"]))
                # a dashboard waiting for this payment (or any hosted request not yet in line): it starts now
                if c.execute("UPDATE pilots SET queued_at=? WHERE code=? AND hosted=1 AND state='waiting' AND queued_at IS NULL",
                             (_front_of_line(c), p["code"])).rowcount:
                    _start_waiting(c)
            elif p:
                c.execute("UPDATE pilots SET paid_once=COALESCE(paid_once, 0)+?, stripe_customer=COALESCE(?, stripe_customer) "
                          "WHERE code=?", (amount, obj.get("customer"), p["code"]))
            told = (f"Squidbrake payment: {who} paid ${amount:,}{f' for {PLAN_NAMES[bought]}' if bought in PAID_PLANS else ''}"
                    f"{'/month' if obj.get('mode') == 'subscription' else ' (one-time)'}"
                    f"{'' if p else ' (no pilot matched: set it in the admin)'}.")
        elif ev.get("type") == "customer.subscription.deleted":
            p = c.execute("SELECT code, company FROM pilots WHERE stripe_customer=?", (obj.get("customer"),)).fetchone()
            if p:
                c.execute("UPDATE pilots SET mrr=0 WHERE code=?", (p["code"],))
                told = f"Squidbrake: {p['company']} cancelled their subscription."
    if told:
        notify(told)
    return {"ok": True}


@app.get("/health")
def health():
    return {"ok": True}


# --------------------------------------------------------------------------- the website (squidbrake.com)
# One site: the pages people read (home, pricing, docs, security, changelog), sign-up, the setup guides and the admin,
# all served here. The old address keeps answering installs and links; people opening a page there are sent here.

from fastapi.staticfiles import StaticFiles  # noqa: E402

SITE = HERE / "site"
SITE_PAGES = {"": "index.html", "docs": "docs.html", "security": "security.html", "pricing": "pricing.html",
              "changelog": "changelog.html", "about": "about.html", "benchmark": "benchmark.html", "index.md": "index.md",
              "llms.txt": "llms.txt", "robots.txt": "robots.txt", "sitemap.xml": "sitemap.xml",
              "favicon.ico": "favicon.ico", ".well-known/security.txt": "security.txt", "blog": "blog/index.html",
              "agent-security-audit": "agent-security-audit.html",
              "sample-agent-risk-report": "sample-agent-risk-report.html"}
if (SITE / "blog").is_dir():
    SITE_PAGES |= {f"blog/{p.stem}": f"blog/{p.name}" for p in (SITE / "blog").glob("*.html") if p.stem != "index"}
CLEAN = {v: k for k, v in SITE_PAGES.items() if v.endswith(".html")}   # docs.html -> /docs: one address per page
# Inline scripts and styles are part of every page; everything else is listed. Calendly is the booking widget,
# Google Tag Manager (GTM-5SHCVGFS) loads tags that send to Google Analytics.
SITE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://assets.calendly.com "
            "https://plausible.io https://*.googletagmanager.com; style-src 'self' 'unsafe-inline' https://assets.calendly.com; img-src 'self' data: https:; "
            "font-src 'self'; connect-src 'self' https://plausible.io https://*.googletagmanager.com https://*.google-analytics.com "
            "https://*.analytics.google.com; frame-src https://calendly.com; "
            "frame-ancestors 'self'; base-uri 'self'; form-action 'self'; object-src 'none'")
SECURITY_HEADERS = {"Strict-Transport-Security": "max-age=31536000", "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "strict-origin-when-cross-origin"}
OLD_HOSTS = {h.strip().lower() for h in os.getenv("INSIGHTS_REDIRECT_HOSTS", "").split(",") if h.strip()}
STAY = ("/v1/", "/install.", "/go/", "/health", "/assets/")       # installs and posted links call these by address

if SITE.is_dir():
    app.mount("/assets", StaticFiles(directory=SITE / "assets"), name="assets")


@app.middleware("http")
async def one_site(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if PUBLIC_URL and host in OLD_HOSTS and request.method == "GET" and not request.url.path.startswith(STAY):
        return RedirectResponse(PUBLIC_URL + request.url.path + (f"?{request.url.query}" if request.url.query else ""),
                                status_code=301)
    response = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    if request.url.path.startswith("/assets/"):
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    return response


# ---- share cards: one catch, a week, the incident score, as a page people post (squidbrake.com/caught?...).
# Made from the link alone, nothing stored. Every field is one short word or a number, so a card can't carry a
# command's arguments, a secret, or anyone's free text.
WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
AGENTS = {"claude-code": "Claude Code", "cursor": "Cursor", "codex": "Codex", "gemini-cli": "Gemini CLI",
          "vscode": "VS Code Copilot", "antigravity": "Antigravity", "qwen-code": "Qwen Code",
          "factory": "Factory Droid", "kiro": "Kiro"}       # connect.py AGENT_LABELS
CAUGHT = {"blocked": "blocked it", "rejected": "held it, and a person said no",
          "would-block": "would have blocked it", "would-hold": "would have held it for a person"}


def _card(request: Request, path: str, query: dict, kicker: str, big: str, title: str, lines: list[str]) -> HTMLResponse:
    url = f"{public_url(request)}{path}?{urlencode(query)}"
    e = lambda s: html.escape(s, quote=True)
    page = (PAGE("site/card.html").replace("__TITLE__", e(title)).replace("__DESC__", e(" · ".join(lines) or title))
            .replace("__URL__", e(url)).replace("__KICKER__", e(kicker)).replace("__BIG__", e(big))
            .replace("__LINES__", "".join(f"<li>{e(x)}</li>" for x in lines))
            .replace("__X__", e(f"https://x.com/intent/post?text={quote(title)}&url={quote(url)}"))
            .replace("__LI__", e(f"https://www.linkedin.com/sharing/share-offsite/?url={quote(url)}"))
            .replace("__GO__", f"/go/share-{path.strip('/')}"))
    return HTMLResponse(page)


@app.get("/caught", response_class=HTMLResponse, include_in_schema=False)
def caught_card(request: Request, what: str, outcome: str, agent: str = "", rule: str = "",
                s: int | None = Query(None, ge=0, le=7 * 86400)):
    """A dashboard's Share on one thing it caught: the program (never its arguments), the agent, the rule."""
    if not WORD.match(what) or outcome not in CAUGHT or (rule and not WORD.match(rule)):
        raise HTTPException(404)
    who = AGENTS.get(agent, "An AI agent")
    lines = [f"agent: {who}"] + ([f"rule: {rule}"] if rule else [])
    if s is not None and outcome == "rejected":
        lines.append(f"decided in {s} s" if s < 120 else f"decided in {round(s / 60)} min")
    query = {k: v for k, v in {"what": what, "outcome": outcome, "agent": agent if agent in AGENTS else "", "rule": rule,
                               "s": s if outcome == "rejected" else None}.items() if v not in ("", None)}
    return _card(request, "/caught", query, "Caught by Squidbrake", what,
                 f"{who} tried to run {what}. Squidbrake {CAUGHT[outcome]}.", lines)


@app.get("/week", response_class=HTMLResponse, include_in_schema=False)
def week_card(request: Request, e: int = Query(..., ge=0, le=10**8), h: int = Query(0, ge=0, le=10**8),
              b: int = Query(0, ge=0, le=10**8), r: int = Query(0, ge=0, le=10**8), d: int = Query(7, ge=1, le=90)):
    """A dashboard's Share my week: counts only."""
    period = "day" if d == 1 else "week" if d == 7 else f"{d} days"
    lines = [f"{e:,} actions checked", f"{h:,} held for a person", f"{r:,} rejected by a person", f"{b:,} blocked outright"]
    return _card(request, "/week", {"e": e, "h": h, "b": b, "r": r, "d": d}, f"My AI agents, last {period}",
                 f"{e:,} actions", f"My AI agents took {e:,} actions. {h + b:,} of them needed a brake.", lines)


@app.get("/score", response_class=HTMLResponse, include_in_schema=False)
def score_card(request: Request, n: int = Query(..., ge=0, le=100), of: int = Query(..., ge=1, le=100)):
    """incidents/replay.py's result: how many harmful actions from real AI-agent incidents a set of rules stops."""
    if n > of:
        raise HTTPException(404)
    return _card(request, "/score", {"n": n, "of": of}, "Real AI agent incidents, replayed", f"{n} / {of}",
                 f"Squidbrake stopped {n} of {of} harmful actions from real AI agent incidents.",
                 ["each one replayed step by step against the rules", "squidbrake.com/benchmark shows every one"])


# --------------------------------------------------------------------------- the end-of-day email (hosted)
# Every hosted dashboard's owner gets daily.py's email once a day from 7 pm in their own time zone (INSIGHTS_DAILY_HOUR,
# the tz their browser gave the start page; INSIGHTS_DAILY_TZ until it has), about their own day so far, made
# from the counts its gateway already shares (pilot.py: programs and sizes, never commands or their arguments).
# A day with no actions gets a nudge instead. Unset INSIGHTS_SMTP_HOST: nothing is sent.
import daily  # noqa: E402

SMTP = {"host": os.getenv("INSIGHTS_SMTP_HOST", ""), "port": int(os.getenv("INSIGHTS_SMTP_PORT", "465") or 465),
        "user": os.getenv("INSIGHTS_SMTP_USER", ""), "password": os.getenv("INSIGHTS_SMTP_PASSWORD", ""),
        "from": os.getenv("INSIGHTS_SMTP_FROM", "")}
DAILY_HOUR = int(os.getenv("INSIGHTS_DAILY_HOUR", "19") or 19)      # in each founder's own time zone
DEFAULT_TZ = os.getenv("INSIGHTS_DAILY_TZ", "UTC")                    # theirs isn't known yet (start page not opened)
EMAIL_BASE = (PUBLIC_URL or "https://pilots.squidbrake.com").rstrip("/")


def daily_off_token(code: str) -> str:
    return hmac.new(ADMIN_KEY.encode(), b"daily-off|" + code.encode(), hashlib.sha256).hexdigest()[:32]


def send_mail(to: str, subject: str, text: str, html_body: str, unsubscribe: str) -> bool:
    """One email through INSIGHTS_SMTP_*. Never raises."""
    import email.utils
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"], msg["To"] = subject[:200], to
    msg["From"] = SMTP["from"] or SMTP["user"]
    msg["List-Unsubscribe"] = f"<{unsubscribe}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"    # Gmail and Yahoo unsubscribe without opening a page
    msg["Date"] = email.utils.formatdate(usegmt=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=(msg["From"].rsplit("@", 1)[-1].strip("> ") or None))
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    try:
        smtp = smtplib.SMTP_SSL(SMTP["host"], SMTP["port"], timeout=20) if SMTP["port"] == 465 \
            else smtplib.SMTP(SMTP["host"], SMTP["port"], timeout=20)
        with smtp:
            if SMTP["port"] != 465:
                smtp.ehlo()
                if smtp.has_extn("starttls"):
                    smtp.starttls()
            if SMTP["user"]:
                smtp.login(SMTP["user"], SMTP["password"])
            smtp.send_message(msg)
        return True
    except Exception as e:                              # noqa: BLE001  (tried again tomorrow)
        print("daily email to a pilot failed:", str(e)[:200], flush=True)
        return False


def _effect(saved: dict) -> str | None:
    parts = [f"{n:,} {unit}" for unit, n in saved.items() if n]
    return ("Touches " + " and ".join(parts)) if parts else None


def daily_for(c, p, day: str, since: str, until: str) -> dict:
    """The day's report for one hosted pilot, in the shape daily.build reads, from the shared counts. Catches are
    those between since and until (UTC, "YYYY-MM-DDTHH:MM"): the founder's own day so far. Counts come per UTC day
    (pilot.py), so `day` is the UTC date that holds most of it (the one their noon falls on)."""
    ids = [r[0] for r in c.execute("SELECT install_id FROM installs WHERE code=? AND left_at IS NULL", (p["code"],))]
    marks = ",".join("?" * len(ids))
    tot: dict[str, int] = {}
    caught, waits = [], []
    if ids:
        for (counts,) in c.execute(f"SELECT counts FROM days WHERE day=? AND install_id IN ({marks})", (day, *ids)):
            for k, v in json.loads(counts).items():
                tot[k] = tot.get(k, 0) + _int(v)
        for (data,) in c.execute(f"SELECT data FROM catches WHERE t >= ? AND t <= ? AND install_id IN ({marks}) "
                                 "ORDER BY t DESC", (since, until, *ids)):
            x = json.loads(data)
            if x.get("decide_s") is not None and x.get("outcome") in ("approved", "rejected"):
                waits.append(x["decide_s"])
            if x.get("outcome") not in ("blocked", "rejected"):
                continue
            prog = x.get("program")
            caught.append({"at": x["t"] + ":00Z", "agent": x.get("agent") or "", "tool": x.get("tool") or "",
                           "what": f"{prog} …" if prog else (x.get("tool") or "an action"), "outcome": x["outcome"],
                           "why": x.get("why") or "", "by": None, "note": None, "effect": _effect(x.get("saved") or {}),
                           "share": {"rule": x.get("rule")}})
    seen, picked = set(), []
    for x in sorted(caught, key=lambda x: x["outcome"] != "blocked"):     # blocked first, the same thing once
        if (x["outcome"], x["what"], x["share"]["rule"]) not in seen:
            seen.add((x["outcome"], x["what"], x["share"]["rule"]))
            picked.append(x)
    waits.sort()
    real = tot.get("real", tot.get("events", 0))
    report = {"total": real, "by_status": {"failed": tot.get("failed", 0)}, "agents": [], "top_tools": [],
              "blocked_by_rule": [{"count": tot.get("blocked", 0)}] if tot.get("blocked") else [],
              "approvals": {"held": tot.get("held", 0), "approved": tot.get("approved", 0),
                            "rejected": tot.get("rejected", 0), "waiting_now": 0,
                            "median_seconds_to_decide": waits[len(waits) // 2] if waits else None},
              "shadow": {"would_block": tot.get("would_block", 0), "would_hold": tot.get("would_hold", 0)},
              "audit": None}
    return {"report": report, "catches": picked[:8], "ever_used": _connected(c, p["code"])}


def _zone(tz: str | None):
    try:
        return ZoneInfo(tz or DEFAULT_TZ)
    except Exception:                                   # noqa: BLE001
        return timezone.utc


def maybe_send_daily(now_utc: datetime | None = None, send=None) -> int:
    """Once a day per hosted dashboard, from DAILY_HOUR in its owner's time zone (until their midnight, so a restart
    at 7 pm doesn't lose the day): its owner's email. Returns how many went out."""
    send = send or send_mail
    t = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not ((SMTP["host"] and ADMIN_KEY) or send is not send_mail):
        return 0
    sent = 0
    with db() as c:
        pilots = c.execute("SELECT code, email, subdomain, state, tz, created_at FROM pilots WHERE hosted=1 AND email IS NOT NULL "
                           "AND email != '' AND COALESCE(daily_off, 0) = 0 AND state IN ('running', 'sleeping')").fetchall()
    for p in pilots:
        local = t.astimezone(_zone(p["tz"]))
        if local.hour < DAILY_HOUR:
            continue
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        utc = lambda x: x.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        counts_day = (midnight + timedelta(hours=12)).astimezone(timezone.utc).date().isoformat()
        with _lock, db() as c:
            if c.execute("INSERT OR IGNORE INTO daily_sent (code, day) VALUES (?, ?)",
                         (p["code"], local.date().isoformat())).rowcount != 1:
                continue                                  # already sent today (or another process is sending it)
            got = daily_for(c, p, counts_day, utc(midnight), utc(t))
        start = f"{EMAIL_BASE}/start/{quote(p['code'])}"
        off = f"{EMAIL_BASE}/daily-off/{quote(p['code'])}?t={daily_off_token(p['code'])}"
        # a sleeping dashboard wakes from its start page; an awake one opens straight away
        dash = (dashboard_url(p["subdomain"]) or "") if p["state"] == "running" else ""
        d = daily.build(got["report"], got["catches"], f"{local:%A} {local.day} {local:%B}", dash,
                        day_number=local.toordinal(), ever_used=got["ever_used"], connect_url=start, unsubscribe=off,
                        zone=local.tzinfo)
        if d["nudge"]:      # a quiet day: every day for the first three, then once a week, so it isn't a daily nag
            age = (local.date() - datetime.fromisoformat(p["created_at"]).astimezone(local.tzinfo).date()).days \
                if p["created_at"] else 0
            if age >= 3 and age % 7:
                continue
        if not dash and d["nudge"]:
            d["nudge"]["cta"] = (d["nudge"]["cta"][0], start)
        sent += bool(send(p["email"], daily.subject(d), daily.text(d), daily.html(d), off))
    return sent


def _daily_loop() -> None:
    while True:
        try:
            maybe_send_daily()
        except Exception as e:                          # noqa: BLE001
            print("daily emails failed:", str(e)[:200], flush=True)
        time.sleep(600)


if SMTP["host"] and ADMIN_KEY:           # the key signs each email's "stop these" link
    threading.Thread(target=_daily_loop, daemon=True).start()


@app.api_route("/daily-off/{code}", methods=["GET", "POST"], response_class=HTMLResponse, include_in_schema=False)
def daily_off(code: str, t: str = ""):
    if not hmac.compare_digest(t, daily_off_token(code)):
        raise HTTPException(404)
    with _lock, db() as c:
        c.execute("UPDATE pilots SET daily_off=1 WHERE code=?", (code,))
    return HTMLResponse("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                        "<title>Squidbrake</title><body style='font:16px/1.5 Arial,sans-serif;max-width:520px;"
                        "margin:60px auto;padding:0 16px;color:#1E2A23'><h1>Done 🦑</h1><p>No more daily emails. "
                        "Your dashboard keeps working exactly as before.</p></body>")


# HEAD too: crawlers and link checkers send it, and a 405 reads to them as a broken page.
@app.api_route("/{page:path}", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def site_page(page: str = ""):
    if page in CLEAN:
        return RedirectResponse(f"/{CLEAN[page]}", status_code=301)
    name = SITE_PAGES.get(page)
    if not name or not (SITE / name).is_file():
        raise HTTPException(404)
    if name.endswith(".html"):
        return HTMLResponse((SITE / name).read_text(encoding="utf-8"),
                            headers={"Content-Security-Policy": SITE_CSP, "Cache-Control": "public, max-age=300"})
    if name.endswith(".ico"):
        return FileResponse(SITE / name, media_type="image/x-icon", headers={"Cache-Control": "public, max-age=86400"})
    kind = {".md": "text/markdown", ".xml": "application/xml"}.get(Path(name).suffix, "text/plain")
    return PlainTextResponse((SITE / name).read_text(encoding="utf-8"), media_type=f"{kind}; charset=utf-8")
