"""Unit and integration tests for v2.0 DeliveryWorker and NewsService."""

from __future__ import annotations

import asyncio
import enum
import logging
import socket
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.config import Config
from core.domain.models import CN_TZ, NewsItem, TranslatedNews
from core.scraper.http_client import ConditionalTextResult
from core.services.delivery import (
    DeliveryWorker,
    classify_send_failure,
)
from core.services.news_service import (
    NewsService,
    normalize_utc,
    select_chat_provider_id,
    truncate_description,
)
from core.storage import StorageBundle, group_target_umo, make_batch_key

FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class _ProviderTypeEnum(enum.Enum):
    CHAT_COMPLETION = "chat_completion"
    EMBEDDING = "embedding"
    TTS = "text_to_speech"
    STT = "speech_to_text"
    RERANK = "rerank"


_ClientConnectorError = type("ClientConnectorError", (Exception,), {})
_ApiNotAvailable = type("ApiNotAvailable", (Exception,), {})


class _FakeRenderer:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    async def render(self, html: str, **kwargs: Any) -> bytes:
        self.calls.append(html)
        if self.fail:
            raise RuntimeError("renderer crashed")
        return FAKE_PNG


class _FakeFetcher:
    def __init__(
        self,
        responses: list[ConditionalTextResult],
        *,
        delay: float = 0.0,
    ) -> None:
        self._responses = list(responses)
        self.fetch_calls: list[dict[str, Any]] = []
        self.image_calls: list[str] = []
        self.delay = delay
        self.closed = False

    async def fetch_conditional_text(
        self,
        url: str,
        *,
        accept: str = "",
        etag: str = "",
        last_modified: str = "",
        priority: str = "scan",
        allow_fallback: bool = True,
    ) -> ConditionalTextResult:
        self.fetch_calls.append(
            {
                "url": url,
                "etag": etag,
                "last_modified": last_modified,
                "priority": priority,
            }
        )
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]

    async def fetch_bytes(
        self,
        url: str,
        *,
        accept: str = "",
        priority: str = "warm",
    ) -> bytes | None:
        self.image_calls.append(url)
        if "blocked-host.example" in url:
            raise ValueError("blocked disallowed URL")
        return FAKE_PNG


def _make_rss(entries: list[tuple[str, str, str, datetime | None, str]]) -> str:
    items_xml: list[str] = []
    for guid, title, desc, pub, img in entries:
        pub_tag = (
            "<pubDate>"
            f"{pub.astimezone(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S +0000')}"
            "</pubDate>"
            if pub is not None
            else ""
        )
        media_tag = f'<media:content url="{img}" />' if img else ""
        items_xml.append(
            f"<item><guid>{guid}</guid><title>{title}</title>"
            f"<description>{desc}</description>"
            f"<link>https://www.hltv.org/news/{guid}</link>"
            f"{pub_tag}{media_tag}</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">'
        f"<channel><title>HLTV</title>{''.join(items_xml)}</channel></rss>"
    )


# ———————————————————— DeliveryWorker Tests ————————————————————


def test_classify_send_failure_boundaries_and_error_kinds() -> None:
    # Word-boundary guard: substrings containing "mute"/"ban" must NOT match temporary_group.
    for benign in (
        RuntimeError("compute pipeline failed"),
        ValueError("immutable mapping error"),
        RuntimeError("commute step failed"),
        RuntimeError("permute tensor error"),
        RuntimeError("banner image missing"),
        RuntimeError("bandwidth quota hit"),
        RuntimeError("unmute API error"),
    ):
        assert classify_send_failure(benign) == "transient"

    # Real mute / ban / NT result 120 markers -> temporary_group.
    for muted in (
        RuntimeError("group is muted"),
        RuntimeError("bot mute active"),
        RuntimeError("err_group_muted"),
        RuntimeError("account banned"),
        RuntimeError("ban applied"),
        RuntimeError("shut up error"),
        RuntimeError("全员禁言"),
        RuntimeError("机器人被禁言"),
        RuntimeError('EventRet {"result": 120, "errMsg": ""}'),
    ):
        assert classify_send_failure(muted) == "temporary_group"

    # Pre-send connection / DNS / OSError failures -> transient (NEVER ambiguous!).
    for pre_send in (
        ConnectionError("connection dropped"),
        ConnectionRefusedError("Connection refused"),
        ConnectionResetError("Connection reset by peer"),
        socket.gaierror("getaddrinfo failed"),
        OSError("Network is unreachable"),
        OSError("Connect call failed: timed out"),
        _ClientConnectorError("Cannot connect to host 127.0.0.1:3000"),
        TimeoutError("Cannot connect to host 127.0.0.1:3000"),
        RuntimeError("DNS resolution timeout"),
    ):
        assert classify_send_failure(pre_send) == "transient"

    # Post-send confirmation timeout -> ambiguous (at-most-once).
    for ambig in (
        TimeoutError("sendMsg timeout"),
        asyncio.TimeoutError(),
        RuntimeError("WebSocket 超时"),
    ):
        assert classify_send_failure(ambig) == "ambiguous"

    # Permanent group errors.
    for perm in (
        RuntimeError("群不存在"),
        RuntimeError("群已解散"),
        RuntimeError("已被踢出该群"),
        RuntimeError("group not found"),
        RuntimeError("bot kicked from room"),
    ):
        assert classify_send_failure(perm) == "permanent_group"

    # Temporary platform / session disconnection.
    for disc in (
        RuntimeError("AstrBot could not find the target platform session"),
        RuntimeError("runtime disconnected"),
        _ApiNotAvailable(),  # aiocqhttp.exceptions.ApiNotAvailable with empty message
        RuntimeError("ApiNotAvailable"),
        RuntimeError("WebSocket is not connected"),
    ):
        assert classify_send_failure(disc) == "disconnected"


def test_delivery_unified_all_six_kinds_and_text_fallback(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_delivery_max_attempts=3, cs2_delivery_retry_base_seconds=1)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(1001)
            await storage.subs.set_group_origin(1001, "aiocqhttp:GroupMessage:1001")
            await storage.catalog.news_subscribe("aiocqhttp:GroupMessage:1001")

            for kind in ("map", "start", "morning", "finale", "major_stage"):
                await storage.outbox.prepare_and_commit_batch(
                    make_batch_key(kind, "e1", "s1"),
                    kind,  # type: ignore[arg-type]
                    FAKE_PNG,
                    [1001],
                    caption=f"cap-{kind}",
                    mentions={1001: [111, 222]},
                )
            await storage.outbox.prepare_and_commit_batch(
                make_batch_key("news", "text-1"),
                "news",
                "纯文本资讯内容".encode(),
                ["aiocqhttp:GroupMessage:1001"],
                payload_kind="text",
                mentions={"aiocqhttp:GroupMessage:1001": [333]},
            )

            seen_calls: list[tuple[str, bytes, str, list[str]]] = []

            async def send_fn(
                umo: str,
                payload: bytes,
                caption: str,
                mentions: list[str],
            ) -> bool:
                seen_calls.append((umo, payload, caption, mentions))
                return True

            worker = DeliveryWorker(cfg, storage, send_fn)
            run = await worker.run_once(limit=50)
            assert run.claimed == 6
            assert run.sent == 6
            assert run.dead == 0
            assert len(seen_calls) == 6

            text_calls = [c for c in seen_calls if c[1] == b""]
            img_calls = [c for c in seen_calls if c[1] == FAKE_PNG]
            assert len(text_calls) == 1
            assert text_calls[0][2] == "纯文本资讯内容"
            assert text_calls[0][3] == ["333"]
            assert len(img_calls) == 5
            assert all(c[3] == ["111", "222"] for c in img_calls)
            assert all(isinstance(m, str) for c in seen_calls for m in c[3])

    asyncio.run(_run())


def test_delivery_cancels_unsubscribed_preventing_busyspin(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config()
        async with StorageBundle(tmp_path) as storage:
            bk_map = make_batch_key("map", "m1", "mirage")
            bk_news = make_batch_key("news", "n1")
            await storage.outbox.prepare_and_commit_batch(bk_map, "map", FAKE_PNG, [2001])
            await storage.outbox.prepare_and_commit_batch(
                bk_news,
                "news",
                FAKE_PNG,
                ["aiocqhttp:GroupMessage:2002"],
            )

            send_count = 0

            async def send_fn(*args: Any) -> bool:
                nonlocal send_count
                send_count += 1
                return True

            worker = DeliveryWorker(cfg, storage, send_fn)
            run1 = await worker.run_once()
            assert run1.claimed == 2
            assert run1.cancelled == 2
            assert send_count == 0

            d_map = await storage.outbox.get_delivery(bk_map, group_target_umo(2001))
            d_news = await storage.outbox.get_delivery(bk_news, "aiocqhttp:GroupMessage:2002")
            assert d_map is not None and d_map.status == "cancelled"
            assert d_news is not None and d_news.status == "cancelled"

            # Subsequent poll must claim 0 rows (no 200ms release_claim busy-spin).
            run2 = await worker.run_once()
            assert run2.claimed == 0

    asyncio.run(_run())


def test_delivery_clear_group_mute_wakes_deferred_rows_immediately(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_mute_backoff_minutes=15, cs2_mute_defer_max_hours=6.0)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(3001)
            await storage.subs.set_group_origin(3001, "aiocqhttp:GroupMessage:3001")
            bk = make_batch_key("map", "m2", "nuke")
            await storage.outbox.prepare_and_commit_batch(bk, "map", FAKE_PNG, [3001])

            muted_flag = True

            async def send_fn(*args: Any) -> bool:
                if muted_flag:
                    raise RuntimeError('{"result": 120, "errMsg": ""}')
                return True

            worker = DeliveryWorker(cfg, storage, send_fn)
            r1 = await worker.run_once()
            assert r1.deferred == 1
            assert r1.dead == 0

            row = await storage.outbox.get_delivery(bk, group_target_umo(3001))
            assert row is not None
            assert row.status == "retry"
            assert row.attempts == 0
            assert row.next_retry_at is not None and row.next_retry_at > time.time() + 60.0

            # Clear mute: clears in-memory mute, resets SQLite next_retry_at, sets wakeup_event.
            storage.outbox.wakeup_event.clear()
            muted_flag = False
            assert await worker.clear_group_mute(3001) is True
            assert storage.outbox.wakeup_event.is_set()

            r2 = await worker.run_once()
            assert r2.sent == 1
            assert r2.dead == 0

    asyncio.run(_run())


def test_delivery_send_timeout_and_lease_refresh(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config()
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(3101)
            await storage.subs.subscribe(3102)
            await storage.subs.set_group_origin(3101, "aiocqhttp:GroupMessage:3101")
            await storage.subs.set_group_origin(3102, "aiocqhttp:GroupMessage:3102")

            await storage.outbox.prepare_and_commit_batch(
                make_batch_key("map", "t1", "ancient"),
                "map",
                FAKE_PNG,
                [3101, 3102],
            )

            delivered_to: list[str] = []

            async def send_fn(
                umo: str,
                payload: bytes,
                caption: str,
                mentions: list[str],
            ) -> bool:
                if umo.endswith("3101"):
                    await asyncio.sleep(3.0)
                delivered_to.append(umo)
                return True

            worker = DeliveryWorker(cfg, storage, send_fn, send_timeout=0.08)
            t0 = time.monotonic()
            run = await worker.run_once(limit=10)
            elapsed = time.monotonic() - t0

            assert elapsed < 1.0
            assert run.claimed == 2
            assert run.sent == 2  # 3101 ambiguous timeout -> sent; 3102 succeeded normally
            assert delivered_to == ["aiocqhttp:GroupMessage:3102"]

            # Lease refresh on long batches.
            for idx in range(3):
                await storage.outbox.prepare_and_commit_batch(
                    make_batch_key("map", f"lease-{idx}", "m1"),
                    "map",
                    FAKE_PNG,
                    [3102],
                )

            refreshes: list[float] = []
            orig_refresh = storage.outbox.refresh_claims

            async def spy_refresh(wid: str, lease_s: float, *, now: float | None = None) -> int:
                refreshes.append(lease_s)
                return await orig_refresh(wid, lease_s, now=now)

            storage.outbox.refresh_claims = spy_refresh  # type: ignore[method-assign]

            async def slow_ok(*args: Any) -> bool:
                await asyncio.sleep(0.22)
                return True

            w_lease = DeliveryWorker(cfg, storage, slow_ok, lease_seconds=1.0)
            r_lease = await w_lease.run_once(limit=10)
            assert r_lease.sent == 3
            assert len(refreshes) >= 1

    asyncio.run(_run())


def test_delivery_disconnected_defers_without_burning_attempts(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_delivery_max_attempts=2, cs2_delivery_retry_base_seconds=1)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(3201)
            await storage.subs.set_group_origin(3201, "aiocqhttp:GroupMessage:3201")
            bk = make_batch_key("map", "disc-1", "m1")
            await storage.outbox.prepare_and_commit_batch(bk, "map", FAKE_PNG, [3201])

            alerts: list[str] = []

            # Case 1: send_fn is None (runtime disconnected).
            w_none = DeliveryWorker(cfg, storage, None, alert_fn=alerts.append)
            r_none = await w_none.run_once()
            assert r_none.deferred == 1 and r_none.dead == 0 and not alerts

            # Make immediately due again.
            await storage.db.write(
                lambda conn: conn.execute(
                    "UPDATE outbox_deliveries SET next_retry_at = ? WHERE batch_key = ?",
                    (time.time() - 1.0, bk),
                )
            )

            # Case 2: send_fn returns False (platform session temporarily missing).
            async def send_false(*args: Any) -> bool:
                return False

            w_false = DeliveryWorker(cfg, storage, send_false, alert_fn=alerts.append)
            r_false = await w_false.run_once()
            assert r_false.deferred == 1 and r_false.retried == 0 and r_false.dead == 0

            await storage.db.write(
                lambda conn: conn.execute(
                    "UPDATE outbox_deliveries SET next_retry_at = ? WHERE batch_key = ?",
                    (time.time() - 1.0, bk),
                )
            )

            # Case 3: runtime disconnected exception & aiocqhttp ApiNotAvailable().
            async def send_disc(*args: Any) -> bool:
                raise _ApiNotAvailable()

            w_disc = DeliveryWorker(cfg, storage, send_disc, alert_fn=alerts.append)
            r_disc = await w_disc.run_once()
            assert r_disc.deferred == 1 and r_disc.dead == 0 and not alerts

            row = await storage.outbox.get_delivery(bk, group_target_umo(3201))
            assert row is not None
            assert row.attempts == 0
            assert row.status == "retry"

            # Case 4: Prolonged disconnect (>12h) expires stale delivery instead of infinite retry/spam.
            old_ts = time.time() - 13 * 3600.0
            await storage.db.write(
                lambda conn: conn.execute(
                    "UPDATE outbox_deliveries SET created_at = ?, next_retry_at = ? "
                    "WHERE batch_key = ?",
                    (old_ts, time.time() - 1.0, bk),
                )
            )
            r_exp = await w_disc.run_once()
            assert r_exp.expired == 1 and r_exp.dead == 0 and not alerts
            row_exp = await storage.outbox.get_delivery(bk, group_target_umo(3201))
            assert row_exp is not None and row_exp.status == "expired"

    asyncio.run(_run())


def test_delivery_permanent_group_atomic_unsub_and_batch_eviction(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config()
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(4001)
            await storage.subs.set_group_origin(4001, "aiocqhttp:GroupMessage:4001")
            await storage.catalog.news_subscribe("aiocqhttp:GroupMessage:4001")
            await storage.subs.add_target(4001, 9001, "team", "vitality", "Vitality")

            bk_map = make_batch_key("map", "m10", "dust2")
            bk_start = make_batch_key("start", "m11", "start")
            bk_news = make_batch_key("news", "news10")
            await storage.outbox.prepare_and_commit_batch(bk_map, "map", FAKE_PNG, [4001])
            await storage.outbox.prepare_and_commit_batch(bk_start, "start", FAKE_PNG, [4001])
            await storage.outbox.prepare_and_commit_batch(
                bk_news,
                "news",
                FAKE_PNG,
                ["aiocqhttp:GroupMessage:4001"],
            )

            send_attempts = 0

            async def send_kicked(*args: Any) -> bool:
                nonlocal send_attempts
                send_attempts += 1
                raise RuntimeError("群不存在 (bot kicked)")

            worker = DeliveryWorker(cfg, storage, send_kicked)
            run = await worker.run_once()
            # Evicted from active batch immediately: send_fn invoked ONLY ONCE across all 3 items.
            assert send_attempts == 1
            assert run.unsubscribed == 1
            assert run.dead == 0

            assert 4001 not in await storage.subs.get_subscriptions()
            assert "aiocqhttp:GroupMessage:4001" not in await storage.catalog.news_subscribers()
            assert await storage.subs.list_targets(4001) == []

            for bk, target in (
                (bk_map, group_target_umo(4001)),
                (bk_start, group_target_umo(4001)),
                (bk_news, "aiocqhttp:GroupMessage:4001"),
            ):
                row = await storage.outbox.get_delivery(bk, target)
                assert row is not None and row.status == "cancelled"

    asyncio.run(_run())


def test_delivery_mute_expiry_marks_expired_never_dead_and_transient_alerts(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(
            cs2_mute_backoff_minutes=15,
            cs2_mute_defer_max_hours=1.0,
            cs2_delivery_max_attempts=2,
            cs2_delivery_retry_base_seconds=1,
        )
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(4101)
            await storage.subs.set_group_origin(4101, "aiocqhttp:GroupMessage:4101")
            alerts: list[str] = []

            # 1) Mute expiry marks status='expired' (NOT 'dead'), no alert, replay_dead skips it.
            bk_muted = make_batch_key("map", "old-muted", "inferno")
            await storage.outbox.prepare_and_commit_batch(bk_muted, "map", FAKE_PNG, [4101])
            await storage.db.write(
                lambda conn: conn.execute(
                    "UPDATE outbox_deliveries SET created_at = ? WHERE batch_key = ?",
                    (time.time() - 7200.0, bk_muted),
                )
            )

            async def send_ok(*args: Any) -> bool:
                return True

            worker = DeliveryWorker(cfg, storage, send_ok, alert_fn=alerts.append)
            worker.note_group_muted(4101, seconds=600)
            r_exp = await worker.run_once()
            assert r_exp.expired == 1
            assert r_exp.dead == 0
            assert not alerts

            row_exp = await storage.outbox.get_delivery(bk_muted, group_target_umo(4101))
            assert row_exp is not None and row_exp.status == "expired"
            assert await storage.outbox.replay_dead() == 0

            # 2) Real transient error exhausting max_attempts -> 'dead' + alerts!
            await worker.clear_group_mute(4101)
            bk_dead = make_batch_key("map", "transient-dead", "mirage")
            await storage.outbox.prepare_and_commit_batch(bk_dead, "map", FAKE_PNG, [4101])

            async def send_conn_err(*args: Any) -> bool:
                raise ConnectionRefusedError("napcat unreachable")

            w_dead = DeliveryWorker(cfg, storage, send_conn_err, alert_fn=alerts.append)
            r1 = await w_dead.run_once()
            assert r1.retried == 1 and r1.dead == 0 and not alerts
            await storage.db.write(
                lambda conn: conn.execute(
                    "UPDATE outbox_deliveries SET next_retry_at = ? WHERE batch_key = ?",
                    (time.time() - 1.0, bk_dead),
                )
            )
            r2 = await w_dead.run_once()
            assert r2.dead == 1 and len(alerts) == 1
            row_dead = await storage.outbox.get_delivery(bk_dead, group_target_umo(4101))
            assert row_dead is not None and row_dead.status == "dead"

    asyncio.run(_run())


def test_delivery_missing_umo_warns_and_expires_after_cap(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _run() -> None:
        cfg = Config()
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(4201)  # Intentionally no stored UMO.
            bk_fresh = make_batch_key("map", "noumo-fresh", "m1")
            bk_stale = make_batch_key("map", "noumo-stale", "m1")
            await storage.outbox.prepare_and_commit_batch(bk_fresh, "map", FAKE_PNG, [4201])
            await storage.outbox.prepare_and_commit_batch(bk_stale, "map", FAKE_PNG, [4201])
            await storage.db.write(
                lambda conn: conn.execute(
                    "UPDATE outbox_deliveries SET created_at = ? WHERE batch_key = ?",
                    (time.time() - 3600.0 * 25.0, bk_stale),
                )
            )

            async def send_ok(*args: Any) -> bool:
                return True

            worker = DeliveryWorker(cfg, storage, send_ok, missing_umo_max_hours=24.0)
            with caplog.at_level(logging.WARNING, logger="cs2_results.services.delivery"):
                run = await worker.run_once()

            assert run.deferred == 1
            assert run.expired == 1
            assert run.dead == 0
            assert any("缺少" in rec.message for rec in caplog.records)

            d_fresh = await storage.outbox.get_delivery(bk_fresh, group_target_umo(4201))
            d_stale = await storage.outbox.get_delivery(bk_stale, group_target_umo(4201))
            assert d_fresh is not None and d_fresh.status == "retry"
            assert d_stale is not None and d_stale.status == "expired"

    asyncio.run(_run())


def test_delivery_run_loop_event_driven_wakeup(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_delivery_poll_seconds=2.0)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(4301)
            await storage.subs.set_group_origin(4301, "aiocqhttp:GroupMessage:4301")

            delivered: list[str] = []

            async def send_track(
                umo: str,
                payload: bytes,
                caption: str,
                mentions: list[str],
            ) -> bool:
                delivered.append(caption)
                return True

            worker = DeliveryWorker(cfg, storage, send_track)
            task = asyncio.create_task(worker.run_loop(limit=10))
            try:
                await asyncio.sleep(0.06)
                t_enqueue = time.monotonic()
                await storage.outbox.prepare_and_commit_batch(
                    make_batch_key("map", "ev-wake", "m1"),
                    "map",
                    FAKE_PNG,
                    [4301],
                    caption="instant-wake",
                )
                for _ in range(40):
                    if delivered:
                        break
                    await asyncio.sleep(0.02)
                latency = time.monotonic() - t_enqueue
                assert delivered == ["instant-wake"]
                assert latency < 0.5
            finally:
                worker.stop()
                await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run())


# ———————————————————— NewsService Tests ————————————————————


def test_news_select_chat_provider_id_list_and_dict_meta() -> None:
    p_embed = SimpleNamespace(meta=lambda: SimpleNamespace(id="emb-1", type="embedding"))
    p_tts = SimpleNamespace(meta=lambda: SimpleNamespace(id="tts-1", type=_ProviderTypeEnum.TTS))
    p_stt = SimpleNamespace(meta=lambda: SimpleNamespace(id="stt-1", type=_ProviderTypeEnum.STT))
    p_rerank = SimpleNamespace(meta=lambda: SimpleNamespace(id="rr-1", type="rerank"))
    p_chat = SimpleNamespace(meta=lambda: SimpleNamespace(id="gpt-4o", type="chat"))
    p_chat_attr = SimpleNamespace(
        meta=SimpleNamespace(id="gemini-pro", type=_ProviderTypeEnum.CHAT_COMPLETION)
    )

    # list provider collection with callable meta()
    assert select_chat_provider_id([p_embed, p_tts, p_stt, p_rerank, p_chat]) == "gpt-4o"
    # dict provider collection with callable meta() — v1 bug failed to call meta() here!
    assert (
        select_chat_provider_id(
            {
                "emb-1": p_embed,
                "tts-1": p_tts,
                "stt-1": p_stt,
                "rr-1": p_rerank,
                "gpt-4o": p_chat,
            }
        )
        == "gpt-4o"
    )
    # Only non-chat models -> must return None (never select embedding/TTS/STT/rerank).
    assert select_chat_provider_id({"emb-1": p_embed, "tts-1": p_tts, "rr-1": p_rerank}) is None
    # Non-callable meta attribute + Enum type also works.
    assert select_chat_provider_id({"emb-1": p_embed, "gemini-pro": p_chat_attr}) == "gemini-pro"


def test_news_invalid_xml_does_not_poison_http_cache(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config()
        async with StorageBundle(tmp_path) as storage:
            cf_html = "<html><title>Just a moment...</title><body>Cloudflare</body></html>"
            bad_xml = "<rss><channel><item><title>unclosed"
            good_xml = _make_rss(
                [("g-ok", "Valid Article", "Some desc", datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc), "")]
            )
            fetcher = _FakeFetcher(
                [
                    ConditionalTextResult(text=cf_html, etag='"bad-cf"', last_modified="Mon"),
                    ConditionalTextResult(text=bad_xml, etag='"bad-xml"', last_modified="Tue"),
                    ConditionalTextResult(text=good_xml, etag='"good-1"', last_modified="Wed"),
                    ConditionalTextResult(not_modified=True),
                ]
            )
            svc = NewsService(cfg, storage, fetcher, _FakeRenderer())  # type: ignore[arg-type]

            assert await svc.fetch_items() == []
            assert (await storage.catalog.news_http_cache())["xml"] == ""

            assert await svc.fetch_items() == []
            assert (await storage.catalog.news_http_cache())["etag"] == ""

            items = await svc.fetch_items()
            assert [i.guid for i in items] == ["g-ok"]
            cache = await storage.catalog.news_http_cache()
            assert cache["etag"] == '"good-1"' and "Valid Article" in cache["xml"]

            # 304 Not Modified returns validated cached items cleanly.
            items_304 = await svc.fetch_items()
            assert [i.guid for i in items_304] == ["g-ok"]

    asyncio.run(_run())


def test_news_llm_timeout_truncation_and_english_fallback(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_news_translate=True)
        long_desc = "X" * 3000
        assert len(truncate_description(long_desc, max_chars=1200)) <= 1200

        async with StorageBundle(tmp_path) as storage:
            fetcher = _FakeFetcher([ConditionalTextResult(text="")])
            prompts_seen: list[str] = []

            async def slow_llm(provider_id: str, prompt: str) -> str:
                prompts_seen.append(prompt)
                await asyncio.sleep(2.0)
                return "标题:超时\n总结:不会到达"

            p_embed = SimpleNamespace(meta=lambda: SimpleNamespace(id="emb", type="embedding"))
            p_chat = SimpleNamespace(meta=lambda: SimpleNamespace(id="chat-1", type="chat"))
            svc = NewsService(
                cfg,
                storage,
                fetcher,
                _FakeRenderer(),  # type: ignore[arg-type]
                llm_generate_fn=slow_llm,
                resolve_provider_id_fn=lambda: {"emb": p_embed, "chat-1": p_chat},
                llm_timeout=0.08,
            )
            item = NewsItem(
                guid="g-llm-timeout",
                title="Vitality lift Major trophy",
                description=long_desc,
                link="https://www.hltv.org/news/1",
                pub_time=datetime(2026, 6, 1, 12, 0),
            )
            t0 = time.monotonic()
            res = await svc.translate_item(item)
            assert time.monotonic() - t0 < 1.0
            assert res.translated is False
            assert res.display_title == "Vitality lift Major trophy"
            assert res.display_summary == long_desc
            assert len(prompts_seen) == 1
            assert "X" * 1201 not in prompts_seen[0]
            assert "X" * 1197 + "..." in prompts_seen[0]

            # Valid LLM response with <think> block and Markdown bold parses cleanly.
            async def ok_llm(*, chat_provider_id: str, prompt: str) -> SimpleNamespace:
                assert chat_provider_id == "chat-1"
                return SimpleNamespace(
                    completion_text="<think>thinking...</think>\n**标题：小蜜蜂夺冠**\n**总结：夺得 Major 冠军。**"
                )

            svc_ok = NewsService(
                cfg,
                storage,
                fetcher,
                _FakeRenderer(),  # type: ignore[arg-type]
                llm_generate_fn=ok_llm,
                resolve_provider_id_fn=lambda: "chat-1",
            )
            res_ok = await svc_ok.translate_item(item)
            assert res_ok.translated is True
            assert res_ok.display_title == "小蜜蜂夺冠"
            assert res_ok.display_summary == "夺得 Major 冠军。"

    asyncio.run(_run())


def test_news_naive_and_aware_datetime_safety(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config()
        async with StorageBundle(tmp_path) as storage:
            fetcher = _FakeFetcher([ConditionalTextResult(text="")])
            svc = NewsService(cfg, storage, fetcher, _FakeRenderer())  # type: ignore[arg-type]

            naive = datetime(2026, 6, 1, 10, 0)
            utc_aware = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
            cn_aware = datetime(2026, 6, 1, 19, 0, tzinfo=CN_TZ)  # 11:00 UTC

            assert normalize_utc(naive) == datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
            assert normalize_utc(cn_aware) == datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)
            assert normalize_utc(None) is None

            async def fake_items() -> list[NewsItem]:
                return [
                    NewsItem(guid="a", title="Naive", pub_time=naive),
                    NewsItem(guid="b", title="UTC", pub_time=utc_aware),
                    NewsItem(guid="c", title="CST", pub_time=cn_aware),
                    NewsItem(guid="d", title="None", pub_time=None),
                ]

            svc.fetch_items = fake_items  # type: ignore[method-assign]
            newest = await svc.latest_item()
            assert newest is not None and newest.guid == "b"

    asyncio.run(_run())


def test_news_lock_backlog_now_filter_burst_overflow_mute_cache_and_mentions(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(
            cs2_news_translate=True,
            cs2_news_max_age_hours=2.0,
            cs2_news_max_push_per_poll=2,
            cs2_news_include_image=True,
        )
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(6001)
            await storage.subs.subscribe(6002)
            await storage.subs.set_group_mute(6001, True, "23:00", "08:00")
            await storage.catalog.news_subscribe("aiocqhttp:GroupMessage:6001")
            await storage.catalog.news_subscribe("aiocqhttp:GroupMessage:6002")
            await storage.subs.add_target(6001, 10001, "team", "vitality", "Vitality")
            await storage.subs.add_target(6001, 10002, "player", "8183", "rain")
            await storage.subs.add_target(6002, 20002, "player", "11893", "ZywOo")
            await storage.catalog.news_mark_seen(["seed"], initialized=True)

            # 23:30 CST -> group 6001 is inside 23:00-08:00 quiet hours.
            now_cn = datetime(2026, 6, 15, 23, 30, tzinfo=CN_TZ)
            now_utc = now_cn.astimezone(timezone.utc)
            renderer = _FakeRenderer()

            # 1) Single stale item (len == 1, 5h old) AND two stale items (5h & 4h old):
            #    must ALL expire relative to `now` (NOT `latest_pub`)!
            rss_stale_1 = _make_rss(
                [("stale-one", "Old Single", "Desc", now_utc - timedelta(hours=5), "")]
            )
            rss_stale_2 = _make_rss(
                [
                    ("stale-a", "Old A", "Desc", now_utc - timedelta(hours=5), ""),
                    ("stale-b", "Old B", "Desc", now_utc - timedelta(hours=4), ""),
                ]
            )
            svc_stale = NewsService(
                cfg,
                storage,
                _FakeFetcher(
                    [
                        ConditionalTextResult(text=rss_stale_1),
                        ConditionalTextResult(text=rss_stale_2),
                    ]
                ),
                renderer,  # type: ignore[arg-type]
            )
            assert await svc_stale.check_once(now=now_utc) == []
            assert await storage.catalog.news_is_seen("stale-one") is True
            assert await svc_stale.check_once(now=now_utc) == []
            assert await storage.catalog.news_is_seen("stale-a") is True
            assert await storage.catalog.news_is_seen("stale-b") is True

            # 2) Burst of 4 fresh articles + 1 stale article, tested with concurrent check_once()!
            rss_burst = _make_rss(
                [
                    ("stale-c", "Very Old", "Expired", now_utc - timedelta(hours=3), ""),
                    (
                        "b1",
                        "Vitality announce roster",
                        "Heavy rain outside arena, Spirit Academy win",
                        now_utc - timedelta(minutes=40),
                        "https://img-cdn.hltv.org/gallerypicture/1.jpg",
                    ),
                    (
                        "b2",
                        "ZywOo breaks record",
                        "ZywOo sets new rating record",
                        now_utc - timedelta(minutes=30),
                        "https://img-cdn.hltv.org/gallerypicture/2.jpg",
                    ),
                    (
                        "b3",
                        "Vitality and ZywOo win Major",
                        "Vitality beat Spirit in grand final",
                        now_utc - timedelta(minutes=20),
                        "https://img-cdn.hltv.org/gallerypicture/3.jpg",
                    ),
                    (
                        "b4",
                        "Major playoffs preview",
                        "Top contenders clash",
                        now_utc - timedelta(minutes=10),
                        "https://blocked-host.example/pic.jpg",
                    ),
                ]
            )

            llm_calls = 0
            active_in_llm = 0
            max_concurrent_llm = 0

            async def fake_llm(provider_id: str, prompt: str) -> str:
                nonlocal llm_calls, active_in_llm, max_concurrent_llm
                llm_calls += 1
                active_in_llm += 1
                max_concurrent_llm = max(max_concurrent_llm, active_in_llm)
                await asyncio.sleep(0.03)
                active_in_llm -= 1
                return "标题:中文标题\n总结:中文摘要。"

            fetcher_burst = _FakeFetcher(
                [
                    ConditionalTextResult(text=rss_burst, etag='"b-1"', last_modified="Mon"),
                    ConditionalTextResult(not_modified=True),  # Second check_once gets 304!
                    ConditionalTextResult(not_modified=True),  # latest_news_card gets 304!
                ],
                delay=0.02,
            )
            svc = NewsService(
                cfg,
                storage,
                fetcher_burst,
                renderer,  # type: ignore[arg-type]
                llm_generate_fn=fake_llm,
                resolve_provider_id_fn=lambda: "chat-1",
            )

            # Fire two overlapping check_once() calls -> asyncio.Lock serializes them:
            # Call 1 pushes newest 2 (b3, b4) and leaves overflow (b1, b2) unseen;
            # Call 2 waits on lock, gets 304, pushes overflow (b1, b2)!
            first, second = await asyncio.gather(
                svc.check_once(now=now_utc),
                svc.check_once(now=now_utc),
            )
            assert max_concurrent_llm == 1
            assert [i.guid for i in first] == ["b3", "b4"]
            assert [i.guid for i in second] == ["b1", "b2"]
            assert llm_calls == 4
            assert await storage.catalog.news_is_seen("stale-c") is True

            # Verify night-mute deferral on 6001 vs immediate pending on 6002 + entity mentions.
            d_6001 = await storage.outbox.get_delivery(
                make_batch_key("news", "b3"),
                "aiocqhttp:GroupMessage:6001",
            )
            d_6002 = await storage.outbox.get_delivery(
                make_batch_key("news", "b3"),
                "aiocqhttp:GroupMessage:6002",
            )
            expected_mute_end = datetime(2026, 6, 16, 8, 0, tzinfo=CN_TZ).timestamp()
            assert d_6001 is not None
            assert d_6001.status == "retry"
            assert d_6001.next_retry_at == expected_mute_end
            assert d_6001.mentions == (10001,)
            assert d_6002 is not None
            assert d_6002.status == "pending"
            assert d_6002.next_retry_at is None
            assert d_6002.mentions == (20002,)

            # Verify ambiguous lowercase "rain" in b1 did NOT falsely mention user 10002.
            d_b1_6001 = await storage.outbox.get_delivery(
                make_batch_key("news", "b1"),
                "aiocqhttp:GroupMessage:6001",
            )
            assert d_b1_6001 is not None and d_b1_6001.mentions == (10001,)

            # Verify payload-first commit (non-null payload_path & readable bytes).
            batch_b4 = await storage.outbox.get_batch(make_batch_key("news", "b4"))
            assert batch_b4 is not None
            assert batch_b4.payload_path is not None
            assert batch_b4.payload_kind == "image"
            assert await storage.outbox.get_payload(make_batch_key("news", "b4")) == FAKE_PNG

            # Verify (guid, TranslatedNews, png) cache hit on repeated /cs2 资讯:
            # 0 extra LLM calls, 0 extra image downloads, 0 extra renders!
            llm_before = llm_calls
            img_before = len(fetcher_burst.image_calls)
            render_before = len(renderer.calls)

            cached_1 = await svc.latest_news_card()
            cached_2 = await svc.latest_news_card()
            assert cached_1 is not None and cached_2 is not None
            assert isinstance(cached_1[0], TranslatedNews)
            assert cached_1[0].item.guid == "b4"
            assert cached_1[1] == cached_2[1] == FAKE_PNG
            assert llm_calls == llm_before
            assert len(fetcher_burst.image_calls) == img_before
            assert len(renderer.calls) == render_before
            assert svc.latest_cache is not None and svc.latest_cache[0] == "b4"

            # Verify graceful text fallback via prepare_and_commit_batch when renderer fails.
            svc_fail = NewsService(
                cfg,
                storage,
                fetcher_burst,
                _FakeRenderer(fail=True),  # type: ignore[arg-type]
            )
            fb_item = NewsItem(
                guid="fb-text",
                title="Fallback Headline",
                description="Fallback body",
            )
            await svc_fail.enqueue_item(fb_item, ["aiocqhttp:GroupMessage:6002"])
            b_fb = await storage.outbox.get_batch(make_batch_key("news", "fb-text"))
            assert b_fb is not None and b_fb.payload_kind == "text"
            raw_fb = await storage.outbox.get_payload(make_batch_key("news", "fb-text"))
            assert raw_fb is not None and "Fallback Headline" in raw_fb.decode("utf-8")

    asyncio.run(_run())
