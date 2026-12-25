"""System-wide ``broadrelay`` CLI for Apple News Relay and G80 Broadsheet cards.

Commands:
    status   show daemon health, jobs, archive, and mounted Broadsheet cards (default)
    refresh  force-refresh mounted G80 Broadsheet card(s) now
    cards    list mounted G80 Broadsheet cards and sync state
    today    refresh Apple News Today on the Mac via the relay
    stats    show archive statistics
    logs     view or follow ~/Library/Logs/apple-news-relay.log
    eject    safely sync and eject a mounted Broadsheet card (when idle)
    start    start the launchd relay agent
    stop     stop the launchd relay agent
    restart  restart the launchd relay agent
    doctor   check News cache, Accessibility, daemon, and mounted cards
    harvest  copy the News cache into the database once
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

LABEL = "io.github.vladislavekimtcov.apple-news-relay"
DEFAULT_LOG = os.path.expanduser("~/Library/Logs/apple-news-relay.log")
DEFAULT_PLIST = os.path.expanduser("~/Library/LaunchAgents/" + LABEL + ".plist")


def _domain() -> str:
    return "gui/%d" % os.getuid()


def _base_url(args) -> str:
    return (args.relay or ("http://127.0.0.1:%d" % args.port)).rstrip("/")


def _token(args) -> Optional[str]:
    return args.token or os.environ.get("NEWS_RELAY_TOKEN")


def relay_request(
    base: str,
    method: str,
    path: str,
    token: Optional[str] = None,
    payload: Optional[dict] = None,
    timeout: float = 30.0,
) -> Tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw else None


def _http_error_detail(err: urllib.error.HTTPError) -> str:
    raw = err.read().decode("utf-8", errors="replace")
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return str(obj.get("detail") or obj.get("title") or raw)
    except ValueError:
        pass
    return raw.strip() or str(err)


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        val = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if val.tzinfo is None:
        val = val.replace(tzinfo=dt.timezone.utc)
    return val.timestamp()


def fmt_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return "%ds" % s
    m, sec = divmod(s, 60)
    if m < 60:
        return "%dm %02ds" % (m, sec) if sec else "%dm" % m
    h, m = divmod(m, 60)
    if h < 48:
        return "%dh %02dm" % (h, m) if m else "%dh" % h
    d, h = divmod(h, 24)
    return "%dd %dh" % (d, h) if h else "%dd" % d


def fmt_when(ts: Optional[str], now: Optional[float] = None) -> str:
    epoch = _parse_iso(ts)
    if epoch is None:
        return "never"
    now = time.time() if now is None else now
    delta = epoch - now
    if abs(delta) < 10:
        return "now"
    if delta < 0:
        return "%s ago" % fmt_duration(-delta)
    return "in %s" % fmt_duration(delta)


_SPINNER = "|/-\\"


def format_progress(progress: Optional[Dict[str, Any]], elapsed: float, spinner_idx: int = 0,
                    width: int = 80) -> str:
    """Format a single-line progress bar or spinner for ``broadrelay refresh``."""
    info = progress or {}
    msg = str(info.get("message") or "Starting sync").strip()
    done = info.get("done")
    total = info.get("total")
    m, s = divmod(max(0, int(elapsed)), 60)
    clock = "%d:%02d" % (m, s)
    if isinstance(total, int) and total > 0 and isinstance(done, int):
        clamped = max(0, min(done, total))
        pct = int(round(100.0 * clamped / total))
        bar_w = 24
        filled = int(round(bar_w * clamped / total))
        bar = "#" * filled + "-" * (bar_w - filled)
        line = "[%s] %3d%%  %d/%d  %s  %s" % (bar, pct, clamped, total, msg, clock)
    else:
        spin = _SPINNER[spinner_idx % len(_SPINNER)]
        line = "%s %s  %s" % (spin, msg, clock)
    limit = max(20, width - 1)
    return line if len(line) <= limit else line[: limit - 3] + "..."


class ProgressRenderer:
    """Single-line updating progress bar on TTYs; phase-change lines when piped."""

    def __init__(self, stream=None, enabled: bool = True, isatty: Optional[bool] = None):
        self.stream = stream if stream is not None else sys.stdout
        self.enabled = enabled
        self.isatty = bool(self.stream.isatty()) if isatty is None else isatty
        self._start = time.monotonic()
        self._idx = 0
        self._last_key: Optional[Tuple[Any, Any]] = None
        self._dirty = False

    def update(self, progress: Optional[Dict[str, Any]]):
        if not self.enabled:
            return
        if not self.isatty:
            info = progress or {}
            key = (info.get("phase"), info.get("message"))
            if key != self._last_key and info.get("message"):
                self._last_key = key
                self.stream.write("  %s...\n" % info["message"])
                self.stream.flush()
            return
        width = shutil.get_terminal_size((80, 20)).columns
        line = format_progress(progress, time.monotonic() - self._start, self._idx, width=width)
        self._idx += 1
        self.stream.write("\r\x1b[2K" + line)
        self.stream.flush()
        self._dirty = True

    def finish(self):
        if not self.enabled or not self._dirty:
            return
        self.stream.write("\r\x1b[2K")
        self.stream.flush()
        self._dirty = False


def print_sync_run(run: dict, as_json: bool) -> int:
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


def _launchd_info(runner: Callable = subprocess.run) -> dict:
    try:
        res = runner(["launchctl", "print", "%s/%s" % (_domain(), LABEL)],
                     capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {"loaded": False}
    if res.returncode != 0:
        return {"loaded": False}
    info: dict = {"loaded": True}
    for line in (res.stdout or "").splitlines():
        s = line.strip()
        for key in ("state", "pid", "runs", "last exit code"):
            prefix = key + " = "
            if s.startswith(prefix):
                info[key] = s[len(prefix):]
    return info


def _format_card_block(vol: dict, now: float, scheduled: bool = True) -> str:
    lines = ["  %s (%s)" % (vol.get("mount_point"), vol.get("device") or "local")]
    free = vol.get("free_mb")
    free_str = "%.1f MB free" % free if free is not None else "free space unknown"
    next_s = fmt_when(vol.get("next_sync_at"), now) if (scheduled or vol.get("next_sync_at")) else "manual"
    lines.append("    last sync: %s  |  next: %s  |  %s"
                 % (fmt_when(vol.get("last_sync_at"), now), next_s, free_str))
    lr = vol.get("last_result")
    if isinstance(lr, dict) and lr.get("ok"):
        lines.append(
            "    bundle:    %d sections, %d articles (%d bodies, %d fetched), %d images, %d videos (%.1fs, nav=%s)"
            % (lr.get("sections", 0), lr.get("articles", 0), lr.get("articles_with_body", 0),
               lr.get("bodies_fetched", 0), lr.get("images", 0), lr.get("videos", 0),
               lr.get("seconds", 0.0), lr.get("news_nav"))
        )
    if vol.get("last_error"):
        lines.append("    error:     %s" % vol["last_error"])
    return "\n".join(lines)


def cmd_status(args, requester: Callable = relay_request, launchd_fn: Callable = _launchd_info) -> int:
    base = _base_url(args)
    token = _token(args)
    ld = launchd_fn()
    status_data = None
    bs_data = None
    stats_data = None
    err = None
    try:
        _, status_data = requester(base, "GET", "/v1/status", token=token, timeout=10.0)
        _, bs_resp = requester(base, "GET", "/v1/broadsheet", token=token, timeout=10.0)
        bs_data = (bs_resp or {}).get("data") or {}
        try:
            _, stats_data = requester(base, "GET", "/v1/stats?days=14", token=token, timeout=10.0)
        except Exception:
            stats_data = None
    except urllib.error.HTTPError as e:
        err = "HTTP %d: %s" % (e.code, _http_error_detail(e))
    except urllib.error.URLError as e:
        err = str(e.reason)

    if args.json:
        print(json.dumps({
            "relay": base,
            "reachable": status_data is not None,
            "error": err,
            "launchd": ld,
            "status": status_data,
            "broadsheet": bs_data,
            "stats": stats_data,
        }, indent=2))
        return 0 if status_data is not None else 1

    if status_data is None:
        ld_state = ld.get("state", "not loaded") if ld.get("loaded") else "not loaded"
        print("Relay:      unreachable at %s (%s)" % (base, err or "no response"))
        print("Launchd:    %s%s" % (ld_state, (" (pid %s)" % ld["pid"]) if ld.get("pid") else ""))
        return 1

    up = fmt_duration(status_data.get("uptime_seconds") or 0)
    pid_s = " (pid %s)" % ld["pid"] if ld.get("pid") else ""
    news_s = "running" if (status_data.get("news_app") or {}).get("running") else "stopped"
    acct = (status_data.get("account") or {}).get("detail") or "unknown"
    jobs = status_data.get("jobs") or {}
    harv = status_data.get("harvester") or {}
    print("Relay:      %s v%s%s  up %s  (%s)" % (status_data.get("status", "?"), status_data.get("version", "?"), pid_s, up, base))
    print("News.app:   %s  |  %s" % (news_s, acct))
    print("Jobs:       %d running, %d queued, %d warming  |  harvest passes: %d"
          % (jobs.get("running", 0), jobs.get("queued", 0), jobs.get("warming", 0), harv.get("passes", 0)))
    if stats_data:
        print("Archive:    %d articles (%d with body), %d channels, %d topics"
              % (stats_data.get("articles", 0), stats_data.get("articles_with_body", 0),
                 stats_data.get("channels", 0), stats_data.get("topics", 0)))

    print("")
    now = time.time()
    bs_data = bs_data or {}
    scheduled = bool(bs_data.get("enabled"))
    active = bs_data.get("active_run")
    if active:
        state_s = "syncing (%s, %s)" % (active.get("trigger"), active.get("id"))
    elif scheduled:
        state_s = "idle"
    else:
        state_s = "manual (no schedule)"
    sched_s = ("  |  poll %ds  |  every %s" % (int(bs_data.get("poll_seconds") or 0),
               fmt_duration(bs_data.get("interval_seconds") or 0))) if scheduled else ""
    print("Broadsheet: %s%s" % (state_s, sched_s))
    if active and isinstance(active.get("progress"), dict):
        started = _parse_iso(active.get("started_at"))
        elapsed = (now - started) if started is not None else 0.0
        print("  progress: %s" % format_progress(active["progress"], elapsed))
    vols = bs_data.get("volumes") or []
    if not vols:
        print("  no G80 Broadsheet card mounted")
    else:
        for v in vols:
            print(_format_card_block(v, now, scheduled=scheduled))
    return 0


def cmd_cards(args, requester: Callable = relay_request) -> int:
    base = _base_url(args)
    try:
        _, resp = requester(base, "GET", "/v1/broadsheet", token=_token(args), timeout=10.0)
    except urllib.error.HTTPError as e:
        print("Relay error (%d): %s" % (e.code, _http_error_detail(e)), file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print("Could not reach relay daemon at %s (%s)." % (base, e.reason), file=sys.stderr)
        return 1

    data = (resp or {}).get("data") or {}
    vols = data.get("volumes") or []
    if args.json:
        print(json.dumps(vols, indent=2))
        return 0
    if not vols:
        print("No G80 Broadsheet card mounted.")
        return 0
    now = time.time()
    scheduled = bool(data.get("enabled"))
    for v in vols:
        print(_format_card_block(v, now, scheduled=scheduled))
    return 0


def cmd_refresh(args) -> int:
    # Delegate to __main__.cmd_sync_broadsheet so both commands share identical behavior.
    from .__main__ import cmd_sync_broadsheet
    return cmd_sync_broadsheet(args)


def cmd_today(args, requester: Callable = relay_request) -> int:
    base = _base_url(args)
    token = _token(args)
    try:
        status, body = requester(base, "POST", "/v1/today/refresh?pages=%d" % args.pages,
                                 token=token, payload={}, timeout=30.0)
    except urllib.error.HTTPError as e:
        print("Relay error (%d): %s" % (e.code, _http_error_detail(e)), file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print("Could not reach relay daemon at %s (%s)." % (base, e.reason), file=sys.stderr)
        return 1

    job = (body or {}).get("data") or {}
    job_id = job.get("id")
    if status == 202 and job_id:
        if not args.json:
            print("Refreshing Today (%s)..." % job_id, flush=True)
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            remaining = max(1, min(30, int(deadline - time.monotonic())))
            try:
                _, poll = requester(base, "GET", "/v1/jobs/%s?wait=%d" % (job_id, remaining),
                                    token=token, timeout=remaining + 10.0)
            except urllib.error.URLError as e:
                print("Lost connection while waiting for job: %s" % e, file=sys.stderr)
                return 1
            job = (poll or {}).get("data") or {}
            if job.get("state") in ("succeeded", "failed", "cancelled"):
                break
        else:
            print("Timed out waiting for Today refresh %s after %ds." % (job_id, args.timeout), file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps(job, indent=2))
    elif job.get("state") == "succeeded":
        r = job.get("result") or {}
        print("Today refresh ok: %d new articles, %d pages scrolled, feed_reached=%s (%.1fs)"
              % (r.get("new_articles", 0), r.get("pages_scrolled", 0),
                 r.get("feed_reached"), r.get("seconds", 0.0)))
    else:
        print("Today refresh %s: %s" % (job.get("state"), job.get("error") or "unknown error"), file=sys.stderr)
    return 0 if job.get("state") == "succeeded" else 1


def cmd_stats(args, requester: Callable = relay_request) -> int:
    base = _base_url(args)
    try:
        _, s = requester(base, "GET", "/v1/stats?days=%d" % args.days, token=_token(args), timeout=15.0)
    except urllib.error.HTTPError as e:
        print("Relay error (%d): %s" % (e.code, _http_error_detail(e)), file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print("Could not reach relay daemon at %s (%s)." % (base, e.reason), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(s, indent=2))
        return 0
    print("Articles:   %d total  (%d with body, %d News+, %d sponsored)"
          % (s.get("articles", 0), s.get("articles_with_body", 0),
             s.get("news_plus_articles", 0), s.get("sponsored_articles", 0)))
    print("Taxonomy:   %d channels, %d topics, %d sections tracked, %d placements"
          % (s.get("channels", 0), s.get("topics", 0),
             s.get("sections_tracked", 0), s.get("placements", 0)))
    print("History:    oldest %s  |  first harvest %s"
          % (s.get("oldest_article_at") or "?", s.get("first_harvest_at") or "?"))
    top = (s.get("top_channels") or [])[:10]
    if top:
        print("\nTop channels (last %d days):" % s.get("window_days", args.days))
        for ch in top:
            print("  %4d  %s" % (ch.get("articles", 0), ch.get("name") or ch.get("id") or "?"))
    return 0


def cmd_logs(args) -> int:
    path = args.log
    if not os.path.isfile(path):
        print("Log file not found: %s" % path, file=sys.stderr)
        return 1
    if args.follow:
        if args.grep:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = [ln for ln in f if args.grep in ln][-args.lines:]
            sys.stdout.write("".join(lines))
            sys.stdout.flush()
            proc = subprocess.Popen(["tail", "-n", "0", "-f", path],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                assert proc.stdout is not None
                for ln in proc.stdout:
                    if args.grep in ln:
                        sys.stdout.write(ln)
                        sys.stdout.flush()
            except KeyboardInterrupt:
                pass
            finally:
                proc.terminate()
            return 0
        try:
            return subprocess.call(["tail", "-n", str(args.lines), "-f", path])
        except KeyboardInterrupt:
            return 0

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    if args.grep:
        lines = [ln for ln in lines if args.grep in ln]
    sys.stdout.write("".join(lines[-args.lines:]))
    return 0


def cmd_eject(args, requester: Callable = relay_request, runner: Callable = subprocess.run) -> int:
    base = _base_url(args)
    vols = []
    try:
        _, resp = requester(base, "GET", "/v1/broadsheet", token=_token(args), timeout=10.0)
        bs_data = (resp or {}).get("data") or {}
        if bs_data.get("running") and not args.force:
            print("A Broadsheet sync is currently running. Wait for it to finish before ejecting.",
                  file=sys.stderr)
            return 1
        vols = bs_data.get("volumes") or []
    except urllib.error.URLError:
        from .broadsheet_sync import discover_broadsheet_volumes
        vols = [{"mount_point": v.mount_point} for v in discover_broadsheet_volumes()]

    target = args.volume
    if target:
        target = os.path.abspath(target)
    elif len(vols) == 1:
        target = vols[0]["mount_point"]
    elif not vols:
        print("No G80 Broadsheet card mounted.", file=sys.stderr)
        return 1
    else:
        print("Multiple Broadsheet cards mounted; specify one:", file=sys.stderr)
        for v in vols:
            print("  %s" % v["mount_point"], file=sys.stderr)
        return 1

    print("Syncing and ejecting %s..." % target, flush=True)
    runner(["sync"], check=True)
    res = runner(["diskutil", "eject", target], cwd="/", capture_output=True, text=True)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout or "eject failed").strip()
        print("Eject failed: %s" % msg, file=sys.stderr)
        return 1
    print((res.stdout or "Ejected %s." % target).strip())
    return 0


def _print_launchd_state(runner: Callable = subprocess.run):
    info = _launchd_info(runner=runner)
    if not info.get("loaded"):
        print("not loaded")
        return
    parts = [info.get("state", "loaded")]
    if info.get("pid"):
        parts.append("pid %s" % info["pid"])
    if info.get("last exit code"):
        parts.append("last exit %s" % info["last exit code"])
    print("  ".join(parts))


def cmd_start(args, runner: Callable = subprocess.run) -> int:
    target = "%s/%s" % (_domain(), LABEL)
    if _launchd_info(runner=runner).get("loaded"):
        res = runner(["launchctl", "kickstart", target], capture_output=True, text=True)
    else:
        if not os.path.isfile(DEFAULT_PLIST):
            print("Relay launchd plist not found (%s). Run launchd/install.sh --persistent first." % DEFAULT_PLIST,
                  file=sys.stderr)
            return 1
        res = runner(["launchctl", "bootstrap", _domain(), DEFAULT_PLIST], capture_output=True, text=True)
    if res.returncode != 0:
        print((res.stderr or res.stdout or "failed to start").strip(), file=sys.stderr)
        return 1
    time.sleep(1.5)
    _print_launchd_state(runner=runner)
    return 0


def cmd_stop(args, runner: Callable = subprocess.run) -> int:
    target = "%s/%s" % (_domain(), LABEL)
    if not _launchd_info(runner=runner).get("loaded"):
        print("already stopped")
        return 0
    res = runner(["launchctl", "bootout", target], capture_output=True, text=True)
    if res.returncode != 0:
        print((res.stderr or res.stdout or "failed to stop").strip(), file=sys.stderr)
        return 1
    print("stopped %s" % LABEL)
    return 0


def cmd_restart(args, runner: Callable = subprocess.run) -> int:
    target = "%s/%s" % (_domain(), LABEL)
    if not _launchd_info(runner=runner).get("loaded"):
        return cmd_start(args, runner=runner)
    res = runner(["launchctl", "kickstart", "-k", target], capture_output=True, text=True)
    if res.returncode != 0:
        print((res.stderr or res.stdout or "failed to restart").strip(), file=sys.stderr)
        return 1
    time.sleep(2.0)
    _print_launchd_state(runner=runner)
    return 0


def cmd_doctor(args) -> int:
    from .__main__ import cmd_doctor as relay_doctor
    rc = relay_doctor(args)
    base = _base_url(args)
    try:
        _, st = relay_request(base, "GET", "/v1/status", token=_token(args), timeout=5.0)
        print("ok   %-34s %s v%s" % ("daemon reachable", base, (st or {}).get("version", "?")))
        _, bs = relay_request(base, "GET", "/v1/broadsheet", token=_token(args), timeout=5.0)
        vols = ((bs or {}).get("data") or {}).get("volumes") or []
        print("ok   %-34s %d mounted" % ("Broadsheet cards", len(vols)))
    except urllib.error.URLError as e:
        print("FAIL %-34s %s (%s)" % ("daemon reachable", base, e.reason))
    return rc


def cmd_harvest(args) -> int:
    from .__main__ import cmd_harvest as relay_harvest
    return relay_harvest(args)


def _add_conn_args(p: argparse.ArgumentParser):
    p.add_argument("--relay", default=argparse.SUPPRESS, help="relay daemon base URL (default: http://127.0.0.1:<port>)")
    p.add_argument("--port", type=int, default=argparse.SUPPRESS, help="relay daemon port (default: 8787)")
    p.add_argument("--token", default=argparse.SUPPRESS, help="bearer token (or set NEWS_RELAY_TOKEN)")


def _normalize_conn_args(args):
    if not hasattr(args, "relay"):
        args.relay = None
    if not hasattr(args, "port"):
        args.port = 8787
    if not hasattr(args, "token"):
        args.token = None


def build_parser() -> argparse.ArgumentParser:
    from . import __version__
    from .store import default_path

    common = argparse.ArgumentParser(add_help=False)
    _add_conn_args(common)

    parser = argparse.ArgumentParser(
        prog="broadrelay",
        description="Control the Apple News Relay daemon and G80 Broadsheet cards.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version="broadrelay (apple-news-relay %s)" % __version__)
    parser.add_argument("--db", default=default_path(), help="database file (for doctor/harvest/standalone)")
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", parents=[common], help="show daemon health and mounted Broadsheet cards")
    p_status.add_argument("--json", action="store_true", help="print result as JSON")
    p_status.set_defaults(func=cmd_status)

    p_refresh = sub.add_parser("refresh", parents=[common], help="force-refresh mounted G80 Broadsheet card(s)")
    p_refresh.add_argument("--volume", help="sync only this mounted G80 Broadsheet card path")
    p_refresh.add_argument("--fast", "--no-refresh", dest="no_refresh", action="store_true",
                           help="skip navigating News; write the current archive immediately")
    p_refresh.add_argument("--no-focus", action="store_true",
                           help="don't bring News.app to the front while refreshing")
    p_refresh.add_argument("--respect-front", action="store_true", help="skip navigating News if it is frontmost")
    p_refresh.add_argument("--allow-new-window", action="store_true",
                           help="allow opening a News window if none is reachable on this Space")
    p_refresh.add_argument("--per-section", type=int, default=15)
    p_refresh.add_argument("--max-fetch", type=int, default=40)
    p_refresh.add_argument("--max-videos", type=int, default=0)
    p_refresh.add_argument("--video-seconds", type=int, default=90)
    p_refresh.add_argument("--min-free-mb", type=int, default=128)
    p_refresh.add_argument("--timeout", type=int, default=600, help="seconds to wait for the daemon sync (default 600)")
    p_refresh.add_argument("--standalone", action="store_true", help="sync directly using --db without a running daemon")
    p_refresh.add_argument("--json", action="store_true", help="print result as JSON")
    p_refresh.set_defaults(func=cmd_refresh)

    p_cards = sub.add_parser("cards", parents=[common], help="list mounted G80 Broadsheet cards")
    p_cards.add_argument("--json", action="store_true", help="print result as JSON")
    p_cards.set_defaults(func=cmd_cards)

    p_today = sub.add_parser("today", parents=[common], help="refresh Apple News Today on the Mac")
    p_today.add_argument("--pages", type=int, default=4, help="feed pages to scroll (default 4)")
    p_today.add_argument("--timeout", type=int, default=120, help="seconds to wait (default 120)")
    p_today.add_argument("--json", action="store_true", help="print result as JSON")
    p_today.set_defaults(func=cmd_today)

    p_stats = sub.add_parser("stats", parents=[common], help="show archive statistics")
    p_stats.add_argument("--days", type=int, default=14, help="window in days for top channels (default 14)")
    p_stats.add_argument("--json", action="store_true", help="print result as JSON")
    p_stats.set_defaults(func=cmd_stats)

    p_logs = sub.add_parser("logs", help="view or follow the relay daemon log")
    p_logs.add_argument("-n", "--lines", type=int, default=40, help="number of lines to show (default 40)")
    p_logs.add_argument("-f", "--follow", action="store_true", help="stream new log lines")
    p_logs.add_argument("--grep", help="only show lines containing this substring")
    p_logs.add_argument("--log", default=DEFAULT_LOG, help="log file path (default: %(default)s)")
    p_logs.set_defaults(func=cmd_logs)

    p_eject = sub.add_parser("eject", parents=[common], help="safely sync and eject a mounted Broadsheet card")
    p_eject.add_argument("volume", nargs="?", help="mount path (optional when exactly one card is mounted)")
    p_eject.add_argument("--force", action="store_true", help="eject even if the daemon reports a sync running")
    p_eject.set_defaults(func=cmd_eject)

    sub.add_parser("start", help="start the launchd relay agent").set_defaults(func=cmd_start)
    sub.add_parser("stop", help="stop the launchd relay agent").set_defaults(func=cmd_stop)
    sub.add_parser("restart", help="restart the launchd relay agent").set_defaults(func=cmd_restart)
    sub.add_parser("doctor", parents=[common], help="check News cache, Accessibility, daemon, and cards").set_defaults(func=cmd_doctor)
    sub.add_parser("harvest", help="harvest the News cache into the database once").set_defaults(func=cmd_harvest)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _normalize_conn_args(args)
    if args.command is None:
        args.json = False
        return cmd_status(args)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
