from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import ai_commenter
import ts_core


def status(status_id: str, username: str, verified, text: str = "A meaningful post with enough text to comment on.") -> dict:
    return {
        "id": status_id,
        "content": text,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "visibility": "public",
        "sensitive": False,
        "reblog": None,
        "in_reply_to_id": None,
        "account": {
            "id": f"acct-{status_id}",
            "username": username,
            "acct": username,
            "verified": verified,
        },
    }


class VerifiedFilterTests(unittest.TestCase):
    def test_eligible_posts_keeps_only_verified_authors(self):
        rows = [
            status("1", "ordinary_user", False),
            status("2", "verified_user", True),
        ]
        result = ai_commenter.eligible_posts(
            rows,
            own_account_id="mine",
            history=[],
            account_name="test",
            max_age_hours=24,
        )
        self.assertEqual([item["status_id"] for item in result], ["2"])
        self.assertTrue(result[0]["verified"])

    def test_common_true_string_is_accepted(self):
        self.assertTrue(ai_commenter.is_verified_account({"verified": "true"}))
        self.assertFalse(ai_commenter.is_verified_account({"verified": "false"}))
        self.assertFalse(ai_commenter.is_verified_account({}))

    def test_run_once_uses_random_scan_range_and_verified_candidate(self):
        rows = [
            status("1", "ordinary_user", False),
            status("2", "verified_user", True),
        ]
        with patch.object(ai_commenter, "load_history", return_value=[]), \
             patch.object(ai_commenter, "save_history"), \
             patch.object(ai_commenter, "verify_account", return_value={"id": "mine"}), \
             patch.object(ai_commenter, "fetch_feed", return_value=rows) as fetch, \
             patch.object(ai_commenter, "generate_comment", return_value="Natural reply."), \
             patch.object(ai_commenter.random, "randint", return_value=73):
            result = ai_commenter.run_once(
                {"name": "test", "base_url": "https://example.invalid", "access_token": "x"},
                {"blocked_keywords": []},
                {
                    "scan_min": 40,
                    "scan_max": 120,
                    "post_age_hours": 24,
                    "max_length": 220,
                    "dry_run": True,
                },
            )
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[2], 73)
        self.assertEqual(result["post_author"], "verified_user")
        self.assertTrue(result["post_verified"])
        self.assertEqual(result["scan_limit"], 73)
        self.assertEqual(result["verified_posts_seen"], 1)

    def test_core_records_scan_statistics(self):
        item = {
            "id": "task1",
            "comments_per_batch": 1,
            "interval_min": 30,
            "jitter_sec": 0,
            "end": (datetime.now() + timedelta(hours=2)).strftime(ts_core.TIME_FMT),
            "status": "pending",
        }
        fake_result = {
            "action": "dry_run",
            "status_id": "2",
            "post_author": "verified_user",
            "post_text": "Post",
            "comment": "Reply",
            "scan_count": 73,
            "scan_limit": 73,
            "verified_posts_seen": 8,
            "eligible_verified_posts": 3,
        }
        with patch.object(ts_core.ai_commenter, "run_once", return_value=fake_result):
            ts_core._fire_ai_auto_comment({"ai": {}}, {"name": "test"}, item, datetime.now())
        self.assertTrue(item["verified_only"])
        self.assertEqual(item["last_scan_count"], 73)
        self.assertEqual(item["last_verified_posts_seen"], 8)
        self.assertEqual(item["last_eligible_verified_posts"], 3)


if __name__ == "__main__":
    unittest.main()
