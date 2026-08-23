from datetime import datetime

import coordinator_client


def test_module_override_whitelist_and_secret_blocking():
    cfg = {
        "ai_daily_posts": {"enabled": False, "interval_minutes": 60},
        "rss_autopost": {"enabled": False},
    }
    response = {
        "module_overrides": {
            "ai_daily_posts": {
                "enabled": True,
                "interval_minutes": 90,
                "api_key": "MUST_NOT_APPLY",
                "account": "MUST_NOT_APPLY",
            },
            "rss_autopost": {"enabled": True, "access_token": "MUST_NOT_APPLY"},
            "unknown_module": {"enabled": True},
        }
    }
    applied = coordinator_client.apply_module_overrides(cfg, response)
    assert applied["ai_daily_posts"] == {"enabled": True, "interval_minutes": 90}
    assert applied["rss_autopost"] == {"enabled": True}
    assert cfg["ai_daily_posts"]["enabled"] is True
    assert cfg["ai_daily_posts"]["interval_minutes"] == 90
    assert "api_key" not in cfg["ai_daily_posts"]
    assert "account" not in applied["ai_daily_posts"]
    assert "access_token" not in cfg["rss_autopost"]
    assert "unknown_module" not in applied


def test_resolve_account_identity_prefers_network_setting():
    cfg = {
        "network_coordinator": {"account_name": "Henry", "enabled": True},
        "auto_retruth": {"target_account": "Jessica"},
        "ai_daily_posts": {"account": "Harper"},
        "accounts": [{"name": "Jimm"}],
    }
    assert coordinator_client.resolve_account_name(cfg) == "Henry"


def test_resolve_account_identity_fallbacks():
    cfg = {
        "network_coordinator": {"enabled": True},
        "auto_retruth": {"target_account": "Jessica"},
        "accounts": [{"name": "Jimm"}],
    }
    assert coordinator_client.resolve_account_name(cfg) == "Jessica"


def test_fail_closed_requires_recent_server_contact():
    cfg = {
        "network_coordinator": {
            "enabled": True,
            "fail_closed": True,
            "server_account_enabled": True,
            "last_server_error": "",
            "last_server_seen": None,
            "heartbeat_minutes": 2,
        }
    }
    assert coordinator_client.worker_allowed(cfg) is False
    cfg["network_coordinator"]["last_server_seen"] = datetime.now().replace(microsecond=0).isoformat()
    assert coordinator_client.worker_allowed(cfg) is True
    cfg["network_coordinator"]["server_account_enabled"] = False
    assert coordinator_client.worker_allowed(cfg) is False
