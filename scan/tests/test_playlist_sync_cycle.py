"""The two-way playlist sync's dry-run cycle (homelab#2361): coverage, the
inputs it hands the merge core, its skips and end checks, the snapshot it
takes once and never advances, orphaned snapshots, and its report."""

from __future__ import annotations

import contextlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from music_fetch import config, events, state, store
from music_scan import metrics, navidrome, playlist_sync_cycle as cycle
from music_scan.playlist_sync import Entry

# The real store.save: the env fixture swaps it for one that fails, so a test
# that plays the nightly calls this.
SAVE = store.save

URL = "http://navidrome.example.com"
HEADERS = {"X-ND-Authorization": "Bearer jwt"}
# Navidrome's updatedAt for an imported playlist: after any .m3u the tests write.
LATER = "2099-01-01T00:00:00.123456789Z"
CONF = """\
pl      https://open.spotify.com/playlist/ppppppppppppppppppppp1
other   https://open.spotify.com/playlist/ppppppppppppppppppppp2
frozen  https://open.spotify.com/playlist/ppppppppppppppppppppp3  nosync
locked  https://open.spotify.com/playlist/ppppppppppppppppppppp4  oneway
"""


def _item(title, path, item_id, **flex):
    it = mock.MagicMock(title=title, artist="Artist", albumartist="Artist")
    it.id = item_id
    it.path = str(path).encode()
    it.get.side_effect = lambda k, d=None: flex.get(k, d)
    return it


def _song(name, song_id):
    return {"name": name, "artists": ["Artist"], "url": f"https://open.spotify.com/track/{song_id}",
            "song_id": song_id}


def _row(rel, song, missing=False):
    return {"id": "1", "mediaFileId": song, "playlistId": "p", "libraryPath": "/music", "path": rel,
            "title": "T", "artist": "Artist", "missing": missing}


def _pls(pid, name, sync=True, updated=LATER, owner="u"):
    return {"id": pid, "name": name, "path": f"/music/playlists/{name}.m3u", "sync": sync, "updatedAt": updated,
            "ownerName": owner}


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    """A library of three items under ``tmp_path/library``; ``playlists.conf``
    with ``pl`` and ``other`` covered and ``frozen``/``locked`` not; store
    ``pl`` lists one and two by Spotify ID, then local entry three; Navidrome
    idle, holding ``pl`` as imported from pl.m3u with all three tracks."""
    lib_root = tmp_path / "library"
    items = [_item("One", lib_root / "one.m4a", 1, spotify_ids="S1"),
             _item("Two", lib_root / "two.m4a", 2, spotify_ids="S2"),
             _item("Three", lib_root / "three.m4a", 3)]
    lib = mock.MagicMock()
    lib.__enter__ = mock.MagicMock(return_value=lib)
    lib.__exit__ = mock.MagicMock(return_value=False)
    lib.all_items.return_value = items
    monkeypatch.setattr("music_scan.scan.LIBRARY", lib_root)
    monkeypatch.setattr("music_scan.scan.PLAYLISTS", tmp_path / "playlists")
    monkeypatch.setattr("music_scan.scan.SPOTDL_DIR", tmp_path / "spotdl")
    monkeypatch.setattr("music_scan.scan._album_records", lambda: {})
    monkeypatch.setattr(cycle, "MusicLibrary", mock.MagicMock(return_value=lib))
    (tmp_path / "playlists").mkdir()
    conf = tmp_path / "playlists.conf"
    conf.write_text(CONF)
    real_load = config.load_playlists
    monkeypatch.setattr(config, "load_playlists", lambda path=conf: real_load(path))
    for var, value in (("NAVIDROME_URL", URL), ("NAVIDROME_USER", "u"), ("NAVIDROME_PASSWORD", "pw")):
        monkeypatch.setenv(var, value)
    for var in ("NAVIDROME_PLAYLISTS_DIR", "NAVIDROME_MUSIC_DIR", cycle.PLAYLISTS_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(cycle.MODE_ENV, "dry-run")

    pl = store.Store.from_songs("pl", [_song("One", "S1"), _song("Two", "S2")])
    pl.entries.append({store.LOCAL: {"id": 3, "path": "x", "title": "Three", "artist": "Artist"}})
    store.save(pl)
    (tmp_path / "playlists" / "pl.m3u").write_text("one\n")

    nd = mock.MagicMock()
    nd.tmp = tmp_path
    nd.items = items  # the library: a test may add to it
    nd.lib_root = lib_root
    nd.scanning.return_value = False
    nd.list_playlists.return_value = [_pls("imp", "pl")]
    nd.tracks = {"imp": [_row("library/one.m4a", "s1"), _row("library/two.m4a", "s2"),
                         _row("library/three.m4a", "s3")]}
    nd.playlist_tracks.side_effect = lambda url, headers, pid: nd.tracks[pid]
    nd.pushed = {}
    monkeypatch.setattr(navidrome, "scanning", nd.scanning)
    monkeypatch.setattr(navidrome, "_login", lambda *a: HEADERS)
    monkeypatch.setattr(navidrome, "list_playlists", nd.list_playlists)
    monkeypatch.setattr(navidrome, "playlist_tracks", nd.playlist_tracks)
    monkeypatch.setattr(metrics, "_push", lambda body, job: nd.pushed.__setitem__(job, body))
    # A dry run writes no store and records no event.
    monkeypatch.setattr(store, "save", mock.Mock(side_effect=AssertionError("the dry run saved a store")))
    monkeypatch.setattr(events, "record", mock.Mock(side_effect=AssertionError("the dry run recorded an event")))
    return nd


def _free():
    return True


def _snapshots():
    with state.session() as conn:
        return state.load_snapshots(conn)


def _seed(name, held):
    with state.session() as conn:
        state.save_snapshot(conn, name, held)


def _series(body):
    return [line for line in body.splitlines() if not line.startswith("#")]


def _bind(name, navidrome_id, st="bound"):
    """Bind *name* as phase 4's cutover will (nothing in the code binds yet)."""
    with state.session() as conn:
        conn.execute("INSERT INTO playlist_sync (playlist, snapshot_at, navidrome_id, state, bound_at) "
                     "VALUES (%s, NULL, %s, %s, CASE WHEN %s = 'bound' THEN now() END) "
                     "ON CONFLICT (playlist) DO UPDATE SET navidrome_id = EXCLUDED.navidrome_id, "
                     "state = EXCLUDED.state, bound_at = EXCLUDED.bound_at",
                     (name, navidrome_id, st, st))


def _api_pls(pid, name, owner="u"):
    """A playlist the sync created over Subsonic: no path, sync off."""
    return {"id": pid, "name": name, "path": "", "sync": False, "updatedAt": LATER, "ownerName": owner}


# --- pure parts -----------------------------------------------------------------------------


def test_coverage_leaves_out_oneway_nosync_and_album():
    conf = [config.PlaylistConfig("a", "u"), config.PlaylistConfig("b", "u", nosync=True),
            config.PlaylistConfig("c", "u", oneway=True), config.PlaylistConfig("d", "u", album=True),
            config.PlaylistConfig("e", "u", twoway=True)]
    covered, excluded = cycle.coverage(conf)
    assert covered == ["a", "e"]
    assert excluded == {"b": "flagged nosync", "c": "flagged oneway", "d": "flagged album"}


def test_coverage_narrowed_keeps_conf_order_and_excludes_nothing_more():
    conf = [config.PlaylistConfig(n, "u") for n in ("a", "b", "c")]
    assert cycle.coverage(conf, {"c", "a", "zzz"}) == (["a", "c"], {})


@pytest.mark.parametrize("value, expected", [
    ("2026-11-09T03:41:07.987654321Z", datetime(2026, 11, 9, 3, 41, 7, 987654, tzinfo=timezone.utc)),
    ("2026-11-09T03:41:07Z", datetime(2026, 11, 9, 3, 41, 7, tzinfo=timezone.utc)),
    ("2026-11-09T04:41:07.5+01:00", datetime(2026, 11, 9, 3, 41, 7, 500000, tzinfo=timezone.utc)),
])
def test_parse_time_reads_navidrome_times(value, expected):
    assert cycle.parse_time(value) == expected


@pytest.mark.parametrize("value", ["", "yesterday", "2026-11-09T03:41:07"])
def test_parse_time_refuses_anything_else(value):
    with pytest.raises(ValueError):
        cycle.parse_time(value)


def test_mode(monkeypatch):
    monkeypatch.delenv(cycle.MODE_ENV, raising=False)
    assert cycle.mode() == "off"
    monkeypatch.setenv(cycle.MODE_ENV, " Dry-Run ")
    assert cycle.mode() == "dry-run"
    monkeypatch.setenv(cycle.MODE_ENV, "navidrome")
    assert cycle.mode() == "navidrome"
    monkeypatch.setenv(cycle.MODE_ENV, "on")
    with pytest.raises(ValueError, match="PLAYLIST_SYNC='on'"):
        cycle.mode()


def test_snapshot_state_round_trip():
    _seed("pl", [(1, "s1"), (2, None)])
    _seed("empty", [])
    assert _snapshots() == {"empty": [], "pl": [(1, "s1"), (2, None)]}
    _seed("pl", [(3, "s3")])
    assert _snapshots()["pl"] == [(3, "s3")]
    with state.session() as conn:
        state.drop_snapshots(conn, ["pl"])
        assert conn.execute("SELECT count(*) FROM playlist_sync_snapshot").fetchone()[0] == 0
    assert _snapshots() == {"empty": []}


def test_a_dropped_snapshot_keeps_a_binding_and_reads_as_none():
    """A bound playlist that leaves the coverage keeps its row and binding and loses
    only its snapshot, which then reads as none, not as empty (migration 26)."""
    _seed("pl", [(1, "s1")])
    _seed("other", [(2, "s2")])
    _bind("pl", "api1")
    _seed("pl", [(1, "s1")])  # the binding's snapshot, as the cutover retakes it
    with state.session() as conn:
        assert state.load_bindings(conn) == {"pl": state.Binding("api1", "bound", mock.ANY)}
        state.drop_snapshots(conn, ["pl", "other"])
        assert conn.execute("SELECT count(*) FROM playlist_sync_snapshot").fetchone()[0] == 0
        assert list(state.load_bindings(conn)) == ["pl"]
    assert _snapshots() == {}
    _seed("pl", [])
    assert _snapshots() == {"pl": []}
    with state.session() as conn:
        assert state.load_bindings(conn)["pl"].navidrome_id == "api1"


def test_a_bound_row_needs_its_playlist_and_stamp():
    with state.session() as conn, pytest.raises(Exception, match="playlist_sync_bound_check"):
        conn.execute("INSERT INTO playlist_sync (playlist, state, bound_at) VALUES ('pl', 'bound', now())")
    with state.session() as conn, pytest.raises(Exception, match="state_check"):
        conn.execute("INSERT INTO playlist_sync (playlist, state) VALUES ('pl', 'done')")
    _bind("pl", None, "cutting")
    with state.session() as conn:
        assert state.load_bindings(conn) == {"pl": state.Binding(None, "cutting", None)}


# --- the inputs -----------------------------------------------------------------------------


def test_entries_come_from_the_store_view_slots_in_store_order(env):
    """Each Spotify entry's item is its store_view slot's; a local entry keeps
    its place; a URL-only entry is unplayable; a local item that left the
    library resolves to nothing."""
    from music_scan import playlists as pls_mod, scan
    from music_scan.identity import ItemIndex

    lib = cycle.MusicLibrary(scan.LIBRARY_DB)
    library = ItemIndex(lib.all_items())
    playlist = store.Store("pl", [
        {"song": _song("Two", "S2")},
        {store.LOCAL: {"id": 3}},
        {"song": {"name": "Gone", "url": "https://example.com/x"}},
        {"song": _song("Nope", "S9")},
        {store.LOCAL: {"id": 99}},
        {"song": _song("One", "S1")},
    ])
    with mock.patch.object(scan, "store_view", wraps=scan.store_view) as view:
        entries = cycle.entries_of("pl", playlist, library, pls_mod.by_album_id([]), {}, {1, 2, 3})
    assert view.call_args.kwargs["playlist"] is playlist
    assert entries == [Entry("spotify:S2", 2), Entry("local:3", 3, local=True),
                       Entry("url:https://example.com/x", None, playable=False), Entry("spotify:S9", None),
                       Entry("local:99", None, local=True), Entry("spotify:S1", 1)]


def test_entries_refuse_slots_that_dont_line_up(env, monkeypatch):
    from music_scan import scan

    monkeypatch.setattr(scan, "store_view", lambda *a, **k: ([], []))
    with pytest.raises(RuntimeError, match="0 slots for 1 store songs"):
        cycle.entries_of("pl", store.Store("pl", [{"song": _song("One", "S1")}]), None, {}, {}, set())


def test_a_track_is_its_media_file_and_the_item_at_its_path(env):
    folded = cycle.by_fold(env.items)
    nd_music = cycle.PurePosixPath("/music")
    one, ambiguous = cycle.to_track(_row("library/one.m4a", "mf1"), nd_music, folded)
    assert (one.song, one.item, one.missing, one.promotable, ambiguous) == ("mf1", 1, False, True, False)
    three, _ = cycle.to_track(_row("library/three.m4a", "mf3", missing=True), nd_music, folded)
    assert (three.item, three.missing, three.promotable, three.mapped) == (3, True, False, None)
    assert cycle.to_track(_row("elsewhere.m4a", "mfx"), nd_music, folded)[0].item is None
    with pytest.raises(KeyError):
        cycle.to_track({"path": "library/one.m4a", "libraryPath": "/music", "id": "1"}, nd_music, folded)


def test_fold_matches_paths_as_navidrome_does():
    """SQLite NOCASE folds ASCII letters only; Unicode forms are one path."""
    assert cycle.fold("Hot Chip/04 - Look At Where We Are.m4a") == cycle.fold("hot chip/04 - Look at where we are.m4a")
    assert cycle.fold("Beyonce\u0301/x.m4a") == cycle.fold("Beyonc\u00e9/x.m4a")
    assert cycle.fold("\u00c9tude/x.m4a") != cycle.fold("\u00e9tude/x.m4a")


@pytest.mark.parametrize("candidates, exact, prefer, expected", [
    ([], None, [], None),
    (["A"], "A", [], "A"),
    (["A", "B"], "B", [{1}], "A"),           # the view's twin, though Navidrome linked B
    (["A", "B"], "B", [set(), {2}], "B"),    # else the snapshot's
    (["A", "B"], "A", [{1, 2}], "A"),        # both in the view: the exact one
    (["A", "B"], "B", [{1, 2}], "B"),
    (["A", "B", "C"], "C", [{1, 2}], "ambiguous"),  # two in the view, neither exact
    (["A", "B"], "A", [set(), set()], "ambiguous"),  # neither on the playlist
])
def test_pick_decides_between_case_twins(candidates, exact, prefer, expected):
    items = {"A": mock.Mock(id=1), "B": mock.Mock(id=2), "C": mock.Mock(id=3)}
    got = cycle.pick([items[c] for c in candidates], items.get(exact), prefer)
    if expected == "ambiguous":
        assert got is cycle.AMBIGUOUS
    else:
        assert got is (None if expected is None else items[expected])


# --- the cycle ------------------------------------------------------------------------------


def test_off_runs_nothing(env, monkeypatch):
    monkeypatch.setenv(cycle.MODE_ENV, "off")
    free = mock.Mock(return_value=True)
    assert cycle.run(free) == "off"
    free.assert_not_called()
    env.list_playlists.assert_not_called()
    assert env.pushed == {}


def test_first_cycle_takes_the_snapshot_and_reports_nothing(env, caplog):
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}
    assert "[SYNC-DRY] pl: snapshot taken: 3 of the view's 3 item(s), navidrome 3" in caplog.text
    assert "2 covered, 1 compared (1 snapshot(s) taken), 1 skipped (other (no_navidrome_playlist))" in caplog.text
    outcome = _series(env.pushed["music_playlist_sync"])
    assert 'music_playlist_sync_outcome{outcome="ok"} 1' in outcome
    assert 'music_playlist_sync_outcome{outcome="error"} 0' in outcome
    plans = _series(env.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 0' in plans
    assert 'music_playlist_sync_would_trip{playlist="pl",rule="writes"} 0' in plans
    assert 'music_playlist_sync_skipped{playlist="other",reason="no_navidrome_playlist"} 1' in plans
    assert not any('playlist="other",kind=' in line for line in plans)


def test_a_dry_run_reports_a_local_delete_and_never_advances_the_snapshot(env, caplog):
    _seed("pl", [(1, "s1"), (2, "s2"), (3, "s3")])
    env.tracks["imp"] = env.tracks["imp"][:1] + env.tracks["imp"][2:]  # Two deleted in Symfonium
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
        assert cycle.run(_free) == "ok"
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[SYNC-DRY] pl:")]
    assert lines[0].startswith("[SYNC-DRY] pl: view 3, navidrome 2, local delete 1, local add 0, promotion 0, ")
    assert "spotify remove 1" in lines[0] and "navidrome remove 0" in lines[0]
    assert "[SYNC-DRY]   pl local delete: 2 Artist — Two" in caplog.text
    plans = _series(env.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 1' in plans
    assert 'music_playlist_sync_pending{playlist="pl",kind="spotify_remove"} 1' in plans


def test_a_case_twin_navidrome_linked_is_the_views_item(env):
    """homelab#2742: the .m3u lists one.m4a, Navidrome linked One.m4a (another
    item with its own Spotify ID).  It is the view's item, never an add or a promotion."""
    env.items.append(_item("One", env.lib_root / "One.m4a", 4, spotify_ids="S1X"))
    env.tracks["imp"][0] = _row("library/One.m4a", "s1x")
    assert cycle.run(_free) == "ok"
    assert _snapshots() == {"pl": [(1, "s1x"), (2, "s2"), (3, "s3")]}
    assert cycle.run(_free) == "ok"
    plans = _series(env.pushed["music_playlist_sync_ok"])
    for kind in ("local_add", "promotion", "navidrome_add", "navidrome_remove", "ambiguous"):
        assert f'music_playlist_sync_pending{{playlist="pl",kind="{kind}"}} 0' in plans


def test_a_track_twins_decide_nothing_for_is_ambiguous_not_an_add(env, caplog):
    env.items += [_item("X", env.lib_root / "x.m4a", 5, spotify_ids="SX"),
                  _item("X", env.lib_root / "X.m4a", 6, spotify_ids="SX2")]
    _seed("pl", [(1, "s1"), (2, "s2"), (3, "s3")])
    env.tracks["imp"].append(_row("library/x.m4a", "sx"))
    with caplog.at_level(logging.DEBUG, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    plans = _series(env.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="ambiguous"} 1' in plans
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_add"} 0' in plans
    assert 'music_playlist_sync_pending{playlist="pl",kind="promotion"} 0' in plans
    assert "ambiguous 1" in caplog.text


def test_a_clean_playlist_logs_at_debug_only(env, caplog):
    _seed("pl", [(1, "s1"), (2, "s2"), (3, "s3")])
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    assert "[SYNC-DRY] pl:" not in caplog.text
    assert "pending local delete 0, local add 0, promotion 0" in caplog.text


def test_a_playlist_whose_m3u_is_newer_than_its_import_is_skipped(env, caplog):
    """Written and not re-imported yet: a track downloaded since would read as an add."""
    _seed("pl", [(1, "s1")])
    m3u = env.tmp / "playlists" / "pl.m3u"
    stamp = datetime(2026, 11, 9, 3, 0, tzinfo=timezone.utc).timestamp()
    env.list_playlists.return_value = [_pls("imp", "pl", updated="2026-11-09T03:00:00Z")]
    os.utime(m3u, (stamp + cycle.M3U_SLACK_SECONDS, stamp + cycle.M3U_SLACK_SECONDS))
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"  # within the slack: compared
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_add"} 0' in env.pushed["music_playlist_sync_ok"]
    os.utime(m3u, (stamp + 60, stamp + 60))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    plans = _series(env.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_skipped{playlist="pl",reason="m3u_newer"} 1' in plans
    assert not any('playlist="pl",kind=' in line for line in plans)
    assert "pl (m3u_newer)" in caplog.text


def test_of_two_navidrome_playlists_from_one_m3u_the_synced_one_is_read(env, caplog):
    env.list_playlists.return_value = [_pls("old", "pl", sync=False), _pls("imp", "pl")]
    with caplog.at_level(logging.WARNING):
        assert cycle.run(_free) == "ok"
    env.playlist_tracks.assert_called_once_with(URL, HEADERS, "imp")
    assert "[SYNC] pl: 2 Navidrome playlists are imported from pl.m3u" in caplog.text


def test_a_navidrome_playlist_with_sync_off_is_skipped(env):
    env.list_playlists.return_value = [_pls("imp", "pl", sync=False)]
    assert cycle.run(_free) == "ok"
    env.playlist_tracks.assert_not_called()
    assert 'reason="navidrome_sync_off"' in env.pushed["music_playlist_sync_ok"]
    assert _snapshots() == {}


def test_a_snapshot_of_a_playlist_that_left_the_sync_is_dropped(env, monkeypatch, caplog):
    """Removed from playlists.conf or flagged nosync/oneway: dropped, so a
    return is taken afresh.  Narrowing by PLAYLIST_SYNC_PLAYLISTS drops nothing."""
    for name in ("pl", "other", "frozen", "locked", "removed"):
        _seed(name, [(1, "s1")])
    monkeypatch.setenv(cycle.PLAYLISTS_ENV, "pl")
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    assert sorted(_snapshots()) == ["other", "pl"]
    assert "[SYNC] frozen: snapshot dropped, the playlist left the sync (flagged nosync)" in caplog.text
    assert "[SYNC] removed: snapshot dropped, the playlist left the sync (not in playlists.conf)" in caplog.text


def test_a_bound_playlist_is_read_by_its_id_not_its_m3u(env, caplog):
    """Sync off and no .m3u path, beside a stale import of pl.m3u with a newer
    file: the bound playlist is compared all the same, and the import isn't read."""
    _bind("pl", "api1")
    env.list_playlists.return_value = [_pls("imp", "pl", updated="2000-01-01T00:00:00Z"), _api_pls("api1", "pl")]
    env.tracks["api1"] = env.tracks.pop("imp")[:2]
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    env.playlist_tracks.assert_called_once_with(URL, HEADERS, "api1")
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2")]}
    assert "[SYNC-DRY] pl: snapshot taken: 2 of the view's 3 item(s), navidrome 2" in caplog.text
    assert 'playlist="pl",reason=' not in env.pushed["music_playlist_sync_ok"]


def test_a_bound_playlist_gone_from_navidrome_is_skipped_and_never_recreated(env, caplog):
    _bind("pl", "api1")
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    env.playlist_tracks.assert_not_called()
    assert 'music_playlist_sync_skipped{playlist="pl",reason="bound_playlist_missing"} 1' in env.pushed[
        "music_playlist_sync_ok"]
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["[SYNC] pl: its bound Navidrome playlist api1 is gone; skipped, and never re-created"]
    with state.session() as conn:
        assert state.load_bindings(conn)["pl"].navidrome_id == "api1"


def test_a_playlist_whose_cutover_is_running_is_skipped(env):
    _bind("pl", None, "cutting")
    assert cycle.run(_free) == "ok"
    env.playlist_tracks.assert_not_called()
    assert 'music_playlist_sync_skipped{playlist="pl",reason="cutting"} 1' in env.pushed["music_playlist_sync_ok"]
    assert _snapshots() == {}


def test_a_bound_playlist_that_left_the_sync_keeps_its_binding(env, caplog):
    for name in ("frozen", "removed"):
        _seed(name, [(1, "s1")])
        _bind(name, f"api-{name}")
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
        assert cycle.run(_free) == "ok"
    assert "frozen" not in _snapshots() and "removed" not in _snapshots()
    with state.session() as conn:
        assert sorted(state.load_bindings(conn)) == ["frozen", "removed"]
    assert caplog.text.count("[SYNC] frozen: snapshot dropped, binding kept, the playlist left the sync "
                             "(flagged nosync)") == 1


def test_a_missing_store_is_the_no_store_would_trip(env, caplog):
    env.list_playlists.return_value = [_pls("imp", "pl"), _pls("o", "other")]
    env.tracks["o"] = [_row("library/one.m4a", "s1")]
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free) == "ok"
    plans = _series(env.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_would_trip{playlist="other",rule="no_store"} 1' in plans
    assert not any('playlist="other",kind=' in line for line in plans)
    assert "[SYNC-DRY] other: would trip no_store" in caplog.text
    assert "other" not in _snapshots()


def test_the_owner_is_checked_when_the_snapshot_is_taken(env, caplog):
    env.list_playlists.return_value = [_pls("imp", "pl", owner="someone")]
    with caplog.at_level(logging.WARNING):
        assert cycle.run(_free) == "ok"
    assert "[SYNC-DRY] pl: the Navidrome playlist belongs to someone, not u" in caplog.text


@pytest.mark.parametrize("busy_at", ["start", "end"])
def test_a_busy_pipeline_skips_or_discards_the_cycle(env, busy_at):
    calls = iter([False] if busy_at == "start" else [True, False])
    assert cycle.run(lambda: next(calls)) == "busy"
    assert _snapshots() == {}
    assert 'music_playlist_sync_outcome{outcome="busy"} 1' in env.pushed["music_playlist_sync"]
    assert "music_playlist_sync_ok" not in env.pushed
    if busy_at == "start":
        env.list_playlists.assert_not_called()


@pytest.mark.parametrize("scanning", [[True], [False, True]])
def test_a_navidrome_scan_skips_or_discards_the_cycle(env, scanning):
    env.scanning.side_effect = scanning
    assert cycle.run(_free) == "scanning"
    assert _snapshots() == {}
    assert "music_playlist_sync_ok" not in env.pushed


def test_a_playlist_that_fails_alone_is_skipped(env, caplog):
    env.list_playlists.return_value = [_pls("imp", "pl"), _pls("o", "other")]
    env.tracks["o"] = [{"path": "library/one.m4a"}]  # no mediaFileId
    with caplog.at_level(logging.ERROR):
        assert cycle.run(_free) == "ok"
    assert "[SYNC-DRY] other: could not be read" in caplog.text
    assert 'reason="failed"' in env.pushed["music_playlist_sync_ok"]
    assert "pl" in _snapshots()


def test_a_cycle_where_no_playlist_could_be_read_is_an_error(env):
    env.tracks["imp"] = [{"path": "x"}]
    assert cycle.run(_free) == "error"
    assert 'music_playlist_sync_outcome{outcome="error"} 1' in env.pushed["music_playlist_sync"]


@pytest.mark.parametrize("break_it", ["login", "mode", "conf", "unset"])
def test_a_failed_cycle_is_the_error_outcome_and_never_raises(env, monkeypatch, break_it):
    if break_it == "login":
        monkeypatch.setattr(navidrome, "_login", mock.Mock(side_effect=RuntimeError("Navidrome login failed")))
    elif break_it == "mode":
        monkeypatch.setenv(cycle.MODE_ENV, "on")
    elif break_it == "conf":
        monkeypatch.setattr(config, "load_playlists", mock.Mock(side_effect=ValueError("twoway with oneway")))
    else:
        monkeypatch.delenv("NAVIDROME_URL")
        monkeypatch.setattr(navidrome, "scanning", lambda: False)
    assert cycle.run(_free) == "error"
    assert 'music_playlist_sync_outcome{outcome="error"} 1' in env.pushed["music_playlist_sync"]
    assert "music_playlist_sync_ok" not in env.pushed


def test_each_metric_family_is_declared_once(env):
    env.list_playlists.return_value = [_pls("imp", "pl"), _pls("o", "other")]
    env.tracks["o"] = [_row("library/one.m4a", "s1")]
    assert cycle.run(_free) == "ok"
    for body in env.pushed.values():
        types = [line for line in body.splitlines() if line.startswith("# TYPE")]
        assert len(types) == len(set(types))


# --- the cutover (phase 4) ------------------------------------------------------------------

TWOWAY_CONF = CONF.replace("ppppppppppppppppppppp1", "ppppppppppppppppppppp1  twoway")


@pytest.fixture
def cut(env, monkeypatch):
    """``env`` with ``pl`` flagged twoway and ``PLAYLIST_SYNC=navidrome``; Spotify
    says the token's user owns it; Navidrome creates and deletes playlists in its
    listing; the pipeline slot is free."""
    from music_fetch import spotify_auth
    from music_scan import playlist_cutover

    (env.tmp / "playlists.conf").write_text(TWOWAY_CONF)
    monkeypatch.setenv(cycle.MODE_ENV, "navidrome")
    env.listing = [_pls("imp", "pl")]
    env.list_playlists.return_value = env.listing

    env.spotify = mock.MagicMock()
    env.spotify.me.return_value = {"id": "me"}
    env.spotify.playlist.return_value = {"owner": {"id": "me"}, "collaborative": False}
    monkeypatch.setattr(spotify_auth, "mode", lambda: "user")
    monkeypatch.setattr(spotify_auth, "user_client", lambda: env.spotify)

    def create(name, songs):
        pid = f"api{len(env.created) + 1}"
        env.created.append((name, list(songs)))
        env.listing.append({**_api_pls(pid, name), "createdAt": datetime.now(timezone.utc).isoformat()
                            .replace("+00:00", "Z")})
        env.tracks[pid] = [_row(_rel(env, song), song) for song in songs]
        return pid

    def delete(url, headers, pid):
        env.deleted.append(pid)
        env.listing[:] = [p for p in env.listing if p["id"] != pid]

    env.created, env.deleted, env.held = [], [], []
    env.create = mock.Mock(side_effect=create)
    monkeypatch.setattr(navidrome, "create_playlist", env.create)
    monkeypatch.setattr(navidrome, "delete_playlist", delete)
    env.events = mock.Mock(return_value=True)
    monkeypatch.setattr(events, "record", env.events)
    env.busy = False

    @contextlib.contextmanager
    def hold():
        if env.busy:
            raise playlist_cutover.SlotBusy("pipeline")
        env.held.append(True)
        yield

    env.hold = hold
    return env


def _rel(env, song):
    """The library path of the track whose song is *song* in env's imported playlist."""
    return next(r["path"] for r in env.tracks.get("imp", []) if r["mediaFileId"] == song)


def _bindings():
    with state.session() as conn:
        return state.load_bindings(conn)


def test_under_dry_run_a_twoway_playlist_would_cut_over_and_nothing_is_written(cut, monkeypatch, caplog):
    monkeypatch.setenv(cycle.MODE_ENV, "dry-run")
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[SYNC] pl: twoway, would cut over (under PLAYLIST_SYNC=navidrome)" in caplog.text
    assert cut.held == [] and cut.created == [] and _bindings() == {}
    cut.spotify.playlist.assert_not_called()
    assert (cut.tmp / "playlists" / "pl.m3u").exists()


def test_navidrome_cuts_a_twoway_playlist_over_in_six_steps(cut, caplog):
    with caplog.at_level(logging.INFO):
        assert cycle.run(_free, cut.hold) == "ok"
    assert cut.held == [True]
    cut.spotify.playlist.assert_called_once_with("https://open.spotify.com/playlist/ppppppppppppppppppppp1",
                                                 fields="owner.id,collaborative")
    assert cut.created == [("pl", ["s1", "s2", "s3"])]  # seeded with the import's songs, in order
    assert not (cut.tmp / "playlists" / "pl.m3u").exists()
    assert cut.deleted == ["imp"]
    binding = _bindings()["pl"]
    assert (binding.navidrome_id, binding.state) == ("api1", "bound")
    assert binding.bound_at is not None and binding.cut_at is not None
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}
    assert "[CUTOVER] pl: bound to the Navidrome playlist api1 (3 song(s)), snapshot retaken: 3 item(s)" in caplog.text
    cut.events.assert_called_once()
    assert cut.events.call_args.args[0] == "playlist_cutover"
    assert cut.events.call_args.kwargs["data"] == {"playlist": "pl", "navidrome_id": "api1", "imported": ["imp"],
                                                   "songs": 3, "snapshot": 3, "adopted": False}
    assert 'music_playlist_sync_skipped{playlist="pl",reason="cutting"} 1' in cut.pushed["music_playlist_sync_ok"]

    # The next cycle reads the bound playlist by its ID, and only reports.
    cut.playlist_tracks.reset_mock()
    assert cycle.run(_free, cut.hold) == "ok"
    cut.playlist_tracks.assert_called_once_with(URL, HEADERS, "api1")
    assert cut.created == [("pl", ["s1", "s2", "s3"])] and cut.held == [True]
    plans = _series(cut.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 0' in plans
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


@pytest.mark.parametrize("owner, collaborative, refused", [
    ("me", False, False),
    ("someone", True, False),
    ("someone", False, True),
])
def test_twoway_is_refused_on_a_spotify_playlist_the_user_neither_owns_nor_collaborates_on(
        cut, caplog, owner, collaborative, refused):
    cut.spotify.playlist.return_value = {"owner": {"id": owner}, "collaborative": collaborative}
    cut.listing.append(_pls("o", "other"))
    cut.tracks["o"] = [_row("library/one.m4a", "s1")]
    with caplog.at_level(logging.INFO):
        assert cycle.run(_free, cut.hold) == "ok"
    plans = _series(cut.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_would_trip{playlist="other",rule="no_store"} 1' in plans  # the rest goes on
    if refused:
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["[SYNC] pl: twoway refused: the Spotify playlist is someone's and isn't collaborative, "
                          "and the sync acts as me"]
        assert 'music_playlist_sync_skipped{playlist="pl",reason="twoway_refused"} 1' in plans
        assert not any('playlist="pl",kind=' in line for line in plans)
        assert cut.held == [] and cut.created == [] and _bindings() == {}
        assert (cut.tmp / "playlists" / "pl.m3u").exists()
    else:
        assert _bindings()["pl"].state == "bound"


def test_twoway_is_refused_without_the_user_token(cut, monkeypatch, caplog):
    from music_fetch import spotify_auth

    monkeypatch.setattr(spotify_auth, "mode", lambda: "app")
    with caplog.at_level(logging.ERROR):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[SYNC] pl: twoway refused: SPOTIFY_AUTH is app" in caplog.text
    assert 'reason="twoway_refused"' in cut.pushed["music_playlist_sync_ok"]
    assert _bindings() == {}


def test_twoway_is_refused_when_another_navidrome_user_owns_the_import(cut, caplog):
    cut.listing[0] = _pls("imp", "pl", owner="someone")
    with caplog.at_level(logging.ERROR):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[SYNC] pl: twoway refused: its Navidrome playlist belongs to someone, not u" in caplog.text
    cut.spotify.playlist.assert_not_called()
    assert _bindings() == {}


def test_a_spotify_check_that_fails_leaves_the_playlist_to_the_next_cycle(cut, caplog):
    cut.spotify.playlist.side_effect = RuntimeError("Spotify is down")
    with caplog.at_level(logging.ERROR):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[SYNC] pl: could not check the Spotify playlist's owner" in caplog.text
    assert 'music_playlist_sync_skipped{playlist="pl",reason="failed"} 1' in cut.pushed["music_playlist_sync_ok"]
    assert _bindings() == {} and cut.held == []


def test_a_busy_slot_leaves_the_cutover_to_the_next_cycle(cut, caplog):
    cut.busy = True
    with caplog.at_level(logging.INFO):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[CUTOVER] pl: the pipeline slot is taken; the next cycle tries again" in caplog.text
    assert _bindings() == {} and cut.created == []
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 0' in cut.pushed["music_playlist_sync_ok"]


def test_no_cutover_without_a_slot_to_hold(cut, caplog):
    with caplog.at_level(logging.WARNING):
        assert cycle.run(_free) == "ok"
    assert "[SYNC] no pipeline slot to hold: no playlist is cut over" in caplog.text
    assert _bindings() == {}


def test_a_cutover_that_fails_after_it_began_is_resumed_by_the_next_cycle(cut, caplog):
    real = cut.create.side_effect
    cut.create.side_effect = RuntimeError("Navidrome createPlaylist failed")
    with caplog.at_level(logging.INFO):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[CUTOVER] pl: failed; the next cycle resumes it" in caplog.text
    assert _bindings()["pl"].state == "cutting" and _bindings()["pl"].navidrome_id is None
    assert 'music_playlist_sync_skipped{playlist="pl",reason="cutting"} 1' in cut.pushed["music_playlist_sync_ok"]
    assert (cut.tmp / "playlists" / "pl.m3u").exists() and cut.deleted == []

    cut.create.side_effect = real
    cut.spotify.playlist.reset_mock()
    assert cycle.run(_free, cut.hold) == "ok"
    cut.spotify.playlist.assert_not_called()  # a running cutover isn't checked again
    assert cut.created == [("pl", ["s1", "s2", "s3"])]
    assert _bindings()["pl"].state == "bound"
    assert cut.deleted == ["imp"]


def test_a_resumed_cutover_adopts_the_playlist_it_created_before_a_crash(cut):
    with state.session() as conn:
        state.start_cutover(conn, "pl")
    cut.listing += [{**_api_pls("old", "pl"), "createdAt": "2000-01-01T00:00:00Z"},  # the operator's, long ago
                    {**_api_pls("made", "pl"), "createdAt": "2099-01-01T00:00:00Z"}]
    cut.tracks["made"] = [_row("library/one.m4a", "s1"), _row("library/two.m4a", "s2")]
    assert cycle.run(_free, cut.hold) == "ok"
    cut.create.assert_not_called()
    assert _bindings()["pl"].navidrome_id == "made" and _bindings()["pl"].state == "bound"
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2")]}
    assert cut.events.call_args.kwargs["data"]["adopted"] is True


def test_a_resumed_cutover_with_two_playlists_to_adopt_stops(cut, caplog):
    with state.session() as conn:
        state.start_cutover(conn, "pl")
    cut.listing += [{**_api_pls(pid, "pl"), "createdAt": "2099-01-01T00:00:00Z"} for pid in ("a", "b")]
    with caplog.at_level(logging.ERROR):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "2 Navidrome playlists named pl were created since its cutover began (a, b)" in caplog.text
    cut.create.assert_not_called()
    assert _bindings()["pl"].state == "cutting"


def test_a_cutover_resumed_after_the_import_was_deleted_binds(cut):
    """Crashed between step 5 and 6: the .m3u and the import are gone, the playlist recorded."""
    with state.session() as conn:
        state.start_cutover(conn, "pl")
        state.record_cutover_playlist(conn, "pl", "api9")
    (cut.tmp / "playlists" / "pl.m3u").unlink()
    cut.listing[:] = [_api_pls("api9", "pl")]
    cut.tracks["api9"] = cut.tracks.pop("imp")
    assert cycle.run(_free, cut.hold) == "ok"
    assert _bindings()["pl"].state == "bound"
    assert cut.deleted == [] and cut.created == []
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


def test_a_running_cutover_is_not_resumed_under_dry_run(cut, monkeypatch):
    monkeypatch.setenv(cycle.MODE_ENV, "dry-run")
    with state.session() as conn:
        state.start_cutover(conn, "pl")
    assert cycle.run(_free, cut.hold) == "ok"
    assert cut.held == [] and _bindings()["pl"].state == "cutting"


def test_a_cutover_writes_nothing_while_navidrome_scans(cut, caplog):
    cut.scanning.side_effect = [False, False, True]  # the cycle's two checks, then the cutover's
    with caplog.at_level(logging.INFO):
        assert cycle.run(_free, cut.hold) == "ok"
    assert "[CUTOVER] pl: Navidrome is scanning; the next cycle tries again" in caplog.text
    assert _bindings() == {} and cut.created == []


def test_cutover_state_writes_refuse_out_of_order():
    with state.session() as conn:
        with pytest.raises(RuntimeError, match="not being cut over"):
            state.record_cutover_playlist(conn, "pl", "api1")
        assert state.start_cutover(conn, "pl")
        assert not state.start_cutover(conn, "pl")  # it has a binding already
        with pytest.raises(RuntimeError, match="no Navidrome playlist recorded"):
            state.bind(conn, "pl", [(1, "s1")])
        state.record_cutover_playlist(conn, "pl", "api1")
        state.bind(conn, "pl", [(1, "s1")])
        assert not state.start_cutover(conn, "pl")
    assert _bindings()["pl"].state == "bound"
    assert _snapshots() == {"pl": [(1, "s1")]}


def test_starting_a_cutover_keeps_a_dry_run_snapshot_until_the_retake():
    _seed("pl", [(1, "s1")])
    with state.session() as conn:
        state.start_cutover(conn, "pl")
    assert _snapshots() == {"pl": [(1, "s1")]}
    with state.session() as conn:
        state.start_cutover(conn, "fresh")
    assert "fresh" not in _snapshots()  # a new row has no snapshot, not an empty one


# --- mixed mode (phase 4): a bound playlist's Navidrome writes -------------------------------


@pytest.fixture
def mixed(cut, monkeypatch):
    """``cut`` after the cutover: ``pl`` is bound to the Navidrome playlist ``api1``,
    which holds its three tracks, and so does its snapshot.  The library has a fourth
    item no store lists, whose Navidrome song is ``s4``.  Navidrome adds and removes
    rows in ``tracks["api1"]``."""
    env = cut
    env.items.append(_item("Four", env.lib_root / "four.m4a", 4, spotify_ids="S4"))
    env.rels = {"s1": "library/one.m4a", "s2": "library/two.m4a", "s3": "library/three.m4a",
                "s4": "library/four.m4a"}
    env.songs = {"four.m4a": "s4"}  # what song_for finds, by file name

    def rows(*songs):
        return [{**_row(env.rels[song], song), "id": str(at)} for at, song in enumerate(songs, 1)]

    def remove(url, headers, pid, positions):
        env.removed.append(list(positions))
        env.tracks[pid] = rows(*[r["mediaFileId"] for r in env.tracks[pid] if r["id"] not in positions])

    def add(url, headers, pid, songs):
        env.added.append(list(songs))
        env.tracks[pid] = rows(*[r["mediaFileId"] for r in env.tracks[pid]], *songs)
        return len(songs)

    env.rows, env.removed, env.added = rows, [], []
    env.listing[:] = [_api_pls("api1", "pl")]
    env.tracks = {"api1": rows("s1", "s2", "s3")}
    (env.tmp / "playlists" / "pl.m3u").unlink()
    _bind("pl", "api1")
    _seed("pl", [(1, "s1"), (2, "s2"), (3, "s3")])
    env.remove, env.add = mock.Mock(side_effect=remove), mock.Mock(side_effect=add)
    env.song_for = mock.Mock(side_effect=lambda url, headers, path, nd_music, music: env.songs.get(path.name))
    monkeypatch.setattr(navidrome, "remove_tracks", env.remove)
    monkeypatch.setattr(navidrome, "add_tracks", env.add)
    monkeypatch.setattr(navidrome, "song_for", env.song_for)
    return env


def _nightly(*songs):
    """The nightly's store rewrite: ``pl`` lists *songs*, then its local entry."""
    pl = store.Store.from_songs("pl", list(songs))
    pl.entries.append({store.LOCAL: {"id": 3, "path": "x", "title": "Three", "artist": "Artist"}})
    SAVE(pl)


def _songs(env):
    return [r["mediaFileId"] for r in env.tracks["api1"]]


def test_mixed_in_step_writes_nothing_and_reads_once(mixed):
    assert cycle.run(_free, mixed.hold) == "ok"
    mixed.playlist_tracks.assert_called_once_with(URL, HEADERS, "api1")
    mixed.remove.assert_not_called()
    mixed.add.assert_not_called()
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_applied{playlist="pl",kind="navidrome_add"} 0' in plans
    assert 'music_playlist_sync_applied{playlist="pl",kind="navidrome_remove"} 0' in plans
    assert 'music_playlist_sync_would_trip{playlist="pl",rule="navidrome_writes"} 0' in plans
    assert 'music_playlist_sync_cutover_stuck{playlist="pl"} 0' in plans
    assert not any('applied{playlist="other"' in line for line in plans)


def test_mixed_brings_a_store_change_to_the_bound_playlist(mixed, caplog):
    """The nightly dropped Two and listed Four: its row goes by position, Four is
    appended as Navidrome's song at its path, and the snapshot follows."""
    _nightly(_song("One", "S1"), _song("Four", "S4"))
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free, mixed.hold) == "ok"
    assert mixed.removed == [["2"]] and mixed.added == [["s4"]]
    assert _songs(mixed) == ["s1", "s3", "s4"]
    path = mixed.song_for.call_args.args[2]
    assert path == mixed.lib_root / "four.m4a" and mixed.song_for.call_args.args[4] == mixed.lib_root.parent
    assert _snapshots() == {"pl": [(1, "s1"), (3, "s3"), (4, "s4")]}
    assert "[SYNC] pl: Navidrome playlist written: added 1, removed 1" in caplog.text
    assert "[SYNC]   pl added: 4 Artist — Four" in caplog.text
    assert "[SYNC]   pl removed: 2 Artist — Two" in caplog.text
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_applied{playlist="pl",kind="navidrome_add"} 1' in plans
    assert 'music_playlist_sync_applied{playlist="pl",kind="navidrome_remove"} 1' in plans

    # The next cycle finds it in step.
    assert cycle.run(_free, mixed.hold) == "ok"
    assert mixed.removed == [["2"]] and mixed.added == [["s4"]]
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="navidrome_add"} 0' in plans
    assert 'music_playlist_sync_applied{playlist="pl",kind="navidrome_add"} 0' in plans
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 0' in plans


def test_mixed_an_item_navidrome_hasnt_scanned_waits_and_is_no_delete_meanwhile(mixed, caplog):
    _nightly(_song("One", "S1"), _song("Two", "S2"), _song("Four", "S4"))
    mixed.songs.clear()
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free, mixed.hold) == "ok"
        assert cycle.run(_free, mixed.hold) == "ok"
    mixed.add.assert_not_called()
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}  # Four stays out until it is there
    assert "[SYNC] pl: 1 item(s) wait for Navidrome to scan their file before they are added" in caplog.text
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="navidrome_add"} 1' in plans
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 0' in plans

    mixed.songs["four.m4a"] = "s4"
    assert cycle.run(_free, mixed.hold) == "ok"
    assert mixed.added == [["s4"]] and _snapshots()["pl"][-1] == (4, "s4")


def test_mixed_a_track_deleted_in_navidrome_stays_pending_and_is_not_added_back(mixed):
    mixed.tracks["api1"] = mixed.rows("s1", "s3")
    for _ in range(2):
        assert cycle.run(_free, mixed.hold) == "ok"
        plans = _series(mixed.pushed["music_playlist_sync_ok"])
        assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 1' in plans
        assert 'music_playlist_sync_pending{playlist="pl",kind="spotify_remove"} 1' in plans
    mixed.add.assert_not_called()
    mixed.remove.assert_not_called()
    assert _songs(mixed) == ["s1", "s3"]
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


def test_mixed_a_track_added_in_navidrome_stays_pending_and_is_not_removed(mixed):
    mixed.tracks["api1"] = mixed.rows("s1", "s4", "s2", "s3")
    for _ in range(2):
        assert cycle.run(_free, mixed.hold) == "ok"
        plans = _series(mixed.pushed["music_playlist_sync_ok"])
        assert 'music_playlist_sync_pending{playlist="pl",kind="promotion"} 1' in plans
    mixed.add.assert_not_called()
    mixed.remove.assert_not_called()
    assert _songs(mixed) == ["s1", "s4", "s2", "s3"]
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


def test_mixed_applies_a_store_change_beside_a_pending_navidrome_edit(mixed):
    """Two deleted in Navidrome while the nightly listed Four: Four is added, the
    delete stays pending, and Two is not added back."""
    mixed.tracks["api1"] = mixed.rows("s1", "s3")
    _nightly(_song("One", "S1"), _song("Two", "S2"), _song("Four", "S4"))
    assert cycle.run(_free, mixed.hold) == "ok"
    assert mixed.added == [["s4"]] and _songs(mixed) == ["s1", "s3", "s4"]
    mixed.remove.assert_not_called()
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3"), (4, "s4")]}
    assert cycle.run(_free, mixed.hold) == "ok"
    assert mixed.added == [["s4"]]
    assert 'music_playlist_sync_pending{playlist="pl",kind="local_delete"} 1' in _series(
        mixed.pushed["music_playlist_sync_ok"])


def test_mixed_a_playlist_that_changed_since_the_read_is_skipped(mixed, caplog):
    """An edit lands between the cycle's read and its writes: the positions are
    stale, so nothing is written and the next cycle plans again."""
    _nightly(_song("One", "S1"), _song("Four", "S4"))
    reads = [mixed.rows("s1", "s2", "s3"), mixed.rows("s2", "s1", "s3")]
    mixed.playlist_tracks.side_effect = lambda url, headers, pid: reads.pop(0)
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free, mixed.hold) == "ok"
    mixed.add.assert_not_called()
    mixed.remove.assert_not_called()
    assert "[SYNC] pl: its Navidrome playlist changed during the cycle" in caplog.text
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_skipped{playlist="pl",reason="changed"} 1' in plans
    assert not any('playlist="pl",kind=' in line for line in plans)
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


def test_mixed_a_mass_removal_writes_nothing(mixed, monkeypatch, caplog):
    from music_scan import playlist_sync

    monkeypatch.setattr(playlist_sync, "MAX_WRITES", 0)
    _nightly(_song("One", "S1"), _song("Four", "S4"))
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free, mixed.hold) == "ok"
    mixed.add.assert_not_called()
    mixed.remove.assert_not_called()
    mixed.playlist_tracks.assert_called_once()
    assert "[SYNC] pl: 1 removals are pending, more than 0 (navidrome_writes)" in caplog.text
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_would_trip{playlist="pl",rule="navidrome_writes"} 1' in plans
    assert 'music_playlist_sync_applied{playlist="pl",kind="navidrome_remove"} 0' in plans
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


@pytest.mark.parametrize("broken", ["remove", "add", "short"])
def test_mixed_a_failed_write_is_left_to_the_next_cycle(mixed, caplog, broken):
    _nightly(_song("One", "S1"), _song("Four", "S4"))
    if broken == "short":
        mixed.add.side_effect = lambda *a: 0
    else:
        getattr(mixed, broken).side_effect = RuntimeError("Navidrome said no")
    with caplog.at_level(logging.INFO, logger="music_scan.playlist_sync_cycle"):
        assert cycle.run(_free, mixed.hold) == "ok"
    assert "[SYNC] pl: writing its Navidrome playlist failed" in caplog.text
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_skipped{playlist="pl",reason="failed"} 1' in plans
    assert not any("music_playlist_sync_applied" in line for line in plans)


def test_under_dry_run_a_bound_playlist_is_only_reported(mixed, monkeypatch):
    monkeypatch.setenv(cycle.MODE_ENV, "dry-run")
    _nightly(_song("One", "S1"), _song("Four", "S4"))
    assert cycle.run(_free, mixed.hold) == "ok"
    mixed.add.assert_not_called()
    mixed.remove.assert_not_called()
    plans = _series(mixed.pushed["music_playlist_sync_ok"])
    assert 'music_playlist_sync_pending{playlist="pl",kind="navidrome_add"} 1' in plans
    assert not any("music_playlist_sync_applied" in line for line in plans)
    assert _snapshots() == {"pl": [(1, "s1"), (2, "s2"), (3, "s3")]}


@pytest.mark.parametrize("age, stuck", [("59 minutes", 0), ("61 minutes", 1)])
def test_a_cutover_that_stays_cutting_for_an_hour_is_stuck(env, age, stuck):
    _bind("pl", None, "cutting")
    with state.session() as conn:
        conn.execute("UPDATE playlist_sync SET cut_at = now() - %s::interval WHERE playlist = 'pl'", (age,))
    assert cycle.run(_free) == "ok"
    assert f'music_playlist_sync_cutover_stuck{{playlist="pl"}} {stuck}' in _series(
        env.pushed["music_playlist_sync_ok"])
