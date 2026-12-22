"""One cycle of the two-way playlist sync (homelab#2361): it reports, cuts over,
and keeps a bound playlist in step with its store.

The ``music-playlist-sync`` flow runs a cycle every 5 minutes while
``PLAYLIST_SYNC`` is ``dry-run`` or ``navidrome`` (``off``, the default, runs
none).  A cycle reads, for each covered playlist, its store, its snapshot and
its Navidrome playlist, and hands them to the merge core
(:func:`playlist_sync.plan`).  It writes nothing to Spotify or the store, and
reports what the first ``on`` cycle would do.  Under ``navidrome`` it also cuts
one ``twoway`` playlist over to a Navidrome playlist of the sync's own
(:mod:`music_scan.playlist_cutover`) and applies the Navidrome writes of every
bound playlist ("Mixed mode" below); under ``dry-run`` it logs that it would
cut over, and a bound playlist is compared and reported only.

**Covered** is every playlist in ``playlists.conf`` that could become two-way:
none of ``oneway``, ``nosync`` or ``album`` (``later`` is not in it), narrowed
to ``PLAYLIST_SYNC_PLAYLISTS`` (comma-separated) when that is set.  ``twoway``
doesn't gate it: adding ``twoway`` is what triggers the cutover.

**The inputs.**  Each store entry's item is the one its slot in
:func:`scan.store_view` resolves to (Spotify ID, then ISRC, never title
words), so the cycle can't resolve an entry differently from the ``.m3u``; a
local entry's is its own item while that is in the library.  A Spotify entry
with no track ID (entry key ``url:``) is not playable (rule 3).  The Navidrome
playlist is the one imported from the playlist's ``.m3u`` (matched by file
path, never by name; of two imported from one file, the first with sync on,
with a warning), read through the native API; a bound playlist's (below) is
the one its binding names, by ID.  A track's song is its row's
``mediaFileId``, never its ``id`` (the row's position), and its item the beets
item at its path, Navidrome's music folder swapped for the pipeline's.
Paths are compared the way Navidrome matches a ``.m3u`` line to its files
(:func:`fold`: NFC, ASCII letters lowercased; homelab#2742), since an import
links either of two files whose paths differ only in case.  Of several items
on one folded path, the track is the one the store's view holds, else the
snapshot's; when neither decides, it is *ambiguous* and maps to no item, so it
never reads as a local add.

**Skips.**  A cycle is skipped (``busy``) when the ``pipeline`` slot is taken
(a fetch or a scan: the probe is the flow's), and (``scanning``) while
Navidrome scans.  Both are checked again at the end, and a cycle that a run or
a scan started during is discarded.  The cycle probes the slot and doesn't
hold it: a scan that found it held would skip, and its inbox wait for the
next trigger.  A covered playlist is left out of one cycle, and reported as
skipped with its reason, when it has no imported Navidrome playlist, its
Navidrome playlist has sync off, its ``.m3u`` is newer than the Navidrome
playlist's ``updatedAt`` (written and not re-imported yet: Navidrome stamps
``updatedAt`` at every import, so until it has, the tracks are the last
``.m3u``'s and a track downloaded since would read as an add), or reading or
writing it failed.  A missing store is the ``no_store`` would-trip (the merge core's).

**Bindings** (``playlist_sync``, migration 26; phase 4).  A playlist the
cutover has bound is read by its binding's ``navidrome_id``, never by path, so
none of the import's skips apply to it (its playlist has no ``.m3u`` and sync
off).  When that playlist is gone from Navidrome it is skipped
(``bound_playlist_missing``) and logged at ERROR every cycle: the cycle never
re-creates it.  One whose cutover is still running is skipped (``cutting``):
the cutover finishes it.  The cutover (``navidrome`` only) binds a playlist; a
cutover that is refused (``twoway_refused``) leaves it unbound and compared no
further that cycle.

**Mixed mode** (``navidrome``, bound playlists; :func:`apply`).  Regen writes
no ``.m3u`` for a bound playlist, so the cycle does its work on the Navidrome
playlist itself: it removes the tracks whose item left the store's view (and a
second copy of an item) and appends the items that joined it, the plan's
``navidrome_removes`` and ``navidrome_adds``.  An edit made in Navidrome is
never undone and never written anywhere: it stays pending, cycle after cycle,
until Spotify writes are on (the core's mixed snapshot).  Order is not synced:
an added track goes to the end.

- A removal names a row's position, which is good only until the playlist
  changes.  So the playlist is read again right before the writes, and when its
  songs differ from the read the plan was made from, nothing is written and the
  playlist sits the cycle out (``changed``).
- An item is added as the song Navidrome holds at its path
  (:func:`navidrome.song_for`).  Until Navidrome has scanned a new download
  there is none, and the add stays pending.
- A plan that would remove more than :data:`playlist_sync.MAX_WRITES` tracks
  writes nothing: the would-trip ``navidrome_writes``, reported every cycle and
  never latched.
- The snapshot advances only with the writes: after them it is the plan's, with
  the songs of the items added and without the items still waiting for one.
  When they fail (``failed``), are refused or are skipped it stays as it was.

**Snapshots** (``playlist_sync``, migration 24).  The first cycle that reads
a playlist takes its snapshot; a dry run never advances one, so pending is
what the first ``on`` cycle would do.  The snapshot of a playlist that left
the coverage by ``playlists.conf`` (removed, or flagged ``oneway``, ``nosync``
or ``album``) is dropped, so one that comes back is taken afresh rather than
diffed against a stale one; a bound playlist's binding stays, and only its
snapshot goes.  Narrowing by ``PLAYLIST_SYNC_PLAYLISTS`` drops
nothing.  Snapshots are written only once the cycle has passed its end checks.

**Report.**  Per compared playlist a ``[SYNC-DRY]`` line with
:meth:`Plan.pending`'s counts and the would-trips, at INFO when a local
delete, local add, promotion or would-trip is pending (the kinds the phase-2
done-when needs at zero), else DEBUG, then the items of each local delete
and add.  One ``[SYNC]`` line per cycle.  On the Pushgateway, job
``music_playlist_sync`` (every cycle): ``music_playlist_sync_outcome{outcome}``
(1 for this cycle's outcome, 0 for the others) and
``music_playlist_sync_last_cycle_timestamp_seconds``; job
``music_playlist_sync_ok`` (an ``ok`` cycle only, so a skip leaves the last
plan's numbers in place): ``music_playlist_sync_last_ok_timestamp_seconds``,
``music_playlist_sync_duration_seconds`` (wall time),
``music_playlist_sync_pending{playlist,kind}`` (compared playlists only;
:meth:`Plan.pending`'s kinds plus ``ambiguous``, the tracks :func:`pick`
couldn't decide),
``music_playlist_sync_would_trip{playlist,rule}`` and
``music_playlist_sync_skipped{playlist,reason}``.  A skipped playlist has no
pending series that cycle, so it never reads as zero pending.  Under
``navidrome`` also ``music_playlist_sync_applied{playlist,kind}`` (a bound
playlist's ``navidrome_add`` and ``navidrome_remove``: what this cycle wrote)
and, in every mode, ``music_playlist_sync_cutover_stuck{playlist}`` per
binding: 1 for a cutover begun more than :data:`STUCK_SECONDS` ago and not done.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from music_fetch import config, state, store
from music_scan import metrics, navidrome, playlist_shadow, playlist_sync, playlists, scan
from music_scan.identity import ItemIndex, item_isrcs, item_spotify_ids
from music_scan.library import MusicLibrary
from music_scan.pathfold import fold
from music_scan.playlist_sync import Entry, Held, Plan, Track

logger = logging.getLogger(__name__)

MODE_ENV = "PLAYLIST_SYNC"
PLAYLISTS_ENV = "PLAYLIST_SYNC_PLAYLISTS"
OFF, DRY_RUN, NAVIDROME = "off", "dry-run", "navidrome"
MODES = (OFF, DRY_RUN, NAVIDROME)

# Cycle outcomes.
OK, BUSY, SCANNING, ERROR = "ok", "busy", "scanning", "error"
OUTCOMES = (OK, BUSY, SCANNING, ERROR)
# Why a covered playlist was left out of a cycle.
NO_NAVIDROME, SYNC_OFF, M3U_NEWER, FAILED = "no_navidrome_playlist", "navidrome_sync_off", "m3u_newer", "failed"
BOUND_MISSING, CUTTING = "bound_playlist_missing", "cutting"
REFUSED = "twoway_refused"
# A bound playlist's songs moved between the cycle's read and its writes.
CHANGED = "changed"
# Breaker rules, for the would-trip series.
RULES = (playlist_sync.NO_STORE, playlist_sync.EMPTY, playlist_sync.WRITES, playlist_sync.DELETES,
         playlist_sync.NAVIDROME_WRITES)
# The kinds of write a mixed-mode cycle applies.
APPLIED = ("navidrome_add", "navidrome_remove")
# How long a cutover may stay ``cutting`` before it counts as stuck.
STUCK_SECONDS = 3600
# The pending kinds the phase-2 done-when needs at zero; the others are reported only.
FAILING = ("local_delete", "local_add", "promotion")

# How far a .m3u's mtime may run ahead of Navidrome's updatedAt before the
# playlist is skipped: the two pods' clocks.  An import stamps updatedAt after
# it has read the file, so a re-imported playlist is never newer by more.
M3U_SLACK_SECONDS = 5
# Items listed per kind in the detail lines.
LISTED = 10

JOB, OK_JOB = "music_playlist_sync", "music_playlist_sync_ok"


def mode() -> str:
    """``PLAYLIST_SYNC``: ``off`` (the default), ``dry-run`` or ``navidrome``.
    Raises ValueError on anything else: ``on`` comes with the Spotify writes."""
    value = (os.environ.get(MODE_ENV) or OFF).strip().lower()
    if value not in MODES:
        raise ValueError(f"{MODE_ENV}={value!r} is not one of {', '.join(MODES)}")
    return value


@dataclasses.dataclass
class Result:
    """One covered playlist's part of a cycle: its *plan*, or why it was *skipped*;
    *view* the store's view (what the ``.m3u`` holds), *tracks* Navidrome's count.
    For a bound playlist under ``navidrome`` (*mixed*): *read* the tracks the plan
    was made from, *held* the snapshot it was diffed against, and *applied* what
    the cycle wrote, by kind."""

    name: str
    plan: Plan | None = None
    skipped: str | None = None
    view: int = 0
    tracks: int = 0
    ambiguous: int = 0
    owner: str = ""
    mixed: bool = False
    read: Sequence[Track] = ()
    held: Sequence[Held] | None = None
    applied: dict[str, int] | None = None


@dataclasses.dataclass(frozen=True)
class Nav:
    """Where the cycle reads Navidrome: its URL, the native API's headers, the
    logged-in user, and its views of ``playlists/`` and the music folder."""

    url: str
    headers: Mapping[str, str]
    user: str
    playlists_dir: PurePosixPath
    music_dir: PurePosixPath


@dataclasses.dataclass
class Cycle:
    results: list[Result]
    # Snapshots of playlists that left the coverage, with why.
    orphans: dict[str, str]
    # The playlists with a binding (cutting or bound).
    bound: frozenset[str] = frozenset()
    user: str = ""
    labels: Mapping[int, str] = dataclasses.field(default_factory=dict)
    # The covered twoway playlists not bound yet, those whose cutover is running
    # first, then playlists.conf order: the cutover's candidates.
    twoway: list[str] = dataclasses.field(default_factory=list)
    bindings: Mapping[str, state.Binding] = dataclasses.field(default_factory=dict)
    # Each covered playlist's Spotify URL.
    urls: Mapping[str, str] = dataclasses.field(default_factory=dict)
    nav: Nav | None = None
    mode: str = DRY_RUN
    # Each library item's file.
    paths: Mapping[int, Path] = dataclasses.field(default_factory=dict)


def coverage(conf: Sequence[config.PlaylistConfig], only: Collection[str] = ()) -> tuple[list[str], dict[str, str]]:
    """The covered playlists in ``playlists.conf`` order (narrowed to *only*
    when given), and the excluded ones with why."""
    covered, excluded = [], {}
    for pl in conf:
        flags = [f for f in ("oneway", "nosync", "album") if getattr(pl, f)]
        if flags:
            excluded[pl.name] = f"flagged {', '.join(flags)}"
        elif not only or pl.name in only:
            covered.append(pl.name)
    return covered, excluded


def _only() -> set[str]:
    return {n.strip() for n in (os.environ.get(PLAYLISTS_ENV) or "").split(",") if n.strip()}


_RFC3339 = re.compile(r"(.+?)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)")


def parse_time(value: str) -> datetime:
    """A Navidrome RFC 3339 time (nanoseconds, ``Z``) as an aware datetime."""
    m = _RFC3339.fullmatch(value or "")
    if not m:
        raise ValueError(f"not an RFC 3339 time: {value!r}")
    base, frac, zone = m.groups()
    return datetime.fromisoformat(base + (f".{frac[:6]}" if frac else "") + ("+00:00" if zone == "Z" else zone))


def m3u_newer(name: str, pls: Mapping) -> bool:
    """Whether playlist *name*'s ``.m3u`` was written after Navidrome last
    imported it (*pls*'s ``updatedAt``), allowing :data:`M3U_SLACK_SECONDS`.
    False without a ``.m3u``.  Raises ValueError when ``updatedAt`` can't be read."""
    try:
        mtime = (scan.PLAYLISTS / f"{name}.m3u").stat().st_mtime
    except FileNotFoundError:
        return False
    return mtime > parse_time(pls.get("updatedAt") or "").timestamp() + M3U_SLACK_SECONDS


def entries_of(name: str, playlist: store.Store, library: ItemIndex, by_album, stamps,
               items: Collection[int]) -> list[Entry]:
    """*playlist*'s entries for the merge core, in store order, each with the
    item its :func:`scan.store_view` slot resolves to (a local entry: its own
    item while it is in *items*).  Raises RuntimeError when the slots don't
    line up with the store's songs (an album playlist's are per album)."""
    view = scan.store_view(name, library, by_album, stamps, playlist=playlist)
    if view is None:
        raise RuntimeError(f"{name}: its store view failed")
    slots = view[1]
    if len(slots) != len(playlist.songs):
        raise RuntimeError(f"{name}: {len(slots)} slots for {len(playlist.songs)} store songs")
    it = iter(slots)
    out: list[Entry] = []
    for entry in playlist.entries:
        key = store.entry_key(entry)
        if entry.get("song"):
            slot = next(it)
            out.append(Entry(key, None if slot.item is None else slot.item.id, playable=not key.startswith("url:")))
        elif local := entry.get(store.LOCAL):
            item = local.get("id")
            out.append(Entry(key, item if item in items else None, local=True))
    return out


def by_fold(items) -> dict[str, list]:
    """The library *items* by :func:`fold` of their path."""
    out: dict[str, list] = {}
    for item in items:
        out.setdefault(fold(scan._item_path(item)), []).append(item)
    return out


AMBIGUOUS = object()


def pick(candidates: Sequence, exact, prefer: Sequence[Collection[int]]):
    """The item a track on one folded path stands for: the only candidate;
    else, by the first of *prefer* (the view's items, then the snapshot's) that
    holds any, the *exact*-path candidate if it is among them, else the one
    candidate it holds.  :data:`AMBIGUOUS` when none decides; None without a
    candidate."""
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    for group in prefer:
        hits = [c for c in candidates if c.id in group]
        if exact is not None and exact in hits:
            return exact
        if len(hits) == 1:
            return hits[0]
        if hits:
            break
    return AMBIGUOUS


def to_track(row: Mapping, nd_music: PurePosixPath, folded: Mapping[str, list],
             prefer: Sequence[Collection[int]] = ()) -> tuple[Track, bool]:
    """A Navidrome playlist track row for the merge core, and whether its
    path was ambiguous: its song is the row's ``mediaFileId`` (KeyError
    without one: the contract broke), its item the one :func:`pick` takes of
    the items on its folded path."""
    path = playlist_shadow.pipeline_path(row, nd_music, scan.LIBRARY.parent)
    candidates = folded.get(fold(path), []) if path is not None else []
    exact = next((c for c in candidates if scan._item_path(c) == path), None)
    item = pick(candidates, exact, prefer)
    ambiguous = item is AMBIGUOUS
    if ambiguous:
        item = None
    return Track(row["mediaFileId"], None if item is None else item.id, bool(row.get("missing")),
                 promotable=item is not None and bool(item_spotify_ids(item) or item_isrcs(item))), ambiguous


@dataclasses.dataclass(frozen=True)
class Lib:
    """The library as the cycle reads it, all in memory."""

    index: ItemIndex
    by_album: Mapping
    stamps: Mapping
    folded: Mapping[str, list]
    items: frozenset[int]
    labels: Mapping[int, str]
    paths: Mapping[int, Path]


@contextlib.contextmanager
def library() -> Iterator[Lib]:
    """Read the beets library once for the cycle (or a cutover's retake)."""
    with MusicLibrary(scan.LIBRARY_DB) as lib:
        all_items = lib.all_items()
        yield Lib(ItemIndex(all_items), playlists.by_album_id(all_items),
                  playlists.record_stamps(scan._album_records()), by_fold(all_items),
                  frozenset(item.id for item in all_items), {item.id: _label(item) for item in all_items},
                  {item.id: scan._item_path(item) for item in all_items})


def retake(name: str, rows: Sequence[Mapping], lib: Lib, nd_music: PurePosixPath) -> list[Held]:
    """A fresh snapshot of playlist *name* from its Navidrome playlist's track *rows*
    (:func:`playlist_sync.take` against its store's view).  Raises RuntimeError
    without a store."""
    playlist = store.load(name)
    if playlist is None:
        raise RuntimeError(f"{name}: no store to take its snapshot against")
    view = playlist_sync.view_of(entries_of(name, playlist, lib.index, lib.by_album, lib.stamps, lib.items))
    return playlist_sync.take(view, [to_track(r, nd_music, lib.folded, (set(view),))[0] for r in rows])


def halted(plan: Plan) -> bool:
    """Whether *plan* stopped at a trip that leaves nothing else filled in (rules 5 and 6)."""
    return any(t in (playlist_sync.NO_STORE, playlist_sync.EMPTY) for t in plan.trips)


def _label(item) -> str:
    return f"{item.artist or ''} — {item.title or ''}"


def read(sync_mode: str = DRY_RUN) -> Cycle:
    """Read and plan every covered playlist.  Writes nothing.  Raises when
    Navidrome, ``playlists.conf``, the database or the library can't be read;
    a playlist that fails alone is skipped (:data:`FAILED`)."""
    nd = navidrome._config()
    if nd is None:
        raise RuntimeError("NAVIDROME_URL is unset: there is no Navidrome playlist to compare")
    url, user, password = nd
    nd_dir = PurePosixPath(os.environ.get("NAVIDROME_PLAYLISTS_DIR") or navidrome.DEFAULT_PLAYLISTS_DIR)
    nd_music = PurePosixPath(os.environ.get("NAVIDROME_MUSIC_DIR") or navidrome.DEFAULT_MUSIC_DIR)
    conf = config.load_playlists()
    covered, excluded = coverage(conf, _only())
    headers = navidrome._login(url, user, password)
    listing = navidrome.list_playlists(url, headers)
    by_id = {pls.get("id"): pls for pls in listing}
    found = playlist_shadow._nd_playlists(listing, nd_dir, tag="SYNC")
    with state.session() as conn:
        snapshots = state.load_snapshots(conn)
        bindings = state.load_bindings(conn)
    in_conf = {pl.name for pl in conf}
    orphans = {n: excluded.get(n, "not in playlists.conf") for n in snapshots if n not in in_conf or n in excluded}

    twoway = {pl.name for pl in conf if pl.twoway}
    candidates = [n for n in covered if n in twoway and n in bindings and bindings[n].state != state.BOUND]
    candidates += [n for n in covered if n in twoway and n not in bindings]

    results: list[Result] = []
    with library() as lib:
        folded, items = lib.folded, lib.items
        for name in covered:
            binding = bindings.get(name)
            if binding is not None and binding.state != state.BOUND:
                logger.info("[SYNC] %s: its cutover is running; skipped this cycle", name)
                results.append(Result(name, skipped=CUTTING))
                continue
            if binding is not None:
                pls = by_id.get(binding.navidrome_id)
                if pls is None:
                    logger.error("[SYNC] %s: its bound Navidrome playlist %s is gone; skipped, and never re-created",
                                 name, binding.navidrome_id)
                    results.append(Result(name, skipped=BOUND_MISSING))
                    continue
            else:
                pls = found.get(name)
                if pls is None:
                    results.append(Result(name, skipped=NO_NAVIDROME))
                    continue
                if not pls.get("sync"):
                    results.append(Result(name, skipped=SYNC_OFF))
                    continue
            try:
                playlist = store.load(name)
                entries = None if playlist is None else entries_of(name, playlist, lib.index, lib.by_album, lib.stamps,
                                                                   items)
                held = snapshots.get(name)
                prefer = (set(playlist_sync.view_of(entries or [])), {item for item, _ in held or ()})
                read_tracks = [to_track(r, nd_music, folded, prefer)
                               for r in navidrome.playlist_tracks(url, headers, pls["id"])]
                tracks = [t for t, _ in read_tracks]
                # After the read: a .m3u written meanwhile is newer than the listing's updatedAt too.
                # A bound playlist has no .m3u: regen writes none for it.
                if binding is None and m3u_newer(name, pls):
                    results.append(Result(name, skipped=M3U_NEWER))
                    continue
            except Exception:
                logger.error("[SYNC-DRY] %s: could not be read; skipped this cycle", name, exc_info=True)
                results.append(Result(name, skipped=FAILED))
                continue
            snapshot = None if held is None else [Held(item, song) for item, song in held]
            mixed = binding is not None and sync_mode == NAVIDROME
            results.append(Result(name, plan=playlist_sync.plan(entries, snapshot, tracks, items, mixed=mixed),
                                  view=len(playlist_sync.view_of(entries or [])), tracks=len(tracks),
                                  ambiguous=sum(a for _, a in read_tracks),
                                  owner=pls.get("ownerName") or "", mixed=mixed, read=tracks, held=snapshot))
    return Cycle(results, orphans, frozenset(bindings), user, lib.labels, candidates, bindings,
                 {pl.name: pl.url for pl in conf if pl.name in covered},
                 Nav(url, headers, user, nd_dir, nd_music), sync_mode, lib.paths)


def commit(cycle: Cycle) -> None:
    """Write what a dry-run cycle may: the snapshots it took, and the orphans' removal."""
    taken = [r for r in cycle.results if r.plan is not None and r.plan.taken]
    if not (taken or cycle.orphans):
        return
    with state.session() as conn:
        for r in taken:
            state.save_snapshot(conn, r.name, [(h.item, h.song) for h in r.plan.snapshot])
        if cycle.orphans:
            state.drop_snapshots(conn, cycle.orphans)


def _items(kind: str, name: str, items: Sequence[int | None], labels: Mapping[int, str],
           tag: str = "SYNC-DRY") -> None:
    for item in items[:LISTED]:
        logger.info("[%s]   %s %s: %s %s", tag, name, kind, item, labels.get(item, "(not in the library)"))
    if len(items) > LISTED:
        logger.info("[%s]   %s %s: … and %d more", tag, name, kind, len(items) - LISTED)


def apply(cycle: Cycle) -> None:
    """Apply the Navidrome writes of *cycle*'s bound playlists (the module's
    "Mixed mode"), and advance their snapshots.  Never raises: a playlist whose
    writes fail is skipped (:data:`FAILED`) and left to the next cycle."""
    nav = cycle.nav
    assert nav is not None
    headers = dict(nav.headers)
    for r in cycle.results:
        p = r.plan
        if not r.mixed or p is None or p.taken or halted(p):
            continue
        r.applied = dict.fromkeys(APPLIED, 0)
        if playlist_sync.NAVIDROME_WRITES in p.trips:
            logger.warning("[SYNC] %s: %d removals are pending, more than %d (%s): nothing is written to its "
                           "Navidrome playlist", r.name, len(p.remove_at), playlist_sync.MAX_WRITES,
                           playlist_sync.NAVIDROME_WRITES)
            continue
        playlist_id = cycle.bindings[r.name].navidrome_id
        added: dict[int, str] = {}
        try:
            if p.remove_at or p.navidrome_adds:
                rows = navidrome.playlist_tracks(nav.url, headers, playlist_id)
                if [row["mediaFileId"] for row in rows] != [t.song for t in r.read]:
                    logger.info("[SYNC] %s: its Navidrome playlist changed during the cycle; nothing is written to "
                                "it this cycle", r.name)
                    r.plan, r.skipped, r.applied = None, CHANGED, None
                    continue
                if p.remove_at:
                    navidrome.remove_tracks(nav.url, headers, playlist_id, [rows[at]["id"] for at in p.remove_at])
                    r.applied["navidrome_remove"] = len(p.remove_at)
                for item in p.navidrome_adds:
                    path = cycle.paths.get(item)
                    song = None if path is None else navidrome.song_for(nav.url, headers, path, nav.music_dir,
                                                                        scan.LIBRARY.parent)
                    if song is not None:
                        added[item] = song
                if added:
                    count = navidrome.add_tracks(nav.url, headers, playlist_id, list(added.values()))
                    if count != len(added):
                        raise RuntimeError(f"Navidrome added {count} of {len(added)} song(s)")
                    r.applied["navidrome_add"] = len(added)
            waiting = [i for i in p.navidrome_adds if i not in added]
            snapshot = [Held(h.item, added.get(h.item, h.song)) for h in p.snapshot if h.item not in waiting]
            if r.held is None or set(snapshot) != set(r.held):
                with state.session() as conn:
                    state.save_snapshot(conn, r.name, [(h.item, h.song) for h in snapshot])
        except Exception:
            logger.error("[SYNC] %s: writing its Navidrome playlist failed (removed %d, added %d); the next cycle "
                         "tries again", r.name, r.applied["navidrome_remove"], r.applied["navidrome_add"],
                         exc_info=True)
            r.plan, r.skipped, r.applied = None, FAILED, None
            continue
        if any(r.applied.values()):
            logger.info("[SYNC] %s: Navidrome playlist written: added %d, removed %d", r.name,
                        r.applied["navidrome_add"], r.applied["navidrome_remove"])
            _items("added", r.name, list(added), cycle.labels, tag="SYNC")
            _items("removed", r.name, [r.read[at].item for at in p.remove_at], cycle.labels, tag="SYNC")
        if waiting:
            logger.info("[SYNC] %s: %d item(s) wait for Navidrome to scan their file before they are added", r.name,
                        len(waiting))


def report(cycle: Cycle, elapsed: float) -> None:
    """Log the cycle's ``[SYNC-DRY]`` and ``[SYNC]`` lines."""
    for name, why in sorted(cycle.orphans.items()):
        logger.info("[SYNC] %s: snapshot dropped%s, the playlist left the sync (%s)", name,
                    ", binding kept" if name in cycle.bound else "", why)
    totals: Counter = Counter()
    taken = trips = 0
    for r in cycle.results:
        p = r.plan
        if p is None:
            continue
        if halted(p):
            trips += 1
            logger.warning("[SYNC-DRY] %s: would trip %s", r.name, ", ".join(p.trips))
            continue
        if p.taken:
            taken += 1
            logger.info("[SYNC-DRY] %s: snapshot taken: %d of the view's %d item(s), navidrome %d", r.name,
                        len(p.snapshot), r.view, r.tracks)
            if r.owner and r.owner != cycle.user:
                logger.warning("[SYNC-DRY] %s: the Navidrome playlist belongs to %s, not %s, whom the sync logs in as",
                               r.name, r.owner, cycle.user)
            continue
        pending = {**p.pending(), "ambiguous": r.ambiguous}
        totals.update(pending)
        trips += bool(p.trips)
        loud = bool(p.trips) or any(pending[k] for k in FAILING)
        logger.log(logging.INFO if loud else logging.DEBUG,
                   "[SYNC-DRY] %s: view %d, navidrome %d, %s%s", r.name, r.view, r.tracks,
                   ", ".join(f"{k.replace('_', ' ')} {n}" for k, n in pending.items()),
                   f"; would trip {', '.join(p.trips)}" if p.trips else "")
        _items("local delete", r.name, p.local_deletes, cycle.labels)
        _items("local add", r.name, [a.item for a in p.adds if not a.promote], cycle.labels)
        _items("promotion", r.name, [a.item for a in p.promotions], cycle.labels)
    if cycle.mode == DRY_RUN:
        for name in cycle.twoway:
            logger.info("[SYNC] %s: twoway, would cut over (under %s=%s)", name, MODE_ENV, NAVIDROME)
    skipped = [f"{r.name} ({r.skipped})" for r in cycle.results if r.skipped]
    compared = sum(1 for r in cycle.results if r.plan is not None)
    logger.info("[SYNC] %s cycle ok in %.1fs: %d covered, %d compared (%d snapshot(s) taken), %d skipped%s, "
                "%d would-trip(s); pending %s", cycle.mode, elapsed, len(cycle.results), compared, taken, len(skipped),
                f" ({', '.join(skipped)})" if skipped else "", trips,
                ", ".join(f"{k.replace('_', ' ')} {totals[k]}" for k in FAILING))


def _family(name: str, samples: Sequence[tuple[Mapping[str, str], int | float]]) -> list[str]:
    lines = [f"# TYPE {name} gauge"]
    for labels, value in samples:
        pairs = ",".join(f'{k}="{v}"' for k, v in labels.items())
        lines.append(f"{name}{{{pairs}}} {value}" if pairs else f"{name} {value}")
    return lines


def push_outcome(outcome: str) -> None:
    """Push job ``music_playlist_sync``: this cycle's outcome."""
    lines = _family("music_playlist_sync_outcome", [({"outcome": o}, int(o == outcome)) for o in OUTCOMES])
    lines += _family("music_playlist_sync_last_cycle_timestamp_seconds", [({}, int(time.time()))])
    metrics._push("\n".join(lines), JOB)


def push_plans(cycle: Cycle, elapsed: float) -> None:
    """Push job ``music_playlist_sync_ok``: an ``ok`` cycle's plans."""
    pending, trips, skipped, applied = [], [], [], []
    now = datetime.now(timezone.utc)
    stuck = [({"playlist": name}, int(b.state != state.BOUND and b.cut_at is not None
                                      and (now - b.cut_at).total_seconds() > STUCK_SECONDS))
             for name, b in sorted(cycle.bindings.items())]
    for r in cycle.results:
        if r.skipped:
            skipped.append(({"playlist": r.name, "reason": r.skipped}, 1))
            continue
        assert r.plan is not None
        if r.applied is not None:
            applied += [({"playlist": r.name, "kind": k}, n) for k, n in r.applied.items()]
        trips += [({"playlist": r.name, "rule": rule}, int(rule in r.plan.trips)) for rule in RULES]
        if not halted(r.plan):
            pending += [({"playlist": r.name, "kind": k}, n)
                        for k, n in {**r.plan.pending(), "ambiguous": r.ambiguous}.items()]
    lines = _family("music_playlist_sync_last_ok_timestamp_seconds", [({}, int(time.time()))])
    lines += _family("music_playlist_sync_duration_seconds", [({}, round(elapsed, 3))])
    for name, samples in (("music_playlist_sync_pending", pending), ("music_playlist_sync_would_trip", trips),
                          ("music_playlist_sync_skipped", skipped), ("music_playlist_sync_applied", applied),
                          ("music_playlist_sync_cutover_stuck", stuck)):
        if samples:
            lines += _family(name, samples)
    metrics._push("\n".join(lines), OK_JOB)


def run(free: Callable[[], bool], hold: Callable[[], contextlib.AbstractContextManager] | None = None) -> str:
    """Run one cycle; returns its outcome (``off`` when ``PLAYLIST_SYNC`` is).
    *free*: whether the ``pipeline`` slot is free, probed at the start and the
    end.  *hold*: holds the ``pipeline`` slot for a cutover, raising
    :class:`playlist_cutover.SlotBusy` when it stays taken; without it no
    playlist is cut over.  Never raises: a failure is the ``error`` outcome, logged."""
    start = time.monotonic()
    try:
        sync_mode = mode()
        if sync_mode == OFF:
            logger.debug("[SYNC] off (%s)", MODE_ENV)
            return OFF
        if not free():
            logger.info("[SYNC] skipped: the pipeline is busy (a fetch or a scan is running)")
            outcome = BUSY
        elif navidrome.scanning():
            logger.info("[SYNC] skipped: Navidrome is scanning")
            outcome = SCANNING
        else:
            cycle = read(sync_mode)
            if not any(r.plan for r in cycle.results) and any(r.skipped == FAILED for r in cycle.results):
                raise RuntimeError("no covered playlist could be read")
            if navidrome.scanning():
                logger.info("[SYNC] discarded: Navidrome started scanning during the cycle")
                outcome = SCANNING
            elif not free():
                logger.info("[SYNC] discarded: a fetch or a scan started during the cycle")
                outcome = BUSY
            else:
                if sync_mode == NAVIDROME and cycle.twoway:
                    if hold is None:
                        logger.warning("[SYNC] no pipeline slot to hold: no playlist is cut over")
                    else:
                        from music_scan import playlist_cutover  # noqa: PLC0415

                        playlist_cutover.attempt(cycle, hold)
                if sync_mode == NAVIDROME:
                    apply(cycle)
                commit(cycle)
                elapsed = time.monotonic() - start
                report(cycle, elapsed)
                push_plans(cycle, elapsed)
                outcome = OK
    except Exception:
        logger.error("[SYNC] cycle failed", exc_info=True)
        outcome = ERROR
    push_outcome(outcome)
    return outcome
