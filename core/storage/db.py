"""Async-safe SQLite database layer with single-writer serialization and v1..v10 migrations.

Design guarantees:
- Zero module-level connections or import-time disk side effects.
- Every connection configures ``journal_mode=WAL``, ``synchronous=NORMAL``,
  ``foreign_keys=ON``, and ``busy_timeout=15000``.
- All SQLite calls execute on a dedicated single-thread ``ThreadPoolExecutor(max_workers=1)``
  reusing a single connection owned exclusively by that thread — eliminating event-loop
  blocking and ``database is locked`` self-deadlocks with zero external dependencies.
- Clean sequential migrations from v0/v1..v9 to v10, preserving 100% of production v9 data
  and idempotently importing legacy JSON state files without risking data loss on transient
  read failures.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from core.domain.errors import StorageError, UnsupportedSchemaVersionError

logger = logging.getLogger("cs2_results.storage.db")

SCHEMA_VERSION = 10

_T = TypeVar("_T")


def group_id_from_umo(unified_msg_origin: str) -> int:
    """Extract positive integer QQ group_id from an AstrBot UMO or ``group:<id>`` token."""
    raw = str(unified_msg_origin or "").strip()
    if not raw:
        return 0
    if raw.startswith("group:"):
        tail = raw.split(":", 1)[1].strip()
        try:
            gid = int(tail)
            return gid if gid > 0 else 0
        except ValueError:
            return 0
    parts = raw.split(":", 2)
    if len(parts) != 3 or parts[1].casefold() != "groupmessage":
        return 0
    try:
        gid = int(parts[2])
        return gid if gid > 0 else 0
    except (TypeError, ValueError):
        return 0


def _classify_legacy_delivery(match_id: str, map_key: str) -> tuple[str, str, str, str]:
    """Map v9 ``(match_id, map_key)`` onto v10 ``(kind, batch_key, entity_id, sub_key)``."""
    mid = str(match_id or "").strip()
    mkey = str(map_key or "").strip()
    if mid.startswith("morning_"):
        return "morning", f"morning:{mid}:{mkey}", mid, mkey
    if mid.startswith("event:"):
        eid = mid.split(":", 1)[1].strip()
        if mkey == "finale":
            return "finale", f"finale:{eid}:finale", eid, "finale"
        if mkey.startswith("stage:"):
            skey = mkey.split(":", 1)[1].strip()
            return "major_stage", f"major_stage:{eid}:{skey}", eid, skey
        return "finale", f"finale:{eid}:{mkey}", eid, mkey
    if mkey == "start":
        return "start", f"start:{mid}:start", mid, "start"
    return "map", f"map:{mid}:{mkey}", mid, mkey


def _is_legacy_mute_expired(last_error: str | None) -> bool:
    text = str(last_error or "")
    return "持续禁言超过" in text or "已过时" in text


def _configure_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def _database_version(conn: sqlite3.Connection) -> int:
    metadata_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metadata'"
    ).fetchone()
    if not metadata_exists:
        other_tables = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            """
        ).fetchall()
        if other_tables:
            raise StorageError("状态库存在未标记版本的表，拒绝自动覆盖")
        return 0
    row = conn.execute("SELECT value FROM metadata WHERE key = 'schema_version'").fetchone()
    if not row:
        raise StorageError("状态库缺少 schema_version")
    try:
        version = int(row["value"])
    except (TypeError, ValueError) as exc:
        raise StorageError("状态库 schema_version 无效") from exc
    if version < 1:
        raise StorageError(f"不支持的状态库版本: {version}")
    return version


def _exec_statements(conn: sqlite3.Connection, statements: list[str]) -> None:
    """Execute DDL/DML statements atomically inside a single ``BEGIN IMMEDIATE`` transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in statements:
            cleaned = stmt.strip()
            if cleaned:
                conn.execute(cleaned)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise


def _create_schema_v2(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE subscriptions (
                group_id INTEGER PRIMARY KEY,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """,
            """
            CREATE TABLE delivery_batches (
                match_id TEXT NOT NULL,
                map_key TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                payload_path TEXT,
                payload_sha256 TEXT,
                payload_size INTEGER CHECK (payload_size IS NULL OR payload_size >= 0),
                payload_updated_at REAL,
                PRIMARY KEY (match_id, map_key)
            )
            """,
            """
            CREATE TABLE deliveries (
                match_id TEXT NOT NULL,
                map_key TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sent', 'retry', 'dead', 'cancelled')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                last_error TEXT,
                next_retry_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                sent_at REAL,
                cancelled_at REAL,
                claim_owner TEXT,
                claim_until REAL,
                PRIMARY KEY (match_id, map_key, group_id),
                FOREIGN KEY (match_id, map_key)
                    REFERENCES delivery_batches(match_id, map_key)
                    ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX idx_deliveries_due
                ON deliveries(status, next_retry_at, claim_until, match_id, map_key)
            """,
            """
            CREATE INDEX idx_delivery_batches_updated
                ON delivery_batches(updated_at)
            """,
            "INSERT INTO metadata(key, value) VALUES ('schema_version', '2')",
        ],
    )


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            "ALTER TABLE delivery_batches ADD COLUMN updated_at REAL",
            "ALTER TABLE delivery_batches ADD COLUMN payload_path TEXT",
            "ALTER TABLE delivery_batches ADD COLUMN payload_sha256 TEXT",
            "ALTER TABLE delivery_batches ADD COLUMN payload_size INTEGER",
            "ALTER TABLE delivery_batches ADD COLUMN payload_updated_at REAL",
            "UPDATE delivery_batches SET updated_at = created_at WHERE updated_at IS NULL",
            "DROP INDEX IF EXISTS idx_deliveries_due",
            "ALTER TABLE deliveries RENAME TO deliveries_v1",
            """
            CREATE TABLE deliveries (
                match_id TEXT NOT NULL,
                map_key TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sent', 'retry', 'dead', 'cancelled')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                last_error TEXT,
                next_retry_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                sent_at REAL,
                cancelled_at REAL,
                claim_owner TEXT,
                claim_until REAL,
                PRIMARY KEY (match_id, map_key, group_id),
                FOREIGN KEY (match_id, map_key)
                    REFERENCES delivery_batches(match_id, map_key)
                    ON DELETE CASCADE
            )
            """,
            """
            INSERT INTO deliveries(
                match_id, map_key, group_id, status, attempts, last_error,
                next_retry_at, created_at, updated_at, sent_at
            )
            SELECT match_id, map_key, group_id, status, attempts, last_error,
                   next_retry_at, created_at, updated_at, sent_at
            FROM deliveries_v1
            """,
            "DROP TABLE deliveries_v1",
            """
            CREATE INDEX idx_deliveries_due
                ON deliveries(status, next_retry_at, claim_until, match_id, map_key)
            """,
            """
            CREATE INDEX idx_delivery_batches_updated
                ON delivery_batches(updated_at)
            """,
            "UPDATE metadata SET value = '2' WHERE key = 'schema_version' AND value = '1'",
        ],
    )


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            "ALTER TABLE deliveries ADD COLUMN mentions TEXT",
            """
            CREATE TABLE subscription_targets (
                group_id    INTEGER NOT NULL,
                qq_user_id  INTEGER NOT NULL,
                kind        TEXT NOT NULL CHECK (kind IN ('team', 'player')),
                target_key  TEXT NOT NULL,
                display     TEXT NOT NULL,
                created_at  REAL NOT NULL,
                PRIMARY KEY (group_id, qq_user_id, kind, target_key)
            )
            """,
            "CREATE INDEX idx_sub_targets_match ON subscription_targets(kind, target_key)",
            """
            CREATE TABLE player_team_cache (
                player_id   TEXT PRIMARY KEY,
                nick        TEXT NOT NULL,
                team        TEXT,
                team_key    TEXT,
                updated_at  REAL NOT NULL
            )
            """,
            "UPDATE metadata SET value = '3' WHERE key = 'schema_version' AND value = '2'",
        ],
    )


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE team_index (
                team_key    TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                team_id     TEXT,
                rank        INTEGER,
                updated_at  REAL NOT NULL
            )
            """,
            "UPDATE metadata SET value = '4' WHERE key = 'schema_version' AND value = '3'",
        ],
    )


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE vrs_ranking (
                team_key    TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                team_id     TEXT,
                rank        INTEGER,
                points      INTEGER,
                region      TEXT,
                source      TEXT NOT NULL DEFAULT 'ranking',
                updated_at  REAL NOT NULL
            )
            """,
            "UPDATE metadata SET value = '5' WHERE key = 'schema_version' AND value = '4'",
        ],
    )


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            "ALTER TABLE delivery_batches ADD COLUMN payload_kind TEXT NOT NULL DEFAULT 'image'",
            """
            CREATE TABLE news_deliveries (
                guid                TEXT NOT NULL,
                unified_msg_origin  TEXT NOT NULL,
                group_id            INTEGER NOT NULL DEFAULT 0,
                status              TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sent', 'retry', 'dead', 'cancelled')),
                attempts            INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                last_error          TEXT,
                next_retry_at       REAL,
                created_at          REAL NOT NULL,
                updated_at          REAL NOT NULL,
                sent_at             REAL,
                cancelled_at        REAL,
                claim_owner         TEXT,
                claim_until         REAL,
                mentions            TEXT,
                PRIMARY KEY (guid, unified_msg_origin)
            )
            """,
            """
            CREATE INDEX idx_news_deliveries_due
                ON news_deliveries(status, next_retry_at, claim_until, created_at)
            """,
            """
            CREATE INDEX idx_news_deliveries_umo
                ON news_deliveries(unified_msg_origin, status)
            """,
            "UPDATE metadata SET value = '6' WHERE key = 'schema_version' AND value = '5'",
        ],
    )


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            "ALTER TABLE team_index ADD COLUMN logo_url TEXT",
            "ALTER TABLE team_index ADD COLUMN rank_change TEXT",
            "ALTER TABLE team_index ADD COLUMN country TEXT",
            "ALTER TABLE vrs_ranking ADD COLUMN logo_url TEXT",
            "ALTER TABLE vrs_ranking ADD COLUMN country TEXT",
            "UPDATE metadata SET value = '7' WHERE key = 'schema_version' AND value = '6'",
        ],
    )


def _migrate_v7_to_v8(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            "ALTER TABLE subscriptions ADD COLUMN mode TEXT NOT NULL DEFAULT 'full'",
            "ALTER TABLE subscriptions ADD COLUMN mute_enabled INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE subscriptions ADD COLUMN mute_start TEXT DEFAULT '23:00'",
            "ALTER TABLE subscriptions ADD COLUMN mute_end TEXT DEFAULT '08:00'",
            "ALTER TABLE subscriptions ADD COLUMN morning_report INTEGER NOT NULL DEFAULT 1",
            """
            CREATE TABLE IF NOT EXISTS morning_reports (
                report_date TEXT PRIMARY KEY,
                pushed_at REAL NOT NULL,
                groups_count INTEGER NOT NULL DEFAULT 0
            )
            """,
            "UPDATE metadata SET value = '8' WHERE key = 'schema_version' AND value = '7'",
        ],
    )


def _migrate_v8_to_v9(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            "ALTER TABLE delivery_batches ADD COLUMN caption TEXT",
            """
            CREATE TABLE IF NOT EXISTS event_finale_pushes (
                event_id   TEXT NOT NULL,
                group_id   INTEGER NOT NULL,
                pushed_at  REAL NOT NULL,
                PRIMARY KEY (event_id, group_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS event_finale_state (
                event_id        TEXT PRIMARY KEY,
                slug            TEXT NOT NULL DEFAULT '',
                name            TEXT NOT NULL DEFAULT '',
                end_unix        INTEGER NOT NULL DEFAULT 0,
                first_ended_at  REAL,
                retry_count     INTEGER NOT NULL DEFAULT 0,
                next_check_at   REAL NOT NULL DEFAULT 0,
                finalized_at    REAL,
                updated_at      REAL NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_event_finale_due
                ON event_finale_state(finalized_at, next_check_at)
            """,
            "UPDATE metadata SET value = '9' WHERE key = 'schema_version' AND value = '8'",
        ],
    )


def _migrate_v9_to_v10(conn: sqlite3.Connection) -> None:
    """v10: full v2.0 schema — indexes, JSON-replacement tables, Major stage cache,
    team_id-keyed VRS ranking, and unified generic outbox tables."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 1. Upgrade vrs_ranking to key by team_id when available (entry_key PK)
        #    while preserving every existing v9 row and column losslessly.
        vrs_cols = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info(vrs_ranking)").fetchall()
        }
        if "entry_key" not in vrs_cols:
            conn.execute("ALTER TABLE vrs_ranking RENAME TO vrs_ranking_v9")
            conn.execute(
                """
                CREATE TABLE vrs_ranking (
                    entry_key   TEXT PRIMARY KEY,
                    team_key    TEXT NOT NULL,
                    name        TEXT NOT NULL,
                    team_id     TEXT,
                    rank        INTEGER,
                    points      INTEGER,
                    region      TEXT,
                    logo_url    TEXT,
                    country     TEXT,
                    source      TEXT NOT NULL DEFAULT 'ranking',
                    updated_at  REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO vrs_ranking(
                    entry_key, team_key, name, team_id, rank, points,
                    region, logo_url, country, source, updated_at
                )
                SELECT
                    CASE
                        WHEN team_id IS NOT NULL AND TRIM(team_id) != ''
                            THEN 'id:' || TRIM(team_id)
                        ELSE 'key:' || team_key
                    END,
                    team_key,
                    name,
                    CASE WHEN team_id IS NOT NULL AND TRIM(team_id) != ''
                        THEN TRIM(team_id) ELSE NULL END,
                    rank,
                    points,
                    region,
                    logo_url,
                    country,
                    source,
                    updated_at
                FROM vrs_ranking_v9
                ORDER BY updated_at ASC
                """
            )
            conn.execute("DROP TABLE vrs_ranking_v9")

        # 2. Missing performance indexes across core tables.
        index_ddls = [
            "CREATE INDEX IF NOT EXISTS idx_player_team_cache_team_key "
            "ON player_team_cache(team_key)",
            "CREATE INDEX IF NOT EXISTS idx_team_index_team_id ON team_index(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_team_index_rank ON team_index(rank)",
            "CREATE INDEX IF NOT EXISTS idx_vrs_ranking_team_id ON vrs_ranking(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_vrs_ranking_team_key ON vrs_ranking(team_key)",
            "CREATE INDEX IF NOT EXISTS idx_vrs_ranking_rank ON vrs_ranking(rank)",
            "CREATE INDEX IF NOT EXISTS idx_subscriptions_group_id ON subscriptions(group_id)",
        ]
        for ddl in index_ddls:
            conn.execute(ddl)

        # 3. Tables replacing all 5 legacy JSON files + 30-day Major stage cache.
        table_ddls = [
            """
            CREATE TABLE IF NOT EXISTS whitelist_events (
                event_id   TEXT PRIMARY KEY,
                slug       TEXT NOT NULL DEFAULT '',
                name       TEXT NOT NULL DEFAULT '',
                last_seen  REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_whitelist_events_last_seen "
            "ON whitelist_events(last_seen)",
            """
            CREATE TABLE IF NOT EXISTS pushed_maps (
                match_id   TEXT NOT NULL,
                map_key    TEXT NOT NULL,
                pushed_at  REAL NOT NULL,
                PRIMARY KEY (match_id, map_key)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pushed_maps_pushed_at ON pushed_maps(pushed_at)",
            """
            CREATE TABLE IF NOT EXISTS done_matches (
                match_id   TEXT PRIMARY KEY,
                done_at    REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_done_matches_done_at ON done_matches(done_at)",
            """
            CREATE TABLE IF NOT EXISTS event_logos (
                event_id   TEXT PRIMARY KEY,
                url        TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_event_logos_updated_at ON event_logos(updated_at)",
            """
            CREATE TABLE IF NOT EXISTS news_subscribers (
                unified_msg_origin TEXT PRIMARY KEY,
                group_id           INTEGER NOT NULL DEFAULT 0,
                created_at         REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_news_subscribers_group_id "
            "ON news_subscribers(group_id)",
            """
            CREATE TABLE IF NOT EXISTS news_seen_guids (
                guid     TEXT PRIMARY KEY,
                seen_at  REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_news_seen_guids_seen_at ON news_seen_guids(seen_at)",
            """
            CREATE TABLE IF NOT EXISTS news_http_cache (
                cache_key     TEXT PRIMARY KEY,
                etag          TEXT NOT NULL DEFAULT '',
                last_modified TEXT NOT NULL DEFAULT '',
                xml           TEXT NOT NULL DEFAULT '',
                updated_at    REAL NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS major_stage_cache (
                event_id        TEXT PRIMARY KEY,
                stage_key       TEXT NOT NULL DEFAULT '',
                url             TEXT NOT NULL DEFAULT '',
                html            TEXT NOT NULL DEFAULT '',
                teams_json      TEXT NOT NULL DEFAULT '[]',
                player_ids_json TEXT NOT NULL DEFAULT '[]',
                updated_at      REAL NOT NULL,
                expires_at      REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_major_stage_cache_expires "
            "ON major_stage_cache(expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_major_stage_cache_url ON major_stage_cache(url)",
            # 4. Unified generic outbox tables for all 6 kinds.
            """
            CREATE TABLE IF NOT EXISTS outbox_batches (
                batch_key          TEXT PRIMARY KEY,
                kind               TEXT NOT NULL
                    CHECK (kind IN ('map', 'start', 'morning', 'finale', 'major_stage', 'news')),
                entity_id          TEXT NOT NULL DEFAULT '',
                sub_key            TEXT NOT NULL DEFAULT '',
                created_at         REAL NOT NULL,
                updated_at         REAL NOT NULL,
                payload_path       TEXT,
                payload_sha256     TEXT,
                payload_size       INTEGER CHECK (payload_size IS NULL OR payload_size >= 0),
                payload_updated_at REAL,
                payload_kind       TEXT NOT NULL DEFAULT 'image'
                    CHECK (payload_kind IN ('image', 'text')),
                caption            TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_outbox_batches_updated ON outbox_batches(updated_at)",
            "CREATE INDEX IF NOT EXISTS idx_outbox_batches_kind "
            "ON outbox_batches(kind, updated_at)",
            """
            CREATE TABLE IF NOT EXISTS outbox_deliveries (
                batch_key     TEXT NOT NULL,
                kind          TEXT NOT NULL
                    CHECK (kind IN ('map', 'start', 'morning', 'finale', 'major_stage', 'news')),
                target_umo    TEXT NOT NULL,
                group_id      INTEGER NOT NULL DEFAULT 0,
                status        TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sent', 'retry', 'dead', 'cancelled', 'expired')),
                attempts      INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                last_error    TEXT,
                next_retry_at REAL,
                created_at    REAL NOT NULL,
                updated_at    REAL NOT NULL,
                sent_at       REAL,
                cancelled_at  REAL,
                claim_owner   TEXT,
                claim_until   REAL,
                mentions      TEXT,
                PRIMARY KEY (batch_key, target_umo),
                FOREIGN KEY (batch_key)
                    REFERENCES outbox_batches(batch_key)
                    ON DELETE CASCADE
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_outbox_deliveries_due "
            "ON outbox_deliveries(status, next_retry_at)",
            "CREATE INDEX IF NOT EXISTS idx_outbox_deliveries_group_status "
            "ON outbox_deliveries(group_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_outbox_deliveries_claim_status "
            "ON outbox_deliveries(claim_owner, status)",
            "CREATE INDEX IF NOT EXISTS idx_outbox_deliveries_kind_status "
            "ON outbox_deliveries(kind, status)",
        ]
        for ddl in table_ddls:
            conn.execute(ddl)

        # 5. Migrate active (pending / retry / dead) rows from legacy deliveries & news_deliveries.
        _migrate_legacy_outbox_rows(conn)

        conn.execute(
            "UPDATE metadata SET value = '10' WHERE key = 'schema_version' AND value = '9'"
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise


def _migrate_legacy_outbox_rows(conn: sqlite3.Connection) -> None:
    """Copy pending/retry/dead rows and their batches from v9 outbox tables into v10."""
    legacy_deliveries = conn.execute(
        """
        SELECT d.*, b.created_at AS b_created_at, b.updated_at AS b_updated_at,
               b.payload_path, b.payload_sha256, b.payload_size, b.payload_updated_at,
               b.payload_kind, b.caption
        FROM deliveries AS d
        JOIN delivery_batches AS b
          ON b.match_id = d.match_id AND b.map_key = d.map_key
        WHERE d.status IN ('pending', 'retry', 'dead')
        """
    ).fetchall()

    for row in legacy_deliveries:
        kind, batch_key, entity_id, sub_key = _classify_legacy_delivery(
            row["match_id"], row["map_key"]
        )
        payload_kind = str(row["payload_kind"] or "image")
        if payload_kind not in ("image", "text"):
            payload_kind = "image"
        conn.execute(
            """
            INSERT OR IGNORE INTO outbox_batches(
                batch_key, kind, entity_id, sub_key, created_at, updated_at,
                payload_path, payload_sha256, payload_size, payload_updated_at,
                payload_kind, caption
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_key,
                kind,
                entity_id,
                sub_key,
                float(row["b_created_at"]),
                float(row["b_updated_at"]),
                row["payload_path"],
                row["payload_sha256"],
                row["payload_size"],
                row["payload_updated_at"],
                payload_kind,
                row["caption"],
            ),
        )
        status = str(row["status"])
        if status == "dead" and _is_legacy_mute_expired(row["last_error"]):
            status = "expired"
        gid = int(row["group_id"])
        conn.execute(
            """
            INSERT OR IGNORE INTO outbox_deliveries(
                batch_key, kind, target_umo, group_id, status, attempts,
                last_error, next_retry_at, created_at, updated_at,
                sent_at, cancelled_at, claim_owner, claim_until, mentions
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                batch_key,
                kind,
                f"group:{gid}",
                gid,
                status,
                int(row["attempts"]),
                row["last_error"],
                row["next_retry_at"],
                float(row["created_at"]),
                float(row["updated_at"]),
                row["sent_at"],
                row["cancelled_at"],
                row["mentions"],
            ),
        )

    legacy_news = conn.execute(
        """
        SELECT d.*, b.created_at AS b_created_at, b.updated_at AS b_updated_at,
               b.payload_path, b.payload_sha256, b.payload_size, b.payload_updated_at,
               b.payload_kind, b.caption
        FROM news_deliveries AS d
        JOIN delivery_batches AS b
          ON b.match_id = ('news:' || d.guid) AND b.map_key = 'news'
        WHERE d.status IN ('pending', 'retry', 'dead')
        """
    ).fetchall()

    for row in legacy_news:
        guid = str(row["guid"])
        batch_key = f"news:{guid}"
        payload_kind = str(row["payload_kind"] or "image")
        if payload_kind not in ("image", "text"):
            payload_kind = "image"
        conn.execute(
            """
            INSERT OR IGNORE INTO outbox_batches(
                batch_key, kind, entity_id, sub_key, created_at, updated_at,
                payload_path, payload_sha256, payload_size, payload_updated_at,
                payload_kind, caption
            ) VALUES (?, 'news', ?, 'news', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_key,
                guid,
                float(row["b_created_at"]),
                float(row["b_updated_at"]),
                row["payload_path"],
                row["payload_sha256"],
                row["payload_size"],
                row["payload_updated_at"],
                payload_kind,
                row["caption"],
            ),
        )
        status = str(row["status"])
        if status == "dead" and _is_legacy_mute_expired(row["last_error"]):
            status = "expired"
        conn.execute(
            """
            INSERT OR IGNORE INTO outbox_deliveries(
                batch_key, kind, target_umo, group_id, status, attempts,
                last_error, next_retry_at, created_at, updated_at,
                sent_at, cancelled_at, claim_owner, claim_until, mentions
            ) VALUES (?, 'news', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                batch_key,
                str(row["unified_msg_origin"]),
                int(row["group_id"]),
                status,
                int(row["attempts"]),
                row["last_error"],
                row["next_retry_at"],
                float(row["created_at"]),
                float(row["updated_at"]),
                row["sent_at"],
                row["cancelled_at"],
                row["mentions"],
            ),
        )


def _read_json_safe(path: Path) -> tuple[bool, Any]:
    """Return ``(ok, data)``. Never raises on read/parse error; logs and signals failure."""
    try:
        raw = path.read_text("utf-8")
        return True, json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        logger.error("[cs2.storage] 读取旧 JSON 文件 %s 失败，保留数据库现状等待下次重试: %s", path, exc)
        return False, None


def _has_meta(conn: sqlite3.Connection, key: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM metadata WHERE key = ?", (key,)).fetchone())


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO metadata(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )


def _import_legacy_json_files(conn: sqlite3.Connection, data_dir: Path) -> dict[str, int]:
    """Idempotently import all legacy v1 JSON files into SQLite v10 tables.

    Each file is imported in its own transaction with its own marker in ``metadata``.
    On transient read or JSON corruption errors, the error is logged, the marker is NOT
    written, and existing DB rows remain completely untouched.
    """
    imported: dict[str, int] = {}
    now = time.time()

    # 1. subscriptions.json (very old pre-SQLite installations)
    marker = "subscriptions_json_migrated_v1"
    if not _has_meta(conn, marker):
        path = data_dir / "subscriptions.json"
        if not path.exists():
            conn.execute("BEGIN IMMEDIATE")
            _set_meta(conn, marker, str(now))
            conn.commit()
        else:
            ok, data = _read_json_safe(path)
            if ok and isinstance(data, list):
                gids: list[int] = []
                valid = True
                for item in data:
                    try:
                        gid = int(item)
                        if gid <= 0:
                            valid = False
                            break
                        gids.append(gid)
                    except (TypeError, ValueError):
                        valid = False
                        break
                if valid:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        before = conn.total_changes
                        conn.executemany(
                            """
                            INSERT OR IGNORE INTO subscriptions(group_id, created_at, updated_at)
                            VALUES (?, ?, ?)
                            """,
                            ((gid, now, now) for gid in sorted(set(gids))),
                        )
                        imported["subscriptions"] = conn.total_changes - before
                        _set_meta(conn, marker, str(now))
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                else:
                    logger.error("[cs2.storage] 旧 subscriptions.json 包含无效群号，跳过导入")
            elif ok:
                logger.error("[cs2.storage] 旧 subscriptions.json 格式不是数组，跳过导入")

    # 2. whitelist.json
    marker = "legacy_json_migrated_whitelist_v10"
    if not _has_meta(conn, marker):
        path = data_dir / "whitelist.json"
        if not path.exists():
            conn.execute("BEGIN IMMEDIATE")
            _set_meta(conn, marker, str(now))
            conn.commit()
        else:
            ok, data = _read_json_safe(path)
            if ok and isinstance(data, dict):
                rows = []
                for eid, info in data.items():
                    eid_s = str(eid or "").strip()
                    if not eid_s:
                        continue
                    if isinstance(info, dict):
                        slug = str(info.get("slug") or "").strip()
                        name = str(info.get("name") or "").strip()
                        try:
                            last_seen = float(info.get("last_seen") or now)
                        except (TypeError, ValueError):
                            last_seen = now
                    else:
                        slug, name, last_seen = "", str(info or ""), now
                    rows.append((eid_s, slug, name, last_seen))
                conn.execute("BEGIN IMMEDIATE")
                try:
                    before = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO whitelist_events(event_id, slug, name, last_seen)
                        VALUES (?, ?, ?, ?)
                        """,
                        rows,
                    )
                    imported["whitelist_events"] = conn.total_changes - before
                    _set_meta(conn, marker, str(now))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            elif ok:
                logger.error("[cs2.storage] 旧 whitelist.json 格式不是对象，跳过导入")

    # 3. pushed.json
    marker = "legacy_json_migrated_pushed_v10"
    if not _has_meta(conn, marker):
        path = data_dir / "pushed.json"
        if not path.exists():
            conn.execute("BEGIN IMMEDIATE")
            _set_meta(conn, marker, str(now))
            conn.commit()
        else:
            ok, data = _read_json_safe(path)
            if ok and isinstance(data, dict):
                rows = []
                items = list(data.items())
                total = max(len(items), 1)
                for idx, (mid, map_keys) in enumerate(items):
                    mid_s = str(mid or "").strip()
                    if not mid_s or not isinstance(map_keys, list):
                        continue
                    # Preserve original insertion order via monotonic timestamps.
                    ts = now - (total - idx) * 1e-3
                    for mkey in map_keys:
                        mkey_s = str(mkey or "").strip()
                        if mkey_s:
                            rows.append((mid_s, mkey_s, ts))
                conn.execute("BEGIN IMMEDIATE")
                try:
                    before = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO pushed_maps(match_id, map_key, pushed_at)
                        VALUES (?, ?, ?)
                        """,
                        rows,
                    )
                    imported["pushed_maps"] = conn.total_changes - before
                    _set_meta(conn, marker, str(now))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            elif ok:
                logger.error("[cs2.storage] 旧 pushed.json 格式不是对象，跳过导入")

    # 4. results_done.json and/or done.json
    marker = "legacy_json_migrated_done_v10"
    if not _has_meta(conn, marker):
        candidate_paths = [p for p in (data_dir / "results_done.json", data_dir / "done.json") if p.exists()]
        if not candidate_paths:
            conn.execute("BEGIN IMMEDIATE")
            _set_meta(conn, marker, str(now))
            conn.commit()
        else:
            all_ok = True
            done_ids: list[str] = []
            for path in candidate_paths:
                ok, data = _read_json_safe(path)
                if not ok:
                    all_ok = False
                    continue
                if isinstance(data, list):
                    for item in data:
                        mid_s = str(item or "").strip()
                        if mid_s and mid_s not in done_ids:
                            done_ids.append(mid_s)
                elif isinstance(data, dict):
                    for item in data.keys():
                        mid_s = str(item or "").strip()
                        if mid_s and mid_s not in done_ids:
                            done_ids.append(mid_s)
                else:
                    logger.error("[cs2.storage] 旧 %s 格式无效，跳过导入", path.name)
                    all_ok = False
            if all_ok:
                total = max(len(done_ids), 1)
                rows = [
                    (mid_s, now - (total - idx) * 1e-3)
                    for idx, mid_s in enumerate(done_ids)
                ]
                conn.execute("BEGIN IMMEDIATE")
                try:
                    before = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO done_matches(match_id, done_at)
                        VALUES (?, ?)
                        """,
                        rows,
                    )
                    imported["done_matches"] = conn.total_changes - before
                    _set_meta(conn, marker, str(now))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

    # 5. event_logos.json
    marker = "legacy_json_migrated_event_logos_v10"
    if not _has_meta(conn, marker):
        path = data_dir / "event_logos.json"
        if not path.exists():
            conn.execute("BEGIN IMMEDIATE")
            _set_meta(conn, marker, str(now))
            conn.commit()
        else:
            ok, data = _read_json_safe(path)
            if ok and isinstance(data, dict):
                rows = []
                for eid, val in data.items():
                    eid_s = str(eid or "").strip()
                    if not eid_s:
                        continue
                    if isinstance(val, dict):
                        url = str(val.get("url") or "").strip()
                        try:
                            ts = float(val.get("ts") or now)
                        except (TypeError, ValueError):
                            ts = now
                    else:
                        url, ts = str(val or "").strip(), now
                    if url:
                        rows.append((eid_s, url, ts))
                conn.execute("BEGIN IMMEDIATE")
                try:
                    before = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO event_logos(event_id, url, updated_at)
                        VALUES (?, ?, ?)
                        """,
                        rows,
                    )
                    imported["event_logos"] = conn.total_changes - before
                    _set_meta(conn, marker, str(now))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            elif ok:
                logger.error("[cs2.storage] 旧 event_logos.json 格式不是对象，跳过导入")

    # 6. news_state.json
    marker = "legacy_json_migrated_news_state_v10"
    if not _has_meta(conn, marker):
        path = data_dir / "news_state.json"
        if not path.exists():
            conn.execute("BEGIN IMMEDIATE")
            _set_meta(conn, marker, str(now))
            conn.commit()
        else:
            ok, data = _read_json_safe(path)
            if ok and isinstance(data, dict):
                raw_subs = data.get("subscribers") or []
                raw_seen = data.get("seen") or []
                initialized = bool(data.get("initialized", False))
                http = data.get("http") if isinstance(data.get("http"), dict) else {}

                subs = list(
                    dict.fromkeys(
                        str(umo).strip()
                        for umo in (raw_subs if isinstance(raw_subs, list) else [])
                        if str(umo or "").strip()
                    )
                )
                seen = list(
                    dict.fromkeys(
                        str(guid).strip()
                        for guid in (raw_seen if isinstance(raw_seen, list) else [])
                        if str(guid or "").strip()
                    )
                )
                etag = str(http.get("etag") or "").strip()
                last_modified = str(http.get("last_modified") or "").strip()
                xml = str(http.get("xml") or "")[:2_000_000]

                conn.execute("BEGIN IMMEDIATE")
                try:
                    before_sub = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO news_subscribers(
                            unified_msg_origin, group_id, created_at
                        ) VALUES (?, ?, ?)
                        """,
                        ((umo, group_id_from_umo(umo), now) for umo in subs),
                    )
                    imported["news_subscribers"] = conn.total_changes - before_sub

                    total_seen = max(len(seen), 1)
                    before_seen = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO news_seen_guids(guid, seen_at)
                        VALUES (?, ?)
                        """,
                        (
                            (guid, now - (total_seen - idx) * 1e-3)
                            for idx, guid in enumerate(seen)
                        ),
                    )
                    imported["news_seen_guids"] = conn.total_changes - before_seen

                    if initialized or seen:
                        _set_meta(conn, "news_initialized", "1")
                    elif not _has_meta(conn, "news_initialized"):
                        _set_meta(conn, "news_initialized", "0")

                    if etag or last_modified or xml:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO news_http_cache(
                                cache_key, etag, last_modified, xml, updated_at
                            ) VALUES ('default', ?, ?, ?, ?)
                            """,
                            (etag, last_modified, xml, now),
                        )
                        imported["news_http_cache"] = 1

                    _set_meta(conn, marker, str(now))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            elif ok:
                logger.error("[cs2.storage] 旧 news_state.json 格式不是对象，跳过导入")

    if imported:
        logger.info("[cs2.storage] 旧 JSON 数据已迁移至 SQLite v10: %s", imported)
    return imported


class Database:
    """Explicitly owned, async-safe SQLite database backed by a single-writer executor."""

    def __init__(self, data_dir: Path | str, *, db_filename: str = "state.sqlite3") -> None:
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / db_filename
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cs2-sqlite")
        self._conn: sqlite3.Connection | None = None
        self._worker_tid: int | None = None
        self._initialized = False
        self._closed = False
        self._in_tx = False
        self._savepoint_seq = 0
        self._state_lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._closed

    def _assert_open(self) -> None:
        if self._closed:
            raise StorageError("Database 已关闭")

    def _open_conn_on_worker(self) -> sqlite3.Connection:
        self._worker_tid = threading.get_ident()
        if self._conn is None:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
            self._conn = _configure_connection(conn)
        return self._conn

    def _drop_conn_on_worker(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _initialize_on_worker(self) -> int:
        if self._closed:
            raise StorageError("Database 已关闭")
        conn = self._open_conn_on_worker()
        try:
            version = _database_version(conn)
            if version > SCHEMA_VERSION:
                raise UnsupportedSchemaVersionError(
                    f"状态库版本为 {version}，当前代码只支持 {SCHEMA_VERSION}"
                )
            if version == 0:
                _create_schema_v2(conn)
                version = 2
            elif version == 1:
                _migrate_v1_to_v2(conn)
                version = 2

            if version < 3:
                _migrate_v2_to_v3(conn)
                version = 3
            if version < 4:
                _migrate_v3_to_v4(conn)
                version = 4
            if version < 5:
                _migrate_v4_to_v5(conn)
                version = 5
            if version < 6:
                _migrate_v5_to_v6(conn)
                version = 6
            if version < 7:
                _migrate_v6_to_v7(conn)
                version = 7
            if version < 8:
                _migrate_v7_to_v8(conn)
                version = 8
            if version < 9:
                _migrate_v8_to_v9(conn)
                version = 9
            if version < 10:
                _migrate_v9_to_v10(conn)
                version = 10

            final_version = _database_version(conn)
            if final_version != SCHEMA_VERSION:
                raise StorageError(f"状态库迁移未完成: {final_version} != {SCHEMA_VERSION}")

            _import_legacy_json_files(conn, self.data_dir)
            self._initialized = True
            return final_version
        except Exception:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                self._drop_conn_on_worker()
            raise

    def _run_tx_on_worker(
        self,
        fn: Callable[[sqlite3.Connection], _T],
        *,
        write: bool,
    ) -> _T:
        if self._closed:
            raise StorageError("Database 已关闭")
        if not self._initialized:
            self._initialize_on_worker()
        conn = self._open_conn_on_worker()

        if self._in_tx:
            self._savepoint_seq += 1
            sp = f"cs2_sp_{self._savepoint_seq}"
            conn.execute(f"SAVEPOINT {sp}")
            try:
                result = fn(conn)
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                return result
            except Exception:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                except sqlite3.Error:
                    pass
                raise

        self._in_tx = True
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            result = fn(conn)
            conn.commit()
            return result
        except Exception:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                self._drop_conn_on_worker()
            raise
        finally:
            self._in_tx = False

    def _submit_sync(self, fn: Callable[[], _T]) -> _T:
        self._assert_open()
        if threading.get_ident() == self._worker_tid:
            return fn()
        return self._executor.submit(fn).result()

    async def _submit_async(self, fn: Callable[[], _T]) -> _T:
        self._assert_open()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn)

    def initialize_sync(self) -> int:
        """Synchronously initialize and migrate the database to schema v10."""
        return self._submit_sync(self._initialize_on_worker)

    async def initialize(self) -> int:
        """Asynchronously initialize and migrate the database to schema v10."""
        return await self._submit_async(self._initialize_on_worker)

    def read_sync(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Run a read-only SQLite transaction synchronously on the worker thread."""
        return self._submit_sync(lambda: self._run_tx_on_worker(fn, write=False))

    def write_sync(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Run a ``BEGIN IMMEDIATE`` write transaction synchronously on the worker thread."""
        return self._submit_sync(lambda: self._run_tx_on_worker(fn, write=True))

    async def read(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Run a read-only SQLite transaction on the dedicated worker thread."""
        return await self._submit_async(lambda: self._run_tx_on_worker(fn, write=False))

    async def write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Run a ``BEGIN IMMEDIATE`` write transaction on the dedicated worker thread."""
        return await self._submit_async(lambda: self._run_tx_on_worker(fn, write=True))

    async def run(self, fn: Callable[[], _T]) -> _T:
        """Run an arbitrary blocking I/O callback on the dedicated worker thread."""
        return await self._submit_async(fn)

    async def schema_version(self) -> int:
        def _query(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
            return int(row["value"]) if row else 0

        return await self.read(_query)

    async def import_legacy_json_files(self) -> dict[str, int]:
        """Run the idempotent legacy JSON importer explicitly (safe to call repeatedly)."""

        def _work() -> dict[str, int]:
            if not self._initialized:
                self._initialize_on_worker()
            conn = self._open_conn_on_worker()
            return _import_legacy_json_files(conn, self.data_dir)

        return await self._submit_async(_work)

    async def maintenance(
        self,
        *,
        vacuum: bool | None = None,
        vacuum_threshold_ratio: float = 0.25,
        min_free_pages: int = 256,
    ) -> dict[str, Any]:
        """Run ``PRAGMA wal_checkpoint(TRUNCATE)``, ``PRAGMA optimize``, and optional ``VACUUM``."""

        def _work() -> dict[str, Any]:
            if not self._initialized:
                self._initialize_on_worker()
            conn = self._open_conn_on_worker()
            if conn.in_transaction:
                conn.rollback()

            ckpt_row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            ckpt = {
                "busy": int(ckpt_row[0]) if ckpt_row else 0,
                "log": int(ckpt_row[1]) if ckpt_row else 0,
                "checkpointed": int(ckpt_row[2]) if ckpt_row else 0,
            }
            conn.execute("PRAGMA optimize")

            pc_row = conn.execute("PRAGMA page_count").fetchone()
            fc_row = conn.execute("PRAGMA freelist_count").fetchone()
            page_count = int(pc_row[0]) if pc_row else 0
            freelist_count = int(fc_row[0]) if fc_row else 0

            should_vacuum = (
                bool(vacuum)
                if vacuum is not None
                else (
                    page_count > 0
                    and freelist_count >= min_free_pages
                    and (freelist_count / page_count) >= vacuum_threshold_ratio
                )
            )
            vacuumed = False
            if should_vacuum:
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                vacuumed = True

            return {
                "checkpoint": ckpt,
                "page_count": page_count,
                "freelist_count": freelist_count,
                "vacuumed": vacuumed,
            }

        return await self._submit_async(_work)

    def _close_on_worker(self) -> None:
        self._drop_conn_on_worker()
        self._initialized = False

    def close_sync(self) -> None:
        """Close the SQLite connection and shut down the single-writer executor."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._executor.submit(self._close_on_worker).result()
        finally:
            self._executor.shutdown(wait=True)

    async def close(self) -> None:
        """Asynchronously close the SQLite connection and shut down the executor."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._executor, self._close_on_worker)
        finally:
            self._executor.shutdown(wait=True)

    async def __aenter__(self) -> Database:
        await self.initialize()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


__all__ = [
    "SCHEMA_VERSION",
    "Database",
    "group_id_from_umo",
]
