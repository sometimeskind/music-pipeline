"""Navidrome: trigger a library rescan (Subsonic API) and sweep the playlists it
imported from ``.m3u`` files the pipeline no longer writes (native API)."""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from pathlib import Path, PurePosixPath

import requests

from music_fetch import events

logger = logging.getLogger(__name__)

# Where Navidrome sees the pipeline's playlists/ (homelab mounts the music
# volume's playlists subPath at /music/playlists in the navidrome pod).
DEFAULT_PLAYLISTS_DIR = "/music/playlists"


def _config() -> tuple[str, str, str] | None:
    """``(url, user, password)`` from the environment; None when NAVIDROME_URL is unset."""
    url = os.environ.get("NAVIDROME_URL", "")
    user = os.environ.get("NAVIDROME_USER", "")
    password = os.environ.get("NAVIDROME_PASSWORD", "")

    if not url:
        return None

    if not user or not password:
        raise RuntimeError(
            "NAVIDROME_URL is set but NAVIDROME_USER or NAVIDROME_PASSWORD is missing"
        )
    return url.rstrip("/"), user, password


def _failure(exc: Exception) -> str:
    """A request failure as its type and HTTP status only: a requests
    exception's text quotes the request URL, and a Subsonic URL carries the
    auth token."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return type(exc).__name__ + (f" (HTTP {status})" if status else "")


def subsonic(method: str, /, *, post: bool = False, **params) -> dict:
    """GET Subsonic API *method* with token auth; return its ``subsonic-response``.
    With *post*, the parameters go in a form body instead of the URL: Navidrome
    reads a POST form as the query (``postFormToQueryParams``, up to 10 MB, both
    0.64.2 and 0.65.0), so a long list (a playlist's ``songId``) needs no huge
    URL.  A list value is sent as the parameter repeated.

    Raises RuntimeError when NAVIDROME_URL is unset or credentials are missing,
    or when the request or Navidrome fails.  The password never goes into the
    URL: each request carries a fresh salt ``s`` and ``t = md5(password + s)``
    (Subsonic 1.13 token auth).  ``t`` and ``s`` still let anyone holding them
    replay the request, so no error message, log line or chained exception
    carries the URL, the parameters or a requests exception's text (which
    quotes the URL): only *method*, the exception type and the HTTP status.
    """
    config = _config()
    if config is None:
        raise RuntimeError("NAVIDROME_URL is unset")
    url, user, password = config
    salt = secrets.token_hex(8)
    query = {
        "u": user,
        "t": hashlib.md5((password + salt).encode()).hexdigest(),  # noqa: S324 - Subsonic token auth
        "s": salt,
        "v": "1.16.1",
        "c": "music-pipeline",
        "f": "json",
        **params,
    }
    try:
        if post:
            resp = requests.post(f"{url}/rest/{method}", data=query, timeout=30)
        else:
            resp = requests.get(f"{url}/rest/{method}", params=query, timeout=10)
        resp.raise_for_status()
        body = resp.json().get("subsonic-response", {})
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Navidrome {method} failed: {_failure(exc)}") from None
    if body.get("status") != "ok":
        error = body.get("error") or {}
        raise RuntimeError(f"Navidrome {method} returned status {body.get('status')!r}: "
                           f"error {error.get('code')} {error.get('message', '')}".rstrip())
    return body


def trigger_scan() -> None:
    """Ask Navidrome to rescan its library (Subsonic ``startScan``) if
    NAVIDROME_URL is configured; does nothing when it is unset.  Raises
    RuntimeError when the credentials are missing or the request fails."""
    if _config() is None:
        return
    try:
        subsonic("startScan")
    except RuntimeError as exc:
        raise RuntimeError(f"Failed to trigger Navidrome rescan: {exc}") from None
    logger.info("==> Navidrome library rescan triggered")


def _login(url: str, user: str, password: str) -> dict[str, str]:
    """Log in to Navidrome's native API; return the request headers carrying its JWT.

    The Subsonic API's playlists carry no file path, so the sweep uses the
    native API (``/api/playlist``), which takes a token from ``/auth/login``.
    """
    try:
        resp = requests.post(f"{url}/auth/login", json={"username": user, "password": password}, timeout=10)
        resp.raise_for_status()
        body = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Navidrome login failed: {_failure(exc)}") from None
    if not body.get("token"):
        raise RuntimeError("Navidrome login returned no token")
    if not body.get("isAdmin"):
        # The scanner imports playlists as Navidrome's first admin, private by
        # default: a non-admin user neither sees nor may delete them.
        logger.warning("[NAVIDROME] %s is not a Navidrome admin: the playlists Navidrome imported "
                       "are hidden from it, so the sweep can't remove them", user)
    return {"X-ND-Authorization": f"Bearer {body['token']}"}


def sweep_playlists(playlists_dir: Path, keep: set[str]) -> list[str]:
    """Delete the Navidrome playlists imported from a file under ``playlists/`` that is gone.

    Navidrome imports each ``.m3u`` under *playlists_dir* as a synced playlist,
    and keeps it when the file disappears (homelab#2541).  A playlist is deleted
    when Navidrome's record of it has a path in its view of ``playlists/``
    (``NAVIDROME_PLAYLISTS_DIR``), sync on, and no file of that name in
    *playlists_dir*.  It is matched by that path, never by name: a playlist made
    in Navidrome has no path and is never touched.  Nor is one whose name is in
    *keep* (``playlists.conf``): its file is due back.  A playlist the operator
    turned sync off on is theirs and stays.

    Every nightly sweeps, so a run that couldn't reach Navidrome is retried by
    the next.  Returns the names deleted.  Raises RuntimeError when Navidrome
    can't be logged in to or listed; a failed delete is logged and skipped.
    """
    config = _config()
    if config is None:
        return []
    if not playlists_dir.is_dir():
        logger.warning("[NAVIDROME] %s is not a directory: playlist sweep skipped", playlists_dir)
        return []
    url, user, password = config
    nd_dir = PurePosixPath(os.environ.get("NAVIDROME_PLAYLISTS_DIR") or DEFAULT_PLAYLISTS_DIR)

    headers = _login(url, user, password)
    try:
        resp = requests.get(f"{url}/api/playlist", headers=headers, timeout=30)
        resp.raise_for_status()
        playlists = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Could not list Navidrome playlists: {_failure(exc)}") from None

    deleted = []
    for pls in playlists:
        if not pls.get("path"):
            continue  # made in Navidrome, not imported from a file
        path = PurePosixPath(pls["path"])
        if path.parent != nd_dir or (playlists_dir / path.name).exists():
            continue
        name = pls.get("name", "")
        if path.stem in keep:
            logger.warning("[NAVIDROME] %s: %s is gone but %s is in playlists.conf; left for its next .m3u",
                           name, path, path.stem)
            continue
        if not pls.get("sync"):
            logger.info("[NAVIDROME] %s: %s is gone, but sync is off in Navidrome; left", name, path)
            continue
        try:
            requests.delete(f"{url}/api/playlist/{pls['id']}", headers=headers, timeout=10).raise_for_status()
        except requests.RequestException as exc:
            logger.error("[NAVIDROME] could not delete playlist %s (imported from %s): %s; the next nightly retries",
                         name, path, _failure(exc))
            continue
        message = f"[NAVIDROME] deleted playlist {name}: imported from {path}, which is gone"
        logger.info(message)
        events.record("playlist_deleted", message, source="navidrome",
                      data={"playlist": name, "path": str(path), "navidrome_id": pls.get("id"),
                            "songs": pls.get("songCount")})
        deleted.append(name)
    return deleted


# The read side of the playlist shadow check (homelab#2361,
# :mod:`music_scan.playlist_shadow`): nothing below writes to Navidrome.

# Navidrome's music folder (ND_MUSICFOLDER), which the pipeline sees as
# /root/Music: a track's libraryPath + path maps to a pipeline path by it.
DEFAULT_MUSIC_DIR = "/music"
# Playlist tracks read per request.
TRACKS_PAGE = 500


def scanning() -> bool:
    """Whether Navidrome is scanning (Subsonic ``getScanStatus``): its songs are
    half-updated until it finishes.  Raises RuntimeError when it can't be read."""
    return bool(subsonic("getScanStatus").get("scanStatus", {}).get("scanning"))


def list_playlists(url: str, headers: dict[str, str]) -> list[dict]:
    """Every playlist the native API shows the logged-in user (``GET /api/playlist``).
    Raises RuntimeError when they can't be listed."""
    try:
        resp = requests.get(f"{url}/api/playlist", headers=headers, timeout=30)
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Could not list Navidrome playlists: {_failure(exc)}") from None


def playlist_tracks(url: str, headers: dict[str, str], playlist_id: str, page: int = TRACKS_PAGE) -> list[dict]:
    """Playlist *playlist_id*'s tracks in playlist order (``GET /api/playlist/{id}/tracks``).

    Each is a PlaylistTrack row: ``mediaFileId`` and the song's fields, among
    them ``path`` (relative to ``libraryPath``, its library's root) and
    ``missing``.  The order is ``_sort=id``, the row's position: without a
    sort Navidrome gives no order.  Read in pages of *page* (``_start``/``_end``)
    until ``X-Total-Count`` rows are in.  Raises RuntimeError when a page can't
    be read, or the count changes between pages (the playlist was re-imported
    meanwhile)."""
    tracks: list[dict] = []
    total: int | None = None
    while total is None or len(tracks) < total:
        params = {"_start": len(tracks), "_end": len(tracks) + page, "_sort": "id", "_order": "ASC"}
        try:
            resp = requests.get(f"{url}/api/playlist/{playlist_id}/tracks", headers=headers, params=params,
                                timeout=30)
            resp.raise_for_status()
            rows = resp.json()
            count = int(resp.headers.get("X-Total-Count", ""))
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(f"Could not read Navidrome playlist {playlist_id}'s tracks: {_failure(exc)}") from None
        if total is not None and count != total:
            raise RuntimeError(f"Navidrome playlist {playlist_id} changed while it was read ({total} → {count} tracks)")
        total = count
        if not rows:
            break
        tracks += rows
    if len(tracks) != total:
        raise RuntimeError(f"Navidrome playlist {playlist_id}: read {len(tracks)} of {total} tracks")
    return tracks


# The write side of the two-way sync (homelab#2361, phase 4), read against Navidrome
# 0.65.0's source (and 0.64.2's where it differs: :func:`remove_tracks`).  Phase 4's
# cutover creates (:mod:`music_scan.playlist_cutover`), and its mixed-mode cycle adds and
# removes (:func:`music_scan.playlist_sync_cycle.apply`).

# Songs a path lookup reads: its filter is a prefix match, so a few more than one.
SONG_MATCHES = 50


def songs_at(url: str, headers: dict[str, str], rel: str) -> list[dict]:
    """The songs whose path starts with *rel* (``GET /api/song?path=``).

    The native ``path`` filter is ``LIKE '<rel>%'`` on the song's path relative to
    its library (``startsWithFilter("media_file.path")``): a prefix, not ASCII
    case-sensitive (SQLite's LIKE), and ``%`` or ``_`` in *rel* match more.  The
    caller compares each row's path itself (:func:`song_for`).  Raises
    RuntimeError when they can't be read."""
    params = {"path": rel, "_start": 0, "_end": SONG_MATCHES}
    try:
        resp = requests.get(f"{url}/api/song", headers=headers, params=params, timeout=30)
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Could not look a song up by path: {_failure(exc)}") from None


def song_for(url: str, headers: dict[str, str], path: Path, nd_music: PurePosixPath, music: Path) -> str | None:
    """The Navidrome song (media file ID) at pipeline *path*, or None when Navidrome
    holds none there yet: a new download has no song until Navidrome has scanned it.

    *path* is looked up relative to the pipeline's music folder *music*, which is
    Navidrome's *nd_music* and its library's root (``ND_MUSICFOLDER``), and only a
    row whose ``libraryPath`` joined with its ``path``, mapped back the same way, is
    exactly *path* counts (the filter's matches are wider: :func:`songs_at`).  A
    ``missing`` song doesn't count.  Two songs at one path (two libraries on one
    folder) are None too, with a warning: neither is decided.  Raises RuntimeError
    when Navidrome can't be read."""
    try:
        rel = path.relative_to(music)
    except ValueError:
        return None
    hits = []
    for row in songs_at(url, headers, str(PurePosixPath(rel))):
        full = PurePosixPath(row.get("libraryPath") or "/") / (row.get("path") or "")
        try:
            mapped = music / full.relative_to(nd_music)
        except ValueError:
            continue
        if mapped == path and not row.get("missing") and row.get("id"):
            hits.append(row["id"])
    if len(hits) > 1:
        logger.warning("[NAVIDROME] %d songs at %s; none is taken", len(hits), rel)
        return None
    return hits[0] if hits else None


def create_playlist(name: str, song_ids: list[str]) -> str:
    """Create a playlist named *name* holding *song_ids* in order (Subsonic
    ``createPlaylist``, POSTed: :func:`subsonic`), owned by ``NAVIDROME_USER``;
    return its ID.

    Such a playlist has no path and ``sync`` off, so its owner may edit its tracks
    (``Playlist.TracksEditable``) and Subsonic reads it ``readonly: false`` for its
    owner, where a playlist imported from a ``.m3u`` reads true.  Raises
    RuntimeError when the request fails or the answer names no playlist."""
    body = subsonic("createPlaylist", post=True, name=name, songId=list(song_ids))
    playlist_id = (body.get("playlist") or {}).get("id")
    if not playlist_id:
        raise RuntimeError("Navidrome createPlaylist returned no playlist ID")
    return playlist_id


def add_tracks(url: str, headers: dict[str, str], playlist_id: str, song_ids: list[str]) -> int:
    """Append *song_ids* to playlist *playlist_id*, in order (``POST
    /api/playlist/{id}/tracks`` with ``{"ids": [...]}``); return how many Navidrome
    added.  Raises RuntimeError when the request fails, the playlist isn't its
    owner's to edit, or the answer has no count."""
    try:
        resp = requests.post(f"{url}/api/playlist/{playlist_id}/tracks", headers=headers,
                             json={"ids": list(song_ids)}, timeout=30)
        resp.raise_for_status()
        return int(resp.json()["added"])
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Could not add to Navidrome playlist {playlist_id}: {_failure(exc)}") from None


def remove_tracks(url: str, headers: dict[str, str], playlist_id: str, positions: list[str]) -> None:
    """Remove the rows at *positions* from playlist *playlist_id* (``DELETE
    /api/playlist/{id}/tracks?id=…``), in one request.

    A position is a track row's ``id`` as :func:`playlist_tracks` reads it, not
    its index: Navidrome deletes the named rows and then renumbers, so one request
    removes them all whatever their order.  Subsonic ``updatePlaylist`` is not
    used: its ``songIndexToRemove`` counted every row in 0.64.2 but only the rows
    not ``missing`` in 0.65.0, so the same index removes another track across the
    upgrade.  The positions are only good until the playlist changes: read it
    right before.  Raises RuntimeError when the request fails."""
    if not positions:
        return
    try:
        requests.delete(f"{url}/api/playlist/{playlist_id}/tracks", headers=headers,
                        params={"id": list(positions)}, timeout=30).raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not remove from Navidrome playlist {playlist_id}: {_failure(exc)}") from None


def delete_playlist(url: str, headers: dict[str, str], playlist_id: str) -> None:
    """Delete playlist *playlist_id* (``DELETE /api/playlist/{id}``), as the sweep does.
    Raises RuntimeError when the request fails."""
    try:
        requests.delete(f"{url}/api/playlist/{playlist_id}", headers=headers, timeout=10).raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not delete Navidrome playlist {playlist_id}: {_failure(exc)}") from None
