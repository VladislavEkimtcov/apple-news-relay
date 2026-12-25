"""Automatic Broadsheet offline news sync for mounted G80 Apps launcher cards.

Watches writable local ``/Volumes/*`` mounts (SD cards and USB sticks; never SMB/NFS)
for a G80 apps launcher cartridge with Broadsheet installed (``g80apps/broadsheet/app.json``
plus its executable). When detected, and periodically afterwards on a schedule, fills
``<volume>/Documents/broadsheet/news/`` with the front page, full article bodies, and
resized JPEG images, then prunes stale bundle files.

Only pure Python 3.9+ stdlib is used; image resizing uses macOS ``/usr/bin/sips``
when available, and optional MP4 video transcoding uses ``ffmpeg``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import __version__, queries as Q
from .actuator import ARTICLE_ID, TAG_ID
from .newscache import read_entitlement

log = logging.getLogger(__name__)

NEWS_BUNDLE = "com.apple.news"
MOUNT_RE = re.compile(r"^(/dev/disk\S+)\s+on\s+(/Volumes/.+?)\s+\(([^)]*)\)$")
SYSTEM_VOLUMES = {"Macintosh HD", "Data", "Recovery", "Preboot", "VM", "Update"}
MIN_CRITICAL_FREE_BYTES = 32 * 1024 * 1024
MAX_PASSTHROUGH_JPEG_BYTES = 350_000
DEFERRED_RETRY_SECONDS = 300.0
ERROR_RETRY_SECONDS = 300.0
TAG_FALLBACK_COOLDOWN_SECONDS = 1800.0


@dataclass
class BroadsheetVolume:
    mount_point: str
    device: str = ""
    news_dir: str = ""

    def __post_init__(self):
        self.mount_point = os.path.abspath(self.mount_point)
        if not self.news_dir:
            self.news_dir = os.path.join(self.mount_point, "Documents", "broadsheet", "news")


@dataclass
class BroadsheetConfig:
    enabled: bool = False
    poll_interval: float = 15.0
    interval: float = 3600.0
    per_section: int = 15
    latest_count: int = 45
    saved_count: int = 45
    max_fetch: int = 40
    fetch_budget_seconds: float = 90.0
    today_pages: int = 4
    max_tags: int = 2
    max_videos: int = 0
    video_seconds: int = 90
    min_free_mb: int = 128
    image_workers: int = 8


@dataclass
class SyncRun:
    id: str
    trigger: str
    state: str = "queued"
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    results: List[dict] = field(default_factory=list)
    error: Optional[str] = None
    progress: Optional[Dict[str, Any]] = None
    options: Dict[str, Any] = field(default_factory=dict)
    done: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict:
        prog = self.progress
        return {
            "id": self.id,
            "trigger": self.trigger,
            "state": self.state,
            "started_at": Q.iso(self.started_at),
            "finished_at": Q.iso(self.finished_at),
            "progress": dict(prog) if prog else None,
            "results": self.results,
            "error": self.error,
        }


def safe_id(value: str) -> str:
    """Match g80-app-broadsheet's ``bs_safe_id`` (ASCII alnum, '-', '_'; else '_')."""
    if not value:
        return "item"
    out = "".join(c if ((ord(c) < 128 and c.isalnum()) or c in "-_") else "_" for c in value)
    return out or "item"


def _valid_rel_exec(rel: str) -> bool:
    if not rel or os.path.isabs(rel):
        return False
    parts = rel.replace("\\", "/").split("/")
    return all(p not in ("", ".", "..") for p in parts)


def is_broadsheet_card(volume_path: str) -> bool:
    """Return True if ``volume_path`` holds a G80 apps launcher Broadsheet installation."""
    if not volume_path:
        return False
    app_dir = os.path.join(volume_path, "g80apps", "broadsheet")
    manifest_path = os.path.join(app_dir, "app.json")
    try:
        if not os.path.isfile(manifest_path):
            return False
        with open(manifest_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict) or meta.get("id") != "broadsheet":
            return False
        rel_exec = meta.get("exec") or "bin/broadsheet"
        if not isinstance(rel_exec, str) or not _valid_rel_exec(rel_exec):
            return False
        exec_path = os.path.join(app_dir, *rel_exec.split("/"))
        return os.path.isfile(exec_path)
    except (OSError, ValueError):
        return False


def parse_mount_output(text: str) -> List[Tuple[str, str]]:
    """Extract writable local ``/dev/disk*`` mounts under ``/Volumes/`` from ``mount`` output."""
    out: List[Tuple[str, str]] = []
    for line in text.splitlines():
        m = MOUNT_RE.match(line.strip())
        if not m:
            continue
        device, mount_point, opts_raw = m.group(1), m.group(2), m.group(3)
        opts = {o.strip() for o in opts_raw.split(",") if o.strip()}
        if "local" not in opts or "read-only" in opts or "nobrowse" in opts:
            continue
        if os.path.basename(mount_point.rstrip("/")) in SYSTEM_VOLUMES:
            continue
        out.append((device, mount_point))
    return out


def discover_broadsheet_volumes(
    mount_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> List[BroadsheetVolume]:
    """Return all currently mounted writable local volumes with G80 Broadsheet installed."""
    try:
        res = mount_runner(["mount"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("broadsheet: failed to list mounts: %s", e)
        return []
    if res.returncode != 0:
        return []
    found: List[BroadsheetVolume] = []
    seen = set()
    for device, mount_point in parse_mount_output(res.stdout or ""):
        norm = os.path.abspath(mount_point)
        if norm in seen:
            continue
        if is_broadsheet_card(norm):
            seen.add(norm)
            found.append(BroadsheetVolume(mount_point=norm, device=device))
    return found


def _download_bytes(url: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "AppleNewsRelayBroadsheet/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_sips_props(text: str) -> Dict[str, str]:
    props: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            props[k.strip()] = v.strip()
    return props


def optimize_image(raw: bytes, max_dim: int, quality: int = 82) -> bytes:
    """Resize/convert image bytes to JPEG using macOS ``sips`` without upscaling."""
    if not raw:
        raise ValueError("empty image")
    sips = shutil.which("sips")
    if not sips:
        if raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return raw
        raise ValueError("unsupported image format without sips")
    with tempfile.TemporaryDirectory(prefix="anr-img-") as td:
        src = os.path.join(td, "in")
        dst = os.path.join(td, "out.jpg")
        with open(src, "wb") as f:
            f.write(raw)
        info = subprocess.run(
            [sips, "-g", "pixelWidth", "-g", "pixelHeight", "-g", "format", src],
            capture_output=True, text=True, timeout=15,
        )
        if info.returncode != 0:
            raise ValueError("sips inspect failed: %s" % (info.stderr or info.stdout).strip()[:120])
        props = _parse_sips_props(info.stdout or "")
        try:
            w = int(float(props.get("pixelWidth", "0")))
            h = int(float(props.get("pixelHeight", "0")))
        except ValueError:
            w = h = 0
        fmt = props.get("format", "").lower()
        needs_resize = max(w, h) > max_dim
        if fmt == "jpeg" and not needs_resize and len(raw) <= MAX_PASSTHROUGH_JPEG_BYTES and raw.startswith(b"\xff\xd8\xff"):
            return raw
        cmd = [sips]
        if needs_resize:
            cmd += ["-Z", str(max_dim)]
        cmd += ["-s", "format", "jpeg", "-s", "formatOptions", str(quality), src, "--out", dst]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode != 0 or not os.path.isfile(dst):
            raise ValueError("sips convert failed: %s" % (res.stderr or res.stdout).strip()[:120])
        with open(dst, "rb") as f:
            out = f.read()
        if not out.startswith(b"\xff\xd8\xff"):
            raise ValueError("sips did not produce JPEG bytes")
        return out


def transcode_video(url: str, out_path: str, max_secs: int = 90) -> bool:
    """Transcode a video URL to G80-friendly H.264 Baseline MP4 using ``ffmpeg``."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    tmp = out_path + ".tmp.mp4"
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", url,
        "-t", str(max_secs),
        "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.0",
        "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "26",
        "-vf", "scale='min(854,iw)':-2",
        "-c:a", "aac", "-ac", "2", "-ar", "44100", "-b:a", "96k",
        "-movflags", "+faststart",
        tmp,
    ]
    try:
        res = subprocess.run(cmd, timeout=180, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 4096:
            os.replace(tmp, out_path)
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    return False


def write_json_atomic(path: str, obj: dict, fsync: bool = False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _write_bytes_atomic(path: str, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _prune_dir(folder: str, keep_names: set, exts: Tuple[str, ...]) -> int:
    if not os.path.isdir(folder):
        return 0
    removed = 0
    for name in os.listdir(folder):
        if name.startswith("._"):
            continue
        p = os.path.join(folder, name)
        if not os.path.isfile(p):
            continue
        if name.endswith(".tmp") or (name.lower().endswith(exts) and name not in keep_names):
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
    return removed


def build_front_bundle(
    store,
    entitled: bool,
    per_section: int = 15,
    latest_n: int = 45,
    saved_n: int = 45,
) -> Tuple[List[dict], Dict[str, dict]]:
    """Build Broadsheet's sections list and article detail map straight from ``Store``."""
    conn = store.read()
    sections: List[dict] = []
    sec_rows = conn.execute(
        "SELECT * FROM sections WHERE position IS NOT NULL ORDER BY position, title"
    ).fetchall()
    for row in sec_rows:
        if row["promotional"]:
            continue
        items = Q.section_ids(conn, row["slug"]) or [(i, "today") for i in Q.loads(row["article_ids"], [])]
        if per_section <= 0 or not items:
            continue
        arts, _ = Q.section_page(conn, row["slug"], items, entitled, False, per_section, None)
        if arts:
            sections.append({"id": row["slug"], "title": row["title"], "articles": arts})

    if saved_n > 0:
        srows = conn.execute(
            "SELECT article_id, saved_at FROM saved WHERE removed_at IS NULL ORDER BY saved_at DESC LIMIT ?",
            (saved_n,),
        ).fetchall()
        sknown = Q.get_article_rows(conn, [r[0] for r in srows])
        saved_arts = [Q.article_summary(sknown[r[0]], entitled) for r in srows if r[0] in sknown]
        if saved_arts:
            sections.append({"id": "saved", "title": "Saved", "articles": saved_arts})

    if latest_n > 0:
        lrows, _ = Q.list_articles(conn, Q.ArticleFilter(include_ads=False), entitled, "-published_at", latest_n, None)
        latest_arts = [Q.article_summary(r, entitled) for r in lrows]
        if latest_arts:
            sections.append({"id": "latest", "title": "Latest", "articles": latest_arts})

    story_ids: List[str] = []
    seen = set()
    for sec in sections:
        for st in sec.get("articles") or []:
            sid = st.get("id")
            if sid and sid not in seen:
                seen.add(sid)
                story_ids.append(sid)

    known = Q.get_article_rows(conn, story_ids)
    articles: Dict[str, dict] = {}
    for sid in story_ids:
        row = known.get(sid)
        if row is not None:
            articles[sid] = Q.article_detail(conn, store, row, entitled, False)
    return sections, articles


def _prioritize_missing_ids(sections: Sequence[dict]) -> List[str]:
    """Return unique story IDs lacking a body, prioritizing Top Stories and free articles."""
    ordered = sorted(
        sections,
        key=lambda s: (0 if s.get("id") == "top-stories" else 2 if s.get("id") == "latest" else 1),
    )
    free_ids: List[str] = []
    paid_ids: List[str] = []
    seen = set()
    for sec in ordered:
        for st in sec.get("articles") or []:
            sid = st.get("id")
            if not sid or sid in seen or not ARTICLE_ID.match(sid):
                continue
            seen.add(sid)
            if st.get("completeness") != "summary":
                continue
            if st.get("access") == "news_plus":
                paid_ids.append(sid)
            else:
                free_ids.append(sid)
    return free_ids + paid_ids


def _pick_thumb_url(story: dict) -> Tuple[Optional[str], Optional[str]]:
    thumbs = story.get("thumbnails") or []
    thumb_url = None
    for t in sorted(thumbs, key=lambda x: x.get("width") or 0):
        if (t.get("width") or 0) >= 420 and t.get("url"):
            thumb_url = t["url"]
            break
    if not thumb_url and thumbs:
        thumb_url = thumbs[-1].get("url")
    hero_url = (story.get("image") or {}).get("url") or thumb_url
    return thumb_url, hero_url


class BroadsheetSyncer:
    """Watches mounted G80 Broadsheet cards and keeps their offline news bundle fresh."""

    def __init__(
        self,
        store,
        jobs,
        paths=None,
        config: Optional[BroadsheetConfig] = None,
        on_event: Optional[Callable[[str, dict], None]] = None,
        discover_fn: Optional[Callable[[], List[BroadsheetVolume]]] = None,
        downloader: Callable[[str], bytes] = _download_bytes,
        optimizer: Callable[[bytes, int], bytes] = optimize_image,
        transcoder: Callable[[str, str, int], bool] = transcode_video,
        disk_usage_fn: Callable[[str], Any] = shutil.disk_usage,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.jobs = jobs
        self.paths = paths
        self.config = config or BroadsheetConfig()
        self.on_event = on_event or (lambda kind, data: None)
        self._discover = discover_fn or discover_broadsheet_volumes
        self._download = downloader
        self._optimize = optimizer
        self._transcode = transcoder
        self._disk_usage = disk_usage_fn
        self._clock = clock

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state: Dict[str, dict] = {}
        self._active_run: Optional[SyncRun] = None
        self._pending_run: Optional[SyncRun] = None
        self._last_run: Optional[SyncRun] = None
        self._run_seq = 0
        self._entitlement = (0.0, None)
        self._tag_tried: Dict[str, float] = {}

    def entitled(self) -> bool:
        if self.paths is None:
            return False
        checked, value = self._entitlement
        now = self._clock()
        if value is None or now - checked > 300:
            value = read_entitlement(self.paths)
            self._entitlement = (now, value)
        return value.news_plus

    def start(self) -> threading.Thread:
        self._stop.clear()
        self._wake.set()  # Check immediately on daemon start.
        self._thread = threading.Thread(target=self._loop, name="broadsheet-sync", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout: float = 10.0):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def status(self) -> dict:
        volumes = self._discover()
        with self._lock:
            self._reconcile_locked(volumes, self._clock())
            items = []
            for vol in volumes:
                st = self._state.get(vol.mount_point, {})
                try:
                    free_mb = round(self._disk_usage(vol.mount_point).free / (1024 * 1024), 1)
                except OSError:
                    free_mb = None
                items.append({
                    "mount_point": vol.mount_point,
                    "device": vol.device,
                    "news_dir": vol.news_dir,
                    "free_mb": free_mb,
                    "last_sync_at": Q.iso(st.get("last_sync_at")),
                    "last_attempt_at": Q.iso(st.get("last_attempt_at")),
                    "next_sync_at": Q.iso(st.get("next_sync_at")) if self.config.enabled else None,
                    "last_result": st.get("last_result"),
                    "last_error": st.get("last_error"),
                })
            active = self._active_run.to_dict() if self._active_run else None
            last = self._last_run.to_dict() if self._last_run else None
            running = self._active_run is not None
        return {
            "enabled": self.config.enabled,
            "running": running,
            "poll_seconds": self.config.poll_interval,
            "interval_seconds": self.config.interval,
            "volumes": items,
            "active_run": active,
            "last_run": last,
        }

    def trigger(self, trigger: str = "manual", volume: Optional[str] = None, **options) -> SyncRun:
        """Queue an immediate Broadsheet sync on the watcher thread (or coalesce with a pending one)."""
        with self._lock:
            if self._pending_run is not None:
                return self._pending_run
            if self._active_run is not None and self._active_run.trigger == "manual" and not options.get("force_new"):
                return self._active_run
            self._run_seq += 1
            opts = dict(options)
            if volume:
                opts["volume"] = os.path.abspath(volume)
            run = SyncRun(id="bs-%d-%d" % (int(self._clock()), self._run_seq), trigger=trigger, options=opts)
            self._pending_run = run
        self._wake.set()
        return run

    def sync_once(
        self,
        volumes: Optional[Sequence[BroadsheetVolume]] = None,
        refresh_news: bool = True,
        respect_front: bool = True,
        allow_new_window: bool = False,
        focus_news: bool = False,
        per_section: Optional[int] = None,
        max_fetch: Optional[int] = None,
        max_videos: Optional[int] = None,
        video_seconds: Optional[int] = None,
        min_free_mb: Optional[int] = None,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[dict]:
        """Run one full sync pass synchronously over ``volumes`` (or all detected Broadsheet cards)."""
        target_vols = list(volumes) if volumes is not None else self._discover()
        if not target_vols:
            return []
        report = on_progress or (lambda info: None)
        now = self._clock()
        with self._lock:
            self._reconcile_locked(target_vols, now)

        nav_result = {"news_nav": "skipped", "feed_reached": None, "pages_scrolled": 0,
                      "tags_refreshed": 0, "bodies_fetched": 0, "error": None}
        if refresh_news:
            nav_result = self._refresh_news(
                target_vols[0],
                respect_front=respect_front,
                allow_new_window=allow_new_window,
                focus_news=focus_news,
                per_section=self.config.per_section if per_section is None else per_section,
                max_fetch=self.config.max_fetch if max_fetch is None else max_fetch,
                on_progress=report,
            )

        results: List[dict] = []
        for vol in target_vols:
            if self._stop.is_set():
                break
            res = self._sync_volume(
                vol,
                nav_result=nav_result,
                per_section=self.config.per_section if per_section is None else per_section,
                max_videos=self.config.max_videos if max_videos is None else max_videos,
                video_seconds=self.config.video_seconds if video_seconds is None else video_seconds,
                min_free_mb=self.config.min_free_mb if min_free_mb is None else min_free_mb,
                on_progress=report,
            )
            results.append(res)
            self._record_outcome(vol, res, nav_result.get("news_nav") == "skipped_news_in_front")
        return results

    def _reconcile_locked(self, volumes: Sequence[BroadsheetVolume], now: float) -> List[BroadsheetVolume]:
        present = {v.mount_point: v for v in volumes}
        for path in list(self._state.keys()):
            vol = present.get(path)
            if vol is None or self._state[path].get("device") != vol.device:
                log.info("broadsheet: card removed %s", path)
                self._state.pop(path, None)
        newly_seen: List[BroadsheetVolume] = []
        for vol in volumes:
            if vol.mount_point not in self._state:
                log.info("broadsheet: detected G80 card at %s (%s)", vol.mount_point, vol.device or "local")
                self._state[vol.mount_point] = {
                    "device": vol.device,
                    "last_attempt_at": None,
                    "last_sync_at": None,
                    "last_result": None,
                    "last_error": None,
                    "next_sync_at": now,
                }
                newly_seen.append(vol)
        return newly_seen

    def _due_volumes(self, volumes: Sequence[BroadsheetVolume], now: float) -> List[BroadsheetVolume]:
        with self._lock:
            self._reconcile_locked(volumes, now)
            due = [v for v in volumes if now >= (self._state[v.mount_point].get("next_sync_at") or 0)]
        return due

    def _record_outcome(self, vol: BroadsheetVolume, result: dict, deferred: bool):
        now = self._clock()
        with self._lock:
            st = self._state.setdefault(vol.mount_point, {"device": vol.device})
            st["last_attempt_at"] = now
            if result.get("ok"):
                st["last_sync_at"] = now
                st["last_result"] = result
                st["last_error"] = None
                delay = min(DEFERRED_RETRY_SECONDS, self.config.interval) if deferred else self.config.interval
            else:
                st["last_result"] = result
                st["last_error"] = result.get("error")
                delay = min(ERROR_RETRY_SECONDS, self.config.interval)
            st["next_sync_at"] = now + max(1.0, delay)

    def _loop(self):
        while not self._stop.is_set():
            try:
                pending = None
                with self._lock:
                    if self._pending_run is not None:
                        pending = self._pending_run
                        self._pending_run = None
                        self._active_run = pending
                if pending is not None:
                    self._execute_run(pending)
                    continue
                if self.config.enabled:
                    volumes = self._discover()
                    now = self._clock()
                    due = self._due_volumes(volumes, now)
                    if due:
                        self._run_seq += 1
                        trigger = "detected" if any(
                            self._state.get(v.mount_point, {}).get("last_sync_at") is None for v in due
                        ) else "scheduled"
                        run = SyncRun(
                            id="bs-%d-%d" % (int(now), self._run_seq),
                            trigger=trigger,
                            options={"volumes": due, "refresh_news": True, "respect_front": True, "allow_new_window": False},
                        )
                        with self._lock:
                            self._active_run = run
                        self._execute_run(run)
                        continue
            except Exception:  # noqa: BLE001 - keep watching across unexpected errors
                log.exception("broadsheet: watcher loop failed")
            self._wake.wait(self.config.poll_interval)
            self._wake.clear()

    def _execute_run(self, run: SyncRun):
        run.state = "running"
        run.started_at = self._clock()
        run.progress = {"phase": "starting", "message": "Starting sync", "done": None, "total": None}
        self.on_event("broadsheet.updated", run.to_dict())

        def on_progress(info: Dict[str, Any]):
            run.progress = dict(info)

        try:
            opts = run.options
            if "volumes" in opts:
                volumes = list(opts["volumes"])
            elif opts.get("volume"):
                vp = opts["volume"]
                if not is_broadsheet_card(vp):
                    raise RuntimeError("No G80 Broadsheet installation found at %s" % vp)
                volumes = [BroadsheetVolume(mount_point=vp)]
            else:
                volumes = self._discover()
                if not volumes:
                    raise RuntimeError("No G80 apps launcher card with Broadsheet installed is mounted.")
            focus_news = bool(opts.get("focus_news", run.trigger == "manual"))
            results = self.sync_once(
                volumes=volumes,
                refresh_news=bool(opts.get("refresh_news", True)),
                respect_front=bool(opts.get("respect_front", run.trigger != "manual")),
                allow_new_window=bool(opts.get("allow_new_window", focus_news)),
                focus_news=focus_news,
                per_section=opts.get("per_section"),
                max_fetch=opts.get("max_fetch"),
                max_videos=opts.get("max_videos"),
                video_seconds=opts.get("video_seconds"),
                min_free_mb=opts.get("min_free_mb"),
                on_progress=on_progress,
            )
            run.results = results
            ok_all = all(r.get("ok") for r in results) if results else False
            run.state = "succeeded" if ok_all else "failed"
            run.progress = {"phase": "done", "message": "Complete" if ok_all else "Failed", "done": 1, "total": 1}
            if not ok_all:
                run.error = "; ".join(r.get("error") or "sync failed" for r in results if not r.get("ok"))
        except Exception as e:  # noqa: BLE001
            log.warning("broadsheet: sync run %s failed: %s", run.id, e)
            run.state = "failed"
            run.progress = {"phase": "done", "message": "Failed", "done": None, "total": None}
            run.error = str(e)[:300]
        finally:
            run.finished_at = self._clock()
            with self._lock:
                self._active_run = None
                self._last_run = run
            run.done.set()
            self.on_event("broadsheet.updated", run.to_dict())

    def _news_is_front(self) -> bool:
        try:
            return self.jobs.app.front_bundle() == NEWS_BUNDLE
        except Exception:
            return False

    def _refresh_news(
        self,
        lead_vol: BroadsheetVolume,
        respect_front: bool,
        allow_new_window: bool,
        focus_news: bool,
        per_section: int,
        max_fetch: int,
        on_progress: Callable[[Dict[str, Any]], None],
    ) -> dict:
        out: Dict[str, Any] = {
            "news_nav": "ok",
            "feed_reached": None,
            "pages_scrolled": 0,
            "tags_refreshed": 0,
            "bodies_fetched": 0,
            "error": None,
        }
        if respect_front and self._news_is_front():
            log.info("broadsheet: News is in front; skipping navigation and syncing cached archive")
            out["news_nav"] = "skipped_news_in_front"
            return out

        # 1. Refresh Today (focusing News when requested by manual refresh so macOS exposes the window).
        on_progress({"phase": "refresh_today", "message": "Refreshing Today in News", "done": None, "total": None})
        try:
            job = self.jobs.submit(
                "refresh_today",
                None,
                "normal",
                pages=self.config.today_pages,
                allow_new_window=allow_new_window,
                focus=focus_news,
            )
            if job.done.wait(timeout=90.0):
                if job.state == "succeeded" and isinstance(job.result, dict):
                    out["feed_reached"] = job.result.get("feed_reached")
                    out["pages_scrolled"] = int(job.result.get("pages_scrolled") or 0)
                elif job.state == "failed":
                    out["error"] = job.error
                    log.warning("broadsheet: refresh_today failed: %s", job.error)
            else:
                out["error"] = "refresh_today timed out"
                log.warning("broadsheet: refresh_today timed out after 90s")
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e)[:200]
            log.warning("broadsheet: could not run refresh_today: %s", e)

        if self._stop.is_set() or not is_broadsheet_card(lead_vol.mount_point):
            out["news_nav"] = "interrupted"
            return out
        if respect_front and self._news_is_front():
            out["news_nav"] = "skipped_news_in_front"
            return out

        # 2. If Today's window wasn't reachable, gently refresh stalest section feeds via open -g
        # (with a cooldown so recently-tried tags don't burn ~29s each returning 0 new articles).
        if out["feed_reached"] is False and self.config.max_tags > 0:
            now = self._clock()
            rows = self.store.read().execute(
                "SELECT tag_id FROM sections WHERE position IS NOT NULL AND promotional = 0 "
                "AND tag_id IS NOT NULL ORDER BY updated_at ASC LIMIT ?",
                (self.config.max_tags * 4,),
            ).fetchall()
            tag_ids = [
                r[0] for r in rows
                if r[0] and TAG_ID.match(r[0]) and now - self._tag_tried.get(r[0], 0.0) >= TAG_FALLBACK_COOLDOWN_SECONDS
            ][: self.config.max_tags]
            for ti, tid in enumerate(tag_ids):
                if self._stop.is_set() or not is_broadsheet_card(lead_vol.mount_point):
                    out["news_nav"] = "interrupted"
                    return out
                if respect_front and self._news_is_front():
                    out["news_nav"] = "skipped_news_in_front"
                    return out
                on_progress({"phase": "tags", "message": "Refreshing section feeds",
                             "done": ti, "total": len(tag_ids)})
                self._tag_tried[tid] = self._clock()
                try:
                    tjob = self.jobs.submit("open_tag", tid, "normal")
                    if tjob.done.wait(timeout=35.0) and tjob.state == "succeeded":
                        out["tags_refreshed"] += 1
                except Exception as e:  # noqa: BLE001
                    log.debug("broadsheet: open_tag %s skipped: %s", tid, e)
                on_progress({"phase": "tags", "message": "Refreshing section feeds",
                             "done": ti + 1, "total": len(tag_ids)})

        # 3. Warm missing article bodies in the background (one at a time, yielding to TV readers).
        if max_fetch > 0:
            sections, _ = build_front_bundle(
                self.store, self.entitled(), per_section=per_section,
                latest_n=self.config.latest_count, saved_n=self.config.saved_count,
            )
            missing_ids = _prioritize_missing_ids(sections)[:max_fetch]
            if missing_ids:
                on_progress({"phase": "bodies", "message": "Fetching article bodies",
                             "done": 0, "total": len(missing_ids)})
            deadline = time.monotonic() + self.config.fetch_budget_seconds
            for bi, sid in enumerate(missing_ids):
                if self._stop.is_set() or not is_broadsheet_card(lead_vol.mount_point):
                    out["news_nav"] = "interrupted"
                    break
                if respect_front and self._news_is_front():
                    out["news_nav"] = "stopped_news_in_front"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    fjob = self.jobs.submit("fetch_article", sid, "background")
                    if fjob.done.wait(timeout=min(15.0, remaining)):
                        if fjob.state == "succeeded" and (fjob.result or {}).get("captured"):
                            out["bodies_fetched"] += 1
                except Exception as e:  # noqa: BLE001
                    log.debug("broadsheet: fetch_article %s skipped: %s", sid, e)
                on_progress({"phase": "bodies", "message": "Fetching article bodies",
                             "done": bi + 1, "total": len(missing_ids)})
        return out

    def _sync_volume(
        self,
        vol: BroadsheetVolume,
        nav_result: dict,
        per_section: int,
        max_videos: int,
        video_seconds: int,
        min_free_mb: int,
        on_progress: Callable[[Dict[str, Any]], None],
    ) -> dict:
        t0 = time.monotonic()
        vol_label = os.path.basename(vol.mount_point) or vol.mount_point
        on_progress({"phase": "planning", "message": "Preparing bundle (%s)" % vol_label, "done": None, "total": None})
        if not is_broadsheet_card(vol.mount_point):
            return {"volume": vol.mount_point, "ok": False, "error": "card no longer present"}
        try:
            free_bytes = self._disk_usage(vol.mount_point).free
        except OSError as e:
            return {"volume": vol.mount_point, "ok": False, "error": "cannot read card free space: %s" % e}
        if free_bytes < MIN_CRITICAL_FREE_BYTES:
            return {
                "volume": vol.mount_point,
                "ok": False,
                "error": "card nearly full (%.1f MB free)" % (free_bytes / (1024 * 1024)),
            }

        news_dir = vol.news_dir
        img_dir = os.path.join(news_dir, "images")
        vid_dir = os.path.join(news_dir, "videos")
        art_dir = os.path.join(news_dir, "articles")
        try:
            os.makedirs(img_dir, exist_ok=True)
            os.makedirs(vid_dir, exist_ok=True)
            os.makedirs(art_dir, exist_ok=True)
        except OSError as e:
            return {"volume": vol.mount_point, "ok": False, "error": "cannot create news dir: %s" % e}

        sections, articles = build_front_bundle(
            self.store,
            self.entitled(),
            per_section=per_section,
            latest_n=self.config.latest_count,
            saved_n=self.config.saved_count,
        )

        img_jobs: Dict[str, Tuple[str, int]] = {}
        vid_jobs: List[Tuple[str, int, str, str]] = []
        keep_images = set()
        keep_videos = set()
        keep_articles = set()

        def queue_img(url: Optional[str], max_dim: int, prefix: str) -> Optional[str]:
            if not url:
                return None
            existing = img_jobs.get(url)
            if existing is not None:
                rel, old_dim = existing
                if max_dim > old_dim:
                    img_jobs[url] = (rel, max_dim)
                keep_images.add(os.path.basename(rel))
                return rel
            h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
            rel = "images/%s_%s.jpg" % (prefix, h)
            keep_images.add(os.path.basename(rel))
            img_jobs[url] = (rel, max_dim)
            return rel

        for sec in sections:
            for st in sec.get("articles") or []:
                sid = st.get("id")
                thumb_url, hero_url = _pick_thumb_url(st)
                if thumb_url:
                    st["local_thumb"] = queue_img(thumb_url, 480, "t")
                if hero_url:
                    st["local_image"] = queue_img(hero_url, 1280, "h")
                art = articles.get(sid)
                if not art:
                    continue
                if st.get("local_thumb"):
                    art["local_thumb"] = st["local_thumb"]
                if st.get("local_image"):
                    art["local_image"] = st["local_image"]
                blocks = (art.get("body") or {}).get("blocks") or []
                has_video = False
                for bi, b in enumerate(blocks):
                    bt = b.get("type")
                    if bt == "image" and b.get("url"):
                        b["local_path"] = queue_img(b["url"], 960, "b")
                    elif bt == "gallery":
                        for g in b.get("images") or []:
                            if g.get("url"):
                                g["local_path"] = queue_img(g["url"], 960, "b")
                    elif bt == "video":
                        has_video = True
                        if b.get("poster"):
                            b["local_poster"] = queue_img(b["poster"], 960, "p")
                        vurl = b.get("url")
                        if vurl and max_videos > 0 and len(vid_jobs) < max_videos:
                            vh = hashlib.sha1(vurl.encode("utf-8")).hexdigest()[:14]
                            vrel = "videos/%s.mp4" % vh
                            keep_videos.add(os.path.basename(vrel))
                            vid_jobs.append((sid, bi, vurl, vrel))
                st["has_video"] = has_video

        min_free_bytes = min_free_mb * 1024 * 1024
        budget_lock = threading.Lock()
        remaining_budget = max(0, free_bytes - min_free_bytes)

        def fetch_one_image(item: Tuple[str, Tuple[str, int]]) -> bool:
            nonlocal remaining_budget
            url, (rel, max_dim) = item
            dst = os.path.join(news_dir, rel)
            if os.path.isfile(dst) and os.path.getsize(dst) > 512:
                return True
            with budget_lock:
                if remaining_budget <= 0:
                    return False
            raw = self._download(url)
            jpg = self._optimize(raw, max_dim)
            with budget_lock:
                if remaining_budget < len(jpg):
                    return False
                remaining_budget -= len(jpg)
            _write_bytes_atomic(dst, jpg)
            return True

        img_ok = 0
        img_done = 0
        ok_img_rels = set()
        if img_jobs:
            total_imgs = len(img_jobs)
            on_progress({"phase": "images", "message": "Syncing images (%s)" % vol_label,
                         "done": 0, "total": total_imgs})
            with ThreadPoolExecutor(max_workers=max(1, self.config.image_workers)) as pool:
                futs = {pool.submit(fetch_one_image, it): it[1][0] for it in img_jobs.items()}
                for fut in as_completed(futs):
                    rel = futs[fut]
                    img_done += 1
                    try:
                        if fut.result():
                            img_ok += 1
                            ok_img_rels.add(rel)
                    except Exception:
                        pass
                    on_progress({"phase": "images", "message": "Syncing images (%s)" % vol_label,
                                 "done": img_done, "total": total_imgs})

        for sec in sections:
            for st in sec.get("articles") or []:
                for k in ("local_thumb", "local_image"):
                    if st.get(k) and st[k] not in ok_img_rels:
                        st.pop(k, None)
        for art in articles.values():
            for k in ("local_thumb", "local_image"):
                if art.get(k) and art[k] not in ok_img_rels:
                    art.pop(k, None)
            for b in (art.get("body") or {}).get("blocks") or []:
                if b.get("local_path") and b["local_path"] not in ok_img_rels:
                    b.pop("local_path", None)
                if b.get("local_poster") and b["local_poster"] not in ok_img_rels:
                    b.pop("local_poster", None)
                for g in b.get("images") or []:
                    if g.get("local_path") and g["local_path"] not in ok_img_rels:
                        g.pop("local_path", None)

        vid_ok = 0
        if vid_jobs:
            on_progress({"phase": "videos", "message": "Transcoding videos (%s)" % vol_label,
                         "done": 0, "total": len(vid_jobs)})
        for vi, (sid, bi, vurl, vrel) in enumerate(vid_jobs):
            if self._stop.is_set() or not is_broadsheet_card(vol.mount_point):
                break
            dst = os.path.join(news_dir, vrel)
            ok = os.path.isfile(dst) and os.path.getsize(dst) > 4096
            if not ok:
                with budget_lock:
                    enough = remaining_budget > 10 * 1024 * 1024
                if enough:
                    ok = self._transcode(vurl, dst, video_seconds)
                    if ok:
                        with budget_lock:
                            remaining_budget = max(0, remaining_budget - os.path.getsize(dst))
            if ok:
                vid_ok += 1
                blocks = ((articles.get(sid) or {}).get("body") or {}).get("blocks") or []
                if 0 <= bi < len(blocks):
                    blocks[bi]["local_video"] = vrel
            on_progress({"phase": "videos", "message": "Transcoding videos (%s)" % vol_label,
                         "done": vi + 1, "total": len(vid_jobs)})

        if not is_broadsheet_card(vol.mount_point):
            return {"volume": vol.mount_point, "ok": False, "error": "card removed during sync"}

        try:
            total_arts = len(articles)
            on_progress({"phase": "writing", "message": "Writing articles (%s)" % vol_label,
                         "done": 0, "total": total_arts})
            for ai, (sid, art) in enumerate(articles.items()):
                fname = safe_id(sid) + ".json"
                keep_articles.add(fname)
                write_json_atomic(os.path.join(art_dir, fname), art)
                if (ai + 1) % 5 == 0 or ai + 1 == total_arts:
                    on_progress({"phase": "writing", "message": "Writing articles (%s)" % vol_label,
                                 "done": ai + 1, "total": total_arts})
            write_json_atomic(os.path.join(news_dir, "front.json"), {"sections": sections}, fsync=True)
            now_ms = int(self._clock() * 1000)
            manifest = {
                "synced_at": Q.iso(now_ms / 1000.0),
                "synced_at_ms": now_ms,
                "relay": "apple-news-relay/" + __version__,
                "section_count": len(sections),
                "article_count": len(articles),
                "image_count": img_ok,
                "video_count": vid_ok,
            }
            write_json_atomic(os.path.join(news_dir, "manifest.json"), manifest, fsync=True)
        except OSError as e:
            return {"volume": vol.mount_point, "ok": False, "error": "write failed: %s" % e}

        on_progress({"phase": "pruning", "message": "Cleaning stale files (%s)" % vol_label,
                     "done": None, "total": None})

        pruned = (
            _prune_dir(art_dir, keep_articles, (".json",))
            + _prune_dir(img_dir, keep_images, (".jpg", ".jpeg", ".png"))
            + _prune_dir(vid_dir, keep_videos, (".mp4",))
        )
        try:
            free_after_mb = round(self._disk_usage(vol.mount_point).free / (1024 * 1024), 1)
        except OSError:
            free_after_mb = None

        elapsed = round(time.monotonic() - t0, 1)
        result = {
            "volume": vol.mount_point,
            "news_dir": news_dir,
            "ok": True,
            "sections": len(sections),
            "articles": len(articles),
            "articles_with_body": sum(1 for a in articles.values() if a.get("body")),
            "images": img_ok,
            "videos": vid_ok,
            "pruned_files": pruned,
            "bodies_fetched": nav_result.get("bodies_fetched", 0),
            "tags_refreshed": nav_result.get("tags_refreshed", 0),
            "news_nav": nav_result.get("news_nav"),
            "feed_reached": nav_result.get("feed_reached"),
            "pages_scrolled": nav_result.get("pages_scrolled", 0),
            "news_error": nav_result.get("error"),
            "free_mb": free_after_mb,
            "seconds": elapsed,
            "error": None,
        }
        log.info(
            "broadsheet: synced %s (%d sections, %d articles, %d bodies, %d images, pruned %d, %.1fs, nav=%s)",
            vol.mount_point, result["sections"], result["articles"], result["articles_with_body"],
            result["images"], result["pruned_files"], elapsed, result["news_nav"],
        )
        return result
