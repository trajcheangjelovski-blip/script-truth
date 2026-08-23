#!/usr/bin/env python3
"""Conservative follow + follow-back message workflow for engaged users.

Targets come only from ``engagement_stats.json``. The module follows accounts
whose cached reaction total meets the configured threshold. It records follows
locally, checks relationships later, and sends at most one AI-generated private
mention after the target follows back.

Dry-run mode never follows or messages and does not mark previewed actions as
completed. Daily and per-run limits are enforced independently for follows and
messages. Live follows can be spaced by a random delay. Follow-only mode records
that messaging was disabled when the follow occurred, so those people are never
automatically messaged later. After a configurable number of days, accounts that
never followed back can be unfollowed and permanently added to a do-not-refollow
registry. Exclusion rules are applied before follow, message, and cleanup actions.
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

import engagement

BASE_DIR = Path(__file__).resolve().parent
HISTORY_FILE = BASE_DIR / "engager_followup_history.json"
LOCK_PREFIX = "engager_followup"
USER_AGENT = "personal-scheduler-engager-followup/1.0"

DEFAULT_MESSAGE_INSTRUCTIONS = """Write one friendly private message to a person who engaged with my posts and later followed me back.

Rules:
- Thank them naturally for connecting or engaging.
- Follow my requested tone and instructions.
- Use simple, conversational American English.
- Keep it to one or two short sentences.
- Do not make up personal facts or claim that I personally reviewed their profile.
- Do not mention automation, AI, engagement scores, thresholds, tracking, or software.
- Do not include links, hashtags, sales language, political fundraising, or requests for money.
- Do not pressure them to reply, share, buy, donate, or take an action.
- Return only the message text, without the @username; the program adds it.
"""


def _base(account: dict) -> str:
    return str(account.get("base_url") or "https://truthsocial.com").rstrip("/")


def _headers(account: dict, json_content: bool = False) -> dict[str, str]:
    out = {
        "Authorization": f"Bearer {account.get('access_token', '')}",
        "User-Agent": USER_AGENT,
    }
    if json_content:
        out["Content-Type"] = "application/json"
    return out


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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


def _stamp(now: datetime | None = None) -> str:
    return (now or _utc_now()).astimezone(timezone.utc).isoformat()


def _empty_history() -> dict:
    return {"version": 2, "accounts": {}}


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
    HISTORY_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _account_history(history: dict, name: str) -> dict:
    accounts = history.setdefault("accounts", {})
    row = accounts.setdefault(
        name, {"targets": {}, "never_refollow": {}, "events": [], "last_run": None}
    )
    row.setdefault("targets", {})
    row.setdefault("never_refollow", {})
    row.setdefault("events", [])
    row.setdefault("last_run", None)
    return row


def _event_count_today(account_history: dict, kind: str, now: datetime) -> int:
    local_day = now.astimezone().date()
    count = 0
    for event in account_history.get("events") or []:
        if event.get("kind") != kind or event.get("dry_run"):
            continue
        dt = _parse_time(event.get("at"))
        if dt and dt.astimezone().date() == local_day:
            count += 1
    return count


def _record_event(account_history: dict, kind: str, target: dict, now: datetime, **extra: Any) -> None:
    event = {
        "kind": kind,
        "at": _stamp(now),
        "account_id": str(target.get("id") or target.get("account_id") or ""),
        "acct": str(target.get("acct") or ""),
    }
    event.update(extra)
    account_history.setdefault("events", []).append(event)
    # Keep the audit file bounded while retaining a useful history.
    account_history["events"] = account_history["events"][-3000:]


def _lock_path(account_name: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(account_name or "default"))[:80]
    return BASE_DIR / f"{LOCK_PREFIX}_{safe}.lock"


def _lock_owner_is_running(path: Path) -> bool | None:
    try:
        match = re.search(r"^pid=(\d+)$", path.read_text(encoding="utf-8"), flags=re.M)
        if not match:
            return None
        pid = int(match.group(1))
        if pid <= 0:
            return None
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return None


def _acquire_cycle_lock(account_name: str, stale_seconds: int) -> tuple[int, Path] | None:
    """Acquire a small cross-process lock using atomic file creation."""
    path = _lock_path(account_name)
    try:
        if path.exists():
            owner_running = _lock_owner_is_running(path)
            age = _utc_now().timestamp() - path.stat().st_mtime
            if owner_running is False or age > stale_seconds:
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


def _release_cycle_lock(handle: tuple[int, Path] | None) -> None:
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


def get_relationships(account: dict, account_ids: list[str]) -> dict[str, dict]:
    """Return relationships keyed by account id, in API-sized batches."""
    unique = [x for x in dict.fromkeys(str(i) for i in account_ids if i)]
    output: dict[str, dict] = {}
    for start in range(0, len(unique), 80):
        batch = unique[start:start + 80]
        params = [("id[]", account_id) for account_id in batch]
        response = requests.get(
            f"{_base(account)}/api/v1/accounts/relationships",
            headers=_headers(account),
            params=params,
            timeout=45,
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list):
            for rel in data:
                if isinstance(rel, dict) and rel.get("id") is not None:
                    output[str(rel["id"])] = rel
    return output


def follow_account(account: dict, account_id: str) -> dict:
    response = requests.post(
        f"{_base(account)}/api/v1/accounts/{account_id}/follow",
        headers=_headers(account),
        data={"reblogs": "true", "notify": "false"},
        timeout=45,
    )
    response.raise_for_status()
    return response.json()


def unfollow_account(account: dict, account_id: str) -> dict:
    """Unfollow an account or cancel a pending follow request."""
    response = requests.post(
        f"{_base(account)}/api/v1/accounts/{account_id}/unfollow",
        headers=_headers(account),
        timeout=45,
    )
    response.raise_for_status()
    return response.json()


def publish_private_mention(account: dict, acct: str, message: str) -> dict:
    handle = str(acct or "").strip().lstrip("@")
    if not handle:
        raise ValueError("Cannot send a private mention without an account handle.")
    body = f"@{handle} {message.strip()}".strip()
    response = requests.post(
        f"{_base(account)}/api/v1/statuses",
        headers=_headers(account, json_content=True),
        json={"status": body, "visibility": "direct"},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def _extract_response_text(data: dict) -> str:
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = content.get("text")
                if isinstance(text, str) and text.strip():
                    return text.strip()
    return ""


def _clean_message(text: str, max_chars: int) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    value = re.sub(r"^(message|reply|dm)\s*:\s*", "", value, flags=re.I).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    # The program adds the mention. Avoid duplicate model-generated handles.
    value = re.sub(r"^@[A-Za-z0-9_.-]+\s+", "", value).strip()
    limit = max(60, min(500, int(max_chars or 280)))
    if len(value) > limit:
        shortened = value[:limit + 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
        value = shortened or value[:limit]
    return value


def generate_message(ai_cfg: dict, settings: dict, target: dict) -> str:
    api_key = str(ai_cfg.get("api_key") or "").strip()
    if not api_key:
        raise ValueError("OpenAI API key is missing. Add it in the AI Settings tab.")

    instructions = str(
        settings.get("message_instructions") or DEFAULT_MESSAGE_INSTRUCTIONS
    ).strip()
    user_rules = str(settings.get("user_message_instructions") or "").strip()
    input_text = (
        "Create a private welcome/thank-you message for this connection.\n"
        f"Account handle: @{target.get('acct', '')}\n"
        f"Display name: {target.get('display_name') or '(not provided)'}\n"
        f"Engagement summary: {int(target.get('likes', 0))} likes, "
        f"{int(target.get('comments', 0))} comments, "
        f"{int(target.get('retruths', 0))} retruths.\n"
        f"Maximum length: {int(settings.get('message_max_chars', 280) or 280)} characters.\n"
    )
    if user_rules:
        input_text += f"\nMy additional instructions:\n{user_rules}\n"

    response = requests.post(
        str(ai_cfg.get("api_url") or "https://api.openai.com/v1/responses"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        json={
            "model": str(ai_cfg.get("model") or "gpt-5.6-luna"),
            "instructions": instructions,
            "input": input_text,
            "max_output_tokens": 180,
            "store": False,
        },
        timeout=90,
    )
    response.raise_for_status()
    message = _clean_message(
        _extract_response_text(response.json()),
        int(settings.get("message_max_chars", 280) or 280),
    )
    if not message:
        raise ValueError("The AI returned an empty message.")
    return message


def parse_exclusion_entries(value: Any) -> list[str]:
    """Return normalized exclusion entries from a list or free-form text.

    The UI accepts one entry per line, but commas, semicolons, and spaces are
    also accepted. Entries may be numeric account IDs, usernames, @usernames,
    user@domain handles, or profile URLs.
    """
    if isinstance(value, (list, tuple, set)):
        raw_items = [str(item) for item in value]
    else:
        raw_items = re.split(r"[\s,;]+", str(value or ""))

    output: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        token = str(item or "").strip().lower()
        if not token:
            continue
        if "/" in token and (token.startswith("http://") or token.startswith("https://")):
            token = token.rstrip("/").rsplit("/", 1)[-1]
        token = token.lstrip("@").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        output.append(token)
    return output


def _identity_tokens(source: dict | None) -> set[str]:
    """Build all useful exclusion keys for an account/profile/engagement row."""
    row = source or {}
    tokens: set[str] = set()
    for key in ("id", "account_id", "acct", "username", "name"):
        value = str(row.get(key) or "").strip().lower().lstrip("@")
        if not value:
            continue
        tokens.add(value)
        if key in ("acct", "username", "name") and "@" in value:
            tokens.add(value.split("@", 1)[0])
    return tokens


def _is_excluded(target: dict | None, excluded: set[str]) -> bool:
    return bool(_identity_tokens(target) & excluded)


def _configured_account_exclusions(
    full_cfg: dict,
    current_account: dict,
    current_profile: dict,
    settings: dict,
    note: Callable[[str], None],
) -> set[str]:
    """Resolve explicit exclusions plus the scheduler's configured accounts."""
    excluded = set(parse_exclusion_entries(settings.get("excluded_accounts", [])))
    # A full handle such as user@truthsocial.com should also match a local
    # engagement row whose acct field is simply user.
    excluded.update(token.split("@", 1)[0] for token in list(excluded) if "@" in token)
    excluded.update(_identity_tokens(current_account))
    excluded.update(_identity_tokens(current_profile))

    if not bool(settings.get("exclude_configured_accounts", True)):
        return excluded

    configured = [a for a in (full_cfg.get("accounts") or []) if isinstance(a, dict)]
    for item in configured:
        # Account names are often the actual handles, so add local values first.
        excluded.update(_identity_tokens(item))
        if not item.get("access_token"):
            continue
        same_account = (
            item is current_account
            or (
                str(item.get("access_token") or "") == str(current_account.get("access_token") or "")
                and _base(item) == _base(current_account)
            )
        )
        if same_account:
            excluded.update(_identity_tokens(current_profile))
            continue
        try:
            profile = verify_account(item)
        except Exception as exc:  # one bad secondary token must not stop the cycle
            note(f"Could not resolve configured account {item.get('name') or '(unnamed)'} for exclusion: {exc}")
            continue
        excluded.update(_identity_tokens(profile))
    return excluded


def _settings_with_defaults(settings: dict | None) -> dict:
    s = dict(settings or {})
    s.setdefault("enabled", False)
    s.setdefault("dry_run", True)
    s.setdefault("min_engagement", 1)
    s.setdefault("lookback_days", 30)
    s.setdefault("check_interval_hours", 6)
    s.setdefault("follow_back_wait_hours", 1)
    s.setdefault("max_follows_per_run", 3)
    s.setdefault("max_follows_per_day", 8)
    s.setdefault("follow_delay_min_seconds", 30)
    s.setdefault("follow_delay_max_seconds", 90)
    s.setdefault("send_followback_messages", True)
    s.setdefault("auto_unfollow_nonfollowers", False)
    s.setdefault("unfollow_after_days", 4)
    s.setdefault("max_unfollows_per_run", 20)
    s.setdefault("unfollow_delay_min_seconds", 15)
    s.setdefault("unfollow_delay_max_seconds", 45)
    s.setdefault("max_messages_per_run", 2)
    s.setdefault("max_messages_per_day", 5)
    s.setdefault("message_max_chars", 280)
    s.setdefault("message_instructions", DEFAULT_MESSAGE_INSTRUCTIONS)
    s.setdefault("user_message_instructions", "")
    s.setdefault("exclude_configured_accounts", True)
    s.setdefault("excluded_accounts", [])
    s.setdefault("last_run", None)
    return s


def _run_once_unlocked(
    full_cfg: dict,
    account: dict,
    settings: dict | None = None,
    *,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Run one follow/check/message cycle for a single platform account."""
    s = _settings_with_defaults(settings)
    if not s.get("enabled") and not force:
        return {"action": "disabled", "follows": [], "messages": [], "skips": []}

    fixed_now = now is not None
    now = now or _utc_now()
    dry_run = bool(s.get("dry_run", True))
    message_enabled = bool(s.get("send_followback_messages", True))
    account_name = str(account.get("name") or "default")

    def note(text: str) -> None:
        if progress:
            try:
                progress(text)
            except Exception:
                pass

    cache = engagement.load_cache()
    lookback_days = max(1, min(3650, int(s.get("lookback_days", 30) or 30)))
    start_local = now.astimezone().replace(tzinfo=None) - timedelta(days=lookback_days)
    rows, _totals = engagement.aggregate(cache, account_name, start=start_local, end=None)
    me = verify_account(account)
    own_id = str(me.get("id") or "")
    excluded = _configured_account_exclusions(full_cfg, account, me, s, note)
    threshold = max(1, int(s.get("min_engagement", 5) or 5))
    threshold_rows = [
        row for row in rows
        if int(row.get("total", 0) or 0) >= threshold
        and str(row.get("id") or "")
        and str(row.get("id") or "") != own_id
    ]
    excluded_rows = [row for row in threshold_rows if _is_excluded(row, excluded)]
    candidates = [row for row in threshold_rows if not _is_excluded(row, excluded)]

    history = load_history()
    ah = _account_history(history, account_name)
    targets = ah["targets"]
    never_refollow = ah["never_refollow"]
    disabled_existing_messages = 0

    # Migrate old history safely. If an earlier saved relationship or sent
    # message proves the person followed back, remember that permanently so a
    # later unfollow from them is not mistaken for "never followed back".
    history_migrated = False
    for target in targets.values():
        old_rel = target.get("follow_relationship") or {}
        if not target.get("followed_back_at") and (
            bool(old_rel.get("followed_by")) or target.get("message_sent_at")
        ):
            target["followed_back_at"] = target.get("message_sent_at") or target.get("followed_at") or _stamp(now)
            history_migrated = True
    if history_migrated and not dry_run:
        save_history(history)
    if not message_enabled and not dry_run:
        # Selecting FOLLOW ONLY also closes any still-pending message path from
        # older versions, whose targets did not yet have message_allowed stored.
        for target in targets.values():
            if target.get("message_sent_at") or target.get("state") == "messaged":
                continue
            if bool(target.get("message_allowed", True)):
                target["message_allowed"] = False
                disabled_existing_messages += 1
        if disabled_existing_messages:
            ah["last_run"] = _stamp(now)
            save_history(history)

    auto_unfollow = bool(s.get("auto_unfollow_nonfollowers", True))

    # Old targets need relationship checks when either messaging or automatic
    # non-follower cleanup is enabled. Excluded accounts remain untouched.
    tracked_ids = []
    if message_enabled or auto_unfollow:
        tracked_ids = [
            str(account_id) for account_id, target in targets.items()
            if not _is_excluded({**target, "id": account_id}, excluded)
            and (
                auto_unfollow
                or bool(target.get("message_allowed", True))
            )
        ]
    relation_ids = list(dict.fromkeys(tracked_ids + [str(r["id"]) for r in candidates]))
    note(f"Checking relationships for {len(relation_ids)} non-excluded engager(s)...")
    relationships = get_relationships(account, relation_ids) if relation_ids else {}

    follows_today = _event_count_today(ah, "follow", now)
    messages_today = _event_count_today(ah, "message", now)
    max_follows_run = max(0, min(100, int(s.get("max_follows_per_run", 3) or 0)))
    max_follows_day = max(0, min(1000, int(s.get("max_follows_per_day", 8) or 0)))
    max_messages_run = max(0, min(100, int(s.get("max_messages_per_run", 2) or 0)))
    max_messages_day = max(0, min(1000, int(s.get("max_messages_per_day", 5) or 0)))
    wait_hours = max(0, min(720, int(s.get("follow_back_wait_hours", 1) or 0)))
    unfollow_after_days = max(1, min(3650, int(s.get("unfollow_after_days", 4) or 4)))
    max_unfollows_run = max(0, min(100, int(s.get("max_unfollows_per_run", 20) or 0)))
    delay_min = max(0, min(3600, int(s.get("follow_delay_min_seconds", 30) or 0)))
    delay_max = max(0, min(3600, int(s.get("follow_delay_max_seconds", 90) or 0)))
    if delay_max < delay_min:
        delay_min, delay_max = delay_max, delay_min
    unfollow_delay_min = max(0, min(3600, int(s.get("unfollow_delay_min_seconds", 15) or 0)))
    unfollow_delay_max = max(0, min(3600, int(s.get("unfollow_delay_max_seconds", 45) or 0)))
    if unfollow_delay_max < unfollow_delay_min:
        unfollow_delay_min, unfollow_delay_max = unfollow_delay_max, unfollow_delay_min

    follow_budget = min(max_follows_run, max(0, max_follows_day - follows_today))
    message_budget = (
        min(max_messages_run, max(0, max_messages_day - messages_today))
        if message_enabled else 0
    )

    result = {
        "action": "dry_run" if dry_run else "completed",
        "account": account_name,
        "eligible": len(candidates),
        "excluded_count": len(excluded_rows),
        "excluded": [
            {"account_id": str(row.get("id") or ""), "acct": row.get("acct")}
            for row in excluded_rows
        ],
        "follows": [],
        "unfollows": [],
        "messages": [],
        "skips": [],
        "message_enabled": message_enabled,
        "auto_unfollow": auto_unfollow,
        "unfollow_after_days": unfollow_after_days,
        "unfollow_budget": max_unfollows_run if auto_unfollow else 0,
        "follow_budget": follow_budget,
        "message_budget": message_budget,
        "follows_today_before": follows_today,
        "messages_today_before": messages_today,
        "max_follows_per_run": max_follows_run,
        "max_follows_per_day": max_follows_day,
        "follow_daily_remaining_before": max(0, max_follows_day - follows_today),
        "follow_delay_min_seconds": delay_min,
        "follow_delay_max_seconds": delay_max,
        "unfollow_delay_min_seconds": unfollow_delay_min,
        "unfollow_delay_max_seconds": unfollow_delay_max,
        "never_refollow_count": len(never_refollow),
        "disabled_existing_messages": disabled_existing_messages,
    }

    # 1) Retire accounts that never followed back by the configured deadline.
    # Their target record remains, and an explicit permanent registry prevents a
    # future engagement refresh from making them eligible for another follow.
    if auto_unfollow:
        cleanup_rows = sorted(
            targets.items(),
            key=lambda pair: _parse_time(pair[1].get("followed_at")) or now,
        )
        for account_id, target in cleanup_rows:
            if len(result["unfollows"]) >= max_unfollows_run:
                break
            target_identity = {**target, "id": account_id}
            if _is_excluded(target_identity, excluded):
                continue
            if str(account_id) in never_refollow or target.get("never_refollow"):
                continue
            if target.get("followed_back_at"):
                continue
            followed_at = _parse_time(target.get("followed_at"))
            if not followed_at or now - followed_at < timedelta(days=unfollow_after_days):
                continue
            if str(account_id) not in relationships:
                result["skips"].append({"acct": target.get("acct"), "reason": "relationship unavailable for cleanup"})
                continue
            rel = relationships.get(str(account_id)) or {}
            target["follow_relationship"] = {
                "following": bool(rel.get("following")),
                "requested": bool(rel.get("requested")),
                "followed_by": bool(rel.get("followed_by")),
            }
            if bool(rel.get("followed_by")):
                if not dry_run:
                    target["followed_back_at"] = _stamp(now)
                    save_history(history)
                continue
            if rel.get("blocking") or rel.get("blocked_by"):
                result["skips"].append({"acct": target.get("acct"), "reason": "blocked relationship"})
                continue

            delay_seconds = 0
            if result["unfollows"] and unfollow_delay_max > 0:
                delay_seconds = random.randint(unfollow_delay_min, unfollow_delay_max)
                if not dry_run and delay_seconds > 0:
                    note(
                        f"Waiting {delay_seconds} seconds before removing follow "
                        f"{len(result['unfollows']) + 1} of up to {max_unfollows_run}..."
                    )
                    time.sleep(delay_seconds)

            action = {
                "account_id": str(account_id),
                "acct": target.get("acct"),
                "followed_at": target.get("followed_at"),
                "deadline_days": unfollow_after_days,
                "dry_run": dry_run,
                "delay_before_seconds": delay_seconds,
                "platform_action": "unfollow" if (rel.get("following") or rel.get("requested")) else "already_not_following",
            }
            if not dry_run:
                note(f"Removing follow from @{target.get('acct') or account_id} (no follow-back)...")
                response_rel = {}
                if rel.get("following") or rel.get("requested"):
                    response_rel = unfollow_account(account, str(account_id)) or {}
                action_now = now if fixed_now else _utc_now()
                target["unfollowed_at"] = _stamp(action_now)
                target["state"] = "unfollowed_no_followback"
                target["never_refollow"] = True
                target["message_allowed"] = False
                target["unfollow_reason"] = f"no follow-back within {unfollow_after_days} day(s)"
                target["unfollow_relationship"] = {
                    "following": bool(response_rel.get("following", False)),
                    "requested": bool(response_rel.get("requested", False)),
                    "followed_by": bool(response_rel.get("followed_by", False)),
                }
                never_refollow[str(account_id)] = {
                    "id": str(account_id),
                    "acct": target.get("acct"),
                    "added_at": _stamp(action_now),
                    "reason": target["unfollow_reason"],
                }
                _record_event(
                    ah, "unfollow_no_followback", target, action_now,
                    never_refollow=True, deadline_days=unfollow_after_days,
                )
                ah["last_run"] = _stamp(action_now)
                save_history(history)
            result["unfollows"].append(action)

    # Refresh the "ever followed back" marker for all remaining tracked people.
    if not dry_run:
        relationship_updates = False
        for account_id, target in targets.items():
            if target.get("never_refollow"):
                continue
            rel = relationships.get(str(account_id))
            if not isinstance(rel, dict):
                continue
            target["follow_relationship"] = {
                "following": bool(rel.get("following")),
                "requested": bool(rel.get("requested")),
                "followed_by": bool(rel.get("followed_by")),
            }
            if bool(rel.get("followed_by")) and not target.get("followed_back_at"):
                target["followed_back_at"] = _stamp(now)
                relationship_updates = True
        if relationship_updates:
            save_history(history)

    # 2) Message only accounts followed while messaging was enabled, and only
    # after a confirmed follow-back. One message maximum per target.
    if message_enabled:
        for account_id, target in sorted(
            targets.items(),
            key=lambda pair: int(pair[1].get("engagement_total", 0) or 0),
            reverse=True,
        ):
            if len(result["messages"]) >= message_budget:
                break
            if not bool(target.get("message_allowed", True)):
                continue
            target_identity = {**target, "id": account_id}
            if _is_excluded(target_identity, excluded):
                result["skips"].append({"acct": target.get("acct"), "reason": "excluded account"})
                continue
            if target.get("message_sent_at") or target.get("state") == "messaged":
                continue
            if not target.get("followed_at") or target.get("dry_run_follow"):
                continue
            followed_at = _parse_time(target.get("followed_at"))
            if followed_at and now - followed_at < timedelta(hours=wait_hours):
                continue
            rel = relationships.get(str(account_id)) or {}
            if not bool(rel.get("followed_by")):
                continue
            if rel.get("blocking") or rel.get("blocked_by"):
                result["skips"].append({"acct": target.get("acct"), "reason": "blocked relationship"})
                continue

            note(f"Generating follow-back message for @{target.get('acct', '')}...")
            message = generate_message(full_cfg.get("ai") or {}, s, dict(target))
            action = {
                "account_id": str(account_id),
                "acct": target.get("acct"),
                "message": message,
                "dry_run": dry_run,
            }
            if not dry_run:
                published = publish_private_mention(account, str(target.get("acct") or ""), message)
                action_now = now if fixed_now else _utc_now()
                target["message_sent_at"] = _stamp(action_now)
                target["message_status_id"] = published.get("id") if isinstance(published, dict) else None
                target["message"] = message
                target["state"] = "messaged"
                _record_event(ah, "message", target, action_now, status_id=target.get("message_status_id"))
                ah["last_run"] = _stamp(action_now)
                save_history(history)
            result["messages"].append(action)

    # 3) Follow new high-engagement candidates. Live actions are separated by a
    # random delay after the first follow. Dry run previews the chosen delays but
    # does not sleep or make platform changes.
    sorted_candidates = sorted(
        candidates,
        key=lambda r: (int(r.get("total", 0)), r.get("last") or datetime.min),
        reverse=True,
    )
    for row in sorted_candidates:
        if len(result["follows"]) >= follow_budget:
            break
        account_id = str(row.get("id") or "")
        if not account_id or account_id in targets or account_id in never_refollow:
            continue
        rel = relationships.get(account_id) or {}
        if rel.get("following") or rel.get("requested"):
            result["skips"].append({"acct": row.get("acct"), "reason": "already followed/requested"})
            continue
        if rel.get("blocking") or rel.get("blocked_by"):
            result["skips"].append({"acct": row.get("acct"), "reason": "blocked relationship"})
            continue

        delay_seconds = 0
        if result["follows"] and delay_max > 0:
            delay_seconds = random.randint(delay_min, delay_max)
            if not dry_run and delay_seconds > 0:
                next_number = len(result["follows"]) + 1
                note(
                    f"Waiting {delay_seconds} seconds before follow {next_number} "
                    f"of up to {follow_budget}..."
                )
                time.sleep(delay_seconds)

        action = {
            "account_id": account_id,
            "acct": row.get("acct"),
            "engagement_total": int(row.get("total", 0) or 0),
            "dry_run": dry_run,
            "delay_before_seconds": delay_seconds,
        }
        if not dry_run:
            note(f"Following @{row.get('acct') or account_id}...")
            relation = follow_account(account, account_id)
            action_now = now if fixed_now else _utc_now()
            target = {
                "id": account_id,
                "acct": row.get("acct"),
                "display_name": row.get("display_name", ""),
                "likes": int(row.get("likes", 0) or 0),
                "comments": int(row.get("comments", 0) or 0),
                "retruths": int(row.get("retruths", 0) or 0),
                "engagement_total": int(row.get("total", 0) or 0),
                "followed_at": _stamp(action_now),
                "state": "follow_requested" if relation.get("requested") else "followed",
                "message_allowed": message_enabled,
                "follow_relationship": {
                    "following": bool(relation.get("following")),
                    "requested": bool(relation.get("requested")),
                    "followed_by": bool(relation.get("followed_by")),
                },
                "followed_back_at": _stamp(action_now) if bool(relation.get("followed_by")) else None,
            }
            targets[account_id] = target
            _record_event(ah, "follow", target, action_now, message_allowed=message_enabled)
            ah["last_run"] = _stamp(action_now)
            # Persist after every follow so a later API/rate-limit failure does
            # not lose the actions already completed during a long delayed run.
            save_history(history)
        result["follows"].append(action)

    if not dry_run:
        final_now = now if fixed_now else _utc_now()
        ah["last_run"] = _stamp(final_now)
        save_history(history)
    result["never_refollow_count_after"] = len(never_refollow)
    result["follows_today_after"] = follows_today + (0 if dry_run else len(result["follows"]))
    result["follow_daily_remaining_after"] = max(
        0, max_follows_day - result["follows_today_after"]
    )
    return result

def run_once(
    full_cfg: dict,
    account: dict,
    settings: dict | None = None,
    *,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Run one account cycle, preventing overlapping desktop/runner batches."""
    s = _settings_with_defaults(settings)
    account_name = str(account.get("name") or "default")
    max_follows = max(0, min(100, int(s.get("max_follows_per_run", 3) or 0)))
    max_delay = max(0, min(3600, int(s.get("follow_delay_max_seconds", 90) or 0)))
    max_unfollows = max(0, min(100, int(s.get("max_unfollows_per_run", 20) or 0)))
    max_unfollow_delay = max(0, min(3600, int(s.get("unfollow_delay_max_seconds", 45) or 0)))
    # Keep a legitimate combined cleanup + follow batch from being mistaken for a stale lock.
    estimated_delay = (
        max(0, max_follows - 1) * max_delay
        + max(0, max_unfollows - 1) * max_unfollow_delay
    )
    stale_seconds = max(6 * 3600, estimated_delay + 3600)
    lock = _acquire_cycle_lock(account_name, stale_seconds)
    if lock is None:
        return {
            "action": "busy",
            "account": account_name,
            "follows": [],
            "unfollows": [],
            "messages": [],
            "skips": [{"reason": "another follow-up batch is already running for this account"}],
            "eligible": 0,
            "excluded_count": 0,
            "message_enabled": bool(s.get("send_followback_messages", True)),
        }
    try:
        return _run_once_unlocked(
            full_cfg,
            account,
            s,
            force=force,
            progress=progress,
            now=now,
        )
    finally:
        _release_cycle_lock(lock)

