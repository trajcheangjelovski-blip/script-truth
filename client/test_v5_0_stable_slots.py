import unittest
from datetime import datetime, timedelta

import auto_retruth
import ts_core


class StableRankedSlotsV50Tests(unittest.TestCase):
    def setUp(self):
        self.settings = auto_retruth.settings_with_defaults({
            "ai_priority_enabled": True,
            "ai_auto_reshuffle": True,
            "ai_breaking_asap": True,
            "ai_asap_delay_minutes": 1,
            "ai_breaking_threshold": 90,
            "ai_queue_window_hours": 24,
            "bulk_start_spacing_minutes": 20,
            "max_ranked_queue_posts": 10,
            "ranked_story_max_age_hours": 24,
            "cycle_hours": 10,
            "repeat_every_minutes": 35,
            "remove_after_minutes": 15,
        })

    def task(self, ident, score, at, *, breaking=False, count=0):
        created = at - timedelta(hours=1)
        return {
            "id": ident,
            "type": "recurring_retruth",
            "status_id": ident,
            "account": "JimmGordon",
            "interval_min": 35,
            "jitter_sec": 0,
            "auto_unretruth_after_min": 15,
            "at": at.strftime(ts_core.TIME_FMT_SEC),
            "auto_natural_first_start": at.strftime(ts_core.TIME_FMT_SEC),
            "auto_initial_start": at.strftime(ts_core.TIME_FMT_SEC),
            "end": (created + timedelta(hours=10)).strftime(ts_core.TIME_FMT_SEC),
            "auto_ranked_expire_at": (created + timedelta(hours=24)).strftime(ts_core.TIME_FMT_SEC),
            "auto_ranked_queue_mode": True,
            "count_done": count,
            "status": "pending",
            "auto_retruth": True,
            "auto_source_created_at": created.strftime(ts_core.TIME_FMT_SEC),
            "ai_priority_score": score,
            "ai_priority_breaking": breaking,
            "ai_priority_critical": False,
            "ai_priority_trump": score >= 82,
        }

    def test_routine_rebalance_does_not_chase_now_for_existing_breaking_story(self):
        first_at = datetime(2026, 8, 12, 20, 3, 53)
        queue = [
            self.task("p95", 95, first_at, breaking=True),
            self.task("p85", 85, first_at + timedelta(minutes=20)),
            self.task("p82", 82, first_at + timedelta(minutes=40)),
        ]
        cfg = {"auto_retruth": dict(self.settings)}

        # This mirrors normal process_due/preflight calls every ~30 seconds.
        auto_retruth.rebalance_active_queue(
            cfg, queue, "JimmGordon", datetime(2026, 8, 12, 20, 2, 53), allow_asap=False
        )
        first_snapshot = [x["at"] for x in queue]
        auto_retruth.rebalance_active_queue(
            cfg, queue, "JimmGordon", datetime(2026, 8, 12, 20, 3, 23), allow_asap=False
        )
        second_snapshot = [x["at"] for x in queue]

        self.assertEqual(first_snapshot, second_snapshot)
        self.assertEqual(queue[0]["at"], "2026-08-12 20:03:53")
        self.assertEqual(queue[1]["at"], "2026-08-12 20:23:53")
        self.assertEqual(queue[2]["at"], "2026-08-12 20:43:53")

    def test_overdue_top_story_stays_due_instead_of_being_postponed_again(self):
        scheduled = datetime(2026, 8, 12, 20, 3, 53)
        now = datetime(2026, 8, 12, 20, 4, 3)
        queue = [
            self.task("p95", 95, scheduled, breaking=True),
            self.task("p85", 85, scheduled + timedelta(minutes=20)),
        ]
        cfg = {"auto_retruth": dict(self.settings)}
        auto_retruth.rebalance_active_queue(cfg, queue, "JimmGordon", now, allow_asap=False)

        # The overdue task is assigned to NOW so process_due can execute it in
        # the same pass. It must not become now+1 minute and chase the clock.
        self.assertEqual(queue[0]["at"], now.strftime(ts_core.TIME_FMT_SEC))
        self.assertEqual(
            ts_core.parse_dt(queue[1]["at"]) - ts_core.parse_dt(queue[0]["at"]),
            timedelta(minutes=20),
        )

    def test_one_shot_asap_can_pull_forward_but_second_routine_tick_is_stable(self):
        now = datetime(2026, 8, 12, 20, 0, 0)
        queue = [
            self.task("p95", 95, now + timedelta(minutes=10), breaking=True),
            self.task("p85", 85, now + timedelta(minutes=30)),
        ]
        # A new urgent story scan may pull the queue earlier once.
        auto_retruth._reshuffle_ai_queue({}, queue, "JimmGordon", now, self.settings, allow_asap=True)
        self.assertEqual(queue[0]["at"], "2026-08-12 20:01:00")
        pulled = [x["at"] for x in queue]

        # Routine scheduler tick 30 seconds later must NOT move 20:01 -> 20:01:30.
        cfg = {"auto_retruth": dict(self.settings)}
        auto_retruth.rebalance_active_queue(
            cfg, queue, "JimmGordon", now + timedelta(seconds=30), allow_asap=False
        )
        self.assertEqual([x["at"] for x in queue], pulled)

    def test_asap_never_postpones_an_earlier_existing_slot(self):
        now = datetime(2026, 8, 12, 20, 0, 0)
        queue = [
            self.task("p95", 95, now + timedelta(seconds=30), breaking=True),
            self.task("p85", 85, now + timedelta(minutes=20, seconds=30)),
        ]
        auto_retruth._reshuffle_ai_queue({}, queue, "JimmGordon", now, self.settings, allow_asap=True)
        self.assertEqual(queue[0]["at"], "2026-08-12 20:00:30")
        self.assertEqual(queue[1]["at"], "2026-08-12 20:20:30")


if __name__ == "__main__":
    unittest.main()
