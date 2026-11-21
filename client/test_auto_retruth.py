from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import auto_retruth
import ts_core


def source_status(status_id: str, created_at: str, content: str = "https://thetruedefender.news/post/example") -> dict:
    return {
        "id": status_id,
        "created_at": created_at,
        "content": f"<p>{content}</p>",
        "url": f"https://truthsocial.com/@TheTrueDefender/{status_id}",
        "uri": f"https://truthsocial.com/users/TheTrueDefender/statuses/{status_id}",
        "reblog": None,
        "in_reply_to_id": None,
    }


class AutoRetruthTests(unittest.TestCase):
    def setUp(self):
        # These schedules are expressed in UTC; isolate them from the test host's timezone.
        clock = patch.object(auto_retruth, "_local_naive", side_effect=lambda value=None:
            (value or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
            if (value is None or value.tzinfo is not None) else value)
        clock.start()
        self.addCleanup(clock.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = Path(self.tmp.name) / "auto_retruth_history.json"
        self.patch_hist = patch.object(auto_retruth, "HISTORY_FILE", self.hist)
        self.patch_hist.start()
        self.cfg = {
            "accounts": [
                {
                    "name": "Secondary",
                    "base_url": "https://truthsocial.com",
                    "access_token": "token",
                }
            ]
        }
        self.settings = {
            "enabled": True,
            "dry_run": False,
            "source_account": "TheTrueDefender",
            "target_account": "Secondary",
            "website_filter": "thetruedefender.news",
            "category_filter": "",
            "source_order": "newest",
            "check_interval_minutes": 5,
            "first_retruth_delay_minutes": 10,
            "bulk_start_spacing_minutes": 20,
            "repeat_every_minutes": 15,
            "remove_after_minutes": 10,
            "jitter_seconds": 30,
            "cycle_hours": 10,
            "schedule_existing_on_first_scan": True,
        }
        self.now = datetime(2026, 8, 9, 10, 53, tzinfo=timezone.utc)
        self.src = {"id": "official-1", "acct": "TheTrueDefender", "username": "TheTrueDefender"}

    def tearDown(self):
        self.patch_hist.stop()
        self.tmp.cleanup()

    def run_with(self, rows, *, settings=None):
        with patch.object(auto_retruth, "resolve_source_account", return_value=self.src), \
             patch.object(auto_retruth, "fetch_source_statuses", return_value=rows):
            queue = []
            result = auto_retruth.run_once(
                self.cfg,
                queue,
                settings or self.settings,
                force=True,
                now=self.now,
            )
        return result, queue

    def test_creates_same_recurring_retruth_shape_as_manual_schedule(self):
        row = source_status("1170001", "2026-08-09T10:53:00+00:00")
        result, queue = self.run_with([row])

        self.assertEqual(result["action"], "completed")
        self.assertEqual(len(result["scheduled"]), 1)
        self.assertEqual(len(queue), 1)
        task = queue[0]
        self.assertEqual(task["type"], "recurring_retruth")
        self.assertEqual(task["status_id"], "1170001")
        self.assertEqual(task["account"], "Secondary")
        self.assertEqual(task["interval_min"], 15)
        self.assertEqual(task["auto_unretruth_after_min"], 10)
        self.assertEqual(task["jitter_sec"], 30)
        self.assertEqual(task["at"], "2026-08-09 11:03:00")
        self.assertEqual(task["end"], "2026-08-09 20:53:00")
        self.assertTrue(task["auto_retruth"])

    def test_default_first_live_scan_seeds_existing_posts_without_scheduling(self):
        settings = dict(self.settings, schedule_existing_on_first_scan=False)
        row = source_status("1170002", "2026-08-09T10:50:00+00:00")
        result, queue = self.run_with([row], settings=settings)
        self.assertEqual(result["action"], "seeded")
        self.assertEqual(result["seeded"], 1)
        self.assertEqual(queue, [])

    def test_history_prevents_duplicate_task(self):
        row = source_status("1170003", "2026-08-09T10:53:00+00:00")
        with patch.object(auto_retruth, "resolve_source_account", return_value=self.src), \
             patch.object(auto_retruth, "fetch_source_statuses", return_value=[row]):
            queue = []
            first = auto_retruth.run_once(self.cfg, queue, self.settings, force=True, now=self.now)
            second = auto_retruth.run_once(self.cfg, queue, self.settings, force=True, now=self.now)
        self.assertEqual(len(first["scheduled"]), 1)
        self.assertEqual(len(second["scheduled"]), 0)
        self.assertEqual(len(queue), 1)

    def test_website_filter_ignores_unrelated_source_post(self):
        row = source_status("1170004", "2026-08-09T10:53:00+00:00", content="Just a normal source-account post")
        result, queue = self.run_with([row])
        self.assertEqual(result["matching"], 0)
        self.assertEqual(queue, [])

    def test_remove_after_must_be_before_next_retruth(self):
        settings = dict(self.settings, remove_after_minutes=15, repeat_every_minutes=15)
        row = source_status("1170005", "2026-08-09T10:53:00+00:00")
        result, queue = self.run_with([row], settings=settings)
        self.assertEqual(queue, [])
        self.assertEqual(result["skips"][0]["reason"], "Remove-after minutes must be less than the repeat interval.")

    def test_config_normalization_adds_auto_retruth_defaults(self):
        cfg = ts_core._normalize_config({"accounts": []})
        self.assertIn("auto_retruth", cfg)
        self.assertEqual(cfg["auto_retruth"]["source_order"], "newest")
        self.assertEqual(cfg["auto_retruth"]["category_filter"], "")
        self.assertEqual(cfg["auto_retruth"]["first_retruth_delay_minutes"], 10)
        self.assertEqual(cfg["auto_retruth"]["bulk_start_spacing_minutes"], 20)
        self.assertEqual(cfg["auto_retruth"]["repeat_every_minutes"], 15)
        self.assertEqual(cfg["auto_retruth"]["remove_after_minutes"], 10)
        self.assertEqual(cfg["auto_retruth"]["jitter_seconds"], 30)
        self.assertEqual(cfg["auto_retruth"]["cycle_hours"], 10)


    def test_bulk_detection_staggers_first_retruths_by_configured_gap(self):
        rows = [
            source_status("1170101", "2026-08-09T10:53:00+00:00"),
            source_status("1170102", "2026-08-09T10:53:00+00:00"),
            source_status("1170103", "2026-08-09T10:53:00+00:00"),
            source_status("1170104", "2026-08-09T10:53:00+00:00"),
        ]
        result, queue = self.run_with(rows)
        self.assertEqual(len(result["scheduled"]), 4)
        self.assertEqual(
            [item["at"] for item in queue],
            [
                "2026-08-09 11:03:00",
                "2026-08-09 11:23:00",
                "2026-08-09 11:43:00",
                "2026-08-09 12:03:00",
            ],
        )

    def test_oldest_first_does_not_pull_a_naturally_later_post_earlier(self):
        rows = [
            source_status("1170111", "2026-08-09T10:53:00+00:00"),
            source_status("1170112", "2026-08-09T11:43:00+00:00"),
        ]
        settings = dict(self.settings, source_order="oldest")
        result, queue = self.run_with(rows, settings=settings)
        self.assertEqual(len(result["scheduled"]), 2)
        self.assertEqual(queue[0]["status_id"], "1170111")
        self.assertEqual(queue[0]["at"], "2026-08-09 11:03:00")
        self.assertEqual(queue[1]["status_id"], "1170112")
        self.assertEqual(queue[1]["at"], "2026-08-09 11:53:00")

    def test_new_scan_continues_after_pending_bulk_first_start(self):
        existing = {
            "id": "oldslot",
            "type": "recurring_retruth",
            "status_id": "1170190",
            "account": "Secondary",
            "interval_min": 30,
            "jitter_sec": 0,
            "auto_unretruth_after_min": 10,
            "at": "2026-08-09 11:43:00",
            "end": "2026-08-09 20:53:00",
            "count_done": 0,
            "status": "pending",
            "auto_retruth": True,
            "auto_source_status_id": "1170190",
        }
        row = source_status("1170191", "2026-08-09T10:53:00+00:00")
        with patch.object(auto_retruth, "resolve_source_account", return_value=self.src), \
             patch.object(auto_retruth, "fetch_source_statuses", return_value=[row]):
            queue = [existing]
            result = auto_retruth.run_once(self.cfg, queue, self.settings, force=True, now=self.now)
        self.assertEqual(len(result["scheduled"]), 1)
        self.assertEqual(queue[-1]["at"], "2026-08-09 12:03:00")

    def test_bulk_stagger_skips_task_if_first_slot_would_cross_hard_cutoff(self):
        settings = dict(self.settings, cycle_hours=1, first_retruth_delay_minutes=0, bulk_start_spacing_minutes=40)
        rows = [
            source_status("1170121", "2026-08-09T10:53:00+00:00"),
            source_status("1170122", "2026-08-09T10:53:00+00:00"),
            source_status("1170123", "2026-08-09T10:53:00+00:00"),
        ]
        result, queue = self.run_with(rows, settings=settings)
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0]["at"], "2026-08-09 10:53:05")
        self.assertEqual(queue[1]["at"], "2026-08-09 11:33:05")
        self.assertTrue(any("staggered first retruth" in x["reason"] for x in result["skips"]))

    def test_newest_first_default_gives_latest_source_post_first_bulk_slot(self):
        rows = [
            source_status("old", "2026-08-09T10:43:00+00:00"),
            source_status("new", "2026-08-09T10:53:00+00:00"),
        ]
        result, queue = self.run_with(rows)
        self.assertEqual(result["source_order"], "newest")
        self.assertEqual([x["status_id"] for x in queue], ["new", "old"])
        self.assertLess(queue[0]["at"], queue[1]["at"])

    def test_oldest_first_option_reverses_bulk_source_order(self):
        rows = [
            source_status("old", "2026-08-09T10:43:00+00:00"),
            source_status("new", "2026-08-09T10:53:00+00:00"),
        ]
        settings = dict(self.settings, source_order="oldest")
        result, queue = self.run_with(rows, settings=settings)
        self.assertEqual(result["source_order"], "oldest")
        self.assertEqual([x["status_id"] for x in queue], ["old", "new"])

    def test_category_filter_schedules_only_selected_categories(self):
        rows = [
            source_status("politics", "2026-08-09T10:53:00+00:00"),
            source_status("world", "2026-08-09T10:52:00+00:00"),
        ]
        settings = dict(self.settings, category_filter="Politics")

        def fake_categories(status, website_filter, feed_index=None):
            if status["id"] == "politics":
                return (("Politics",), "https://thetruedefender.news/post/politics")
            return (("World",), "https://thetruedefender.news/post/world")

        with patch.object(auto_retruth, "_load_feed_category_index", return_value=({}, ["Politics", "World"])), \
             patch.object(auto_retruth, "categories_for_status", side_effect=fake_categories):
            result, queue = self.run_with(rows, settings=settings)

        self.assertEqual([x["status_id"] for x in queue], ["politics"])
        self.assertEqual(result["matching"], 1)
        self.assertEqual(result["category_filtered_out"], 1)
        self.assertEqual(queue[0]["auto_source_category"], "Politics")

    def test_multiple_category_filter_accepts_comma_separated_values(self):
        rows = [
            source_status("us", "2026-08-09T10:53:00+00:00"),
            source_status("world", "2026-08-09T10:52:00+00:00"),
            source_status("sports", "2026-08-09T10:51:00+00:00"),
        ]
        settings = dict(self.settings, category_filter="US News, World")

        mapping = {
            "us": (("US News",), "https://thetruedefender.news/post/us"),
            "world": (("World",), "https://thetruedefender.news/post/world"),
            "sports": (("Sports",), "https://thetruedefender.news/post/sports"),
        }
        with patch.object(auto_retruth, "_load_feed_category_index", return_value=({}, [])), \
             patch.object(auto_retruth, "categories_for_status", side_effect=lambda st, wf, fi=None: mapping[st["id"]]):
            result, queue = self.run_with(rows, settings=settings)

        self.assertEqual([x["status_id"] for x in queue], ["us", "world"])
        self.assertEqual(result["selected_categories"], ["US News", "World"])

    def test_rss_category_parser_maps_article_category(self):
        xml = """
        <rss><channel><item>
          <link>https://thetruedefender.news/post/example</link>
          <category>US News</category>
        </item></channel></rss>
        """
        index, known = auto_retruth._parse_feed_category_index(xml)
        self.assertEqual(index["https://thetruedefender.news/post/example"], ("US News",))
        self.assertEqual(known, ["US News"])

    def test_hard_cutoff_skips_retruth_if_removal_would_cross_end(self):
        item = {
            "id": "cutoff1",
            "type": "recurring_retruth",
            "status_id": "1170099",
            "account": "Secondary",
            "interval_min": 15,
            "jitter_sec": 0,
            "auto_unretruth_after_min": 10,
            "at": "2026-08-09 20:48:00",
            "end": "2026-08-09 20:53:00",
            "count_done": 12,
            "status": "pending",
        }
        queue = [item]
        now = datetime(2026, 8, 9, 20, 48)
        with patch.object(ts_core, "publish_retruth") as publish:
            ts_core._fire_recurring_retruth(self.cfg["accounts"][0], item, now, queue)
        publish.assert_not_called()
        self.assertEqual(item["status"], "done")
        self.assertEqual(len(queue), 1)



if __name__ == "__main__":
    unittest.main()
