from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import rss_autopost
import ts_core


def _item(guid: str, minutes_ago: int = 5) -> dict:
    return {
        "guid": guid,
        "link": f"https://thetruedefender.news/post/{guid}",
        "title": f"Title {guid}",
        "description": f"Caption for {guid}",
        "image": f"https://thetruedefender.news/storage/posts/{guid}-share.jpg",
        "published_at": datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
    }


class RssAutopostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.history = Path(self.tmp.name) / "rss_hist.json"
        self.posts_db = Path(self.tmp.name) / "rss_posts.json"
        self.hpatch = patch.object(rss_autopost, "HISTORY_FILE", self.history)
        self.dbpatch = patch.object(rss_autopost, "POSTS_DB_FILE", self.posts_db)
        self.hpatch.start()
        self.dbpatch.start()
        self.cfg = {"accounts": [{"name": "Main", "base_url": "https://truthsocial.com", "access_token": "tok"}]}
        self.settings = {
            "enabled": True, "dry_run": False, "feed_url": "https://x/rss",
            "max_posts_per_run": 3, "skip_older_than_hours": 48,
            "post_delay_min_seconds": 0, "post_delay_max_seconds": 0,
        }

    def tearDown(self):
        self.hpatch.stop()
        self.dbpatch.stop()
        self.tmp.cleanup()

    def test_compose_includes_caption_and_link(self):
        text = rss_autopost.compose_status(_item("a"), "{description}\n\n{link}", 500)
        self.assertIn("Caption for a", text)
        self.assertTrue(text.strip().endswith("https://thetruedefender.news/post/a"))

    def test_compose_trims_body_not_link(self):
        it = _item("a")
        it["description"] = "x" * 1000
        text = rss_autopost.compose_status(it, "{description}\n\n{link}", 200)
        self.assertLessEqual(len(text), 200)
        self.assertIn(it["link"], text)  # the link survives trimming

    def test_first_run_seeds_without_posting(self):
        items = [_item("a"), _item("b")]
        with patch.object(rss_autopost, "fetch_feed_items", return_value=items), \
             patch.object(ts_core, "publish_post") as publish:
            res = rss_autopost.run_once(self.cfg, self.settings, force=True)
        self.assertEqual(res["action"], "seeded")
        self.assertEqual(res["seeded"], 2)
        self.assertEqual(len(res["posted"]), 0)
        publish.assert_not_called()

    def test_posts_only_new_items_after_seed(self):
        first = [_item("a"), _item("b")]
        with patch.object(rss_autopost, "fetch_feed_items", return_value=first), \
             patch.object(ts_core, "publish_post") as publish:
            rss_autopost.run_once(self.cfg, self.settings, force=True)  # seed
            publish.assert_not_called()

            second = [_item("c"), _item("a"), _item("b")]  # "c" is new
            publish.return_value = {"id": "dm-c", "url": "https://truthsocial.com/x/c"}
            with patch.object(rss_autopost, "fetch_feed_items", return_value=second):
                res = rss_autopost.run_once(self.cfg, self.settings, force=True)
        self.assertEqual(len(res["posted"]), 1)
        self.assertEqual(res["posted"][0]["guid"], "c")
        publish.assert_called_once()

    def test_respects_max_posts_per_run(self):
        seed = [_item("seed")]
        with patch.object(rss_autopost, "fetch_feed_items", return_value=seed), \
             patch.object(ts_core, "publish_post", return_value={"id": "x"}):
            rss_autopost.run_once(self.cfg, self.settings, force=True)  # seed

        many = [_item(f"n{i}") for i in range(10)] + seed
        capped = dict(self.settings, max_posts_per_run=3)
        with patch.object(rss_autopost, "fetch_feed_items", return_value=many), \
             patch.object(ts_core, "publish_post", return_value={"id": "x"}) as publish:
            res = rss_autopost.run_once(self.cfg, capped, force=True)
        self.assertEqual(len(res["posted"]), 3)
        self.assertEqual(publish.call_count, 3)

    def test_skips_items_older_than_cutoff(self):
        seed = [_item("seed")]
        with patch.object(rss_autopost, "fetch_feed_items", return_value=seed), \
             patch.object(ts_core, "publish_post", return_value={"id": "x"}):
            rss_autopost.run_once(self.cfg, self.settings, force=True)  # seed

        old = _item("old", minutes_ago=60 * 100)  # ~4 days old
        fresh = _item("fresh", minutes_ago=10)
        with patch.object(rss_autopost, "fetch_feed_items", return_value=[old, fresh, seed[0]]), \
             patch.object(ts_core, "publish_post", return_value={"id": "x"}) as publish:
            res = rss_autopost.run_once(self.cfg, dict(self.settings, skip_older_than_hours=48), force=True)
        posted_guids = [p["guid"] for p in res["posted"]]
        self.assertIn("fresh", posted_guids)
        self.assertNotIn("old", posted_guids)
        self.assertEqual(publish.call_count, 1)

    def test_records_posted_id_and_date_to_db(self):
        seed = [_item("seed")]
        with patch.object(rss_autopost, "fetch_feed_items", return_value=seed), \
             patch.object(ts_core, "publish_post", return_value={"id": "x"}):
            rss_autopost.run_once(self.cfg, self.settings, force=True)  # seed

        new = [_item("story1"), seed[0]]
        with patch.object(rss_autopost, "fetch_feed_items", return_value=new), \
             patch.object(ts_core, "publish_post",
                          return_value={"id": "117999", "url": "https://truthsocial.com/@me/117999"}):
            rss_autopost.run_once(self.cfg, self.settings, force=True)

        db = rss_autopost.load_posts_db()
        self.assertEqual(len(db), 1)
        rec = db[0]
        self.assertEqual(rec["truth_status_id"], "117999")
        self.assertEqual(rec["truth_url"], "https://truthsocial.com/@me/117999")
        self.assertEqual(rec["article_url"], "https://thetruedefender.news/post/story1")
        self.assertTrue(rec["posted_at"])       # human-readable local date
        self.assertTrue(rec["posted_at_utc"])   # ISO UTC

    def test_disabled_does_nothing(self):
        with patch.object(rss_autopost, "fetch_feed_items") as fetch, \
             patch.object(ts_core, "publish_post") as publish:
            res = rss_autopost.run_once(self.cfg, dict(self.settings, enabled=False), force=False)
        self.assertEqual(res["action"], "disabled")
        fetch.assert_not_called()
        publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
