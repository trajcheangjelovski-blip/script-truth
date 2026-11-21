#!/usr/bin/env python3
"""
Shared core for the Truth Social Scheduler: storage + API + publish logic.
Used by both the desktop app (ts_app.py) and the headless runner (ts_runner.pyw)
so posting behaviour (including images) stays identical in both.
"""

import json
import random
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import requests

import ai_provider
import ai_commenter
import engager_followup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
QUEUE_FILE = BASE_DIR / "schedule.json"
LOG_FILE = BASE_DIR / "scheduler.log"

TIME_FMT = "%Y-%m-%d %H:%M"
TIME_FMT_SEC = "%Y-%m-%d %H:%M:%S"


def parse_dt(s: str) -> datetime:
    """Parse a stored time, with or without seconds."""
    for fmt in (TIME_FMT_SEC, TIME_FMT):
        try:
            return datetime.strptime(s, fmt)
        except (ValueError, TypeError):
            continue
    raise ValueError(f"unrecognised time: {s!r}")


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return _normalize_config(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return _normalize_config({"accounts": []})


def _normalize_config(cfg: dict) -> dict:
    """Normalize account and AI settings while preserving existing config keys."""
    if not isinstance(cfg, dict):
        cfg = {}

    if "accounts" not in cfg:
        accounts = []
        if cfg.get("access_token"):  # legacy single-account config
            accounts.append({
                "name": "default",
                "base_url": cfg.get("base_url", "https://truthsocial.com"),
                "access_token": cfg["access_token"],
            })
        cfg["accounts"] = accounts

    if not isinstance(cfg.get("accounts"), list):
        cfg["accounts"] = []
    for a in cfg["accounts"]:
        if isinstance(a, dict):
            a.setdefault("base_url", "https://truthsocial.com")

    ai = cfg.setdefault("ai", {})
    if not isinstance(ai, dict):
        ai = {}
        cfg["ai"] = ai
    ai.setdefault("provider", "ollama")
    ai.setdefault("gateway_url", "http://127.0.0.1:8091")
    ai.setdefault("gateway_token", "")
    ai.setdefault("local_model", "qwen3.5:9b")
    ai.setdefault("api_key", "")
    ai.setdefault("api_url", "https://api.openai.com/v1/responses")
    ai.setdefault("model", "gpt-5.6-luna")
    ai.setdefault("feed_path", "/api/v1/timelines/home")
    ai.setdefault("instructions", ai_commenter.DEFAULT_AI_INSTRUCTIONS)
    ai.setdefault("blocked_keywords", [])

    eng = cfg.setdefault("engagement", {})
    if not isinstance(eng, dict):
        eng = {}
        cfg["engagement"] = eng
    eng.setdefault("auto_daily", True)
    eng.setdefault("interval_hours", 6)
    eng.setdefault("max_posts", 200)
    eng.setdefault("view_mode", "recent")
    eng.setdefault("last_auto_refresh", None)
    followup = eng.setdefault("followup", {})
    if not isinstance(followup, dict):
        followup = {}
        eng["followup"] = followup
    followup.setdefault("enabled", False)
    followup.setdefault("dry_run", True)
    followup.setdefault("min_engagement", 1)
    followup.setdefault("lookback_days", 30)
    followup.setdefault("check_interval_hours", 6)
    followup.setdefault("follow_back_wait_hours", 1)
    followup.setdefault("max_follows_per_run", 3)
    followup.setdefault("max_follows_per_day", 8)
    followup.setdefault("follow_delay_min_seconds", 30)
    followup.setdefault("follow_delay_max_seconds", 90)
    followup.setdefault("send_followback_messages", False)
    followup.setdefault("auto_unfollow_nonfollowers", False)
    followup.setdefault("unfollow_after_days", 4)
    followup.setdefault("max_unfollows_per_run", 20)
    followup.setdefault("unfollow_delay_min_seconds", 15)
    followup.setdefault("unfollow_delay_max_seconds", 45)
    followup.setdefault("max_messages_per_run", 2)
    followup.setdefault("max_messages_per_day", 5)
    followup.setdefault("message_max_chars", 280)
    followup.setdefault("message_instructions", engager_followup.DEFAULT_MESSAGE_INSTRUCTIONS)
    followup.setdefault("user_message_instructions", "")
    followup.setdefault("exclude_configured_accounts", True)
    followup.setdefault("excluded_accounts", [])
    followup.setdefault("last_run", None)
    # v4.2: engager workflow follows engagers only. Unfollowing is manual in Followers tab.
    followup["auto_unfollow_nonfollowers"] = False

    rss = cfg.setdefault("rss_autopost", {})
    if not isinstance(rss, dict):
        rss = {}
        cfg["rss_autopost"] = rss
    rss.setdefault("enabled", False)
    rss.setdefault("dry_run", True)
    rss.setdefault("feed_url", "https://thetruedefender.news/rss")
    rss.setdefault("account", "")
    rss.setdefault("check_interval_minutes", 5)
    rss.setdefault("max_posts_per_run", 3)
    rss.setdefault("skip_older_than_hours", 48)
    rss.setdefault("post_delay_min_seconds", 20)
    rss.setdefault("post_delay_max_seconds", 60)
    rss.setdefault("include_image", False)
    rss.setdefault("template", "{title}\n\n{description}\n\n{link}")
    rss.setdefault("max_chars", 500)
    rss.setdefault("last_run", None)

    # v6.1: scheduled AI-written posts based on TODAY's website RSS news.
    # This is deliberately separate from RSS AutoPost: RSS AutoPost mirrors
    # newly published articles, while AI Daily Posts runs on a daily clock.
    ai_daily = cfg.setdefault("ai_daily_posts", {})
    if not isinstance(ai_daily, dict):
        ai_daily = {}
        cfg["ai_daily_posts"] = ai_daily
    ai_daily.setdefault("enabled", False)
    ai_daily.setdefault("dry_run", True)
    ai_daily.setdefault("account", "")
    ai_daily.setdefault("feed_url", "https://thetruedefender.news/rss")
    ai_daily.setdefault("daily_start", "08:00")
    ai_daily.setdefault("daily_end", "22:00")
    ai_daily.setdefault("interval_minutes", 60)
    ai_daily.setdefault("active_from", "")
    ai_daily.setdefault("active_until", "")
    ai_daily.setdefault("max_chars", 420)
    ai_daily.setdefault("include_link", True)
    ai_daily.setdefault("reuse_articles_if_needed", False)
    ai_daily.setdefault("max_uses_per_article_per_day", 2)
    ai_daily.setdefault("max_feed_items", 80)
    ai_daily.setdefault("instructions", "")
    ai_daily.setdefault("style_instructions", "")
    ai_daily.setdefault("last_slot_key", None)
    ai_daily.setdefault("last_run", None)
    ai_daily.setdefault("last_result", "")
    ai_daily.setdefault("last_error", "")

    auto_rt = cfg.setdefault("auto_retruth", {})
    if not isinstance(auto_rt, dict):
        auto_rt = {}
        cfg["auto_retruth"] = auto_rt
    auto_rt.setdefault("enabled", False)
    auto_rt.setdefault("dry_run", True)
    auto_rt.setdefault("source_account", "")
    auto_rt.setdefault("target_account", "")
    auto_rt.setdefault("website_filter", "thetruedefender.news")
    auto_rt.setdefault("category_filter", "")
    auto_rt.setdefault("source_order", "newest")
    auto_rt.setdefault("category_feed_url", "")
    auto_rt.setdefault("check_interval_minutes", 5)
    auto_rt.setdefault("max_source_posts", 40)
    auto_rt.setdefault("max_new_per_run", 10)
    auto_rt.setdefault("first_retruth_delay_minutes", 10)
    auto_rt.setdefault("bulk_start_spacing_minutes", 20)  # v4.8 global minimum Auto Retruth gap
    auto_rt.setdefault("max_ranked_queue_posts", 10)
    auto_rt.setdefault("replace_lowest_when_full", True)
    auto_rt.setdefault("ranked_story_max_age_hours", 24)
    auto_rt.setdefault("last_auto_retruth_at", None)
    auto_rt.setdefault("repeat_every_minutes", 15)
    auto_rt.setdefault("remove_after_minutes", 10)
    auto_rt.setdefault("jitter_seconds", 30)
    auto_rt.setdefault("cycle_hours", 10)
    auto_rt.setdefault("schedule_existing_on_first_scan", False)
    auto_rt.setdefault("ai_priority_enabled", False)
    auto_rt.setdefault("ai_priority_model", "gpt-5-nano")
    auto_rt.setdefault("ai_auto_reshuffle", True)
    auto_rt.setdefault("ai_breaking_asap", True)
    auto_rt.setdefault("ai_asap_delay_minutes", 1)
    auto_rt.setdefault("ai_breaking_threshold", 90)
    auto_rt.setdefault("ai_queue_window_hours", 12)
    auto_rt.setdefault("ai_max_calls_per_scan", 20)
    auto_rt.setdefault("priority_trump", True)
    auto_rt.setdefault("trump_min_score", 82)
    auto_rt.setdefault("priority_breaking_politics", True)
    auto_rt.setdefault("politics_breaking_min_score", 92)
    auto_rt.setdefault("sports_normal_max_score", 35)
    auto_rt.setdefault("ai_priority_instructions", "")
    auto_rt.setdefault("last_run", None)

    fm = cfg.setdefault("follower_manager", {})
    if not isinstance(fm, dict):
        fm = {}
        cfg["follower_manager"] = fm
    fm.setdefault("enabled", False)
    fm.setdefault("dry_run", True)
    fm.setdefault("account", "")
    fm.setdefault("check_interval_hours", 12)
    fm.setdefault("grace_days", 3)
    fm.setdefault("max_unfollows_per_run", 20)
    fm.setdefault("unfollow_delay_min_seconds", 15)
    fm.setdefault("unfollow_delay_max_seconds", 45)
    fm.setdefault("protect_verified", True)
    fm.setdefault("excluded_accounts", [])
    fm.setdefault("max_following_scan", 50000)
    fm.setdefault("last_run", None)
    # v4.2: follower cleanup is user-triggered only; never run it in the background.
    fm["enabled"] = False
    return cfg


def get_account(cfg: dict, name: str = None) -> dict:
    """Return the account matching name; if a name is given but not found,
    return None (caller should error rather than post from the wrong account).
    If no name is given (legacy items), fall back to the first account."""
    accounts = cfg.get("accounts", [])
    if not accounts:
        return None
    if name:
        return next((a for a in accounts if a.get("name") == name), None)
    return accounts[0]


def has_any_account(cfg: dict) -> bool:
    return any(a.get("access_token") for a in cfg.get("accounts", []))


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def load_queue() -> list:
    if QUEUE_FILE.exists():
        try:
            return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def save_queue(queue: list) -> None:
    QUEUE_FILE.write_text(json.dumps(queue, indent=2, ensure_ascii=False), encoding="utf-8")


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# maintenance: clear finished tasks and history/log files
# --------------------------------------------------------------------------- #
def clear_done_items(queue: list) -> int:
    """Drop every task whose status is 'done'. Mutates the list in place and
    returns how many items were removed."""
    kept = [i for i in queue if i.get("status") != "done"]
    removed = len(queue) - len(kept)
    queue[:] = kept
    return removed


def clear_history_and_logs() -> dict:
    """Empty the scheduler log and AI generation/comment history files.

    Returns a report like {"log": True, "history": True, ...}. Any file that
    fails to clear is reported under a '<name>_error' key instead of raising.
    """
    report = {}
    try:
        LOG_FILE.write_text("", encoding="utf-8")
        report["log"] = True
    except Exception as e:  # noqa: BLE001
        report["log_error"] = str(e)
    try:
        ai_commenter.HISTORY_FILE.write_text("[]", encoding="utf-8")
        report["history"] = True
    except Exception as e:  # noqa: BLE001
        report["history_error"] = str(e)
    try:
        import ai_daily_posts
        ai_daily_posts.HISTORY_FILE.write_text('{"version": 1, "accounts": {}}', encoding="utf-8")
        report["ai_daily_history"] = True
    except Exception as e:  # noqa: BLE001
        report["ai_daily_history_error"] = str(e)
    return report


# --------------------------------------------------------------------------- #
# backup: export / import settings and tasks (to copy between PCs)
# --------------------------------------------------------------------------- #
BACKUP_FORMAT = "ts_scheduler_backup"
BACKUP_VERSION = 1
_SECRET_PLACEHOLDER = ""


def _redact_config(cfg: dict) -> dict:
    """Return a deep-ish copy of the config with account tokens and the AI API
    key blanked out, so the file can be shared without leaking credentials."""
    clean = json.loads(json.dumps(cfg))  # cheap deep copy
    for acct in clean.get("accounts", []):
        if isinstance(acct, dict) and acct.get("access_token"):
            acct["access_token"] = _SECRET_PLACEHOLDER
    ai = clean.get("ai")
    if isinstance(ai, dict):
        for field in ("api_key", "gateway_token"):
            if ai.get(field): ai[field] = _SECRET_PLACEHOLDER
    for section in ("coordinator", "network"):
        if isinstance(clean.get(section), dict):
            for field in ("api_key", "token"):
                if clean[section].get(field): clean[section][field] = _SECRET_PLACEHOLDER
    return clean


def export_backup(path, include_tasks: bool = True, include_secrets: bool = True) -> dict:
    """Write a backup bundle (config + optional tasks) to ``path``.

    Returns a small summary of what was written.
    """
    cfg = load_config()
    if not include_secrets:
        cfg = _redact_config(cfg)
    bundle = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "exported_at": datetime.now().strftime(TIME_FMT_SEC),
        "includes_secrets": bool(include_secrets),
        "config": cfg,
    }
    tasks = load_queue() if include_tasks else []
    if include_tasks:
        bundle["schedule"] = tasks
    Path(path).write_text(
        json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return {
        "accounts": len(cfg.get("accounts", [])),
        "tasks": len(tasks),
        "secrets": bool(include_secrets),
    }


def read_backup(path):
    """Parse a backup file. Accepts a full bundle, a raw config.json (dict with
    'accounts'/'ai'), or a raw schedule.json (list of tasks).

    Returns (config_or_None, schedule_or_None). Raises ValueError if the file
    is not recognizable as any of those.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and data.get("format") == BACKUP_FORMAT:
        return data.get("config"), data.get("schedule")
    if isinstance(data, dict) and ("accounts" in data or "ai" in data):
        return data, None  # looks like a raw config.json
    if isinstance(data, list):
        return None, data  # looks like a raw schedule.json
    raise ValueError(
        "Unrecognized file. Expected a scheduler backup, a config.json, "
        "or a schedule.json."
    )


# --------------------------------------------------------------------------- #
# engagement stats: optional periodic background refresh
# --------------------------------------------------------------------------- #
def engagement_settings(cfg: dict) -> dict:
    eng = cfg.setdefault("engagement", {})
    eng.setdefault("auto_daily", True)
    eng.setdefault("interval_hours", 6)
    eng.setdefault("max_posts", 200)
    eng.setdefault("view_mode", "recent")
    eng.setdefault("last_auto_refresh", None)
    followup = eng.setdefault("followup", {})
    if not isinstance(followup, dict):
        followup = {}
        eng["followup"] = followup
    followup.setdefault("enabled", False)
    followup.setdefault("dry_run", True)
    followup.setdefault("min_engagement", 1)
    followup.setdefault("lookback_days", 30)
    followup.setdefault("check_interval_hours", 6)
    followup.setdefault("follow_back_wait_hours", 1)
    followup.setdefault("max_follows_per_run", 3)
    followup.setdefault("max_follows_per_day", 8)
    followup.setdefault("follow_delay_min_seconds", 30)
    followup.setdefault("follow_delay_max_seconds", 90)
    followup.setdefault("send_followback_messages", True)
    followup.setdefault("auto_unfollow_nonfollowers", False)
    followup.setdefault("unfollow_after_days", 4)
    followup.setdefault("max_unfollows_per_run", 20)
    followup.setdefault("unfollow_delay_min_seconds", 15)
    followup.setdefault("unfollow_delay_max_seconds", 45)
    followup.setdefault("max_messages_per_run", 2)
    followup.setdefault("max_messages_per_day", 5)
    followup.setdefault("message_max_chars", 280)
    followup.setdefault("message_instructions", engager_followup.DEFAULT_MESSAGE_INSTRUCTIONS)
    followup.setdefault("user_message_instructions", "")
    followup.setdefault("exclude_configured_accounts", True)
    followup.setdefault("excluded_accounts", [])
    followup.setdefault("last_run", None)
    return eng


def engagement_auto_due(cfg: dict, now: datetime = None) -> bool:
    """True when periodic engagement refresh is enabled and overdue."""
    eng = engagement_settings(cfg)
    if not eng.get("auto_daily", True):
        return False
    last = eng.get("last_auto_refresh")
    if not last:
        return True
    try:
        last_dt = parse_dt(last)
    except ValueError:
        return True
    now = now or datetime.now()
    return (now - last_dt) >= timedelta(hours=max(1, int(eng.get("interval_hours", 6) or 6)))


def run_engagement_auto_if_due(cfg: dict, force: bool = False, progress=None) -> dict:
    """Scan engagement for every account when periodic refresh is due.

    Returns a per-account summary dict (empty if it did not run). Always stamps
    ``last_auto_refresh`` and saves config when it runs, so it won't retry in a
    tight loop even if individual accounts fail.
    """
    eng = engagement_settings(cfg)
    if not force and not engagement_auto_due(cfg):
        return {}
    if not has_any_account(cfg):
        return {}

    import engagement as engagement_mod  # lazy import; avoids load-order coupling

    max_posts = max(5, int(eng.get("max_posts", 50) or 50))
    results = {}
    for acct in cfg.get("accounts", []):
        if not acct.get("access_token"):
            continue
        name = acct.get("name")
        try:
            results[name] = engagement_mod.update_engagement(
                acct, max_posts=max_posts, progress=progress)
        except Exception as e:  # noqa: BLE001
            log(f"engagement auto-refresh failed for {name}: {e}")

    eng["last_auto_refresh"] = datetime.now().strftime(TIME_FMT_SEC)
    save_config(cfg)
    log(f"engagement auto-refresh ran for {len(results)} account(s).")
    return results


def engagement_followup_settings(cfg: dict) -> dict:
    """Return normalized follow-up settings stored under engagement.followup."""
    eng = engagement_settings(cfg)
    return eng["followup"]


def engagement_followup_due(cfg: dict, now: datetime = None) -> bool:
    settings = engagement_followup_settings(cfg)
    if not settings.get("enabled", False):
        return False
    last = settings.get("last_run")
    if not last:
        return True
    try:
        last_dt = parse_dt(last)
    except ValueError:
        return True
    now = now or datetime.now()
    hours = max(1, int(settings.get("check_interval_hours", 6) or 6))
    return (now - last_dt) >= timedelta(hours=hours)


def run_engagement_followup_if_due(cfg: dict, force: bool = False, progress=None) -> dict:
    """Run threshold-based engager follows (plus optional follow-back messages)."""
    settings = engagement_followup_settings(cfg)
    if not force and not engagement_followup_due(cfg):
        return {}
    if not has_any_account(cfg):
        return {}

    results = {}
    for acct in cfg.get("accounts", []):
        if not acct.get("access_token"):
            continue
        name = acct.get("name") or "default"
        try:
            results[name] = engager_followup.run_once(
                cfg, acct, settings, force=force, progress=progress
            )
            r = results[name]
            log(
                f"engager follow-up {name}: {len(r.get('follows', []))} follow(s), "
                f"{len(r.get('messages', []))} message(s), dry_run={settings.get('dry_run', True)}"
            )
        except Exception as e:  # noqa: BLE001
            results[name] = {"action": "error", "error": str(e), "follows": [], "unfollows": [], "messages": []}
            log(f"engager follow-up failed for {name}: {e}")

    settings["last_run"] = datetime.now().strftime(TIME_FMT_SEC)
    save_config(cfg)
    return results


# --------------------------------------------------------------------------- #
# v6.2 Network Coordinator: independent heartbeat + central module controls
# --------------------------------------------------------------------------- #
def network_heartbeat(cfg: dict, queue: list | None = None, force: bool = False) -> dict:
    """Report this worker to the coordinator and apply safe remote controls.

    Unlike v6.1, the heartbeat is independent of Auto Retruth, so a client can
    remain centrally manageable even when Auto Retruth is disabled.
    """
    import coordinator_client

    if not coordinator_client.is_enabled(cfg):
        return {"ok": False, "disabled": True}
    account_name = coordinator_client.resolve_account_name(cfg)
    if not account_name:
        return {"ok": False, "error": "Choose a Coordinator account in the Network tab."}

    queue_snapshot = []
    for item in (queue or []):
        if not isinstance(item, dict) or item.get("status") != "pending":
            continue
        if str(item.get("account") or "") != account_name:
            continue
        queue_snapshot.append({
            "id": item.get("id"),
            "type": item.get("type"),
            "at": item.get("at"),
            "story_id": item.get("auto_source_status_id") or item.get("status_id"),
            "title": item.get("auto_source_title"),
            "priority_score": item.get("ai_priority_score"),
            "network_assignment_id": item.get("network_assignment_id"),
        })

    observed_modules = {
        "ai_daily_posts": dict(ai_daily_posts_settings(cfg)),
        "rss_autopost": dict(rss_autopost_settings(cfg)),
    }
    result = coordinator_client.heartbeat(
        cfg,
        account_name,
        auto_retruth_settings(cfg),
        observed_modules=observed_modules,
        queue_snapshot=queue_snapshot,
        force=force,
    )
    if result.get("ok") and bool(coordinator_client.settings_with_defaults(cfg).get("pull_server_overrides", True)):
        auto_applied = coordinator_client.apply_remote_overrides(auto_retruth_settings(cfg), result)
        module_applied = coordinator_client.apply_module_overrides(cfg, result)
        if auto_applied or module_applied:
            save_config(cfg)
    else:
        # heartbeat() updates last error/server state inside cfg even on failure.
        save_config(cfg)
    return result


# --------------------------------------------------------------------------- #
# RSS auto-post: publish new website articles to Truth Social
# --------------------------------------------------------------------------- #
def rss_autopost_settings(cfg: dict) -> dict:
    """Return the rss_autopost settings block, ensuring it exists."""
    rss = cfg.setdefault("rss_autopost", {})
    if not isinstance(rss, dict):
        rss = {}
        cfg["rss_autopost"] = rss
    rss.setdefault("enabled", False)
    rss.setdefault("dry_run", True)
    rss.setdefault("feed_url", "https://thetruedefender.news/rss")
    rss.setdefault("check_interval_minutes", 5)
    rss.setdefault("last_run", None)
    return rss


def rss_autopost_due(cfg: dict, now: datetime = None) -> bool:
    s = rss_autopost_settings(cfg)
    if not s.get("enabled", False):
        return False
    last = s.get("last_run")
    if not last:
        return True
    try:
        last_dt = parse_dt(last)
    except ValueError:
        return True
    now = now or datetime.now()
    minutes = max(1, int(s.get("check_interval_minutes", 5) or 5))
    return (now - last_dt) >= timedelta(minutes=minutes)


def run_rss_autopost_if_due(cfg: dict, force: bool = False, progress=None) -> dict:
    """Post new website RSS articles to Truth Social when the check is due."""
    s = rss_autopost_settings(cfg)
    if not force and not rss_autopost_due(cfg):
        return {}
    if not has_any_account(cfg):
        return {}

    import rss_autopost  # lazy import avoids a circular import at module load

    try:
        result = rss_autopost.run_once(cfg, s, force=force, progress=progress)
        log(
            f"rss autopost: {len(result.get('posted', []))} posted, "
            f"seeded={result.get('seeded', 0)}, action={result.get('action')}, "
            f"dry_run={s.get('dry_run', True)}"
        )
    except Exception as e:  # noqa: BLE001
        result = {"action": "error", "error": str(e), "posted": []}
        log(f"rss autopost failed: {e}")

    s["last_run"] = datetime.now().strftime(TIME_FMT_SEC)
    save_config(cfg)
    return result


def rss_posts_db() -> list:
    """The append-only log of articles posted to Truth (Truth id + date + link)."""
    import rss_autopost
    return rss_autopost.load_posts_db()


# --------------------------------------------------------------------------- #
# v6.1 AI Daily Posts: scheduled AI-written posts from today's website news
# --------------------------------------------------------------------------- #
def ai_daily_posts_settings(cfg: dict) -> dict:
    block = cfg.setdefault("ai_daily_posts", {})
    if not isinstance(block, dict):
        block = {}
        cfg["ai_daily_posts"] = block
    import ai_daily_posts
    return ai_daily_posts.settings_with_defaults(block)


def ai_daily_posts_due(cfg: dict, now: datetime = None) -> bool:
    import ai_daily_posts
    return ai_daily_posts.due(ai_daily_posts_settings(cfg), now=now)


def run_ai_daily_posts_if_due(cfg: dict, force: bool = False, now: datetime = None) -> dict:
    """Generate/publish at most one AI daily-news post for the current slot.

    `force=True` is a manual one-off and does not consume the next scheduled
    slot. Automatic runs persist the slot marker in config.json so a temporary
    RSS/OpenAI/Truth failure cannot retry every worker tick.
    """
    import ai_daily_posts
    settings = ai_daily_posts_settings(cfg)
    if not force and not ai_daily_posts.due(settings, now=now):
        return {}
    result = ai_daily_posts.run_once(cfg, settings, force=force, now=now)
    save_config(cfg)
    action = str(result.get("action") or "")
    if action in {"posted", "dry_run"}:
        log(
            f"AI Daily Posts {action}: account={result.get('account')} "
            f"slot={result.get('slot')} article={result.get('article')} "
            f"status_id={result.get('status_id') or '-'}"
        )
    elif action in {"error", "skipped"}:
        log(f"AI Daily Posts {action}: slot={result.get('slot')} {result.get('error') or result.get('reason') or ''}")
    return result


def ai_daily_posts_history(account_name: str | None = None) -> list:
    import ai_daily_posts
    return ai_daily_posts.history_records(account_name)


# --------------------------------------------------------------------------- #
# Auto-retruth: watch an official/source account and schedule its new posts
# --------------------------------------------------------------------------- #
def auto_retruth_settings(cfg: dict) -> dict:
    """Return the auto_retruth settings block, ensuring all defaults exist."""
    auto_rt = cfg.setdefault("auto_retruth", {})
    if not isinstance(auto_rt, dict):
        auto_rt = {}
        cfg["auto_retruth"] = auto_rt
    auto_rt.setdefault("enabled", False)
    auto_rt.setdefault("dry_run", True)
    auto_rt.setdefault("source_account", "")
    auto_rt.setdefault("target_account", "")
    auto_rt.setdefault("website_filter", "thetruedefender.news")
    auto_rt.setdefault("category_filter", "")
    auto_rt.setdefault("source_order", "newest")
    auto_rt.setdefault("category_feed_url", "")
    auto_rt.setdefault("check_interval_minutes", 5)
    auto_rt.setdefault("max_source_posts", 40)
    auto_rt.setdefault("max_new_per_run", 10)
    auto_rt.setdefault("first_retruth_delay_minutes", 10)
    auto_rt.setdefault("bulk_start_spacing_minutes", 20)  # v4.8 global minimum Auto Retruth gap
    auto_rt.setdefault("max_ranked_queue_posts", 10)
    auto_rt.setdefault("replace_lowest_when_full", True)
    auto_rt.setdefault("ranked_story_max_age_hours", 24)
    auto_rt.setdefault("last_auto_retruth_at", None)
    auto_rt.setdefault("repeat_every_minutes", 15)
    auto_rt.setdefault("remove_after_minutes", 10)
    auto_rt.setdefault("jitter_seconds", 30)
    auto_rt.setdefault("cycle_hours", 10)
    auto_rt.setdefault("schedule_existing_on_first_scan", False)
    auto_rt.setdefault("ai_priority_enabled", False)
    auto_rt.setdefault("ai_priority_model", "gpt-5-nano")
    auto_rt.setdefault("ai_auto_reshuffle", True)
    auto_rt.setdefault("ai_breaking_asap", True)
    auto_rt.setdefault("ai_asap_delay_minutes", 1)
    auto_rt.setdefault("ai_breaking_threshold", 90)
    auto_rt.setdefault("ai_queue_window_hours", 12)
    auto_rt.setdefault("ai_max_calls_per_scan", 20)
    auto_rt.setdefault("priority_trump", True)
    auto_rt.setdefault("trump_min_score", 82)
    auto_rt.setdefault("priority_breaking_politics", True)
    auto_rt.setdefault("politics_breaking_min_score", 92)
    auto_rt.setdefault("sports_normal_max_score", 35)
    auto_rt.setdefault("ai_priority_instructions", "")
    auto_rt.setdefault("last_run", None)
    return auto_rt


def auto_retruth_due(cfg: dict, now: datetime = None) -> bool:
    s = auto_retruth_settings(cfg)
    if not s.get("enabled", False):
        return False
    last = s.get("last_run")
    if not last:
        return True
    try:
        last_dt = parse_dt(last)
    except ValueError:
        return True
    now = now or datetime.now()
    minutes = max(1, int(s.get("check_interval_minutes", 5) or 5))
    return (now - last_dt) >= timedelta(minutes=minutes)


def run_auto_retruth_if_due(
    cfg: dict, queue: list, force: bool = False, progress=None
) -> dict:
    """Discover source posts and append recurring-retruth tasks when due."""
    s = auto_retruth_settings(cfg)
    if not force and not auto_retruth_due(cfg):
        return {}
    if not has_any_account(cfg):
        return {}

    import auto_retruth  # lazy import keeps startup simple and avoids cycles

    before = len(queue)
    try:
        result = auto_retruth.run_once(
            cfg, queue, s, force=force, progress=progress
        )
        scheduled = len(result.get("scheduled", []))
        log(
            f"auto retruth: source={result.get('source_account')}, "
            f"target={result.get('target_account')}, scheduled={scheduled}, "
            f"seeded={result.get('seeded', 0)}, action={result.get('action')}, "
            f"dry_run={s.get('dry_run', True)}"
        )
    except Exception as e:  # noqa: BLE001
        result = {"action": "error", "error": str(e), "scheduled": []}
        log(f"auto retruth failed: {e}")

    s["last_run"] = datetime.now().strftime(TIME_FMT_SEC)
    save_config(cfg)
    # v4.8: ranking/reshuffling can change task times/statuses even when the
    # queue length is unchanged, so persist every non-dry-run scan.
    if not bool(s.get("dry_run", True)):
        save_queue(queue)
    elif len(queue) != before:
        save_queue(queue)
    return result


# --------------------------------------------------------------------------- #
# Followers / following manager
# --------------------------------------------------------------------------- #
def follower_manager_settings(cfg: dict) -> dict:
    """Return follower-manager settings, adding safe defaults when needed."""
    fm = cfg.setdefault("follower_manager", {})
    if not isinstance(fm, dict):
        fm = {}
        cfg["follower_manager"] = fm
    fm.setdefault("enabled", False)
    fm.setdefault("dry_run", True)
    fm.setdefault("account", "")
    fm.setdefault("check_interval_hours", 12)
    fm.setdefault("grace_days", 3)
    fm.setdefault("max_unfollows_per_run", 20)
    fm.setdefault("unfollow_delay_min_seconds", 15)
    fm.setdefault("unfollow_delay_max_seconds", 45)
    fm.setdefault("protect_verified", True)
    fm.setdefault("excluded_accounts", [])
    fm.setdefault("max_following_scan", 50000)
    fm.setdefault("last_run", None)
    return fm


def follower_manager_due(cfg: dict, now: datetime = None) -> bool:
    s = follower_manager_settings(cfg)
    if not s.get("enabled", False):
        return False
    if not str(s.get("account") or "").strip():
        return False
    last = s.get("last_run")
    if not last:
        return True
    try:
        last_dt = parse_dt(last)
    except ValueError:
        return True
    now = now or datetime.now()
    hours = max(1, int(s.get("check_interval_hours", 12) or 12))
    return (now - last_dt) >= timedelta(hours=hours)


def run_follower_manager_scan(
    cfg: dict, account_name: str = None, *, auto_cleanup: bool = False, progress=None
) -> dict:
    """Scan who follows back for one configured account.

    ``auto_cleanup=False`` is a read-only comparison scan.  ``auto_cleanup=True``
    applies the saved dry-run/live cleanup rules.
    """
    s = follower_manager_settings(cfg)
    chosen = (account_name or s.get("account") or "").strip()
    account = get_account(cfg, chosen if chosen else None)
    if not account:
        return {"action": "error", "error": f"Configured account not found: {chosen or '(none)'}", "rows": []}

    import follower_manager

    try:
        result = follower_manager.run_once(
            account, s, auto_cleanup=auto_cleanup, progress=progress
        )
        stats = result.get("stats") or {}
        log(
            f"follower manager {account.get('name')}: action={result.get('action')}, "
            f"following={stats.get('following', 0)}, mutual={stats.get('mutual', 0)}, "
            f"not_back={stats.get('not_following_back', 0)}, "
            f"unfollowed={len(result.get('unfollowed', []))}, "
            f"dry_run={s.get('dry_run', True)}"
        )
        return result
    except Exception as e:  # noqa: BLE001
        log(f"follower manager failed for {account.get('name')}: {e}")
        return {"action": "error", "error": str(e), "rows": [], "unfollowed": [], "would_unfollow": []}


def run_follower_manager_if_due(cfg: dict, force: bool = False, progress=None) -> dict:
    """Run the opt-in automatic non-follower cleanup when its interval is due."""
    s = follower_manager_settings(cfg)
    if not force and not follower_manager_due(cfg):
        return {}
    if not has_any_account(cfg):
        return {}
    result = run_follower_manager_scan(
        cfg, str(s.get("account") or ""), auto_cleanup=True, progress=progress
    )
    s["last_run"] = datetime.now().strftime(TIME_FMT_SEC)
    save_config(cfg)
    return result


# --------------------------------------------------------------------------- #
# Truth Social API (Mastodon-compatible)
# --------------------------------------------------------------------------- #
def _base(cfg: dict) -> str:
    return cfg.get("base_url", "https://truthsocial.com")


def api_headers(cfg: dict) -> dict:
    return {
        "Authorization": f"Bearer {cfg.get('access_token','')}",
        "Content-Type": "application/json",
        "User-Agent": "personal-scheduler/1.0",
    }


def auth_headers(cfg: dict) -> dict:
    """Auth only, no Content-Type (for multipart uploads)."""
    return {
        "Authorization": f"Bearer {cfg.get('access_token','')}",
        "User-Agent": "personal-scheduler/1.0",
    }


def verify_token(cfg: dict) -> dict:
    r = requests.get(f"{_base(cfg)}/api/v1/accounts/verify_credentials",
                     headers=api_headers(cfg), timeout=30)
    r.raise_for_status()
    return r.json()


def upload_media(cfg: dict, path: str) -> str:
    ai_provider.require_authorization(cfg, "publish")
    """Upload one image/video, return its media id (waits for processing)."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Image not found: {path}")
    with p.open("rb") as f:
        r = requests.post(f"{_base(cfg)}/api/v2/media", headers=auth_headers(cfg),
                          files={"file": (p.name, f)}, timeout=120)
    if r.status_code not in (200, 202):
        r.raise_for_status()
    data = r.json()
    media_id = data["id"]
    if data.get("url") is None:  # 202 = still processing
        for _ in range(30):
            time.sleep(2)
            rr = requests.get(f"{_base(cfg)}/api/v1/media/{media_id}",
                              headers=auth_headers(cfg), timeout=30)
            if rr.status_code == 200 and rr.json().get("url"):
                break
    return media_id


def publish_post(cfg: dict, text: str, image_paths=None) -> dict:
    ai_provider.require_authorization(cfg, "publish")
    payload = {"status": text}
    media_ids = [upload_media(cfg, p) for p in (image_paths or [])]
    if media_ids:
        payload["media_ids"] = media_ids
    r = requests.post(f"{_base(cfg)}/api/v1/statuses",
                      headers=api_headers(cfg), json=payload, timeout=60)
    r.raise_for_status()
    return r.json()


def publish_retruth(cfg: dict, status_id: str) -> dict:
    ai_provider.require_authorization(cfg, "retruth")
    r = requests.post(f"{_base(cfg)}/api/v1/statuses/{status_id}/reblog",
                      headers=api_headers(cfg), timeout=30)
    r.raise_for_status()
    return r.json()


def publish_unretruth(cfg: dict, status_id: str) -> dict:
    ai_provider.require_authorization(cfg, "retruth")
    """Undo a retruth (remove your boost of a post)."""
    r = requests.post(f"{_base(cfg)}/api/v1/statuses/{status_id}/unreblog",
                      headers=api_headers(cfg), timeout=30)
    r.raise_for_status()
    return r.json()


def _recurring_end(item: dict):
    """Return the configured recurring end time, or None when it is absent/invalid."""
    end = item.get("end")
    if not end:
        return None
    try:
        return parse_dt(end)
    except ValueError:
        return None


def _auto_retruth_effective_end(item: dict):
    """Return the absolute expiry for a v4.9 ranked Auto Retruth story.

    The shorter ``end`` field is the story's original cycle boundary. In ranked
    mode it is intentionally soft: a high-score story can remain eligible until
    ``auto_ranked_expire_at`` so a newer low-score story cannot survive simply
    because the stronger story is older.
    """
    if item.get("auto_retruth") and item.get("auto_ranked_queue_mode"):
        value = item.get("auto_ranked_expire_at")
        if value:
            try:
                return parse_dt(str(value))
            except ValueError:
                pass
    return _recurring_end(item)


def _migrate_auto_retruth_rank_fields(cfg: dict, queue: list) -> bool:
    """Add v4.9 ranked-expiry fields and repair v4.8 cutoff casualties.

    v4.8 overloaded ``done``: a story could become done simply because its
    original 10-hour cycle ended, even while a lower-score newer story remained
    pending. v4.9 revives only those old cutoff-completed Auto Retruth stories
    that are still inside the absolute ranked-story age. Stories explicitly
    replaced/trimmed for low rank remain out.
    """
    settings = auto_retruth_settings(cfg)
    if not (settings.get("ai_priority_enabled") and settings.get("ai_auto_reshuffle", True)):
        return False
    cycle_hours = max(1, int(settings.get("cycle_hours", 10) or 10))
    ranked_hours = max(cycle_hours, int(settings.get("ranked_story_max_age_hours", 24) or 24))
    now = datetime.now()
    changed = False
    for item in queue:
        if not isinstance(item, dict) or not item.get("auto_retruth"):
            continue

        try:
            created = parse_dt(str(item.get("auto_source_created_at") or ""))
        except Exception:
            created = None
        if created is None:
            continue

        hard_expire = created + timedelta(hours=ranked_hours)
        if not item.get("auto_ranked_queue_mode"):
            item["auto_ranked_queue_mode"] = True
            changed = True
        if not item.get("auto_original_cycle_end") and item.get("end"):
            item["auto_original_cycle_end"] = item.get("end")
            changed = True
        if not item.get("auto_ranked_expire_at"):
            item["auto_ranked_expire_at"] = hard_expire.strftime(TIME_FMT_SEC)
            changed = True
        else:
            try:
                hard_expire = parse_dt(str(item.get("auto_ranked_expire_at")))
            except Exception:
                item["auto_ranked_expire_at"] = hard_expire.strftime(TIME_FMT_SEC)
                changed = True

        if hard_expire <= now:
            continue

        status = item.get("status")
        reason = str(item.get("ai_ranked_out_reason") or "").lower()
        # Revive only v4.8's cycle/cutoff victims. Do not revive stories that
        # were genuinely displaced because they had a lower rank.
        capacity_drop = (
            "replaced by higher-ranked" in reason
            or "trimmed to" in reason
            or "lower score than retained" in reason
        )
        cutoff_drop = "cutoff" in reason or "no global anti-spam slot" in reason
        plain_cycle_done = status == "done" and not item.get("ai_ranked_out")
        if status == "done" and not capacity_drop and (plain_cycle_done or cutoff_drop):
            item["status"] = "pending"
            if cutoff_drop:
                item["ai_ranked_out"] = False
                item.pop("ai_ranked_out_at", None)
                item.pop("ai_ranked_out_by_status_id", None)
            item["v49_revived_from_cycle_cutoff"] = True
            item["v49_revived_at"] = now.strftime(TIME_FMT_SEC)
            # The upcoming ranked rebalance will assign the exact legal slot.
            try:
                at = parse_dt(str(item.get("at") or ""))
            except Exception:
                at = now
            if at < now:
                item["at"] = now.strftime(TIME_FMT_SEC)
            changed = True
    return changed


def _schedule_next_recurring(item: dict, now: datetime, action_label: str) -> None:
    """Schedule the next recurring action, skipping missed interval slots."""
    # Never allow 0 or a negative interval: that would cause an infinite loop.
    interval_min = max(1, int(item.get("interval_min", 60)))
    interval = timedelta(minutes=interval_min)

    base = parse_dt(item["at"])
    # Strip previous jitter back to the minute grid before advancing.
    base = base.replace(second=0, microsecond=0)
    nxt = base + interval
    while nxt <= now:
        nxt += interval

    jitter = max(0, int(item.get("jitter_sec", 0) or 0))
    if jitter:
        nxt += timedelta(seconds=random.randint(0, jitter))

    item["at"] = nxt.strftime(TIME_FMT_SEC)
    end_dt = _auto_retruth_effective_end(item) if item.get("auto_retruth") else _recurring_end(item)
    if end_dt and nxt > end_dt:
        item["status"] = "expired" if item.get("auto_retruth") else "done"
        if item.get("auto_retruth"):
            item["ai_ranked_out_reason"] = "Absolute ranked-story age reached; no later legal retruth slot remains"
        log(f"Recurring {item['id']} {action_label} finished after "
            f"{item.get('count_done', 0)} runs.")
    else:
        item["status"] = "pending"


def _fire_recurring(cfg: dict, item: dict, now: datetime) -> None:
    """Post the next rotating message, then schedule the next occurrence."""
    end_dt = _recurring_end(item)
    if end_dt and now > end_dt:
        item["status"] = "done"
        log(f"Recurring {item['id']} was not posted because its end time passed.")
        return

    messages = item.get("messages") or []
    if not messages:
        item["status"] = "error"
        item["error"] = "recurring item has no messages"
        return

    idx = item.get("next_index", 0) % len(messages)
    res = publish_post(cfg, messages[idx], item.get("images"))
    item["next_index"] = (idx + 1) % len(messages)
    item["count_done"] = item.get("count_done", 0) + 1
    item["last_posted_at"] = now.strftime(TIME_FMT_SEC)
    item["last_remote_id"] = res.get("id")
    log(f"Recurring {item['id']} posted #{item['count_done']} "
        f"(msg {idx + 1}/{len(messages)}) -> {res.get('id')}")

    if not item.get("loop", True) and item["count_done"] >= len(messages):
        item["status"] = "done"
        log(f"Recurring {item['id']} finished (posted all {len(messages)} once, no repeat).")
        return

    _schedule_next_recurring(item, now, "posting")


def _fire_recurring_retruth(cfg: dict, item: dict, now: datetime, queue: list) -> None:
    """Retruth the same status repeatedly until the configured end time.

    When auto_unretruth_after_min is set, a one-time un-retruth task is added
    after every successful retruth. This lets a later recurring retruth create
    a fresh boost instead of repeatedly boosting an already-boosted status.
    """
    end_dt = _auto_retruth_effective_end(item)
    if end_dt and now > end_dt:
        item["status"] = "expired" if item.get("auto_retruth") else "done"
        if item.get("auto_retruth"):
            item["ai_ranked_out_reason"] = "Absolute ranked-story age reached"
        log(f"Recurring retruth {item['id']} stopped because its end time passed.")
        return

    status_id = str(item.get("status_id", "")).strip()
    if not status_id:
        item["status"] = "error"
        item["error"] = "recurring retruth item has no status_id"
        return

    auto_minutes = int(item.get("auto_unretruth_after_min", 0) or 0)

    # Hard cutoff: never start a new retruth if its paired un-retruth would
    # happen after the configured end time. This guarantees an old source post
    # is not left boosted beyond its active window (for example, 10 hours).
    if end_dt and auto_minutes > 0 and now + timedelta(minutes=auto_minutes) > end_dt:
        item["status"] = "expired" if item.get("auto_retruth") else "done"
        if item.get("auto_retruth"):
            item["ai_ranked_out_reason"] = "Absolute ranked-story age leaves no room for safe un-retruth cleanup"
        log(
            f"Recurring retruth {item['id']} finished at hard cutoff; "
            f"skipped a retruth that would stay active past {end_dt.strftime(TIME_FMT_SEC) if end_dt else item.get('end')}."
        )
        return

    res = publish_retruth(cfg, status_id)
    item["count_done"] = item.get("count_done", 0) + 1
    item["last_retruthed_at"] = now.strftime(TIME_FMT_SEC)
    if isinstance(res, dict):
        item["last_remote_id"] = res.get("id")

    if auto_minutes > 0:
        un_at = now + timedelta(minutes=auto_minutes)
        paired = {
            "id": uuid.uuid4().hex[:8],
            "type": "unretruth",
            "status_id": status_id,
            "account": item.get("account"),
            "at": un_at.strftime(TIME_FMT_SEC),
            "status": "pending",
            "parent_id": item.get("id"),
            "network_managed": bool(item.get("network_managed", False)),
            "network_assignment_id": item.get("network_assignment_id", ""),
            "network_story_id": item.get("auto_source_status_id") or status_id,
        }
        queue.append(paired)
        log(
            f"Recurring retruth {item['id']} scheduled paired un-retruth "
            f"{paired['id']} for {paired['at']}"
        )

    log(f"Recurring retruth {item['id']} ran #{item['count_done']} "
        f"for post {status_id}")
    _schedule_next_recurring(item, now, "retruth")


def _fire_recurring_unretruth(cfg: dict, item: dict, now: datetime) -> None:
    """Un-retruth the same status repeatedly until the configured end time."""
    end_dt = _recurring_end(item)
    if end_dt and now > end_dt:
        item["status"] = "done"
        log(f"Recurring unretruth {item['id']} stopped because its end time passed.")
        return

    status_id = str(item.get("status_id", "")).strip()
    if not status_id:
        item["status"] = "error"
        item["error"] = "recurring unretruth item has no status_id"
        return

    res = publish_unretruth(cfg, status_id)
    item["count_done"] = item.get("count_done", 0) + 1
    item["last_unretruthed_at"] = now.strftime(TIME_FMT_SEC)
    if isinstance(res, dict):
        item["last_remote_id"] = res.get("id")

    log(f"Recurring unretruth {item['id']} ran #{item['count_done']} "
        f"for post {status_id}")
    _schedule_next_recurring(item, now, "unretruth")


def _fire_ai_auto_comment(full_cfg: dict, account: dict, item: dict, now: datetime) -> None:
    """Run one AI-comment batch, then pause before starting another batch.

    ``comments_per_batch`` is the number of successful comments requested for
    each batch. Only posts authored by verified accounts are eligible. A skipped
    candidate does not end the batch; the module tries a different eligible post
    until the batch is full or the attempt limit is reached. Batches repeat until
    the configured end time.
    """
    end_dt = _recurring_end(item)
    if end_dt and now > end_dt:
        item["status"] = "done"
        log(f"AI comment task {item['id']} stopped because its end time passed.")
        return

    # Backward compatibility: old tasks used max_comments as a total limit.
    # In v3.1 it is interpreted as the requested comments per batch.
    comments_per_batch = max(
        1,
        min(20, int(item.get("comments_per_batch", item.get("max_comments", 5)) or 5)),
    )
    max_attempts = max(
        comments_per_batch,
        min(100, int(item.get("max_attempts_per_batch", comments_per_batch * 5) or comments_per_batch * 5)),
    )

    successful = 0
    attempts = 0
    batch_skips = 0
    last_result = None
    batch_stop_reason = ""

    while successful < comments_per_batch and attempts < max_attempts:
        # Do not begin another comment after the task's end time.
        current = datetime.now()
        if end_dt and current > end_dt:
            break

        attempts += 1
        result = ai_commenter.run_once(account, full_cfg.get("ai") or {}, item, full_cfg=full_cfg)
        last_result = result
        action = result.get("action", "skipped")
        item["last_checked_at"] = current.strftime(TIME_FMT_SEC)
        item["verified_only"] = True
        if result.get("scan_count") is not None:
            item["last_scan_count"] = result.get("scan_count")
        if result.get("scan_limit") is not None:
            item["last_scan_limit"] = result.get("scan_limit")
        if result.get("verified_posts_seen") is not None:
            item["last_verified_posts_seen"] = result.get("verified_posts_seen")
        if result.get("eligible_verified_posts") is not None:
            item["last_eligible_verified_posts"] = result.get("eligible_verified_posts")

        if action in ("commented", "dry_run", "review_required"):
            successful += 1
            item["count_done"] = item.get("count_done", 0) + 1
            item["last_action"] = action
            item["last_target_id"] = result.get("status_id")
            item["last_reply_id"] = result.get("reply_id")
            item["last_post_author"] = result.get("post_author")
            item["last_post_text"] = result.get("post_text")
            item["last_comment"] = result.get("comment")
            item.pop("last_skip_reason", None)
            # v6.0: remember every generated comment centrally, not only the
            # last comment from a batch. This lets the server show each account's
            # real activity history and later reject repeated ideas.
            try:
                import coordinator_client as _coord
                if _coord.is_enabled(full_cfg):
                    _coord.record_action(
                        full_cfg,
                        account_name=str(account.get("name") or item.get("account") or ""),
                        action_type="ai_comment",
                        story_id=str(result.get("status_id") or ""),
                        remote_id=str(result.get("reply_id") or ""),
                        success=(action == "commented"),
                        metadata={
                            "comment": str(result.get("comment") or "")[:1000],
                            "post_author": str(result.get("post_author") or ""),
                            "post_text": str(result.get("post_text") or "")[:1000],
                            "dry_run": action == "dry_run",
                        },
                    )
            except Exception as coord_error:  # noqa: BLE001
                log(f"Network coordinator comment-history error: {coord_error}")
            log(
                f"AI comment task {item['id']} {action} total #{item['count_done']} "
                f"(batch {successful}/{comments_per_batch}) on post "
                f"{result.get('status_id')} by verified @{result.get('post_author')} "
                f"(scanned {result.get('scan_count', '?')}, "
                f"verified seen {result.get('verified_posts_seen', '?')})"
            )
        else:
            batch_skips += 1
            item["skip_count"] = item.get("skip_count", 0) + 1
            item["last_action"] = "skipped"
            item["last_skip_reason"] = result.get("reason", "No suitable post/comment.")
            if result.get("status_id"):
                item["last_target_id"] = result.get("status_id")
                item["last_post_author"] = result.get("post_author")
                item["last_post_text"] = result.get("post_text")
            log(
                f"AI comment task {item['id']} skipped attempt "
                f"{attempts}/{max_attempts}: {item['last_skip_reason']}"
            )

            # No eligible posts means repeating immediately cannot find a new
            # candidate from the same feed snapshot, so finish this batch early.
            if not result.get("status_id") and "No eligible unused posts" in str(result.get("reason", "")):
                batch_stop_reason = (
                    "The scanned feed did not contain more eligible unused posts from verified accounts. "
                    "The next batch will use a new random scan size after the break."
                )
                break

    finished_at = datetime.now()
    item["batch_count"] = item.get("batch_count", 0) + 1
    item["last_batch_at"] = finished_at.strftime(TIME_FMT_SEC)
    item["last_batch_comments"] = successful
    item["last_batch_attempts"] = attempts
    item["last_batch_skips"] = batch_skips
    item["comments_per_batch"] = comments_per_batch
    if batch_stop_reason:
        item["last_batch_stop_reason"] = batch_stop_reason
    else:
        item.pop("last_batch_stop_reason", None)
    item.pop("max_comments", None)

    log(
        f"AI comment task {item['id']} completed batch #{item['batch_count']}: "
        f"{successful}/{comments_per_batch} comments, {batch_skips} skips, "
        f"{attempts} attempts."
    )

    # If the end time passed during the batch, stop now.
    if end_dt and finished_at >= end_dt:
        item["status"] = "done"
        log(f"AI comment task {item['id']} finished at its configured end time.")
        return

    # Pause for the configured interval AFTER the batch finishes, then add a
    # random delay between zero and jitter_sec.
    interval_min = max(1, int(item.get("interval_min", 30) or 30))
    jitter = max(0, int(item.get("jitter_sec", 0) or 0))
    next_at = finished_at + timedelta(minutes=interval_min)
    if jitter:
        next_at += timedelta(seconds=random.randint(0, jitter))

    item["at"] = next_at.strftime(TIME_FMT_SEC)
    if end_dt and next_at > end_dt:
        item["status"] = "done"
        log(
            f"AI comment task {item['id']} finished after {item['batch_count']} batches; "
            "the next batch would start after the configured end time."
        )
    else:
        item["status"] = "pending"


# --------------------------------------------------------------------------- #
# v4.8 Auto Retruth anti-spam runtime guard
# --------------------------------------------------------------------------- #
def _auto_retruth_runtime_rank(item: dict) -> tuple:
    """Lower tuple = stronger priority; mirrors Auto Retruth ranking cheaply."""
    try:
        score = int(item.get("ai_priority_score", 0) or 0)
    except Exception:
        score = 0
    try:
        created = parse_dt(str(item.get("auto_source_created_at") or "")).timestamp()
    except Exception:
        created = 0.0
    return (
        -score,
        -int(bool(item.get("ai_priority_critical"))),
        -int(bool(item.get("ai_priority_breaking"))),
        -int(bool(item.get("ai_priority_trump"))),
        -created,
        str(item.get("id") or ""),
    )


def _stage_due_auto_retruths(cfg: dict, queue: list, now: datetime) -> bool:
    """Never allow multiple due Auto Retruth stories to fire in one pass.

    If several independent recurring cycles have converged, keep the highest
    ranked story at the first legally available slot and push the rest down on
    the configured global grid. This is a final safety net even if a stale queue
    was created by an older scheduler version.
    """
    settings = auto_retruth_settings(cfg)
    gap_min = max(1, int(settings.get("bulk_start_spacing_minutes", 20) or 20))
    gap = timedelta(minutes=gap_min)
    last = None
    try:
        if settings.get("last_auto_retruth_at"):
            last = parse_dt(str(settings.get("last_auto_retruth_at")))
    except Exception:
        last = None
    # Migration from v4.7: recover the latest actual retruth time from existing
    # task state if the new global timestamp has not been written yet.
    if last is None:
        previous = []
        for item in queue:
            if isinstance(item, dict) and item.get("auto_retruth") and item.get("last_retruthed_at"):
                try:
                    previous.append(parse_dt(str(item.get("last_retruthed_at"))))
                except Exception:
                    pass
        if previous:
            last = max(previous)

    by_account = {}
    for item in queue:
        if not isinstance(item, dict):
            continue
        if item.get("status") != "pending" or item.get("type") != "recurring_retruth":
            continue
        if not item.get("auto_retruth"):
            continue
        try:
            due = parse_dt(item.get("at"))
        except Exception:
            continue
        if due > now:
            continue
        by_account.setdefault(str(item.get("account") or ""), []).append(item)

    changed = False
    for _account, due_items in by_account.items():
        due_items.sort(key=_auto_retruth_runtime_rank)
        next_allowed = now
        if last is not None:
            next_allowed = max(next_allowed, last + gap)
        # When the anti-spam window has elapsed, the strongest due story may run
        # now. All other overdue stories are staged one global gap apart.
        for idx, item in enumerate(due_items):
            if idx == 0 and next_allowed <= now:
                continue
            candidate = next_allowed + gap * idx if next_allowed > now else now + gap * idx
            if idx == 0:
                candidate = next_allowed
            old = item.get("at")
            item["at"] = candidate.strftime(TIME_FMT_SEC)
            item["auto_global_gap_deferred"] = True
            item["auto_global_gap_minutes"] = gap_min
            if item["at"] != old:
                changed = True
                log(
                    f"Auto Retruth anti-spam deferred {item.get('id')} to {item['at']} "
                    f"(global gap {gap_min} min)."
                )
    return changed


# --------------------------------------------------------------------------- #
# publish everything that is due; mutates queue items in place
# --------------------------------------------------------------------------- #
def process_due(cfg: dict, queue: list) -> bool:
    """Publish due, pending items. Returns True if anything changed."""
    if not has_any_account(cfg):
        return False
    coord_worker_paused = False
    try:
        import coordinator_client as _coord
        coord_worker_paused = bool(_coord.is_enabled(cfg) and not _coord.worker_allowed(cfg))
        if coord_worker_paused:
            log("Network coordinator: worker paused; new due actions will not fire (cleanup unretruths are still allowed).")
    except Exception as coord_error:  # noqa: BLE001
        log(f"Network coordinator worker-state check error: {coord_error}")
    now = datetime.now()
    migrated = _migrate_auto_retruth_rank_fields(cfg, queue)
    changed = migrated
    # v4.9: rebuild the entire pending ranked timeline BEFORE checking what is
    # due. This includes future tasks, not only overdue ones. Therefore a task
    # due now can never fire six seconds before another already-scheduled task;
    # both are first placed onto the same global 20-minute (or configured) grid.
    settings = auto_retruth_settings(cfg)
    if settings.get("ai_priority_enabled") and settings.get("ai_auto_reshuffle", True):
        try:
            import auto_retruth as auto_retruth_mod
            accounts = {
                str(item.get("account") or "")
                for item in queue
                if isinstance(item, dict)
                and item.get("auto_retruth")
                and item.get("status") == "pending"
            }
            for account_name in accounts:
                if account_name:
                    report = auto_retruth_mod.rebalance_active_queue(cfg, queue, account_name, now, allow_asap=False)
                    if int(report.get("moved", 0) or 0) or int(report.get("trimmed_over_capacity", 0) or 0):
                        changed = True
        except Exception as preflight_rebalance_error:  # noqa: BLE001
            log(f"Auto Retruth v4.9 preflight rebalance error: {preflight_rebalance_error}")
    changed = _stage_due_auto_retruths(cfg, queue, now) or changed
    for item in queue:
        if item.get("status") != "pending":
            continue
        try:
            due = parse_dt(item["at"])
        except (ValueError, KeyError):
            continue
        if due > now:
            continue
        if coord_worker_paused and item.get("type") != "unretruth":
            continue

        acct = get_account(cfg, item.get("account"))
        if not acct or not acct.get("access_token"):
            item["status"] = "error"
            item["error"] = f"no usable account for '{item.get('account')}'"
            log(f"ERROR {item['id']}: {item['error']}")
            changed = True
            continue

        try:
            if item["type"] == "post":
                res = publish_post(acct, item.get("text", ""), item.get("images"))
                item["status"] = "done"
                item["posted_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
                item["remote_id"] = res.get("id")
                try:
                    import coordinator_client as _coord
                    if _coord.is_enabled(cfg):
                        _coord.record_action(cfg, account_name=str(acct.get("name") or item.get("account") or ""),
                                             action_type="post", remote_id=str(item.get("remote_id") or ""),
                                             metadata={"text": str(item.get("text") or "")[:1500]})
                except Exception as coord_error:  # noqa: BLE001
                    log(f"Network coordinator post-history error: {coord_error}")
                log(f"Published post {item['id']} as {acct.get('name')} -> {item.get('remote_id')}")
            elif item["type"] == "retruth":
                res = publish_retruth(acct, item["status_id"])
                item["status"] = "done"
                item["posted_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
                item["remote_id"] = res.get("id")
                try:
                    import coordinator_client as _coord
                    if _coord.is_enabled(cfg):
                        _coord.record_action(cfg, account_name=str(acct.get("name") or item.get("account") or ""),
                                             action_type="retruth", story_id=str(item.get("status_id") or ""),
                                             remote_id=str(item.get("remote_id") or ""))
                except Exception as coord_error:  # noqa: BLE001
                    log(f"Network coordinator retruth-history error: {coord_error}")
                log(f"Published retruth {item['id']} as {acct.get('name')} -> {item.get('remote_id')}")
            elif item["type"] == "unretruth":
                publish_unretruth(acct, item["status_id"])
                item["status"] = "done"
                item["posted_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
                try:
                    import coordinator_client as _coord
                    if _coord.is_enabled(cfg):
                        _coord.record_action(cfg, account_name=str(acct.get("name") or item.get("account") or ""),
                                             action_type="unretruth", story_id=str(item.get("network_story_id") or item.get("status_id") or ""),
                                             assignment_id=str(item.get("network_assignment_id") or ""), success=True)
                except Exception as coord_error:  # noqa: BLE001
                    log(f"Network coordinator unretruth-history error: {coord_error}")
                log(f"Un-retruthed {item['id']} as {acct.get('name')} (post {item['status_id']})")
            elif item["type"] == "recurring_post":
                before_count = int(item.get("count_done", 0) or 0)
                _fire_recurring(acct, item, now)
                if int(item.get("count_done", 0) or 0) > before_count:
                    try:
                        import coordinator_client as _coord
                        if _coord.is_enabled(cfg):
                            _coord.record_action(cfg, account_name=str(acct.get("name") or item.get("account") or ""),
                                                 action_type="recurring_post", remote_id=str(item.get("last_remote_id") or ""),
                                                 metadata={"count_done": item.get("count_done")})
                    except Exception as coord_error:  # noqa: BLE001
                        log(f"Network coordinator recurring-post history error: {coord_error}")
            elif item["type"] == "recurring_retruth":
                # v6.0: network-managed tasks must be authorized immediately
                # before firing. This makes the server's enable/disable control
                # effective even for work already sitting in a local queue.
                if item.get("network_managed"):
                    try:
                        import coordinator_client as _coord
                        auth = _coord.authorize_fire(cfg, item)
                        if not auth.get("ok") and _coord.server_required(cfg):
                            item["at"] = (now + timedelta(minutes=5)).strftime(TIME_FMT_SEC)
                            item["network_last_block_reason"] = f"Coordinator unavailable: {auth.get('error') or 'unknown error'}"
                            log(f"Network coordinator deferred {item.get('id')}: {item['network_last_block_reason']}")
                            changed = True
                            continue
                        if auth.get("ok") and not auth.get("allowed"):
                            defer = None
                            try:
                                if auth.get("defer_until"):
                                    raw = str(auth.get("defer_until")).replace("Z", "+00:00")
                                    dt = datetime.fromisoformat(raw)
                                    if dt.tzinfo is not None:
                                        dt = dt.astimezone().replace(tzinfo=None)
                                    defer = dt
                            except Exception:
                                defer = None
                            item["at"] = (defer or (now + timedelta(minutes=5))).strftime(TIME_FMT_SEC)
                            item["network_last_block_reason"] = str(auth.get("reason") or "Coordinator blocked this action")
                            log(f"Network coordinator blocked/deferred {item.get('id')}: {item['network_last_block_reason']}")
                            changed = True
                            continue
                    except Exception as coord_error:  # noqa: BLE001
                        try:
                            import coordinator_client as _coord
                            if _coord.server_required(cfg):
                                item["at"] = (now + timedelta(minutes=5)).strftime(TIME_FMT_SEC)
                                item["network_last_block_reason"] = str(coord_error)
                                changed = True
                                continue
                        except Exception:
                            pass
                before_count = int(item.get("count_done", 0) or 0)
                _fire_recurring_retruth(acct, item, now, queue)
                after_count = int(item.get("count_done", 0) or 0)
                if after_count > before_count:
                    try:
                        import coordinator_client as _coord
                        if _coord.is_enabled(cfg):
                            _coord.record_action(
                                cfg,
                                account_name=str(item.get("account") or acct.get("name") or ""),
                                action_type="retruth",
                                story_id=str(item.get("auto_source_status_id") or item.get("status_id") or ""),
                                assignment_id=str(item.get("network_assignment_id") or ""),
                                remote_id=str(item.get("last_remote_id") or ""),
                                success=True,
                                metadata={
                                    "source_account": item.get("auto_source_account"),
                                    "article_url": item.get("auto_source_article_url") or item.get("auto_source_url"),
                                    "priority_score": item.get("ai_priority_score"),
                                    "count_done": after_count,
                                },
                            )
                    except Exception as coord_error:  # noqa: BLE001
                        log(f"Network coordinator retruth-history error: {coord_error}")
                if item.get("auto_retruth") and after_count > before_count:
                    auto_settings = auto_retruth_settings(cfg)
                    auto_settings["last_auto_retruth_at"] = now.strftime(TIME_FMT_SEC)
                    save_config(cfg)
                    # Immediately rebuild the visible next-run timeline so repeats
                    # cannot converge later. Import lazily to avoid a module cycle.
                    try:
                        import auto_retruth as auto_retruth_mod
                        auto_retruth_mod.rebalance_active_queue(
                            cfg, queue, str(item.get("account") or ""), now, allow_asap=False
                        )
                    except Exception as rebalance_error:  # noqa: BLE001
                        log(f"Auto Retruth post-fire rebalance error: {rebalance_error}")
            elif item["type"] == "recurring_unretruth":
                before_count = int(item.get("count_done", 0) or 0)
                _fire_recurring_unretruth(acct, item, now)
                if int(item.get("count_done", 0) or 0) > before_count:
                    try:
                        import coordinator_client as _coord
                        if _coord.is_enabled(cfg):
                            _coord.record_action(cfg, account_name=str(acct.get("name") or item.get("account") or ""),
                                                 action_type="unretruth", story_id=str(item.get("status_id") or ""), success=True)
                    except Exception as coord_error:  # noqa: BLE001
                        log(f"Network coordinator recurring-unretruth history error: {coord_error}")
            elif item["type"] == "ai_auto_comment":
                _fire_ai_auto_comment(cfg, acct, item, now)
            else:
                item["status"] = "error"
                item["error"] = f"unknown type {item.get('type')}"
                changed = True
                continue
        except requests.HTTPError as e:
            item["status"] = "error"
            item["error"] = f"{e.response.status_code}: {e.response.text[:200]}"
            log(f"ERROR {item['id']}: {item['error']}")
        except Exception as e:  # noqa: BLE001
            item["status"] = "error"
            item["error"] = str(e)
            log(f"ERROR {item['id']}: {e}")
        changed = True
    return changed