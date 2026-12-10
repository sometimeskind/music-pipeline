"""The pipeline's Postgres database, ``music`` (homelab#2413).

One database for all of the pipeline's own state: the event store
(:mod:`music_fetch.events`), the album and playlist stores and the other former
JSON dot files (:mod:`music_fetch.state`, homelab#2410), and later the request
and Later tables (homelab#2478).  beets' library stays SQLite: beets has no
Postgres backend.

``MUSIC_DATABASE_URL`` names it (a libpq URL).  Unset, :func:`configured` is
false and the event store records nothing, which is how tests, ``just fetch``
and a pod without the secret run.

The pipeline owns its schema.  :data:`MIGRATIONS` is append-only: migration *n*
is ``MIGRATIONS[n - 1]``, and :func:`connect` applies the ones a database lacks,
under an advisory lock and in one transaction, so processes starting together
(the service, a CLI the MCP queue runs, the beets plugin) migrate it once.
Never edit a shipped migration; add one.  Keep each additive (new tables,
nullable columns, a wider or dropped CHECK), so the previous image still runs against the
newer schema: that is the rollback path.
"""

from __future__ import annotations

import logging
import os

import psycopg

from music_fetch import event_kinds

logger = logging.getLogger(__name__)

ENV = "MUSIC_DATABASE_URL"
# Seconds a connection attempt may take.  Event writes are best-effort, and an
# import must not stall long on a database that is down.
CONNECT_TIMEOUT = 3
# pg_advisory_xact_lock key that serialises migrations.  The only other advisory lock is a
# recorded recheck run's (music_scan.recheck_runs), in the two-key space, so they never meet.
_MIGRATION_LOCK = 2413

# The kinds of event: the registry's (homelab#2618).  The database no longer
# checks them (migration 23), so a new kind needs no migration.
EVENT_KINDS = tuple(event_kinds.KINDS)

MIGRATIONS: list[str] = [
    # 1: the event store.  Album-scoped events carry both keys: the Spotify album
    # ID the album store is keyed by today, and the MusicBrainz release group it
    # is rekeyed to in homelab#2410 (null until an import resolves it), so an
    # album's history survives the rekey without a migration of its own.
    """
    CREATE TABLE events (
        id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        at               timestamptz NOT NULL DEFAULT now(),
        kind             text NOT NULL CONSTRAINT events_kind_check CHECK (kind IN (
                             'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
                             'retire', 'local', 'merge', 'clash', 'mixed',
                             'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
                             'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved')),
        source           text NOT NULL,
        spotify_album_id text,
        release_group    uuid,
        item_id          integer,
        caller           text,
        job_id           text,
        message          text NOT NULL,
        data             jsonb NOT NULL DEFAULT '{}'::jsonb
    );
    CREATE INDEX events_at ON events (at);
    CREATE INDEX events_kind_at ON events (kind, at);
    CREATE INDEX events_spotify_album_at ON events (spotify_album_id, at) WHERE spotify_album_id IS NOT NULL;
    CREATE INDEX events_release_group_at ON events (release_group, at) WHERE release_group IS NOT NULL;
    """,
    # 2: two more kinds, filled and wrong_version (a wider CHECK, so the previous image still writes).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version'));
    """,
    # 3: the moved kind (a wider CHECK again).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved'));
    """,
    # 4: the pipeline's own state, moved off the JSON dot files (homelab#2410,
    # read and written through music_fetch.state).  An album row is keyed by its
    # MusicBrainz release group; a row whose release group is not known yet has
    # none, and ``unresolved`` says why (a flag, not a provisional key).
    # album_refs maps every Spotify album ID (and a local album's
    # ``artist/name``) to its row: two Spotify editions of one release group are
    # one row with two refs.
    """
    CREATE TABLE albums (
        id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        release_group    uuid UNIQUE,
        unresolved       text CONSTRAINT albums_unresolved_check CHECK (unresolved IN (
                             'pending', 'no-match', 'conflict', 'in-flight')),
        spotify_album_id text,
        status           text NOT NULL CONSTRAINT albums_status_check CHECK (status IN (
                             'wanted', 'dry-run', 'grabbed', 'missing', 'have', 'imported',
                             'failed', 'fallback', 'filled')),
        origin           text NOT NULL DEFAULT 'album' CONSTRAINT albums_origin_check CHECK (origin IN (
                             'album', 'wants', 'library')),
        mixed            boolean NOT NULL DEFAULT false,
        data             jsonb NOT NULL DEFAULT '{}'::jsonb,
        updated_at       timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT albums_resolved_check CHECK ((release_group IS NULL) = (unresolved IS NOT NULL))
    );
    CREATE INDEX albums_status ON albums (status);
    CREATE INDEX albums_unresolved ON albums (unresolved) WHERE unresolved IS NOT NULL;
    CREATE TABLE album_refs (
        ref      text PRIMARY KEY,
        album_id bigint NOT NULL REFERENCES albums (id) ON DELETE CASCADE,
        kind     text NOT NULL CONSTRAINT album_refs_kind_check CHECK (kind IN ('spotify', 'name'))
    );
    CREATE INDEX album_refs_album ON album_refs (album_id);
    CREATE TABLE album_playlists (
        playlist text PRIMARY KEY,
        data     jsonb NOT NULL DEFAULT '{}'::jsonb
    );
    CREATE TABLE indexer_use (
        at   timestamptz NOT NULL,
        kind text NOT NULL CONSTRAINT indexer_use_kind_check CHECK (kind IN ('hit', 'grab', 'reimport'))
    );
    CREATE INDEX indexer_use_at ON indexer_use (at);
    CREATE TABLE playlist_stores (
        playlist   text PRIMARY KEY,
        source     text NOT NULL DEFAULT '',
        updated_at timestamptz NOT NULL DEFAULT now(),
        entries    jsonb NOT NULL
    );
    CREATE TABLE spotdl_failures (
        url   text PRIMARY KEY,
        entry jsonb NOT NULL
    );
    CREATE TABLE kv (
        name       text NOT NULL,
        key        text NOT NULL DEFAULT '',
        value      jsonb NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (name, key)
    );
    """,
    # 5: search overrides, holds and track pins, moved off the ConfigMap
    # (homelab#2484, read and written through music_fetch.overrides).  An
    # override or hold names its album's row, not a release group: most rows
    # have none until their import, and those are the albums that need an
    # override.  ``refs`` keeps the row's refs (Spotify album IDs, names, its
    # release group) as of the last save, so an override whose row is deleted
    # (a merge's loser, an album that left its playlist) re-attaches to the row
    # that next carries one of them.  A pin names a track by Spotify track ID
    # (what spotdl matches), with its ISRC when known.
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared'));
    CREATE TABLE album_overrides (
        id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        kind     text NOT NULL CONSTRAINT album_overrides_kind_check CHECK (kind IN ('search', 'hold')),
        album_id bigint REFERENCES albums (id) ON DELETE SET NULL,
        refs     text[] NOT NULL,
        words    text,
        reason   text NOT NULL DEFAULT '',
        set_by   text NOT NULL,
        set_at   timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT album_overrides_words_check CHECK ((kind = 'search') = (words IS NOT NULL))
    );
    CREATE UNIQUE INDEX album_overrides_album_kind ON album_overrides (album_id, kind) WHERE album_id IS NOT NULL;
    CREATE TABLE track_pins (
        id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        spotify_track_id text UNIQUE,
        isrc             text,
        url              text NOT NULL,
        label            text NOT NULL DEFAULT '',
        reason           text NOT NULL DEFAULT '',
        set_by           text NOT NULL,
        set_at           timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT track_pins_track_check CHECK (spotify_track_id IS NOT NULL OR isrc IS NOT NULL)
    );
    """,
    # 6: the refs of every deleted album row (homelab#2478).  Once an album's
    # key is its row id, beets stamps that id on its imported items
    # (``album_record``); when the row goes (a merge's loser, an album that
    # left its playlists) its items still carry the id, and find the row that
    # holds one of these refs now (music_scan.restamp), as an override does.
    """
    CREATE TABLE album_rows_gone (
        id      bigint PRIMARY KEY,
        refs    text[] NOT NULL,
        gone_at timestamptz NOT NULL DEFAULT now()
    );
    """,
    # 7: album requests (homelab#2478 stage 2, read and written through
    # music_fetch.album_requests).  A request names a MusicBrainz release group;
    # the album tick gives it an albums row with origin 'request', or upgrades
    # the row that has the release group already.  The request finds its row by
    # release group (unique on both tables), so it holds no row id for a merge
    # to change.  ``tracks`` is the tracklist read from MusicBrainz when it was
    # requested, as album mode's track entries, from ``tracklist_release``: the
    # preferred release, else one with the release group's most common track
    # count.  ``data`` holds the album's year, type and length.
    """
    ALTER TABLE albums DROP CONSTRAINT albums_origin_check;
    ALTER TABLE albums ADD CONSTRAINT albums_origin_check CHECK (origin IN ('album', 'wants', 'library', 'request'));
    CREATE TABLE album_requests (
        id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        release_group     uuid NOT NULL UNIQUE,
        preferred_release uuid,
        tracklist_release uuid NOT NULL,
        artist            text NOT NULL,
        name              text NOT NULL,
        data              jsonb NOT NULL DEFAULT '{}'::jsonb,
        tracks            jsonb NOT NULL,
        requested_by      text NOT NULL,
        requested_at      timestamptz NOT NULL DEFAULT now()
    );
    """,
    # 8: the Later queue (homelab#2478 stage 2, read and written through
    # music_fetch.later_queue).  One row per album on Later, by release group:
    # ``available_at`` is when the library first held it whole (null while it
    # is pending), and the .m3u lists the available ones in that order, so an
    # album that arrives late joins the end.  ``id`` breaks ties: one call
    # adds several albums at one now().
    """
    CREATE TABLE later_queue (
        id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        release_group uuid NOT NULL UNIQUE,
        added_at      timestamptz NOT NULL DEFAULT now(),
        available_at  timestamptz
    );
    """,
    # 9: a Later album with no release group yet (homelab#2478 stage 3): the
    # cutover queues every album on the later playlist, and some rows have none
    # until an import or a MusicBrainz lookup gives them one.  Such an entry
    # names its album by ``ref``, one of its album_refs (its primary Spotify
    # album ID), which follows the album through a merge; the regen sets its
    # release group once the row has one, and keeps the ref.
    """
    ALTER TABLE later_queue ALTER COLUMN release_group DROP NOT NULL;
    ALTER TABLE later_queue ADD COLUMN ref text UNIQUE;
    ALTER TABLE later_queue ADD CONSTRAINT later_queue_named_check
        CHECK (release_group IS NOT NULL OR ref IS NOT NULL);
    """,
    # 10: the state_edited kind (homelab#2503, music-state).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited'));
    """,
    # 11: the recording_replaced kind (homelab#2543, music-mb-fingerprint --recheck).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced'));
    """,
    # 12: long maintenance runs (homelab#2553).  A run's checkpoint (how far it
    # has got, its counts) and a recheck run's findings, so a run resumes after
    # a restart and its apply works from the findings by run ID.  Only
    # music_scan.recheck_runs reads or writes them; an older image ignores both.
    """
    CREATE TABLE long_runs (
        run_id      text PRIMARY KEY,
        tool        text NOT NULL,
        args        jsonb NOT NULL DEFAULT '{}',
        status      text NOT NULL CHECK (status IN ('running', 'done', 'failed')),
        position    integer NOT NULL DEFAULT 0,
        cursor      bigint,
        total       integer,
        counts      jsonb NOT NULL DEFAULT '{}',
        caller      text,
        job_id      text,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz
    );
    CREATE TABLE recheck_findings (
        run_id         text NOT NULL REFERENCES long_runs (run_id) ON DELETE CASCADE,
        item_id        integer NOT NULL,
        guess          text NOT NULL,
        replacement    text,
        found          jsonb NOT NULL,
        keeper         boolean NOT NULL DEFAULT false,
        file_path      text,
        file_size      bigint,
        file_mtime_ns  bigint,
        outcome        text CHECK (outcome IN ('replaced', 'skipped')),
        outcome_reason text,
        outcome_at     timestamptz,
        outcome_job    text,
        PRIMARY KEY (run_id, item_id)
    );
    """,
    # 13: the album_dropped and recording_refreshed kinds (homelab#2544).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed'));
    """,
    # 14: the fallback_deferred kind (homelab#2478).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred'));
    """,
    # 15: the reset, requeued, replaced, search_miss, status_changed, album_queued and
    # album_merged kinds (homelab#2590).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged'));
    """,
    # 16: the imported and retitled kinds (homelab#2590).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled'));
    """,
    # 17: the recording_set kind (homelab#2583).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled', 'recording_set'));
    """,
    # 18: the recording_filled kind (homelab#2589).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled', 'recording_set', 'recording_filled'));
    """,
    # 19: the merged_releases kind (homelab#2601).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled', 'recording_set', 'recording_filled',
        'merged_releases'));
    """,
    # 20: the retagged, restamped, purged, claimed and id_linked kinds (homelab#2590).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled', 'recording_set', 'recording_filled',
        'merged_releases',
        'retagged', 'restamped', 'purged', 'claimed', 'id_linked'));
    """,
    # 21: the playlist_deleted, later_resolved and later_available kinds (homelab#2590).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled', 'recording_set', 'recording_filled',
        'merged_releases',
        'retagged', 'restamped', 'purged', 'claimed', 'id_linked',
        'playlist_deleted', 'later_resolved', 'later_available'));
    """,
    # 22: the playlist_entry_added and playlist_entry_removed kinds (homelab#2361).
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    ALTER TABLE events ADD CONSTRAINT events_kind_check CHECK (kind IN (
        'import_done', 'import_wrong', 'import_incomplete', 'import_lost',
        'retire', 'local', 'merge', 'clash', 'mixed',
        'grab', 'autoreset', 'fallback', 'failure', 'reject', 'mcp_job',
        'album_requested', 'later_added', 'later_removed', 'spotify_id_resolved',
        'filled', 'wrong_version', 'moved', 'override_set', 'override_cleared',
        'state_edited', 'recording_replaced', 'album_dropped', 'recording_refreshed',
        'fallback_deferred', 'reset', 'requeued', 'replaced', 'search_miss', 'status_changed',
        'album_queued', 'album_merged', 'imported', 'retitled', 'recording_set', 'recording_filled',
        'merged_releases',
        'retagged', 'restamped', 'purged', 'claimed', 'id_linked',
        'playlist_deleted', 'later_resolved', 'later_available',
        'playlist_entry_added', 'playlist_entry_removed'));
    """,
    # 23: event kinds are validated in code, not by the database (homelab#2618): the CHECK
    # every new kind widened goes.  Additive for an older image, which never re-adds it.
    """
    ALTER TABLE events DROP CONSTRAINT events_kind_check;
    """,
    # 24: the two-way playlist sync's state (homelab#2361), read and written through
    # music_fetch.state.  One playlist_sync row per playlist the sync holds a snapshot of,
    # and the snapshot itself: what its Navidrome playlist held at the end of the last
    # applied cycle, one row per beets item with the Navidrome song (media file ID) that
    # held it (null for an item the cycle's own write adds).  A set: an item is in it
    # once.  Phases 4 and 5 add the binding and breaker columns to playlist_sync.
    """
    CREATE TABLE playlist_sync (
        playlist    text PRIMARY KEY,
        snapshot_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE playlist_sync_snapshot (
        playlist text NOT NULL REFERENCES playlist_sync (playlist) ON DELETE CASCADE,
        item     integer NOT NULL,
        song     text,
        PRIMARY KEY (playlist, item)
    );
    """,
    # 25: drop the two-way sync's first snapshots (homelab#2742).  They were taken by
    # exact path, so of two files whose paths differ only in case a playlist held the
    # twin, not its view's item, and the snapshot lacks the view's item.  The sync is
    # dry-run only, so they are report state: the next cycle takes them again with
    # Navidrome's case-insensitive matching.  An older image retakes them its own way.
    """
    DELETE FROM playlist_sync;
    """,
    # 26: the two-way sync's binding (homelab#2361, phase 4).  A playlist the sync has cut
    # over is bound to the Navidrome playlist it created, by that playlist's ID (null until
    # it is created): state 'cutting' while the cutover runs, 'bound' from its end, when
    # bound_at is stamped.  A bound row outlives the playlist's coverage and drops only its
    # snapshot, so snapshot_at goes nullable: null is a row without a snapshot (an empty
    # snapshot is a stamped row with no item rows).  Additive: an older image ignores the
    # columns, and no row has a state until phase 4's cutover runs.
    """
    ALTER TABLE playlist_sync
        ALTER COLUMN snapshot_at DROP NOT NULL,
        ADD COLUMN navidrome_id text,
        ADD COLUMN bound_at timestamptz,
        ADD COLUMN state text CHECK (state IN ('cutting', 'bound')),
        ADD CONSTRAINT playlist_sync_bound_check
            CHECK (state IS DISTINCT FROM 'bound' OR (navidrome_id IS NOT NULL AND bound_at IS NOT NULL));
    """,
    # 27: when a cutover began (homelab#2361, phase 4), stamped with the 'cutting' state.
    # A cutover that crashed between creating its Navidrome playlist and recording the ID
    # adopts the one playlist of that name created since; a cutting row stuck for long is
    # an alert.  Additive: an older image ignores it.
    """
    ALTER TABLE playlist_sync ADD COLUMN cut_at timestamptz;
    """,
]


def configured() -> bool:
    return bool(os.environ.get(ENV))


def connect(url: str | None = None) -> psycopg.Connection:
    """An autocommit connection to the pipeline's database, migrated to the latest schema."""
    conn = psycopg.connect(url or os.environ[ENV], autocommit=True, connect_timeout=CONNECT_TIMEOUT,
                           application_name="music-pipeline")
    try:
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def migrate(conn: psycopg.Connection) -> int:
    """Apply the migrations *conn*'s database lacks; returns its schema version."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        row = conn.execute("SELECT coalesce(max(version), 0) FROM schema_migrations").fetchone()
        current = row[0] if row else 0
        if current > len(MIGRATIONS):
            # A newer image migrated it; this one (a rollback) runs on the tables it knows.
            logger.warning("music database is at schema %d, this image knows %d", current, len(MIGRATIONS))
            return current
        for version, sql in enumerate(MIGRATIONS[current:], start=current + 1):
            conn.execute(sql)
            conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            logger.info("music database migrated to schema %d", version)
        return max(current, len(MIGRATIONS))
