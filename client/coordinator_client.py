#!/usr/bin/env python3
"""Client for the Truth Scheduler v6.2 Network Coordinator.

The coordinator is optional. When enabled it gives all scheduler PCs a shared
memory for account settings, story assignments, cooldowns and action history.
Network-managed Auto Retruth actions can be configured fail-closed so a server
administrator can disable an account centrally.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

import requests

import license_client

VERSION = "6.2"
DEFAULT_TIMEOUT = 8

# Only these settings may be remotely overridden by the coordinator. Secrets,
# account tokens and AI keys are intentionally excluded.
REMOTE_SETTING_KEYS = {
    "enabled",
    "dry_run",
    "check_interval_minutes",
    "max_new_per_run",
    "first_retruth_delay_minutes",
    "bulk_start_spacing_minutes",
    "max_ranked_queue_posts",
    "ranked_story_max_age_hours",
    "repeat_every_minutes",
    "remove_after_minutes",
    "jitter_seconds",
    "cycle_hours",
    "traffic_rotation_enabled",
    "rotation_story_cooldown_minutes",
    "rotation_breaking_cooldown_minutes",
    "rotation_first_show_bonus",
    "rotation_repeat_penalty",
    "rotation_max_boosts_per_story",
    "rotation_max_breaking_boosts",
    "ai_priority_enabled",
    "ai_auto_reshuffle",
    "ai_breaking_asap",
    "ai_breaking_threshold",
    "ai_queue_window_hours",
    "ai_max_calls_per_scan",
    "priority_trump",
    "trump_min_score",
    "priority_breaking_politics",
    "politics_breaking_min_score",
}

# v6.2 central-control settings. These are intentionally operational only: no
# Truth access tokens, OpenAI keys, coordinator keys, or private license data.
REMOTE_MODULE_KEYS = {
    "ai_daily_posts": {
        "enabled", "dry_run", "daily_start", "daily_end", "interval_minutes",
        "active_from", "active_until", "max_chars", "include_link",
        "reuse_articles_if_needed", "max_uses_per_article_per_day",
    },
    "rss_autopost": {
        "enabled", "dry_run", "check_interval_minutes", "max_posts_per_run",
        "skip_older_than_hours", "post_delay_min_seconds",
        "post_delay_max_seconds", "include_image", "max_chars",
    },
}


def settings_with_defaults(cfg: dict | None) -> dict:
    block = cfg.setdefault("network_coordinator", {}) if isinstance(cfg, dict) else {}
    if not isinstance(block, dict):
        block = {}
        if isinstance(cfg, dict):
            cfg["network_coordinator"] = block
    block.setdefault("enabled", False)
    block.setdefault("server_url", "http://127.0.0.1:8787")
    block.setdefault("api_key", "")
    block.setdefault("role", "traffic")
    block.setdefault("account_name", "")
    block.setdefault("pull_server_overrides", True)
    block.setdefault("fail_closed", True)
    block.setdefault("heartbeat_minutes", 2)
    block.setdefault("last_heartbeat", None)
    block.setdefault("last_server_error", "")
    block.setdefault("last_server_seen", None)
    block.setdefault("server_account_enabled", True)
    return block


def _endpoint(cfg: dict, path: str) -> str:
    s = settings_with_defaults(cfg)
    base = str(s.get("server_url") or "").strip().rstrip("/") + "/"
    return urljoin(base, path.lstrip("/"))


def _headers(cfg: dict) -> dict[str, str]:
    s = settings_with_defaults(cfg)
    token = license_client.installed_token()
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"TruthScheduler/{VERSION}",
        "X-Coordinator-Key": str(s.get("api_key") or ""),
        "X-Truth-License": token,
        "X-Device-ID": license_client.machine_id(),
    }


def _request(cfg: dict, method: str, path: str, payload: dict | None = None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    s = settings_with_defaults(cfg)
    if not s.get("enabled"):
        return {"ok": False, "disabled": True, "error": "Network coordinator is disabled."}
    if not str(s.get("server_url") or "").strip():
        return {"ok": False, "error": "Coordinator server URL is empty."}
    if not str(s.get("api_key") or "").strip():
        return {"ok": False, "error": "Coordinator API key is empty."}
    try:
        res = requests.request(method, _endpoint(cfg, path), headers=_headers(cfg), json=payload or {}, timeout=timeout)
        try:
            data = res.json()
        except Exception:
            data = {"ok": False, "error": f"HTTP {res.status_code}: {res.text[:300]}"}
        if not res.ok:
            data.setdefault("ok", False)
            data.setdefault("error", f"HTTP {res.status_code}")
        return data
    except Exception as exc:  # network errors should never crash the desktop app
        return {"ok": False, "error": str(exc), "network_error": True}


def is_enabled(cfg: dict) -> bool:
    return bool(settings_with_defaults(cfg).get("enabled"))


def server_required(cfg: dict) -> bool:
    s = settings_with_defaults(cfg)
    return bool(s.get("enabled") and s.get("fail_closed", True))


def _utc_iso_from_local(value: str | datetime | None) -> str:
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value or "").strip()
        if not raw:
            dt = datetime.now().astimezone()
        else:
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except Exception:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                    try:
                        dt = datetime.strptime(raw, fmt)
                        break
                    except Exception:
                        dt = None
                if dt is None:
                    dt = datetime.now().astimezone()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def heartbeat_due(cfg: dict, now: datetime | None = None) -> bool:
    s = settings_with_defaults(cfg)
    if not s.get("enabled"):
        return False
    last = s.get("last_heartbeat")
    if not last:
        return True
    try:
        dt = datetime.fromisoformat(str(last))
    except Exception:
        return True
    now = now or datetime.now()
    return now - dt >= timedelta(minutes=max(1, int(s.get("heartbeat_minutes", 2) or 2)))


def heartbeat(
    cfg: dict,
    account_name: str,
    observed_auto_settings: dict | None = None,
    *,
    observed_modules: dict[str, dict] | None = None,
    queue_snapshot: list[dict] | None = None,
    force: bool = False,
) -> dict:
    s = settings_with_defaults(cfg)
    if not s.get("enabled"):
        return {"ok": False, "disabled": True}
    if not force and not heartbeat_due(cfg):
        return {"ok": True, "skipped": True, "overrides": {}}

    lic = license_client.validate_installed_license()
    claims = lic.claims or {}
    payload = {
        "account_name": str(account_name or "").strip(),
        "role": str(s.get("role") or "traffic"),
        "version": VERSION,
        "device_id": license_client.machine_id(),
        "license_id": claims.get("license_id"),
        "license_customer": claims.get("customer"),
        "observed_auto_settings": dict(observed_auto_settings or {}),
        "observed_modules": {
            str(k): dict(v) for k, v in (observed_modules or {}).items() if isinstance(v, dict)
        },
        "queue_snapshot": list(queue_snapshot or [])[:200],
    }
    result = _request(cfg, "POST", "/api/v1/heartbeat", payload)
    now = datetime.now().replace(microsecond=0).isoformat()
    s["last_heartbeat"] = now
    if result.get("ok"):
        s["last_server_error"] = ""
        s["last_server_seen"] = now
        s["server_account_enabled"] = bool(result.get("account_enabled", True))
        if isinstance(result.get("profile"), dict):
            s["account_profile"] = result.get("profile")
    else:
        s["last_server_error"] = str(result.get("error") or "Unknown coordinator error")[:500]
    return result


def apply_remote_overrides(auto_settings: dict, response: dict) -> dict[str, Any]:
    overrides = response.get("overrides") if isinstance(response, dict) else None
    if not isinstance(overrides, dict):
        return {}
    applied: dict[str, Any] = {}
    for key, value in overrides.items():
        if key not in REMOTE_SETTING_KEYS:
            continue
        auto_settings[key] = value
        applied[key] = value
    return applied


def resolve_account_name(cfg: dict) -> str:
    """Return the client identity used by the coordinator.

    v6.2 allows an explicit Network-tab identity, while keeping compatibility
    with existing clients that used the Auto Retruth target account.
    """
    net = settings_with_defaults(cfg)
    explicit = str(net.get("account_name") or "").strip()
    if explicit:
        return explicit
    auto = cfg.get("auto_retruth") if isinstance(cfg, dict) else {}
    if isinstance(auto, dict) and str(auto.get("target_account") or "").strip():
        return str(auto.get("target_account")).strip()
    daily = cfg.get("ai_daily_posts") if isinstance(cfg, dict) else {}
    if isinstance(daily, dict) and str(daily.get("account") or "").strip():
        return str(daily.get("account")).strip()
    for row in (cfg.get("accounts") or []) if isinstance(cfg, dict) else []:
        if isinstance(row, dict) and str(row.get("name") or "").strip():
            return str(row.get("name")).strip()
    return ""


def apply_module_overrides(cfg: dict, response: dict) -> dict[str, dict[str, Any]]:
    """Apply non-secret per-module overrides returned by the coordinator."""
    payload = response.get("module_overrides") if isinstance(response, dict) else None
    if not isinstance(payload, dict):
        return {}
    applied: dict[str, dict[str, Any]] = {}
    for module, allowed in REMOTE_MODULE_KEYS.items():
        values = payload.get(module)
        if not isinstance(values, dict):
            continue
        block = cfg.setdefault(module, {})
        if not isinstance(block, dict):
            block = {}
            cfg[module] = block
        for key, value in values.items():
            if key not in allowed:
                continue
            block[key] = value
            applied.setdefault(module, {})[key] = value
    return applied


def worker_allowed(cfg: dict) -> bool:
    """Whether the coordinator currently permits centrally managed automation."""
    net = settings_with_defaults(cfg)
    if not net.get("enabled"):
        return True
    if not bool(net.get("server_account_enabled", True)):
        return False
    if bool(net.get("fail_closed", True)):
        if str(net.get("last_server_error") or "").strip():
            return False
        seen = net.get("last_server_seen")
        if not seen:
            return False
        try:
            seen_dt = datetime.fromisoformat(str(seen))
            max_age = timedelta(minutes=max(3, int(net.get("heartbeat_minutes", 2) or 2) * 2 + 1))
            if datetime.now() - seen_dt > max_age:
                return False
        except Exception:
            return False
    return True


def register_story(cfg: dict, story: dict) -> dict:
    return _request(cfg, "POST", "/api/v1/stories/register", story)


def claim_story(cfg: dict, *, account_name: str, story: dict, proposed_at: str, action_type: str = "retruth") -> dict:
    payload = {
        "account_name": account_name,
        "story": story,
        "proposed_at": _utc_iso_from_local(proposed_at),
        "action_type": action_type,
    }
    return _request(cfg, "POST", "/api/v1/assignments/claim", payload)


def mark_assignment(cfg: dict, assignment_id: str, state: str, **extra: Any) -> dict:
    payload = {"assignment_id": assignment_id, "state": state}
    payload.update(extra)
    if payload.get("planned_at"):
        payload["planned_at"] = _utc_iso_from_local(payload.get("planned_at"))
    return _request(cfg, "POST", "/api/v1/assignments/update", payload)


def authorize_fire(cfg: dict, item: dict) -> dict:
    payload = {
        "assignment_id": item.get("network_assignment_id"),
        "account_name": item.get("account"),
        "story_id": item.get("auto_source_status_id") or item.get("status_id"),
        "action_type": item.get("type"),
    }
    return _request(cfg, "POST", "/api/v1/assignments/authorize", payload)


def record_action(
    cfg: dict,
    *,
    account_name: str,
    action_type: str,
    story_id: str | None = None,
    assignment_id: str | None = None,
    remote_id: str | None = None,
    success: bool = True,
    metadata: dict | None = None,
) -> dict:
    payload = {
        "account_name": account_name,
        "action_type": action_type,
        "story_id": story_id or "",
        "assignment_id": assignment_id or "",
        "remote_id": remote_id or "",
        "success": bool(success),
        "metadata": metadata or {},
    }
    return _request(cfg, "POST", "/api/v1/actions/record", payload)


def check_comment(cfg: dict, *, account_name: str, story_id: str, comment: str) -> dict:
    return _request(cfg, "POST", "/api/v1/comments/check", {
        "account_name": account_name,
        "story_id": story_id,
        "comment": comment,
    })


def cached_profile(cfg: dict) -> dict:
    profile = settings_with_defaults(cfg).get("account_profile")
    return dict(profile) if isinstance(profile, dict) else {}


def account_state(cfg: dict, account_name: str) -> dict:
    return _request(cfg, "POST", "/api/v1/accounts/state", {"account_name": account_name})
