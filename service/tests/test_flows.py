"""Tests for music_service.flows — task/flow wiring."""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest


# Prefect runs tasks and flows directly when called without a live server.
# Use the test harness so state writes go to an in-memory SQLite backend.
# The harness starts a Prefect server and by default gives it 30 s; on a slower
# host (pilot) that start takes longer, so every test here errored at setup. The
# timeout is set here, where the test lives, and nothing patches it at run time
# (homelab#3098).
PREFECT_SERVER_STARTUP_TIMEOUT = 240


@pytest.fixture(autouse=True, scope="module")
def prefect_test_env():
    from prefect.testing.utilities import prefect_test_harness
    with prefect_test_harness(server_startup_timeout=PREFECT_SERVER_STARTUP_TIMEOUT):
        yield


# ---------------------------------------------------------------------------
# Fetch tasks
# ---------------------------------------------------------------------------


def test_preflight_task_succeeds_when_no_reason():
    from music_service.flows import preflight_task
    with patch("music_service.flows.ingest") as mock_ingest:
        mock_ingest.preflight.return_value = None
        preflight_task(MagicMock())
        mock_ingest.preflight.assert_called_once()


def test_preflight_task_raises_on_failure():
    from music_service.flows import preflight_task
    with patch("music_service.flows.ingest") as mock_ingest:
        mock_ingest.preflight.return_value = "missing_cookies"
        metrics = MagicMock(failure_reason="")
        with pytest.raises(RuntimeError, match="missing_cookies"):
            preflight_task(metrics)
        assert metrics.failure_reason == "missing_cookies"


def test_reconcile_playlists_task_deletes_removed_playlists_and_queues_nothing():
    """homelab#1914: a playlist gone from playlists.conf loses its store and .m3u
    in reconcile_playlists itself; nothing is handed on to the sync."""
    from music_service.flows import reconcile_playlists_task
    with patch("music_service.flows.ingest") as mock_ingest:
        mock_ingest.reconcile_playlists.return_value = ["old-playlist"]
        assert reconcile_playlists_task(MagicMock()) is None
        mock_ingest.reconcile_playlists.assert_called_once_with()


def test_reconcile_playlists_task_sweeps_navidrome_with_the_conf_playlists():
    """homelab#2541: after the reconcile, Navidrome's playlists imported from a
    removed .m3u are swept; the playlists.conf names are never swept."""
    from music_service.flows import reconcile_playlists_task
    mix = MagicMock(nosync=False)
    mix.name = "mix"
    with patch("music_service.flows.ingest") as mock_ingest, \
            patch("music_service.flows.load_playlists", return_value=[mix]), \
            patch("music_scan.navidrome.sweep_playlists", return_value=["keep"]) as mock_sweep:
        mock_ingest.CONF_PATH.exists.return_value = True
        mock_ingest.reconcile_playlists.return_value = ["keep"]
        reconcile_playlists_task(MagicMock())
    mock_sweep.assert_called_once_with(mock_ingest.PLAYLISTS_DIR, {"mix"})


def test_reconcile_playlists_task_survives_a_navidrome_failure():
    from music_service.flows import reconcile_playlists_task
    metrics = MagicMock(failure_reason="")
    with patch("music_service.flows.ingest") as mock_ingest, \
            patch("music_service.flows.load_playlists", return_value=[]), \
            patch("music_scan.navidrome.sweep_playlists",
                  side_effect=RuntimeError("Navidrome login failed")) as mock_sweep:
        mock_ingest.CONF_PATH.exists.return_value = True
        mock_ingest.reconcile_playlists.return_value = []
        assert reconcile_playlists_task(metrics) is None
    mock_sweep.assert_called_once()
    assert metrics.failure_reason == ""


def test_reconcile_playlists_task_skips_the_sweep_without_playlists_conf():
    """No playlists.conf, no reconcile: nothing says which playlists to keep."""
    from music_service.flows import reconcile_playlists_task
    with patch("music_service.flows.ingest") as mock_ingest, \
            patch("music_scan.navidrome.sweep_playlists") as mock_sweep:
        mock_ingest.CONF_PATH.exists.return_value = False
        mock_ingest.reconcile_playlists.return_value = []
        reconcile_playlists_task(MagicMock())
    mock_sweep.assert_not_called()


def test_reconcile_playlists_task_marks_a_failure():
    from music_service.flows import reconcile_playlists_task
    metrics = MagicMock(failure_reason="")
    with patch("music_service.flows.ingest") as mock_ingest:
        mock_ingest.reconcile_playlists.side_effect = OSError("disk")
        with pytest.raises(OSError):
            reconcile_playlists_task(metrics)
    assert metrics.failure_reason == "reconcile_error"


def test_spotdl_sync_task_passes_metrics_and_the_sync_hooks():
    from music_service.flows import spotdl_sync_task
    metrics = MagicMock()
    hooks = {"resolves": MagicMock(), "held": frozenset({"Q"}), "in_library": MagicMock()}
    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan.sync_hooks", return_value=nullcontext(hooks)):
        assert spotdl_sync_task(metrics) is None
    mock_ingest.sync_playlists.assert_called_once_with(metrics, **hooks)
    metrics.push.assert_not_called()


def test_spotdl_sync_task_resolves_without_tagging_holds_and_links(tmp_path):
    """The sync's hooks (homelab#1914): ``resolves`` matches a library item by
    Spotify ID without tagging it, ``held`` is the downloads waiting in the inbox
    or quarantine, and ``in_library`` tags the item with the playlist (#187)."""
    from beets.library import Item

    from music_scan.library import MusicLibrary
    from music_service.flows import spotdl_sync_task

    db = tmp_path / "library.db"
    with MusicLibrary(db, tmp_path) as lib:
        item = Item(title="Song", artist="Artist", sources="liked", spotify_ids="A1")
        lib._lib.add(item)

    seen = {}

    def fake_sync(_metrics, resolves, held=frozenset(), in_library=None):
        seen["held"] = held
        seen["resolves"] = [resolves({"url": "https://open.spotify.com/track/A1"}),
                            resolves({"url": "https://open.spotify.com/track/ZZ"})]
        with MusicLibrary(db, tmp_path) as lib:
            seen["after_resolves"] = lib._lib.get_item(item.id).get("sources")
        seen["linked"] = [in_library("later", {"url": "https://open.spotify.com/track/A1"}),
                          in_library("later", {"url": "https://open.spotify.com/track/ZZ"})]

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan.LIBRARY_DB", db), \
         patch("music_service.flows.scan.held_urls", return_value=frozenset({"Q"})) as held_urls:
        mock_ingest.sync_playlists.side_effect = fake_sync
        spotdl_sync_task(MagicMock(tracks_linked=1))

    assert seen == {"held": frozenset({"Q"}), "resolves": [True, False], "after_resolves": "liked",
                    "linked": [True, False]}
    from music_service.flows import scan
    held_urls.assert_called_once_with(scan.QUARANTINE, scan.SPOTDL_DIR)
    with MusicLibrary(db, tmp_path) as lib:
        assert lib._lib.get_item(item.id).get("sources") == "liked,later"


# ---------------------------------------------------------------------------
# Scan tasks
# ---------------------------------------------------------------------------


def test_beet_import_task_returns_imported():
    from music_service.flows import beet_import_task
    with patch("music_service.flows.concurrency") as mock_concurrency, \
         patch("music_service.flows.scan") as mock_scan:
        mock_concurrency.return_value.__enter__.return_value = None
        mock_concurrency.return_value.__exit__.return_value = False
        mock_scan.run_inbox_import.return_value = [("Title", "Artist")]
        result = beet_import_task()
        assert result == [("Title", "Artist")]
        mock_scan.run_inbox_import.assert_called_once()
        mock_concurrency.assert_called_once_with("beet-import", occupy=1, timeout_seconds=5)


def test_quarantine_task_calls_quarantine():
    from music_service.flows import quarantine_task
    with patch("music_service.flows.scan") as mock_scan:
        quarantine_task()
        mock_scan.quarantine_inbox_leftovers.assert_called_once()


def test_asis_import_task_calls_asis_import():
    from music_service.flows import asis_import_task
    with patch("music_service.flows.scan") as mock_scan:
        asis_import_task()
        mock_scan.import_asis_from_quarantine.assert_called_once()


def test_regen_playlists_task_calls_regen():
    from music_service.flows import regen_playlists_task
    with patch("music_service.flows.scan") as mock_scan:
        regen_playlists_task()
        mock_scan.regen_playlists.assert_called_once_with(None)


# ---------------------------------------------------------------------------
# Flows
# ---------------------------------------------------------------------------


def test_fetch_flow_runs_fetch_then_scan():
    from music_service.flows import fetch_and_scan_flow
    call_order: list[str] = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_scan.library.MusicLibrary"), \
         patch("music_service.flows.concurrency") as mock_concurrency, \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"):
        mock_concurrency.return_value.__enter__.return_value = None
        mock_concurrency.return_value.__exit__.return_value = False
        mock_ingest.preflight.side_effect = lambda: call_order.append("preflight")
        mock_ingest.reconcile_playlists.side_effect = lambda: (call_order.append("reconcile-playlists"), [])[1]
        mock_ingest.sync_playlists.side_effect = lambda *_, **__: call_order.append("spotdl-sync")
        mock_scan.sync_hooks.return_value = nullcontext({})
        mock_scan.check_request_downloads.side_effect = lambda: (call_order.append("verify-requests"), {})[1]
        mock_scan.run_inbox_import.side_effect = lambda **_: (call_order.append("beet-import"), [])[1]

        fetch_and_scan_flow()

    assert call_order[:3] == ["preflight", "reconcile-playlists", "spotdl-sync"]
    assert call_order.index("verify-requests") < call_order.index("beet-import")
    mock_scan.run_inbox_import.assert_called_once()


def _flow_ingest_pushes(tmp_path, monkeypatch, *, preflight=None, linked=0):
    """Run fetch_and_scan_flow with only I/O stubbed: the real ingest_run, the real
    cookie file parsing and the real IngestMetrics.push, so the flow path itself is
    what's tested (#203).  Returns the music_ingest push bodies."""
    import music_fetch.ingest as ingest

    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1792766198\tSAPISID\tvalue\n",
        encoding="utf-8",
    )
    def fake_sync(metrics, **_hooks):
        metrics.tracks_linked += linked

    pushes: list[tuple[str, str]] = []
    monkeypatch.setattr("music_fetch.metrics._push", lambda body, job: pushes.append((body, job)))
    monkeypatch.setattr(ingest, "COOKIE_FILE", cookies)
    monkeypatch.setattr(ingest, "CONF_PATH", tmp_path / "playlists.conf")
    monkeypatch.setattr(ingest, "preflight", lambda: preflight)
    monkeypatch.setattr(ingest, "reconcile_playlists", lambda: [])
    monkeypatch.setattr(ingest, "sync_playlists", fake_sync)

    from music_service.flows import fetch_and_scan_flow
    with patch("music_service.flows.concurrency"), \
         patch("music_service.flows._run_scan_tasks"), \
         patch("music_service.flows.scan.sync_hooks", return_value=nullcontext({})):
        if preflight:
            with pytest.raises(RuntimeError):
                fetch_and_scan_flow()
        else:
            fetch_and_scan_flow()
    return [body for body, job in pushes if job == "music_ingest"]


def test_fetch_flow_pushes_cookie_expiry_and_linked(tmp_path, monkeypatch):
    """The nightly flow, not just ingest.run(), pushes the expiry gauge and the
    linked count in one music_ingest push (#203)."""
    bodies = _flow_ingest_pushes(tmp_path, monkeypatch, linked=2)
    assert len(bodies) == 1
    assert "music_ingest_cookies_expiry_timestamp_seconds 1792766198" in bodies[0]
    assert "music_ingest_tracks_linked_total 2" in bodies[0]
    assert "music_ingest_last_run_success 1" in bodies[0]


def test_fetch_flow_pushes_cookie_expiry_when_preflight_fails(tmp_path, monkeypatch):
    bodies = _flow_ingest_pushes(tmp_path, monkeypatch, preflight="auth_spotify")
    assert len(bodies) == 1
    assert "music_ingest_cookies_expiry_timestamp_seconds 1792766198" in bodies[0]
    assert 'reason="auth_spotify"' in bodies[0]


def test_scan_flow_runs_all_scan_steps_in_order():
    from music_service.flows import scan_flow
    call_order: list[str] = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency") as mock_concurrency:
        mock_concurrency.return_value.__enter__.return_value = None
        mock_concurrency.return_value.__exit__.return_value = False
        mock_scan.check_request_downloads.side_effect = lambda: (call_order.append("verify-requests"), {})[1]
        mock_scan.run_inbox_import.side_effect = lambda **_: (call_order.append("beet-import"), [])[1]
        mock_scan.quarantine_inbox_leftovers.side_effect = lambda **_: (call_order.append("quarantine"), 0)[1]
        mock_scan.import_asis_from_quarantine.side_effect = lambda: (call_order.append("asis-import"), 0)[1]
        mock_scan.regen_playlists.side_effect = lambda metrics: (call_order.append("regen-playlists"), {})[1]

        with patch("music_scan.process.run_beet_update") as mock_update, \
             patch("music_scan.navidrome.trigger_scan") as mock_navidrome, \
             patch("music_scan.library.MusicLibrary"), \
             patch("music_scan.canon._records", return_value={}), \
             patch("music_scan.release.retire_merged",
                   side_effect=lambda lib, records, listed: call_order.append("retire-merged") or 0), \
             patch("music_scan.release.retire_held", side_effect=lambda lib: call_order.append("retire-held") or 0), \
             patch("music_scan.canon.after_scan") as mock_canon:
            mock_update.side_effect = lambda: call_order.append("beet-update")
            mock_navidrome.side_effect = lambda: call_order.append("navidrome")
            mock_canon.side_effect = lambda lib, since: call_order.append("canon-albums")
            scan_flow()

    assert call_order == [
        "verify-requests",  # homelab#2546: the request fallback's confirmed downloads import in this scan
        "beet-import",
        "quarantine",
        "asis-import",
        "retire-merged",  # homelab#2545: before retire_held, which then sees the new extras
        "retire-held",
        "canon-albums",
        "beet-update",
        "regen-playlists",
        "navidrome",
    ]  # no removals before the import, no snapshot reconcile after Navidrome (homelab#1914)
    mock_ingest.preflight.assert_not_called()
    mock_ingest.sync_playlists.assert_not_called()


def test_scan_flow_skips_when_pipeline_busy():
    """Scan exits immediately if the pipeline concurrency slot is taken."""
    from music_service.flows import scan_flow
    with patch("music_service.flows.concurrency") as mock_concurrency, \
         patch("music_fetch.state.check"), \
         patch("music_service.flows.scan.inbox_audio_count", return_value=0), \
         patch("music_service.prefect_client.schedule_scan_retry") as retry, \
         patch("music_service.flows._run_scan_tasks") as run_scan:
        mock_concurrency.return_value.__enter__.side_effect = TimeoutError
        mock_concurrency.return_value.__exit__.return_value = False
        scan_flow()
        run_scan.assert_not_called()
        retry.assert_not_called()


@pytest.fixture
def scan_deployment():
    """The ``music-scan`` deployment on the test server, with no runs: the
    busy scan's retry is a run of it (homelab#2751)."""
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import FlowRunFilter, FlowRunFilterDeploymentId

    from music_service import prefect_client

    with get_client(sync_client=True) as client:
        flow_id = client.create_flow_from_name("music-scan")
        deployment_id = client.create_deployment(flow_id, "music-scan")
        for run in client.read_flow_runs(flow_run_filter=FlowRunFilter(
                deployment_id=FlowRunFilterDeploymentId(any_=[deployment_id]))):
            client.delete_flow_run(run.id)
    assert prefect_client.SCAN_DEPLOYMENT == "music-scan/music-scan"
    return deployment_id


def _scheduled_scans(deployment_id) -> list:
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import (
        FlowRunFilter, FlowRunFilterDeploymentId, FlowRunFilterState, FlowRunFilterStateType)
    from prefect.client.schemas.objects import StateType

    with get_client(sync_client=True) as client:
        return client.read_flow_runs(flow_run_filter=FlowRunFilter(
            deployment_id=FlowRunFilterDeploymentId(any_=[deployment_id]),
            state=FlowRunFilterState(type=FlowRunFilterStateType(any_=[StateType.SCHEDULED]))))


def _slots(events: list, **held):
    """A stand-in for ``concurrency``: a name in *held* raises its value on entry
    (or, when callable, what it returns for the call's ``timeout_seconds``, None
    taking the slot); any other name is free.  Takes and releases go to *events*."""
    import contextlib

    @contextlib.contextmanager
    def slot(name, occupy=1, timeout_seconds=None, **kwargs):
        outcome = held.get(name)
        if callable(outcome):
            outcome = outcome(timeout_seconds)
        if outcome is not None:
            events.append(("busy", name, timeout_seconds))
            raise outcome
        events.append(("take", name, timeout_seconds))
        try:
            yield
        finally:
            events.append(("release", name))

    return slot


def _busy_scan(inbox, events: list | None = None, **held) -> list[str]:
    """Run the scan flow with *inbox* as the inbox and the slots as :func:`_slots`
    has them, ``pipeline`` held throughout unless *held* says otherwise; returns
    what it logged.  *events* gets the slot takes and releases, and ``scan`` for
    the scan's steps."""
    from music_service import flows

    events = [] if events is None else events
    held.setdefault("pipeline", TimeoutError())
    with patch.object(flows, "concurrency", side_effect=_slots(events, **held)), \
         patch("music_fetch.state.check"), \
         patch.object(flows.scan, "INBOX", inbox), \
         patch.object(flows, "get_run_logger") as logger, \
         patch.object(flows, "_run_scan_tasks", side_effect=lambda: events.append("scan")):
        flows.scan_flow()
    logger.return_value.exception.assert_not_called()
    return [c.args[0] % c.args[1:] for c in logger.return_value.info.call_args_list]


def _freed_after_a_wait(timeout_seconds):
    """``pipeline`` as a chained album import holds it: busy for the probes,
    taken by a bounded wait (homelab#2761)."""
    from music_service import flows

    return None if timeout_seconds == flows.SCAN_WAIT_SECONDS else TimeoutError()


def test_a_busy_scan_with_files_waits_for_the_pipeline_then_runs(tmp_path, scan_deployment):
    """homelab#2761: album imports wait for the pipeline without a bound, so a
    scan that only retried later lost to each; it waits too, holding the waiter
    slot until it has the pipeline and letting it go before it imports."""
    from music_service import flows

    events: list = []
    logged = _busy_scan(_inbox_batch(tmp_path), events, pipeline=_freed_after_a_wait)
    assert events == [
        ("busy", "pipeline", flows.SKIP_IF_BUSY_SECONDS),
        ("take", flows.SCAN_WAITER_SLOT, flows.SKIP_IF_BUSY_SECONDS),
        ("busy", "pipeline", flows.SKIP_IF_BUSY_SECONDS),
        ("take", "pipeline", flows.SCAN_WAIT_SECONDS),
        ("release", flows.SCAN_WAITER_SLOT),  # a file landing during the import queues the next waiter
        "scan",
        ("release", "pipeline"),
    ]
    assert logged[0] == "[WAIT] The pipeline slot is held by another run (no holder recorded: a CLI run in the pod?); waiting for it"
    assert logged[1].startswith("[WAIT] Got the pipeline slot after ")
    assert len(logged) == 2
    assert _scheduled_scans(scan_deployment) == []


def test_a_busy_scan_while_another_waits_exits_without_waiting(tmp_path, scan_deployment):
    """homelab#2761: at most one scan waits, the waiter RUNNING included; its import takes these files too."""
    from music_service import flows

    events: list = []
    logged = _busy_scan(_inbox_batch(tmp_path), events, **{flows.SCAN_WAITER_SLOT: TimeoutError()})
    assert events == [("busy", "pipeline", flows.SKIP_IF_BUSY_SECONDS),
                      ("busy", flows.SCAN_WAITER_SLOT, flows.SKIP_IF_BUSY_SECONDS)]
    assert logged == ["Scan skipped — pipeline busy; another scan is already waiting for the slot "
                      "(2 file(s) waiting)"]
    assert _scheduled_scans(scan_deployment) == []


def test_a_busy_scan_whose_wait_runs_out_schedules_one_retry(tmp_path, scan_deployment):
    """homelab#2751, homelab#2761: a scan that waited its bound schedules one
    more, SCAN_RETRY_SECONDS on, so the inbox still ends with a scan that ran;
    a second whose wait runs out while it is scheduled adds none."""
    from datetime import datetime, timedelta, timezone

    from music_service import flows, prefect_client

    events: list = []
    logged = _busy_scan(_inbox_batch(tmp_path), events)
    assert "scan" not in events
    assert ("release", flows.SCAN_WAITER_SLOT) in events
    (retry,) = _scheduled_scans(scan_deployment)
    due = datetime.now(timezone.utc) + timedelta(seconds=prefect_client.SCAN_RETRY_SECONDS)
    assert abs((retry.expected_start_time - due).total_seconds()) < 60
    # The scan's own count: the file still copying and the cover aren't waiting.
    assert logged == ["[WAIT] The pipeline slot is held by another run (no holder recorded: a CLI run in the pod?); waiting for it",
                      "[WAIT] The pipeline slot was still held after 30 min (no holder recorded: a CLI run in the pod?)",
                      "Scan skipped — pipeline busy; retrying in 5 min (2 file(s) waiting)"]

    logged = _busy_scan(_inbox_batch(tmp_path / "again"))
    assert [r.id for r in _scheduled_scans(scan_deployment)] == [retry.id]
    assert logged[-1] == "Scan skipped — pipeline busy; a scan is already waiting to run (2 file(s) waiting)"


def test_a_busy_scan_that_cannot_take_the_waiter_slot_schedules_a_retry(tmp_path, scan_deployment):
    """homelab#2761: the waiter slot missing (strict) or the server failing is
    no reason to leave the inbox: the scan falls back to the retry."""
    from music_service import flows

    events: list = []
    logged = _busy_scan(_inbox_batch(tmp_path), events,
                        **{flows.SCAN_WAITER_SLOT: RuntimeError("no such limit")})
    assert ("take", "pipeline", flows.SCAN_WAIT_SECONDS) not in events
    assert len(_scheduled_scans(scan_deployment)) == 1
    assert logged == ["Scan skipped — pipeline busy; retrying in 5 min (2 file(s) waiting)"]


def test_the_waiter_slot_is_strict():
    """A missing ``scan-wait`` limit must not let every busy scan wait: Prefect
    ignores a missing limit unless strict, and then the waiter would be no limit."""
    import contextlib

    from music_service import flows

    events: list = []
    with patch.object(flows, "concurrency", side_effect=_slots(events)) as slot, \
         patch.object(flows.scan, "inbox_audio_count", return_value=1), \
         patch.object(flows, "get_run_logger"), \
         patch.object(flows, "hold", side_effect=flows.Busy("pipeline")), \
         patch.object(flows, "_retry_busy_scan"), \
         contextlib.ExitStack() as stack:
        assert flows._wait_busy_scan(stack) is False
    (call,) = slot.call_args_list
    assert call.args == (flows.SCAN_WAITER_SLOT,)
    assert call.kwargs["strict"] is True
    assert call.kwargs["raise_on_lease_renewal_failure"] is False


@pytest.fixture
def service_limits():
    """The service's own concurrency limits on the test server
    (``prefect_client._upsert_limits``), removed afterwards so the other tests
    keep running without them."""
    import asyncio

    from prefect.client.orchestration import get_client

    from music_service import prefect_client

    asyncio.run(prefect_client._upsert_limits())
    yield
    with get_client(sync_client=True) as client:
        for limit in client.read_global_concurrency_limits():
            if limit.name in ("beet-import", "pipeline", "albums", "scan-wait"):
                client.delete_global_concurrency_limit_by_name(limit.name)


def test_a_busy_scan_waits_on_the_test_server_and_a_second_does_not(tmp_path, service_limits):
    """homelab#2761, against the real limits: while an album import holds the
    pipeline, one scan waits (holding the waiter slot), a second exits, and the
    first runs once the pipeline is let go."""
    import threading
    import time

    from prefect.client.orchestration import get_client
    from prefect.concurrency.sync import concurrency

    from music_service import flows

    taken, release = threading.Event(), threading.Event()

    def album_import():
        with concurrency("pipeline", occupy=1):
            taken.set()
            release.wait(120)

    def active(name: str) -> int:
        with get_client(sync_client=True) as client:
            return client.read_global_concurrency_limit_by_name(name).active_slots

    inbox = _inbox_batch(tmp_path)
    ran: list[str] = []
    with patch("music_fetch.state.check"), \
         patch.object(flows.scan, "INBOX", inbox), \
         patch.object(flows, "get_run_logger") as logger, \
         patch.object(flows, "_run_scan_tasks", side_effect=lambda: ran.append(active(flows.SCAN_WAITER_SLOT))):
        holder = threading.Thread(target=album_import)
        holder.start()
        assert taken.wait(30)
        first = threading.Thread(target=flows.scan_flow.fn)
        first.start()
        deadline = time.monotonic() + 60
        while active(flows.SCAN_WAITER_SLOT) == 0 and time.monotonic() < deadline:
            time.sleep(0.5)
        assert active(flows.SCAN_WAITER_SLOT) == 1

        flows.scan_flow.fn()
        assert ran == []
        release.set()
        holder.join(30)
        first.join(90)
    assert ran == [0]  # the waiter slot let go before the import
    lines = [c.args[0] % c.args[1:] for c in logger.return_value.info.call_args_list]
    assert ("Scan skipped — pipeline busy; another scan is already waiting for the slot "
            "(2 file(s) waiting)") in lines
    assert any(line.startswith("[WAIT] Got the pipeline slot after ") for line in lines)
    assert active("pipeline") == 0


def test_the_scan_wait_is_bounded_and_outlasts_a_full_batch():
    """Bounded, and longer than another scan importing a full 60-file batch
    holds the slot (about 21 min, homelab#2761)."""
    from music_service import flows
    assert flows.SKIP_IF_BUSY_SECONDS < 25 * 60 <= flows.SCAN_WAIT_SECONDS <= 60 * 60


def test_a_busy_scan_with_an_empty_inbox_schedules_no_retry(tmp_path, scan_deployment):
    """homelab#2751: with nothing the scan would import (a file still copying
    under its temporary name doesn't count), no retry, and no wait (homelab#2761)."""
    from music_service import flows

    batch = tmp_path / "inbox" / "spotdl" / "mix"
    batch.mkdir(parents=True)
    (batch / "a.m4a.x1.partial").write_bytes(b"x")

    events: list = []
    assert _busy_scan(tmp_path / "inbox", events) == [
        "Scan skipped — pipeline busy (fetch or scan already running); the inbox is empty"]
    assert events == [("busy", "pipeline", flows.SKIP_IF_BUSY_SECONDS)]
    assert _scheduled_scans(scan_deployment) == []


# The startup scan (homelab#2751) is the service entry point's, tested here
# against the same test server and ``music-scan`` deployment as the retry.


def _startup_scan(inbox):
    """Run the service's startup check with *inbox* as the inbox; returns its logger."""
    from music_service import cli, prefect_client

    with patch.object(prefect_client, "_has_server", return_value=True), \
         patch("music_scan.scan.INBOX", inbox), \
         patch.object(cli, "logger") as logger:
        cli.schedule_startup_scan()
    return logger


def _logged(method) -> list[str]:
    return [c.args[0] % c.args[1:] for c in method.call_args_list]


def _inbox_batch(tmp_path):
    batch = tmp_path / "inbox" / "spotdl" / "mix"
    batch.mkdir(parents=True)
    for name in ("a.m4a", "b.m4a", "c.m4a.x1.partial", "cover.jpg"):
        (batch / name).write_bytes(b"x")
    return tmp_path / "inbox"


def test_startup_with_files_waiting_schedules_one_scan(tmp_path, scan_deployment):
    """homelab#2751: files already in the inbox at start trigger nothing else."""
    from datetime import datetime, timedelta, timezone

    from music_service import cli

    logger = _startup_scan(_inbox_batch(tmp_path))
    (run,) = _scheduled_scans(scan_deployment)
    due = datetime.now(timezone.utc) + timedelta(seconds=cli.SCAN_DEBOUNCE_SECONDS)
    assert abs((run.expected_start_time - due).total_seconds()) < 30
    # The scan's own count: the file still copying and the cover aren't waiting.
    assert _logged(logger.info) == ["Startup: 2 file(s) waiting in the inbox; scheduled a scan"]
    logger.warning.assert_not_called()


def test_startup_with_an_empty_inbox_schedules_no_scan(tmp_path, scan_deployment):
    batch = tmp_path / "inbox" / "spotdl" / "mix"
    batch.mkdir(parents=True)
    (batch / "a.m4a.x1.partial").write_bytes(b"x")

    logger = _startup_scan(tmp_path / "inbox")
    assert _scheduled_scans(scan_deployment) == []
    assert _logged(logger.info) == ["Startup: no files waiting in the inbox"]


def test_startup_while_a_scan_is_scheduled_adds_none(tmp_path, scan_deployment):
    from music_service import prefect_client

    assert prefect_client.schedule_scan_retry()
    (retry,) = _scheduled_scans(scan_deployment)

    logger = _startup_scan(_inbox_batch(tmp_path))
    assert [r.id for r in _scheduled_scans(scan_deployment)] == [retry.id]
    assert _logged(logger.info) == ["Startup: 2 file(s) waiting in the inbox; a scan is already waiting to run"]


def test_startup_with_the_prefect_server_unreachable_only_logs(tmp_path, scan_deployment):
    """The service starts anyway; the files wait for the next trigger."""
    from prefect.settings import PREFECT_API_URL, temporary_settings

    with temporary_settings({PREFECT_API_URL: "http://127.0.0.1:9/api"}):
        logger = _startup_scan(_inbox_batch(tmp_path))
    assert _scheduled_scans(scan_deployment) == []
    logger.info.assert_not_called()
    (warning,) = _logged(logger.warning)
    assert warning.startswith("Startup: 2 file(s) waiting in the inbox; could not schedule a scan")


# The runs a restart killed (#513): the service's start sets them to Cancelled
# (homelab#3770), against the same test server.


def _deployment(flow_name: str):
    """A deployment named like its flow (``serve()``'s, ``music-scan/music-scan``), with no runs."""
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import FlowRunFilter, FlowRunFilterDeploymentId

    with get_client(sync_client=True) as client:
        deployment_id = client.create_deployment(client.create_flow_from_name(flow_name), flow_name)
        for run in client.read_flow_runs(flow_run_filter=FlowRunFilter(
                deployment_id=FlowRunFilterDeploymentId(any_=[deployment_id]))):
            client.delete_flow_run(run.id)
    return deployment_id


def _run(deployment_id, state=None):
    """A run of *deployment_id*, put in *state* (None: left SCHEDULED, due now)."""
    from prefect.client.orchestration import get_client

    with get_client(sync_client=True) as client:
        run = client.create_flow_run_from_deployment(deployment_id)
        if state is not None:
            client.set_flow_run_state(run.id, state, force=True)
        return client.read_flow_run(run.id)


def _state(run) -> str:
    from prefect.client.orchestration import get_client

    with get_client(sync_client=True) as client:
        return client.read_flow_run(run.id).state_type.value


def _served(*flow_names):
    """What ``cli.main`` hands ``cancel_orphaned_runs``: ``serve()``'s deployments."""
    from types import SimpleNamespace

    return [SimpleNamespace(flow_name=name, name=name) for name in flow_names]


SERVED = ("music-fetch", "music-scan", "music-albums", "music-playlist-sync", "music-album-import")


def _cancel_orphans(deployments):
    """The service's start-up step, against the test server; returns (count, prefect_client logger)."""
    from music_service import cli, prefect_client

    with patch.object(prefect_client, "_has_server", return_value=True), \
         patch.object(prefect_client, "logger") as logger:
        count = cli.cancel_orphaned_runs(deployments)
    return count, logger


def test_startup_cancels_the_running_and_pending_runs_of_the_served_deployments(scan_deployment, monkeypatch):
    """#513: a restart leaves no RUNNING or PENDING run of a deployment this pod
    serves.  homelab#3770: they go to Cancelled, not Crashed, so a restart (a
    rollout, a node reboot) doesn't count as a failed run and page
    PrefectDeploymentFailing."""
    from prefect.states import Completed, Pending, Running

    from music_service import prefect_client

    albums, imports, other = _deployment("music-albums"), _deployment("music-album-import"), _deployment("doc-scan")
    scan_running, scan_pending = _run(scan_deployment, Running()), _run(scan_deployment, Pending())
    scan_waiting = _run(scan_deployment)
    albums_running = _run(albums, Running())
    # More than one page of them (the first restart after the fix finds some 145).
    monkeypatch.setattr(prefect_client, "_ORPHAN_PAGE", 2)
    imports_running = [_run(imports, Running()) for _ in range(3)]
    imports_done = _run(imports, Completed())
    other_running = _run(other, Running())  # another service's flow on the same server

    # music-fetch and music-playlist-sync have no deployment on the test server: a first start.
    count, logger = _cancel_orphans(_served(*SERVED))

    cancelled = [scan_running, scan_pending, albums_running, *imports_running]
    assert count == len(cancelled)
    assert [_state(r) for r in cancelled] == ["CANCELLED"] * len(cancelled)
    assert [_state(r) for r in (scan_waiting, imports_done, other_running)] == ["SCHEDULED", "COMPLETED", "RUNNING"]
    expected = sorted(f"[ORPHAN] {flow} {run.id} → Cancelled" for flow, run in [
        ("music-scan", scan_running), ("music-scan", scan_pending), ("music-albums", albums_running),
        *(("music-album-import", r) for r in imports_running)])
    assert sorted(_logged(logger.info)) == expected
    logger.warning.assert_not_called()


def test_the_cancelled_state_names_the_restart(scan_deployment, monkeypatch):
    from prefect.client.orchestration import get_client
    from prefect.states import Running

    monkeypatch.setenv("HOSTNAME", "music-pipeline-7c9d-x2v4q")
    run = _run(scan_deployment, Running())
    _cancel_orphans(_served("music-scan"))
    with get_client(sync_client=True) as client:
        state = client.read_flow_run(run.id).state
    assert state.message == ("The music-pipeline service restarted (pod music-pipeline-7c9d-x2v4q) while this run "
                             "was in progress (#513)")


def test_after_the_startup_cleanup_a_scan_trigger_is_no_longer_pending(scan_deployment):
    """#513's done-when: ``trigger_scan`` submits right after a restart."""
    from prefect.states import Running

    from music_service import prefect_client

    _run(scan_deployment, Running())
    with patch.object(prefect_client, "_has_server", return_value=True):
        assert prefect_client.pending_state(prefect_client.SCAN_DEPLOYMENT) == "RUNNING"
        _cancel_orphans(_served("music-scan"))
        assert prefect_client.pending_state(prefect_client.SCAN_DEPLOYMENT) is None


def test_startup_cleanup_with_the_prefect_server_unreachable_only_logs(scan_deployment):
    """The service starts anyway; the runs stay RUNNING until the next start."""
    from prefect.settings import PREFECT_API_URL, temporary_settings
    from prefect.states import Running

    from music_service import cli

    run = _run(scan_deployment, Running())
    with temporary_settings({PREFECT_API_URL: "http://127.0.0.1:9/api"}), patch.object(cli, "logger") as logger:
        count, _ = _cancel_orphans(_served(*SERVED))
    assert count == 0
    assert _state(run) == "RUNNING"
    (warning,) = _logged(logger.warning)
    assert warning.startswith("[ORPHAN] Could not set the runs the restart cut short to Cancelled")


def test_startup_cleanup_in_direct_mode_does_nothing():
    from music_service import cli, prefect_client

    with patch.object(prefect_client, "_has_server", return_value=False), \
         patch.object(prefect_client, "cancel_orphaned_runs") as cancel:
        assert cli.cancel_orphaned_runs(_served(*SERVED)) == 0
    cancel.assert_not_called()


def test_a_scan_running_past_the_bound_no_longer_counts_as_pending(scan_deployment, monkeypatch):
    """#513, belt and braces: a runner that died without a restart.  The server
    stamps a run's start itself, so the bound moves instead of the start."""
    from prefect.states import Running

    from music_service import prefect_client

    _run(scan_deployment, Running())
    with patch.object(prefect_client, "_has_server", return_value=True):
        assert prefect_client.pending_state(prefect_client.SCAN_DEPLOYMENT) == "RUNNING"
        monkeypatch.setattr(prefect_client, "STALE_RUNNING_SECONDS", 0)
        assert prefect_client.pending_state(prefect_client.SCAN_DEPLOYMENT) is None
        _run(scan_deployment)  # a run due now still counts
        assert prefect_client.pending_state(prefect_client.SCAN_DEPLOYMENT) == "SCHEDULED"


# ---------------------------------------------------------------------------
# Scan metrics (music-pipeline#173)
# ---------------------------------------------------------------------------


def _scan_mocks(mock_scan, mock_ingest):
    mock_scan.check_request_downloads.return_value = {}
    mock_scan.run_inbox_import.return_value = [("A", "B"), ("C", "D")]
    mock_scan.quarantine_inbox_leftovers.return_value = 1
    mock_scan.import_asis_from_quarantine.return_value = 3
    mock_scan.regen_playlists.return_value = {}
    mock_scan.count_lossless_items.return_value = 0


def test_scan_pushes_metrics_on_success():
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        _run_scan_tasks()

    (m,) = pushed
    assert m.success
    assert m.tracks_imported == 5
    assert m.quarantined_tracks == 1
    assert m.lossless_items == 0


def test_scan_runs_the_pre_import_checks_and_pushes_their_rejects():
    """homelab#2546, homelab#2579: the Prefect scan runs the pre-import checks (the
    request fallback's downloads), as music-scan's run() does."""
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.check_request_downloads.return_value = {"acoustid-unknown": 2, "fingerprint": 1, "duration": 1}
        _run_scan_tasks()

    mock_scan.check_request_downloads.assert_called_once_with()
    (m,) = pushed
    assert m.rejected == {"duration": 1, "silence": 0, "fingerprint": 1, "acoustid-unknown": 2}


class _AtImport(Exception):
    """Stops a scan path at its import."""


def _pre_import_calls(monkeypatch, *run_paths) -> list[list[str]]:
    """For each scan path, every music_scan.guard function it calls through
    music_scan.scan before its import, in order."""
    import music_scan.scan as scan

    calls: list[str] = []

    def recorder(name):
        def record(*_args, **_kwargs):
            calls.append(name)
            return {}
        return record

    for name, value in list(vars(scan).items()):
        if callable(value) and getattr(value, "__module__", None) == "music_scan.guard":
            monkeypatch.setattr(scan, name, recorder(name))

    def at_import(*_args, **_kwargs):
        calls.append("import")
        raise _AtImport

    monkeypatch.setattr(scan, "run_inbox_import", at_import)
    monkeypatch.setattr(scan, "count_lossless_items", lambda: 0)
    monkeypatch.setattr(scan, "_count_quarantine", lambda: 0)
    monkeypatch.setattr("music_scan.metrics.ScanMetrics.push", lambda self: None)
    seen = []
    for run_path in run_paths:
        calls.clear()
        with pytest.raises(_AtImport), patch("music_service.flows.concurrency"):
            run_path()
        seen.append(list(calls))
    return seen


def test_scan_flow_and_scan_run_share_their_pre_import_steps(monkeypatch):
    """homelab#2579: the length guard ran only in scan.run() while production
    ran the flow, so it never ran there (and was dropped).  Both paths run
    scan.PRE_IMPORT_STEPS, so they call the same guard functions in the same
    order before the import; wiring a check into one path only fails here."""
    import music_scan.scan as scan
    from music_service.flows import _run_scan_tasks

    from_run, from_flow = _pre_import_calls(monkeypatch, scan.run, _run_scan_tasks)

    assert from_flow == from_run
    assert from_run == ["verify_requests", "recheck_unknown", "import"]


def test_scan_pushes_metrics_on_failure():
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.count_lossless_items.return_value = 4
        mock_scan.run_inbox_import.side_effect = RuntimeError("beet crashed")
        with pytest.raises(Exception):
            _run_scan_tasks()

    (m,) = pushed
    assert not m.success
    assert m.failure_reason == "unexpected_error"
    assert m.lossless_items == 4


def test_scan_reports_navidrome_failure_reason():
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan", side_effect=RuntimeError("down")), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        with pytest.raises(Exception):
            _run_scan_tasks()

    (m,) = pushed
    assert m.failure_reason == "navidrome_trigger_failed"


def test_scan_reports_a_musicbrainz_outage():
    """The outage is pushed as the scan's failure reason, but the scan returns:
    the next scan imports what it left (homelab#3335)."""
    from music_scan.scan import MusicBrainzUnavailable
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.run_inbox_import.side_effect = MusicBrainzUnavailable("503", [("A", "B")])
        _run_scan_tasks()

    (m,) = pushed
    assert not m.success and m.failure_reason == "musicbrainz_unavailable"
    assert m.tracks_imported == 1 + 3  # the import's one, plus the asis pass's
    mock_scan.quarantine_inbox_leftovers.assert_not_called()
    # What did import still gets the rest of the scan.
    mock_scan.regen_playlists.assert_called_once()


# A MusicBrainz outage's retry (#508): the busy scan's mechanism, against the
# same test server and ``music-scan`` deployment.


def _outage_scan(inbox, *, outage=True, navidrome=None) -> tuple[list[str], list]:
    """Run the scan's tasks with *inbox* as the inbox (counted for real) and,
    with *outage*, beets meeting a MusicBrainz outage; *navidrome* is the rescan's
    side effect.  Returns the retry lines it logged and the metrics pushed."""
    from music_scan import scan as real_scan
    from music_scan.scan import MusicBrainzUnavailable
    from music_service import flows, prefect_client

    pushed: list = []
    with patch.object(prefect_client, "_has_server", return_value=True), \
         patch.object(real_scan, "INBOX", inbox), \
         patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch.object(flows, "get_run_logger") as logger, \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan", side_effect=navidrome), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.inbox_audio_count.side_effect = real_scan.inbox_audio_count
        if outage:
            mock_scan.run_inbox_import.side_effect = MusicBrainzUnavailable("503", [("A", "B")])
        try:
            flows._run_scan_tasks()
        except (MusicBrainzUnavailable, RuntimeError):
            pass
    # The retry's lines only: other steps' (the purge, as a non-root user) aren't this test's.
    retry = [c.args[0] % c.args[1:] for c in logger.return_value.exception.call_args_list
             if c.args and c.args[0].startswith("%s; ")]
    assert retry == []
    lines = [c.args[0] % c.args[1:] for c in logger.return_value.info.call_args_list
             if c.args and c.args[0].startswith("%s; ")]
    return lines, pushed


def _set_running(run_id) -> None:
    from prefect.client.orchestration import get_client
    from prefect.states import Running

    with get_client(sync_client=True) as client:
        client.set_flow_run_state(run_id, Running(), force=True)


def test_a_scan_a_musicbrainz_outage_left_files_for_schedules_one_retry(tmp_path, scan_deployment):
    """#508: nothing else scans the files an outage left (#264) before the
    nightly, so the scan schedules one more, SCAN_OUTAGE_RETRY_SECONDS on; a
    second outage while it is scheduled adds none."""
    from datetime import datetime, timedelta, timezone

    from music_service import prefect_client

    logged, (m,) = _outage_scan(_inbox_batch(tmp_path))
    assert m.failure_reason == "musicbrainz_unavailable"
    (retry,) = _scheduled_scans(scan_deployment)
    due = datetime.now(timezone.utc) + timedelta(seconds=prefect_client.SCAN_OUTAGE_RETRY_SECONDS)
    assert abs((retry.expected_start_time - due).total_seconds()) < 60
    # The scan's own count: the file still copying and the cover aren't waiting.
    assert logged == ["MusicBrainz unavailable; retrying in 30 min (2 file(s) waiting)"]

    logged, _ = _outage_scan(_inbox_batch(tmp_path / "again"))
    assert [r.id for r in _scheduled_scans(scan_deployment)] == [retry.id]
    assert logged == ["MusicBrainz unavailable; a scan is already waiting to run (2 file(s) waiting)"]


def test_a_retry_that_meets_the_outage_again_schedules_the_next(tmp_path, scan_deployment):
    """#508: the running retry isn't a waiting scan, so it schedules the next;
    it runs SCAN_OUTAGE_RETRY_SECONDS after the first, in the next key window."""
    import time

    from music_service import prefect_client

    _outage_scan(_inbox_batch(tmp_path))
    (first,) = _scheduled_scans(scan_deployment)
    _set_running(first.id)

    real = time.time
    with patch("time.time", side_effect=lambda: real() + prefect_client.SCAN_OUTAGE_RETRY_SECONDS):
        logged, _ = _outage_scan(_inbox_batch(tmp_path / "again"))
    (second,) = _scheduled_scans(scan_deployment)
    assert second.id != first.id
    assert logged == ["MusicBrainz unavailable; retrying in 30 min (2 file(s) waiting)"]


def test_a_scan_that_imports_the_whole_inbox_schedules_no_retry(tmp_path, scan_deployment):
    """#508: only an outage retries; a scan without one quarantines what is left."""
    logged, (m,) = _outage_scan(_inbox_batch(tmp_path), outage=False)
    assert m.success
    assert logged == []
    assert _scheduled_scans(scan_deployment) == []


def test_an_outage_that_left_the_inbox_empty_schedules_no_retry(tmp_path, scan_deployment):
    """The files beets skipped can be gone by the scan's end: nothing to retry."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    logged, _ = _outage_scan(inbox)
    assert logged == []
    assert _scheduled_scans(scan_deployment) == []


def test_an_outage_scan_whose_navidrome_rescan_failed_still_schedules_the_retry(tmp_path, scan_deployment):
    """#508: the failed rescan is the reason pushed, but the files still wait."""
    logged, (m,) = _outage_scan(_inbox_batch(tmp_path), navidrome=RuntimeError("down"))
    assert m.failure_reason == "navidrome_trigger_failed"
    assert len(_scheduled_scans(scan_deployment)) == 1
    assert logged == ["MusicBrainz unavailable; retrying in 30 min (2 file(s) waiting)"]


def test_an_outage_scan_in_direct_mode_schedules_nothing(tmp_path, scan_deployment):
    """Without a Prefect server there is no deployment to schedule a run of."""
    from music_scan.scan import MusicBrainzUnavailable
    from music_service import flows, prefect_client

    with patch.object(prefect_client, "schedule_scan_retry") as retry, \
         patch.object(prefect_client, "_has_server", return_value=False), \
         patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.metrics.ScanMetrics.push"):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.run_inbox_import.side_effect = MusicBrainzUnavailable("503")
        flows._run_scan_tasks()
    retry.assert_not_called()
    mock_scan.inbox_audio_count.assert_not_called()


def _outage_flow(run_flow: str, *, navidrome=None) -> tuple:
    """Run the flow *run_flow* names (``scan_flow`` or ``fetch_and_scan_flow``)
    with beets meeting a MusicBrainz outage and *navidrome* the rescan's side
    effect.  Returns the flow run's final state, the music_scan pushes and the
    outage retry's mock."""
    from music_scan.scan import MusicBrainzUnavailable
    from music_service import flows

    pushed: list = []
    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_service.flows._retry_outage_scan") as retry, \
         patch("music_fetch.state.check"), \
         patch("music_scan.library.MusicLibrary"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan", side_effect=navidrome), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_ingest.preflight.return_value = None
        mock_ingest.reconcile_playlists.return_value = []
        mock_scan.sync_hooks.return_value = nullcontext({})
        mock_scan.run_inbox_import.side_effect = MusicBrainzUnavailable("503", [("A", "B")])
        state = getattr(flows, run_flow)(return_state=True)
    return state, pushed, retry


@pytest.mark.parametrize("run_flow", ["scan_flow", "fetch_and_scan_flow"])
def test_an_outage_only_scan_ends_its_flow_run_completed(run_flow):
    """homelab#3335: a MusicBrainz outage is upstream's, and the files it left
    stay in the inbox for the retry (#508), so the music-scan or music-fetch
    run that met it ends Completed rather than Failed and paging
    PrefectDeploymentFailing.  The push still names the outage, and the retry
    is still scheduled."""
    state, (m,), retry = _outage_flow(run_flow)
    assert state.is_completed(), state
    assert not m.success and m.failure_reason == "musicbrainz_unavailable"
    retry.assert_called_once_with()


@pytest.mark.parametrize("run_flow", ["scan_flow", "fetch_and_scan_flow"])
def test_an_outage_scan_whose_later_step_failed_still_fails_its_flow_run(run_flow):
    """homelab#3335: only the outage itself ends Completed; a step after the
    import that fails (the Navidrome rescan) still fails the run, and the
    files the outage left still get their retry."""
    state, (m,), retry = _outage_flow(run_flow, navidrome=RuntimeError("down"))
    assert state.is_failed(), state
    assert m.failure_reason == "navidrome_trigger_failed"
    retry.assert_called_once_with()


def test_the_outage_retry_waits_longer_than_a_busy_scans():
    """#508: an outage lasts hours and each retry is a whole scan, so it backs
    off further than a busy scan's retry, but well within the night."""
    from music_service import prefect_client
    assert prefect_client.SCAN_RETRY_SECONDS < prefect_client.SCAN_OUTAGE_RETRY_SECONDS <= 60 * 60


def test_album_import_defers_on_a_musicbrainz_outage(tmp_path):
    """The album flow sees an outage as ImportDeferred, not a crash (#264); the
    files beets skipped stay in the folder, which goes back, so none is quarantined."""
    import music_fetch.albums as albums
    from music_scan.scan import MusicBrainzUnavailable
    from music_service import flows

    seen = []

    def fake_complete(state, completion, import_inbox, *args, **kw):
        with pytest.raises(albums.ImportDeferred) as exc:
            import_inbox(tmp_path)
        seen.append(exc.value)
        return albums.GRABBED

    with patch.object(albums, "complete", side_effect=fake_complete), \
         patch.object(flows.scan, "run_inbox_import", side_effect=MusicBrainzUnavailable("503")), \
         patch.object(flows.scan, "quarantine_inbox_leftovers") as quarantine, \
         patch.object(flows.scan, "regen_playlists"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch.object(flows, "concurrency"):
        _, _, complete = flows._album_library_hooks(MagicMock())
        assert complete(albums.State(albums={}), albums.Completion(nzo_id="nzo_1", ok=True, path="x")) == albums.GRABBED

    assert len(seen) == 1 and isinstance(seen[0].__cause__, MusicBrainzUnavailable)
    quarantine.assert_not_called()


def test_a_scan_whose_import_is_interrupted_stops_before_quarantine_and_the_as_is_pass():
    """homelab#2763: a shutdown during the import crashes the run there; the files
    beets didn't reach stay in the inbox for the startup scan, and the scan is
    pushed as failed (interrupted)."""
    from music_scan.process import ImportInterrupted
    from music_scan.scan import INTERRUPTED
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update") as update, \
         patch("music_scan.navidrome.trigger_scan") as rescan, \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.run_inbox_import.side_effect = ImportInterrupted("beet import stopped by a shutdown signal")
        with pytest.raises(ImportInterrupted):
            _run_scan_tasks()

    mock_scan.quarantine_inbox_leftovers.assert_not_called()
    mock_scan.import_asis_from_quarantine.assert_not_called()
    mock_scan.regen_playlists.assert_not_called()
    update.assert_not_called()
    rescan.assert_not_called()
    (m,) = pushed
    assert not m.success and m.failure_reason == INTERRUPTED


def test_a_scan_whose_beets_was_killed_stops_before_quarantine_and_the_as_is_pass():
    import subprocess

    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        mock_scan.run_inbox_import.side_effect = subprocess.CalledProcessError(-9, ["beet", "import"])
        with pytest.raises(subprocess.CalledProcessError):
            _run_scan_tasks()

    mock_scan.quarantine_inbox_leftovers.assert_not_called()
    mock_scan.import_asis_from_quarantine.assert_not_called()
    (m,) = pushed
    assert not m.success and m.failure_reason == "unexpected_error"


def test_an_album_import_interrupted_by_a_shutdown_quarantines_nothing_and_isnt_retried_as_an_error(tmp_path):
    """homelab#2763: the release folder stays in the inbox, where [RESUME]
    (park_interrupted, #344) moves it back at the next start.  ImportInterrupted
    is no Exception, so albums.complete's retry doesn't count it as a crash."""
    import music_fetch.albums as albums
    from music_scan.process import ImportInterrupted
    from music_service import flows

    folder = tmp_path / "inbox" / "usenet" / "later" / "job"
    folder.mkdir(parents=True)
    (folder / "02.flac").write_bytes(b"x")

    def fake_complete(state, completion, import_inbox, *args, **kw):
        try:
            import_inbox(folder)
        except Exception:  # what albums.complete does with an import crash
            return albums.GRABBED
        return albums.IMPORTED

    with patch.object(albums, "complete", side_effect=fake_complete), \
         patch.object(flows.scan, "run_inbox_import", side_effect=ImportInterrupted("stopped")), \
         patch.object(flows.scan, "quarantine_inbox_leftovers") as quarantine, \
         patch.object(flows.scan, "regen_playlists"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch.object(flows, "concurrency"):
        _, _, complete = flows._album_library_hooks(MagicMock())
        with pytest.raises(ImportInterrupted):
            complete(albums.State(albums={}), albums.Completion(nzo_id="nzo_1", ok=True, path="x"))

    quarantine.assert_not_called()
    assert (folder / "02.flac").exists()
    assert not issubclass(ImportInterrupted, Exception)


def _inbox_with_a_release_and_a_batch(tmp_path, monkeypatch):
    """An inbox holding an album job's release folder and an unrelated spotdl batch,
    with a beets stand-in that imports (moves to the library) every audio file
    under the folder it is handed, and records that folder."""
    from music_scan import scan

    inbox, quarantine, library = tmp_path / "inbox", tmp_path / "quarantine", tmp_path / "library"
    release = inbox / "usenet" / "later" / "Artist-Album-FLAC"
    batch = inbox / "spotdl" / "mix"
    for f in (release / "01.flac", release / "02.flac", batch / "a.m4a", batch / "b.m4a"):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    # 03 is a file beets can't match: it goes to quarantine for import_rest.
    (release / "03.flac").write_bytes(b"x")
    handed: list = []

    def beet_import(root, skip_limit=None, **_):
        handed.append(root)
        for f in sorted(root.rglob("*")):
            if f.is_file() and f.name != "03.flac":
                target = library / f.relative_to(inbox)
                target.parent.mkdir(parents=True, exist_ok=True)
                f.rename(target)
        return 0

    monkeypatch.setattr(scan, "INBOX", inbox)
    monkeypatch.setattr(scan, "QUARANTINE", quarantine)
    monkeypatch.setattr(scan, "run_beet_import", beet_import)
    lib = MagicMock()
    lib.return_value.__enter__.return_value.items_added_since.return_value = []
    monkeypatch.setattr(scan, "MusicLibrary", lib)
    return inbox, quarantine, release, batch, handed


def test_album_import_imports_only_its_own_release_folder(tmp_path, monkeypatch):
    """homelab#2751: an album import hands beets its release folder, not the inbox,
    and quarantines only that folder's leftovers, so an unrelated batch in the inbox
    doesn't import inside the albums slot.  The ordinary scan still imports it.  The
    playlists and Navidrome follow the release's own steps (claim, IDs, canon)."""
    import music_fetch.albums as albums
    from music_service import flows

    inbox, quarantine, release, batch, handed = _inbox_with_a_release_and_a_batch(tmp_path, monkeypatch)
    events: list = []

    def fake_complete(state, completion, import_inbox, claim, add_source, tag_ids, retire, **kw):
        import_inbox(release)
        events.append("claim")
        return albums.IMPORTED

    with patch.object(albums, "complete", side_effect=fake_complete), \
         patch.object(flows.scan, "regen_playlists", side_effect=lambda metrics=None: events.append("m3u") or {}), \
         patch("music_scan.navidrome.trigger_scan", side_effect=lambda: events.append("rescan")), \
         patch.object(flows, "concurrency"):
        _, _, complete = flows._album_library_hooks(MagicMock())
        assert complete(albums.State(), albums.Completion(nzo_id="n", ok=True, path="x")) == albums.IMPORTED

    assert handed == [release]
    assert sorted(p.name for p in batch.iterdir()) == ["a.m4a", "b.m4a"]
    assert [p.relative_to(quarantine).as_posix() for p in quarantine.rglob("*.flac")] == [
        "usenet/later/Artist-Album-FLAC/03.flac"]
    assert events == ["claim", "m3u", "rescan"]

    # The scan imports what the album import left in the inbox.
    with patch.object(flows, "pre_import_tasks"), \
         patch.object(flows, "asis_import_task", return_value=0), \
         patch.object(flows, "restamp_task"), patch.object(flows, "retire_merged_task"), \
         patch.object(flows, "retire_held_task"), patch.object(flows, "canon_task"), \
         patch.object(flows, "beet_update_task"), patch.object(flows, "regen_playlists_task"), \
         patch.object(flows, "purge_replaced_task"), patch.object(flows, "purge_usenet_task"), \
         patch.object(flows, "navidrome_task"), \
         patch.object(flows.scan, "count_lossless_items", return_value=0), \
         patch("music_scan.metrics.ScanMetrics.push"), \
         patch.object(flows, "concurrency"):
        flows._run_scan_tasks()

    assert handed == [release, inbox]
    assert not any(batch.iterdir())


def test_album_import_does_not_wait_on_a_busy_pipeline_for_the_playlists():
    """homelab#2751: whatever holds the pipeline then regenerates the playlists
    itself; waiting would keep the albums slot behind it.  Navidrome still rescans."""
    from music_service import flows

    events: list = []

    def busy(name, occupy, timeout_seconds=None):
        raise TimeoutError

    with patch.object(flows, "concurrency", side_effect=busy), \
         patch.object(flows, "get_run_logger"), \
         patch.object(flows.scan, "regen_playlists", side_effect=lambda metrics=None: events.append("m3u")), \
         patch("music_scan.navidrome.trigger_scan", side_effect=lambda: events.append("rescan")):
        flows._after_album_import()

    assert events == ["rescan"]


# ---------------------------------------------------------------------------
# Skip-if-busy lock against a real Prefect server (#174)
# ---------------------------------------------------------------------------


def _create_limit(name: str) -> None:
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.actions import GlobalConcurrencyLimitCreate
    with get_client(sync_client=True) as client:
        client.create_global_concurrency_limit(GlobalConcurrencyLimitCreate(name=name, limit=1))


def test_album_import_flow_grab_next_uses_search_overrides(tmp_path):
    """The grab after an import searches an override album too (#202)."""
    import music_fetch.albums as albums
    from music_service import flows

    conf = tmp_path / "album-overrides.conf"
    conf.write_text("glyph  webdings four tet\n", encoding="utf-8")
    state = albums.State()
    state.albums["glyph"] = {
        "status": albums.WANTED, "blocklist": [], "name": "☼⃝◞⊖◟", "artist": "⣎⡇", "tracks_count": 2,
        "playlists": {"later": [["One", "⣎⡇"], ["Two", "⣎⡇"]]},
    }
    prowlarr = MagicMock()
    prowlarr.search.return_value = []
    prowlarr.blocked.return_value = []
    complete = MagicMock(return_value="done")

    with patch.object(albums, "OVERRIDES_FILE", conf), \
         patch.object(albums.State, "load", return_value=state), \
         patch.object(albums.State, "save"), \
         patch.object(albums, "push_metrics"), \
         patch.object(albums.Settings, "from_env", return_value=albums.Settings(mode="on")), \
         patch("music_fetch.usenet.Prowlarr", return_value=prowlarr), \
         patch("music_fetch.usenet.Sabnzbd"), \
         patch("music_scan.library.MusicLibrary"), \
         patch.object(flows, "_album_library_hooks", return_value=(lambda playlist, tracks: False, None, complete)), \
         patch.object(flows, "concurrency"):
        flows.album_import_flow("SABnzbd_nzo_1", True, "/downloads/x")

    assert prowlarr.search.call_args_list[0].args == ("webdings four tet",)


@pytest.mark.parametrize(("ok", "status", "deleted"), [
    (False, "wanted", True),
    (True, "done", False),
    (False, None, False),  # not an album-mode job: a manual add is the operator's
])
def test_album_import_flow_deletes_only_a_handled_failure(ok, status, deleted):
    """A failed job's download leaves SABnzbd once the outcome is saved (homelab#2631)."""
    import music_fetch.albums as albums
    from music_service import flows

    calls = []
    sab = MagicMock()
    sab.delete_failed.side_effect = lambda nzo_id: calls.append("delete")

    with patch.object(albums.State, "load", return_value=albums.State()), \
         patch.object(albums.State, "save", side_effect=lambda: calls.append("save")), \
         patch.object(albums, "push_metrics"), \
         patch.object(albums, "top_up"), \
         patch.object(albums.Settings, "from_env", return_value=albums.Settings(mode="on")), \
         patch("music_fetch.usenet.Prowlarr"), \
         patch("music_fetch.usenet.Sabnzbd", return_value=sab), \
         patch("music_scan.library.MusicLibrary"), \
         patch.object(flows, "_album_library_hooks",
                      return_value=(lambda playlist, tracks: False, None, MagicMock(return_value=status))), \
         patch.object(flows, "concurrency"):
        flows.album_import_flow("SABnzbd_nzo_1", ok, "/downloads/x")

    assert calls == (["save", "delete"] if deleted else ["save"])


def test_album_completion_wires_the_release_hooks():
    """#279: complete() gets the release's identification, the import of the files beets
    couldn't match, the claim and the retirement of other copies (playlists regenerated)."""
    import music_fetch.albums as albums
    from music_scan import release
    from music_service import flows

    lib = MagicMock()
    lib.all_items.return_value = []
    events, kw = [], {}

    def fake_complete(state, completion, import_inbox, claim, add_source, tag_ids, retire, **hooks):
        kw.update(hooks)
        events.append(("claim", claim("keep", 100.0, "K", "r1", "Job")))
        events.append(("retire", retire("K", {}, "r1", None)))
        events.append(("rest", hooks["import_rest"]("keep", "Job")))
        events.append(("identify", hooks["identify"]("/x")))
        events.append(("format", hooks["one_format"]("/x", "K")))
        events.append(("apart", hooks["set_apart"]("/x", "K", {"name": "Album"})))
        return albums.IMPORTED

    title = MagicMock(title="Juicy", length=241.5)
    listed = MagicMock(name="listed")
    with patch.object(albums, "complete", side_effect=fake_complete), \
         patch.object(flows.scan, "store_listings", return_value=listed), \
         patch.object(release, "claim", return_value=[title]) as claim, \
         patch.object(release, "retire", return_value=2) as retire, \
         patch.object(release, "import_rest", return_value=1) as rest, \
         patch.object(release, "identify", return_value={"missing": 0}), \
         patch.object(release, "one_format", return_value=None), \
         patch.object(release, "set_apart", return_value=None) as apart, \
         patch.object(flows.scan, "regen_playlists", side_effect=lambda: events.append("m3u")), \
         patch.object(flows, "concurrency"):
        _, _, complete = flows._album_library_hooks(lib)
        state = albums.State()
        assert complete(state, albums.Completion(nzo_id="n", ok=True, path="x")) == albums.IMPORTED

    assert events == [("claim", [albums.Claimed("Juicy", 241.5)]), "m3u", ("retire", 2), ("rest", 1), ("identify", {"missing": 0}),
                      ("format", None), ("apart", None)]
    assert apart.call_args.args == ("/x", "K", {"name": "Album"})
    # The import's start is saved before beets runs (homelab#2603).
    assert kw["save"] == state.save
    assert claim.call_args.args[1:] == ("keep", 100.0, "K", "r1", "Job")
    # The stores' listings judge top-ups (homelab#1914), not ``sources``.
    assert retire.call_args.args[1:] == ("K", {}, "r1", None, listed)
    assert rest.call_args.args[2:] == ("keep", "Job")


def test_album_completion_supersedes_loose_copies_after_canon():
    """The album copy supersedes loose items after the IDs and canon (#266); the .m3u files follow.
    The release is this record's claimed items: another album's import in the same window is not
    (homelab#2531)."""
    import music_fetch.albums as albums
    from music_scan import canon, release, supersede
    from music_service import flows

    events = []
    lib = MagicMock()
    fresh, old, other = MagicMock(added=200.0), MagicMock(added=50.0), MagicMock(added=150.0)
    for item, record in ((fresh, "K"), (old, "K"), (other, "OTHER")):
        item.get.side_effect = lambda k, d=None, record=record: {"via": "usenet", "album_record": record}.get(k, d)
    lib.items_by_source.return_value = [fresh, old, other]
    with patch.object(flows.scan, "tag_album_ids", side_effect=lambda *a: events.append("ids")), \
         patch.object(release, "retire_held", side_effect=lambda lib: events.append("held") or 1), \
         patch.object(canon, "canonicalize_items", side_effect=lambda items: events.append("canon")), \
         patch.object(supersede, "after_import", side_effect=lambda lib, items, n, tracks: events.append(("sup", items, n)) or 1), \
         patch("music_scan.cover.embed_covers", return_value=0), \
         patch("music_scan.cover.covers_by_id", return_value={}), \
         patch.object(flows.scan, "regen_playlists", side_effect=lambda: events.append("m3u")), \
         patch("music_scan.navidrome.trigger_scan", side_effect=lambda: events.append("rescan")), \
         patch.object(flows, "concurrency"):
        hooks = flows._album_library_hooks(lib)
        with patch.object(albums, "complete",
                          side_effect=lambda state, c, imp, claim, add, tag, retire, **kw: tag("keep", [], 100.0, 10, "K")):
            hooks[2](albums.State(), albums.Completion(nzo_id="n", ok=True, path="x"))

    # The extras the new IDs show the release holds go before canon moves files (#294).
    assert events == ["ids", "held", "m3u", "canon", ("sup", [fresh], 10), "m3u", "rescan"]


def test_skip_if_busy_acquires_a_free_limit():
    from prefect.concurrency.sync import concurrency
    from music_service.flows import SKIP_IF_BUSY_SECONDS
    _create_limit("skip-if-busy-free")
    with concurrency("skip-if-busy-free", occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS):
        pass


def test_skip_if_busy_times_out_on_a_held_limit():
    from prefect.concurrency.sync import concurrency
    from music_service.flows import SKIP_IF_BUSY_SECONDS
    _create_limit("skip-if-busy-held")
    with concurrency("skip-if-busy-held", occupy=1):
        with pytest.raises(TimeoutError):
            with concurrency("skip-if-busy-held", occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS):
                pass


def test_scan_purges_quarantine_replaced_and_pushes_the_counts():
    """#288: every scan purges quarantine/replaced/ under its pipeline lock."""
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.library.MusicLibrary"), \
         patch("music_scan.release.purge_replaced",
               return_value={"superseded": 3, "only_copy": 17, "purged": 5}) as purge, \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        _run_scan_tasks()

    assert purge.call_args.args[2] == 14
    (m,) = pushed
    assert m.replaced == {"superseded": 3, "only_copy": 17} and m.replaced_purged == 5


def test_scan_purges_quarantine_usenet_and_pushes_the_counts():
    """homelab#2667: every scan purges quarantine/usenet/ too, on the same retention."""
    from music_service.flows import _run_scan_tasks
    pushed: list = []
    left = {"junk": 1, "superseded": 2, "only_copy": 60, "not_imported": 9}

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.library.MusicLibrary"), \
         patch("music_scan.release.purge_replaced", return_value={"superseded": 0, "only_copy": 0, "purged": 0}), \
         patch("music_scan.usenet_quarantine.purge",
               return_value={**left, "bytes": 1500, "purged": 4}) as purge, \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        _run_scan_tasks()

    assert str(purge.call_args.args[0]) == "/root/Music/quarantine/usenet" and purge.call_args.args[2] == 14
    (m,) = pushed
    assert m.usenet == left and m.usenet_bytes == 1500 and m.usenet_purged == 4


def test_a_failed_usenet_purge_does_not_fail_the_scan():
    """homelab#2667: the purge is housekeeping; the next scan retries it."""
    from music_service.flows import _run_scan_tasks
    pushed: list = []

    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.scan") as mock_scan, \
         patch("music_service.flows.concurrency"), \
         patch("music_scan.process.run_beet_update"), \
         patch("music_scan.navidrome.trigger_scan"), \
         patch("music_scan.library.MusicLibrary"), \
         patch("music_scan.release.purge_replaced", return_value={"superseded": 0, "only_copy": 0, "purged": 0}), \
         patch("music_scan.usenet_quarantine.purge", side_effect=OSError("boom")), \
         patch("music_scan.metrics.ScanMetrics.push", autospec=True, side_effect=pushed.append):
        _scan_mocks(mock_scan, mock_ingest)
        _run_scan_tasks()

    (m,) = pushed
    assert m.success and m.usenet == {}


def test_album_mixed_hook_reads_the_library_once():
    from music_service import flows

    lib = MagicMock()
    item = {"spotify_album_id": "K", "via": "spotdl"}
    lib.all_items.return_value = [MagicMock(get=item.get)]
    with patch.object(flows.scan, "store_listings", return_value=lambda i: set()) as listings:
        mixed = flows._album_mixed_hook(lib)
        assert mixed("17", {"status": "imported", "spotify_album_ids": ["K"]}) == ["1 spotdl track(s) on the album"]
        assert mixed("18", {"status": "imported", "spotify_album_ids": ["OTHER"]}) == []
    lib.all_items.assert_called_once()
    listings.assert_called_once_with()  # the stores are read once too


def test_album_mixed_hook_leaves_a_copy_another_playlists_store_lists():
    """homelab#1914: a spotdl copy another playlist's store lists is loose, not a top-up."""
    from music_service import flows

    lib = MagicMock()
    item = {"spotify_album_id": "K", "via": "spotdl"}
    lib.all_items.return_value = [MagicMock(get=item.get)]
    with patch.object(flows.scan, "store_listings", return_value=lambda i: {"keep", "aaaaaah"}):
        mixed = flows._album_mixed_hook(lib)
        assert mixed("K", {"status": "imported", "playlists": {"keep": []}, "spotify_album_ids": ["K"]}) == []


def test_album_wants_hook_groups_the_want_list_by_album():
    """#324: the feed reads the nightly's want list (file holds applied), by album, with each one's first position."""
    from music_fetch import store
    from music_service import flows

    songs = [{"url": f"u{i}", "album_id": "A" if i < 3 else "B", "album_name": "X", "song_id": f"s{i}"}
             for i in range(6)]
    lib = MagicMock()
    lib.all_items.return_value = []
    with patch("music_scan.held.held_urls", return_value=frozenset({"u0"})), \
         patch.object(store, "load", return_value=MagicMock(songs=songs)):
        wants = flows._album_wants_hook(lib)
        assert [(k, first, [s["url"] for s in w]) for k, first, w in wants("disc")] == [
            ("A", 1, ["u1", "u2"]), ("B", 3, ["u3", "u4", "u5"])]
    lib.all_items.assert_called_once()


def test_album_library_feed_hook_reads_every_store_and_the_library():
    """homelab#2403: the library feed counts held items and every store's tracks, by Spotify album."""
    from music_scan import want_albums
    from music_service import flows

    held = MagicMock(id=1, path=b"/x")
    held.get.side_effect = lambda k, d=None: {"spotify_album_id": "A", "spotify_ids": "s0", "tracktotal": 9}.get(k, d)
    songs = [{"url": "u1", "album_id": "A", "album_name": "X", "song_id": "s1", "tracks_count": 10}]
    lib = MagicMock()
    lib.all_items.return_value = [held]
    with patch.object(want_albums, "read_stores", return_value={"disc": songs}):
        found = flows._album_library_feed_hook(lib)()
    assert found == [("A", 2, 10, False, {"disc": songs})]


def test_album_tick_task_writes_no_removal_queue():
    """homelab#1914: the tick writes the album playlists' stores; a song gone from
    Spotify leaves the next store, so nothing is queued for the scan to unlink."""
    import music_fetch.albums as albums
    from music_service import flows

    settings = albums.Settings(mode="on")
    playlist = MagicMock(album=True, url="https://open.spotify.com/playlist/P")
    playlist.name = "keep"
    with patch("music_service.flows.ingest") as mock_ingest, \
         patch("music_service.flows.load_playlists", return_value=[playlist]), \
         patch("music_scan.library.MusicLibrary"), \
         patch("music_fetch.spotdl_ops.SpotifyPlaylists") as spotify, \
         patch("music_fetch.usenet.Prowlarr") as prowlarr, \
         patch("music_fetch.usenet.Sabnzbd") as sabnzbd, \
         patch.object(albums, "tick") as tick:
        tick.return_value = MagicMock(removed_songs={"keep": [{"url": "https://open.spotify.com/track/X"}]})
        flows.album_tick_task(settings)

    args = tick.call_args.args
    assert args[0] == [("keep", "https://open.spotify.com/playlist/P")]
    assert args[1:4] == (spotify.return_value, prowlarr.return_value, sabnzbd.return_value)
    assert callable(args[4]) and args[5] is settings and len(args) == 6
    assert set(tick.call_args.kwargs) == {"on_completion", "missing", "mixed", "want_playlists", "wants", "library",
                                          "request_songs", "recordings", "later_get", "stranded_lookup"}
    assert tick.call_args.kwargs["want_playlists"] == []  # an album playlist has no want list to feed
    assert [c[0] for c in mock_ingest.method_calls] == []  # no schedule_unlink, no save_pending_removals


def test_album_request_recordings_reads_the_stamped_items_once():
    """homelab#2478: the tick's recordings hook, the request tracks an album's stamped items hold."""
    from music_service import flows

    def item(**fields):
        return MagicMock(get=lambda k, d=None: fields.get(k, d))

    lib = MagicMock()
    lib.all_items.return_value = [item(album_record="7", fallback_recording="r1", mb_trackid="r1"),
                                  item(album_record="7", mb_trackid="r2"), item(album_record="8", mb_trackid="r3"),
                                  item(mb_trackid="r4"), item(spotify_album_id="sp1", mb_trackid="r5")]
    recordings = flows._album_request_recordings(lib)
    assert recordings("7", {}) == {"r1", "r2"} and recordings("9", {}) == set()
    # An album playlist's copies, on its Spotify album, before the cutover made it a request's.
    assert recordings("9", {"spotify_album_ids": ["sp1"]}) == {"r5"}
    lib.all_items.assert_called_once()


def test_album_request_recordings_adds_what_the_fill_places():
    """homelab#2589: the album's items, and what they hold already, go to the AcoustID fill."""
    from music_service import flows

    def item(**fields):
        return MagicMock(get=lambda k, d=None: fields.get(k, d))

    lib = MagicMock()
    with_id, without = item(album_record="7", mb_trackid="r1"), item(album_record="7")
    lib.all_items.return_value = [with_id, without]
    calls = []

    def fill(key, record, items, held):
        calls.append((key, record, list(items), set(held)))
        return {"r2"}

    assert flows._album_request_recordings(lib, fill)("7", {"name": "A"}) == {"r1", "r2"}
    assert calls == [("7", {"name": "A"}, [with_id, without], {"r1"})]


def test_hold_takes_a_free_slot_without_a_wait_line():
    from music_service import flows
    with patch.object(flows, "concurrency") as mock_concurrency, \
         patch.object(flows, "get_run_logger") as mock_logger:
        with flows.hold("pipeline"):
            pass
    mock_concurrency.assert_called_once_with("pipeline", occupy=1, timeout_seconds=flows.SKIP_IF_BUSY_SECONDS)
    mock_logger.assert_not_called()


def test_hold_says_it_waits_for_a_held_slot():
    """homelab#2596: a flow waiting on a slot was silent."""
    from music_service import flows
    busy, free = MagicMock(), MagicMock()
    busy.__enter__.side_effect = TimeoutError
    with patch.object(flows, "concurrency", side_effect=[busy, free]) as mock_concurrency, \
         patch.object(flows, "get_run_logger") as mock_logger:
        with flows.hold("albums"):
            free.__enter__.assert_called_once()
    assert mock_concurrency.call_args_list[1] == (("albums",), {"occupy": 1})
    free.__exit__.assert_called_once()
    lines = [c.args[0] % c.args[1:] for c in mock_logger.return_value.info.call_args_list]
    assert lines[0] == "[WAIT] The albums slot is held by another run (no holder recorded: a CLI run in the pod?); waiting for it"
    assert lines[1].startswith("[WAIT] Got the albums slot after ")


def test_a_bounded_hold_gives_up_as_busy():
    from music_service import flows
    busy, still_busy = MagicMock(), MagicMock()
    busy.__enter__.side_effect = TimeoutError
    still_busy.__enter__.side_effect = TimeoutError
    with patch.object(flows, "concurrency", side_effect=[busy, still_busy]) as mock_concurrency, \
         patch.object(flows, "get_run_logger"):
        with pytest.raises(flows.Busy):
            with flows.hold("albums", wait=600):
                pytest.fail("the block ran without the slot")
    assert mock_concurrency.call_args_list[1] == (("albums",), {"occupy": 1, "timeout_seconds": 600})


def _albums_flow(tick=None):
    """Run albums_flow's body with *tick* as the album tick; returns the task mock and the info lines."""
    import music_fetch.albums as albums
    from music_service import flows
    with patch.object(albums.Settings, "from_env", return_value=albums.Settings(mode="on")), \
         patch.object(flows, "album_tick_task", side_effect=tick) as task, \
         patch.object(flows, "get_run_logger") as mock_logger:
        flows.albums_flow.fn()
    return task, [c.args[0] % c.args[1:] for c in mock_logger.return_value.info.call_args_list]


def test_the_album_tick_waits_for_an_import_instead_of_skipping():
    """homelab#2626: imports run back to back and each waits for the slot, so a
    tick that skipped when busy almost never ran."""
    from music_service import flows
    with patch.object(flows, "hold") as mock_hold:
        task, _ = _albums_flow()
    mock_hold.assert_called_once_with("albums", wait=flows.ALBUM_TICK_WAIT_SECONDS)
    task.assert_called_once()


def test_the_album_tick_skips_only_after_its_wait():
    from music_service import flows
    with patch.object(flows, "hold", side_effect=flows.Busy("albums")):
        task, lines = _albums_flow()
    task.assert_not_called()
    assert lines == [f"Album tick skipped — another album run held the lock for "
                     f"{flows.ALBUM_TICK_WAIT_SECONDS // 60} min (no holder recorded: a CLI run in the pod?)"]


def test_a_timeout_inside_the_album_tick_is_not_a_skip():
    """A socket timeout in the tick is a TimeoutError too: it fails the run, never reads as busy."""
    from music_service import flows
    with patch.object(flows, "concurrency"), pytest.raises(TimeoutError):
        _albums_flow(TimeoutError("Prowlarr read timed out"))


def test_the_album_tick_wait_ends_before_the_next_tick():
    """Two ticks never wait at once: the wait ends before the next one is scheduled."""
    from music_service import flows
    assert flows.SKIP_IF_BUSY_SECONDS < flows.ALBUM_TICK_WAIT_SECONDS < 1800


def test_hold_does_not_retry_a_timeout_from_its_block():
    from music_service import flows
    with patch.object(flows, "concurrency") as mock_concurrency, \
         patch.object(flows, "get_run_logger"):
        with pytest.raises(TimeoutError):
            with flows.hold("pipeline"):
                raise TimeoutError
    mock_concurrency.assert_called_once()


def test_hold_waits_for_a_held_limit_then_takes_it():
    """Against the test server: the timed-out first try leaves the wait working."""
    import threading
    import time
    from prefect import flow
    from prefect.concurrency.sync import concurrency
    from music_service import flows
    _create_limit("hold-held")
    taken, release = threading.Event(), threading.Event()

    def holder():
        with concurrency("hold-held", occupy=1):
            taken.set()
            release.wait(30)

    thread = threading.Thread(target=holder)
    thread.start()
    assert taken.wait(30)
    threading.Timer(flows.SKIP_IF_BUSY_SECONDS + 2, release.set).start()

    @flow
    def waiter() -> float:
        start = time.monotonic()
        with flows.hold("hold-held"):
            return time.monotonic() - start

    waited = waiter()
    thread.join(30)
    assert waited >= flows.SKIP_IF_BUSY_SECONDS


# ---------------------------------------------------------------------------
# Two-way playlist sync (homelab#2361)
# ---------------------------------------------------------------------------


def test_playlist_sync_flow_runs_a_cycle_with_the_pipeline_probe_and_hold():
    from music_service.flows import _hold_for_cutover, _pipeline_free, playlist_sync_flow
    with patch("music_scan.playlist_sync_cycle.run") as run:
        playlist_sync_flow()
    run.assert_called_once_with(_pipeline_free, _hold_for_cutover)


def test_a_cutover_holds_the_pipeline_slot_and_a_busy_one_is_slot_busy():
    """homelab#2361: the cutover holds the slot for its steps, waiting
    CUTOVER_WAIT_SECONDS; a slot that stays taken is the cutover's SlotBusy."""
    import contextlib

    from music_scan import playlist_cutover
    from music_service import flows

    entered = []

    @contextlib.contextmanager
    def held(name, wait=None):
        entered.append((name, wait))
        yield

    with patch.object(flows, "hold", side_effect=held):
        with flows._hold_for_cutover():
            assert entered == [("pipeline", flows.CUTOVER_WAIT_SECONDS)]
    with patch.object(flows, "hold", side_effect=flows.Busy("pipeline")):
        with pytest.raises(playlist_cutover.SlotBusy):
            with flows._hold_for_cutover():
                pytest.fail("the block ran without the slot")


def test_the_pipeline_probe_takes_the_slot_and_lets_it_go():
    from music_service.flows import SKIP_IF_BUSY_SECONDS, _pipeline_free
    with patch("music_service.flows.concurrency") as slot:
        slot.return_value.__exit__.return_value = False
        assert _pipeline_free() is True
    slot.assert_called_once_with("pipeline", occupy=1, timeout_seconds=SKIP_IF_BUSY_SECONDS)
    slot.return_value.__exit__.assert_called_once()
    with patch("music_service.flows.concurrency") as slot, \
         patch("music_service.flows.get_run_logger") as logger:
        slot.return_value.__enter__.side_effect = TimeoutError
        assert _pipeline_free() is False
    # The busy probe names the holder (homelab#2841).
    logger.return_value.info.assert_called_once_with("[SYNC] The pipeline slot is held (%s)",
                                                     "no holder recorded: a CLI run in the pod?")
