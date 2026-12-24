"""A Usenet release imported as one album (#279)."""

import json
import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from music_scan import release


class FakeItem(dict):
    def __init__(self, id_=1, added=100.0, **fields):
        super().__init__(**fields)
        self.id, self.added, self.stored, self.written = id_, added, 0, 0

    def get(self, key, default=None):
        return super().get(key, default)

    def __getattr__(self, name):
        # A beets Item reads its fields as attributes too (music_scan.dupes does).
        if name.startswith("__"):
            raise AttributeError(name)
        return self.get(name)

    def store(self):
        self.stored += 1

    def try_write(self):
        self.written += 1


@pytest.fixture
def ffmpeg():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")


def _m4a(path: Path, **tags) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:a", "aac", str(path)], check=True)
    if tags:
        from mediafile import MediaFile

        mf = MediaFile(str(path))
        for k, v in tags.items():
            setattr(mf, k, v)
        mf.save()
    return path


def _match(distance, album_id="MB1", extra_tracks=0, extra_items=0, tracks=10):
    info = SimpleNamespace(album_id=album_id, album="Ready to Die", tracks=[object()] * tracks,
                           releasegroup_id="RG1", artist_id="A1", artists_ids=["A1"], albumdisambig="",
                           releasegroupdisambig="")
    return SimpleNamespace(distance=distance, info=info, extra_tracks=[object()] * extra_tracks,
                           extra_items=[object()] * extra_items)


def test_match_folder_reports_the_closest_release_and_its_missing_tracks(tmp_path, ffmpeg) -> None:
    files = [_m4a(tmp_path / f"{n:02d}.m4a") for n in (1, 2)]
    proposal = SimpleNamespace(candidates=[_match(0.3, "FAR"), _match(0.05, "CD94", extra_tracks=1, extra_items=1)])
    found = release.match_folder(files, tag_album=lambda source: proposal)
    assert found["mb_albumid"] == "CD94" and found["missing"] == 1 and found["unmatched"] == 1
    assert found["files"] == 2 and found["mb"] == {"mb_albumid": "CD94", "mb_releasegroupid": "RG1",
                                                   "mb_albumartistid": "A1", "mb_albumartistids": ["A1"]}


def test_match_folder_says_where_the_missing_tracks_sit(tmp_path, ffmpeg) -> None:
    """homelab#2593: a retry lacking the same positions lacks the edition's tracks."""
    files = [_m4a(tmp_path / "01.m4a")]
    match = _match(0.05, "CD94")
    match.extra_tracks = [SimpleNamespace(medium=1, medium_index=3), SimpleNamespace(medium=2, medium_index=10)]
    found = release.match_folder(files, tag_album=lambda s: SimpleNamespace(candidates=[match]))
    assert found["missing"] == 2 and found["lacking"] == ["1-3", "2-10"]
    # One beets didn't place: no positions, the count stands.
    match.extra_tracks = [SimpleNamespace(medium=1, medium_index=3), SimpleNamespace(medium=None, medium_index=None)]
    found = release.match_folder(files, tag_album=lambda s: SimpleNamespace(candidates=[match]))
    assert found["missing"] == 2 and "lacking" not in found


def test_match_folder_with_no_close_release_identifies_nothing(tmp_path, ffmpeg) -> None:
    files = [_m4a(tmp_path / "01.m4a")]
    assert release.match_folder(files, tag_album=lambda s: SimpleNamespace(candidates=[_match(0.4)])) is None
    assert release.match_folder(files, tag_album=lambda s: SimpleNamespace(candidates=[])) is None
    assert release.match_folder([], tag_album=lambda s: pytest.fail("no files, no search")) is None


def test_identify_runs_beets_in_a_subprocess(tmp_path, caplog) -> None:
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="noise\n" + json.dumps(
            {"mb_albumid": "CD94", "album": "Ready to Die", "tracks": 17, "missing": 0, "unmatched": 1}),
            stderr="")

    # DEBUG since homelab#2590: the import's event carries the verdict.
    with caplog.at_level("DEBUG", logger="music_scan.release"):
        found = release.identify(tmp_path, run=run)
    assert found["mb_albumid"] == "CD94" and calls[0][1:] == ["-m", "music_scan.release", str(tmp_path)]
    assert "[RELEASE]" in caplog.text
    assert release.identify(tmp_path, run=lambda c, **kw: SimpleNamespace(returncode=0, stdout="null",
                                                                            stderr="")) is None
    with pytest.raises(RuntimeError):
        release.identify(tmp_path, run=lambda c, **kw: SimpleNamespace(returncode=1, stdout="", stderr="boom"))


def test_import_rest_imports_the_unmatched_files_as_they_are(tmp_path) -> None:
    quarantine, inbox = tmp_path / "quarantine", tmp_path / "inbox"
    job = quarantine / "usenet" / "keep" / "Job"
    job.mkdir(parents=True)
    for name in ("01.flac", "02.flac"):
        (job / name).write_bytes(b"x")
    calls = []

    def run_import(folder, asis=False, config=None):
        calls.append((folder, asis, config.read_text()))
        (folder / "01.flac").unlink()  # beets imported it; 02 it skipped

    assert release.import_rest(quarantine, inbox, "keep", "Job", run_import=run_import) == 2
    assert calls == [(inbox / "usenet" / "keep" / "Job", True, "import:\n  duplicate_action: keep\n")]
    assert sorted(p.name for p in job.iterdir()) == ["02.flac"]  # skipped: back in quarantine
    assert not (inbox / "usenet" / "keep" / "Job").exists()
    assert release.import_rest(quarantine, inbox, "keep", "Nothing", run_import=run_import) == 0


def test_claim_stamps_this_imports_usenet_items() -> None:
    def usenet(id_, added=200.0, job="RTD-Job", **f):
        return FakeItem(id_, added, via="usenet", usenet_job=job, **f)

    fresh = usenet(1, sources="keep", title="Juicy")
    other_playlist = usenet(2, sources="later")
    older = usenet(3, 50.0, sources="keep")
    spotdl = FakeItem(4, 200.0, via="spotdl", sources="keep")
    held = usenet(5, sources="keep", album_record="OTHER")
    # Another job's leftovers the same scan imported (#284).
    leftover = usenet(6, sources="keep", job="Hello Sadness-Job")
    mine = release.claim([fresh, other_playlist, older, spotdl, held, leftover], "keep", 100.0, "RTD", "r1",
                         "RTD-Job")
    assert mine == [fresh] and fresh["album_record"] == "RTD" and fresh["release"] == "r1" and fresh.stored == 1
    assert not leftover.get("album_record")


RTD = {"name": "Ready to Die (The Remaster)", "artist": "The Notorious B.I.G.", "spotify_album_ids": ["RTD"]}


def _listed(by_id: dict | None = None):
    """A ``listed(item)`` as :func:`music_scan.scan.store_listings` gives it: the
    playlists whose store lists each item's recording, by item ID (homelab#1914)."""
    by_id = by_id or {}
    return lambda item: set(by_id.get(item.id, ()))


def _legacy(id_, **f):
    return FakeItem(id_, via="usenet", album="Ready to Die", albumartist="The Notorious B.I.G.", **f)


def test_copies_takes_every_other_copy_and_the_legacy_items_of_the_album() -> None:
    kept = FakeItem(1, album_record="RTD", release="r2")
    earlier = FakeItem(2, album_record="RTD", release="r1")
    legacy = _legacy(3, spotify_album_id="RTD")
    legacy_no_album = _legacy(4)
    another_album = _legacy(5, spotify_album_id="BESTOF")
    other_record = FakeItem(6, album_record="OTHER", release="r9")
    spotdl = FakeItem(7, via="spotdl", album="Ready to Die", albumartist="The Notorious B.I.G.",
                      spotify_album_id="RTD")  # aaaaaah's store lists it: a loose copy, supersede's
    items = [kept, earlier, legacy, legacy_no_album, another_album, other_record, spotdl]
    listed = _listed({7: {"aaaaaah"}})
    assert release.copies(items, "RTD", RTD, "r2", None, listed) == [earlier, legacy, legacy_no_album]
    assert release.copies(items, "RTD", RTD, None, "r1", listed) == [earlier]


def test_mixed_reasons_name_what_the_track_rules_did() -> None:
    record = {"status": "imported", "blocklist": ["r0"], "rejected_tracks": {"keep": ["s3"]}, "gaps": ["s3"],
              "spotify_album_ids": ["RTD"]}
    items = [FakeItem(1, via="usenet", spotify_album_id="RTD"), FakeItem(2, via="spotdl", spotify_album_id="RTD")]
    reasons = release.mixed_reasons("RTD", record, items, _listed())
    assert len(reasons) == 4 and "1 spotdl track(s) on the album" in reasons
    whole = [FakeItem(1, via="usenet", spotify_album_id="RTD", album_record="RTD")]
    assert release.mixed_reasons("RTD", record, whole, _listed()) == []
    assert release.mixed_reasons("RTD", {"status": "fallback", "fallback_from": "failed"}, items, _listed()) == []


def test_replaced_copies_by_album_and_artist_tags(tmp_path, ffmpeg) -> None:
    mine = _m4a(tmp_path / "3108-05 - Warning.m4a", album="Ready to Die", albumartist="The Notorious B.I.G.",
                artist="The Notorious B.I.G.")
    _m4a(tmp_path / "77-01 - Hypnotize.m4a", album="Life After Death", albumartist="The Notorious B.I.G.",
         artist="The Notorious B.I.G.")
    assert release.replaced_copies(RTD, tmp_path) == [mine]
    assert release.replaced_copies(RTD, tmp_path / "absent") == []


def test_copies_tells_two_imports_of_one_release_apart() -> None:
    """After music-album-reset --reimport the same release may be grabbed again: the old import goes."""
    old = FakeItem(1, album_record="RTD", release="r1@100")
    new = FakeItem(2, album_record="RTD", release="r1@200")
    assert release.copies([old, new], "RTD", RTD, "r1@200", None, _listed()) == [old]


def test_copies_takes_spotdls_top_ups_but_not_a_loose_copy_another_playlist_lists() -> None:
    """Mellon Collie's 14 tracks spotdl fetched (#272/#205) go with a reset's re-import (#279);
    a spotdl copy aaaaaah's store also lists stays, for supersede (homelab#1914: by the stores)."""
    record = {**RTD, "playlists": {"keep": [], "later": []}}
    topup = FakeItem(1, via="spotdl", spotify_album_id="RTD")
    unlinked = FakeItem(2, via="spotdl", spotify_album_id="RTD")
    loose = FakeItem(3, via="spotdl", spotify_album_id="RTD")
    elsewhere = FakeItem(4, via="spotdl", spotify_album_id="OTHER")
    listed = _listed({1: {"keep"}, 3: {"keep", "aaaaaah"}, 4: {"keep"}})
    assert release.copies([topup, unlinked, loose, elsewhere], "RTD", record, "r1@1", None, listed) == [
        topup, unlinked]
    assert release.copies([topup], "RTD", record, None, "r1@1", listed) == []


def test_topup_is_decided_by_the_stores_listings_never_by_sources() -> None:
    """homelab#1914 stage c: a spotdl copy on the album is a top-up when every
    store that lists its recording is one of the record's own playlists (none
    lists it: a top-up too), and a loose copy when another playlist's store
    lists it.  ``sources`` is provenance only: it says the opposite here and
    decides nothing."""
    record = {**RTD, "playlists": {"keep": [], "later": []}}
    own = FakeItem(1, via="spotdl", spotify_album_id="RTD", sources="keep,aaaaaah")
    both_own = FakeItem(2, via="spotdl", spotify_album_id="RTD", sources="aaaaaah")
    unlisted = FakeItem(3, via="spotdl", spotify_album_id="RTD", sources="aaaaaah")
    loose = FakeItem(4, via="spotdl", spotify_album_id="RTD", sources="keep")
    usenet = FakeItem(5, via="usenet", spotify_album_id="RTD")
    other_album = FakeItem(6, via="spotdl", spotify_album_id="OTHER")
    listed = _listed({1: {"keep"}, 2: {"keep", "later"}, 4: {"keep", "aaaaaah"}, 5: {"keep"}, 6: {"keep"}})
    assert release._topup(own, "RTD", record, listed)
    assert release._topup(both_own, "RTD", record, listed)
    assert release._topup(unlisted, "RTD", record, listed)
    assert not release._topup(loose, "RTD", record, listed)
    assert not release._topup(usenet, "RTD", record, listed)  # only spotdl copies top up
    assert not release._topup(other_album, "RTD", record, listed)  # nor one on another album
    # A record with no playlists: any listing makes the copy loose.
    assert not release._topup(own, "RTD", RTD, listed)
    assert release._topup(unlisted, "RTD", RTD, listed)


def test_album_query_falls_back_to_the_key_for_twins() -> None:
    """The audit prints a reset command that selects one album (#289)."""
    records = {
        "std": {"artist": "Los Campesinos!", "name": "Hold on Now, Youngster..."},
        "dlx": {"artist": "Los Campesinos!", "name": "Hold On Now, Youngster... (2018 Deluxe Remaster)"},
        "tw1": {"artist": "Braids", "name": "Euphoric Recall"},
        "tw2": {"artist": "Braids", "name": "Euphoric Recall"},
        "q": {"artist": "Vince Staples", "name": "Summertime '06"},
    }
    assert release.album_query(records, "std", "Los Campesinos! — Hold on Now, Youngster...") == \
        "Los Campesinos! — Hold on Now, Youngster..."
    assert release.album_query(records, "tw2", "Braids — Euphoric Recall") == "tw2"
    assert release.album_query(records, "q", "Vince Staples — Summertime '06") == "Vince Staples — Summertime '\\''06"


class FakeLib:
    def __init__(self, items):
        self.items = items

    def all_items(self):
        return list(self.items)


@pytest.fixture
def quarantined(monkeypatch):
    from music_scan import rollback

    gone: list = []
    monkeypatch.setattr(rollback, "quarantine", lambda items: gone.extend(items) or [])
    return gone


BOYS = {"name": "Boys and Girls in America", "artist": "The Hold Steady", "playlists": {"keep": []},
        "spotify_album_ids": ["BOYS"]}


def _cd(release_id, n, **f):
    """Track *n* of a release import: ISRC USHS0600n, as MusicBrainz tags it."""
    return FakeItem(100 + n if release_id == "cd@2" else n, via="usenet", album_record="BOYS", release=release_id,
                    isrc=f"USHS0600{n:04d}", title=f"Track {n}", **f)


def test_retire_keeps_the_recordings_a_smaller_edition_lacks_as_extras(quarantined) -> None:
    """Boys and Girls in America (#287): a reimport of the 11-track CD over the
    deluxe retires the 11 tracks the CD holds; the deluxe's bonus tracks and
    demos, and a spotdl top-up the CD doesn't have, stay on the album."""
    deluxe = [_cd("deluxe@1", n) for n in range(1, 18)]
    cd = [_cd("cd@2", n) for n in range(1, 12)]
    # A legacy copy matched by MusicBrainz recording only, and one with no identity at all.
    legacy = {"via": "usenet", "album": "Boys and Girls in America", "albumartist": "The Hold Steady"}
    cd[0]["mb_trackid"] = "rec-1"
    legacy_held = FakeItem(50, title="Track 1", mb_trackid="rec-1", **legacy)
    legacy_unknown = FakeItem(51, title="Track 3", **legacy)  # the same title: not the same recording
    topup = FakeItem(52, via="spotdl", spotify_album_id="BOYS", spotify_ids="SPX",
                     title="Stevie Nix (Live)")
    listed = _listed({52: {"keep"}})
    lib = FakeLib([*deluxe, *cd, legacy_held, legacy_unknown, topup])
    assert release.retire(lib, "BOYS", BOYS, "cd@2", None, listed) == 12
    assert quarantined == [*deluxe[:11], legacy_held]
    extras = [*deluxe[11:], legacy_unknown, topup]
    for item in extras:
        assert item["album_record"] == "BOYS" and item[release.EXTRA] == "1" and item["canon_wait"] == "1"
        assert item.stored == 1
    assert all(not i.get(release.EXTRA) for i in cd)
    # Canon keeps them on the album, and the album is no longer mixed.
    for item in [*cd, *extras]:
        item["spotify_album_id"] = "BOYS"
    assert release.mixed_reasons("BOYS", {"status": "imported", "blocklist": ["x"], "spotify_album_ids": ["BOYS"]},
                                 [*cd, *extras], listed) == []


def test_retire_keeps_a_copy_whose_recording_id_matches_only_at_another_length(quarantined) -> None:
    """homelab#2540: a legacy copy sharing only beets' guessed recording ID with a
    release item 20 s away is another recording (a live take, a 5.1 mix): an extra."""
    cd = [_cd("cd@2", n) for n in range(1, 3)]
    cd[0]["mb_trackid"], cd[0]["length"] = "rec-1", 300.0
    legacy = FakeItem(50, title="Track 1", mb_trackid="rec-1", length=320.0, via="usenet",
                      album="Boys and Girls in America", albumartist="The Hold Steady")
    lib = FakeLib([*cd, legacy])
    assert release.retire(lib, "BOYS", BOYS, "cd@2", None, _listed({})) == 0
    assert quarantined == [] and legacy[release.EXTRA] == "1"
    legacy["length"] = 301.0
    assert release.retire(lib, "BOYS", BOYS, "cd@2", None, _listed({})) == 1
    assert quarantined == [legacy]


def test_retire_takes_every_copy_a_same_edition_reimport_holds(quarantined) -> None:
    old = [_cd("deluxe@1", n) for n in range(1, 12)]
    new = [_cd("cd@2", n) for n in range(1, 12)]
    topup = FakeItem(52, via="spotdl", spotify_album_id="BOYS", isrc="USHS06000005")
    assert release.retire(FakeLib([*old, *new, topup]), "BOYS", BOYS, "cd@2", None, _listed({52: {"keep"}})) == 12
    assert quarantined == [*old, topup]
    assert not any(i.get(release.EXTRA) for i in [*old, *new])


def test_retire_extras_go_once_a_later_release_holds_them(quarantined) -> None:
    extra = _cd("deluxe@1", 12, album_extra="1")
    again = [_cd("cd@2", n) for n in range(1, 12)] + [FakeItem(200, album_record="BOYS", release="cd@2",
                                                              isrc="USHS06000012")]
    assert release.retire(FakeLib([extra, *again]), "BOYS", BOYS, "cd@2", None, _listed()) == 1
    assert quarantined == [extra]


def test_retire_with_drop_takes_the_whole_release(quarantined) -> None:
    """A rolled-back release (another album) goes whole: its files are the wrong ones."""
    kept = [_cd("deluxe@1", n) for n in range(1, 3)]
    wrong = [FakeItem(9, album_record="BOYS", release="wrong@3", isrc="XX0000000001")]
    assert release.retire(FakeLib([*kept, *wrong]), "BOYS", BOYS, None, "wrong@3", _listed()) == 1
    assert quarantined == wrong and not wrong[0].get(release.EXTRA)


def test_a_refused_reimport_leaves_the_old_release_alone(quarantined) -> None:
    """homelab#2683: on a reimport refused as another album only the new release goes.
    The old items keep their place, and no other_albums judgement runs on them."""
    old = [_cd("deluxe@1", n) for n in range(1, 3)]
    wrong = [FakeItem(9, album_record="BOYS", release="wrong@3", isrc="XX0000000001")]
    assert release.retire(FakeLib([*old, *wrong]), "BOYS", {**BOYS, "reimport": True}, None, "wrong@3",
                          _listed()) == 1
    assert quarantined == wrong
    assert all(i.get("album_record") == "BOYS" and not i.get(release.EXTRA) for i in old)


def test_split_replaced_deletes_only_what_the_library_holds(tmp_path, ffmpeg) -> None:
    """--replaced (#287): a mix of superseded files and only copies."""
    from music_scan.identity import Recordings

    by_isrc = _m4a(tmp_path / "1-01 - Stuck Between Stations.m4a", isrc="USHS06000001")
    by_mbid = _m4a(tmp_path / "2-02 - Chips Ahoy!.m4a", mb_trackid="rec-2")
    bonus = _m4a(tmp_path / "3-12 - Girls Like Status.m4a", isrc="USHS06000012", mb_trackid="rec-12")
    bare = _m4a(tmp_path / "4-03 - Hot Soft Light.m4a", title="Hot Soft Light")  # the title alone is no identity
    library = Recordings([FakeItem(1, isrc="USHS06000001"), FakeItem(2, mb_trackid="rec-2"),
                          FakeItem(3, title="Hot Soft Light")])
    held, only = release.split_replaced([by_isrc, by_mbid, bonus, bare, tmp_path / "gone.m4a"], library)
    assert held == [by_isrc, by_mbid]
    assert only == [bonus, bare, tmp_path / "gone.m4a"]


def test_split_replaced_holds_a_mb_recording_only_at_the_files_length(tmp_path, ffmpeg) -> None:
    """homelab#2540: a replaced file whose only identity is a recording ID another item
    holds at another length (a sibling beets guessed) is an only copy, never purged."""
    from music_scan.identity import Recordings

    stereo = _m4a(tmp_path / "633-10 - Oh! Sweet Nuthin'.m4a", mb_trackid="d0063aee")  # 1 s of audio
    sibling = Recordings([FakeItem(6994, mb_trackid="d0063aee", length=11.0)])
    assert release.split_replaced([stereo], sibling) == ([], [stereo])
    copy = Recordings([FakeItem(6930, mb_trackid="d0063aee", length=1.5)])
    assert release.split_replaced([stereo], copy) == ([stereo], [])


def test_purge_replaced_deletes_superseded_files_after_the_retention_only(tmp_path, ffmpeg) -> None:
    """#288: a superseded file goes once it has sat 14 days in quarantine/replaced/; an only copy never."""
    import time

    from music_scan.identity import Recordings

    superseded = _m4a(tmp_path / "1-01 - Stuck Between Stations.m4a", isrc="USHS06000001")
    only = _m4a(tmp_path / "3-12 - Girls Like Status.m4a", isrc="USHS06000012")
    library = Recordings([FakeItem(1, isrc="USHS06000001")])
    assert release.purge_replaced(tmp_path, library, 14) == {"superseded": 1, "only_copy": 1, "purged": 0}
    assert superseded.exists()
    assert release.purge_replaced(tmp_path, library, 0, now=time.time() + 30 * 86400)["purged"] == 0
    later = time.time() + 15 * 86400
    calls: list = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(release.events, "record", lambda kind, message, **kw: calls.append((kind, message, kw)))
        assert release.purge_replaced(tmp_path, library, 14, now=later) == {"superseded": 0, "only_copy": 1,
                                                                             "purged": 1}
    assert not superseded.exists() and only.exists()
    # homelab#2590: each deleted file is a purged event on the item it was (the file name's prefix).
    (kind, message, kw), = calls
    assert kind == "purged" and message == f"[PURGE] {superseded}: superseded 14+ days ago, the library holds its recording"
    assert kw["item_id"] == 1 and kw["data"]["path"] == str(superseded) and kw["data"]["days"] == 14
    assert release.purge_replaced(tmp_path / "absent", library, 14) == {"superseded": 0, "only_copy": 0,
                                                                         "purged": 0}


def test_a_copy_deleted_by_hand_is_purged_on_its_album(recorded) -> None:
    """homelab#2590: --replaced --apply names the album, so album_history shows the deletion."""
    record = {"artist": "The Hold Steady", "name": "Boys and Girls", "spotify_album_ids": ["BOYS"],
              "release_group": "6e0a6c2a-2d38-3d3c-9d38-4f0c2b5b7a11"}
    f = Path("/q/replaced/412-01 - Stuck.m4a")
    release._purged_event(f, release._Tags(artist="A", title="Stuck", album="B"), "[PURGE] x", "1470", record,
                          only_copy=True)
    release._purged_event(Path("/q/replaced/loose.m4a"), None, "[PURGE] y")
    (_, _, kw), (_, _, bare) = recorded
    assert kw["item_id"] == 412 and kw["spotify_album_id"] == "BOYS" and kw["release_group"] == record["release_group"]
    assert kw["data"] == {"path": str(f), "artist": "A", "title": "Stuck", "album": "B", "key": "1470",
                          "only_copy": True}
    assert bare["item_id"] is None and bare["spotify_album_id"] is None and bare["data"] == {
        "path": "/q/replaced/loose.m4a"}


def test_a_merge_loser_is_superseded_while_its_keeper_is_in_the_library(tmp_path, ffmpeg) -> None:
    """#303: a loser with no identity tags, or only an mb_trackid its keeper lacks, is
    superseded by the keeper's merge record; once the keeper leaves, it is an only copy."""
    import time

    from music_scan.identity import Recordings

    bare = _m4a(tmp_path / "1870-04 - Love Cry (Joy Orbison remix).m4a", title="Love Cry")
    by_mbid = _m4a(tmp_path / "3377-12 - Ava Adore.m4a", title="Ava Adore", mb_trackid="rec-loser")
    lookalike = _m4a(tmp_path / "99-12 - Ava Adore.m4a", title="Ava Adore")  # no record, same title
    files = [bare, by_mbid, lookalike]
    keepers = [FakeItem(3724, title="Love Cry", merged_files=bare.name),
               FakeItem(3411, title="Ava Adore", mb_trackid="rec-keeper", merged_files=by_mbid.name)]
    assert release.split_replaced(files, Recordings(keepers)) == ([bare, by_mbid], [lookalike])
    later = time.time() + 15 * 86400
    assert release.purge_replaced(tmp_path, Recordings(keepers), 14, now=later) == {
        "superseded": 0, "only_copy": 1, "purged": 2}
    assert not bare.exists() and not by_mbid.exists() and lookalike.exists()

    gone = _m4a(tmp_path / "329-10 - Killer Parties.m4a")
    assert release.split_replaced([gone], Recordings(keepers)) == ([], [gone])  # its keeper left the library


def test_a_wrong_merges_loser_is_judged_by_its_identity_tags(tmp_path, ffmpeg, caplog) -> None:
    """homelab#2539: a keeper's merged_files names a file whose title and artist are not
    its own (a wrong merge: 451's file on 9674, carried on to 9673).  The name alone
    supersedes nothing: an only copy is kept, and a file whose recording another item
    holds by ID is still superseded.  ``--replaced`` lists both [MISMERGED]."""
    import logging
    import time

    from music_scan.identity import Recordings

    wrong = _m4a(tmp_path / "451-02 - Pictures Of You - Remastered.m4a", title="Pictures Of You - Remastered",
                 artist="The Cure", isrc="GBAAA8900001")
    right = _m4a(tmp_path / "9674-02 - Easy on Your Own_.2.m4a", title="Easy on Your Own?", artist="Alvvays")
    keeper = FakeItem(9673, title="Easy on Your Own?", artist="Alvvays", isrc="US3R42246502",
                      merged_files=f"{wrong.name}/{right.name}")
    library = Recordings([keeper])
    assert release.split_replaced([wrong, right], library) == ([right], [wrong])
    later = time.time() + 15 * 86400
    assert release.purge_replaced(tmp_path, library, 14, now=later) == {"superseded": 0, "only_copy": 1, "purged": 1}
    assert wrong.exists() and not right.exists()

    holder = FakeItem(9778, title="Pictures of You (Remastered)", artist="The Cure", isrc="GBAAA8900001")
    assert release.split_replaced([wrong], Recordings([keeper, holder])) == ([wrong], [])

    caplog.set_level(logging.INFO, logger=release.logger.name)
    assert release.list_replaced({}, tmp_path, library) == {"superseded": 0, "only_copy": 1}
    assert "[MISMERGED]" in caplog.text and "merged onto 9673 (Alvvays — Easy on Your Own?)" in caplog.text
    assert "an only copy by its identity tags" in caplog.text


def test_an_untitled_or_unreadable_merged_file_is_not_superseded_by_its_name(tmp_path, ffmpeg) -> None:
    """homelab#2539: nothing corroborates the merge, so the name doesn't count."""
    from music_scan.identity import Recordings

    untitled = _m4a(tmp_path / "12-01 - Song.m4a")
    broken = tmp_path / "13-01 - Song.m4a"
    broken.write_bytes(b"not audio")
    keeper = FakeItem(14, title="Song", merged_files=f"{untitled.name}/{broken.name}")
    assert release.split_replaced([untitled, broken], Recordings([keeper])) == ([], [untitled, broken])


def test_retention_days_setting(monkeypatch) -> None:
    assert release.retention_days() == 14
    monkeypatch.setenv("REPLACED_RETENTION_DAYS", "0")
    assert release.retention_days() == 0
    monkeypatch.setenv("REPLACED_RETENTION_DAYS", "soon")
    assert release.retention_days() == 14


class _Track(FakeItem):
    """A FakeItem with the attributes tag_album_ids reads."""

    def __init__(self, id_, title, track, added=100.0, **fields):
        super().__init__(id_, added, title=title, **fields)
        self.title, self.artist, self.albumartist = title, "Bob Dylan", "Bob Dylan"
        self.disc, self.track, self.tracktotal = 1, track, 10


class _SourceLib(FakeLib):
    def items_by_source(self, source):
        return [i for i in self.items if source in (i.get("sources") or "").split(",")]


BOTT = {"name": "Blood On The Tracks", "artist": "Bob Dylan", "playlists": {"keep": []}}
BOTT_TITLES = ["Tangled Up in Blue", "Simple Twist of Fate", "You're a Big Girl Now", "Idiot Wind",
               "You're Gonna Make Me Lonesome When You Go", "Meet Me in the Morning", "Lily, Rosemary and the Jack of Hearts",
               "If You See Her, Say Hello", "Shelter from the Storm", "Buckets of Rain"]


def test_retire_held_retires_the_extras_tag_album_ids_shows_the_release_holds(quarantined) -> None:
    """Blood On The Tracks (#294): beets matched the release to nothing in
    MusicBrainz, so at retire it held no recording and every legacy copy became
    an extra.  Once tag_album_ids gives it Spotify IDs by disc/track, the
    extras it holds go; the one whose recording it still lacks stays."""
    from music_scan.scan import tag_album_ids

    legacy = {"via": "usenet", "album": "Blood On The Tracks", "albumartist": "Bob Dylan", "sources": "keep"}
    held = [_Track(2931, "Tangled Up in Blue", 1, added=10.0, spotify_ids="sp1", isrc="USSM10000001", **legacy),
            _Track(2934, "Idiot Wind", 4, added=10.0, spotify_ids="sp4", **legacy)]
    # Same title as the release's track 9, another recording: titles never count.
    lacking = _Track(2938, "Shelter from the Storm", 9, added=10.0, spotify_ids="sp-live", **legacy)
    new = [_Track(n, t, n, added=200.0, album_record="BOTT", release="r@200", via="usenet", sources="keep")
           for n, t in enumerate(BOTT_TITLES, 1)]
    lib = _SourceLib([*held, lacking, *new])

    assert release.retire(lib, "BOTT", BOTT, "r@200", None, _listed()) == 0
    assert all(i.get(release.EXTRA) for i in [*held, lacking])
    assert release.retire_held(lib) == 0  # nothing to go on yet

    tracks = [[t, "Bob Dylan", f"sp{n}", "USSM10000001" if n == 1 else None, 1, n]
              for n, t in enumerate(BOTT_TITLES, 1)]
    assert tag_album_ids(lib, "keep", tracks, 150.0, 10) == 10
    assert new[0]["spotify_ids"] == "sp1" and new[3]["spotify_ids"] == "sp4"
    assert release.retire_held(lib) == 2
    assert quarantined == held
    assert lacking.get("spotify_ids") == "sp-live" and new[8]["spotify_ids"] == "sp9"


def test_retire_held_leaves_extras_the_release_lacks_and_other_records_alone(quarantined) -> None:
    bonus = _cd("deluxe@1", 12, album_extra="1")
    cd = [_cd("cd@2", n) for n in range(1, 12)]
    # Another record's release holds the bonus track's recording: not this album's.
    other = FakeItem(300, album_record="OTHER", release="x@1", isrc="USHS06000012")
    # An extra of a record whose release is gone (rolled back): nothing holds it.
    orphan = FakeItem(301, album_record="GONE", album_extra="1", isrc="USHS06000012")
    assert release.retire_held(FakeLib([bonus, *cd, other, orphan])) == 0
    assert quarantined == []


class _Audio(FakeItem):
    """A FakeItem with what music_scan.dupes reads and a merge writes."""

    def __init__(self, id_, title, length=200.0, **fields):
        super().__init__(id_, title=title, artist="The Hold Steady", **fields)
        self.title, self.artist, self.albumartist = title, "The Hold Steady", "The Hold Steady"
        self.length, self.bitrate, self.path = length, 256000, f"/nonexistent/{id_}.m4a".encode()
        self.removed = self.written = False

    def try_write(self):
        self.written = True

    def remove(self, delete=False):
        assert delete is False
        self.removed = True


def _stay_positive(extra_title="Lord, I'm Discouraged", extra_length=230.0, extra_acoustid="aid-6",
                   **extra_fields):
    """Stay Positive (#301): the reimport's track 6 and a legacy extra of it
    with none of its IDs (beets matched the release to another MB recording)."""
    track = _Audio(3786, "Lord, I'm Discouraged", length=231.0, album_record="SP", release="r@2", via="usenet",
                   sources="keep", spotify_ids="sp6", isrc="USVR10800006", mb_trackid="rec-new",
                   acoustid_id="aid-6")
    extra = _Audio(2721, extra_title, length=extra_length, album_record="SP", album_extra="1", via="usenet",
                   sources="keep,road", isrc="USVR10899999", acoustid_id=extra_acoustid, **extra_fields)
    return track, extra


def test_retire_held_merges_an_extra_the_release_holds_the_audio_of(quarantined, caplog) -> None:
    track, extra = _stay_positive(spotify_ids="sp-old")
    other = _Audio(3790, "Navy Sheets", album_record="SP", release="r@2", acoustid_id="aid-8")
    caplog.set_level("INFO")
    assert release.retire_held(FakeLib([track, other, extra]), decoder=lambda fp: []) == 1
    assert quarantined == []  # merged, not quarantined
    assert extra.removed and not track.removed and not other.removed
    assert track["spotify_ids"].split(",") == ["sp6", "sp-old"]
    assert track["sources"].split(",") == ["keep", "road"]
    assert "USVR10899999" in track["isrc"] and track["mb_trackid"] == "rec-new"
    assert track["canon_wait"] == "1"  # the next canon moves it off its ".1" path
    assert "2721" in caplog.text and "(extra, same audio): merged into 3786" in caplog.text


def test_retire_held_leaves_an_extra_whose_audio_the_release_lacks(quarantined) -> None:
    """A deluxe bonus track under the standard edition: another fingerprint, another title."""
    track, extra = _stay_positive(extra_title="Two Handed Handshake", extra_acoustid="aid-bonus")
    assert release.retire_held(FakeLib([track, extra]), decoder=lambda fp: []) == 0
    assert not extra.removed and quarantined == [] and not track.get("canon_wait")


@pytest.mark.parametrize("fields", [
    {"extra_length": 260.0},  # AcoustID match, lengths 30 s apart
    {"extra_title": "Constructive Summer"},  # AcoustID match, another title: wrong audio
    {"extra_acoustid": None},  # title and artist only
], ids=["lengths-apart", "titles-differ", "title-artist"])
def test_retire_held_never_merges_an_uncertain_pair(quarantined, fields) -> None:
    track, extra = _stay_positive(**fields)
    assert release.retire_held(FakeLib([track, extra]), decoder=lambda fp: []) == 0
    assert not extra.removed and track["spotify_ids"] == "sp6" and track["sources"] == "keep"


def test_retire_held_leaves_an_extra_two_release_items_hold_the_audio_of(quarantined) -> None:
    """Two release items one recording by ISRC (40 Bucks): no keeper to choose, left to the operator."""
    track, extra = _stay_positive()
    twin = _Audio(3806, "Lord, I'm Discouraged", length=231.0, album_record="SP", release="r@2",
                  isrc="USVR10800006")
    assert release.retire_held(FakeLib([track, twin, extra]), decoder=lambda fp: []) == 0
    assert not extra.removed


def test_an_extra_left_to_music_audit_dupes_is_recorded_once_a_day(quarantined, recorded, caplog) -> None:
    import logging

    track, extra = _stay_positive()
    twin = _Audio(3806, "Lord, I'm Discouraged", length=231.0, album_record="SP", release="r@2",
                  isrc="USVR10800006")
    with caplog.at_level(logging.INFO):
        release.retire_held(FakeLib([track, twin, extra]), decoder=lambda fp: [])
    # Every scan sees it again: the event is the report, the line DEBUG (homelab#2590).
    assert "[LOCAL]" not in caplog.text
    (kind, message, kw), = recorded
    assert kind == "local" and message.endswith("left to music-audit-dupes") and kw["once_hours"] == 24
    assert kw["item_id"] == extra.id and kw["data"]["left_to_dupes"] is True


def test_extras_that_share_a_live_takes_id_are_not_one_track(quarantined, recorded) -> None:
    """Nebraska (homelab#2609): the Expanded Edition's studio My Father's House (17061)
    took the live take's (17051) recording and ISRC at import.  The lengths (6 s) and
    the live word refute the ID (homelab#2831), so they aren't one track: nothing is
    retired or named, and music-audit-dupes lists the pair uncertain."""
    track = _Audio(9044, "My Father's House", length=307.0, album_record="NEB", release="r@1", isrc="USSM18200429",
                   acoustid_id="aid-studio")
    live = _Audio(17051, "My Father's House (Nebraska Live)", length=313.85, album_record="NEB", album_extra="1",
                  isrc="USSM12503412", mb_trackid="live-rec", acoustid_id="aid-live")
    studio = _Audio(17061, "My Father’s House", length=307.48, album_record="NEB", album_extra="1",
                    isrc="USSM12503412", mb_trackid="live-rec", acoustid_id="aid-remaster")
    assert release.retire_held(FakeLib([track, live, studio]), decoder=lambda fp: []) == 0
    assert not live.removed and not studio.removed and quarantined == [] and recorded == []


def test_extras_one_track_with_no_release_item_are_named_to_each_other(quarantined, recorded) -> None:
    """Two extras of one record that are one track by an ID, and the release has its own
    copy under another ID.  Not "the same audio as 0 of the release's items": each event
    names the other extra and the evidence."""
    track = _Audio(9044, "My Father's House", length=307.0, album_record="NEB", release="r@1", isrc="USSM18200429",
                   acoustid_id="aid-studio")
    live = _Audio(17051, "My Father's House", length=308.1, album_record="NEB", album_extra="1",
                  isrc="USSM12503412", mb_trackid="live-rec", acoustid_id="aid-live")
    studio = _Audio(17061, "My Father’s House", length=307.48, album_record="NEB", album_extra="1",
                    isrc="USSM12503412", mb_trackid="live-rec", acoustid_id="aid-remaster")
    assert release.retire_held(FakeLib([track, live, studio]), decoder=lambda fp: []) == 0
    assert not live.removed and not studio.removed and quarantined == []
    by_item = {kw["item_id"]: (kind, message, kw) for kind, message, kw in recorded}
    assert set(by_item) == {17051, 17061}
    kind, message, kw = by_item[17061]
    assert kind == "local" and kw["once_hours"] == 24
    assert "0 of the release's items" not in message
    assert message.startswith("[LOCAL] 17061 ") and "one track with extra(s) 17051 by " in message
    assert message.endswith("and with none of the release's items; left to music-audit-dupes")
    data = kw["data"]
    assert data["extras"] == [17051] and data["release_items"] == [] and data["left_to_dupes"] is True
    assert "USSM12503412" in data["evidence"] and data["origin"] == "extra, extras only"

def test_list_mixed_says_what_it_read_and_what_it_left_out(caplog) -> None:
    records = {
        "RTD": {"status": "imported", "blocklist": ["r0"], "spotify_album_ids": ["RTD"], "artist": "A", "name": "B"},
        "W1": {"status": "wanted"},
        "W2": {"status": "wanted"},
        "F": {"status": "failed"},
        "P": {"status": "fallback", "fallback_from": "partial", "spotify_album_ids": ["P"]},
        "Q": {"status": "imported", "origin": "request", "blocklist": ["r0"]},
    }
    with caplog.at_level(logging.INFO, logger="music_scan.release"):
        assert release.list_mixed(records, [], _listed()) == 2
    assert "[MIXED] A — B (RTD)" in caplog.text
    assert "2 imported album(s) mixed from several releases, of 2 read; not read: 2 wanted, 1 album request, 1 failed." in caplog.text
    assert "A clean result says nothing about those" in caplog.text


def test_mixed_reasons_a_whole_import_with_a_loose_spotdl_copy_is_not_mixed() -> None:
    """Zero 7 Simple Things (#295): imported whole since #279 after a reset by
    hand, plus one spotdl copy another playlist's store also lists, which retire
    leaves on purpose.  A reimport would grab the same release again."""
    record = {"name": "Simple Things", "artist": "Zero 7", "status": "imported", "blocklist": ["r0"],
              "playlists": {"keep": []}, "spotify_album_ids": ["Z7"]}
    release_items = [FakeItem(n, via="usenet", spotify_album_id="Z7", album_record="Z7", release="v@1")
                     for n in range(1, 12)]
    loose = FakeItem(20, via="spotdl", spotify_album_id="Z7")
    extra = FakeItem(21, via="usenet", spotify_album_id="Z7", album_record="Z7", album_extra="1")
    listed = _listed({20: {"keep", "aaaaaah"}})
    assert release.mixed_reasons("Z7", record, [*release_items, loose, extra], listed) == []
    # Nor any other leftover: the import already retired every copy a reimport would.
    stray = FakeItem(22, via="usenet", spotify_album_id="Z7", album="Simple Things (Remastered)")
    assert release.mixed_reasons("Z7", record, [*release_items, loose, stray], listed) == []


def test_mixed_reasons_before_279_ignores_loose_copies_but_not_top_ups() -> None:
    """A pre-#279 album still counts spotdl's top-ups (a reimport retires them),
    not a copy another playlist lists, and keeps its history's reasons."""
    record = {"status": "imported", "playlists": {"keep": []}, "spotify_album_ids": ["RTD"]}
    legacy = FakeItem(1, via="usenet", spotify_album_id="RTD")
    loose = FakeItem(2, via="spotdl", spotify_album_id="RTD")
    topup = FakeItem(3, via="spotdl", spotify_album_id="RTD")
    listed = _listed({2: {"keep", "aaaaaah"}, 3: {"keep"}})
    assert release.mixed_reasons("RTD", record, [legacy, loose], listed) == []
    assert release.mixed_reasons("RTD", record, [legacy, loose, topup], listed) == ["1 spotdl track(s) on the album"]
    assert release.mixed_reasons("RTD", {**record, "gaps": ["s3"], "blocklist": ["r0"]}, [legacy, loose],
                                 listed) == [
        "imported short of Spotify's tracklist ([PART]/[GAP])",
        "1 release(s) blocklisted before (their unmatched tracks rolled back)",
    ]


ALPHA = {"name": "Alpha", "artist": "Test Artist"}
ALPHA_PLUS = {"name": "Alpha Plus", "artist": "Test Artist"}


def test_group_replaced_by_claiming_record_and_unclaimed(tmp_path, ffmpeg) -> None:
    """#298: a file under every record that claims it, the rest unclaimed."""
    alpha = _m4a(tmp_path / "11-01 - One.m4a", album="Alpha", albumartist="Test Artist")
    both = _m4a(tmp_path / "12-02 - Two.m4a", album="Alpha Plus", albumartist="Test Artist")
    other = _m4a(tmp_path / "13-01 - Three.m4a", album="Gamma", albumartist="Test Artist")
    claimed, unclaimed = release.group_replaced({"A": ALPHA, "AP": ALPHA_PLUS},
                                                [alpha, both, other, tmp_path / "gone.m4a"])
    assert claimed == {"A": [alpha, both], "AP": [both]}
    assert unclaimed == [other, tmp_path / "gone.m4a"]


def test_list_replaced_counts_what_the_scan_pushes(tmp_path, ffmpeg, caplog) -> None:
    """#298: every only copy, by album with its --replaced command, then the
    unclaimed ones with their item ID and tags; the totals are the metric's."""
    import logging

    from music_scan.identity import Recordings

    _m4a(tmp_path / "21-01 - One.m4a", album="Alpha", albumartist="Test Artist", isrc="XX0000000001")
    only = _m4a(tmp_path / "22-02 - Two.m4a", album="Alpha", albumartist="Test Artist", isrc="XX0000000002")
    loser = _m4a(tmp_path / "23-07 - Seven.m4a", album="Gamma", albumartist="Test Artist", title="Seven",
                 isrc="XX0000000007")
    bare = _m4a(tmp_path / "loose.m4a")
    library = Recordings([FakeItem(1, isrc="XX0000000001")])
    records = {"A": ALPHA, "AP": ALPHA_PLUS}
    with caplog.at_level(logging.INFO, logger="music_scan.release"):
        counts = release.list_replaced(records, tmp_path, library)
    assert counts == {k: n for k, n in release.purge_replaced(tmp_path, library, 0).items() if k != "purged"}
    assert counts == {"superseded": 1, "only_copy": 3}
    out = caplog.text
    assert "[ALBUM] Test Artist — Alpha (A): 1 only copies" in out
    assert "music-album-audit-releases --replaced 'Test Artist — Alpha'" in out
    assert f"[ONLYCOPY] {only}\n" in out
    assert "Alpha Plus" not in out  # claims none of them
    assert f"[ONLYCOPY] {loser}: item 23; Test Artist — Seven [Gamma]; isrc XX0000000007" in out
    assert f"[ONLYCOPY] {bare}: no item ID; ? — ? [?]; no identity tags" in out
    assert "3 only copies in" in out and "1 on 1 album(s), 2 unclaimed; 1 superseded" in out


def test_audit_replaced_without_a_query_only_lists(monkeypatch) -> None:
    monkeypatch.setattr("sys.argv", ["music-album-audit-releases", "--replaced", "--apply", "--only-copies"])
    with pytest.raises(SystemExit) as exc:
        release.audit_main()
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# Extras sharing a title with the release (#306)
# ---------------------------------------------------------------------------

def _stop_making_sense():
    """Stop Making Sense (#306): the 1984 LP's Psycho Killer, two legacy extras of it
    from the 1999 and 2023 editions (other edits, no shared ID, no AcoustID), and a
    legacy extra the LP lacks altogether."""
    track = _Audio(3730, "Psycho Killer", length=258.0, album_record="SMS", release="lp@1", spotify_ids="sp-pk",
                   isrc="USWB18400001")
    se = _Audio(2555, "Psycho Killer - Live", length=268.0, album_record="SMS", album_extra="1", isrc="USWB19900001")
    dx = _Audio(2588, "Psycho Killer (Live) [2023 Remaster]", length=288.0, album_record="SMS", album_extra="1",
                spotify_ids="sp-pk-dx")
    bonus = _Audio(2590, "Genius of Love", length=300.0, album_record="SMS", album_extra="1")
    return track, se, dx, bonus


def test_retire_held_flags_extras_sharing_a_title_with_the_release_once(quarantined, caplog) -> None:
    track, se, dx, bonus = _stop_making_sense()
    lib = FakeLib([track, se, dx, bonus])
    with caplog.at_level("INFO"):
        assert release.retire_held(lib, decoder=lambda fp: []) == 0
    assert not se.removed and not dx.removed and quarantined == []  # reported, never merged
    assert se[release.TWIN] == dx[release.TWIN] == "3730" and release.TWIN not in bonus
    assert caplog.text.count("[SAMETITLE]") == 2
    assert "[SAMETITLE] 2555 The Hold Steady — Psycho Killer - Live" in caplog.text
    assert "the release's 3730 (258s) has its title, but no ID agrees" in caplog.text
    caplog.clear()
    stored = se.stored
    with caplog.at_level("INFO"):
        release.retire_held(lib, decoder=lambda fp: [])
    assert "[SAMETITLE]" not in caplog.text and se.stored == stored  # once, not every scan
    # The pair's release item went (the operator merged it the other way): the stamp goes too.
    release.retire_held(FakeLib([se, dx, bonus]), decoder=lambda fp: [])
    assert release.TWIN not in se and release.TWIN not in dx


def test_list_twins_gives_each_pair_its_merge_command(caplog) -> None:
    track, se, dx, bonus = _stop_making_sense()
    twins = release.title_twins([track, se, dx, bonus])
    assert {k: [(e.id, t.id) for e, t in v] for k, v in twins.items()} == {"SMS": [(2555, 3730), (2588, 3730)]}
    records = {"SMS": {"artist": "Talking Heads", "name": "Stop Making Sense"}}
    with caplog.at_level("INFO"):
        assert release.list_twins(records, twins, {"sp-pk": 268.0}) == 1
    assert "[SAMETITLE] Talking Heads — Stop Making Sense (SMS): 2 local-only extra(s) share a title" in caplog.text
    # The keeper is the release item, though the extra is the Spotify-length copy: the album is the unit (#311).
    assert "2555 Psycho Killer - Live (268s, legacy) ~ 3730 (258s): music-audit-dupes --merge 3730 2555" in caplog.text
    assert "1 album(s) with local-only extras sharing a title" in caplog.text


@pytest.fixture
def recorded(monkeypatch):
    """The events the release check records (homelab#2413): ``(kind, message, kwargs)``."""
    from music_fetch import events

    calls: list = []
    monkeypatch.setattr(events, "record", lambda kind, message, **kw: calls.append((kind, message, kw)))
    return calls


RG = "6e0a6c2a-2d38-3d3c-9d38-4f0c2b5b7a11"


def test_retire_records_retire_and_local_events_under_the_kept_releases_group(quarantined, recorded) -> None:
    old = [_cd("deluxe@1", n) for n in range(1, 13)]
    new = [_cd("cd@2", n, mb_releasegroupid=RG) for n in range(1, 12)]
    release.retire(FakeLib([*old, *new]), "BOYS", BOYS, "cd@2", None, _listed())
    kinds = [k for k, _, _ in recorded]
    assert kinds == ["retire"] * 11 + ["local"]
    _, message, kw = recorded[0]
    assert message == "[RETIRE] 1 None — Track 1 [None] (release deluxe@1)"
    assert kw["release_group"] == RG and kw["spotify_album_id"] == "BOYS" and kw["item_id"] == 1
    assert kw["source"] == "release"


def _on(release_id, titles, start=1, **fields):
    """A release's items on record CURTIS, each its own recording: no ID agrees with another release's."""
    return [FakeItem(start + n, via="usenet", album_record="CURTIS", release=release_id, title=title,
                     isrc=f"XX{release_id[:3].upper()}{n:07d}", **fields) for n, title in enumerate(titles)]


CURTIS = {"name": "Curtis Live!", "artist": "Curtis Mayfield", "playlists": {"fancy": []},
          "spotify_album_ids": ["CURTIS"], "reimport": True}
# 670's two releases: 3 of the right album's 13 titles are on Live In Europe, as other recordings.
RIGHT = ["We've Only Just Begun", "People Get Ready", "Gypsy Woman", "I Plan to Stay a Believer", "We're a Winner",
         "Stare and Stare", "Check Out Your Mind", "The Makings of You", "Stone Junkie", "Rap Intro",
         "We the People Who Are Darker Than Blue", "(Don't Worry) If There's a Hell Below We're All Going to Go",
         "Mighty Mighty"]
EUROPE = ["We've Only Just Begun", "People Get Ready", "Gypsy Woman", "Introduction", "Ice-9", "Back to the World",
          "It's Alright / Amen", "Freddie's Dead", "Pusherman", "We've Gotta Have Peace", "Move on Up",
          "If There's a Hell Below", "When Seasons Change"]


def test_a_reimport_retires_another_album_whole(quarantined, recorded, caplog) -> None:
    """670 (homelab#2662): all 13 of Live In Europe stayed as extras beside the right album."""
    old, new = _on("old@1", EUROPE), _on("new@2", RIGHT, 100)
    with caplog.at_level(logging.INFO, logger="music_scan.release"):
        assert release.retire(FakeLib([*old, *new]), "CURTIS", CURTIS, "new@2", None, _listed()) == 13
    assert quarantined == old and not any(i.get(release.EXTRA) for i in old)
    assert [k for k, _, _ in recorded] == ["retire"] * 13
    _, message, kw = recorded[0]
    assert message == ("[RETIRE] 1 None — We've Only Just Begun [None] (release old@1): "
                       "another album: holds 3 of the kept release's 13 titles")
    assert kw["data"]["reason"] == "another album: holds 3 of the kept release's 13 titles"
    assert "unheld" not in kw["data"]


def test_an_ordinary_import_keeps_another_albums_items_as_extras(quarantined, recorded) -> None:
    old, new = _on("old@1", EUROPE), _on("new@2", RIGHT, 100)
    record = {k: v for k, v in CURTIS.items() if k != "reimport"}
    assert release.retire(FakeLib([*old, *new]), "CURTIS", record, "new@2", None, _listed()) == 0
    assert quarantined == [] and all(i[release.EXTRA] == "1" for i in old)
    assert [k for k, _, _ in recorded] == ["local"] * 13


def test_a_reimport_keeps_a_deluxes_bonus_tracks(quarantined) -> None:
    """The denominator is the kept release: a standard edition under its deluxe, as
    Sign O' the Times' 2CD under its Super Deluxe's 92 items, holds every title."""
    deluxe = _on("old@1", [*RIGHT, "Demo 1", "Demo 2", "Outtake", "B-Side", "Live 1", "Live 2", "Live 3", "Live 4"])
    standard = _on("new@2", RIGHT, 100)
    assert release.retire(FakeLib([*deluxe, *standard]), "CURTIS", CURTIS, "new@2", None, _listed()) == 0
    assert quarantined == [] and all(i[release.EXTRA] == "1" for i in deluxe)


def test_a_reimport_compares_titles_not_recordings(quarantined) -> None:
    """Album 1653's two releases share no recording ID: edition notes dropped, they are one album."""
    old = _on("old@1", [f"{t} (2011 Remaster)" for t in RIGHT])
    new = _on("new@2", RIGHT, 100)
    assert release.retire(FakeLib([*old, *new]), "CURTIS", CURTIS, "new@2", None, _listed()) == 0
    assert quarantined == [] and all(i[release.EXTRA] == "1" for i in old)


def test_an_old_release_holding_half_the_titles_stays(quarantined) -> None:
    titles = [f"Song {n}" for n in range(1, 9)]
    half = _on("old@1", [*titles[:4], "One", "Two", "Three", "Four"])
    under = _on("old@2", [*titles[:3], "One", "Two", "Three", "Four"], 50)
    new = _on("new@3", titles, 100)
    assert release.retire(FakeLib([*half, *under, *new]), "CURTIS", CURTIS, "new@3", None, _listed()) == 7
    assert quarantined == under and all(i[release.EXTRA] == "1" for i in half)


def test_a_new_release_under_four_titles_judges_nothing(quarantined) -> None:
    old, new = _on("old@1", EUROPE), _on("new@2", ["A", "B", "C"], 100)
    assert release.retire(FakeLib([*old, *new]), "CURTIS", CURTIS, "new@2", None, _listed()) == 0
    assert quarantined == []


def test_a_second_reimport_leaves_what_the_first_kept(quarantined, recorded) -> None:
    """A deluxe's bonus tracks left as extras hold none of the next release's titles, and
    its other tracks are gone: judged alone they would go.  An earlier extra isn't judged."""
    bonus = _on("deluxe@1", ["Demo 1", "Demo 2", "Outtake"], album_extra="1")
    wrong = _on("old@2", EUROPE, 20)
    new = _on("new@3", RIGHT, 100)
    assert release.retire(FakeLib([*bonus, *wrong, *new]), "CURTIS", CURTIS, "new@3", None, _listed()) == 13
    assert quarantined == wrong
    assert all(i[release.EXTRA] == "1" for i in bonus)
    assert sum(k == "local" for k, _, _ in recorded) == 3


def test_a_reimport_leaves_copies_of_no_release_as_now(quarantined) -> None:
    old, new = _on("old@1", EUROPE), _on("new@2", RIGHT, 100)
    topup = FakeItem(90, via="spotdl", spotify_album_id="CURTIS", spotify_ids="SPX", title="Superfly")
    legacy = FakeItem(91, via="usenet", album="Curtis Live!", albumartist="Curtis Mayfield", title="Superfly")
    lib = FakeLib([*old, *new, topup, legacy])
    assert release.retire(lib, "CURTIS", CURTIS, "new@2", None, _listed({90: {"fancy"}})) == 13
    assert quarantined == old and topup[release.EXTRA] == "1" and legacy[release.EXTRA] == "1"


def test_a_reimports_rollback_is_only_the_rollback(quarantined, recorded) -> None:
    """A [WRONG] import drops its own release: no old release is judged, and no reason is given."""
    old, new = _on("old@1", EUROPE), _on("new@2", RIGHT, 100)
    assert release.retire(FakeLib([*old, *new]), "CURTIS", CURTIS, None, "new@2", _listed()) == 13
    assert quarantined == new and not any("reason" in kw["data"] for _, _, kw in recorded)


def test_a_wanted_track_only_an_old_item_held_is_named_and_goes_back_on_the_want_list(quarantined, recorded) -> None:
    """homelab#2662: the entry goes empty, the event names the playlist, and the store's want
    list has it at the next nightly: nothing holds it, and a Usenet file holds no URL back."""
    from music_fetch import store
    from music_scan.identity import Recordings

    old, new = _on("old@1", EUROPE), _on("new@2", RIGHT, 100)
    wanted, held = old[3], old[0]
    new[0]["isrc"] = held["isrc"]  # the kept release holds this one's recording
    lib = FakeLib([*old, *new])
    listed = _listed({wanted.id: {"fancy", "soft"}, held.id: {"fancy"}})
    assert release.retire(lib, "CURTIS", CURTIS, "new@2", None, listed) == 13
    by_item = {kw["item_id"]: (message, kw["data"]) for _, message, kw in recorded}
    assert by_item[wanted.id][1]["unheld"] == ["fancy", "soft"]
    assert by_item[wanted.id][0].endswith("; no item holds it now for fancy, soft")
    assert "unheld" not in by_item[held.id][1]

    left = Recordings(new)
    songs = [{"url": "https://open.spotify.com/track/wanted", "isrc": wanted["isrc"]},
             {"url": "https://open.spotify.com/track/held", "isrc": held["isrc"]}]
    resolves = lambda song: left.holds_item(FakeItem(0, isrc=song["isrc"]))  # noqa: E731
    assert store.want_list(songs, resolves) == ["https://open.spotify.com/track/wanted"]


def test_retire_held_same_audio_is_one_merge_event(quarantined, recorded) -> None:
    track, extra = _stay_positive(spotify_ids="sp-old")
    other = _Audio(3790, "Navy Sheets", album_record="SP", release="r@2", acoustid_id="aid-8")
    release.retire_held(FakeLib([track, other, extra]), decoder=lambda fp: [])
    (kind, _, kw), = recorded
    assert kind == "merge" and kw["item_id"] == track.id and kw["data"]["why"] == "extra, same audio"
    assert kw["data"]["merged"] == extra.id


def test_claim_fallback_stamps_a_requests_verified_tracks_with_its_key() -> None:
    """homelab#2478: a fallback track goes to the request record whose MusicBrainz songs hold its recording."""
    records = {
        "7": {"origin": "request", "status": "fallback", "album_songs": [{"song_id": "rec-1"}, {"song_id": "rec-2"}]},
        "8": {"origin": "request", "status": "filled", "album_songs": [{"song_id": "rec-2"}]},
        "9": {"status": "imported", "album_songs": [{"song_id": "rec-3"}]},  # a playlist's: Spotify songs
    }
    one = FakeItem(1, fallback_recording="rec-1", title="One")
    shared = FakeItem(2, fallback_recording="rec-2", title="Two")  # on two requests: the one in fallback
    playlist = FakeItem(3, fallback_recording="rec-3")
    stamped = FakeItem(4, fallback_recording="rec-1", album_record="7")
    loose = FakeItem(5, title="Loose")
    claimed = release.claim_fallback([one, shared, playlist, stamped, loose], records)
    assert claimed == [one, shared]
    assert one["album_record"] == "7" and shared["album_record"] == "7" and one.stored == 1
    assert not playlist.get("album_record") and not loose.get("album_record")


def test_claim_fallback_leaves_an_ambiguous_track_for_the_next_scan(caplog, recorded) -> None:
    records = {"7": {"origin": "request", "status": "fallback", "album_songs": [{"song_id": "rec-1"}]},
               "8": {"origin": "request", "status": "fallback", "album_songs": [{"song_id": "rec-1"}]}}
    item = FakeItem(1, fallback_recording="rec-1")
    assert release.claim_fallback([item], records) == []
    assert not item.get("album_record") and "[UNCLAIMED]" in caplog.text
    # homelab#2590: the decision not to stamp is an event too, once a day while it stands.
    (kind, message, kw), = recorded
    assert kind == "claimed" and message == "[UNCLAIMED] 1 None: 2 album request(s) hold recording rec-1; not stamped"
    assert kw["item_id"] == 1 and kw["once_hours"] == 24
    assert kw["data"]["claimed"] is False and kw["data"]["keys"] == ["7", "8"]


def test_a_claimed_fallback_track_is_a_claimed_event_on_its_request(recorded) -> None:
    """homelab#2590: the stamp names the request's album, so album_history shows the track joining it."""
    rg = "6e0a6c2a-2d38-3d3c-9d38-4f0c2b5b7a11"
    records = {"7": {"origin": "request", "status": "fallback", "release_group": rg, "spotify_album_ids": [],
                     "album_songs": [{"song_id": "rec-1"}]}}
    item = FakeItem(1, fallback_recording="rec-1", title="One")
    assert release.claim_fallback([item], records) == [item]
    (kind, message, kw), = recorded
    assert kind == "claimed" and message == "[CLAIM] 1 One: album request 7's track (recording rec-1)"
    assert kw["item_id"] == 1 and kw["release_group"] == rg and kw["spotify_album_id"] is None
    assert kw["data"]["key"] == "7" and kw["data"]["claimed"] is True and kw["data"]["recording"] == "rec-1"


def test_an_album_requests_album_is_never_mixed() -> None:
    """homelab#2478: a request has no Spotify album to find its items on, but its release was
    imported whole; a release that failed for it before (its blocklist) mixes nothing."""
    record = {"status": "imported", "origin": "request", "blocklist": ["r0"], "fallback_from": "failed"}
    assert release.mixed_reasons("7", record, [], set()) == []


# homelab#2545: a release-group merge of two imported records.
def _at(t: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def _ed(id_, rel, n, **f):
    """Track *n* of release *rel* on record 1470: ISRC USPR0000000n."""
    return FakeItem(id_, **{"via": "usenet", "album_record": "1470", "release": rel, "isrc": f"USPR0000{n:04d}",
                            "title": f"Track {n}", "length": 200.0 + n, **f})


def _purple(imported_at: int, **f) -> dict:
    return {"name": "Purple Rain (Deluxe)", "artist": "Prince", "status": "imported",
            "imported_at": _at(imported_at), "playlists": {"keep": []}, "spotify_album_ids": ["PR"], **f}


def _editions():
    """The standard edition (9 tracks, imported first) and the deluxe (12, later)."""
    std = [_ed(n, "std@1000", n) for n in range(1, 10)]
    deluxe = [_ed(100 + n, "dlx@2000", n) for n in range(1, 13)]
    return std, deluxe


def test_retire_merged_keeps_the_survivors_own_release_imported_last(quarantined) -> None:
    """Purple Rain (homelab#2545): the survivor imported the deluxe, the
    absorbed record the standard edition before it.  The standard's tracks the
    deluxe holds go; nothing is left on the record but the deluxe."""
    std, deluxe = _editions()
    records = {"1470": _purple(2100)}
    lib = FakeLib([*std, *deluxe])
    assert release.retire_merged(lib, records, _listed()) == 9
    assert quarantined == std
    assert not any(i.get(release.EXTRA) for i in deluxe)
    lib.items = deluxe  # quarantined: out of the library, so the next scan has nothing to do
    assert release.merged(lib.all_items(), records) == []


def test_retire_merged_keeps_the_survivors_release_when_the_absorbed_one_came_later(quarantined) -> None:
    """The survivor imported the standard edition; the absorbed record's
    deluxe, imported after it, loses the tracks the standard holds and keeps
    its bonus tracks on the album as local-only extras."""
    std, deluxe = _editions()
    lib = FakeLib([*std, *deluxe])
    assert release.retire_merged(lib, {"1470": _purple(1100)}, _listed()) == 9
    assert quarantined == deluxe[:9]
    for item in deluxe[9:]:
        assert item[release.EXTRA] == "1" and item["album_record"] == "1470" and item["canon_wait"] == "1"
    assert not any(i.get(release.EXTRA) for i in std)
    lib.items = [*std, *deluxe[9:]]
    assert release.merged(lib.all_items(), {"1470": _purple(1100)}) == []  # the extras don't count


def test_retire_merged_keeps_a_copy_whose_recording_id_matches_only_at_another_length(quarantined) -> None:
    """homelab#2540's guard holds here too: a sibling-guessed recording ID at
    another length is another recording, so the copy stays as an extra."""
    survivor = [FakeItem(1, album_record="1470", release="dlx@2000", mb_trackid="rec-1", length=300.0)]
    other = FakeItem(2, album_record="1470", release="std@1000", mb_trackid="rec-1", length=320.0)
    lib = FakeLib([*survivor, other])
    assert release.retire_merged(lib, {"1470": _purple(2100)}, _listed()) == 0
    assert quarantined == [] and other[release.EXTRA] == "1"


def test_retire_merged_takes_the_best_copy_of_a_record_waiting_for_a_better_one(quarantined) -> None:
    std, deluxe = _editions()
    record = _purple(5000, status="wanted", best_copy={"guid": "std", "release": "std@1000", "missing": 1})
    assert release.retire_merged(FakeLib([*std, *deluxe]), {"1470": record}, _listed()) == 9
    assert quarantined == deluxe[:9]


@pytest.mark.parametrize("record", [
    _purple(2100, status="grabbed"),                 # mid-import: the import retires them
    _purple(2100, import_started=3000),
    _purple(2100, status="wanted"),                  # reset for a reimport
])
def test_retire_merged_leaves_a_record_its_import_will_retire(quarantined, record) -> None:
    std, deluxe = _editions()
    assert release.retire_merged(FakeLib([*std, *deluxe]), {"1470": record}, _listed()) == 0
    assert quarantined == [] and not any(i.get(release.EXTRA) for i in [*std, *deluxe])


def test_retire_merged_leaves_a_record_whose_own_release_nothing_tells(quarantined, caplog) -> None:
    std, deluxe = _editions()
    for record in ({**_purple(0), "imported_at": None}, _purple(500)):  # no imported_at; both started after it
        assert release.retire_merged(FakeLib([*std, *deluxe]), {"1470": record}, _listed()) == 0
    assert quarantined == [] and caplog.text.count("[MULTI]") == 2


def test_retire_merged_leaves_records_of_one_release_and_other_records_alone(quarantined) -> None:
    std, deluxe = _editions()
    extra = _ed(50, "std@1000", 3, album_extra="1")
    other = [_ed(200 + n, "x@1500", n, album_record="9") for n in range(1, 3)]
    records = {"1470": _purple(2100), "9": {**_purple(1600), "name": "Other"}}
    assert release.merged([*deluxe, extra, *other], records) == []
    assert release.retire_merged(FakeLib([*deluxe, extra, *other]), records, _listed()) == 0
    assert quarantined == []


def test_list_merged_lists_what_the_scan_retires_and_moves_nothing(quarantined, caplog) -> None:
    import logging

    std, deluxe = _editions()
    with caplog.at_level(logging.INFO):
        assert release.list_merged([*std, *deluxe], {"1470": _purple(1100)}, _listed()) == 1
    assert quarantined == [] and not any(i.stored for i in [*std, *deluxe])
    assert "keep std@1000: 9 item(s)" in caplog.text
    assert "9 → quarantine/replaced/, 3 stay as local-only extras" in caplog.text
    assert "[LOCAL] 110 " in caplog.text and "[RETIRE] 101 " in caplog.text


def _gold_rush():
    """After the Gold Rush (homelab#2601): the 50th anniversary release's track and the
    2009 remaster's copy share only beets' recording ID; the copy holds the soft
    playlist's entry by the remaster's Spotify ID and the ISRC."""
    kept = FakeItem(3809, via="usenet", album_record="153", release="50th@1000", title="After the Gold Rush",
                    spotify_ids="SP50", isrc="", mb_trackid="rec-agr", length=226.9, sources="keep")
    copy = FakeItem(16660, via="usenet", album_record="153", release="2009@2000", title="After the Gold Rush",
                    spotify_ids="SP2009", isrc="USRE10900209", mb_trackid="rec-agr", length=227.4,
                    sources="soft,fancy")
    return kept, copy


def test_retire_hands_a_copys_ids_to_the_release_item_holding_its_recording(quarantined, recorded) -> None:
    """homelab#2601: the copy leaves the library, so the item that holds its recording takes
    the IDs a playlist entry resolves by, as a merge would; the retire event says so."""
    kept, copy = _gold_rush()
    record = {"name": "After the Gold Rush", "artist": "Neil Young", "spotify_album_ids": ["GR50"]}
    assert release.retire(FakeLib([kept, copy]), "153", record, "50th@1000", None, _listed()) == 1
    assert quarantined == [copy]
    assert kept["spotify_ids"] == "SP50,SP2009" and kept["isrc"] == "USRE10900209"
    assert kept["sources"] == "keep,soft,fancy" and kept.stored == 1 and kept.written == 1
    (kind, message, kw), = recorded
    assert kind == "retire" and message.endswith("(release 2009@2000); SP2009, USRE10900209 → 3809")
    assert kw["data"]["ids_to"] == 3809 and kw["data"]["spotify_ids"] == ["SP2009"]
    assert kw["data"]["isrc"] == ["USRE10900209"]


def test_retire_hands_nothing_the_holder_has_or_a_rolled_back_release_has(quarantined, recorded) -> None:
    kept, copy = _gold_rush()
    kept["spotify_ids"], kept["isrc"], kept["sources"] = "SP50,SP2009", "USRE10900209", "soft,fancy"
    record = {"name": "After the Gold Rush", "artist": "Neil Young", "spotify_album_ids": ["GR50"]}
    assert release.retire(FakeLib([kept, copy]), "153", record, "50th@1000", None, _listed()) == 1
    assert kept.stored == 0 and kept.written == 0 and "ids_to" not in recorded[0][2]["data"]
    kept, copy = _gold_rush()
    assert release.retire(FakeLib([kept, copy]), "153", record, None, "2009@2000", _listed()) == 1
    assert kept["spotify_ids"] == "SP50" and kept.stored == 0  # a rolled-back release's files are the wrong ones


def test_retire_held_hands_a_now_held_extras_ids_over(quarantined, recorded) -> None:
    kept, copy = _gold_rush()
    copy[release.EXTRA] = "1"
    assert release.retire_held(FakeLib([kept, copy]), decoder=lambda fp: []) == 1
    assert quarantined == [copy] and kept["spotify_ids"] == "SP50,SP2009" and kept["isrc"] == "USRE10900209"
    assert recorded[0][2]["data"]["ids_to"] == 3809


def test_retire_merged_records_which_release_it_keeps_and_why(quarantined, recorded) -> None:
    """homelab#2601: the [MERGED] decision is a merged_releases event, ahead of its retires."""
    std, deluxe = _editions()
    record = _purple(1100, release_group=RG)
    assert release.retire_merged(FakeLib([*std, *deluxe]), {"1470": record}, _listed()) == 9
    kind, message, kw = recorded[0]
    assert kind == "merged_releases" and message.startswith("[MERGED] Prince — Purple Rain (Deluxe) (1470): keeps")
    assert kw["spotify_album_id"] == "PR" and kw["release_group"] == RG and kw["once_hours"] is None
    assert kw["data"] == {"key": "1470", "album": "Prince — Purple Rain (Deluxe)", "kept": "std@1000",
                          "why": "the newest release whose import started by the record's imported_at",
                          "releases": {"dlx@2000": 12, "std@1000": 9}}
    assert [k for k, _, _ in recorded[1:]] == ["retire"] * 9 + ["local"] * 3
    recorded.clear()
    best = _purple(5000, status="wanted", best_copy={"guid": "std", "release": "std@1000", "missing": 1})
    release.retire_merged(FakeLib([*std, *deluxe]), {"1470": best}, _listed())
    assert recorded[0][2]["data"]["why"] == "its best_copy, kept while it waits for a better copy"


def test_retire_merged_records_a_record_whose_own_release_nothing_tells_once_a_day(quarantined, recorded) -> None:
    std, deluxe = _editions()
    assert release.retire_merged(FakeLib([*std, *deluxe]), {"1470": _purple(500)}, _listed()) == 0
    (kind, message, kw), = recorded
    assert kind == "merged_releases" and message.startswith("[MULTI] ") and kw["once_hours"] == 24
    assert kw["data"]["kept"] is None and kw["data"]["releases"] == {"dlx@2000": 12, "std@1000": 9}


def test_own_release_is_the_newest_started_by_imported_at() -> None:
    releases = {"a@1000": 3, "b@2000": 3, "c@3000": 3, "odd": 1}
    assert release.own_release(_purple(2500), releases) == "b@2000"
    assert release.own_release(_purple(2000), releases) == "b@2000"
    assert release.own_release(_purple(999), releases) is None
    assert release.own_release(_purple(999, best_copy={"release": "c@3000"}), releases) == "c@3000"


# --- other artists' albums in a job (homelab#4272) ---

LOVE_SONGS = {"name": "69 Love Songs", "artist": "The Magnetic Fields",
              "playlists": {"later": [["Reno Dakota", "The Magnetic Fields"]]}}


def _run_set_apart(tmp_path: Path, record: dict, albums: list[tuple]) -> tuple[dict | None, int, list[str]]:
    """:func:`release.set_apart` on a job of *albums*, each ``(files, album, artist[, album artist])``
    (an album of None: untagged files): its finding, the count left, and what went to retired/."""
    job, replaced = tmp_path / "job", tmp_path / "replaced"
    tags = {}
    for i, (n, album, artist, *albumartist) in enumerate(albums):
        for track in range(1, n + 1):
            f = job / str(i) / f"{i}-{track:02d}.mp3"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.touch()
            tags[f] = release._Tags(album=album, artist=artist, title=f"Song {track}",
                                    albumartist=albumartist[0] if albumartist else artist)
    found = release.set_apart(job, "3990", record, replaced, read=tags.get)
    retired = replaced / release.RETIRED
    return found, len(release.audio_files(job)), sorted(p.name for p in retired.iterdir()) if retired.exists() else []


def test_set_apart_takes_other_artists_albums_out(tmp_path: Path) -> None:
    found, left, retired = _run_set_apart(tmp_path, LOVE_SONGS, [
        (5, "69 Love Songs", "The Magnetic Fields"), (2, "Le Tigre", "Le Tigre"),
        (1, "Pulp Fiction", "Dick Dale", "Various Artists")])
    assert found == {"files": 8, "others": 3, "refused": False,
                     "albums": ["Le Tigre — Le Tigre", "Various Artists — Pulp Fiction"]}
    assert left == 5
    # Under retired/ and not a bare number, as a dropped format's files.
    assert retired == ["album3990-1-01.mp3", "album3990-1-02.mp3", "album3990-2-01.mp3"]


@pytest.mark.parametrize("own, refused", [(3, False), (2, True)])
def test_set_apart_refuses_a_job_mostly_of_other_albums_and_moves_nothing(tmp_path: Path, own, refused) -> None:
    """Most is more than half: at half the album's own files are still imported."""
    found, left, retired = _run_set_apart(tmp_path, LOVE_SONGS, [
        (own, "69 Love Songs", "The Magnetic Fields"), (2, "Le Tigre", "Le Tigre"), (1, "Play", "Moby")])
    assert found["refused"] is refused
    assert (left, len(retired)) == ((5, 0) if refused else (3, 3))


@pytest.mark.parametrize("record, albums", [
    # One album, many artists, whatever the tags call it or its artist.
    ({"name": "Pulp Fiction", "artist": "Various Artists"},
     [(1, "Tarantino's Finest", a, "Various Artists") for a in ("Dick Dale", "Al Green", "Urge Overkill")]),
    ({"name": "Garden State", "artist": "Zach Braff"},
     [(1, "Music From Garden State", a, "Various Artists") for a in ("Coldplay", "The Shins", "Zero 7")]),
    # Its discs named apart are still one album.
    ({"name": "Global Underground", "artist": "Nick Warren"},
     [(3, "GU 008 CD1", "Orbital", "Various"), (3, "GU 008 CD2", "Leftfield", "Various")]),
    # A Various Artists record has no artist to differ from, whatever its files name.
    ({"name": "Pulp Fiction", "artist": "Various Artists"},
     [(1, "Surfers' Choice", "Dick Dale"), (1, "Let's Stay Together", "Al Green")]),
    # The tracklist names the artists: files tagged with the albums they first came out on.
    ({"name": "Garden State", "artist": "Zach Braff",
      "playlists": {"later": [["Don't Panic", "Coldplay"], ["New Slang", "The Shins"]]}},
     [(1, "Parachutes", "Coldplay"), (1, "Oh, Inverted World", "The Shins")]),
    # A guest's track on the album, in an edition of it; and the artist's other album.
    (LOVE_SONGS, [(3, "69 Love Songs", "The Magnetic Fields"), (1, "69 Love Songs (Remastered)", "Dudley Klute"),
                  (2, "Holiday", "Magnetic Fields")]),
    # Nothing to read, or in another script: nothing says it is another's.
    (LOVE_SONGS, [(3, "69 Love Songs", "The Magnetic Fields"), (3, None, None), (3, "Группа крови", "Кино"),
                  (3, "Holiday", None)]),
    ({"name": "Группа крови", "artist": "Кино"}, [(3, "Gruppa Krovi", "Kino"), (3, "Play", "Moby")]),
], ids=["compilation", "compilation by a person", "discs", "various artists record", "tracklist", "guest",
        "unreadable files", "unreadable record"])
def test_set_apart_leaves_what_may_be_the_albums(tmp_path: Path, record, albums) -> None:
    found, left, retired = _run_set_apart(tmp_path, record, albums)
    assert found is None and retired == []
    assert left == sum(a[0] for a in albums)


def test_set_apart_keeps_an_unreadable_file(tmp_path: Path) -> None:
    """The real tag read on files that are no audio: nothing is known, so nothing goes."""
    job = tmp_path / "job"
    _files(job, [{"name": "01.mp3"}, {"name": "02.mp3"}])
    assert release.set_apart(job, "3990", LOVE_SONGS, tmp_path / "replaced") is None
    assert len(release.audio_files(job)) == 2


# --- one format per job (homelab#2671) ---

# Album 1748's nine tracks, with the library's lengths, MP3 second (the FLAC's through its
# .m4a): up to 5.8 s apart, either way.  Its apostrophes differed between the copies too.
THE_DUDE = [
    ("Ai No Corrida", 386.85, 389.0), ("Dude", 337.69, 335.0), ("Just Once", 273.46, 271.0),
    ("Betcha’ Wouldn’t Hurt Me", 214.16, 216.25), ("Something Special", 237.85, 237.76),
    ("Razzamatazz", 255.86, 250.07), ("One Hundred Ways", 259.02, 259.04), ("Velas", 245.85, 245.83),
    ("Turn On The Action", 260.02, 257.0),
]


def _files(job: Path, specs: list[dict]) -> dict[Path, dict]:
    """Empty files in *job* for *specs* (``name`` relative to it, then what a tag read gives)."""
    by_path = {}
    for spec in specs:
        path = job / spec["name"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        by_path[path] = spec
    return by_path


def _run_one_format(tmp_path: Path, specs: list[dict], key: str = "1748") -> tuple[dict | None, list[str], Path]:
    """:func:`release.one_format` on a job of *specs*: its result, the files left, and replaced/."""
    job, replaced = tmp_path / "job", tmp_path / "replaced"
    job.mkdir()
    by_path = _files(job, specs)

    def read(f: Path, root: Path) -> release.SourceFile | None:
        spec = by_path[f]
        if spec.get("unreadable"):
            return None
        return release.SourceFile(
            f, spec.get("format") or {".flac": "FLAC", ".mp3": "MP3", ".m4a": "AAC"}[f.suffix],
            spec.get("bitrate", {".flac": 870000, ".mp3": 320000, ".m4a": 256000}[f.suffix]),
            spec.get("length", 200.0), release._folder(f.parent.relative_to(root)), spec.get("disc", 0) or 1,
            spec.get("track", 1), release._fold(spec.get("title", "Song")), release._fold(spec.get("album")),
            spec.get("isrc", ""), spec.get("recording", ""))

    choice = release.one_format(job, key, replaced, read=read)
    return choice, sorted(p.relative_to(job).as_posix() for p in job.rglob("*") if p.is_file()), replaced


def _album(ext: str, folder: str = "", n: int = 3, **tags) -> list[dict]:
    """*n* tracks in format *ext*, each a position and a title of its own."""
    return [{"name": f"{folder}{i:02d} - Song {i}{ext}", "track": i, "title": f"Song {i}", **tags}
            for i in range(1, n + 1)]


def test_one_format_keeps_the_flac_of_album_1748_shape(tmp_path: Path) -> None:
    """One job, the record twice, side by side: 9 FLACs, which beets would convert to the
    library's ``.m4a``, and 9 MP3s of the same tracks.  The FLAC stays, judged as the
    source it is, although a 320k MP3's bitrate would beat the AAC it becomes."""
    flac = [{"name": f"{i:02d} - {t}.flac", "track": i, "title": t, "length": a}
            for i, (t, a, _) in enumerate(THE_DUDE, 1)]
    mp3 = [{"name": f"{i:02d} - {t}.mp3", "track": i, "title": t.replace("’", "'"), "length": b}
           for i, (t, _, b) in enumerate(THE_DUDE, 1)]
    choice, left, replaced = _run_one_format(tmp_path, flac + mp3)
    assert choice == {"kept": "FLAC (870 kbps)", "dropped": ["MP3 (320 kbps)"], "tracks": 9}
    assert left == sorted(spec["name"] for spec in flac)
    moved = sorted(p.name for p in (replaced / release.RETIRED).iterdir())
    assert moved == sorted(f"album1748-{spec['name']}" for spec in mp3)
    # Under retired/ it is held, so the purge takes it in time and it counts as no only copy.
    assert release.retired(replaced / release.RETIRED / moved[0])


def test_one_format_between_lossy_formats_the_higher_bitrate_stays(tmp_path: Path) -> None:
    choice, left, _ = _run_one_format(tmp_path, _album(".m4a") + _album(".mp3"))
    assert choice == {"kept": "MP3 (320 kbps)", "dropped": ["AAC (256 kbps)"], "tracks": 3}
    assert all(name.endswith(".mp3") for name in left)


def test_one_format_two_lossless_formats_keep_the_higher_bitrate(tmp_path: Path) -> None:
    alac = _album(".m4a", format="ALAC", bitrate=900000)
    choice, left, _ = _run_one_format(tmp_path, alac + _album(".flac"))
    assert choice["kept"] == "ALAC (900 kbps)"
    assert all(name.endswith(".m4a") for name in left)


def test_one_format_three_formats_keep_one(tmp_path: Path) -> None:
    choice, left, _ = _run_one_format(tmp_path, _album(".flac") + _album(".mp3") + _album(".m4a"))
    assert choice == {"kept": "FLAC (870 kbps)", "dropped": ["MP3 (320 kbps)", "AAC (256 kbps)"], "tracks": 3}
    assert all(name.endswith(".flac") for name in left)


@pytest.mark.parametrize(("flac_folder", "mp3_folder"), [
    ("FLAC/", "MP3/"),
    ("Artist - Album [FLAC]/", "Artist - Album [MP3 320]/"),
    ("Album (24bit)/", "Album (V0)/"),
    ("Album [FLAC 24-96]/", "Album [MP3 320kbps]/"),
    ("Album [24bit 44.1kHz]/", "Album/"),
    ("FLAC/", ""),
])
def test_one_format_folders_that_only_name_a_format_are_one_album(tmp_path: Path, flac_folder, mp3_folder) -> None:
    choice, left, _ = _run_one_format(tmp_path, _album(".flac", flac_folder) + _album(".mp3", mp3_folder))
    assert choice is not None and all(name.endswith(".flac") for name in left)


def test_one_format_two_discs_in_two_formats_keep_one_format(tmp_path: Path) -> None:
    """Both discs are in both formats, so each file has its twin, disc by disc."""
    specs = []
    for ext in (".flac", ".mp3"):
        for disc, folder in ((1, "CD1/"), (2, "CD2/")):
            specs += [{"name": f"{folder}{i:02d}{ext}", "track": i, "title": f"D{disc} {i}", "disc": disc}
                      for i in (1, 2)]
    choice, left, _ = _run_one_format(tmp_path, specs)
    assert choice == {"kept": "FLAC (870 kbps)", "dropped": ["MP3 (320 kbps)"], "tracks": 4}
    assert left == ["CD1/01.flac", "CD1/02.flac", "CD2/01.flac", "CD2/02.flac"]


def test_one_format_a_2lp_numbered_twice_with_no_disc_tags_keeps_one_format(tmp_path: Path) -> None:
    """Album 1897's shape, *Exile On Main Street*: 01 to 09 twice on one disc number.
    Position alone repeats, so the title has to tell the two sides apart."""
    sides = [(1, "Rocks Off"), (1, "Happy"), (2, "Rip This Joint"), (2, "Turd on the Run")]
    specs = [{"name": f"{folder}{track:02d} - {title}{ext}", "track": track, "title": title}
             for folder, ext in (("FLAC/", ".flac"), ("MP3/", ".mp3")) for track, title in sides]
    choice, left, _ = _run_one_format(tmp_path, specs)
    assert choice == {"kept": "FLAC (870 kbps)", "dropped": ["MP3 (320 kbps)"], "tracks": 4}
    assert all(name.startswith("FLAC/") for name in left)


def _same_but(ext: str = ".mp3", **changes) -> list[dict]:
    """:func:`_album` in *ext*, track 2 with *changes*."""
    return [{**spec, **changes} if spec["track"] == 2 else spec for spec in _album(ext)]


@pytest.mark.parametrize(("specs", "why"), [
    pytest.param(_album(".flac") + [{**s, "title": s["title"] + " (Clean)"} for s in _album(".mp3")],
                 "their tracks differ", id="clean-in-the-title"),
    pytest.param(_album(".flac", "Explicit/") + _album(".mp3", "Clean/"), "their tracks differ", id="clean-folder"),
    pytest.param(_album(".flac", "Album (Explicit) [FLAC]/") + _album(".mp3", "Album (Clean) [MP3]/"),
                 "their tracks differ", id="clean-folder-beside-format-words"),
    pytest.param(_album(".flac", isrc="USAAA0000001") + _album(".mp3", isrc="USAAA0000002"),
                 "hold different ISRCs", id="clean-by-isrc"),
    pytest.param(_album(".flac", recording="a") + _album(".mp3", recording="b"),
                 "name different recordings", id="other-recording"),
    pytest.param(_album(".flac", album="Album") + _album(".mp3", album="Album (Clean)"),
                 "name different albums", id="clean-by-album-tag"),
    pytest.param(_album(".flac", disc=1) + [{**s, "title": f"Other {s['track']}"} for s in _album(".mp3", disc=2)],
                 "their tracks differ", id="disc-2-reusing-numbers"),
    pytest.param(_album(".flac", disc=1) + _album(".mp3", disc=2), "their tracks differ",
                 id="disc-2-reusing-numbers-and-titles"),
    pytest.param(_album(".flac", "CD1/") + _album(".mp3", "CD2/"), "their tracks differ", id="disc-folders"),
    pytest.param(_album(".flac", "Disc 1/") + _album(".mp3", "Disc 2/"), "their tracks differ", id="disc-folders-spaced"),
    pytest.param(_album(".flac") + _same_but(length=240.0), "differ in length", id="alternate-take"),
    pytest.param(_album(".flac") + _album(".mp3", n=4), "their tracks differ", id="bonus-track-on-one-side"),
    pytest.param(_album(".flac") + _same_but(title="Song 3"), "their tracks differ", id="title-twice"),
    pytest.param(_album(".flac") + _same_but(track=4), "their tracks differ", id="title-alone-another-position"),
    pytest.param(_album(".flac") + _same_but(title="Another Song"), "their tracks differ",
                 id="position-alone-another-title"),
    pytest.param(_album(".flac") + _same_but(track=0), "no position or title", id="no-position"),
    pytest.param(_album(".flac") + _same_but(title=""), "no position or title", id="no-title"),
    pytest.param(_album(".flac") + _same_but(unreadable=True), "a file is unreadable", id="unreadable"),
    pytest.param(_album(".m4a") + _same_but(bitrate=0), "a file has no bitrate", id="no-bitrate"),
    pytest.param([{**s, "name": f"a{s['name']}"} for s in _album(".flac")] + _album(".flac") + _album(".mp3"),
                 "no position or title, or shares", id="two-unnumbered-discs"),
])
def test_one_format_anything_uncertain_imports_every_file(tmp_path: Path, caplog, specs, why) -> None:
    """The safe failure is both copies, as before: the whole job, not just the odd track."""
    with caplog.at_level(logging.INFO, logger="music_scan.release"):
        choice, left, replaced = _run_one_format(tmp_path, specs)
    assert choice is None
    assert left == sorted(spec["name"] for spec in specs)
    assert not replaced.exists()
    assert "[FORMAT] job holds " in caplog.text and why in caplog.text and "; importing them all" in caplog.text


def test_one_format_leaves_a_job_of_one_format_alone(tmp_path: Path, caplog) -> None:
    """Two discs of one format are no pair, whatever their numbers and titles."""
    specs = _album(".flac", "CD1/") + _album(".flac", "CD2/")
    with caplog.at_level(logging.INFO, logger="music_scan.release"):
        choice, left, _ = _run_one_format(tmp_path, specs)
    assert choice is None and len(left) == 6
    assert "[FORMAT]" not in caplog.text


@pytest.fixture
def encode():
    """Encode a short tone with ffmpeg; the dev image has it."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    def run(path: Path, codec: list[str], **tags: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = [arg for k, v in tags.items() for arg in ("-metadata", f"{k}={v}")]
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        *codec, *metadata, str(path)], check=True)
        return path

    return run


FLAC_CODEC, MP3_CODEC = ["-c:a", "flac"], ["-c:a", "libmp3lame", "-b:a", "320k"]
ALAC_CODEC, AAC_CODEC = ["-c:a", "alac"], ["-c:a", "aac", "-b:a", "128k"]


def test_source_file_reads_a_real_files_codec_and_tags(tmp_path: Path, encode) -> None:
    job = tmp_path / "job"
    f = encode(job / "FLAC" / "x.flac", FLAC_CODEC, title="Velas", track="8", disc="2", album="The Dude")
    source = release._source_file(f, job)
    assert (source.format, source.track, source.disc, source.title, source.album) == \
        ("FLAC", 8, 2, "velas", "thedude")
    assert source.folder == () and source.bitrate > 0 and 1.5 < source.length < 2.5


def test_source_file_reads_an_untagged_files_name(tmp_path: Path, encode) -> None:
    """beets' fromfilename imports such a file, so the pair has to be seen on it too."""
    job = tmp_path / "job"
    source = release._source_file(encode(job / "01 - Ai No Corrida.mp3", MP3_CODEC), job)
    assert (source.track, source.disc, source.title) == (1, 1, "ainocorrida")


def test_source_file_drops_a_title_that_names_nothing(tmp_path: Path, encode) -> None:
    """``Track 03`` matches itself in any format, and says nothing about the song."""
    job = tmp_path / "job"
    source = release._source_file(encode(job / "x.mp3", MP3_CODEC, title="Track 03", track="3"), job)
    assert source.title == ""


def test_source_file_is_none_for_a_file_that_is_no_audio(tmp_path: Path) -> None:
    f = tmp_path / "01 - Song.mp3"
    f.write_bytes(b"not audio")
    assert release._source_file(f, tmp_path) is None


def test_one_format_on_real_files_keeps_the_flac(tmp_path: Path, encode) -> None:
    """The read end to end: mediafile's format names, and an untagged MP3 set meeting a tagged FLAC set."""
    job = tmp_path / "job"
    for i, title in ((1, "Velas"), (2, "Razzamatazz")):
        encode(job / f"{i:02d} - {title}.flac", FLAC_CODEC, title=title, track=str(i))
        encode(job / f"{i:02d} - {title}.mp3", MP3_CODEC)
    choice = release.one_format(job, "1748", tmp_path / "replaced")
    assert choice["tracks"] == 2 and choice["kept"].startswith("FLAC (") and choice["dropped"][0].startswith("MP3 (")
    assert sorted(p.suffix for p in job.iterdir()) == [".flac", ".flac"]


def test_one_format_on_real_files_alac_in_m4a_counts_as_lossless(tmp_path: Path, encode) -> None:
    """The codec decides, not the extension: this ``.m4a`` beats a 320k MP3, an AAC one wouldn't."""
    job = tmp_path / "job"
    encode(job / "01 - Velas.m4a", ALAC_CODEC, title="Velas", track="1")
    encode(job / "01 - Velas.mp3", MP3_CODEC, title="Velas", track="1")
    assert release.one_format(job, "1", tmp_path / "replaced")["kept"].startswith("ALAC (")
    assert [p.suffix for p in job.iterdir()] == [".m4a"]


def test_one_format_on_real_files_aac_loses_to_a_higher_bitrate(tmp_path: Path, encode) -> None:
    job = tmp_path / "job"
    encode(job / "01 - Velas.m4a", AAC_CODEC, title="Velas", track="1")
    encode(job / "01 - Velas.mp3", MP3_CODEC, title="Velas", track="1")
    assert release.one_format(job, "1", tmp_path / "replaced")["kept"].startswith("MP3 (")
