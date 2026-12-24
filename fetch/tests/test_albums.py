"""Tests for music_fetch.albums — playlist reduction, budget and the tick's state transitions."""

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import music_fetch.albums as albums
from music_fetch import blocklist
from music_fetch import state as statedb
from music_fetch import store
from music_fetch.albums import Settings, State, reduce_to_albums, refresh_playlists, tick, top_up
from music_fetch.usenet import Release

MB = 1_000_000
NOW = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_push():
    with patch.object(albums, "_push"):
        yield


@pytest.fixture(autouse=True)
def _no_overrides(tmp_path: Path):
    with patch.object(albums, "OVERRIDES_FILE", tmp_path / "album-overrides.conf"):
        yield


def seed(state: State) -> None:
    """Write *state* to the music database as the album store."""
    state.save()


def song(name: str, album_id: str, album: str = "Album", artist: str = "Artist", url: str | None = None) -> dict:
    return {
        "name": name,
        "artists": [artist],
        "album_id": album_id,
        "album_name": album,
        "album_artist": artist,
        "tracks_count": 2,
        "year": 2020,
        "url": url or f"https://open.spotify.com/track/{album_id}-{name}",
    }


class FakeSpotify:
    def __init__(self, snapshot: str, songs: list[dict], artists: dict[str, list[str]] | None = None) -> None:
        self.snapshot = snapshot
        self._songs = songs
        self.song_reads = 0
        self.artists = artists or {}
        self.artist_reads: list[str] = []

    def snapshot_id(self, url: str) -> str:
        return self.snapshot

    def songs(self, url: str) -> list[dict]:
        self.song_reads += 1
        return self._songs

    def album_songs(self, album_id: str) -> list[dict]:
        return []

    def album_artists(self, album_id: str) -> list[str]:
        self.artist_reads.append(album_id)
        return self.artists.get(album_id, ["Artist"])


def release(guid: str = "r1", title: str = "Artist-Album-WEB-FLAC-2020") -> Release:
    return Release(guid=guid, title=title, size=60 * MB, indexer_id=1,
                   download_url=f"http://prowlarr/1/download?id={guid}", categories=[3040])


def fakes(releases: list[Release] | None = None):
    prowlarr = MagicMock()
    prowlarr.search.return_value = [release()] if releases is None else releases
    prowlarr.blocked.return_value = []
    prowlarr.nzb_location.return_value = "https://indexer/getnzb?id=1"
    sab = MagicMock()
    sab.add_url.return_value = "SABnzbd_nzo_1"
    return prowlarr, sab


def wanted_state(n: int = 1) -> State:
    state = State()
    for i in range(n):
        state.albums[f"a{i}"] = {
            "status": albums.WANTED, "blocklist": [], "name": "Album", "artist": "Artist",
            "tracks_count": 2, "playlists": {"later": [["One", "Artist"], ["Two", "Artist"]]},
            "spotify_album_ids": [f"a{i}"],
        }
    return state


def never_have(playlist, tracks) -> bool:
    return False


# ---------------------------------------------------------------------------
# reduce_to_albums / refresh_playlists
# ---------------------------------------------------------------------------


def test_reduce_to_albums_groups_in_playlist_order() -> None:
    result = reduce_to_albums([song("One", "B"), song("X", "A", album="Other"), song("Two", "B")])
    assert list(result) == ["B", "A"]
    assert [t[:2] for t in result["B"]["tracks"]] == [["One", "Artist"], ["Two", "Artist"]]


def test_reduce_to_albums_keeps_track_identity() -> None:
    """song_id, isrc and disc/track let the completion tag usenet items (#176)."""
    s = song("One", "B") | {"song_id": "sid1", "isrc": "GBUM71029604", "disc_number": 1, "track_number": 3}
    assert reduce_to_albums([s])["B"]["tracks"] == [["One", "Artist", "sid1", "GBUM71029604", 1, 3]]


def test_refresh_skips_unchanged_snapshot(tmp_path: Path) -> None:
    state = State(playlists={"later": {"snapshot_id": "s1"}})
    spotify = FakeSpotify("s1", [song("One", "A")])
    refresh_playlists(state, [("later", "url")], spotify, albums.TickResult())
    assert spotify.song_reads == 0
    assert state.albums == {}


def test_refresh_forgets_a_playlist_that_left_the_conf() -> None:
    """homelab#2478: keep left playlists.conf; added back, it is read again, so its store is rebuilt."""
    state = State(playlists={"later": {"snapshot_id": "s1"}, "keep": {"snapshot_id": "k1"}})
    refresh_playlists(state, [("later", "url")], FakeSpotify("s1", []), albums.TickResult())
    assert state.playlists == {"later": {"snapshot_id": "s1"}}


def test_refresh_writes_the_store_and_logs_albums_that_left(tmp_path: Path, caplog) -> None:
    old = song("Gone", "Z", album="Old Album", url="https://open.spotify.com/track/gone")
    store.save(store.Store.from_songs("later", [old]))
    state = State()
    caplog.set_level("INFO", logger="music_fetch.albums")
    refresh_playlists(state, [("later", "url")], FakeSpotify("s2", [song("One", "A")]), albums.TickResult())

    written = store.load("later")
    assert written.source == store.SPOTIFY
    assert [s["name"] for s in written.songs] == ["One"]
    assert "[GONE] Artist — Old Album: no track left on later" in caplog.text
    assert not list(tmp_path.rglob("*.spotdl"))
    assert state.albums["A"]["status"] == albums.WANTED
    assert state.playlists["later"]["snapshot_id"] == "s2"


def test_refresh_removing_one_of_an_albums_tracks_drops_no_album(caplog) -> None:
    """#268: the album stays on the playlist while any of its tracks is."""
    one, two = song("One", "A"), song("Two", "A")
    state = State()
    refresh_playlists(state, [("later", "url")], FakeSpotify("s1", [one, two]), albums.TickResult())
    caplog.set_level("INFO", logger="music_fetch.albums")
    refresh_playlists(state, [("later", "url")], FakeSpotify("s2", [two]), albums.TickResult())
    assert "[GONE]" not in caplog.text
    assert "later" in state.albums["A"]["playlists"]
    assert store.load("later").songs == [two]


def test_refresh_removing_an_albums_last_track_drops_the_album(caplog) -> None:
    """#268: the album leaves the playlist once none of its tracks remain."""
    one, two, other = song("One", "A"), song("Two", "A"), song("X", "B", album="Other")
    state = State()
    refresh_playlists(state, [("later", "url")], FakeSpotify("s1", [one, two, other]), albums.TickResult())
    refresh_playlists(state, [("later", "url")], FakeSpotify("s2", [two, other]), albums.TickResult())
    caplog.set_level("INFO", logger="music_fetch.albums")
    refresh_playlists(state, [("later", "url")], FakeSpotify("s3", [other]), albums.TickResult())
    gone = [r.getMessage() for r in caplog.records if "[GONE]" in r.getMessage()]
    assert gone == ["    [GONE] Artist — Album: no track left on later"]
    assert "A" not in state.albums and "B" in state.albums
    assert store.load("later").songs == [other]


def test_refresh_keeps_the_stores_local_entries() -> None:
    local = {"local": {"id": 7, "path": "/library/local.m4a", "title": "Local", "artist": "Artist"}}
    store.save(store.Store("later", [{"song": song("Old", "Z")}, local]))
    refresh_playlists(State(), [("later", "url")], FakeSpotify("s1", [song("One", "A")]), albums.TickResult())
    assert store.load("later").entries == [{"song": song("One", "A")}, local]


def test_refresh_store_failure_fails_before_the_snapshot_is_recorded(monkeypatch) -> None:
    """A store that can't be written fails the tick; the next one re-reads the playlist."""
    def broken(playlist):
        raise OSError("disk full")

    monkeypatch.setattr(store, "save", broken)
    state = State()
    with pytest.raises(OSError):
        refresh_playlists(state, [("later", "url")], FakeSpotify("s1", [song("One", "A")]), albums.TickResult())
    assert "snapshot_id" not in state.playlists.get("later", {})
    assert state.albums == {}


def test_refresh_one_new_track_makes_its_whole_album_wanted(tmp_path: Path) -> None:
    """#268: one song on Spotify brings in the album; have() judges the whole album."""
    state = State()
    refresh_playlists(state, [("later", "url")], FakeSpotify("s1", [song("One", "A")]), albums.TickResult())
    record = state.albums["A"]
    assert record["status"] == albums.WANTED and record["tracks_count"] == 2
    asked = []
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, rec: asked.append((key, rec["name"])) or False,
           albums.TickResult(), now=lambda: NOW)
    assert asked == [("A", "Album")] and record["status"] == albums.GRABBED


def test_refresh_drops_wanted_albums_no_longer_in_playlist(tmp_path: Path) -> None:
    state = State()
    refresh_playlists(state, [("later", "url")], FakeSpotify("s1", [song("One", "A"), song("X", "B")]), albums.TickResult())
    state.albums["B"]["status"] = albums.GRABBED
    refresh_playlists(state, [("later", "url")], FakeSpotify("s2", []), albums.TickResult())
    assert "A" not in state.albums
    # In flight: kept so the import trigger still finds it.
    assert state.albums["B"]["status"] == albums.GRABBED


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------


def test_budget_counts_rolling_24h() -> None:
    state = State()
    state.record("grab", NOW - timedelta(hours=25))
    state.record("grab", NOW - timedelta(hours=1))
    assert state.used("grab", NOW) == 1
    state.record("hit", NOW)
    # record() prunes entries older than the window.
    assert len(state.indexer) == 2


def test_settings_reject_unknown_mode(monkeypatch) -> None:
    monkeypatch.setenv("ALBUM_MODE", "yes")
    assert Settings.from_env().mode == "off"


# ---------------------------------------------------------------------------
# top_up
# ---------------------------------------------------------------------------


def test_dry_run_picks_without_grabbing() -> None:
    state = wanted_state()
    prowlarr, sab = fakes()
    result = albums.TickResult()
    top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, result, now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.DRY_RUN
    assert state.albums["a0"]["candidate"]["guid"] == "r1"
    assert "download_url" not in state.albums["a0"]["candidate"]  # it carries Prowlarr's API key (#343)
    prowlarr.nzb_location.assert_not_called()
    sab.add_url.assert_not_called()
    assert state.used("hit", NOW) == 1 and state.used("grab", NOW) == 0


def test_dry_run_is_capped_per_tick() -> None:
    state = wanted_state(5)
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="dry-run", dry_run_per_tick=2), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 2


def test_on_grabs_up_to_max_in_flight() -> None:
    state = wanted_state(5)
    state.albums["a0"]["status"] = albums.GRABBED
    prowlarr, sab = fakes()
    # Each album its own release, by title too: one another album has in flight waits (#243, homelab#2757).
    prowlarr.search.side_effect = [[release(f"r{i}", f"Artist-Album-WEB-FLAC-2020-GRP{i}")] for i in range(1, 5)]
    result = albums.TickResult()
    top_up(state, Settings(mode="on", max_in_flight=3), prowlarr, sab, never_have, result, now=lambda: NOW)
    assert result.grabbed == 2
    assert state.in_flight() == 3
    assert state.albums["a1"]["nzo_id"] == "SABnzbd_nzo_1"
    sab.add_url.assert_called_with("https://indexer/getnzb?id=1", "Artist-Album-WEB-FLAC-2020-GRP2")


def test_on_re_searches_dry_run_picks() -> None:
    state = wanted_state()
    state.albums["a0"]["status"] = albums.DRY_RUN
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.GRABBED


def test_grab_budget_stops_grabbing() -> None:
    state = wanted_state(2)
    for _ in range(18):
        state.record("grab", NOW - timedelta(hours=1))
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_not_called()


def test_hit_budget_stops_searching() -> None:
    state = wanted_state(2)
    for _ in range(90):
        state.record("hit", NOW - timedelta(hours=1))
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_not_called()


def test_album_already_in_library_is_not_searched() -> None:
    state = wanted_state()
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda pl, tracks: True, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.HAVE
    prowlarr.search.assert_not_called()


def test_no_match_is_missing_until_retry() -> None:
    state = wanted_state()
    prowlarr, sab = fakes(releases=[])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.MISSING

    # Each search is the query, then the artist alone (#197).
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW + timedelta(days=1))
    assert prowlarr.search.call_count == 2
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW + timedelta(days=8))
    assert prowlarr.search.call_count == 4


def test_failed_redirect_blocklists_the_release() -> None:
    state = wanted_state()
    prowlarr, sab = fakes()
    prowlarr.nzb_location.side_effect = RuntimeError("404")
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["blocklist"] == ["r1"]
    assert state.albums["a0"]["status"] == albums.WANTED


def test_sabnzbd_failure_does_not_blocklist() -> None:
    state = wanted_state(2)
    prowlarr, sab = fakes()
    sab.add_url.side_effect = RuntimeError("down")
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["blocklist"] == []
    assert state.albums["a0"]["status"] == albums.WANTED
    # Stops at the first SABnzbd failure instead of spending grabs on the rest.
    assert prowlarr.search.call_count == 1


def test_search_error_stops_the_tick() -> None:
    state = wanted_state(2)
    prowlarr, sab = fakes()
    prowlarr.search.side_effect = RuntimeError("timeout")
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 1
    assert state.albums["a0"]["status"] == albums.WANTED


BACKOFF = [{"indexerId": 1, "disabledTill": "2026-10-04T12:15:00Z", "mostRecentFailure": "2026-10-04T11:55:00Z"}]


def test_indexer_in_backoff_stops_the_tick_before_any_search(caplog) -> None:
    state = wanted_state(3)
    prowlarr, sab = fakes(releases=[])
    prowlarr.blocked.return_value = BACKOFF
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_not_called()
    assert state.used("hit", NOW) == 0
    assert all(r["status"] == albums.WANTED and "searched_at" not in r for r in state.albums.values())
    assert caplog.text.count("[ERR]") == 1 and "indexer in Prowlarr backoff: 1 until 2026-10-04T12:15:00Z" in caplog.text


def test_empty_result_from_an_indexer_in_backoff_is_not_a_miss(caplog) -> None:
    """2026-10-10 (#263): the indexer goes into backoff mid-tick and Prowlarr
    answers 200 [] — no [MISS], no status change, no artist-only retry."""
    state = wanted_state(3)
    prowlarr, sab = fakes(releases=[])
    prowlarr.blocked.side_effect = [[], BACKOFF]
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 1 and state.used("hit", NOW) == 1
    assert all(r["status"] == albums.WANTED for r in state.albums.values())
    assert "[MISS]" not in caplog.text and caplog.text.count("[ERR]") == 1


def test_indexer_status_is_checked_once_while_searches_find_releases() -> None:
    state = wanted_state(3)
    prowlarr, sab = fakes()
    prowlarr.search.side_effect = [[release(f"r{i}", f"Artist-Album-WEB-FLAC-2020-GRP{i}")] for i in range(3)]
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.blocked.call_count == 1 and sab.add_url.call_count == 3


def test_indexer_status_failure_stops_the_tick() -> None:
    state = wanted_state(2)
    prowlarr, sab = fakes()
    prowlarr.blocked.side_effect = RuntimeError("connection refused")
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_not_called()
    assert state.albums["a0"]["status"] == albums.WANTED


def test_empty_results_in_a_row_stop_the_tick(caplog) -> None:
    state = wanted_state(5)
    prowlarr, sab = fakes(releases=[])
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert [r["status"] for r in state.albums.values()] == [albums.MISSING] * 2 + [albums.WANTED] * 3
    assert "3 albums in a row with 0 results" in caplog.text


def test_results_reset_the_empty_run() -> None:
    state = wanted_state(5)
    prowlarr, sab = fakes()
    nothing, other = [], [release(title="Other-Thing-WEB-FLAC-2020")]
    # Two queries per empty album (the artist-only retry), one when anything comes back.
    prowlarr.search.side_effect = [nothing, nothing, nothing, nothing, other, nothing, nothing, nothing, nothing]
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert all(r["status"] == albums.MISSING for r in state.albums.values())


# ---------------------------------------------------------------------------
# tick
# ---------------------------------------------------------------------------


def test_tick_off_touches_nothing() -> None:
    spotify = FakeSpotify("s1", [song("One", "A")])
    prowlarr, sab = fakes()
    tick([("albums", "url")], spotify, prowlarr, sab, never_have, Settings(mode="off"))
    assert State.load().albums == {} and State.load().playlists == {}
    assert spotify.song_reads == 0


def test_tick_persists_state() -> None:
    prowlarr, sab = fakes()
    tick([("albums", "url")], FakeSpotify("s1", [song("One", "A"), song("Two", "A")]), prowlarr, sab,
         never_have, Settings(mode="dry-run"))
    saved = State.load()
    assert saved.albums["A"]["status"] == albums.DRY_RUN
    assert saved.playlists["albums"]["snapshot_id"] == "s1"


def test_tick_fails_on_a_spotify_rate_limit() -> None:
    """A long 429 fails the tick (MusicAlbumTickFailing) instead of sleeping (#195)."""
    from music_fetch.spotify_limit import SpotifyRateLimited

    spotify = FakeSpotify("s1", [])
    spotify.snapshot_id = MagicMock(side_effect=SpotifyRateLimited(NOW, 62939))
    prowlarr, sab = fakes()
    with patch.object(albums, "push_metrics") as push, pytest.raises(SpotifyRateLimited):
        tick([("albums", "url")], spotify, prowlarr, sab, never_have, Settings(mode="dry-run"))
    push.assert_called_once()
    assert push.call_args.args[1] is False
    prowlarr.search.assert_not_called()


def test_dry_run_stops_at_total_sample_limit() -> None:
    state = wanted_state(10)
    prowlarr, sab = fakes()
    settings = Settings(mode="dry-run", dry_run_per_tick=3, dry_run_limit=4)
    for _ in range(3):
        top_up(state, settings, prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 4
    assert sum(1 for a in state.albums.values() if a.get("dry_run")) == 4


# ---------------------------------------------------------------------------
# complete / lost_completions
# ---------------------------------------------------------------------------


@pytest.fixture
def roots(tmp_path: Path):
    complete_root, inbox, quarantine = tmp_path / "complete", tmp_path / "inbox", tmp_path / "quarantine"
    job = complete_root / "album" / "Artist-Album-FLAC"
    job.mkdir(parents=True)
    (job / "01.flac").write_bytes(b"x")
    return complete_root, inbox, quarantine


def grabbed_state(playlists=None) -> State:
    state = wanted_state()
    record = state.albums["a0"]
    record.update({
        "status": albums.GRABBED, "nzo_id": "nzo1", "grabbed_at": albums._iso(NOW),
        "candidate": {"guid": "r1"},
    })
    if playlists:
        record["playlists"] = playlists
    return state


def _claim_all(playlist, since, key, guid, job):
    return [albums.Claimed("One", 200.0), albums.Claimed("Two", 200.0)]


def _no_retire(key, record, keep, drop):
    return 0


def run_complete(state, completion, roots, have_result=True, imported=None, tagged=None, titles=None,
                 identity=None, retired=None, claimed=None, rest=None, as_is=0, lengths=None, placed=None):
    """*titles* are the titles of the release's items beets imported (default:
    the album's, or none when *have_result* is False), *lengths* their lengths
    (default: 200 s each); *identity* is the release's MusicBrainz match;
    *retired* collects ``(keep, drop)`` calls."""
    complete_root, inbox, quarantine = roots
    seen = imported if imported is not None else []
    added = []
    tagged = tagged if tagged is not None else []
    retired = retired if retired is not None else []
    claimed = claimed if claimed is not None else []
    if titles is None:
        titles = [t[0] for t in albums.album_tracks(next(iter(state.albums.values())))] if have_result else []

    def import_inbox(folder):
        # What beets is handed: the folder, not the inbox around it (homelab#2751).
        seen.extend(p.relative_to(inbox).as_posix() for p in folder.rglob("*.flac"))

    def claim(playlist, since, key, guid, job):
        claimed.append((playlist, key, guid))
        return [albums.Claimed(t, n) for t, n in zip(titles, lengths or [200.0] * len(titles))]

    status = albums.complete(
        state, completion, import_inbox, claim,
        add_source=lambda have_src, new_src, tracks: added.append((have_src, new_src)),
        tag_ids=lambda pl, tracks, since, count, key: tagged.append((pl, count)),
        retire=lambda key, record, keep, drop: retired.append((keep, drop)) or 0,
        identify=(lambda folder: identity),
        place=None if placed is None else (lambda pl, key, since, release: placed.append((pl, key, release, len(tagged)))),
        import_rest=(lambda pl, job: (rest if rest is not None else []).append((pl, job)) or as_is),
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    return status, seen, added


def test_complete_places_unnumbered_items_on_the_files_release_before_the_ids(roots) -> None:
    """homelab#2680: the release's items at track 0 get their slot from their fingerprint
    on the release the files were matched to, before tag_ids reads the slots."""
    state = grabbed_state()
    key = next(iter(state.albums))
    placed, tagged = [], []
    identity = {"mb_albumid": "132908e4-1391-4dd0-bdef-824f9d3375ec", "album": "Album", "tracks": 1, "files": 1,
                "missing": 0, "unmatched": 0}
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                identity=identity, placed=placed, tagged=tagged)
    assert status == albums.IMPORTED
    assert placed == [("later", key, "132908e4-1391-4dd0-bdef-824f9d3375ec", 0)] and tagged


def test_complete_imports_from_the_playlist_inbox(roots) -> None:
    state = grabbed_state()
    status, seen, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots)
    assert status == albums.IMPORTED
    assert seen == ["later/Artist-Album-FLAC/01.flac"]
    complete_root, inbox, _ = roots
    # Moved out of SABnzbd's dir, and leftovers cleaned from the inbox.
    assert not (complete_root / "album" / "Artist-Album-FLAC").exists()
    assert not (inbox / "later" / "Artist-Album-FLAC").exists()


def test_complete_imports_only_its_own_release_folder(roots) -> None:
    """homelab#2751: the import is handed the release's inbox folder, so whatever
    else the inbox holds (another job, a spotdl batch) is left for the scan."""
    complete_root, inbox, _ = roots
    other = inbox / "later" / "Other-Album-MP3" / "01.mp3"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"x")
    folders = []
    state = grabbed_state()
    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), folders.append,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
        complete_root=complete_root, inbox_root=inbox, quarantine_root=roots[2],
    )
    assert status == albums.IMPORTED
    assert folders == [inbox / "later" / "Artist-Album-FLAC"]
    assert other.exists()


def test_complete_tags_the_other_playlists(roots) -> None:
    tracks = [["One", "Artist"]]
    state = grabbed_state(playlists={"later": tracks, "keep": tracks})
    _, _, added = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots)
    assert added == [("later", "keep")]


def test_complete_blocklists_when_beets_did_not_import_everything(roots) -> None:
    state = grabbed_state()
    _, _, quarantine = roots
    (quarantine / "later" / "Artist-Album-FLAC").mkdir(parents=True)
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, have_result=False)
    record = state.albums["a0"]
    assert status == albums.WANTED
    assert record["blocklist"] == ["r1"] and record["attempts"] == 1
    assert not (quarantine / "later" / "Artist-Album-FLAC").exists()


def test_complete_blocklists_a_failed_download_without_importing(roots) -> None:
    state = grabbed_state()
    status, seen, _ = run_complete(state, albums.Completion("nzo1", False, "album/Artist-Album-FLAC", "Repair failed"), roots)
    assert status == albums.WANTED and seen == []
    assert state.albums["a0"]["blocklist"] == ["r1"]
    complete_root, _, _ = roots
    assert not (complete_root / "album" / "Artist-Album-FLAC").exists()


def test_complete_gives_up_after_max_attempts_and_falls_back_to_spotdl(roots) -> None:
    """A failed album's tracks go to spotdl (#205)."""
    state = grabbed_state(playlists={"later": [["One", "Artist", "s1"], ["Two", "Artist", "s2"]]})
    state.albums["a0"]["attempts"] = albums.MAX_ATTEMPTS - 1
    status, _, _ = run_complete(state, albums.Completion("nzo1", False, "album/Artist-Album-FLAC"), roots,
                                have_result=False)
    record = state.albums["a0"]
    assert status == albums.FAILED and record["attempts"] == albums.MAX_ATTEMPTS
    # The next tick hands it to spotdl whole.
    albums.fallbacks(state, lambda pl, tracks: tracks)
    assert record["status"] == albums.FALLBACK and record["fallback_from"] == albums.FAILED
    assert record["fallback_tracks"] == {"later": ["s1", "s2"]}


def test_complete_ignores_jobs_it_did_not_grab(roots) -> None:
    state = grabbed_state()
    status, seen, _ = run_complete(state, albums.Completion("someone-else", True, "album/Artist-Album-FLAC"), roots)
    assert status is None and seen == []
    assert state.albums["a0"]["status"] == albums.GRABBED


def test_complete_rejects_a_path_outside_the_complete_dir(roots) -> None:
    state = grabbed_state()
    status, seen, _ = run_complete(state, albums.Completion("nzo1", True, "../../etc"), roots)
    assert status == albums.WANTED and seen == []



def test_complete_import_crash_keeps_the_release_for_a_retry(roots) -> None:
    """An exception in the import moves the job back and leaves the record grabbed (#261)."""
    complete_root, inbox, quarantine = roots
    state = grabbed_state()
    folders = []

    def crash(folder):
        folders.append(folder)
        raise ValueError("No closing quotation")

    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), crash,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    record = state.albums["a0"]
    assert status == albums.GRABBED and record["status"] == albums.GRABBED
    assert record["blocklist"] == [] and record.get("attempts", 0) == 0
    assert (complete_root / "album" / "Artist-Album-FLAC" / "01.flac").exists()
    assert not (inbox / "later" / "Artist-Album-FLAC").exists()
    first_start = record["import_started"]

    # The next tick's recovery imports it, counting items from the first try.
    since = []
    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), folders.append,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire,
        tag_ids=lambda pl, tracks, start, count, key: since.append(start),
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    assert status == albums.IMPORTED
    assert since == [first_start] and "import_started" not in record
    # The same inbox folder (homelab#2665): the items a crashed beet import stored still name
    # its files, and beets replaces an item at an imported file's path.
    assert folders == [inbox / "later" / "Artist-Album-FLAC"] * 2


def test_complete_missing_job_dir_grabs_again_without_an_attempt(roots, caplog) -> None:
    """A completed job whose dir is gone isn't the release's fault (#261)."""
    state = grabbed_state()
    state.albums["a0"]["attempts"] = albums.MAX_ATTEMPTS - 1
    with caplog.at_level("WARNING", logger="music_fetch.albums"):
        status, seen, _ = run_complete(state, albums.Completion("nzo1", True, "album/Gone"), roots)
    record = state.albums["a0"]
    assert status == albums.WANTED and seen == []
    assert record["blocklist"] == [] and record["attempts"] == albums.MAX_ATTEMPTS - 1
    assert "nzo_id" not in record
    assert "[LOST]" in caplog.text
    assert record["lost"] is True


def test_lost_record_is_searched_ahead_of_the_queue(roots) -> None:
    """A [LOST] record doesn't wait behind the whole wanted queue (#344)."""
    state = wanted_state(3)
    state.albums["a2"].update(status=albums.GRABBED, nzo_id="nzo1", grabbed_at=albums._iso(NOW),
                              candidate={"guid": "r1"})
    run_complete(state, albums.Completion("nzo1", True, "album/Gone"), roots)
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on", max_in_flight=1), prowlarr, sab, never_have, albums.TickResult(),
           now=lambda: NOW)
    assert [k for k, r in state.albums.items() if r["status"] == albums.GRABBED] == ["a2"]
    assert "lost" not in state.albums["a2"]
    # Its place in the queue is the old one: only the search order put it first.
    assert list(state.albums) == ["a0", "a1", "a2"]


class Killed(BaseException):
    """The pod replaced mid-import: nothing in complete() catches it."""


def test_restart_mid_import_resumes_it_instead_of_a_loose_scan(roots) -> None:
    """A lost import followed by a scan (#344): the files a restart left in the
    inbox go back to the complete dir, so a scan finds nothing to import loose,
    and the recovery imports the rest as the release, claiming from the first
    try's start and judged on the first try's MusicBrainz match."""
    complete_root, inbox, quarantine = roots
    (complete_root / "album" / "Artist-Album-FLAC" / "02.flac").write_bytes(b"x")
    state = grabbed_state()
    record = state.albums["a0"]
    whole = {"missing": 0, "album": "Album", "mb_albumid": "mb1"}

    def killed_after_one(folder):
        (inbox / "later" / "Artist-Album-FLAC" / "01.flac").unlink()  # beets imported it
        raise Killed

    with pytest.raises(Killed):
        albums.complete(
            state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), killed_after_one,
            claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
            identify=lambda folder: whole,
            complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
        )
    assert (inbox / "later" / "Artist-Album-FLAC" / "02.flac").exists()
    first_start = record["import_started"]

    # Service start: the leftovers go back before anything scans the inbox.
    assert albums.park_interrupted(state, complete_root, inbox) == 1
    assert record["status"] == albums.GRABBED
    assert (complete_root / "album" / "Artist-Album-FLAC" / "02.flac").exists()
    # The scan: nothing left in the usenet inbox to import loose.
    assert not list(inbox.rglob("*.flac"))
    assert albums.park_interrupted(state, complete_root, inbox) == 0

    # The lost-trigger recovery: the rest is imported as the release.
    since, identified = [], []
    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), lambda folder: None,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire,
        tag_ids=lambda pl, tracks, start, count, key: since.append(start),
        identify=lambda folder: identified.append(folder) or {"missing": 1, "album": "Album", "mb_albumid": "mb1"},
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    assert status == albums.IMPORTED and since == [first_start]
    assert identified == [] and record["release_files"] == whole
    assert not any(f in record for f in albums.IMPORT_FIELDS)


@pytest.mark.parametrize("saved", [True, False])
def test_restart_mid_import_resumes_from_the_saved_record(roots, caplog, saved) -> None:
    """homelab#2603: the pod killed between the move into the inbox and the end
    of the import, so the import flow's own save never runs.  The next start
    reads the record from the database: saved right after the move, it names
    the job, so park_interrupted moves it back and the lost-trigger recovery
    imports the rest as the release.  Unsaved (before the fix), the record has
    no import_path: nothing is moved back and the recovery logs [LOST]."""
    complete_root, inbox, quarantine = roots
    (complete_root / "album" / "Artist-Album-FLAC" / "02.flac").write_bytes(b"x")
    seeded = grabbed_state()
    seeded.albums["a0"]["grabbed_at"] = albums._iso(NOW - timedelta(hours=2))
    seed(seeded)
    state = State.load()  # as album_import_flow loads it
    whole = {"missing": 0, "album": "Album", "mb_albumid": "mb1"}

    def killed_after_one(folder):
        (inbox / "later" / "Artist-Album-FLAC" / "01.flac").unlink()  # beets imported it
        raise Killed

    with pytest.raises(Killed):
        albums.complete(
            state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), killed_after_one,
            claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
            identify=lambda folder: whole, save=state.save if saved else None,
            complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
        )
    first_start = state.find("a0")[1]["import_started"]

    # The next start: the pod is new, the record is the database's.
    state = State.load()
    record = state.find("a0")[1]
    sab = MagicMock()
    sab.finished.return_value = {"nzo1": {"ok": True, "fail_message": "",
                                          "storage": "/downloads/complete/album/Artist-Album-FLAC"}}
    since, identified = [], []

    def recover():
        [completion] = albums.lost_completions(state, sab, now=NOW)
        return albums.complete(
            state, completion, lambda folder: None,
            claim=_claim_all, add_source=lambda *a: None, retire=_no_retire,
            tag_ids=lambda pl, tracks, start, count, key: since.append(start),
            identify=lambda folder: identified.append(folder) or {"missing": 1},
            save=state.save, complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
        )

    if not saved:
        assert "import_path" not in record
        assert albums.park_interrupted(state, complete_root, inbox) == 0
        with caplog.at_level("WARNING", logger="music_fetch.albums"):
            assert recover() == albums.WANTED
        assert "[LOST]" in caplog.text and record["lost"] is True
        return

    assert record["import_path"] == "album/Artist-Album-FLAC" and record["import_started"] == first_start
    assert record["import_identity"] == whole
    with caplog.at_level("WARNING", logger="music_fetch.albums"):
        assert albums.park_interrupted(state, complete_root, inbox) == 1
        assert not list(inbox.rglob("*.flac"))
        assert (complete_root / "album" / "Artist-Album-FLAC" / "02.flac").exists()
        assert recover() == albums.IMPORTED
    assert "[RESUME]" in caplog.text and "[LOST]" not in caplog.text
    # Claimed from the first try's start, judged on the first try's files.
    assert since == [first_start] and identified == [] and record["release_files"] == whole
    state.save()
    assert not any(f in State.load().find("a0")[1] for f in albums.IMPORT_FIELDS)


def test_a_failed_mid_import_save_does_not_stop_the_import(roots, caplog) -> None:
    """The save after the move is a best effort (homelab#2603): the database
    down, the import goes on as before and is saved at its end."""
    state = grabbed_state()

    def down():
        raise statedb.Unavailable("the music database is unreachable")

    complete_root, inbox, quarantine = roots
    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), lambda folder: None,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
        identify=lambda folder: {"missing": 0}, save=down,
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    assert status == albums.IMPORTED
    assert "saving the import's start failed" in caplog.text


def _job_files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def complete_seen(state, roots, import_inbox=None, one_format=None, set_apart=None):
    """Run complete() on the roots' job; returns its status and the job's files
    as identify and as the import saw them."""
    complete_root, inbox, quarantine = roots
    identified, imported = [], []

    def identify(folder):
        identified.extend(_job_files(folder))
        return {"missing": 0, "album": "Album", "mb_albumid": "mb1"}

    def default_import(folder):
        imported.extend(_job_files(inbox / "later" / "Artist-Album-FLAC"))

    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), import_inbox or default_import,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
        identify=identify, one_format=one_format, set_apart=set_apart, complete_root=complete_root,
        inbox_root=inbox, quarantine_root=quarantine,
    )
    return status, identified, imported


def test_complete_takes_other_albums_files_out_before_anything_reads_the_job(roots, caplog, recorded) -> None:
    """homelab#4272: the format choice, identify and beets see only the album's files."""
    complete_root, _, _ = roots
    (complete_root / "album" / "Artist-Album-FLAC" / "other.mp3").write_bytes(b"y")
    calls = []

    def set_apart(folder: Path, key: str, record: dict) -> dict:
        calls.append(("apart", _job_files(folder), key, record["name"]))
        (folder / "other.mp3").unlink()
        return {"files": 2, "others": 1, "albums": ["Moby — Play"], "refused": False}

    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, identified, imported = complete_seen(
            grabbed_state(), roots, set_apart=set_apart,
            one_format=lambda folder, key: calls.append(("format", _job_files(folder))))
    assert status == albums.IMPORTED
    assert calls == [("apart", ["01.flac", "other.mp3"], "a0", "Album"), ("format", ["01.flac"])]
    assert identified == imported == ["01.flac"]
    message = ("[OTHERS] Artist — Album: 1 of Artist-Album-FLAC's 2 file(s) are other artists' albums (Moby — Play); "
               "not imported → quarantine/replaced/retired/")
    assert message in caplog.text
    [event] = [e for e in recorded if e[0] == "others_dropped"]
    assert event[1] == message
    assert event[2]["data"] == {"album": "Artist — Album", "key": "a0", "origin": "album", "files": 2, "others": 1,
                                "albums": ["Moby — Play"], "release": "Artist-Album-FLAC"}


def test_complete_refuses_a_job_mostly_of_other_albums_unread(roots, caplog, recorded) -> None:
    """homelab#4272: blocklisted as another album, although every wanted title may be in it;
    neither identify nor beets sees it."""
    pack = {"files": 391, "others": 322, "albums": [f"Artist {n} — Album" for n in range(1, 8)], "refused": True}
    state = grabbed_state()
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, identified, imported = complete_seen(state, roots, set_apart=lambda *a: pack)
    record = state.albums["a0"]
    assert status == record["status"] == albums.WANTED
    assert identified == imported == []
    assert record["blocklist"] == ["r1"] and record["attempts"] == 1
    assert not any(f in record for f in albums.IMPORT_FIELDS)
    reason = "another album: 322 of its 391 file(s) are other artists' albums"
    assert f"[WRONG] Artist — Album: Artist-Album-FLAC is {reason} (Artist 1 — Album; " in caplog.text
    assert "Artist 5 — Album and 2 more)" in caplog.text
    [wrong] = [e for e in recorded if e[0] == "import_wrong"]
    assert {k: wrong[2]["data"][k] for k in ("files", "others", "albums")} == {
        "files": 391, "others": 322, "albums": pack["albums"]}
    [failure] = [e for e in recorded if e[0] == "failure"]
    assert failure[2]["data"]["reason"] == reason
    assert not [e for e in recorded if e[0] == "others_dropped"]


def test_complete_imports_the_job_as_it_is_when_looking_for_other_albums_fails(roots, caplog) -> None:
    def broken(folder: Path, key: str, record: dict) -> dict:
        raise OSError("disk")

    status, _, imported = complete_seen(grabbed_state(), roots, set_apart=broken)
    assert status == albums.IMPORTED and imported == ["01.flac"]
    assert "[OTHERS] Artist — Album: looking for other albums' files in Artist-Album-FLAC failed" in caplog.text


def test_complete_drops_a_byte_identical_copy_before_identify_and_import(roots, caplog) -> None:
    """homelab#2636: a release posting each file loose and in a RAR set; the
    unpack named each colliding file <stem>.1.<ext>.  The copy goes before
    identify (whose completeness check counts files) and before beets."""
    complete_root, _, _ = roots
    job = complete_root / "album" / "Artist-Album-FLAC"
    (job / "01.1.flac").write_bytes(b"x")
    (job / "CD2").mkdir()
    (job / "CD2" / "02-artist-two.mp3").write_bytes(b"two")
    (job / "CD2" / "02-artist-two.1.mp3").write_bytes(b"two")
    state = grabbed_state()
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, identified, imported = complete_seen(state, roots)
    assert status == albums.IMPORTED
    assert identified == imported == ["01.flac", "CD2/02-artist-two.mp3"]
    assert "[DUPFILE] Artist — Album: 01.1.flac is a byte-identical copy of 01.flac; skipped" in caplog.text
    assert "CD2/02-artist-two.1.mp3 is a byte-identical copy of 02-artist-two.mp3" in caplog.text


def test_complete_keeps_one_format_before_identify_and_import(roots, caplog, recorded) -> None:
    """homelab#2671: identify and beets see the job as one format, so the completeness
    check counts each track once.  The byte-identical copies go first: they aren't formats."""
    complete_root, _, _ = roots
    job = complete_root / "album" / "Artist-Album-FLAC"
    (job / "01.1.flac").write_bytes(b"x")
    (job / "01.mp3").write_bytes(b"y")
    calls = []

    def one_format(folder: Path, key: str) -> dict:
        calls.append((_job_files(folder), key))
        (folder / "01.mp3").unlink()
        return {"kept": "FLAC (870 kbps)", "dropped": ["MP3 (320 kbps)"], "tracks": 1}

    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, identified, imported = complete_seen(grabbed_state(), roots, one_format=one_format)
    assert status == albums.IMPORTED
    assert calls == [(["01.flac", "01.mp3"], "a0")]
    assert identified == imported == ["01.flac"]
    message = ("[FORMAT] Artist — Album: Artist-Album-FLAC holds its 1 track(s) as FLAC (870 kbps) and MP3 (320 kbps); "
               "keeping FLAC (870 kbps), the rest → quarantine/replaced/retired/")
    assert message in caplog.text
    [event] = [e for e in recorded if e[0] == "format_dropped"]
    assert event[1] == message
    assert event[2]["source"] == "albums"
    assert event[2]["data"] == {"album": "Artist — Album", "key": "a0", "origin": "album", "kept": "FLAC (870 kbps)",
                                "dropped": ["MP3 (320 kbps)"], "tracks": 1, "release": "Artist-Album-FLAC"}


def test_complete_imports_every_file_when_no_format_goes(roots, recorded) -> None:
    """An uncertain job: one_format leaves it, and no choice is recorded."""
    complete_root, _, _ = roots
    (complete_root / "album" / "Artist-Album-FLAC" / "01.mp3").write_bytes(b"y")
    _, identified, imported = complete_seen(grabbed_state(), roots, one_format=lambda folder, key: None)
    assert identified == imported == ["01.flac", "01.mp3"]
    assert not [e for e in recorded if e[0] == "format_dropped"]


def test_complete_imports_every_file_when_choosing_a_format_fails(roots, caplog, recorded) -> None:
    """The safe failure is both copies: a crash here costs the import nothing."""
    complete_root, _, _ = roots
    (complete_root / "album" / "Artist-Album-FLAC" / "01.mp3").write_bytes(b"y")

    def broken(folder: Path, key: str) -> dict:
        raise OSError("disk")

    status, _, imported = complete_seen(grabbed_state(), roots, one_format=broken)
    assert status == albums.IMPORTED
    assert imported == ["01.flac", "01.mp3"]
    assert "[FORMAT] Artist — Album: choosing a format in Artist-Album-FLAC failed; importing them all" in caplog.text
    assert not [e for e in recorded if e[0] == "format_dropped"]


def test_complete_keeps_a_copy_whose_content_differs(roots, caplog) -> None:
    """A same-named file with other audio may be another disc or version."""
    complete_root, _, _ = roots
    job = complete_root / "album" / "Artist-Album-FLAC"
    (job / "02.mp3").write_bytes(b"take one")
    (job / "02.1.mp3").write_bytes(b"take two")
    (job / "03.mp3").write_bytes(b"short")
    (job / "03.1.mp3").write_bytes(b"longer!")
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        _, identified, imported = complete_seen(grabbed_state(), roots)
    assert identified == imported == ["01.flac", "02.1.mp3", "02.mp3", "03.1.mp3", "03.mp3"]
    assert "[DUPFILE]" not in caplog.text


def test_complete_leaves_unrelated_files_alone(roots) -> None:
    """Only an audio <stem>.<N>.<ext> beside its identical <stem>.<ext> goes."""
    complete_root, _, _ = roots
    job = complete_root / "album" / "Artist-Album-FLAC"
    for name, data in {"cover.jpg": b"img", "cover.1.jpg": b"img",   # not audio
                       "04.1.mp3": b"four",                          # no 04.mp3 beside it
                       "05.mp3": b"five", "05.a.mp3": b"five",       # not a number
                       "06.mp3": b"six", "06.1.flac": b"six"}.items():  # another extension
        (job / name).write_bytes(data)
    _, identified, _ = complete_seen(grabbed_state(), roots)
    assert identified == ["01.flac", "04.1.mp3", "05.a.mp3", "05.mp3", "06.1.flac", "06.mp3",
                          "cover.1.jpg", "cover.jpg"]


def test_complete_retry_after_dropping_a_copy_imports_the_rest(roots) -> None:
    """A retried import (#261) is judged on the first try's match: the copy
    went before that match, and the job moved back holds no copy either."""
    complete_root, inbox, _ = roots
    job = complete_root / "album" / "Artist-Album-FLAC"
    (job / "01.1.flac").write_bytes(b"x")
    state = grabbed_state()
    record = state.albums["a0"]

    def crash(folder):
        raise ValueError("No closing quotation")

    status, identified, _ = complete_seen(state, roots, import_inbox=crash)
    assert status == albums.GRABBED and identified == ["01.flac"]
    assert _job_files(job) == ["01.flac"] and record["import_identity"]["missing"] == 0

    status, identified, imported = complete_seen(state, roots)
    assert status == albums.IMPORTED
    assert identified == [] and imported == ["01.flac"]
    assert record["release_files"] == {"missing": 0, "album": "Album", "mb_albumid": "mb1"}


def test_park_interrupted_imports_never_stops_the_service_starting(monkeypatch, caplog) -> None:
    assert albums.park_interrupted_imports() == 0

    def down(url=None):
        raise statedb.Unavailable("the music database is unreachable")

    monkeypatch.setattr(statedb, "connect", down)
    assert albums.park_interrupted_imports() == 0
    assert "Moving interrupted album imports back failed" in caplog.text


def test_lost_completions_only_for_stale_grabs() -> None:
    state = grabbed_state()
    state.albums["a1"] = dict(state.albums["a0"], nzo_id="fresh", grabbed_at=albums._iso(NOW))
    state.albums["a0"]["grabbed_at"] = albums._iso(NOW - timedelta(hours=2))
    sab = MagicMock()
    sab.finished.return_value = {"nzo1": {"ok": True, "storage": "/downloads/complete/album/X", "fail_message": ""}}
    lost = albums.lost_completions(state, sab, now=NOW)
    sab.finished.assert_called_once_with(["nzo1"])
    assert lost == [albums.Completion("nzo1", True, "album/X", "")]


def test_tick_recovers_lost_triggers_only_when_on(tmp_path: Path) -> None:
    state = grabbed_state()
    state.albums["a0"]["grabbed_at"] = albums._iso(datetime.now(timezone.utc) - timedelta(hours=2))
    seed(state)
    prowlarr, sab = fakes()
    sab.finished.return_value = {"nzo1": {"ok": False, "storage": "", "fail_message": "x"}}
    calls = []
    for mode in ("dry-run", "on"):
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode=mode),
             on_completion=lambda st, c: calls.append((mode, c.nzo_id)))
    assert calls == [("on", "nzo1")]


def test_tick_deletes_a_lost_failed_job_once_saved(tmp_path: Path) -> None:
    """Deleted first, a crash before the save would leave the record grabbed with no
    history entry to recover it from (homelab#2631)."""
    state = grabbed_state()
    state.albums["a0"]["grabbed_at"] = albums._iso(datetime.now(timezone.utc) - timedelta(hours=2))
    seed(state)
    prowlarr, sab = fakes()
    sab.finished.return_value = {"nzo1": {"ok": False, "storage": "", "fail_message": "x"}}
    calls = []
    sab.delete_failed.side_effect = lambda nzo_id: calls.append(("delete", nzo_id))
    save = albums.State.save
    with patch.object(albums.State, "save", autospec=True,
                      side_effect=lambda st: (calls.append(("save", None)), save(st))[1]):
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"),
             on_completion=lambda st, c: None)
    assert calls[-2:] == [("save", None), ("delete", "nzo1")]


def test_tick_leaves_a_lost_completed_job_in_sabnzbd(tmp_path: Path) -> None:
    state = grabbed_state()
    state.albums["a0"]["grabbed_at"] = albums._iso(datetime.now(timezone.utc) - timedelta(hours=2))
    seed(state)
    prowlarr, sab = fakes()
    sab.finished.return_value = {"nzo1": {"ok": True, "storage": "/downloads/complete/album/A", "fail_message": ""}}
    tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"),
         on_completion=lambda st, c: None)
    sab.delete_failed.assert_not_called()


def test_forget_failed_outlives_a_sabnzbd_error() -> None:
    """Only disk space rides on it: the next job is still tried, and nothing is raised."""
    sab = MagicMock()
    sab.delete_failed.side_effect = [RuntimeError("down"), None]
    albums.forget_failed(sab, ["nzo1", "nzo2"])
    assert [c.args[0] for c in sab.delete_failed.call_args_list] == ["nzo1", "nzo2"]


def test_complete_tags_ids_for_every_playlist(roots) -> None:
    tracks = [["One", "Artist", "sid1", None, 1, 1]]
    state = grabbed_state(playlists={"later": tracks, "keep": tracks})
    tagged = []
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, tagged=tagged)
    assert tagged == [("later", 2), ("keep", 2)]


def test_complete_retires_the_other_copies_before_tagging(roots) -> None:
    """An old copy holding the canonical paths is gone before canon runs (#283)."""
    calls = []
    run_complete(grabbed_state(), albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                 tagged=calls, retired=calls)
    assert len(calls) == 2 and calls[0][0].startswith("r1@") and calls[1][0] == "later"


def test_complete_kept_incomplete_copy_is_tagged_after_retire(roots) -> None:
    calls = []
    run_complete(grabbed_state(), albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                 tagged=calls, retired=calls, identity={"missing": 1, "album": "Album", "mb_albumid": "mb1"})
    assert len(calls) == 2 and calls[0][0].startswith("r1@") and calls[1][0] == "later"


def test_complete_failed_download_tags_nothing(roots) -> None:
    tagged = []
    run_complete(grabbed_state(), albums.Completion("nzo1", False, "album/Artist-Album-FLAC"), roots, tagged=tagged)
    assert tagged == []


def test_reduce_to_albums_carries_album_type_and_whole_album_duration() -> None:
    """The matcher needs both (#189); a partial playlist's duration is scaled up."""
    s = song("One", "B") | {"album_type": "single", "duration": 200}
    album = reduce_to_albums([s])["B"]
    assert album["album_type"] == "single"
    assert album["duration"] == 400  # one of tracks_count=2 on the playlist


# ---------------------------------------------------------------------------
# Search plans: normalised queries, the artist-only retry, overrides (#197)
# ---------------------------------------------------------------------------

GLYPH_ARTIST = "⣎⡇ꉺლ༽இ•̛)ྀ◞ ༎ຶ ༽ৣৢ؞ৢ؞ؖ ꉺლ"
GLYPH_TITLE = "ʅ͡͡͡͡͡͡͡͡͡͡͡(̸̢̛̼̞̭͋ͅ)̸͚̰͛̔̾̀̿͒͂:̴͓̞̑̌̂̆̊͋̀ ҉● ࿀ ● l̡̡̡ ̡͌ Ɵʅ͡͡͡͡͡͡͡͡͡͡͡v̴̢͚͚͎ȯ̶̞̮͖̑̈́)̸̳̥̰̜̥̺̐ͅ ☼⃝◞⊖◟ ∷፨◉☼⃝"


def one_album(artist: str, name: str, key: str = "a0", **extra) -> State:
    state = State()
    state.albums[key] = {
        "status": albums.WANTED, "blocklist": [], "name": name, "artist": artist, "tracks_count": 2,
        "playlists": {"later": [["One", artist], ["Two", artist]]}, **extra,
    }
    return state


def test_plus_n_suffix_is_not_searched() -> None:
    """homelab#2568: "Saint Cloud +3" searched as "waxahatchee saint cloud and 3"."""
    state = one_album("Waxahatchee", "Saint Cloud +3")
    prowlarr, sab = fakes([release(title="Waxahatchee-Saint_Cloud-WEB-FLAC-2020-GRP")])
    top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_called_once_with("waxahatchee saint cloud")
    assert state.albums["a0"]["status"] == albums.DRY_RUN


def test_miss_says_why_the_results_were_rejected(caplog) -> None:
    """homelab#2568: a [MISS] tallies the rules the results failed and shows the closest."""
    caplog.set_level("INFO", logger="music_fetch.albums")
    state = wanted_state()
    prowlarr, sab = fakes([release("r1", "Artist-Other-WEB-FLAC-2020"), release("r2", "Band-Album-WEB-FLAC-2020")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.MISSING
    line = next(r.getMessage() for r in caplog.records if "[MISS]" in r.getMessage())
    assert '2 result(s), none match; queries: "artist album"; rejected: 1 album words, 1 artist; closest: ' \
        '"Band-Album-WEB-FLAC-2020" (artist: doesn\'t start with Artist); ' \
        '"Artist-Other-WEB-FLAC-2020" (album words: lacks album)' in line


def test_miss_of_another_edition_says_so(caplog) -> None:
    """A copy in the library is replaced only by its own edition (#279): the [MISS] says matches were another."""
    caplog.set_level("INFO", logger="music_fetch.albums")
    state = wanted_state()
    state.albums["a0"]["edition"] = ["deluxe"]
    prowlarr, sab = fakes([release("r1", "Artist-Album-WEB-FLAC-2020-GRP")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    line = next(r.getMessage() for r in caplog.records if "[MISS]" in r.getMessage())
    assert "none match" in line and "1 match but not the edition of the copy kept (deluxe)" in line


def test_query_is_normalised() -> None:
    state = one_album("Slayyyter", "WOR$T GIRL IN AMERICA (Deluxe)")
    prowlarr, sab = fakes([release(title="Slayyyter-WORsT GIRL IN AMERICA-24BIT-48KHZ-WEB-FLAC-2026-OBZEN")])
    top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_called_once_with("slayyyter worst girl in america")
    assert state.albums["a0"]["status"] == albums.DRY_RUN


def test_no_results_retries_the_artist_alone_and_counts_the_hit(caplog) -> None:
    state = one_album("Tierra Whack", "WHACK'S MUSEUM")
    prowlarr, sab = fakes()
    prowlarr.search.side_effect = [[], [release(title="Tierra Whack-WHACKS MUSEUM-24BIT-WEB-FLAC-2026-ENRiCH"),
                                        release("r2", "Tierra Whack-World Wide Whack-WEB-FLAC-2024-GRP")]]
    result = albums.TickResult()
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, result, now=lambda: NOW)
    assert [c.args[0] for c in prowlarr.search.call_args_list] == ["tierra whack whacks museum", "tierra whack"]
    assert state.used("hit", NOW) == 2 and result.searched == 2
    assert state.albums["a0"]["candidate"]["guid"] == "r1"


def test_results_that_do_not_match_are_not_retried() -> None:
    state = one_album("Artist", "Album")
    prowlarr, sab = fakes([release(title="Other-Thing-WEB-FLAC-2020")])
    top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 1


def test_retry_waits_when_the_budget_is_spent() -> None:
    state = one_album("Tierra Whack", "WHACK'S MUSEUM")
    for _ in range(89):
        state.record("hit", NOW - timedelta(hours=1))
    prowlarr, sab = fakes(releases=[])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 1
    assert state.used("hit", NOW) == 90
    assert state.albums["a0"]["status"] == albums.WANTED


def test_miss_logs_every_query(caplog) -> None:
    state = one_album("Tierra Whack", "WHACK'S MUSEUM")
    prowlarr, sab = fakes(releases=[])
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert 'queries: "tierra whack whacks museum", "tierra whack"' in caplog.text
    assert state.albums["a0"]["status"] == albums.MISSING


def test_glyph_title_searches_the_artist_and_matches_any_album(caplog) -> None:
    state = one_album("Artist", GLYPH_TITLE)
    prowlarr, sab = fakes([release(title="Artist-Something Else-WEB-FLAC-2020")])
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_called_once_with("artist")
    assert state.albums["a0"]["status"] == albums.DRY_RUN
    assert "(artist-only) →" in caplog.text


def test_glyph_album_without_override_is_not_searched(caplog) -> None:
    state = one_album(GLYPH_ARTIST, GLYPH_TITLE, key="5glyphAlbumId")
    prowlarr, sab = fakes()
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_not_called()
    assert state.used("hit", NOW) == 0
    assert state.albums["5glyphAlbumId"]["status"] == albums.MISSING
    assert "[NOWORDS] 5glyphAlbumId:" in caplog.text and "add a search override" in caplog.text


def test_glyph_album_with_override(tmp_path: Path) -> None:
    conf = tmp_path / "album-overrides.conf"
    conf.write_text("# id  search\n5glyphAlbumId  webdings four tet  # glyph name\n\n", encoding="utf-8")
    overrides = albums.load_overrides(conf)
    assert overrides == {"5glyphAlbumId": "webdings four tet"}
    state = one_album(GLYPH_ARTIST, GLYPH_TITLE, key="5glyphAlbumId")
    prowlarr, sab = fakes([release(title="webdings-four-tet")])
    top_up(state, Settings(mode="dry-run"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW,
           overrides=overrides)
    prowlarr.search.assert_called_once_with("webdings four tet")
    assert state.albums["5glyphAlbumId"]["status"] == albums.DRY_RUN


def test_top_up_loads_overrides_when_not_given() -> None:
    """The import flow's grab-next calls top_up without overrides (#202)."""
    albums.OVERRIDES_FILE.write_text("5glyphAlbumId  webdings four tet\n", encoding="utf-8")
    state = one_album(GLYPH_ARTIST, GLYPH_TITLE, key="5glyphAlbumId")
    prowlarr, sab = fakes([release(title="webdings-four-tet")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    prowlarr.search.assert_called_once_with("webdings four tet")
    assert state.albums["5glyphAlbumId"]["status"] == albums.GRABBED


def test_missing_overrides_file_is_empty(tmp_path: Path) -> None:
    assert albums.load_overrides(tmp_path / "absent.conf") == {}


def test_changed_query_re_searches_a_miss_without_a_sample_slot() -> None:
    """A sampled miss from before #197 (no stored query) is re-checked once, even
    after the dry-run sample is complete, and then waits MISSING_RETRY again."""
    state = one_album("Slayyyter", "WOR$T GIRL IN AMERICA", status=albums.MISSING, dry_run=True,
                      searched_at=albums._iso(NOW - timedelta(hours=1)))
    prowlarr, sab = fakes(releases=[])
    settings = Settings(mode="dry-run", dry_run_limit=1)
    top_up(state, settings, prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 2  # the query, then the artist alone
    assert state.albums["a0"]["query"] == "slayyyter worst girl in america"
    top_up(state, settings, prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW + timedelta(hours=1))
    assert prowlarr.search.call_count == 2


def test_new_override_re_searches_a_noword_miss() -> None:
    state = one_album(GLYPH_ARTIST, GLYPH_TITLE, key="g")
    prowlarr, sab = fakes([release(title="webdings-four-tet")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["g"]["status"] == albums.MISSING
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(),
           now=lambda: NOW + timedelta(minutes=30), overrides={"g": "webdings four tet"})
    assert state.albums["g"]["status"] == albums.GRABBED


def test_various_artists_is_not_retried_alone() -> None:
    state = one_album("Various Artists", "Some Compilation")
    prowlarr, sab = fakes(releases=[])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert prowlarr.search.call_count == 1


# ---------------------------------------------------------------------------
# Fallback to spotdl (#205)
# ---------------------------------------------------------------------------


def ten_tracks() -> list[list]:
    return [[f"T{i}", "Artist", f"s{i}"] for i in range(10)]


def full_tracks() -> list[list]:
    """Ten track entries with ISRC and disc/track, as reduce_to_albums writes them."""
    return [[f"T{i}", "Artist", f"s{i}", f"ISRC{i}", 1, i + 1] for i in range(10)]


def quarantined(roots, tags: dict[str, dict]):
    """Put the release's rejected files in its quarantine dir; returns a
    read_tags giving each file *tags*[name]."""
    job = roots[2] / "later" / "Artist-Album-FLAC"
    job.mkdir(parents=True, exist_ok=True)
    for name in tags:
        (job / name).write_bytes(b"x")
    (job / "Artist-Album.nfo").write_bytes(b"x")
    return lambda path: tags[path.name]


def test_reset_clears_the_rejected_tracks() -> None:
    state = fallback_state(albums.IMPORTED, {"later": full_tracks()})
    state.albums["a0"]["rejected_tracks"] = {"later": ["s0"]}
    assert albums.reset_album(state, "Album") is not None
    assert "rejected_tracks" not in state.albums["a0"]


def fallback_state(status: str, playlists: dict) -> State:
    state = State()
    state.albums["a0"] = {"status": status, "blocklist": [], "name": "Album", "artist": "Artist",
                          "tracks_count": 2, "playlists": playlists, "spotify_album_ids": ["a0"]}
    return state


def album_song(n: int, album_id: str = "a0") -> dict:
    return {"name": f"T{n}", "artists": ["Artist"], "song_id": f"s{n}", "album_id": album_id,
            "disc_number": 1, "track_number": n}


def test_fallbacks_queue_a_missing_albums_whole_tracklist_then_fill_it() -> None:
    """#268: spotdl fetches the Spotify album's tracklist, not just the playlist's tracks."""
    state = fallback_state(albums.MISSING, {"later": [["T2", "Artist", "s2"]]})
    state.albums["a0"]["tracks_count"] = 3
    library: set[str | None] = {"s2"}
    reads = []

    def missing(pl, ts):
        return [t for t in ts if t[2] not in library]

    def album_songs(album_id):
        reads.append(album_id)
        return [album_song(1), album_song(2), album_song(3)]

    albums.fallbacks(state, missing, album_songs)
    record = state.albums["a0"]
    assert record["status"] == albums.FALLBACK and record["fallback_from"] == albums.MISSING
    assert record["fallback_tracks"] == {"later": ["s1", "s3"]}
    assert albums.fallback_queue(state) == 2
    assert albums.fallback_songs(state, "later", []) == [album_song(1), album_song(3)]

    library |= {"s1", "s3"}  # the nightly downloaded them and the scan imported them
    albums.fallbacks(state, missing, album_songs)
    assert record["status"] == albums.FILLED and "filled_at" in record
    assert albums.fallback_queue(state) == 0
    assert reads == ["a0"]  # read once


def test_fallbacks_never_fill_before_the_tracklist_is_read() -> None:
    state = fallback_state(albums.FALLBACK, {"later": [["T2", "Artist", "s2"]]})
    state.albums["a0"].update(fallback_from=albums.MISSING, fallback_tracks={})

    def broken(album_id):
        raise RuntimeError("429")

    albums.fallbacks(state, lambda pl, ts: [], broken)
    assert state.albums["a0"]["status"] == albums.FALLBACK and "album_songs" not in state.albums["a0"]


def test_fallbacks_read_a_capped_number_of_tracklists_per_tick() -> None:
    state = State()
    for i in range(albums.TRACKLISTS_PER_TICK + 2):
        state.albums[f"a{i}"] = {"status": albums.MISSING, "name": "Album", "artist": "Artist",
                                 "playlists": {"later": [["T1", "Artist", f"x{i}"]]}, "spotify_album_ids": [f"a{i}"]}
    reads = []
    albums.fallbacks(state, lambda pl, ts: ts, lambda album_id: reads.append(album_id) or [])
    assert len(reads) == albums.TRACKLISTS_PER_TICK
    # Not read yet: the playlist's tracks stand in.
    assert state.albums[f"a{albums.TRACKLISTS_PER_TICK}"]["fallback_tracks"] == {"later": [f"x{albums.TRACKLISTS_PER_TICK}"]}


def test_fallbacks_fetch_an_album_on_two_playlists_once_into_the_first() -> None:
    tracks = [["One", "Artist", "s1"]]
    state = fallback_state(albums.FAILED, {"later": tracks, "keep": tracks + [["Two", "Artist", "s2"]]})
    albums.fallbacks(state, lambda pl, ts: ts)
    assert state.albums["a0"]["fallback_tracks"] == {"later": ["s1", "s2"]}


def test_fallbacks_leave_other_statuses_alone() -> None:
    for status in (albums.WANTED, albums.GRABBED, albums.IMPORTED, albums.HAVE, albums.DRY_RUN):
        state = fallback_state(status, {"later": [["One", "Artist", "s1"]]})
        albums.fallbacks(state, lambda pl, ts: ts)
        assert state.albums["a0"]["status"] == status


# ---------------------------------------------------------------------------
# An original edition and its remaster share a release (#243)
# ---------------------------------------------------------------------------


def _holder(status: str, guid: str = "r1", **extra) -> dict:
    return {"status": status, "blocklist": [], "name": "Album", "artist": "Artist", "tracks_count": 2,
            "playlists": {"keep": [["One", "Artist"], ["Two", "Artist"]]}, "candidate": {"guid": guid}} | extra


def test_release_in_flight_for_another_album_waits() -> None:
    state = wanted_state()
    state.albums["orig"] = _holder(albums.GRABBED)
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.WANTED
    assert "candidate" not in state.albums["a0"]
    sab.add_url.assert_not_called()


@pytest.mark.parametrize("holder", [
    _holder(albums.IMPORTED),
    _holder(albums.FALLBACK, fallback_from="partial"),
    _holder(albums.FILLED, fallback_from="partial"),
])
def test_release_another_album_imported_is_not_grabbed_again(holder) -> None:
    state = wanted_state()
    state.albums["orig"] = holder
    prowlarr, sab = fakes(releases=[release("r1"), release("r2", "Artist-Album-Deluxe-WEB-FLAC-2020")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["candidate"]["guid"] == "r2"
    assert state.albums["a0"]["status"] == albums.GRABBED


def test_release_a_failed_album_held_is_grabbed() -> None:
    state = wanted_state()
    state.albums["orig"] = _holder(albums.WANTED)
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["candidate"]["guid"] == "r1"


# ---------------------------------------------------------------------------
# One release from two indexers (homelab#2757): NinjaCentral (1), NZBNest (2)
# ---------------------------------------------------------------------------

TITLE = "Artist-Album-WEB-FLAC-2020-GRP"
OTHER = "Artist-Album-WEB-FLAC-2020-OTHERGRP"
WRONG = "another album: 0 of the album's 2 titles in it"
ABORTED = "Aborted, cannot be completed - https://sabnzbd.org/not-complete"


def on(indexer_id: int, guid: str, title: str = TITLE) -> Release:
    """A copy on indexer *indexer_id*; another release (OTHER) has fewer grabs, so it ranks last."""
    return Release(guid=guid, title=title, size=60 * MB, indexer_id=indexer_id,
                   download_url=f"http://prowlarr/{indexer_id}/download?id={guid}", categories=[3040],
                   grabs=0 if title == OTHER else 5)


def blocklisted(monkeypatch, record: dict, *failed: tuple[str, str, str]) -> None:
    """*record*'s blocklist the (GUID, title, reason) of each grab that failed, as the event store says."""
    record["blocklist"] = [guid for guid, _, _ in failed]
    rows = [row for i, (guid, title, reason) in enumerate(failed) for row in (
        (NOW + timedelta(minutes=2 * i), "grab", {"guid": guid, "release": title, "size": 60 * MB}),
        (NOW + timedelta(minutes=2 * i + 1), "failure", {"guid": guid, "reason": reason}))]
    monkeypatch.setattr(albums, "blocklist_entries", lambda key, r: albums.blocklist.entries(r, rows))


def test_a_wrong_release_is_refused_from_every_indexer(monkeypatch) -> None:
    state = wanted_state()
    record = state.albums["a0"]
    blocklisted(monkeypatch, record, ("ninja/1", TITLE, WRONG))
    prowlarr, sab = fakes([on(2, "nest/1"), on(2, "nest/2", f"{TITLE}-1"), on(1, "ninja/2", OTHER)])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert record["candidate"]["guid"] == "ninja/2"


def test_a_dead_download_lets_another_indexers_copy_be_tried_once(monkeypatch) -> None:
    state = wanted_state()
    record = state.albums["a0"]
    blocklisted(monkeypatch, record, ("ninja/1", TITLE, ABORTED))
    results = [on(1, "ninja/1"), on(2, "nest/1"), on(2, "nest/2", f"{TITLE}-1"), on(1, "ninja/2", OTHER)]
    prowlarr, sab = fakes(results)
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert record["candidate"]["guid"] == "nest/1"

    # NZBNest's copy died too: a second dead copy of the title blocks the rest of them.
    state = wanted_state()
    record = state.albums["a0"]
    blocklisted(monkeypatch, record, ("ninja/1", TITLE, ABORTED), ("nest/1", TITLE, ABORTED))
    prowlarr, sab = fakes(results)
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert record["candidate"]["guid"] == "ninja/2"


def test_an_entry_whose_reason_is_unknown_blocks_only_its_guid(monkeypatch) -> None:
    state = wanted_state()
    record = state.albums["a0"]
    record.update(blocklist=["ninja/1"], candidate={"guid": "ninja/1", "title": TITLE})
    monkeypatch.setattr(albums, "blocklist_entries", lambda key, r: albums.blocklist.entries(r, None))
    prowlarr, sab = fakes([on(1, "ninja/1"), on(2, "nest/1")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert record["candidate"]["guid"] == "nest/1"


def test_a_release_another_album_imported_is_taken_on_every_indexer() -> None:
    state = wanted_state()
    state.albums["orig"] = _holder(albums.IMPORTED, "ninja/1", candidate={"guid": "ninja/1", "title": TITLE})
    flight, done = albums._taken(state, "a0")
    assert on(2, "nest/1") in done and on(2, "nest/2", f"{TITLE}-1") in done and on(2, "nest/3", OTHER) not in done
    assert on(2, "nest/1") not in flight
    prowlarr, sab = fakes([on(2, "nest/1"), on(1, "ninja/2", OTHER)])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["candidate"]["guid"] == "ninja/2"


def test_a_kept_copy_is_taken_on_every_indexer() -> None:
    state = wanted_state()
    state.albums["orig"] = _holder(albums.WANTED, "x", best_copy={"guid": "ninja/1", "title": TITLE, "missing": 1})
    assert on(2, "nest/1") in albums._taken(state, "a0")[1]


def test_a_release_in_flight_for_another_album_waits_on_every_indexer() -> None:
    state = wanted_state()
    state.albums["orig"] = _holder(albums.GRABBED, "ninja/1", candidate={"guid": "ninja/1", "title": TITLE})
    assert on(2, "nest/1") in albums._taken(state, "a0")[0]
    prowlarr, sab = fakes([on(2, "nest/1")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["status"] == albums.WANTED
    assert "candidate" not in state.albums["a0"]
    sab.add_url.assert_not_called()


def test_one_release_from_both_indexers_grabs_ninjacentrals_copy() -> None:
    state = wanted_state()
    nest, ninja = on(2, "nest/1"), on(1, "ninja/1")
    nest.grabs = 40  # NZBNest's own count: it doesn't compare with NinjaCentral's
    prowlarr, sab = fakes([nest, ninja])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["a0"]["candidate"]["guid"] == "ninja/1"


def judged_blocklist(monkeypatch) -> None:
    """Every blocklisted release refused as another album, which a reset may take off (homelab#2661)."""
    monkeypatch.setattr(albums, "blocklist_entries", lambda key, record: [
        {"guid": guid, "reason": "another album: 0 of the album's 5 titles in it"} for guid in record["blocklist"]])


def test_reset_album_undoes_the_last_attempt(monkeypatch) -> None:
    """The last release, refused as another album, goes back."""
    judged_blocklist(monkeypatch)
    state = grabbed_state()
    record = state.albums["a0"]
    record.update(status=albums.FALLBACK, attempts=3, blocklist=["r0", "r1"], fallback_from=albums.FAILED,
                  fallback_tracks={"later": ["s1"]})
    key, before, after = albums.reset_album(state, record["name"][:4].upper())
    assert key == "a0" and before["attempts"] == 3
    assert after["status"] == albums.WANTED and after["attempts"] == 2 and after["blocklist"] == ["r0"]
    assert "fallback_tracks" not in after and "nzo_id" not in after


def test_reset_album_needs_exactly_one_match() -> None:
    state = grabbed_state()
    state.albums["a1"] = dict(state.albums["a0"])
    assert albums.reset_album(state, state.albums["a0"]["name"]) is None
    assert albums.reset_album(state, "no such album") is None


def test_find_albums_prefers_the_exact_name_and_the_key() -> None:
    """Los Campesinos!: the album's name starts its deluxe remaster's, so a
    substring match found both and the album couldn't be reset (#289)."""
    records = {
        "std": {"artist": "Los Campesinos!", "name": "Hold on Now, Youngster..."},
        "dlx": {"artist": "Los Campesinos!", "name": "Hold On Now, Youngster... (2018 Deluxe Remaster)"},
    }
    assert [k for k, _ in albums.find_albums(records, "los campesinos! — hold on now, youngster...")] == ["std"]
    assert [k for k, _ in albums.find_albums(records, "dlx")] == ["dlx"]
    assert [k for k, _ in albums.find_albums(records, "Youngster")] == ["std", "dlx"]
    assert [k for k, _ in albums.find_albums(records, "Deluxe")] == ["dlx"]



def test_complete_an_import_that_always_crashes_counts_against_the_release(roots) -> None:
    """The retry is bounded: the third crash blocklists like a failed import (#261)."""
    complete_root, inbox, quarantine = roots
    state = grabbed_state()

    def crash(folder):
        raise ValueError("boom")

    statuses = [
        albums.complete(
            state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), crash,
            claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
            complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
        )
        for _ in range(albums.MAX_IMPORT_ERRORS)
    ]
    record = state.albums["a0"]
    assert statuses == [albums.GRABBED] * (albums.MAX_IMPORT_ERRORS - 1) + [albums.WANTED]
    assert record["blocklist"] == ["r1"] and record["attempts"] == 1
    assert "import_errors" not in record and "import_started" not in record


def demoted_state() -> State:
    state = State()
    base = {"blocklist": [], "name": "Album", "artist": "Artist", "tracks_count": 2,
            "playlists": {"later": [["One", "Artist", "s1"], ["Two", "Artist", "s2"]]}}
    state.albums["old"] = base | {"status": albums.FALLBACK, "fallback_from": albums.MISSING,
                                  "fallback_at": "2026-10-01T00:00:00+00:00", "fallback_tracks": {"later": ["s1", "s2"]}}
    state.albums["new"] = base | {"status": albums.FALLBACK, "fallback_from": albums.MISSING,
                                  "fallback_at": "2026-10-10T23:15:02+00:00", "fallback_tracks": {"later": ["s2"]}}
    state.albums["failed"] = base | {"status": albums.FALLBACK, "fallback_from": albums.FAILED,
                                     "fallback_at": "2026-10-10T23:15:02+00:00", "fallback_tracks": {"later": ["s1"]}}
    state.albums["filled"] = base | {"status": albums.FILLED, "fallback_from": albums.MISSING,
                                     "fallback_at": "2026-10-10T23:15:02+00:00", "fallback_tracks": {}}
    for key, record in state.albums.items():
        record["spotify_album_ids"] = [key]
    return state


def test_requeue_since_puts_demoted_misses_back_to_wanted() -> None:
    state = demoted_state()
    found = albums.requeue(state, since=datetime(2026, 10, 10, 22, tzinfo=timezone.utc))
    assert [key for key, _ in found] == ["new"]
    assert found[0][1]["fallback_tracks"] == {"later": ["s2"]}
    record = state.albums["new"]
    assert record["status"] == albums.WANTED
    assert not {"fallback_from", "fallback_at", "fallback_tracks"} & record.keys()
    assert albums.fallback_queue(state) == 3  # old and failed still wait for spotdl
    assert albums.fallback_songs(state, "later", [{"song_id": "s2"}]) == [{"song_id": "s2"}]  # via old
    assert state.albums["old"]["status"] == state.albums["failed"]["status"] == albums.FALLBACK


def test_requeue_by_key_skips_albums_a_miss_did_not_demote(caplog) -> None:
    state = demoted_state()
    found = albums.requeue(state, keys=["old", "failed", "filled", "nope"])
    assert [key for key, _ in found] == ["old"]
    assert state.albums["failed"]["status"] == albums.FALLBACK
    assert state.albums["filled"]["status"] == albums.FILLED
    assert caplog.text.count("not an album a miss demoted") == 3


def test_requeued_album_is_searched_by_the_next_tick() -> None:
    state = demoted_state()
    albums.requeue(state, keys=["new"])
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert state.albums["new"]["status"] == albums.GRABBED


def test_requeue_main_is_a_dry_run_without_apply(monkeypatch) -> None:
    seed(demoted_state())
    monkeypatch.delenv("PREFECT_API_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["music-album-requeue", "--since", "2026-10-10T22:00"])
    albums.requeue_main()
    assert State.load().albums["new"]["status"] == albums.FALLBACK
    monkeypatch.setattr("sys.argv", ["music-album-requeue", "--since", "2026-10-10T22:00", "--apply"])
    albums.requeue_main()
    assert State.load().albums["new"]["status"] == albums.WANTED


def test_complete_musicbrainz_outage_retries_without_blame(roots, caplog) -> None:
    """Yeezus (#264): a MusicBrainz outage during the import is not the release's fault."""
    complete_root, inbox, quarantine = roots
    state = grabbed_state()

    def outage(folder):
        raise albums.ImportDeferred("MusicBrainz unavailable (503)")

    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status = albums.complete(
            state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), outage,
            claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
            complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
        )
    record = state.albums["a0"]
    assert status == albums.GRABBED and record["status"] == albums.GRABBED
    assert record["blocklist"] == [] and record.get("attempts", 0) == 0
    assert record["import_deferrals"] == 1 and "import_errors" not in record
    assert (complete_root / "album" / "Artist-Album-FLAC" / "01.flac").exists()
    assert "[RETRY]" in caplog.text and "[FAIL]" not in caplog.text


def test_complete_musicbrainz_outage_does_not_spend_the_crash_retries(roots) -> None:
    """Deferrals have their own, longer cap: an outage outlasts three ticks (#264)."""
    complete_root, inbox, quarantine = roots
    state = grabbed_state()

    def outage(folder):
        raise albums.ImportDeferred("MusicBrainz unavailable (503)")

    statuses = [
        albums.complete(
            state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), outage,
            claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
            complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
        )
        for _ in range(albums.MAX_IMPORT_DEFERRALS)
    ]
    record = state.albums["a0"]
    assert albums.MAX_IMPORT_DEFERRALS > albums.MAX_IMPORT_ERRORS
    assert statuses == [albums.GRABBED] * albums.MAX_IMPORT_DEFERRALS
    assert record["blocklist"] == [] and record.get("attempts", 0) == 0

    # MusicBrainz is back: the import succeeds and the counters go.
    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), lambda folder: None,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    assert status == albums.IMPORTED
    assert "import_deferrals" not in record and "import_started" not in record


def test_complete_an_endless_outage_counts_against_the_release(roots) -> None:
    """The cap: one deferral past MAX_IMPORT_DEFERRALS blocklists like a failed import (#264)."""
    complete_root, inbox, quarantine = roots
    state = grabbed_state()
    state.albums["a0"]["import_deferrals"] = albums.MAX_IMPORT_DEFERRALS

    def outage(folder):
        raise albums.ImportDeferred("MusicBrainz unavailable (503)")

    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), outage,
        claim=_claim_all, add_source=lambda *a: None, retire=_no_retire, tag_ids=lambda *a: None,
        complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine,
    )
    record = state.albums["a0"]
    assert status == albums.WANTED
    assert record["blocklist"] == ["r1"] and record["attempts"] == 1
    assert "import_deferrals" not in record


# ---------------------------------------------------------------------------
# The album is the unit (#279)
# ---------------------------------------------------------------------------

RTD = ["Intro", "Things Done Changed", "Gimme the Loot", "Machine Gun Funk", "Warning", "Ready to Die",
       "One More Chance", "#!*@ Me (Interlude)", "The What", "Juicy", "Everyday Struggle", "Me & My Bitch",
       "Big Poppa", "Respect", "Friend of Mine", "Unbelievable", "Suicidal Thoughts"]
RTD_REMASTER = [*RTD[:12], "Who Shot Ya?", *RTD[12:], "Just Playing (Dreams)"]


def ready_to_die() -> State:
    """Spotify's 19-track *Ready to Die (The Remaster)*, grabbed as the 1994 CD."""
    tracks = [[f"{t} - 2005 Remaster", "The Notorious B.I.G.", f"s{n}", None, 1, n]
              for n, t in enumerate(RTD_REMASTER, 1)]
    state = grabbed_state(playlists={"keep": tracks})
    state.albums["a0"].update(name="Ready to Die (The Remaster)", artist="The Notorious B.I.G.", tracks_count=19,
                              candidate={"guid": "r1", "title": "The_Notorious_BIG-Ready_To_Die-CD-FLAC-1994"})
    return state


def test_ready_to_die_cd_is_the_album_whole(roots, caplog) -> None:
    """2026-10-11: the 1994 CD had 7 tracks rolled back and the LP grabbed on top.
    Now it is imported whole, nothing to spotdl, nothing quarantined."""
    state = ready_to_die()
    retired, tagged, rest = [], [], []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=RTD, retired=retired, tagged=tagged, rest=rest,
                                    identity={"mb_albumid": "cd94", "album": "Ready to Die", "missing": 0,
                                              "mb": {"mb_albumid": "cd94"}})
    record = state.albums["a0"]
    assert status == albums.IMPORTED and record["blocklist"] == [] and not record.get("attempts")
    assert [(k and k.split("@")[0], d) for k, d in retired] == [("r1", None)]  # every other copy goes
    assert rest == [("keep", "Artist-Album-FLAC")] and tagged == [("keep", 19)]
    assert record["release_files"]["mb_albumid"] == "cd94"
    assert "rejected_tracks" not in record and "fallback_tracks" not in record
    assert albums.fallback_queue(state) == 0
    assert "[DONE]" in caplog.text and "2 of Spotify's 19 titles not in this release" in caplog.text


# Album 568 (homelab#2691): keyed to the 1982 debut by its first, wrong import.
DEBUT = "a03d7530-7bd2-35f2-b49e-0f036ea3ecc4"
JANET = "785e1f49-f5b7-3ca3-a58e-e138a0e5e531"


def _identity(group: str) -> dict:
    return {"mb_albumid": "mb1", "album": "Album", "missing": 0, "mb": {"mb_albumid": "mb1", "mb_releasegroupid": group}}


def test_a_correct_reimport_moves_the_album_to_its_release_group(roots) -> None:
    """The reimport marks the keyed record, and the next resolve pass moves it
    to the release group the files identify as: before homelab#2691 the first
    import's group stayed, as the resolver skipped every keyed record."""
    state = grabbed_state()
    record = state.albums["a0"]
    record.update(release_group=DEBUT, unresolved=None, reimport=True)
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                identity=_identity(JANET))
    assert status == albums.IMPORTED and record[albums.resolve.REGROUP] is True
    assert record["release_group"] == DEBUT  # the import alone doesn't rekey
    report = albums.resolve.resolve(state, {}, {})
    assert (record["release_group"], report.regrouped) == (JANET, [f"Artist — Album (a0): {DEBUT} → {JANET}"])
    assert albums.resolve.REGROUP not in record


def test_an_import_of_an_unkeyed_album_marks_nothing(roots) -> None:
    state = grabbed_state()
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, identity=_identity(JANET))
    assert albums.resolve.REGROUP not in state.albums["a0"]


def test_a_wrong_import_marks_nothing(roots) -> None:
    """A release the import rolls back ([WRONG]) leaves no release_files, so the record's group is not judged."""
    state = grabbed_state()
    state.albums["a0"].update(release_group=DEBUT, unresolved=None)
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, titles=["Other"],
                 identity=_identity(JANET))
    assert albums.resolve.REGROUP not in state.albums["a0"] and "release_files" not in state.albums["a0"]


# Album 862 (homelab#2691, from homelab#2662): the '70s best-of took the '60s comp, another release group.
SEVENTIES = "28f58ae8-cec7-38c7-a8a6-f6a54fb35afb"
SIXTIES = "5c77802f-b553-30f8-baa8-754743e52e46"


def aretha(requested: bool) -> State:
    state = grabbed_state()
    state.albums["a0"].update(release_group=SEVENTIES, unresolved=None)
    if requested:
        state.albums["a0"].update(origin="request", requested=True)
    return state


def test_a_request_refuses_a_release_of_another_release_group(roots, caplog, recorded) -> None:
    """An album request names the record's release group, so a release whose files
    are another is the wrong album: refused as [WRONG], its items retired, and
    blocklisted as a wrong release, whatever its titles hold."""
    state = aretha(requested=True)
    retired = []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    retired=retired, identity=_identity(SIXTIES))
    record = state.albums["a0"]
    assert status == albums.WANTED and record["blocklist"] == ["r1"] and record["attempts"] == 1
    assert [(k, d.split("@")[0]) for k, d in retired] == [(None, "r1")]  # the release's own items go
    assert record["release_group"] == SEVENTIES and "release_files" not in record
    assert albums.resolve.REGROUP not in record
    assert [k for k, _, _ in recorded] == ["import_wrong", "failure"]
    wrong, failure = recorded
    assert wrong[2]["data"]["files_group"] == SIXTIES and wrong[2]["release_group"] == SEVENTIES
    assert blocklist.kind({"reason": failure[2]["data"]["reason"]}) == blocklist.WRONG_RELEASE
    assert "[WRONG]" in caplog.text and SIXTIES in caplog.text


def test_a_request_imports_a_release_of_its_own_release_group(roots, recorded) -> None:
    state = aretha(requested=True)
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                identity=_identity(SEVENTIES))
    assert status == albums.IMPORTED and [k for k, _, _ in recorded] == ["import_done"]


def test_a_release_of_another_release_group_imports_flagged(roots, caplog, recorded) -> None:
    """No album request holds the record: the release imports, and is flagged as
    naming another release group (a warning and an import_other_group event); the
    resolve pass judges the record's group again."""
    state = aretha(requested=False)
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    identity=_identity(SIXTIES))
    record = state.albums["a0"]
    assert status == albums.IMPORTED and record[albums.resolve.REGROUP] is True
    assert [k for k, _, _ in recorded] == ["import_other_group", "import_done"]
    kind, message, kw = recorded[0]
    assert kw["data"]["files_group"] == SIXTIES and kw["release_group"] == SEVENTIES
    assert message.startswith("[GROUP] ")
    assert any(r.levelname == "WARNING" and "[GROUP]" in r.getMessage() for r in caplog.records)


def test_an_import_without_a_release_group_is_not_flagged(roots, recorded) -> None:
    state = aretha(requested=True)
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                identity={"mb_albumid": "mb1", "album": "Album", "missing": 0})
    assert status == albums.IMPORTED and [k for k, _, _ in recorded] == ["import_done"]


def test_another_album_fails_the_title_check(roots, caplog) -> None:
    state = ready_to_die()
    retired = []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=["Hypnotize", "Mo Money Mo Problems", "Juicy"], retired=retired)
    record = state.albums["a0"]
    assert status == albums.WANTED and record["blocklist"] == ["r1"] and record["attempts"] == 1
    assert [(k, d.split("@")[0]) for k, d in retired] == [(None, "r1")]  # the release's own items go
    assert "[WRONG]" in caplog.text


def test_wrong_album_check_skips_short_records() -> None:
    assert not albums.wrong_album(0, 3)
    assert albums.wrong_album(1, 4) and not albums.wrong_album(2, 4)


def wants_state(titles: list[str], **fields) -> State:
    """A wants album of many tracks with these wanted *titles*: a record's tracks are the wanted ones."""
    state = grabbed_state(playlists={"fancy": [[t, "Artist", f"s{i}"] for i, t in enumerate(titles)]})
    state.albums["a0"].update({"origin": "wants", "tracks_count": 20, **fields})
    return state


MCCARTNEY_WANTS = ["Every Night - Remastered 2011", "Maybe I\u2019m Amazed - Remastered 2011"]


def test_a_reimport_refuses_a_release_holding_none_of_its_few_wanted_tracks(roots, caplog, recorded) -> None:
    """homelab#2683, album 813: its override grabbed the ballet score Ocean's Kingdom. Under
    WRONG_ALBUM_MIN_TRACKS it would have imported, 0 of 2, and retired the album's old items."""
    state = wants_state(MCCARTNEY_WANTS, reimport=True)
    retired = []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=["Ocean's Kingdom", "Hall of Dance", "Imprisonment", "Moonrise"],
                                    retired=retired)
    record = state.albums["a0"]
    assert status == albums.WANTED and record["blocklist"] == ["r1"] and record["attempts"] == 1
    # Only the release's own items go: retire(keep=None) with a drop never touches the old ones.
    assert [(k, d.split("@")[0]) for k, d in retired] == [(None, "r1")]
    assert record["reimport"] is True  # the next release is a reimport too
    assert "another album: 0 of the album's 2 titles in it" in caplog.text
    assert [k for k, _, _ in recorded] == ["import_wrong", "failure"]


def test_a_right_edition_lacking_some_wanted_tracks_still_imports(roots, caplog) -> None:
    """homelab#2683, album 1377: the plain CD holds Queer but not the deluxe's Trip My Wire."""
    state = wants_state(["Queer", "Trip My Wire"], reimport=True)
    retired = []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=["Supervixen", "Queer", "Only Happy When It Rains", "Vow"],
                                    retired=retired)
    assert status == albums.IMPORTED and state.albums["a0"]["blocklist"] == []
    assert [(k.split("@")[0], d) for k, d in retired] == [("r1", None)]
    assert "1 of its 2 wanted track(s) not in this release go back to spotdl" in caplog.text


@pytest.mark.parametrize("wanted, titles", [
    pytest.param(MCCARTNEY_WANTS, ["Long Tailed Winter Bird", "Find My Way", "Deep Down"], id="813-McCartney-III"),
    pytest.param(["I'm Coming Out", "Upside Down"], ["Reach Out and Touch (Somebody's Hand)"], id="1453-Diana-Ross"),
    # Whole words: "as" is in neither title.
    pytest.param(["As"], ["Last Christmas", "Faster"], id="a-word-inside-a-word"),
    # The album may be right, but it holds nothing wanted, and spotdl gets those tracks either way.
    pytest.param(["Grass", "I Have The Key"], ["Hit My Head All Day", "Joy"], id="770-a-deluxes-bonus-tracks"),
])
def test_holds_none_of_the_wanted_titles(wanted, titles) -> None:
    assert albums.holds_none(wants_state(wanted).albums["a0"], titles)


@pytest.mark.parametrize("wanted, titles", [
    pytest.param(["Hot Topic"], ["Le Tigre-01-deceptacon", "Le Tigre-02-hot topic"], id="1357-file-name-as-title"),
    pytest.param(["Overs"], ["Simon & Garfunkel Overs"], id="452-artist-in-the-title"),
    pytest.param(["The Faster Blade (feat. Raekwon)"], ["The Faster Blade feat Raekwon"], id="1700-unbracketed-feat"),
    pytest.param(["That Lady, Pts. 1 & 2"], ["That Lady", "Summer Breeze"], id="1485-the-file-says-less"),
    pytest.param(["Le Lis"], ["To the Women in My Life / Le Lis"], id="1639-a-medley"),
    pytest.param(["Alphabet St."], ["", ""], id="1467-untagged"),
    pytest.param(["Electric Feel"], ["Future Reflections", ""], id="2100-partly-untagged"),
    pytest.param(["()"], ["Gl\u00f3s\u00f3li"], id="a-wanted-title-with-no-words"),
    pytest.param(["\u590f"], ["Summer"], id="a-title-in-another-script"),
])
def test_a_title_written_otherwise_or_unreadable_is_not_held_against_the_release(wanted, titles) -> None:
    """Each from a right album a plain ``found == 0`` would refuse: titles that can't
    be read prove nothing, and a false refusal blocklists a right release."""
    assert not albums.holds_none(wants_state(wanted).albums["a0"], titles)


def test_holds_none_needs_tracks_and_titles() -> None:
    record = wants_state(["One"]).albums["a0"]
    assert not albums.holds_none(record, [])
    assert not albums.holds_none({**record, "playlists": {}}, ["One"])


@pytest.mark.parametrize("titles", [
    pytest.param(["", "", "", ""], id="1467-untagged"),
    # 2100: three of its files had titles, seven none.
    pytest.param(["Future Reflections", "", "Electric Feel", " "], id="2100-partly-untagged"),
])
def test_a_release_with_untitled_files_is_refused(roots, caplog, recorded, titles) -> None:
    """homelab#2687: an untagged file beets imported as it is has no title, and every such item of
    the album clashed on one path (``__/00 -.16.m4a``).  The release fails, and the next is tried."""
    state = wants_state(["Electric Feel"])
    retired = []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=titles, retired=retired)
    record = state.albums["a0"]
    assert status == albums.WANTED and record["blocklist"] == ["r1"] and record["attempts"] == 1
    # Its items leave the library: retire(keep=None) with the release to drop.
    assert [(k, d.split("@")[0]) for k, d in retired] == [(None, "r1")]
    blank = sum(not t.strip() for t in titles)
    reason = f"not tracks: {blank} of its {len(titles)} file(s) have no title"
    (kind, message, kw), = recorded
    assert kind == "failure" and reason in message and kw["data"]["reason"] == reason
    # A verdict on what the release held: every copy of it is blocked (homelab#2757).
    assert blocklist.kind({"reason": reason}) == blocklist.WRONG_RELEASE


def greatest(**fields) -> State:
    """Album 1434, Bee Gees *Greatest*: a wants record of 2 tracks on a Spotify album of 27, 6,129 s."""
    return wants_state(["You Should Be Dancing", "More Than A Woman"], tracks_count=27, duration=6129, **fields)


def test_unsplit_disc_images_are_refused(roots, recorded) -> None:
    """homelab#2688, album 1434: two files of a 2CD release, each most of a disc (2,533 s), imported
    as two tracks and called [DONE].  The share of titles can't see it: an image carries a track's
    title, and one tagged with a wanted title passed holds_none."""
    state = greatest()
    retired = []
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                titles=["Night Fever", "More Than A Woman"], lengths=[2533.0, 2490.0],
                                retired=retired)
    record = state.albums["a0"]
    assert status == albums.WANTED and record["blocklist"] == ["r1"]
    assert [(k, d.split("@")[0]) for k, d in retired] == [(None, "r1")]
    (kind, message, kw), = recorded
    assert kind == "failure" and kw["data"]["reason"] == (
        "not tracks: 2 file(s) for the album's 27 tracks, 2512 s each against 227 s a track: unsplit disc images")


@pytest.mark.parametrize("record, lengths", [
    # A single-track album, or a DJ mix Spotify lists as one track: as many files as tracks.
    pytest.param({"tracks_count": 1, "duration": 3600}, [3600.0], id="one-long-track"),
    # Two long movements of a two-track album.
    pytest.param({"tracks_count": 2, "duration": 2400}, [1300.0, 1100.0], id="two-long-tracks"),
    # A copy lacking most tracks: few files, but each a track's length.
    pytest.param({"tracks_count": 27, "duration": 6129}, [240.0, 210.0], id="an-incomplete-copy"),
    # One long track among the files of a short release isn't the files' mean.
    pytest.param({"tracks_count": 12, "duration": 3000}, [250.0, 240.0, 230.0, 260.0, 900.0], id="one-long-track-of-5"),
    # Nothing to judge by.
    pytest.param({"tracks_count": 27, "duration": 0}, [2533.0], id="no-duration"),
    pytest.param({"tracks_count": 0, "duration": 6129}, [2533.0], id="no-track-count"),
    pytest.param({"tracks_count": 27, "duration": 6129}, [2533.0, 0.0], id="a-length-unread"),
])
def test_long_files_that_are_tracks_pass(record, lengths) -> None:
    claimed = [albums.Claimed(f"T{i}", n) for i, n in enumerate(lengths)]
    assert albums.disc_images(record, claimed) is None
    assert albums.not_tracks(record, claimed) is None


def test_a_disc_image_tagged_with_a_wanted_title_is_refused_too() -> None:
    """homelab#2688: holds_none passes an image whose title is a wanted track's."""
    record = greatest().albums["a0"]
    claimed = [albums.Claimed("You Should Be Dancing", 2533.0), albums.Claimed("More Than A Woman", 2533.0)]
    assert not albums.holds_none(record, [c.title for c in claimed])
    assert albums.not_tracks(record, claimed).endswith("unsplit disc images")


def test_an_incomplete_copy_is_kept_and_the_same_edition_grabbed_again(roots, caplog) -> None:
    state = ready_to_die()
    retired = []
    identity = {"mb_albumid": "cd94", "album": "Ready to Die", "missing": 1}
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=RTD[:-1], retired=retired, identity=identity)
    record = state.albums["a0"]
    assert status == albums.WANTED and record["blocklist"] == ["r1"] and record["attempts"] == 1
    best = record["best_copy"]
    assert (best["guid"], best["title"], best["missing"]) == ("r1", "The_Notorious_BIG-Ready_To_Die-CD-FLAC-1994", 1)
    assert best["release"].startswith("r1@")
    assert record["edition"] == []  # the CD names no edition: only another plain copy replaces it
    assert retired == [(best["release"], None)]  # kept for now; older copies go
    assert "[INCOMPLETE]" in caplog.text

    # The next copy of that edition is whole: it is the album, the incomplete one goes.
    record.update(status=albums.GRABBED, nzo_id="nzo2", candidate={"guid": "r2", "title": "BIG-Ready_To_Die-CD-1994"})
    (roots[0] / "album" / "Two").mkdir(parents=True)
    (roots[0] / "album" / "Two" / "01.flac").write_bytes(b"x")
    status, _, _ = run_complete(state, albums.Completion("nzo2", True, "album/Two"), roots, titles=RTD,
                                retired=retired, identity={"mb_albumid": "cd94", "album": "Ready to Die",
                                                           "missing": 0})
    assert status == albums.IMPORTED and retired[-1][0].startswith("r2@")
    assert "best_copy" not in record and "edition" not in record


def test_every_copy_incomplete_keeps_the_most_complete(roots, caplog) -> None:
    state = ready_to_die()
    record = state.albums["a0"]
    record.update(attempts=albums.MAX_ATTEMPTS - 1, blocklist=["r0"],
                  best_copy={"guid": "r0", "title": "older", "missing": 3})
    retired = []
    with caplog.at_level("INFO", logger="music_fetch.albums"):
        status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                    titles=RTD, retired=retired, identity={"album": "Ready to Die", "missing": 1})
    assert status == albums.IMPORTED and retired[0][0].startswith("r1@")  # r1 lacks less: r0 goes
    assert "lacks 1 track(s) of its own release" in caplog.text

    # A worse copy than the one kept: it goes instead.
    state = ready_to_die()
    state.albums["a0"]["best_copy"] = {"guid": "r0", "title": "older", "missing": 1}
    retired = []
    (roots[0] / "album" / "Artist-Album-FLAC").mkdir(parents=True)
    (roots[0] / "album" / "Artist-Album-FLAC" / "01.flac").write_bytes(b"x")
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, titles=RTD,
                 retired=retired, identity={"album": "Ready to Die", "missing": 2})
    assert retired == [("r0", None)] and state.albums["a0"]["best_copy"]["guid"] == "r0"


def _retry(state, roots, retired, guid, job, identity):
    """The album's next grab, *guid*, imported from *job* as *identity*."""
    record = state.albums["a0"]
    record.update(status=albums.GRABBED, nzo_id=f"nzo-{guid}", candidate={"guid": guid, "title": f"BIG-{job}"})
    (roots[0] / "album" / job).mkdir(parents=True)
    (roots[0] / "album" / job / "01.flac").write_bytes(b"x")
    status, _, _ = run_complete(state, albums.Completion(f"nzo-{guid}", True, f"album/{job}"), roots,
                                titles=RTD[:-1], retired=retired, identity=identity)
    return status


def test_a_retry_lacking_the_same_tracks_settles_the_album(roots, recorded) -> None:
    """homelab#2593: Destiny's Child's PERFECT, REPACK and PERFECT-1 all lacked
    the same track.  The first retry still happens; once it lacks the same
    tracks, the edition lacks them, and the kept copy is the album."""
    state = ready_to_die()
    retired = []
    identity = {"mb_albumid": "cd94", "album": "Ready to Die", "missing": 1, "lacking": ["1-17"]}
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                titles=RTD[:-1], retired=retired, identity=identity)
    record = state.albums["a0"]
    assert status == albums.WANTED  # the first retry still happens
    assert record["best_copy"]["lacking"] == ["1-17"] and record["best_copy"]["mb_albumid"] == "cd94"
    kept = record["best_copy"]["release"]

    status = _retry(state, roots, retired, "r2", "Two", dict(identity))
    assert status == albums.IMPORTED and "best_copy" not in record and "edition" not in record
    assert retired[-1] == (kept, None)  # the retry goes, the first copy stays
    assert record["blocklist"] == ["r1", "r2"]
    (incomplete, _, ikw), (done, message, dkw) = recorded[-2:]
    assert incomplete == "import_incomplete" and ikw["data"]["same_gap"] is True
    assert ikw["data"]["lacking"] == ["1-17"]
    assert done == "import_done" and "lacks the same 1 track(s)" in message and "the edition lacks them" in message
    assert dkw["data"]["why"] == "edition lacks the same tracks"
    assert dkw["data"]["kept"] == "The_Notorious_BIG-Ready_To_Die-CD-FLAC-1994"
    assert dkw["data"]["lacking"] == ["1-17"] and dkw["data"]["missing"] == 1
    assert (dkw["data"]["found"], dkw["data"]["total"]) == albums.titles_found(record, RTD[:-1])  # homelab#2662


def test_a_retry_lacking_other_tracks_of_the_same_count_retries_again(roots, recorded) -> None:
    """Another track gone is a broken upload, not the edition: the next copy may fill it."""
    state = ready_to_die()
    retired = []
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, titles=RTD[:-1],
                 retired=retired, identity={"mb_albumid": "cd94", "album": "Ready to Die", "missing": 1,
                                            "lacking": ["1-17"]})
    status = _retry(state, roots, retired, "r2", "Two",
                    {"mb_albumid": "cd94", "album": "Ready to Die", "missing": 1, "lacking": ["1-3"]})
    record = state.albums["a0"]
    assert status == albums.WANTED and record["best_copy"]["guid"] == "r1" and record["attempts"] == 2
    assert recorded[-1][2]["data"]["same_gap"] is False


def test_a_retry_lacking_fewer_tracks_is_kept_and_retries_again(roots, recorded) -> None:
    state = ready_to_die()
    retired = []
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, titles=RTD[:-1],
                 retired=retired, identity={"mb_albumid": "cd94", "album": "Ready to Die", "missing": 2,
                                            "lacking": ["1-3", "1-17"]})
    status = _retry(state, roots, retired, "r2", "Two",
                    {"mb_albumid": "cd94", "album": "Ready to Die", "missing": 1, "lacking": ["1-17"]})
    record = state.albums["a0"]
    assert status == albums.WANTED and record["attempts"] == 2
    best = record["best_copy"]
    assert best["guid"] == "r2" and best["missing"] == 1 and best["lacking"] == ["1-17"]
    assert retired[-1] == (best["release"], None)  # the better copy stays, the first goes
    assert "kept for now" in recorded[-1][1]


def test_a_retry_lacking_as_many_tracks_settles_when_positions_are_unknown(roots, recorded) -> None:
    """A copy kept before #2593 records no positions: the same count is the same gap."""
    state = ready_to_die()
    record = state.albums["a0"]
    record.update(attempts=1, blocklist=["r0"], edition=[],
                  best_copy={"guid": "r0", "release": "r0@1000", "title": "older", "missing": 1})
    retired = []
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                titles=RTD[:-1], retired=retired,
                                identity={"mb_albumid": "cd94", "album": "Ready to Die", "missing": 1,
                                          "lacking": ["1-17"]})
    assert status == albums.IMPORTED and retired == [("r0@1000", None)]
    assert recorded[-1][2]["data"]["why"] == "edition lacks the same tracks"


def test_same_gap_compares_positions_of_one_release_else_counts() -> None:
    kept = {"missing": 2, "mb_albumid": "cd94", "lacking": ["1-3", "1-17"]}
    assert albums.same_gap(kept, {"missing": 2, "mb_albumid": "cd94", "lacking": ["1-17", "1-3"]})
    assert not albums.same_gap(kept, {"missing": 2, "mb_albumid": "cd94", "lacking": ["1-3", "1-9"]})
    # Another MusicBrainz release numbers its tracks its own way: only the count compares.
    assert albums.same_gap(kept, {"missing": 2, "mb_albumid": "lp94", "lacking": ["2-1", "2-2"]})
    assert not albums.same_gap(kept, {"missing": 1})
    assert albums.same_gap({"missing": 1}, {"missing": 1, "mb_albumid": "cd94", "lacking": ["1-1"]})


def test_a_repost_of_the_kept_copy_is_not_another_copy(recorded) -> None:
    """homelab#2593: PERFECT then PERFECT-1, FiXIE then FiXIE-1, OBZEN then OBZEN-FTP."""
    state = wanted_state()
    record = state.albums["a0"]
    record.update(edition=["remaster"], blocklist=["r0"],
                  best_copy={"guid": "r0", "title": "Artist-Album-REMASTERED-FLAC-PERFECT", "missing": 1})
    prowlarr, sab = fakes([release("r2", "Artist-Album-REMASTERED-FLAC-PERFECT-1"),
                           release("r3", "Artist-Album-REMASTERED-FLAC-PERFECT")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.IMPORTED and "best_copy" not in record
    sab.add_url.assert_not_called()
    kind, message, kw = recorded[-1]
    assert kind == "import_done" and "(2 repost(s) of it skipped)" in message
    assert kw["data"]["why"] == "no other copy of the edition" and kw["data"]["reposts"] == 2

    # A REPACK is another upload: it gets its chance.
    state = wanted_state()
    record = state.albums["a0"]
    record.update(edition=["remaster"], blocklist=["r0"],
                  best_copy={"guid": "r0", "title": "Artist-Album-REMASTERED-FLAC-PERFECT", "missing": 1})
    prowlarr, sab = fakes([release("r2", "Artist-Album-REMASTERED-FLAC-PERFECT-1"),
                           release("r4", "Artist-Album-REMASTERED-REPACK-FLAC-PERFECT")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.GRABBED and record["candidate"]["guid"] == "r4"


def test_an_unmatched_file_in_a_complete_release_is_not_missing(roots) -> None:
    """A file beets can't match is imported as it is (import_rest) and counts for nothing."""
    state = ready_to_die()
    rest = []
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                titles=RTD, rest=rest,
                                identity={"album": "Ready to Die", "missing": 0, "unmatched": 1})
    assert status == albums.IMPORTED and rest == [("keep", "Artist-Album-FLAC")]


def test_no_more_copies_of_the_edition_keeps_the_incomplete_one() -> None:
    state = wanted_state()
    record = state.albums["a0"]
    record.update(edition=["remaster"], best_copy={"guid": "r0", "title": "Artist-Album-REMASTERED", "missing": 1},
                  blocklist=["r0"])
    prowlarr, sab = fakes([release("r2", "Artist-Album-WEB-FLAC-2020")])  # another edition only
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, r: True, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.IMPORTED and "best_copy" not in record
    sab.add_url.assert_not_called()


def test_a_copy_of_the_same_edition_replaces_the_incomplete_one() -> None:
    state = wanted_state()
    record = state.albums["a0"]
    record.update(edition=["remaster"], best_copy={"guid": "r0", "title": "Artist-Album-REMASTERED", "missing": 1},
                  blocklist=["r0"])
    prowlarr, sab = fakes([release("r2", "Artist-Album-WEB-FLAC-2020"),
                           release("r3", "Artist-Album-REMASTERED-WEB-FLAC-2020")])
    # The library "has" the album through the kept copy: that doesn't stop the search.
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, r: True, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.GRABBED and record["candidate"]["guid"] == "r3"


def test_reset_reimport_starts_over_from_one_release(monkeypatch) -> None:
    """The operator's reset of an album mixed from several releases (#279)."""
    judged_blocklist(monkeypatch)
    state = grabbed_state()
    record = state.albums["a0"]
    record.update(status=albums.IMPORTED, attempts=2, blocklist=["r0", "r1"], gaps=["s2"],
                  rejected_tracks={"later": ["s2"]}, filled_at="2026-10-11T00:00:00+00:00")
    _, _, after = albums.reset_album(state, "Album", reimport=True)
    assert after["status"] == albums.WANTED and after["blocklist"] == [] and after["attempts"] == 0
    assert after["reimport"] is True and "gaps" not in after and "filled_at" not in after
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, r: True, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.GRABBED  # grabbed although the library "has" it


# ---------------------------------------------------------------------------
# Automatic reimport of mixed albums (#288)
# ---------------------------------------------------------------------------


def test_hold_lines_are_holds_not_search_overrides(tmp_path: Path) -> None:
    conf = tmp_path / "album-overrides.conf"
    conf.write_text("5glyphAlbumId  webdings four tet\nhold 3SpeakingInTongues  # Speaking in Tongues\n"
                    "hold 4Other  Other album\n", encoding="utf-8")
    assert albums.load_overrides(conf) == {"5glyphAlbumId": "webdings four tet"}
    assert albums.load_holds(conf) == {"3SpeakingInTongues", "4Other"}
    assert albums.load_holds(tmp_path / "absent.conf") == set()


def _mixed_state(n: int) -> State:
    state = State()
    for i in range(n):
        state.albums[f"K{i}"] = {"artist": "Artist", "name": f"Album {i}", "status": albums.IMPORTED,
                                 "blocklist": ["old"], "attempts": 2, "playlists": {"keep": []},
                                 "candidate": {"guid": "old"}, "spotify_album_ids": [f"K{i}"]}
    return state


def _all_mixed(key, record):
    return ["1 spotdl track(s) on the album"] if record.get("status") == albums.IMPORTED else []


def test_auto_reimport_resets_a_few_mixed_albums_a_day(caplog) -> None:
    state = _mixed_state(5)
    result = albums.TickResult()
    with caplog.at_level("INFO"):
        albums.auto_reimport(state, Settings(mode="on"), _all_mixed, set(), result, now=lambda: NOW)
    assert result.reimported == 3 and state.used("reimport", NOW) == 3
    assert state.mixed == ["K0", "K1", "K2", "K3", "K4"]
    for key in ("K0", "K1", "K2"):
        record = state.albums[key]
        assert record["status"] == albums.WANTED and record["reimport"] and record["blocklist"] == []
        assert record["attempts"] == 0 and record["auto_reimported_at"]
    assert state.albums["K3"]["status"] == albums.IMPORTED
    assert caplog.text.count("[AUTORESET]") == 3
    assert "[AUTORESET] Artist — Album 0 (K0): 1 spotdl track(s) on the album; reimporting" in caplog.text
    # The next day's budget takes the rest; the reset ones aren't mixed while they reimport.
    later = NOW + timedelta(days=1, minutes=1)
    albums.auto_reimport(state, Settings(mode="on"), _all_mixed, set(), result, now=lambda: later)
    assert state.mixed == ["K3", "K4"] and state.albums["K4"]["status"] == albums.WANTED


def test_auto_reimport_skips_held_and_already_reimported_albums() -> None:
    state = _mixed_state(3)
    state.albums["K1"]["auto_reimported_at"] = "2026-10-01T00:00:00+00:00"  # its reimport left it mixed
    result = albums.TickResult()
    albums.auto_reimport(state, Settings(mode="on"), _all_mixed, {"K0"}, result, now=lambda: NOW)
    assert result.reimported == 1 and state.albums["K2"]["status"] == albums.WANTED
    assert state.albums["K0"]["status"] == state.albums["K1"]["status"] == albums.IMPORTED
    assert state.mixed == ["K0", "K1", "K2"]  # counted before the resets


def test_auto_reimport_off_or_dry_run_only_counts() -> None:
    for settings in (Settings(mode="on", auto_reimports_per_day=0), Settings(mode="dry-run")):
        state = _mixed_state(2)
        albums.auto_reimport(state, settings, _all_mixed, set(), albums.TickResult(), now=lambda: NOW)
        assert state.mixed == ["K0", "K1"]
        assert all(r["status"] == albums.IMPORTED for r in state.albums.values())


def test_auto_reimport_stays_within_the_grab_budget() -> None:
    state = _mixed_state(3)
    for _ in range(16):
        state.record("grab", NOW)
    result = albums.TickResult()
    albums.auto_reimport(state, Settings(mode="on", grabs_per_day=18), _all_mixed, set(), result, now=lambda: NOW)
    assert result.reimported == 2  # 16 grabs + 2 resets waiting for theirs fill the 18


LP = release("lp", "Talking Heads - Stop Making Sense 1984")
SPECIAL = release("se", "Talking Heads - Stop Making Sense Special Edition 1999")
DELUXE = release("dx", "Talking Heads - Stop Making Sense Remastered Deluxe 2023")


def _stop_making_sense() -> State:
    """Stop Making Sense on 10-13 (#305): the 1984 LP and the 1999 Special Edition
    failed for it on 10-08, the 2023 Deluxe imported short of Spotify's tracklist."""
    state = State()
    state.albums["4FR8Z6TvIsC56NLyNomNRE"] = {
        "artist": "Talking Heads", "name": "Stop Making Sense", "status": albums.IMPORTED,
        "tracks_count": 16, "playlists": {"albums": [[f"Song {i}", "Talking Heads"] for i in range(16)]},
        "blocklist": ["lp", "se"], "attempts": 3, "candidate": {"guid": "dx"}, "gaps": ["s1", "s2"],
    }
    return state


def test_auto_reimport_never_grabs_a_release_that_failed_for_the_album(caplog) -> None:
    """#305: the 10-13 [AUTORESET] cleared the whole blocklist and grabbed the
    1984 LP, which had [FAIL]ed for the album on 10-08."""
    state = _stop_making_sense()
    record = state.albums["4FR8Z6TvIsC56NLyNomNRE"]
    albums.auto_reimport(state, Settings(mode="on"), _all_mixed, set(), albums.TickResult(), now=lambda: NOW)
    assert record["reimport"] and record["attempts"] == 0
    assert record["blocklist"] == ["lp", "se"]  # only the last release, the one imported, left it
    prowlarr, sab = fakes([LP, SPECIAL, DELUXE])
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, r: True, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.GRABBED and record["candidate"]["guid"] == "dx"


def test_operator_reimport_clears_the_releases_judged_for_what_they_held(monkeypatch) -> None:
    judged_blocklist(monkeypatch)
    state = _stop_making_sense()
    _, _, after = albums.reset_album(state, "Stop Making Sense", reimport=True)
    assert after["blocklist"] == []


def test_auto_reimport_with_no_release_left_keeps_the_album(caplog) -> None:
    """#305: every release failed for it before; the album it has stays, rather
    than going missing and to spotdl."""
    state = _stop_making_sense()
    record = state.albums["4FR8Z6TvIsC56NLyNomNRE"]
    record["candidate"] = {"guid": "lp"}  # the last release is blocklisted too
    record["blocklist"] = ["lp", "se", "dx"]
    albums.auto_reimport(state, Settings(mode="on"), _all_mixed, set(), albums.TickResult(), now=lambda: NOW)
    prowlarr, sab = fakes([SPECIAL, DELUXE])
    with caplog.at_level("INFO"):
        top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, r: True, albums.TickResult(), now=lambda: NOW)
    assert record["status"] == albums.IMPORTED and "reimport" not in record
    assert "[STAYS] Talking Heads — Stop Making Sense: 2 result(s), no release left to reimport" in caplog.text
    assert "(2 blocklisted); rejected: 2 blocklisted; closest:" in caplog.text
    assert "the album stays as it is" in caplog.text
    sab.add_url.assert_not_called()
    albums.fallbacks(state, lambda playlist, tracks: tracks)
    assert record["status"] == albums.IMPORTED  # nothing goes to spotdl
    # Still mixed, and not reset again: the operator decides.
    albums.auto_reimport(state, Settings(mode="on"), _all_mixed, set(), albums.TickResult(),
                         now=lambda: NOW + timedelta(days=2))
    assert state.mixed == ["4FR8Z6TvIsC56NLyNomNRE"] and record["status"] == albums.IMPORTED


def test_auto_reimport_env_setting(monkeypatch) -> None:
    monkeypatch.setenv("ALBUM_AUTO_REIMPORTS_PER_DAY", "0")
    assert Settings.from_env().auto_reimports_per_day == 0
    monkeypatch.delenv("ALBUM_AUTO_REIMPORTS_PER_DAY")
    assert Settings.from_env().auto_reimports_per_day == 3


def test_tick_resets_mixed_albums_before_the_top_up_and_pushes_the_counts(tmp_path: Path) -> None:
    seed(_mixed_state(1))
    prowlarr, sab = fakes([])
    with patch.object(albums, "_push") as push, patch.object(albums, "refresh_playlists"), \
            patch.object(albums, "lost_completions", return_value=[]), \
            patch.object(albums, "top_up") as top:
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"),
             mixed=_all_mixed)
    assert top.call_args.args[0].albums["K0"]["reimport"]
    body = push.call_args.args[0]
    assert "music_albums_mixed 1" in body and "music_albums_auto_reimports_24h 1" in body
    assert State.load().mixed == ["K0"]


def _tick_pushes(push) -> list[str]:
    return [c.args[0] for c in push.call_args_list if c.args[1] == "music_albums_tick"]


def test_a_tick_pushes_its_own_group_that_imports_never_overwrite(tmp_path: Path) -> None:
    """homelab#2626: an import pushes job music_albums too, so the tick's own
    group is what shows a tick ran (and how), however many imports ran since."""
    prowlarr, sab = fakes([])
    with patch.object(albums, "_push") as push, patch.object(albums, "refresh_playlists"), \
            patch.object(albums, "lost_completions", return_value=[]), patch.object(albums, "top_up"):
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"))
    [body] = _tick_pushes(push)
    assert "music_albums_tick_success 1" in body
    assert "music_albums_tick_timestamp_seconds " in body
    assert push.call_args.args[1] == "music_albums"  # the counts stay the last push

    with patch.object(albums, "_push") as push:
        albums.push_metrics(State(), True)
    assert not _tick_pushes(push)


def test_a_failed_tick_pushes_its_failure_to_its_own_group(tmp_path: Path) -> None:
    prowlarr, sab = fakes([])
    with patch.object(albums, "_push") as push, \
            patch.object(albums, "refresh_playlists", side_effect=RuntimeError("Spotify down")), \
            pytest.raises(RuntimeError):
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"))
    [body] = _tick_pushes(push)
    assert "music_albums_tick_success 0" in body


def test_a_tick_skipped_for_a_database_outage_pushes_a_failed_tick(tmp_path: Path) -> None:
    prowlarr, sab = fakes([])

    def down():
        raise statedb.Unavailable("the music database is unreachable")

    with patch.object(albums, "_push") as push, patch.object(albums.State, "load", side_effect=down):
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"))
    [body] = _tick_pushes(push)
    assert "music_albums_tick_success 0" in body


def test_tick_grabs_even_when_the_mixed_hook_fails(tmp_path: Path) -> None:
    prowlarr, sab = fakes([])

    def broken(key, record):
        raise RuntimeError("library locked")

    seed(_mixed_state(1))
    with patch.object(albums, "refresh_playlists"), patch.object(albums, "top_up") as top:
        tick([], FakeSpotify("s", []), prowlarr, sab, never_have, Settings(mode="on"),
             mixed=broken)
    top.assert_called_once()


# ---------------------------------------------------------------------------
# Events (homelab#2413)
# ---------------------------------------------------------------------------

RG = "6e0a6c2a-2d38-3d3c-9d38-4f0c2b5b7a11"


@pytest.fixture
def recorded(monkeypatch):
    """The events albums records: ``(kind, message, kwargs)``."""
    calls = []
    monkeypatch.setattr(albums.events, "record", lambda kind, message, **kw: calls.append((kind, message, kw)))
    return calls


def test_grab_records_an_event(recorded) -> None:
    state = wanted_state()
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    (kind, message, kw), = recorded
    assert kind == "grab" and message == "[GRAB] Artist — Album → Artist-Album-WEB-FLAC-2020 (60 MB)"
    assert kw["source"] == "albums" and kw["spotify_album_id"] == "a0" and kw["release_group"] is None
    assert kw["data"]["album"] == "Artist — Album" and kw["data"]["guid"] == "r1"


def test_a_reimport_is_still_a_reimport_when_retire_runs(roots) -> None:
    """release.retire reads the flag (homelab#2662): _done clears it, after the retire."""
    state = grabbed_state()
    state.albums["a0"]["reimport"] = True
    seen = []
    complete_root, inbox, quarantine = roots
    status = albums.complete(
        state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), lambda folder: None,
        lambda playlist, since, key, guid, job: [albums.Claimed(t[0])
                                                 for t in albums.album_tracks(state.albums["a0"])],
        add_source=lambda *_: None, tag_ids=lambda *_: None,
        retire=lambda key, record, keep, drop: seen.append(record.get("reimport")) or 0,
        identify=lambda folder: None, complete_root=complete_root, inbox_root=inbox, quarantine_root=quarantine)
    assert status == albums.IMPORTED and seen == [True]
    assert "reimport" not in state.albums["a0"]


def test_import_done_carries_the_release_group_identify_found(roots, recorded) -> None:
    state = grabbed_state()
    identity = {"missing": 0, "album": "Album", "mb_albumid": "mb1", "mb": {"mb_releasegroupid": RG}}
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots, identity=identity)
    (kind, message, kw), = recorded
    assert kind == "import_done" and message.startswith("[DONE] Artist — Album: 2 file(s) from ")
    assert kw["release_group"] == RG and kw["spotify_album_id"] == "a0"


def test_import_done_carries_the_release_check_and_the_files_imported_as_they_are(roots, recorded) -> None:
    """homelab#2590: [RELEASE] and [REST] are the import event's data, not log lines."""
    identity = {"missing": 0, "unmatched": 1, "tracks": 2, "album": "Album", "mb_albumid": "mb1",
                "files": 3, "distance": 0.1, "mb": {"mb_releasegroupid": RG}}
    run_complete(grabbed_state(), albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                 identity=identity, as_is=1)
    (kind, _, kw), = recorded
    assert kind == "import_done"
    assert kw["data"]["identified"] == {"mb_albumid": "mb1", "album": "Album", "tracks": 2, "missing": 0,
                                        "unmatched": 1}
    assert kw["data"]["as_is"] == 1


def test_a_release_musicbrainz_does_not_know_says_so_in_its_failure(roots, recorded) -> None:
    """homelab#2590: [NOMB] is identified null.  A job beets imported nothing of (album 1550's
    one .mp4) records what the check found too."""
    run_complete(grabbed_state(), albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                 have_result=False, identity=None)
    (kind, message, kw), = recorded
    assert kind == "failure" and "beets imported none of its files" in message
    assert kw["data"]["identified"] is None and kw["data"]["as_is"] == 0


def test_a_failed_download_records_no_release_check(roots, recorded) -> None:
    run_complete(grabbed_state(), albums.Completion("nzo1", False, "album/Artist-Album-FLAC", "CRC error"), roots)
    (kind, _, kw), = recorded
    assert kind == "failure"
    assert "identified" not in kw["data"] and "as_is" not in kw["data"]


def test_import_done_says_how_many_titles_it_found(roots, recorded) -> None:
    """homelab#2662: a release of a 2-track album holding one of its titles is [DONE], and says so."""
    state = grabbed_state()
    status, _, _ = run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                                titles=["One", "Else"])
    assert status == albums.IMPORTED
    (kind, message, kw), = recorded
    assert kind == "import_done" and "1 of Spotify's 2 titles not in this release" in message
    assert (kw["data"]["found"], kw["data"]["total"]) == (1, 2)


def test_wrong_release_records_import_wrong_and_a_failure(roots, recorded) -> None:
    state = grabbed_state(playlists={"later": [[t, "Artist"] for t in ("One", "Two", "Three", "Four")]})
    state.albums["a0"]["tracks_count"] = 4
    run_complete(state, albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                 titles=["Else"], identity={"missing": 0, "mb": {"mb_releasegroupid": RG}})
    kinds = [k for k, _, _ in recorded]
    assert kinds == ["import_wrong", "failure"]
    # The other album's release group is not this album's.
    assert all(kw["release_group"] is None for _, _, kw in recorded)
    assert recorded[1][2]["data"]["gave_up"] is False
    assert [kw["data"]["guid"] for _, _, kw in recorded] == ["r1", "r1"]  # the blocklist's join (homelab#2661)


def test_incomplete_copy_records_import_incomplete(roots, recorded) -> None:
    identity = {"missing": 1, "album": "Album", "mb_albumid": "mb1", "mb": {"mb_releasegroupid": RG}}
    run_complete(grabbed_state(), albums.Completion("nzo1", True, "album/Artist-Album-FLAC"), roots,
                 identity=identity)
    (kind, message, kw), = recorded
    assert kind == "import_incomplete" and "kept for now" in message and kw["release_group"] == RG
    assert kw["data"]["guid"] == "r1"


def test_lost_job_records_import_lost(roots, recorded) -> None:
    run_complete(grabbed_state(), albums.Completion("nzo1", True, "album/Gone"), roots)
    assert [k for k, _, _ in recorded] == ["import_lost"]


def test_giving_up_records_a_final_failure(roots, recorded) -> None:
    state = grabbed_state()
    state.albums["a0"]["attempts"] = albums.MAX_ATTEMPTS - 1
    run_complete(state, albums.Completion("nzo1", False, "album/Artist-Album-FLAC"), roots, have_result=False)
    (kind, message, kw), = recorded
    assert kind == "failure" and "gave up after" in message and kw["data"]["gave_up"] is True
    assert kw["data"]["guid"] == "r1"


def test_fallback_and_filled_record_events(recorded) -> None:
    state = fallback_state(albums.MISSING, {"later": [["T1", "Artist", "s1"]]})
    library: set[str] = set()
    missing = lambda pl, ts: [t for t in ts if t[2] not in library]  # noqa: E731
    albums.fallbacks(state, missing, lambda key: [album_song(1)])
    library.add("s1")
    albums.fallbacks(state, missing, lambda key: [album_song(1)])
    assert [k for k, _, _ in recorded] == ["fallback", "filled"]
    assert recorded[0][1] == "[FALLBACK] Artist — Album: 1 track(s) left to spotdl (missing)"


def test_mixed_is_recorded_when_an_album_turns_mixed_not_every_tick(recorded) -> None:
    state = _mixed_state(2)
    state.mixed = ["K0"]  # mixed at the last tick already
    albums.auto_reimport(state, Settings(mode="off"), _all_mixed, set(), albums.TickResult(), now=lambda: NOW)
    assert [(k, kw["spotify_album_id"]) for k, _, kw in recorded] == [("mixed", "K1")]


def test_autoreset_records_an_event(recorded) -> None:
    state = _mixed_state(1)
    state.mixed = ["K0"]
    albums.auto_reimport(state, Settings(mode="on"), _all_mixed, set(), albums.TickResult(), now=lambda: NOW)
    (kind, message, kw), = recorded
    assert kind == "autoreset"
    assert message == "[AUTORESET] Artist — Album 0 (K0): 1 spotdl track(s) on the album; reimporting"


def test_a_local_files_album_key_is_no_spotify_id(recorded) -> None:
    albums._event("grab", "Artist/Album", {"artist": "Artist", "name": "Album"}, "m")
    (_, _, kw), = recorded
    assert kw["spotify_album_id"] is None and kw["data"]["key"] == "Artist/Album"


# ---------------------------------------------------------------------------
# homelab#2590: every change to an album record is an event
# ---------------------------------------------------------------------------


def test_a_miss_is_an_event_with_why(recorded) -> None:
    state = wanted_state()
    prowlarr, sab = fakes([release("r1", "Artist-Other-WEB-FLAC-2020")])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    (kind, message, kw), = recorded
    assert kind == "search_miss" and message.startswith("[MISS] Artist — Album: 1 result(s), none match")
    assert kw["once_hours"] == albums.MISS_EVENT_HOURS
    assert kw["data"]["why"].startswith("rejected: 1 album words") and kw["data"]["results"] == 1
    assert kw["data"]["queries"] == ["artist album"] and kw["data"]["status"] == albums.MISSING


def test_a_tour_release_is_a_miss_that_says_so(recorded) -> None:
    """homelab#2604: album 375 took the live Tour 84-85 box set for the studio
    album; now it is a miss, and the search_miss data names the rule."""
    state = one_album("Bruce Springsteen", "Born In The U.S.A.", tracks_count=12, duration=2805,
                      album_type="album")
    title = "Bruce Springsteen-The Born in the U.S.A. Tour 84-85-16BIT-WEB-FLAC-2024-ENViED"
    tour = release("r1", title)
    tour.size = 660_643_844
    prowlarr, sab = fakes([tour])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    sab.add_url.assert_not_called()
    assert state.albums["a0"]["status"] == albums.MISSING
    (kind, message, kw), = [c for c in recorded if c[0] == "search_miss"]
    assert kw["data"]["why"] == f'rejected: 1 other release; closest: "{title}" (other release: tour)'


def test_a_failed_grab_is_a_failure_not_given_up(recorded) -> None:
    state = wanted_state()
    prowlarr, sab = fakes()
    prowlarr.nzb_location.side_effect = RuntimeError("404")
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    (kind, message, kw), = recorded
    assert kind == "failure" and message.startswith("[ERR] Artist — Album: grab of Artist-Album-WEB-FLAC-2020 failed")
    assert kw["data"]["what"] == "grab" and kw["data"]["gave_up"] is False and kw["data"]["reason"] == "404"
    assert kw["data"]["guid"] == state.albums["a0"]["blocklist"][0]


def test_have_and_nowords_are_status_changes_once(recorded) -> None:
    state = wanted_state()
    prowlarr, sab = fakes()
    top_up(state, Settings(mode="on"), prowlarr, sab, lambda key, r: True, albums.TickResult(), now=lambda: NOW)
    (kind, message, kw), = recorded
    assert kind == "status_changed" and message.startswith("[HELD] Artist — Album")
    assert (kw["data"]["from"], kw["data"]["to"]) == (albums.WANTED, albums.HAVE)
    recorded.clear()
    state = one_album(GLYPH_ARTIST, GLYPH_TITLE, key="5glyphAlbumId")
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW)
    (kind, message, kw), = recorded
    assert kind == "status_changed" and message.startswith("[NOWORDS] 5glyphAlbumId:")
    assert (kw["data"]["from"], kw["data"]["to"], kw["data"]["why"]) == (albums.WANTED, albums.MISSING,
                                                                         "no search words")
    recorded.clear()
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(),
           now=lambda: NOW + albums.MISSING_RETRY)
    assert recorded == []  # missing again: no change


def test_a_settled_fallback_is_a_status_change(recorded) -> None:
    state = wanted_state()
    state.albums["a0"].update(status=albums.FALLBACK, fallback_from=albums.PARTIAL, fallback_tracks={"later": []})
    albums.fallbacks(state, lambda playlist, tracks: tracks)
    (kind, message, kw), = recorded
    assert kind == "status_changed" and message.startswith("[SETTLED] Artist — Album")
    assert (kw["data"]["from"], kw["data"]["to"]) == (albums.FALLBACK, albums.IMPORTED)


def test_an_album_playlist_record_queued_and_dropped_is_an_event(recorded) -> None:
    state = State()
    refresh_playlists(state, [("later", "url")], FakeSpotify("s1", [song("One", "A")]), albums.TickResult())
    refresh_playlists(state, [("later", "url")], FakeSpotify("s2", [song("One", "A")]), albums.TickResult())
    refresh_playlists(state, [("later", "url")], FakeSpotify("s3", []), albums.TickResult())
    assert [k for k, _, _ in recorded] == ["album_queued", "album_dropped"]
    assert recorded[0][1] == "[QUEUED] A Artist — Album: new album playlist record (on later)"
    assert recorded[1][1].startswith("[DROPPED] A Artist — Album: no album playlist holds it any more")
    assert state.albums == {}


def test_reset_and_requeue_record_an_event_on_apply_only(recorded, monkeypatch) -> None:
    state = grabbed_state()
    state.albums["a0"].update(status=albums.FAILED, attempts=3, blocklist=["r1"])
    seed(state)
    monkeypatch.delenv("PREFECT_API_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["music-album-reset", "Artist — Album"])
    albums.reset_main()
    assert recorded == []
    monkeypatch.setattr("sys.argv", ["music-album-reset", "Artist — Album", "--reimport", "--apply"])
    albums.reset_main()
    (kind, message, kw), = recorded
    assert kind == "reset" and message.startswith("[RESET] Artist — Album (") and message.endswith(
        "failed → wanted, to import again")
    assert kw["data"]["reimport"] is True
    assert kw["data"]["before"]["status"] == albums.FAILED and kw["data"]["after"]["status"] == albums.WANTED
    assert kw["data"]["before"]["attempts"] == 3 and kw["data"]["after"]["attempts"] == 0

    recorded.clear()
    seed(demoted_state())
    monkeypatch.setattr("sys.argv", ["music-album-requeue", "--since", "2026-10-10T22:00"])
    albums.requeue_main()
    assert recorded == []
    monkeypatch.setattr("sys.argv", ["music-album-requeue", "--since", "2026-10-10T22:00", "--apply"])
    albums.requeue_main()
    (kind, message, kw), = recorded
    assert kind == "requeued" and message.startswith("[REQUEUE] ")
    assert message.endswith("wanted, 1 track(s) off the spotdl queue")
    assert kw["data"]["fell_back_at"] == "2026-10-10T23:15:02+00:00" and kw["data"]["tracks"] == 1


# ---------------------------------------------------------------------------
# The album's other credited artists (homelab#2783)
# ---------------------------------------------------------------------------

APOLLO_ID = "1Km58i317Pm5bQR3wPHKcO"
APOLLO_NAME = "Apollo: Atmospheres And Soundtracks (Extended Edition)"
APOLLO_ARTISTS = ["Brian Eno", "Daniel Lanois", "Roger Eno"]
APOLLO_TITLE = ("Brian Eno With Daniel Lanois and Roger Eno-Apollo Atmospheres And Soundtracks-REMASTERED-16BIT-WEB-"
                "FLAC-2019-OBZEN")


def _apollo_state(**fields) -> State:
    """The issue's album as its wants record had it: the artist is Spotify's first album artist only."""
    record = {**statedb.new_record(APOLLO_ID, status=albums.WANTED, blocklist=[], origin=albums.WANTS,
                                   name=APOLLO_NAME, artist="Brian Eno", tracks_count=23, album_type="album",
                                   duration=5640, playlists={"calm": [["Capsule", "Brian Eno", "t1", None, 2, 2]]}),
              **fields}
    return State(albums={APOLLO_ID: record})


def _sized(title: str, guid: str = "obzen", seconds: int = 5640) -> Release:
    from music_fetch.usenet import size_range  # noqa: PLC0415

    low, high = size_range(0, seconds)
    return Release(guid=guid, title=title, size=(low + high) // 2, indexer_id=1,
                   download_url=f"http://prowlarr/1/download?id={guid}", categories=[3040])


def test_apollo_is_grabbed_once_the_tick_reads_its_spotify_artists(caplog) -> None:
    """The issue's [MISS], end to end: the search finds the right release, the tick reads the
    Spotify album's artists, and the release crediting Daniel Lanois and Roger Eno is grabbed."""
    state = _apollo_state()
    prowlarr, sab = fakes([_sized(APOLLO_TITLE)])
    spotify = FakeSpotify("s", [], artists={APOLLO_ID: APOLLO_ARTISTS})
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW,
           overrides={}, album_artists=spotify.album_artists)
    record = state.albums[APOLLO_ID]
    assert spotify.artist_reads == [APOLLO_ID]
    assert record["artists"] == APOLLO_ARTISTS and record["artists_of"] == APOLLO_ID
    assert record["status"] == albums.GRABBED and record["candidate"]["title"] == APOLLO_TITLE
    # The query is the record's artist and name, as before.
    assert record["query"] == "brian eno apollo atmospheres and soundtracks"


def test_apollo_without_its_artists_is_the_issues_miss(caplog) -> None:
    caplog.set_level("INFO", logger="music_fetch.albums")
    state = _apollo_state()
    prowlarr, sab = fakes([_sized(APOLLO_TITLE)])
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW, overrides={})
    assert state.albums[APOLLO_ID]["status"] == albums.MISSING
    assert "leftover words: with daniel lanois roger" in caplog.text


def test_an_artist_the_album_doesnt_credit_is_still_refused(caplog) -> None:
    """Spotify credits Daniel Lanois only: a release naming Roger Eno too names someone else."""
    caplog.set_level("INFO", logger="music_fetch.albums")
    state = _apollo_state()
    prowlarr, sab = fakes([_sized(APOLLO_TITLE)])
    spotify = FakeSpotify("s", [], artists={APOLLO_ID: ["Brian Eno", "Daniel Lanois"]})
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW,
           overrides={}, album_artists=spotify.album_artists)
    assert state.albums[APOLLO_ID]["status"] == albums.MISSING
    assert "leftover words: with daniel lanois roger" in caplog.text


def test_an_album_crediting_no_one_else_matches_as_before() -> None:
    state = wanted_state()
    orchestra = release("r2", "Artist With London Symphony Orchestra-Album-WEB-FLAC-2020-GRP")
    prowlarr, sab = fakes([orchestra, release()])
    spotify = FakeSpotify("s", [])  # Spotify credits the artist alone
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW,
           overrides={}, album_artists=spotify.album_artists)
    record = state.albums["a0"]
    assert record["artists"] == ["Artist"] and albums.plan("a0", record, {}).credits == ()
    assert record["candidate"]["guid"] == "r1"  # the orchestra's live album is still another release
    assert usenet_rejected(record, orchestra.title) == "leftover words"


def usenet_rejected(record: dict, title: str) -> str | None:
    """The rule the tick's matcher refuses *title* by for *record*, as _verdict asks it."""
    from music_fetch.usenet import rejection  # noqa: PLC0415

    search = albums.plan("k", record, {})
    why = rejection(Release("g", title, 60 * MB, 1, "", []), search.artist, search.album, albums.track_count(record),
                    **albums.match_args(record, search))
    return why.rule if why else None


def test_the_artists_are_read_once_and_again_for_a_new_primary() -> None:
    state = _apollo_state()
    spotify = FakeSpotify("s", [], artists={APOLLO_ID: APOLLO_ARTISTS, "other": ["Brian Eno"]})
    prowlarr, sab = fakes([_sized("Brian Eno-Something Else-WEB-FLAC-2019-GRP")])
    settings = Settings(mode="on")
    top_up(state, settings, prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW, overrides={},
           album_artists=spotify.album_artists)
    record = state.albums[APOLLO_ID]
    assert record["status"] == albums.MISSING and spotify.artist_reads == [APOLLO_ID]
    later = lambda: NOW + timedelta(days=8)  # noqa: E731 — the miss is searched again
    top_up(state, settings, prowlarr, sab, never_have, albums.TickResult(), now=later, overrides={},
           album_artists=spotify.album_artists)
    assert spotify.artist_reads == [APOLLO_ID]
    # Another edition became the primary (homelab#2410): its artists are the record's now.
    record["spotify_album_ids"] = ["other", APOLLO_ID]
    assert albums.credits_due(record) == "other"
    top_up(state, settings, prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW + timedelta(days=16),
           overrides={}, album_artists=spotify.album_artists)
    assert spotify.artist_reads == [APOLLO_ID, "other"] and record["artists"] == ["Brian Eno"]


def test_no_results_read_no_artists() -> None:
    state = _apollo_state()
    prowlarr, sab = fakes([])
    spotify = FakeSpotify("s", [], artists={APOLLO_ID: APOLLO_ARTISTS})
    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW, overrides={},
           album_artists=spotify.album_artists)
    assert spotify.artist_reads == [] and albums.credits_due(state.albums[APOLLO_ID]) == APOLLO_ID


def test_a_failed_read_matches_without_the_artists_and_stops_the_reads(caplog) -> None:
    caplog.set_level("INFO", logger="music_fetch.albums")
    state = wanted_state(2)
    prowlarr, sab = fakes()
    prowlarr.search.side_effect = [[release(f"r{i}", f"Artist-Album-WEB-FLAC-2020-GRP{i}")] for i in range(2)]
    reads = []

    def down(album_id: str) -> list[str]:
        reads.append(album_id)
        raise RuntimeError("Spotify rate-limited")

    top_up(state, Settings(mode="on"), prowlarr, sab, never_have, albums.TickResult(), now=lambda: NOW, overrides={},
           album_artists=down)
    assert reads == ["a0"]  # the second album isn't read
    assert [r["status"] for r in state.albums.values()] == [albums.GRABBED, albums.GRABBED]
    assert all("artists_of" not in r for r in state.albums.values())  # read at their next search
    assert "reading the album's Spotify artists failed, matched without them: Spotify rate-limited" in caplog.text


def test_an_override_has_no_credits() -> None:
    record = {**_apollo_state().albums[APOLLO_ID], "artists": APOLLO_ARTISTS, "artists_of": APOLLO_ID}
    assert albums.plan(APOLLO_ID, record, {}).credits == ("Daniel Lanois", "Roger Eno")
    search = albums.plan(APOLLO_ID, record, {APOLLO_ID: "eno apollo atmospheres"})
    assert search.artist == "" and search.credits == () and albums.match_args(record, search)["credits"] == ()


def test_the_tick_reads_the_artists_through_its_spotify_source() -> None:
    state = _apollo_state()
    seed(state)
    prowlarr, sab = fakes([_sized(APOLLO_TITLE)])
    spotify = FakeSpotify("s", [], artists={APOLLO_ID: APOLLO_ARTISTS})
    tick([], spotify, prowlarr, sab, never_have, Settings(mode="dry-run"))
    saved = State.load().albums[APOLLO_ID]
    assert spotify.artist_reads == [APOLLO_ID]
    assert saved["artists"] == APOLLO_ARTISTS and saved["candidate"]["title"] == APOLLO_TITLE
