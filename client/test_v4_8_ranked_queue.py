import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import auto_retruth
import ts_core


class RankedSafeQueueV48Tests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 8, 12, 12, 0, 0)
        self.settings = auto_retruth.settings_with_defaults({
            "ai_priority_enabled": True,
            "ai_auto_reshuffle": True,
            "ai_breaking_asap": True,
            "ai_asap_delay_minutes": 0,
            "ai_breaking_threshold": 90,
            "ai_queue_window_hours": 24,
            "bulk_start_spacing_minutes": 20,
            "max_ranked_queue_posts": 3,
            "replace_lowest_when_full": True,
        })

    def task(self, ident, score, at_min=20, count=0, breaking=False):
        at = self.now + timedelta(minutes=at_min)
        return {
            "id": ident,
            "type": "recurring_retruth",
            "status_id": ident,
            "account": "Secondary",
            "interval_min": 35,
            "jitter_sec": 60,
            "auto_unretruth_after_min": 15,
            "at": at.strftime(ts_core.TIME_FMT_SEC),
            "auto_natural_first_start": (self.now + timedelta(minutes=5)).strftime(ts_core.TIME_FMT_SEC),
            "end": (self.now + timedelta(hours=10)).strftime(ts_core.TIME_FMT_SEC),
            "count_done": count,
            "status": "pending",
            "auto_retruth": True,
            "auto_source_created_at": self.now.strftime(ts_core.TIME_FMT_SEC),
            "ai_priority_score": score,
            "ai_priority_breaking": breaking,
            "ai_priority_critical": False,
            "ai_priority_trump": False,
        }

    def test_full_queue_better_story_replaces_lowest(self):
        queue = [self.task("p70", 70), self.task("p60", 60), self.task("p30", 30)]
        new = self.task("p95", 95, breaking=True)
        admitted, dropped, reason = auto_retruth._admit_ranked_task(
            {}, queue, new, "Secondary", self.now, self.settings
        )
        self.assertTrue(admitted)
        self.assertEqual(reason, "replaced_lowest")
        self.assertEqual(dropped["status_id"], "p30")
        self.assertEqual(dropped["status"], "ranked_out")
        self.assertTrue(dropped["ai_ranked_out"])

    def test_full_queue_weaker_story_is_rejected(self):
        queue = [self.task("p90", 90), self.task("p70", 70), self.task("p50", 50)]
        new = self.task("p20", 20)
        admitted, lowest, reason = auto_retruth._admit_ranked_task(
            {}, queue, new, "Secondary", self.now, self.settings
        )
        self.assertFalse(admitted)
        self.assertEqual(reason, "not_better_than_lowest")
        self.assertEqual(lowest["status_id"], "p50")
        self.assertTrue(all(x["status"] == "pending" for x in queue))

    def test_reshuffle_uses_global_20_minute_grid(self):
        queue = [
            self.task("low", 20, at_min=20),
            self.task("mid", 60, at_min=21),
            self.task("high", 95, at_min=22, breaking=True),
        ]
        report = auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", self.now, self.settings)
        times = sorted(ts_core.parse_dt(x["at"]) for x in queue)
        self.assertEqual(report["global_gap_minutes"], 20)
        self.assertTrue(all((b - a) >= timedelta(minutes=20) for a, b in zip(times, times[1:])))
        self.assertEqual(min(queue, key=lambda x: ts_core.parse_dt(x["at"]))["status_id"], "high")
        self.assertTrue(all(x["jitter_sec"] == 0 for x in queue))

    def test_upgrade_trims_oversized_v47_pool_to_configured_capacity(self):
        queue = [self.task(f"p{i}", i * 10, at_min=20 + i) for i in range(1, 7)]
        report = auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", self.now, self.settings)
        active = [x for x in queue if x.get("status") == "pending"]
        dropped = [x for x in queue if x.get("ai_ranked_out")]
        self.assertEqual(len(active), 3)
        self.assertEqual(report["trimmed_over_capacity"], 3)
        self.assertEqual({x["status_id"] for x in active}, {"p6", "p5", "p4"})
        self.assertEqual(len(dropped), 3)

    def test_breaking_never_breaks_gap_after_last_retruth(self):
        settings = dict(self.settings)
        settings["last_auto_retruth_at"] = (self.now - timedelta(minutes=5)).strftime(ts_core.TIME_FMT_SEC)
        queue = [self.task("breaking", 99, at_min=60, breaking=True), self.task("normal", 60, at_min=80)]
        auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", self.now, settings)
        first = min(ts_core.parse_dt(x["at"]) for x in queue)
        self.assertGreaterEqual(first, self.now + timedelta(minutes=15))

    def test_runtime_guard_stages_overdue_cycles_20_minutes_apart_by_rank(self):
        cfg = {"accounts": [], "auto_retruth": {"bulk_start_spacing_minutes": 20}}
        queue = [self.task("low", 20, at_min=-5), self.task("high", 95, at_min=-5), self.task("mid", 60, at_min=-5)]
        changed = ts_core._stage_due_auto_retruths(cfg, queue, self.now)
        self.assertTrue(changed)
        high = next(x for x in queue if x["status_id"] == "high")
        mid = next(x for x in queue if x["status_id"] == "mid")
        low = next(x for x in queue if x["status_id"] == "low")
        self.assertLessEqual(ts_core.parse_dt(high["at"]), self.now)
        self.assertEqual(ts_core.parse_dt(mid["at"]), self.now + timedelta(minutes=20))
        self.assertEqual(ts_core.parse_dt(low["at"]), self.now + timedelta(minutes=40))

    def test_dry_run_admission_does_not_drop_existing_story(self):
        queue = [self.task("p70", 70), self.task("p60", 60), self.task("p30", 30)]
        new = self.task("p95", 95, breaking=True)
        admitted, dropped, _ = auto_retruth._admit_ranked_task(
            {}, queue, new, "Secondary", self.now, self.settings, mutate=False
        )
        self.assertTrue(admitted)
        self.assertEqual(dropped["status_id"], "p30")
        self.assertEqual(dropped["status"], "pending")


if __name__ == "__main__":
    unittest.main()
