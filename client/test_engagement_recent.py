from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests

import engagement


class EngagementRecentActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_file = Path(self.tmp.name) / "engagement_stats.json"
        self.cache_patch = patch.object(engagement, "CACHE_FILE", self.cache_file)
        self.cache_patch.start()
        self.account = {"name": "Main", "base_url": "https://example.test", "access_token": "token"}
        self.me = {"id": "me", "username": "me"}
        self.status = {
            "id": "post-1",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "content": "hello",
            "favourites_count": 1,
            "reblogs_count": 1,
            "replies_count": 0,
        }
        self.alice = {"id": "a", "acct": "alice", "display_name": "Alice", "verified": False}
        self.bob = {"id": "b", "acct": "bob", "display_name": "Bob", "verified": True}

    def tearDown(self):
        self.cache_patch.stop()
        self.tmp.cleanup()

    def _run(self, likes, reblogs=None):
        reblogs = reblogs if reblogs is not None else [self.alice]

        def fetch(_account, _pid, kind):
            return list(likes if kind == "favourited_by" else reblogs)

        with patch.object(engagement, "verify", return_value=self.me), \
             patch.object(engagement, "fetch_my_statuses", return_value=[dict(self.status)]), \
             patch.object(engagement, "_fetch_engagers", side_effect=fetch):
            return engagement.update_engagement(self.account, max_posts=10)

    def test_first_scan_creates_baseline_without_false_recent_events(self):
        summary = self._run([self.alice])
        cache = engagement.load_cache()["Main"]
        self.assertTrue(summary["baseline_created"])
        self.assertTrue(cache["activity_tracking_initialized"])
        self.assertEqual(cache["reaction_events"], [])

    def test_same_people_do_not_reappear_as_new_every_refresh(self):
        self._run([self.alice])  # baseline
        second = self._run([self.alice])
        cache = engagement.load_cache()["Main"]
        self.assertFalse(second["baseline_created"])
        self.assertEqual(second["new_likes"], 0)
        self.assertEqual(second["new_retruths"], 0)
        self.assertEqual(cache["reaction_events"], [])

    def test_new_liker_is_recorded_once(self):
        self._run([self.alice])  # baseline
        second = self._run([self.alice, self.bob])
        third = self._run([self.alice, self.bob])
        events = engagement.load_cache()["Main"]["reaction_events"]
        like_events = [e for e in events if e["kind"] == "like"]
        self.assertEqual(second["new_likes"], 1)
        self.assertEqual(third["new_likes"], 0)
        self.assertEqual(len(like_events), 1)
        self.assertEqual(like_events[0]["id"], "b")

    def test_failed_engager_fetch_preserves_old_snapshot_and_avoids_false_readds(self):
        self._run([self.alice])  # baseline
        with patch.object(engagement, "verify", return_value=self.me), \
             patch.object(engagement, "fetch_my_statuses", return_value=[dict(self.status)]), \
             patch.object(engagement, "_fetch_engagers", side_effect=requests.Timeout("temporary")):
            failed = engagement.update_engagement(self.account, max_posts=10)
        cache = engagement.load_cache()["Main"]
        self.assertGreaterEqual(failed["errors"], 1)
        self.assertEqual([x["id"] for x in cache["likes"]["post-1"]], ["a"])

        recovered = self._run([self.alice])
        self.assertEqual(recovered["new_likes"], 0)
        self.assertEqual(engagement.load_cache()["Main"]["reaction_events"], [])

    def test_recent_mode_uses_detection_time_not_old_post_date(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=100)
        cache = {
            "Main": {
                "posts": {"post-1": {"created_at": old.isoformat()}},
                "likes": {"post-1": [self.alice]},
                "reblogs": {},
                "comments": {},
                "reaction_events": [{
                    "kind": "like", "post_id": "post-1", **self.alice,
                    "detected_at": now.isoformat(),
                }],
                "activity_tracking_initialized": True,
                "activity_tracking_started_at": now.isoformat(),
            }
        }
        start = datetime.now() - timedelta(days=7)
        recent_rows, recent_totals = engagement.aggregate_recent_activity(cache, "Main", start=start, end=datetime.now())
        legacy_rows, legacy_totals = engagement.aggregate(cache, "Main", start=start, end=datetime.now())
        self.assertEqual(recent_totals["likes"], 1)
        self.assertEqual(recent_rows[0]["acct"], "alice")
        self.assertEqual(legacy_totals["likes"], 0)
        self.assertEqual(legacy_rows, [])

    def test_next_link_parser(self):
        header = '<https://example.test/api?page=prev>; rel="prev", <https://example.test/api?page=next>; rel="next"'
        self.assertEqual(engagement._next_link(header), "https://example.test/api?page=next")


if __name__ == "__main__":
    unittest.main()
