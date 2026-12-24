"""Prefect tasks and flows for the music pipeline."""

from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from prefect import flow, get_run_logger, task
from prefect.concurrency.sync import concurrency

import music_fetch.ingest as ingest
import music_scan.scan as scan
from music_fetch.config import load_playlists
from music_scan.metrics import ScanMetrics
from music_scan.scan import INTERRUPTED, PRE_IMPORT_STEPS, MusicBrainzUnavailable
from music_service import slots

# Prefect runs each flow run in a `python -m prefect.engine` subprocess where its own
# logging dictConfig owns the root logger (level WARNING). music_fetch / music_scan
# loggers inherit that, so their INFO records (per-track [OK]/[MISS]/[FAIL] lines)
# would be dropped before reaching the console handler or the API handler attached
# via PREFECT_LOGGING_EXTRA_LOGGERS. This module is the deployment entrypoint and is
# imported in every flow-run process, so pin those loggers to INFO here.
for _name in ("music_fetch", "music_scan"):
    logging.getLogger(_name).setLevel(logging.INFO)


class _QuietSlotTimeout(logging.Filter):
    """Drop Prefect's ERROR for a slot acquisition that hit its ``timeout_seconds``.

    The skip-if-busy probes (``hold``, the scan and album ticks) acquire with a
    short timeout and expect it to fire when another run holds the slot.  Prefect's
    acquisition service then logs ``Service 'ConcurrencySlotAcquisitionWithLeaseService'
    failed to process item (…, <Future … raised TimeoutError>)`` at ERROR from its
    own thread (homelab#2596), hundreds a day, although the caller gets the timeout
    as an exception and logs what it did about it.  Only that record is dropped,
    and only when the item's future holds a ``TimeoutError``: a timeout is always
    handed to the caller.  Any other failure (the server down, an HTTP error) still
    logs, and still raises in the caller.  The filter is process-wide, not scoped
    to the probe, because the record is written on Prefect's loop thread after the
    caller has been woken, so a filter removed on the probe's exit would race it."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not (isinstance(args, tuple) and len(args) == 2
                and args[0] == "ConcurrencySlotAcquisitionWithLeaseService"
                and isinstance(args[1], tuple) and args[1]):
            return True
        future = args[1][-1]
        if not isinstance(future, concurrent.futures.Future) or not future.done() or future.cancelled():
            return True
        return not isinstance(future.exception(), TimeoutError)


logging.getLogger("prefect._internal.concurrency").addFilter(_QuietSlotTimeout())


# ---------------------------------------------------------------------------
# Fetch tasks
# ---------------------------------------------------------------------------


@task(name="preflight", log_prints=True)
def preflight_task(metrics) -> None:
    """Check cookies, Spotify credentials, and disk space. Raises on failure."""
    logger = get_run_logger()
    reason = ingest.preflight()
    if reason:
        metrics.failure_reason = reason
        raise RuntimeError(f"Preflight failed: {reason}")
    logger.info("Preflight passed: cookies, credentials, and disk space OK")


@task(name="reconcile-playlists", log_prints=True)
def reconcile_playlists_task(metrics) -> None:
    """Reconcile playlists.conf: provision new entries, delete removed ones,
    then sweep Navidrome's playlists imported from a removed .m3u (homelab#2541)."""
    logger = get_run_logger()

    keep: set[str] | None = None
    if ingest.CONF_PATH.exists():
        try:
            playlists = load_playlists(ingest.CONF_PATH)
            keep = {p.name for p in playlists}
            active = [p for p in playlists if not p.nosync]
            nosync = [p for p in playlists if p.nosync]
            logger.info(
                "Playlists in config: %d total (%d active, %d nosync)",
                len(playlists),
                len(active),
                len(nosync),
            )
            for p in active:
                logger.info("  [active] %s", p.name)
            for p in nosync:
                logger.info("  [nosync] %s", p.name)
        except Exception as exc:
            logger.warning("Could not pre-read playlists.conf: %s", exc)

    try:
        removed = ingest.reconcile_playlists()
    except Exception:
        metrics.failure_reason = "reconcile_error"
        raise
    if removed:
        logger.info("Removed from config (store and playlist deleted): %s", ", ".join(removed))
    else:
        logger.info("No playlists removed from config")

    if keep is not None:
        _sweep_navidrome_playlists(keep)


def _sweep_navidrome_playlists(keep: set[str]) -> None:
    """Delete the Navidrome playlists whose .m3u is gone (homelab#2541).  Never
    raises: Navidrome being down must not fail the reconcile, and the next
    nightly's sweep retries."""
    logger = get_run_logger()
    from music_scan.navidrome import sweep_playlists  # noqa: PLC0415
    try:
        deleted = sweep_playlists(ingest.PLAYLISTS_DIR, keep)
    except Exception:
        logger.error("Navidrome playlist sweep failed; the next nightly retries", exc_info=True)
        return
    if deleted:
        logger.info("Deleted from Navidrome (its .m3u is gone): %s", ", ".join(deleted))


@task(name="spotdl-sync", log_prints=True, persist_result=False)
def spotdl_sync_task(metrics) -> None:
    """Run spotdl sync for all active playlists, writing their stores (homelab#1914).

    Tracks the library already holds are tagged with the playlist instead of
    downloaded (#187); see :func:`music_scan.scan.sync_hooks`.
    """
    logger = get_run_logger()
    try:
        failures = ingest._load_failures()
    except Exception as exc:
        logger.warning("Could not read the backoff state: %s", exc)
    else:
        if failures:
            logger.info("Backoff state: %d track(s) backed off", len(failures))
            for url, entry in failures.items():
                logger.info(
                    "  [BACK] kind=%s attempts=%d retry_after=%s url=%s",
                    entry.get("kind", "miss"),
                    entry.get("attempts", "?"),
                    entry.get("retry_after", "?")[:10],
                    url,
                )
        else:
            logger.info("Backoff state: empty")
    with scan.sync_hooks() as hooks:
        ingest.sync_playlists(metrics, **hooks)
    not_downloaded = metrics.tracks_attempted - metrics.tracks_downloaded
    suffix = ""
    if not_downloaded:
        parts = []
        if metrics.tracks_missed:
            parts.append(f"{metrics.tracks_missed} no source")
        if metrics.tracks_failed:
            parts.append(f"{metrics.tracks_failed} download error")
        if parts:
            suffix = f" ({', '.join(parts)})"
    logger.info(
        "Sync complete: %d of %d track(s) downloaded%s, %d playlist(s) processed",
        metrics.tracks_downloaded,
        metrics.tracks_attempted,
        suffix,
        metrics.playlists_total,
    )
    if metrics.tracks_linked:
        logger.info("  %d track(s) already in the library, tagged instead of downloaded", metrics.tracks_linked)
    if metrics.playlists_skipped:
        logger.info("  %d nosync playlist(s) skipped", metrics.playlists_skipped)
    if metrics.playlists_deferred:
        logger.info("  %d playlist(s) deferred (budget/timeout)", metrics.playlists_deferred)


# ---------------------------------------------------------------------------
# Scan tasks
# ---------------------------------------------------------------------------


@task(name="pre-import-step", log_prints=True)
def pre_import_task(function: str) -> dict:
    """One of ``scan.PRE_IMPORT_STEPS``, run as its own task (named by
    :func:`pre_import_tasks`); returns the files it rejected per reason."""
    return dict(getattr(scan, function)())


def pre_import_tasks(metrics: ScanMetrics) -> None:
    """The checks before the import, from the list ``scan.run()`` runs too
    (homelab#2579), so a check can't be wired into one path only again: the
    request fallback's AcoustID check (homelab#2546) and the length guard
    (#165, since dropped) each ran only in ``scan.run()`` for a while, and
    production runs this flow."""
    from music_scan.guard import REASONS  # noqa: PLC0415

    rejected: Counter = Counter()
    for name, function in PRE_IMPORT_STEPS:
        rejected.update(pre_import_task.with_options(name=name)(function))
    metrics.rejected = {**dict.fromkeys(REASONS, 0), **rejected}


@task(name="beet-import", log_prints=True)
def beet_import_task(folder: Path | None = None) -> list:
    """Import inbox audio files into the beets library: the whole inbox, or
    only *folder* (an album import's release, homelab#2751)."""
    logger = get_run_logger()
    with hold("beet-import"):
        imported = scan.run_inbox_import(folder=folder)
    logger.info("Imported %d track(s) from %s", len(imported), "inbox" if folder is None else folder.name)
    for title, artist in imported[:10]:
        logger.info("  + %s — %s", title, artist)
    if len(imported) > 10:
        logger.info("  ... and %d more", len(imported) - 10)
    return imported


@task(name="quarantine-leftovers", log_prints=True)
def quarantine_task(folder: Path | None = None) -> int:
    """Move unmatched inbox audio files to quarantine for manual review: the
    whole inbox's, or only *folder*'s (an album import's release, homelab#2751)."""
    logger = get_run_logger()
    moved = scan.quarantine_inbox_leftovers(folder=folder)
    if moved:
        logger.info("Quarantined %d unmatched file(s) for manual review", moved)
    else:
        logger.info("No unmatched files left in inbox")
    return moved


@task(name="asis-import", log_prints=True)
def asis_import_task() -> int:
    """Import quarantine files that already have complete tags (--asis)."""
    logger = get_run_logger()
    count = scan.import_asis_from_quarantine()
    logger.info("Asis import: %d track(s) imported from quarantine", count)
    return count


@task(name="canon-albums", log_prints=True)
def canon_task(since: float) -> None:
    """Canonical album tags from Spotify on new and still-pending items (#209)."""
    logger = get_run_logger()
    from music_scan import canon  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415
    try:
        with MusicLibrary(scan.LIBRARY_DB) as lib:
            canon.after_scan(lib, since)
    except Exception:
        logger.exception("Canonical albums failed; the next scan or music-canon-albums retries it")


@task(name="restamp-album-records", log_prints=True)
def restamp_task() -> None:
    """Move the ``album_record`` stamps of a merged or re-added album's items
    to its row now (homelab#2478), before anything finds a record by them."""
    logger = get_run_logger()
    from music_scan import restamp  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415
    try:
        with MusicLibrary(scan.LIBRARY_DB) as lib:
            restamp.scan_step(lib)
    except Exception:
        logger.exception("Restamping album records failed; the next scan retries it")


@task(name="retire-merged-releases", log_prints=True)
def retire_merged_task() -> None:
    """Retire the other releases of an album record a release-group merge left
    holding two (homelab#2545), keeping the record's own, as its import would
    have.  After the restamp, which moves the absorbed record's items onto it,
    and before retire_held and canon."""
    logger = get_run_logger()
    from music_scan import release  # noqa: PLC0415
    from music_scan.canon import _records  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415
    try:
        records = _records()
        with MusicLibrary(scan.LIBRARY_DB) as lib:
            n = release.retire_merged(lib, records, scan.store_listings())
    except Exception:
        logger.exception("Retiring merged albums' other releases failed; the next scan retries it")
        return
    if n:
        logger.info("Retired %d item(s) of merged albums' other releases → quarantine/replaced/", n)


@task(name="retire-held-extras", log_prints=True)
def retire_held_task() -> None:
    """Retire the local-only extras whose recording their album's release now
    holds (#294), or merge them into the release item with the same audio
    (#301).  Before canon, so no extra still holds a path canon moves a
    release item onto (#283); the scan's playlist regeneration follows."""
    logger = get_run_logger()
    from music_scan import release  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415
    try:
        with MusicLibrary(scan.LIBRARY_DB) as lib:
            n = release.retire_held(lib)
    except Exception:
        logger.exception("Retiring held extras failed; the next scan retries it")
        return
    if n:
        logger.info("Retired %d extra(s) their album's release now holds → quarantine/replaced/", n)


@task(name="purge-replaced", log_prints=True)
def purge_replaced_task(metrics: ScanMetrics) -> None:
    """Delete superseded files from quarantine/replaced/ after their retention
    (#288); count what is left there by kind.  Runs under the scan's
    ``pipeline`` lock, so no import or retire moves files meanwhile."""
    logger = get_run_logger()
    from music_scan import release  # noqa: PLC0415
    from music_scan.audit import REPLACED  # noqa: PLC0415
    from music_scan.identity import Recordings  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415
    try:
        with MusicLibrary(scan.LIBRARY_DB) as lib:
            library = Recordings(lib.all_items())
        counts = release.purge_replaced(REPLACED, library, release.retention_days())
    except Exception:
        logger.exception("Purging quarantine/replaced/ failed; the next scan retries it")
        return
    metrics.replaced_purged = counts.pop("purged")
    metrics.replaced = counts


@task(name="purge-usenet-quarantine", log_prints=True)
def purge_usenet_task(metrics: ScanMetrics) -> None:
    """Delete the junk and superseded files of imported jobs from
    quarantine/usenet/ after their retention (homelab#2667); count what is
    left there by kind.  Under the scan's ``pipeline`` lock, like
    :func:`purge_replaced_task`: no album import moves files there meanwhile."""
    logger = get_run_logger()
    from music_scan import usenet_quarantine  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415
    try:
        with MusicLibrary(scan.LIBRARY_DB) as lib:
            items = list(lib.all_items())
        counts = usenet_quarantine.purge(usenet_quarantine.USENET, items, usenet_quarantine.retention_days())
    except Exception:
        logger.exception("Purging quarantine/usenet/ failed; the next scan retries it")
        return
    metrics.usenet_purged = counts.pop("purged")
    metrics.usenet_bytes = counts.pop("bytes")
    metrics.usenet = counts


@task(name="prune-events", log_prints=True)
def prune_events_task() -> None:
    """Delete events past their retention (homelab#2413).  Best-effort: the
    nightly never fails on the event store."""
    logger = get_run_logger()
    from music_fetch import db, events  # noqa: PLC0415
    if not db.configured():
        return
    try:
        n = events.prune()
    except Exception:
        logger.exception("[EVENT] pruning the event store failed; the next nightly retries it")
        return
    logger.info("Event store: pruned %d event(s) past %d days (each album keeps its latest %d)", n,
                events.KEEP_DAYS, events.KEEP_PER_ALBUM)
    # Recorded recheck runs and their findings (homelab#2553), on the same terms.
    from music_scan import recheck_runs  # noqa: PLC0415
    try:
        with contextlib.closing(db.connect()) as conn:
            runs = recheck_runs.prune(conn)
    except Exception:
        logger.exception("[EVENT] pruning the recorded runs failed; the next nightly retries it")
        return
    if runs:
        logger.info("Recorded runs: pruned %d run(s) past %d days", runs, recheck_runs.KEEP_DAYS)


@task(name="beet-update", log_prints=True)
def beet_update_task() -> None:
    """Refresh beets library metadata."""
    logger = get_run_logger()
    from music_scan.process import run_beet_update  # noqa: PLC0415
    run_beet_update()
    logger.info("Beets library metadata refreshed")


@task(name="regen-playlists", log_prints=True)
def regen_playlists_task(metrics: ScanMetrics | None = None) -> None:
    """Regenerate .m3u playlist files from the beets library; *metrics* takes
    the empty-slot count per playlist (#228)."""
    logger = get_run_logger()
    counts = scan.regen_playlists(metrics) or {}
    if counts:
        total = sum(counts.values())
        logger.info("Regenerated %d playlist(s), %d total track(s)", len(counts), total)
        for name, count in sorted(counts.items()):
            logger.info("  %s: %d track(s)", name, count)
    else:
        logger.info("No playlists to regenerate")


@task(name="navidrome-rescan", log_prints=True)
def navidrome_task() -> None:
    """Trigger Navidrome library rescan."""
    logger = get_run_logger()
    from music_scan.navidrome import trigger_scan  # noqa: PLC0415
    trigger_scan()
    logger.info("Navidrome rescan triggered")


# ---------------------------------------------------------------------------
# Flows
# ---------------------------------------------------------------------------


def _run_scan_tasks() -> None:
    """Every scan pushes the music_scan job, failed or not, so its alerts see it.

    An import cut short (``scan.ImportInterrupted`` at a shutdown, or beets
    killed or failing, homelab#2763) ends the run there, before
    ``quarantine-leftovers`` and the as-is pass: the files beets didn't reach
    stay in the inbox for the next scan.  A MusicBrainz outage (#264) skips the
    quarantine only, and the rest of the scan runs for what did import; the
    scan then schedules that next scan (:func:`_retry_outage_scan`, #508).
    An outage alone ends the scan without raising (homelab#3335), so its flow
    run is Completed: the push names the outage and the retry imports what it
    left, so a Failed run only paged on what the pipeline absorbs.  A later
    step that fails still raises."""
    metrics = ScanMetrics()
    start = time.monotonic()
    outage: MusicBrainzUnavailable | None = None
    try:
        since = time.time()
        pre_import_tasks(metrics)
        try:
            imported = beet_import_task()
        except MusicBrainzUnavailable as exc:
            # The rest of the scan still runs for what did import; the
            # skipped files stay in the inbox for the next one (#264).
            outage, imported = exc, exc.imported
        if outage is None:
            metrics.quarantined_tracks = quarantine_task()
        metrics.tracks_imported = len(imported) + asis_import_task()
        restamp_task()
        retire_merged_task()
        retire_held_task()
        canon_task(since)
        beet_update_task()
        regen_playlists_task(metrics)
        purge_replaced_task(metrics)
        purge_usenet_task(metrics)
        try:
            navidrome_task()
        except Exception:
            metrics.failure_reason = "navidrome_trigger_failed"
            raise
    except Exception:
        metrics.success = False
        if not metrics.failure_reason:
            metrics.failure_reason = "unexpected_error"
        if outage is not None:
            # Also when a later step failed: the skipped files are still waiting.
            _retry_outage_scan()
        raise
    except BaseException:
        # The pod is shutting down (homelab#2763): ImportInterrupted from a
        # beets run, or Prefect's TerminationSignal between them.  Nothing
        # after the step it stopped ran, so the inbox's files stay there.
        metrics.success = False
        metrics.failure_reason = INTERRUPTED
        raise
    else:
        if outage is not None:
            # Pushed as a failed scan with its reason, but not raised (homelab#3335).
            metrics.success = False
            metrics.failure_reason = "musicbrainz_unavailable"
            _retry_outage_scan()
    finally:
        metrics.duration_seconds = int(time.monotonic() - start)
        metrics.lossless_items = scan.count_lossless_items()
        metrics.push()


# How long a flow that skips when busy waits for its lock. Not 0: Prefect wraps
# the whole acquire request in this timeout, so 0 times out before the server
# answers, even on a free limit (#174).
SKIP_IF_BUSY_SECONDS = 5

# How long the album tick waits for the albums slot (homelab#2626).  Each import
# grabs the next album, so imports run back to back with ~40 s between them, and
# a tick that skipped when busy almost never ran.  Prefect's server has a waiter
# retry within 30 s, so a waiting tick takes one of those gaps.  Under the
# 30-min tick interval, so two ticks never wait at once.
ALBUM_TICK_WAIT_SECONDS = 20 * 60

# How long a busy scan with files in the inbox waits for the pipeline slot
# (homelab#2761).  Album imports wait for the slot without a bound and take it
# back to back, so a scan that tried for SKIP_IF_BUSY_SECONDS and retried 5 min
# later lost to every one of them, and the inbox waited out the whole stretch
# of imports.  As with the album tick, a waiting scan takes one of the gaps
# between chained imports.  Bounded, so a slot that stays held (a long fetch)
# ends in the retry rather than a scan run that never ends.  30 min outlasts
# what usually holds the slot: a few album imports of 3-8 min each, or another
# scan importing a full Soulseek batch (60 files at about 17 s each, then the
# library-wide steps: about 21 min).  At 20 min, a scan queued behind such a
# batch gave up a minute before the slot came free.
SCAN_WAIT_SECONDS = 30 * 60

# The slot a busy scan holds while it waits for ``pipeline`` (homelab#2761), so
# at most one scan waits, RUNNING included: each batch the file watcher sees
# triggers a scan, and every one would otherwise wait too.  One slot, created
# in ``prefect_client.ensure_concurrency_limits``.
SCAN_WAITER_SLOT = "scan-wait"


class Busy(Exception):
    """:func:`hold` waited its bound and another run still holds the slot.

    Not a TimeoutError, which a timeout inside the held block raises too."""


@contextlib.contextmanager
def hold(name: str, wait: float | None = None) -> Iterator[None]:
    """Hold the *name* concurrency slot for the block, waiting as long as it
    takes, or up to *wait* seconds and then raising :class:`Busy`.

    A wait says so (homelab#2596): ``[WAIT]`` when another run holds the slot,
    then how long it took.  Before, a flow waiting on a slot was silent, so a
    stalled pipeline looked idle.  The wait line names the holder, and the run
    records itself as the holder while it holds the slot (homelab#2841,
    :mod:`music_service.slots`).  A slot whose holder died stays held until
    its lease expires (Prefect's default lease is 300 s)."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(concurrency(name, occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS))
        except TimeoutError:
            logger = get_run_logger()
            logger.info("[WAIT] The %s slot is held by another run (%s); waiting for it", name, slots.describe(name))
            start = time.monotonic()
            bound = {} if wait is None else {"timeout_seconds": wait}
            try:
                stack.enter_context(concurrency(name, occupy=1, **bound))
            except TimeoutError:
                raise Busy(name) from None
            logger.info("[WAIT] Got the %s slot after %ds", name, time.monotonic() - start)
        stack.enter_context(slots.held(name))
        yield


# Flow names are prefixed because the document-pipeline service serves its
# own flows against the same Prefect server. Prefect keys a deployment on
# flow name + deployment name, so a bare "scan" resolved to one shared
# record that both runners polled and each crashed on the other's
# entrypoint. "fetch" is prefixed too so it cannot repeat that.
@flow(name="music-fetch", log_prints=True)
def fetch_and_scan_flow() -> None:
    """Fetch: spotdl sync, then scan inbox.

    The fetch tasks share one ``ingest_run`` with ``ingest.run()``, so the music_ingest
    push (cookie expiry included) is the same in both paths (#203).
    """
    with hold("pipeline"):
        with ingest.ingest_run() as metrics:
            preflight_task(metrics)
            reconcile_playlists_task(metrics)
            spotdl_sync_task(metrics)
        try:
            _run_scan_tasks()
        finally:
            prune_events_task()


@flow(name="music-scan", log_prints=True)
def scan_flow() -> None:
    """Scan: import inbox, regenerate playlists."""
    from music_fetch import state  # noqa: PLC0415

    logger = get_run_logger()
    try:
        state.check()
    except state.Unavailable as exc:
        # The playlist stores and the album records are in the database (homelab#2410):
        # the inbox waits for the next scan rather than import against no state.
        logger.warning("[DB-DOWN] Scan skipped — the music database is down: %s", exc)
        return
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(concurrency("pipeline", occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS))
        except TimeoutError:
            if not _wait_busy_scan(stack):
                return
        else:
            stack.enter_context(slots.held("pipeline"))
        _run_scan_tasks()


def _wait_busy_scan(stack: contextlib.ExitStack) -> bool:
    """A scan that found ``pipeline`` busy with files in the inbox waits for it,
    up to ``SCAN_WAIT_SECONDS`` (homelab#2761), and returns whether it got it:
    the slot is then held on *stack*.  Album imports wait for ``pipeline``
    without a bound, so a scan that only retried later lost the slot to each
    of them in turn.

    At most one scan waits: the waiter holds ``SCAN_WAITER_SLOT``, and a busy
    scan that finds it held exits, since the waiter's import takes its files
    too.  The waiter lets it go as soon as it has ``pipeline`` and before it
    imports, so a file landing during the import queues the next waiter.
    Prefect renews the waiter slot's lease while it is held, so a long wait
    keeps it.  When the wait runs out, or the waiter slot can't be taken, the
    scan falls back to :func:`_retry_busy_scan`.  An empty inbox skips."""
    logger = get_run_logger()
    try:
        waiting: int | None = scan.inbox_audio_count()
    except OSError:
        logger.warning("Could not count the inbox's files; waiting for the pipeline slot anyway", exc_info=True)
        waiting = None
    if waiting == 0:
        logger.info("Scan skipped — pipeline busy (fetch or scan already running); the inbox is empty")
        return False
    count = "?" if waiting is None else str(waiting)
    with contextlib.ExitStack() as waiter:
        try:
            # strict: a missing limit raises rather than letting every scan wait.
            waiter.enter_context(concurrency(SCAN_WAITER_SLOT, occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS,
                                             strict=True, raise_on_lease_renewal_failure=False))
        except TimeoutError:
            logger.info("Scan skipped — pipeline busy; another scan is already waiting for the slot "
                        "(%s file(s) waiting)", count)
            return False
        except Exception:
            logger.warning("Could not take the %s slot; scheduling a retry instead of waiting",
                           SCAN_WAITER_SLOT, exc_info=True)
            _retry_busy_scan(count)
            return False
        try:
            stack.enter_context(hold("pipeline", wait=SCAN_WAIT_SECONDS))
        except Busy:
            logger.info("[WAIT] The pipeline slot was still held after %d min (%s)", SCAN_WAIT_SECONDS // 60,
                        slots.describe("pipeline"))
            _retry_busy_scan(count)
            return False
    return True


def _retry_busy_scan(count: str) -> None:
    """A busy scan that could not wait for ``pipeline`` (:func:`_wait_busy_scan`)
    schedules another, ``SCAN_RETRY_SECONDS`` on, for the *count* files in the
    inbox (homelab#2751).  Nothing else retries a skipped scan: ``music-scan``
    has no schedule, the file watcher fires only on new files, and album imports
    no longer import the whole inbox.  A retry that can't get the slot either
    schedules the next, so the inbox always ends with a scan that ran; at most
    one is scheduled (:func:`prefect_client.schedule_scan_retry`)."""
    from music_service import prefect_client  # noqa: PLC0415

    _schedule_retry("Scan skipped — pipeline busy", prefect_client.SCAN_RETRY_SECONDS, count)


def _retry_outage_scan() -> None:
    """A scan that a MusicBrainz outage left files in the inbox for (#264)
    schedules another, ``SCAN_OUTAGE_RETRY_SECONDS`` on (#508): as for a busy
    scan (:func:`_retry_busy_scan`), nothing else would scan them before the
    nightly, and a Soulseek pull waits for an empty inbox (homelab#2698).  A
    retry that meets the outage again schedules the next; at most one is
    scheduled.  Without a Prefect server (direct mode) there is no deployment
    to schedule, and the files wait for the next trigger."""
    from music_service import prefect_client  # noqa: PLC0415

    if not prefect_client._has_server():
        return
    try:
        waiting: int | None = scan.inbox_audio_count()
    except OSError:
        get_run_logger().warning("Could not count the inbox's files; scheduling a retry anyway", exc_info=True)
        waiting = None
    if waiting == 0:
        return
    _schedule_retry("MusicBrainz unavailable", prefect_client.SCAN_OUTAGE_RETRY_SECONDS,
                    "?" if waiting is None else str(waiting))


def _schedule_retry(why: str, delay: int, count: str) -> None:
    """Schedule one ``music-scan`` run *delay* seconds on for the *count* files
    waiting (:func:`prefect_client.schedule_scan_retry`), logging *why*.
    Never raises."""
    from music_service import prefect_client  # noqa: PLC0415

    logger = get_run_logger()
    try:
        scheduled = prefect_client.schedule_scan_retry(delay)
    except Exception:
        logger.exception("%s; scheduling the retry failed (%s file(s) waiting for the next trigger)", why, count)
        return
    if scheduled:
        logger.info("%s; retrying in %d min (%s file(s) waiting)", why, delay // 60, count)
    else:
        logger.info("%s; a scan is already waiting to run (%s file(s) waiting)", why, count)


# ---------------------------------------------------------------------------
# Album mode (#168)
# ---------------------------------------------------------------------------


class _TickLibrary:
    """The album tick's one read of the library, shared by its hooks (homelab#3051).

    Each hook used to read the whole library on its first call and keep it
    for the rest of the tick: up to five reads at once, about 340 MB each on
    a library of 36,600 items, so a tick took 1.6 GB and OOM-killed the pod
    beside a long job.  Now the hooks share one read, and each index over it
    (:meth:`get`) is built once.

    :meth:`drop` forgets them all when an import changed the library, as
    ``have``'s own read was dropped before; the next hook that asks reads
    the library again.  The tick's own writes (``have``'s links, the
    AcoustID fill) change the shared items in place and store them, so a
    later hook sees them as a read of its own would have.

    The tick reads by ranges of IDs (*batched*, ``all_items_in_batches``):
    one query held its whole result beside the items built from it, and
    SQLite's read lock for as long beside a scan's imports (homelab#2665).
    On the live-sized synthetic library of music-pipeline#546 that took the
    tick's peak from 532 to 490 MB above the process's.  The ranges are not
    one consistent state: an item an import adds while they're read has an
    ID past the last range and waits for the next tick, and one retired or
    retagged meanwhile is seen as it was or as it is.  Without *batched*
    (the hooks made on their own, for an album import) it is one query."""

    def __init__(self, lib, batched: bool = False) -> None:
        self.lib = lib
        self._batched = batched
        self._items: list | None = None
        self._built: dict[str, object] = {}

    def items(self) -> list:
        if self._items is None:
            read = self.lib.all_items_in_batches if self._batched else self.lib.all_items
            self._items = list(read())
        return self._items

    def get(self, name: str, build):
        """``build(items)`` over the read, built once until :meth:`drop`."""
        if name not in self._built:
            self._built[name] = build(self.items())
        return self._built[name]

    def drop(self) -> None:
        self._items = None
        self._built.clear()


def _item_index(items):
    from music_scan.identity import ItemIndex  # noqa: PLC0415

    return ItemIndex(items)


def _items_by_album(items) -> dict[str, list]:
    from music_scan.playlists import by_album_id  # noqa: PLC0415

    # Never empty, as each hook's own copy wasn't: it marked the library read.
    return by_album_id(items) or {"": []}


def _items_by_stamp(items) -> dict[str, list]:
    from music_scan.playlists import by_stamp  # noqa: PLC0415

    return by_stamp(items) or {"": []}


def _resolves(shared: _TickLibrary):
    """Whether a store song is in the library, by Spotify ID or ISRC
    (``want_albums.resolves_by``'s test), over the tick's one index."""
    return lambda song: shared.get("index", _item_index).match_song(song, words=False)[0] is not None


def _album_request_recordings(lib, fill=None, shared: _TickLibrary | None = None):
    """The tick's ``recordings`` hook (homelab#2478): the MusicBrainz recordings
    of the library items stamped with an album record's key, an album
    request's fallback tracks among them, and of those on one of its Spotify
    albums (an album playlist's copies, from before the stage 3 cutover made
    it a request's).  The library is read once a tick (*shared*, the tick's
    :class:`_TickLibrary`).

    With *fill* (``request_fill.Filler``, homelab#2589), those items without a
    recording ID that AcoustID places on a track the request still lacks hold
    it too: *fill* stores the recording on each, with its event."""
    from music_scan.music_pipeline import FALLBACK_RECORDING  # noqa: PLC0415

    shared = shared or _TickLibrary(lib)

    def recordings(key: str, record: dict) -> set[str]:
        stamped = shared.get("by_stamp", _items_by_stamp)
        on_album = shared.get("by_album_id", _items_by_album)
        items = [*stamped.get(key, ()), *(i for sid in record.get("spotify_album_ids") or ()
                                          for i in on_album.get(sid, ()))]
        held = {r for i in items for r in (i.get(FALLBACK_RECORDING), i.get("mb_trackid")) if r}
        return held | fill(key, record, items, held) if fill else held

    return recordings


def _request_fill(lib):
    """The AcoustID fill of a request's items without a recording ID (homelab#2589),
    its writes under the pipeline lock (beets' SQLite has one writer)."""
    from music_scan.request_fill import Filler  # noqa: PLC0415

    return Filler(lib, lock=lambda: hold("pipeline"))


def _after_album_import() -> None:
    """What an album import still runs of the scan's later steps for its own
    release (homelab#2751): the playlists and a Navidrome rescan.  After the
    claim, the Spotify IDs and canon, so the ``.m3u`` files list the release by
    its stamp and IDs and Navidrome sees its canonical paths.

    The playlists skip when busy rather than wait: whatever holds ``pipeline``
    is most likely a fetch or scan, which regenerates them itself once done,
    and waiting here would keep the albums slot behind it.  Never raises: the
    release is imported and judged, and the next scan does both again."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(concurrency("pipeline", occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS))
        except TimeoutError:
            get_run_logger().info(
                "Album import: playlists not regenerated — pipeline busy; the next scan regenerates them")
        else:
            stack.enter_context(slots.held("pipeline"))
            try:
                regen_playlists_task()
            except Exception:
                get_run_logger().exception("Album import: regenerating the playlists failed; the next scan retries it")
    try:
        navidrome_task()
    except Exception:
        get_run_logger().exception("Album import: the Navidrome rescan failed; the next scan asks again")


def _album_library_hooks(lib, shared: _TickLibrary | None = None):
    """have / missing / complete callbacks over one open beets library.

    ``have`` reads the whole library once a tick (*shared*, the tick's
    :class:`_TickLibrary`); ``complete`` imports a finished download and
    drops the read, since the import changed the library.  ``have`` is true
    when the library holds the album whole (#268),
    each track resolved by Spotify ID or ISRC as the store view resolves it
    (homelab#1914: ``sources`` is not membership); it tags the tracks with the
    playlist (#187).  ``missing`` lists the tracks the library lacks, tagging
    nothing (#205).
    """
    import music_fetch.albums as albums  # noqa: PLC0415
    from music_scan.identity import ItemIndex  # noqa: PLC0415

    shared = shared or _TickLibrary(lib)
    none = ItemIndex([])

    def indexes(playlist: str) -> tuple[ItemIndex, ItemIndex]:
        # No playlist index: an entry resolves to any item by ID or ISRC.
        return none, shared.get("index", _item_index)

    def have(key: str, record: dict) -> bool:
        library = indexes(next(iter(record.get("playlists", {})), ""))[1]
        albums_by_id = shared.get("by_album_id", _items_by_album)
        albums_by_stamp = shared.get("by_stamp", _items_by_stamp)
        if not scan.have_album(lambda pl: indexes(pl)[0], library, albums_by_id, key, record, albums_by_stamp):
            return False
        # Links the items found outside the playlist: a write (#506).
        with hold("pipeline"):
            for playlist, tracks in record["playlists"].items():
                scan.have_or_link(*indexes(playlist), playlist, tracks)
        return True

    def missing(playlist: str, tracks: list[list]) -> list[list]:
        source, library = indexes(playlist)
        return scan.missing_tracks(source, tracks, library)

    imported: list[bool] = []  # whether this completion ran the import

    def import_inbox(folder) -> None:
        # Only the release's own folder (homelab#2751): the rest of the inbox
        # is the scan's, and imported here it held the albums slot for as long
        # as beets took over it.  Waits for a running fetch or scan: beets'
        # SQLite has one writer.
        with hold("pipeline"):
            imported.append(True)
            try:
                beet_import_task(folder)
            except MusicBrainzUnavailable as exc:
                # Not the release's fault: retried without blame (#264).  The
                # files beets skipped stay in the folder, which goes back.
                raise albums.ImportDeferred(str(exc)) from exc
            # Where import_rest finds the files beets couldn't match (#279).
            quarantine_task(folder)

    def add_source(have_source: str, new_source: str, tracks: list[list[str]]) -> None:
        with hold("pipeline"):
            scan.add_source(lib, have_source, new_source, tracks)

    def import_rest(playlist: str, job: str) -> int:
        # The files the singleton import couldn't match are the album's too (#279).
        from music_scan import release  # noqa: PLC0415

        with hold("pipeline"):
            return release.import_rest(scan.QUARANTINE, scan.INBOX, playlist, job)

    def claim(playlist: str, since: float, key: str, guid: str, job: str) -> list[albums.Claimed]:
        from music_scan import release  # noqa: PLC0415

        with hold("pipeline"):
            # The lengths tell unsplit disc images from tracks (homelab#2688).
            return [albums.Claimed(i.title or "", i.length or 0.0)
                    for i in release.claim(lib.all_items(), playlist, since, key, guid, job)]

    def retire(key: str, record: dict, keep: str | None, drop: str | None) -> int:
        # Another copy of the album, or this one when it is another album (#279);
        # the .m3u files listed them, so regenerate.
        from music_scan import release  # noqa: PLC0415

        with hold("pipeline"):
            n = release.retire(lib, key, record, keep, drop, scan.store_listings())
            if n:
                scan.regen_playlists()
        return n

    def identify(folder) -> dict | None:
        from music_scan import release  # noqa: PLC0415

        return release.identify(folder)

    def one_format(folder, key: str) -> dict | None:
        from music_scan import release  # noqa: PLC0415

        return release.one_format(folder, key)

    def set_apart(folder, key: str, record: dict) -> dict | None:
        from music_scan import release  # noqa: PLC0415

        return release.set_apart(folder, key, record)

    def place(playlist: str, key: str, since: float, release: str | None) -> None:
        # Before tag_ids (homelab#2680): the release's items imported at track 0 take the
        # slot and recording their fingerprint names on the files' release, so the number
        # rung can link them.  The lookups run outside the slot, the writes under it; a
        # failure leaves them at track 0 for backfill_album_ids, and the import goes on.
        from music_scan import unnumbered  # noqa: PLC0415

        try:
            unnumbered.at_import(lib, playlist, key, since, release, lock=lambda: hold("pipeline"))
        except Exception:
            unnumbered.logger.exception("Placing the items at track 0 failed; backfill_album_ids retries it")

    def tag_ids(playlist: str, tracks: list[list], since: float, tracks_count: int, key: str) -> None:
        # Every step writes the library, so all of them hold the slot, as one
        # block (#506): the IDs and canon ran outside it, raced a scan's beet
        # import and hit 'database is locked'.  One block, so no scan imports
        # between the IDs and canon, and the steps below take no slot of their
        # own (a second hold of a 1-slot limit in the same run waits forever).
        with hold("pipeline"):
            scan.tag_album_ids(lib, playlist, tracks, since, tracks_count, key)
            retire_held()
            canon_albums(playlist, since)
            supersede(playlist, since, tracks_count, tracks, key)
            embed_covers(playlist, since)

    def retire_held() -> None:
        # After tag_album_ids (#294): the release's new Spotify IDs may show it
        # holds an extra's recording.  Before canon, so the extra no longer
        # holds a path canon moves a release item onto (#283).
        from music_scan import release  # noqa: PLC0415

        try:
            if release.retire_held(lib):
                scan.regen_playlists()
        except Exception:
            release.logger.exception("Retiring held extras failed; the next scan retries it")

    def canon_albums(playlist: str, since: float) -> None:
        # Needs the Spotify IDs tag_album_ids just set (#209); before embed_covers,
        # which then only covers what the canonical album had no art for.
        from music_scan import canon  # noqa: PLC0415

        fresh = [i for i in lib.items_by_source(playlist) if (i.added or 0) >= since]
        try:
            canon.canonicalize_items(fresh)
        except Exception:
            canon.logger.exception("Canonical albums failed; the next scan or music-canon-albums retries it")

    def supersede(playlist: str, since: float, tracks_count: int, tracks: list[list], key: str) -> None:
        # After canon, which files the loose items' slots (#266).  The .m3u
        # files listed the loose items, so regenerate.  The release is the
        # items claim stamped with this record (homelab#2531): the time window
        # alone also holds another album's import that finished meanwhile, whose
        # Spotify album then decided which loose items were "on the album".
        from music_scan import supersede as sup  # noqa: PLC0415
        from music_scan.navidrome import trigger_scan  # noqa: PLC0415

        try:
            fresh = [i for i in lib.items_by_source(playlist)
                     if i.get("via") == "usenet" and (i.added or 0) >= since
                     and str(i.get("album_record") or "") == str(key)]
            n = sup.after_import(lib, fresh, tracks_count, tracks)
            if n:
                scan.regen_playlists()
                trigger_scan()
        except Exception:
            sup.logger.exception("Superseding loose copies failed; music-canon-albums retries it")

    def embed_covers(playlist: str, since: float) -> None:
        # Needs the Spotify IDs tag_album_ids just set (#204).  The import's
        # Navidrome rescan ran before this, so ask for another.
        from music_scan import cover  # noqa: PLC0415
        from music_scan.navidrome import trigger_scan  # noqa: PLC0415

        fresh = [i for i in lib.items_by_source(playlist) if (i.added or 0) >= since]
        try:
            if cover.embed_covers(fresh, cover.covers_by_id()):
                trigger_scan()
        except Exception:
            cover.logger.exception("Album covers: embedding failed; music-embed-covers retries it")

    def complete(state, completion) -> str | None:
        imported.clear()
        # save: the import's start is in the database before beets runs (homelab#2603).
        status = albums.complete(state, completion, import_inbox, claim, add_source, tag_ids, retire,
                                 identify=identify, import_rest=import_rest, save=state.save, one_format=one_format,
                                 set_apart=set_apart, place=place)
        if imported:
            _after_album_import()
        shared.drop()
        return status

    return have, missing, complete


def _album_mixed_hook(lib, shared: _TickLibrary | None = None):
    """``mixed(key, record)`` over one open beets library: why the record's
    album is mixed from several releases (``release.mixed_reasons``, #288).
    Reads the library once a tick (*shared*, the tick's :class:`_TickLibrary`)
    and the stores once, when first called.  The album's items are those
    on its primary Spotify album, never on its key (a row id, homelab#2478)."""
    from music_fetch.state import primary_spotify  # noqa: PLC0415
    from music_scan import release  # noqa: PLC0415

    shared = shared or _TickLibrary(lib)
    listed: list = []

    def mixed(key: str, record: dict) -> list[str]:
        on_album = shared.get("by_album_id", _items_by_album)
        if not listed:
            listed.append(scan.store_listings())
        return release.mixed_reasons(key, record, on_album.get(primary_spotify(record) or "", []), listed[0])

    return mixed


def _album_wants_hook(lib, shared: _TickLibrary | None = None):
    """``wants(playlist)`` over one open beets library: every album of a
    spotdl playlist's want list (``want_albums.group``, #324), with the
    position of its first wanted track; the feed applies the threshold
    across playlists.  The want list is the nightly's before backoff and
    before album mode's own hold, which it feeds.  Reads the library once a
    tick (*shared*, the tick's :class:`_TickLibrary`) and the held URLs
    once, when first called."""
    from music_fetch import store  # noqa: PLC0415
    from music_scan import want_albums  # noqa: PLC0415
    from music_scan.held import held_urls  # noqa: PLC0415

    shared = shared or _TickLibrary(lib)
    cache: dict = {}

    def wants(name: str) -> list[tuple[str, int, list[dict]]]:
        if not cache:
            cache.update(held=held_urls(scan.QUARANTINE, scan.SPOTDL_DIR))
        playlist = store.load(name)
        if playlist is None:
            return []
        report = want_albums.group(name, playlist.songs, _resolves(shared), cache["held"])
        return [(a.key, a.first, a.wanted) for a in report.albums]

    return wants


def _album_library_feed_hook(lib, shared: _TickLibrary | None = None):
    """``library()`` over one open beets library: every Spotify album the
    library's items and the stores' tracks reference
    (``want_albums.library_view``, homelab#2403), for the library-wide feed.
    The items are the tick's one read (*shared*, its :class:`_TickLibrary`)."""
    from music_scan import want_albums  # noqa: PLC0415

    shared = shared or _TickLibrary(lib)

    def library() -> list[tuple[str, int, int, bool, dict[str, list[dict]]]]:
        view, _ = want_albums.library_view(shared.items(), want_albums.read_stores(), _resolves(shared))
        return [(a.key, a.refs, a.tracks, a.whole, a.on) for a in view]

    return library


@task(name="album-tick", log_prints=True)
def album_tick_task(settings) -> None:
    """Refresh album playlists, recover lost import triggers and top the Usenet queue up."""
    import functools  # noqa: PLC0415

    import music_fetch.albums as albums  # noqa: PLC0415
    from music_fetch import album_requests, stranded  # noqa: PLC0415
    from music_fetch.spotdl_ops import SpotifyPlaylists  # noqa: PLC0415
    from music_fetch.usenet import Prowlarr, Sabnzbd  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415

    logger = get_run_logger()
    conf = load_playlists(ingest.CONF_PATH)
    playlists = [(p.name, p.url) for p in conf if p.album]
    # Usenet first for every spotdl playlist's albums (#324); an album or nosync
    # playlist has no nightly want list to feed.
    want_playlists = [p.name for p in conf if not p.album and not p.nosync]
    if not playlists and not want_playlists:
        logger.info("No album or spotdl playlists in playlists.conf")
        return

    # One rate-limited MusicBrainz for the request fallback and Later's automatic requests (homelab#2535).
    musicbrainz = album_requests.musicbrainz()
    with MusicLibrary(scan.LIBRARY_DB) as lib:
        # One read of the library for every hook, by ranges of IDs (homelab#3051).
        shared = _TickLibrary(lib, batched=True)
        have, missing, complete = _album_library_hooks(lib, shared)
        albums.tick(
            playlists,
            SpotifyPlaylists(ingest.COOKIE_FILE),
            Prowlarr(),
            Sabnzbd(),
            have,
            settings,
            on_completion=complete,
            missing=missing,
            mixed=_album_mixed_hook(lib, shared),
            want_playlists=want_playlists,
            wants=_album_wants_hook(lib, shared),
            library=_album_library_feed_hook(lib, shared),
            request_songs=functools.partial(album_requests.release_songs, musicbrainz),
            recordings=_album_request_recordings(lib, _request_fill(lib), shared),
            later_get=musicbrainz,
            stranded_lookup=stranded.musicbrainz_lookup(musicbrainz),
        )


@flow(name="music-albums", log_prints=True)
def albums_flow() -> None:
    """Album mode: download album-only playlists as whole albums from Usenet."""
    import music_fetch.albums as albums  # noqa: PLC0415

    logger = get_run_logger()
    settings = albums.Settings.from_env()
    if settings.mode == "off":
        logger.info("Album mode is off (ALBUM_MODE)")
        return
    # Waits for an import rather than skip (homelab#2626): the lost-trigger recovery,
    # a [RETRY]'s only retry, and the feeds run nowhere else.
    try:
        with hold("albums", wait=ALBUM_TICK_WAIT_SECONDS):
            album_tick_task(settings)
    except Busy:
        logger.info("Album tick skipped — another album run held the lock for %d min (%s)",
                    ALBUM_TICK_WAIT_SECONDS // 60, slots.describe("albums"))


@flow(name="music-album-import", log_prints=True)
def album_import_flow(nzo_id: str, ok: bool, path: str = "", fail_message: str = "") -> None:
    """A SABnzbd album job finished (/trigger-album-import): import it or
    blocklist the release, then grab the next album."""
    import music_fetch.albums as albums  # noqa: PLC0415
    from music_fetch.spotdl_ops import SpotifyPlaylists  # noqa: PLC0415
    from music_fetch.usenet import Prowlarr, Sabnzbd  # noqa: PLC0415
    from music_scan.library import MusicLibrary  # noqa: PLC0415

    def album_artists(album_id: str) -> list[str]:
        # The client is made only when an album's artists are read (homelab#2783).
        return SpotifyPlaylists(ingest.COOKIE_FILE).album_artists(album_id)

    logger = get_run_logger()
    settings = albums.Settings.from_env()
    # Waits for a tick: both read and write the album store.
    with hold("albums"):
        state = albums.State.load()
        success = False
        try:
            with MusicLibrary(scan.LIBRARY_DB) as lib:
                have, _, complete = _album_library_hooks(lib)
                status = complete(state, albums.Completion(nzo_id=nzo_id, ok=ok, path=path, fail_message=fail_message))
                if status is not None and settings.mode == "on":
                    albums.top_up(state, settings, Prowlarr(), Sabnzbd(), have, albums.TickResult(),
                                  album_artists=album_artists)
            success = True
        finally:
            state.save()
            albums.push_metrics(state, success)
    if status is not None and not ok:
        albums.forget_failed(Sabnzbd(), [nzo_id])
    logger.info("Album import for %s: %s", nzo_id, status or "not an album-mode job")


# ---------------------------------------------------------------------------
# Two-way playlist sync (homelab#2361)
# ---------------------------------------------------------------------------


def _pipeline_free() -> bool:
    """Whether the ``pipeline`` slot is free: taken within ``SKIP_IF_BUSY_SECONDS``
    and let go at once.  The sync probes it and doesn't hold it: a scan that
    found it held would skip, and its inbox wait for the next trigger."""
    try:
        with concurrency("pipeline", occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS):
            return True
    except TimeoutError:
        get_run_logger().info("[SYNC] The pipeline slot is held (%s)", slots.describe("pipeline"))
        return False


# How long a playlist cutover waits for the pipeline slot (homelab#2361, phase 4).
# It holds the slot for its few seconds, so no scan rewrites the .m3u it deletes;
# a busy slot leaves the cutover to the next cycle.
CUTOVER_WAIT_SECONDS = 5


@contextlib.contextmanager
def _hold_for_cutover() -> Iterator[None]:
    """Hold the ``pipeline`` slot for a playlist cutover, up to
    ``CUTOVER_WAIT_SECONDS`` of waiting, else raise ``playlist_cutover.SlotBusy``."""
    from music_scan import playlist_cutover  # noqa: PLC0415

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(hold("pipeline", wait=CUTOVER_WAIT_SECONDS))
        except Busy:
            raise playlist_cutover.SlotBusy("pipeline") from None
        yield


@flow(name="music-playlist-sync", log_prints=True)
def playlist_sync_flow() -> None:
    """One two-way playlist sync cycle (``PLAYLIST_SYNC``: ``dry-run`` reports;
    ``navidrome`` also cuts a ``twoway`` playlist over and writes a bound
    playlist's Navidrome side).

    A failed cycle is the ``error`` outcome on the Pushgateway, not a failed
    flow run: ``MusicPlaylistSyncFailing`` judges the rate, and a failed run
    every few hours would page through ``PrefectDeploymentFailing``."""
    from music_scan import playlist_sync_cycle  # noqa: PLC0415

    playlist_sync_cycle.run(_pipeline_free, _hold_for_cutover)
