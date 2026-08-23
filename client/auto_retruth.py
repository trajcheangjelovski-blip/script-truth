#!/usr/bin/env python3
"""Automatically schedule retruth cycles for new posts from a source account.

Designed for the desktop/headless Truth Social Scheduler. Each computer can run
one local target account, watch the same official/source account, and create the
same kind of ``recurring_retruth`` queue item that the Schedule tab creates
manually.

The source account is read through Mastodon-compatible account lookup + account
statuses endpoints. Local history prevents the same source status from being
scheduled twice on the same target account/computer.
"""

from __future__ import annotations

import html
import json
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests

import ai_priority
import coordinator_client
import ts_core

BASE_DIR = Path(__file__).resolve().parent
HISTORY_FILE = BASE_DIR / "auto_retruth_history.json"
USER_AGENT = "personal-scheduler-auto-retruth/1.0"


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain(value: str | None) -> str:
    parser = _HTMLText()
    try:
        parser.feed(value or "")
        text = " ".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _base(account: dict) -> str:
    return str(account.get("base_url") or "https://truthsocial.com").rstrip("/")


def _headers(account: dict) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {account.get('access_token', '')}",
        "User-Agent": USER_AGENT,
    }


def settings_with_defaults(settings: dict | None) -> dict:
    s = dict(settings or {})
    s.setdefault("enabled", False)
    s.setdefault("dry_run", True)
    s.setdefault("source_account", "")
    s.setdefault("target_account", "")
    s.setdefault("website_filter", "thetruedefender.news")
    s.setdefault("category_filter", "")
    s.setdefault("source_order", "newest")
    s.setdefault("category_feed_url", "")
    s.setdefault("check_interval_minutes", 5)
    s.setdefault("max_source_posts", 40)
    s.setdefault("max_new_per_run", 10)
    s.setdefault("first_retruth_delay_minutes", 10)
    # v4.9: this is the GLOBAL minimum gap between every Auto Retruth action,
    # including repeats of older stories. Priority may change order, never cadence.
    s.setdefault("bulk_start_spacing_minutes", 20)
    s.setdefault("max_ranked_queue_posts", 10)
    s.setdefault("replace_lowest_when_full", True)
    # v4.9: once a fresh story is admitted to the ranked pool, ranking wins over
    # the shorter normal cycle cutoff. This absolute age prevents stale stories
    # from living forever while ensuring P82 cannot disappear before P42 merely
    # because P82 was published earlier.
    s.setdefault("ranked_story_max_age_hours", 24)
    s.setdefault("repeat_every_minutes", 15)
    s.setdefault("remove_after_minutes", 10)
    s.setdefault("jitter_seconds", 30)
    s.setdefault("cycle_hours", 10)
    s.setdefault("schedule_existing_on_first_scan", False)
    # v5.1 Traffic Rotation: avoid showing the same top-ranked stories over and
    # over. The global gap controls total platform activity; these settings control
    # story diversity inside that fixed activity budget.
    s.setdefault("traffic_rotation_enabled", False)
    s.setdefault("rotation_story_cooldown_minutes", 60)
    s.setdefault("rotation_breaking_cooldown_minutes", 30)
    s.setdefault("rotation_first_show_bonus", 16)
    s.setdefault("rotation_repeat_penalty", 4)
    s.setdefault("rotation_max_boosts_per_story", 5)
    s.setdefault("rotation_max_breaking_boosts", 8)
    # v4.6 AI priority engine. AI scores urgency; deterministic Python owns queue changes.
    s.setdefault("ai_priority_enabled", False)
    s.setdefault("ai_priority_model", ai_priority.DEFAULT_MODEL)
    s.setdefault("ai_auto_reshuffle", True)
    s.setdefault("ai_breaking_asap", True)
    s.setdefault("ai_asap_delay_minutes", 1)
    s.setdefault("ai_breaking_threshold", 90)
    s.setdefault("ai_queue_window_hours", 12)
    s.setdefault("ai_max_calls_per_scan", 20)
    s.setdefault("priority_critical_events", True)
    s.setdefault("us_critical_min_score", 98)
    s.setdefault("global_critical_min_score", 94)
    s.setdefault("suspected_terror_min_score", 90)
    s.setdefault("priority_trump", True)
    s.setdefault("trump_min_score", 82)
    s.setdefault("priority_breaking_politics", True)
    s.setdefault("politics_breaking_min_score", 92)
    s.setdefault("sports_normal_max_score", 35)
    s.setdefault("ai_priority_instructions", ai_priority.DEFAULT_INSTRUCTIONS)
    s.setdefault("last_run", None)
    return s


def _empty_history() -> dict:
    return {"version": 1, "targets": {}}


def load_history() -> dict:
    if HISTORY_FILE.exists():
        try:
            data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("targets", {})
                return data
        except Exception:
            pass
    return _empty_history()


def save_history(history: dict) -> None:
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")


def _target_history(history: dict, target_name: str) -> dict:
    targets = history.setdefault("targets", {})
    row = targets.setdefault(target_name, {"seeded": False, "seen": {}, "last_run": None})
    row.setdefault("seeded", False)
    row.setdefault("seen", {})
    row.setdefault("last_run", None)
    return row


def _parse_platform_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        v = str(value).strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone()
    except (TypeError, ValueError):
        return None


def _local_naive(value: datetime | None = None) -> datetime:
    dt = value or datetime.now().astimezone()
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.replace(microsecond=0)


def _clean_source(value: str) -> str:
    return str(value or "").strip().lstrip("@").strip()


def resolve_source_account(target_account: dict, source: str) -> dict:
    """Resolve a source username/handle to an account object.

    Numeric input is accepted as a direct account id. For usernames we first use
    /api/v1/accounts/lookup and fall back to /api/v1/accounts/search for older
    Mastodon-compatible servers.
    """
    source = _clean_source(source)
    if not source:
        raise ValueError("Source account is empty.")
    if source.isdigit():
        return {"id": source, "acct": source, "username": source}

    lookup = requests.get(
        f"{_base(target_account)}/api/v1/accounts/lookup",
        headers=_headers(target_account),
        params={"acct": source},
        timeout=30,
    )
    if lookup.ok:
        data = lookup.json()
        if isinstance(data, dict) and data.get("id"):
            return data

    search = requests.get(
        f"{_base(target_account)}/api/v1/accounts/search",
        headers=_headers(target_account),
        params={"q": source, "limit": 10, "resolve": "false"},
        timeout=30,
    )
    search.raise_for_status()
    rows = search.json()
    if not isinstance(rows, list) or not rows:
        if not lookup.ok:
            lookup.raise_for_status()
        raise ValueError(f"Could not find source account '{source}'.")

    wanted = source.lower()
    exact = next(
        (
            r for r in rows
            if isinstance(r, dict)
            and str(r.get("acct") or r.get("username") or "").lstrip("@").lower() == wanted
        ),
        None,
    )
    chosen = exact or next((r for r in rows if isinstance(r, dict) and r.get("id")), None)
    if not chosen:
        raise ValueError(f"Could not find source account '{source}'.")
    return chosen


def fetch_source_statuses(target_account: dict, source_id: str, limit: int = 40) -> list[dict]:
    limit = max(1, min(80, int(limit or 40)))
    resp = requests.get(
        f"{_base(target_account)}/api/v1/accounts/{source_id}/statuses",
        headers=_headers(target_account),
        params={
            "limit": limit,
            "exclude_reblogs": "true",
            "exclude_replies": "true",
        },
        timeout=45,
    )
    resp.raise_for_status()
    data = resp.json()
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


_CATEGORY_PAGE_CACHE: dict[str, tuple[str, ...]] = {}


def _split_categories(value: Any) -> list[str]:
    """Normalize a comma/semicolon separated category selection."""
    if isinstance(value, (list, tuple, set)):
        raw = [str(x) for x in value]
    else:
        raw = re.split(r"[,;\n]+", str(value or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        label = re.sub(r"\s+", " ", item).strip()
        key = label.casefold()
        if label and key not in seen and key not in {"all", "all categories", "*"}:
            seen.add(key)
            out.append(label)
    return out


def _normalize_url(value: str | None) -> str:
    value = html.unescape(str(value or "")).strip()
    if not value:
        return ""
    try:
        parsed = urlparse(value)
        if not parsed.scheme or not parsed.netloc:
            return value.rstrip("/")
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}".rstrip("/")
    except Exception:
        return value.rstrip("/")


def _website_host(website_filter: str) -> str:
    needle = str(website_filter or "").strip().lower()
    needle = re.sub(r"^https?://", "", needle).split("/", 1)[0]
    return needle


def _status_article_url(status: dict, website_filter: str) -> str:
    """Return the linked website article URL from a Truth status/card."""
    host = _website_host(website_filter)
    candidates: list[str] = []
    card = status.get("card") if isinstance(status.get("card"), dict) else {}
    if card.get("url"):
        candidates.append(str(card.get("url")))
    content = str(status.get("content") or "")
    candidates.extend(re.findall(r"href=[\"']([^\"']+)[\"']", content, flags=re.I))
    candidates.extend(re.findall(r"https?://[^\s<>'\"]+", html.unescape(content), flags=re.I))
    for raw in candidates:
        url = html.unescape(raw).rstrip(".,);]")
        try:
            netloc = urlparse(url).netloc.lower()
        except Exception:
            netloc = ""
        if not host or host in netloc:
            return url
    return ""


def _local_name(tag: str) -> str:
    return str(tag or "").rsplit("}", 1)[-1].lower()


def _parse_feed_category_index(xml_text: str) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    """Parse RSS/Atom and map article URLs to category labels."""
    index: dict[str, tuple[str, ...]] = {}
    known: list[str] = []
    known_keys: set[str] = set()
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return index, known

    entries = [el for el in root.iter() if _local_name(el.tag) in {"item", "entry"}]
    for entry in entries:
        link = ""
        categories: list[str] = []
        for child in list(entry):
            name = _local_name(child.tag)
            if name == "link":
                href = str(child.attrib.get("href") or "").strip()
                text = str(child.text or "").strip()
                candidate = href or text
                rel = str(child.attrib.get("rel") or "alternate").lower()
                if candidate and (not link or rel == "alternate"):
                    link = candidate
            elif name == "category":
                value = str(child.attrib.get("term") or child.text or "").strip()
                if value and value.casefold() not in {x.casefold() for x in categories}:
                    categories.append(value)
        if link and categories:
            index[_normalize_url(link)] = tuple(categories)
            for value in categories:
                key = value.casefold()
                if key not in known_keys:
                    known_keys.add(key)
                    known.append(value)
    return index, known


def _default_category_feed_url(settings: dict) -> str:
    explicit = str(settings.get("category_feed_url") or "").strip()
    if explicit:
        return explicit
    host = _website_host(str(settings.get("website_filter") or ""))
    return f"https://{host}/rss" if host else ""


def _load_feed_category_index(settings: dict) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    url = _default_category_feed_url(settings)
    if not url:
        return {}, []
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
        resp.raise_for_status()
        return _parse_feed_category_index(resp.text)
    except Exception:
        return {}, []


class _CategoryHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.categories: list[str] = []
        self._capture_category_link = False
        self._link_text: list[str] = []

    def _add(self, value: str | None) -> None:
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        if value and value.casefold() not in {x.casefold() for x in self.categories}:
            self.categories.append(value)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_d = {str(k).lower(): str(v or "") for k, v in attrs}
        if tag.lower() == "meta":
            key = (attrs_d.get("property") or attrs_d.get("name") or "").lower()
            if key in {"article:section", "category", "parsely-section"}:
                self._add(attrs_d.get("content"))
        elif tag.lower() == "a":
            href = attrs_d.get("href", "").lower()
            rel = attrs_d.get("rel", "").lower()
            self._capture_category_link = "/category/" in href or "category" in rel.split()
            self._link_text = []

    def handle_data(self, data: str) -> None:
        if self._capture_category_link:
            self._link_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._capture_category_link:
            self._add(" ".join(self._link_text))
            self._capture_category_link = False
            self._link_text = []


def _parse_article_categories(page_html: str) -> tuple[str, ...]:
    parser = _CategoryHTMLParser()
    try:
        parser.feed(page_html or "")
    except Exception:
        pass
    categories = list(parser.categories)

    patterns = [
        r'["\']articleSection["\']\s*:\s*["\']([^"\']+)["\']',
        r'["\']category["\']\s*:\s*\{[^{}]{0,300}?["\']name["\']\s*:\s*["\']([^"\']+)["\']',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, page_html or "", flags=re.I):
            value = re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()
            if value and value.casefold() not in {x.casefold() for x in categories}:
                categories.append(value)

    plain = _plain(page_html)
    m = re.search(r"\bHome\s*/\s*([A-Za-z][A-Za-z0-9 &+'’-]{1,40})", plain)
    if m:
        value = re.sub(r"\s+", " ", m.group(1)).strip(" -|•")
        if value and value.casefold() not in {x.casefold() for x in categories}:
            categories.append(value)
    return tuple(categories)


def categories_for_status(
    status: dict,
    website_filter: str,
    feed_index: dict[str, tuple[str, ...]] | None = None,
) -> tuple[tuple[str, ...], str]:
    """Return (categories, article_url) for one source Truth post."""
    article_url = _status_article_url(status, website_filter)
    if not article_url:
        return (), ""
    normalized = _normalize_url(article_url)
    if feed_index and normalized in feed_index:
        return feed_index[normalized], article_url
    if normalized in _CATEGORY_PAGE_CACHE:
        return _CATEGORY_PAGE_CACHE[normalized], article_url
    try:
        resp = requests.get(article_url, headers={"User-Agent": USER_AGENT}, timeout=15)
        resp.raise_for_status()
        categories = _parse_article_categories(resp.text)
        _CATEGORY_PAGE_CACHE[normalized] = categories
        return categories, article_url
    except Exception:
        return (), article_url


def _categories_match(actual: tuple[str, ...], selected: list[str]) -> bool:
    if not selected:
        return True
    actual_keys = {x.casefold().strip() for x in actual if str(x).strip()}
    return any(x.casefold().strip() in actual_keys for x in selected)


def _status_matches(status: dict, website_filter: str) -> bool:
    # The account-status endpoint should already exclude boosts and replies, but
    # keep these checks so behaviour is stable if a server ignores those params.
    if status.get("reblog"):
        return False
    if status.get("in_reply_to_id"):
        return False

    needle = str(website_filter or "").strip().lower()
    if not needle:
        return True
    needle = re.sub(r"^https?://", "", needle).rstrip("/")

    card = status.get("card") if isinstance(status.get("card"), dict) else {}
    haystack = " ".join(
        str(x or "")
        for x in (
            status.get("content"),
            status.get("url"),
            status.get("uri"),
            card.get("url"),
        )
    ).lower()
    return needle in haystack


def _existing_source_ids(queue: list, target_name: str) -> set[str]:
    out: set[str] = set()
    for item in queue:
        if not isinstance(item, dict):
            continue
        if item.get("account") != target_name:
            continue
        sid = item.get("auto_source_status_id")
        if sid:
            out.add(str(sid))
    return out


def _pending_bulk_floor(queue: list, target_name: str, now_local: datetime, spacing_minutes: int) -> datetime | None:
    """Return the earliest slot after already-queued, not-yet-started auto-retruths.

    ``at`` changes after a recurring task fires, so only tasks with count_done == 0
    are treated as pending first starts.  This lets a later source scan continue
    the same staggered bulk queue instead of inserting a fresh post on top of it.
    """
    spacing_minutes = max(0, int(spacing_minutes or 0))
    if spacing_minutes <= 0:
        return None
    latest: datetime | None = None
    for item in queue:
        if not isinstance(item, dict):
            continue
        if not item.get("auto_retruth") or item.get("account") != target_name:
            continue
        if item.get("status") not in (None, "pending"):
            continue
        if int(item.get("count_done", 0) or 0) != 0:
            continue
        try:
            at = ts_core.parse_dt(str(item.get("at") or ""))
        except Exception:
            continue
        if at <= now_local:
            continue
        if latest is None or at > latest:
            latest = at
    return latest + timedelta(minutes=spacing_minutes) if latest else None


def _apply_bulk_start_slot(task: dict, not_before: datetime | None) -> bool:
    """Move a task's first run later when needed. Return False if cutoff makes it unusable."""
    if not not_before:
        task["auto_initial_start"] = task["at"]
        return True
    first = ts_core.parse_dt(task["at"])
    if first < not_before:
        first = not_before
        task["at"] = first.strftime(ts_core.TIME_FMT_SEC)
    task["auto_initial_start"] = task["at"]

    end = ts_core.parse_dt(task["end"])
    remove_after = max(0, int(task.get("auto_unretruth_after_min", 0) or 0))
    needed_until = first + timedelta(minutes=remove_after) if remove_after else first
    return first < end and needed_until <= end


def _make_task(
    *,
    status: dict,
    target_name: str,
    source_label: str,
    now_local: datetime,
    settings: dict,
) -> dict | None:
    status_id = str(status.get("id") or "").strip()
    if not status_id:
        return None

    created_aware = _parse_platform_time(status.get("created_at"))
    created_local = _local_naive(created_aware) if created_aware else now_local

    delay_min = max(0, int(settings.get("first_retruth_delay_minutes", 10) or 0))
    interval_min = max(1, int(settings.get("repeat_every_minutes", 15) or 15))
    remove_after = max(0, int(settings.get("remove_after_minutes", 10) or 0))
    jitter = max(0, int(settings.get("jitter_seconds", 30) or 0))
    cycle_hours = max(1, int(settings.get("cycle_hours", 10) or 10))

    if remove_after and remove_after >= interval_min:
        raise ValueError("Remove-after minutes must be less than the repeat interval.")

    end = created_local + timedelta(hours=cycle_hours)
    if end <= now_local:
        return None

    ranked_max_age_hours = max(
        cycle_hours,
        int(settings.get("ranked_story_max_age_hours", 24) or 24),
    )
    ranked_expire = created_local + timedelta(hours=ranked_max_age_hours)

    first = created_local + timedelta(minutes=delay_min)
    if first <= now_local:
        # A source post can be discovered after its ideal first slot. Start on
        # the next scheduler pass instead of recreating every missed slot.
        first = now_local + timedelta(seconds=5)

    return {
        "id": uuid.uuid4().hex[:8],
        "type": "recurring_retruth",
        "status_id": status_id,
        "interval_min": interval_min,
        "jitter_sec": jitter,
        "auto_unretruth_after_min": remove_after,
        "at": first.strftime(ts_core.TIME_FMT_SEC),
        "auto_natural_first_start": first.strftime(ts_core.TIME_FMT_SEC),
        "end": end.strftime(ts_core.TIME_FMT_SEC),
        "auto_original_cycle_end": end.strftime(ts_core.TIME_FMT_SEC),
        "auto_ranked_expire_at": ranked_expire.strftime(ts_core.TIME_FMT_SEC),
        "auto_ranked_queue_mode": bool(settings.get("ai_priority_enabled", False) and settings.get("ai_auto_reshuffle", True)),
        "count_done": 0,
        "status": "pending",
        "account": target_name,
        "auto_retruth": True,
        "auto_source_account": source_label,
        "auto_source_status_id": status_id,
        "auto_source_created_at": created_local.strftime(ts_core.TIME_FMT_SEC),
        "auto_source_url": status.get("url") or status.get("uri"),
        "auto_source_preview": _plain(status.get("content"))[:180],
    }



def _status_title(status: dict) -> str:
    card = status.get("card") if isinstance(status.get("card"), dict) else {}
    title = _plain(card.get("title"))
    if title:
        return title[:500]
    text = _plain(status.get("content"))
    # Remove bare URLs when possible; they are not useful to the priority model.
    text = re.sub(r"https?://\S+", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:500]


def _story_priority(
    cfg: dict,
    settings: dict,
    status: dict,
    meta: dict[str, Any] | None = None,
) -> dict:
    meta = meta or {}
    card = status.get("card") if isinstance(status.get("card"), dict) else {}
    preview = _plain(status.get("content"))
    description = _plain(card.get("description"))
    if description and description.casefold() not in preview.casefold():
        preview = f"{preview} {description}".strip()
    return ai_priority.score_story(
        cfg,
        settings,
        title=_status_title(status),
        preview=preview[:1400],
        categories=list(meta.get("categories") or []),
        created_at=str(status.get("created_at") or ""),
        article_url=str(meta.get("article_url") or _status_article_url(status, str(settings.get("website_filter") or "")) or ""),
    )


def _priority_for_existing_task(cfg: dict, settings: dict, task: dict) -> dict:
    """Give pre-v4.6 queued tasks a local score without spending API tokens."""
    local = dict(settings)
    local["ai_priority_enabled"] = False
    return ai_priority.score_story(
        cfg,
        local,
        title=str(task.get("auto_source_title") or ""),
        preview=str(task.get("auto_source_preview") or ""),
        categories=list(task.get("auto_source_categories") or []),
        created_at=str(task.get("auto_source_created_at") or ""),
        article_url=str(task.get("auto_source_article_url") or task.get("auto_source_url") or ""),
    )


def _priority_sort_key(task: dict) -> tuple:
    try:
        score = int(task.get("ai_priority_score", 0) or 0)
    except Exception:
        score = 0
    breaking = bool(task.get("ai_priority_breaking", False))
    critical = bool(task.get("ai_priority_critical", False))
    trump = bool(task.get("ai_priority_trump", False))
    try:
        created = ts_core.parse_dt(str(task.get("auto_source_created_at") or "")).timestamp()
    except Exception:
        created = 0.0
    # Descending score/critical/breaking/trump/newness; stable task id tie-breaker.
    return (-score, -int(critical), -int(breaking), -int(trump), -created, str(task.get("id") or ""))


def _rotation_sort_key(task: dict, settings: dict) -> tuple:
    """Traffic-oriented rank that rewards fresh/unseen stories and penalizes repetition.

    The base AI score still matters, but it no longer lets two P88/P92 stories
    monopolize every legal slot for hours. Critical/breaking flags remain strong
    tie-breakers and get a shorter repeat cooldown elsewhere.
    """
    try:
        score = int(task.get("ai_priority_score", 0) or 0)
    except Exception:
        score = 0
    count = max(0, int(task.get("count_done", 0) or 0))
    if bool(settings.get("traffic_rotation_enabled", False)):
        if count == 0:
            score += max(0, int(settings.get("rotation_first_show_bonus", 16) or 0))
        else:
            score -= max(0, int(settings.get("rotation_repeat_penalty", 4) or 0)) * count
    critical = bool(task.get("ai_priority_critical", False))
    breaking = bool(task.get("ai_priority_breaking", False))
    trump = bool(task.get("ai_priority_trump", False))
    try:
        created = ts_core.parse_dt(str(task.get("auto_source_created_at") or "")).timestamp()
    except Exception:
        created = 0.0
    return (-score, -int(critical), -int(breaking), -int(trump), -created, str(task.get("id") or ""))


def _rotation_exposure_limit(task: dict, settings: dict) -> int:
    if not bool(settings.get("traffic_rotation_enabled", False)):
        return 0
    if bool(task.get("ai_priority_breaking")) or bool(task.get("ai_priority_critical")):
        return max(1, int(settings.get("rotation_max_breaking_boosts", 8) or 8))
    return max(1, int(settings.get("rotation_max_boosts_per_story", 5) or 5))


def _ranked_hard_end(task: dict, settings: dict | None = None) -> datetime | None:
    """Absolute expiry used by the ranked queue.

    The normal ``end`` remains the original per-story cycle boundary. In ranked
    mode it is a soft boundary: a higher-ranked story may remain in the pool
    beyond it, up to ``ranked_story_max_age_hours``. This prevents a newer P42
    from surviving while an older P82 is discarded only because of age.
    """
    ranked_mode = bool(task.get("auto_ranked_queue_mode")) or bool(
        settings is not None
        and task.get("auto_retruth")
        and settings.get("ai_priority_enabled")
        and settings.get("ai_auto_reshuffle", True)
    )
    if ranked_mode:
        value = task.get("auto_ranked_expire_at")
        if value:
            try:
                return ts_core.parse_dt(str(value))
            except Exception:
                pass
        if settings is not None:
            try:
                created = ts_core.parse_dt(str(task.get("auto_source_created_at") or ""))
                cycle_hours = max(1, int(settings.get("cycle_hours", 10) or 10))
                ranked_hours = max(cycle_hours, int(settings.get("ranked_story_max_age_hours", 24) or 24))
                return created + timedelta(hours=ranked_hours)
            except Exception:
                pass
    try:
        return ts_core.parse_dt(str(task.get("end") or ""))
    except Exception:
        return None


def _pending_ai_queue(queue: list, target_name: str, now_local: datetime, window_hours: int, settings: dict | None = None) -> list[dict]:
    """Return active Auto Retruth stories whose *next* run can still be ranked.

    v4.9 intentionally includes already-started cycles. Their next occurrence may
    move to a later global slot; a story that is currently boosted keeps its paired
    un-retruth cleanup task. This is what prevents independent repeat cycles from
    converging into one-retruth-per-minute bursts after several hours.
    """
    horizon = now_local + timedelta(hours=max(1, int(window_hours or 12)))
    out: list[dict] = []
    for item in queue:
        if not isinstance(item, dict):
            continue
        if not item.get("auto_retruth") or item.get("account") != target_name:
            continue
        if item.get("status") not in (None, "pending"):
            continue
        end = _ranked_hard_end(item, settings)
        if end is not None and end <= now_local:
            continue
        try:
            at = ts_core.parse_dt(str(item.get("at") or ""))
        except Exception:
            at = now_local
        # Include overdue tasks and normal future tasks. The horizon is only a
        # guard against accidentally pulling a very distant task into today's grid.
        if at > horizon:
            continue
        out.append(item)
    return out


def _can_start_at(task: dict, candidate: datetime, settings: dict | None = None) -> bool:
    end = _ranked_hard_end(task, settings)
    if end is None:
        return True
    remove_after = max(0, int(task.get("auto_unretruth_after_min", 0) or 0))
    needed_until = candidate + timedelta(minutes=remove_after) if remove_after else candidate
    return candidate < end and needed_until <= end


def _ensure_task_priority(cfg: dict, settings: dict, task: dict) -> None:
    if task.get("ai_priority_score") is not None:
        return
    score = _priority_for_existing_task(cfg, settings, task)
    task["ai_priority_score"] = score.get("score", 50)
    task["ai_priority_breaking"] = bool(score.get("breaking"))
    task["ai_priority_topic"] = score.get("topic", "other")
    task["ai_priority_reason"] = score.get("reason", "")
    task["ai_priority_trump"] = bool(score.get("trump"))
    task["ai_priority_politics"] = bool(score.get("politics"))
    task["ai_priority_sports"] = bool(score.get("sports"))
    task["ai_priority_critical"] = bool(score.get("critical"))
    task["ai_priority_critical_type"] = str(score.get("critical_type") or "")
    task["ai_priority_critical_suspected"] = bool(score.get("critical_suspected"))
    task["ai_priority_critical_asap"] = bool(score.get("critical_asap"))
    task["ai_priority_source"] = score.get("source", "heuristic")


def _active_ranked_tasks(queue: list, target_name: str, now_local: datetime, settings: dict | None = None) -> list[dict]:
    out: list[dict] = []
    for item in queue:
        if not isinstance(item, dict):
            continue
        if not item.get("auto_retruth") or item.get("account") != target_name:
            continue
        if item.get("status") not in (None, "pending"):
            continue
        end = _ranked_hard_end(item, settings)
        if end is not None and end <= now_local:
            continue
        out.append(item)
    return out


def _admit_ranked_task(cfg: dict, queue: list, task: dict, target_name: str,
                       now_local: datetime, settings: dict, *, mutate: bool = True) -> tuple[bool, dict | None, str]:
    """Admit ``task`` into a fixed-capacity ranked story pool.

    When full, the new story must outrank the current lowest story. If it does,
    the lowest story's *future recurring cycle* is stopped. Any one-time paired
    un-retruth task already created for it is deliberately left in the queue so
    a currently boosted post is still cleaned up safely.
    """
    cap = max(1, min(200, int(settings.get("max_ranked_queue_posts", 10) or 10)))
    active = _active_ranked_tasks(queue, target_name, now_local, settings)
    for old in active:
        _ensure_task_priority(cfg, settings, old)
    _ensure_task_priority(cfg, settings, task)
    if len(active) < cap:
        return True, None, "space_available"
    if not bool(settings.get("replace_lowest_when_full", True)):
        return False, None, "ranked_queue_full"

    lowest = sorted(active, key=_priority_sort_key)[-1]
    # Lower tuple = higher rank because _priority_sort_key uses negative score.
    if _priority_sort_key(task) >= _priority_sort_key(lowest):
        return False, lowest, "not_better_than_lowest"

    if mutate:
        lowest["status"] = "ranked_out"
        lowest["ai_ranked_out"] = True
        lowest["ai_ranked_out_at"] = now_local.strftime(ts_core.TIME_FMT_SEC)
        lowest["ai_ranked_out_by_status_id"] = str(task.get("status_id") or "")
        lowest["ai_ranked_out_reason"] = (
            f"Replaced by higher-ranked story {task.get('status_id')} "
            f"({task.get('ai_priority_score', 0)} > {lowest.get('ai_priority_score', 0)})"
        )
    return True, lowest, "replaced_lowest"


def _task_earliest_next(task: dict, now_local: datetime, settings: dict, urgent: bool) -> datetime:
    """Earliest legal next retruth for one story before applying global slots.

    For a not-yet-fired story, ``task['at']`` may already be an intentional
    AI-ranked/ASAP slot that is earlier than its original natural start. Preserve
    that committed slot on later routine rebalances instead of restoring the old
    natural delay and causing queue drift.
    """
    current_at = None
    try:
        current_at = ts_core.parse_dt(str(task.get("at") or ""))
    except Exception:
        pass

    if int(task.get("count_done", 0) or 0) > 0:
        try:
            last = ts_core.parse_dt(str(task.get("last_retruthed_at") or ""))
            interval = max(1, int(task.get("interval_min", settings.get("repeat_every_minutes", 15)) or 15))
            if bool(settings.get("traffic_rotation_enabled", False)):
                if bool(task.get("ai_priority_breaking")) or bool(task.get("ai_priority_critical")):
                    cooldown = max(1, int(settings.get("rotation_breaking_cooldown_minutes", 30) or 30))
                else:
                    cooldown = max(1, int(settings.get("rotation_story_cooldown_minutes", 60) or 60))
                interval = max(interval, cooldown)
            return max(now_local, last + timedelta(minutes=interval))
        except Exception:
            return max(now_local, current_at) if current_at is not None else now_local

    candidates = []
    if current_at is not None:
        candidates.append(current_at)
    for key in ("auto_natural_first_start", "auto_initial_start"):
        try:
            candidates.append(ts_core.parse_dt(str(task.get(key) or "")))
        except Exception:
            pass

    # The earliest already-committed start is authoritative. This allows a
    # one-time AI promotion to stay promoted without being recalculated on every
    # scheduler tick.
    base = min(candidates) if candidates else now_local

    if urgent and bool(settings.get("ai_breaking_asap", True)):
        delay = max(0, int(settings.get("ai_asap_delay_minutes", 1) or 0))
        asap = now_local + timedelta(minutes=delay, seconds=5 if delay == 0 else 0)
        # ASAP can only move a story EARLIER, never later than an existing slot.
        base = min(base, asap)

    return max(now_local, base)


def _last_global_retruth(settings: dict) -> datetime | None:
    value = settings.get("last_auto_retruth_at")
    if not value:
        return None
    try:
        return ts_core.parse_dt(str(value))
    except Exception:
        return None


def _reshuffle_ai_queue(cfg: dict, queue: list, target_name: str, now_local: datetime, settings: dict, *, allow_asap: bool = True) -> dict:
    """Build one ranked global Auto Retruth timeline.

    v4.9 invariant: priority changes WHO owns the next slot, never the spacing.
    ``bulk_start_spacing_minutes`` is therefore the minimum gap between *all*
    Auto Retruth actions for this target account, including later repeats.

    A critical/breaking story may take the first legally available slot, but it
    can never jump inside the anti-spam gap after the previous Auto Retruth.
    Lower-ranked stories move down by whole global slots. Capacity replacement
    is handled separately by _admit_ranked_task().
    """
    report = {
        "eligible": 0, "moved": 0, "cutoff_preserved": 0, "asap": False,
        "global_gap_minutes": max(1, int(settings.get("bulk_start_spacing_minutes", 20) or 20)),
        "dropped_cutoff": 0,
        "trimmed_over_capacity": 0,
        "rotation_completed": 0,
    }
    if not bool(settings.get("ai_priority_enabled", False)):
        return report
    if not bool(settings.get("ai_auto_reshuffle", True)):
        return report

    tasks = _pending_ai_queue(
        queue, target_name, now_local,
        int(settings.get("ai_queue_window_hours", 12) or 12),
        settings,
    )
    report["eligible"] = len(tasks)
    if not tasks:
        return report

    for task in tasks:
        _ensure_task_priority(cfg, settings, task)

    # Traffic Rotation exposure cap: after a story has received enough boosts,
    # retire its recurring cycle and give newer/less-exposed stories the slots.
    if bool(settings.get("traffic_rotation_enabled", False)):
        retained = []
        for task in tasks:
            limit = _rotation_exposure_limit(task, settings)
            if limit and int(task.get("count_done", 0) or 0) >= limit:
                task["status"] = "rotation_complete"
                task["ai_ranked_out"] = True
                task["ai_ranked_out_at"] = now_local.strftime(ts_core.TIME_FMT_SEC)
                task["ai_ranked_out_reason"] = f"Traffic Rotation exposure cap reached ({limit} boosts)"
                report["rotation_completed"] += 1
            else:
                retained.append(task)
        tasks = retained
        report["eligible"] = len(tasks)
        if not tasks:
            return report

    # Upgrade/migration safety: v4.7 could accumulate far more independent
    # recurring stories than the ranked-pool limit. Trim the active pool to the
    # strongest N immediately; paired un-retruth cleanup tasks are untouched.
    tasks.sort(key=(lambda t: _rotation_sort_key(t, settings)))
    cap = max(1, min(200, int(settings.get("max_ranked_queue_posts", 10) or 10)))
    if len(tasks) > cap:
        for task in tasks[cap:]:
            task["status"] = "ranked_out"
            task["ai_ranked_out"] = True
            task["ai_ranked_out_at"] = now_local.strftime(ts_core.TIME_FMT_SEC)
            task["ai_ranked_out_reason"] = f"Trimmed to ranked queue capacity {cap}; lower score than retained stories"
            report["trimmed_over_capacity"] += 1
        tasks = tasks[:cap]

    tasks.sort(key=(lambda t: _rotation_sort_key(t, settings)))
    threshold = max(1, min(100, int(settings.get("ai_breaking_threshold", 90) or 90)))
    gap = timedelta(minutes=report["global_gap_minutes"])
    last_global = _last_global_retruth(settings)
    if last_global is None:
        prior_runs = []
        for task in tasks:
            try:
                if task.get("last_retruthed_at"):
                    prior_runs.append(ts_core.parse_dt(str(task.get("last_retruthed_at"))))
            except Exception:
                pass
        if prior_runs:
            last_global = max(prior_runs)

    def is_urgent(task: dict) -> bool:
        critical_block = bool(task.get("ai_priority_critical")) and not bool(task.get("ai_priority_critical_asap", False))
        return (
            bool(task.get("ai_priority_breaking"))
            and int(task.get("ai_priority_score", 0) or 0) >= threshold
            and not critical_block
        )

    top_urgent = is_urgent(tasks[0])

    # v5.0 stable-slot rule:
    # - routine scheduler ticks MUST NOT move a future queue farther into the future;
    # - if something is already due/overdue, execute the strongest eligible story now
    #   and rebuild later stories from that actual time;
    # - ASAP is a one-shot privilege used only by a source scan that just admitted a
    #   genuinely urgent story. Re-running process_due every few seconds must never
    #   keep recalculating ``now + ASAP delay`` (the v4.9 queue-drift bug).
    existing_future = []
    has_due_or_overdue = False
    for task in tasks:
        try:
            at = ts_core.parse_dt(str(task.get("at") or ""))
            if at <= now_local:
                has_due_or_overdue = True
            else:
                existing_future.append(at)
        except Exception:
            pass

    established_anchor = min(existing_future) if existing_future else None
    if has_due_or_overdue:
        # Keep it due so process_due can fire it in THIS pass. Never chase ``now``
        # by rescheduling it a few seconds/minutes into the future every tick.
        anchor = now_local
    elif established_anchor is not None:
        anchor = established_anchor
    else:
        anchor = now_local

    if allow_asap and top_urgent and bool(settings.get("ai_breaking_asap", True)):
        delay = max(0, int(settings.get("ai_asap_delay_minutes", 1) or 0))
        asap_anchor = now_local + timedelta(minutes=delay, seconds=5 if delay == 0 else 0)
        # ASAP may only PULL a queue earlier. It must never postpone an already
        # earlier legal slot.
        if not has_due_or_overdue:
            anchor = min(anchor, asap_anchor) if established_anchor is not None else asap_anchor
        report["asap"] = True

    if last_global is not None:
        anchor = max(anchor, last_global + gap)
    # If the anti-spam window has elapsed and a task is overdue, keep anchor == now
    # so the due loop below can actually publish it immediately.
    if anchor < now_local:
        anchor = now_local

    earliest: dict[str, datetime] = {}
    original: dict[str, datetime] = {}
    for task in tasks:
        key = str(task.get("id") or id(task))
        try:
            original[key] = ts_core.parse_dt(str(task.get("at") or ""))
        except Exception:
            original[key] = anchor
        earliest[key] = _task_earliest_next(task, now_local, settings, is_urgent(task) and allow_asap)
        # An already-started story's repeat interval is a minimum eligibility,
        # not a promise to fire exactly then. The global grid can push it later.

    remaining = list(tasks)
    assigned: dict[str, datetime] = {}
    slot = anchor
    position = 0
    while remaining:
        eligible = [t for t in remaining if earliest[str(t.get("id") or id(t))] <= slot]
        if not eligible:
            next_eligible = min(earliest[str(t.get("id") or id(t))] for t in remaining)
            if position == 0:
                slot = max(slot, next_eligible)
            else:
                slot = max(slot, next_eligible)
            eligible = [t for t in remaining if earliest[str(t.get("id") or id(t))] <= slot]
        chosen = min(eligible, key=(lambda t: _rotation_sort_key(t, settings)))
        key = str(chosen.get("id") or id(chosen))
        if not _can_start_at(chosen, slot, settings):
            chosen["status"] = "expired"
            chosen["ai_ranked_out"] = True
            chosen["ai_ranked_out_at"] = now_local.strftime(ts_core.TIME_FMT_SEC)
            chosen["ai_ranked_out_reason"] = "Absolute ranked-story age expired before another legal anti-spam slot"
            report["dropped_cutoff"] += 1
            remaining.remove(chosen)
            continue
        assigned[key] = slot
        remaining.remove(chosen)
        position += 1
        slot = slot + gap

    ordered = sorted([t for t in tasks if str(t.get("id") or id(t)) in assigned], key=lambda t: assigned[str(t.get("id") or id(t))])
    for index, task in enumerate(ordered):
        key = str(task.get("id") or id(task))
        old_at = original.get(key)
        new_at = assigned[key]
        task["ai_queue_position"] = index + 1
        if task.get("ai_original_first_start") is None:
            task["ai_original_first_start"] = task.get("at")
        task["at"] = new_at.strftime(ts_core.TIME_FMT_SEC)
        if int(task.get("count_done", 0) or 0) == 0:
            task["auto_initial_start"] = task["at"]
        # Independent per-story jitter can shrink a 20-minute global gap to 19
        # minutes, so v4.8 disables it for Auto Retruth timing.
        task["jitter_sec"] = 0
        task["ai_last_reshuffled_at"] = now_local.strftime(ts_core.TIME_FMT_SEC)
        if old_at is not None and new_at != old_at:
            report["moved"] += 1

    if ordered:
        top = ordered[0]
        report["top_status_id"] = str(top.get("status_id") or "")
        report["top_score"] = int(top.get("ai_priority_score", 0) or 0)
        report["top_reason"] = str(top.get("ai_priority_reason") or "")
    return report


def rebalance_active_queue(cfg: dict, queue: list, target_name: str, now_local: datetime | None = None, *, allow_asap: bool = False) -> dict:
    """Rebuild the active ranked timeline without causing routine queue drift.

    ``allow_asap`` is deliberately False for scheduler/preflight calls. Only a
    source scan that has just admitted a new urgent story should set it True.
    """
    settings = settings_with_defaults((cfg.get("auto_retruth") or {}))
    return _reshuffle_ai_queue(
        cfg, queue, target_name, now_local or datetime.now(), settings, allow_asap=allow_asap
    )


def run_once(
    cfg: dict,
    queue: list,
    settings: dict | None = None,
    *,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Discover source posts and append recurring-retruth tasks to ``queue``."""
    s = settings_with_defaults(settings)
    if not s.get("enabled") and not force:
        return {"action": "disabled", "scheduled": [], "seeded": 0, "skips": []}

    def note(message: str) -> None:
        if progress:
            try:
                progress(message)
            except Exception:
                pass

    target = ts_core.get_account(cfg, (s.get("target_account") or "").strip() or None)
    if not target or not target.get("access_token"):
        return {
            "action": "error",
            "error": "No usable local target Truth account/token.",
            "scheduled": [],
            "seeded": 0,
            "skips": [],
        }
    target_name = str(target.get("name") or "default")

    # v6.0 Network Coordinator: heartbeat before scanning. The coordinator
    # stores this account's current settings and can return safe remote
    # overrides. In fail-closed mode an unavailable/disabled coordinator stops
    # new network-managed work instead of allowing five PCs to diverge.
    network_status = {"enabled": False}
    if coordinator_client.is_enabled(cfg):
        queue_snapshot = []
        for qitem in queue:
            if not isinstance(qitem, dict) or qitem.get("status") != "pending":
                continue
            if str(qitem.get("account") or "") != target_name:
                continue
            queue_snapshot.append({
                "id": qitem.get("id"),
                "type": qitem.get("type"),
                "at": qitem.get("at"),
                "story_id": qitem.get("auto_source_status_id") or qitem.get("status_id"),
                "title": qitem.get("auto_source_title"),
                "priority_score": qitem.get("ai_priority_score"),
                "network_assignment_id": qitem.get("network_assignment_id"),
            })
        network_status = coordinator_client.heartbeat(
            cfg, target_name, ts_core.auto_retruth_settings(cfg),
            queue_snapshot=queue_snapshot, force=True
        )
        net_cfg = coordinator_client.settings_with_defaults(cfg)
        if not network_status.get("ok"):
            if bool(net_cfg.get("fail_closed", True)):
                return {
                    "action": "network_blocked",
                    "error": f"Coordinator unavailable: {network_status.get('error') or 'unknown error'}",
                    "scheduled": [], "seeded": 0, "skips": [],
                }
        elif not bool(network_status.get("account_enabled", True)):
            return {
                "action": "network_blocked",
                "error": "This account is disabled by the Network Coordinator administrator.",
                "scheduled": [], "seeded": 0, "skips": [],
            }
        elif bool(net_cfg.get("pull_server_overrides", True)):
            live_settings = ts_core.auto_retruth_settings(cfg)
            applied = coordinator_client.apply_remote_overrides(live_settings, network_status)
            if applied:
                ts_core.save_config(cfg)
                s = settings_with_defaults(live_settings)

    source_value = _clean_source(s.get("source_account") or "")
    if not source_value:
        return {
            "action": "error",
            "error": "Set the official/source account username or account ID first.",
            "scheduled": [],
            "seeded": 0,
            "skips": [],
        }

    now_local = _local_naive(now)
    dry_run = bool(s.get("dry_run", True))

    try:
        source_account = resolve_source_account(target, source_value)
        source_id = str(source_account.get("id") or "").strip()
        if not source_id:
            raise ValueError("Source account lookup returned no account ID.")
        statuses = fetch_source_statuses(target, source_id, int(s.get("max_source_posts", 40) or 40))
    except Exception as exc:
        return {
            "action": "error",
            "error": f"Source scan failed: {exc}",
            "scheduled": [],
            "seeded": 0,
            "skips": [],
        }

    source_label = str(source_account.get("acct") or source_account.get("username") or source_value)
    website_filter = str(s.get("website_filter") or "")
    website_matching = [st for st in statuses if _status_matches(st, website_filter)]

    source_order = str(s.get("source_order") or "newest").strip().lower()
    if source_order not in {"newest", "oldest"}:
        source_order = "newest"
    website_matching.sort(
        key=lambda st: _parse_platform_time(st.get("created_at")) or datetime.now().astimezone(),
        reverse=(source_order == "newest"),
    )

    selected_categories = _split_categories(s.get("category_filter"))
    ai_enabled = bool(s.get("ai_priority_enabled", False))
    category_meta: dict[str, dict[str, Any]] = {}
    category_unknown = 0
    category_filtered_out = 0
    known_categories: list[str] = []
    matching: list[dict] = []
    feed_index: dict[str, tuple[str, ...]] = {}
    if selected_categories or ai_enabled:
        feed_index, known_categories = _load_feed_category_index(s)

    if selected_categories:
        note(f"Filtering source posts by category: {', '.join(selected_categories)}")
        for st in website_matching:
            sid = str(st.get("id") or "").strip()
            categories, article_url = categories_for_status(st, website_filter, feed_index)
            category_meta[sid] = {
                "categories": list(categories),
                "article_url": article_url,
            }
            if not categories:
                category_unknown += 1
                continue
            if _categories_match(categories, selected_categories):
                matching.append(st)
            else:
                category_filtered_out += 1
    else:
        matching = website_matching

    history = load_history()
    th = _target_history(history, target_name)
    # Treat a changed source account as a fresh source for first-scan seeding.
    # This avoids carrying the previous official account's seeded state forward.
    if str(th.get("source_account_id") or "") != source_id:
        th["seeded"] = False
        th["seen"] = {}
        th["source_account_id"] = source_id
        th["source_account"] = source_label
    seen = th["seen"]
    existing = _existing_source_ids(queue, target_name)
    bulk_spacing = max(0, int(s.get("bulk_start_spacing_minutes", 20) or 0))
    next_bulk_slot = _pending_bulk_floor(queue, target_name, now_local, bulk_spacing)

    priority_meta: dict[str, dict[str, Any]] = {}
    usage_before = ai_priority.usage_summary() if ai_enabled else {}
    seed_only_first_scan = (
        not th.get("seeded") and not bool(s.get("schedule_existing_on_first_scan", False))
    )
    if ai_enabled and not seed_only_first_scan:
        unseen_candidates = [
            st for st in matching
            if str(st.get("id") or "").strip()
            and str(st.get("id") or "").strip() not in seen
            and str(st.get("id") or "").strip() not in existing
        ]
        ai_limit = max(0, min(100, int(s.get("ai_max_calls_per_scan", 20) or 20)))
        note(f"AI priority: evaluating {len(unseen_candidates)} new candidate(s); OpenAI limit {ai_limit} this scan.")
        for idx, st in enumerate(unseen_candidates):
            sid = str(st.get("id") or "").strip()
            meta = category_meta.get(sid)
            if meta is None:
                categories, article_url = categories_for_status(st, website_filter, feed_index)
                meta = {"categories": list(categories), "article_url": article_url}
                category_meta[sid] = meta

            if idx < ai_limit:
                score = _story_priority(cfg, s, st, meta)
            else:
                local_settings = dict(s)
                local_settings["ai_priority_enabled"] = False
                score = _story_priority(cfg, local_settings, st, meta)
                score["source"] = "heuristic_scan_limit"
            priority_meta[sid] = score

        # Stable sort: AI priority controls the queue; source-order remains the tie breaker.
        matching.sort(
            key=lambda st: int(priority_meta.get(str(st.get("id") or ""), {}).get("score", -1) or -1),
            reverse=True,
        )

    result = {
        "action": "dry_run" if dry_run else "completed",
        "target_account": target_name,
        "source_account": source_label,
        "source_account_id": source_id,
        "scanned": len(statuses),
        "website_matching": len(website_matching),
        "matching": len(matching),
        "source_order": source_order,
        "selected_categories": selected_categories,
        "known_categories": known_categories,
        "category_filtered_out": category_filtered_out,
        "category_unknown": category_unknown,
        "bulk_start_spacing_minutes": bulk_spacing,
        "ai_priority_enabled": ai_enabled,
        "ai_priority_model": str(s.get("ai_priority_model") or ai_priority.DEFAULT_MODEL),
        "ai_priority_scored": len(priority_meta),
        "ai_reshuffle": {},
        "ranked_dropped": [],
        "ranked_rejected": [],
        "ai_tokens": {"input": 0, "output": 0, "total": 0, "calls": 0},
        "network_coordinator": {
            "enabled": coordinator_client.is_enabled(cfg),
            "server_ok": bool(network_status.get("ok")) if coordinator_client.is_enabled(cfg) else False,
            "remote_overrides": network_status.get("overrides", {}) if isinstance(network_status, dict) else {},
        },
        "scheduled": [],
        "seeded": 0,
        "skips": [],
    }

    if not th.get("seeded") and not bool(s.get("schedule_existing_on_first_scan", False)):
        for st in matching:
            sid = str(st.get("id") or "").strip()
            if not sid:
                continue
            if not dry_run:
                seen[sid] = {
                    "action": "seeded",
                    "at": now_local.isoformat(),
                    "source_account": source_label,
                    "url": st.get("url") or st.get("uri"),
                }
            result["seeded"] += 1
        if not dry_run:
            th["seeded"] = True
            th["last_run"] = now_local.isoformat()
            save_history(history)
        result["action"] = "seeded" if not dry_run else "dry_run_seed_preview"
        note(f"First scan: remembered {result['seeded']} existing matching source post(s).")
        return result

    max_new = max(1, min(100, int(s.get("max_new_per_run", 10) or 10)))
    for st in matching:
        if len(result["scheduled"]) >= max_new:
            break
        sid = str(st.get("id") or "").strip()
        if not sid:
            continue
        if sid in seen or sid in existing:
            continue

        try:
            task = _make_task(
                status=st,
                target_name=target_name,
                source_label=source_label,
                now_local=now_local,
                settings=s,
            )
        except Exception as exc:
            result["skips"].append({"status_id": sid, "reason": str(exc)})
            continue

        if task is None:
            # Mark expired posts as seen in live mode so they are not reconsidered.
            if not dry_run:
                seen[sid] = {
                    "action": "expired",
                    "at": now_local.isoformat(),
                    "source_account": source_label,
                    "url": st.get("url") or st.get("uri"),
                }
            result["skips"].append({"status_id": sid, "reason": "cycle already expired"})
            continue

        meta = category_meta.get(sid) or {}
        if meta:
            task["auto_source_categories"] = list(meta.get("categories") or [])
            task["auto_source_category"] = ", ".join(meta.get("categories") or [])
            task["auto_source_article_url"] = meta.get("article_url") or ""
        task["auto_source_title"] = _status_title(st)

        pmeta = priority_meta.get(sid)
        if pmeta:
            task["ai_priority_score"] = int(pmeta.get("score", 50) or 50)
            task["ai_priority_breaking"] = bool(pmeta.get("breaking"))
            task["ai_priority_topic"] = str(pmeta.get("topic") or "other")
            task["ai_priority_reason"] = str(pmeta.get("reason") or "")
            task["ai_priority_confidence"] = int(pmeta.get("confidence", 50) or 50)
            task["ai_priority_trump"] = bool(pmeta.get("trump"))
            task["ai_priority_politics"] = bool(pmeta.get("politics"))
            task["ai_priority_sports"] = bool(pmeta.get("sports"))
            task["ai_priority_critical"] = bool(pmeta.get("critical"))
            task["ai_priority_critical_type"] = str(pmeta.get("critical_type") or "")
            task["ai_priority_critical_us"] = bool(pmeta.get("critical_us"))
            task["ai_priority_critical_suspected"] = bool(pmeta.get("critical_suspected"))
            task["ai_priority_critical_asap"] = bool(pmeta.get("critical_asap"))
            task["ai_priority_source"] = str(pmeta.get("source") or "heuristic")
            if pmeta.get("error"):
                task["ai_priority_error"] = str(pmeta.get("error"))[:300]
        else:
            # Fixed-capacity ranking also works when OpenAI is disabled/unavailable.
            _ensure_task_priority(cfg, s, task)

        # v6.0 shared-memory assignment. Each PC asks the central coordinator
        # before admitting the story to its local ranked queue. This prevents
        # Henry/Jessica/Harper/Jimm from independently choosing the same story.
        if coordinator_client.is_enabled(cfg) and not dry_run:
            story_payload = {
                "story_id": sid,
                "source_account": source_label,
                "url": task.get("auto_source_article_url") or task.get("auto_source_url") or "",
                "title": task.get("auto_source_title") or "",
                "created_at": task.get("auto_source_created_at") or "",
                "priority_score": int(task.get("ai_priority_score", 50) or 50),
                "breaking": bool(task.get("ai_priority_breaking", False)),
                "critical": bool(task.get("ai_priority_critical", False)),
                "categories": list(task.get("auto_source_categories") or []),
            }
            claim = coordinator_client.claim_story(
                cfg, account_name=target_name, story=story_payload,
                proposed_at=task.get("at") or now_local.isoformat(), action_type="retruth"
            )
            if not claim.get("ok"):
                if coordinator_client.server_required(cfg):
                    result["skips"].append({
                        "status_id": sid,
                        "reason": f"Coordinator unavailable: {claim.get('error') or 'unknown error'}",
                    })
                    continue
            elif not claim.get("allowed"):
                reason = str(claim.get("reason") or "Coordinator rejected this story for this account.")
                result["skips"].append({"status_id": sid, "reason": reason, "network": True})
                if claim.get("permanent"):
                    seen[sid] = {
                        "action": "network_rejected",
                        "at": now_local.isoformat(),
                        "source_account": source_label,
                        "url": st.get("url") or st.get("uri"),
                        "reason": reason,
                    }
                    save_history(history)
                continue
            else:
                task["network_managed"] = True
                task["network_assignment_id"] = str(claim.get("assignment_id") or "")
                task["network_story_account_limit"] = claim.get("story_account_limit")
                server_planned = str(claim.get("planned_at") or "").strip()
                if server_planned:
                    try:
                        dt = datetime.fromisoformat(server_planned.replace("Z", "+00:00"))
                        if dt.tzinfo is not None:
                            dt = dt.astimezone().replace(tzinfo=None)
                        central_floor = dt.replace(microsecond=0)
                        if ts_core.parse_dt(task["at"]) < central_floor:
                            task["at"] = central_floor.strftime(ts_core.TIME_FMT_SEC)
                            task["auto_natural_first_start"] = task["at"]
                            task["network_deferred"] = True
                    except Exception:
                        pass

        # v4.8 fixed-capacity ranked queue. A full queue accepts this story only
        # when it outranks the current lowest story; the displaced story stops
        # future repeats but keeps any already-scheduled un-retruth cleanup.
        admitted, dropped_task, admission_reason = _admit_ranked_task(
            cfg, queue, task, target_name, now_local, s, mutate=not dry_run
        )
        if not admitted:
            if task.get("network_assignment_id") and not dry_run:
                coordinator_client.mark_assignment(
                    cfg, str(task.get("network_assignment_id")), "cancelled",
                    reason=f"Local ranked queue rejected story: {admission_reason}"
                )
            result["ranked_rejected"].append({
                "status_id": sid,
                "score": int(task.get("ai_priority_score", 0) or 0),
                "reason": admission_reason,
                "lowest_status_id": str((dropped_task or {}).get("status_id") or ""),
                "lowest_score": int((dropped_task or {}).get("ai_priority_score", 0) or 0),
            })
            if not dry_run:
                seen[sid] = {
                    "action": "ranked_out",
                    "at": now_local.isoformat(),
                    "score": int(task.get("ai_priority_score", 0) or 0),
                    "source_account": source_label,
                    "url": st.get("url") or st.get("uri"),
                }
                save_history(history)
            continue
        if dropped_task is not None:
            result["ranked_dropped"].append({
                "status_id": str(dropped_task.get("status_id") or ""),
                "score": int(dropped_task.get("ai_priority_score", 0) or 0),
                "replaced_by": sid,
                "new_score": int(task.get("ai_priority_score", 0) or 0),
            })

        critical_block_asap = (
            bool(task.get("ai_priority_critical"))
            and not bool(task.get("ai_priority_critical_asap", False))
        )
        priority_urgent = (
            bool(task.get("ai_priority_breaking"))
            and int(task.get("ai_priority_score", 0) or 0) >= int(s.get("ai_breaking_threshold", 90) or 90)
            and bool(s.get("ai_breaking_asap", True))
            and not critical_block_asap
        )
        had_pending_floor = next_bulk_slot is not None
        slot_floor = next_bulk_slot
        if not _apply_bulk_start_slot(task, slot_floor):
            if task.get("network_assignment_id") and not dry_run:
                coordinator_client.mark_assignment(
                    cfg, str(task.get("network_assignment_id")), "cancelled",
                    reason="Local staggered first retruth would fall outside the story window"
                )
            if not dry_run:
                seen[sid] = {
                    "action": "expired_before_staggered_start",
                    "at": now_local.isoformat(),
                    "source_account": source_label,
                    "url": st.get("url") or st.get("uri"),
                }
            result["skips"].append({
                "status_id": sid,
                "reason": "staggered first retruth would fall outside the post cycle cutoff",
            })
            continue

        first_dt = ts_core.parse_dt(task["at"])
        if bulk_spacing > 0:
            # If a breaking story bypassed an already-existing queue floor, keep
            # that floor for the ordinary stories. With no prior queue, continue
            # normal staggering from the breaking story's natural first slot.
            next_bulk_slot = first_dt + timedelta(minutes=bulk_spacing)

        preview = {
            "task_id": task["id"],
            "status_id": sid,
            "start": task["at"],
            "end": task["end"],
            "preview": task.get("auto_source_preview"),
            "category": task.get("auto_source_category", ""),
            "article_url": task.get("auto_source_article_url", ""),
            "priority_score": task.get("ai_priority_score"),
            "priority_breaking": task.get("ai_priority_breaking", False),
            "priority_topic": task.get("ai_priority_topic", ""),
            "priority_reason": task.get("ai_priority_reason", ""),
            "priority_source": task.get("ai_priority_source", ""),
            "network_assignment_id": task.get("network_assignment_id", ""),
            "network_managed": bool(task.get("network_managed", False)),
        }
        result["scheduled"].append(preview)
        note(f"Source post {sid}: retruth cycle {task['at']} -> {task['end']}")

        if dry_run:
            continue

        queue.append(task)
        existing.add(sid)
        if task.get("network_assignment_id"):
            coordinator_client.mark_assignment(
                cfg, str(task.get("network_assignment_id")), "planned",
                planned_at=task.get("at")
            )
        seen[sid] = {
            "action": "scheduled",
            "at": now_local.isoformat(),
            "task_id": task["id"],
            "source_account": source_label,
            "source_created_at": task.get("auto_source_created_at"),
            "start": task["at"],
            "end": task["end"],
            "url": task.get("auto_source_url"),
        }
        th["seeded"] = True
        th["last_run"] = now_local.isoformat()
        # Persist after every live task; if the app stops mid-run, the same post
        # will not be duplicated on restart.
        save_history(history)

    if not dry_run:
        th["seeded"] = True
        th["last_run"] = now_local.isoformat()
        save_history(history)
        new_urgent = any(
            bool(p.get("priority_breaking"))
            and int(p.get("priority_score", 0) or 0) >= int(s.get("ai_breaking_threshold", 90) or 90)
            for p in result.get("scheduled", [])
        )
        result["ai_reshuffle"] = _reshuffle_ai_queue(
            cfg, queue, target_name, now_local, s, allow_asap=new_urgent
        )
        # Refresh preview starts after deterministic queue reshuffling.
        by_id = {str(x.get("id") or ""): x for x in queue if isinstance(x, dict)}
        for preview in result.get("scheduled", []):
            task = by_id.get(str(preview.get("task_id") or ""))
            if task:
                preview["start"] = task.get("at")
                preview["queue_position"] = task.get("ai_queue_position")

    if ai_enabled:
        usage_after = ai_priority.usage_summary()
        result["ai_tokens"] = {
            "input": max(0, int(usage_after.get("input_tokens", 0) or 0) - int(usage_before.get("input_tokens", 0) or 0)),
            "output": max(0, int(usage_after.get("output_tokens", 0) or 0) - int(usage_before.get("output_tokens", 0) or 0)),
            "total": max(0, int(usage_after.get("total_tokens", 0) or 0) - int(usage_before.get("total_tokens", 0) or 0)),
            "calls": max(0, int(usage_after.get("total_calls", 0) or 0) - int(usage_before.get("total_calls", 0) or 0)),
        }

    return result
