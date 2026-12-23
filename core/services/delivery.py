"""Unified v2.0 Outbox DeliveryWorker for all 6 push kinds.

Replaces v1's duplicated match/news delivery consumers (~640 lines) with a single
event-driven worker handling ``map``, ``start``, ``morning``, ``finale``, ``major_stage``,
and ``news`` batches without any direct AstrBot runtime coupling.

Key v2.0 fixes:
- Event-driven wakeup on ``storage.outbox.wakeup_event`` with periodic fallback timer
  (``max(cfg.cs2_delivery_poll_seconds, 10.0)``) instead of 2s idle SQLite polling.
- Cancels deliveries whose target group/UMO is no longer an active subscriber via
  ``storage.outbox.cancel_delivery(...)`` — never calling ``release_claim()`` (which
  caused infinite 200ms busy-spins in v1).
- ``clear_group_mute(group_id)`` clears in-memory mute state AND wakes mute-deferred
  SQLite rows via ``storage.outbox.wake_muted_group(group_id)``.
- Wraps every ``send_fn`` call in ``asyncio.wait_for(..., timeout=30.0)`` and refreshes
  active worker leases during long batches.
- Tightened ``classify_send_failure()``:
  - Word-boundary matching prevents substring false positives (``compute``, ``immutable``,
    ``commute``, ``permute``, ``bandwidth``, ``banner``).
  - Pre-send connection/DNS errors (``ConnectionError``, ``OSError``,
    ``ClientConnectorError``, ``socket.gaierror``) classify as ``transient`` (retryable),
    not ``ambiguous`` (silently marked sent).
  - Platform/session disconnection (``send_fn`` returning ``False`` or disconnected
    runtime) defers cleanly without burning ``attempts`` toward dead-letter.
  - ``permanent_group`` errors atomically unsubscribe BOTH match and news for that group
    and immediately evict it from the current batch's active sets.
  - Mute deferrals exceeding ``cs2_mute_defer_max_hours`` mark rows ``'expired'`` via
    ``storage.outbox.mark_expired(...)`` — never polluting dead letters.
  - Missing UMO deferrals emit warnings and expire after a bounded max age cap.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from core.config import Config
from core.domain.models import OutboxBatch, OutboxDelivery
from core.storage import Database, StorageBundle, group_id_from_umo

logger = logging.getLogger("cs2_results.services.delivery")

DEFAULT_SEND_TIMEOUT = 30.0
DEFAULT_LEASE_SECONDS = 300.0
DEFAULT_MISSING_UMO_MAX_HOURS = 24.0
DEFAULT_IDLE_WAKE_FLOOR = 10.0

# NapCat/QQNT EventRet.result codes observed when the group itself refuses the send
# (全员禁言、机器人被禁言、群被封等). Empty errMsg is common; do not alert admins.
_NT_GROUP_BLOCK_RESULTS = frozenset({120})
_NT_RESULT_RE = re.compile(r'"result"\s*:\s*(-?\d+)')

# Permanent group-side failures: group dissolved / bot kicked / not a member.
_PERMANENT_GROUP_CN_MARKERS = (
    "群已解散",
    "群不存在",
    "群聊不存在",
    "不在群",
    "不是群成员",
    "被踢",
    "已退群",
    "未加入该群",
)
_PERMANENT_GROUP_EN_RE = re.compile(
    r"(?<![a-z0-9])(?:group\s+not\s+found|not\s+in\s+group|kicked)(?![a-z0-9])",
    re.IGNORECASE,
)

# Temporary / semi-temporary group-side blocks (mute, full-group mute, platform ban).
# Uses ASCII word-boundary guards so "compute"/"immutable"/"commute"/"permute"/"banner"
# NEVER falsely match "mute" or "ban".
_TEMPORARY_GROUP_CN_MARKERS = (
    "全员禁言",
    "禁言",
    "被禁",
    "封禁",
    "群被封",
)
_TEMPORARY_GROUP_EN_RE = re.compile(
    r"(?<![a-z0-9])(?:mute|muted|shutup|shut\s+up|ban|banned)(?![a-z0-9])",
    re.IGNORECASE,
)

# Platform / runtime session temporarily disconnected (defer without burning attempts).
_DISCONNECTED_TYPE_NAMES = frozenset(
    {
        "apinotavailable",
        "networkerror",
        "websocketclosederror",
        "connectionclosed",
        "connectionclosederror",
        "connectionclosedok",
    }
)
_DISCONNECTED_MARKERS = (
    "apinotavailable",
    "api not available",
    "could not find the target platform session",
    "target platform session",
    "platform session unavailable",
    "platform unavailable",
    "platform disconnected",
    "runtime disconnected",
    "astrbot context unavailable",
    "bot offline",
    "bot is offline",
    "adapter not connected",
    "websocket is not connected",
    "websocket connection is closed",
    "平台未连接",
    "机器人离线",
)

# Pre-send connection / DNS / connector exception type names (checked across MRO).
_PRE_SEND_CONNECT_TYPE_NAMES = frozenset(
    {
        "clientconnectorerror",
        "clientconnectordnserror",
        "clientconnectorsslerror",
        "clientconnectorcertificateerror",
        "clientoserror",
        "connectionerror",
        "connectionrefusederror",
        "connectionreseterror",
        "connectionabortederror",
        "brokenpipeerror",
        "gaierror",
        "herror",
        "connecttimeout",
        "connecttimeouterror",
    }
)

# Pre-send connection / DNS text markers (must NOT be dropped as post-send "ambiguous").
_PRE_SEND_CONNECT_TEXT_MARKERS = (
    "cannot connect to host",
    "connect call failed",
    "connection refused",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "name or service not known",
    "temporary failure in name resolution",
    "getaddrinfo failed",
    "nodename nor servname provided",
    "dns resolution",
    "dns lookup",
    "network is unreachable",
    "no route to host",
    "host is unreachable",
    "connect timeout",
    "connection timed out",
    "connect timed out",
)

# Post-send sendMsg / WebSocket confirmation timeouts: message may already be delivered.
_AMBIGUOUS_SEND_MARKERS = (
    "timeout",
    "timed out",
    "超时",
)

SendFailureKind = Literal[
    "transient",
    "temporary_group",
    "permanent_group",
    "ambiguous",
    "disconnected",
]

SendFn = Callable[[str, bytes, str, list[str]], Awaitable[bool | None]]
GroupOriginResolver = Callable[[int], str | Awaitable[str | None] | None]
AlertFn = Callable[[str], Any]


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _is_pre_send_connection_error(exc: BaseException, lower_text: str) -> bool:
    """Return True when ``exc`` clearly failed before reaching the QQ send endpoint."""
    if isinstance(exc, ConnectionError):
        return True
    # Note: in Python 3.11+, TimeoutError is a subclass of OSError!
    # Any non-TimeoutError OSError (e.g. socket.gaierror, ENETUNREACH, ECONNREFUSED)
    # is a transport/socket/DNS failure, NOT a post-send confirmation timeout.
    if isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
        return True

    mro_names = {cls.__name__.lower() for cls in type(exc).__mro__}
    if mro_names & _PRE_SEND_CONNECT_TYPE_NAMES:
        return True

    if any(marker in lower_text for marker in _PRE_SEND_CONNECT_TEXT_MARKERS):
        return True

    cause = exc.__cause__
    if cause is not None and cause is not exc:
        if isinstance(cause, ConnectionError):
            return True
        if isinstance(cause, OSError) and not isinstance(cause, TimeoutError):
            return True
        cause_mro = {cls.__name__.lower() for cls in type(cause).__mro__}
        if cause_mro & _PRE_SEND_CONNECT_TYPE_NAMES:
            return True

    return False


def _is_disconnected_error(exc: BaseException, text: str, lower: str) -> bool:
    """Return True when ``exc`` indicates a temporarily unavailable IM/WebSocket adapter."""
    mro_names = {cls.__name__.lower() for cls in type(exc).__mro__}
    if mro_names & _DISCONNECTED_TYPE_NAMES:
        return True
    if any(marker in lower or marker in text for marker in _DISCONNECTED_MARKERS):
        return True
    cause = exc.__cause__
    if cause is not None and cause is not exc:
        cause_mro = {cls.__name__.lower() for cls in type(cause).__mro__}
        if cause_mro & _DISCONNECTED_TYPE_NAMES:
            return True
    return False


def classify_send_failure(exc: BaseException) -> SendFailureKind:
    """Classify a delivery failure into retry/defer/unsubscribe/at-most-once policy.

    - ``permanent_group``: group gone / bot not a member — atomically unsubscribe both
      match and news subscriptions, no admin alert.
    - ``temporary_group``: mute / full-group mute / NT result 120 — defer until unmuted
      without consuming attempts; expire after ``cs2_mute_defer_max_hours``.
    - ``disconnected``: platform runtime/session temporarily unavailable — defer cleanly
      without consuming attempts toward dead-letter.
    - ``transient``: pre-send connection/DNS errors (``ConnectionError``, ``OSError``,
      ``ClientConnectorError``), media errors, or unknown API errors — retry with
      exponential backoff and alert if dead-lettered.
    - ``ambiguous``: post-send ``sendMsg`` / WebSocket confirmation timeout — mark sent
      under at-most-once policy to prevent duplicate group spam.
    """
    text = str(exc or "")
    lower = text.lower()

    if any(marker in text for marker in _PERMANENT_GROUP_CN_MARKERS) or (
        _PERMANENT_GROUP_EN_RE.search(text) is not None
    ):
        return "permanent_group"

    if any(marker in text for marker in _TEMPORARY_GROUP_CN_MARKERS) or (
        _TEMPORARY_GROUP_EN_RE.search(text) is not None
    ):
        return "temporary_group"

    match = _NT_RESULT_RE.search(text)
    if match and int(match.group(1)) in _NT_GROUP_BLOCK_RESULTS:
        return "temporary_group"

    if _is_disconnected_error(exc, text, lower):
        return "disconnected"

    if _is_pre_send_connection_error(exc, lower):
        return "transient"

    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return "ambiguous"

    if any(marker in lower or marker in text for marker in _AMBIGUOUS_SEND_MARKERS):
        return "ambiguous"

    return "transient"


@dataclass(frozen=True, slots=True)
class DeliveryRun:
    """Per-pass outcome metrics returned by :meth:`DeliveryWorker.run_once`."""

    claimed: int = 0
    sent: int = 0
    retried: int = 0
    deferred: int = 0
    # Unexpected dead letters that should page operators (payload corrupt, exhausted retries).
    dead: int = 0
    # Expected expirations (mute > cs2_mute_defer_max_hours, missing UMO > cap); no alert.
    expired: int = 0
    # Claimed rows permanently cancelled because target is no longer subscribed.
    cancelled: int = 0
    # Groups/UMOs auto-unsubscribed due to permanent group errors (kicked/dissolved).
    unsubscribed: int = 0

    @property
    def dead_expected(self) -> int:
        """Legacy alias for ``expired``."""
        return self.expired


async def drop_unreachable_subscription(
    storage: StorageBundle,
    group_id: int,
    *,
    target_umo: str = "",
    resolved_umo: str = "",
    reason: str,
) -> bool:
    """Atomically remove a dead group/UMO from BOTH match and news subscriptions.

    Cancels all pending/retry deliveries across all 6 outbox kinds so remaining queued
    items stop immediately. Safe to call repeatedly; returns ``True`` when at least one
    subscription row was actually removed.
    """
    gid = int(group_id) if group_id and int(group_id) > 0 else 0
    umo = str(target_umo or "").strip()
    res_umo = str(resolved_umo or "").strip()
    all_umos = list(dict.fromkeys(u for u in (umo, res_umo) if u))
    real_umos = [u for u in all_umos if not u.startswith("group:")]
    reason_s = (str(reason or "permanent delivery failure").strip() or "permanent failure")[:1000]
    now = time.time()

    db = getattr(storage, "db", None)
    if isinstance(db, Database):
        def _atomic_drop(conn: sqlite3.Connection) -> bool:
            removed_match = False
            removed_news = False
            if gid > 0:
                cur_m = conn.execute("DELETE FROM subscriptions WHERE group_id = ?", (gid,))
                removed_match = cur_m.rowcount > 0
                conn.execute("DELETE FROM subscription_targets WHERE group_id = ?", (gid,))
                cur_ng = conn.execute("DELETE FROM news_subscribers WHERE group_id = ?", (gid,))
                if cur_ng.rowcount > 0:
                    removed_news = True
            for real_u in real_umos:
                cur_nu = conn.execute(
                    "DELETE FROM news_subscribers WHERE unified_msg_origin = ?",
                    (real_u,),
                )
                if cur_nu.rowcount > 0:
                    removed_news = True

            # Cancel ALL pending/retry outbox deliveries (both match kinds and news).
            conds: list[str] = []
            filter_params: list[object] = []
            if gid > 0:
                conds.append("group_id = ?")
                filter_params.append(gid)
            if all_umos:
                ph = ",".join("?" * len(all_umos))
                conds.append(f"target_umo IN ({ph})")
                filter_params.extend(all_umos)
            if conds:
                where = f"status IN ('pending', 'retry') AND ({' OR '.join(conds)})"
                affected = conn.execute(
                    f"SELECT DISTINCT batch_key FROM outbox_deliveries WHERE {where}",
                    filter_params,
                ).fetchall()
                conn.execute(
                    f"""
                    UPDATE outbox_deliveries
                    SET status = 'cancelled', last_error = ?, next_retry_at = NULL,
                        updated_at = ?, cancelled_at = ?, claim_owner = NULL, claim_until = NULL
                    WHERE {where}
                    """,
                    [reason_s, now, now, *filter_params],
                )
                if affected:
                    conn.executemany(
                        "UPDATE outbox_batches SET updated_at = ? WHERE batch_key = ?",
                        ((now, r["batch_key"]) for r in affected),
                    )
            return removed_match or removed_news

        removed = await db.write(_atomic_drop)
    else:
        removed_match = False
        removed_news = False
        if gid > 0:
            removed_match = bool(await storage.subs.unsubscribe(gid))
            removed_news = bool(await storage.catalog.news_unsubscribe_group(gid))
            await storage.outbox.cancel_for_group(
                gid,
                include_news=True,
                reason=reason_s,
            )
        for real_u in real_umos:
            if await storage.catalog.news_unsubscribe(real_u):
                removed_news = True
            await storage.outbox.cancel_for_target(real_u, reason=reason_s)
        removed = removed_match or removed_news

    if removed:
        label = f"群 {gid}" if gid > 0 else (real_umos[0] if real_umos else umo)
        logger.warning("[cs2.delivery] 自动退订 %s (战报+资讯): %s", label, reason_s[:200])
    return removed


class DeliveryWorker:
    """Single unified outbox consumer handling all 6 push kinds via injected callbacks.

    Contract for ``send_fn(umo: str, payload: bytes, caption: str, mentions: list[str]) -> bool``:
    - For ``payload_kind == 'image'``: ``payload`` is fresh PNG bytes, ``caption`` is
      ``batch.caption or ""``, ``mentions`` is ``[str(qq), ...]``.
    - For ``payload_kind == 'text'``: ``payload`` is ``b""``, ``caption`` contains the
      UTF-8 decoded text fallback (plus optional caption), ``mentions`` is ``[str(qq), ...]``.
    - Returning ``False`` signals that the platform session is temporarily disconnected
      (delivery is deferred without burning retry attempts).
    """

    def __init__(
        self,
        cfg: Config,
        storage: StorageBundle,
        send_fn: SendFn | None = None,
        resolve_group_origin: GroupOriginResolver | None = None,
        alert_fn: AlertFn | None = None,
        *,
        send_timeout: float = DEFAULT_SEND_TIMEOUT,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        missing_umo_max_hours: float = DEFAULT_MISSING_UMO_MAX_HOURS,
        worker_id: str | None = None,
    ) -> None:
        self._cfg = cfg
        self._storage = storage
        self._send_fn = send_fn
        self._resolve_group_origin = resolve_group_origin
        self._alert_fn = alert_fn
        self._send_timeout = max(0.1, float(send_timeout))
        self._lease_seconds = max(1.0, float(lease_seconds))
        self._missing_umo_max_hours = max(0.01, float(missing_umo_max_hours))
        self._worker_id = (worker_id or "").strip() or f"qqbot-{uuid.uuid4().hex[:12]}"
        # group_id -> mute expiry epoch seconds (OneBot ban / NT result 120).
        self._muted_until: dict[int, float] = {}
        self._stop_event = asyncio.Event()

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def stop(self) -> None:
        """Request ``run_loop()`` to exit cleanly after the current iteration."""
        self._stop_event.set()
        self._storage.outbox.notify_wakeup()

    async def release_claims(self) -> int:
        """Release leases owned by this worker during graceful shutdown."""
        return await self._storage.outbox.release_claims(self._worker_id)

    def note_group_muted(self, group_id: int, *, seconds: float | None = None) -> float:
        """Record a group-level OneBot mute window and return its expiry timestamp."""
        gid = int(group_id)
        window = float(self._cfg.cs2_mute_backoff_minutes) * 60.0
        if seconds is not None and seconds > 0:
            window = min(max(float(seconds), 60.0), 24.0 * 3600.0)
        until = time.time() + window
        self._muted_until[gid] = max(self._muted_until.get(gid, 0.0), until)
        return self._muted_until[gid]

    async def clear_group_mute(self, group_id: int) -> bool:
        """Clear in-memory mute AND immediately wake mute-deferred SQLite rows."""
        gid = int(group_id)
        cleared_mem = self._muted_until.pop(gid, None) is not None
        woken = 0
        if gid > 0:
            woken = await self._storage.outbox.wake_muted_group(gid)
        return cleared_mem or woken > 0

    def muted_until(self, group_id: int) -> float:
        """Return mute expiry timestamp for ``group_id`` or ``0.0`` if not muted."""
        gid = int(group_id)
        if gid <= 0:
            return 0.0
        until = self._muted_until.get(gid, 0.0)
        if until and until <= time.time():
            self._muted_until.pop(gid, None)
            return 0.0
        return until

    def status_snapshot(self) -> dict[str, Any]:
        """Return lightweight diagnostic state for status commands."""
        now = time.time()
        active_mutes = {
            gid: until for gid, until in self._muted_until.items() if until > now
        }
        return {
            "worker_id": self._worker_id,
            "muted_groups": len(active_mutes),
            "send_timeout": self._send_timeout,
            "lease_seconds": self._lease_seconds,
        }

    async def _invoke_alert(self, message: str) -> None:
        if self._alert_fn is None:
            return
        try:
            await _maybe_await(self._alert_fn(message))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.delivery] 告警回调执行失败: %s", exc)

    async def _resolve_send_umo(self, delivery: OutboxDelivery) -> str | None:
        """Resolve the actual AstrBot UMO for a claimed delivery."""
        raw_umo = str(delivery.target_umo or "").strip()
        if raw_umo and not raw_umo.startswith("group:"):
            return raw_umo
        gid = delivery.group_id if delivery.group_id > 0 else group_id_from_umo(raw_umo)
        if gid <= 0:
            return None
        if self._resolve_group_origin is not None:
            try:
                resolved = await _maybe_await(self._resolve_group_origin(gid))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.delivery] 解析群 %s UMO 异常: %s", gid, exc)
                resolved = None
            if resolved and str(resolved).strip():
                return str(resolved).strip()
        stored = await self._storage.subs.get_group_origin(gid)
        if stored and str(stored).strip():
            return str(stored).strip()
        return None

    async def _park_muted(self, delivery: OutboxDelivery, mute_end: float) -> bool:
        """Defer a delivery while muted, or mark ``'expired'`` if older than max hours.

        Returns ``True`` when deferred, ``False`` when expired (never dead-lettered).
        """
        max_age = float(self._cfg.cs2_mute_defer_max_hours) * 3600.0
        if time.time() - delivery.created_at > max_age:
            await self._storage.outbox.mark_expired(
                delivery.batch_key,
                delivery.target_umo,
                (
                    f"群 {delivery.group_id} 持续禁言超过 "
                    f"{self._cfg.cs2_mute_defer_max_hours:g} 小时，推送已过时"
                ),
                worker_id=self._worker_id,
            )
            logger.info(
                "[cs2.delivery] 群 %s 仍在禁言，推送已过时标记 expired: %s",
                delivery.group_id,
                delivery.batch_key,
            )
            return False

        await self._storage.outbox.defer(
            delivery.batch_key,
            delivery.target_umo,
            mute_end,
            f"muted: 群 {delivery.group_id} 禁言中，等待解禁后投递",
            worker_id=self._worker_id,
        )
        return True

    @staticmethod
    def _prepare_send_args(
        batch: OutboxBatch | None,
        payload: bytes,
        mentions: tuple[int, ...],
    ) -> tuple[bytes, str, list[str]]:
        """Build fresh per-send immutable payload bytes, caption text, and mention list."""
        mention_list = [str(qq) for qq in mentions if int(qq) > 0]
        caption = (batch.caption or "") if batch is not None else ""
        payload_kind = batch.payload_kind if batch is not None else "image"
        if payload_kind == "text":
            text_body = payload.decode("utf-8", errors="replace")
            if caption.strip() and caption.strip() != text_body.strip():
                combined = f"{text_body}\n{caption}"
            else:
                combined = text_body
            return b"", combined, mention_list
        # Pass fresh bytes slice/copy and never cache mutable message component objects.
        return bytes(bytearray(payload)), caption, mention_list

    async def run_once(self, *, limit: int = 100) -> DeliveryRun:
        """Claim and process one unified batch across all 6 outbox kinds."""
        deliveries = await self._storage.outbox.claim_due(
            self._worker_id,
            lease_seconds=self._lease_seconds,
            limit=limit,
        )
        if not deliveries:
            return DeliveryRun()

        # Runtime/platform disconnected: defer cleanly without burning attempts.
        if self._send_fn is None:
            retry_at = time.time() + float(self._cfg.cs2_delivery_retry_base_seconds)
            for delivery in deliveries:
                await self._storage.outbox.defer(
                    delivery.batch_key,
                    delivery.target_umo,
                    retry_at,
                    "platform runtime disconnected: send_fn unavailable",
                    worker_id=self._worker_id,
                )
            return DeliveryRun(claimed=len(deliveries), deferred=len(deliveries))

        sent = retried = deferred = dead = expired = cancelled = unsubscribed = 0
        muted_this_run: set[int] = set()
        missing_umo_warned: set[int] = set()

        has_match_kinds = any(d.kind != "news" for d in deliveries)
        has_news_kind = any(d.kind == "news" for d in deliveries)
        active_groups: set[int] = (
            await self._storage.subs.get_subscriptions() if has_match_kinds else set()
        )
        active_news_umos: set[str] = (
            set(await self._storage.catalog.news_subscribers()) if has_news_kind else set()
        )

        batches: dict[str, OutboxBatch | None] = {}
        payloads: dict[str, bytes | None] = {}
        payload_errors: dict[str, str] = {}

        lease_refreshed_at = time.monotonic()
        lease_refresh_interval = self._lease_seconds * 0.4

        for delivery in deliveries:
            now_mono = time.monotonic()
            if now_mono - lease_refreshed_at >= lease_refresh_interval:
                try:
                    await self._storage.outbox.refresh_claims(
                        self._worker_id,
                        self._lease_seconds,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2.delivery] 续租 outbox lease 失败: %s", exc)
                lease_refreshed_at = now_mono

            # 1) Active subscriber check — CANCEL stale rows, NEVER release_claim()!
            if delivery.kind == "news":
                is_active = delivery.target_umo in active_news_umos
                cancel_reason = "news subscription inactive"
            else:
                is_active = delivery.group_id in active_groups
                cancel_reason = "group subscription inactive"

            if not is_active:
                updated_cancel = await self._storage.outbox.cancel_delivery(
                    delivery.batch_key,
                    delivery.target_umo,
                    reason=cancel_reason,
                    worker_id=self._worker_id,
                )
                if updated_cancel is not None:
                    cancelled += 1
                continue

            # 2) OneBot mute backoff check (skip disk read while group is muted).
            mute_end = self.muted_until(delivery.group_id) if delivery.group_id > 0 else 0.0
            if mute_end:
                if await self._park_muted(delivery, mute_end):
                    deferred += 1
                else:
                    expired += 1
                continue

            # 3) Load batch metadata + payload bytes (cached per batch_key within this pass).
            bk = delivery.batch_key
            if bk not in payloads:
                try:
                    batches[bk] = await self._storage.outbox.get_batch(bk)
                    payloads[bk] = await self._storage.outbox.get_payload(bk)
                except Exception as exc:  # noqa: BLE001
                    payloads[bk] = None
                    payload_errors[bk] = f"outbox payload unreadable: {exc}"[:1000]

            payload = payloads[bk]
            if not payload:
                if bk in payload_errors:
                    updated_dead = await self._storage.outbox.mark_failed(
                        bk,
                        delivery.target_umo,
                        payload_errors[bk],
                        dead=True,
                        worker_id=self._worker_id,
                    )
                    if updated_dead is not None:
                        dead += 1
                    continue
                await self._storage.outbox.defer(
                    bk,
                    delivery.target_umo,
                    time.time() + 60.0,
                    "outbox payload missing",
                    worker_id=self._worker_id,
                )
                deferred += 1
                continue

            # 4) Resolve target UMO with bounded max age cap + warning log.
            send_umo = await self._resolve_send_umo(delivery)
            if not send_umo:
                now_ts = time.time()
                max_missing_age = self._missing_umo_max_hours * 3600.0
                if now_ts - delivery.created_at > max_missing_age:
                    logger.warning(
                        "[cs2.delivery] 群 %s 缺少 UMO 超过 %g 小时，过期放弃投递: %s",
                        delivery.group_id,
                        self._missing_umo_max_hours,
                        bk,
                    )
                    await self._storage.outbox.mark_expired(
                        bk,
                        delivery.target_umo,
                        (
                            f"unified_msg_origin missing for > "
                            f"{self._missing_umo_max_hours:g} hours"
                        ),
                        worker_id=self._worker_id,
                    )
                    expired += 1
                    continue

                if delivery.group_id not in missing_umo_warned:
                    missing_umo_warned.add(delivery.group_id)
                    logger.warning(
                        "[cs2.delivery] 群 %s 缺少 unified_msg_origin，暂缓投递"
                        "（等待群内消息触发记录）: %s",
                        delivery.group_id,
                        bk,
                    )
                await self._storage.outbox.defer(
                    bk,
                    delivery.target_umo,
                    now_ts + max(60.0, float(self._cfg.cs2_delivery_retry_base_seconds)),
                    "unified_msg_origin unavailable; waiting for a group message",
                    worker_id=self._worker_id,
                )
                deferred += 1
                continue

            # 5) Send fresh payload bytes with hard asyncio.wait_for timeout protection.
            send_payload, send_caption, mention_list = self._prepare_send_args(
                batches.get(bk),
                payload,
                delivery.mentions,
            )
            try:
                sent_ok = await asyncio.wait_for(
                    self._send_fn(send_umo, send_payload, send_caption, mention_list),
                    timeout=self._send_timeout,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                failure_kind = classify_send_failure(exc)
                err_text = (str(exc).strip() or type(exc).__name__)[:1000]

                if failure_kind == "permanent_group":
                    removed = await drop_unreachable_subscription(
                        self._storage,
                        delivery.group_id,
                        target_umo=delivery.target_umo,
                        resolved_umo=send_umo,
                        reason=f"投递永久失败 {bk}: {err_text}",
                    )
                    if removed:
                        unsubscribed += 1
                    else:
                        # Ensure the claimed row itself is terminated even if already unsubscribed.
                        await self._storage.outbox.cancel_delivery(
                            bk,
                            delivery.target_umo,
                            reason=f"投递永久失败 {bk}: {err_text}",
                            worker_id=self._worker_id,
                        )
                    # Evict from current batch's active sets so remaining items stop immediately.
                    if delivery.group_id > 0:
                        active_groups.discard(delivery.group_id)
                        active_news_umos = {
                            u
                            for u in active_news_umos
                            if u != delivery.target_umo
                            and group_id_from_umo(u) != delivery.group_id
                        }
                    else:
                        active_news_umos.discard(delivery.target_umo)
                    continue

                if failure_kind == "temporary_group" and delivery.group_id > 0:
                    mute_end = self.note_group_muted(delivery.group_id)
                    if delivery.group_id not in muted_this_run:
                        muted_this_run.add(delivery.group_id)
                        logger.info(
                            "[cs2.delivery] 群 %s 处于禁言中，暂停推送 %d 分钟（解禁会提前恢复）",
                            delivery.group_id,
                            self._cfg.cs2_mute_backoff_minutes,
                        )
                    if await self._park_muted(delivery, mute_end):
                        deferred += 1
                    else:
                        expired += 1
                    continue

                if failure_kind == "disconnected":
                    now_ts = time.time()
                    max_disc_age = max(
                        float(self._cfg.cs2_mute_defer_max_hours) * 3600.0,
                        12.0 * 3600.0,
                    )
                    if now_ts - delivery.created_at > max_disc_age:
                        logger.warning(
                            "[cs2.delivery] 平台断连超过 %g 小时，过期放弃旧投递防恢复刷屏: %s -> %s",
                            max_disc_age / 3600.0,
                            bk,
                            send_umo,
                        )
                        await self._storage.outbox.mark_expired(
                            bk,
                            delivery.target_umo,
                            f"platform disconnected for > {max_disc_age / 3600.0:g} hours: {err_text}"[:1000],
                            worker_id=self._worker_id,
                        )
                        expired += 1
                        continue
                    logger.warning(
                        "[cs2.delivery] 平台会话暂不可用，顺延投递不消耗重试次数: %s -> %s (%s)",
                        bk,
                        send_umo,
                        err_text[:200],
                    )
                    await self._storage.outbox.defer(
                        bk,
                        delivery.target_umo,
                        now_ts + max(60.0, float(self._cfg.cs2_delivery_retry_base_seconds)),
                        f"platform disconnected: {err_text}"[:1000],
                        worker_id=self._worker_id,
                    )
                    deferred += 1
                    continue

                if failure_kind == "ambiguous":
                    logger.warning(
                        "[cs2.delivery] 投递结果未知（发送超时），按 at-most-once 收口: %s -> %s: %s",
                        bk,
                        send_umo,
                        err_text[:200],
                    )
                    updated_ambig = await self._storage.outbox.mark_sent(
                        bk,
                        delivery.target_umo,
                        worker_id=self._worker_id,
                    )
                    if updated_ambig is not None:
                        sent += 1
                    continue

                # transient failure: exponential backoff + bounded retry attempts.
                delay = float(self._cfg.cs2_delivery_retry_base_seconds) * (
                    2 ** min(delivery.attempts, 8)
                )
                updated_fail = await self._storage.outbox.mark_failed(
                    bk,
                    delivery.target_umo,
                    err_text,
                    next_retry_at=time.time() + delay,
                    max_attempts=self._cfg.cs2_delivery_max_attempts,
                    worker_id=self._worker_id,
                )
                if updated_fail is not None and updated_fail.status == "dead":
                    dead += 1
                    logger.error(
                        "[cs2.delivery] 投递进入死信: %s -> %s: %s",
                        bk,
                        send_umo,
                        err_text[:200],
                    )
                else:
                    retried += 1
            else:
                if sent_ok is False:
                    logger.warning(
                        "[cs2.delivery] send_fn 返回 False（平台暂断连），顺延不消耗重试次数: %s -> %s",
                        bk,
                        send_umo,
                    )
                    await self._storage.outbox.defer(
                        bk,
                        delivery.target_umo,
                        time.time() + float(self._cfg.cs2_delivery_retry_base_seconds),
                        "platform session temporarily disconnected (send_fn returned False)",
                        worker_id=self._worker_id,
                    )
                    deferred += 1
                    continue

                updated_sent = await self._storage.outbox.mark_sent(
                    bk,
                    delivery.target_umo,
                    worker_id=self._worker_id,
                )
                if updated_sent is not None:
                    sent += 1

        run = DeliveryRun(
            claimed=len(deliveries),
            sent=sent,
            retried=retried,
            deferred=deferred,
            dead=dead,
            expired=expired,
            cancelled=cancelled,
            unsubscribed=unsubscribed,
        )
        if run.dead > 0:
            await self._invoke_alert(
                f"⚠️ cs2_results 新增 {run.dead} 条投递死信，请检查 /cs2 状态"
            )
        return run

    async def _wait_for_wakeup(
        self,
        timeout_seconds: float,
        stop_event: asyncio.Event | None,
    ) -> None:
        """Sleep until ``wakeup_event`` fires, stop is requested, or fallback timeout elapses."""
        if timeout_seconds <= 0:
            await asyncio.sleep(0)
            return

        wakeup = self._storage.outbox.wakeup_event
        if wakeup.is_set() or self._stop_event.is_set():
            return
        if stop_event is not None and stop_event.is_set():
            return

        waiters: list[asyncio.Task[Any]] = [
            asyncio.create_task(wakeup.wait()),
            asyncio.create_task(self._stop_event.wait()),
        ]
        if stop_event is not None:
            waiters.append(asyncio.create_task(stop_event.wait()))

        try:
            _done, pending = await asyncio.wait(
                waiters,
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for task in waiters:
                task.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            raise

    async def run_loop(
        self,
        *,
        limit: int = 50,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Event-driven consumer loop sleeping on ``storage.outbox.wakeup_event``."""
        self._stop_event.clear()
        fallback_wait = max(float(self._cfg.cs2_delivery_poll_seconds), DEFAULT_IDLE_WAKE_FLOOR)

        try:
            while not self._stop_event.is_set() and (
                stop_event is None or not stop_event.is_set()
            ):
                # Clear wakeup BEFORE claiming so enqueues arriving mid-pass are never lost.
                self._storage.outbox.wakeup_event.clear()
                try:
                    result = await self.run_once(limit=limit)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.exception("[cs2.delivery] outbox 消费异常，10 秒后重试: %s", exc)
                    await self._wait_for_wakeup(10.0, stop_event)
                    continue

                if self._stop_event.is_set() or (stop_event is not None and stop_event.is_set()):
                    break

                # If a full batch made progress, drain remaining immediate work right away.
                progressed = (
                    result.sent
                    + result.cancelled
                    + result.dead
                    + result.expired
                    + result.unsubscribed
                )
                if result.claimed >= limit and progressed > 0:
                    await asyncio.sleep(0.05)
                    continue

                if self._storage.outbox.wakeup_event.is_set():
                    continue

                # Compute exact sleep until the next retry/mute timer, bounded by fallback_wait.
                wait_for = fallback_wait
                try:
                    next_due = await self._storage.outbox.next_due_at()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[cs2.delivery] 查询 next_due_at 失败: %s", exc)
                    next_due = None

                if next_due is not None:
                    delta = next_due - time.time()
                    if delta <= 0:
                        wait_for = 0.05 if result.claimed == 0 else 0.1
                    else:
                        wait_for = min(delta, fallback_wait)

                await self._wait_for_wakeup(wait_for, stop_event)
        finally:
            try:
                await self.release_claims()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.delivery] 释放 outbox lease 失败: %s", exc)


__all__ = [
    "DEFAULT_IDLE_WAKE_FLOOR",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_MISSING_UMO_MAX_HOURS",
    "DEFAULT_SEND_TIMEOUT",
    "AlertFn",
    "DeliveryRun",
    "DeliveryWorker",
    "GroupOriginResolver",
    "SendFailureKind",
    "SendFn",
    "classify_send_failure",
    "drop_unreachable_subscription",
]
