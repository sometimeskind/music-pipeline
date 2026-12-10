"""The Navidrome native-API contract the two-way sync reads (homelab#2361).

``navidrome_responses/*-0.64.2.json`` are shaped from Navidrome v0.64.2's
model JSON tags (``model/playlist.go``: ``Playlist``, ``PlaylistTrack``;
``model/mediafile.go``: ``MediaFile``), not recorded from the live server;
replace them with a recorded response when one is taken.  They pin the fields
the merge uses: a playlist's ``id``, ``path``, ``sync`` and ``ownerName``,
and a track row's ``mediaFileId``, ``libraryPath``, ``path`` and ``missing``.

The trap they pin: ``PlaylistTrack`` embeds ``MediaFile`` and declares its
own ``id``, which shadows the song's, so a row's ``id`` is its position in the
playlist and the song is ``mediaFileId``.  A Navidrome upgrade that breaks
any of this fails here, and the reader is rebuilt (homelab#2361, operator Q1).
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest

from music_scan import navidrome, playlist_shadow, playlist_sync

RESPONSES = Path(__file__).resolve().parent / "navidrome_responses"
URL = "http://navidrome.example.com"
HEADERS = {"X-ND-Authorization": "Bearer jwt"}


def _load(name: str):
    return json.loads((RESPONSES / name).read_text(encoding="utf-8"))


def _resp(body, total=None):
    resp = mock.Mock(status_code=200, headers={} if total is None else {"X-Total-Count": str(total)})
    resp.json.return_value = body
    resp.raise_for_status.return_value = None
    return resp


def test_playlist_fields():
    for pls in _load("playlists-0.64.2.json"):
        assert isinstance(pls["id"], str) and pls["id"]
        assert isinstance(pls["path"], str)
        assert isinstance(pls["sync"], bool)
        assert isinstance(pls["ownerName"], str)


def test_updated_at_is_an_rfc3339_time():
    """The sync skips a playlist whose .m3u is newer than its import (homelab#2361)."""
    from music_scan import playlist_sync_cycle

    for pls in _load("playlists-0.64.2.json"):
        assert playlist_sync_cycle.parse_time(pls["updatedAt"]).tzinfo is not None


def test_an_imported_playlist_is_found_by_its_m3u_path():
    with mock.patch("music_scan.navidrome.requests.get", return_value=_resp(_load("playlists-0.64.2.json"))):
        found = navidrome.list_playlists(URL, HEADERS)
    by_stem = playlist_shadow._nd_playlists(found, PurePosixPath(navidrome.DEFAULT_PLAYLISTS_DIR))
    assert list(by_stem) == ["aaaaaaah"]
    assert by_stem["aaaaaaah"]["sync"] is True and by_stem["aaaaaaah"]["ownerName"] == "tom"


def test_track_row_fields():
    rows = _load("playlist-tracks-0.64.2.json")
    for row in rows:
        assert isinstance(row["mediaFileId"], str) and row["mediaFileId"]
        assert isinstance(row["libraryPath"], str) and isinstance(row["path"], str)
        assert isinstance(row["missing"], bool)
    # The row's id is its position, not the song's.
    assert [r["id"] for r in rows] == ["1", "2", "3"]
    assert all(r["id"] != r["mediaFileId"] for r in rows)


def test_track_rows_map_to_merge_tracks():
    rows = _load("playlist-tracks-0.64.2.json")
    with mock.patch("music_scan.navidrome.requests.get", return_value=_resp(rows, total=len(rows))):
        read = navidrome.playlist_tracks(URL, HEADERS, "p", page=500)
    music = Path("/root/Music")
    paths = [playlist_shadow.pipeline_path(r, PurePosixPath(navidrome.DEFAULT_MUSIC_DIR), music) for r in read]
    assert paths[0] == Path("/root/Music/library/Artist One/Album One/01 First Song.opus")
    items = {paths[0]: 11, paths[2]: 13}  # the missing track's file left the library
    tracks = [playlist_sync.Track(r["mediaFileId"], items.get(p), bool(r["missing"])) for r, p in zip(read, paths)]
    assert [t.mapped for t in tracks] == [11, None, 13]
    assert tracks[1].missing and tracks[1].song == "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"


# --- the write side (homelab#2361, phase 4) ---------------------------------------------------
#
# ``create-playlist-0.65.0.json`` and ``songs-0.65.0.json`` are shaped from Navidrome
# v0.65.0's source, not recorded: ``server/subsonic/responses/responses.go`` (``Playlist``
# with ``OpenSubsonicPlaylist``'s ``readonly``) for ``createPlaylist``'s answer, and
# ``model/mediafile.go`` (``MediaFile``) for ``GET /api/song``.  What the helpers rely on,
# read in that source:
#
# - ``/rest`` takes a POST form as its query (``server/subsonic/middlewares.go``,
#   ``postFormToQueryParams``), so ``createPlaylist``'s ``songId`` list goes in the body.
# - A playlist created over Subsonic is its creator's, with no path and ``sync`` off, so
#   ``TracksEditable`` and ``readonly: false`` for its owner (``core/playlists``,
#   ``buildOSPlaylist``).
# - ``GET /api/song?path=`` is a ``LIKE`` prefix on the path relative to the library
#   (``persistence/mediafile_repository.go``, ``startsWithFilter``).
# - ``DELETE /api/playlist/{id}/tracks?id=`` deletes rows by position and then renumbers;
#   ``POST`` there with ``{"ids": [...]}`` appends and answers ``{"added": n}``
#   (``server/nativeapi/playlists.go``).


def _created():
    return _load("create-playlist-0.65.0.json")["subsonic-response"]


def test_a_created_playlist_is_editable_by_its_owner():
    pls = _created()["playlist"]
    assert pls["readonly"] is False
    assert pls["owner"] == "u"


def test_create_playlist_posts_its_songs_as_a_form_and_returns_the_id(monkeypatch):
    for var, value in (("NAVIDROME_URL", URL), ("NAVIDROME_USER", "u"), ("NAVIDROME_PASSWORD", "pw")):
        monkeypatch.setenv(var, value)
    with mock.patch("music_scan.navidrome.requests.post", return_value=_resp(_load("create-playlist-0.65.0.json"))) \
            as post, mock.patch("music_scan.navidrome.requests.get") as get:
        playlist_id = navidrome.create_playlist("aaaaaaah", ["s1", "s2"])
    assert playlist_id == "3f2a7c1e9b8d4e6fa1b2c3d4e5f60718"
    get.assert_not_called()
    (url,), kwargs = post.call_args
    assert url == f"{URL}/rest/createPlaylist"
    assert "params" not in kwargs
    form = kwargs["data"]
    assert form["name"] == "aaaaaaah" and form["songId"] == ["s1", "s2"]
    assert form["u"] == "u" and form["t"] and form["s"] and "p" not in form


def test_create_playlist_refuses_an_answer_without_an_id(monkeypatch):
    for var, value in (("NAVIDROME_URL", URL), ("NAVIDROME_USER", "u"), ("NAVIDROME_PASSWORD", "pw")):
        monkeypatch.setenv(var, value)
    with mock.patch("music_scan.navidrome.requests.post",
                    return_value=_resp({"subsonic-response": {"status": "ok"}})), \
            pytest.raises(RuntimeError, match="no playlist ID"):
        navidrome.create_playlist("aaaaaaah", [])


MUSIC = Path("/root/Music")
ND_MUSIC = PurePosixPath(navidrome.DEFAULT_MUSIC_DIR)
FIRST = MUSIC / "library/Artist One/Album One/01 First Song.opus"


def test_a_song_is_found_by_its_exact_path():
    """The prefix filter also returns a longer path and a case twin; only the exact path counts."""
    with mock.patch("music_scan.navidrome.requests.get", return_value=_resp(_load("songs-0.65.0.json"))) as get:
        assert navidrome.song_for(URL, HEADERS, FIRST, ND_MUSIC, MUSIC) == "0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e"
    (url,), kwargs = get.call_args
    assert url == f"{URL}/api/song"
    assert kwargs["params"]["path"] == "library/Artist One/Album One/01 First Song.opus"
    twin = MUSIC / "library/artist one/Album One/01 First Song.opus"
    with mock.patch("music_scan.navidrome.requests.get", return_value=_resp(_load("songs-0.65.0.json"))):
        assert navidrome.song_for(URL, HEADERS, twin, ND_MUSIC, MUSIC) == "8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e"


def test_a_missing_or_doubled_song_is_none():
    rows = _load("songs-0.65.0.json")
    missing = [{**rows[0], "missing": True}]
    doubled = [rows[0], {**rows[0], "id": "other", "libraryId": 2}]
    for body in ([], missing, doubled):
        with mock.patch("music_scan.navidrome.requests.get", return_value=_resp(body)):
            assert navidrome.song_for(URL, HEADERS, FIRST, ND_MUSIC, MUSIC) is None


def test_a_path_outside_the_music_folder_is_never_looked_up():
    with mock.patch("music_scan.navidrome.requests.get") as get:
        assert navidrome.song_for(URL, HEADERS, Path("/elsewhere/x.opus"), ND_MUSIC, MUSIC) is None
    get.assert_not_called()


def test_add_tracks_appends_by_song_id():
    with mock.patch("music_scan.navidrome.requests.post", return_value=_resp({"added": 2})) as post:
        assert navidrome.add_tracks(URL, HEADERS, "p1", ["s1", "s2"]) == 2
    post.assert_called_once_with(f"{URL}/api/playlist/p1/tracks", headers=HEADERS, json={"ids": ["s1", "s2"]},
                                 timeout=30)


def test_remove_tracks_deletes_rows_by_position_in_one_request():
    with mock.patch("music_scan.navidrome.requests.delete", return_value=_resp({"ids": ["3", "1"]})) as delete:
        navidrome.remove_tracks(URL, HEADERS, "p1", ["3", "1"])
        navidrome.remove_tracks(URL, HEADERS, "p1", [])
    delete.assert_called_once_with(f"{URL}/api/playlist/p1/tracks", headers=HEADERS, params={"id": ["3", "1"]},
                                   timeout=30)


def test_positions_are_the_rows_ids():
    """The position :func:`navidrome.remove_tracks` takes is a track row's ``id``, as read."""
    rows = _load("playlist-tracks-0.64.2.json")
    assert [r["id"] for r in rows] == [str(i) for i in range(1, len(rows) + 1)]


@pytest.mark.parametrize("call", [
    lambda: navidrome.songs_at(URL, HEADERS, "library/x"),
    lambda: navidrome.add_tracks(URL, HEADERS, "p1", ["s1"]),
    lambda: navidrome.remove_tracks(URL, HEADERS, "p1", ["1"]),
])
def test_a_failed_write_raises_without_the_url(call):
    import requests

    failure = requests.HTTPError("500 for url http://navidrome.example.com/api/secret?jwt=x",
                                 response=mock.Mock(status_code=500))
    with mock.patch("music_scan.navidrome.requests.get", side_effect=failure), \
            mock.patch("music_scan.navidrome.requests.post", side_effect=failure), \
            mock.patch("music_scan.navidrome.requests.delete", side_effect=failure), \
            pytest.raises(RuntimeError) as exc:
        call()
    assert "HTTPError (HTTP 500)" in str(exc.value) and "secret" not in str(exc.value)


def test_delete_playlist_deletes_it_by_id():
    with mock.patch("music_scan.navidrome.requests.delete", return_value=_resp({})) as delete:
        navidrome.delete_playlist(URL, HEADERS, "p1")
    delete.assert_called_once_with(f"{URL}/api/playlist/p1", headers=HEADERS, timeout=10)


def test_a_cutover_adopts_by_the_listings_created_at():
    """The cutover's adoption reads a playlist's createdAt and ownerName from the listing."""
    from music_scan import playlist_sync_cycle

    for pls in _load("playlists-0.64.2.json"):
        assert playlist_sync_cycle.parse_time(pls["createdAt"])
        assert "ownerName" in pls and "name" in pls
