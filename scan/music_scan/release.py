"""A Usenet release imported as one album (#279).

On album playlists the album is the unit: the release grabbed for an album
record is that album, imported whole.  This module holds the library side of
``music_fetch.albums.complete()``:

- :func:`identify` matches the release folder *as a whole* to a MusicBrainz
  release, as beets' album matcher does (track count, durations, titles),
  without importing anything.  beets imports singletons here, so nothing else
  knows which edition the files are.  The result says how many of that
  release's tracks have no file (``missing``): a copy missing some is
  incomplete, and the next copy of the same edition is tried.  A file present
  but unmatched is not missing.  It runs ``beet``'s own config and plugins in
  a subprocess (``python -m music_scan.release <dir>``), so beets' global state
  stays out of the service.
- :func:`set_apart` takes the files of other artists' albums out of a job, or
  finds that they are most of it, before anything else reads the job
  (homelab#4272).
- :func:`one_format` keeps the best format of a job that holds the same tracks
  in several, before the job is matched or imported (homelab#2671).
- :func:`import_rest` imports, as they are, the release's files the singleton
  import couldn't match and left in ``quarantine/usenet/<playlist>/<job>/``:
  every audio file of the release is part of the album.
- :func:`claim` stamps the release's fresh items with ``album_record`` (the
  record's key, its Spotify album ID) and ``release`` (the release GUID).
  Canon, playlists and :func:`retire` read the album from them, never from
  track IDs.
- :func:`retire` sends a record's other copies to ``quarantine/replaced/``
  (never deleted, #202) when the kept release holds the same recording
  (#287).  The other copies are items of an earlier or worse release, the
  record's legacy items from before #279 (claimed by album name and artist, as
  ``music-rollback-releases`` attributes them, and on no other Spotify album),
  and spotdl's top-ups of the album (on its Spotify album and on no playlist
  but the record's own).  A spotdl copy another playlist also lists is a loose
  copy, left to supersede.

  One recording is one track only when a Spotify track ID, an ISRC or a
  MusicBrainz recording ID agrees, never by title
  (:class:`music_scan.identity.Recordings`, homelab#1889).  A copy whose
  recording the kept release lacks (a deluxe edition's bonus tracks when the
  release is the standard edition) is the library's only copy of it: it stays
  on the album as a local-only extra, logged ``[LOCAL]``.  It is stamped
  ``album_record`` (so canon keeps it on the record's album, playlists list
  it with the album, and :func:`mixed_reasons` doesn't count it) and
  ``album_extra``, and marked ``canon_wait`` so the next scan files it under
  the album's tags.  A later import that holds its recording retires it.
  Rolling a release back (*drop*) takes all of its items: they are the wrong
  files, not copies.  On a ``reimport`` import an old release that holds under
  half of the kept release's titles is another album (:func:`other_albums`,
  homelab#2662): all its items go, and none stays as an extra.  A copy that
  goes first hands the kept item holding its
  recording the Spotify IDs, ISRCs and ``sources`` that item lacks
  (:func:`_hand_over`, as a merge does, homelab#2601): a playlist entry
  resolves by Spotify ID or ISRC, and a holder that shares only a MusicBrainz
  recording ID with the copy (another edition's Spotify album) would leave the
  entry resolving to nothing.  :func:`retire_held` does the same.
- :func:`retire_held` retires an extra once the record's kept release holds
  its recording after all (#294), logged ``[RETIRE] … (extra, now held)``,
  and merges one into the release item that is a certain-tier duplicate of
  it by ``music-audit-dupes``'s rule, the same audio under none of its IDs
  (#301), logged ``[RETIRE] … (extra, same audio)``.
  :func:`retire` runs before ``tag_album_ids`` (#283), so a release beets
  matched to nothing in MusicBrainz (``[NOMB]``) has no ISRC or recording ID
  yet, holds nothing, and keeps every copy as an extra; ``tag_album_ids`` then
  gives it Spotify IDs by ISRC or disc/track.  The album completion runs it
  after ``tag_album_ids`` and before canon, and every scan before its canon,
  so IDs that arrive later count too.  Either way the extras leave before
  canon moves the release's items onto paths they may hold.
- :func:`retire_merged` does :func:`retire`'s work, every scan, for a record a
  release-group merge left holding two imported releases (homelab#2545): the
  record's own release (:func:`own_release`) stays, and the other's copies go
  as its import would have sent them.  The decision is a ``merged_releases``
  event (homelab#2601).  ``music-album-audit-releases --merged`` lists them
  (:func:`list_merged`).
- :func:`title_twins` finds the extras left that share a title (edition
  suffixes dropped) with a track of their record's kept release (#306): no ID
  agrees, so by homelab#1889 they are other recordings, but often another
  edit of the same song.  Titles only report: :func:`retire_held` logs each
  such extra once, ``[SAMETITLE]``, and stamps it ``album_extra_twin`` (the
  release items' IDs); nothing is merged, tagged or retired by title.

``music-album-audit-releases`` (:func:`audit_main`) lists the albums still
mixed from several releases (:func:`mixed_reasons`), each with its reset
command.  An album imported whole since #279 is never mixed, and neither
extras nor a loose spotdl copy count (#295): a reimport retires neither.  It
then lists the albums whose extras share a title with the release
(:func:`title_twins`, ``[SAMETITLE]``), each pair with its
``music-audit-dupes --merge`` command, for the operator to check and merge.
``--replaced`` lists one album's files in ``quarantine/replaced/`` (:func:`replaced_copies`)
and with ``--apply`` deletes those whose recording the library holds
(``[REPLACED]``, superseded).  A file whose recording no library item holds
is the only copy (``[ONLYCOPY]``) and stays, unless ``--only-copies`` is given
too (#287).  ``--replaced`` without a query (:func:`list_replaced`) lists every
only copy there, by the album records that claim it (:func:`group_replaced`)
with each one's ``--replaced`` command, and the files no record claims (a
merge's loser, ``music-audit-lengths --replace``'s old audio) by file, with
the item ID their name starts with (#298).  It only lists: its totals are the
scan's ``music_scan_replaced_files``.

:func:`purge_replaced` deletes, after every scan (#288), the files in
``quarantine/replaced/`` whose recording the library holds once they have sat
there ``REPLACED_RETENTION_DAYS`` (default 14; ``0`` turns it off), counted
from the move (the file's ctime: a rename keeps the mtime).  A merge's loser
counts as held while its keeper is in the library, by the file name the keeper
records (#303), but only while the file's title and artist tags agree with the
keeper's: a wrong merge's loser is judged by its identity tags, and kept as an
only copy when none is held (homelab#2539).  ``--replaced`` logs each such file
``[MISMERGED]``.  It never deletes an only copy.  The scan pushes what is left there by kind.

``--usenet`` lists what an album import's job left in ``quarantine/usenet/``
and what the scan's purge of it deletes and keeps (homelab#2667,
:mod:`music_scan.usenet_quarantine`).

``--keep FILE`` (homelab#2623, :func:`keep_replaced`) moves one file from
``quarantine/replaced/`` to ``quarantine/keep/`` before the purge reaches it: a
copy a person wants kept that the library holds the recording of only by a
wrong ID (17052, the *Nebraska* live take).  The purge, ``--replaced``, the
digest's only copies and the scan's asis pass never read ``keep/`` (as for
``replaced/``, a spotdl file's URL there still counts as held, so it isn't
downloaded again); ``list_quarantine`` shows it, and a kept file stays until a
person deletes it, or ``--restore FILE --album QUERY`` (homelab#2815,
:mod:`music_scan.restore`) puts it back in the library as a local-only extra of
that album.

``--retire ITEM_ID... --reason R`` (homelab#2648, :func:`retire_chosen`) takes
local-only extras a person chose off their album: a wrong release's tracks a
reimport left behind, each another recording than the release's, so no merge
fits.  Their files go to ``quarantine/replaced/retired/``, their rows leave the
library, and each is a ``retire`` event with the reason.  Only an extra goes:
the album is the unit, so a release's own track is never retired alone.  It
refuses the whole call when any item is unknown, not an extra, or the last item
a playlist entry resolves to.  A file under ``retired/`` was dropped on purpose,
not superseded by anything the library holds, so :func:`split_replaced` counts
it superseded whatever its tags say and the purge deletes it after
``REPLACED_RETENTION_DAYS``, never as an only copy; ``--keep`` rescues it first.
A release item the extra kept off its path (``canon_clash``) moves there at the
next scan's canon, which tries again every scan until the path is free.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from pathlib import Path

from music_fetch import events
from music_fetch.state import primary_spotify
from music_scan.library import LOSSLESS_FORMATS

logger = logging.getLogger(__name__)

# A best match further than this (beets' medium recommendation) identifies nothing.
MATCH_MAX_DISTANCE = 0.25
IDENTIFY_TIMEOUT = 600
# The singleton import's duplicate check doesn't run under --asis (#202);
# "keep" imports a release file alongside a same-titled item, never over it.
_REST_CONFIG = "import:\n  duplicate_action: keep\n"


def _mb_fields(info) -> dict:
    """The album-level MusicBrainz tags of an ``AlbumInfo``, as canon writes them."""
    return {k: v for k, v in {
        "mb_albumid": info.album_id,
        "mb_releasegroupid": getattr(info, "releasegroup_id", None),
        "mb_albumartistid": getattr(info, "artist_id", None),
        "mb_albumartistids": getattr(info, "artists_ids", None),
        "albumdisambig": getattr(info, "albumdisambig", None),
        "releasegroupdisambig": getattr(info, "releasegroupdisambig", None),
    }.items() if v}


def _position(track) -> str | None:
    """A MusicBrainz track's place in its release, ``<disc>-<track>``, or None
    when beets didn't say."""
    medium, index = getattr(track, "medium", None), getattr(track, "medium_index", None)
    return f"{medium}-{index}" if medium and index else None


def match_folder(paths: list[Path], tag_album=None) -> dict | None:
    """The MusicBrainz release *paths* (one release's audio files) are, or
    None when no candidate is close enough.  *tag_album* is beets'
    ``autotag.tag_album`` (a fake in tests).  ``lacking`` is where the
    release's tracks without a file sit in it (homelab#2593), left out when
    beets didn't place one of them."""
    from beets.autotag import Source  # noqa: PLC0415
    from beets.library import Item  # noqa: PLC0415

    if tag_album is None:
        from beets.autotag import tag_album  # noqa: PLC0415
    items = [Item.from_path(str(p)) for p in paths]
    if not items:
        return None
    candidates = sorted(tag_album(Source.from_items(items)).candidates, key=lambda m: float(m.distance))
    if not candidates or float(candidates[0].distance) > MATCH_MAX_DISTANCE:
        return None
    best = candidates[0]
    lacking = [_position(t) for t in best.extra_tracks]
    return {
        "mb_albumid": best.info.album_id,
        "album": best.info.album,
        "tracks": len(best.info.tracks),
        "files": len(items),
        "missing": len(best.extra_tracks),
        "unmatched": len(best.extra_items),
        "distance": round(float(best.distance), 3),
        "mb": _mb_fields(best.info),
    } | ({"lacking": lacking} if None not in lacking else {})


def audio_files(folder: Path) -> list[Path]:
    from music_fetch.albums import AUDIO_EXTS  # noqa: PLC0415

    return sorted(f for f in folder.rglob("*") if f.is_file() and f.suffix.lower() in AUDIO_EXTS)


def identify(folder: Path, run=subprocess.run) -> dict | None:
    """:func:`match_folder` on *folder*, in a beets subprocess.  Logs the result."""
    proc = run([sys.executable, "-m", "music_scan.release", str(folder)], capture_output=True, text=True,
               timeout=IDENTIFY_TIMEOUT, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"identifying {folder.name} failed ({proc.returncode}): {proc.stderr.strip()[-500:]}")
    found = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else None
    if found is None:
        logger.debug("[NOMB] %s: no MusicBrainz release close enough; its completeness is unknown", folder.name)
    else:
        logger.debug("[RELEASE] %s is %s (%s): %d of its %d track(s) have no file, %d file(s) unmatched",
                    folder.name, found["album"], found["mb_albumid"], found["missing"], found["tracks"],
                    found["unmatched"])
    return found


def import_rest(quarantine: Path, inbox: Path, playlist: str, job: str, run_import=None) -> int:
    """Import, as they are, the release's files the singleton import left in
    *quarantine*/usenet/<playlist>/<job>/.  Back in the usenet inbox first, so
    the plugin tags them ``via=usenet`` with the playlist.  Returns the count of
    files handed to beets; those it still skips go back to quarantine."""
    if run_import is None:
        from music_scan.process import run_beet_import as run_import  # noqa: PLC0415
    src = quarantine / "usenet" / playlist / job
    files = audio_files(src) if src.is_dir() else []
    if not files:
        return 0
    dest = inbox / "usenet" / playlist / job
    for f in files:
        target = dest / f.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), target)
    logger.debug("[REST] %s: importing %d file(s) beets couldn't match, as they are", job, len(files))
    with tempfile.TemporaryDirectory(prefix="rest-config-") as config_dir:
        config = Path(config_dir) / "config.yaml"
        config.write_text(_REST_CONFIG)
        run_import(dest, asis=True, config=config)
    for f in audio_files(dest):
        target = src / f.relative_to(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), target)
    shutil.rmtree(dest, ignore_errors=True)
    return len(files)


# Two encodes of one track can differ this much in seconds: album 1748's FLAC and MP3
# were up to 5.8 s apart with the same AcoustID, so the duplicate check's 2 s would miss them.
FORMAT_LENGTH_SLACK = 8.0
# A file named for its track: ``01 - Ai No Corrida``, ``1. Velas``.
FILE_TRACK = re.compile(r"(\d{1,3})[\s._-]+(.*\S)")
# What a folder may say about its format alone (``FLAC``, ``MP3 320``, ``FLAC 24-96``,
# ``Album [24bit 44.1kHz]``).  ``CD1``, ``Disc 2`` and ``Clean`` aren't here: such folders
# hold different tracks.
FORMAT_WORD = re.compile(r"flac|alac|mp3|m4a|aac|ogg|opus|wav|lossless|cbr|vbr|kbps|v[02]|\d{2,3}|\d{2}bit|"
                         r"\d{1,3}k(bps|hz)?")


@dataclasses.dataclass(frozen=True)
class SourceFile:
    """One audio file of a job as it arrived, before beets converts anything.
    *title* and *album* have been through :func:`_fold`, *folder* through :func:`_folder`."""

    path: Path
    format: str
    bitrate: int
    length: float
    folder: tuple[str, ...]
    disc: int
    track: int
    title: str
    album: str = ""
    isrc: str = ""
    recording: str = ""


def _fold(text: str | None) -> str:
    """*text* without case, accents, spaces or punctuation, so ``Betcha’ Wouldn’t`` meets
    ``Betcha Wouldn't``.  Bracketed notes stay: ``Song (Clean)`` is not ``Song (Explicit)``."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "").casefold() if c.isalnum())


def _folder(parent: Path) -> tuple[str, ...]:
    """*parent*, relative to the job, without the words that only name a format."""
    parts = (" ".join(w for w in re.findall(r"[^\W_]+", part.casefold()) if not FORMAT_WORD.fullmatch(w))
             for part in parent.parts)
    return tuple(part for part in parts if part)


def _source_file(f: Path, job: Path) -> SourceFile | None:
    """*f*'s codec, bitrate and tags, ``None`` when unreadable.  An untagged file's
    position and title come from its name, as beets' fromfilename takes them."""
    from mediafile import MediaFile  # noqa: PLC0415

    from music_scan.music_pipeline import own_title  # noqa: PLC0415

    try:
        mf = MediaFile(str(f))
    except Exception:
        return None
    named = FILE_TRACK.fullmatch(f.stem)
    track = mf.track or (int(named[1]) if named else 0)
    title = own_title(mf.title, track) or (own_title(named[2], track) if named else None)
    return SourceFile(f, mf.format, mf.bitrate or 0, mf.length or 0.0, _folder(f.parent.relative_to(job)),
                      mf.disc or 1, track, _fold(title), _fold(mf.album), (mf.isrc or "").upper(), mf.mb_trackid or "")


def _quality(files: list[SourceFile]) -> tuple[bool, float]:
    """A format's rank: lossless first, then its files' mean bitrate."""
    return files[0].format in LOSSLESS_FORMATS, sum(f.bitrate for f in files) / len(files)


def _describe(name: str, files: list[SourceFile]) -> str:
    return f"{name} ({round(_quality(files)[1] / 1000)} kbps)"


def _tracks(files: list[SourceFile]) -> dict[tuple, SourceFile] | None:
    """*files* by position and title together, ``None`` when any lacks one or two
    share them: the files of two discs with no disc numbers, say."""
    tracks = {(f.folder, f.disc, f.track, f.title): f for f in files}
    return tracks if len(tracks) == len(files) and all(f.track and f.title for f in files) else None


def _differ(a: SourceFile, b: SourceFile) -> str | None:
    """Why two files at one position with one title may still be two tracks."""
    name = f"{a.path.name} and {b.path.name}"
    if abs(a.length - b.length) > FORMAT_LENGTH_SLACK:
        return f"{name} differ in length ({a.length:.0f} s, {b.length:.0f} s)"
    if a.album and b.album and a.album != b.album:
        return f"{name} name different albums"
    if a.isrc and b.isrc and a.isrc != b.isrc:
        return f"{name} hold different ISRCs"
    if a.recording and b.recording and a.recording != b.recording:
        return f"{name} name different recordings"
    return None


def _apart(best: list[SourceFile], other: list[SourceFile]) -> str | None:
    """Why two of a job's formats may not be the same tracks; ``None`` when every
    file of each has its twin in the other.  The album is the unit: one track
    without a twin leaves the whole job as it is."""
    a, b = _tracks(best), _tracks(other)
    if a is None or b is None:
        return "a file has no position or title, or shares them"
    if a.keys() != b.keys():
        return "their tracks differ"
    return next(filter(None, (_differ(a[k], b[k]) for k in a)), None)


def one_format(job: Path, key: str, replaced_dir: Path | None = None, read=_source_file) -> dict | None:
    """Keep one format of a job that holds the same tracks in several (homelab#2671),
    and return ``{"kept": …, "dropped": […], "tracks": n}``; ``None`` when nothing went.
    Some uploads hold a FLAC set and an MP3 set of one album, which beets imports side
    by side: each track twice, and the number rung then links neither (``several items``).

    It judges the source files, before beets' convert makes a FLAC an ``.m4a`` like any
    other: lossless first, then bitrate.  Two formats are one album only when every file
    has a twin at the same disc, track and title, in the same folder but for format
    words, with the length (:data:`FORMAT_LENGTH_SLACK`) and any album, ISRC or recording
    tags agreeing.  Anything less (a clean and an explicit set, a disc 2 reusing the
    numbers, a real alternate take, a bonus track on one side) imports everything, as
    before, and is logged.  This never merges two files on a title alone.  What can't
    tell them apart: a clean and an explicit set in different formats with identical
    tags, in one folder, where nothing says which is which.

    The lesser formats go to ``retired/`` under *replaced_dir*, not away: no ID proves
    the match, so ``keep_quarantined`` can rescue a file until the purge deletes it."""
    sources = [read(f, job) for f in audio_files(job)]
    formats: dict[str, list[SourceFile]] = {}
    for source in sources:
        if source is not None:
            formats.setdefault(source.format, []).append(source)
    if len(formats) < 2:
        return None
    ranked = sorted(formats.items(), key=lambda item: (_quality(item[1]), item[0]), reverse=True)
    best = ranked[0][1]
    why = "a file is unreadable" if None in sources else None
    if not why and any(f.format not in LOSSLESS_FORMATS and not f.bitrate for f in sources):
        why = "a file has no bitrate"
    why = why or next(filter(None, (_apart(best, files) for _, files in ranked[1:])), None)
    if why:
        logger.info("[FORMAT] %s holds %s, but %s; importing them all", job.name,
                    " and ".join(name for name, _ in ranked), why)
        return None
    _retire_files([source.path for _, files in ranked[1:] for source in files], key, replaced_dir)
    return {"kept": _describe(*ranked[0]), "dropped": [_describe(*item) for item in ranked[1:]], "tracks": len(best)}


def _retire_files(files: list[Path], key: str, replaced_dir: Path | None) -> None:
    """Move a job's *files* that album *key* doesn't import to ``retired/`` under *replaced_dir*."""
    if replaced_dir is None:
        from music_scan.audit import REPLACED as replaced_dir  # noqa: PLC0415
    from music_scan.dupes import _free  # noqa: PLC0415

    for f in files:
        # Not a bare number: the purge reads a leading number as the item this file was.
        dest = _free(replaced_dir / RETIRED / f"album{key}-{f.name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), dest)


# Which disc of an album a tag names (``Disc 2``, ``CD1``): the discs are one album.
_DISC_NUMBER = re.compile(r"\b(?:cd|disc|disk)\s*\d+\b", re.IGNORECASE)


def _album_name(name: str | None) -> tuple[str, ...]:
    """The words that tell album *name* from another's: no edition or soundtrack notes,
    articles or disc number.  Empty when words can't speak for it: no name, or another
    script's."""
    from music_fetch.usenet import _ARTICLES, _NOTE_WORDS, clean_album, latin, words  # noqa: PLC0415

    if not name or not latin(name):
        return ()
    found = tuple(words(_DISC_NUMBER.sub(" ", clean_album(name))))
    return tuple(w for w in found if w not in _ARTICLES | _NOTE_WORDS) or found


def _file_credit(tags: _Tags):
    """Everyone a file's own tags credit, artist and album artist.  Various Artists as one of
    the two is no one: the other still names the artist."""
    from music_fetch.usenet import normalise  # noqa: PLC0415
    from music_scan.identity import NO_ARTIST, Credit  # noqa: PLC0415

    names = (tags.get("artist"), tags.get("albumartist"))
    return Credit(tuple(dict.fromkeys(n for n in names if n and normalise(n) not in NO_ARTIST)))


def _album_credit(record: dict):
    """Everyone album *record* credits: its artists and its tracks'."""
    from music_fetch.albums import album_tracks  # noqa: PLC0415
    from music_scan.identity import Credit  # noqa: PLC0415

    names = [record.get("artist"), *(record.get("artists") or ()),
             *(t[1] for t in album_tracks(record) if len(t) > 1)]
    return Credit(tuple(dict.fromkeys(n for n in names if n)))


def set_apart(job: Path, key: str, record: dict, replaced_dir: Path | None = None, read=None) -> dict | None:
    """Take the files of other artists' albums out of album *record*'s job (homelab#4272), and
    return ``{"files": n, "others": n, "albums": […], "refused": bool}``; ``None`` when it
    holds none.  Some uploads hold many albums under one album's name: imported whole, each
    file becomes the album's, and supersedes the copy on the album it belongs to.

    A file is another album's only when its own tags name both another album than the
    record's (:func:`_album_name`) and an artist who is none of the album's or its tracks'
    (:func:`music_scan.identity.different_artist`, which never calls two names different
    when it can't tell).  So a guest's track on the album stays, and so do the artist's
    other albums, an untagged file and every file of a Various Artists record.  A job whose
    files all name one album is one album, whatever its tags call it: the titles judge it.

    When they are most of the job's files the release is ``refused``, and nothing moves.
    Fewer go to ``retired/`` under *replaced_dir*, as :func:`one_format`'s do, so
    ``keep_quarantined`` can rescue a file until the purge deletes it."""
    from music_scan.identity import different_artist  # noqa: PLC0415

    own, artists = _album_name(record.get("name")), _album_credit(record)
    files = audio_files(job)
    tags = {f: found for f in files if (found := (read or _album_tags)(f)) is not None}
    named = {f: album for f, t in tags.items() if (album := _album_name(t.get("album")))}
    if not own or len(set(named.values())) < 2:
        return None
    others = [f for f, album in named.items() if album != own and different_artist(_file_credit(tags[f]), artists)]
    if not others:
        return None
    refused = len(others) * 2 > len(files)
    if not refused:
        _retire_files(others, key, replaced_dir)
    albums = {f"{tags[f].get('albumartist') or tags[f].get('artist')} — {tags[f].get('album')}" for f in others}
    return {"files": len(files), "others": len(others), "albums": sorted(albums), "refused": refused}


def claim(items, playlist: str, since: float, key: str, guid: str, job: str) -> list:
    """Stamp the usenet *items* of *playlist* imported from job folder *job*
    since *since* that no record holds yet with ``album_record`` *key* and
    ``release`` *guid*.  Returns them.  The job folder, not the time window,
    says whose they are: one scan can import another job's leftovers (#284)."""
    from music_scan.identity import split_list  # noqa: PLC0415

    mine = [i for i in items if i.get("via") == "usenet" and (i.added or 0) >= since
            and i.get("usenet_job") == job
            and playlist in split_list(i.get("sources")) and not i.get("album_record")]
    for item in mine:
        item["album_record"] = key
        item["release"] = guid
        item.store()
    return mine


def claim_fallback(items, records: dict[str, dict]) -> list:
    """Stamp each album request's fallback track (homelab#2478) with its
    record's key: an item with a ``fallback_recording`` (the recording the
    scan's fingerprint check verified it as) and no ``album_record`` goes to
    the request record whose MusicBrainz songs hold that recording, the one in
    ``fallback`` when two do.  Canon then names it from the request, and the
    tick's ``recordings`` hook counts it.  Returns the stamped items; one no
    record or several claim is logged and left for the next scan."""
    from music_fetch.albums import FALLBACK, REQUEST  # noqa: PLC0415
    from music_fetch.albums import _release_group as record_group  # noqa: PLC0415

    from music_scan.music_pipeline import FALLBACK_RECORDING  # noqa: PLC0415

    by_recording: dict[str, list[str]] = {}
    for key, record in records.items():
        if record.get("origin") != REQUEST:
            continue
        for song in record.get("album_songs") or ():
            if song.get("song_id"):
                by_recording.setdefault(song["song_id"], []).append(key)
    stamped = []
    for item in items:
        recording = item.get(FALLBACK_RECORDING)
        if not recording or item.get("album_record"):
            continue
        keys = list(dict.fromkeys(by_recording.get(recording, ())))
        if len(keys) > 1:
            keys = [k for k in keys if records[k].get("status") == FALLBACK]
        if len(keys) != 1:
            message = (f"[UNCLAIMED] {item.id} {item.get('title')}: {len(keys) or 'no'} album request(s) hold "
                       f"recording {recording}; not stamped")
            logger.warning("  %s", message)
            # Every scan tries it again while it stands: once a day (homelab#2590).
            events.record("claimed", message, source="release", item_id=item.id,
                          data={**events.item_fields(item), "recording": recording, "claimed": False,
                                "keys": keys}, once_hours=24)
            continue
        item["album_record"] = keys[0]
        item.store()
        stamped.append(item)
        message = f"[CLAIM] {item.id} {item.get('title')}: album request {keys[0]}'s track (recording {recording})"
        logger.info("  %s", message)
        record = records[keys[0]]
        events.record("claimed", message, source="release", item_id=item.id,
                      spotify_album_id=primary_spotify(record), release_group=record_group(record),
                      data={**events.item_fields(item), "recording": recording, "claimed": True, "key": keys[0]})
    return stamped


# The flex attr that marks an album record's local-only extra (#287).
EXTRA = "album_extra"
# The IDs of the kept release's items an extra shares a title with (#306).
TWIN = "album_extra_twin"
# Under quarantine/replaced/: the files dropped on purpose, which nothing supersedes: those a
# person retired by hand (homelab#2648), and a job's lesser formats (homelab#2671).
RETIRED = "retired"


def copies(items, key: str, record: dict, keep: str | None, drop: str | None, listed) -> list:
    """The record's copies :func:`retire` weighs: with *drop*, that release's;
    else every copy but release *keep*'s, legacy items, spotdl top-ups
    (:func:`_topup`, by *listed*) and earlier extras included."""
    from music_scan.rollback import _claims  # noqa: PLC0415

    if drop is not None:
        return [i for i in items if i.get("album_record") == key and i.get("release") == drop]
    return [i for i in items if (i.get("album_record") == key and i.get("release") != keep)
            or (not i.get("album_record") and i.get("via") == "usenet" and _claims(record, i)
                and i.get("spotify_album_id") in (None, "", primary_spotify(record)))
            or (not i.get("album_record") and _topup(i, key, record, listed))]


def _topup(item, key: str, record: dict, listed) -> bool:
    """A spotdl copy on the album's Spotify album that no playlist but the
    record's own lists: spotdl's top-up, which a reimport retires.  A spotdl
    copy another playlist also lists is a loose copy, left to supersede, which
    replaces it rather than retiring it.

    *listed(item)* (:func:`music_scan.scan.store_listings`, homelab#1914) is
    the playlists whose store lists the copy's recording.  ``sources`` says
    where a copy came from, not what lists it, so it doesn't decide."""
    sid = primary_spotify(record)
    if item.get("via") != "spotdl" or not sid or item.get("spotify_album_id") != sid:
        return False
    return listed(item) <= set(record.get("playlists") or {})


def superseded(items, key: str, keep: str, others: list) -> tuple[list, list]:
    """``(superseded, extras)``: which of *others* (:func:`copies`) release
    *keep*'s items hold the recording of, and which they don't (#287)."""
    from music_scan.identity import Recordings  # noqa: PLC0415

    kept = Recordings(i for i in items if i.get("album_record") == key and i.get("release") == keep)
    held = [i for i in others if kept.holds_item(i)]
    return held, [i for i in others if not kept.holds_item(i)]


def _origin(item) -> str:
    if item.get("release"):
        return "release " + str(item.get("release"))
    return "spotdl" if item.get("via") == "spotdl" else "legacy"


def _release_group(items) -> str | None:
    """The release group most of *items* (an album's kept release) are tagged with."""
    groups = Counter(i.get("mb_releasegroupid") for i in items if i.get("mb_releasegroupid"))
    return groups.most_common(1)[0][0] if groups else None


def _album_of(items) -> str | None:
    """The Spotify album most of *items* (an album's kept release) are tagged with:
    canon gives a record's items its primary Spotify album ID."""
    albums = Counter(i.get("spotify_album_id") for i in items if i.get("spotify_album_id"))
    return albums.most_common(1)[0][0] if albums else None


def _event(kind: str, item, spotify_album: str | None, release_group: str | None, message: str,
           once_hours: int | None = None, **data) -> None:
    """Record an item's event in the event store (homelab#2413); *message* is its log line.
    *spotify_album* is the album record's primary Spotify album ID, never its key."""
    events.record(kind, message, source="release", spotify_album_id=spotify_album or None,
                  release_group=release_group, item_id=item.id, data={**events.item_fields(item), **data},
                  once_hours=once_hours)


def _hand_over(item, holders) -> dict:
    """Give the first of *holders* that holds *item*'s recording (:class:`~music_scan.identity.Recordings`)
    the Spotify IDs, ISRCs and ``sources`` of *item* it lacks, as a merge would
    (:func:`music_scan.dupes.take_ids`, homelab#2601): *item* is about to leave the
    library, and a playlist entry resolves by Spotify ID or ISRC, so without them an entry
    that resolved to *item* resolves to nothing.  A holder that shares only a MusicBrainz
    recording ID with *item* (another edition's Spotify album, a remaster's ISRC) is the
    case that needs it.  Returns the retire event's fields for what moved, empty when
    nothing did."""
    from music_scan import dupes  # noqa: PLC0415
    from music_scan.identity import Recordings  # noqa: PLC0415

    holder = next((h for h in holders if Recordings([h]).holds_item(item)), None)
    if holder is None:
        return {}
    taken = {field: ids for field, ids in dupes.take_ids(holder, item).items() if ids}
    if not taken:
        return {}
    holder.store()
    if taken.get("isrc"):
        holder.try_write()
    return {"ids_to": holder.id, **taken}


def _ids_note(moved: dict) -> str:
    """The ``[RETIRE]`` line's account of :func:`_hand_over`."""
    if not moved:
        return ""
    ids = [*moved.get("spotify_ids", ()), *moved.get("isrc", ())]
    return f"; {', '.join(ids) or 'its sources'} → {moved['ids_to']}"


def other_albums(kept: list, others: list) -> dict[str, str]:
    """The old releases among *others* (:func:`copies`) that are another album than
    the *kept* release's items, each with the reason (homelab#2662): the same test as
    :func:`music_fetch.albums.wrong_album`, on the kept release's titles.

    The denominator is the kept release, so a deluxe replaced by its standard edition
    holds every title and stays the album's.  Titles, not recording IDs, as two right
    releases can share no recording.  Only a release still the record's counts: an
    earlier import's extras are what that import left, a deluxe's bonus tracks, which
    hold none of the titles whatever the deluxe was.  Legacy and spotdl copies are no
    release, so nothing here judges them."""
    from music_fetch.albums import titles_held, wrong_album  # noqa: PLC0415

    titles = [i.get("title") for i in kept if i.get("title")]
    releases: dict[str, list[str]] = {}
    for item in others:
        if item.get("release") and not item.get(EXTRA):
            releases.setdefault(item.get("release"), []).append(item.get("title") or "")
    judged = {release: titles_held(titles, held) for release, held in releases.items()}
    return {release: f"another album: holds {found} of the kept release's {total} titles"
            for release, (found, total) in judged.items() if wrong_album(found, total)}


def _unheld(gone: list, items: list, listed) -> dict[int, list[str]]:
    """Item ID → the playlists that list one of *gone*'s recordings when no item left
    holds it: their entry goes empty (homelab#2662)."""
    from music_scan.identity import Recordings  # noqa: PLC0415

    ids = {i.id for i in gone}
    left = Recordings(i for i in items if i.id not in ids)
    return {i.id: sorted(listed(i)) for i in gone if listed(i) and not left.holds_item(i)}


def retire(lib, key: str, record: dict, keep: str | None, drop: str | None, listed) -> int:
    """Quarantine the :func:`copies` whose recording release *keep* holds to
    ``quarantine/replaced/``, each handing its IDs to the release item that
    holds its recording (:func:`_hand_over`), and keep the others on the album
    as local-only extras (#287); with *drop*, quarantine that release's items.
    On a reimport the items of an old release that is another album
    (:func:`other_albums`) are quarantined too, whatever their recording, each
    ``retire`` event with the reason and the playlists left with no item for it
    (``unheld``): the entry goes empty, so the nightly downloads it for a spotdl
    playlist, and *tag_ids* may still link it to the kept release.
    *listed* is :func:`_topup`'s.  Returns the count quarantined."""
    from music_scan.canon import WAIT  # noqa: PLC0415
    from music_scan.rollback import quarantine  # noqa: PLC0415

    items = list(lib.all_items())
    others = copies(items, key, record, keep, drop, listed)
    gone, extras = (others, []) if drop is not None else superseded(items, key, keep, others)
    kept = [i for i in items if i.get("album_record") == key and i.get("release") == keep]
    why = other_albums(kept, others) if record.get("reimport") and drop is None else {}
    other = [i for i in extras if i.get("release") in why and not i.get(EXTRA)]
    gone, extras = [*gone, *other], [i for i in extras if not (i.get("release") in why and not i.get(EXTRA))]
    unheld = _unheld(other, items, listed) if other else {}
    group = _release_group(kept)
    album = primary_spotify(record)
    for item in gone:
        # A rolled-back release's files are the wrong ones: their IDs go with them.
        moved = _hand_over(item, kept) if drop is None else {}
        reason = why.get(item.get("release"))
        notes = {"reason": reason} if reason else {}
        line = (f"[RETIRE] {item.id} {item.get('artist')} — {item.get('title')} [{item.get('album')}] "
                f"({_origin(item)}){_ids_note(moved)}{f': {reason}' if reason else ''}")
        if item.id in unheld:
            notes["unheld"] = unheld[item.id]
            line += f"; no item holds it now for {', '.join(unheld[item.id])}"
        logger.info("  %s", line)
        _event("retire", item, album, group, line, origin=_origin(item), **moved, **notes)
    for item in extras:
        logger.info("  [LOCAL] %s %s — %s [%s] (%s): the kept release lacks its recording; stays on the album",
                    item.id, item.get("artist"), item.get("title"), item.get("album"), _origin(item))
        _event("local", item, album, group, f"[LOCAL] {item.id} {item.get('artist')} — {item.get('title')} "
                                            f"[{item.get('album')}] ({_origin(item)}): the kept release lacks its "
                                            "recording; stays on the album", origin=_origin(item))
        if item.get("album_record") != key or not item.get(EXTRA):
            item["album_record"] = key
            item[EXTRA] = "1"
            item[WAIT] = "1"  # the next scan's canon files it under the record's album
            item.store()
    quarantine(gone)
    return len(gone)


def _started(release: str) -> int | None:
    """The import start a ``release`` stamp (``<guid>@<start>``) carries."""
    _, _, start = str(release).rpartition("@")
    try:
        return int(start)
    except ValueError:
        return None


def own_release(record: dict, releases) -> str | None:
    """Which of *releases* (``release`` stamps) is *record*'s own: its
    ``best_copy`` while it waits for a better copy, else the newest whose
    import started by the record's ``imported_at`` (homelab#2545).  A merge
    keeps the survivor's fields, its ``imported_at`` included, so a release the
    absorbed record imported later started after it, and one it imported
    earlier started before the survivor's own.  None when nothing tells."""
    from datetime import datetime  # noqa: PLC0415

    best = (record.get("best_copy") or {}).get("release")
    if best in releases:
        return best
    try:
        done = datetime.fromisoformat(record["imported_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    before = [(s, r) for r in releases if (s := _started(r)) is not None and s <= done]
    return max(before)[1] if before else None


@dataclasses.dataclass
class Merged:
    """An album record holding items of several releases (:func:`merged`)."""
    key: str
    record: dict
    releases: Counter  # release stamp → its items on the record (extras left out)
    keep: str | None   # the record's own release, None when nothing tells (:func:`own_release`)


def merged(items, records: dict[str, dict]) -> list[Merged]:
    """The settled album records whose items (extras left out) are of two or
    more releases: a release-group merge of two imported records
    (:mod:`music_fetch.resolve`, homelab#2545) leaves both releases on the
    survivor once the scan restamps the absorbed record's items, and nothing
    else does (every import retires the record's other copies).  A record
    mid-import, or reset for a reimport, is left out: its import retires them."""
    from music_fetch.albums import IMPORTED  # noqa: PLC0415
    from music_fetch.resolve import in_flight  # noqa: PLC0415

    by_record: dict[str, Counter] = {}
    for item in items:
        if item.get("album_record") and item.get("release") and not item.get(EXTRA):
            by_record.setdefault(str(item.get("album_record")), Counter())[item.get("release")] += 1
    out = []
    for key, releases in sorted(by_record.items()):
        record = records.get(key)
        if len(releases) < 2 or record is None or in_flight(record):
            continue
        if record.get("status") != IMPORTED and not record.get("best_copy"):
            continue
        out.append(Merged(key, record, releases, own_release(record, releases)))
    return out


def retire_merged(lib, records: dict[str, dict], listed) -> int:
    """Every scan, after the restamp and before :func:`retire_held`: retire
    the other releases of each :func:`merged` record as its import would have
    (:func:`retire` with the record's own release kept, homelab#2545).  A copy
    of a recording the own release holds goes to ``quarantine/replaced/``, the
    rest stay on the album as local-only extras.  A record whose own release
    nothing tells is logged ``[MULTI]`` and left alone.  Either decision is a
    ``merged_releases`` event (homelab#2601, :func:`_merged_event`), recorded
    before the retire; a ``[MULTI]`` once a day while it stands.  Returns the
    count quarantined."""
    n = 0
    for m in merged(lib.all_items(), records):
        label = f"{m.record.get('artist')} — {m.record.get('name')} ({m.key})"
        others = ", ".join(f"{r} ({c})" for r, c in sorted(m.releases.items()) if r != m.keep)
        if m.keep is None:
            line = (f"[MULTI] {label}: items of {len(m.releases)} releases ({others}), and nothing tells which "
                    "is its own; left alone (music-album-reset --reimport starts it over)")
            logger.warning("  %s", line)
            _merged_event(m, line, once_hours=24)
            continue
        line = f"[MERGED] {label}: keeps its own release {m.keep} ({m.releases[m.keep]}); retiring {others}"
        logger.info("  %s", line)
        _merged_event(m, line)
        n += retire(lib, m.key, m.record, m.keep, None, listed)
    return n


def _own_why(m: Merged) -> str:
    """Why :func:`own_release` chose *m*'s kept release."""
    if m.keep is None:
        return "nothing tells: no best_copy among them, and none started by the record's imported_at"
    if (m.record.get("best_copy") or {}).get("release") == m.keep:
        return "its best_copy, kept while it waits for a better copy"
    return "the newest release whose import started by the record's imported_at"


def _merged_event(m: Merged, message: str, once_hours: int | None = None) -> None:
    """The record-level decision of :func:`retire_merged` (homelab#2601): which of the
    record's releases it keeps (``kept``, None when nothing tells), why, and each
    release's item count (``releases``).  Its items' own ``retire`` and ``local``
    events follow."""
    events.record("merged_releases", message, source="release", spotify_album_id=primary_spotify(m.record),
                  release_group=m.record.get("release_group"), once_hours=once_hours,
                  data={"key": m.key, "album": f"{m.record.get('artist')} — {m.record.get('name')}",
                        "kept": m.keep, "why": _own_why(m), "releases": dict(sorted(m.releases.items()))})


def list_merged(items, records: dict[str, dict], listed) -> int:
    """``music-album-audit-releases --merged``: what :func:`retire_merged`
    would do, record by record, without moving anything.  Returns the records
    listed."""
    found = merged(items, records)
    for m in found:
        logger.info("[MERGED] %s — %s (%s): items of %d releases", m.record.get("artist"), m.record.get("name"),
                    m.key, len(m.releases))
        for r, c in sorted(m.releases.items()):
            logger.info("    %s %s: %d item(s)", "keep" if r == m.keep else "    ", r, c)
        if m.keep is None:
            logger.info("    nothing tells which release is its own (no best_copy, no imported_at after one "
                        "started): left alone")
            continue
        gone, extras = superseded(items, m.key, m.keep, copies(items, m.key, m.record, m.keep, None, listed))
        new_extras = [i for i in extras if not i.get(EXTRA)]
        for item in gone:
            logger.info("    [RETIRE] %s %s — %s (%s)", item.id, item.get("artist"), item.get("title"), _origin(item))
        for item in new_extras:
            logger.info("    [LOCAL] %s %s — %s (%s)", item.id, item.get("artist"), item.get("title"), _origin(item))
        logger.info("    %d → quarantine/replaced/, %d stay as local-only extras", len(gone), len(new_extras))
    logger.info("%d album record(s) hold items of several releases; every scan retires the others, keeping "
                "each record's own (dry run: nothing moved)", len(found))
    return len(found)


def retire_held(lib, decoder=None) -> int:
    """Retire every local-only extra (``album_extra``) its album record's kept
    release (the record's items without ``album_extra``) now holds.

    * **Held by ID** (#294): the release holds the extra's recording, a shared
      Spotify ID, ISRC or MusicBrainz recording ID.  The extra goes to
      ``quarantine/replaced/``, logged ``[RETIRE] … (extra, now held)``.
      :func:`retire` weighs the copies before ``tag_album_ids`` gives the
      release Spotify IDs, so a release beets matched to nothing in
      MusicBrainz holds no recording yet and keeps every copy as an extra.
    * **Same audio** (#301): no ID agrees, but one release item is a
      *certain*-tier duplicate of the extra by :func:`music_scan.dupes.find_dupes`'s
      own rule (an AcoustID match with lengths within ``LENGTH_SLACK`` and the
      same title once edition suffixes are dropped): a legacy copy with no IDs,
      or a release beets matched to another MusicBrainz recording.  The extra
      is merged onto that release item through :func:`music_scan.dupes.merge`,
      as ``music-audit-dupes --apply`` would, so the release item takes its
      ``spotify_ids``, ``isrc``, ``sources`` and a missing ``mb_trackid``; it
      is logged ``[RETIRE] … (extra, same audio)`` and its file goes to
      ``quarantine/replaced/``.  The release item is marked ``canon_wait``, so
      the next canon files it on the path the extra held.  The uncertain tier
      never merges here, nor does a group with several release items in it
      (two of the release's tracks one recording by an ID): those stay
      ``music-audit-dupes``'s, for the operator.  Nor does a group of extras
      with no release item in it (homelab#2609): each extra's ``local`` event
      names the other extras and the evidence (``one track with extra(s) …,
      and with none of the release's items``), since the release has nothing
      to keep and the group is a pair for the operator to judge, often a
      wrong recording guess one of them took.

    The album completion runs this after ``tag_album_ids`` and before canon,
    and every scan runs it before its canon, so IDs that arrive later count
    too.  Only an extra leaves, and only for a recording another item of its
    record holds: the library keeps one copy of it.  *decoder* decodes
    fingerprints (:func:`music_scan.dupes.decode` by default).  Returns the
    count retired, quarantined and merged."""
    from music_scan import dupes  # noqa: PLC0415
    from music_scan.canon import WAIT  # noqa: PLC0415
    from music_scan.identity import Recordings  # noqa: PLC0415
    from music_scan.rollback import quarantine  # noqa: PLC0415

    items = list(lib.all_items())
    kept: dict[str, list] = {}
    for item in items:
        if item.get("album_record") and not item.get(EXTRA):
            kept.setdefault(item.get("album_record"), []).append(item)
    held = {key: Recordings(release) for key, release in kept.items()}
    gone = [i for i in items if i.get(EXTRA) and i.get("album_record") in held
            and held[i.get("album_record")].holds_item(i)]
    for item in gone:
        key = item.get("album_record")
        moved = _hand_over(item, kept[key])
        line = (f"[RETIRE] {item.id} {item.get('artist')} — {item.get('title')} [{item.get('album')}] "
                f"(extra, now held){_ids_note(moved)}")
        logger.info("  %s", line)
        _event("retire", item, _album_of(kept[key]), _release_group(kept[key]), line, origin="extra, now held",
               **moved)
    quarantine(gone)

    gone_ids = {i.id for i in gone}
    merged_ids: set[int] = set()
    left: dict[str, list] = {}
    for item in items:
        if item.get(EXTRA) and item.get("album_record") in kept and item.id not in gone_ids:
            left.setdefault(item.get("album_record"), []).append(item)
    merged = 0
    for key, extras in left.items():
        release_ids = {i.id for i in kept[key]}
        certain, _, _ = dupes.find_dupes([*kept[key], *extras], decoder or dupes.decode)
        for group in certain:
            mine = [i for i in group.items if i.id in release_ids]
            losers = [i for i in group.items if i.id not in release_ids]
            if not losers:
                continue
            if not mine:
                # No release item in it: two of the album's extras are one track by an ID or
                # their audio (a deluxe listing a recording twice, or a wrong recording guess
                # one of them took, homelab#2609).  Nothing here is the release's to keep, so
                # it isn't this pass's: music-audit-dupes lists the group [ALBUM] (#311).
                _log_extras_group(group, key, kept[key])
                continue
            if len(mine) != 1:
                for item in losers:
                    # DEBUG: every scan sees it again until someone merges it; the event is the report (homelab#2590).
                    logger.debug("  [LOCAL] %s %s — %s [%s]: the same audio as %d of the release's items; "
                                 "left to music-audit-dupes", item.id, item.get("artist"), item.get("title"),
                                 item.get("album"), len(mine))
                    # It stands until someone merges it by hand, and every scan sees it: once a day.
                    _event("local", item, _album_of(kept[key]), _release_group(kept[key]),
                           f"[LOCAL] {item.id} {item.get('artist')} — {item.get('title')} [{item.get('album')}]: "
                           f"the same audio as {len(mine)} of the release's items; left to music-audit-dupes",
                           once_hours=24, origin="extra, same audio", left_to_dupes=True,
                           release_items=sorted(i.id for i in mine))
                continue
            keeper = mine[0]
            evidence = "; ".join(f"{a}~{b} {why}" for a, b, why in group.evidence)
            for item in losers:
                logger.info("  [RETIRE] %s %s — %s [%s] (extra, same audio): merged into %s: %s", item.id,
                            item.get("artist"), item.get("title"), item.get("album"), keeper.id, evidence)
            keeper[WAIT] = "1"  # the next canon files it on the path the extra held
            dupes.merge(keeper, losers, why="extra, same audio")
            merged += len(losers)
            merged_ids.update(i.id for i in losers)
    _flag_twins([i for i in items if i.id not in gone_ids | merged_ids])
    return len(gone) + merged


def _log_extras_group(group, key: str, release: list) -> None:
    """A :func:`retire_held` certain group of extras only (homelab#2609): each
    extra's ``local`` event names the others and the evidence, once a day, as
    long as it stands.  Nothing is merged or retired."""
    evidence = "; ".join(f"{a}~{b} {why}" for a, b, why in group.evidence)
    for item in group.items:
        others = sorted(i.id for i in group.items if i.id != item.id)
        message = (f"[LOCAL] {item.id} {item.get('artist')} — {item.get('title')} [{item.get('album')}]: one track "
                   f"with extra(s) {', '.join(map(str, others))} by {evidence or 'the duplicate rule'}, and with none "
                   "of the release's items; left to music-audit-dupes")
        logger.debug("  %s", message)  # every scan sees it again; the event is the report (homelab#2590)
        _event("local", item, _album_of(release), _release_group(release), message, once_hours=24,
               origin="extra, extras only", left_to_dupes=True, release_items=[], extras=others,
               evidence=evidence or None)


def title_twins(items) -> dict[str, list[tuple]]:
    """Album record → its ``(extra, release item)`` pairs: a local-only extra
    whose title, edition suffixes dropped, is the title of a track of its
    record's kept release (the record's items without ``album_extra``, #306).

    No ID agrees (:func:`retire_held` retires those, and merges the same audio
    of the certain tier), so they are two recordings (homelab#1889), but often
    two edits of one song: Stop Making Sense's 1984 LP over the 1999 and 2023
    editions' extras.  The operator decides each pair (``music-audit-dupes
    --merge``).  This only reports; titles never merge, tag or retire."""
    from music_scan.dupes import _base_title  # noqa: PLC0415

    kept: dict[str, dict[str, list]] = {}
    for item in items:
        if item.get("album_record") and not item.get(EXTRA) and (title := _base_title(item)):
            kept.setdefault(item.get("album_record"), {}).setdefault(title, []).append(item)
    pairs: dict[str, list[tuple]] = {}
    for item in items:
        key = item.get("album_record")
        if item.get(EXTRA) and key in kept:
            for twin in kept[key].get(_base_title(item), []):
                pairs.setdefault(key, []).append((item, twin))
    return pairs


def _flag_twins(items) -> None:
    """Stamp each extra :func:`title_twins` pairs with ``album_extra_twin``,
    the IDs of its release items, and log it ``[SAMETITLE]`` when that is new;
    clear it from an extra that no longer has one."""
    twins: dict[int, tuple] = {}
    for pairs in title_twins(items).values():
        for extra, twin in pairs:
            twins.setdefault(extra.id, (extra, []))[1].append(twin)
    for extra, release_items in twins.values():
        ids = ",".join(str(i.id) for i in release_items)
        if extra.get(TWIN) == ids:
            continue
        logger.warning("  [SAMETITLE] %s %s — %s [%s] (%.0fs): the release's %s has its title, but no ID agrees; "
                       "stays an extra, music-album-audit-releases lists the pair", extra.id, extra.get("artist"),
                       extra.get("title"), extra.get("album"), extra.length or 0,
                       ", ".join(f"{i.id} ({i.length or 0:.0f}s)" for i in release_items))
        extra[TWIN] = ids
        extra.store()
    for item in items:
        if item.get(TWIN) and item.id not in twins:
            del item[TWIN]
            item.store()


# ---------------------------------------------------------------------------
# music-album-audit-releases: albums mixed from several releases before #279
# ---------------------------------------------------------------------------


def may_be_mixed(record: dict) -> bool:
    """Whether a record is one :func:`mixed_reasons` reads: imported, or
    short of its tracks.  An album request's (homelab#2478) is imported whole,
    its release stamped, and its spotdl fallback tracks are its own: never
    mixed, whatever its blocklist says."""
    from music_fetch.albums import GAP, IMPORTED, PARTIAL  # noqa: PLC0415

    return ((record.get("status") == IMPORTED or record.get("fallback_from") in (PARTIAL, GAP))
            and record.get("origin") != "request")


def mixed_reasons(key: str, record: dict, items: list, listed) -> list[str]:
    """Why an imported album record's album is not one release: what the
    track-level rules before #279 did to it, and a reimport would undo.
    Empty for one release.

    An album imported whole since #279 (an item of the record's own release
    on it) is one release: its import retired every copy :func:`copies`
    takes, so a reimport would only grab the same album again (#295).  Nor
    do local-only extras count, or a spotdl copy another playlist also lists:
    :func:`retire` leaves both on purpose.  *listed* is :func:`_topup`'s."""
    from music_fetch.albums import GAP, PARTIAL  # noqa: PLC0415

    if not may_be_mixed(record):
        return []
    sid = primary_spotify(record)
    mine = [i for i in items if sid and i.get("spotify_album_id") == sid and not i.get(EXTRA)
            and not (i.get("via") == "spotdl" and not _topup(i, key, record, listed))]
    if any(i.get("album_record") == key for i in mine):
        return []  # imported whole since #279
    reasons = []
    if record.get("gaps") or record.get("settled_from") or record.get("fallback_from") in (PARTIAL, GAP):
        reasons.append("imported short of Spotify's tracklist ([PART]/[GAP])")
    if record.get("rejected_tracks") or record.get("filled_at"):
        reasons.append("its rejected tracks went to spotdl")
    if record.get("blocklist"):
        reasons.append(f"{len(record['blocklist'])} release(s) blocklisted before (their unmatched tracks rolled back)")
    spotdl = sum(1 for i in mine if i.get("via") == "spotdl")
    if spotdl:
        reasons.append(f"{spotdl} spotdl track(s) on the album")
    return reasons


def album_query(records: dict[str, dict], key: str, name: str) -> str:
    """The shell-quoted query that selects record *key*: its ``artist — name``
    when that names it alone, else its key (twins share a name, #289)."""
    from music_fetch.albums import find_albums  # noqa: PLC0415

    if [k for k, _ in find_albums(records, name)] == [key]:
        return name.replace("'", "'\\''")
    return key


class _Tags(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def _album_tags(f: Path) -> _Tags | None:
    """*f*'s album and artist tags, as :func:`music_scan.rollback._claims`
    reads an item's; ``None`` when unreadable."""
    from mediafile import MediaFile  # noqa: PLC0415

    try:
        mf = MediaFile(str(f))
    except Exception:
        return None
    return _Tags(album=mf.album, albumartist=mf.albumartist, artist=mf.artist, title=mf.title)


def replaced_copies(record: dict, replaced_dir: Path) -> list[Path]:
    """The files in *replaced_dir* whose album and artist tags *record* claims
    (as ``music-rollback-releases`` attributes items): its rolled-back,
    superseded and merged-away copies."""
    from music_scan.rollback import _claims  # noqa: PLC0415

    found = []
    for f in audio_files(replaced_dir) if replaced_dir.is_dir() else []:
        tags = _album_tags(f)
        if tags is not None and _claims(record, tags):
            found.append(f)
    return found


def group_replaced(records: dict[str, dict], files: list[Path]) -> tuple[dict[str, list[Path]], list[Path]]:
    """``(claimed, unclaimed)``: *files* by the keys of the album *records*
    whose :func:`replaced_copies` takes them, and the files no record claims
    (#298).  A file two records claim is under both, as each one's
    ``--replaced`` lists it."""
    from music_scan.rollback import _claims  # noqa: PLC0415

    claimed: dict[str, list[Path]] = {}
    unclaimed = []
    for f in files:
        tags = _album_tags(f)
        keys = [k for k, r in records.items() if tags is not None and _claims(r, tags)]
        for k in keys:
            claimed.setdefault(k, []).append(f)
        if not keys:
            unclaimed.append(f)
    return claimed, unclaimed


def _file_origin(f: Path) -> str:
    """What identifies an unclaimed replaced file: the library item it was
    (every move to ``quarantine/replaced/`` prefixes the item ID), its tags
    and its identity tags."""
    from music_scan.playlists import _file_tags  # noqa: PLC0415

    head, sep, _ = f.name.partition("-")
    parts = [f"item {head}" if sep and head.isdigit() else "no item ID"]
    tags = _album_tags(f)
    if tags is None:
        return "; ".join(parts + ["unreadable"])
    parts.append(f"{tags.get('albumartist') or tags.get('artist') or '?'} — {tags.get('title') or '?'} "
                 f"[{tags.get('album') or '?'}]")
    rf = _file_tags(f)
    ids = []
    if rf is not None:
        ids = [f"spotify {sid}" for sid in sorted(rf.spotify_ids)] + [f"isrc {c}" for c in sorted(rf.isrcs)]
        ids += [f"mb_trackid {rf.mb_trackid}"] if rf.mb_trackid else []
    parts.append(", ".join(ids) or "no identity tags")
    return "; ".join(parts)


def retired(f: Path) -> bool:
    """True for a file :func:`retire_chosen` moved to ``quarantine/replaced/retired/``."""
    return f.parent.name == RETIRED


def split_replaced(files: list[Path], library) -> tuple[list[Path], list[Path]]:
    """``(superseded, only_copies)``: which replaced *files* hold a recording
    *library* (a :class:`music_scan.identity.Recordings` of the library's
    items) holds by their identity tags (Spotify ID, ISRC, or ``mb_trackid``
    from an item whose length agrees with the file's, homelab#2540), and which
    hold one it doesn't (#287).  A merge's loser is superseded while its
    keeper is in the library, whatever its identity tags, as long as its title
    and artist tags agree with the keeper's
    (:meth:`~music_scan.identity.Recordings.holds_merged`, #303): a file name
    is not an ID, and a wrong merge leaves one behind (homelab#2539).  A
    merged file that disagrees is judged by its identity tags like any other.
    An unreadable file, or one with no identity tags the library holds, is an
    only copy: nothing says the library has it.  A file a person retired
    (:func:`retired`, homelab#2648) is superseded whatever its tags say: nothing
    holds its recording, but someone chose to drop it, so it ages out."""
    from music_scan.playlists import _file_tags  # noqa: PLC0415

    held, only = [], []
    for f in files:
        rf = None if retired(f) else _file_tags(f)
        superseded = retired(f) or (rf is not None and (library.holds_merged(f.name, rf.title, rf.artist)
                                                        or library.holds(rf.recording_ids, rf.length)))
        (held if superseded else only).append(f)
    return held, only


def log_mismerged(files: list[Path], library, held: list[Path]) -> int:
    """Log each of *files* a merge recorded on a keeper (``merged_files``)
    whose title or artist its tags don't share (homelab#2539, ``[MISMERGED]``):
    likely a wrong merge, so :func:`split_replaced` judged it by its identity
    tags alone, superseded when it is in *held*.  Returns the count."""
    from music_scan.playlists import _file_tags  # noqa: PLC0415

    n = 0
    for f in files:
        keepers = library.merge_keepers(f.name)
        if not keepers:
            continue
        rf = _file_tags(f)
        title, artist = (rf.title, rf.artist) if rf is not None else ("", "")
        if library.holds_merged(f.name, title, artist):
            continue
        n += 1
        logger.info("  [MISMERGED] %s: %s — %s, but merged onto %s; %s", f, artist or "?", title or "?",
                    ", ".join(f"{k.id} ({k.artist or '?'} — {k.title or '?'})" for k in keepers),
                    "superseded by its identity tags" if f in held else "an only copy by its identity tags")
    return n


def _moved_at(f: Path) -> float:
    """When *f* moved to ``quarantine/replaced/``: a rename sets the ctime, never the mtime."""
    st = f.stat()
    return max(st.st_ctime, st.st_mtime)


def retention_days() -> int:
    try:
        return int(os.environ.get("REPLACED_RETENTION_DAYS", "") or 14)
    except ValueError:
        logger.error("REPLACED_RETENTION_DAYS must be an integer — using 14")
        return 14


def _purged_event(f: Path, tags: _Tags | None, message: str, key: str | None = None,
                  record: dict | None = None, **data) -> None:
    """A ``purged`` event for a file deleted from ``quarantine/replaced/`` (homelab#2590), on
    the item it was (every move there prefixes the item ID) and, from ``--replaced``, its album."""
    from music_fetch.albums import _release_group as record_group  # noqa: PLC0415

    head, sep, _ = f.name.partition("-")
    record = record or {}
    events.record("purged", message, source="release", item_id=int(head) if sep and head.isdigit() else None,
                  spotify_album_id=primary_spotify(record) if record else None,
                  release_group=record_group(record) if record else None,
                  data={"path": str(f), **({k: tags.get(k) for k in ("artist", "title", "album")} if tags else {}),
                        **({"key": key} if key else {}), **data})


def purge_replaced(replaced_dir: Path, library, days: int, now: float | None = None) -> dict[str, int]:
    """Delete the files in *replaced_dir* whose recording *library* (a
    :class:`music_scan.identity.Recordings`) holds, or that a person retired
    (:func:`retired`), and that moved there more than *days* days ago (#288).
    An only copy is never deleted.  *days* 0
    deletes nothing.  Returns the files left by kind (``superseded``,
    ``only_copy``) and the count ``purged``."""
    now = time.time() if now is None else now
    held, only = split_replaced(audio_files(replaced_dir) if replaced_dir.is_dir() else [], library)
    purged = 0
    for f in held:
        tags = None
        try:
            due = days > 0 and now - _moved_at(f) > days * 86400
            if due:
                tags = _album_tags(f)
                f.unlink()
        except OSError as exc:
            logger.warning("  [PURGE] %s: %s", f, exc)
            continue
        if due:
            purged += 1
            message = (f"[PURGE] {f}: retired {days}+ days ago" if retired(f) else
                       f"[PURGE] {f}: superseded {days}+ days ago, the library holds its recording")
            logger.info("  %s", message)
            _purged_event(f, tags, message, days=days)
    if purged or only:
        logger.info("quarantine/replaced: deleted %d superseded file(s); %d left, %d only copies kept", purged,
                    len(held) - purged, len(only))
    return {"superseded": len(held) - purged, "only_copy": len(only), "purged": purged}


def list_replaced(records: dict[str, dict], replaced_dir: Path, library) -> dict[str, int]:
    """Log every only copy in *replaced_dir* (:func:`split_replaced`'s rule,
    as the scan counts them), by the album records that claim it, each with
    its ``--replaced`` command, then the unclaimed ones by file (#298).
    Deletes nothing.  Returns the counts by kind, as :func:`purge_replaced`
    leaves them with nothing due."""
    files = audio_files(replaced_dir) if replaced_dir.is_dir() else []
    held, only = split_replaced(files, library)
    if log_mismerged(files, library, held):
        logger.info("[MISMERGED] files above: a keeper's merged_files names them, but their title or artist isn't "
                    "the keeper's, so only their identity tags count (homelab#2539)")
    claimed, unclaimed = group_replaced(records, only)
    names = {k: f"{records[k].get('artist')} — {records[k].get('name')}" for k in claimed}
    claims = Counter(f for files in claimed.values() for f in files)
    for key in sorted(claimed, key=lambda k: (names[k].casefold(), k)):
        logger.info("[ALBUM] %s (%s): %d only copies", names[key], key, len(claimed[key]))
        logger.info("    music-album-audit-releases --replaced '%s'", album_query(records, key, names[key]))
        for f in claimed[key]:
            logger.info("  [ONLYCOPY] %s%s", f, " (another album claims it too)" if claims[f] > 1 else "")
    if unclaimed:
        logger.info("[UNCLAIMED] no album record claims these; decide on each by its file")
    for f in unclaimed:
        logger.info("  [ONLYCOPY] %s: %s", f, _file_origin(f))
    logger.info("%d only copies in %s: %d on %d album(s), %d unclaimed; %d superseded (the scan deletes those "
                "after REPLACED_RETENTION_DAYS)", len(only), replaced_dir, len(only) - len(unclaimed), len(claimed),
                len(unclaimed), len(held))
    return {"superseded": len(held), "only_copy": len(only)}


# ---------------------------------------------------------------------------
# --keep: one file out of quarantine/replaced/, so the purge never deletes it
# ---------------------------------------------------------------------------

KEEP = "keep"  # quarantine/keep/, beside replaced/
KEPT_KIND = "kept"


def keep_target(name: str, replaced_dir: Path) -> Path:
    """The one file in *replaced_dir* that *name* names: its path relative to
    *replaced_dir*, or the item ID its file name starts with (``17052`` for
    ``17052-03-10 - Reason To Believe (Nebraska Live).m4a``: every move there
    prefixes the item ID).  Raises :class:`SystemExit` when it names none, or
    more than one file."""
    return named_file(name, replaced_dir, "--keep", "replaced", "nothing moved")


def named_file(name: str, folder: Path, flag: str, where: str, nothing: str) -> Path:
    """The one audio file in *folder* (``quarantine/<where>/``) that *name* names:
    its path relative to *folder* (a leading ``<where>/``, as ``list_quarantine``
    shows it, is dropped), or the item ID its file name starts with.  Raises
    :class:`SystemExit`, the message led by *flag* and ended by *nothing*, when it
    names none, or more than one file (:func:`keep_target`, and ``--restore``'s
    file in ``quarantine/keep/``, homelab#2815)."""
    name = name.strip()
    if name.startswith(f"{where}/"):
        name = name[len(where) + 1:]  # as list_quarantine shows it
    if not name:
        raise SystemExit(f"{flag}: name a file in quarantine/{where}/ or the item ID its name starts with")
    files = audio_files(folder) if folder.is_dir() else []
    if name.isdigit():
        hits = [f for f in files if f.name.startswith(f"{name}-")]
        what = f"a file name starting with {name}-"
    else:
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts:
            raise SystemExit(f"{flag}: {name!r} must be a path inside quarantine/{where}/")
        hits = [f for f in files if f.relative_to(folder) == rel]
        what = f"the path {name}"
    if not hits:
        raise SystemExit(f"{flag}: no audio file in {folder} has {what}; {nothing}")
    if len(hits) > 1:
        listed = "; ".join(str(f.relative_to(folder)) for f in hits)
        raise SystemExit(f"{flag}: {len(hits)} files have {what} ({listed}); name one by its path. "
                         f"{nothing[0].upper()}{nothing[1:]}")
    return hits[0]


def keep_replaced(name: str, replaced_dir: Path, keep_dir: Path, conn=None) -> Path | None:
    """Move the file *name* names (:func:`keep_target`) from *replaced_dir* to
    *keep_dir*, at the same relative path: a dry run without *conn*, with it the
    move and its ``kept`` event in one transaction (a failed move records
    nothing).  Returns where it went (None on a dry run)."""
    f = keep_target(name, replaced_dir)
    rel = f.relative_to(replaced_dir)
    dest = keep_dir / rel
    if dest.exists():
        raise SystemExit(f"--keep: {dest} exists already; nothing moved")
    tags = _album_tags(f)
    head, sep, _ = f.name.partition("-")
    item_id = int(head) if sep and head.isdigit() else None
    label = f"{tags.get('artist')} — {tags.get('title')}" if tags else "tags unreadable"
    logger.info("[KEEP] replaced/%s (%s, %.1f MB) → keep/%s", rel, label, f.stat().st_size / 1e6, rel)
    if conn is None:
        logger.info("Dry run — nothing moved. Re-run with --apply; the purge never reads quarantine/keep/.")
        return None
    message = f"[KEEP] replaced/{rel} → keep/{rel}: kept by hand, out of the purge's reach"
    with conn.transaction():
        events.insert(conn, KEPT_KIND, message, source="release", item_id=item_id,
                      data={"path": str(f), "dest": str(dest),
                            **({k: tags.get(k) for k in ("artist", "title", "album")} if tags else {})})
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), dest)
    logger.info("%s", message)
    return dest


# ---------------------------------------------------------------------------
# --retire: local-only extras a person chose off their album (homelab#2648)
# ---------------------------------------------------------------------------


def _label(item) -> str:
    return f"{item.id} {item.get('artist')} — {item.get('title')} [{item.get('album')}]"


def _not_retirable(item, records: dict[str, dict], kept: dict[str, list]) -> str | None:
    """Why *item* can't be retired, whatever lists it; None when it can.  The file ends
    in deletion, so anything but a settled album's plain extra is refused."""
    from music_fetch.resolve import in_flight  # noqa: PLC0415
    from music_scan.audit import item_path  # noqa: PLC0415
    from music_scan.supersede import MANAGED_VIA  # noqa: PLC0415

    key = item.get("album_record")
    if key and not item.get(EXTRA):
        return (f"a release item of album {key}: the album is the unit, so start it over with reset_album "
                "reimport=true")
    if not key or not item.get(EXTRA):
        return "not a local-only extra (no album_extra on an album record): it is on no album to take it off"
    if (item.get("via") or "") not in MANAGED_VIA:
        return f"imported by hand (via={item.get('via') or '-'})"
    record = records.get(str(key))
    if record is None:
        return f"its album record {key} doesn't exist"
    if in_flight(record):
        return f"album {key} is mid-import, and its import weighs its extras itself"
    if not kept.get(key):
        return f"album {key} has no release items, so this extra is all it holds"
    if not item_path(item).exists():
        return f"its file {item_path(item)} is gone"
    return None


def _slots(chosen: list, others: list, songs: dict[str, list[dict]]) -> dict[int, list[tuple[str, bool]]]:
    """Item ID → each playlist entry of *songs* (the stores' song records, by playlist)
    that one of *chosen* holds by Spotify ID or ISRC, as ``(line, lost)``: where the
    entry resolves among *others*, the items that stay, and whether it goes empty."""
    from music_scan.dupes import _resolves  # noqa: PLC0415
    from music_scan.identity import item_isrcs, item_spotify_ids, spotify_id  # noqa: PLC0415

    held = [(i.id, item_spotify_ids(i), item_isrcs(i)) for i in chosen]
    out: dict[int, list[tuple[str, bool]]] = {}
    for playlist, listed in sorted(songs.items()):
        for song in listed:
            sid, isrc = song.get("song_id") or spotify_id(song.get("url")), song.get("isrc")
            mine = [i for i, sids, isrcs in held if sid in sids or isrc in isrcs]
            if not mine:
                continue
            to, by = _resolves(others, sid, isrc, 0)
            artists = song.get("artists") or []
            label = f"{song.get('name')} — {', '.join(artists) if isinstance(artists, list) else artists}"
            where = f"{to} by {by}" if to is not None else "no item: the slot would go empty"
            for item_id in mine:
                out.setdefault(item_id, []).append(
                    (f"{playlist}: {label} (Spotify ID {sid or 'none'}, ISRC {isrc or 'none'}) → {where}", to is None))
    return out


def _freed(chosen: list, items: list) -> list[str]:
    """What the next canon does with the paths *chosen* leave free: a release item it
    tagged in place (``canon_clash``) because one of them held its path moves there."""
    from music_scan.audit import item_path  # noqa: PLC0415
    from music_scan.canon import CLASH  # noqa: PLC0415

    from music_scan.pathfold import fold  # noqa: PLC0415

    # Folded: canon tags in place an item whose path differs from another's only in case too (homelab#2742).
    paths = {fold(item_path(i)): i for i in chosen}
    gone = {i.id for i in chosen}
    lines = []
    for item in items:
        if item.get(CLASH) and item.id not in gone:
            holder = paths.get(fold(os.fsdecode(item.destination())))
            if holder is not None:
                lines.append(f"[FREED] {item.id} {item.get('title')} waits for the path {holder.id} holds; the next "
                             "scan's canon moves it there")
    return lines


def retire_chosen(items: list, ids: list[int], reason: str, records: dict[str, dict],
                  songs: dict[str, list[dict]], local: dict[int, list[str]], replaced_dir: Path,
                  conn=None) -> list[Path]:
    """Retire the local-only extras *ids*: a dry run without *conn*, with it each file to
    ``retired/`` under *replaced_dir* and its row out of the library, the move and its
    ``retire`` event in one transaction.  *songs* are the stores' song records by
    playlist, *local* the playlists whose local entries name an item.  Every item is
    weighed first, and :class:`SystemExit` refuses them all, before anything changes,
    when one is unknown, is no extra (:func:`_not_retirable`), or is the last item a
    playlist entry resolves to: nothing else takes that slot, and no ID agrees with any
    other item, so it isn't this tool's to give away.  Returns where the files went."""
    from music_scan.rollback import quarantine  # noqa: PLC0415

    by_id = {i.id: i for i in items}
    if missing := [i for i in ids if i not in by_id]:
        raise SystemExit(f"--retire: no library item with id {', '.join(map(str, missing))}; nothing moved")
    kept: dict[str, list] = {}
    for item in items:
        if item.get("album_record") and not item.get(EXTRA):
            kept.setdefault(item.get("album_record"), []).append(item)
    chosen = [by_id[i] for i in ids]
    slots = _slots(chosen, [i for i in items if i.id not in set(ids)], songs)
    refused = 0
    for item in chosen:
        why = _not_retirable(item, records, kept)
        entries = slots.get(item.id, [])
        if why is None and local.get(item.id):
            why = f"a local entry of {', '.join(sorted(local[item.id]))} names it, and nothing else can take that"
        if why is None and any(lost for _, lost in entries):
            why = ("a playlist entry resolves to it and no other item would take the slot: unlink_spotify_id when "
                   "it holds the entry's ID wrongly (the slot goes empty), merge_items when the user confirms a "
                   "release item is that track")
        refused += why is not None
        logger.info("[%s] %s (%.0fs): %s", "REFUSED" if why else "RETIRE", _label(item), item.get("length") or 0,
                    why or f"→ {replaced_dir / RETIRED}, deleted {retention_days()} days later unless kept")
        for line, _ in entries:
            logger.info("    %s", line)
    if refused:
        raise SystemExit(f"--retire: {refused} of {len(chosen)} item(s) refused; nothing moved")
    for line in _freed(chosen, items):
        logger.info("%s", line)
    logger.info("Reason: %s", reason)
    if conn is None:
        logger.info("Dry run — nothing retired. Re-run with --apply; keep_quarantined rescues a file before the "
                    "purge.")
        return []
    moved = []
    for item in chosen:
        key = item.get("album_record")
        message = f"[RETIRE] {_label(item)} (chosen): {reason}"
        with conn.transaction():
            events.insert(conn, "retire", message, source="release", item_id=item.id,
                          spotify_album_id=primary_spotify(records[str(key)]),
                          release_group=_release_group(kept[key]),
                          data={**events.item_fields(item), "origin": "chosen", "reason": reason})
            moved += quarantine([item], replaced_dir / RETIRED)
        logger.info("  %s", message)
    return moved


def _local_entries() -> dict[int, list[str]]:
    """Item ID → the playlists whose store holds it as a local entry (``store_listings``' rule)."""
    from music_fetch import store  # noqa: PLC0415

    local: dict[int, list[str]] = {}
    for name in store.names():
        if (playlist := store.load(name)) is not None:
            for entry in playlist.locals:
                local.setdefault(entry.get("id"), []).append(name)
    return local


def _retire_main(ids: list[int], reason: str, apply: bool) -> None:
    """``--retire``: the apply under the pipeline lock, and only with the music database
    (the retire is an event or nothing), then the ``.m3u`` files and Navidrome."""
    import contextlib  # noqa: PLC0415

    from music_fetch import db, store  # noqa: PLC0415
    from music_fetch.albums import State  # noqa: PLC0415
    from music_scan.audit import REPLACED, pipeline_lock  # noqa: PLC0415
    from music_scan.library import LIBRARY_DB, MusicLibrary  # noqa: PLC0415
    from music_scan.navidrome import trigger_scan  # noqa: PLC0415
    from music_scan.scan import regen_playlists  # noqa: PLC0415

    ids = sorted(set(ids))
    if not apply:
        with MusicLibrary(LIBRARY_DB) as lib:
            retire_chosen(list(lib.all_items()), ids, reason, State.load().albums, store.songs_by_playlist(),
                          _local_entries(), REPLACED)
        return
    if not db.configured():
        raise SystemExit(f"--retire --apply: {db.ENV} is unset; a retire is recorded as an event, so nothing runs "
                         "without it")
    with pipeline_lock(), contextlib.closing(db.connect()) as conn, MusicLibrary(LIBRARY_DB) as lib:
        retire_chosen(list(lib.all_items()), ids, reason, State.load().albums, store.songs_by_playlist(),
                      _local_entries(), REPLACED, conn)
        counts = regen_playlists()
    logger.info("Retired; playlists regenerated: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    trigger_scan()


def audit_main() -> None:
    import argparse  # noqa: PLC0415

    from music_fetch.albums import State, find_albums  # noqa: PLC0415
    from music_scan.audit import REPLACED  # noqa: PLC0415
    from music_scan.identity import Recordings  # noqa: PLC0415
    from music_scan.library import LIBRARY_DB, MusicLibrary  # noqa: PLC0415

    parser = argparse.ArgumentParser(
        prog="music-album-audit-releases",
        description="List imported albums mixed from several releases before #279, each with its reset command; "
                    "with --merged, the records a release-group merge left holding several releases; "
                    "with --replaced, list (and with --apply delete) one album's copies in quarantine/replaced/; "
                    "with --replaced and no query, list every only copy there by album; "
                    "with --retire, take local-only extras off their album; "
                    "with --restore, put a file from quarantine/keep/ back on an album; "
                    "with --usenet, what the scan's purge deletes from quarantine/usenet/ and what it keeps")
    parser.add_argument("--replaced", metavar="QUERY", nargs="?", const="",
                        help="the album's Spotify ID, its 'artist — album', or a part of it that matches one album; "
                             "without one, list every only copy in quarantine/replaced/ (read-only)")
    parser.add_argument("--apply", action="store_true",
                        help="with --replaced: delete the files whose recording the library holds")
    parser.add_argument("--only-copies", action="store_true",
                        help="with --replaced --apply: delete the only copies too (#287)")
    parser.add_argument("--keep", metavar="FILE",
                        help="move one file from quarantine/replaced/ to quarantine/keep/, out of the purge's reach: "
                             "its path relative to quarantine/replaced/, or the item ID its name starts with "
                             "(a dry run without --apply; homelab#2623)")
    parser.add_argument("--retire", metavar="ITEM_ID", nargs="+", type=int,
                        help="take these local-only extras off their album: their files go to "
                             "quarantine/replaced/retired/, which the purge deletes after REPLACED_RETENTION_DAYS "
                             "(a dry run without --apply; homelab#2648)")
    parser.add_argument("--reason", help="with --retire: why, kept in each item's retire event")
    parser.add_argument("--restore", metavar="FILE",
                        help="put one file from quarantine/keep/ back in the library, as a local-only extra of "
                             "--album: its path relative to quarantine/keep/, or the item ID its name starts with "
                             "(a dry run without --apply; homelab#2815)")
    parser.add_argument("--album", metavar="QUERY",
                        help="with --restore: the album record, its key, a Spotify album ID or 'artist — album'")
    parser.add_argument("--allow-held", action="store_true",
                        help="with --restore: import it although another album's item holds its recording "
                             "(never when the album's own release holds it)")
    parser.add_argument("--merged", action="store_true",
                        help="list the album records holding items of several releases (a release-group merge of "
                             "two imported records) and what the next scan retires of each (read-only, "
                             "homelab#2545)")
    parser.add_argument("--usenet", action="store_true",
                        help="list every file in quarantine/usenet/ by job folder: what the scan deletes now, "
                             "later or never, and why (read-only, homelab#2667)")
    args = parser.parse_args()
    if args.usenet and (args.apply or args.only_copies or args.merged or args.replaced is not None
                        or args.keep is not None or args.retire is not None or args.restore is not None):
        parser.error("--usenet only lists; every scan deletes what it says is due")
    if (args.retire is None) != (args.reason is None) or args.reason == "":
        parser.error("--retire and --reason go together, and the reason says why")
    if args.retire is not None and (args.keep is not None or args.merged or args.replaced is not None
                                    or args.only_copies):
        parser.error("--retire takes items off an album; give it alone (with --reason and --apply)")
    if (args.restore is None) != (args.album is None) or args.album == "":
        parser.error("--restore and --album go together: the file and the album it goes back on")
    if args.allow_held and args.restore is None:
        parser.error("--allow-held goes with --restore")
    if args.restore is not None and (args.keep is not None or args.retire is not None or args.merged
                                     or args.replaced is not None or args.only_copies):
        parser.error("--restore puts one file back; give it alone (with --album, --allow-held and --apply)")
    if args.keep is not None and (args.merged or args.replaced is not None or args.only_copies):
        parser.error("--keep moves one file; give it alone (with --apply)")
    if args.merged and (args.replaced is not None or args.apply or args.only_copies):
        parser.error("--merged only lists; every scan retires what it lists")
    if args.replaced == "" and (args.apply or args.only_copies):
        parser.error("--replaced without a query only lists; give it an album to delete that album's copies")
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z")
    if args.usenet:
        from music_scan import usenet_quarantine  # noqa: PLC0415

        usenet_quarantine.main()
        return
    if args.keep is not None:
        _keep_main(args.keep, args.apply)
        return
    if args.restore is not None:
        from music_scan import restore  # noqa: PLC0415

        restore.main(args.restore, args.album, args.allow_held, args.apply)
        return
    if args.retire is not None:
        _retire_main(args.retire, args.reason, args.apply)
        return
    records = State.load().albums
    if args.merged:
        from music_scan.scan import store_listings  # noqa: PLC0415

        with MusicLibrary(LIBRARY_DB) as lib:
            list_merged(list(lib.all_items()), records, store_listings())
        return
    if args.replaced == "":
        with MusicLibrary(LIBRARY_DB) as lib:
            library = Recordings(lib.all_items())
        list_replaced(records, REPLACED, library)
        return
    if args.replaced:
        hits = find_albums(records, args.replaced)
        if len(hits) != 1:
            logger.error("%d album(s) match %r", len(hits), args.replaced)
            raise SystemExit(1)
        with MusicLibrary(LIBRARY_DB) as lib:
            library = Recordings(lib.all_items())
        copies = replaced_copies(hits[0][1], REPLACED)
        held, only = split_replaced(copies, library)
        log_mismerged(copies, library, held)
        for f in held:
            logger.info("  [REPLACED] %s", f)
        for f in only:
            logger.info("  [ONLYCOPY] %s: no library item holds its recording", f)
        doomed = held + only if args.only_copies else held
        if not args.apply:
            logger.info("%d file(s) in %s: %d superseded, %d only copies; dry run, --apply deletes the superseded "
                        "ones (with --only-copies, the only copies too)", len(held) + len(only), REPLACED,
                        len(held), len(only))
            return
        key, record = hits[0]
        for f in doomed:
            tags = _album_tags(f)
            f.unlink(missing_ok=True)
            only_copy = f in only
            _purged_event(f, tags, f"[PURGE] {f}: {'an only copy' if only_copy else 'superseded'}, deleted by hand "
                                   f"(music-album-audit-releases --replaced)", key, record, only_copy=only_copy)
        logger.info("Deleted %d file(s)%s", len(doomed),
                    f"; kept {len(only)} only copies (--only-copies deletes them)" if only and not args.only_copies
                    else "")
        return
    from music_scan.dupes import spotify_durations  # noqa: PLC0415
    from music_scan.scan import store_listings  # noqa: PLC0415

    with MusicLibrary(LIBRARY_DB) as lib:
        items = list(lib.all_items())
    list_mixed(records, items, store_listings())
    twins = title_twins(items)
    list_twins(records, twins, spotify_durations() if twins else {})


def list_mixed(records: dict[str, dict], items: list, listed) -> int:
    """Log each album mixed from several releases with its reset command, then
    the count and, by status, the records :func:`may_be_mixed` leaves out.
    Returns the albums listed."""
    from music_fetch.albums import by_status  # noqa: PLC0415

    n = 0
    skipped: Counter[str] = Counter()
    for key, record in records.items():
        if not may_be_mixed(record):
            skipped["album request" if record.get("origin") == "request" else record.get("status") or "no status"] += 1
            continue
        reasons = mixed_reasons(key, record, items, listed)
        if not reasons:
            continue
        n += 1
        name = f"{record.get('artist')} — {record.get('name')}"
        logger.info("[MIXED] %s (%s): %s", name, key, "; ".join(reasons))
        logger.info("    music-album-reset '%s' --reimport", album_query(records, key, name))
    logger.info("%d imported album(s) mixed from several releases, of %d read; not read: %s. A clean result says "
                "nothing about those. Reset each mixed album with --reimport (dry run, then --apply), then clear its "
                "old copies with --replaced", n, len(records) - sum(skipped.values()), by_status(skipped))
    return n


def _keep_main(name: str, apply: bool) -> None:
    """``--keep``: the apply under the pipeline lock, and only with the music database
    (the move is an event or nothing)."""
    import contextlib  # noqa: PLC0415

    from music_fetch import db  # noqa: PLC0415
    from music_scan.audit import QUARANTINE, REPLACED, pipeline_lock  # noqa: PLC0415

    if not apply:
        keep_replaced(name, REPLACED, QUARANTINE / KEEP)
        return
    if not db.configured():
        raise SystemExit(f"--keep --apply: {db.ENV} is unset; the move is recorded as an event, so nothing runs "
                         "without it")
    with pipeline_lock(), contextlib.closing(db.connect()) as conn:
        keep_replaced(name, REPLACED, QUARANTINE / KEEP, conn)


def list_twins(records: dict[str, dict], twins: dict[str, list[tuple]], durations: dict[str, float]) -> int:
    """Log *twins* (:func:`title_twins`) album by album, each pair with its
    ``music-audit-dupes --merge`` command (the keeper the release item, then
    the Spotify length's by *durations*, as ``music-audit-dupes`` keeps).  Returns the albums listed."""
    from music_scan.dupes import merge_command  # noqa: PLC0415

    for key, pairs in twins.items():
        record = records.get(key) or {}
        logger.info("[SAMETITLE] %s — %s (%s): %d local-only extra(s) share a title with the release, no ID agrees",
                    record.get("artist"), record.get("name"), key, len({e.id for e, _ in pairs}))
        for extra, twin in pairs:
            logger.info("    %s %s (%.0fs, %s) ~ %s (%.0fs): %s", extra.id, extra.get("title"),
                        extra.length or 0, _origin(extra), twin.id, twin.length or 0,
                        merge_command(extra, twin, durations))
    logger.info("%d album(s) with local-only extras sharing a title with the release; check each pair "
                "(music-audit-dupes lists the evidence), then merge it with --apply", len(twins))
    return len(twins)


def main() -> None:
    """``python -m music_scan.release <dir>``: print :func:`match_folder`'s result as JSON."""
    from beets import config, plugins  # noqa: PLC0415

    logging.basicConfig(level=logging.WARNING)
    config.read()
    plugins.load_plugins()
    print(json.dumps(match_folder(audio_files(Path(sys.argv[1])))))


if __name__ == "__main__":
    main()
