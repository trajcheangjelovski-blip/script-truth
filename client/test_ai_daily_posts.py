from datetime import datetime, timezone

import ai_daily_posts as mod


def base_settings():
    return {
        "enabled": True,
        "dry_run": True,
        "daily_start": "08:00",
        "daily_end": "22:00",
        "interval_minutes": 60,
        "active_from": "",
        "active_until": "",
        "max_chars": 420,
        "include_link": True,
        "reuse_articles_if_needed": False,
        "max_uses_per_article_per_day": 2,
    }


def test_latest_slot_inside_window_and_no_late_backfill():
    s = base_settings()
    now = datetime(2026, 8, 23, 12, 37).astimezone()
    slot = mod.latest_due_slot(s, now)
    assert slot.strftime("%Y-%m-%d %H:%M") == "2026-08-23 12:00"

    assert mod.latest_due_slot(s, datetime(2026, 8, 23, 7, 59).astimezone()) is None
    assert mod.latest_due_slot(s, datetime(2026, 8, 23, 22, 30).astimezone()) is None


def test_overnight_window():
    s = base_settings()
    s["daily_start"] = "22:00"
    s["daily_end"] = "02:00"
    s["interval_minutes"] = 60
    slot = mod.latest_due_slot(s, datetime(2026, 8, 24, 1, 35).astimezone())
    assert slot.strftime("%Y-%m-%d %H:%M") == "2026-08-24 01:00"


def test_due_only_once_per_slot():
    s = base_settings()
    now = datetime(2026, 8, 23, 12, 10).astimezone()
    assert mod.due(s, now)
    s["last_slot_key"] = "2026-08-23T12:00"
    assert not mod.due(s, now)


def test_today_items_only():
    now = datetime(2026, 8, 23, 10, 0).astimezone()
    items = [
        {"guid": "today", "published_at": datetime(2026, 8, 23, 7, 0, tzinfo=timezone.utc)},
        {"guid": "old", "published_at": datetime(2026, 8, 22, 7, 0, tzinfo=timezone.utc)},
    ]
    out = mod._today_items(items, now, 80)
    assert [x["guid"] for x in out] == ["today"]


def test_select_unused_then_skip_without_reuse():
    s = base_settings()
    items = [
        {"guid": "a", "published_at": datetime(2026, 8, 23, 9, 0, tzinfo=timezone.utc)},
        {"guid": "b", "published_at": datetime(2026, 8, 23, 8, 0, tzinfo=timezone.utc)},
    ]
    row = {"records": [{"day": "2026-08-23", "guid": "a", "action": "posted"}]}
    selected = mod.select_article(items, row, s, datetime(2026, 8, 23).date())
    assert selected["guid"] == "b"

    row["records"].append({"day": "2026-08-23", "guid": "b", "action": "posted"})
    assert mod.select_article(items, row, s, datetime(2026, 8, 23).date()) is None


def test_run_dry_run_posts_one_and_remembers_slot(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "HISTORY_FILE", tmp_path / "hist.json")
    now = datetime(2026, 8, 23, 12, 10).astimezone()
    pub = datetime(2026, 8, 23, 9, 0, tzinfo=now.tzinfo).astimezone(timezone.utc)
    monkeypatch.setattr(
        mod.rss_autopost,
        "fetch_feed_items",
        lambda _url: [{
            "guid": "g1",
            "link": "https://thetruedefender.news/story-1",
            "title": "Test headline",
            "description": "Test factual description for the article.",
            "published_at": pub,
        }],
    )
    monkeypatch.setattr(mod, "generate_post", lambda *a, **k: "A fresh factual post about the story.")

    settings = base_settings()
    settings.update({"account": "A", "feed_url": "https://example.test/rss"})
    cfg = {
        "accounts": [{"name": "A", "base_url": "https://truthsocial.com", "access_token": "x"}],
        "ai": {"api_key": "test"},
    }

    result = mod.run_once(cfg, settings, now=now)
    assert result["action"] == "dry_run"
    assert result["text"].endswith("https://thetruedefender.news/story-1")
    assert settings["last_slot_key"] == "2026-08-23T12:00"
    recs = mod.history_records("A")
    assert len(recs) == 1
    assert recs[0]["guid"] == "g1"


def test_force_manual_does_not_consume_scheduled_slot(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "HISTORY_FILE", tmp_path / "hist.json")
    now = datetime(2026, 8, 23, 12, 10).astimezone()
    pub = datetime(2026, 8, 23, 9, 0, tzinfo=now.tzinfo).astimezone(timezone.utc)
    monkeypatch.setattr(mod.rss_autopost, "fetch_feed_items", lambda _url: [{
        "guid": "g1", "link": "https://example.test/a", "title": "A", "description": "Enough description", "published_at": pub,
    }])
    monkeypatch.setattr(mod, "generate_post", lambda *a, **k: "Manual preview body")
    settings = base_settings()
    settings.update({"account": "A", "last_slot_key": "2026-08-23T11:00"})
    cfg = {"accounts": [{"name": "A", "base_url": "https://truthsocial.com", "access_token": "x"}], "ai": {"api_key": "x"}}
    result = mod.run_once(cfg, settings, force=True, now=now)
    assert result["action"] == "dry_run"
    assert settings["last_slot_key"] == "2026-08-23T11:00"
