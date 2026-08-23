from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import engagement
import engager_followup


class EngagerFollowupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cache_file = self.base / "engagement_stats.json"
        self.history_file = self.base / "engager_followup_history.json"
        self.cache_patch = patch.object(engagement, "CACHE_FILE", self.cache_file)
        self.history_patch = patch.object(engager_followup, "HISTORY_FILE", self.history_file)
        self.cache_patch.start()
        self.history_patch.start()

        now = datetime.now(timezone.utc)
        cache = {
            "Main": {
                "posts": {
                    "post-1": {
                        "created_at": now.isoformat(),
                        "text": "Post",
                        "favourites_count": 2,
                        "reblogs_count": 1,
                        "replies_count": 1,
                    }
                },
                "likes": {
                    "post-1": [
                        {"id": "target-1", "acct": "active_user", "display_name": "Active User", "verified": False},
                        {"id": "target-1", "acct": "active_user", "display_name": "Active User", "verified": False},
                    ]
                },
                "reblogs": {
                    "post-1": [
                        {"id": "target-1", "acct": "active_user", "display_name": "Active User", "verified": False}
                    ]
                },
                "comments": {
                    "comment-1": {
                        "comment_id": "comment-1",
                        "post_id": "post-1",
                        "id": "target-1",
                        "acct": "active_user",
                        "display_name": "Active User",
                        "verified": False,
                        "created_at": now.isoformat(),
                        "text": "Comment",
                    }
                },
                "last_scan": now.isoformat(),
            }
        }
        self.cache_file.write_text(json.dumps(cache), encoding="utf-8")
        self.account = {"name": "Main", "base_url": "https://example.test", "access_token": "token"}
        self.cfg = {"ai": {"api_key": "key", "api_url": "https://api.openai.test", "model": "test"}}
        self.settings = {
            "enabled": True,
            "dry_run": False,
            "min_engagement": 4,
            "lookback_days": 30,
            "follow_back_wait_hours": 1,
            "max_follows_per_run": 3,
            "max_follows_per_day": 8,
            "max_messages_per_run": 2,
            "max_messages_per_day": 5,
            "message_max_chars": 280,
            "user_message_instructions": "Be friendly.",
            "exclude_configured_accounts": False,
            "excluded_accounts": [],
        }

    def tearDown(self):
        self.cache_patch.stop()
        self.history_patch.stop()
        self.tmp.cleanup()

    def test_aggregate_preserves_account_id_and_threshold_total(self):
        rows, totals = engagement.aggregate(engagement.load_cache(), "Main")
        self.assertEqual(rows[0]["id"], "target-1")
        self.assertEqual(rows[0]["total"], 4)
        self.assertEqual(totals["people"], 1)

    def test_dry_run_previews_follow_without_persisting(self):
        settings = dict(self.settings, dry_run=True)
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(engager_followup, "get_relationships", return_value={"target-1": {"id": "target-1", "following": False}}), \
             patch.object(engager_followup, "follow_account") as follow:
            result = engager_followup.run_once(self.cfg, self.account, settings, force=True)
        self.assertEqual(result["action"], "dry_run")
        self.assertEqual(len(result["follows"]), 1)
        follow.assert_not_called()
        self.assertFalse(self.history_file.exists())

    def test_live_follow_then_one_message_after_follow_back(self):
        t0 = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(engager_followup, "get_relationships", return_value={"target-1": {"id": "target-1", "following": False, "followed_by": False}}), \
             patch.object(engager_followup, "follow_account", return_value={"id": "target-1", "following": True, "requested": False, "followed_by": False}):
            first = engager_followup.run_once(self.cfg, self.account, self.settings, force=True, now=t0)
        self.assertEqual(len(first["follows"]), 1)
        self.assertEqual(len(first["messages"]), 0)

        relationship = {"target-1": {"id": "target-1", "following": True, "followed_by": True}}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(engager_followup, "get_relationships", return_value=relationship), \
             patch.object(engager_followup, "generate_message", return_value="Thanks for connecting. I appreciate it."), \
             patch.object(engager_followup, "publish_private_mention", return_value={"id": "dm-1"}) as publish:
            second = engager_followup.run_once(
                self.cfg, self.account, self.settings, force=True, now=t0 + timedelta(hours=2)
            )
        self.assertEqual(len(second["messages"]), 1)
        publish.assert_called_once()

        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(engager_followup, "get_relationships", return_value=relationship), \
             patch.object(engager_followup, "generate_message") as generate, \
             patch.object(engager_followup, "publish_private_mention") as publish_again:
            third = engager_followup.run_once(
                self.cfg, self.account, self.settings, force=True, now=t0 + timedelta(hours=3)
            )
        self.assertEqual(len(third["messages"]), 0)
        generate.assert_not_called()
        publish_again.assert_not_called()


    def test_manual_exclusion_prevents_follow(self):
        settings = dict(self.settings, excluded_accounts=["@active_user"])
        with patch.object(engager_followup, "verify_account", return_value={"id": "me", "acct": "main"}), \
             patch.object(engager_followup, "get_relationships") as relationships, \
             patch.object(engager_followup, "follow_account") as follow:
            result = engager_followup.run_once(self.cfg, self.account, settings, force=True)
        self.assertEqual(result["eligible"], 0)
        self.assertEqual(result["excluded_count"], 1)
        self.assertEqual(result["excluded"][0]["acct"], "active_user")
        relationships.assert_not_called()
        follow.assert_not_called()

    def test_excluding_previously_tracked_account_prevents_message(self):
        t0 = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "display_name": "Active User",
                            "engagement_total": 4,
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(self.settings, excluded_accounts=["target-1"])
        with patch.object(engager_followup, "verify_account", return_value={"id": "me", "acct": "main"}), \
             patch.object(engager_followup, "get_relationships") as relationships, \
             patch.object(engager_followup, "generate_message") as generate, \
             patch.object(engager_followup, "publish_private_mention") as publish:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True, now=t0 + timedelta(hours=2)
            )
        self.assertEqual(result["messages"], [])
        self.assertTrue(any(s.get("reason") == "excluded account" for s in result["skips"]))
        relationships.assert_not_called()
        generate.assert_not_called()
        publish.assert_not_called()

    def test_configured_account_name_is_auto_excluded(self):
        full_cfg = {
            **self.cfg,
            "accounts": [
                self.account,
                {"name": "active_user", "base_url": "https://example.test", "access_token": ""},
            ],
        }
        settings = dict(self.settings, exclude_configured_accounts=True)
        with patch.object(engager_followup, "verify_account", return_value={"id": "me", "acct": "main"}), \
             patch.object(engager_followup, "follow_account") as follow:
            result = engager_followup.run_once(full_cfg, self.account, settings, force=True)
        self.assertEqual(result["eligible"], 0)
        self.assertEqual(result["excluded_count"], 1)
        follow.assert_not_called()

    def test_exclusion_parser_accepts_multiple_formats(self):
        values = engager_followup.parse_exclusion_entries(
            "@Alice, 12345; https://truthsocial.com/@Bob\ncarol@truthsocial.com"
        )
        self.assertEqual(values, ["alice", "12345", "bob", "carol@truthsocial.com"])

    def test_full_handle_exclusion_matches_local_handle(self):
        settings = dict(self.settings, excluded_accounts=["active_user@truthsocial.com"])
        with patch.object(engager_followup, "verify_account", return_value={"id": "me", "acct": "main"}), \
             patch.object(engager_followup, "follow_account") as follow:
            result = engager_followup.run_once(self.cfg, self.account, settings, force=True)
        self.assertEqual(result["eligible"], 0)
        self.assertEqual(result["excluded_count"], 1)
        follow.assert_not_called()


    def _write_like_targets(self, account_ids: list[str], now: datetime) -> None:
        cache = {
            "Main": {
                "posts": {
                    "post-many": {
                        "created_at": now.isoformat(),
                        "text": "Post",
                        "favourites_count": len(account_ids),
                        "reblogs_count": 0,
                        "replies_count": 0,
                    }
                },
                "likes": {
                    "post-many": [
                        {
                            "id": account_id,
                            "acct": f"user_{account_id}",
                            "display_name": f"User {account_id}",
                            "verified": False,
                        }
                        for account_id in account_ids
                    ]
                },
                "reblogs": {},
                "comments": {},
                "last_scan": now.isoformat(),
            }
        }
        self.cache_file.write_text(json.dumps(cache), encoding="utf-8")

    def test_daily_limit_explains_five_remaining_from_eight(self):
        t0 = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        ids = [f"target-{i}" for i in range(10)]
        self._write_like_targets(ids, t0)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {},
                    "events": [
                        {"kind": "follow", "at": t0.isoformat(), "account_id": f"old-{i}", "acct": f"old_{i}"}
                        for i in range(3)
                    ],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(
            self.settings,
            min_engagement=1,
            max_follows_per_run=50,
            max_follows_per_day=8,
            follow_delay_min_seconds=0,
            follow_delay_max_seconds=0,
            send_followback_messages=False,
        )
        relationships = {account_id: {"id": account_id, "following": False} for account_id in ids}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(engager_followup, "get_relationships", return_value=relationships), \
             patch.object(
                 engager_followup,
                 "follow_account",
                 side_effect=lambda _account, account_id: {
                     "id": account_id, "following": True, "requested": False, "followed_by": False
                 },
             ):
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True, now=t0
            )
        self.assertEqual(result["follows_today_before"], 3)
        self.assertEqual(result["follow_budget"], 5)
        self.assertEqual(len(result["follows"]), 5)
        self.assertEqual(result["follows_today_after"], 8)
        self.assertEqual(result["follow_daily_remaining_after"], 0)

    def test_random_delay_is_used_between_live_follows(self):
        t0 = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        ids = ["target-a", "target-b"]
        self._write_like_targets(ids, t0)
        settings = dict(
            self.settings,
            min_engagement=1,
            max_follows_per_run=2,
            max_follows_per_day=2,
            follow_delay_min_seconds=7,
            follow_delay_max_seconds=19,
            send_followback_messages=False,
        )
        relationships = {account_id: {"id": account_id, "following": False} for account_id in ids}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(engager_followup, "get_relationships", return_value=relationships), \
             patch.object(engager_followup.random, "randint", return_value=11) as randint, \
             patch.object(engager_followup.time, "sleep") as sleep, \
             patch.object(
                 engager_followup,
                 "follow_account",
                 side_effect=lambda _account, account_id: {
                     "id": account_id, "following": True, "requested": False, "followed_by": False
                 },
             ):
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True, now=t0
            )
        self.assertEqual(len(result["follows"]), 2)
        self.assertEqual([x["delay_before_seconds"] for x in result["follows"]], [0, 11])
        randint.assert_called_once_with(7, 19)
        sleep.assert_called_once_with(11)

    def test_follow_only_target_is_never_messaged_later(self):
        t0 = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        follow_only = dict(
            self.settings,
            send_followback_messages=False,
            follow_delay_min_seconds=0,
            follow_delay_max_seconds=0,
        )
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(
                 engager_followup,
                 "get_relationships",
                 return_value={"target-1": {"id": "target-1", "following": False, "followed_by": False}},
             ), \
             patch.object(
                 engager_followup,
                 "follow_account",
                 return_value={"id": "target-1", "following": True, "requested": False, "followed_by": False},
             ):
            first = engager_followup.run_once(
                self.cfg, self.account, follow_only, force=True, now=t0
            )
        self.assertEqual(len(first["follows"]), 1)
        saved = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertFalse(saved["accounts"]["Main"]["targets"]["target-1"]["message_allowed"])

        messages_on = dict(self.settings, send_followback_messages=True)
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(
                 engager_followup,
                 "get_relationships",
                 return_value={"target-1": {"id": "target-1", "following": True, "followed_by": True}},
             ), \
             patch.object(engager_followup, "generate_message") as generate, \
             patch.object(engager_followup, "publish_private_mention") as publish:
            second = engager_followup.run_once(
                self.cfg, self.account, messages_on, force=True, now=t0 + timedelta(hours=2)
            )
        self.assertEqual(second["messages"], [])
        generate.assert_not_called()
        publish.assert_not_called()


    def test_follow_only_disables_pending_targets_from_older_version(self):
        t0 = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(self.settings, send_followback_messages=False)
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}), \
             patch.object(
                 engager_followup,
                 "get_relationships",
                 return_value={"target-1": {"id": "target-1", "following": True, "followed_by": True}},
             ), \
             patch.object(engager_followup, "generate_message") as generate:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True, now=t0 + timedelta(hours=2)
            )
        saved = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertEqual(result["disabled_existing_messages"], 1)
        self.assertFalse(saved["accounts"]["Main"]["targets"]["target-1"]["message_allowed"])
        generate.assert_not_called()



    def test_unfollows_after_deadline_and_never_refollows(self):
        t0 = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                            "message_allowed": False,
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(
            self.settings,
            send_followback_messages=False,
            auto_unfollow_nonfollowers=True,
            unfollow_after_days=4,
            max_unfollows_per_run=10,
            unfollow_delay_min_seconds=0,
            unfollow_delay_max_seconds=0,
            follow_delay_min_seconds=0,
            follow_delay_max_seconds=0,
        )
        rel = {"target-1": {"id": "target-1", "following": True, "requested": False, "followed_by": False}}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}),              patch.object(engager_followup, "get_relationships", return_value=rel),              patch.object(engager_followup, "unfollow_account", return_value={"id": "target-1", "following": False}) as unfollow,              patch.object(engager_followup, "follow_account") as follow:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True,
                now=t0 + timedelta(days=4, minutes=1),
            )
        self.assertEqual(len(result["unfollows"]), 1)
        unfollow.assert_called_once_with(self.account, "target-1")
        follow.assert_not_called()
        saved = json.loads(self.history_file.read_text(encoding="utf-8"))
        account_history = saved["accounts"]["Main"]
        self.assertTrue(account_history["targets"]["target-1"]["never_refollow"])
        self.assertIn("target-1", account_history["never_refollow"])
        self.assertEqual(account_history["targets"]["target-1"]["state"], "unfollowed_no_followback")

        # Even if the detailed target record is removed later, the permanent
        # registry still blocks a second follow.
        del account_history["targets"]["target-1"]
        self.history_file.write_text(json.dumps(saved), encoding="utf-8")
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}),              patch.object(engager_followup, "get_relationships", return_value=rel),              patch.object(engager_followup, "follow_account") as follow_again:
            second = engager_followup.run_once(
                self.cfg, self.account, settings, force=True,
                now=t0 + timedelta(days=5),
            )
        self.assertEqual(second["follows"], [])
        follow_again.assert_not_called()

    def test_does_not_unfollow_before_deadline(self):
        t0 = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(self.settings, auto_unfollow_nonfollowers=True, unfollow_after_days=4)
        rel = {"target-1": {"id": "target-1", "following": True, "followed_by": False}}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}),              patch.object(engager_followup, "get_relationships", return_value=rel),              patch.object(engager_followup, "unfollow_account") as unfollow:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True,
                now=t0 + timedelta(days=3, hours=23),
            )
        self.assertEqual(result["unfollows"], [])
        unfollow.assert_not_called()

    def test_ever_followed_back_is_protected_from_cleanup(self):
        t0 = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                            "follow_relationship": {"following": True, "followed_by": True},
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(self.settings, auto_unfollow_nonfollowers=True, unfollow_after_days=4)
        # They are no longer following now, but older history proves that they did
        # follow back at least once.
        rel = {"target-1": {"id": "target-1", "following": True, "followed_by": False}}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}),              patch.object(engager_followup, "get_relationships", return_value=rel),              patch.object(engager_followup, "unfollow_account") as unfollow:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True,
                now=t0 + timedelta(days=10),
            )
        self.assertEqual(result["unfollows"], [])
        unfollow.assert_not_called()
        saved = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertTrue(saved["accounts"]["Main"]["targets"]["target-1"].get("followed_back_at"))

    def test_excluded_tracked_account_is_not_unfollowed(self):
        t0 = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(
            self.settings,
            auto_unfollow_nonfollowers=True,
            unfollow_after_days=4,
            excluded_accounts=["active_user"],
        )
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}),              patch.object(engager_followup, "get_relationships") as relationships,              patch.object(engager_followup, "unfollow_account") as unfollow:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True,
                now=t0 + timedelta(days=10),
            )
        self.assertEqual(result["unfollows"], [])
        relationships.assert_not_called()
        unfollow.assert_not_called()

    def test_dry_run_previews_unfollow_without_persisting(self):
        t0 = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
        history = {
            "version": 1,
            "accounts": {
                "Main": {
                    "targets": {
                        "target-1": {
                            "id": "target-1",
                            "acct": "active_user",
                            "followed_at": t0.isoformat(),
                            "state": "followed",
                        }
                    },
                    "events": [],
                    "last_run": t0.isoformat(),
                }
            },
        }
        original = json.dumps(history, sort_keys=True)
        self.history_file.write_text(json.dumps(history), encoding="utf-8")
        settings = dict(
            self.settings,
            dry_run=True,
            auto_unfollow_nonfollowers=True,
            unfollow_after_days=4,
            unfollow_delay_min_seconds=0,
            unfollow_delay_max_seconds=0,
        )
        rel = {"target-1": {"id": "target-1", "following": True, "followed_by": False}}
        with patch.object(engager_followup, "verify_account", return_value={"id": "me"}),              patch.object(engager_followup, "get_relationships", return_value=rel),              patch.object(engager_followup, "unfollow_account") as unfollow:
            result = engager_followup.run_once(
                self.cfg, self.account, settings, force=True,
                now=t0 + timedelta(days=5),
            )
        self.assertEqual(len(result["unfollows"]), 1)
        self.assertTrue(result["unfollows"][0]["dry_run"])
        unfollow.assert_not_called()
        saved = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertEqual(json.dumps(saved, sort_keys=True), original)

    def test_overlapping_batch_returns_busy(self):
        with patch.object(engager_followup, "_acquire_cycle_lock", return_value=None):
            result = engager_followup.run_once(
                self.cfg, self.account, self.settings, force=True
            )
        self.assertEqual(result["action"], "busy")
        self.assertEqual(result["follows"], [])
        self.assertIn("already running", result["skips"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
