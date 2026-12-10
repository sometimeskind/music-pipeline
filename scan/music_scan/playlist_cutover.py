"""The cutover of a ``twoway`` playlist to a Navidrome playlist of the sync's own
(homelab#2361, phase 4).

Over Subsonic every playlist Navidrome imported from a ``.m3u`` is read-only, so
a playlist the sync is to edit has to be one it created.  In ``PLAYLIST_SYNC=navidrome``
a sync cycle (:func:`playlist_sync_cycle.run`) cuts over one covered ``twoway``
playlist that isn't bound yet; under ``dry-run`` it only logs ``would cut over``.

**Who may.**  Before anything is written, a fresh candidate is checked:

- its imported Navidrome playlist belongs to ``NAVIDROME_USER``, the account the
  sync logs in as and Symfonium uses, which will own the new playlist;
- under the Spotify user token (``SPOTIFY_AUTH=user``), the token's user (``/me``)
  owns the Spotify playlist or it is collaborative: only then can phase 5 write it.

A candidate that fails either is refused for itself alone: ``[SYNC] <name>:
twoway refused: …`` at ERROR and the skip reason ``twoway_refused``, every cycle
until the flag or the playlist changes.  The rest of the cycle goes on.  A
candidate whose plan this cycle halted (no store, or an empty Navidrome read) or
that the read skipped waits, its skip reason standing.  Phase 4 checks Spotify
at the cutover only; a bound playlist isn't checked again until phase 5's writes.

**The steps**, under the ``pipeline`` slot (waited for 5 s, so no scan writes the
``.m3u`` mid-way; a busy slot leaves it to the next cycle), each resumable:

1. Read the imported playlist's songs, in order.
2. Mark the playlist ``cutting`` (:func:`state.start_cutover`).  From here regen
   writes no ``.m3u`` for it, and the cycle no longer compares it.
3. Create its Navidrome playlist over Subsonic, seeded with those songs, and record
   its ID.  A cutover that crashed before recording it adopts the one playlist of
   that name, with no path and the sync's owner, created since the cutover began
   (``cut_at``, :data:`CREATED_SLACK_SECONDS` allowed for the clocks); with several
   it stops and logs, and stays ``cutting`` for the operator.
4. Delete ``<name>.m3u`` from ``playlists/``.
5. Delete the imported playlist (each import of that file with sync on; one with
   sync off is the operator's and is left, with a warning), once its file is gone,
   so no scan imports it again.
6. Retake the snapshot from the new playlist against the store's view, mark it
   ``bound``, log ``[CUTOVER]`` and record a ``playlist_cutover`` event.

A cutover that fails after step 2 stays ``cutting`` (skip reason ``cutting``) and
the next ``navidrome`` cycle resumes it from the first step not done, without
checking again.  One whose playlist lost ``twoway`` or the coverage meanwhile is
not resumed: it stays ``cutting`` for the operator.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from music_fetch import events, spotify_auth, state
from music_scan import navidrome, playlist_sync_cycle as cycle, scan

logger = logging.getLogger(__name__)

# How long before a cutover's cut_at a playlist it adopts may have been created:
# Navidrome's clock against the database's.
CREATED_SLACK_SECONDS = 60


class SlotBusy(Exception):
    """The ``pipeline`` slot stayed taken: the cutover waits for the next cycle."""


def spotify_refusal(client, url: str, me: str) -> str | None:
    """Why the Spotify user *me* can't write playlist *url*, or None when it owns
    it or the playlist is collaborative.  Raises on a failed read."""
    pls = client.playlist(url, fields="owner.id,collaborative") or {}
    owner = (pls.get("owner") or {}).get("id")
    if owner == me or pls.get("collaborative"):
        return None
    return f"the Spotify playlist is {owner}'s and isn't collaborative, and the sync acts as {me}"


def _refuse(r: cycle.Result, why: str) -> None:
    logger.error("[SYNC] %s: twoway refused: %s", r.name, why)
    r.plan, r.skipped = None, cycle.REFUSED


def attempt(c: cycle.Cycle, hold: Callable[[], contextlib.AbstractContextManager]) -> None:
    """Check each of *c*'s cutover candidates, and cut over the first that may go:
    a running cutover first, without checks.  Updates their results in *c*.  Never
    raises: a failure is logged and leaves the playlist to the next cycle."""
    results = {r.name: r for r in c.results}
    client = me = None
    chosen: str | None = None
    for name in c.twoway:
        r = results.get(name)
        if r is None:
            continue
        if name in c.bindings:
            chosen = chosen or name
            continue
        if r.plan is None or cycle.halted(r.plan):
            continue
        if r.owner != c.user:
            _refuse(r, f"its Navidrome playlist belongs to {r.owner or 'nobody'}, not {c.user}, whom the sync "
                       "logs in as and who would own the new one")
            continue
        if spotify_auth.mode() != "user":
            _refuse(r, f"SPOTIFY_AUTH is {spotify_auth.mode()}: the Spotify playlist's owner can't be checked")
            continue
        try:
            if client is None:
                client = spotify_auth.user_client()
                me = client.me()["id"]
            why = spotify_refusal(client, c.urls[name], me)
        except Exception:
            logger.error("[SYNC] %s: could not check the Spotify playlist's owner; the next cycle tries again", name,
                         exc_info=True)
            r.plan, r.skipped = None, cycle.FAILED
            continue
        if why:
            _refuse(r, why)
            continue
        chosen = chosen or name
    if chosen is not None:
        r = results[chosen]
        reason = cut_over(chosen, c, hold)
        if reason is not None:
            r.plan, r.skipped = None, reason


def cut_over(name: str, c: cycle.Cycle, hold: Callable[[], contextlib.AbstractContextManager]) -> str | None:
    """Run or resume playlist *name*'s cutover under the ``pipeline`` slot.  Returns
    its skip reason this cycle (:data:`~playlist_sync_cycle.CUTTING` once it has
    begun, done or not), or None when it didn't begin and the cycle's plan stands.
    Never raises."""
    started = [name in c.bindings]
    try:
        with hold():
            return _steps(name, c, started)
    except SlotBusy:
        logger.info("[CUTOVER] %s: the pipeline slot is taken; the next cycle tries again", name)
        return cycle.CUTTING if started[0] else None
    except Exception:
        if started[0]:
            logger.error("[CUTOVER] %s: failed; the next cycle resumes it", name, exc_info=True)
            return cycle.CUTTING
        logger.error("[CUTOVER] %s: failed before it began; the next cycle tries again", name, exc_info=True)
        return cycle.FAILED


def _created_since(pls: Mapping, since: datetime | None) -> bool:
    if since is None:
        return True
    return cycle.parse_time(pls.get("createdAt") or "") >= since - timedelta(seconds=CREATED_SLACK_SECONDS)


def _songs(nav: cycle.Nav, playlist_id: str) -> list[str]:
    return [row["mediaFileId"] for row in navidrome.playlist_tracks(nav.url, dict(nav.headers), playlist_id)]


def _steps(name: str, c: cycle.Cycle, started: list[bool]) -> str | None:
    nav = c.nav
    assert nav is not None
    headers = dict(nav.headers)
    if navidrome.scanning():
        logger.info("[CUTOVER] %s: Navidrome is scanning; the next cycle tries again", name)
        return cycle.CUTTING if started[0] else None
    listing = navidrome.list_playlists(nav.url, headers)
    with state.session() as conn:
        binding = state.load_bindings(conn).get(name)
    if binding is not None and binding.state == state.BOUND:
        return cycle.CUTTING  # another run finished it meanwhile
    imports = [p for p in listing if p.get("path") and PurePosixPath(p["path"]).parent == nav.playlists_dir
               and PurePosixPath(p["path"]).stem == name]
    imported = next((p for p in imports if p.get("sync")), None)

    songs: list[str] | None = None
    if binding is None:
        # Inside the slot, the read's preconditions again: no scan can change them now.
        if imported is None:
            logger.info("[CUTOVER] %s: no imported Navidrome playlist with sync on; not cut over", name)
            return cycle.NO_NAVIDROME
        if imported.get("ownerName") != nav.user:
            logger.error("[SYNC] %s: twoway refused: its Navidrome playlist belongs to %s, not %s", name,
                         imported.get("ownerName"), nav.user)
            return cycle.REFUSED
        if cycle.m3u_newer(name, imported):
            logger.info("[CUTOVER] %s: its .m3u is newer than its import; the next cycle tries again", name)
            return cycle.M3U_NEWER
        songs = _songs(nav, imported["id"])  # 1
        with state.session() as conn:  # 2
            if not state.start_cutover(conn, name):
                raise RuntimeError(f"{name} has a binding already")
            started[0] = True
            binding = state.load_bindings(conn)[name]
        logger.info("[CUTOVER] %s: begun, from the imported Navidrome playlist %s (%d song(s))", name,
                    imported["id"], len(songs))

    playlist_id, adopted = binding.navidrome_id, False
    if playlist_id is None:  # 3
        ours = [p for p in listing if not p.get("path") and p.get("name") == name
                and p.get("ownerName") == nav.user and _created_since(p, binding.cut_at)]
        if len(ours) > 1:
            raise RuntimeError(f"{len(ours)} Navidrome playlists named {name} were created since its cutover began "
                               f"({', '.join(p['id'] for p in ours)}); none is adopted: delete all but one")
        if ours:
            playlist_id, adopted = ours[0]["id"], True
            logger.info("[CUTOVER] %s: adopted the Navidrome playlist %s, created by an earlier attempt", name,
                        playlist_id)
        else:
            if songs is None:
                if imported is None:
                    raise RuntimeError(f"{name}: its imported playlist is gone and no playlist was created: "
                                       "nothing to seed one from")
                songs = _songs(nav, imported["id"])
            playlist_id = navidrome.create_playlist(name, songs)
            logger.info("[CUTOVER] %s: created the Navidrome playlist %s with %d song(s)", name, playlist_id,
                        len(songs))
        with state.session() as conn:
            state.record_cutover_playlist(conn, name, playlist_id)
    elif playlist_id not in {p.get("id") for p in listing}:
        raise RuntimeError(f"{name}: the Navidrome playlist {playlist_id} its cutover created is gone")

    m3u = scan.PLAYLISTS / f"{name}.m3u"  # 4
    m3u.unlink(missing_ok=True)
    if m3u.exists():
        raise RuntimeError(f"{m3u} is still there")
    for p in imports:  # 5
        if p.get("sync"):
            navidrome.delete_playlist(nav.url, headers, p["id"])
            logger.info("[CUTOVER] %s: deleted the Navidrome playlist %s imported from %s.m3u", name, p["id"], name)
        else:
            logger.warning("[CUTOVER] %s: the Navidrome playlist %s imported from %s.m3u has sync off; left for the "
                           "operator", name, p["id"], name)

    rows = navidrome.playlist_tracks(nav.url, headers, playlist_id)  # 6
    with cycle.library() as lib:
        held = cycle.retake(name, rows, lib, nav.music_dir)
    with state.session() as conn:
        state.bind(conn, name, [(h.item, h.song) for h in held])
    message = (f"[CUTOVER] {name}: bound to the Navidrome playlist {playlist_id} ({len(rows)} song(s)), "
               f"snapshot retaken: {len(held)} item(s)")
    logger.info(message)
    events.record("playlist_cutover", message, source="sync",
                  data={"playlist": name, "navidrome_id": playlist_id, "imported": [p["id"] for p in imports],
                        "songs": len(rows), "snapshot": len(held), "adopted": adopted})
    return cycle.CUTTING
