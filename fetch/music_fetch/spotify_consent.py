"""music-spotify-consent: get the Spotify user token the pipeline reads with (homelab#2361).

Runs on the operator's workstation, where the browser is, never in the cluster:

    just spotify-consent

It prints the consent URL, waits on the loopback redirect (``REDIRECT_URI``, registered on
the Spotify app), trades the code for a token with the four playlist scopes, reads ``/me``
once to show which account consented, and writes the token 0600 to ``--out`` in the format
the pipeline's token file uses. The token is a write credential to that Spotify account: it
is never printed. Seal it into ``music-pipeline-spotify-token`` (homelab
``docs/media/runbook-spotify-reconsent.md``), then delete the file.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

import requests

from music_fetch.spotify_auth import REDIRECT_URI, SCOPES, TOKEN_TIMEOUT_SECONDS, TokenFile


def _consent(client_id: str, client_secret: str, out: Path) -> dict:
    from spotipy.oauth2 import SpotifyOAuth  # noqa: PLC0415

    class Consent(SpotifyOAuth):
        def _open_auth_url(self):
            # In a container no browser opens, and spotipy would only log the URL.
            print(f"Open this URL in the workstation's browser and approve:\n\n  {self.get_authorize_url()}\n")

    auth = Consent(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=REDIRECT_URI,
        scope=SCOPES,
        state=secrets.token_urlsafe(16),
        cache_handler=TokenFile(out),
        open_browser=True,  # spotipy's switch for the loopback listener, not a browser here
        requests_timeout=TOKEN_TIMEOUT_SECONDS,
        show_dialog=True,  # always show the account, so the right one consents
    )
    # check_cache=False: always a new consent, never a token already in --out.
    auth.get_access_token(as_dict=False, check_cache=False)
    token = TokenFile(out).get_cached_token()
    if not token or not token.get("refresh_token"):
        sys.exit("consent failed: Spotify returned no refresh token")
    return token


def main(argv: list[str] | None = None) -> None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    # Never a shared /tmp: another user could have planted the directory or a symlink in it.
    default_out = Path(runtime) / "music-spotify" / "token.json" if runtime else None
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out", type=Path, default=default_out,
        help="token file, in a directory only you can write (default $XDG_RUNTIME_DIR/music-spotify/token.json)",
    )
    args = parser.parse_args(argv)
    if args.out is None:
        sys.exit("XDG_RUNTIME_DIR is not set: pass --out in a directory only you can write")

    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET must be set (op run --env-file .env.tpl)")

    print(f"Redirect URI (registered on the Spotify app): {REDIRECT_URI}")
    token = _consent(client_id, client_secret, args.out)
    me = requests.get(
        "https://api.spotify.com/v1/me",
        headers={"Authorization": f"Bearer {token['access_token']}"},
        timeout=TOKEN_TIMEOUT_SECONDS,
    )
    who = me.json().get("id", "?") if me.ok else f"unknown (/me answered HTTP {me.status_code})"
    print(f"Consent OK for Spotify account {who}, scopes: {token.get('scope')}")
    print(f"Token written 0600 to {args.out}. Seal it, then delete the file.")


if __name__ == "__main__":
    main()
