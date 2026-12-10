"""Spotify user OAuth for every Spotify read (homelab#2361, phase 3).

``SPOTIFY_AUTH`` picks the grant every Spotify call uses:

- ``app`` (the default): client credentials, the dev app acting as itself, read-only.
- ``user``: the authorization-code grant for the app owner's account, which the two-way
  playlist sync needs for its writes. Every read moves with it (ingest, album tick, audits,
  backfill), because they all go through spotdl's one ``SpotifyClient`` (:func:`install`).

The user token is a write credential to the owner's Spotify account. It lives in a 0600
file on ``pipeline-state`` (:data:`DEFAULT_TOKEN_FILE`, ``SPOTIFY_TOKEN_FILE``), never in
the database, and is refreshed in place. The sealed copy (``SPOTIFY_TOKEN_SEED``) is only
a seed: it is copied to the live file when the live file is missing or the seed changed
since the last copy, which is how a re-consent reaches the pod. The token is never logged.

With no usable token the client refuses rather than prompting: spotipy would otherwise wait
on stdin for a pasted redirect URL, and a pod waiting there looks healthy and silent. A
refusal or a failed refresh raises :class:`SpotifyAuthFailed` and pushes
``music_spotify_auth_failed 1``; the next good token pushes 0 (``MusicSpotifyAuthFailed``).
Re-consent with ``music-spotify-consent`` on the workstation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
from pathlib import Path

from spotipy.cache_handler import CacheHandler
from spotipy.exceptions import SpotifyOauthError
from spotipy.oauth2 import SpotifyOAuth

from music_fetch.metrics import _gauge, _push

logger = logging.getLogger(__name__)

MODES = ("app", "user")
# The two-way sync reads private and collaborative playlists and writes both kinds.
SCOPES = (
    "playlist-read-private playlist-read-collaborative "
    "playlist-modify-private playlist-modify-public"
)
# Registered on the Spotify app for the 2026-11-09 spike; the consent's loopback listener.
REDIRECT_URI = "http://127.0.0.1:8888/callback"
DEFAULT_TOKEN_FILE = "/root/.local/state/music-pipeline/spotify/token.json"
DEFAULT_TOKEN_SEED = "/secrets/spotify-token/token.json"
TOKEN_TIMEOUT_SECONDS = 15
METRIC = "music_spotify_auth_failed"
JOB = "music_spotify_auth"

_pushed: int | None = None  # the last value pushed by this process


class SpotifyAuthFailed(RuntimeError):
    """The user token is missing, lacks a scope, or Spotify refused its refresh."""


def mode() -> str:
    value = os.environ.get("SPOTIFY_AUTH", "app").strip() or "app"
    if value not in MODES:
        raise ValueError(f"SPOTIFY_AUTH must be one of {', '.join(MODES)}, not {value!r}")
    return value


def token_file() -> Path:
    return Path(os.environ.get("SPOTIFY_TOKEN_FILE") or DEFAULT_TOKEN_FILE)


def token_seed() -> Path:
    return Path(os.environ.get("SPOTIFY_TOKEN_SEED") or DEFAULT_TOKEN_SEED)


def write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` as 0600, atomically (a reader never sees half a token).

    The parent must be a directory of this user's that no one else can write: in one that
    others can, a planted symlink or file would take the token. One of ours that others can
    write is tightened to 0700 first: kubelet creates a missing subPath directory with its
    volume root's mode, world-writable on OpenEBS hostpath (homelab#2361). One owned by
    another user is refused. The temporary file is created exclusively and never through a
    symlink.
    """
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        # O_NOFOLLOW: the directory checked is the one tightened, never a symlink's target.
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise PermissionError(f"refusing to write a token into {parent}: not a directory") from exc
    try:
        st = os.fstat(dir_fd)
        if st.st_uid != os.getuid():
            raise PermissionError(
                f"refusing to write a token into {parent}: it is owned by uid {st.st_uid}, "
                f"not {os.getuid()}"
            )
        if st.st_mode & 0o022:
            os.fchmod(dir_fd, 0o700)
            logger.warning(
                "[SPOTIFY] tightened %s from %o to 700: others could write it",
                parent, stat.S_IMODE(st.st_mode),
            )
    finally:
        os.close(dir_fd)
    tmp = parent / f".{path.name}.tmp"
    tmp.unlink(missing_ok=True)  # a leftover from a crash; unlink never follows a symlink
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)  # whatever the umask
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class TokenFile(CacheHandler):
    """spotipy's token cache as one 0600 JSON file; unreadable reads as no token."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def get_cached_token(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            # The message names the file and the parse error, never its contents.
            logger.error("[SPOTIFY] cannot read the token file %s: %s", self.path, type(exc).__name__)
            return None

    def save_token_to_cache(self, token_info) -> None:
        write_private(self.path, json.dumps(token_info).encode())


def _seed_marker(live: Path) -> Path:
    return live.with_name(f"{live.name}.seed-sha256")


def seed(live: Path | None = None, seed_path: Path | None = None) -> bool:
    """Copy the sealed seed to the live token file when it is new; return whether it copied.

    A copy happens when the live file is missing or the seed's hash differs from the one
    recorded at the last copy: a re-consent (a new sealed token) replaces the live file at
    the next start, while a refreshed live file is never overwritten by the stale seed.
    """
    live = live or token_file()
    seed_path = seed_path or token_seed()
    try:
        data = seed_path.read_bytes()
    except FileNotFoundError:
        return False
    digest = hashlib.sha256(data).hexdigest()
    marker = _seed_marker(live)
    try:
        last = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        last = ""
    if live.exists() and last == digest:
        return False
    write_private(live, data)
    write_private(marker, (digest + "\n").encode())
    logger.info("[SPOTIFY] seeded the user token file %s from %s", live, seed_path)
    return True


def _report(failed: bool) -> None:
    """Push ``music_spotify_auth_failed`` when its value changes in this process."""
    global _pushed  # noqa: PLW0603
    value = int(failed)
    if value == _pushed:
        return
    _push(_gauge(METRIC, value, {"mode": mode()}), JOB)
    _pushed = value


class UserAuth(SpotifyOAuth):
    """The authorization-code grant from a token file, refreshed in place, never interactive."""

    def __init__(self, client_id: str, client_secret: str, path: Path) -> None:
        super().__init__(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=REDIRECT_URI,
            scope=SCOPES,
            cache_handler=TokenFile(path),
            open_browser=False,
            requests_timeout=TOKEN_TIMEOUT_SECONDS,
        )
        self.path = path

    def get_auth_response(self, open_browser=None):
        # spotipy reaches this with no cached token or one missing a scope; it would prompt.
        raise SpotifyAuthFailed(
            f"no usable Spotify user token in {self.path} (missing, or without the scopes "
            f"{SCOPES}): re-consent with music-spotify-consent and reseal it"
        )

    def get_access_token(self, code=None, as_dict=False, check_cache=True):
        try:
            token = super().get_access_token(code=code, as_dict=as_dict, check_cache=check_cache)
        except SpotifyAuthFailed:
            _report(True)
            raise
        except SpotifyOauthError as exc:
            # invalid_grant: the refresh token was revoked; the error names no secret.
            _report(True)
            raise SpotifyAuthFailed(
                f"Spotify refused the user token's refresh ({exc.error}: {exc.error_description})"
                ": re-consent with music-spotify-consent and reseal it"
            ) from exc
        _report(False)
        return token


def install(client) -> None:
    """Point a spotipy client at the grant ``SPOTIFY_AUTH`` picks.

    spotdl builds its ``SpotifyClient`` with client credentials (its own user-auth mode has
    fixed read-only scopes, and ``no_cache`` keeps its token in memory only); under ``user``
    this swaps the client's ``auth_manager``, which spotipy asks for a token on every request.
    """
    if mode() == "app":
        _report(False)
        return
    client.auth_manager = _user_auth()
    logger.info("[SPOTIFY] reads use the user token (SPOTIFY_AUTH=user, %s)", client.auth_manager.path)


def _user_auth() -> UserAuth:
    """The user grant on the live token file, seeded first.  Raises
    :class:`SpotifyAuthFailed` when the seed can't be copied."""
    path = token_file()
    try:
        seed(path)
    except OSError as exc:
        _report(True)
        raise SpotifyAuthFailed(
            f"cannot seed the Spotify user token file {path}: {exc}"
        ) from exc
    return UserAuth(os.environ["SPOTIFY_CLIENT_ID"], os.environ["SPOTIFY_CLIENT_SECRET"], path)


def user_client():
    """A spotipy client of its own under the user token, for a caller outside spotdl
    (the two-way sync's checks), with the fail-fast rate limit mounted.  Raises
    :class:`SpotifyAuthFailed` unless ``SPOTIFY_AUTH`` is ``user``: only the user
    token says whose account it is."""
    if mode() != "user":
        raise SpotifyAuthFailed(f"SPOTIFY_AUTH is {mode()}, not user: no Spotify account to act as")
    import spotipy  # noqa: PLC0415

    from music_fetch import spotify_limit  # noqa: PLC0415

    client = spotipy.Spotify(auth_manager=_user_auth(), requests_timeout=TOKEN_TIMEOUT_SECONDS)
    spotify_limit.install(client)
    return client
