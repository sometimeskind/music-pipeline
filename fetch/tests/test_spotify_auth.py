"""Spotify user OAuth (homelab#2361, phase 3): the token file, its seed and the grant switch."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import pytest
import requests

from music_fetch import spotify_auth
from music_fetch.spotify_auth import SCOPES, SpotifyAuthFailed, TokenFile, UserAuth


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("SPOTIFY_AUTH", raising=False)
    monkeypatch.setenv("SPOTIFY_TOKEN_FILE", str(tmp_path / "state" / "token.json"))
    monkeypatch.setenv("SPOTIFY_TOKEN_SEED", str(tmp_path / "seed" / "token.json"))
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(spotify_auth, "_pushed", None)


@pytest.fixture
def pushes(monkeypatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(spotify_auth, "_push", lambda body, job: sent.append((body, job)))
    return sent


def _token(expires_in: int = 3600, scope: str = SCOPES, access: str = "at-1") -> dict:
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": 3600,
        "expires_at": int(time.time()) + expires_in,
        "refresh_token": "rt-1",
        "scope": scope,
    }


def _write(path: Path, token: dict) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(token).encode()
    path.write_bytes(data)
    return data


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _response(status: int, body: dict) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode()
    resp.url = "https://accounts.spotify.com/api/token"
    return resp


# --- mode --------------------------------------------------------------------


def test_mode_defaults_to_app(monkeypatch) -> None:
    assert spotify_auth.mode() == "app"
    monkeypatch.setenv("SPOTIFY_AUTH", "")
    assert spotify_auth.mode() == "app"


def test_mode_user(monkeypatch) -> None:
    monkeypatch.setenv("SPOTIFY_AUTH", "user")
    assert spotify_auth.mode() == "user"


def test_unknown_mode_is_refused(monkeypatch) -> None:
    monkeypatch.setenv("SPOTIFY_AUTH", "owner")
    with pytest.raises(ValueError, match="SPOTIFY_AUTH must be one of app, user"):
        spotify_auth.mode()


# --- token file and seed -------------------------------------------------------


def test_token_file_round_trip_is_private(tmp_path) -> None:
    path = tmp_path / "a" / "token.json"
    TokenFile(path).save_token_to_cache(_token())
    assert TokenFile(path).get_cached_token()["refresh_token"] == "rt-1"
    assert _mode(path) == 0o600
    assert not list(path.parent.glob(".*.tmp"))


def test_token_is_never_written_through_a_planted_symlink(tmp_path) -> None:
    path = tmp_path / "a" / "token.json"
    path.parent.mkdir(mode=0o700)
    target = tmp_path / "elsewhere"
    (path.parent / ".token.json.tmp").symlink_to(target)
    TokenFile(path).save_token_to_cache(_token())
    assert not target.exists()
    assert _mode(path) == 0o600


def test_own_directory_others_can_write_is_tightened(tmp_path, caplog) -> None:
    """kubelet creates a missing subPath directory with its volume root's mode, which is
    world-writable on OpenEBS hostpath (homelab#2361): ours, so it is tightened, not refused."""
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    TokenFile(shared / "token.json").save_token_to_cache(_token())
    assert _mode(shared) == 0o700
    assert _mode(shared / "token.json") == 0o600
    assert "tightened" in caplog.text


def test_token_is_refused_in_another_users_directory(tmp_path, monkeypatch) -> None:
    theirs = tmp_path / "theirs"
    theirs.mkdir(mode=0o700)
    monkeypatch.setattr(spotify_auth.os, "getuid", lambda: theirs.stat().st_uid + 1)
    with pytest.raises(PermissionError, match="refusing to write a token"):
        TokenFile(theirs / "token.json").save_token_to_cache(_token())
    assert not (theirs / "token.json").exists()


def test_token_is_refused_through_a_symlinked_directory(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(PermissionError, match="not a directory"):
        TokenFile(link / "token.json").save_token_to_cache(_token())
    assert not (real / "token.json").exists()


def test_unreadable_token_file_reads_as_no_token(tmp_path, caplog) -> None:
    path = tmp_path / "token.json"
    path.write_text("{not json")
    assert TokenFile(path).get_cached_token() is None
    assert "{not json" not in caplog.text
    assert TokenFile(tmp_path / "missing.json").get_cached_token() is None


def test_seed_copies_when_the_live_file_is_missing() -> None:
    live, seed = spotify_auth.token_file(), spotify_auth.token_seed()
    data = _write(seed, _token())
    assert spotify_auth.seed() is True
    assert live.read_bytes() == data
    assert _mode(live) == 0o600


def test_seed_never_overwrites_a_refreshed_live_file() -> None:
    live, seed = spotify_auth.token_file(), spotify_auth.token_seed()
    _write(seed, _token())
    spotify_auth.seed()
    refreshed = _write(live, _token(access="at-2"))
    assert spotify_auth.seed() is False
    assert live.read_bytes() == refreshed


def test_a_new_seed_replaces_the_live_file() -> None:
    """A re-consent: the operator reseals, and the next start takes the new token."""
    live, seed = spotify_auth.token_file(), spotify_auth.token_seed()
    _write(seed, _token())
    spotify_auth.seed()
    _write(live, _token(access="at-2"))
    new = _write(seed, {**_token(access="at-3"), "refresh_token": "rt-2"})
    assert spotify_auth.seed() is True
    assert live.read_bytes() == new


def test_no_seed_copies_nothing() -> None:
    assert spotify_auth.seed() is False
    assert not spotify_auth.token_file().exists()


# --- the user grant ------------------------------------------------------------


def _auth() -> UserAuth:
    return UserAuth("id", "secret", spotify_auth.token_file())


def test_valid_token_is_used_and_reported_ok(pushes) -> None:
    _write(spotify_auth.token_file(), _token())
    assert _auth().get_access_token(as_dict=False) == "at-1"
    assert pushes == [('# TYPE music_spotify_auth_failed gauge\nmusic_spotify_auth_failed{mode="app"} 0',
                       "music_spotify_auth")]


def test_missing_token_fails_without_prompting(monkeypatch, pushes) -> None:
    monkeypatch.setenv("SPOTIFY_AUTH", "user")
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("prompted for a redirect URL"))
    with pytest.raises(SpotifyAuthFailed, match="no usable Spotify user token"):
        _auth().get_access_token(as_dict=False)
    assert pushes[-1][0].endswith('music_spotify_auth_failed{mode="user"} 1')


def test_token_without_the_write_scopes_fails(pushes) -> None:
    _write(spotify_auth.token_file(), _token(scope="playlist-read-private"))
    with pytest.raises(SpotifyAuthFailed, match="no usable Spotify user token"):
        _auth().get_access_token(as_dict=False)


def test_expired_token_is_refreshed_in_place(monkeypatch, pushes) -> None:
    live = spotify_auth.token_file()
    _write(live, _token(expires_in=-10))
    auth = _auth()
    posted: list[dict] = []

    def post(url, data=None, **kwargs):
        posted.append(data)
        return _response(200, {"access_token": "at-2", "token_type": "Bearer", "expires_in": 3600,
                               "scope": SCOPES})

    monkeypatch.setattr(auth._session, "post", post)
    assert auth.get_access_token(as_dict=False) == "at-2"
    assert posted == [{"refresh_token": "rt-1", "grant_type": "refresh_token"}]
    saved = json.loads(live.read_text())
    assert saved["access_token"] == "at-2"
    assert saved["refresh_token"] == "rt-1"  # Spotify didn't rotate it: the old one is kept
    assert _mode(live) == 0o600


def test_revoked_refresh_token_fails_and_reports(monkeypatch, pushes) -> None:
    _write(spotify_auth.token_file(), _token(expires_in=-10))
    auth = _auth()
    monkeypatch.setattr(
        auth._session, "post",
        lambda *a, **k: _response(400, {"error": "invalid_grant", "error_description": "Refresh token revoked"}),
    )
    with pytest.raises(SpotifyAuthFailed, match="invalid_grant: Refresh token revoked"):
        auth.get_access_token(as_dict=False)
    assert pushes[-1][0].endswith(" 1")


def test_report_pushes_only_changes(pushes) -> None:
    spotify_auth._report(False)
    spotify_auth._report(False)
    spotify_auth._report(True)
    spotify_auth._report(True)
    spotify_auth._report(False)
    assert [body[-1] for body, _ in pushes] == ["0", "1", "0"]


# --- install on spotdl's client -----------------------------------------------


def _spotdl_client():
    from spotdl.utils.spotify import _OfficialSpotifyClient

    return _OfficialSpotifyClient.init(client_id="id", client_secret="secret", no_cache=True)


def test_app_mode_keeps_client_credentials(pushes) -> None:
    from spotipy.oauth2 import SpotifyClientCredentials

    client = _spotdl_client()
    spotify_auth.install(client)
    assert isinstance(client.auth_manager, SpotifyClientCredentials)
    assert pushes[-1][0].endswith('{mode="app"} 0')


def test_user_mode_swaps_the_auth_manager_and_seeds(monkeypatch, pushes) -> None:
    """Guards the spotipy attributes install() relies on: spotipy asks client.auth_manager
    for a token on every request, so the swap moves every Spotify read to the user grant."""
    monkeypatch.setenv("SPOTIFY_AUTH", "user")
    _write(spotify_auth.token_seed(), _token())
    client = _spotdl_client()
    spotify_auth.install(client)
    assert isinstance(client.auth_manager, UserAuth)
    assert spotify_auth.token_file().exists()
    assert client._auth_headers() == {"Authorization": "Bearer at-1"}


def test_user_mode_seed_failure_reports_and_fails(monkeypatch, pushes) -> None:
    """A token that can't be seeded fails the call as an auth failure, so the metric (and
    MusicSpotifyAuthFailed) says so; a bare OSError would only fail the flow run."""
    monkeypatch.setenv("SPOTIFY_AUTH", "user")
    _write(spotify_auth.token_seed(), _token())
    monkeypatch.setattr(spotify_auth, "write_private", _raise_permission)
    with pytest.raises(SpotifyAuthFailed, match="cannot seed"):
        spotify_auth.install(_spotdl_client())
    assert pushes and "music_spotify_auth_failed" in pushes[-1][0] and pushes[-1][0].rstrip().endswith(" 1")


def _raise_permission(path, data):
    raise PermissionError(f"refusing to write a token into {path.parent}")


# --- a client of its own (the two-way sync's checks) ---------------------------


def test_user_client_refuses_without_the_user_token(pushes) -> None:
    with pytest.raises(SpotifyAuthFailed, match="SPOTIFY_AUTH is app"):
        spotify_auth.user_client()


def test_user_client_uses_the_user_token_and_fails_fast(monkeypatch, pushes) -> None:
    from music_fetch import spotify_limit

    monkeypatch.setenv("SPOTIFY_AUTH", "user")
    monkeypatch.setattr(spotify_limit, "_load", lambda: None)
    _write(spotify_auth.token_seed(), _token())
    client = spotify_auth.user_client()
    assert isinstance(client.auth_manager, UserAuth)
    assert client._auth_headers() == {"Authorization": "Bearer at-1"}
    assert isinstance(client._session.get_adapter("https://api.spotify.com/"), spotify_limit.FailFastAdapter)
