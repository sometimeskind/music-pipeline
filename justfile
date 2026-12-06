# Run the test suite in a dev container (never pushed to registry), against a throwaway
# Postgres: the state is the music database's, so the tests need one (homelab#2502).
# --network=host: build container shares host network stack so systemd-resolved DNS works
test:
    docker build --network=host --target dev -f service/Dockerfile -t music-pipeline-service:dev .
    sh scripts/test-postgres.sh music-pipeline-service:dev

# Run the MCP adapter's tests, including its contract test against the real pipeline API
test-mcp:
    docker build --network=host --target dev -f service/Dockerfile -t music-pipeline-service:dev .
    sh scripts/test-postgres.sh -v "$PWD":/src:ro music-pipeline-service:dev sh /src/mcp/test.sh

# Build the MCP adapter image (ghcr.io/sometimeskind/music-mcp)
build-mcp:
    docker build --target prod -t music-mcp:local mcp/

# Consent to the Spotify user token (homelab#2361), on the workstation: prints the consent URL,
# waits on the loopback redirect and writes the token 0600 to $XDG_RUNTIME_DIR (tmpfs), never
# printing it. Runs from .venv, not a container, so the file is yours and the redirect reaches it.
# Seal it per homelab's docs/media/runbook-spotify-reconsent.md, then delete it.
# --no-masking: op run would print the client ID inside the consent URL as
# <concealed by 1Password>, and Spotify refuses the cut URL ("response_type must be code").
# The script prints neither the client secret nor the token.
spotify-consent:
    [ -d .venv ] || python3 -m venv .venv
    .venv/bin/pip install -q 'spotipy>=2.26,<3' requests
    op run --no-masking --env-file .env.tpl -- env PYTHONPATH=fetch .venv/bin/python -u -m music_fetch.spotify_consent

# Build the unified service image
build:
    docker build -f service/Dockerfile -t music-pipeline:local .

# Run container integration tests against the current GHCR image (no auth needed)
# Override the image with: SCAN_IMAGE=music-pipeline-scan:local just test-integration
test-integration:
    [ -d .venv ] || python3 -m venv .venv
    .venv/bin/pip install -q -r tests/requirements.txt
    .venv/bin/pytest tests/ -m "not auth" -v

# Run service integration tests (no auth needed)
# Override the image with: SERVICE_IMAGE=music-pipeline:local just test-service
test-service:
    [ -d .venv ] || python3 -m venv .venv
    .venv/bin/pip install -q -r tests/requirements.txt
    .venv/bin/pytest tests/test_service_*.py -m "not auth" -v

# Run auth-required integration tests (local only; requires Spotify credentials via 1Password)
# Set TEST_PLAYLIST_URL to a small playlist before running: export TEST_PLAYLIST_URL=https://...
test-auth:
    [ -d .venv ] || python3 -m venv .venv
    .venv/bin/pip install -q -r tests/requirements.txt
    op run --env-file .env.tpl -- .venv/bin/pytest tests/ -m auth -v

# Install git hooks (run once after cloning)
hooks:
    git config core.hooksPath .githooks

# Run spotdl sync (fetch via service container)
fetch:
    op run --env-file .env.tpl -- docker compose run --rm service music-ingest

# Run a local scan
scan:
    docker compose run --rm service music-scan

# Run full ingest
sync:
    just fetch && just scan

# Show the tracks in the spotdl backoff (backed off after a 'no source found' or a download error)
list-failures:
    docker compose run --rm service music-state backoff

# Export YouTube Premium cookies from Firefox and save to cookies.txt
# Sign in to music.youtube.com in Firefox first
cookies:
    python3 scripts/export-cookies.py

# Clear the spotdl backoff — all backed-off tracks will be retried on the next run
clear-failures:
    docker compose run --rm service music-state clear-backoff --apply
# Clear the spotdl backoff in the k8s deployment (see #151, homelab#2503) — all backed-off tracks will be retried on the next run
clear-failures-k8s:
    kubectl -n music exec deploy/music-pipeline -c music-pipeline -- music-state clear-backoff --apply

# One-time migration (issue #117): copy source= → sources= for all beets items.
# IMPORTANT: deploy new code first, then run this. Safe to re-run.
migrate-sources:
    kubectl exec -n music $(kubectl get pods -n music -l app=music-pipeline -o jsonpath='{.items[0].metadata.name}') -- python3 -c "from beets.library import Library; lib = Library('/root/.config/beets/library.db', '/root/Music/library'); items = list(lib.items('source:')); print(f'Migrating {len(items)} items'); [item.__setitem__('sources', item.get('source') or '') or item.__setitem__('source', '') or item.store() for item in items]; lib._close(); print('Migration complete.')"

# Dump beets DB and export JSON from the container
backup:
    docker compose run --rm service sh -c "beet export > /root/.config/beets/library-export.json"
    docker compose run --rm service sh -c "sqlite3 /root/.config/beets/library.db .dump > /root/.config/beets/library-dump.sql"
