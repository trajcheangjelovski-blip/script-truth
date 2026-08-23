from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import follower_manager
import ts_core


class V42SeparationTests(unittest.TestCase):
    def test_upgrade_forces_engager_unfollow_and_background_follower_cleanup_off(self):
        cfg = {
            "accounts": [],
            "engagement": {"followup": {"auto_unfollow_nonfollowers": True}},
            "follower_manager": {"enabled": True},
        }
        out = ts_core._normalize_config(cfg)
        self.assertFalse(out["engagement"]["followup"]["auto_unfollow_nonfollowers"])
        self.assertFalse(out["follower_manager"]["enabled"])

    def test_manual_unfollow_uses_configured_delay_between_actions(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "follower_state.json"
            account = {"name": "Main", "base_url": "https://example.test", "access_token": "tok"}
            rows = [
                {"id": "1", "acct": "one", "follows_you": False},
                {"id": "2", "acct": "two", "follows_you": False},
            ]
            with patch.object(follower_manager, "STATE_FILE", state_path), \
                 patch.object(follower_manager, "_acquire_lock", return_value=Path(td) / "lock"), \
                 patch.object(follower_manager, "_release_lock"), \
                 patch.object(follower_manager, "unfollow_account", return_value={}), \
                 patch.object(follower_manager.random, "randint", return_value=37) as randint, \
                 patch.object(follower_manager.time, "sleep") as sleep:
                result = follower_manager.unfollow_selected(
                    account, rows, delay_min_seconds=20, delay_max_seconds=50
                )
            self.assertEqual(len(result["unfollowed"]), 2)
            randint.assert_called_once_with(20, 50)
            sleep.assert_called_once_with(37)


if __name__ == "__main__":
    unittest.main()
