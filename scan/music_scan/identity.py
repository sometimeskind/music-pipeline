"""Track identity: Spotify track IDs and ISRCs carried on beets items (#176).

A Spotify track ID belongs to a playlist entry, not to a file: one recording has
different track IDs on the single, the album and compilations.  So an item
holds several in the ``spotify_ids`` flex attr, a comma list like ``sources``.
``isrc`` is beets' own field: every ISRC of the recording joined by ``;``, the
union of MusicBrainz's and Spotify's (they can disagree).

Identity ladder, first hit wins: Spotify track ID, ISRC, MusicBrainz recording
ID, then title+artist words as a last resort that callers log.  The words rung
only reaches items with no Spotify ID (#257): an item that has one is that
track, so a same-title entry with another ID is another recording.

Whether the library holds a recording (:class:`Recordings`, #287) takes the
ID rungs only: a copy leaves the library, or is deleted from
``quarantine/replaced/``, only when one of them agrees, or when a merge
recorded the file on a keeper whose title and artist its tags share (#303,
homelab#2539).
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from typing import NamedTuple

from music_fetch.usenet import clean_album, latin
from music_fetch.usenet import words as release_words

_STOP_WORDS = frozenset({"the", "and", "for", "feat", "ft", "vs", "with", "a", "an", "of", "in", "on"})
# Words that join a credit and name nobody: "the" alone would link The Who to The Band,
# and "&" reads "and" (homelab#2649).
_CREDIT_WORDS = _STOP_WORDS | {"featuring", "versus"}

# Ladder rungs, as ItemIndex.match reports them.
BY_ID, BY_ISRC, BY_WORDS = "id", "isrc", "words"

SPOTIFY_TRACK_URL = "https://open.spotify.com/track/"


def spotify_id(url: str | None) -> str | None:
    """The track ID in a Spotify track URL (query string dropped), or None."""
    if not url or not url.startswith(SPOTIFY_TRACK_URL):
        return None
    return url[len(SPOTIFY_TRACK_URL):].split("?")[0].strip("/") or None


def name_words(s: str) -> frozenset[str]:
    """Normalise a track/filename string to a set of significant lowercase words."""
    words = re.sub(r"[^\w\s]", " ", s.lower()).split()
    return frozenset(w for w in words if len(w) > 2 and w not in _STOP_WORDS)


def item_words(item) -> frozenset[str]:
    return name_words(f"{item.title or ''} {item.artist or item.albumartist or ''}")


def split_list(value: str | None, sep: str = ",") -> list[str]:
    """Non-empty, stripped entries of a separated flex attr."""
    return [p.strip() for p in (value or "").split(sep) if p.strip()]


MERGED_FILES = "merged_files"
"""Flex attr: the names of the files merges moved from this item's losers to
``quarantine/replaced/``, ``/``-separated (no file name holds one, #303)."""


def merged_files(item) -> list[str]:
    """:data:`MERGED_FILES` of *item*."""
    return split_list(item.get(MERGED_FILES), "/")


def add_merged_file(item, name: str) -> None:
    """Record *name* in *item*'s :data:`MERGED_FILES`."""
    if name and name not in (names := merged_files(item)):
        item[MERGED_FILES] = "/".join([*names, name])


def add_to_list(item, field: str, value: str | None) -> bool:
    """Append *value* to the comma list in *item*[*field*]. True when it changed."""
    if not value:
        return False
    entries = split_list(item.get(field))
    if value in entries:
        return False
    item[field] = ",".join(entries + [value])
    return True


class PlaylistTrack(NamedTuple):
    """One entry of an album record's per-playlist track list in the album store.

    Stored as a list: ``[name, artist, song_id, isrc, disc, track]``.  Records
    written before #176 hold only ``[name, artist]``.
    """

    name: str
    artist: str
    song_id: str | None = None
    isrc: str | None = None
    disc: int | None = None
    track: int | None = None

    @classmethod
    def from_entry(cls, entry: list) -> "PlaylistTrack":
        return cls(*entry[:6])


def item_spotify_ids(item) -> set[str]:
    """``spotify_ids``, plus the ID in ``spotify_url`` for items imported before #176."""
    ids = set(split_list(item.get("spotify_ids")))
    if sid := spotify_id(item.get("spotify_url")):
        ids.add(sid)
    return ids


def fingerprint(path) -> str:
    """The AcoustID fingerprint of the file at *path*, as beets' ``acoustid_fingerprint`` stores it.

    Computed locally with ``fpcalc`` (:func:`use_fpcalc`), no AcoustID lookup.
    Evidence for the duplicate audit (#210); raises when the file can't be decoded.
    """
    import acoustid  # noqa: PLC0415

    _, fp = acoustid.fingerprint_file(str(path), force_fpcalc=True)
    return fp.decode() if isinstance(fp, bytes) else fp


def use_fpcalc() -> None:
    """Make every pyacoustid fingerprint in this process run ``fpcalc``, a
    child process, instead of libchromaprint in-process (#517).  Idempotent.

    pyacoustid prefers libchromaprint over ctypes, fed by audioread, whenever
    both load.  audioread hands it ffmpeg's samples in 8192-byte blocks (4096
    samples), and libchromaprint asserts that each block holds whole frames, so
    a file of 3 or 6 channels (a 3.0 or 5.1 mix) aborts the whole process with
    SIGABRT (``Assertion `length % m_num_channels == 0' failed``).  In ``beet
    import`` that killed the import at every scan, and the inbox never drained.
    fpcalc decodes with libavformat itself, and its fingerprint of a mono or
    stereo file is libchromaprint's (to a stray bit), so the fingerprints
    already in the library still compare.  It is no slower: about 0.7 s against
    1.6 s for a 4-minute M4A.  A file it can't fingerprint, or that crashes it, is a
    ``FingerprintGenerationError``, which beets' ``chroma`` and the plugin log
    and import past.  The plugin calls this in the beets process, where
    ``chroma`` calls ``acoustid.fingerprint_file`` itself; this package's own
    callers pass ``force_fpcalc=True``."""
    import acoustid  # noqa: PLC0415

    original = acoustid.fingerprint_file
    if getattr(original, "fpcalc_only", False):
        return

    def fingerprint_file(path, maxlength=acoustid.MAX_AUDIO_LENGTH, force_fpcalc=True):
        return original(path, maxlength, force_fpcalc=True)

    fingerprint_file.fpcalc_only = True  # type: ignore[attr-defined]
    acoustid.fingerprint_file = fingerprint_file


ISRC_FORM = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
"""An ISRC (ISO 3901): a country code, a three-character registrant, then two
digits of year and five of designation."""


def isrc_code(value: str | None) -> str | None:
    """*value* as an ISRC, hyphens dropped and upper-cased, or None when it
    isn't one (:data:`ISRC_FORM`, homelab#2672).  A release's tag in the ISRC
    field (``PMEDIA``, ``qobuz_<n>``) names no recording, and two files that
    share one are no more one track than two files of one upload group."""
    code = (value or "").strip().replace("-", "").upper()
    return code if ISRC_FORM.fullmatch(code) else None


def isrc_entries(value: str | None) -> list[str]:
    """The entries of a ``;``-joined ISRC field, as written.  An entry that is
    several codes joined by a comma (``AAAAA0000001, AAAAA0000002``, as some
    files' tags hold them) is each of them, so every reader sees its ISRCs and
    no clear takes them for a value that isn't one."""
    return [c.strip() for entry in split_list(value, ";") for c in entry.split(",") if c.strip()]


def split_isrcs(value: str | None) -> list[str]:
    """The ISRCs of an ISRC field (:func:`isrc_entries`), in order and once
    each, as :func:`isrc_code` gives them: an entry that isn't one is dropped."""
    return list(dict.fromkeys(filter(None, map(isrc_code, isrc_entries(value)))))


_LOOKALIKE = {"O": "0", "I": "1", "L": "1"}


def isrc_near_miss(a: str | None, b: str | None) -> bool:
    """True when ISRCs *a* and *b* differ, but only by one look-alike character
    (``0``/``O``, ``1``/``I``/``L``) or one swap of neighbouring characters in
    the country and registrant, their seven digits equal (homelab#2732):
    ``USSM10104366`` and ``USSMI0104366``, ``GBLAZ0500225`` and
    ``GBALZ0500225``.  A typo on one side, maybe, so the ISRCs alone don't
    make the pair two recordings; they never make it one either: only an ID
    that agrees does."""
    a, b = isrc_code(a), isrc_code(b)
    if not (a and b) or a == b or a[5:] != b[5:]:
        return False
    x, y = a[:5], b[:5]
    diff = [i for i in range(5) if x[i] != y[i]]
    if len(diff) == 1:
        i = diff[0]
        return _LOOKALIKE.get(x[i], x[i]) == _LOOKALIKE.get(y[i], y[i])
    return len(diff) == 2 and diff[1] == diff[0] + 1 and (x[diff[0]], x[diff[1]]) == (y[diff[1]], y[diff[0]])


def bad_isrcs(item) -> list[str]:
    """The entries of *item*'s ``isrc`` (:func:`isrc_entries`) that aren't
    ISRCs (:func:`isrc_code`)."""
    return [c for c in isrc_entries(item.get("isrc")) if not isrc_code(c)]


def drop_bad_isrcs(item) -> list[str]:
    """Take :func:`bad_isrcs` off *item*'s ``isrc`` and return them; the
    caller stores it.  Its ISRCs stay as written, once each and ``;``-joined,
    those of a comma-joined entry too.  An item with none leaves the field
    untouched, a comma-joined one included."""
    if bad := bad_isrcs(item):
        kept: dict[str, str] = {}
        for entry in isrc_entries(item.get("isrc")):
            if (code := isrc_code(entry)) and code not in kept:
                kept[code] = entry
        item["isrc"] = ";".join(kept.values())
    return bad


def item_isrcs(item) -> set[str]:
    """*item*'s ISRCs (:func:`split_isrcs`): what isn't one is never compared."""
    return set(split_isrcs(item.get("isrc")))


def add_isrcs(item, codes) -> bool:
    """Union *codes* into the item's ``;``-joined ISRCs. True when it changed.
    A code that isn't an ISRC (:func:`isrc_code`) is never added, nor one the
    item holds already, in a comma-joined entry too (:func:`split_isrcs`)."""
    have = split_list(item.get("isrc"), ";")
    held = set(split_isrcs(item.get("isrc")))
    new = [c for c in dict.fromkeys(filter(None, map(isrc_code, codes))) if c not in held]
    if not new:
        return False
    item["isrc"] = ";".join(have + new)
    return True


class ItemIndex:
    """Library items indexed for the identity ladder; ``rungs`` counts the hits."""

    def __init__(self, items, identified_words: bool = False) -> None:
        """*identified_words* lets the words rung reach items that have a
        Spotify ID too: only for the backfill's wrong-version report, which
        looks for exactly those (#176)."""
        self.items = list(items)
        self.by_id: dict[str, object] = {}
        self.by_isrc: dict[str, object] = {}
        self.by_words: dict[frozenset, object] = {}
        for item in self.items:
            for sid in item_spotify_ids(item):
                self.by_id.setdefault(sid, item)
            for code in item_isrcs(item):
                self.by_isrc.setdefault(code, item)
            # An identified item is never another entry by words (#257).
            if (identified_words or not item_spotify_ids(item)) and (words := item_words(item)):
                self.by_words.setdefault(words, item)
        self.rungs: Counter = Counter()

    def match(self, song_id: str | None, isrc: str | None, name: str = "", artist: str = "", words: bool = True):
        """``(item, rung)`` for a playlist entry, or ``(None, None)``."""
        for rung, index, key in ((BY_ID, self.by_id, song_id), (BY_ISRC, self.by_isrc, isrc_code(isrc))):
            if key and key in index:
                self.rungs[rung] += 1
                return index[key], rung
        if words and (key := name_words(f"{name} {artist}")) and key in self.by_words:
            self.rungs[BY_WORDS] += 1
            return self.by_words[key], BY_WORDS
        return None, None

    def match_track(self, track: "PlaylistTrack", words: bool = True):
        return self.match(track.song_id, track.isrc, track.name, track.artist, words)

    def match_song(self, song: dict, words: bool = True):
        """Match a playlist song entry (spotdl's song format)."""
        return self.match(
            song.get("song_id") or spotify_id(song.get("url")), song.get("isrc"),
            song.get("name", ""), (song.get("artists") or [""])[0], words,
        )


def release_match(name: str, artist: str, items):
    """The first of *items* (one release's fresh tracks) that is the entry
    *name* by *artist*: the same title words, and every word of *artist* in
    the item's artist or album artist credit, or None (#240).

    Looser than the words rung, which needs the same title+artist word set:
    a release credits ``CFCF feat. nuum & Seren Forever`` where Spotify says
    ``CFCF``, and writes ``Marvin’s`` where Spotify says ``Marvins``.  Words
    are folded like release names (apostrophes joined, diacritics dropped).
    A remaster note counts (#252): ``Miserabilia (2018 Remaster)`` is another
    master than ``Miserabilia``.  Only for a release's own items, so a
    featured artist can't pull in an unrelated track."""
    title = set(release_words(name))
    credit = set(release_words(artist))
    if not title:
        return None
    for item in items:
        if (set(release_words(item.title or "")) == title
                and credit <= set(release_words(f"{item.artist or ''} {item.albumartist or ''}"))):
            return item
    return None


def same_base_title(name: str, title: str) -> bool:
    """True when Spotify's *name* and an item's *title* are one title once
    edition notes are dropped: any bracketed note and any `` - `` suffix, as
    :func:`music_fetch.usenet.clean_album` drops them from album names.
    ``Love - Remastered 2012`` is ``Love (Remastered 2012)``, never ``Bodies
    (remastered 2012)``.  Only a check on a match some number already made
    (#278): it never matches two recordings by itself."""
    base = release_words(clean_album(name))
    return bool(base) and base == release_words(clean_album(title))


def different_song(a: str, b: str) -> bool:
    """True when titles *a* and *b* name two songs once version notes are
    dropped as :func:`same_base_title` drops them (homelab#2544): ``Romance in
    Durango (Live at …)`` is not ``It Ain't Me, Babe (Live at …)``, while
    ``Oh! Sweet Nuthin'`` and ``Oh! Sweet Nuthin' (5.1 mix)`` are one song.
    A title with no words left (another script, glyphs only) never differs:
    there is nothing to tell the songs apart by.

    Release tags misspell: dropped spaces (``Saved theEarth``) and a changed
    word in a long title (``Rockford River`` for ``Rock River``) are still one
    song, so two titles differ only when their letters are less than
    :data:`SAME_SONG_RATIO` alike, as Durango and Babe are.

    An unbracketed credit is no part of the name either: ``Fish feat Raekwon &
    Cappadonna`` is ``Fish``."""
    x, y = _song_words(a), _song_words(b)
    if not (x and y):
        return False
    jx, jy = "".join(x), "".join(y)
    return jx != jy and difflib.SequenceMatcher(None, jx, jy).ratio() < SAME_SONG_RATIO


def _song_words(title: str) -> list[str]:
    """*title*'s words as :func:`different_song` compares them: version notes and an unbracketed credit dropped."""
    return release_words(_TITLE_CREDIT.sub("", clean_album(title or "")))


_TITLE_CREDIT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s.*$", re.IGNORECASE)
"""A featured-artist credit at the end of a title, outside brackets
(:func:`~music_fetch.usenet.clean_album` drops the bracketed ones)."""


def close_title(name: str, title: str) -> bool:
    """True when an entry's *name* and an item's *title* are one song spelt
    apart (homelab#2703): ``South Town Girls`` and ``Southtown Girls``, or a
    changed word in a long title, by :func:`different_song`'s measure.  Both
    must have words and be latin (:func:`~music_fetch.usenet.latin`), since a
    title with none never differs and so can't agree either, and the numbers
    in them must be the same: ``Part 1`` and ``Part 2`` are as alike by letters
    as a typo.  Only a check at a slot the number rung already read
    (:func:`number_match`): it never matches two recordings by itself."""
    x, y = _song_words(name), _song_words(title)
    if not (x and y and latin(name) and latin(title)):
        return False
    return (sorted(int(w) for w in x if w.isdigit()) == sorted(int(w) for w in y if w.isdigit())
            and not different_song(name, title))


_NUMBERED = re.compile(r"^\s*(?P<artist>\S.*?)\s*[-–_.]\s*(?P<number>\d{1,3})\s*[-–_.]\s*(?P<title>\S.*)$")
"""A title a release tagged as ``<artist>-<track number>-<title>``, with or without spaces around the dashes."""


def release_prefix_dropped(item) -> str:
    """*item*'s title without the release's artist and its own track number in
    front (homelab#2703): ``Le Tigre-02-hot topic`` at track 2 by Le Tigre is
    ``hot topic``.  The artist is the item's artist or album artist, word for
    word, and the number its track's, so a title that merely holds a dash and a
    number keeps them.  Else the title as it is."""
    title = item.title or ""
    found = _NUMBERED.match(title)
    if not found or int(found["number"]) != disc_track(item)[1]:
        return title
    artist = release_words(found["artist"])
    credits = (getattr(item, "artist", None) or "", getattr(item, "albumartist", None) or "")
    return found["title"] if artist and any(artist == release_words(c) for c in credits) else title


def disc_track(item) -> tuple[int, int]:
    """*item*'s position.  Disc 0 means the file has no disc number, and counts as disc 1."""
    return item.disc or 1, item.track or 0


SURROUND = re.compile(r"\batmos\b|(?<![\d.])[57]\.1(?![\d.])|\bsurround\b|\bquadraphonic\b|\bspatial\b", re.IGNORECASE)
"""A recording's disambiguation naming a mix with more than two channels
(``Dolby Atmos mix``, ``5.1 mix``)."""


def isrc_guess_refuted(isrc: str, item, recordings) -> bool:
    """True when *item*'s ISRCs disagreeing with an entry's *isrc* say nothing
    about the file (homelab#2664).  They are its ``mb_trackid``'s: beets names a
    singleton's recording from title, artist and length, so a sibling recording
    gets in (:func:`same_mb_recording`).  *recordings* looks that recording up
    (``recording/<id>?inc=isrcs``; None when it can't).  Two things refute it:

    - MusicBrainz lists *isrc* on the recording too: one recording, two ISRCs;
    - the recording is a surround mix and the file has two channels, which the
      conversion keeps from its source: the file isn't that mix.  Lorde's
      *Virgin* came from a CD and every file took the Dolby Atmos mix's ISRC.

    Nothing else does.  A clean and an explicit recording share their title,
    length and AcoustID track, so nothing here tells which the file is
    (J. Cole's *Might Delete Later*, whose files hold ISRCs of both)."""
    mbid = item.get("mb_trackid")
    recording = recordings(mbid) if mbid else None
    if not recording:
        return False
    if isrc in (recording.get("isrcs") or ()):
        return True
    channels = item.get("channels") or 0
    return bool(SURROUND.search(recording.get("disambiguation") or "")) and 0 < channels <= 2


OTHER_TITLE, SEVERAL_ITEMS = "number, other title", "number, several items"
OTHER_VERSION, OTHER_ISRC = "number, other version", "number, other isrc"
NEAR_ISRC = "number, near-miss isrc"
NO_ITEM, HELD_ELSEWHERE = "no item", "number, held by another item"
SETTLED = frozenset({NO_ITEM, OTHER_TITLE, OTHER_VERSION, OTHER_ISRC})
"""The reasons an imported album's entry stays empty for good (homelab#2703):
the release holds no track there, or another song, version or recording, and
neither a re-grab nor a later remaster fills it.  The scan doesn't count such an
entry as empty (:func:`music_scan.backfill.settled_entries`).  A near-miss ISRC,
several items with its title, or an ambiguous ISRC is not settled: a recording
or a fingerprint still says which."""


def number_match(track: PlaylistTrack, items, recordings) -> tuple[object | None, dict | None]:
    """The number rung (#278, homelab#2664): ``(item, None)`` for the one of
    *items* (a release's) at *track*'s disc and track with its title, edition
    notes dropped, or ``(None, why)`` when one is there and it doesn't link, or
    ``(None, None)`` when none is.

    The position and the title together are the link, so neither links alone:
    a renumbered track finds another title at its slot and fails.  The file's
    ``tracktotal`` isn't asked, being often 0 on a Usenet release.  An item with
    disc 0 counts as disc 1 (:func:`disc_track`), so on a release of several
    discs the items of each disc meet at one slot: the title picks one, one
    title twice links neither, and an entry on a later disc finds no item.

    When no item at the slot has the title, one whose title is the entry's
    spelt apart (:func:`close_title`), or carries the release's artist and its
    track number in front (:func:`release_prefix_dropped`), is read as having
    it (homelab#2703): the slot already narrowed it to one track, so a release
    tag's spelling doesn't leave the entry empty.

    A version only one side names (:func:`version_clash`) doesn't link, nor do
    ISRCs that disagree, unless :func:`isrc_guess_refuted`."""
    where = {"disc": track.disc, "track": track.track}
    at = [i for i in items if disc_track(i) == (track.disc, track.track)]
    if not at:
        return None, None
    named = [i for i in at if same_base_title(track.name, i.title or "")]
    if not named:
        named = [i for i in at if any(same_base_title(track.name, t) or close_title(track.name, t)
                                      for t in dict.fromkeys((i.title or "", release_prefix_dropped(i))))]
    if not named:
        return None, {"why": OTHER_TITLE, "item_id": at[0].id, "item_title": at[0].title, **where}
    if len(named) > 1:
        return None, {"why": SEVERAL_ITEMS, "item_ids": sorted(i.id for i in named), **where}
    item = named[0]
    album = item.get("album") or ""
    if versions := version_clash(track.name, item.title or "", "", item.get("trackdisambig") or "", album, album):
        return None, {"why": OTHER_VERSION, "item_id": item.id, "item_title": item.title, "versions": versions,
                      **where}
    have = item_isrcs(item)
    if track.isrc and have and track.isrc not in have and not isrc_guess_refuted(track.isrc, item, recordings):
        # A near miss (homelab#2732) doesn't link either: it is only no evidence of another recording.
        near = any(isrc_near_miss(track.isrc, code) for code in have)
        return None, {"why": NEAR_ISRC if near else OTHER_ISRC, "item_id": item.id, "item_isrc": item.get("isrc"),
                      "isrc": track.isrc, **where}
    return item, None


def skip_note(skip: dict) -> str:
    """Why an entry was left without an ID, for a log line (*skip*: as :func:`number_match` gives it)."""
    slot = f"{skip.get('disc')}-{skip.get('track')}"
    return {
        OTHER_TITLE: f"is at {slot}, but the item there is {skip.get('item_title')!r}",
        SEVERAL_ITEMS: f"items {skip.get('item_ids')} at {slot} all have its title",
        OTHER_VERSION: f"item {skip.get('item_id')} at {slot} is another version ({skip.get('versions')})",
        OTHER_ISRC: f"item {skip.get('item_id')} at {slot} holds ISRC {skip.get('item_isrc')}, "
                    f"the entry {skip.get('isrc')}, and nothing says they are one recording",
        NEAR_ISRC: f"item {skip.get('item_id')} at {slot} holds ISRC {skip.get('item_isrc')}, the entry "
                   f"{skip.get('isrc')}, one look-alike character or swap apart: a recording or fingerprint "
                   "settles it, not the ISRC",
        HELD_ELSEWHERE: f"item {skip.get('held_by')} already holds it, so {skip.get('item_id')} at {slot} doesn't",
    }.get(skip.get("why"), "no item by ISRC or at its disc/track")


SAME_SONG_RATIO = 0.8
"""How alike two titles' letters must be (difflib's ratio) to name one song.
``Intro``/``Outro`` (0.6) and ``Amy``/``Ama`` (0.67) are two songs; a dropped
space or a changed word in a long title stays well above it (homelab#2544)."""


def other_version(title: str, recording_title: str, disambiguation: str) -> bool:
    """True when *title* names a version (:data:`music_scan.titles.VERSIONS`:
    5.1, live, demo, alternate, mono, take, outtake) more often than the
    recording's title and disambiguation together do: ``Oh! Sweet Nuthin' (5.1
    mix)`` against the stereo recording, never ``Song (Live)`` against a
    recording whose disambiguation reads "live, 1975-…"."""
    from music_scan.titles import counts  # noqa: PLC0415

    ours, theirs, notes = counts(title), counts(recording_title), counts(disambiguation)
    return any(n > theirs[word] + notes[word] for word, n in ours.items())


def version_clash(a_title: str, b_title: str, a_notes: str = "", b_notes: str = "", a_album: str = "",
                  b_album: str = "") -> list[str]:
    """The versions (:data:`music_scan.titles.VERSIONS`) only one of two
    tracks names (homelab#2609), in that order: a release file's *Reason To
    Believe (Nebraska Live)* against the studio recording *Reason to Believe*,
    or its bare *My Father's House* against a recording whose disambiguation
    reads "live, 2025-04-22: …".  Each side is a title, its notes (an item's
    ``trackdisambig``, a recording's disambiguation), which name versions as
    the title does, and an album name, which only covers one: a live album's
    tracks are often titled bare.  The rule is
    :func:`music_scan.titles.differing`'s, applied both ways.

    Two such tracks are two recordings whatever ID they share: beets names a
    singleton's recording by title, artist and length, so a sibling's ID (and
    the ISRCs it brings) is a guess that the version word refutes."""
    from music_scan.titles import VERSIONS, differing  # noqa: PLC0415

    words = {*differing(a_title, a_notes, b_title, f"{b_notes} {b_album}"),
             *differing(b_title, b_notes, a_title, f"{a_notes} {a_album}")}
    return [w for w in VERSIONS if w in words]


LENGTH_SLACK = 2.0
"""Seconds: two copies of one recording are at most this far apart in length.
An AcoustID match (:func:`music_scan.dupes.audio_match`) and a shared
MusicBrainz recording ID (:func:`same_mb_recording`) count only within it."""


def lengths_agree(a, b) -> bool:
    """True when lengths *a* and *b* (seconds) are within :data:`LENGTH_SLACK`,
    or either is unknown (nothing to veto with)."""
    try:
        a, b = float(a or 0), float(b or 0)
    except (TypeError, ValueError):
        return True
    return not (a and b) or abs(a - b) <= LENGTH_SLACK


def same_mb_recording(a_mbid: str | None, a_length, b_mbid: str | None, b_length) -> bool:
    """True when two items' ``mb_trackid`` agree and so do their lengths (homelab#2540).

    beets imports every file as a singleton and names its recording from title,
    artist and length, so an ``mb_trackid`` is a best guess: a sibling recording
    (the 5.1 mix of a stereo track, a live take of a studio one) passes the
    threshold.  The sibling's length gives it away; a recording's copies agree
    within :data:`LENGTH_SLACK`."""
    return bool(a_mbid) and a_mbid == b_mbid and lengths_agree(a_length, b_length)


def recording_ids(spotify_ids=(), isrcs=(), mb_trackid: str | None = None) -> frozenset[str]:
    """The identity keys of one recording (#287): ``spotify:<track ID>``,
    ``isrc:<code>`` and ``mb:<MusicBrainz recording ID>``.  Two recordings are
    one track only when a key agrees; titles never count (homelab#1889)."""
    keys = {f"spotify:{s.strip()}" for s in spotify_ids if s and s.strip()}
    keys |= {f"isrc:{code}" for code in map(isrc_code, isrcs) if code}
    if mb_trackid and mb_trackid.strip():
        keys.add(f"mb:{mb_trackid.strip().lower()}")
    return frozenset(keys)


def item_recording_ids(item) -> frozenset[str]:
    """:func:`recording_ids` of a beets item."""
    return recording_ids(item_spotify_ids(item), item_isrcs(item), item.get("mb_trackid"))


class MergeKeeper(NamedTuple):
    """An item whose :data:`MERGED_FILES` name a replaced file, as
    :class:`Recordings` weighs the name (homelab#2539)."""

    id: int
    title: str
    artist: str


def merge_agrees(file_title: str, file_artist: str, keeper_title: str, keeper_artist: str) -> bool:
    """True when a merged file's tags plausibly name its keeper's recording
    (homelab#2539): the same title once edition notes are dropped
    (:func:`same_base_title`), and artists that share a word when both are
    known.  An untitled file never agrees: nothing says the merge was right.
    Only a check on the merge's decision, never identity by itself."""
    if not same_base_title(file_title or "", keeper_title or ""):
        return False
    a, b = artist_words(file_artist), artist_words(keeper_artist)
    return not (a and b) or not a.isdisjoint(b)


def artist_words(name: str | None) -> frozenset[str]:
    """The words of an artist credit that name someone, folded like release
    names: ``The Who`` is ``who``, and ``The The`` is nothing (homelab#2649)."""
    return frozenset(release_words(name or "")) - _CREDIT_WORDS


NO_ARTIST = frozenset({"various artists", "various", "va", "v a", "unknown", "unknown artist", "no artist",
                       "anonymous", "traditional"})
"""Credits that name nobody, as :func:`~music_fetch.usenet.words` spells them:
beets' ``VA_ARTISTS`` and MusicBrainz's special-purpose artists."""


class Credit(NamedTuple):
    """Who a track or an album credits, every spelling of it (homelab#2649)."""

    names: tuple[str, ...] = ()
    ids: frozenset[str] = frozenset()

    def __or__(self, other: "Credit") -> "Credit":
        return Credit((*self.names, *other.names), self.ids | other.ids)


def artist_credit(source, album: bool = False) -> Credit:
    """The :class:`Credit` of *source*, a beets item or a match's info (which
    spells its IDs ``artist_id`` and ``artists_ids``); with *album*, its album
    artist's."""
    a = "album" if album else ""
    names = (source.get(f"{a}artist"), source.get(f"{a}artist_credit"),
             *(source.get(f"{a}artists") or ()), *(source.get(f"{a}artists_credit") or ()))
    ids = (source.get(f"mb_{a}artistid"), *(source.get(f"mb_{a}artistids") or ()),
           source.get(f"{a}artist_id"), *(source.get(f"{a}artists_ids") or ()))
    return Credit(tuple(dict.fromkeys(n for n in names if n)), frozenset(i for i in ids if i))


def compilation(item) -> bool:
    """True when *item*'s own tags call its album a compilation: the flag, a
    Various Artists album artist, or a MusicBrainz album type."""
    return (bool(item.get("comp")) or " ".join(release_words(item.get("albumartist") or "")) in NO_ARTIST
            or "compilation" in f"{item.get('albumtype')} {item.get('albumtypes')}".lower())


def _names_someone(name: str) -> bool:
    """True when words can speak for the credit *name*: another script can't
    (:func:`~music_fetch.usenet.latin`), nor a name of only joining words, nor
    Various Artists."""
    return latin(name) and bool(artist_words(name)) and " ".join(release_words(name)) not in NO_ARTIST


def comparable_artists(a: Credit, b: Credit) -> bool:
    """True when words can tell whether *a* and *b* are one artist: both name
    someone, in every spelling.  Otherwise nothing says they differ."""
    return bool(a.names and b.names) and all(map(_names_someone, (*a.names, *b.names)))


def _alike(a: str, b: str) -> bool:
    """True when credits *a* and *b* can be one artist: a word in common
    (``Bruce Springsteen & The E Street Band``, ``Springsteen, Bruce``), one
    inside the other with the spaces gone (``AC/DC``, ``ACDC``), or a word
    spelled two ways (``Rachmaninoff``, ``Rachmaninov``: :data:`SAME_SONG_RATIO`)."""
    x, y = artist_words(a), artist_words(b)
    jx, jy = "".join(release_words(a)), "".join(release_words(b))
    return (not x.isdisjoint(y) or jx in jy or jy in jx
            or any(difflib.SequenceMatcher(None, p, q).ratio() >= SAME_SONG_RATIO for p in x for q in y))


def different_artist(a: Credit, b: Credit) -> bool:
    """True when credits *a* and *b* share nothing (homelab#2649): no
    MusicBrainz artist, and no name of one alike any name of the other.  What
    the words can't read (:func:`comparable_artists`) never differs: a wrong
    "different" drops a good recording, a wrong "same" leaves things as they
    were.  The one comparison the import and ``music-audit-artists`` both use."""
    if not a.ids.isdisjoint(b.ids) or not comparable_artists(a, b):
        return False
    return not any(_alike(x, y) for x in a.names for y in b.names)


class Recordings:
    """The recordings some items hold, by :func:`recording_ids` (#287).

    The one place that says whether "the library holds this recording": a
    copy leaves the library (:func:`music_scan.release.retire`) or is deleted
    from ``quarantine/replaced/`` (``music-album-audit-releases --replaced``,
    the automatic purge) only when it does.

    It also knows the files merges moved to ``quarantine/replaced/`` onto these
    items (:data:`MERGED_FILES`): the merge decided the keeper holds their
    recording, whatever their own identity tags say (#303).  A name is not an
    ID, though, and a wrong merge leaves its loser's name behind
    (homelab#2539), so a merged file counts only while its title and artist
    agree with a keeper's (:func:`merge_agrees`).

    A Spotify ID or ISRC holds a recording outright.  A MusicBrainz recording ID
    (``mb:``) holds it only from an item whose length agrees
    (:func:`same_mb_recording`, homelab#2540): beets' recording is a best guess
    per file, and a sibling recording at another length is not a copy."""

    def __init__(self, items=()) -> None:
        self.ids: set[str] = set()
        self.mb_lengths: dict[str, list] = {}
        self.merged: dict[str, list[MergeKeeper]] = {}
        for item in items:
            for key in item_recording_ids(item):
                if key.startswith("mb:"):
                    self.mb_lengths.setdefault(key, []).append(item.get("length"))
                else:
                    self.ids.add(key)
            names = merged_files(item)
            if names:
                keeper = MergeKeeper(item.id, item.get("title") or "",
                                     item.get("artist") or item.get("albumartist") or "")
                for name in names:
                    self.merged.setdefault(name, []).append(keeper)

    def holds(self, ids: frozenset[str], length=None) -> bool:
        """True when a key of *ids* (one recording's :func:`recording_ids`) is
        held: a Spotify ID or ISRC by any item, a MusicBrainz recording ID by an
        item whose length agrees with *length* (unknown agrees)."""
        if not self.ids.isdisjoint(ids):
            return True
        return any(lengths_agree(length, held) for key in ids if key.startswith("mb:")
                   for held in self.mb_lengths.get(key, ()))

    def holds_merged(self, name: str, title: str, artist: str) -> bool:
        """True when a merge moved the replaced file *name* onto one of these
        items and the file's *title* and *artist* (its tags) agree with that
        keeper's (:func:`merge_agrees`, homelab#2539)."""
        return any(merge_agrees(title, artist, k.title, k.artist) for k in self.merged.get(name, ()))

    def merge_keepers(self, name: str) -> list[MergeKeeper]:
        """The items whose :data:`MERGED_FILES` name the replaced file *name*."""
        return self.merged.get(name, [])

    def holds_item(self, item) -> bool:
        return self.holds(item_recording_ids(item), item.get("length"))
