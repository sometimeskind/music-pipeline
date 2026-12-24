"""Entry point: music-pipeline service."""

from __future__ import annotations

import logging
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
)
logger = logging.getLogger(__name__)

_AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wav", ".wma", ".aiff", ".ape", ".mpc"}


def _start_file_watcher(on_audio_created):
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    class _Handler(FileSystemEventHandler):
        def on_created(self, event):
            if Path(event.src_path).suffix.lower() in _AUDIO_EXTS:
                logger.debug("File created: %s — scheduling debounced scan", event.src_path)
                on_audio_created()

        # A file written under a temporary name and renamed when complete, as
        # rclone does (homelab#2698), never shows up as a created audio file.
        def on_moved(self, event):
            if not event.is_directory and Path(event.dest_path).suffix.lower() in _AUDIO_EXTS:
                logger.debug("File renamed: %s — scheduling debounced scan", event.dest_path)
                on_audio_created()

    inbox = Path(os.environ.get("MUSIC_INBOX", "/root/Music/inbox"))
    observer = Observer()
    observer.schedule(_Handler(), str(inbox), recursive=True)
    observer.start()
    logger.info("File watcher started on %s", inbox)
    return observer


# The quiet period after a new inbox file before its scan is submitted.
SCAN_DEBOUNCE_SECONDS = 30


def schedule_startup_scan() -> None:
    """Schedule a scan when the inbox already holds files at start (homelab#2751).

    The watcher sees only files that arrive while it runs, and nothing else
    scans on its own before the nightly fetch, so a batch that landed while the
    pod was down or starting would wait for it.  Same rules as a busy scan's
    retry: the waiting files are what the import's snapshot counts (no
    ``.partial``, covers or nfo files), and no run is added while a scan is
    already scheduled or pending.  The run starts after the watcher's own quiet
    period, so a batch still landing settles first, and serve() is up to run
    it.  Without a Prefect server (direct mode) it does nothing.  Never raises:
    a server that can't be reached is logged and the service starts anyway."""
    from music_scan import scan
    from music_service import prefect_client

    if not prefect_client._has_server():
        return
    try:
        waiting: int | None = scan.inbox_audio_count()
    except OSError:
        logger.warning("Startup: could not count the inbox's files; scheduling a scan anyway", exc_info=True)
        waiting = None
    if waiting == 0:
        logger.info("Startup: no files waiting in the inbox")
        return
    count = "?" if waiting is None else str(waiting)
    try:
        scheduled = prefect_client.schedule_scan(SCAN_DEBOUNCE_SECONDS)
    except Exception as exc:
        logger.warning("Startup: %s file(s) waiting in the inbox; could not schedule a scan, they wait for the "
                       "next trigger: %s", count, exc)
        return
    if scheduled:
        logger.info("Startup: %s file(s) waiting in the inbox; scheduled a scan", count)
    else:
        logger.info("Startup: %s file(s) waiting in the inbox; a scan is already waiting to run", count)


def cancel_orphaned_runs(deployments) -> int:
    """Set the runs a restart killed to Cancelled (#513, homelab#3770), before
    ``serve()`` starts.

    *deployments* are what ``serve()`` runs in this process.  The pod is their
    only runner (one replica, ``Recreate``), and nothing here starts a run
    before ``serve()``: a trigger until then only adds a SCHEDULED one.  So a
    run of theirs still RUNNING or PENDING now died with the last pod; left so,
    it counted as a pending run for ever and the MCP's triggers did nothing.
    Without a Prefect server (direct mode) it does nothing.  Never raises: a
    server that can't be reached is logged and the service starts anyway.
    Cancelled, not Crashed: a restart is no flow fault, and Crashed runs page
    PrefectDeploymentFailing; an unhealthy pod pages through its container
    alerts.  Returns how many runs it set to Cancelled."""
    from music_service import prefect_client

    if not prefect_client._has_server():
        return 0
    names = [f"{d.flow_name}/{d.name}" for d in deployments]
    pod = os.environ.get("HOSTNAME") or "?"
    message = f"The music-pipeline service restarted (pod {pod}) while this run was in progress (#513)"
    try:
        cancelled = prefect_client.cancel_orphaned_runs(names, message)
    except Exception as exc:
        logger.warning("[ORPHAN] Could not set the runs the restart cut short to Cancelled; they stay RUNNING until "
                       "the next start: %s", exc)
        return 0
    return len(cancelled)


def resume_asis_staging() -> int:
    """Move what a restart left in the as-is pass's staging dirs back to
    quarantine (homelab#2763), before anything can scan.  A pod killed during
    the pass leaves the files it staged there, on the quarantine volume, and
    they are in no other place.  A file whose quarantine path has a file
    again goes beside it, under a ``(restored)`` name.  Logs counts only.
    Returns how many files moved; never raises."""
    from music_scan import scan

    try:
        moved, kept = scan.restore_asis_staging()
    except Exception:
        logger.exception("[RESUME] Moving the as-is pass's staged files back to quarantine failed; they stay staged, "
                         "and the next as-is pass tries again")
        return 0
    if moved:
        logger.warning("[RESUME] %d as-is file(s) back to quarantine; a restart cut the as-is pass short%s", moved,
                       f" ({kept} kept beside a file of the same name)" if kept else "")
    return moved


# How long after the runner starts the first album tick (or sync cycle) runs.
# Leaves the server's recent-deployments scheduler (every 5 s) time to schedule it.
FIRST_ALBUM_TICK_SECONDS = 60
# The two-way playlist sync's cycle (homelab#2361).
PLAYLIST_SYNC_SECONDS = 300
# How far the sync's cycles run from the album tick's (homelab#3051): half a
# cycle, so with a tick interval a multiple of the cycle's (1800 s by default)
# no cycle starts within 150 s of a tick.  Anchored together, every tick
# started in the same second as a cycle, and the two together took the pod's
# memory up 1.6 to 1.7 GB, against about 1 GB for the tick alone.
PLAYLIST_SYNC_OFFSET_SECONDS = PLAYLIST_SYNC_SECONDS // 2


def interval_schedule(interval: int, now: datetime | None = None, offset: int = 0):
    """An interval schedule (``music-albums``, ``music-playlist-sync``): every
    *interval* seconds, the first a minute and *offset* seconds after *now*
    (homelab#2596).

    ``serve()`` upserts the deployment at every pod start; the server then drops
    its pending scheduled runs, and an ``interval=`` schedule is anchored at that
    moment, so its first run came a whole interval later: every restart stopped
    the album tick (and the downloads and imports it starts) for 30 minutes."""
    from prefect.schedules import Interval

    now = now or datetime.now(timezone.utc)
    return Interval(interval, anchor_date=now + timedelta(seconds=FIRST_ALBUM_TICK_SECONDS + offset))


# Waitress's default 4 let four waiting tool calls starve /health past the
# probes' timeout (homelab#2701): each /mcp-api/run call holds a thread for up
# to MCP_INLINE_SECONDS, the short lane takes 5 jobs, and polls come on top.
API_THREADS = 16


def make_api_server(app, host: str = "0.0.0.0", port: int = 8080):
    """The waitress server for the Flask API."""
    import waitress

    return waitress.create_server(app, host=host, port=port, threads=API_THREADS)


def main() -> None:
    missing = [v for v in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "API_BEARER_TOKEN") if not os.environ.get(v)]
    if missing:
        for var in missing:
            logger.error("Required environment variable not set: %s", var)
        sys.exit(1)
    # Set only in an MCP job's subprocess (homelab#2412): anywhere else, a CLI
    # run from this environment would skip the locks it names.
    if os.environ.get("MUSIC_LOCKS_HELD"):
        logger.error("MUSIC_LOCKS_HELD must not be set in the service's environment")
        sys.exit(1)
    from music_fetch import spotify_auth

    try:
        spotify_auth.mode()
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    from prefect import serve as prefect_serve

    from music_fetch.albums import park_interrupted_imports
    from music_service import slots
    from music_service.api import create_app
    from music_service.debounce import Debouncer
    from music_service.flows import (
        album_import_flow,
        albums_flow,
        fetch_and_scan_flow,
        playlist_sync_flow,
        scan_flow,
    )
    from music_service.mcp_jobs import JobQueue
    from music_service.prefect_client import ensure_concurrency_limits, trigger_scan

    fetch_cron = os.environ.get("FETCH_CRON", "0 3 * * *")

    # Before anything can scan the inbox: an album import the restart cut short
    # goes back to SABnzbd's complete dir, not into the library loose (#344).
    park_interrupted_imports()
    # And the files an as-is pass the restart cut short had staged (homelab#2763).
    resume_asis_staging()

    debouncer = Debouncer(delay=SCAN_DEBOUNCE_SECONDS, callback=trigger_scan)

    # Flask API in a background daemon thread.
    # Loading the job records marks jobs a restart cut short as interrupted.
    app = create_app(schedule_scan=debouncer.trigger, mcp_jobs=JobQueue())
    api_server = make_api_server(app)
    flask_thread = threading.Thread(target=api_server.run, daemon=True)
    flask_thread.start()
    logger.info("Flask API started on 0.0.0.0:8080")

    # File watcher in background (watchdog starts its own threads).
    observer = _start_file_watcher(debouncer.trigger)

    fetch_deployment = fetch_and_scan_flow.to_deployment(
        name="music-fetch",
        cron=fetch_cron,
    )
    scan_deployment = scan_flow.to_deployment(name="music-scan")
    # One start for both interval schedules, so the sync's offset from the tick is exact.
    now = datetime.now(timezone.utc)
    # Album mode polls Spotify snapshot ids; the flow is a no-op while ALBUM_MODE=off.
    albums_deployment = albums_flow.to_deployment(
        name="music-albums",
        schedule=interval_schedule(int(os.environ.get("ALBUM_POLL_SECONDS", "") or 1800), now),
    )
    # The two-way playlist sync (homelab#2361).  Unscheduled while PLAYLIST_SYNC is off: serve()
    # replaces a deployment's schedules, so turning it off stops the cycles.  Any other value is
    # scheduled, and a value the cycle doesn't know is its error outcome, which alerts.
    sync_off = (os.environ.get("PLAYLIST_SYNC") or "off").strip().lower() == "off"
    playlist_sync_deployment = playlist_sync_flow.to_deployment(
        name="music-playlist-sync",
        schedule=None if sync_off else interval_schedule(PLAYLIST_SYNC_SECONDS, now, PLAYLIST_SYNC_OFFSET_SECONDS),
    )
    # Run by /trigger-album-import when SABnzbd finishes an album job.
    album_import_deployment = album_import_flow.to_deployment(name="music-album-import")
    deployments = [fetch_deployment, scan_deployment, albums_deployment, album_import_deployment,
                   playlist_sync_deployment]

    ensure_concurrency_limits()
    # Who holds albums and pipeline, for MusicSlotHeldLong (homelab#2841).
    slots.start_reporter()

    # Runs the last pod was running when it died (#513).  Before the startup
    # scan: a PENDING orphan of music-scan would count as a scan waiting to run.
    cancel_orphaned_runs(deployments)

    # Files already in the inbox get a scan of their own (homelab#2751).  Only
    # now: park_interrupted_imports() above has moved any album job a restart
    # cut short out of the inbox, so this never counts (or schedules a scan
    # of) a half-imported release.  And after the watcher started: a file that
    # lands before this count is in it, and one that lands later fires the
    # watcher, so none falls in a gap between the two.  Once, before serve()
    # blocks; serve()'s deployment upsert drops only auto-scheduled runs, so it
    # keeps this one and runs it like any other.
    schedule_startup_scan()

    logger.info("Starting Prefect runner (FETCH_CRON=%s)", fetch_cron)
    try:
        prefect_serve(*deployments)
    finally:
        debouncer.cancel()
        observer.stop()
        observer.join()
