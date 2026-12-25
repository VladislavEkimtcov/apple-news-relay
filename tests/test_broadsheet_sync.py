"""Unit and integration tests for automatic G80 Broadsheet card sync."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from apple_news_relay.__main__ import _print_sync_run, cmd_sync_broadsheet
from apple_news_relay.actuator import ActuatorError, JobRunner, NewsApp
from apple_news_relay.api import EventHub, RelayApp, Request
from apple_news_relay.broadsheet_sync import (
    BroadsheetConfig,
    BroadsheetSyncer,
    BroadsheetVolume,
    DEFERRED_RETRY_SECONDS,
    is_broadsheet_card,
    parse_mount_output,
    safe_id,
)
from apple_news_relay.harvester import Harvester
from apple_news_relay.store import Store

from fixtures import NOW, FakeNews, anf_document

CH = "TchannelAAAAAAAAAAAAAAA"
TOPIC = "TtopicCCCCCCCCCCCCCCCCC"
FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 800


def aid(n: int) -> str:
    return "Astory%017d" % n


def make_card(root: str, exec_rel: str = "bin/broadsheet", app_id: str = "broadsheet") -> str:
    app_dir = os.path.join(root, "g80apps", "broadsheet")
    os.makedirs(app_dir, exist_ok=True)
    with open(os.path.join(app_dir, "app.json"), "w", encoding="utf-8") as f:
        json.dump({"id": app_id, "name": "Broadsheet", "exec": exec_rel}, f)
    if exec_rel and not os.path.isabs(exec_rel) and ".." not in exec_rel.split("/"):
        ep = os.path.join(app_dir, *exec_rel.split("/"))
        os.makedirs(os.path.dirname(ep), exist_ok=True)
        with open(ep, "wb") as f:
            f.write(b"\x7fELF")
    return root


class FakeNewsApp(NewsApp):
    def __init__(self, news: FakeNews):
        super().__init__(runner=None)
        self.news = news
        self.front = "com.apple.Terminal"
        self.calls = []
        self.no_window = False
        self.window_disappears_on_scroll = False
        self.switch_to_news_after_open = False

    def is_running(self):
        return True

    def front_bundle(self):
        return self.front

    def frontmost(self):
        return self.front

    def activate(self, bundle_id):
        self.calls.append(("activate", bundle_id))
        self.front = bundle_id

    def show_today(self):
        self.calls.append(("show_today",))
        if self.no_window:
            raise ActuatorError("News has no window")

    def new_window(self):
        self.calls.append(("new_window",))

    def check_for_new_stories(self):
        self.calls.append(("check",))

    def scroll_feed(self, pages=6, pause=0.8, attempts=2):
        self.calls.append(("scroll", pages))
        if self.window_disappears_on_scroll:
            raise ActuatorError("News has no window")
        return pages

    def open_tag(self, tag_id):
        self.calls.append(("open_tag", tag_id))
        self.news.add_article(aid(900), "Tag story", tag_id, published=NOW - 10)
        self.news.set_tag_feed(tag_id, [{"id": aid(900), "published": NOW - 10}])

    def open_article(self, article_id):
        self.calls.append(("open_article", article_id))
        self.news.add_document("Adoc" + article_id[-6:], anf_document("Body for " + article_id[-4:]))
        if self.switch_to_news_after_open:
            self.front = "com.apple.news"


class MountAndDetectionTest(unittest.TestCase):
    def test_parse_mount_output_filters_network_ro_and_system(self):
        sample = "\n".join([
            "/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)",
            "//vlad@BASTION._smb._tcp.local/H on /Volumes/BASTION._smb._tcp.local (smbfs, nodev, nosuid)",
            "/dev/disk3s5 on /Volumes/Data (apfs, local, journaled)",
            "/dev/disk4s1 on /Volumes/NO NAME (msdos, local, nodev, nosuid, noowners, noatime, fskit)",
            "/dev/disk5s1 on /Volumes/G80_RO (msdos, local, read-only)",
            "/dev/disk6s1 on /Volumes/HIDDEN (apfs, local, nobrowse)",
            "/dev/disk7s1 on /Volumes/MY USB (exfat, local, nodev, nosuid)",
        ])
        self.assertEqual(
            parse_mount_output(sample),
            [("/dev/disk4s1", "/Volumes/NO NAME"), ("/dev/disk7s1", "/Volumes/MY USB")],
        )

    def test_is_broadsheet_card_validation(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(is_broadsheet_card(td))
            bad_id = os.path.join(td, "bad_id")
            make_card(bad_id, app_id="durak")
            self.assertFalse(is_broadsheet_card(bad_id))

            traversal = os.path.join(td, "trav")
            make_card(traversal, exec_rel="../evil")
            self.assertFalse(is_broadsheet_card(traversal))

            no_bin = os.path.join(td, "nobin")
            app_dir = os.path.join(no_bin, "g80apps", "broadsheet")
            os.makedirs(app_dir)
            with open(os.path.join(app_dir, "app.json"), "w", encoding="utf-8") as f:
                json.dump({"id": "broadsheet", "exec": "bin/broadsheet"}, f)
            self.assertFalse(is_broadsheet_card(no_bin))

            good = os.path.join(td, "good")
            make_card(good)
            self.assertTrue(is_broadsheet_card(good))

    def test_safe_id_matches_c_rules(self):
        self.assertEqual(safe_id(""), "item")
        self.assertEqual(safe_id("Abc-123_z"), "Abc-123_z")
        self.assertEqual(safe_id("a/b:c é"), "a_b_c__")


class BroadsheetSyncerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.card = make_card(os.path.join(self.tmp.name, "NO NAME"))
        self.news = FakeNews()
        self.news.add_tag(CH, "The Daily Example", 2)
        self.news.add_tag(TOPIC, "Tech", 1)
        for n in range(1, 6):
            a_id = aid(n)
            self.news.add_article(a_id, "Headline %d" % n, CH, published=NOW - n * 60,
                                  asset="Adoc" + a_id[-6:])
        self.news.write_feed([
            {"kindId": "TOP_STORIES:DEFAULT", "items": [aid(1), aid(2), aid(3)]},
            {"kindId": "CUSTOM:TOPIC", "kind": "topic", "tagId": TOPIC, "items": [aid(4), aid(5)]},
        ])
        self.store = Store(":memory:")
        self.harvester = Harvester(self.store, self.news.paths)
        self.harvester.run_once(force=True)
        self.fake = FakeNewsApp(self.news)
        self.jobs = JobRunner(self.store, self.harvester, self.fake, pace=0.01, min_gap=0.0, warm_gap=0.0)
        self.jobs.start()
        self.now = NOW
        self.mounted = [BroadsheetVolume(self.card, "/dev/disk4s1")]
        self.downloads = []

    def tearDown(self):
        self.jobs.stop()
        self.news.close()
        self.tmp.cleanup()

    def _make_syncer(self, free_bytes=1024 * 1024 * 1024, interval=3600.0, fail_urls=()):
        def download(url):
            self.downloads.append(url)
            if url in fail_urls:
                raise OSError("boom")
            return FAKE_JPEG

        return BroadsheetSyncer(
            self.store,
            self.jobs,
            self.news.paths,
            config=BroadsheetConfig(enabled=True, poll_interval=0.05, interval=interval,
                                    per_section=10, max_fetch=10, today_pages=2, max_tags=2, min_free_mb=128),
            discover_fn=lambda: list(self.mounted),
            downloader=download,
            optimizer=lambda raw, max_dim: raw,
            disk_usage_fn=lambda p: SimpleNamespace(total=2 * 1024**3, used=1024**3, free=free_bytes),
            clock=lambda: self.now,
        )

    def test_sync_writes_bundle_prunes_stale_and_leaves_library_alone(self):
        # Pre-existing user library.json and unrelated card file must remain untouched.
        lib_path = os.path.join(self.card, "Documents", "broadsheet", "library.json")
        os.makedirs(os.path.dirname(lib_path), exist_ok=True)
        with open(lib_path, "w", encoding="utf-8") as f:
            f.write('{"read":["old"]}')

        news_dir = os.path.join(self.card, "Documents", "broadsheet", "news")
        os.makedirs(os.path.join(news_dir, "articles"), exist_ok=True)
        os.makedirs(os.path.join(news_dir, "images"), exist_ok=True)
        stale_art = os.path.join(news_dir, "articles", "stale.json")
        stale_img = os.path.join(news_dir, "images", "stale.jpg")
        stale_tmp = os.path.join(news_dir, "images", "partial.jpg.tmp")
        dot_file = os.path.join(news_dir, "images", "._keep.jpg")
        for p in (stale_art, stale_img, stale_tmp, dot_file):
            with open(p, "wb") as f:
                f.write(b"x" * 600)

        syncer = self._make_syncer()
        self.assertFalse(BroadsheetConfig().enabled)
        phases = []
        results = syncer.sync_once(respect_front=True, allow_new_window=False,
                                   on_progress=lambda info: phases.append(info.get("phase")))
        self.assertEqual(len(results), 1)
        self.assertIn("refresh_today", phases)
        self.assertIn("bodies", phases)
        self.assertIn("planning", phases)
        self.assertIn("writing", phases)
        self.assertIn("pruning", phases)
        r = results[0]
        self.assertTrue(r["ok"], r)
        self.assertGreaterEqual(r["articles"], 5)
        self.assertEqual(r["bodies_fetched"], 5)
        self.assertEqual(r["news_nav"], "ok")
        self.assertNotIn(("activate", "com.apple.Terminal"), self.fake.calls)

        with open(os.path.join(news_dir, "manifest.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["article_count"], r["articles"])
        with open(os.path.join(news_dir, "front.json"), encoding="utf-8") as f:
            front = json.load(f)
        self.assertTrue(front["sections"])
        self.assertTrue(os.path.isfile(os.path.join(news_dir, "articles", aid(1) + ".json")))
        self.assertFalse(os.path.exists(stale_art))
        self.assertFalse(os.path.exists(stale_img))
        self.assertFalse(os.path.exists(stale_tmp))
        self.assertTrue(os.path.exists(dot_file))
        with open(lib_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"read":["old"]}')

        # Running a second sync reuses already-cached images (no extra downloads).
        dl_before = len(self.downloads)
        r2 = syncer.sync_once(refresh_news=False)[0]
        self.assertTrue(r2["ok"])
        self.assertEqual(len(self.downloads), dl_before)

    def test_failed_image_refs_are_stripped(self):
        # Add a story with a thumbnail URL that fails to download.
        self.store._writer.execute(
            "UPDATE articles SET thumbnails = ? WHERE id = ?",
            (json.dumps([{"url": "https://example.invalid/fail.jpg", "width": 600, "height": 400}]), aid(1)),
        )
        self.store._writer.commit()
        syncer = self._make_syncer(fail_urls={"https://example.invalid/fail.jpg"})
        r = syncer.sync_once(refresh_news=False)[0]
        self.assertTrue(r["ok"])
        news_dir = os.path.join(self.card, "Documents", "broadsheet", "news")
        with open(os.path.join(news_dir, "front.json"), encoding="utf-8") as f:
            front = json.load(f)
        st = [s for sec in front["sections"] for s in sec["articles"] if s["id"] == aid(1)][0]
        self.assertNotIn("local_thumb", st)
        self.assertNotIn("local_image", st)
        # Stories with the same URL for thumb and hero reuse the downloaded file cleanly.
        st2 = [s for sec in front["sections"] for s in sec["articles"] if s["id"] == aid(2)][0]
        if st2.get("local_thumb"):
            self.assertEqual(st2["local_thumb"], st2.get("local_image"))
            self.assertTrue(os.path.isfile(os.path.join(news_dir, st2["local_thumb"])))

    def test_skips_navigation_when_news_is_in_front(self):
        self.fake.front = "com.apple.news"
        syncer = self._make_syncer(interval=3600.0)
        r = syncer.sync_once(respect_front=True, allow_new_window=False)[0]
        self.assertTrue(r["ok"])
        self.assertEqual(r["news_nav"], "skipped_news_in_front")
        self.assertEqual(self.fake.calls, [])
        st = syncer.status()["volumes"][0]
        # Deferred retry is much sooner than the full 1 h schedule.
        self.assertEqual(syncer._state[self.card]["next_sync_at"], self.now + DEFERRED_RETRY_SECONDS)
        self.assertIsNotNone(st["last_sync_at"])

    def test_no_window_does_not_open_new_window_and_falls_back_to_tags(self):
        self.fake.no_window = True
        syncer = self._make_syncer()
        r = syncer.sync_once(respect_front=True, allow_new_window=False)[0]
        self.assertTrue(r["ok"])
        self.assertFalse(r["feed_reached"])
        self.assertNotIn(("new_window",), self.fake.calls)
        self.assertIn(("check",), self.fake.calls)
        self.assertIn(("open_tag", TOPIC), self.fake.calls)
        self.assertGreaterEqual(r["tags_refreshed"], 1)
        # Immediate second sync skips recently-tried tag instead of waiting ~29s again.
        self.fake.calls.clear()
        r2 = syncer.sync_once(respect_front=True, allow_new_window=False)[0]
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["tags_refreshed"], 0)
        self.assertNotIn(("open_tag", TOPIC), self.fake.calls)

    def test_scroll_no_window_still_succeeds(self):
        self.fake.window_disappears_on_scroll = True
        job = self.jobs.submit("refresh_today", None, "normal", pages=2, allow_new_window=False)
        self.assertTrue(job.done.wait(10))
        self.assertEqual(job.state, "succeeded")
        self.assertFalse(job.result["feed_reached"])
        self.assertEqual(job.result["pages_scrolled"], 0)
        self.assertNotIn(("activate", "com.apple.Terminal"), self.fake.calls)

    def test_stops_fetching_if_user_switches_to_news_mid_sync(self):
        self.fake.switch_to_news_after_open = True
        syncer = self._make_syncer()
        r = syncer.sync_once(respect_front=True, allow_new_window=False)[0]
        self.assertTrue(r["ok"])
        self.assertEqual(r["news_nav"], "stopped_news_in_front")
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "open_article"]), 1)

    def test_low_free_space_guards(self):
        syncer = self._make_syncer(free_bytes=16 * 1024 * 1024)
        r = syncer.sync_once(refresh_news=False)[0]
        self.assertFalse(r["ok"])
        self.assertIn("nearly full", r["error"])

        self.store._writer.execute(
            "UPDATE articles SET thumbnails = ? WHERE id = ?",
            (json.dumps([{"url": "https://example.invalid/ok.jpg", "width": 600, "height": 400}]), aid(1)),
        )
        self.store._writer.commit()
        syncer2 = self._make_syncer(free_bytes=64 * 1024 * 1024)  # above 32 MB critical, below 128 MB reserve
        r2 = syncer2.sync_once(refresh_news=False)[0]
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["images"], 0)
        self.assertEqual(self.downloads, [])

    def test_manual_focus_news_activates_and_restores(self):
        syncer = self._make_syncer()
        r = syncer.sync_once(respect_front=False, allow_new_window=True, focus_news=True)[0]
        self.assertTrue(r["ok"])
        self.assertEqual(self.fake.calls[0], ("activate", "com.apple.news"))
        self.assertIn(("show_today",), self.fake.calls)
        self.assertIn(("check",), self.fake.calls)
        self.assertIn(("activate", "com.apple.Terminal"), self.fake.calls)
        self.assertEqual(self.fake.front, "com.apple.Terminal")

    def test_default_manual_mode_does_not_auto_sync(self):
        syncer = BroadsheetSyncer(
            self.store,
            self.jobs,
            self.news.paths,
            config=BroadsheetConfig(poll_interval=0.05, interval=0.1, per_section=5, max_fetch=0),
            discover_fn=lambda: list(self.mounted),
            downloader=lambda url: FAKE_JPEG,
            optimizer=lambda raw, max_dim: raw,
            disk_usage_fn=lambda p: SimpleNamespace(total=2 * 1024**3, used=1024**3, free=1024**3),
            clock=lambda: self.now,
        )
        syncer.start()
        try:
            time.sleep(0.25)
            self.assertIsNone(syncer.status()["last_run"])
            self.assertIsNone(syncer.status()["volumes"][0]["next_sync_at"])
            run = syncer.trigger(trigger="manual", refresh_news=False)
            self.assertTrue(run.done.wait(5.0))
            self.assertEqual(run.state, "succeeded")
        finally:
            syncer.stop()

    def test_watcher_initial_sync_schedule_and_replug(self):
        syncer = self._make_syncer(interval=600.0)
        syncer.start()
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if syncer.status()["last_run"] is not None:
                    break
                time.sleep(0.05)
            first = syncer.status()["last_run"]
            self.assertIsNotNone(first)
            self.assertEqual(first["trigger"], "detected")
            self.assertEqual(first["state"], "succeeded")

            # Advance past schedule -> triggers scheduled run.
            self.now += 601.0
            deadline = time.time() + 5.0
            while time.time() < deadline:
                lr = syncer.status()["last_run"]
                if lr and lr["id"] != first["id"]:
                    break
                time.sleep(0.05)
            second = syncer.status()["last_run"]
            self.assertEqual(second["trigger"], "scheduled")

            # Unplug and replug -> triggers another detected run without waiting.
            self.mounted = []
            time.sleep(0.15)
            self.mounted = [BroadsheetVolume(self.card, "/dev/disk4s1")]
            deadline = time.time() + 5.0
            while time.time() < deadline:
                lr = syncer.status()["last_run"]
                if lr and lr["id"] != second["id"]:
                    break
                time.sleep(0.05)
            third = syncer.status()["last_run"]
            self.assertEqual(third["trigger"], "detected")
        finally:
            syncer.stop()

    def test_api_endpoints_and_validation(self):
        disabled = RelayApp(self.store, self.harvester, self.jobs, self.news.paths, broadsheet=None)
        self.assertEqual(disabled.handle(Request("GET", "/v1/broadsheet", {}, b"", "127.0.0.1")).status, 200)
        self.assertEqual(disabled.handle(Request("POST", "/v1/broadsheet/sync", {}, b"", "127.0.0.1")).status, 503)

        syncer = self._make_syncer(interval=3600.0)
        syncer.start()
        try:
            app = RelayApp(self.store, self.harvester, self.jobs, self.news.paths, broadsheet=syncer)
            resp = app.handle(Request("POST", "/v1/broadsheet/sync?wait=10", {},
                                      json.dumps({"refresh_news": False}).encode(), "127.0.0.1"))
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.body_bytes())
            self.assertEqual(body["data"]["state"], "succeeded")

            self.assertEqual(
                app.handle(Request("POST", "/v1/broadsheet/sync", {},
                                   json.dumps({"per_section": 999}).encode(), "127.0.0.1")).status,
                400,
            )
            self.assertEqual(
                app.handle(Request("POST", "/v1/broadsheet/sync", {},
                                   json.dumps({"volume": self.tmp.name}).encode(), "127.0.0.1")).status,
                404,
            )
            self.mounted = []
            self.assertEqual(app.handle(Request("POST", "/v1/broadsheet/sync", {}, b"", "127.0.0.1")).status, 404)
        finally:
            syncer.stop()

    def test_cli_sync_broadsheet_polls_and_reports(self):
        calls = []

        def fake_req(base, method, path, token=None, payload=None, timeout=30.0):
            calls.append((method, path, payload))
            if method == "POST":
                return 202, {"data": {"id": "bs-1-1", "state": "queued"}}
            return 200, {"data": {"active_run": None, "last_run": {
                "id": "bs-1-1", "state": "succeeded",
                "results": [{"volume": self.card, "ok": True, "sections": 2, "articles": 5,
                             "articles_with_body": 5, "bodies_fetched": 2, "images": 3, "videos": 0,
                             "pruned_files": 1, "free_mb": 900.0, "seconds": 1.2, "news_nav": "ok"}],
            }}}

        args = SimpleNamespace(
            standalone=False, relay="http://127.0.0.1:8787", port=8787, token=None,
            volume=None, no_refresh=False, no_focus=False, respect_front=True, allow_new_window=False,
            per_section=15, max_fetch=40, max_videos=0, video_seconds=90, min_free_mb=128,
            timeout=10, json=False, db=":memory:",
        )
        with patch("apple_news_relay.__main__._relay_request", side_effect=fake_req), \
                patch("apple_news_relay.__main__.time.sleep"):
            rc = cmd_sync_broadsheet(args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], "POST")
        self.assertTrue(calls[0][2]["focus_news"])
        self.assertEqual(calls[1][0], "GET")
        self.assertEqual(_print_sync_run({"state": "failed", "error": "no card"}, False), 1)


if __name__ == "__main__":
    unittest.main()
