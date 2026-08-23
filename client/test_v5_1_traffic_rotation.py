import unittest
from datetime import datetime, timedelta

import auto_retruth
import ts_core


class TrafficRotationV51Tests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 8, 19, 20, 0, 0)
        self.settings = auto_retruth.settings_with_defaults({
            "ai_priority_enabled": True,
            "ai_auto_reshuffle": True,
            "traffic_rotation_enabled": True,
            "rotation_story_cooldown_minutes": 60,
            "rotation_breaking_cooldown_minutes": 30,
            "rotation_first_show_bonus": 16,
            "rotation_repeat_penalty": 4,
            "rotation_max_boosts_per_story": 5,
            "rotation_max_breaking_boosts": 8,
            "bulk_start_spacing_minutes": 10,
            "repeat_every_minutes": 20,
            "remove_after_minutes": 8,
            "max_ranked_queue_posts": 10,
            "ai_queue_window_hours": 12,
            "ranked_story_max_age_hours": 8,
        })

    def task(self, ident, score, count=0, last=None, breaking=False):
        created = self.now - timedelta(hours=1)
        return {
            "id": ident,
            "type": "recurring_retruth",
            "status_id": ident,
            "account": "JimmGordon",
            "at": self.now.strftime(ts_core.TIME_FMT_SEC),
            "status": "pending",
            "auto_retruth": True,
            "auto_ranked_queue_mode": True,
            "auto_source_created_at": created.strftime(ts_core.TIME_FMT_SEC),
            "auto_ranked_expire_at": (self.now + timedelta(hours=7)).strftime(ts_core.TIME_FMT_SEC),
            "ai_priority_score": score,
            "ai_priority_breaking": breaking,
            "ai_priority_critical": False,
            "ai_priority_trump": False,
            "count_done": count,
            "last_retruthed_at": last.strftime(ts_core.TIME_FMT_SEC) if last else None,
            "interval_min": 20,
            "auto_unretruth_after_min": 8,
        }

    def test_same_story_cooldown_extends_repeat_interval(self):
        t = self.task("a", 92, count=1, last=self.now - timedelta(minutes=20))
        earliest = auto_retruth._task_earliest_next(t, self.now, self.settings, urgent=False)
        self.assertEqual(earliest, self.now + timedelta(minutes=40))

    def test_breaking_story_uses_shorter_cooldown(self):
        t = self.task("b", 95, count=1, last=self.now - timedelta(minutes=20), breaking=True)
        earliest = auto_retruth._task_earliest_next(t, self.now, self.settings, urgent=True)
        self.assertEqual(earliest, self.now + timedelta(minutes=10))

    def test_unseen_story_can_outrank_repeated_top_story(self):
        repeated = self.task("top", 92, count=2, last=self.now - timedelta(hours=2))
        fresh = self.task("fresh", 82, count=0)
        self.assertLess(
            auto_retruth._rotation_sort_key(fresh, self.settings),
            auto_retruth._rotation_sort_key(repeated, self.settings),
        )

    def test_exposure_cap_retires_normal_story(self):
        capped = self.task("cap", 92, count=5, last=self.now - timedelta(hours=2))
        fresh = self.task("fresh", 82, count=0)
        queue = [capped, fresh]
        cfg = {"auto_retruth": dict(self.settings)}
        report = auto_retruth._reshuffle_ai_queue(
            cfg, queue, "JimmGordon", self.now, self.settings, allow_asap=False
        )
        self.assertEqual(capped["status"], "rotation_complete")
        self.assertEqual(report["rotation_completed"], 1)
        self.assertEqual(fresh["status"], "pending")


if __name__ == "__main__":
    unittest.main()
