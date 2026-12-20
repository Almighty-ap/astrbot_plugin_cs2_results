"""Group subscriptions, mute windows, personal targets, and cached UMO origin lookups.

Key v2.0 fixes:
- Strict ``HH:MM`` validation via ``core.security.validate_hhmm`` (rejects ``25:99`` etc.).
- Fixed 24-hour boundary deferral bug in ``compute_mute_end_ts`` using exact half-open
  ``[start, end)`` timestamp comparison instead of inclusive minute strings + ``second=5``.
- All group preference mutators return ``bool`` (``updated``) so commands never falsely
  confirm changes for unsubscribed groups.
- ``sync_config_subscriptions`` executes atomically in a single ``BEGIN IMMEDIATE`` tx.
- In-memory origin cache skips SQLite writes when UMO is unchanged, eliminating the
  per-message SQLite write storm.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import Literal

from core.domain.models import CN_TZ, GroupMode, GroupSubscription, PersonalTarget, TargetKind
from core.security import validate_hhmm

from .db import Database

_VALID_MODES: frozenset[str] = frozenset({"full", "concise", "home"})
_VALID_TARGET_KINDS: frozenset[str] = frozenset({"team", "player"})

_CONFIG_SYNC_MARKER = "config_subscription_sync_v1"
_CONFIG_NEWS_PENDING_KEY = "config_news_pending_groups_v1"


def normalize_group_ids(groups: Iterable[int]) -> list[int]:
    result: set[int] = set()
    for group_id in groups:
        if isinstance(group_id, bool):
            raise ValueError(f"无效群号: {group_id!r}")
        try:
            value = int(group_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"无效群号: {group_id!r}") from exc
        if value <= 0:
            raise ValueError(f"无效群号: {group_id!r}")
        result.add(value)
    return sorted(result)


def _parse_int_list_meta(raw: str | None) -> list[int]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return []
        return normalize_group_ids(parsed)
    except Exception:  # noqa: BLE001
        return []


def _parse_mentions(raw: object) -> tuple[int, ...]:
    if not raw:
        return ()
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError):
        return ()
    out: list[int] = []
    seen: set[int] = set()
    for v in data if isinstance(data, list) else ():
        try:
            q = int(v)
        except (TypeError, ValueError):
            continue
        if q > 0 and q not in seen:
            seen.add(q)
            out.append(q)
    return tuple(out)


def _mentions_blob(qq_ids: Iterable[int] | None) -> str | None:
    if not qq_ids:
        return None
    out: list[int] = []
    seen: set[int] = set()
    for v in qq_ids:
        try:
            q = int(v)
        except (TypeError, ValueError):
            continue
        if q > 0 and q not in seen:
            seen.add(q)
            out.append(q)
    return json.dumps(out) if out else None


def compute_mute_end_ts(
    start_str: str,
    end_str: str,
    now_ts: float | None = None,
) -> float | None:
    """Return epoch seconds when the current quiet-hours mute window ends, or ``None``.

    Uses strict half-open interval ``[start, end)`` in ``CN_TZ`` so timestamps at or after
    ``end`` (e.g. ``08:00:00`` or ``08:00:10`` for ``23:00-08:00``) are NOT treated as
    muted and NEVER wrap forward by 24 hours.
    """
    start_parsed = validate_hhmm(start_str)
    end_parsed = validate_hhmm(end_str)
    if start_parsed is None or end_parsed is None:
        return None
    sh, sm = start_parsed
    eh, em = end_parsed
    if (sh, sm) == (eh, em):
        return None

    ts = time.time() if now_ts is None else float(now_ts)
    dt = datetime.fromtimestamp(ts, CN_TZ)
    start_today = dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_today = dt.replace(hour=eh, minute=em, second=0, microsecond=0)

    if (sh, sm) < (eh, em):
        # Same-day window, e.g. 01:00 ~ 07:00
        if start_today <= dt < end_today:
            return end_today.timestamp()
        return None

    # Overnight window, e.g. 23:00 ~ 08:00
    if dt >= start_today:
        return (end_today + timedelta(days=1)).timestamp()
    if dt < end_today:
        return end_today.timestamp()
    return None


def _sub_from_row(row: sqlite3.Row) -> GroupSubscription:
    raw_mode = str(row["mode"] or "full")
    mode: GroupMode = raw_mode if raw_mode in _VALID_MODES else "full"  # type: ignore[assignment]
    return GroupSubscription(
        group_id=int(row["group_id"]),
        mode=mode,
        mute_enabled=bool(row["mute_enabled"]),
        mute_start=str(row["mute_start"] or "23:00"),
        mute_end=str(row["mute_end"] or "08:00"),
        morning_report=bool(row["morning_report"]),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _target_from_row(row: sqlite3.Row) -> PersonalTarget:
    raw_kind = str(row["kind"])
    kind: TargetKind = "player" if raw_kind == "player" else "team"
    return PersonalTarget(
        group_id=int(row["group_id"]),
        qq_user_id=int(row["qq_user_id"]),
        kind=kind,
        target_key=str(row["target_key"]),
        display=str(row["display"]),
        created_at=float(row["created_at"]),
    )


def _strip_user_from_pending_mentions(
    conn: sqlite3.Connection,
    group_id: int,
    qq_user_id: int,
    now: float,
) -> int:
    """Remove ``qq_user_id`` from mentions of pending/retry deliveries in ``outbox_deliveries``."""
    uid = int(qq_user_id)
    rows = conn.execute(
        """
        SELECT batch_key, target_umo, mentions
        FROM outbox_deliveries
        WHERE group_id = ? AND status IN ('pending', 'retry') AND mentions IS NOT NULL
        """,
        (group_id,),
    ).fetchall()
    updated = 0
    for row in rows:
        old_mentions = _parse_mentions(row["mentions"])
        if uid not in old_mentions:
            continue
        new_blob = _mentions_blob([q for q in old_mentions if q != uid])
        conn.execute(
            """
            UPDATE outbox_deliveries
            SET mentions = ?, updated_at = ?
            WHERE batch_key = ? AND target_umo = ?
            """,
            (new_blob, now, row["batch_key"], row["target_umo"]),
        )
        updated += 1
    return updated


def _cancel_group_outbox_in_tx(
    conn: sqlite3.Connection,
    group_id: int,
    now: float,
    *,
    include_news: bool = False,
    reason: str = "subscription removed",
) -> int:
    kind_clause = "" if include_news else "AND kind != 'news'"
    affected = conn.execute(
        f"""
        SELECT DISTINCT batch_key FROM outbox_deliveries
        WHERE group_id = ? AND status IN ('pending', 'retry') {kind_clause}
        """,
        (group_id,),
    ).fetchall()
    cur = conn.execute(
        f"""
        UPDATE outbox_deliveries
        SET status = 'cancelled', last_error = ?, next_retry_at = NULL,
            updated_at = ?, cancelled_at = ?, claim_owner = NULL, claim_until = NULL
        WHERE group_id = ? AND status IN ('pending', 'retry') {kind_clause}
        """,
        (reason[:1000], now, now, group_id),
    )
    if affected:
        conn.executemany(
            "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
            ((now, row["batch_key"]) for row in affected),
        )
    return int(cur.rowcount)


class SubscriptionRepo:
    """Async repository for group subscriptions, personal targets, and UMO origin cache."""

    def __init__(
        self,
        db: Database,
        *,
        on_unmute_wake: Callable[[int], Awaitable[int]] | None = None,
    ) -> None:
        self._db = db
        self._on_unmute_wake = on_unmute_wake
        self._origin_lock = threading.Lock()
        self._group_origins: dict[int, str] = {}
        self._user_origins: dict[int, str] = {}
        self._pending_news_groups: set[int] | None = None

    # ———————————————————— Group Subscriptions ————————————————————

    async def get_subscriptions(self) -> set[int]:
        def _query(conn: sqlite3.Connection) -> set[int]:
            rows = conn.execute("SELECT group_id FROM subscriptions").fetchall()
            return {int(row["group_id"]) for row in rows}

        return await self._db.read(_query)

    async def subscription_count(self) -> int:
        def _query(conn: sqlite3.Connection) -> int:
            row = conn.execute("SELECT COUNT(*) AS n FROM subscriptions").fetchone()
            return int(row["n"]) if row else 0

        return await self._db.read(_query)

    async def subscribe(self, group_id: int) -> bool:
        gid = normalize_group_ids([group_id])[0]
        now = time.time()

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO subscriptions(group_id, created_at, updated_at)
                VALUES (?, ?, ?)
                """,
                (gid, now, now),
            )
            return cur.rowcount == 1

        return await self._db.write(_work)

    async def unsubscribe(self, group_id: int) -> bool:
        gid = normalize_group_ids([group_id])[0]
        now = time.time()

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute("DELETE FROM subscriptions WHERE group_id = ?", (gid,))
            _cancel_group_outbox_in_tx(
                conn,
                gid,
                now,
                include_news=False,
                reason="subscription removed",
            )
            conn.execute("DELETE FROM subscription_targets WHERE group_id = ?", (gid,))
            return cur.rowcount == 1

        return await self._db.write(_work)

    async def seed_subscriptions(self, groups: Iterable[int]) -> int:
        group_ids = normalize_group_ids(groups)
        if not group_ids:
            return 0
        now = time.time()

        def _work(conn: sqlite3.Connection) -> int:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO subscriptions(group_id, created_at, updated_at)
                VALUES (?, ?, ?)
                """,
                ((gid, now, now) for gid in group_ids),
            )
            return conn.total_changes - before

        return await self._db.write(_work)

    async def seed_subscriptions_once(
        self,
        groups: Iterable[int],
        *,
        marker: str = "config_subscription_seed_v1",
    ) -> int:
        marker_s = str(marker).strip()
        if not marker_s:
            raise ValueError("marker 不能为空")
        group_ids = normalize_group_ids(groups)
        now = time.time()

        def _work(conn: sqlite3.Connection) -> int:
            if conn.execute("SELECT 1 FROM metadata WHERE key = ?", (marker_s,)).fetchone():
                return 0
            before = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO subscriptions(group_id, created_at, updated_at)
                VALUES (?, ?, ?)
                """,
                ((gid, now, now) for gid in group_ids),
            )
            added = conn.total_changes - before
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                (marker_s, str(now)),
            )
            return added

        return await self._db.write(_work)

    async def sync_config_subscriptions(
        self,
        groups: Iterable[int],
        *,
        origin_resolver: Callable[[int], str | None] | None = None,
        marker: str = _CONFIG_SYNC_MARKER,
    ) -> tuple[int, int]:
        """Atomically diff-sync configured groups across subscriptions, news, and outbox."""
        marker_s = str(marker).strip()
        if not marker_s:
            raise ValueError("marker 不能为空")
        curr_list = normalize_group_ids(groups)
        curr_set = set(curr_list)
        now = time.time()

        def _work(conn: sqlite3.Connection) -> tuple[int, int, set[int]]:
            prev_row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (marker_s,)
            ).fetchone()
            pend_row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (_CONFIG_NEWS_PENDING_KEY,)
            ).fetchone()

            prev_set = set(_parse_int_list_meta(str(prev_row["value"]) if prev_row else None))
            pending_set = set(_parse_int_list_meta(str(pend_row["value"]) if pend_row else None))

            to_add = sorted(curr_set - prev_set)
            to_remove = sorted(prev_set - curr_set)

            added_count = 0
            if to_add:
                before = conn.total_changes
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO subscriptions(group_id, created_at, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    ((gid, now, now) for gid in to_add),
                )
                added_count = conn.total_changes - before

            removed_count = 0
            for gid in to_remove:
                cur = conn.execute("DELETE FROM subscriptions WHERE group_id = ?", (gid,))
                if cur.rowcount == 1:
                    removed_count += 1
                _cancel_group_outbox_in_tx(
                    conn,
                    gid,
                    now,
                    include_news=True,
                    reason="subscription removed by config sync",
                )
                conn.execute("DELETE FROM subscription_targets WHERE group_id = ?", (gid,))
                conn.execute("DELETE FROM news_subscribers WHERE group_id = ?", (gid,))
                pending_set.discard(gid)

            for gid in to_add:
                pending_set.add(gid)

            active_subs = {
                int(r["group_id"])
                for r in conn.execute("SELECT group_id FROM subscriptions").fetchall()
            }
            still_pending: set[int] = set()
            for gid in sorted(pending_set):
                if gid not in active_subs:
                    continue
                umo: str | None = None
                if origin_resolver is not None:
                    umo = origin_resolver(gid)
                if not umo:
                    origin_row = conn.execute(
                        "SELECT value FROM metadata WHERE key = ?",
                        (f"origin:group:{gid}",),
                    ).fetchone()
                    if origin_row and origin_row["value"]:
                        umo = str(origin_row["value"]).strip()
                if umo:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO news_subscribers(
                            unified_msg_origin, group_id, created_at
                        ) VALUES (?, ?, ?)
                        """,
                        (umo, gid, now),
                    )
                else:
                    still_pending.add(gid)

            conn.execute(
                """
                INSERT INTO metadata(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (marker_s, json.dumps(curr_list)),
            )
            conn.execute(
                """
                INSERT INTO metadata(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (_CONFIG_NEWS_PENDING_KEY, json.dumps(sorted(still_pending))),
            )
            return added_count, removed_count, still_pending

        added, removed, still_pending = await self._db.write(_work)
        with self._origin_lock:
            self._pending_news_groups = still_pending
        return added, removed

    async def resolve_pending_news_groups(
        self,
        origin_resolver: Callable[[int], str | None] | None = None,
    ) -> int:
        """Promote pending config-synced groups to ``news_subscribers`` once UMO is known."""
        now = time.time()

        def _work(conn: sqlite3.Connection) -> tuple[int, set[int]]:
            pend_row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (_CONFIG_NEWS_PENDING_KEY,)
            ).fetchone()
            pending = _parse_int_list_meta(str(pend_row["value"]) if pend_row else None)
            if not pending:
                return 0, set()
            active_subs = {
                int(r["group_id"])
                for r in conn.execute("SELECT group_id FROM subscriptions").fetchall()
            }
            still_pending: set[int] = set()
            resolved = 0
            for gid in pending:
                if gid not in active_subs:
                    continue
                umo = origin_resolver(gid) if origin_resolver is not None else None
                if not umo:
                    origin_row = conn.execute(
                        "SELECT value FROM metadata WHERE key = ?",
                        (f"origin:group:{gid}",),
                    ).fetchone()
                    if origin_row and origin_row["value"]:
                        umo = str(origin_row["value"]).strip()
                if umo:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO news_subscribers(
                            unified_msg_origin, group_id, created_at
                        ) VALUES (?, ?, ?)
                        """,
                        (umo, gid, now),
                    )
                    if cur.rowcount == 1:
                        resolved += 1
                else:
                    still_pending.add(gid)
            conn.execute(
                """
                INSERT INTO metadata(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (_CONFIG_NEWS_PENDING_KEY, json.dumps(sorted(still_pending))),
            )
            return resolved, still_pending

        resolved, still_pending = await self._db.write(_work)
        with self._origin_lock:
            self._pending_news_groups = still_pending
        return resolved

    # ———————————————————— Group Preferences & Mute ————————————————————

    async def get_group_subscription(self, group_id: int) -> GroupSubscription | None:
        gid = normalize_group_ids([group_id])[0]

        def _query(conn: sqlite3.Connection) -> GroupSubscription | None:
            row = conn.execute(
                """
                SELECT group_id, mode, mute_enabled, mute_start, mute_end,
                       morning_report, created_at, updated_at
                FROM subscriptions WHERE group_id = ?
                """,
                (gid,),
            ).fetchone()
            return _sub_from_row(row) if row else None

        return await self._db.read(_query)

    async def list_group_subscriptions(self) -> list[GroupSubscription]:
        def _query(conn: sqlite3.Connection) -> list[GroupSubscription]:
            rows = conn.execute(
                """
                SELECT group_id, mode, mute_enabled, mute_start, mute_end,
                       morning_report, created_at, updated_at
                FROM subscriptions ORDER BY group_id ASC
                """
            ).fetchall()
            return [_sub_from_row(r) for r in rows]

        return await self._db.read(_query)

    async def set_group_subscription_mode(self, group_id: int, mode: GroupMode) -> bool:
        gid = normalize_group_ids([group_id])[0]
        mode_s = str(mode).strip().lower()
        if mode_s not in _VALID_MODES:
            raise ValueError(f"无效的订阅模式: {mode!r}")
        now = time.time()

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "UPDATE subscriptions SET mode = ?, updated_at = ? WHERE group_id = ?",
                (mode_s, now, gid),
            )
            return cur.rowcount > 0

        return await self._db.write(_work)

    async def set_group_mute(
        self,
        group_id: int,
        enabled: bool,
        start: str | None = None,
        end: str | None = None,
    ) -> bool:
        """Configure quiet-hours mute for a subscribed group.

        Validates ``start`` / ``end`` via ``core.security.validate_hhmm`` before touching SQLite.
        Returns ``True`` only when the group is actually subscribed and updated.
        When disabling mute (``enabled=False``), immediately wakes any mute-deferred outbox rows.
        """
        gid = normalize_group_ids([group_id])[0]
        norm_start: str | None = None
        norm_end: str | None = None
        if start is not None:
            parsed_s = validate_hhmm(start)
            if parsed_s is None:
                raise ValueError(f"无效的静音开始时间: {start!r}，必须为 HH:MM (00:00~23:59)")
            norm_start = f"{parsed_s[0]:02d}:{parsed_s[1]:02d}"
        if end is not None:
            parsed_e = validate_hhmm(end)
            if parsed_e is None:
                raise ValueError(f"无效的静音结束时间: {end!r}，必须为 HH:MM (00:00~23:59)")
            norm_end = f"{parsed_e[0]:02d}:{parsed_e[1]:02d}"
        if (norm_start is None) != (norm_end is None):
            raise ValueError("静音开始时间与结束时间必须同时提供或同时省略")

        now = time.time()
        flag = 1 if enabled else 0

        def _work(conn: sqlite3.Connection) -> bool:
            if norm_start is not None and norm_end is not None:
                cur = conn.execute(
                    """
                    UPDATE subscriptions
                    SET mute_enabled = ?, mute_start = ?, mute_end = ?, updated_at = ?
                    WHERE group_id = ?
                    """,
                    (flag, norm_start, norm_end, now, gid),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE subscriptions
                    SET mute_enabled = ?, updated_at = ?
                    WHERE group_id = ?
                    """,
                    (flag, now, gid),
                )
            return cur.rowcount > 0

        updated = await self._db.write(_work)
        if updated and not enabled and self._on_unmute_wake is not None:
            await self._on_unmute_wake(gid)
        return updated

    async def set_group_morning_report(self, group_id: int, enabled: bool) -> bool:
        gid = normalize_group_ids([group_id])[0]
        now = time.time()

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "UPDATE subscriptions SET morning_report = ?, updated_at = ? WHERE group_id = ?",
                (1 if enabled else 0, now, gid),
            )
            return cur.rowcount > 0

        return await self._db.write(_work)

    async def group_mute_end_ts(
        self,
        group_id: int,
        *,
        now_ts: float | None = None,
    ) -> float | None:
        sub = await self.get_group_subscription(group_id)
        if not sub or not sub.mute_enabled:
            return None
        return compute_mute_end_ts(sub.mute_start, sub.mute_end, now_ts=now_ts)

    async def is_group_muted_now(
        self,
        group_id: int,
        *,
        now_ts: float | None = None,
    ) -> bool:
        return (await self.group_mute_end_ts(group_id, now_ts=now_ts)) is not None

    async def get_morning_report_groups(self) -> list[int]:
        def _query(conn: sqlite3.Connection) -> list[int]:
            rows = conn.execute(
                "SELECT group_id FROM subscriptions WHERE morning_report = 1 ORDER BY group_id"
            ).fetchall()
            return [int(r["group_id"]) for r in rows]

        return await self._db.read(_query)

    # ———————————————————— Personal Team / Player Targets ————————————————————

    async def add_target(
        self,
        group_id: int,
        qq_user_id: int,
        kind: TargetKind,
        target_key: str,
        display: str,
        *,
        max_per_user: int = 20,
    ) -> Literal["added", "exists", "full"]:
        kind_s = str(kind).strip().lower()
        if kind_s not in _VALID_TARGET_KINDS:
            raise ValueError(f"非法订阅类型: {kind!r}")
        gid = normalize_group_ids([group_id])[0]
        uid = int(qq_user_id)
        tkey = str(target_key).strip()
        disp = str(display).strip()
        if not tkey or not disp:
            raise ValueError("target_key / display 不能为空")
        now = time.time()

        def _work(conn: sqlite3.Connection) -> Literal["added", "exists", "full"]:
            exists = conn.execute(
                """
                SELECT 1 FROM subscription_targets
                WHERE group_id = ? AND qq_user_id = ? AND kind = ? AND target_key = ?
                """,
                (gid, uid, kind_s, tkey),
            ).fetchone()
            if exists:
                return "exists"
            n_row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM subscription_targets
                WHERE group_id = ? AND qq_user_id = ?
                """,
                (gid, uid),
            ).fetchone()
            if int(n_row["n"]) >= max_per_user:
                return "full"
            conn.execute(
                """
                INSERT INTO subscription_targets(
                    group_id, qq_user_id, kind, target_key, display, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (gid, uid, kind_s, tkey, disp, now),
            )
            return "added"

        return await self._db.write(_work)

    async def remove_target(
        self,
        group_id: int,
        qq_user_id: int,
        kind: TargetKind,
        target_key: str,
    ) -> bool:
        gid = normalize_group_ids([group_id])[0]
        uid = int(qq_user_id)
        tkey = str(target_key).strip()
        now = time.time()

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                """
                DELETE FROM subscription_targets
                WHERE group_id = ? AND qq_user_id = ? AND kind = ? AND target_key = ?
                """,
                (gid, uid, str(kind).strip(), tkey),
            )
            removed = cur.rowcount > 0
            if removed:
                _strip_user_from_pending_mentions(conn, gid, uid, now)
            return removed

        return await self._db.write(_work)

    async def clear_user_targets(
        self,
        group_id: int,
        qq_user_id: int,
        kind: TargetKind | None = None,
    ) -> list[PersonalTarget]:
        gid = normalize_group_ids([group_id])[0]
        uid = int(qq_user_id)
        now = time.time()

        def _work(conn: sqlite3.Connection) -> list[PersonalTarget]:
            if kind in ("team", "player"):
                rows = conn.execute(
                    """
                    SELECT * FROM subscription_targets
                    WHERE group_id = ? AND qq_user_id = ? AND kind = ?
                    ORDER BY kind, display
                    """,
                    (gid, uid, kind),
                ).fetchall()
                if rows:
                    conn.execute(
                        """
                        DELETE FROM subscription_targets
                        WHERE group_id = ? AND qq_user_id = ? AND kind = ?
                        """,
                        (gid, uid, kind),
                    )
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM subscription_targets
                    WHERE group_id = ? AND qq_user_id = ?
                    ORDER BY kind, display
                    """,
                    (gid, uid),
                ).fetchall()
                if rows:
                    conn.execute(
                        "DELETE FROM subscription_targets WHERE group_id = ? AND qq_user_id = ?",
                        (gid, uid),
                    )
            _strip_user_from_pending_mentions(conn, gid, uid, now)
            return [_target_from_row(r) for r in rows]

        return await self._db.write(_work)

    async def list_targets(
        self,
        group_id: int,
        qq_user_id: int | None = None,
    ) -> list[PersonalTarget]:
        gid = normalize_group_ids([group_id])[0]

        def _query(conn: sqlite3.Connection) -> list[PersonalTarget]:
            if qq_user_id is None:
                rows = conn.execute(
                    """
                    SELECT * FROM subscription_targets
                    WHERE group_id = ?
                    ORDER BY qq_user_id, kind, display
                    """,
                    (gid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM subscription_targets
                    WHERE group_id = ? AND qq_user_id = ?
                    ORDER BY kind, display
                    """,
                    (gid, int(qq_user_id)),
                ).fetchall()
            return [_target_from_row(r) for r in rows]

        return await self._db.read(_query)

    async def all_targets(self) -> list[PersonalTarget]:
        def _query(conn: sqlite3.Connection) -> list[PersonalTarget]:
            rows = conn.execute("SELECT * FROM subscription_targets").fetchall()
            return [_target_from_row(r) for r in rows]

        return await self._db.read(_query)

    async def distinct_target_keys(self) -> tuple[set[str], set[str]]:
        def _query(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
            rows = conn.execute(
                "SELECT DISTINCT kind, target_key FROM subscription_targets"
            ).fetchall()
            teams = {str(r["target_key"]) for r in rows if r["kind"] == "team"}
            players = {str(r["target_key"]) for r in rows if r["kind"] == "player"}
            return teams, players

        return await self._db.read(_query)

    async def recipients_for(
        self,
        candidate_groups: Iterable[int],
        team_keys: Iterable[str],
        player_ids: Iterable[str],
    ) -> dict[int, set[int]]:
        groups = normalize_group_ids(candidate_groups)
        tkeys = sorted({str(k).strip() for k in team_keys if str(k or "").strip()})
        pids = sorted({str(k).strip() for k in player_ids if str(k or "").strip()})
        if not groups or (not tkeys and not pids):
            return {}

        def _query(conn: sqlite3.Connection) -> dict[int, set[int]]:
            gph = ",".join("?" * len(groups))
            conds: list[str] = []
            params: list[object] = list(groups)
            if tkeys:
                conds.append(f"(kind = 'team' AND target_key IN ({','.join('?' * len(tkeys))}))")
                params.extend(tkeys)
            if pids:
                conds.append(f"(kind = 'player' AND target_key IN ({','.join('?' * len(pids))}))")
                params.extend(pids)
            sql = (
                f"SELECT group_id, qq_user_id FROM subscription_targets "
                f"WHERE group_id IN ({gph}) AND ({' OR '.join(conds)})"
            )
            out: dict[int, set[int]] = {}
            for row in conn.execute(sql, params).fetchall():
                out.setdefault(int(row["group_id"]), set()).add(int(row["qq_user_id"]))
            return out

        return await self._db.read(_query)

    async def prune_user_targets(self, group_id: int, qq_user_id: int) -> int:
        gid = normalize_group_ids([group_id])[0]
        uid = int(qq_user_id)
        now = time.time()

        def _work(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "DELETE FROM subscription_targets WHERE group_id = ? AND qq_user_id = ?",
                (gid, uid),
            )
            _strip_user_from_pending_mentions(conn, gid, uid, now)
            return int(cur.rowcount)

        return await self._db.write(_work)

    # ———————————————————— Cached Origin Lookups ————————————————————

    async def preload_origins(self) -> None:
        """Warm the in-memory group/user origin cache and pending-news set from SQLite."""

        def _query(conn: sqlite3.Connection) -> tuple[dict[int, str], dict[int, str], set[int]]:
            group_map: dict[int, str] = {}
            user_map: dict[int, str] = {}
            rows = conn.execute(
                """
                SELECT key, value FROM metadata
                WHERE key LIKE 'origin:group:%' OR key LIKE 'origin:user:%'
                   OR key = ?
                """,
                (_CONFIG_NEWS_PENDING_KEY,),
            ).fetchall()
            pending: set[int] = set()
            for r in rows:
                k = str(r["key"])
                v = str(r["value"] or "").strip()
                if k == _CONFIG_NEWS_PENDING_KEY:
                    pending = set(_parse_int_list_meta(v))
                elif k.startswith("origin:group:") and v:
                    try:
                        group_map[int(k.split(":", 2)[2])] = v
                    except ValueError:
                        pass
                elif k.startswith("origin:user:") and v:
                    try:
                        user_map[int(k.split(":", 2)[2])] = v
                    except ValueError:
                        pass
            return group_map, user_map, pending

        group_map, user_map, pending = await self._db.read(_query)
        with self._origin_lock:
            self._group_origins.update(group_map)
            self._user_origins.update(user_map)
            self._pending_news_groups = pending

    def get_group_origin_cached(self, group_id: int) -> str | None:
        """Fast lock-protected in-memory lookup (never touches SQLite)."""
        with self._origin_lock:
            return self._group_origins.get(int(group_id))

    async def get_group_origin(self, group_id: int) -> str | None:
        gid = int(group_id)
        if gid <= 0:
            return None
        with self._origin_lock:
            cached = self._group_origins.get(gid)
        if cached is not None:
            return cached

        def _query(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (f"origin:group:{gid}",),
            ).fetchone()
            return str(row["value"]).strip() if row and row["value"] else None

        val = await self._db.read(_query)
        if val:
            with self._origin_lock:
                self._group_origins[gid] = val
        return val

    async def set_group_origin(self, group_id: int, unified_msg_origin: str) -> bool:
        """Persist group UMO only when changed (or needed to resolve pending news sync).

        Returns ``True`` if a SQLite write occurred, ``False`` on fast in-memory no-op.
        """
        gid = int(group_id)
        umo = str(unified_msg_origin or "").strip()
        if gid <= 0 or not umo:
            return False

        with self._origin_lock:
            unchanged = self._group_origins.get(gid) == umo
            pending_loaded = self._pending_news_groups is not None
            needs_pending = (not pending_loaded) or (gid in (self._pending_news_groups or set()))
        if unchanged and not needs_pending:
            return False

        now = time.time()

        def _work(conn: sqlite3.Connection) -> tuple[bool, set[int]]:
            key = f"origin:group:{gid}"
            cur_row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
            db_same = bool(cur_row and str(cur_row["value"]).strip() == umo)
            written = False
            if not db_same:
                conn.execute(
                    """
                    INSERT INTO metadata(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, umo),
                )
                written = True

            pend_row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (_CONFIG_NEWS_PENDING_KEY,)
            ).fetchone()
            pending = set(_parse_int_list_meta(str(pend_row["value"]) if pend_row else None))
            if gid in pending:
                is_sub = conn.execute(
                    "SELECT 1 FROM subscriptions WHERE group_id = ?", (gid,)
                ).fetchone()
                if is_sub:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO news_subscribers(
                            unified_msg_origin, group_id, created_at
                        ) VALUES (?, ?, ?)
                        """,
                        (umo, gid, now),
                    )
                pending.discard(gid)
                conn.execute(
                    """
                    INSERT INTO metadata(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (_CONFIG_NEWS_PENDING_KEY, json.dumps(sorted(pending))),
                )
                written = True
            return written, pending

        written, pending = await self._db.write(_work)
        with self._origin_lock:
            self._group_origins[gid] = umo
            self._pending_news_groups = pending
        return written

    async def get_user_origin(self, user_id: int) -> str | None:
        uid = int(user_id)
        if uid <= 0:
            return None
        with self._origin_lock:
            cached = self._user_origins.get(uid)
        if cached is not None:
            return cached

        def _query(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (f"origin:user:{uid}",),
            ).fetchone()
            return str(row["value"]).strip() if row and row["value"] else None

        val = await self._db.read(_query)
        if val:
            with self._origin_lock:
                self._user_origins[uid] = val
        return val

    async def set_user_origin(self, user_id: int, unified_msg_origin: str) -> bool:
        """Persist admin private UMO only when changed; returns ``True`` if written."""
        uid = int(user_id)
        umo = str(unified_msg_origin or "").strip()
        if uid <= 0 or not umo:
            return False
        with self._origin_lock:
            if self._user_origins.get(uid) == umo:
                return False

        def _work(conn: sqlite3.Connection) -> bool:
            key = f"origin:user:{uid}"
            cur_row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
            if cur_row and str(cur_row["value"]).strip() == umo:
                return False
            conn.execute(
                """
                INSERT INTO metadata(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, umo),
            )
            return True

        written = await self._db.write(_work)
        with self._origin_lock:
            self._user_origins[uid] = umo
        return written


__all__ = [
    "SubscriptionRepo",
    "compute_mute_end_ts",
    "normalize_group_ids",
]
