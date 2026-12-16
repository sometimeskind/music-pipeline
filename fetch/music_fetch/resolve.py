"""Spotify album → MusicBrainz release group, for the album store's key (homelab#2410).

The album store is keyed by release group (homelab#2478, decision 2).  A pass
over the records the store can't key yet (``release_group`` unset) takes the
first evidence that answers, and never a fuzzy match:

1. ``import``:  the release group of the release album mode imported for it
   (``release_files``), what is on disk.  It wins over everything; evidence that
   disagrees is reported as a conflict.
2. ``cache``:   the MusicBrainz release found for its Spotify album by URL,
   ISRC or barcode (:mod:`music_scan.mb_release`'s cache, the ``mb-releases``
   kv document).  Those rungs are exact already: the ISRC rung needs every
   sampled ISRC on one release with Spotify's track count and title.
3. ``library``: the beets items tagged with its Spotify album ID, when every
   one that has a release group has the same one.  A mixed album, its items on
   several release groups, gives no evidence.

A record with several Spotify album IDs (a merged one) takes evidence from
each; when the cache and library evidence name two release groups, it stays
unresolved as ``conflict``.  With no evidence it stays ``no-match`` when the
cache's lookup found nothing for every one of its Spotify IDs, else
``pending`` (never looked up).

Two records that resolve to one release group are editions of one album and
merge into one row ("the album is the unit"), but never mid-import: when one
of them is grabbed or importing, none of them merges and the newcomers stay
``in-flight`` until a later pass.  The survivor is the row that already had
the release group, else the one furthest along (:data:`STATUS_RANK`).  It
keeps its own fields, and takes the others' Spotify IDs, playlists' tracks
and blocklisted releases, the higher attempt count and the strongest origin
(an album playlist's, then a request's, then wants, then library).  An artist
credit (``artists`` and ``artists_of``) it takes whole, and only when it has
none of its own (homelab#3878).

When both had imported, the survivor holds two releases' items once the scan
restamps the absorbed record's: the scan's
:func:`music_scan.release.retire_merged` keeps the survivor's own release and
retires the other's copies as an import would (homelab#2545).

A keyed record can be judged again (homelab#2691): its release group may be
an import's that a later import replaced (a wrong release first, the right one
on a reimport), and nothing else keyed it.  An import that names its release
marks the keyed record (``regroup``, set by :func:`music_fetch.albums.complete`),
and when that release is of another release group the next pass moves it to the
import's group (``[REGROUP]``, an ``album_regrouped`` event) unless

- an album request holds the record (``requested``): the request names its
  release group;
- the cache names the record's group for one of its Spotify IDs: evidence
  besides an import holds it, so the import that disagrees is reported as a
  conflict and the record stays (that import may be the wrong one, homelab#2662);
- another row has the import's group, or another record is keyed to it in
  the same pass: a merge of two held albums is the operator's call, so it is
  reported as a conflict and the record stays.

The library rung is no evidence here: canon writes the import's release group
onto the album's items, so they echo an import.  ``music-album-resolve
--regroup`` judges every keyed record whose import names another release group
again, marked or not: the records keyed before the mark existed.

The pass is idempotent: run it again after the cache or the library learns
more, and it resolves and merges what it now can (``music-album-resolve``).

Its decisions are events (homelab#2590): a rekey (``spotify_id_resolved``) and a
merge (``album_merged``) carry any conflict they settled in ``data.conflict``,
and a record a conflict leaves unkeyed is a ``conflict`` event, once a day while
it stands (the ``[CONFLICT]`` log line is debug detail).
"""

from __future__ import annotations

import dataclasses
import logging
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from music_fetch import blocklist, events, state

logger = logging.getLogger(__name__)

IMPORT, CACHE, LIBRARY = "import", "cache", "library"
# Survivor order for a merge: an album held beats one still wanted.
STATUS_RANK = {"imported": 0, "filled": 0, "have": 0, "fallback": 1, "failed": 2, "missing": 3,
               "dry-run": 4, "wanted": 5, "grabbed": 6}
# A record's origin, strongest first; absent means an album playlist's.
ORIGIN_RANK = {state.ALBUM: 0, "request": 1, "wants": 2, "library": 3}
# beets' library, read for the library evidence (music_scan.library.LIBRARY_DB).
LIBRARY_DB = Path("/root/.config/beets/library.db")
# A grabbed record's import in progress (albums.IMPORT_FIELDS, not imported here: albums imports state).
_IMPORT_FIELDS = ("import_started", "import_errors", "import_deferrals", "import_path", "import_identity")
# Every pass sees a standing conflict again: one event a day, like search_miss.
CONFLICT_ONCE_HOURS = 24
# Set on a keyed record by an import that names its release (albums.complete):
# the next pass judges its release group again (homelab#2691).
REGROUP = "regroup"
# An album's artist credit and where it was read (albums.credits_due, homelab#2783): a pair.
CREDIT_FIELDS = ("artists", "artists_of")


def library_groups(db_path: Path) -> dict[str, set[str]]:
    """Spotify album ID → the release groups of the beets items tagged with it
    (items without one left out).  Read straight from beets' SQLite, read-only."""
    out: dict[str, set[str]] = {}
    uri = f"file:{db_path}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        for album_id, group in conn.execute(
                "SELECT a.value, i.mb_releasegroupid FROM items i JOIN item_attributes a "
                "ON a.entity_id = i.id AND a.key = 'spotify_album_id' "
                "WHERE a.value != '' AND i.mb_releasegroupid IS NOT NULL AND i.mb_releasegroupid != ''"):
            out.setdefault(album_id, set()).add(group)
    return out


def in_flight(record: Mapping) -> bool:
    return record.get("status") == "grabbed" or any(f in record for f in _IMPORT_FIELDS)


def label(key: str, record: Mapping) -> str:
    return f"{record.get('artist', '')} — {record.get('name', '')} ({key})"


@dataclasses.dataclass
class Verdict:
    group: str | None = None
    via: str = ""
    unresolved: str | None = None
    conflict: str = ""


def files_group(record: Mapping) -> str | None:
    """The release group of the release album mode imported for *record* (``release_files``)."""
    return ((record.get("release_files") or {}).get("mb") or {}).get("mb_releasegroupid") or None


def cached_groups(record: Mapping, cache: Mapping[str, dict]) -> dict[str, set[str]]:
    """Release group → the cache rungs naming it, over *record*'s Spotify IDs."""
    found: dict[str, set[str]] = {}
    for album_id in record.get("spotify_album_ids") or []:
        entry = cache.get(album_id)
        if entry is not None and entry.get("rung") != "none":
            group = ((entry.get("fields") or {}).get("mb_releasegroupid")) or None
            if group:
                found.setdefault(group, set()).add(f"{CACHE}:{entry.get('rung')}")
    return found


def judge(record: Mapping, cache: Mapping[str, dict], library: Mapping[str, set[str]]) -> Verdict:
    """The release group the evidence gives *record*, or why there is none."""
    imported = files_group(record)
    found = cached_groups(record, cache)  # release group → the evidence naming it
    ids = record.get("spotify_album_ids") or []
    looked_up = all(cache.get(album_id) is not None for album_id in ids)
    for album_id in ids:
        groups = library.get(album_id) or set()
        if len(groups) == 1:
            found.setdefault(next(iter(groups)), set()).add(LIBRARY)
    if imported:
        others = sorted(g for g in found if g != imported)
        return Verdict(imported, IMPORT, conflict=f"the import's {imported} beats {', '.join(others)}" if others else "")
    if len(found) == 1:
        group, vias = next(iter(found.items()))
        return Verdict(group, "+".join(sorted(vias)))
    if found:
        return Verdict(unresolved=state.CONFLICT,
                       conflict="; ".join(f"{g} by {'+'.join(sorted(v))}" for g, v in sorted(found.items())))
    return Verdict(unresolved=state.NO_MATCH if ids and looked_up else state.PENDING)


@dataclasses.dataclass
class Report:
    rekeyed: list[str] = dataclasses.field(default_factory=list)
    regrouped: list[str] = dataclasses.field(default_factory=list)
    flagged: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    merged: list[str] = dataclasses.field(default_factory=list)
    conflicts: list[str] = dataclasses.field(default_factory=list)
    absorbed: int = 0
    # (kind, message, key, record, data) per merge, rekey and standing conflict:
    # :meth:`record_events` writes them once saved.
    changes: list[tuple[str, str, str, Mapping, dict]] = dataclasses.field(default_factory=list)

    def summary(self) -> str:
        flags = ", ".join(f"{len(v)} {k}" for k, v in sorted(self.flagged.items()))
        return (f"{len(self.rekeyed)} rekeyed, {len(self.regrouped)} regrouped, "
                f"{sum(len(v) for v in self.flagged.values())} flagged"
                f"{f' ({flags})' if flags else ''}, {self.absorbed} merged into {len(self.merged)} album(s), "
                f"{len(self.conflicts)} conflict(s)")

    def log(self, verbose: bool = False) -> None:
        for line in self.merged:
            logger.info("  [MERGE] %s", line)
        for line in self.regrouped:
            logger.info("  [REGROUP] %s", line)
        for line in self.conflicts:  # their events hold them; only --verbose lists them
            logger.log(logging.INFO if verbose else logging.DEBUG, "  [CONFLICT] %s", line)
        # A standing conflict or a merge waiting on a grab is flagged at every pass:
        # the conflict's daily event and the summary's count report it (homelab#2590).
        for reason, labels in sorted(self.flagged.items()):
            for item in labels:
                logger.log(logging.INFO if verbose else logging.DEBUG, "  [FLAG] %s: %s", reason, item)
        if verbose:
            for line in self.rekeyed:
                logger.info("  [REKEY] %s", line)
        logger.info("Resolve: %s", self.summary())

    def record_events(self) -> None:
        """Each merge (``album_merged``) and rekey (``spotify_id_resolved``) as an
        event on the surviving album, and each record left unkeyed by a conflict
        (``conflict``, daily) on that record (homelab#2590): only for a pass that is saved."""
        for kind, message, key, record, data in self.changes:
            events.record(kind, message, source="resolve", spotify_album_id=state.primary_spotify(record),
                          release_group=record.get("release_group"),
                          data={"album": f"{record.get('artist')} — {record.get('name')}", "key": key, **data},
                          once_hours=CONFLICT_ONCE_HOURS if kind == "conflict" else None)


def _union(*lists) -> list:
    return list(dict.fromkeys(x for xs in lists for x in (xs or ())))


def _track_id(track: list) -> object:
    return (track[2] if len(track) > 2 else None) or tuple(track[:2])


def merge_into(survivor: dict, other: Mapping) -> None:
    """Fold *other*'s Spotify IDs, names, playlists' tracks, blocklist (its hand
    entries too), attempts and origin into *survivor*, and its artist credit
    (:data:`CREDIT_FIELDS`) when *survivor* has none."""
    survivor["spotify_album_ids"] = _union(survivor.get("spotify_album_ids"), other.get("spotify_album_ids"))
    survivor["names"] = _union(survivor.get("names"), other.get("names"))
    playlists = survivor.setdefault("playlists", {})
    for name, tracks in (other.get("playlists") or {}).items():
        have = playlists.setdefault(name, [])
        seen = {_track_id(t) for t in have}
        have.extend(t for t in tracks if _track_id(t) not in seen)
    if other.get("blocklist"):
        survivor["blocklist"] = _union(survivor.get("blocklist"), other.get("blocklist"))
    if other.get(blocklist.HAND_FIELD):
        # What a person blocklisted stays whole (homelab#2750); the survivor's own entry of a GUID wins.
        survivor[blocklist.HAND_FIELD] = {**other[blocklist.HAND_FIELD], **(survivor.get(blocklist.HAND_FIELD) or {})}
    if other.get("attempts"):
        survivor["attempts"] = max(survivor.get("attempts") or 0, other["attempts"])
    if not any(survivor.get(f) for f in CREDIT_FIELDS) and any(other.get(f) for f in CREDIT_FIELDS):
        # The survivor's credit wins; the other's fills a gap, both fields together (homelab#3878).
        survivor.update({f: other[f] for f in CREDIT_FIELDS if f in other})
    origin = min((survivor.get("origin") or state.ALBUM, other.get("origin") or state.ALBUM), key=ORIGIN_RANK.get)
    if origin == state.ALBUM:
        survivor.pop("origin", None)
    else:
        survivor["origin"] = origin


def regroup(rows: Any, cache: Mapping[str, dict], report: Report, keyed: dict[str, str],
            targets: Mapping[str, list[str]], everything: bool = False) -> None:
    """Move each keyed record an import marked (:data:`REGROUP`), or with
    *everything* each keyed record, to its import's release group when that
    is another and nothing but an earlier import named the old one (homelab#2691).
    *keyed* (release group → key) follows the moves; *targets* are the release
    groups this pass keys unkeyed records to."""
    for key, record in rows.albums.items():
        marked = record.pop(REGROUP, None)
        old, new = record.get("release_group"), files_group(record)
        if not old or not (marked or everything) or new in (None, old) or in_flight(record):
            continue
        cached = cached_groups(record, cache)
        if record.get("requested"):
            why = f"an album request names {old}"
        elif old in cached:
            why = f"the cache names {old} ({'+'.join(sorted(cached[old]))})"
        elif new in keyed:
            why = f"{label(keyed[new], rows.albums[keyed[new]])} has {new}"
        elif new in targets:
            why = f"{', '.join(label(k, rows.albums[k]) for k in targets[new])} resolve to {new}"
        else:
            why = ""
        if why:
            conflict = f"the import's {new} is not its {old}, which stays: {why}"
            line = f"{label(key, record)}: {conflict}"
            report.conflicts.append(line)
            report.changes.append(("conflict", f"[CONFLICT] {line}", key, record, {"conflict": conflict}))
            continue
        record["release_group"] = new
        del keyed[old]
        keyed[new] = key
        line = f"{label(key, record)}: {old} → {new}"
        report.regrouped.append(line)
        others = sorted(g for g in cached if g != new)
        report.changes.append(("album_regrouped", f"[REGROUP] {line}", key, record,
                               {"was": old, "via": IMPORT,
                                **({"conflict": f"the import's {new} beats {', '.join(others)}"} if others else {})}))


def resolve(rows: Any, cache: Mapping[str, dict], library: Mapping[str, set[str]],
            overrides: Mapping[str, str] | None = None, regroup_all: bool = False) -> Report:
    """Resolve and merge the unresolved records of *rows* (a :class:`state.AlbumRows`,
    or album mode's ``State``) in place, and move the keyed records an import
    marked, or with *regroup_all* every keyed one, to their import's release
    group (:func:`regroup`); returns what changed."""
    overrides = overrides or {}
    report = Report()
    targets: dict[str, list[str]] = {}
    vias: dict[str, str] = {}
    settled: dict[str, str] = {}  # key → the conflict its release group settled, for the rekey or merge event
    for key, record in rows.albums.items():
        if record.get("release_group"):
            continue
        verdict = judge(record, cache, library)
        line = f"{label(key, record)}: {verdict.conflict}"
        if verdict.conflict:
            report.conflicts.append(line)
        if verdict.group:
            targets.setdefault(verdict.group, []).append(key)
            vias[key] = verdict.via
            if verdict.conflict:
                settled[key] = verdict.conflict
        else:
            record["unresolved"] = verdict.unresolved
            report.flagged.setdefault(verdict.unresolved, []).append(label(key, record))
            if verdict.conflict:
                report.changes.append(("conflict", f"[CONFLICT] {line}", key, record, {"conflict": verdict.conflict}))
    keyed = {r["release_group"]: k for k, r in rows.albums.items() if r.get("release_group")}
    regroup(rows, cache, report, keyed, targets, everything=regroup_all)
    absorbed: set[str] = set()
    for group, keys in targets.items():
        existing = keyed.get(group)  # the row that has the release group already
        members = ([existing] if existing else []) + keys
        if len(members) > 1 and any(in_flight(rows.albums[k]) for k in members):
            for k in keys:
                rows.albums[k]["unresolved"] = state.IN_FLIGHT
                report.flagged.setdefault(state.IN_FLIGHT, []).append(f"{label(k, rows.albums[k])} → {group}")
            continue
        survivor = existing or min(keys, key=lambda k: (STATUS_RANK.get(rows.albums[k].get("status"), 9),
                                                        list(rows.albums).index(k)))
        record = rows.albums[survivor]
        others = [k for k in members if k != survivor]
        for k in others:
            merge_into(record, rows.albums[k])
            absorbed.add(k)
        if others:
            line = f"{label(survivor, record)} ← {', '.join(label(k, rows.albums[k]) for k in others)} as {group}"
            report.merged.append(line)
            absorbed_records = [{"key": k, "album": label(k, rows.albums[k]), "status": rows.albums[k].get("status"),
                                 "spotify_album_ids": rows.albums[k].get("spotify_album_ids") or []} for k in others]
            # An absorbed record has no rekey of its own, so its conflict goes on the merge.
            notes = [f"{label(k, rows.albums[k])}: {settled[k]}" for k in others if k in settled]
            report.absorbed += len(others)
            words = {overrides[i] for i in record.get("spotify_album_ids", []) if i in overrides}
            if len(words) > 1:
                differ = f"search overrides differ ({' | '.join(sorted(words))}); the primary Spotify ID's wins"
                report.conflicts.append(f"{label(survivor, record)}: {differ}")
                notes.append(differ)
            report.changes.append(("album_merged", f"[MERGE] {line}", survivor, record,
                                   {"absorbed": absorbed_records, **({"conflict": "; ".join(notes)} if notes else {})}))
        if not existing:
            record["release_group"], record["unresolved"] = group, None
            line = f"{label(survivor, record)} → {group}"
            report.rekeyed.append(line)
            report.changes.append(("spotify_id_resolved", f"[REKEY] {line}", survivor, record,
                                   {"via": vias.get(survivor),
                                    **({"conflict": settled[survivor]} if survivor in settled else {})}))
    # A merge can change a record's key (a name-only album that gained a release group).
    rename = {k: rows.key(r) for k, r in rows.albums.items() if k not in absorbed}
    if absorbed or any(k != v for k, v in rename.items()):
        rows.albums = {rename[k]: r for k, r in rows.albums.items() if k not in absorbed}
        rows.mixed = list(dict.fromkeys(rename[k] for k in rows.mixed if k in rename))
    return report
