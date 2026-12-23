"""Catalog & state repository for teams, rosters, VRS rankings, events, Major stage cache, and news.

Replaces ALL 5 legacy JSON state files (``whitelist.json``, ``pushed.json``, ``done.json`` /
``results_done.json``, ``event_logos.json``, ``news_state.json``) with transactional SQLite tables
and adds 30-day ``major_stage_cache`` persistence immune to 24h page-cache pruning.

Key v2.0 fixes:
- ``vrs_ranking`` keyed by ``team_id`` when available (``entry_key`` PK), eliminating homonymous
  team collisions while remaining 100% lossless across v9 -> v10 migration.
- ``note_watched_event`` respects future ``end_unix`` by default (``force_earlier: bool = False``)
  so ``scan_backstop`` cannot clobber ``next_check_at`` backwards, and allows discovering /
  updating ``end_unix`` later.
- ``news_mark_seen`` deduplicates cleanly in SQLite and trims oldest rows beyond ``keep``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import asdict, is_dataclass
from typing import Any

from .db import Database, group_id_from_umo
from .subscriptions import normalize_group_ids


def _norm_team_key(name: str) -> str:
    return " ".join((name or "").strip().split()).casefold()


def _vrs_entry_key(team_key: str, team_id: str | None) -> str:
    tid = str(team_id or "").strip()
    if tid:
        return f"id:{tid}"
    return f"key:{team_key}"


def _unix_to_seconds(value: int | float) -> float:
    val = float(value or 0)
    if val <= 0:
        return 0.0
    # HLTV timestamps are milliseconds (~1.7e12); tolerate seconds (~1.7e9) too.
    return val / 1000.0 if val > 10**11 else val


def _extract_player_ids(entry: Any) -> set[str]:
    resolved = getattr(entry, "resolved_player_ids", None)
    if resolved:
        return {str(pid).strip() for pid in resolved if str(pid or "").strip()}
    pids = getattr(entry, "player_ids", None)
    if pids:
        return {str(pid).strip() for pid in pids if str(pid or "").strip()}
    players = getattr(entry, "players", None) or []
    out: set[str] = set()
    for item in players:
        if isinstance(item, (tuple, list)) and item:
            pid = str(item[0] or "").strip()
            if pid:
                out.add(pid)
        elif isinstance(item, str) and item.strip():
            out.add(item.strip())
    return out


def _pick_vrs_entry(cands: list[Any], rosters: dict[str, set[str]]) -> Any:
    """Resolve multiple VRS entries sharing the same key by active roster overlap then best rank."""
    if len(cands) == 1:
        return cands[0]
    tkey = _norm_team_key(str(getattr(cands[0], "name", "") or ""))
    roster = rosters.get(tkey, set())

    def score(c: Any) -> tuple[int, int]:
        overlap = len(roster & _extract_player_ids(c))
        rank = getattr(c, "rank", None)
        return (overlap, -(int(rank) if rank else 10**6))

    return max(cands, key=score)


def _stage_recap_push_key(event_id: str, stage_key: str) -> str:
    eid = str(event_id or "").strip()
    sk = str(stage_key or "").strip().lower()
    if not eid or not sk:
        return ""
    return f"{eid}:stage:{sk}"


def _serialize_teams_for_cache(teams: Iterable[Any] | None) -> str:
    if not teams:
        return "[]"
    out: list[dict[str, Any]] = []
    for item in teams:
        if is_dataclass(item) and not isinstance(item, type):
            out.append(asdict(item))
        elif isinstance(item, dict):
            out.append(dict(item))
        elif isinstance(item, str) and item.strip():
            out.append({"name": item.strip(), "team_key": _norm_team_key(item)})
    return json.dumps(out, ensure_ascii=False)


class CatalogRepo:
    """Async repository for HLTV team/player catalog, VRS, events, Major cache, and RSS state."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ———————————————————— Metadata ————————————————————

    async def get_meta(self, key: str) -> str | None:
        k = str(key)

        def _query(conn: sqlite3.Connection) -> str | None:
            row = conn.execute("SELECT value FROM metadata WHERE key = ?", (k,)).fetchone()
            return str(row["value"]) if row else None

        return await self._db.read(_query)

    async def set_meta(self, key: str, value: str) -> None:
        k = str(key)
        v = str(value)

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO metadata(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (k, v),
            )

        await self._db.write(_work)

    async def delete_meta(self, key: str) -> bool:
        k = str(key)

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute("DELETE FROM metadata WHERE key = ?", (k,))
            return cur.rowcount > 0

        return await self._db.write(_work)

    # ———————————————————— Team Index & Player Roster Cache ————————————————————

    async def upsert_ranking(self, teams: Iterable[Any]) -> tuple[int, int]:
        """Bulk-upsert HLTV team ranking and active rosters into ``team_index`` & ``player_team_cache``."""
        items = list(teams)
        now = time.time()

        def _work(conn: sqlite3.Connection) -> tuple[int, int]:
            n_teams = 0
            n_players = 0
            for t in items:
                name = str(getattr(t, "name", "") or "").strip()
                if not name:
                    continue
                tkey = _norm_team_key(name)
                team_id = getattr(t, "team_id", None)
                tid_s = str(team_id).strip() if team_id is not None and str(team_id).strip() else None
                rank = getattr(t, "rank", None)
                logo_url = getattr(t, "logo_url", None)
                rank_change = getattr(t, "rank_change", None)
                country = getattr(t, "country", None)
                conn.execute(
                    """
                    INSERT INTO team_index(
                        team_key, name, team_id, rank, logo_url, rank_change, country, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(team_key) DO UPDATE SET
                        name = excluded.name,
                        team_id = COALESCE(excluded.team_id, team_index.team_id),
                        rank = excluded.rank,
                        logo_url = COALESCE(excluded.logo_url, team_index.logo_url),
                        rank_change = COALESCE(excluded.rank_change, team_index.rank_change),
                        country = COALESCE(excluded.country, team_index.country),
                        updated_at = excluded.updated_at
                    """,
                    (tkey, name, tid_s, rank, logo_url, rank_change, country, now),
                )
                n_teams += 1
                for player in getattr(t, "players", []) or []:
                    if not isinstance(player, (tuple, list)) or len(player) < 2:
                        continue
                    pid = str(player[0] or "").strip()
                    nick = str(player[1] or "").strip()
                    if not pid or not nick:
                        continue
                    conn.execute(
                        """
                        INSERT INTO player_team_cache(player_id, nick, team, team_key, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(player_id) DO UPDATE SET
                            nick = excluded.nick,
                            team = excluded.team,
                            team_key = excluded.team_key,
                            updated_at = excluded.updated_at
                        """,
                        (pid, nick, name, tkey, now),
                    )
                    n_players += 1
            return n_teams, n_players

        return await self._db.write(_work)

    async def note_teams_seen(self, names_list: Iterable[str]) -> None:
        now = time.time()
        rows = [
            (_norm_team_key(n), n.strip(), now)
            for n in names_list
            if isinstance(n, str) and n.strip()
        ]
        if not rows:
            return

        def _work(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                INSERT INTO team_index(team_key, name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(team_key) DO UPDATE SET
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                rows,
            )

        await self._db.write(_work)

    @staticmethod
    def _query_all_index_teams(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT team_key, name, team_id, rank FROM team_index ORDER BY rank IS NULL, rank"
        ).fetchall()
        return [
            {
                "team_key": r["team_key"],
                "name": r["name"],
                "team_id": r["team_id"],
                "rank": r["rank"],
            }
            for r in rows
        ]

    @staticmethod
    def _query_all_index_players(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT p.player_id, p.nick, p.team, p.team_key, t.rank AS team_rank
            FROM player_team_cache AS p
            LEFT JOIN team_index AS t ON t.team_key = p.team_key
            """
        ).fetchall()
        return [
            {
                "player_id": r["player_id"],
                "nick": r["nick"],
                "team": r["team"],
                "team_key": r["team_key"],
                "team_rank": r["team_rank"],
            }
            for r in rows
        ]

    async def all_index_teams(self) -> list[dict[str, Any]]:
        return await self._db.read(self._query_all_index_teams)

    def all_index_teams_sync(self) -> list[dict[str, Any]]:
        """Synchronous helper matching ``TeamCatalogProtocol`` when called off-loop."""
        return self._db.read_sync(self._query_all_index_teams)

    async def all_index_players(self) -> list[dict[str, Any]]:
        return await self._db.read(self._query_all_index_players)

    def all_index_players_sync(self) -> list[dict[str, Any]]:
        """Synchronous helper matching ``PlayerCatalogProtocol`` when called off-loop."""
        return self._db.read_sync(self._query_all_index_players)

    async def roster_overview(self) -> dict[str, Any]:
        def _query(conn: sqlite3.Connection) -> dict[str, Any]:
            t = int(conn.execute("SELECT COUNT(*) AS n FROM team_index").fetchone()["n"])
            p = int(conn.execute("SELECT COUNT(*) AS n FROM player_team_cache").fetchone()["n"])
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'roster_refreshed_at'"
            ).fetchone()
            return {
                "teams": t,
                "players": p,
                "refreshed_at": float(row["value"]) if row and row["value"] else None,
            }

        return await self._db.read(_query)

    async def get_player_team(self, player_id: str) -> dict[str, Any] | None:
        pid = str(player_id).strip()
        if not pid:
            return None

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM player_team_cache WHERE player_id = ?", (pid,)
            ).fetchone()
            if not row:
                return None
            return {
                "player_id": str(row["player_id"]),
                "nick": row["nick"],
                "team": row["team"],
                "team_key": row["team_key"],
                "updated_at": float(row["updated_at"]),
            }

        return await self._db.read(_query)

    async def get_player_team_keys(self, player_ids: Iterable[str]) -> set[str]:
        ids = sorted({str(i).strip() for i in player_ids if str(i or "").strip()})
        if not ids:
            return set()

        def _query(conn: sqlite3.Connection) -> set[str]:
            rows = conn.execute(
                f"SELECT team_key FROM player_team_cache WHERE player_id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
            return {str(r["team_key"]) for r in rows if r["team_key"]}

        return await self._db.read(_query)

    async def set_player_team(
        self,
        player_id: str,
        nick: str,
        team: str | None,
        team_key: str | None,
    ) -> None:
        await self.set_player_teams([(player_id, nick, team, team_key)])

    async def set_player_teams(
        self,
        rows: Iterable[tuple[str, str, str | None, str | None]],
    ) -> None:
        now = time.time()
        payload = [
            (str(pid).strip(), str(nick).strip(), team, team_key, now)
            for pid, nick, team, team_key in rows
            if str(pid or "").strip() and str(nick or "").strip()
        ]
        if not payload:
            return

        def _work(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                INSERT INTO player_team_cache(player_id, nick, team, team_key, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(player_id) DO UPDATE SET
                    nick = excluded.nick,
                    team = excluded.team,
                    team_key = excluded.team_key,
                    updated_at = excluded.updated_at
                """,
                payload,
            )

        await self._db.write(_work)

    async def players_needing_team_refresh(
        self,
        subscribed_ids: Iterable[str],
        older_than_s: float,
    ) -> list[str]:
        ids = list(dict.fromkeys(str(i).strip() for i in subscribed_ids if str(i or "").strip()))
        if not ids:
            return []
        cutoff = time.time() - float(older_than_s)

        def _query(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                f"""
                SELECT player_id, updated_at, team_key
                FROM player_team_cache
                WHERE player_id IN ({','.join('?' * len(ids))})
                """,
                ids,
            ).fetchall()
            fresh = {
                str(r["player_id"])
                for r in rows
                if float(r["updated_at"]) >= cutoff and r["team_key"]
            }
            return [i for i in ids if i not in fresh]

        return await self._db.read(_query)

    async def get_team_roster(
        self,
        team_name: str,
        team_id: str | None = None,
    ) -> list[str]:
        tk = _norm_team_key(team_name)
        tid = str(team_id or "").strip()
        if not tk and not tid:
            return []

        def _extract_nicks(rows: list[sqlite3.Row]) -> list[str]:
            nicks: list[str] = []
            for r in rows:
                n = str(r["nick"] or "").strip()
                if n and n not in nicks:
                    nicks.append(n)
            return nicks[:5]

        def _query(conn: sqlite3.Connection) -> list[str]:
            if tid:
                t_row = conn.execute(
                    "SELECT team_key FROM team_index WHERE team_id = ?", (tid,)
                ).fetchone()
                if t_row and t_row["team_key"]:
                    rows = conn.execute(
                        """
                        SELECT nick FROM player_team_cache
                        WHERE team_key = ?
                        ORDER BY updated_at DESC, player_id ASC
                        LIMIT 10
                        """,
                        (t_row["team_key"],),
                    ).fetchall()
                    nicks = _extract_nicks(rows)
                    if nicks:
                        return nicks
            if tk:
                rows = conn.execute(
                    """
                    SELECT nick FROM player_team_cache
                    WHERE team_key = ? OR LOWER(team) = ?
                    ORDER BY updated_at DESC, player_id ASC
                    LIMIT 10
                    """,
                    (tk, tk),
                ).fetchall()
                nicks = _extract_nicks(rows)
                if nicks:
                    return nicks
                rows = conn.execute(
                    """
                    SELECT nick FROM player_team_cache
                    WHERE team_key LIKE ? OR LOWER(team) LIKE ?
                    ORDER BY updated_at DESC, player_id ASC
                    LIMIT 10
                    """,
                    (f"%{tk}%", f"%{tk}%"),
                ).fetchall()
                return _extract_nicks(rows)
            return []

        return await self._db.read(_query)

    async def get_team_logo(
        self,
        team_name: str,
        team_id: str | None = None,
    ) -> str | None:
        tk = _norm_team_key(team_name)
        tid = str(team_id or "").strip()
        if not tk and not tid:
            return None

        def _query(conn: sqlite3.Connection) -> str | None:
            if tid:
                for table in ("team_index", "vrs_ranking"):
                    row = conn.execute(
                        f"SELECT logo_url FROM {table} "
                        "WHERE team_id = ? AND logo_url IS NOT NULL LIMIT 1",
                        (tid,),
                    ).fetchone()
                    if row and row["logo_url"]:
                        return str(row["logo_url"])
            if tk:
                for table in ("team_index", "vrs_ranking"):
                    row = conn.execute(
                        f"SELECT logo_url FROM {table} "
                        "WHERE team_key = ? AND logo_url IS NOT NULL "
                        "ORDER BY rank IS NULL, rank ASC LIMIT 1",
                        (tk,),
                    ).fetchone()
                    if row and row["logo_url"]:
                        return str(row["logo_url"])
            return None

        return await self._db.read(_query)

    # ———————————————————— Valve Regional Standings (VRS) ————————————————————

    async def upsert_vrs_ranking(
        self,
        teams: Iterable[Any],
        *,
        keep_match_window_s: float = 3600.0,
    ) -> int:
        """Replace VRS snapshot keyed by ``team_id`` when present (avoiding homonym collisions)."""
        now = time.time()
        grouped: dict[str, list[Any]] = {}
        for t in teams:
            name = str(getattr(t, "name", "") or "").strip()
            if not name:
                continue
            tkey = _norm_team_key(name)
            tid = getattr(t, "team_id", None)
            ekey = _vrs_entry_key(tkey, str(tid).strip() if tid is not None else None)
            grouped.setdefault(ekey, []).append(t)
        if not grouped:
            return 0

        def _work(conn: sqlite3.Connection) -> int:
            rosters: dict[str, set[str]] = {}
            for row in conn.execute(
                "SELECT team_key, player_id FROM player_team_cache WHERE team_key IS NOT NULL"
            ).fetchall():
                rosters.setdefault(str(row["team_key"]), set()).add(str(row["player_id"]))

            cutoff = now - max(0.0, float(keep_match_window_s))
            keep_entries: set[str] = set()
            keep_team_keys: set[str] = set()
            for row in conn.execute(
                "SELECT entry_key, team_key FROM vrs_ranking WHERE source = 'match' AND updated_at > ?",
                (cutoff,),
            ).fetchall():
                keep_entries.add(str(row["entry_key"]))
                keep_team_keys.add(str(row["team_key"]))

            for ekey, cands in grouped.items():
                t = _pick_vrs_entry(cands, rosters)
                name = str(getattr(t, "name", "") or "").strip()
                tkey = _norm_team_key(name)
                raw_tid = getattr(t, "team_id", None)
                tid = str(raw_tid).strip() if raw_tid is not None and str(raw_tid).strip() else None

                # Preserve fresh live match VRS updates (whether matched by entry_key or legacy key:<tkey>).
                if ekey in keep_entries:
                    conn.execute(
                        "UPDATE vrs_ranking SET updated_at = ? WHERE entry_key = ?",
                        (now, ekey),
                    )
                    continue
                if f"key:{tkey}" in keep_entries and tkey in keep_team_keys:
                    conn.execute(
                        "UPDATE vrs_ranking SET updated_at = ? WHERE entry_key = ?",
                        (now, f"key:{tkey}"),
                    )
                    continue

                logo_url = getattr(t, "logo_url", None)
                country = getattr(t, "country", None)
                region = str(getattr(t, "region", "") or "")
                source = str(getattr(t, "source", "") or "ranking")
                if source == "match":
                    source = "ranking"
                conn.execute(
                    """
                    INSERT INTO vrs_ranking(
                        entry_key, team_key, name, team_id, rank, points,
                        region, logo_url, country, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(entry_key) DO UPDATE SET
                        team_key = excluded.team_key,
                        name = excluded.name,
                        team_id = COALESCE(excluded.team_id, vrs_ranking.team_id),
                        rank = excluded.rank,
                        points = excluded.points,
                        region = excluded.region,
                        logo_url = COALESCE(excluded.logo_url, vrs_ranking.logo_url),
                        country = COALESCE(excluded.country, vrs_ranking.country),
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (
                        ekey,
                        tkey,
                        name,
                        tid,
                        getattr(t, "rank", None),
                        getattr(t, "points", None),
                        region,
                        logo_url,
                        country,
                        source,
                        now,
                    ),
                )
            conn.execute("DELETE FROM vrs_ranking WHERE updated_at < ?", (now,))
            return len(grouped)

        return await self._db.write(_work)

    async def note_vrs_from_match(
        self,
        pairs: Iterable[tuple[Any, ...]],
    ) -> int:
        """Record real-time VRS rank updates observed on match pages.

        Accepts either ``(name, rank, points)`` or ``(name, rank, points, team_id)`` tuples.
        """
        now = time.time()
        parsed: list[tuple[str, str, int, int | None, str | None]] = []
        for item in pairs:
            if len(item) < 3:
                continue
            name = str(item[0] or "").strip()
            rank = item[1]
            points = item[2]
            raw_tid = item[3] if len(item) >= 4 else None
            tid = str(raw_tid).strip() if raw_tid is not None and str(raw_tid).strip() else None
            if name and rank:
                parsed.append((_norm_team_key(name), name, int(rank), points, tid))
        if not parsed:
            return 0

        def _work(conn: sqlite3.Connection) -> int:
            for tkey, name, rank, points, tid in parsed:
                if tid:
                    ekey = _vrs_entry_key(tkey, tid)
                else:
                    # Prefer matching an existing VRS row aligned with team_index.team_id or best rank.
                    existing = conn.execute(
                        """
                        SELECT v.entry_key, v.team_id
                        FROM vrs_ranking AS v
                        LEFT JOIN team_index AS t
                          ON t.team_key = v.team_key AND t.team_id = v.team_id
                        WHERE v.team_key = ?
                        ORDER BY (t.team_id IS NOT NULL) DESC, v.rank IS NULL, v.rank ASC
                        LIMIT 1
                        """,
                        (tkey,),
                    ).fetchone()
                    if existing:
                        ekey = str(existing["entry_key"])
                        tid = existing["team_id"]
                    else:
                        ekey = _vrs_entry_key(tkey, None)

                conn.execute(
                    """
                    INSERT INTO vrs_ranking(
                        entry_key, team_key, name, team_id, rank, points, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'match', ?)
                    ON CONFLICT(entry_key) DO UPDATE SET
                        team_key = excluded.team_key,
                        name = excluded.name,
                        team_id = COALESCE(excluded.team_id, vrs_ranking.team_id),
                        rank = excluded.rank,
                        points = COALESCE(excluded.points, vrs_ranking.points),
                        source = 'match',
                        updated_at = excluded.updated_at
                    """,
                    (ekey, tkey, name, tid, rank, points, now),
                )
            return len(parsed)

        return await self._db.write(_work)

    async def vrs_ranks(self) -> dict[str, int]:
        """Return ``{team_key: rank}`` preferring active ``team_index`` IDs on homonym ties."""

        def _query(conn: sqlite3.Connection) -> dict[str, int]:
            rows = conn.execute(
                """
                SELECT v.team_key, v.rank, (t.team_id IS NOT NULL) AS matched_idx
                FROM vrs_ranking AS v
                LEFT JOIN team_index AS t
                  ON t.team_key = v.team_key AND t.team_id = v.team_id
                WHERE v.rank IS NOT NULL AND v.rank > 0
                ORDER BY matched_idx DESC, v.rank ASC
                """
            ).fetchall()
            out: dict[str, int] = {}
            for r in rows:
                tk = str(r["team_key"])
                if tk not in out:
                    out[tk] = int(r["rank"])
            return out

        return await self._db.read(_query)

    async def vrs_ranks_by_id(self) -> dict[str, int]:
        """Return ``{team_id: rank}`` for collision-free ID lookups."""

        def _query(conn: sqlite3.Connection) -> dict[str, int]:
            rows = conn.execute(
                """
                SELECT team_id, rank FROM vrs_ranking
                WHERE team_id IS NOT NULL AND TRIM(team_id) != ''
                  AND rank IS NOT NULL AND rank > 0
                ORDER BY rank ASC
                """
            ).fetchall()
            out: dict[str, int] = {}
            for r in rows:
                tid = str(r["team_id"]).strip()
                if tid and tid not in out:
                    out[tid] = int(r["rank"])
            return out

        return await self._db.read(_query)

    async def vrs_overview(self) -> dict[str, Any]:
        def _query(conn: sqlite3.Connection) -> dict[str, Any]:
            n = int(conn.execute("SELECT COUNT(*) AS n FROM vrs_ranking").fetchone()["n"])
            m = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM vrs_ranking WHERE source = 'match'"
                ).fetchone()["n"]
            )
            ts_row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'vrs_refreshed_at'"
            ).fetchone()
            snap_row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'vrs_snapshot_date'"
            ).fetchone()
            return {
                "teams": n,
                "from_match": m,
                "refreshed_at": float(ts_row["value"]) if ts_row and ts_row["value"] else None,
                "snapshot": str(snap_row["value"]) if snap_row and snap_row["value"] else "",
            }

        return await self._db.read(_query)

    async def get_ranking_overview(
        self,
        source: str = "vrs",
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        src = "hltv" if str(source or "").strip().lower() == "hltv" else "vrs"
        lim = max(1, int(limit))

        def _query(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            if src == "vrs":
                rows = conn.execute(
                    """
                    SELECT v.team_key, v.name, v.team_id, v.rank, v.points, v.region,
                           COALESCE(
                               v.logo_url,
                               (SELECT t.logo_url FROM team_index AS t
                                WHERE v.team_id IS NOT NULL AND t.team_id = v.team_id
                                  AND t.logo_url IS NOT NULL
                                ORDER BY t.updated_at DESC LIMIT 1),
                               (SELECT t.logo_url FROM team_index AS t
                                WHERE t.team_key = v.team_key AND t.logo_url IS NOT NULL
                                LIMIT 1)
                           ) AS logo_url,
                           COALESCE(
                               v.country,
                               (SELECT t.country FROM team_index AS t
                                WHERE v.team_id IS NOT NULL AND t.team_id = v.team_id
                                  AND t.country IS NOT NULL
                                ORDER BY t.updated_at DESC LIMIT 1),
                               (SELECT t.country FROM team_index AS t
                                WHERE t.team_key = v.team_key AND t.country IS NOT NULL
                                LIMIT 1)
                           ) AS country
                    FROM vrs_ranking AS v
                    WHERE v.rank IS NOT NULL AND v.rank > 0
                    ORDER BY v.rank ASC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
                total = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM vrs_ranking WHERE rank IS NOT NULL AND rank > 0"
                    ).fetchone()["n"]
                )
                ts_row = conn.execute(
                    "SELECT value FROM metadata WHERE key = 'vrs_refreshed_at'"
                ).fetchone()
                snap_row = conn.execute(
                    "SELECT value FROM metadata WHERE key = 'vrs_snapshot_date'"
                ).fetchone()
                ts_val = float(ts_row["value"]) if ts_row and ts_row["value"] else None
                snapshot = str(snap_row["value"]) if snap_row and snap_row["value"] else ""
            else:
                rows = conn.execute(
                    """
                    SELECT team_key, name, team_id, rank, logo_url, rank_change, country
                    FROM team_index
                    WHERE rank IS NOT NULL AND rank > 0
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
                total = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM team_index WHERE rank IS NOT NULL AND rank > 0"
                    ).fetchone()["n"]
                )
                ts_row = conn.execute(
                    "SELECT value FROM metadata WHERE key = 'roster_refreshed_at'"
                ).fetchone()
                ts_val = float(ts_row["value"]) if ts_row and ts_row["value"] else None
                snapshot = ""

            meta = {
                "source": src,
                "total_teams": total if rows else 0,
                "refreshed_at": ts_val,
                "snapshot": snapshot,
            }
            if not rows:
                return [], meta

            team_keys = list(dict.fromkeys(str(r["team_key"]) for r in rows if r["team_key"]))
            rosters: dict[str, list[str]] = {}
            if team_keys:
                p_rows = conn.execute(
                    f"""
                    SELECT team_key, nick
                    FROM player_team_cache
                    WHERE team_key IN ({','.join('?' * len(team_keys))})
                    ORDER BY updated_at DESC, player_id ASC
                    """,
                    team_keys,
                ).fetchall()
                for pr in p_rows:
                    tk = str(pr["team_key"])
                    nick = str(pr["nick"] or "").strip()
                    if tk and nick:
                        lst = rosters.setdefault(tk, [])
                        if nick not in lst:
                            lst.append(nick)

            teams: list[dict[str, Any]] = []
            for r in rows:
                tk = str(r["team_key"])
                keys = r.keys()
                teams.append(
                    {
                        "rank": int(r["rank"]),
                        "name": str(r["name"]),
                        "team_key": tk,
                        "team_id": str(r["team_id"]) if r["team_id"] else None,
                        "points": (
                            int(r["points"])
                            if "points" in keys and r["points"] is not None
                            else None
                        ),
                        "region": str(r["region"]) if "region" in keys and r["region"] else "",
                        "logo_url": (
                            str(r["logo_url"]) if "logo_url" in keys and r["logo_url"] else None
                        ),
                        "rank_change": (
                            str(r["rank_change"])
                            if "rank_change" in keys and r["rank_change"]
                            else None
                        ),
                        "country": (
                            str(r["country"]) if "country" in keys and r["country"] else None
                        ),
                        "players": rosters.get(tk, [])[:5],
                    }
                )
            return teams, meta

        return await self._db.read(_query)

    # ———————————————————— Whitelist Events (SQLite) ————————————————————

    async def update_whitelist(self, events: Iterable[tuple[str, str, str]]) -> int:
        now = time.time()
        rows = [
            (str(eid).strip(), str(slug or "").strip(), str(name or "").strip(), now)
            for eid, slug, name in events
            if str(eid or "").strip()
        ]
        if not rows:
            return 0

        def _work(conn: sqlite3.Connection) -> int:
            conn.executemany(
                """
                INSERT INTO whitelist_events(event_id, slug, name, last_seen)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    slug = CASE WHEN excluded.slug != '' THEN excluded.slug ELSE whitelist_events.slug END,
                    name = CASE WHEN excluded.name != '' THEN excluded.name ELSE whitelist_events.name END,
                    last_seen = excluded.last_seen
                """,
                rows,
            )
            return len(rows)

        return await self._db.write(_work)

    async def prune_whitelist(self, sticky_days: int) -> int:
        cutoff = time.time() - max(0, int(sticky_days)) * 86400

        def _work(conn: sqlite3.Connection) -> int:
            cur = conn.execute("DELETE FROM whitelist_events WHERE last_seen < ?", (cutoff,))
            return int(cur.rowcount)

        return await self._db.write(_work)

    async def whitelist_event_ids(self) -> set[str]:
        def _query(conn: sqlite3.Connection) -> set[str]:
            rows = conn.execute("SELECT event_id FROM whitelist_events").fetchall()
            return {str(r["event_id"]) for r in rows}

        return await self._db.read(_query)

    async def whitelist_slugs(self) -> set[str]:
        def _query(conn: sqlite3.Connection) -> set[str]:
            rows = conn.execute(
                "SELECT slug FROM whitelist_events WHERE slug IS NOT NULL AND slug != ''"
            ).fetchall()
            return {str(r["slug"]) for r in rows}

        return await self._db.read(_query)

    async def whitelist_view(self) -> dict[str, dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            rows = conn.execute(
                "SELECT event_id, slug, name, last_seen FROM whitelist_events"
            ).fetchall()
            return {
                str(r["event_id"]): {
                    "slug": str(r["slug"] or ""),
                    "name": str(r["name"] or ""),
                    "last_seen": float(r["last_seen"]),
                }
                for r in rows
            }

        return await self._db.read(_query)

    # ———————————————————— Pushed Maps & Done Matches (SQLite) ————————————————————

    async def already_pushed(self, match_id: str, map_key: str) -> bool:
        mid = str(match_id or "").strip()
        mkey = str(map_key or "").strip()
        if not mid or not mkey:
            return False

        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM pushed_maps WHERE match_id = ? AND map_key = ?",
                (mid, mkey),
            ).fetchone()
            return bool(row)

        return await self._db.read(_query)

    async def mark_pushed(self, match_id: str, map_key: str) -> None:
        mid = str(match_id or "").strip()
        mkey = str(map_key or "").strip()
        if not mid or not mkey:
            return
        now = time.time()

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO pushed_maps(match_id, map_key, pushed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(match_id, map_key) DO NOTHING
                """,
                (mid, mkey, now),
            )

        await self._db.write(_work)

    async def forget_old_pushed(self, keep: int = 400) -> int:
        if keep < 0:
            raise ValueError("keep 不能为负数")

        def _work(conn: sqlite3.Connection) -> int:
            if keep == 0:
                cur = conn.execute("DELETE FROM pushed_maps")
                return int(cur.rowcount)
            cur = conn.execute(
                """
                DELETE FROM pushed_maps
                WHERE match_id NOT IN (
                    SELECT match_id
                    FROM pushed_maps
                    GROUP BY match_id
                    ORDER BY MAX(pushed_at) DESC
                    LIMIT ?
                )
                """,
                (int(keep),),
            )
            return int(cur.rowcount)

        return await self._db.write(_work)

    async def is_done(self, match_id: str) -> bool:
        mid = str(match_id or "").strip()
        if not mid:
            return False

        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM done_matches WHERE match_id = ?", (mid,)
            ).fetchone()
            return bool(row)

        return await self._db.read(_query)

    async def mark_done(self, match_id: str, *, keep: int = 500) -> None:
        if keep <= 0:
            raise ValueError("keep 必须大于 0")
        mid = str(match_id or "").strip()
        if not mid:
            return
        now = time.time()

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO done_matches(match_id, done_at)
                VALUES (?, ?)
                ON CONFLICT(match_id) DO NOTHING
                """,
                (mid, now),
            )
            conn.execute(
                """
                DELETE FROM done_matches
                WHERE match_id NOT IN (
                    SELECT match_id FROM done_matches
                    ORDER BY done_at DESC
                    LIMIT ?
                )
                """,
                (int(keep),),
            )

        await self._db.write(_work)

    # ———————————————————— Event Logos (SQLite) ————————————————————

    async def get_event_logo_url(self, event_id: str) -> str | None:
        eid = str(event_id or "").strip()
        if not eid:
            return None

        def _query(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT url FROM event_logos WHERE event_id = ?", (eid,)
            ).fetchone()
            return str(row["url"]) if row and row["url"] else None

        return await self._db.read(_query)

    async def set_event_logo_url(self, event_id: str, url: str) -> None:
        eid = str(event_id or "").strip()
        url_s = str(url or "").strip()
        if not eid or not url_s:
            return
        now = time.time()

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO event_logos(event_id, url, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    url = excluded.url,
                    updated_at = excluded.updated_at
                WHERE event_logos.url != excluded.url
                """,
                (eid, url_s, now),
            )

        await self._db.write(_work)

    async def prune_event_logos(self, keep_days: int = 180) -> int:
        cutoff = time.time() - max(0, int(keep_days)) * 86400

        def _work(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                DELETE FROM event_logos
                WHERE updated_at < ?
                  AND event_id NOT IN (SELECT event_id FROM whitelist_events)
                """,
                (cutoff,),
            )
            return int(cur.rowcount)

        return await self._db.write(_work)

    # ———————————————————— Morning Reports ————————————————————

    async def has_morning_report_pushed(self, report_date: str) -> bool:
        d = str(report_date or "").strip()
        if not d:
            return False

        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM morning_reports WHERE report_date = ?", (d,)
            ).fetchone()
            return bool(row)

        return await self._db.read(_query)

    async def record_morning_report_pushed(
        self,
        report_date: str,
        groups_count: int = 0,
    ) -> None:
        d = str(report_date or "").strip()
        if not d:
            return
        now = time.time()

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT OR REPLACE INTO morning_reports(report_date, pushed_at, groups_count)
                VALUES (?, ?, ?)
                """,
                (d, now, int(groups_count)),
            )

        await self._db.write(_work)

    # ———————————————————— Event Finale Pushes & Watch State ————————————————————

    async def has_event_finale_pushed(self, event_id: str, group_id: int) -> bool:
        eid = str(event_id or "").strip()
        gid = normalize_group_ids([group_id])[0]
        if not eid:
            return False

        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM event_finale_pushes WHERE event_id = ? AND group_id = ?",
                (eid, gid),
            ).fetchone()
            return bool(row)

        return await self._db.read(_query)

    async def filter_unpushed_finale_groups(
        self,
        event_id: str,
        group_ids: Iterable[int],
    ) -> list[int]:
        eid = str(event_id or "").strip()
        gids = normalize_group_ids(group_ids)
        if not eid or not gids:
            return []

        def _query(conn: sqlite3.Connection) -> list[int]:
            rows = conn.execute(
                f"SELECT group_id FROM event_finale_pushes "
                f"WHERE event_id = ? AND group_id IN ({','.join('?' * len(gids))})",
                [eid, *gids],
            ).fetchall()
            pushed = {int(r["group_id"]) for r in rows}
            return [g for g in gids if g not in pushed]

        return await self._db.read(_query)

    async def record_event_finale_pushed(
        self,
        event_id: str,
        group_ids: Iterable[int],
    ) -> None:
        eid = str(event_id or "").strip()
        gids = normalize_group_ids(group_ids)
        if not eid or not gids:
            return
        now = time.time()

        def _work(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                INSERT OR IGNORE INTO event_finale_pushes(event_id, group_id, pushed_at)
                VALUES (?, ?, ?)
                """,
                ((eid, gid, now) for gid in gids),
            )

        await self._db.write(_work)

    async def has_major_stage_recap_pushed(
        self,
        event_id: str,
        stage_key: str,
        group_id: int,
    ) -> bool:
        key = _stage_recap_push_key(event_id, stage_key)
        return await self.has_event_finale_pushed(key, group_id) if key else False

    async def has_any_major_stage_recap_pushed(
        self,
        event_id: str,
        stage_key: str,
    ) -> bool:
        key = _stage_recap_push_key(event_id, stage_key)
        if not key:
            return False

        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM event_finale_pushes WHERE event_id = ? LIMIT 1", (key,)
            ).fetchone()
            return bool(row)

        return await self._db.read(_query)

    async def filter_unpushed_stage_recap_groups(
        self,
        event_id: str,
        stage_key: str,
        group_ids: Iterable[int],
    ) -> list[int]:
        key = _stage_recap_push_key(event_id, stage_key)
        return await self.filter_unpushed_finale_groups(key, group_ids) if key else []

    async def record_major_stage_recap_pushed(
        self,
        event_id: str,
        stage_key: str,
        group_ids: Iterable[int],
    ) -> None:
        key = _stage_recap_push_key(event_id, stage_key)
        if key:
            await self.record_event_finale_pushed(key, group_ids)

    async def note_watched_event(
        self,
        event_id: str,
        *,
        slug: str = "",
        name: str = "",
        end_unix: int = 0,
        next_check_at: float | None = None,
        force_earlier: bool = False,
        now: float | None = None,
    ) -> None:
        """Register or update an event watched for finale/stage-recap detection.

        Fixes v1 bug where ``scan_backstop`` clobbered ``next_check_at`` backwards even while
        ``end_unix`` was still in the future:
        - By default (``force_earlier=False``), when ``end_unix`` is in the future,
          ``next_check_at`` will NOT be pulled earlier than ``end_unix``.
        - Discovering a future ``end_unix`` later updates ``end_unix`` and pushes an
          overly-early ``next_check_at`` out to ``end_unix`` (unless ``force_earlier=True``).
        - Pass ``force_earlier=True`` when a Grand Final / Major Stage decider finishes early.
        """
        eid = str(event_id or "").strip()
        if not eid:
            return
        ts = time.time() if now is None else float(now)
        slug_s = str(slug or "").strip()
        name_s = str(name or "").strip()
        eu = int(end_unix or 0)

        def _work(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                """
                SELECT slug, name, end_unix, next_check_at, finalized_at
                FROM event_finale_state
                WHERE event_id = ?
                """,
                (eid,),
            ).fetchone()
            if row is None:
                end_sec = _unix_to_seconds(eu)
                if next_check_at is not None:
                    chk = float(next_check_at)
                    if not force_earlier and end_sec > ts and chk < end_sec:
                        chk = end_sec
                else:
                    chk = end_sec if end_sec > ts else ts
                conn.execute(
                    """
                    INSERT INTO event_finale_state(
                        event_id, slug, name, end_unix, retry_count, next_check_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, ?, ?)
                    """,
                    (eid, slug_s, name_s, eu, chk, ts),
                )
                return

            if row["finalized_at"] is not None:
                return

            new_slug = slug_s or str(row["slug"] or "")
            new_name = name_s or str(row["name"] or "")
            old_eu = int(row["end_unix"] or 0)
            new_eu = eu if eu > 0 else old_eu
            old_chk = float(row["next_check_at"] or 0.0)
            eff_end_sec = _unix_to_seconds(new_eu)

            if force_earlier and next_check_at is not None:
                cand = float(next_check_at)
                new_chk = min(old_chk, cand) if old_chk > 0 else cand
            elif eff_end_sec > ts:
                # Event end is still in the future: never pull next_check_at before eff_end_sec.
                if next_check_at is not None:
                    cand = float(next_check_at)
                    if cand < eff_end_sec:
                        new_chk = max(old_chk, eff_end_sec)
                    else:
                        new_chk = min(old_chk, cand) if old_chk >= eff_end_sec else cand
                else:
                    new_chk = max(old_chk, eff_end_sec) if old_eu == 0 else old_chk
            else:
                if next_check_at is not None:
                    cand = float(next_check_at)
                    new_chk = min(old_chk, cand) if old_chk > 0 else cand
                else:
                    new_chk = old_chk

            conn.execute(
                """
                UPDATE event_finale_state
                SET slug = ?, name = ?, end_unix = ?, next_check_at = ?, updated_at = ?
                WHERE event_id = ?
                """,
                (new_slug, new_name, new_eu, new_chk, ts, eid),
            )

        await self._db.write(_work)

    async def get_finale_state(self, event_id: str) -> dict[str, Any] | None:
        eid = str(event_id or "").strip()
        if not eid:
            return None

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM event_finale_state WHERE event_id = ?", (eid,)
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._db.read(_query)

    async def list_due_finale_events(
        self,
        *,
        now: float | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """
                SELECT * FROM event_finale_state
                WHERE finalized_at IS NULL AND next_check_at <= ?
                ORDER BY next_check_at ASC, updated_at ASC
                LIMIT ?
                """,
                (ts, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

        return await self._db.read(_query)

    async def update_finale_state(
        self,
        event_id: str,
        *,
        slug: str | None = None,
        name: str | None = None,
        end_unix: int | None = None,
        first_ended_at: float | None = None,
        retry_count: int | None = None,
        next_check_at: float | None = None,
        finalized_at: float | None = None,
    ) -> None:
        eid = str(event_id or "").strip()
        if not eid:
            return
        now = time.time()
        fields: list[str] = ["updated_at = ?"]
        params: list[object] = [now]
        if slug is not None:
            fields.append("slug = ?")
            params.append(str(slug))
        if name is not None:
            fields.append("name = ?")
            params.append(str(name))
        if end_unix is not None:
            fields.append("end_unix = ?")
            params.append(int(end_unix))
        if first_ended_at is not None:
            fields.append("first_ended_at = ?")
            params.append(float(first_ended_at))
        if retry_count is not None:
            fields.append("retry_count = ?")
            params.append(int(retry_count))
        if next_check_at is not None:
            fields.append("next_check_at = ?")
            params.append(float(next_check_at))
        if finalized_at is not None:
            fields.append("finalized_at = ?")
            params.append(float(finalized_at))
        params.append(eid)

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"UPDATE event_finale_state SET {', '.join(fields)} WHERE event_id = ?",
                params,
            )

        await self._db.write(_work)

    # ———————————————————— Major Stage 30-Day Cache ————————————————————

    async def save_major_stage_cache(
        self,
        event_id: str,
        *,
        stage_key: str = "",
        url: str = "",
        html: str = "",
        teams: Iterable[Any] | None = None,
        player_ids: Iterable[str] | None = None,
        ttl_days: float = 30.0,
        now: float | None = None,
    ) -> None:
        """Persist Major Stage HTML and/or participant lists for 30 days in SQLite."""
        eid = str(event_id or "").strip()
        if not eid:
            return
        ts = time.time() if now is None else float(now)
        expires = ts + max(1.0, float(ttl_days)) * 86400.0
        teams_json = _serialize_teams_for_cache(teams)
        pids = list(dict.fromkeys(str(p).strip() for p in (player_ids or ()) if str(p or "").strip()))
        pids_json = json.dumps(pids)

        def _work(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO major_stage_cache(
                    event_id, stage_key, url, html, teams_json, player_ids_json,
                    updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    stage_key = CASE WHEN excluded.stage_key != '' THEN excluded.stage_key ELSE major_stage_cache.stage_key END,
                    url = CASE WHEN excluded.url != '' THEN excluded.url ELSE major_stage_cache.url END,
                    html = CASE WHEN excluded.html != '' THEN excluded.html ELSE major_stage_cache.html END,
                    teams_json = CASE WHEN excluded.teams_json != '[]' THEN excluded.teams_json ELSE major_stage_cache.teams_json END,
                    player_ids_json = CASE WHEN excluded.player_ids_json != '[]' THEN excluded.player_ids_json ELSE major_stage_cache.player_ids_json END,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (
                    eid,
                    str(stage_key or "").strip(),
                    str(url or "").strip(),
                    str(html or ""),
                    teams_json,
                    pids_json,
                    ts,
                    expires,
                ),
            )

        await self._db.write(_work)

    @staticmethod
    def _decode_major_stage_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            teams = json.loads(str(row["teams_json"] or "[]"))
        except ValueError:
            teams = []
        try:
            player_ids = json.loads(str(row["player_ids_json"] or "[]"))
        except ValueError:
            player_ids = []
        return {
            "event_id": str(row["event_id"]),
            "stage_key": str(row["stage_key"] or ""),
            "url": str(row["url"] or ""),
            "html": str(row["html"] or ""),
            "teams": teams if isinstance(teams, list) else [],
            "player_ids": player_ids if isinstance(player_ids, list) else [],
            "updated_at": float(row["updated_at"]),
            "expires_at": float(row["expires_at"]),
        }

    async def get_major_stage_cache(
        self,
        event_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        eid = str(event_id or "").strip()
        if not eid:
            return None
        ts = time.time() if now is None else float(now)

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM major_stage_cache WHERE event_id = ? AND expires_at >= ?",
                (eid, ts),
            ).fetchone()
            return self._decode_major_stage_row(row) if row is not None else None

        return await self._db.read(_query)

    async def load_major_stage_cache(
        self,
        event_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Alias for :meth:`get_major_stage_cache`."""
        return await self.get_major_stage_cache(event_id, now=now)

    async def prune_old(
        self,
        *,
        whitelist_sticky_days: int = 3,
        pushed_keep: int = 400,
        event_logo_keep_days: int = 180,
        now: float | None = None,
    ) -> dict[str, int]:
        """Run daily retention cleanup across catalog tables."""
        wl = await self.prune_whitelist(whitelist_sticky_days)
        pushed = await self.forget_old_pushed(pushed_keep)
        logos = await self.prune_event_logos(event_logo_keep_days)
        major_stages = await self.prune_major_stage_cache(now=now)
        return {
            "whitelist_pruned": wl,
            "pushed_pruned": pushed,
            "event_logos_pruned": logos,
            "major_stage_pruned": major_stages,
        }

    async def get_major_stage_cache_by_url(
        self,
        url: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        u = str(url or "").strip()
        if not u:
            return None
        ts = time.time() if now is None else float(now)

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT * FROM major_stage_cache
                WHERE url = ? AND expires_at >= ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (u, ts),
            ).fetchone()
            return self._decode_major_stage_row(row) if row is not None else None

        return await self._db.read(_query)

    async def get_major_stage_caches(
        self,
        event_ids: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(eid).strip() for eid in event_ids if str(eid or "").strip()))
        if not ids:
            return []
        ts = time.time() if now is None else float(now)

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                f"""
                SELECT * FROM major_stage_cache
                WHERE event_id IN ({','.join('?' * len(ids))})
                  AND expires_at >= ?
                ORDER BY updated_at ASC
                """,
                [*ids, ts],
            ).fetchall()
            return [self._decode_major_stage_row(r) for r in rows]

        return await self._db.read(_query)

    async def prune_major_stage_cache(self, *, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)

        def _work(conn: sqlite3.Connection) -> int:
            cur = conn.execute("DELETE FROM major_stage_cache WHERE expires_at < ?", (ts,))
            return int(cur.rowcount)

        return await self._db.write(_work)

    # ———————————————————— HLTV RSS News State (SQLite) ————————————————————

    async def news_subscribers(self) -> list[str]:
        def _query(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                "SELECT unified_msg_origin FROM news_subscribers ORDER BY created_at ASC, unified_msg_origin ASC"
            ).fetchall()
            return [str(r["unified_msg_origin"]) for r in rows]

        return await self._db.read(_query)

    async def news_subscribe(self, unified_msg_origin: str) -> bool:
        umo = str(unified_msg_origin or "").strip()
        if not umo:
            return False
        now = time.time()
        gid = group_id_from_umo(umo)

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO news_subscribers(unified_msg_origin, group_id, created_at)
                VALUES (?, ?, ?)
                """,
                (umo, gid, now),
            )
            return cur.rowcount == 1

        return await self._db.write(_work)

    async def news_unsubscribe(self, unified_msg_origin: str) -> bool:
        umo = str(unified_msg_origin or "").strip()
        if not umo:
            return False
        now = time.time()

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "DELETE FROM news_subscribers WHERE unified_msg_origin = ?", (umo,)
            )
            affected = conn.execute(
                """
                SELECT DISTINCT batch_key FROM outbox_deliveries
                WHERE kind = 'news' AND target_umo = ? AND status IN ('pending', 'retry')
                """,
                (umo,),
            ).fetchall()
            conn.execute(
                """
                UPDATE outbox_deliveries
                SET status = 'cancelled', last_error = 'news subscription removed',
                    next_retry_at = NULL, updated_at = ?, cancelled_at = ?,
                    claim_owner = NULL, claim_until = NULL
                WHERE kind = 'news' AND target_umo = ? AND status IN ('pending', 'retry')
                """,
                (now, now, umo),
            )
            if affected:
                conn.executemany(
                    "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                    ((now, row["batch_key"]) for row in affected),
                )
            return cur.rowcount == 1

        return await self._db.write(_work)

    async def news_unsubscribe_group(self, group_id: int) -> int:
        gid = normalize_group_ids([group_id])[0]
        now = time.time()

        def _work(conn: sqlite3.Connection) -> int:
            sub_rows = conn.execute(
                "SELECT unified_msg_origin FROM news_subscribers WHERE group_id = ?", (gid,)
            ).fetchall()
            umos = [str(r["unified_msg_origin"]) for r in sub_rows]
            cur = conn.execute("DELETE FROM news_subscribers WHERE group_id = ?", (gid,))
            affected = conn.execute(
                """
                SELECT DISTINCT batch_key FROM outbox_deliveries
                WHERE kind = 'news' AND group_id = ? AND status IN ('pending', 'retry')
                """,
                (gid,),
            ).fetchall()
            conn.execute(
                """
                UPDATE outbox_deliveries
                SET status = 'cancelled', last_error = 'news subscription removed',
                    next_retry_at = NULL, updated_at = ?, cancelled_at = ?,
                    claim_owner = NULL, claim_until = NULL
                WHERE kind = 'news' AND group_id = ? AND status IN ('pending', 'retry')
                """,
                (now, now, gid),
            )
            if affected:
                conn.executemany(
                    "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                    ((now, row["batch_key"]) for row in affected),
                )
            return max(int(cur.rowcount), len(umos))

        return await self._db.write(_work)

    async def news_seen_guids(self) -> list[str]:
        def _query(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                "SELECT guid FROM news_seen_guids ORDER BY seen_at ASC, guid ASC"
            ).fetchall()
            return [str(r["guid"]) for r in rows]

        return await self._db.read(_query)

    async def news_is_seen(self, guid: str) -> bool:
        g = str(guid or "").strip()
        if not g:
            return False

        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM news_seen_guids WHERE guid = ?", (g,)
            ).fetchone()
            return bool(row)

        return await self._db.read(_query)

    async def news_initialized(self) -> bool:
        def _query(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'news_initialized'"
            ).fetchone()
            if row and str(row["value"]) == "1":
                return True
            return bool(conn.execute("SELECT 1 FROM news_seen_guids LIMIT 1").fetchone())

        return await self._db.read(_query)

    async def news_mark_seen(
        self,
        guids: Iterable[str],
        *,
        keep: int = 500,
        initialized: bool = True,
    ) -> None:
        """Deduplicate and record seen RSS GUIDs, trimming oldest entries beyond ``keep``."""
        incoming = list(dict.fromkeys(str(g).strip() for g in guids if str(g or "").strip()))
        if not incoming and not initialized:
            return
        now = time.time()
        limit = max(1, int(keep))

        def _work(conn: sqlite3.Connection) -> None:
            if incoming:
                total = len(incoming)
                conn.executemany(
                    """
                    INSERT INTO news_seen_guids(guid, seen_at)
                    VALUES (?, ?)
                    ON CONFLICT(guid) DO UPDATE SET seen_at = excluded.seen_at
                    """,
                    ((guid, now + idx * 1e-6) for idx, guid in enumerate(incoming)),
                )
                if total > 0:
                    conn.execute(
                        """
                        DELETE FROM news_seen_guids
                        WHERE guid NOT IN (
                            SELECT guid FROM news_seen_guids
                            ORDER BY seen_at DESC
                            LIMIT ?
                        )
                        """,
                        (limit,),
                    )
            if initialized:
                conn.execute(
                    """
                    INSERT INTO metadata(key, value) VALUES ('news_initialized', '1')
                    ON CONFLICT(key) DO UPDATE SET value = '1'
                    """
                )

        await self._db.write(_work)

    async def news_http_cache(self, cache_key: str = "default") -> dict[str, str]:
        ck = str(cache_key or "default").strip() or "default"

        def _query(conn: sqlite3.Connection) -> dict[str, str]:
            row = conn.execute(
                "SELECT etag, last_modified, xml FROM news_http_cache WHERE cache_key = ?",
                (ck,),
            ).fetchone()
            if not row:
                return {"etag": "", "last_modified": "", "xml": ""}
            return {
                "etag": str(row["etag"] or ""),
                "last_modified": str(row["last_modified"] or ""),
                "xml": str(row["xml"] or ""),
            }

        return await self._db.read(_query)

    async def news_set_http_cache(
        self,
        *,
        etag: str = "",
        last_modified: str = "",
        xml: str = "",
        cache_key: str = "default",
    ) -> None:
        ck = str(cache_key or "default").strip() or "default"
        now = time.time()
        etag_s = str(etag or "").strip()
        lm_s = str(last_modified or "").strip()
        xml_s = str(xml or "")[:2_000_000]

        def _work(conn: sqlite3.Connection) -> None:
            prev = conn.execute(
                "SELECT xml FROM news_http_cache WHERE cache_key = ?", (ck,)
            ).fetchone()
            effective_xml = xml_s if xml_s else (str(prev["xml"]) if prev else "")
            conn.execute(
                """
                INSERT INTO news_http_cache(cache_key, etag, last_modified, xml, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    etag = excluded.etag,
                    last_modified = excluded.last_modified,
                    xml = excluded.xml,
                    updated_at = excluded.updated_at
                """,
                (ck, etag_s, lm_s, effective_xml[:2_000_000], now),
            )

        await self._db.write(_work)

    async def news_status(self) -> dict[str, Any]:
        def _query(conn: sqlite3.Connection) -> dict[str, Any]:
            subs = int(conn.execute("SELECT COUNT(*) AS n FROM news_subscribers").fetchone()["n"])
            seen = int(conn.execute("SELECT COUNT(*) AS n FROM news_seen_guids").fetchone()["n"])
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'news_initialized'"
            ).fetchone()
            inited = bool((row and str(row["value"]) == "1") or seen > 0)
            return {
                "subscribers": subs,
                "seen": seen,
                "initialized": inited,
            }

        return await self._db.read(_query)


__all__ = ["CatalogRepo"]
