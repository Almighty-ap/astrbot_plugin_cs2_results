"""Unified generic Outbox repository for all 6 push kinds.

Replaces v1's duplicated match/news outbox code (~700 lines) with a single transactional
repository supporting ``map``, ``start``, ``morning``, ``finale``, ``major_stage``, and ``news``.

Key v2.0 improvements:
- Exposes ``wakeup_event: asyncio.Event`` set on every enqueue, payload attach, replay,
  unmute, and lease release so ``DeliveryWorker`` sleeps idle with zero 2s SQLite polling.
- ``prepare_and_commit_batch()`` writes and fsyncs the payload BEFORE inserting delivery
  rows in a single transaction (never leaking orphan ``pending`` rows with NULL payload).
- ``prepare_batch()`` allows adding newly subscribed groups to existing batches by default
  (fixing silent drops on Major Stage 3 / retry fan-out).
- ``claim_due()`` performs a fast read-only check first (zero write lock when idle) and
  claims + fetches rows in a single batched query (zero N+1 SELECTs).
- ``wake_muted_group()`` resets ``next_retry_at = now`` in SQLite for mute-deferred rows
  and signals ``wakeup_event`` immediately on unmute.
- Distinct ``'expired'`` status for mute-expired rows so ``replay_dead()`` skips them,
  replays across all 6 kinds, and filters strictly to currently active subscribers.
- ``prune()`` deletes old terminal batches AND sweeps orphan ``.bin`` files in ``outbox/``
  safely on the serialized single-writer thread.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from core.domain.errors import StorageError
from core.domain.models import OutboxBatch, OutboxDelivery, OutboxKind, PayloadKind

from .db import Database, group_id_from_umo
from .subscriptions import normalize_group_ids

logger = logging.getLogger("cs2_results.storage.outbox")

VALID_OUTBOX_KINDS: frozenset[str] = frozenset(
    {"map", "start", "morning", "finale", "major_stage", "news"}
)
VALID_PAYLOAD_KINDS: frozenset[str] = frozenset({"image", "text"})
OutboxStatus = Literal["pending", "sent", "retry", "dead", "cancelled", "expired"]

_MUTE_DEFER_SQL_PREDICATE = """
(
    LOWER(COALESCE(last_error, '')) LIKE '%mute%'
    OR LOWER(COALESCE(last_error, '')) LIKE '%quiet%'
    OR LOWER(COALESCE(last_error, '')) LIKE '%shutup%'
    OR LOWER(COALESCE(last_error, '')) LIKE '%shut up%'
    OR COALESCE(last_error, '') LIKE '%禁言%'
    OR COALESCE(last_error, '') LIKE '%静音%'
    OR COALESCE(last_error, '') LIKE '%免打扰%'
)
"""


@dataclass(frozen=True, slots=True)
class OutboxTarget:
    """Normalized recipient descriptor for enqueueing into the unified outbox."""

    target_umo: str
    group_id: int = 0
    mentions: tuple[int, ...] = ()
    next_retry_at: float | None = None
    defer_reason: str | None = None


def group_target_umo(group_id: int) -> str:
    gid = normalize_group_ids([group_id])[0]
    return f"group:{gid}"


def make_batch_key(kind: OutboxKind, entity_id: str, sub_key: str = "") -> str:
    kind_s = _validate_kind(kind)
    ent = str(entity_id or "").strip()
    if not ent:
        raise ValueError("entity_id 不能为空")
    sub = str(sub_key or "").strip()
    return f"{kind_s}:{ent}:{sub}" if sub else f"{kind_s}:{ent}"


def _validate_kind(kind: str) -> OutboxKind:
    k = str(kind or "").strip().lower()
    if k not in VALID_OUTBOX_KINDS:
        raise ValueError(f"无效的 outbox kind: {kind!r}")
    return k  # type: ignore[return-value]


def _validate_payload_kind(kind: str) -> PayloadKind:
    k = str(kind or "").strip().lower()
    if k not in VALID_PAYLOAD_KINDS:
        raise ValueError(f"无效的 payload_kind: {kind!r}")
    return k  # type: ignore[return-value]


def _validate_batch_key(batch_key: str) -> str:
    bk = str(batch_key or "").strip()
    if not bk:
        raise ValueError("batch_key 不能为空")
    return bk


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


def _batch_from_row(row: sqlite3.Row) -> OutboxBatch:
    raw_kind = str(row["kind"])
    kind: OutboxKind = raw_kind if raw_kind in VALID_OUTBOX_KINDS else "map"  # type: ignore[assignment]
    raw_pk = str(row["payload_kind"] or "image")
    pk: PayloadKind = "text" if raw_pk == "text" else "image"
    return OutboxBatch(
        batch_key=str(row["batch_key"]),
        kind=kind,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        payload_path=row["payload_path"],
        payload_sha256=row["payload_sha256"],
        payload_size=int(row["payload_size"]) if row["payload_size"] is not None else None,
        payload_updated_at=(
            float(row["payload_updated_at"]) if row["payload_updated_at"] is not None else None
        ),
        payload_kind=pk,
        caption=row["caption"],
        entity_id=str(row["entity_id"] or ""),
        sub_key=str(row["sub_key"] or ""),
    )


def _delivery_from_row(row: sqlite3.Row) -> OutboxDelivery:
    raw_kind = str(row["kind"])
    kind: OutboxKind = raw_kind if raw_kind in VALID_OUTBOX_KINDS else "map"  # type: ignore[assignment]
    return OutboxDelivery(
        batch_key=str(row["batch_key"]),
        kind=kind,
        target_umo=str(row["target_umo"]),
        group_id=int(row["group_id"]),
        status=row["status"],
        attempts=int(row["attempts"]),
        last_error=row["last_error"],
        next_retry_at=float(row["next_retry_at"]) if row["next_retry_at"] is not None else None,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        sent_at=float(row["sent_at"]) if row["sent_at"] is not None else None,
        cancelled_at=float(row["cancelled_at"]) if row["cancelled_at"] is not None else None,
        claim_owner=row["claim_owner"],
        claim_until=float(row["claim_until"]) if row["claim_until"] is not None else None,
        mentions=_parse_mentions(row["mentions"]),
    )


def _atomic_write_payload(path: Path, data: bytes) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise StorageError(f"写入 outbox payload {path} 失败: {exc}") from exc


def _normalize_targets(
    targets: Sequence[OutboxTarget | int | str],
    *,
    mentions: Mapping[int | str, Iterable[int]] | None = None,
    deferred_until: Mapping[int | str, float] | None = None,
    defer_reason: str = "muted: 群处于免打扰时段，结束后投递",
) -> list[OutboxTarget]:
    mention_map = mentions or {}
    defer_map = deferred_until or {}
    seen: set[str] = set()
    out: list[OutboxTarget] = []

    for item in targets:
        if isinstance(item, OutboxTarget):
            umo = str(item.target_umo or "").strip()
            if not umo or umo in seen:
                continue
            gid = int(item.group_id) if item.group_id > 0 else group_id_from_umo(umo)
            m_src = item.mentions or mention_map.get(umo) or (mention_map.get(gid) if gid else None)
            d_ts = item.next_retry_at
            if d_ts is None:
                d_ts = defer_map.get(umo)
                if d_ts is None and gid:
                    d_ts = defer_map.get(gid)
            d_reason = item.defer_reason or (defer_reason if d_ts is not None else None)
        elif isinstance(item, int) and not isinstance(item, bool):
            gid = normalize_group_ids([item])[0]
            umo = f"group:{gid}"
            if umo in seen:
                continue
            m_src = mention_map.get(gid) or mention_map.get(umo)
            d_ts = defer_map.get(gid)
            if d_ts is None:
                d_ts = defer_map.get(umo)
            d_reason = defer_reason if d_ts is not None else None
        elif isinstance(item, str):
            umo = item.strip()
            if not umo or umo in seen:
                continue
            gid = group_id_from_umo(umo)
            m_src = mention_map.get(umo) or (mention_map.get(gid) if gid else None)
            d_ts = defer_map.get(umo)
            if d_ts is None and gid:
                d_ts = defer_map.get(gid)
            d_reason = defer_reason if d_ts is not None else None
        else:
            raise ValueError(f"不支持的 outbox target: {item!r}")

        seen.add(umo)
        norm_mentions = tuple(
            dict.fromkeys(int(q) for q in (m_src or ()) if isinstance(q, int) and q > 0)
        )
        out.append(
            OutboxTarget(
                target_umo=umo,
                group_id=gid,
                mentions=norm_mentions,
                next_retry_at=float(d_ts) if d_ts is not None else None,
                defer_reason=str(d_reason) if d_reason else None,
            )
        )
    return out


class OutboxRepo:
    """Unified async outbox repository shared by match, schedule, digest, finale, and news flows."""

    def __init__(self, db: Database, data_dir: Path | str) -> None:
        self._db = db
        self.data_dir = Path(data_dir)
        self.outbox_dir = self.data_dir / "outbox"
        self.wakeup_event = asyncio.Event()

    def notify_wakeup(self) -> None:
        """Signal ``DeliveryWorker`` that due work is available."""
        self.wakeup_event.set()

    def _safe_outbox_path(self, relative_path: str) -> Path:
        root = self.outbox_dir.resolve()
        candidate = (self.data_dir / relative_path).resolve()
        if not candidate.is_relative_to(root):
            raise StorageError(f"非法 outbox payload 路径: {relative_path!r}")
        return candidate

    def _payload_relative_path(self, batch_key: str, digest: str) -> str:
        batch_hash = hashlib.sha256(batch_key.encode("utf-8")).hexdigest()[:24]
        return f"outbox/{batch_hash}-{digest}.bin"

    # ———————————————————— Batch Creation & Payload Persistence ————————————————————

    async def prepare_and_commit_batch(
        self,
        batch_key: str,
        kind: OutboxKind,
        payload: bytes,
        targets: Sequence[OutboxTarget | int | str],
        *,
        payload_kind: PayloadKind = "image",
        caption: str | None = None,
        entity_id: str = "",
        sub_key: str = "",
        mentions: Mapping[int | str, Iterable[int]] | None = None,
        deferred_until: Mapping[int | str, float] | None = None,
        defer_reason: str = "muted: 群处于免打扰时段，结束后投递",
        allow_add_targets: bool = True,
    ) -> tuple[OutboxBatch, list[OutboxDelivery]]:
        """Persist payload FIRST, then atomically upsert batch + deliverable rows.

        Guarantees zero orphan ``pending`` rows with ``payload_path IS NULL`` and wakes
        ``DeliveryWorker`` immediately when deliverable rows are queued.
        """
        bk = _validate_batch_key(batch_key)
        kind_s = _validate_kind(kind)
        pk = _validate_payload_kind(payload_kind)
        if not isinstance(payload, bytes) or not payload:
            raise ValueError("payload 必须是非空 bytes")
        norm_targets = _normalize_targets(
            targets,
            mentions=mentions,
            deferred_until=deferred_until,
            defer_reason=defer_reason,
        )
        ent = str(entity_id or "").strip()
        sub = str(sub_key or "").strip()
        digest = hashlib.sha256(payload).hexdigest()
        relative = self._payload_relative_path(bk, digest)
        payload_path = self._safe_outbox_path(relative)
        now = time.time()

        def _work() -> tuple[OutboxBatch, list[OutboxDelivery], bool]:
            existed = payload_path.exists()
            _atomic_write_payload(payload_path, payload)
            old_relative: str | None = None

            def _tx(conn: sqlite3.Connection) -> tuple[OutboxBatch, list[OutboxDelivery], bool]:
                nonlocal old_relative
                existing = conn.execute(
                    "SELECT payload_path FROM outbox_batches WHERE batch_key = ?", (bk,)
                ).fetchone()
                is_new_batch = existing is None
                if existing is not None:
                    old_relative = existing["payload_path"]

                conn.execute(
                    """
                    INSERT INTO outbox_batches(
                        batch_key, kind, entity_id, sub_key, created_at, updated_at,
                        payload_path, payload_sha256, payload_size, payload_updated_at,
                        payload_kind, caption
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(batch_key) DO UPDATE SET
                        updated_at = excluded.updated_at,
                        payload_path = excluded.payload_path,
                        payload_sha256 = excluded.payload_sha256,
                        payload_size = excluded.payload_size,
                        payload_updated_at = excluded.payload_updated_at,
                        payload_kind = excluded.payload_kind,
                        caption = COALESCE(excluded.caption, outbox_batches.caption),
                        entity_id = CASE WHEN excluded.entity_id != '' THEN excluded.entity_id ELSE outbox_batches.entity_id END,
                        sub_key = CASE WHEN excluded.sub_key != '' THEN excluded.sub_key ELSE outbox_batches.sub_key END
                    """,
                    (
                        bk,
                        kind_s,
                        ent,
                        sub,
                        now,
                        now,
                        relative,
                        digest,
                        len(payload),
                        now,
                        pk,
                        caption,
                    ),
                )

                inserted_any = False
                if norm_targets and (is_new_batch or allow_add_targets):
                    before = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO outbox_deliveries(
                            batch_key, kind, target_umo, group_id, status, attempts,
                            last_error, next_retry_at, created_at, updated_at, mentions
                        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                        """,
                        (
                            (
                                bk,
                                kind_s,
                                t.target_umo,
                                t.group_id,
                                "retry" if t.next_retry_at is not None else "pending",
                                t.defer_reason if t.next_retry_at is not None else None,
                                t.next_retry_at,
                                now,
                                now,
                                _mentions_blob(t.mentions),
                            )
                            for t in norm_targets
                        ),
                    )
                    inserted_any = (conn.total_changes - before) > 0

                b_row = conn.execute(
                    "SELECT * FROM outbox_batches WHERE batch_key = ?", (bk,)
                ).fetchone()
                d_rows = conn.execute(
                    "SELECT * FROM outbox_deliveries WHERE batch_key = ? ORDER BY target_umo",
                    (bk,),
                ).fetchall()
                has_active = any(r["status"] in ("pending", "retry") for r in d_rows)
                return (
                    _batch_from_row(b_row),
                    [_delivery_from_row(r) for r in d_rows],
                    inserted_any or has_active,
                )

            try:
                batch_obj, deliv_list, should_wake = self._db.write_sync(_tx)
            except Exception:
                if not existed:
                    try:
                        payload_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

            if old_relative and old_relative != relative:
                try:
                    self._safe_outbox_path(str(old_relative)).unlink(missing_ok=True)
                except (OSError, StorageError) as exc:
                    logger.warning("[cs2.storage] 清理旧 outbox payload 失败: %s", exc)
            return batch_obj, deliv_list, should_wake

        batch, deliveries, should_wake = await self._db.run(_work)
        if should_wake:
            self.notify_wakeup()
        return batch, deliveries

    async def prepare_batch(
        self,
        batch_key: str,
        kind: OutboxKind,
        targets: Sequence[OutboxTarget | int | str],
        *,
        payload_kind: PayloadKind = "image",
        caption: str | None = None,
        entity_id: str = "",
        sub_key: str = "",
        mentions: Mapping[int | str, Iterable[int]] | None = None,
        deferred_until: Mapping[int | str, float] | None = None,
        defer_reason: str = "muted: 群处于免打扰时段，结束后投递",
        allow_add_targets: bool = True,
    ) -> list[OutboxDelivery]:
        """Prepare a batch and insert missing targets (allowing newly subscribed groups by default)."""
        bk = _validate_batch_key(batch_key)
        kind_s = _validate_kind(kind)
        pk = _validate_payload_kind(payload_kind)
        norm_targets = _normalize_targets(
            targets,
            mentions=mentions,
            deferred_until=deferred_until,
            defer_reason=defer_reason,
        )
        ent = str(entity_id or "").strip()
        sub = str(sub_key or "").strip()
        now = time.time()

        def _work(conn: sqlite3.Connection) -> tuple[list[OutboxDelivery], bool]:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO outbox_batches(
                    batch_key, kind, entity_id, sub_key, created_at, updated_at,
                    payload_kind, caption
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (bk, kind_s, ent, sub, now, now, pk, caption),
            )
            is_new = cur.rowcount == 1
            added = 0
            if norm_targets and (is_new or allow_add_targets):
                before = conn.total_changes
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO outbox_deliveries(
                        batch_key, kind, target_umo, group_id, status, attempts,
                        last_error, next_retry_at, created_at, updated_at, mentions
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        (
                            bk,
                            kind_s,
                            t.target_umo,
                            t.group_id,
                            "retry" if t.next_retry_at is not None else "pending",
                            t.defer_reason if t.next_retry_at is not None else None,
                            t.next_retry_at,
                            now,
                            now,
                            _mentions_blob(t.mentions),
                        )
                        for t in norm_targets
                    ),
                )
                added = conn.total_changes - before
                if added > 0 and not is_new:
                    conn.execute(
                        "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                        (now, bk),
                    )
            b_row = conn.execute(
                "SELECT payload_path FROM outbox_batches WHERE batch_key = ?", (bk,)
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? ORDER BY target_umo",
                (bk,),
            ).fetchall()
            has_payload = bool(b_row and b_row["payload_path"])
            return [_delivery_from_row(r) for r in rows], (added > 0 and has_payload)

        deliveries, should_wake = await self._db.write(_work)
        if should_wake:
            self.notify_wakeup()
        return deliveries

    async def set_payload(
        self,
        batch_key: str,
        payload: bytes,
        *,
        payload_kind: PayloadKind = "image",
        caption: str | None = None,
    ) -> OutboxBatch:
        """Attach or replace the payload for an existing batch."""
        bk = _validate_batch_key(batch_key)
        pk = _validate_payload_kind(payload_kind)
        if not isinstance(payload, bytes) or not payload:
            raise ValueError("payload 必须是非空 bytes")
        digest = hashlib.sha256(payload).hexdigest()
        relative = self._payload_relative_path(bk, digest)
        payload_path = self._safe_outbox_path(relative)
        now = time.time()

        def _work() -> tuple[OutboxBatch, bool]:
            def _check(conn: sqlite3.Connection) -> tuple[bool, str | None]:
                row = conn.execute(
                    "SELECT payload_path FROM outbox_batches WHERE batch_key = ?", (bk,)
                ).fetchone()
                if row is None:
                    return False, None
                return True, row["payload_path"]

            exists, old_relative = self._db.read_sync(_check)
            if not exists:
                raise KeyError(f"投递批次不存在: {bk}")

            existed_file = payload_path.exists()
            _atomic_write_payload(payload_path, payload)

            def _update(conn: sqlite3.Connection) -> tuple[OutboxBatch, bool]:
                cur = conn.execute(
                    """
                    UPDATE outbox_batches
                    SET payload_path = ?, payload_sha256 = ?, payload_size = ?,
                        payload_updated_at = ?, payload_kind = ?,
                        caption = COALESCE(?, caption), updated_at = ?
                    WHERE batch_key = ?
                    """,
                    (relative, digest, len(payload), now, pk, caption, now, bk),
                )
                if cur.rowcount != 1:
                    raise KeyError(f"投递批次不存在: {bk}")
                row = conn.execute(
                    "SELECT * FROM outbox_batches WHERE batch_key = ?", (bk,)
                ).fetchone()
                has_due = bool(
                    conn.execute(
                        """
                        SELECT 1 FROM outbox_deliveries
                        WHERE batch_key = ? AND status IN ('pending', 'retry') LIMIT 1
                        """,
                        (bk,),
                    ).fetchone()
                )
                return _batch_from_row(row), has_due

            try:
                batch_obj, has_due = self._db.write_sync(_update)
            except Exception:
                if not existed_file:
                    try:
                        payload_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

            if old_relative and old_relative != relative:
                try:
                    self._safe_outbox_path(str(old_relative)).unlink(missing_ok=True)
                except (OSError, StorageError) as exc:
                    logger.warning("[cs2.storage] 清理旧 outbox payload 失败: %s", exc)
            return batch_obj, has_due

        batch, has_due = await self._db.run(_work)
        if has_due:
            self.notify_wakeup()
        return batch

    # ———————————————————— Reads & Payload Verification ————————————————————

    async def get_batch(self, batch_key: str) -> OutboxBatch | None:
        bk = _validate_batch_key(batch_key)

        def _query(conn: sqlite3.Connection) -> OutboxBatch | None:
            row = conn.execute(
                "SELECT * FROM outbox_batches WHERE batch_key = ?", (bk,)
            ).fetchone()
            return _batch_from_row(row) if row else None

        return await self._db.read(_query)

    async def get_payload(self, batch_key: str) -> bytes | None:
        """Read and integrity-check payload bytes; returns ``None`` if unset, raises on corruption."""
        bk = _validate_batch_key(batch_key)

        def _work() -> bytes | None:
            batch = self._db.read_sync(
                lambda conn: (
                    _batch_from_row(r)
                    if (
                        r := conn.execute(
                            "SELECT * FROM outbox_batches WHERE batch_key = ?", (bk,)
                        ).fetchone()
                    )
                    else None
                )
            )
            if not batch or not batch.payload_path:
                return None
            path = self._safe_outbox_path(batch.payload_path)
            try:
                payload = path.read_bytes()
            except OSError as exc:
                raise StorageError(f"outbox payload 不可读: {bk}") from exc
            digest = hashlib.sha256(payload).hexdigest()
            if len(payload) != batch.payload_size or digest != batch.payload_sha256:
                raise StorageError(f"outbox payload 校验失败: {bk}")
            return payload

        return await self._db.run(_work)

    async def get_delivery(self, batch_key: str, target_umo: str) -> OutboxDelivery | None:
        bk = _validate_batch_key(batch_key)
        umo = str(target_umo or "").strip()
        if not umo:
            return None

        def _query(conn: sqlite3.Connection) -> OutboxDelivery | None:
            row = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? AND target_umo = ?",
                (bk, umo),
            ).fetchone()
            return _delivery_from_row(row) if row else None

        return await self._db.read(_query)

    async def list_deliveries(self, batch_key: str) -> list[OutboxDelivery]:
        bk = _validate_batch_key(batch_key)

        def _query(conn: sqlite3.Connection) -> list[OutboxDelivery]:
            rows = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? ORDER BY target_umo",
                (bk,),
            ).fetchall()
            return [_delivery_from_row(r) for r in rows]

        return await self._db.read(_query)

    # ———————————————————— Claiming & Lifecycle Transitions ————————————————————

    async def next_due_at(self, *, now: float | None = None) -> float | None:
        """Return the earliest ``next_retry_at`` (or ``now`` if immediate work is due) for smart sleep."""
        ts = time.time() if now is None else float(now)

        def _query(conn: sqlite3.Connection) -> float | None:
            has_immediate = conn.execute(
                """
                SELECT 1
                FROM outbox_deliveries AS d
                JOIN outbox_batches AS b ON b.batch_key = d.batch_key
                WHERE b.payload_path IS NOT NULL
                  AND (
                    d.status = 'pending'
                    OR (d.status = 'retry' AND (d.next_retry_at IS NULL OR d.next_retry_at <= ?))
                  )
                  AND (d.claim_until IS NULL OR d.claim_until <= ?)
                LIMIT 1
                """,
                (ts, ts),
            ).fetchone()
            if has_immediate:
                return ts
            row = conn.execute(
                """
                SELECT MIN(
                    CASE
                        WHEN d.claim_until IS NOT NULL AND d.claim_until > ? THEN d.claim_until
                        ELSE d.next_retry_at
                    END
                ) AS earliest
                FROM outbox_deliveries AS d
                JOIN outbox_batches AS b ON b.batch_key = d.batch_key
                WHERE b.payload_path IS NOT NULL
                  AND d.status IN ('pending', 'retry')
                """,
                (ts,),
            ).fetchone()
            if row and row["earliest"] is not None:
                return float(row["earliest"])
            return None

        return await self._db.read(_query)

    async def claim_due(
        self,
        worker_id: str,
        lease_seconds: float,
        *,
        now: float | None = None,
        limit: int = 100,
        kinds: Iterable[OutboxKind] | None = None,
    ) -> list[OutboxDelivery]:
        """Claim due deliveries without acquiring a write lock when idle and without N+1 SELECTs."""
        wid = str(worker_id or "").strip()
        if not wid:
            raise ValueError("worker_id 不能为空")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds 必须大于 0")
        if limit <= 0:
            return []

        kind_list = [_validate_kind(k) for k in kinds] if kinds is not None else []
        ts = time.time() if now is None else float(now)
        claim_until = ts + float(lease_seconds)

        kind_clause = ""
        base_params: list[object] = [ts, ts]
        if kind_list:
            kind_clause = f" AND d.kind IN ({','.join('?' * len(kind_list))})"
            base_params.extend(kind_list)

        # Fast read-only pre-check: zero write lock when nothing is due!
        def _has_due(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                f"""
                SELECT 1
                FROM outbox_deliveries AS d
                JOIN outbox_batches AS b ON b.batch_key = d.batch_key
                WHERE b.payload_path IS NOT NULL
                  AND (
                    d.status = 'pending'
                    OR (d.status = 'retry' AND (d.next_retry_at IS NULL OR d.next_retry_at <= ?))
                  )
                  AND (d.claim_until IS NULL OR d.claim_until <= ?)
                  {kind_clause}
                LIMIT 1
                """,
                base_params,
            ).fetchone()
            return bool(row)

        if not await self._db.read(_has_due):
            return []

        def _claim(conn: sqlite3.Connection) -> list[OutboxDelivery]:
            selected = conn.execute(
                f"""
                SELECT d.rowid AS rid
                FROM outbox_deliveries AS d
                JOIN outbox_batches AS b ON b.batch_key = d.batch_key
                WHERE b.payload_path IS NOT NULL
                  AND (
                    d.status = 'pending'
                    OR (d.status = 'retry' AND (d.next_retry_at IS NULL OR d.next_retry_at <= ?))
                  )
                  AND (d.claim_until IS NULL OR d.claim_until <= ?)
                  {kind_clause}
                ORDER BY COALESCE(d.next_retry_at, d.created_at), d.batch_key, d.target_umo
                LIMIT ?
                """,
                [*base_params, int(limit)],
            ).fetchall()
            rids = [int(r["rid"]) for r in selected]
            if not rids:
                return []
            claimed_rows: list[sqlite3.Row] = []
            for start in range(0, len(rids), 500):
                chunk = rids[start : start + 500]
                ph = ",".join("?" * len(chunk))
                conn.execute(
                    f"""
                    UPDATE outbox_deliveries
                    SET claim_owner = ?, claim_until = ?, updated_at = ?
                    WHERE rowid IN ({ph}) AND status IN ('pending', 'retry')
                    """,
                    [wid, claim_until, ts, *chunk],
                )
                claimed_rows.extend(
                    conn.execute(
                        f"""
                        SELECT * FROM outbox_deliveries
                        WHERE rowid IN ({ph}) AND claim_owner = ?
                        ORDER BY COALESCE(next_retry_at, created_at), batch_key, target_umo
                        """,
                        [*chunk, wid],
                    ).fetchall()
                )
            return [_delivery_from_row(r) for r in claimed_rows]

        return await self._db.write(_claim)

    async def mark_sent(
        self,
        batch_key: str,
        target_umo: str,
        *,
        worker_id: str | None = None,
    ) -> OutboxDelivery | None:
        bk = _validate_batch_key(batch_key)
        umo = str(target_umo or "").strip()
        if worker_id is not None:
            worker_id = str(worker_id).strip()
            if not worker_id:
                raise ValueError("worker_id 不能为空")
        now = time.time()

        def _work(conn: sqlite3.Connection) -> OutboxDelivery | None:
            claim_clause = " AND claim_owner = ?" if worker_id is not None else ""
            params: list[object] = [now, now, bk, umo]
            if worker_id is not None:
                params.append(worker_id)
            cur = conn.execute(
                f"""
                UPDATE outbox_deliveries
                SET status = 'sent', attempts = attempts + 1,
                    last_error = NULL, next_retry_at = NULL,
                    updated_at = ?, sent_at = ?, cancelled_at = NULL,
                    claim_owner = NULL, claim_until = NULL
                WHERE batch_key = ? AND target_umo = ?
                  AND status IN ('pending', 'retry')
                  {claim_clause}
                """,
                params,
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                (now, bk),
            )
            row = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? AND target_umo = ?",
                (bk, umo),
            ).fetchone()
            return _delivery_from_row(row) if row else None

        return await self._db.write(_work)

    async def mark_failed(
        self,
        batch_key: str,
        target_umo: str,
        error: object,
        *,
        next_retry_at: float | None = None,
        dead: bool = False,
        expired: bool = False,
        max_attempts: int | None = None,
        worker_id: str | None = None,
    ) -> OutboxDelivery | None:
        bk = _validate_batch_key(batch_key)
        umo = str(target_umo or "").strip()
        if max_attempts is not None and max_attempts <= 0:
            raise ValueError("max_attempts 必须大于 0")
        if worker_id is not None:
            worker_id = str(worker_id).strip()
            if not worker_id:
                raise ValueError("worker_id 不能为空")
        now = time.time()
        message = (str(error).strip() or "unknown delivery error")[:1000]

        def _work(conn: sqlite3.Connection) -> OutboxDelivery | None:
            claim_clause = " AND claim_owner = ?" if worker_id is not None else ""
            sel_params: list[object] = [bk, umo]
            if worker_id is not None:
                sel_params.append(worker_id)
            current = conn.execute(
                f"""
                SELECT attempts, status FROM outbox_deliveries
                WHERE batch_key = ? AND target_umo = ?
                  {claim_clause}
                """,
                sel_params,
            ).fetchone()
            if not current or current["status"] not in ("pending", "retry"):
                return None

            if expired:
                status: OutboxStatus = "expired"
                attempts = int(current["attempts"])
                retry_at = None
            else:
                attempts = int(current["attempts"]) + 1
                is_dead = dead or (max_attempts is not None and attempts >= max_attempts)
                status = "dead" if is_dead else "retry"
                retry_at = None if is_dead else next_retry_at

            conn.execute(
                """
                UPDATE outbox_deliveries
                SET status = ?, attempts = ?, last_error = ?, next_retry_at = ?,
                    updated_at = ?, sent_at = NULL, cancelled_at = NULL,
                    claim_owner = NULL, claim_until = NULL
                WHERE batch_key = ? AND target_umo = ?
                """,
                (status, attempts, message, retry_at, now, bk, umo),
            )
            conn.execute(
                "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                (now, bk),
            )
            row = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? AND target_umo = ?",
                (bk, umo),
            ).fetchone()
            return _delivery_from_row(row) if row else None

        return await self._db.write(_work)

    async def mark_expired(
        self,
        batch_key: str,
        target_umo: str,
        error: object,
        *,
        worker_id: str | None = None,
    ) -> OutboxDelivery | None:
        """Mark a mute-deferred delivery as ``'expired'`` (distinct from ``'dead'``)."""
        return await self.mark_failed(
            batch_key,
            target_umo,
            error,
            expired=True,
            worker_id=worker_id,
        )

    async def defer(
        self,
        batch_key: str,
        target_umo: str,
        next_retry_at: float,
        error: object,
        *,
        worker_id: str | None = None,
    ) -> OutboxDelivery | None:
        """Defer delivery without consuming ``attempts`` (mute, quiet hours, offline bot)."""
        bk = _validate_batch_key(batch_key)
        umo = str(target_umo or "").strip()
        if worker_id is not None:
            worker_id = str(worker_id).strip()
            if not worker_id:
                raise ValueError("worker_id 不能为空")
        retry_at = float(next_retry_at)
        now = time.time()
        message = (str(error).strip() or "delivery deferred")[:1000]

        def _work(conn: sqlite3.Connection) -> OutboxDelivery | None:
            claim_clause = " AND claim_owner = ?" if worker_id is not None else ""
            params: list[object] = [message, retry_at, now, bk, umo]
            if worker_id is not None:
                params.append(worker_id)
            cur = conn.execute(
                f"""
                UPDATE outbox_deliveries
                SET status = 'retry', last_error = ?, next_retry_at = ?,
                    updated_at = ?, claim_owner = NULL, claim_until = NULL
                WHERE batch_key = ? AND target_umo = ?
                  AND status IN ('pending', 'retry')
                  {claim_clause}
                """,
                params,
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                (now, bk),
            )
            row = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? AND target_umo = ?",
                (bk, umo),
            ).fetchone()
            return _delivery_from_row(row) if row else None

        return await self._db.write(_work)

    async def wake_muted_group(
        self,
        group_id: int,
        *,
        now: float | None = None,
        only_mute_deferred: bool = True,
    ) -> int:
        """Reset ``next_retry_at = now`` for mute-deferred deliveries of ``group_id`` and wake worker."""
        gid = normalize_group_ids([group_id])[0]
        ts = time.time() if now is None else float(now)

        def _work(conn: sqlite3.Connection) -> int:
            extra_clause = f" AND {_MUTE_DEFER_SQL_PREDICATE}" if only_mute_deferred else ""
            affected = conn.execute(
                f"""
                SELECT DISTINCT batch_key FROM outbox_deliveries
                WHERE group_id = ? AND status = 'retry'
                  AND (next_retry_at IS NULL OR next_retry_at > ?)
                  {extra_clause}
                """,
                (gid, ts),
            ).fetchall()
            cur = conn.execute(
                f"""
                UPDATE outbox_deliveries
                SET next_retry_at = ?, updated_at = ?, claim_owner = NULL, claim_until = NULL
                WHERE group_id = ? AND status = 'retry'
                  AND (next_retry_at IS NULL OR next_retry_at > ?)
                  {extra_clause}
                """,
                (ts, ts, gid, ts),
            )
            if affected:
                conn.executemany(
                    "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                    ((ts, r["batch_key"]) for r in affected),
                )
            return int(cur.rowcount)

        woken = await self._db.write(_work)
        if woken > 0:
            self.notify_wakeup()
        return woken

    async def cancel_delivery(
        self,
        batch_key: str,
        target_umo: str,
        *,
        reason: str = "subscription removed",
        worker_id: str | None = None,
    ) -> OutboxDelivery | None:
        """Cancel a single pending/retry delivery row (preventing unsubscribed busy-spin)."""
        bk = _validate_batch_key(batch_key)
        umo = str(target_umo or "").strip()
        if not umo:
            return None
        if worker_id is not None:
            worker_id = str(worker_id).strip()
            if not worker_id:
                raise ValueError("worker_id 不能为空")
        now = time.time()

        def _work(conn: sqlite3.Connection) -> OutboxDelivery | None:
            claim_clause = " AND claim_owner = ?" if worker_id is not None else ""
            params: list[object] = [str(reason)[:1000], now, now, bk, umo]
            if worker_id is not None:
                params.append(worker_id)
            cur = conn.execute(
                f"""
                UPDATE outbox_deliveries
                SET status = 'cancelled', last_error = ?, next_retry_at = NULL,
                    updated_at = ?, cancelled_at = ?, claim_owner = NULL, claim_until = NULL
                WHERE batch_key = ? AND target_umo = ?
                  AND status IN ('pending', 'retry')
                  {claim_clause}
                """,
                params,
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                (now, bk),
            )
            row = conn.execute(
                "SELECT * FROM outbox_deliveries WHERE batch_key = ? AND target_umo = ?",
                (bk, umo),
            ).fetchone()
            return _delivery_from_row(row) if row else None

        return await self._db.write(_work)

    async def refresh_claims(
        self,
        worker_id: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> int:
        """Extend lease expiry on all active deliveries currently claimed by ``worker_id``."""
        wid = str(worker_id or "").strip()
        if not wid:
            raise ValueError("worker_id 不能为空")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds 必须大于 0")
        ts = time.time() if now is None else float(now)
        new_until = ts + float(lease_seconds)

        def _work(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                UPDATE outbox_deliveries
                SET claim_until = ?, updated_at = ?
                WHERE claim_owner = ? AND status IN ('pending', 'retry')
                """,
                (new_until, ts, wid),
            )
            return int(cur.rowcount)

        return await self._db.write(_work)

    async def cancel_for_target(
        self,
        target_umo: str,
        *,
        kind: OutboxKind | None = None,
        reason: str = "subscription removed",
    ) -> int:
        umo = str(target_umo or "").strip()
        if not umo:
            return 0
        kind_s = _validate_kind(kind) if kind is not None else None
        now = time.time()

        def _work(conn: sqlite3.Connection) -> int:
            kind_clause = " AND kind = ?" if kind_s is not None else ""
            sel_params: list[object] = [umo]
            upd_params: list[object] = [str(reason)[:1000], now, now, umo]
            if kind_s is not None:
                sel_params.append(kind_s)
                upd_params.append(kind_s)
            affected = conn.execute(
                f"""
                SELECT DISTINCT batch_key FROM outbox_deliveries
                WHERE target_umo = ? AND status IN ('pending', 'retry') {kind_clause}
                """,
                sel_params,
            ).fetchall()
            cur = conn.execute(
                f"""
                UPDATE outbox_deliveries
                SET status = 'cancelled', last_error = ?, next_retry_at = NULL,
                    updated_at = ?, cancelled_at = ?, claim_owner = NULL, claim_until = NULL
                WHERE target_umo = ? AND status IN ('pending', 'retry') {kind_clause}
                """,
                upd_params,
            )
            if affected:
                conn.executemany(
                    "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                    ((now, r["batch_key"]) for r in affected),
                )
            return int(cur.rowcount)

        return await self._db.write(_work)

    async def cancel_for_group(
        self,
        group_id: int,
        *,
        kind: OutboxKind | None = None,
        include_news: bool = False,
        reason: str = "subscription removed",
    ) -> int:
        gid = normalize_group_ids([group_id])[0]
        kind_s = _validate_kind(kind) if kind is not None else None
        now = time.time()

        def _work(conn: sqlite3.Connection) -> int:
            clauses = ["group_id = ?", "status IN ('pending', 'retry')"]
            filter_params: list[object] = [gid]
            if kind_s is not None:
                clauses.append("kind = ?")
                filter_params.append(kind_s)
            elif not include_news:
                clauses.append("kind != 'news'")
            where = " AND ".join(clauses)
            affected = conn.execute(
                f"SELECT DISTINCT batch_key FROM outbox_deliveries WHERE {where}",
                filter_params,
            ).fetchall()
            cur = conn.execute(
                f"""
                UPDATE outbox_deliveries
                SET status = 'cancelled', last_error = ?, next_retry_at = NULL,
                    updated_at = ?, cancelled_at = ?, claim_owner = NULL, claim_until = NULL
                WHERE {where}
                """,
                [str(reason)[:1000], now, now, *filter_params],
            )
            if affected:
                conn.executemany(
                    "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                    ((now, r["batch_key"]) for r in affected),
                )
            return int(cur.rowcount)

        return await self._db.write(_work)

    async def release_claim(
        self,
        batch_key: str,
        target_umo: str,
        *,
        worker_id: str,
    ) -> bool:
        bk = _validate_batch_key(batch_key)
        umo = str(target_umo or "").strip()
        wid = str(worker_id or "").strip()
        if not wid:
            raise ValueError("worker_id 不能为空")

        def _work(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                """
                UPDATE outbox_deliveries
                SET claim_owner = NULL, claim_until = NULL
                WHERE batch_key = ? AND target_umo = ?
                  AND claim_owner = ? AND status IN ('pending', 'retry')
                """,
                (bk, umo, wid),
            )
            return cur.rowcount == 1

        released = await self._db.write(_work)
        if released:
            self.notify_wakeup()
        return released

    async def release_claims(self, worker_id: str) -> int:
        wid = str(worker_id or "").strip()
        if not wid:
            raise ValueError("worker_id 不能为空")

        def _work(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                UPDATE outbox_deliveries
                SET claim_owner = NULL, claim_until = NULL
                WHERE claim_owner = ? AND status IN ('pending', 'retry')
                """,
                (wid,),
            )
            return int(cur.rowcount)

        released = await self._db.write(_work)
        if released > 0:
            self.notify_wakeup()
        return released

    # ———————————————————— Replay Dead & Diagnostics ————————————————————

    async def replay_dead(
        self,
        batch_id: str | None = None,
        kind: OutboxKind | None = None,
        *,
        group_id: int | None = None,
        next_retry_at: float | None = None,
    ) -> int:
        """Replay ``'dead'`` rows across ALL kinds, ONLY for currently active subscribers.

        Automatically skips mute-expired rows (which have ``status = 'expired'``) and
        wakes ``DeliveryWorker`` immediately when any row is reactivated.
        """
        clauses = [
            "d.status = 'dead'",
            """(
                (d.kind = 'news' AND d.target_umo IN (SELECT unified_msg_origin FROM news_subscribers))
                OR
                (d.kind != 'news' AND d.group_id IN (SELECT group_id FROM subscriptions))
            )""",
        ]
        params: list[object] = []

        if batch_id is not None:
            bid = str(batch_id).strip()
            if not bid:
                raise ValueError("batch_id 不能为空")
            if bid.startswith("event:"):
                eid = bid.split(":", 1)[1].strip()
                clauses.append(
                    "(d.batch_key = ? OR b.entity_id = ? OR "
                    "(d.kind IN ('finale', 'major_stage') AND b.entity_id = ?))"
                )
                params.extend([bid, bid, eid])
            elif bid.startswith("morning:"):
                mid = bid.split(":", 1)[1].strip()
                clauses.append(
                    "(d.batch_key = ? OR b.entity_id = ? OR "
                    "(d.kind = 'morning' AND b.entity_id = ?))"
                )
                params.extend([bid, bid, mid])
            elif bid.startswith("news:"):
                guid = bid.split(":", 1)[1].strip()
                clauses.append(
                    "(d.batch_key = ? OR b.entity_id = ? OR "
                    "(d.kind = 'news' AND b.entity_id = ?))"
                )
                params.extend([bid, bid, guid])
            else:
                clauses.append("(d.batch_key = ? OR b.entity_id = ?)")
                params.extend([bid, bid])

        if kind is not None:
            clauses.append("d.kind = ?")
            params.append(_validate_kind(kind))

        if group_id is not None:
            clauses.append("d.group_id = ?")
            params.append(normalize_group_ids([group_id])[0])

        now = time.time()
        retry_at = now if next_retry_at is None else float(next_retry_at)
        where = " AND ".join(clauses)

        def _work(conn: sqlite3.Connection) -> int:
            matched = conn.execute(
                f"""
                SELECT d.rowid AS rid, d.batch_key
                FROM outbox_deliveries AS d
                JOIN outbox_batches AS b ON b.batch_key = d.batch_key
                WHERE {where}
                """,
                params,
            ).fetchall()
            if not matched:
                return 0
            rids = [int(r["rid"]) for r in matched]
            batch_keys = list(dict.fromkeys(str(r["batch_key"]) for r in matched))
            updated_total = 0
            for start in range(0, len(rids), 500):
                chunk = rids[start : start + 500]
                ph = ",".join("?" * len(chunk))
                cur = conn.execute(
                    f"""
                    UPDATE outbox_deliveries
                    SET status = 'retry', attempts = 0, next_retry_at = ?,
                        updated_at = ?, sent_at = NULL, cancelled_at = NULL,
                        claim_owner = NULL, claim_until = NULL
                    WHERE rowid IN ({ph})
                    """,
                    [retry_at, now, *chunk],
                )
                updated_total += int(cur.rowcount)
            conn.executemany(
                "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                ((now, bk) for bk in batch_keys),
            )
            return updated_total

        replayed = await self._db.write(_work)
        if replayed > 0:
            self.notify_wakeup()
        return replayed

    async def delivery_complete(self, batch_key: str) -> bool:
        bk = _validate_batch_key(batch_key)

        def _query(conn: sqlite3.Connection) -> bool:
            if not conn.execute(
                "SELECT 1 FROM outbox_batches WHERE batch_key = ?", (bk,)
            ).fetchone():
                return False
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM outbox_deliveries
                WHERE batch_key = ? AND status NOT IN ('sent', 'cancelled', 'expired')
                """,
                (bk,),
            ).fetchone()
            return int(row["n"]) == 0

        return await self._db.read(_query)

    async def delivery_all_sent(self, batch_key: str) -> bool:
        bk = _validate_batch_key(batch_key)

        def _query(conn: sqlite3.Connection) -> bool:
            if not conn.execute(
                "SELECT 1 FROM outbox_batches WHERE batch_key = ?", (bk,)
            ).fetchone():
                return False
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM outbox_deliveries WHERE batch_key = ? AND status != 'sent'",
                (bk,),
            ).fetchone()
            return int(row["n"]) == 0

        return await self._db.read(_query)

    async def delivery_summary(self, batch_key: str) -> dict[str, int]:
        bk = _validate_batch_key(batch_key)

        def _query(conn: sqlite3.Connection) -> dict[str, int]:
            summary = {
                "pending": 0,
                "sent": 0,
                "retry": 0,
                "dead": 0,
                "cancelled": 0,
                "expired": 0,
            }
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM outbox_deliveries WHERE batch_key = ? GROUP BY status",
                (bk,),
            ).fetchall()
            for r in rows:
                summary[str(r["status"])] = int(r["n"])
            return summary

        return await self._db.read(_query)

    async def overview(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)

        def _query(conn: sqlite3.Connection) -> dict[str, Any]:
            result: dict[str, Any] = {
                "batches": 0,
                "payload_batches": 0,
                "payload_bytes": 0,
                "due": 0,
                "claimed": 0,
                "pending": 0,
                "sent": 0,
                "retry": 0,
                "dead": 0,
                "cancelled": 0,
                "expired": 0,
                "by_kind": {
                    k: {"pending": 0, "sent": 0, "retry": 0, "dead": 0, "cancelled": 0, "expired": 0}
                    for k in sorted(VALID_OUTBOX_KINDS)
                },
            }
            b_row = conn.execute(
                """
                SELECT COUNT(*) AS batches,
                       COUNT(payload_path) AS payload_batches,
                       COALESCE(SUM(payload_size), 0) AS payload_bytes
                FROM outbox_batches
                """
            ).fetchone()
            if b_row:
                result["batches"] = int(b_row["batches"])
                result["payload_batches"] = int(b_row["payload_batches"])
                result["payload_bytes"] = int(b_row["payload_bytes"])

            for r in conn.execute(
                "SELECT kind, status, COUNT(*) AS n FROM outbox_deliveries GROUP BY kind, status"
            ).fetchall():
                k = str(r["kind"])
                st = str(r["status"])
                n = int(r["n"])
                if st in result:
                    result[st] += n
                if k in result["by_kind"] and st in result["by_kind"][k]:
                    result["by_kind"][k][st] = n

            due_row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM outbox_deliveries AS d
                JOIN outbox_batches AS b ON b.batch_key = d.batch_key
                WHERE b.payload_path IS NOT NULL
                  AND (
                    d.status = 'pending'
                    OR (d.status = 'retry' AND (d.next_retry_at IS NULL OR d.next_retry_at <= ?))
                  )
                  AND (d.claim_until IS NULL OR d.claim_until <= ?)
                """,
                (ts, ts),
            ).fetchone()
            claimed_row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM outbox_deliveries
                WHERE status IN ('pending', 'retry') AND claim_until > ?
                """,
                (ts,),
            ).fetchone()
            result["due"] = int(due_row["n"]) if due_row else 0
            result["claimed"] = int(claimed_row["n"]) if claimed_row else 0
            return result

        return await self._db.read(_query)

    # ———————————————————— Retention & Orphan Payload Sweep ————————————————————

    async def prune(
        self,
        older_than_days: float,
        *,
        now: float | None = None,
        orphan_grace_seconds: float = 0.0,
    ) -> dict[str, int]:
        """Delete old terminal batches and sweep orphan ``.bin`` / ``.tmp`` files in ``outbox/``.

        ``pending``, ``retry``, and ``dead`` batches are preserved regardless of age.
        Runs serialized on the database worker thread so orphan detection never races with
        ``prepare_and_commit_batch()`` or ``set_payload()``.
        """
        if older_than_days < 0:
            raise ValueError("older_than_days 不能为负数")
        ts = time.time() if now is None else float(now)
        cutoff = ts - float(older_than_days) * 86400.0
        grace = max(0.0, float(orphan_grace_seconds))

        def _work() -> dict[str, int]:
            def _tx(conn: sqlite3.Connection) -> tuple[list[str], set[str], int]:
                expired_rows = conn.execute(
                    """
                    SELECT b.batch_key, b.payload_path
                    FROM outbox_batches AS b
                    WHERE b.updated_at < ?
                      AND NOT EXISTS (
                        SELECT 1 FROM outbox_deliveries AS d
                        WHERE d.batch_key = b.batch_key
                          AND d.status NOT IN ('sent', 'cancelled', 'expired')
                      )
                    """,
                    (cutoff,),
                ).fetchall()
                to_delete_keys = [(r["batch_key"],) for r in expired_rows]
                deleted_paths = [
                    str(r["payload_path"]) for r in expired_rows if r["payload_path"]
                ]
                if to_delete_keys:
                    conn.executemany(
                        "DELETE FROM outbox_batches WHERE batch_key = ?",
                        to_delete_keys,
                    )
                live_rows = conn.execute(
                    "SELECT payload_path FROM outbox_batches WHERE payload_path IS NOT NULL"
                ).fetchall()
                referenced: set[str] = set()
                for r in live_rows:
                    rel = str(r["payload_path"])
                    referenced.add(rel)
                    referenced.add(Path(rel).name)
                return deleted_paths, referenced, len(to_delete_keys)

            deleted_paths, referenced, batches_deleted = self._db.write_sync(_tx)

            payloads_deleted = 0
            for rel in deleted_paths:
                if rel in referenced:
                    continue
                try:
                    p = self._safe_outbox_path(rel)
                    if p.exists():
                        p.unlink(missing_ok=True)
                        payloads_deleted += 1
                except (OSError, StorageError) as exc:
                    logger.warning("[cs2.storage] 清理过期 outbox payload 失败 %s: %s", rel, exc)

            orphans_deleted = 0
            if self.outbox_dir.is_dir():
                try:
                    with os.scandir(self.outbox_dir) as it:
                        entries = list(it)
                except OSError:
                    entries = []
                for entry in entries:
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if not name.endswith((".bin", ".tmp")):
                        continue
                    if name.endswith(".bin") and (
                        name in referenced or f"outbox/{name}" in referenced
                    ):
                        continue
                    try:
                        if grace > 0.0 and entry.stat().st_mtime > ts - grace:
                            continue
                        Path(entry.path).unlink(missing_ok=True)
                        orphans_deleted += 1
                    except OSError as exc:
                        logger.warning("[cs2.storage] 清理孤儿 outbox 文件失败 %s: %s", name, exc)

            return {
                "batches_deleted": batches_deleted,
                "payloads_deleted": payloads_deleted,
                "orphans_deleted": orphans_deleted,
            }

        return await self._db.run(_work)


__all__ = [
    "VALID_OUTBOX_KINDS",
    "VALID_PAYLOAD_KINDS",
    "OutboxRepo",
    "OutboxStatus",
    "OutboxTarget",
    "group_target_umo",
    "make_batch_key",
]
