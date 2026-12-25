"""Command line: ``python3 -m apple_news_relay <command>``.

    serve            run the API (and the harvester, job runner, and Broadsheet card watcher)
    sync-broadsheet  force-refresh mounted G80 Broadsheet card(s) now
    harvest          copy the News cache into the database once and print a report
    doctor           check that everything the relay needs is reachable
    openapi          print the OpenAPI description
"""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import __version__
from .actuator import JobRunner, NewsApp
from .api import EventHub, RelayApp, serve
from .broadsheet_sync import BroadsheetConfig, BroadsheetSyncer, BroadsheetVolume, is_broadsheet_card
from .handoff import Handoff
from .harvester import Harvester
from .newscache import NewsPaths, read_entitlement
from .store import Store, default_path


def build(args) -> RelayApp:
    store = Store(args.db, section_window=getattr(args, "section_window_hours", 48.0) * 3600)
    events = EventHub()
    paths = NewsPaths()
    harvester = Harvester(store, paths, on_event=events.publish)
    jobs = JobRunner(store, harvester, NewsApp(), on_event=events.publish,
                     warm_gap=getattr(args, "warm_gap", 0.6),
                     pause_warm_in_front=getattr(args, "pause_warm_when_news_in_front", False))
    allow = [a for a in (args.allow or "").split(",") if a]
    handoff = None if getattr(args, "no_handoff", True) else Handoff(store, jobs.app, jobs, on_event=events.publish)
    broadsheet = None
    if not getattr(args, "no_broadsheet_sync", False):
        cfg = BroadsheetConfig(
            enabled=bool(getattr(args, "broadsheet_auto", False)),
            poll_interval=getattr(args, "broadsheet_poll", 15.0),
            interval=getattr(args, "broadsheet_interval", 3600.0),
            per_section=getattr(args, "broadsheet_per_section", 15),
            max_fetch=getattr(args, "broadsheet_max_fetch", 40),
            max_videos=getattr(args, "broadsheet_max_videos", 0),
            min_free_mb=getattr(args, "broadsheet_min_free_mb", 128),
            today_pages=getattr(args, "broadsheet_pages", 4),
            max_tags=getattr(args, "broadsheet_max_tags", 4),
        )
        broadsheet = BroadsheetSyncer(store, jobs, paths, config=cfg, on_event=events.publish)
    return RelayApp(store, harvester, jobs, paths, events, token=args.token or os.environ.get("NEWS_RELAY_TOKEN"),
                    allow=allow, handoff=handoff, broadsheet=broadsheet)


def port_holder(port: int) -> str:
    """Who listens on the port, as "pid 123 (Python)", for the log; "another program" if lsof can't tell."""
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fpc"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return "another program"
    pid = next((l[1:] for l in out.splitlines() if l.startswith("p")), None)
    cmd = next((l[1:] for l in out.splitlines() if l.startswith("c")), None)
    return "pid %s (%s)" % (pid, cmd) if pid else "another program"


def answering(port: int) -> bool:
    """Whether something already listens on the port here. Binding alone can't tell: with
    SO_REUSEADDR (HTTPServer sets it) macOS lets 127.0.0.1:8787 bind beside a relay on 0.0.0.0:8787."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def bind_when_free(app, host: str, port: int, wait: float = 5.0, sleep=time.sleep, holder=port_holder,
                   note_every: float = 600.0, taken=answering):
    """The server, once the port is free. A relay already serving (say one started in a terminal)
    keeps it: this one waits quietly, says so in the log now and every ten minutes, and takes over
    when that one stops, so launchd's KeepAlive never sees a crash to restart."""
    log = logging.getLogger("apple_news_relay")
    noted = None
    while True:
        try:
            if not taken(port):
                return serve(app, host, port)
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
        now = time.monotonic()
        if noted is None or now - noted >= note_every:
            log.warning("port %d is taken by %s; waiting for it to stop, then serving", port, holder(port))
            noted = now
        sleep(wait)


def cmd_serve(args) -> int:
    app = build(args)
    # SIGTERM (launchctl, kill) stops it cleanly, also while it waits for the port.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    # Bind before harvesting or running jobs: a second relay must not drive News while it waits.
    try:
        server = bind_when_free(app, args.host, args.port)
    except KeyboardInterrupt:
        return 0
    app.harvester.run_once(force=True)
    app.harvester.start(args.interval)
    app.jobs.start()
    if app.handoff:
        app.handoff.start()
    if app.broadsheet:
        app.broadsheet.start()
    keep_awake = None
    if args.keep_awake:
        keep_awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    bonjour = None
    if args.host not in ("127.0.0.1", "localhost", "::1") and not args.no_bonjour:
        # Lets clients on the LAN find the relay without configuration (_newsrelay._tcp).
        try:
            bonjour = subprocess.Popen(["dns-sd", "-R", "Apple News Relay", "_newsrelay._tcp", "local", str(args.port)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            bonjour = None
    logging.getLogger("apple_news_relay").info("listening on http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if app.broadsheet:
            app.broadsheet.stop()
        app.harvester.stop()
        for proc in (keep_awake, bonjour):
            if proc:
                proc.terminate()
    return 0


def _print_sync_run(run: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(run, indent=2))
    else:
        for r in run.get("results") or []:
            if r.get("ok"):
                print(
                    "%s: %d sections, %d articles (%d with body, %d fetched), %d images, %d videos, "
                    "pruned %d, %.1f MB free, %.1fs (nav=%s)"
                    % (
                        r.get("volume"), r.get("sections", 0), r.get("articles", 0),
                        r.get("articles_with_body", 0), r.get("bodies_fetched", 0),
                        r.get("images", 0), r.get("videos", 0), r.get("pruned_files", 0),
                        r.get("free_mb") or 0.0, r.get("seconds", 0.0), r.get("news_nav"),
                    )
                )
            else:
                print("%s: FAILED (%s)" % (r.get("volume"), r.get("error")), file=sys.stderr)
        if run.get("error") and not run.get("results"):
            print("Broadsheet sync failed: %s" % run["error"], file=sys.stderr)
    return 0 if run.get("state") == "succeeded" else 1


def _relay_request(base: str, method: str, path: str, token: str = None, payload: dict = None, timeout: float = 30.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def cmd_sync_broadsheet(args) -> int:
    from .broadrelay import ProgressRenderer

    renderer = ProgressRenderer(enabled=not args.json)
    if args.standalone:
        store = Store(args.db)
        paths = NewsPaths()
        harvester = Harvester(store, paths)
        harvester.run_once(force=True)
        jobs = JobRunner(store, harvester, NewsApp())
        jobs.start()
        cfg = BroadsheetConfig(
            enabled=False,
            per_section=args.per_section,
            max_fetch=args.max_fetch,
            max_videos=args.max_videos,
            video_seconds=args.video_seconds,
            min_free_mb=args.min_free_mb,
        )
        syncer = BroadsheetSyncer(store, jobs, paths, config=cfg)
        vols = None
        if args.volume:
            vp = os.path.abspath(args.volume)
            if not is_broadsheet_card(vp):
                print("No G80 Broadsheet installation found at %s" % vp, file=sys.stderr)
                jobs.stop()
                return 1
            vols = [BroadsheetVolume(mount_point=vp)]
        try:
            results = syncer.sync_once(
                volumes=vols,
                refresh_news=not args.no_refresh,
                respect_front=args.respect_front,
                focus_news=not args.no_focus,
                allow_new_window=args.allow_new_window or (not args.no_focus),
                on_progress=renderer.update,
            )
        finally:
            renderer.finish()
            jobs.stop()
        if not results:
            print("No G80 apps launcher card with Broadsheet installed is mounted.", file=sys.stderr)
            return 1
        ok = all(r.get("ok") for r in results)
        run = {"state": "succeeded" if ok else "failed", "results": results,
               "error": None if ok else "; ".join(r.get("error") or "failed" for r in results if not r.get("ok"))}
        return _print_sync_run(run, args.json)

    base = args.relay or ("http://127.0.0.1:%d" % args.port)
    token = args.token or os.environ.get("NEWS_RELAY_TOKEN")
    payload = {
        "refresh_news": not args.no_refresh,
        "respect_front": args.respect_front,
        "focus_news": not args.no_focus,
        "allow_new_window": args.allow_new_window or (not args.no_focus),
        "per_section": args.per_section,
        "max_fetch": args.max_fetch,
        "max_videos": args.max_videos,
        "video_seconds": args.video_seconds,
        "min_free_mb": args.min_free_mb,
    }
    if args.volume:
        payload["volume"] = os.path.abspath(args.volume)
    try:
        status, body = _relay_request(base, "POST", "/v1/broadsheet/sync", token=token, payload=payload, timeout=30.0)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw).get("detail") or raw
        except ValueError:
            detail = raw
        print("Relay error (%d): %s" % (e.code, detail), file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print("Could not reach relay daemon at %s (%s). Start it or pass --standalone." % (base, e.reason),
              file=sys.stderr)
        return 1

    run = body.get("data") or {}
    run_id = run.get("id")
    if status == 202 and run_id:
        renderer.update(run.get("progress") or {"phase": "starting", "message": "Starting sync (%s)" % run_id})
        deadline = time.monotonic() + args.timeout
        try:
            while time.monotonic() < deadline:
                time.sleep(0.4)
                try:
                    _, st_body = _relay_request(base, "GET", "/v1/broadsheet", token=token, timeout=15.0)
                except (urllib.error.URLError, ValueError) as e:
                    renderer.finish()
                    print("Lost connection while polling sync: %s" % e, file=sys.stderr)
                    return 1
                data = st_body.get("data") or {}
                active = data.get("active_run")
                last = data.get("last_run")
                if last and last.get("id") == run_id and last.get("state") in ("succeeded", "failed"):
                    run = last
                    break
                if active and active.get("id") == run_id:
                    renderer.update(active.get("progress"))
                elif active is None and last and last.get("state") in ("succeeded", "failed") and last.get("id") != run_id:
                    run = last
                    break
            else:
                renderer.finish()
                print("Stopped waiting after %ds; sync %s is still running in the daemon (check: broadrelay status)."
                      % (args.timeout, run_id), file=sys.stderr)
                return 1
        except KeyboardInterrupt:
            renderer.finish()
            print("Stopped watching %s; sync continues in the daemon." % run_id, file=sys.stderr)
            return 130
        finally:
            renderer.finish()
    return _print_sync_run(run, args.json)


def cmd_harvest(args) -> int:
    store = Store(args.db)
    report = Harvester(store).run_once(force=True)
    print(json.dumps(report.to_dict(), indent=2))
    return 1 if report.errors else 0


def cmd_doctor(args) -> int:
    paths = NewsPaths()
    checks = []

    def check(name, ok, detail=""):
        checks.append(ok)
        print("%s %-34s %s" % ("ok  " if ok else "FAIL", name, detail))

    check("News container readable", os.access(paths.container, os.R_OK), paths.container)
    check("article cache present", os.path.exists(paths.record_source("article-record-source")),
          paths.record_source("article-record-source"))
    check("Today feed database present", os.path.exists(paths.today_feed_db))
    check("asset store readable", os.access(paths.assets, os.R_OK))
    app = NewsApp()
    check("News.app running", app.is_running(), "(the relay launches it when needed)")
    try:
        front = app.frontmost()
        check("Accessibility / System Events", front is not None, "frontmost app: %s" % front)
    except Exception as e:  # noqa: BLE001
        check("Accessibility / System Events", False, str(e))
    ent = read_entitlement(paths)
    check("Apple News+ entitlement read", True, ent.detail)
    check("database writable", os.access(os.path.dirname(args.db) or ".", os.W_OK) or not os.path.exists(os.path.dirname(args.db)), args.db)
    return 0 if all(checks[:4]) else 1


def cmd_openapi(args) -> int:
    app = RelayApp.__new__(RelayApp)
    from .api import Router
    from .openapi import spec
    app.router = Router()
    RelayApp._routes(app)
    print(json.dumps(spec(app.router.routes), indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="apple-news-relay", description="A local JSON API over Apple News on a Mac.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--db", default=default_path(), help="database file (default: %(default)s)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("serve", help="run the API server")
    p.add_argument("--host", default="127.0.0.1", help="address to bind (0.0.0.0 for the LAN)")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--interval", type=float, default=5.0, help="seconds between harvest passes")
    p.add_argument("--token", help="require this bearer token (or set NEWS_RELAY_TOKEN)")
    p.add_argument("--allow", help="comma-separated client addresses or networks, e.g. 127.0.0.1,192.168.1.0/24")
    p.add_argument("--keep-awake", action="store_true", help="keep the Mac from idle-sleeping while serving")
    p.add_argument("--no-bonjour", action="store_true", help="don't advertise _newsrelay._tcp on the LAN")
    p.add_argument("--no-handoff", action="store_true",
                   help="don't watch which story News shows on this Mac (GET /v1/handoff stays empty)")
    p.add_argument("--warm-gap", type=float, default=0.6,
                   help="seconds between background story fetches that clients asked for ahead (default 0.6)")
    p.add_argument("--pause-warm-when-news-in-front", action="store_true",
                   help="hold background story fetches while News is the app in front on this Mac")
    p.add_argument("--section-window-hours", type=float, default=48.0,
                   help="how far back a section reaches into its topic's or publisher's feed (default 48)")
    p.add_argument("--no-broadsheet-sync", action="store_true",
                   help="disable /v1/broadsheet endpoints completely")
    p.add_argument("--broadsheet-auto", action="store_true",
                   help="automatically sync detected G80 Broadsheet cards on a schedule (off by default)")
    p.add_argument("--broadsheet-poll", type=float, default=15.0,
                   help="seconds between checking /Volumes for G80 Broadsheet cards (default 15)")
    p.add_argument("--broadsheet-interval", type=float, default=3600.0,
                   help="seconds between scheduled Broadsheet card refreshes (default 3600)")
    p.add_argument("--broadsheet-per-section", type=int, default=15,
                   help="stories per section written to Broadsheet cards (default 15)")
    p.add_argument("--broadsheet-max-fetch", type=int, default=40,
                   help="maximum missing story bodies to fetch in the background per sync (default 40)")
    p.add_argument("--broadsheet-max-videos", type=int, default=0,
                   help="maximum MP4 videos to transcode per card sync (default 0)")
    p.add_argument("--broadsheet-min-free-mb", type=int, default=128,
                   help="minimum free MB preserved on a Broadsheet card (default 128)")
    p.add_argument("--broadsheet-pages", type=int, default=4,
                   help="Today pages scrolled during Broadsheet background refresh (default 4)")
    p.add_argument("--broadsheet-max-tags", type=int, default=2,
                   help="section feeds opened in background when Today window is unreachable (default 2)")
    p.set_defaults(func=cmd_serve)
    sb = sub.add_parser("sync-broadsheet", help="force-refresh mounted G80 Broadsheet card(s)")
    sb.add_argument("--relay", help="relay daemon base URL (default: http://127.0.0.1:<port>)")
    sb.add_argument("--port", type=int, default=8787)
    sb.add_argument("--token", help="bearer token (or set NEWS_RELAY_TOKEN)")
    sb.add_argument("--volume", help="sync only this mounted G80 Broadsheet card path")
    sb.add_argument("--no-refresh", action="store_true", help="skip navigating News; write the current archive")
    sb.add_argument("--no-focus", action="store_true", help="don't bring News.app to the front while refreshing")
    sb.add_argument("--respect-front", action="store_true", help="skip navigating News if it is frontmost")
    sb.add_argument("--allow-new-window", action="store_true",
                    help="allow opening a News window if none is reachable on this Space")
    sb.add_argument("--per-section", type=int, default=15)
    sb.add_argument("--max-fetch", type=int, default=40)
    sb.add_argument("--max-videos", type=int, default=0)
    sb.add_argument("--video-seconds", type=int, default=90)
    sb.add_argument("--min-free-mb", type=int, default=128)
    sb.add_argument("--timeout", type=int, default=600, help="seconds to wait for the daemon sync (default 600)")
    sb.add_argument("--standalone", action="store_true", help="sync directly using --db without a running daemon")
    sb.add_argument("--json", action="store_true", help="print result as JSON")
    sb.set_defaults(func=cmd_sync_broadsheet)
    sub.add_parser("harvest", help="harvest once and print a report").set_defaults(func=cmd_harvest)
    sub.add_parser("doctor", help="check access to News and its cache").set_defaults(func=cmd_doctor)
    sub.add_parser("openapi", help="print the OpenAPI description").set_defaults(func=cmd_openapi)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
