#!/usr/bin/env python3
"""Engagement statistics for a Mastodon-compatible account.

The platform's /notifications feed is unreliable on Truth Social, so this
module derives "who engages with me" from the account's OWN posts instead:

- lists your recent statuses (newest first),
- for each one that has engagement, fetches who favourited it, who reblogged
  (retruthed) it, and the direct replies (comments),
- caches the result locally so history accumulates across refreshes,
- aggregates per person over a chosen date range.

This module itself is GET-only. Optional follow/message actions live in engager_followup.py.

Timestamp note: the favourited_by / reblogged_by endpoints do NOT say *when*
someone liked or boosted. v4.1 therefore keeps two views:

- Recent detected activity: records the moment a liker/retruther first appears in a
  scan (or appears again after disappearing). This is the default UI view and
  prevents old top engagers from looking "new" forever.
- Current totals (legacy): shows the current liker/retruther snapshot and attributes
  those reactions to the post's date, preserving the old behaviour used by the
  follow-up scoring workflow.

Comments are real statuses, so their actual comment timestamps are used in both
views. The first v4.1 scan establishes a baseline and deliberately does not label
all pre-existing likes/retruths as newly detected activity.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

BASE_DIR = Path(__file__).resolve().parent
CACHE_FILE = BASE_DIR / "engagement_stats.json"
USER_AGENT = "personal-scheduler-engagement/1.0"

# how many favouriters/boosters to page through per post (bounded)
_MAX_ENGAGER_PAGES = 3
_ENGAGER_PAGE = 80


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _base(account: dict) -> str:
    return str(account.get("base_url") or "https://truthsocial.com").rstrip("/")


def _headers(account: dict) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {account.get('access_token', '')}",
        "User-Agent": USER_AGENT,
    }


def _add_query(url: str, **params: Any) -> str:
    split = urlsplit(url)
    query = dict(parse_qsl(split.query, keep_blank_values=True))
    for key, value in params.items():
        if value is not None:
            query[key] = str(value)
    return urlunsplit((split.scheme, split.netloc, split.path, urlencode(query), split.fragment))


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_to_text(value: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(value or "")
        text = " ".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        v = value.strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _to_local_naive(value: str | None) -> datetime | None:
    """Parse an API UTC timestamp into a naive *local* datetime for windowing."""
    dt = _parse_utc(value)
    if dt is None:
        return None
    return dt.astimezone().replace(tzinfo=None)


def _account_brief(account: dict) -> dict:
    account = account or {}
    return {
        "acct": str(account.get("acct") or account.get("username") or "?"),
        "display_name": str(account.get("display_name") or ""),
        "id": str(account.get("id") or ""),
        "verified": bool(account.get("verified", False)),
    }


# --------------------------------------------------------------------------- #
# local cache
# --------------------------------------------------------------------------- #
def _empty_account_cache() -> dict:
    return {
        "posts": {},
        "likes": {},
        "reblogs": {},
        "comments": {},
        "reaction_events": [],
        "activity_tracking_initialized": False,
        "activity_tracking_started_at": None,
        "last_scan": None,
    }


def load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_cache(cache: dict) -> None:
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def account_cache(cache: dict, name: str) -> dict:
    acc = cache.setdefault(name, _empty_account_cache())
    for key in ("posts", "likes", "reblogs", "comments"):
        acc.setdefault(key, {})
    if not isinstance(acc.get("reaction_events"), list):
        acc["reaction_events"] = []
    acc.setdefault("activity_tracking_initialized", False)
    acc.setdefault("activity_tracking_started_at", None)
    acc.setdefault("last_scan", None)
    return acc


def cache_summary(cache: dict, name: str) -> dict:
    acc = cache.get(name) or {}
    likers = {e["id"] for lst in (acc.get("likes") or {}).values() for e in lst if e.get("id")}
    boosters = {e["id"] for lst in (acc.get("reblogs") or {}).values() for e in lst if e.get("id")}
    commenters = {c["id"] for c in (acc.get("comments") or {}).values() if c.get("id")}
    return {
        "posts": len(acc.get("posts") or {}),
        "unique_likers": len(likers),
        "unique_boosters": len(boosters),
        "comments": len(acc.get("comments") or {}),
        "unique_commenters": len(commenters),
        "reaction_events": len(acc.get("reaction_events") or []),
        "activity_tracking_initialized": bool(acc.get("activity_tracking_initialized", False)),
        "activity_tracking_started_at": acc.get("activity_tracking_started_at"),
        "last_scan": acc.get("last_scan"),
    }


# --------------------------------------------------------------------------- #
# network (GET-only)
# --------------------------------------------------------------------------- #
def _get_json(account: dict, url: str) -> Any:
    resp = requests.get(url, headers=_headers(account), timeout=45)
    resp.raise_for_status()
    return resp.json()


def _get_json_response(account: dict, url: str) -> tuple[Any, requests.Response]:
    """GET JSON while retaining response headers for pagination."""
    resp = requests.get(url, headers=_headers(account), timeout=45)
    resp.raise_for_status()
    return resp.json(), resp


def _next_link(link_header: str | None) -> str | None:
    """Extract rel=next from an RFC-style Link header, if present."""
    if not link_header:
        return None
    # A simple parser is enough here and avoids depending on optional packages.
    for part in str(link_header).split(","):
        m = re.search(r"<([^>]+)>\s*;\s*rel=\"?next\"?", part, flags=re.I)
        if m:
            return m.group(1)
    return None


def verify(account: dict) -> dict:
    return _get_json(account, f"{_base(account)}/api/v1/accounts/verify_credentials")


def fetch_my_statuses(account: dict, my_id: str, max_posts: int) -> list[dict]:
    """Return up to ``max_posts`` of the account's own statuses, newest first."""
    collected: list[dict] = []
    max_id: str | None = None
    base = f"{_base(account)}/api/v1/accounts/{my_id}/statuses"
    # Page until we hit the cap or an empty page. We do NOT stop on a short
    # page: server-side filters (exclude_reblogs) can return fewer rows than
    # the limit while more pages still exist.
    guard_pages = 0
    while len(collected) < max_posts and guard_pages < 60:
        guard_pages += 1
        url = _add_query(base, limit=40, exclude_reblogs="true")
        if max_id:
            url = _add_query(url, max_id=max_id)
        data = _get_json(account, url)
        if not isinstance(data, list) or not data:
            break
        rows = [r for r in data if isinstance(r, dict)]
        collected.extend(rows)
        last_id = str(rows[-1].get("id") or "")
        if not last_id or last_id == max_id:
            break
        max_id = last_id
    return collected[:max_posts]


def _fetch_engagers(account: dict, status_id: str, kind: str) -> list[dict]:
    """kind = 'favourited_by' or 'reblogged_by'. Returns brief account dicts.

    Prefer the server's Link: rel=next cursor when it is supplied. The old code
    guessed pagination from the last account id, which can cause the same first
    page to be returned repeatedly on implementations that use opaque cursors.
    """
    out: list[dict] = []
    seen: set[str] = set()
    url = _add_query(f"{_base(account)}/api/v1/statuses/{status_id}/{kind}", limit=_ENGAGER_PAGE)
    previous_url: str | None = None
    for _ in range(_MAX_ENGAGER_PAGES):
        if not url or url == previous_url:
            break
        previous_url = url
        data, resp = _get_json_response(account, url)
        if not isinstance(data, list) or not data:
            break
        page_added = 0
        for a in data:
            if not isinstance(a, dict):
                continue
            b = _account_brief(a)
            if b["id"] and b["id"] not in seen:
                seen.add(b["id"])
                out.append(b)
                page_added += 1

        next_url = _next_link(resp.headers.get("Link"))
        if next_url:
            url = next_url
            continue

        # Fallback for servers that support max_id but omit Link headers.
        if len(data) < _ENGAGER_PAGE or page_added == 0:
            break
        last_id = str(data[-1].get("id") or "")
        if not last_id:
            break
        url = _add_query(
            f"{_base(account)}/api/v1/statuses/{status_id}/{kind}",
            limit=_ENGAGER_PAGE, max_id=last_id,
        )
    return out


def _fetch_direct_replies(account: dict, status_id: str, my_id: str) -> list[dict]:
    """Direct replies to one status (comments), excluding the account's own."""
    url = f"{_base(account)}/api/v1/statuses/{status_id}/context"
    data = _get_json(account, url)
    replies: list[dict] = []
    descendants = (data or {}).get("descendants") if isinstance(data, dict) else None
    for st in descendants or []:
        if not isinstance(st, dict):
            continue
        if str(st.get("in_reply_to_id") or "") != str(status_id):
            continue  # only direct replies to my post
        author = _account_brief(st.get("account") or {})
        if author["id"] and author["id"] == str(my_id):
            continue  # skip my own replies
        replies.append(
            {
                "comment_id": str(st.get("id") or ""),
                "post_id": str(status_id),
                "acct": author["acct"],
                "display_name": author["display_name"],
                "id": author["id"],
                "verified": author["verified"],
                "created_at": st.get("created_at"),
                "text": _html_to_text(str(st.get("content") or ""))[:200],
            }
        )
    return replies


# --------------------------------------------------------------------------- #
# refresh: scan posts and update the local cache
# --------------------------------------------------------------------------- #
def update_engagement(
    account: dict,
    max_posts: int = 50,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Scan the newest ``max_posts`` of the account's posts and refresh the cache.

    v4.1 also compares each scan with the previous snapshot. Newly appearing
    likers/retruthers are appended to ``reaction_events`` with a local detection
    timestamp. The first scan after upgrading establishes a baseline and records
    no reaction events, so old engagement is not mislabelled as new.

    Returns a summary dict. Raises on network/auth errors.
    """
    name = str(account.get("name") or "default")
    me = verify(account)
    my_id = str(me.get("id") or "")

    def note(msg: str) -> None:
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    note("Loading your recent posts...")
    statuses = fetch_my_statuses(account, my_id, max_posts)

    cache = load_cache()
    acc = account_cache(cache, name)
    tracking_was_initialized = bool(acc.get("activity_tracking_initialized", False))
    scan_now_utc = datetime.now(timezone.utc)
    scan_iso = scan_now_utc.isoformat()

    scanned = 0
    errors = 0
    comments_blocked = False
    new_likes = 0
    new_retruths = 0
    new_comments = 0

    def _try(fetch, default):
        """Return (value, blocked, ok); preserve old snapshots on fetch errors."""
        nonlocal errors
        try:
            return fetch(), False, True
        except requests.HTTPError as e:
            errors += 1
            code = e.response.status_code if e.response is not None else None
            return default, code in (401, 403, 404), False
        except Exception:
            errors += 1
            return default, False, False

    def _ids(rows: list[dict] | None) -> set[str]:
        return {str(r.get("id") or "") for r in (rows or []) if isinstance(r, dict) and r.get("id")}

    def _record_new_reactions(pid: str, kind: str, rows: list[dict], old_ids: set[str]) -> int:
        if not tracking_was_initialized:
            return 0
        n = 0
        event_kind = "like" if kind == "likes" else "retruth"
        for brief in rows or []:
            uid = str(brief.get("id") or "")
            if not uid or uid in old_ids:
                continue
            acc["reaction_events"].append({
                "kind": event_kind,
                "post_id": pid,
                "id": uid,
                "acct": brief.get("acct", "?"),
                "display_name": brief.get("display_name", ""),
                "verified": bool(brief.get("verified", False)),
                "detected_at": scan_iso,
            })
            n += 1
        return n

    existing_comment_ids = set((acc.get("comments") or {}).keys())

    for i, st in enumerate(statuses, 1):
        pid = str(st.get("id") or "")
        if not pid:
            continue
        fav_n = int(st.get("favourites_count") or 0)
        reb_n = int(st.get("reblogs_count") or 0)
        rep_n = int(st.get("replies_count") or 0)

        acc["posts"][pid] = {
            "created_at": st.get("created_at"),
            "text": _html_to_text(str(st.get("content") or ""))[:200],
            "favourites_count": fav_n,
            "reblogs_count": reb_n,
            "replies_count": rep_n,
        }

        note(f"Post {i}/{len(statuses)}: {fav_n} likes, {reb_n} retruths, {rep_n} replies")

        # Likes/retruths are snapshots. Compare with the prior successful snapshot
        # so the Recent Activity view can show only newly detected reactions.
        old_like_rows = list((acc.get("likes") or {}).get(pid) or [])
        old_like_ids = _ids(old_like_rows)
        if fav_n:
            current_likes, _blocked, ok = _try(
                lambda: _fetch_engagers(account, pid, "favourited_by"), old_like_rows)
            if ok:
                new_likes += _record_new_reactions(pid, "likes", current_likes, old_like_ids)
                acc["likes"][pid] = current_likes
            else:
                # Do not clear the previous snapshot on a transient endpoint error.
                acc["likes"][pid] = old_like_rows
        else:
            acc["likes"][pid] = []

        old_reblog_rows = list((acc.get("reblogs") or {}).get(pid) or [])
        old_reblog_ids = _ids(old_reblog_rows)
        if reb_n:
            current_reblogs, _blocked, ok = _try(
                lambda: _fetch_engagers(account, pid, "reblogged_by"), old_reblog_rows)
            if ok:
                new_retruths += _record_new_reactions(pid, "reblogs", current_reblogs, old_reblog_ids)
                acc["reblogs"][pid] = current_reblogs
            else:
                acc["reblogs"][pid] = old_reblog_rows
        else:
            acc["reblogs"][pid] = []

        # Comments accumulate (stable ids + real timestamps); may be blocked (403).
        if rep_n:
            replies, blocked, _ok = _try(lambda: _fetch_direct_replies(account, pid, my_id), [])
            comments_blocked = comments_blocked or blocked
            for c in replies:
                cid = c.get("comment_id")
                if cid:
                    if cid not in existing_comment_ids:
                        new_comments += 1
                        existing_comment_ids.add(cid)
                    acc["comments"][cid] = c
        scanned += 1

    if not tracking_was_initialized:
        acc["activity_tracking_initialized"] = True
        acc["activity_tracking_started_at"] = scan_iso

    # Bound the detected-event history so the cache cannot grow forever.
    events = acc.get("reaction_events") or []
    if len(events) > 50000:
        acc["reaction_events"] = events[-50000:]

    acc["last_scan"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_cache(cache)

    summary = cache_summary(cache, name)
    summary["scanned_now"] = scanned
    summary["username"] = me.get("username")
    summary["errors"] = errors
    summary["comments_blocked"] = comments_blocked
    summary["new_likes"] = new_likes
    summary["new_retruths"] = new_retruths
    summary["new_comments"] = new_comments
    summary["baseline_created"] = not tracking_was_initialized
    return summary


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
def aggregate(cache: dict, name: str, start=None, end=None) -> tuple[list[dict], dict]:
    """Aggregate engagement per person within [start, end] (naive local datetimes).

    Likes/retruths are windowed by the POST's date; comments by comment time.
    Returns (rows_sorted_by_total_desc, totals).
    """
    acc = cache.get(name) or {}
    posts = acc.get("posts") or {}

    users: dict[str, dict] = {}
    totals = {"likes": 0, "retruths": 0, "comments": 0}

    def row_for(brief: dict) -> dict:
        key = brief.get("id") or brief.get("acct")
        u = users.get(key)
        if u is None:
            u = {
                "id": str(brief.get("id") or ""),
                "acct": brief.get("acct", "?"),
                "display_name": brief.get("display_name", ""),
                "verified": bool(brief.get("verified", False)),
                "likes": 0, "retruths": 0, "comments": 0, "total": 0,
                "last": None,
            }
            users[key] = u
        if brief.get("id") and not u.get("id"):
            u["id"] = str(brief["id"])
        if brief.get("display_name") and not u["display_name"]:
            u["display_name"] = brief["display_name"]
        return u

    def in_window(dt) -> bool:
        if dt is None:
            # undated engagement can only be shown in the unbounded "All time" view
            return start is None and end is None
        if start and dt < start:
            return False
        if end and dt > end:
            return False
        return True

    def touch_last(u, dt):
        if dt is not None and (u["last"] is None or dt > u["last"]):
            u["last"] = dt

    # likes + retruths, attributed to each post's date
    for kind, col in (("likes", "likes"), ("reblogs", "retruths")):
        for pid, engagers in (acc.get(kind) or {}).items():
            post_dt = _to_local_naive((posts.get(pid) or {}).get("created_at"))
            if not in_window(post_dt):
                continue
            for b in engagers or []:
                u = row_for(b)
                u[col] += 1
                u["total"] += 1
                totals[col] += 1
                touch_last(u, post_dt)

    # comments, by real comment time
    for c in (acc.get("comments") or {}).values():
        c_dt = _to_local_naive(c.get("created_at"))
        if not in_window(c_dt):
            continue
        u = row_for(c)
        u["comments"] += 1
        u["total"] += 1
        totals["comments"] += 1
        touch_last(u, c_dt)

    rows = sorted(
        users.values(),
        key=lambda r: (r["total"], r["last"] or datetime.min),
        reverse=True,
    )
    totals["people"] = len(rows)
    return rows, totals

def aggregate_recent_activity(cache: dict, name: str, start=None, end=None) -> tuple[list[dict], dict]:
    """Aggregate *detected* recent engagement per person within [start, end].

    Likes/retruths come from reaction_events and therefore use the time this
    scheduler first detected the reaction (or detected it again after it had
    disappeared). Comments retain their real platform timestamps.

    This intentionally excludes the baseline snapshot created on the first v4.1
    scan, because the API cannot tell when those pre-existing likes/retruths
    originally happened.
    """
    acc = cache.get(name) or {}
    users: dict[str, dict] = {}
    totals = {"likes": 0, "retruths": 0, "comments": 0}

    def row_for(brief: dict) -> dict:
        key = brief.get("id") or brief.get("acct")
        u = users.get(key)
        if u is None:
            u = {
                "id": str(brief.get("id") or ""),
                "acct": brief.get("acct", "?"),
                "display_name": brief.get("display_name", ""),
                "verified": bool(brief.get("verified", False)),
                "likes": 0, "retruths": 0, "comments": 0, "total": 0,
                "last": None,
            }
            users[key] = u
        if brief.get("id") and not u.get("id"):
            u["id"] = str(brief["id"])
        if brief.get("display_name") and not u["display_name"]:
            u["display_name"] = brief["display_name"]
        return u

    def in_window(dt) -> bool:
        if dt is None:
            return start is None and end is None
        if start and dt < start:
            return False
        if end and dt > end:
            return False
        return True

    def touch_last(u, dt):
        if dt is not None and (u["last"] is None or dt > u["last"]):
            u["last"] = dt

    for event in acc.get("reaction_events") or []:
        if not isinstance(event, dict):
            continue
        dt = _to_local_naive(event.get("detected_at"))
        if not in_window(dt):
            continue
        kind = event.get("kind")
        if kind == "like":
            col = "likes"
        elif kind == "retruth":
            col = "retruths"
        else:
            continue
        u = row_for(event)
        u[col] += 1
        u["total"] += 1
        totals[col] += 1
        touch_last(u, dt)

    # Comments have reliable platform timestamps, so use them directly.
    for c in (acc.get("comments") or {}).values():
        c_dt = _to_local_naive(c.get("created_at"))
        if not in_window(c_dt):
            continue
        u = row_for(c)
        u["comments"] += 1
        u["total"] += 1
        totals["comments"] += 1
        touch_last(u, c_dt)

    # Recent mode prioritizes freshness, then reaction count.
    rows = sorted(
        users.values(),
        key=lambda r: (r["last"] or datetime.min, r["total"]),
        reverse=True,
    )
    totals["people"] = len(rows)
    totals["tracking_started_at"] = acc.get("activity_tracking_started_at")
    return rows, totals

