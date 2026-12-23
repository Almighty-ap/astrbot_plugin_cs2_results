"""Unit and migration tests for the v2.0 Storage Layer (``core/storage/*``)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pytest

from core.domain.errors import StorageError, UnsupportedSchemaVersionError
from core.domain.models import CN_TZ, RankingEntry
from core.scraper.fetcher import PageCacheProtocol
from core.storage import (
    SCHEMA_VERSION,
    FileCache,
    OutboxTarget,
    StorageBundle,
    compute_mute_end_ts,
    logo_key,
    make_batch_key,
)


def _seed_v9_production_db(data_dir: Path) -> None:
    """Create a realistic v9 production-shape SQLite DB (all 12 tables) + legacy JSON files."""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "state.sqlite3")
    conn.executescript(
        """
        CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE subscriptions (
            group_id INTEGER PRIMARY KEY,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            mode TEXT NOT NULL DEFAULT 'full',
            mute_enabled INTEGER NOT NULL DEFAULT 0,
            mute_start TEXT DEFAULT '23:00',
            mute_end TEXT DEFAULT '08:00',
            morning_report INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE subscription_targets (
            group_id INTEGER NOT NULL,
            qq_user_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('team', 'player')),
            target_key TEXT NOT NULL,
            display TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (group_id, qq_user_id, kind, target_key)
        );
        CREATE TABLE player_team_cache (
            player_id TEXT PRIMARY KEY,
            nick TEXT NOT NULL,
            team TEXT,
            team_key TEXT,
            updated_at REAL NOT NULL
        );
        CREATE TABLE team_index (
            team_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            team_id TEXT,
            rank INTEGER,
            updated_at REAL NOT NULL,
            logo_url TEXT,
            rank_change TEXT,
            country TEXT
        );
        CREATE TABLE vrs_ranking (
            team_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            team_id TEXT,
            rank INTEGER,
            points INTEGER,
            region TEXT,
            source TEXT NOT NULL DEFAULT 'ranking',
            updated_at REAL NOT NULL,
            logo_url TEXT,
            country TEXT
        );
        CREATE TABLE delivery_batches (
            match_id TEXT NOT NULL,
            map_key TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            payload_path TEXT,
            payload_sha256 TEXT,
            payload_size INTEGER,
            payload_updated_at REAL,
            payload_kind TEXT NOT NULL DEFAULT 'image',
            caption TEXT,
            PRIMARY KEY (match_id, map_key)
        );
        CREATE TABLE deliveries (
            match_id TEXT NOT NULL,
            map_key TEXT NOT NULL,
            group_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            next_retry_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            sent_at REAL,
            cancelled_at REAL,
            claim_owner TEXT,
            claim_until REAL,
            mentions TEXT,
            PRIMARY KEY (match_id, map_key, group_id)
        );
        CREATE TABLE news_deliveries (
            guid TEXT NOT NULL,
            unified_msg_origin TEXT NOT NULL,
            group_id INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            next_retry_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            sent_at REAL,
            cancelled_at REAL,
            claim_owner TEXT,
            claim_until REAL,
            mentions TEXT,
            PRIMARY KEY (guid, unified_msg_origin)
        );
        CREATE TABLE morning_reports (
            report_date TEXT PRIMARY KEY,
            pushed_at REAL NOT NULL,
            groups_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE event_finale_pushes (
            event_id TEXT NOT NULL,
            group_id INTEGER NOT NULL,
            pushed_at REAL NOT NULL,
            PRIMARY KEY (event_id, group_id)
        );
        CREATE TABLE event_finale_state (
            event_id TEXT PRIMARY KEY,
            slug TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            end_unix INTEGER NOT NULL DEFAULT 0,
            first_ended_at REAL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            next_check_at REAL NOT NULL DEFAULT 0,
            finalized_at REAL,
            updated_at REAL NOT NULL
        );

        INSERT INTO metadata(key, value) VALUES
            ('schema_version', '9'),
            ('origin:group:1040647503', 'aiocqhttp:GroupMessage:1040647503'),
            ('vrs_snapshot_date', '2026-12-19');
        INSERT INTO subscriptions(group_id, created_at, updated_at, mode, mute_enabled, mute_start, mute_end, morning_report)
            VALUES (1040647503, 1000.0, 1000.0, 'full', 0, '23:00', '08:00', 1),
                   (278824712, 1000.0, 1000.0, 'home', 1, '23:00', '08:00', 1);
        INSERT INTO subscription_targets(group_id, qq_user_id, kind, target_key, display, created_at)
            VALUES (278824712, 555001, 'team', 'vitality', 'Vitality', 1000.0);
        INSERT INTO team_index(team_key, name, team_id, rank, updated_at, logo_url, rank_change, country)
            VALUES ('vitality', 'Vitality', '9565', 1, 1000.0, 'https://img-cdn.hltv.org/teamlogo/vit.svg', '+1', 'Europe');
        INSERT INTO player_team_cache(player_id, nick, team, team_key, updated_at)
            VALUES ('11893', 'ZywOo', 'Vitality', 'vitality', 1000.0);
        INSERT INTO vrs_ranking(team_key, name, team_id, rank, points, region, source, updated_at)
            VALUES ('vitality', 'Vitality', '9565', 1, 2000, 'EU', 'ranking', 1000.0);
        INSERT INTO morning_reports(report_date, pushed_at, groups_count)
            VALUES ('2026-12-19', 1000.0, 2);
        INSERT INTO event_finale_pushes(event_id, group_id, pushed_at)
            VALUES ('7902', 278824712, 1000.0);
        INSERT INTO event_finale_state(event_id, slug, name, end_unix, next_check_at, updated_at)
            VALUES ('8001', 'major-2026', 'Major 2026', 1900000000000, 1900000000.0, 1000.0);

        INSERT INTO delivery_batches(match_id, map_key, created_at, updated_at, payload_path, payload_sha256, payload_size, payload_updated_at, payload_kind, caption)
            VALUES
            ('2380001', '190001', 1000.0, 1000.0, 'outbox/a.bin', 'abc', 3, 1000.0, 'image', NULL),
            ('event:7902', 'finale', 1000.0, 1000.0, 'outbox/b.bin', 'def', 3, 1000.0, 'image', 'GG'),
            ('event:8001', 'stage:stage3', 1000.0, 1000.0, 'outbox/s.bin', 'jkl', 3, 1000.0, 'image', 'Stage 3'),
            ('morning_2026-12-19', 'daily', 1000.0, 1000.0, 'outbox/m.bin', 'mno', 3, 1000.0, 'image', NULL),
            ('news:guid-1', 'news', 1000.0, 1000.0, 'outbox/c.bin', 'ghi', 3, 1000.0, 'image', NULL);

        INSERT INTO deliveries(match_id, map_key, group_id, status, attempts, last_error, next_retry_at, created_at, updated_at)
            VALUES
            ('2380001', '190001', 1040647503, 'pending', 0, NULL, NULL, 1000.0, 1000.0),
            ('2380001', '190001', 278824712, 'dead', 0, '群 278824712 持续禁言超过 6 小时,战报已过时', NULL, 1000.0, 1000.0),
            ('event:7902', 'finale', 1040647503, 'retry', 1, 'temp err', 1050.0, 1000.0, 1000.0),
            ('event:8001', 'stage:stage3', 1040647503, 'pending', 0, NULL, NULL, 1000.0, 1000.0),
            ('morning_2026-12-19', 'daily', 1040647503, 'dead', 5, 'api err', NULL, 1000.0, 1000.0),
            ('2380001', '190001', 712252924, 'sent', 1, NULL, NULL, 1000.0, 1000.0);

        INSERT INTO news_deliveries(guid, unified_msg_origin, group_id, status, attempts, created_at, updated_at)
            VALUES ('guid-1', 'aiocqhttp:GroupMessage:1040647503', 1040647503, 'pending', 0, 1000.0, 1000.0);
        """
    )
    conn.commit()
    conn.close()

    (data_dir / "whitelist.json").write_text(
        json.dumps({"7902": {"slug": "iem-katowice", "name": "IEM Katowice", "last_seen": 1000.0}}),
        encoding="utf-8",
    )
    (data_dir / "pushed.json").write_text(
        json.dumps({"2380001": ["190001", "start"]}),
        encoding="utf-8",
    )
    (data_dir / "done.json").write_text(json.dumps(["2379998"]), encoding="utf-8")
    (data_dir / "results_done.json").write_text(json.dumps(["2379999"]), encoding="utf-8")
    (data_dir / "event_logos.json").write_text(
        json.dumps({"7902": {"url": "https://img-cdn.hltv.org/eventlogo/7902.png", "ts": 1000.0}}),
        encoding="utf-8",
    )
    (data_dir / "news_state.json").write_text(
        json.dumps(
            {
                "subscribers": ["aiocqhttp:GroupMessage:1040647503"],
                "seen": ["guid-0", "guid-1"],
                "initialized": True,
                "http": {"etag": '"e1"', "last_modified": "Sat", "xml": "<rss/>"},
            }
        ),
        encoding="utf-8",
    )


def test_no_init_side_effects_pragmas_and_maintenance(tmp_path: Path) -> None:
    async def _run() -> None:
        target = tmp_path / "uncreated_storage"
        bundle = StorageBundle(target)
        # Zero disk side effects on construction!
        assert not target.exists()

        version = await bundle.initialize()
        assert version == SCHEMA_VERSION == 10
        assert (target / "state.sqlite3").is_file()

        def _check_pragmas(conn: sqlite3.Connection) -> tuple[str, int, int, int]:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            bt = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            return jm, sync, fk, bt

        jm, sync, fk, bt = await bundle.db.read(_check_pragmas)
        assert jm == "wal"
        assert sync == 1  # NORMAL
        assert fk == 1  # ON
        assert bt == 15000

        maint = await bundle.db.maintenance(vacuum=True)
        assert maint["vacuumed"] is True
        assert "checkpoint" in maint

        await bundle.close()
        assert bundle.db.closed
        await bundle.close()  # idempotent

        with pytest.raises(StorageError):
            await bundle.db.schema_version()

    asyncio.run(_run())


def test_v9_to_v10_migration_idempotency_corrupt_json_and_version_guard(tmp_path: Path) -> None:
    async def _run() -> None:
        data_dir = tmp_path / "prod_v9"
        _seed_v9_production_db(data_dir)
        # Simulate transient JSON corruption on one legacy file.
        (data_dir / "event_logos.json").write_text("{broken json", encoding="utf-8")

        async with StorageBundle(data_dir) as s:
            assert await s.db.schema_version() == 10

            # Existing v9 tables preserved 100% losslessly.
            assert await s.subs.get_subscriptions() == {1040647503, 278824712}
            assert await s.subs.get_group_origin(1040647503) == "aiocqhttp:GroupMessage:1040647503"
            assert len(await s.subs.list_targets(278824712)) == 1
            assert (await s.catalog.vrs_ranks())["vitality"] == 1
            assert (await s.catalog.vrs_ranks_by_id())["9565"] == 1
            assert await s.catalog.has_morning_report_pushed("2026-12-19")
            assert await s.catalog.has_event_finale_pushed("7902", 278824712)
            assert (await s.catalog.get_finale_state("8001")) is not None

            # Healthy legacy JSON files imported into v10 SQLite tables.
            assert "7902" in await s.catalog.whitelist_event_ids()
            assert await s.catalog.already_pushed("2380001", "190001")
            assert await s.catalog.already_pushed("2380001", "start")
            assert await s.catalog.is_done("2379998")
            assert await s.catalog.is_done("2379999")
            assert await s.catalog.news_subscribers() == ["aiocqhttp:GroupMessage:1040647503"]
            assert await s.catalog.news_seen_guids() == ["guid-0", "guid-1"]
            assert await s.catalog.news_initialized() is True
            assert (await s.catalog.news_http_cache())["etag"] == '"e1"'

            # Corrupt event_logos.json did NOT crash, did NOT wipe DB, did NOT write marker.
            assert await s.catalog.get_event_logo_url("7902") is None
            (data_dir / "event_logos.json").write_text(
                json.dumps({"7902": {"url": "https://img-cdn.hltv.org/eventlogo/ok.png", "ts": 1000.0}}),
                encoding="utf-8",
            )
            imported = await s.db.import_legacy_json_files()
            assert imported.get("event_logos") == 1
            assert await s.catalog.get_event_logo_url("7902") == "https://img-cdn.hltv.org/eventlogo/ok.png"
            # Second run is a clean idempotent no-op.
            assert await s.db.import_legacy_json_files() == {}

            # Active deliveries & news_deliveries migrated to unified outbox; sent skipped;
            # mute-expired legacy dead letter reclassified as 'expired'.
            d_map = await s.outbox.get_delivery("map:2380001:190001", "group:1040647503")
            assert d_map is not None and d_map.status == "pending" and d_map.kind == "map"
            d_exp = await s.outbox.get_delivery("map:2380001:190001", "group:278824712")
            assert d_exp is not None and d_exp.status == "expired"
            assert await s.outbox.get_delivery("map:2380001:190001", "group:712252924") is None
            d_fin = await s.outbox.get_delivery("finale:7902:finale", "group:1040647503")
            assert d_fin is not None and d_fin.status == "retry" and d_fin.kind == "finale"
            d_stg = await s.outbox.get_delivery("major_stage:8001:stage3", "group:1040647503")
            assert d_stg is not None and d_stg.status == "pending" and d_stg.kind == "major_stage"
            d_morn = await s.outbox.get_delivery("morning:morning_2026-12-19:daily", "group:1040647503")
            assert d_morn is not None and d_morn.status == "dead" and d_morn.kind == "morning"
            d_news = await s.outbox.get_delivery("news:guid-1", "aiocqhttp:GroupMessage:1040647503")
            assert d_news is not None and d_news.status == "pending" and d_news.kind == "news"

            # Verify all mandatory v10 indexes exist.
            indexes = await s.db.read(
                lambda conn: {
                    str(r["name"])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
                }
            )
            for required_idx in (
                "idx_player_team_cache_team_key",
                "idx_team_index_team_id",
                "idx_team_index_rank",
                "idx_vrs_ranking_team_id",
                "idx_vrs_ranking_rank",
                "idx_subscriptions_group_id",
                "idx_outbox_deliveries_due",
                "idx_outbox_deliveries_group_status",
                "idx_outbox_deliveries_claim_status",
            ):
                assert required_idx in indexes

        # Re-opening an already-v10 DB succeeds cleanly.
        async with StorageBundle(data_dir) as s2:
            assert await s2.db.schema_version() == 10

        # Future schema version refuses downgrade open.
        conn = sqlite3.connect(data_dir / "state.sqlite3")
        conn.execute("UPDATE metadata SET value = '99' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()
        future_bundle = StorageBundle(data_dir)
        try:
            with pytest.raises(UnsupportedSchemaVersionError):
                await future_bundle.initialize()
        finally:
            await future_bundle.close()

    asyncio.run(_run())


def test_v1_to_v10_sequential_migration(tmp_path: Path) -> None:
    async def _run() -> None:
        data_dir = tmp_path / "legacy_v1"
        data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(data_dir / "state.sqlite3")
        conn.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE subscriptions (group_id INTEGER PRIMARY KEY, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE delivery_batches (match_id TEXT NOT NULL, map_key TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (match_id, map_key));
            CREATE TABLE deliveries (
                match_id TEXT NOT NULL, map_key TEXT NOT NULL, group_id INTEGER NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL, last_error TEXT,
                next_retry_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                sent_at REAL, PRIMARY KEY (match_id, map_key, group_id)
            );
            INSERT INTO metadata(key, value) VALUES ('schema_version', '1');
            INSERT INTO subscriptions(group_id, created_at, updated_at) VALUES (123456, 100.0, 100.0);
            """
        )
        conn.commit()
        conn.close()

        async with StorageBundle(data_dir) as s:
            assert await s.db.schema_version() == 10
            assert await s.subs.get_subscriptions() == {123456}

    asyncio.run(_run())


def test_mute_24h_boundary_and_validation() -> None:
    def _cn_ts(hour: int, minute: int, second: int = 0) -> float:
        return datetime(2026, 12, 20, hour, minute, second, tzinfo=CN_TZ).timestamp()

    # Overnight window 23:00 ~ 08:00: exact half-open [23:00, 08:00)
    assert compute_mute_end_ts("23:00", "08:00", _cn_ts(22, 59, 59)) is None
    assert compute_mute_end_ts("23:00", "08:00", _cn_ts(23, 0, 0)) == datetime(
        2026, 12, 21, 8, 0, 0, tzinfo=CN_TZ
    ).timestamp()
    assert compute_mute_end_ts("23:00", "08:00", _cn_ts(7, 59, 59)) == _cn_ts(8, 0, 0)
    # 08:00:00 and 08:00:05 MUST NOT defer by 24 hours!
    assert compute_mute_end_ts("23:00", "08:00", _cn_ts(8, 0, 0)) is None
    assert compute_mute_end_ts("23:00", "08:00", _cn_ts(8, 0, 5)) is None
    assert compute_mute_end_ts("23:00", "08:00", _cn_ts(8, 0, 10)) is None

    # Same-day window 09:00 ~ 18:00: exact half-open [09:00, 18:00)
    assert compute_mute_end_ts("09:00", "18:00", _cn_ts(8, 59, 59)) is None
    assert compute_mute_end_ts("09:00", "18:00", _cn_ts(9, 0, 0)) == _cn_ts(18, 0, 0)
    assert compute_mute_end_ts("09:00", "18:00", _cn_ts(17, 59, 59)) == _cn_ts(18, 0, 0)
    assert compute_mute_end_ts("09:00", "18:00", _cn_ts(18, 0, 0)) is None
    assert compute_mute_end_ts("09:00", "18:00", _cn_ts(18, 0, 5)) is None

    # Invalid / zero-width windows return None safely.
    assert compute_mute_end_ts("25:99", "08:00", _cn_ts(1, 0, 0)) is None
    assert compute_mute_end_ts("08:00", "08:00", _cn_ts(8, 0, 0)) is None


def test_subscription_repo_mutators_sync_targets_and_cached_origins(tmp_data_dir: Path) -> None:
    async def _run() -> None:
        async with StorageBundle(tmp_data_dir) as s:
            # Unsubscribed group returns False (commands never lie).
            assert await s.subs.set_group_subscription_mode(999, "concise") is False
            assert await s.subs.set_group_mute(999, True, "23:00", "08:00") is False
            assert await s.subs.set_group_morning_report(999, False) is False

            assert await s.subs.subscribe(1001) is True
            assert await s.subs.subscribe(1001) is False

            # Invalid HH:MM rejected cleanly.
            for bad_s, bad_e in (("25:99", "08:00"), ("23:00", "24:00"), ("8:00", "09:00"), ("bad", "08:00")):
                with pytest.raises(ValueError):
                    await s.subs.set_group_mute(1001, True, bad_s, bad_e)

            assert await s.subs.set_group_mute(1001, True, "23:00", "08:00") is True
            assert await s.subs.set_group_subscription_mode(1001, "home") is True
            assert await s.subs.set_group_morning_report(1001, False) is True
            sub = await s.subs.get_group_subscription(1001)
            assert sub is not None
            assert sub.mode == "home"
            assert sub.mute_enabled is True
            assert sub.morning_report is False

            # Cached origin skips SQLite write on unchanged UMO.
            write_calls = 0
            orig_write = s.db.write

            async def _counting_write(fn):
                nonlocal write_calls
                write_calls += 1
                return await orig_write(fn)

            s.db.write = _counting_write  # type: ignore[method-assign]
            try:
                assert await s.subs.set_group_origin(1001, "aiocqhttp:GroupMessage:1001") is True
                first_writes = write_calls
                assert first_writes == 1
                assert await s.subs.set_group_origin(1001, "aiocqhttp:GroupMessage:1001") is False
                assert write_calls == first_writes  # ZERO extra SQLite writes!
                assert await s.subs.set_group_origin(1001, "napcat:GroupMessage:1001") is True
                assert write_calls == first_writes + 1
            finally:
                s.db.write = orig_write  # type: ignore[method-assign]

            # Atomic config sync: adds 2002 (resolves news via origin), removes 2002 cleanly.
            await s.subs.set_group_origin(2002, "aiocqhttp:GroupMessage:2002")
            added, removed = await s.subs.sync_config_subscriptions([1001, 2002])
            assert (added, removed) == (1, 0)
            assert await s.subs.get_subscriptions() == {1001, 2002}
            assert "aiocqhttp:GroupMessage:2002" in await s.catalog.news_subscribers()

            # Personal targets + pending mention stripping.
            assert await s.subs.add_target(2002, 777, "team", "vitality", "Vitality") == "added"
            assert await s.subs.add_target(2002, 777, "team", "vitality", "Vitality") == "exists"
            assert await s.subs.add_target(2002, 777, "player", "11893", "ZywOo", max_per_user=1) == "full"

            bk = make_batch_key("map", "2381000", "m1")
            await s.outbox.prepare_and_commit_batch(
                bk, "map", b"\x89PNGm1", [OutboxTarget("group:2002", 2002, mentions=(777, 888))]
            )
            assert await s.subs.remove_target(2002, 777, "team", "vitality") is True
            d_after = await s.outbox.get_delivery(bk, "group:2002")
            assert d_after is not None and d_after.mentions == (888,)

            # Removing 2002 via config sync cancels outbox + removes targets & news sub atomically.
            added2, removed2 = await s.subs.sync_config_subscriptions([1001])
            assert (added2, removed2) == (0, 1)
            assert await s.subs.get_subscriptions() == {1001}
            assert "aiocqhttp:GroupMessage:2002" not in await s.catalog.news_subscribers()
            d_cancelled = await s.outbox.get_delivery(bk, "group:2002")
            assert d_cancelled is not None and d_cancelled.status == "cancelled"

    asyncio.run(_run())


def test_catalog_vrs_watched_event_major_cache_and_news(tmp_data_dir: Path) -> None:
    async def _run() -> None:
        async with StorageBundle(tmp_data_dir) as s:
            # 1. Homonymous VRS teams keyed by team_id coexist without collision.
            await s.catalog.upsert_ranking(
                [
                    RankingEntry(
                        rank=4,
                        name="Aurora",
                        team_id="11861",
                        logo_url="https://img-cdn.hltv.org/teamlogo/11861.svg",
                        players=[("101", "XANTARES")],
                    )
                ]
            )
            await s.catalog.upsert_vrs_ranking(
                [
                    RankingEntry(rank=5, name="Aurora", team_id="11861", points=1600, region="EU", players=[("101", "XANTARES")]),
                    RankingEntry(rank=92, name="Aurora", team_id="99999", points=600, region="EU", players=[("999", "Other")]),
                ]
            )
            assert await s.catalog.vrs_ranks_by_id() == {"11861": 5, "99999": 92}
            assert (await s.catalog.vrs_ranks())["aurora"] == 5
            entries, meta = await s.catalog.get_ranking_overview("vrs", limit=10)
            assert len(entries) == 2 and meta["total_teams"] == 2
            assert entries[0]["team_id"] == "11861" and entries[0]["logo_url"] is not None

            # 2. note_watched_event respects future end_unix unless force_earlier=True.
            now = time.time()
            future_end_ms = int((now + 4 * 86400) * 1000)
            await s.catalog.note_watched_event(
                "8100", slug="major", name="Major", end_unix=future_end_ms, next_check_at=now + 4 * 86400, now=now
            )
            # scan_backstop default (force_earlier=False) MUST NOT clobber next_check_at backwards.
            await s.catalog.note_watched_event("8100", name="Major", next_check_at=now + 120, now=now)
            st = await s.catalog.get_finale_state("8100")
            assert st is not None and abs(st["next_check_at"] - (now + 4 * 86400)) < 1.0

            # force_earlier=True pulls check forward when Grand Final ends early.
            await s.catalog.note_watched_event("8100", next_check_at=now + 120, force_earlier=True, now=now)
            st2 = await s.catalog.get_finale_state("8100")
            assert st2 is not None and abs(st2["next_check_at"] - (now + 120)) < 1.0

            # Discovering end_unix later updates end_unix and pushes overly-early check forward.
            await s.catalog.note_watched_event("8101", name="UnknownEnd", next_check_at=now + 120, now=now)
            await s.catalog.note_watched_event("8101", end_unix=future_end_ms, next_check_at=now + 4 * 86400, now=now)
            st3 = await s.catalog.get_finale_state("8101")
            assert st3 is not None and st3["end_unix"] == future_end_ms
            assert abs(st3["next_check_at"] - (now + 4 * 86400)) < 1.0

            # 3. 30-day major_stage_cache is completely immune to 24h FileCache.prune().
            stage_url = "https://www.hltv.org/events/8100/stage1"
            await s.catalog.save_major_stage_cache(
                "8100",
                stage_key="stage1",
                url=stage_url,
                html="<html>stage1-html</html>",
                teams=[{"name": "TYLOO", "team_key": "tyloo"}],
                player_ids=["5001", "5001", "5002"],
                ttl_days=30,
                now=now,
            )
            s.cache.cache_set(stage_url, "<html>ephemeral-page</html>")
            s.cache.prune(page_max_age=0, now=now + 2 * 86400)
            assert s.cache.cache_get(stage_url, 86400) is None
            stage_hit = await s.catalog.load_major_stage_cache("8100", now=now + 20 * 86400)
            assert stage_hit is not None
            assert stage_hit["html"] == "<html>stage1-html</html>"
            assert stage_hit["player_ids"] == ["5001", "5002"]
            assert await s.catalog.get_major_stage_cache_by_url(stage_url, now=now + 20 * 86400) is not None
            assert await s.catalog.get_major_stage_cache("8100", now=now + 31 * 86400) is None
            pruned_cat = await s.catalog.prune_old(now=now + 31 * 86400)
            assert pruned_cat["major_stage_pruned"] == 1

            # 4. Deduplicated news_mark_seen & news_unsubscribe cancels outbox rows.
            await s.catalog.news_mark_seen(["g1", "g2", "g1", "g3"], keep=2)
            assert await s.catalog.news_seen_guids() == ["g2", "g3"]
            assert await s.catalog.news_is_seen("g3") is True
            assert await s.catalog.news_is_seen("g1") is False

            umo = "aiocqhttp:GroupMessage:1001"
            await s.catalog.news_subscribe(umo)
            await s.outbox.prepare_and_commit_batch(
                make_batch_key("news", "g9"), "news", b"news", [umo], payload_kind="text", entity_id="g9"
            )
            assert await s.catalog.news_unsubscribe(umo) is True
            d_news = await s.outbox.get_delivery("news:g9", umo)
            assert d_news is not None and d_news.status == "cancelled"

    asyncio.run(_run())


def test_file_cache_swr_atomic_lru_and_overview(tmp_path: Path) -> None:
    cache = FileCache(tmp_path / "cache_root", page_mem_max_bytes=4096, logo_mem_max_bytes=4096)
    assert isinstance(cache, PageCacheProtocol)

    # 1. SWR self-sabotage fix: fresh miss MUST NOT evict RAM entry before stale lookup!
    url = "https://www.hltv.org/matches"
    cache.cache_set_mem(url, "<html>matches-swr</html>", ts=time.time() - 300.0)
    assert cache.cache_get(url, 180.0) is None
    assert cache.cache_get(url, 1800.0) == "<html>matches-swr</html>"
    assert cache.cache_get(url, float("inf")) == "<html>matches-swr</html>"

    # 2. Disk atomic write + RAM byte-bounded LRU eviction.
    cache.cache_set("https://www.hltv.org/results", "<html>results</html>")
    assert cache.cache_get("https://www.hltv.org/results", 60.0) == "<html>results</html>"
    for i in range(12):
        cache.cache_set_mem(f"https://www.hltv.org/page/{i}", "A" * 1024)
    assert cache._page_mem_bytes <= 4096

    # 3. Atomic logos, invert=true distinction, SVG/PNG MIME sniffing, and logo LRU cap.
    light = "https://img-cdn.hltv.org/teamlogo/Hash123.svg"
    dark = "https://img-cdn.hltv.org/teamlogo/Hash123.svg?invert=true"
    assert logo_key(light) != logo_key(dark)
    cache.save_logo(light, b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
    cache.save_logo(dark, b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    assert cache.has_logo(light) and cache.has_logo(dark)
    assert (cache.logo_data_uri(light) or "").startswith("data:image/svg+xml;base64,")
    assert (cache.logo_data_uri(dark) or "").startswith("data:image/png;base64,")

    # 4. Overview reports page, logo, outbox, and sqlite/wal sizes.
    cache.outbox_dir.mkdir(parents=True, exist_ok=True)
    (cache.outbox_dir / "sample.bin").write_bytes(b"123456")
    cache.db_path.write_bytes(b"sqlite")
    Path(f"{cache.db_path}-wal").write_bytes(b"walbytes")
    ov = cache.cache_overview()
    assert ov["logos"] == 2
    assert ov["pages"] == 1
    assert ov["outbox_files"] == 1 and ov["outbox_bytes"] == 6
    assert ov["db_bytes"] == 6 and ov["wal_bytes"] == 8

    # 5. prune() cleans BOTH disk and expired RAM entries.
    pruned = cache.prune(page_max_age=0, logo_keep_days=0, now=time.time() + 10.0)
    assert pruned["pages_disk"] == 1
    assert pruned["pages_mem"] > 0
    assert pruned["logos_disk"] == 2


def test_outbox_unified_lifecycle_wakeup_replay_and_orphan_sweep(tmp_data_dir: Path) -> None:
    async def _run() -> None:
        async with StorageBundle(tmp_data_dir) as s:
            await s.subs.subscribe(100)
            await s.subs.subscribe(200)
            await s.catalog.news_subscribe("aiocqhttp:GroupMessage:100")

            # 1. Idle claim_due performs ZERO write transactions!
            write_calls = 0
            orig_write = s.db.write

            async def _counting_write(fn):
                nonlocal write_calls
                write_calls += 1
                return await orig_write(fn)

            s.db.write = _counting_write  # type: ignore[method-assign]
            try:
                assert await s.outbox.claim_due("worker-1", 60.0) == []
                assert write_calls == 0
            finally:
                s.db.write = orig_write  # type: ignore[method-assign]

            # 2. prepare_and_commit_batch writes payload BEFORE rows & signals wakeup_event.
            s.outbox.wakeup_event.clear()
            bk_stage = make_batch_key("major_stage", "8001", "stage3")
            batch, delivs = await s.outbox.prepare_and_commit_batch(
                bk_stage,
                "major_stage",
                b"\x89PNGstage3",
                [100],
                entity_id="8001",
                sub_key="stage3",
                caption="Major Stage 3",
            )
            assert batch.payload_path is not None
            assert len(delivs) == 1
            assert s.outbox.wakeup_event.is_set()
            assert await s.outbox.get_payload(bk_stage) == b"\x89PNGstage3"

            # 3. prepare_batch(..., allow_add_targets=True) adds newly subscribed group 200!
            delivs2 = await s.outbox.prepare_batch(bk_stage, "major_stage", [100, 200])
            assert {d.group_id for d in delivs2} == {100, 200}

            # 4. Claim, refresh lease, mute-defer, and auto-wake on unmute.
            claimed = await s.outbox.claim_due("worker-1", 60.0)
            assert len(claimed) == 2
            assert await s.outbox.refresh_claims("worker-1", 120.0) == 2
            await s.outbox.defer(
                bk_stage, "group:100", time.time() + 3600, "群 100 禁言中，等待解禁", worker_id="worker-1"
            )
            await s.outbox.mark_sent(bk_stage, "group:200", worker_id="worker-1")
            assert await s.outbox.claim_due("worker-1", 60.0) == []

            s.outbox.wakeup_event.clear()
            await s.subs.set_group_mute(100, True, "23:00", "08:00")
            assert await s.subs.set_group_mute(100, False) is True
            assert s.outbox.wakeup_event.is_set()
            woken = await s.outbox.claim_due("worker-1", 60.0)
            assert len(woken) == 1 and woken[0].group_id == 100
            await s.outbox.mark_sent(bk_stage, "group:100", worker_id="worker-1")
            assert await s.outbox.delivery_all_sent(bk_stage) is True

            # 5. cancel_delivery transitions claimed row to cancelled immediately.
            bk_start = make_batch_key("start", "2382000", "start")
            await s.outbox.prepare_and_commit_batch(
                bk_start, "start", b"\x89PNGstart", [999], entity_id="2382000", sub_key="start"
            )
            c_start = await s.outbox.claim_due("worker-1", 60.0)
            assert len(c_start) == 1
            cancelled = await s.outbox.cancel_delivery(
                bk_start, "group:999", reason="not subscribed", worker_id="worker-1"
            )
            assert cancelled is not None and cancelled.status == "cancelled"
            assert await s.outbox.claim_due("worker-1", 60.0) == []

            # 6. All 6 kinds + distinct 'expired' vs 'dead' + active-subscriber replay_dead.
            bk_map = make_batch_key("map", "2383000", "m1")
            await s.outbox.prepare_and_commit_batch(
                bk_map, "map", b"\x89PNGmap", [100, 200, 300], entity_id="2383000", sub_key="m1"
            )
            await s.outbox.mark_failed(bk_map, "group:100", "net err", dead=True)
            await s.outbox.mark_expired(bk_map, "group:200", "持续禁言超过 6 小时")
            await s.outbox.mark_failed(bk_map, "group:300", "net err", dead=True)  # unsubscribed

            bk_fin = make_batch_key("finale", "8200", "finale")
            await s.outbox.prepare_and_commit_batch(
                bk_fin, "finale", b"\x89PNGfin", [100], entity_id="8200", sub_key="finale"
            )
            await s.outbox.mark_failed(bk_fin, "group:100", "net err", dead=True)

            bk_morn = make_batch_key("morning", "2026-12-20", "daily")
            await s.outbox.prepare_and_commit_batch(
                bk_morn, "morning", b"\x89PNGmorn", [100], entity_id="2026-12-20", sub_key="daily"
            )
            await s.outbox.mark_failed(bk_morn, "group:100", "net err", dead=True)

            bk_news = make_batch_key("news", "guid-99")
            await s.outbox.prepare_and_commit_batch(
                bk_news,
                "news",
                b"hello news",
                ["aiocqhttp:GroupMessage:100", "aiocqhttp:GroupMessage:999"],
                payload_kind="text",
                entity_id="guid-99",
            )
            await s.outbox.mark_failed(bk_news, "aiocqhttp:GroupMessage:100", "net err", dead=True)
            await s.outbox.mark_failed(bk_news, "aiocqhttp:GroupMessage:999", "net err", dead=True)

            s.outbox.wakeup_event.clear()
            replayed = await s.outbox.replay_dead()
            # Replays: map/100 + finale/100 + morning/100 + news/100 = 4
            # Skips: map/200 (expired), map/300 (unsubscribed), news/999 (unsubscribed)
            assert replayed == 4
            assert s.outbox.wakeup_event.is_set()
            assert (await s.outbox.get_delivery(bk_map, "group:200")).status == "expired"
            assert (await s.outbox.get_delivery(bk_map, "group:300")).status == "dead"
            assert (await s.outbox.get_delivery(bk_news, "aiocqhttp:GroupMessage:999")).status == "dead"

            # 7. prune() deletes old terminal batches AND sweeps orphan .bin files.
            orphan = s.outbox.outbox_dir / "deadbeef-orphan.bin"
            orphan.write_bytes(b"orphan-bytes")
            prune_res = await s.outbox.prune(0, now=time.time() + 10.0)
            assert prune_res["batches_deleted"] == 2  # bk_stage (sent) + bk_start (cancelled)
            assert prune_res["orphans_deleted"] == 1
            assert not orphan.exists()

            # 8. Tampered payload raises StorageError.
            map_batch = await s.outbox.get_batch(bk_map)
            assert map_batch is not None and map_batch.payload_path is not None
            (s.data_dir / map_batch.payload_path).write_bytes(b"corrupt")
            with pytest.raises(StorageError):
                await s.outbox.get_payload(bk_map)

            # 9. Concurrent async writes serialize cleanly with zero database-locked errors.
            async def _burst(idx: int) -> None:
                await s.catalog.mark_pushed(f"burst-{idx}", "m1")
                assert await s.catalog.already_pushed(f"burst-{idx}", "m1")

            await asyncio.gather(*(_burst(i) for i in range(40)))

    asyncio.run(_run())
