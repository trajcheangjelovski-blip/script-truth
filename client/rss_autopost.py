#!/usr/bin/env python3
"""Auto-post new website articles to Truth Social from an RSS feed.

The website (TheTrueDefender) publishes an RSS 2.0 feed. This module reads it,
remembers which items it has already posted, and posts each NEW article to
Truth Social through the scheduler's existing publish path (ts_core.publish_post),
using the same account + token that already works from this machine.

Design choices for safety:
- First run SEEDS: existing feed items are marked as seen WITHOUT posting, so
  enabling the feature never dumps the whole backlog to Truth. Only articles
  published after setup get posted.
- A per-run cap and an age cutoff bound how many posts go out.
- Duplicates are impossible: every posted item's guid/link is recorded.
- Dry run previews everything and writes nothing and posts nothing.

The status text is the article's caption (RSS <description>, which is the site's
AI social caption) followed by the link. Truth renders a link-preview card from
the page's Open Graph tags, so the watermarked share image shows automatically —
no separate image upload needed (an optional one is available).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import requests

import ts_core

BASE_DIR = Path(__file__).resolve().parent
HISTORY_FILE = BASE_DIR / "rss_autopost_history.json"
# A clean, append-only log of everything actually posted to Truth: the Truth
# post ID + URL, the article, the account, and the publish date. This is the
# "small database" you can open and read/search anytime.
POSTS_DB_FILE = BASE_DIR / "rss_autopost_posts.json"
USER_AGENT = "personal-scheduler-rss-autopost/1.0"
MEDIA_NS = "{http://search.yahoo.com/mrss/}content"

DEFAULT_FEED_URL = "https://thetruedefender.news/rss"


# --------------------------------------------------------------------------- #
# history
# --------------------------------------------------------------------------- #
def _empty_history() -> dict:
    return {"version": 1, "accounts": {}}


def load_history() -> dict:
    if HISTORY_FILE.exists():
        try:
            data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("accounts", {})
                return data
        except Exception:
            pass
    return _empty_history()


def save_history(data: dict) -> None:
    HISTORY_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _account_history(history: dict, name: str) -> dict:
    accounts = history.setdefault("accounts", {})
    row = accounts.setdefault(name, {"posted": {}, "seeded": False, "last_run": None})
    row.setdefault("posted", {})
    row.setdefault("seeded", False)
    row.setdefault("last_run", None)
    return row


def load_posts_db() -> list[dict]:
    """Return the append-only list of published-post records (newest last)."""
    if POSTS_DB_FILE.exists():
        try:
            data = json.loads(POSTS_DB_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def _append_posts_db(record: dict) -> None:
    """Append one published-post record to the small database."""
    db = load_posts_db()
    db.append(record)
    POSTS_DB_FILE.write_text(
        json.dumps(db[-10000:], ensure_ascii=False, indent=2), encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# feed
# --------------------------------------------------------------------------- #
def _text(el) -> str:
    return (el.text or "").strip() if el is not None else ""


def _parse_pubdate(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


def fetch_feed_items(feed_url: str) -> list[dict]:
    """Fetch and parse an RSS 2.0 feed into a list of item dicts (feed order)."""
    resp = requests.get(
        feed_url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8"},
        timeout=45,
    )
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    channel = root.find("channel")
    if channel is None:
        return []

    items: list[dict] = []
    for item in channel.findall("item"):
        link = _text(item.find("link"))
        guid = _text(item.find("guid")) or link
        if not guid:
            continue
        image = None
        enclosure = item.find("enclosure")
        if enclosure is not None and (enclosure.get("type") or "").startswith("image"):
            image = enclosure.get("url")
        media = item.find(MEDIA_NS)
        if media is not None and media.get("url"):
            image = media.get("url")
        items.append({
            "guid": guid,
            "link": link,
            "title": _text(item.find("title")),
            "description": _text(item.find("description")),
            "image": image,
            "published_at": _parse_pubdate(_text(item.find("pubDate"))),
        })
    return items


def compose_status(item: dict, template: str, max_chars: int) -> str:
    """Build the Truth status text from an item using a simple {field} template.

    If it must trim to fit, it drops WHOLE trailing summary paragraphs (never
    cutting a sentence mid-way), so the post always ends cleanly before the link.
    """
    title = (item.get("title") or "").strip()
    desc = (item.get("description") or title).strip()
    link = (item.get("link") or "").strip()
    template = template or "{title}\n\n{description}\n\n{link}"
    limit = max(120, min(2000, int(max_chars or 500)))

    def build(body: str) -> str:
        out = template.format(title=title, description=body, link=link)
        return re.sub(r"\n{3,}", "\n\n", out).strip()

    text = build(desc)
    if len(text) <= limit:
        return text

    # Too long: drop trailing summary paragraphs one at a time until it fits.
    paragraphs = [p for p in re.split(r"\n\n+", desc) if p.strip()]
    while paragraphs:
        paragraphs.pop()
        candidate = build("\n\n".join(paragraphs))
        if len(candidate) <= limit:
            return candidate

    # Even title + link is over the limit: keep the link, trim the title.
    bare = build("")
    if len(bare) <= limit:
        return bare
    keep = max(0, limit - len(link) - 2)
    return (title[:keep].rstrip() + "\n\n" + link).strip()


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #
def settings_with_defaults(settings: dict | None) -> dict:
    s = dict(settings or {})
    s.setdefault("enabled", False)
    s.setdefault("dry_run", True)
    s.setdefault("feed_url", DEFAULT_FEED_URL)
    s.setdefault("account", "")          # blank = first configured account
    s.setdefault("check_interval_minutes", 5)
    s.setdefault("max_posts_per_run", 3)
    s.setdefault("skip_older_than_hours", 48)
    s.setdefault("post_delay_min_seconds", 20)
    s.setdefault("post_delay_max_seconds", 60)
    s.setdefault("include_image", False)  # link card already shows the OG image
    s.setdefault("template", "{title}\n\n{description}\n\n{link}")
    s.setdefault("max_chars", 500)
    s.setdefault("last_run", None)
    return s


# --------------------------------------------------------------------------- #
# image (optional)
# --------------------------------------------------------------------------- #
def _download_image(url: str) -> str | None:
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=45)
        if not resp.ok or not (resp.headers.get("Content-Type", "").startswith("image/")):
            return None
        suffix = ".jpg"
        fd, path = tempfile.mkstemp(prefix="rss_img_", suffix=suffix)
        with os.fdopen(fd, "wb") as f:
            f.write(resp.content)
        return path
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def run_once(
    cfg: dict,
    settings: dict | None = None,
    *,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Post new feed articles to Truth Social for the configured account."""
    s = settings_with_defaults(settings)
    if not s.get("enabled") and not force:
        return {"action": "disabled", "posted": [], "skips": []}

    now = now or datetime.now(timezone.utc)
    dry_run = bool(s.get("dry_run", True))

    def note(text: str) -> None:
        if progress:
            try:
                progress(text)
            except Exception:
                pass

    account = ts_core.get_account(cfg, (s.get("account") or "").strip() or None)
    if not account or not account.get("access_token"):
        return {"action": "error", "error": "No usable Truth account/token.", "posted": [], "skips": []}
    account_name = str(account.get("name") or "default")

    try:
        items = fetch_feed_items(str(s.get("feed_url") or DEFAULT_FEED_URL))
    except Exception as exc:
        return {"action": "error", "error": f"Feed fetch failed: {exc}", "posted": [], "skips": []}

    history = load_history()
    ah = _account_history(history, account_name)
    posted = ah["posted"]

    result = {
        "action": "dry_run" if dry_run else "completed",
        "account": account_name,
        "feed_items": len(items),
        "posted": [],
        "seeded": 0,
        "skips": [],
    }

    # First run: seed existing items so we never dump the backlog. Newly
    # published articles (added to the feed later) are what get posted.
    if not ah.get("seeded"):
        for item in items:
            posted[item["guid"]] = {"seeded": True, "at": now.isoformat(), "link": item.get("link")}
        ah["seeded"] = True
        ah["last_run"] = now.isoformat()
        result["seeded"] = len(items)
        result["action"] = "seeded"
        if not dry_run:
            save_history(history)
        note(f"First run: marked {len(items)} existing article(s) as seen. New articles will post from now on.")
        return result

    # Normal run: post genuinely new items, oldest first so order is natural.
    cutoff_hours = max(0, int(s.get("skip_older_than_hours", 48) or 0))
    new_items = []
    for item in items:
        if item["guid"] in posted:
            continue
        pub = item.get("published_at")
        if cutoff_hours and pub and (now - pub).total_seconds() > cutoff_hours * 3600:
            result["skips"].append({"link": item.get("link"), "reason": f"older than {cutoff_hours}h"})
            continue
        new_items.append(item)

    new_items.sort(key=lambda it: it.get("published_at") or datetime.min.replace(tzinfo=timezone.utc))
    max_run = max(0, min(50, int(s.get("max_posts_per_run", 3) or 0)))

    delay_min = max(0, int(s.get("post_delay_min_seconds", 20) or 0))
    delay_max = max(delay_min, int(s.get("post_delay_max_seconds", 60) or 0))
    include_image = bool(s.get("include_image", False))

    import random as _random

    for item in new_items:
        if len(result["posted"]) >= max_run:
            break

        text = compose_status(item, str(s.get("template")), int(s.get("max_chars", 500) or 500))
        action = {"guid": item["guid"], "link": item.get("link"), "title": item.get("title"), "dry_run": dry_run, "text": text}

        if dry_run:
            result["posted"].append(action)
            continue

        # Space out multiple posts so a batch doesn't fire all at once.
        if result["posted"] and delay_max > 0:
            wait = _random.randint(delay_min, delay_max)
            note(f"Waiting {wait}s before the next post...")
            time.sleep(wait)

        image_paths = []
        tmp_image = None
        if include_image and item.get("image"):
            tmp_image = _download_image(item["image"])
            if tmp_image:
                image_paths.append(tmp_image)
        try:
            note(f"Posting to Truth: {item.get('title')}")
            res = ts_core.publish_post(account, text, image_paths or None)
            status_id = res.get("id") if isinstance(res, dict) else None
            status_url = res.get("url") if isinstance(res, dict) else None
            posted[item["guid"]] = {
                "at": now.isoformat(),
                "link": item.get("link"),
                "status_id": status_id,
                "status_url": status_url,
            }
            action["status_id"] = status_id
            action["status_url"] = status_url
            result["posted"].append(action)
            ah["last_run"] = now.isoformat()
            save_history(history)  # persist after each post so a failure can't repost

            # Record it in the small database: Truth post ID + publish date + article.
            _append_posts_db({
                "posted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),  # local time
                "posted_at_utc": now.isoformat(),
                "account": account_name,
                "title": item.get("title"),
                "article_url": item.get("link"),
                "truth_status_id": status_id,
                "truth_url": status_url,
            })
        except Exception as exc:
            result["skips"].append({"link": item.get("link"), "reason": f"post failed: {exc}"})
            ts_core.log(f"rss autopost failed for {item.get('link')}: {exc}")
        finally:
            if tmp_image:
                try:
                    os.remove(tmp_image)
                except OSError:
                    pass

    if not dry_run:
        ah["last_run"] = now.isoformat()
        save_history(history)
    return result
