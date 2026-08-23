from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import follower_manager


def acct(account_id: str, username: str, *, verified=False) -> dict:
    return {
        "id": account_id,
        "username": username,
        "acct": username,
        "display_name": username.title(),
        "verified": verified,
    }


class FollowerManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmp.name) / "state.json"
        self.state_patch = patch.object(follower_manager, "STATE_FILE", self.state_file)
        self.lock_patch = patch.object(follower_manager, "_acquire_lock", return_value=(1, Path("dummy")))
        self.unlock_patch = patch.object(follower_manager, "_release_lock")
        self.state_patch.start()
        self.lock_patch.start()
        self.unlock_patch.start()
        self.account = {"name": "Main", "base_url": "https://example.test", "access_token": "tok"}
        self.settings = {
            "dry_run": True,
            "grace_days": 3,
            "max_unfollows_per_run": 20,
            "unfollow_delay_min_seconds": 0,
            "unfollow_delay_max_seconds": 0,
            "protect_verified": True,
            "excluded_accounts": [],
            "max_following_scan": 50000,
        }

    def tearDown(self):
        self.state_patch.stop()
        self.lock_patch.stop()
        self.unlock_patch.stop()
        self.tmp.cleanup()

    def _run(self, following, relationships, **kwargs):
        with patch.object(follower_manager, "verify_account", return_value={"id": "me"}), \
             patch.object(follower_manager, "fetch_following", return_value=following), \
             patch.object(follower_manager, "get_relationships", return_value=relationships):
            return follower_manager.run_once(self.account, self.settings, **kwargs)

    def test_scan_classifies_mutual_not_back_and_unknown(self):
        now = datetime(2026, 8, 9, 9, 0, tzinfo=timezone.utc)
        following = [acct("1", "mutual"), acct("2", "notback"), acct("3", "unknown")]
        rels = {
            "1": {"id": "1", "following": True, "followed_by": True},
            "2": {"id": "2", "following": True, "followed_by": False},
        }
        result = self._run(following, rels, now=now)
        self.assertEqual(result["stats"], {"following": 3, "mutual": 1, "not_following_back": 1, "unknown": 1})
        rows = {r["id"]: r for r in result["rows"]}
        self.assertTrue(rows["1"]["follows_you"])
        self.assertFalse(rows["2"]["follows_you"])
        self.assertIsNone(rows["3"]["follows_you"])
        self.assertIsNotNone(rows["2"]["first_not_following_back_at"])
        self.assertIsNone(rows["3"]["first_not_following_back_at"])

    def test_first_not_following_timestamp_is_preserved_across_scans(self):
        t0 = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
        following = [acct("2", "notback")]
        rels = {"2": {"id": "2", "following": True, "followed_by": False}}
        first = self._run(following, rels, now=t0)
        stamp = first["rows"][0]["first_not_following_back_at"]
        second = self._run(following, rels, now=t0 + timedelta(days=5))
        self.assertEqual(second["rows"][0]["first_not_following_back_at"], stamp)

    def test_dry_run_respects_grace_exclusions_and_verified_protection(self):
        now = datetime(2026, 8, 9, 9, 0, tzinfo=timezone.utc)
        old = (now - timedelta(days=5)).isoformat()
        state = follower_manager._empty_state()
        row = follower_manager._account_state(state, "Main")
        for ident, username in [("1", "normal"), ("2", "keepme"), ("3", "verified")]:
            row["targets"][ident] = {"id": ident, "acct": username, "first_not_following_back_at": old}
        follower_manager.save_state(state)

        self.settings["excluded_accounts"] = ["@keepme"]
        following = [acct("1", "normal"), acct("2", "keepme"), acct("3", "verified", verified=True)]
        rels = {i: {"id": i, "following": True, "followed_by": False} for i in ("1", "2", "3")}
        result = self._run(following, rels, now=now, auto_cleanup=True)
        self.assertEqual(result["action"], "dry_run")
        self.assertEqual([r["id"] for r in result["would_unfollow"]], ["1"])

    def test_live_cleanup_honors_per_run_cap(self):
        now = datetime(2026, 8, 9, 9, 0, tzinfo=timezone.utc)
        self.settings.update({"dry_run": False, "grace_days": 0, "max_unfollows_per_run": 1, "protect_verified": False})
        following = [acct("1", "one"), acct("2", "two")]
        rels = {i: {"id": i, "following": True, "followed_by": False} for i in ("1", "2")}
        with patch.object(follower_manager, "verify_account", return_value={"id": "me"}), \
             patch.object(follower_manager, "fetch_following", return_value=following), \
             patch.object(follower_manager, "get_relationships", return_value=rels), \
             patch.object(follower_manager, "unfollow_account", return_value={"following": False}) as unfollow:
            result = follower_manager.run_once(self.account, self.settings, now=now, auto_cleanup=True)
        self.assertEqual(result["action"], "cleaned")
        self.assertEqual(len(result["unfollowed"]), 1)
        unfollow.assert_called_once()
        self.assertEqual(result["stats"]["following"], 1)

    def test_unknown_relationship_is_never_auto_unfollowed(self):
        self.settings.update({"dry_run": False, "grace_days": 0, "protect_verified": False})
        following = [acct("9", "mystery")]
        with patch.object(follower_manager, "unfollow_account") as unfollow:
            result = self._run(following, {}, auto_cleanup=True)
        self.assertEqual(result["unfollowed"], [])
        unfollow.assert_not_called()

    def test_next_link_parser(self):
        header = '<https://example.test/following?max_id=2>; rel="next", <https://example.test/following?since_id=3>; rel="prev"'
        self.assertEqual(follower_manager._next_link(header), "https://example.test/following?max_id=2")


if __name__ == "__main__":
    unittest.main()
