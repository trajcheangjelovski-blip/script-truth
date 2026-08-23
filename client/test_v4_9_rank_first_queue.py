import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import auto_retruth
import ts_core


class RankFirstQueueV49Tests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 8, 12, 22, 10, 0)
        self.settings = auto_retruth.settings_with_defaults({
            "ai_priority_enabled": True,
            "ai_auto_reshuffle": True,
            "ai_breaking_asap": False,
            "ai_queue_window_hours": 24,
            "bulk_start_spacing_minutes": 20,
            "max_ranked_queue_posts": 4,
            "ranked_story_max_age_hours": 24,
            "cycle_hours": 10,
            "repeat_every_minutes": 35,
            "remove_after_minutes": 15,
        })

    def task(self, ident, score, *, created_hours_ago=9.9, original_end_min=5, at_min=1):
        created = self.now - timedelta(hours=created_hours_ago)
        original_end = self.now + timedelta(minutes=original_end_min)
        ranked_expire = created + timedelta(hours=24)
        return {
            "id": ident,
            "type": "recurring_retruth",
            "status_id": ident,
            "account": "JimmGordon",
            "interval_min": 35,
            "jitter_sec": 0,
            "auto_unretruth_after_min": 15,
            "at": (self.now + timedelta(minutes=at_min)).strftime(ts_core.TIME_FMT_SEC),
            "auto_natural_first_start": (self.now + timedelta(minutes=at_min)).strftime(ts_core.TIME_FMT_SEC),
            "end": original_end.strftime(ts_core.TIME_FMT_SEC),
            "auto_original_cycle_end": original_end.strftime(ts_core.TIME_FMT_SEC),
            "auto_ranked_expire_at": ranked_expire.strftime(ts_core.TIME_FMT_SEC),
            "auto_ranked_queue_mode": True,
            "count_done": 1,
            "last_retruthed_at": (self.now - timedelta(minutes=40)).strftime(ts_core.TIME_FMT_SEC),
            "status": "pending",
            "auto_retruth": True,
            "auto_source_created_at": created.strftime(ts_core.TIME_FMT_SEC),
            "ai_priority_score": score,
            "ai_priority_breaking": False,
            "ai_priority_critical": False,
            "ai_priority_trump": score >= 82,
        }

    def test_p82_is_not_dropped_while_p42_survives_only_because_p42_is_newer(self):
        p82 = self.task("p82", 82, original_end_min=2, at_min=1)
        p72 = self.task("p72", 72, created_hours_ago=4, original_end_min=300, at_min=21)
        p42 = self.task("p42", 42, created_hours_ago=1, original_end_min=540, at_min=41)
        p38 = self.task("p38", 38, created_hours_ago=0.5, original_end_min=570, at_min=61)
        queue = [p42, p82, p38, p72]

        auto_retruth._reshuffle_ai_queue({}, queue, "JimmGordon", self.now, self.settings)

        self.assertEqual(p82["status"], "pending")
        self.assertEqual(p42["status"], "pending")
        ordered = sorted((x for x in queue if x["status"] == "pending"), key=lambda x: ts_core.parse_dt(x["at"]))
        self.assertEqual([x["status_id"] for x in ordered], ["p82", "p72", "p42", "p38"])
        gaps = [ts_core.parse_dt(b["at"]) - ts_core.parse_dt(a["at"]) for a, b in zip(ordered, ordered[1:])]
        self.assertTrue(all(g >= timedelta(minutes=20) for g in gaps))

    def test_full_pool_new_high_story_drops_true_lowest_not_older_high_story(self):
        queue = [
            self.task("p82", 82, original_end_min=2),
            self.task("p72", 72, created_hours_ago=4, original_end_min=300),
            self.task("p42", 42, created_hours_ago=1, original_end_min=540),
            self.task("p38", 38, created_hours_ago=.5, original_end_min=570),
        ]
        new = self.task("p95", 95, created_hours_ago=0.1, original_end_min=590)
        admitted, dropped, reason = auto_retruth._admit_ranked_task(
            {}, queue, new, "JimmGordon", self.now, self.settings
        )
        self.assertTrue(admitted)
        self.assertEqual(reason, "replaced_lowest")
        self.assertEqual(dropped["status_id"], "p38")
        self.assertEqual(dropped["status"], "ranked_out")
        self.assertEqual(queue[0]["status"], "pending")  # P82 survives

    def test_next_repeat_does_not_finish_at_original_cycle_end_in_ranked_mode(self):
        item = self.task("p82", 82, original_end_min=2, at_min=0)
        item["at"] = self.now.strftime(ts_core.TIME_FMT_SEC)
        ts_core._schedule_next_recurring(item, self.now, "retruth")
        self.assertEqual(item["status"], "pending")
        self.assertEqual(ts_core.parse_dt(item["at"]), self.now + timedelta(minutes=35))

    def test_legacy_v48_pending_task_is_migrated_before_due_processing(self):
        created = self.now - timedelta(hours=9, minutes=55)
        item = {
            "id": "legacy82",
            "type": "recurring_retruth",
            "status_id": "legacy82",
            "account": "JimmGordon",
            "interval_min": 35,
            "jitter_sec": 0,
            "auto_unretruth_after_min": 15,
            "at": (self.now - timedelta(minutes=1)).strftime(ts_core.TIME_FMT_SEC),
            "end": (self.now + timedelta(minutes=5)).strftime(ts_core.TIME_FMT_SEC),
            "count_done": 1,
            "status": "pending",
            "auto_retruth": True,
            "auto_source_created_at": created.strftime(ts_core.TIME_FMT_SEC),
            "ai_priority_score": 82,
        }
        cfg = {"auto_retruth": {
            "ai_priority_enabled": True,
            "ai_auto_reshuffle": True,
            "cycle_hours": 10,
            "ranked_story_max_age_hours": 24,
        }}
        changed = ts_core._migrate_auto_retruth_rank_fields(cfg, [item])
        self.assertTrue(changed)
        self.assertTrue(item["auto_ranked_queue_mode"])
        self.assertGreater(ts_core.parse_dt(item["auto_ranked_expire_at"]), self.now + timedelta(hours=10))


    def test_overdue_and_six_seconds_future_are_rebuilt_on_one_global_grid(self):
        high = self.task("high82", 82, original_end_min=2, at_min=-1)
        low = self.task("low42", 42, created_hours_ago=1, original_end_min=500, at_min=0)
        low["at"] = (self.now + timedelta(seconds=6)).strftime(ts_core.TIME_FMT_SEC)
        queue = [high, low]
        auto_retruth._reshuffle_ai_queue({}, queue, "JimmGordon", self.now, self.settings)
        ordered = sorted(queue, key=lambda x: ts_core.parse_dt(x["at"]))
        self.assertEqual(ordered[0]["status_id"], "high82")
        # v5.0: an overdue highest-ranked story stays due NOW so process_due can
        # execute it in this pass; the six-seconds-future item is moved to the
        # next global slot instead of forcing the overdue item to wait.
        self.assertEqual(ts_core.parse_dt(ordered[0]["at"]), self.now)
        self.assertGreaterEqual(
            ts_core.parse_dt(ordered[1]["at"]) - ts_core.parse_dt(ordered[0]["at"]),
            timedelta(minutes=20),
        )

    def test_story_eventually_expires_at_absolute_ranked_age(self):
        item = self.task("old82", 82, created_hours_ago=24.1, original_end_min=-800, at_min=0)
        item["auto_ranked_expire_at"] = (self.now - timedelta(minutes=1)).strftime(ts_core.TIME_FMT_SEC)
        self.assertFalse(auto_retruth._can_start_at(item, self.now, self.settings))


if __name__ == "__main__":
    unittest.main()
