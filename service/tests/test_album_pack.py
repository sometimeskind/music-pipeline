"""A download that holds other artists' albums beside the album's (homelab#4272).

The album completion end to end but for beets' matching: tagged files in SABnzbd's
complete dir, the real ``albums.complete`` with the service's own hooks, and a beets
library.  The files are made with ffmpeg (skipped where it is missing; CI has it).
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

FIELDS = "The Magnetic Fields"
SONGS = ["Absolutely Cuckoo", "All My Little Words", "Reno Dakota", "The Book of Love", "Papa Was a Rodeo"]
LOVE_SONGS = [{"title": t, "artist": FIELDS, "album": "69 Love Songs", "track": n} for n, t in enumerate(SONGS, 1)]
HOT_TOPIC = "USABC9900001"
LE_TIGRE = [{"title": "Deceptacon", "artist": "Le Tigre", "album": "Le Tigre", "track": 1},
            {"title": "Hot Topic", "artist": "Le Tigre", "album": "Le Tigre", "track": 2, "isrc": HOT_TOPIC}]
PLAY = [{"title": t, "artist": "Moby", "album": "Play", "track": n}
        for n, t in enumerate(["Honey", "Find My Baby", "Porcelain", "Bodyrock"], 1)]


@pytest.fixture(scope="module")
def tone(tmp_path_factory) -> Path:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = tmp_path_factory.mktemp("tone") / "tone.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:a", "flac", str(path)], check=True)
    return path


class Import:
    """One grabbed album record, its finished job, and the library the job is imported into."""

    def __init__(self, root: Path, tone: Path, lib, monkeypatch) -> None:
        self.root, self.tone, self.lib = root, tone, lib
        self.replaced = root / "quarantine" / "replaced"
        self._wire(monkeypatch)

    def _wire(self, monkeypatch) -> None:
        """The paths under *root*; no MusicBrainz, Spotify, AcoustID or Navidrome."""
        import contextlib

        from music_fetch import albums
        from music_scan import audit, canon, cover, dupes, navidrome, release, scan, unnumbered
        from music_service import flows

        monkeypatch.setattr(audit, "REPLACED", self.replaced)
        monkeypatch.setattr(dupes, "REPLACED", self.replaced)
        monkeypatch.setattr(scan, "QUARANTINE", self.root / "quarantine")
        monkeypatch.setattr(scan, "INBOX", self.root / "inbox")
        monkeypatch.setattr(scan, "run_inbox_import", self._beet_import)
        monkeypatch.setattr(scan, "quarantine_inbox_leftovers", lambda folder=None: 0)
        monkeypatch.setattr(scan, "tag_album_ids", lambda *a, **k: 0)
        monkeypatch.setattr(scan, "regen_playlists", lambda *a, **k: {})
        monkeypatch.setattr(scan, "store_listings", lambda: lambda item: set())
        monkeypatch.setattr(release, "identify", lambda folder: None)
        monkeypatch.setattr(unnumbered, "at_import", lambda *a, **k: None)
        monkeypatch.setattr(canon, "canonicalize_items", lambda *a, **k: None)
        monkeypatch.setattr(cover, "covers_by_id", dict)
        monkeypatch.setattr(cover, "embed_covers", lambda *a, **k: 0)
        monkeypatch.setattr(navidrome, "trigger_scan", lambda: None)
        monkeypatch.setattr(flows, "concurrency", lambda *a, **k: contextlib.nullcontext())
        monkeypatch.setattr(flows, "_after_album_import", lambda: None)
        monkeypatch.setattr(albums.State, "save", lambda self: None)
        monkeypatch.setattr(albums, "complete", functools.partial(
            albums.complete, complete_root=self.root / "complete", inbox_root=self.root / "inbox" / "usenet",
            quarantine_root=self.root / "quarantine" / "usenet"))

    def _file(self, path: Path, tags: dict) -> Path:
        from mediafile import MediaFile

        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.tone, path)
        mf = MediaFile(str(path))
        for field, value in {"albumartist": tags["artist"], **tags}.items():
            setattr(mf, field, value)
        mf.save()
        return path

    def _add(self, path: Path, **fields):
        from beets.library import Item

        item = Item.from_path(str(path))
        item.update(fields)
        self.lib._lib.add(item)
        return item

    def _beet_import(self, folder: Path) -> list:
        """beets' singleton import of *folder*: every file is an item, tagged as the plugin tags it."""
        for f in sorted(folder.rglob("*.flac")):
            dest = self.root / "library" / f.relative_to(folder)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), dest)
            self._add(dest, via="usenet", sources=folder.parent.name, usenet_job=folder.name, added=time.time())
        return []

    def loose(self, tags: dict):
        """A spotdl copy the library holds already, on its own album."""
        path = self._file(self.root / "library" / "spotdl" / f"{tags['title']}.flac", tags)
        return self._add(path, via="spotdl", sources="mix", added=time.time() - 86400)

    def run(self, files: list[dict], name: str = "69 Love Songs", artist: str = FIELDS, wanted=None) -> dict:
        """Complete a job of *files* for the album; the record afterwards."""
        from music_fetch import albums
        from music_service import flows

        for n, tags in enumerate(files):
            self._file(self.root / "complete" / "album" / "Pack" / tags["album"] / f"{n:03d}.flac", tags)
        tracks = wanted or [[t["title"], t["artist"]] for t in files if t["album"] == name]
        record = {"status": albums.GRABBED, "nzo_id": "nzo1", "grabbed_at": "2026-12-12T06:00:00+00:00",
                  "candidate": {"guid": "pack", "title": f"{artist}-{name}-FLAC"}, "blocklist": [], "name": name,
                  "artist": artist, "tracks_count": len(tracks), "spotify_album_ids": ["ALBUM"],
                  "playlists": {"later": tracks}}
        _, _, complete = flows._album_library_hooks(self.lib)
        complete(albums.State(albums={"3990": record}), albums.Completion("nzo1", True, "album/Pack"))
        return record

    def on_album(self) -> list[str]:
        return sorted(i.title for i in self.lib.all_items() if i.get("album_record") == "3990")

    def held(self, item) -> bool:
        """Whether *item* is still in the library, its file where it was."""
        return self.lib.get_item(item.id) is not None and os.path.exists(os.fsdecode(item.path))


@pytest.fixture
def job(tmp_path, tone, monkeypatch):
    from beets import config

    from music_scan.library import MusicLibrary

    config["paths"].set({"default": "$albumartist/$album/$track - $title",
                         "singleton": "$albumartist/$album/$track - $title"})
    with MusicLibrary(tmp_path / "library.db", tmp_path / "library") as lib:
        yield Import(tmp_path, tone, lib, monkeypatch)


def test_a_packs_other_albums_are_not_filed_on_the_album_and_supersede_nothing(job) -> None:
    """The album and two others in one download: only the album's tracks go on it, and the
    copy of Hot Topic on its own album stays there."""
    hot_topic = job.loose(LE_TIGRE[1])
    record = job.run([*LOVE_SONGS, *LE_TIGRE, *PLAY[:2]])
    assert {"status": record["status"], "on the album": job.on_album(), "Hot Topic kept": job.held(hot_topic)} == {
        "status": "imported", "on the album": sorted(SONGS), "Hot Topic kept": True}


def test_a_pack_mostly_of_other_albums_is_a_wrong_release(job) -> None:
    """Every wanted title is in it, as in the pack of 391 files that counted 7 of 7: it is
    refused all the same, and nothing of it reaches the library."""
    hot_topic = job.loose(LE_TIGRE[1])
    record = job.run([*LOVE_SONGS, *LE_TIGRE, *PLAY])
    assert {"status": record["status"], "blocklist": record["blocklist"], "on the album": job.on_album(),
            "Hot Topic kept": job.held(hot_topic), "items": len(job.lib.all_items())} == {
        "status": "wanted", "blocklist": ["pack"], "on the album": [], "Hot Topic kept": True, "items": 1}


@pytest.mark.parametrize("album", ["Pulp Fiction (Music From The Motion Picture)", "Tarantino's Finest"])
def test_a_various_artists_compilation_imports_whole(job, album) -> None:
    """Many artists, one album: every file is the album's, also when its album tag spells
    the album in words of its own, and when only two of its tracks were wanted."""
    songs = [("Misirlou", "Dick Dale"), ("Jungle Boogie", "Kool & The Gang"), ("Son of a Preacher Man", "Dusty Springfield"),
             ("Let's Stay Together", "Al Green"), ("Lonesome Town", "Ricky Nelson"), ("Surf Rider", "The Lively Ones")]
    files = [{"title": t, "artist": a, "albumartist": "Various Artists", "album": album, "track": n}
             for n, (t, a) in enumerate(songs, 1)]
    record = job.run(files, name="Pulp Fiction", artist="Various Artists", wanted=[list(s) for s in songs[:2]])
    assert record["status"] == "imported"
    assert job.on_album() == sorted(t for t, _ in songs)
