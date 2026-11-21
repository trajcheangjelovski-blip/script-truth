#!/usr/bin/env python3
"""Truth Scheduler v6.2 Central Control Coordinator server.

Runs on one private server and gives multiple scheduler clients shared memory.
The server stores per-account settings, story assignments, planned actions and
actual action history in SQLite. It also validates each client's signed license
before accepting API calls.

No third-party web framework is required; only `cryptography` is needed for
license verification.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import difflib
import re
import json
import os
import secrets
import sqlite3
import newsroom
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

BASE_DIR = Path(os.environ.get("COORDINATOR_DATA_DIR", str(Path(__file__).resolve().parent)))
BASE_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = BASE_DIR / "server_config.json"
DB_PATH = BASE_DIR / "coordinator.db"
PUBLIC_KEY_PATH = BASE_DIR / "license_public_key.pem"
PRODUCT_ID = "truth_scheduler"
TOKEN_PREFIX = "TSL1"
SERVER_VERSION = "6.2"

DEFAULT_POLICY = {
    "high_score_threshold": 85,
    "max_accounts_normal": 2,
    "max_accounts_high": 2,
    "max_accounts_breaking": 3,
    "same_account_story_cooldown_hours": 24,
    "cross_account_story_gap_minutes": 30,
    "account_min_action_gap_minutes": 10,
    "planned_assignment_ttl_minutes": 120,
    "category_window_minutes": 90,
    "max_same_category_in_window": 3,
    "comment_similarity_threshold_percent": 82,
    "comment_similarity_lookback_days": 7,
    "max_accounts_comment_same_story": 2,
    "online_after_minutes": 5,
}

CONFIG_LOCK = threading.Lock()
DB_LOCK = threading.RLock()


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _random_password(n: int = 20) -> str:
    return secrets.token_urlsafe(n)[:n]


def ensure_config() -> dict:
    with CONFIG_LOCK:
        if CONFIG_PATH.exists():
            try:
                cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
        else:
            cfg = {}
        changed = False
        defaults = {
            "bind": "0.0.0.0",
            "port": 8787,
            "api_key": secrets.token_urlsafe(32),
            "admin_user": "admin",
            "admin_password": _random_password(24),
            "policy": dict(DEFAULT_POLICY),
        }
        for key, value in defaults.items():
            if key not in cfg:
                cfg[key] = value
                changed = True
        if not isinstance(cfg.get("policy"), dict):
            cfg["policy"] = {}
            changed = True
        for key, value in DEFAULT_POLICY.items():
            if key not in cfg["policy"]:
                cfg["policy"][key] = value
                changed = True
        if changed or not CONFIG_PATH.exists():
            CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return cfg


def save_config(cfg: dict) -> None:
    with CONFIG_LOCK:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False, factory=ClosingConnection)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db() -> None:
    with db() as con:
        newsroom.init(con)
    with DB_LOCK, db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_name TEXT PRIMARY KEY,
                device_id TEXT,
                role TEXT NOT NULL DEFAULT 'traffic',
                enabled INTEGER NOT NULL DEFAULT 1,
                license_id TEXT,
                license_customer TEXT,
                version TEXT,
                last_seen TEXT,
                observed_settings_json TEXT NOT NULL DEFAULT '{}',
                override_settings_json TEXT NOT NULL DEFAULT '{}',
                observed_modules_json TEXT NOT NULL DEFAULT '{}',
                override_modules_json TEXT NOT NULL DEFAULT '{}',
                profile_json TEXT NOT NULL DEFAULT '{}',
                queue_snapshot_json TEXT NOT NULL DEFAULT '[]',
                last_error TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS stories (
                story_id TEXT PRIMARY KEY,
                source_account TEXT,
                url TEXT,
                title TEXT,
                created_at TEXT,
                priority_score INTEGER NOT NULL DEFAULT 50,
                breaking INTEGER NOT NULL DEFAULT 0,
                critical INTEGER NOT NULL DEFAULT 0,
                categories_json TEXT NOT NULL DEFAULT '[]',
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS assignments (
                assignment_id TEXT PRIMARY KEY,
                story_id TEXT NOT NULL,
                account_name TEXT NOT NULL,
                action_type TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'planned',
                proposed_at TEXT,
                planned_at TEXT NOT NULL,
                expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                posted_at TEXT,
                remote_id TEXT,
                reason TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(story_id) REFERENCES stories(story_id),
                FOREIGN KEY(account_name) REFERENCES accounts(account_name)
            );
            CREATE INDEX IF NOT EXISTS idx_assign_story ON assignments(story_id, state, planned_at);
            CREATE INDEX IF NOT EXISTS idx_assign_account ON assignments(account_name, state, planned_at);

            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                assignment_id TEXT,
                story_id TEXT,
                account_name TEXT NOT NULL,
                action_type TEXT NOT NULL,
                action_at TEXT NOT NULL,
                success INTEGER NOT NULL DEFAULT 1,
                remote_id TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_actions_account_time ON actions(account_name, action_at);
            CREATE INDEX IF NOT EXISTS idx_actions_story_time ON actions(story_id, action_at);
            """
        )
        # Safe schema migration for servers upgraded from an earlier v6 build.
        cols = {r[1] for r in con.execute("PRAGMA table_info(accounts)").fetchall()}
        if "profile_json" not in cols:
            con.execute("ALTER TABLE accounts ADD COLUMN profile_json TEXT NOT NULL DEFAULT '{}'")
        if "queue_snapshot_json" not in cols:
            con.execute("ALTER TABLE accounts ADD COLUMN queue_snapshot_json TEXT NOT NULL DEFAULT '[]'")
        if "observed_modules_json" not in cols:
            con.execute("ALTER TABLE accounts ADD COLUMN observed_modules_json TEXT NOT NULL DEFAULT '{}'")
        if "override_modules_json" not in cols:
            con.execute("ALTER TABLE accounts ADD COLUMN override_modules_json TEXT NOT NULL DEFAULT '{}'")


def b64decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def validate_license(token: str, expected_device: str) -> tuple[bool, str, dict]:
    token = str(token or "").strip()
    if not token:
        return False, "No license token supplied.", {}
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        return False, "Invalid license format.", {}
    try:
        payload = b64decode(parts[1])
        sig = b64decode(parts[2])
        key = serialization.load_pem_public_key(PUBLIC_KEY_PATH.read_bytes())
        key.verify(sig, payload)
        claims = json.loads(payload.decode("utf-8"))
    except InvalidSignature:
        return False, "Invalid license signature.", {}
    except Exception as exc:
        return False, f"Could not read license: {exc}", {}
    if claims.get("product") != PRODUCT_ID:
        return False, "License is for a different product.", claims
    licensed_device = str(claims.get("machine_id") or "").strip().upper()
    if not licensed_device or licensed_device != str(expected_device or "").strip().upper():
        return False, "License does not belong to this device.", claims
    expiry = parse_dt(claims.get("expires_at"))
    if expiry and utc_now() >= expiry:
        return False, "License has expired.", claims
    return True, "OK", claims


def json_load(text: str | None, default: Any) -> Any:
    try:
        value = json.loads(text or "")
        return value
    except Exception:
        return default


def policy(cfg: dict) -> dict:
    p = dict(DEFAULT_POLICY)
    p.update(cfg.get("policy") or {})
    return p


def ensure_account(con: sqlite3.Connection, name: str, *, device_id: str = "", role: str = "traffic", license_claims: dict | None = None, version: str = "") -> sqlite3.Row:
    claims = license_claims or {}
    now = iso()
    con.execute(
        """
        INSERT INTO accounts(account_name, device_id, role, enabled, license_id, license_customer, version, last_seen)
        VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(account_name) DO UPDATE SET
            device_id=excluded.device_id,
            role=excluded.role,
            license_id=excluded.license_id,
            license_customer=excluded.license_customer,
            version=excluded.version,
            last_seen=excluded.last_seen
        """,
        (name, device_id, role or "traffic", 1, claims.get("license_id"), claims.get("customer"), version, now),
    )
    return con.execute("SELECT * FROM accounts WHERE account_name=?", (name,)).fetchone()


def active_assignment(row: sqlite3.Row, now: datetime, ttl_minutes: int) -> bool:
    state = str(row["state"] or "")
    if state == "posted":
        return True
    if state not in {"planned", "authorized"}:
        return False
    expiry = parse_dt(row["expires_at"])
    if expiry:
        return expiry > now
    updated = parse_dt(row["updated_at"]) or parse_dt(row["created_at"])
    return bool(updated and updated + timedelta(minutes=ttl_minutes) > now)


def story_account_limit(story: sqlite3.Row, p: dict) -> int:
    if int(story["breaking"] or 0) or int(story["critical"] or 0):
        return max(1, int(p["max_accounts_breaking"]))
    if int(story["priority_score"] or 0) >= int(p["high_score_threshold"]):
        return max(1, int(p["max_accounts_high"]))
    return max(1, int(p["max_accounts_normal"]))


def account_effective_settings(row: sqlite3.Row) -> dict:
    observed = json_load(row["observed_settings_json"], {})
    override = json_load(row["override_settings_json"], {})
    effective = dict(observed if isinstance(observed, dict) else {})
    if isinstance(override, dict):
        effective.update(override)
    return effective


def register_story_db(con: sqlite3.Connection, story: dict) -> sqlite3.Row:
    sid = str(story.get("story_id") or story.get("status_id") or "").strip()
    if not sid:
        raise ValueError("story_id is required")
    cats = story.get("categories") or []
    if isinstance(cats, str):
        cats = [x.strip() for x in cats.split(",") if x.strip()]
    now = iso()
    con.execute(
        """
        INSERT INTO stories(story_id, source_account, url, title, created_at, priority_score, breaking, critical, categories_json, first_seen, last_seen)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(story_id) DO UPDATE SET
            source_account=COALESCE(NULLIF(excluded.source_account,''), stories.source_account),
            url=COALESCE(NULLIF(excluded.url,''), stories.url),
            title=COALESCE(NULLIF(excluded.title,''), stories.title),
            created_at=COALESCE(NULLIF(excluded.created_at,''), stories.created_at),
            priority_score=MAX(stories.priority_score, excluded.priority_score),
            breaking=MAX(stories.breaking, excluded.breaking),
            critical=MAX(stories.critical, excluded.critical),
            categories_json=CASE WHEN excluded.categories_json != '[]' THEN excluded.categories_json ELSE stories.categories_json END,
            last_seen=excluded.last_seen
        """,
        (
            sid,
            str(story.get("source_account") or ""),
            str(story.get("url") or ""),
            str(story.get("title") or "")[:1000],
            str(story.get("created_at") or ""),
            max(0, min(100, int(story.get("priority_score", 50) or 50))),
            int(bool(story.get("breaking"))),
            int(bool(story.get("critical"))),
            json.dumps(cats, ensure_ascii=False),
            now,
            now,
        ),
    )
    return con.execute("SELECT * FROM stories WHERE story_id=?", (sid,)).fetchone()


def claim_assignment(con: sqlite3.Connection, cfg: dict, account_name: str, story_data: dict, proposed_at: str, action_type: str) -> dict:
    now = utc_now()
    p = policy(cfg)
    story = register_story_db(con, story_data)
    account = con.execute("SELECT * FROM accounts WHERE account_name=?", (account_name,)).fetchone()
    if not account:
        return {"ok": False, "allowed": False, "reason": "Account is not registered."}
    if not int(account["enabled"] or 0):
        return {"ok": True, "allowed": False, "temporary": True, "reason": "Account is disabled by the coordinator administrator."}

    ttl = max(10, int(p["planned_assignment_ttl_minutes"]))
    rows = con.execute(
        "SELECT * FROM assignments WHERE story_id=? ORDER BY planned_at DESC",
        (story["story_id"],),
    ).fetchall()
    active = [r for r in rows if active_assignment(r, now, ttl)]

    # Same account must not take the same story repeatedly within the configured
    # memory window, even if the local PC has been reinstalled or history reset.
    cooldown_hours = max(1, int(p["same_account_story_cooldown_hours"]))
    cooldown_since = now - timedelta(hours=cooldown_hours)
    for r in rows:
        if r["account_name"] != account_name:
            continue
        when = parse_dt(r["posted_at"]) or parse_dt(r["planned_at"]) or parse_dt(r["created_at"])
        if r["state"] not in {"cancelled", "failed"} and when and when >= cooldown_since:
            return {
                "ok": True,
                "allowed": False,
                "permanent": True,
                "reason": f"{account_name} already has this story in shared memory within {cooldown_hours}h.",
            }

    distinct_accounts = {str(r["account_name"]) for r in active}
    limit = story_account_limit(story, p)
    if account_name not in distinct_accounts and len(distinct_accounts) >= limit:
        return {
            "ok": True,
            "allowed": False,
            "reason": f"Story already reached its cross-account limit ({limit} account(s)).",
            "story_account_limit": limit,
            "permanent": True,
        }

    proposed = parse_dt(proposed_at) or now
    planned = max(proposed, now)

    # Space the same story across accounts instead of allowing simultaneous
    # boosts from several PCs.
    cross_gap = timedelta(minutes=max(0, int(p["cross_account_story_gap_minutes"])))
    latest_story_time = None
    for r in active:
        when = parse_dt(r["posted_at"]) or parse_dt(r["planned_at"])
        if when and (latest_story_time is None or when > latest_story_time):
            latest_story_time = when
    actual_row = con.execute(
        "SELECT action_at FROM actions WHERE story_id=? AND success=1 AND action_type='retruth' ORDER BY action_at DESC LIMIT 1",
        (story["story_id"],),
    ).fetchone()
    if actual_row:
        actual_when = parse_dt(actual_row["action_at"])
        if actual_when and (latest_story_time is None or actual_when > latest_story_time):
            latest_story_time = actual_when
    if latest_story_time:
        planned = max(planned, latest_story_time + cross_gap)

    # Central account-level gap protects against a manual action on one PC and
    # an Auto Retruth task firing immediately after it.
    account_gap = timedelta(minutes=max(0, int(p["account_min_action_gap_minutes"])))
    last_action_row = con.execute(
        "SELECT action_at FROM actions WHERE account_name=? AND success=1 ORDER BY action_at DESC LIMIT 1",
        (account_name,),
    ).fetchone()
    if last_action_row:
        last_action = parse_dt(last_action_row["action_at"])
        if last_action:
            planned = max(planned, last_action + account_gap)

    # Topic diversity: if the same account has already pushed too many stories
    # from one category recently, defer normal stories. Breaking/critical stories
    # are exempt. This is intentionally conservative and can be disabled with 0.
    categories = json_load(story["categories_json"], [])
    max_same = max(0, int(p["max_same_category_in_window"]))
    category_window = max(1, int(p["category_window_minutes"]))
    if max_same and categories and not int(story["breaking"] or 0) and not int(story["critical"] or 0):
        cutoff = iso(now - timedelta(minutes=category_window))
        recent_story_rows = con.execute(
            """
            SELECT s.categories_json
            FROM actions a JOIN stories s ON s.story_id=a.story_id
            WHERE a.account_name=? AND a.success=1 AND a.action_at>=?
            """,
            (account_name, cutoff),
        ).fetchall()
        counts: dict[str, int] = {}
        for rr in recent_story_rows:
            for cat in json_load(rr["categories_json"], []):
                k = str(cat).strip().casefold()
                if k:
                    counts[k] = counts.get(k, 0) + 1
        saturated = [c for c in categories if counts.get(str(c).strip().casefold(), 0) >= max_same]
        if saturated and len(saturated) == len(categories):
            return {
                "ok": True,
                "allowed": False,
                "temporary": True,
                "retry_after": iso(now + timedelta(minutes=max(15, category_window // 2))),
                "reason": f"Topic diversity rule: this account already used {max_same}+ recent story/stories in category {', '.join(map(str, saturated))}.",
            }

    assignment_id = uuid.uuid4().hex[:16]
    expires = planned + timedelta(minutes=ttl)
    con.execute(
        """
        INSERT INTO assignments(assignment_id, story_id, account_name, action_type, state, proposed_at, planned_at, expires_at, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        (assignment_id, story["story_id"], account_name, action_type, "planned", iso(proposed), iso(planned), iso(expires), iso(now), iso(now)),
    )
    return {
        "ok": True,
        "allowed": True,
        "assignment_id": assignment_id,
        "planned_at": iso(planned),
        "story_account_limit": limit,
        "current_story_accounts": sorted(distinct_accounts | {account_name}),
    }


def safe_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except Exception:
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = "TruthSchedulerCoordinator/6.2"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[{iso()}] {self.client_address[0]} - {fmt % args}")

    @property
    def cfg(self) -> dict:
        return self.server.cfg  # type: ignore[attr-defined]

    def send_json(self, data: dict, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_html(self, text: str, status: int = 200) -> None:
        raw = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_json(self) -> dict:
        length = safe_int(self.headers.get("Content-Length", "0"), 0, 0, 2_000_000)
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}

    def api_auth(self) -> tuple[bool, dict]:
        supplied = self.headers.get("X-Coordinator-Key", "")
        if not secrets.compare_digest(str(supplied), str(self.cfg.get("api_key") or "")):
            self.send_json({"ok": False, "error": "Invalid coordinator API key."}, 401)
            return False, {}
        device = self.headers.get("X-Device-ID", "")
        valid, reason, claims = validate_license(self.headers.get("X-Truth-License", ""), device)
        if not valid:
            self.send_json({"ok": False, "error": reason}, 403)
            return False, {}
        return True, claims

    def admin_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Truth Scheduler Admin"')
            self.end_headers()
            return False
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
            user, password = decoded.split(":", 1)
        except Exception:
            user, password = "", ""
        if not (
            secrets.compare_digest(user, str(self.cfg.get("admin_user") or "admin"))
            and secrets.compare_digest(password, str(self.cfg.get("admin_password") or ""))
        ):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Truth Scheduler Admin"')
            self.end_headers()
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if newsroom.handle(self, path, db):
            return
        if path == "/api/v1/health":
            self.send_json({"ok": True, "version": SERVER_VERSION, "time": iso()})
            return
        if path == "/":
            if not self.admin_auth():
                return
            self.send_html(self.dashboard())
            return
        self.send_json({"ok": False, "error": "Not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if newsroom.handle(self, path, db):
            return
        if path.startswith("/admin/"):
            if not self.admin_auth():
                return
            self.handle_admin(path)
            return
        ok, claims = self.api_auth()
        if not ok:
            return
        try:
            data = self.read_json()
            if path == "/api/v1/heartbeat":
                self.api_heartbeat(data, claims)
            elif path == "/api/v1/stories/register":
                self.api_story_register(data)
            elif path == "/api/v1/assignments/claim":
                self.api_assignment_claim(data)
            elif path == "/api/v1/assignments/update":
                self.api_assignment_update(data)
            elif path == "/api/v1/assignments/authorize":
                self.api_assignment_authorize(data)
            elif path == "/api/v1/actions/record":
                self.api_action_record(data)
            elif path == "/api/v1/comments/check":
                self.api_comment_check(data)
            elif path == "/api/v1/accounts/state":
                self.api_account_state(data)
            else:
                self.send_json({"ok": False, "error": "Not found"}, 404)
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)

    def _bound_account(self, con: sqlite3.Connection, name: str) -> sqlite3.Row | None:
        row = con.execute("SELECT * FROM accounts WHERE account_name=?", (name,)).fetchone()
        if not row:
            self.send_json({"ok": False, "error": "Account is not registered. Run a heartbeat/test first."}, 409)
            return None
        expected = str(row["device_id"] or "").strip().upper()
        actual = str(self.headers.get("X-Device-ID") or "").strip().upper()
        if expected and expected != actual:
            self.send_json({"ok": False, "error": "This account is bound to another licensed device. Reset its device binding from the admin dashboard before moving it."}, 409)
            return None
        return row

    def api_heartbeat(self, data: dict, claims: dict) -> None:
        name = str(data.get("account_name") or "").strip()
        if not name:
            raise ValueError("account_name is required")
        observed = data.get("observed_auto_settings") or {}
        observed_modules = data.get("observed_modules") if isinstance(data.get("observed_modules"), dict) else {}
        queue_snapshot = data.get("queue_snapshot") if isinstance(data.get("queue_snapshot"), list) else []
        incoming_device = str(data.get("device_id") or self.headers.get("X-Device-ID") or "").strip()
        with DB_LOCK, db() as con:
            existing = con.execute("SELECT * FROM accounts WHERE account_name=?", (name,)).fetchone()
            if existing and str(existing["device_id"] or "").strip() and str(existing["device_id"]).strip().upper() != incoming_device.upper():
                self.send_json({
                    "ok": False,
                    "error": "Account is already bound to another device. Use Reset device binding in the admin dashboard before moving this account.",
                }, 409)
                return
            row = ensure_account(
                con,
                name,
                device_id=incoming_device,
                role=str(data.get("role") or "traffic"),
                license_claims=claims,
                version=str(data.get("version") or ""),
            )
            con.execute(
                "UPDATE accounts SET observed_settings_json=?, observed_modules_json=?, queue_snapshot_json=?, last_error='' WHERE account_name=?",
                (
                    json.dumps(observed, ensure_ascii=False),
                    json.dumps(observed_modules, ensure_ascii=False),
                    json.dumps(queue_snapshot[:200], ensure_ascii=False),
                    name,
                ),
            )
            row = con.execute("SELECT * FROM accounts WHERE account_name=?", (name,)).fetchone()
            self.send_json({
                "ok": True,
                "account_enabled": bool(row["enabled"]),
                "overrides": json_load(row["override_settings_json"], {}),
                "module_overrides": json_load(row["override_modules_json"], {}),
                "effective_settings": account_effective_settings(row),
                "profile": json_load(row["profile_json"], {}),
                "server_time": iso(),
            })

    def api_story_register(self, data: dict) -> None:
        with DB_LOCK, db() as con:
            row = register_story_db(con, data)
            self.send_json({"ok": True, "story_id": row["story_id"]})

    def api_assignment_claim(self, data: dict) -> None:
        name = str(data.get("account_name") or "").strip()
        story = data.get("story") or {}
        if not name or not isinstance(story, dict):
            raise ValueError("account_name and story are required")
        with DB_LOCK, db() as con:
            # Existing account registration is intentionally required; heartbeat
            # is what binds the current licensed device to the account.
            if self._bound_account(con, name) is None:
                return
            result = claim_assignment(
                con,
                self.cfg,
                name,
                story,
                str(data.get("proposed_at") or iso()),
                str(data.get("action_type") or "retruth"),
            )
            self.send_json(result)

    def api_assignment_update(self, data: dict) -> None:
        aid = str(data.get("assignment_id") or "").strip()
        state = str(data.get("state") or "").strip().lower()
        if not aid or state not in {"planned", "authorized", "posted", "cancelled", "failed"}:
            raise ValueError("Valid assignment_id/state are required")
        with DB_LOCK, db() as con:
            row = con.execute("SELECT * FROM assignments WHERE assignment_id=?", (aid,)).fetchone()
            if not row:
                self.send_json({"ok": False, "error": "Assignment not found"}, 404)
                return
            if self._bound_account(con, str(row["account_name"] or "")) is None:
                return
            posted_at = iso() if state == "posted" else row["posted_at"]
            planned_at = str(data.get("planned_at") or row["planned_at"] or "")
            con.execute(
                "UPDATE assignments SET state=?, updated_at=?, posted_at=?, planned_at=?, remote_id=COALESCE(NULLIF(?,''),remote_id), reason=COALESCE(NULLIF(?,''),reason) WHERE assignment_id=?",
                (state, iso(), posted_at, planned_at, str(data.get("remote_id") or ""), str(data.get("reason") or ""), aid),
            )
            self.send_json({"ok": True})

    def api_assignment_authorize(self, data: dict) -> None:
        aid = str(data.get("assignment_id") or "").strip()
        name = str(data.get("account_name") or "").strip()
        if not aid or not name:
            raise ValueError("assignment_id and account_name are required")
        with DB_LOCK, db() as con:
            acct = self._bound_account(con, name)
            if acct is None:
                return
            if not int(acct["enabled"] or 0):
                self.send_json({"ok": True, "allowed": False, "reason": "Account disabled by administrator."})
                return
            row = con.execute("SELECT * FROM assignments WHERE assignment_id=? AND account_name=?", (aid, name)).fetchone()
            if not row:
                self.send_json({"ok": True, "allowed": False, "reason": "Assignment is missing from shared memory."})
                return
            if row["state"] in {"cancelled", "failed"}:
                self.send_json({"ok": True, "allowed": False, "reason": f"Assignment is {row['state']}."})
                return
            planned = parse_dt(row["planned_at"])
            if planned and utc_now() + timedelta(seconds=5) < planned:
                self.send_json({"ok": True, "allowed": False, "defer_until": row["planned_at"], "reason": "Central planned time has not arrived yet."})
                return
            con.execute("UPDATE assignments SET state='authorized', updated_at=? WHERE assignment_id=?", (iso(), aid))
            self.send_json({"ok": True, "allowed": True})

    def api_action_record(self, data: dict) -> None:
        name = str(data.get("account_name") or "").strip()
        if not name:
            raise ValueError("account_name is required")
        aid = str(data.get("assignment_id") or "").strip()
        story_id = str(data.get("story_id") or "").strip()
        action_type = str(data.get("action_type") or "unknown")
        success = bool(data.get("success", True))
        remote_id = str(data.get("remote_id") or "")
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        now = iso()
        with DB_LOCK, db() as con:
            if self._bound_account(con, name) is None:
                return
            con.execute(
                "INSERT INTO actions(assignment_id, story_id, account_name, action_type, action_at, success, remote_id, metadata_json) VALUES(?,?,?,?,?,?,?,?)",
                (aid or None, story_id or None, name, action_type, now, int(success), remote_id, json.dumps(metadata, ensure_ascii=False)),
            )
            if aid:
                state = "posted" if success else "failed"
                con.execute(
                    "UPDATE assignments SET state=?, updated_at=?, posted_at=?, remote_id=?, reason=? WHERE assignment_id=?",
                    (state, now, now if success else None, remote_id, "" if success else str(metadata.get("error") or ""), aid),
                )
            self.send_json({"ok": True, "recorded_at": now})

    def api_comment_check(self, data: dict) -> None:
        account_name = str(data.get("account_name") or "").strip()
        story_id = str(data.get("story_id") or "").strip()
        comment = str(data.get("comment") or "").strip()
        if not account_name or not comment:
            raise ValueError("account_name and comment are required")

        def norm(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

        p = policy(self.cfg)
        threshold = max(50, min(100, int(p.get("comment_similarity_threshold_percent", 82)))) / 100.0
        days = max(1, int(p.get("comment_similarity_lookback_days", 7)))
        cutoff = iso(utc_now() - timedelta(days=days))
        max_same_story = max(1, int(p.get("max_accounts_comment_same_story", 2)))
        with DB_LOCK, db() as con:
            if self._bound_account(con, account_name) is None:
                return
            if story_id:
                rows = con.execute(
                    "SELECT DISTINCT account_name FROM actions WHERE story_id=? AND action_type='ai_comment' AND success=1 AND action_at>=?",
                    (story_id, cutoff),
                ).fetchall()
                already = {str(r["account_name"]) for r in rows}
                if account_name not in already and len(already) >= max_same_story:
                    self.send_json({
                        "ok": True, "allowed": False, "reason": f"Comment limit reached for this story ({max_same_story} accounts).",
                        "similarity": 0, "closest": "",
                    })
                    return

            rows = con.execute(
                "SELECT account_name, metadata_json FROM actions WHERE action_type='ai_comment' AND success=1 AND action_at>=? ORDER BY action_at DESC LIMIT 600",
                (cutoff,),
            ).fetchall()
        candidate = norm(comment)
        best_ratio = 0.0
        best_text = ""
        best_account = ""
        for row in rows:
            meta = json_load(row["metadata_json"], {})
            other = str(meta.get("comment") or "").strip()
            if not other:
                continue
            ratio = difflib.SequenceMatcher(None, candidate, norm(other)).ratio()
            # Token overlap catches paraphrases with only small word-order changes.
            a = set(candidate.split())
            b = set(norm(other).split())
            jaccard = (len(a & b) / max(1, len(a | b))) if a and b else 0.0
            combined = max(ratio, jaccard)
            if combined > best_ratio:
                best_ratio = combined
                best_text = other
                best_account = str(row["account_name"] or "")
        allowed = best_ratio < threshold
        self.send_json({
            "ok": True,
            "allowed": allowed,
            "similarity": round(best_ratio, 3),
            "threshold": threshold,
            "closest": best_text[:500],
            "closest_account": best_account,
            "reason": "" if allowed else f"Too similar to a recent network comment ({best_ratio:.0%}).",
        })

    def api_account_state(self, data: dict) -> None:
        name = str(data.get("account_name") or "").strip()
        with DB_LOCK, db() as con:
            row = self._bound_account(con, name)
            if row is None:
                return
            if not row:
                self.send_json({"ok": False, "error": "Account not found"}, 404)
                return
            assignments = con.execute(
                "SELECT assignment_id, story_id, action_type, state, planned_at, posted_at FROM assignments WHERE account_name=? ORDER BY planned_at DESC LIMIT 30",
                (name,),
            ).fetchall()
            self.send_json({
                "ok": True,
                "account": {
                    "name": row["account_name"],
                    "enabled": bool(row["enabled"]),
                    "role": row["role"],
                    "last_seen": row["last_seen"],
                    "effective_settings": account_effective_settings(row),
                    "observed_modules": json_load(row["observed_modules_json"], {}),
                    "module_overrides": json_load(row["override_modules_json"], {}),
                    "profile": json_load(row["profile_json"], {}),
                    "queue_snapshot": json_load(row["queue_snapshot_json"], []),
                },
                "assignments": [dict(x) for x in assignments],
            })

    def handle_admin(self, path: str) -> None:
        length = safe_int(self.headers.get("Content-Length", "0"), 0, 0, 1_000_000)
        body = self.rfile.read(length).decode("utf-8") if length else ""
        form = {k: v[-1] for k, v in parse_qs(body).items()}
        if path == "/admin/account/update":
            name = str(form.get("account_name") or "").strip()
            if not name:
                self.send_html("Missing account", 400)
                return
            enabled = 1 if form.get("enabled") == "1" else 0
            role = str(form.get("role") or "traffic")[:50]
            allowed_keys = {
                "enabled": bool,
                "dry_run": bool,
                "check_interval_minutes": int,
                "max_new_per_run": int,
                "first_retruth_delay_minutes": int,
                "bulk_start_spacing_minutes": int,
                "max_ranked_queue_posts": int,
                "ranked_story_max_age_hours": int,
                "repeat_every_minutes": int,
                "remove_after_minutes": int,
                "jitter_seconds": int,
                "cycle_hours": int,
                "traffic_rotation_enabled": bool,
                "rotation_story_cooldown_minutes": int,
                "rotation_breaking_cooldown_minutes": int,
                "rotation_first_show_bonus": int,
                "rotation_repeat_penalty": int,
                "rotation_max_boosts_per_story": int,
                "rotation_max_breaking_boosts": int,
                "ai_priority_enabled": bool,
                "ai_auto_reshuffle": bool,
                "ai_breaking_asap": bool,
                "ai_breaking_threshold": int,
                "ai_queue_window_hours": int,
                "ai_max_calls_per_scan": int,
                "priority_trump": bool,
                "trump_min_score": int,
                "priority_breaking_politics": bool,
                "politics_breaking_min_score": int,
            }
            overrides: dict[str, Any] = {}
            for key, typ in allowed_keys.items():
                raw = form.get("ov_" + key)
                if raw is None or str(raw).strip() == "":
                    continue
                if typ is bool:
                    overrides[key] = str(raw).strip().lower() in {"1", "true", "yes", "on"}
                else:
                    try:
                        overrides[key] = int(raw)
                    except Exception:
                        continue
            module_specs: dict[str, dict[str, type]] = {
                "ai_daily_posts": {
                    "enabled": bool, "dry_run": bool, "daily_start": str, "daily_end": str,
                    "interval_minutes": int, "active_from": str, "active_until": str,
                    "max_chars": int, "include_link": bool, "reuse_articles_if_needed": bool,
                    "max_uses_per_article_per_day": int,
                },
                "rss_autopost": {
                    "enabled": bool, "dry_run": bool, "check_interval_minutes": int,
                    "max_posts_per_run": int, "skip_older_than_hours": int,
                    "post_delay_min_seconds": int, "post_delay_max_seconds": int,
                    "include_image": bool, "max_chars": int,
                },
            }
            module_overrides: dict[str, dict[str, Any]] = {}
            for module, specs in module_specs.items():
                for key, typ in specs.items():
                    raw = form.get(f"mod_{module}_{key}")
                    if raw is None or str(raw).strip() == "":
                        continue
                    raw_s = str(raw).strip()
                    if typ is bool:
                        value: Any = raw_s.lower() in {"1", "true", "yes", "on"}
                    elif typ is int:
                        try:
                            value = int(raw_s)
                        except Exception:
                            continue
                    else:
                        value = raw_s[:500]
                    module_overrides.setdefault(module, {})[key] = value

            profile = {
                "persona": str(form.get("persona") or "").strip()[:1000],
                "comment_style": str(form.get("comment_style") or "").strip()[:1000],
                "preferred_categories": [x.strip() for x in str(form.get("preferred_categories") or "").split(",") if x.strip()][:30],
                "avoid_phrases": [x.strip() for x in str(form.get("avoid_phrases") or "").split(",") if x.strip()][:50],
            }
            with DB_LOCK, db() as con:
                con.execute(
                    "UPDATE accounts SET enabled=?, role=?, override_settings_json=?, override_modules_json=?, profile_json=? WHERE account_name=?",
                    (
                        enabled,
                        role,
                        json.dumps(overrides, ensure_ascii=False),
                        json.dumps(module_overrides, ensure_ascii=False),
                        json.dumps(profile, ensure_ascii=False),
                        name,
                    ),
                )
            self.redirect_home()
            return
        if path == "/admin/policy/update":
            cfg = ensure_config()
            p = cfg.setdefault("policy", {})
            specs = {
                "high_score_threshold": (85, 1, 100),
                "max_accounts_normal": (2, 1, 5),
                "max_accounts_high": (2, 1, 5),
                "max_accounts_breaking": (3, 1, 5),
                "same_account_story_cooldown_hours": (24, 1, 168),
                "cross_account_story_gap_minutes": (30, 0, 720),
                "account_min_action_gap_minutes": (10, 0, 720),
                "planned_assignment_ttl_minutes": (120, 10, 1440),
                "category_window_minutes": (90, 1, 1440),
                "max_same_category_in_window": (3, 0, 20),
                "comment_similarity_threshold_percent": (82, 50, 100),
                "comment_similarity_lookback_days": (7, 1, 60),
                "max_accounts_comment_same_story": (2, 1, 5),
            }
            for key, (default, lo, hi) in specs.items():
                p[key] = safe_int(form.get(key), int(p.get(key, default)), lo, hi)
            save_config(cfg)
            self.server.cfg = cfg  # type: ignore[attr-defined]
            self.redirect_home()
            return
        if path == "/admin/account/reset-device":
            name = str(form.get("account_name") or "").strip()
            with DB_LOCK, db() as con:
                con.execute("UPDATE accounts SET device_id='' WHERE account_name=?", (name,))
            self.redirect_home()
            return
        if path == "/admin/assignment/cancel":
            aid = str(form.get("assignment_id") or "")
            with DB_LOCK, db() as con:
                con.execute("UPDATE assignments SET state='cancelled', updated_at=?, reason='Cancelled by administrator' WHERE assignment_id=?", (iso(), aid))
            self.redirect_home()
            return
        self.send_html("Not found", 404)

    def redirect_home(self) -> None:
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def dashboard(self) -> str:
        p = policy(self.cfg)
        now = utc_now()
        online_after = timedelta(minutes=max(1, int(p.get("online_after_minutes", 5))))
        with DB_LOCK, db() as con:
            accounts = con.execute("SELECT * FROM accounts ORDER BY account_name COLLATE NOCASE").fetchall()
            assignments = con.execute(
                """
                SELECT a.*, s.title, s.priority_score, s.breaking, s.url
                FROM assignments a LEFT JOIN stories s ON s.story_id=a.story_id
                WHERE a.state IN ('planned','authorized')
                ORDER BY a.planned_at ASC LIMIT 100
                """
            ).fetchall()
            recent_actions = con.execute(
                """
                SELECT a.*, s.title FROM actions a LEFT JOIN stories s ON s.story_id=a.story_id
                ORDER BY a.action_at DESC LIMIT 100
                """
            ).fetchall()
            story_count = con.execute("SELECT COUNT(*) c FROM stories").fetchone()["c"]
            action_count = con.execute("SELECT COUNT(*) c FROM actions").fetchone()["c"]
            ai_daily_count = con.execute(
                "SELECT COUNT(*) c FROM actions WHERE action_type='ai_daily_post' AND success=1"
            ).fetchone()["c"]
            today_prefix = iso(now)[:10]
            ai_daily_today = con.execute(
                "SELECT COUNT(*) c FROM actions WHERE action_type='ai_daily_post' AND success=1 AND substr(action_at,1,10)=?",
                (today_prefix,),
            ).fetchone()["c"]

        def esc(v: Any) -> str:
            return html.escape(str(v if v is not None else ""))

        cards = []
        for row in accounts:
            last_seen = parse_dt(row["last_seen"])
            online = bool(last_seen and now - last_seen <= online_after)
            observed = json_load(row["observed_settings_json"], {})
            overrides = json_load(row["override_settings_json"], {})
            observed_modules = json_load(row["observed_modules_json"], {})
            module_overrides = json_load(row["override_modules_json"], {})
            profile = json_load(row["profile_json"], {})
            local_queue = json_load(row["queue_snapshot_json"], [])
            effective = account_effective_settings(row)
            account_assign = [a for a in assignments if a["account_name"] == row["account_name"]][:8]
            next_rows = "".join(
                f"<li><b>{esc(a['planned_at'])}</b> — P{esc(a['priority_score'])} {esc((a['title'] or a['story_id'])[:90])} <small>({esc(a['state'])})</small>"
                f"<form class='inline' method='post' action='/admin/assignment/cancel'><input type='hidden' name='assignment_id' value='{esc(a['assignment_id'])}'><button>Cancel</button></form></li>"
                for a in account_assign
            ) or "<li>No planned actions.</li>"

            def val(key: str) -> str:
                return esc(overrides.get(key, ""))

            def modval(module: str, key: str) -> str:
                block = module_overrides.get(module) if isinstance(module_overrides, dict) else {}
                return esc((block or {}).get(key, ""))

            ai_obs = observed_modules.get("ai_daily_posts", {}) if isinstance(observed_modules, dict) else {}
            rss_obs = observed_modules.get("rss_autopost", {}) if isinstance(observed_modules, dict) else {}
            checked = "checked" if int(row["enabled"] or 0) else ""
            cards.append(f"""
            <section class='card'>
              <div class='cardhead'><h2>{esc(row['account_name'])}</h2><span class='badge {'on' if online else 'off'}'>{'ONLINE' if online else 'OFFLINE'}</span></div>
              <p><b>Role:</b> {esc(row['role'])} &nbsp; <b>Device:</b> {esc(row['device_id'])} &nbsp; <b>Version:</b> {esc(row['version'])}
              <form class='inline' method='post' action='/admin/account/reset-device'><input type='hidden' name='account_name' value='{esc(row['account_name'])}'><button>Reset device binding</button></form></p>
              <p><b>License:</b> {esc(row['license_customer'])} / {esc(row['license_id'])} &nbsp; <b>Last seen:</b> {esc(row['last_seen'])}</p>
              <p><b>Auto Retruth local:</b> enabled={esc(observed.get('enabled'))}, gap={esc(observed.get('bulk_start_spacing_minutes'))}m, remove={esc(observed.get('remove_after_minutes'))}m, rotation={esc(observed.get('traffic_rotation_enabled'))}, max/story={esc(observed.get('rotation_max_boosts_per_story'))}</p>
              <p><b>Auto Retruth effective:</b> gap={esc(effective.get('bulk_start_spacing_minutes'))}m, remove={esc(effective.get('remove_after_minutes'))}m, cooldown={esc(effective.get('rotation_story_cooldown_minutes'))}m, ranked={esc(effective.get('max_ranked_queue_posts'))}</p>
              <p><b>AI Daily local:</b> enabled={esc(ai_obs.get('enabled'))}, window={esc(ai_obs.get('daily_start'))}-{esc(ai_obs.get('daily_end'))}, every={esc(ai_obs.get('interval_minutes'))}m, dry={esc(ai_obs.get('dry_run'))}</p>
              <p><b>RSS local:</b> enabled={esc(rss_obs.get('enabled'))}, every={esc(rss_obs.get('check_interval_minutes'))}m, dry={esc(rss_obs.get('dry_run'))}</p>
              <details open><summary>Central controls for this worker</summary>
                <form method='post' action='/admin/account/update' class='gridform'>
                  <input type='hidden' name='account_name' value='{esc(row['account_name'])}'>
                  <label>Worker enabled / pause all <input type='checkbox' name='enabled' value='1' {checked}></label>
                  <label>Role <select name='role'><option {'selected' if row['role']=='traffic' else ''}>traffic</option><option {'selected' if row['role']=='publisher' else ''}>publisher</option></select></label>
                  <div class='sectiontitle'>Auto Retruth</div><div></div>
                  <label>Auto Retruth enabled <input name='ov_enabled' value='{val('enabled')}' placeholder='blank = local; true/false'></label>
                  <label>Dry run <input name='ov_dry_run' value='{val('dry_run')}' placeholder='true/false'></label>
                  <label>Scan every min <input name='ov_check_interval_minutes' value='{val('check_interval_minutes')}' placeholder='5'></label>
                  <label>Max new per scan <input name='ov_max_new_per_run' value='{val('max_new_per_run')}' placeholder='10'></label>
                  <label>First retruth delay min <input name='ov_first_retruth_delay_minutes' value='{val('first_retruth_delay_minutes')}' placeholder='10'></label>
                  <label>Global gap min <input name='ov_bulk_start_spacing_minutes' value='{val('bulk_start_spacing_minutes')}' placeholder='20'></label>
                  <label>Remove after min <input name='ov_remove_after_minutes' value='{val('remove_after_minutes')}' placeholder='blank = local'></label>
                  <label>Repeat min <input name='ov_repeat_every_minutes' value='{val('repeat_every_minutes')}' placeholder='blank = local'></label>
                  <label>Story cooldown min <input name='ov_rotation_story_cooldown_minutes' value='{val('rotation_story_cooldown_minutes')}' placeholder='blank = local'></label>
                  <label>Max boosts/story <input name='ov_rotation_max_boosts_per_story' value='{val('rotation_max_boosts_per_story')}' placeholder='blank = local'></label>
                  <label>Ranked pool <input name='ov_max_ranked_queue_posts' value='{val('max_ranked_queue_posts')}' placeholder='10'></label>
                  <label>Max story age hours <input name='ov_ranked_story_max_age_hours' value='{val('ranked_story_max_age_hours')}' placeholder='24'></label>
                  <label>Jitter seconds <input name='ov_jitter_seconds' value='{val('jitter_seconds')}' placeholder='30'></label>
                  <label>Cycle hours <input name='ov_cycle_hours' value='{val('cycle_hours')}' placeholder='10'></label>
                  <label>Traffic rotation <input name='ov_traffic_rotation_enabled' value='{val('traffic_rotation_enabled')}' placeholder='true/false'></label>
                  <label>Breaking cooldown min <input name='ov_rotation_breaking_cooldown_minutes' value='{val('rotation_breaking_cooldown_minutes')}' placeholder='30'></label>
                  <label>First-show bonus <input name='ov_rotation_first_show_bonus' value='{val('rotation_first_show_bonus')}' placeholder='16'></label>
                  <label>Repeat penalty <input name='ov_rotation_repeat_penalty' value='{val('rotation_repeat_penalty')}' placeholder='4'></label>
                  <label>Max breaking boosts <input name='ov_rotation_max_breaking_boosts' value='{val('rotation_max_breaking_boosts')}' placeholder='8'></label>
                  <div class='sectiontitle'>Auto Retruth AI ranking</div><div></div>
                  <label>AI priority <input name='ov_ai_priority_enabled' value='{val('ai_priority_enabled')}' placeholder='true/false'></label>
                  <label>Auto reshuffle <input name='ov_ai_auto_reshuffle' value='{val('ai_auto_reshuffle')}' placeholder='true/false'></label>
                  <label>Breaking ASAP <input name='ov_ai_breaking_asap' value='{val('ai_breaking_asap')}' placeholder='true/false'></label>
                  <label>Breaking threshold <input name='ov_ai_breaking_threshold' value='{val('ai_breaking_threshold')}' placeholder='90'></label>
                  <label>Queue window hours <input name='ov_ai_queue_window_hours' value='{val('ai_queue_window_hours')}' placeholder='12'></label>
                  <label>AI calls/scan <input name='ov_ai_max_calls_per_scan' value='{val('ai_max_calls_per_scan')}' placeholder='20'></label>
                  <label>Priority Trump <input name='ov_priority_trump' value='{val('priority_trump')}' placeholder='true/false'></label>
                  <label>Trump min score <input name='ov_trump_min_score' value='{val('trump_min_score')}' placeholder='82'></label>
                  <label>Priority breaking politics <input name='ov_priority_breaking_politics' value='{val('priority_breaking_politics')}' placeholder='true/false'></label>
                  <label>Politics breaking min score <input name='ov_politics_breaking_min_score' value='{val('politics_breaking_min_score')}' placeholder='92'></label>
                  <div class='sectiontitle'>AI Daily Posts</div><div></div>
                  <label>AI Daily enabled <input name='mod_ai_daily_posts_enabled' value='{modval('ai_daily_posts','enabled')}' placeholder='blank = local; true/false'></label>
                  <label>AI Daily dry run <input name='mod_ai_daily_posts_dry_run' value='{modval('ai_daily_posts','dry_run')}' placeholder='true/false'></label>
                  <label>Daily start <input name='mod_ai_daily_posts_daily_start' value='{modval('ai_daily_posts','daily_start')}' placeholder='08:00'></label>
                  <label>Daily finish <input name='mod_ai_daily_posts_daily_end' value='{modval('ai_daily_posts','daily_end')}' placeholder='22:00'></label>
                  <label>Interval minutes <input name='mod_ai_daily_posts_interval_minutes' value='{modval('ai_daily_posts','interval_minutes')}' placeholder='60'></label>
                  <label>Max characters <input name='mod_ai_daily_posts_max_chars' value='{modval('ai_daily_posts','max_chars')}' placeholder='420'></label>
                  <label>Active from <input name='mod_ai_daily_posts_active_from' value='{modval('ai_daily_posts','active_from')}' placeholder='YYYY-MM-DD or blank'></label>
                  <label>Active until <input name='mod_ai_daily_posts_active_until' value='{modval('ai_daily_posts','active_until')}' placeholder='YYYY-MM-DD or blank'></label>
                  <label>Include article link <input name='mod_ai_daily_posts_include_link' value='{modval('ai_daily_posts','include_link')}' placeholder='true/false'></label>
                  <label>Reuse story if needed <input name='mod_ai_daily_posts_reuse_articles_if_needed' value='{modval('ai_daily_posts','reuse_articles_if_needed')}' placeholder='true/false'></label>
                  <label>Max uses/story/day <input name='mod_ai_daily_posts_max_uses_per_article_per_day' value='{modval('ai_daily_posts','max_uses_per_article_per_day')}' placeholder='2'></label>
                  <div></div>
                  <div class='sectiontitle'>RSS AutoPost</div><div></div>
                  <label>RSS enabled <input name='mod_rss_autopost_enabled' value='{modval('rss_autopost','enabled')}' placeholder='true/false'></label>
                  <label>RSS dry run <input name='mod_rss_autopost_dry_run' value='{modval('rss_autopost','dry_run')}' placeholder='true/false'></label>
                  <label>RSS check interval min <input name='mod_rss_autopost_check_interval_minutes' value='{modval('rss_autopost','check_interval_minutes')}' placeholder='5'></label>
                  <label>RSS max posts/run <input name='mod_rss_autopost_max_posts_per_run' value='{modval('rss_autopost','max_posts_per_run')}' placeholder='3'></label>
                  <label>RSS max characters <input name='mod_rss_autopost_max_chars' value='{modval('rss_autopost','max_chars')}' placeholder='500'></label>
                  <label>RSS include image <input name='mod_rss_autopost_include_image' value='{modval('rss_autopost','include_image')}' placeholder='true/false'></label>
                  <div class='sectiontitle'>Account profile</div><div></div>
                  <label>Persona <input name='persona' value='{esc(profile.get('persona',''))}' placeholder='e.g. analytical, calm, direct'></label>
                  <label>Comment style <input name='comment_style' value='{esc(profile.get('comment_style',''))}' placeholder='How this account should sound'></label>
                  <label>Preferred categories <input name='preferred_categories' value='{esc(', '.join(profile.get('preferred_categories') or []))}' placeholder='politics, economy'></label>
                  <label>Avoid phrases <input name='avoid_phrases' value='{esc(', '.join(profile.get('avoid_phrases') or []))}' placeholder='comma separated'></label>
                  <button class='primary'>Save account controls</button>
                </form>
              </details>
              <h3>What this account should post next</h3><ul>{next_rows}</ul>
              <details><summary>Local pending queue ({len(local_queue)})</summary><pre>{esc(json.dumps(local_queue[:20], ensure_ascii=False, indent=2))}</pre></details>
            </section>
            """)

        policy_fields = "".join(
            f"<label>{esc(k.replace('_',' '))}<input name='{esc(k)}' value='{esc(p.get(k))}'></label>"
            for k in [
                "high_score_threshold", "max_accounts_normal", "max_accounts_high", "max_accounts_breaking",
                "same_account_story_cooldown_hours", "cross_account_story_gap_minutes", "account_min_action_gap_minutes",
                "planned_assignment_ttl_minutes", "category_window_minutes", "max_same_category_in_window",
                "comment_similarity_threshold_percent", "comment_similarity_lookback_days", "max_accounts_comment_same_story",
            ]
        )

        planned_rows = "".join(
            f"<tr><td>{esc(a['planned_at'])}</td><td>{esc(a['account_name'])}</td><td>P{esc(a['priority_score'])}</td><td>{esc((a['title'] or a['story_id'])[:100])}</td><td>{esc(a['state'])}</td></tr>"
            for a in assignments[:40]
        ) or "<tr><td colspan='5'>No planned assignments.</td></tr>"

        def action_story_label(a: sqlite3.Row) -> str:
            if a["title"]:
                return str(a["title"])
            meta = json_load(a["metadata_json"], {})
            if isinstance(meta, dict) and meta.get("title"):
                return str(meta.get("title"))
            return str(a["story_id"] or "")

        action_rows = "".join(
            f"<tr><td>{esc(a['action_at'])}</td><td>{esc(a['account_name'])}</td><td>{esc(a['action_type'])}</td><td>{esc(action_story_label(a)[:100])}</td><td>{'OK' if a['success'] else 'FAIL'}</td></tr>"
            for a in recent_actions[:50]
        ) or "<tr><td colspan='5'>No actions recorded yet.</td></tr>"

        return f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
        <title>Truth Scheduler v6.2 Central Control</title>
        <style>
        body{{font-family:Segoe UI,Arial,sans-serif;background:#f4f5f7;color:#1f2937;margin:0}} header{{background:#111827;color:white;padding:18px 24px}} main{{max-width:1500px;margin:auto;padding:20px}} .stats{{display:flex;gap:12px;flex-wrap:wrap}} .stat,.card{{background:white;border:1px solid #d1d5db;border-radius:10px;padding:14px;margin:12px 0}} .stat{{min-width:160px}} .cardhead{{display:flex;justify-content:space-between;align-items:center}} .badge{{font-size:12px;font-weight:700;padding:4px 8px;border-radius:999px}} .badge.on{{background:#dcfce7;color:#166534}} .badge.off{{background:#fee2e2;color:#991b1b}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(430px,1fr));gap:14px}} .gridform{{display:grid;grid-template-columns:repeat(2,minmax(160px,1fr));gap:8px;margin-top:10px}} label{{display:flex;flex-direction:column;font-size:13px;gap:4px}} input,select,button{{padding:7px;border:1px solid #cbd5e1;border-radius:6px}} button{{cursor:pointer;background:#fff}} .primary{{background:#111827;color:white}} .inline{{display:inline;margin-left:8px}} .inline button{{padding:2px 6px}} table{{width:100%;border-collapse:collapse;background:white}} th,td{{border-bottom:1px solid #e5e7eb;padding:8px;text-align:left;font-size:13px}} h1,h2,h3{{margin:6px 0 10px}} small{{color:#6b7280}} code{{background:#eef2ff;padding:2px 5px;border-radius:4px}} .sectiontitle{{font-weight:700;margin-top:8px;padding-top:8px;border-top:1px solid #e5e7eb}}
        </style></head><body><header><h1>Truth Scheduler v6.2 — Central Control</h1><div>Shared memory, per-client controls, assignments, AI Daily Posts and account status</div></header><main>
        <div class='stats'><div class='stat'><b>{len(accounts)}</b><br>registered accounts</div><div class='stat'><b>{story_count}</b><br>stories remembered</div><div class='stat'><b>{action_count}</b><br>actions remembered</div><div class='stat'><b>{ai_daily_today}</b><br>AI Daily Posts today</div><div class='stat'><b>{ai_daily_count}</b><br>AI Daily Posts total</div><div class='stat'><b>{len(assignments)}</b><br>planned actions</div></div>
        <section class='card'><h2><a href='/newsroom'>Newsroom review queue</a></h2><p>Review article tasks by destination profile and record manual publication.</p></section><section class='card'><h2>Global network policy</h2><form method='post' action='/admin/policy/update' class='gridform'>{policy_fields}<button class='primary'>Save global policy</button></form></section>
        <div class='grid'>{''.join(cards) or '<section class="card">No clients have connected yet.</section>'}</div>
        <section class='card'><h2>Network plan</h2><table><tr><th>Planned time</th><th>Account</th><th>Score</th><th>Story</th><th>State</th></tr>{planned_rows}</table></section>
        <section class='card'><h2>Recent network activity</h2><table><tr><th>Time</th><th>Account</th><th>Action</th><th>Story</th><th>Result</th></tr>{action_rows}</table></section>
        <p><small>Server time: {esc(iso())}. Keep <code>server_config.json</code> and the coordinator database private.</small></p>
        </main></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Truth Scheduler v6.2 central-control coordinator")
    parser.add_argument("--bind")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    cfg = ensure_config()
    init_db()
    host = args.bind or cfg.get("bind") or "0.0.0.0"
    port = args.port or int(cfg.get("port") or 8787)
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.cfg = cfg  # type: ignore[attr-defined]
    print("Truth Scheduler v6.2 Central Control Coordinator")
    print(f"Listening on http://{host}:{port}")
    print(f"Dashboard username: {cfg.get('admin_user')}")
    print("Dashboard password and client API key are stored in server_config.json and are not printed to logs.")
    print("IMPORTANT: keep the coordinator behind HTTPS/private networking and do not expose port 8787 publicly.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
