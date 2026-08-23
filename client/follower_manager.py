#!/usr/bin/env python3
"""Followers/following comparison and conservative unfollow manager.

The module scans the accounts that the configured user is following, asks the
platform relationship endpoint whether each of those accounts follows the user
back, and stores a local snapshot.

In v4.2 the desktop workflow is intentionally manual: scan first, inspect the
comparison, then explicitly unfollow selected accounts or all confirmed
non-followers with a configured random delay. Mutual and unknown rows are not
included by the UI's ALL-non-followers action. Legacy auto-cleanup helpers remain
inside this module for backward compatibility/tests, but the v4.2 desktop worker
and headless runner do not invoke them automatically.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "follower_manager_state.json"
LOCK_PREFIX = "follower_manager"
USER_AGENT = "personal-scheduler-follower-manager/1.0"
MAX_FOLLOWING_HARD_CAP = 50000
REL_BATCH = 80


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).astimezone(timezone.utc).isoformat()


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        v = str(value).strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return False


def _base(account: dict) -> str:
    return str(account.get("base_url") or "https://truthsocial.com").rstrip("/")


def _headers(account: dict) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {account.get('access_token', '')}",
        "User-Agent": USER_AGENT,
    }


def _empty_state() -> dict:
    return {"version": 1, "accounts": {}}


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("accounts", {})
                return data
        except Exception:
            pass
    return _empty_state()


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _account_state(state: dict, account_name: str) -> dict:
    accounts = state.setdefault("accounts", {})
    row = accounts.setdefault(
        account_name,
        {
            "targets": {},
            "snapshot": [],
            "stats": {},
            "last_scan": None,
            "events": [],
        },
    )
    row.setdefault("targets", {})
    row.setdefault("snapshot", [])
    row.setdefault("stats", {})
    row.setdefault("last_scan", None)
    row.setdefault("events", [])
    return row


def load_snapshot(account_name: str) -> dict:
    row = (load_state().get("accounts") or {}).get(account_name) or {}
    return {
        "rows": list(row.get("snapshot") or []),
        "stats": dict(row.get("stats") or {}),
        "last_scan": row.get("last_scan"),
    }


def _lock_path(account_name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", account_name or "default")[:80]
    return BASE_DIR / f".{LOCK_PREFIX}_{safe}.lock"


def _acquire_lock(account_name: str, stale_seconds: int = 7200):
    path = _lock_path(account_name)
    try:
        if path.exists() and (time.time() - path.stat().st_mtime) > stale_seconds:
            path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    payload = f"pid={os.getpid()}\nstarted={_stamp()}\n"
    os.write(fd, payload.encode("utf-8", errors="replace"))
    return fd, path


def _release_lock(handle) -> None:
    if not handle:
        return
    fd, path = handle
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def verify_account(account: dict) -> dict:
    response = requests.get(
        f"{_base(account)}/api/v1/accounts/verify_credentials",
        headers=_headers(account),
        timeout=45,
    )
    response.raise_for_status()
    return response.json()


def _next_link(link_header: str | None) -> str | None:
    """Extract rel=next from an RFC5988-ish Link header."""
    if not link_header:
        return None
    for part in str(link_header).split(","):
        match = re.search(r"<([^>]+)>\s*;\s*rel=\"?([^\";]+)\"?", part.strip(), re.I)
        if match and match.group(2).strip().lower() == "next":
            return match.group(1).strip()
    return None


def fetch_following(
    account: dict,
    account_id: str,
    max_accounts: int = MAX_FOLLOWING_HARD_CAP,
    progress: Callable[[str], None] | None = None,
) -> list[dict]:
    """Fetch the user's following list, following Link-header pagination."""
    limit_total = max(1, min(MAX_FOLLOWING_HARD_CAP, int(max_accounts or MAX_FOLLOWING_HARD_CAP)))
    url = f"{_base(account)}/api/v1/accounts/{account_id}/following"
    params = {"limit": 80}
    out: list[dict] = []
    seen_urls: set[str] = set()

    while url and len(out) < limit_total:
        if url in seen_urls:
            break
        seen_urls.add(url)
        response = requests.get(url, headers=_headers(account), params=params, timeout=60)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list):
            break
        for row in data:
            if isinstance(row, dict) and row.get("id") is not None:
                out.append(row)
                if len(out) >= limit_total:
                    break
        if progress:
            progress(f"Loaded {len(out)} account(s) you follow...")
        nxt = _next_link(response.headers.get("Link"))
        if not nxt or not data:
            break
        url = nxt
        params = None  # next URL already contains pagination parameters

    return out


def get_relationships(account: dict, account_ids: list[str]) -> dict[str, dict]:
    """Return relationships keyed by account ID, in conservative API-sized batches."""
    unique = [x for x in dict.fromkeys(str(i) for i in account_ids if i)]
    output: dict[str, dict] = {}
    for start in range(0, len(unique), REL_BATCH):
        batch = unique[start:start + REL_BATCH]
        params = [("id[]", account_id) for account_id in batch]
        response = requests.get(
            f"{_base(account)}/api/v1/accounts/relationships",
            headers=_headers(account),
            params=params,
            timeout=60,
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list):
            for rel in data:
                if isinstance(rel, dict) and rel.get("id") is not None:
                    output[str(rel["id"])] = rel
    return output


def unfollow_account(account: dict, account_id: str) -> dict:
    response = requests.post(
        f"{_base(account)}/api/v1/accounts/{account_id}/unfollow",
        headers=_headers(account),
        timeout=45,
    )
    response.raise_for_status()
    return response.json()


def _excluded(row: dict, excluded_accounts: list[str]) -> bool:
    if not excluded_accounts:
        return False
    acct = str(row.get("acct") or "").strip().lstrip("@").lower()
    username = str(row.get("username") or acct.split("@", 1)[0]).strip().lstrip("@").lower()
    for raw in excluded_accounts:
        x = str(raw or "").strip().lstrip("@").lower()
        if not x:
            continue
        if x == acct or x == username:
            return True
    return False


def _row_from_account(account_row: dict, rel: dict | None, previous: dict, now: datetime) -> dict:
    account_id = str(account_row.get("id") or "")
    rel_known = isinstance(rel, dict) and bool(rel)
    follows_you = _as_bool(rel.get("followed_by")) if rel_known else None
    first_not = previous.get("first_not_following_back_at")
    if follows_you is True:
        first_not = None
    elif follows_you is False and not _parse_time(first_not):
        first_not = _stamp(now)

    return {
        "id": account_id,
        "acct": str(account_row.get("acct") or account_row.get("username") or ""),
        "username": str(account_row.get("username") or ""),
        "display_name": str(account_row.get("display_name") or ""),
        "verified": _as_bool(account_row.get("verified", False)),
        "follows_you": follows_you,
        "following": _as_bool(rel.get("following")) if rel_known else True,
        "requested": _as_bool(rel.get("requested")) if rel_known else False,
        "first_not_following_back_at": first_not,
        "last_seen_at": _stamp(now),
        "last_status_at": account_row.get("last_status_at"),
        "url": account_row.get("url"),
    }


def _stats(rows: list[dict]) -> dict:
    mutual = sum(1 for r in rows if r.get("follows_you") is True)
    not_back = sum(1 for r in rows if r.get("follows_you") is False)
    unknown = sum(1 for r in rows if r.get("follows_you") is None)
    return {
        "following": len(rows),
        "mutual": mutual,
        "not_following_back": not_back,
        "unknown": unknown,
    }


def _eligible_auto_rows(rows: list[dict], settings: dict, now: datetime) -> list[dict]:
    grace_days = max(0, int(settings.get("grace_days", 3) or 0))
    grace = timedelta(days=grace_days)
    protect_verified = bool(settings.get("protect_verified", True))
    excluded = list(settings.get("excluded_accounts") or [])
    eligible: list[dict] = []

    for row in rows:
        if row.get("follows_you") is not False:
            continue  # mutual and unknown are never auto-removed
        if protect_verified and row.get("verified"):
            continue
        if _excluded(row, excluded):
            continue
        first = _parse_time(row.get("first_not_following_back_at"))
        if first is None:
            continue
        if now - first < grace:
            continue
        eligible.append(row)

    # Oldest observed non-followers are cleaned first.
    eligible.sort(key=lambda r: r.get("first_not_following_back_at") or "")
    cap = max(1, min(500, int(settings.get("max_unfollows_per_run", 20) or 20)))
    return eligible[:cap]


def _apply_unfollow_result(account_state: dict, row: dict, now: datetime, reason: str) -> None:
    account_id = str(row.get("id") or "")
    target = (account_state.get("targets") or {}).get(account_id)
    if isinstance(target, dict):
        target["unfollowed_at"] = _stamp(now)
        target["unfollow_reason"] = reason
    account_state.setdefault("events", []).append(
        {
            "kind": "unfollow",
            "at": _stamp(now),
            "id": account_id,
            "acct": row.get("acct"),
            "reason": reason,
        }
    )
    account_state["events"] = account_state["events"][-5000:]


def run_once(
    account: dict,
    settings: dict,
    *,
    auto_cleanup: bool = False,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Scan one account and optionally perform/preview automatic cleanup."""
    account_name = str(account.get("name") or "default")
    lock = _acquire_lock(account_name)
    if lock is None:
        return {"action": "busy", "rows": [], "unfollowed": [], "would_unfollow": []}

    now = (now or _utc_now()).astimezone(timezone.utc)
    try:
        if progress:
            progress("Checking account identity...")
        me = verify_account(account)
        me_id = str(me.get("id") or "")
        if not me_id:
            raise RuntimeError("The platform did not return the current account ID.")

        max_accounts = int(settings.get("max_following_scan", MAX_FOLLOWING_HARD_CAP) or MAX_FOLLOWING_HARD_CAP)
        following = fetch_following(account, me_id, max_accounts=max_accounts, progress=progress)
        ids = [str(row.get("id")) for row in following if row.get("id") is not None]
        if progress:
            progress(f"Checking follow-back status for {len(ids)} account(s)...")
        relationships = get_relationships(account, ids)

        state = load_state()
        acc_state = _account_state(state, account_name)
        targets = acc_state.setdefault("targets", {})
        rows: list[dict] = []
        for account_row in following:
            account_id = str(account_row.get("id") or "")
            if not account_id:
                continue
            previous = targets.get(account_id) if isinstance(targets.get(account_id), dict) else {}
            row = _row_from_account(account_row, relationships.get(account_id), previous, now)
            targets[account_id] = dict(row)
            rows.append(row)

        stats = _stats(rows)
        acc_state["snapshot"] = rows
        acc_state["stats"] = stats
        acc_state["last_scan"] = _stamp(now)

        result = {
            "action": "scanned",
            "account": account_name,
            "rows": rows,
            "stats": stats,
            "last_scan": acc_state["last_scan"],
            "unfollowed": [],
            "would_unfollow": [],
            "errors": [],
        }

        if auto_cleanup:
            candidates = _eligible_auto_rows(rows, settings, now)
            if bool(settings.get("dry_run", True)):
                result["action"] = "dry_run"
                result["would_unfollow"] = candidates
            else:
                delay_min = max(0, int(settings.get("unfollow_delay_min_seconds", 15) or 0))
                delay_max = max(delay_min, int(settings.get("unfollow_delay_max_seconds", 45) or delay_min))
                for idx, row in enumerate(candidates):
                    if idx and delay_max:
                        delay = random.randint(delay_min, delay_max)
                        if progress:
                            progress(f"Waiting {delay}s before the next unfollow...")
                        time.sleep(delay)
                    try:
                        unfollow_account(account, str(row["id"]))
                        result["unfollowed"].append(row)
                        _apply_unfollow_result(acc_state, row, now, "not_following_back")
                        if progress:
                            progress(f"Unfollowed @{row.get('acct') or row.get('username') or row.get('id')}")
                    except Exception as exc:  # noqa: BLE001
                        result["errors"].append({"id": row.get("id"), "acct": row.get("acct"), "error": str(exc)})

                if result["unfollowed"]:
                    removed = {str(r.get("id")) for r in result["unfollowed"]}
                    acc_state["snapshot"] = [r for r in rows if str(r.get("id")) not in removed]
                    acc_state["stats"] = _stats(acc_state["snapshot"])
                    result["rows"] = acc_state["snapshot"]
                    result["stats"] = acc_state["stats"]
                    result["action"] = "cleaned"
                else:
                    result["action"] = "scanned"

        save_state(state)
        return result
    finally:
        _release_lock(lock)


def unfollow_selected(
    account: dict,
    rows: list[dict],
    *,
    delay_min_seconds: int = 1,
    delay_max_seconds: int = 3,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Unfollow explicitly selected rows.  The UI is responsible for confirmation."""
    account_name = str(account.get("name") or "default")
    lock = _acquire_lock(account_name)
    if lock is None:
        return {"action": "busy", "unfollowed": [], "errors": []}
    now = (now or _utc_now()).astimezone(timezone.utc)
    try:
        state = load_state()
        acc_state = _account_state(state, account_name)
        result = {"action": "manual_unfollow", "unfollowed": [], "errors": []}
        lo = max(0, int(delay_min_seconds or 0))
        hi = max(lo, int(delay_max_seconds or lo))
        for idx, row in enumerate(rows):
            account_id = str(row.get("id") or "")
            if not account_id:
                continue
            if idx and hi:
                delay = random.randint(lo, hi)
                if progress:
                    progress(f"Waiting {delay}s before the next unfollow...")
                time.sleep(delay)
            try:
                unfollow_account(account, account_id)
                result["unfollowed"].append(row)
                _apply_unfollow_result(acc_state, row, now, "manual")
                if progress:
                    progress(f"Unfollowed @{row.get('acct') or row.get('username') or account_id}")
            except Exception as exc:  # noqa: BLE001
                result["errors"].append({"id": account_id, "acct": row.get("acct"), "error": str(exc)})

        if result["unfollowed"]:
            removed = {str(r.get("id")) for r in result["unfollowed"]}
            snapshot = [r for r in acc_state.get("snapshot", []) if str(r.get("id")) not in removed]
            acc_state["snapshot"] = snapshot
            acc_state["stats"] = _stats(snapshot)
        save_state(state)
        return result
    finally:
        _release_lock(lock)
