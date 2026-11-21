from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import ai_priority
import auto_retruth


class AIPriorityTests(unittest.TestCase):
    def setUp(self):
        # These schedules are expressed in UTC; isolate them from the test host's timezone.
        clock = patch.object(auto_retruth, "_local_naive", side_effect=lambda value=None:
            (value or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
            if (value is None or value.tzinfo is not None) else value)
        clock.start()
        self.addCleanup(clock.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.usage_file = Path(self.tmp.name) / "usage.json"
        self.usage_patch = patch.object(ai_priority, "USAGE_FILE", self.usage_file)
        self.usage_patch.start()
        self.settings = {
            "ai_priority_enabled": True,
            "ai_priority_model": "gpt-5-nano",
            "priority_critical_events": True,
            "us_critical_min_score": 98,
            "global_critical_min_score": 94,
            "suspected_terror_min_score": 90,
            "priority_trump": True,
            "trump_min_score": 82,
            "priority_breaking_politics": True,
            "politics_breaking_min_score": 92,
            "sports_normal_max_score": 35,
            "ai_breaking_threshold": 90,
            "ai_breaking_asap": True,
            "ai_asap_delay_minutes": 0,
            "ai_auto_reshuffle": True,
            "ai_queue_window_hours": 12,
            "bulk_start_spacing_minutes": 20,
        }

    def tearDown(self):
        self.usage_patch.stop()
        self.tmp.cleanup()

    def test_hard_priority_rules_keep_trump_above_routine_sports(self):
        trump = ai_priority.heuristic_score(
            "Trump comments on new proposal", "Routine update", ["Politics"], self.settings
        )
        trump = ai_priority._apply_hard_rules(trump, self.settings, trump)
        sports = ai_priority.heuristic_score(
            "Soccer club wins friendly match", "Final score", ["Sports"], self.settings
        )
        sports = ai_priority._apply_hard_rules(sports, self.settings, sports)
        self.assertGreaterEqual(trump["score"], 82)
        self.assertLessEqual(sports["score"], 35)
        self.assertGreater(trump["score"], sports["score"])

    def test_breaking_politics_gets_top_priority_floor(self):
        row = ai_priority.heuristic_score(
            "BREAKING: White House announces major executive order",
            "Developing now",
            ["Politics"],
            self.settings,
        )
        row = ai_priority._apply_hard_rules(row, self.settings, row)
        self.assertTrue(row["breaking"])
        self.assertTrue(row["politics"])
        self.assertGreaterEqual(row["score"], 92)


    def test_major_us_terror_attack_is_critical_and_asap(self):
        row = ai_priority.heuristic_score(
            "BREAKING: Terrorist attack in New York leaves multiple people killed",
            "Authorities respond after a major attack in Manhattan.",
            ["US News"],
            self.settings,
        )
        row = ai_priority._apply_hard_rules(row, self.settings, row)
        self.assertTrue(row["critical"])
        self.assertEqual(row["critical_type"], "us_terror")
        self.assertTrue(row["critical_asap"])
        self.assertGreaterEqual(row["score"], 99)

    def test_major_global_terror_attack_gets_global_critical_floor(self):
        row = ai_priority.heuristic_score(
            "Major terrorist bombing kills dozens in capital city",
            "Authorities report dozens of casualties after the attack.",
            ["World"],
            self.settings,
        )
        row = ai_priority._apply_hard_rules(row, self.settings, row)
        self.assertTrue(row["critical"])
        self.assertEqual(row["critical_type"], "global_terror")
        self.assertTrue(row["critical_asap"])
        self.assertGreaterEqual(row["score"], 96)

    def test_catastrophic_world_disaster_is_critical_but_small_quake_is_not(self):
        major = ai_priority.heuristic_score(
            "Massive earthquake kills 200 and causes widespread destruction",
            "Thousands evacuated after buildings collapsed.",
            ["World"],
            self.settings,
        )
        major = ai_priority._apply_hard_rules(major, self.settings, major)
        self.assertTrue(major["critical"])
        self.assertEqual(major["critical_type"], "global_major_disaster")
        self.assertGreaterEqual(major["score"], 94)
        self.assertTrue(major["critical_asap"])

        small = ai_priority.heuristic_score(
            "Small earthquake recorded offshore",
            "No damage or injuries reported.",
            ["World"],
            self.settings,
        )
        small = ai_priority._apply_hard_rules(small, self.settings, small)
        self.assertFalse(small["critical"])

    def test_severe_magnitude_earthquake_is_critical_without_casualty_count_yet(self):
        row = ai_priority.heuristic_score(
            "Magnitude 7.8 earthquake strikes populated region",
            "Authorities are assessing damage.",
            ["World"],
            self.settings,
        )
        row = ai_priority._apply_hard_rules(row, self.settings, row)
        self.assertTrue(row["critical"])
        self.assertEqual(row["critical_type"], "global_major_disaster")
        self.assertGreaterEqual(row["score"], 94)

    def test_suspected_terror_report_is_not_forced_to_emergency_asap(self):
        row = ai_priority.heuristic_score(
            "Possible terror motive investigated after New York explosion",
            "Officials say the motive is unconfirmed.",
            ["US News"],
            self.settings,
        )
        row = ai_priority._apply_hard_rules(row, self.settings, row)
        self.assertTrue(row["critical"])
        self.assertTrue(row["critical_suspected"])
        self.assertFalse(row["critical_asap"])
        self.assertGreaterEqual(row["score"], 90)

    def test_political_word_attack_does_not_trigger_terror_rule(self):
        row = ai_priority.heuristic_score(
            "Trump attacks Democrats over spending bill",
            "The president criticized the opposition during remarks.",
            ["Politics"],
            self.settings,
        )
        row = ai_priority._apply_hard_rules(row, self.settings, row)
        self.assertFalse(row["critical"])

    def test_openai_structured_scoring_records_tokens(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "output": [{"content": [{"type": "output_text", "text": json.dumps({
                "score": 88,
                "breaking": False,
                "topic": "politics",
                "reason": "Important current political development",
                "confidence": 91,
            })}]}],
            "usage": {"input_tokens": 210, "output_tokens": 38, "total_tokens": 248},
        }
        cfg = {"ai": {"provider": "openai", "api_key": "test-key", "api_url": "https://api.openai.test/v1/responses"}}
        with patch.object(ai_priority.requests, "post", return_value=response) as post:
            out = ai_priority.score_story(
                cfg,
                self.settings,
                title="Political headline",
                preview="Details",
                categories=["Politics"],
                created_at="2026-08-11T20:00:00Z",
                article_url="https://example.com/a",
            )
        self.assertEqual(out["source"], "openai")
        self.assertEqual(out["score"], 88)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        usage = ai_priority.usage_summary()
        self.assertEqual(usage["total_tokens"], 248)
        self.assertEqual(usage["total_calls"], 1)

    def test_api_failure_falls_back_to_local_rules(self):
        cfg = {"ai": {"provider": "openai", "api_key": "test-key", "api_url": "https://api.openai.test/v1/responses"}}
        with patch.object(ai_priority.requests, "post", side_effect=RuntimeError("offline")):
            out = ai_priority.score_story(
                cfg,
                self.settings,
                title="BREAKING: Trump announces major policy change",
                preview="Developing",
                categories=["Politics"],
                created_at="2026-08-11T20:00:00Z",
                article_url="https://example.com/a",
            )
        self.assertEqual(out["source"], "heuristic_fallback")
        self.assertGreaterEqual(out["score"], 96)
        self.assertIn("offline", out["error"])

    @staticmethod
    def _task(task_id: str, status_id: str, at: str, score: int, *, breaking=False, trump=False, count=0):
        return {
            "id": task_id,
            "type": "recurring_retruth",
            "status_id": status_id,
            "account": "Secondary",
            "interval_min": 15,
            "jitter_sec": 0,
            "auto_unretruth_after_min": 10,
            "at": at,
            "end": "2026-08-11 22:00:00",
            "count_done": count,
            "status": "pending",
            "auto_retruth": True,
            "auto_source_created_at": "2026-08-11 11:00:00",
            "ai_priority_score": score,
            "ai_priority_breaking": breaking,
            "ai_priority_trump": trump,
            "ai_priority_reason": "test",
        }

    def test_breaking_trump_jumps_asap_and_pushes_low_priority_to_later_slot(self):
        now = datetime(2026, 8, 11, 11, 0, 0)
        soccer = self._task("soc", "soccer", "2026-08-11 12:00:00", 20)
        normal = self._task("norm", "normal", "2026-08-11 12:20:00", 60)
        breaking = self._task("trump", "trump", "2026-08-11 14:00:00", 98, breaking=True, trump=True)
        queue = [soccer, normal, breaking]

        report = auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", now, self.settings)

        self.assertTrue(report["asap"])
        self.assertEqual(breaking["at"], "2026-08-11 11:00:05")
        times = sorted(auto_retruth.ts_core.parse_dt(x["at"]) for x in queue)
        self.assertTrue(all((b - a).total_seconds() >= 20 * 60 for a, b in zip(times, times[1:])))
        self.assertEqual(breaking["ai_queue_position"], 1)
        self.assertLess(auto_retruth.ts_core.parse_dt(breaking["at"]), auto_retruth.ts_core.parse_dt(normal["at"]))


    def test_confirmed_critical_disaster_jumps_asap_ahead_of_trump_and_sports(self):
        now = datetime(2026, 8, 11, 11, 0, 0)
        soccer = self._task("soc", "soccer", "2026-08-11 12:00:00", 20)
        trump = self._task("tr", "trump", "2026-08-11 12:20:00", 90, trump=True)
        disaster = self._task("dis", "disaster", "2026-08-11 14:00:00", 98, breaking=True)
        disaster["ai_priority_critical"] = True
        disaster["ai_priority_critical_type"] = "us_major_disaster"
        disaster["ai_priority_critical_asap"] = True
        queue = [soccer, trump, disaster]

        report = auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", now, self.settings)

        self.assertTrue(report["asap"])
        self.assertEqual(disaster["at"], "2026-08-11 11:00:05")
        self.assertEqual(disaster["ai_queue_position"], 1)
        times = sorted(auto_retruth.ts_core.parse_dt(x["at"]) for x in queue)
        self.assertTrue(all((b - a).total_seconds() >= 20 * 60 for a, b in zip(times, times[1:])))
        self.assertLess(auto_retruth.ts_core.parse_dt(disaster["at"]), auto_retruth.ts_core.parse_dt(trump["at"]))

    def test_suspected_critical_story_does_not_jump_asap(self):
        now = datetime(2026, 8, 11, 11, 0, 0)
        normal = self._task("norm", "normal", "2026-08-11 12:00:00", 60)
        suspected = self._task("sus", "suspected", "2026-08-11 14:00:00", 99, breaking=True)
        suspected["ai_priority_critical"] = True
        suspected["ai_priority_critical_suspected"] = True
        suspected["ai_priority_critical_asap"] = False
        queue = [normal, suspected]

        report = auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", now, self.settings)

        self.assertFalse(report["asap"])
        self.assertNotEqual(suspected["at"], "2026-08-11 11:00:05")

    def test_started_cycle_next_run_can_be_reshuffled_without_resetting_progress(self):
        now = datetime(2026, 8, 11, 11, 0, 0)
        active = self._task("active", "active", "2026-08-11 12:00:00", 10, count=1)
        breaking = self._task("trump", "trump", "2026-08-11 14:00:00", 98, breaking=True, trump=True)
        queue = [active, breaking]
        auto_retruth._reshuffle_ai_queue({}, queue, "Secondary", now, self.settings)
        self.assertEqual(active["count_done"], 1)
        self.assertIn("ai_queue_position", active)
        self.assertGreaterEqual(auto_retruth.ts_core.parse_dt(active["at"]), now)

    def test_run_once_high_priority_new_story_takes_earlier_existing_slot(self):
        cfg = {
            "accounts": [{
                "name": "Secondary",
                "base_url": "https://truthsocial.com",
                "access_token": "token",
            }],
            "ai": {"provider": "openai", "api_key": "test-key"},
        }
        settings = dict(self.settings)
        settings.update({
            "enabled": True,
            "dry_run": False,
            "source_account": "TheTrueDefender",
            "target_account": "Secondary",
            "website_filter": "thetruedefender.news",
            "category_filter": "",
            "source_order": "newest",
            "check_interval_minutes": 5,
            "max_source_posts": 40,
            "max_new_per_run": 10,
            "first_retruth_delay_minutes": 10,
            "bulk_start_spacing_minutes": 20,
            "repeat_every_minutes": 15,
            "remove_after_minutes": 10,
            "jitter_seconds": 0,
            "cycle_hours": 10,
            "schedule_existing_on_first_scan": True,
            "ai_breaking_asap": True,
            "ai_asap_delay_minutes": 0,
        })
        now = datetime(2026, 8, 11, 11, 0, 0)
        soccer = self._task("soc", "soccer", "2026-08-11 11:30:00", 20)
        soccer["end"] = "2026-08-11 21:00:00"
        row = {
            "id": "new-politics",
            "created_at": "2026-08-11T11:00:00+00:00",
            "content": "<p>Major political development https://thetruedefender.news/post/new</p>",
            "url": "https://truthsocial.com/@TheTrueDefender/new-politics",
            "uri": "https://truthsocial.com/users/TheTrueDefender/statuses/new-politics",
            "reblog": None,
            "in_reply_to_id": None,
        }
        source = {"id": "official-1", "acct": "TheTrueDefender"}
        history = Path(self.tmp.name) / "auto_history.json"
        high = {
            "score": 80, "breaking": False, "topic": "politics",
            "reason": "important politics", "confidence": 90,
            "trump": False, "politics": True, "sports": False, "source": "openai",
        }
        with patch.object(auto_retruth, "HISTORY_FILE", history), \
             patch.object(auto_retruth, "resolve_source_account", return_value=source), \
             patch.object(auto_retruth, "fetch_source_statuses", return_value=[row]), \
             patch.object(auto_retruth, "_load_feed_category_index", return_value=({}, [])), \
             patch.object(auto_retruth, "categories_for_status", return_value=(("Politics",), "https://thetruedefender.news/post/new")), \
             patch.object(auto_retruth, "_story_priority", return_value=high):
            queue = [soccer]
            result = auto_retruth.run_once(cfg, queue, settings, force=True, now=now)

        new_task = next(x for x in queue if x.get("status_id") == "new-politics")
        self.assertEqual(new_task["at"], "2026-08-11 11:30:00")
        self.assertEqual(soccer["at"], "2026-08-11 11:50:00")
        self.assertEqual(result["ai_reshuffle"]["top_status_id"], "new-politics")



if __name__ == "__main__":
    unittest.main()
