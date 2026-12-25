"""Tests for the system-wide ``broadrelay`` CLI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from apple_news_relay import broadrelay as br


class BroadrelayTest(unittest.TestCase):
    def test_fmt_duration_and_when(self):
        self.assertEqual(br.fmt_duration(42), "42s")
        self.assertEqual(br.fmt_duration(120), "2m")
        self.assertEqual(br.fmt_duration(125), "2m 05s")
        self.assertEqual(br.fmt_duration(3720), "1h 02m")
        self.assertEqual(br.fmt_duration(50 * 3600), "2d 2h")
        self.assertEqual(br.fmt_when(None, now=1000), "never")
        self.assertEqual(br.fmt_when("1970-01-01T00:00:00Z", now=300), "5m ago")
        self.assertEqual(br.fmt_when("1970-01-01T00:10:00Z", now=0), "in 10m")

    def test_global_conn_flag_before_subcommand_is_preserved(self):
        args = br.build_parser().parse_args(["--port", "9999", "--relay", "http://x:1", "status"])
        br._normalize_conn_args(args)
        self.assertEqual(args.port, 9999)
        self.assertEqual(args.relay, "http://x:1")
        args2 = br.build_parser().parse_args(["status", "--port", "9123"])
        br._normalize_conn_args(args2)
        self.assertEqual(args2.port, 9123)
        self.assertIsNone(args2.relay)

    def test_status_online_and_offline(self):
        def fake_req(base, method, path, token=None, payload=None, timeout=10.0):
            if path == "/v1/status":
                return 200, {
                    "status": "ok", "version": "0.3.0", "uptime_seconds": 3600,
                    "news_app": {"running": True},
                    "account": {"detail": "News+ not active"},
                    "jobs": {"running": 0, "queued": 0, "warming": 0},
                    "harvester": {"passes": 42},
                }
            if path == "/v1/broadsheet":
                return 200, {"data": {
                    "enabled": True, "running": False, "poll_seconds": 15, "interval_seconds": 3600,
                    "active_run": None,
                    "volumes": [{
                        "mount_point": "/Volumes/CARD", "device": "/dev/disk4s1", "free_mb": 950.5,
                        "last_sync_at": "2026-12-25T02:00:00Z", "next_sync_at": "2026-12-25T03:00:00Z",
                        "last_result": {"ok": True, "sections": 8, "articles": 136,
                                        "articles_with_body": 69, "bodies_fetched": 39,
                                        "images": 721, "videos": 0, "seconds": 12.3, "news_nav": "ok"},
                    }],
                }}
            return 200, {"articles": 500, "articles_with_body": 90, "channels": 20, "topics": 15}

        args = SimpleNamespace(relay=None, port=8787, token=None, json=False)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = br.cmd_status(args, requester=fake_req, launchd_fn=lambda: {"loaded": True, "pid": "123", "state": "running"})
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("pid 123", text)
        self.assertIn("/Volumes/CARD", text)
        self.assertIn("721 images", text)

        def down_req(*a, **kw):
            raise urllib.error.URLError("connection refused")

        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc2 = br.cmd_status(args, requester=down_req, launchd_fn=lambda: {"loaded": False})
        self.assertEqual(rc2, 1)
        self.assertIn("unreachable", out2.getvalue())

        def manual_req(base, method, path, token=None, payload=None, timeout=10.0):
            if path == "/v1/status":
                return 200, {"status": "ok", "version": "0.3.0", "uptime_seconds": 60,
                             "news_app": {"running": True}, "account": {"detail": "free"},
                             "jobs": {"running": 0, "queued": 0, "warming": 0}, "harvester": {"passes": 1}}
            if path == "/v1/broadsheet":
                return 200, {"data": {
                    "enabled": False, "running": False, "poll_seconds": 15, "interval_seconds": 3600,
                    "active_run": None,
                    "volumes": [{"mount_point": "/Volumes/CARD", "device": "/dev/disk4s1",
                                 "free_mb": 500.0, "last_sync_at": None, "next_sync_at": None}],
                }}
            return 200, {"articles": 1, "articles_with_body": 1, "channels": 1, "topics": 1}

        out3 = io.StringIO()
        with redirect_stdout(out3):
            self.assertEqual(br.cmd_status(args, requester=manual_req, launchd_fn=lambda: {"loaded": True}), 0)
        self.assertIn("manual (no schedule)", out3.getvalue())
        self.assertIn("next: manual", out3.getvalue())

    def test_today_and_stats(self):
        def fake_req(base, method, path, token=None, payload=None, timeout=30.0):
            if path.startswith("/v1/today/refresh"):
                return 202, {"data": {"id": "job1", "state": "queued"}}
            if path.startswith("/v1/jobs/job1"):
                return 200, {"data": {"id": "job1", "state": "succeeded",
                                      "result": {"new_articles": 7, "pages_scrolled": 4,
                                                 "feed_reached": True, "seconds": 14.2}}}
            return 200, {"articles": 100, "articles_with_body": 20, "news_plus_articles": 5,
                         "sponsored_articles": 1, "channels": 8, "topics": 6,
                         "sections_tracked": 7, "placements": 200, "window_days": 14,
                         "top_channels": [{"name": "AP", "articles": 12}]}

        args = SimpleNamespace(relay=None, port=8787, token=None, pages=4, timeout=10, days=14, json=False)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(br.cmd_today(args, requester=fake_req), 0)
            self.assertEqual(br.cmd_stats(args, requester=fake_req), 0)
        self.assertIn("7 new articles", out.getvalue())
        self.assertIn("12  AP", out.getvalue())

    def test_logs_grep_and_tail(self):
        with tempfile.NamedTemporaryFile("w+", delete=False) as tf:
            tf.write("alpha\nbroadsheet one\nbeta\nbroadsheet two\n")
            path = tf.name
        try:
            args = SimpleNamespace(log=path, lines=1, follow=False, grep="broadsheet")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(br.cmd_logs(args), 0)
            self.assertEqual(out.getvalue(), "broadsheet two\n")
        finally:
            os.remove(path)

    def test_eject_guards_and_safe_order(self):
        calls = []

        def fake_run(cmd, cwd=None, **kw):
            calls.append((cmd, cwd))
            return subprocess.CompletedProcess(cmd, 0, "Disk /Volumes/CARD ejected\n", "")

        busy_req = lambda *a, **kw: (200, {"data": {"running": True, "volumes": [{"mount_point": "/Volumes/CARD"}]}})
        args = SimpleNamespace(relay=None, port=8787, token=None, volume=None, force=False)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(br.cmd_eject(args, requester=busy_req, runner=fake_run), 1)
        self.assertEqual(calls, [])

        multi_req = lambda *a, **kw: (200, {"data": {"running": False, "volumes": [
            {"mount_point": "/Volumes/A"}, {"mount_point": "/Volumes/B"}]}})
        with redirect_stderr(io.StringIO()):
            self.assertEqual(br.cmd_eject(args, requester=multi_req, runner=fake_run), 1)
        self.assertEqual(calls, [])

        one_req = lambda *a, **kw: (200, {"data": {"running": False, "volumes": [{"mount_point": "/Volumes/CARD"}]}})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(br.cmd_eject(args, requester=one_req, runner=fake_run), 0)
        self.assertEqual(calls, [(["sync"], None), (["diskutil", "eject", "/Volumes/CARD"], "/")])

    def test_progress_formatting_and_renderer(self):
        indet = br.format_progress({"phase": "refresh_today", "message": "Refreshing Today in News"}, 12.0, spinner_idx=1)
        self.assertEqual(indet, "/ Refreshing Today in News  0:12")
        det = br.format_progress({"phase": "images", "message": "Syncing images", "done": 10, "total": 40}, 65.0)
        self.assertEqual(det, "[######------------------]  25%  10/40  Syncing images  1:05")
        trunc = br.format_progress({"phase": "images", "message": "x" * 120, "done": 1, "total": 2}, 1.0, width=40)
        self.assertLessEqual(len(trunc), 39)
        self.assertTrue(trunc.endswith("..."))

        tty_buf = io.StringIO()
        r_tty = br.ProgressRenderer(stream=tty_buf, isatty=True)
        r_tty.update({"phase": "images", "message": "Syncing images", "done": 1, "total": 2})
        r_tty.finish()
        self.assertIn("\r\x1b[2K", tty_buf.getvalue())
        self.assertIn("50%", tty_buf.getvalue())

        pipe_buf = io.StringIO()
        r_pipe = br.ProgressRenderer(stream=pipe_buf, isatty=False)
        r_pipe.update({"phase": "images", "message": "Syncing images", "done": 1, "total": 4})
        r_pipe.update({"phase": "images", "message": "Syncing images", "done": 2, "total": 4})
        r_pipe.update({"phase": "writing", "message": "Writing articles", "done": 0, "total": 2})
        r_pipe.finish()
        self.assertEqual(pipe_buf.getvalue(), "  Syncing images...\n  Writing articles...\n")

    def test_start_stop_restart(self):
        cmds = []

        def fake_run(cmd, **kw):
            cmds.append(cmd)
            if cmd[:2] == ["launchctl", "print"]:
                return subprocess.CompletedProcess(cmd, 0, "\tstate = running\n\tpid = 42\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("apple_news_relay.broadrelay.time.sleep"), redirect_stdout(io.StringIO()):
            self.assertEqual(br.cmd_restart(SimpleNamespace(), runner=fake_run), 0)
            self.assertEqual(br.cmd_stop(SimpleNamespace(), runner=fake_run), 0)
        self.assertIn(["launchctl", "kickstart", "-k", "gui/%d/%s" % (os.getuid(), br.LABEL)], cmds)
        self.assertIn(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), br.LABEL)], cmds)


if __name__ == "__main__":
    unittest.main()
