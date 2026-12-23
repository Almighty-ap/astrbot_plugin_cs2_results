"""Explicit v2.0 ``PluginRuntime`` container owning all services, background tasks, and lifecycle.

Zero module-level mutable state:
- Every service (``storage``, ``fetcher``, ``renderer``, ``delivery``, ``finale``,
  ``tracker``, ``news``, ``queries``) is explicitly constructed and owned by one
  :class:`PluginRuntime` instance.
- ``await runtime.start()`` initializes SQLite, syncs configured group subscriptions,
  and launches all background loops.
- ``await runtime.stop()`` cancels all background tasks and cleanly shuts down
  ``queries``, ``fetcher``, ``renderer``, and ``storage.db`` for 100% leak-free reloads.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from core.config import Config
from core.domain.models import CN_TZ
from core.rendering import CardRenderer, T2IFallback
from core.scraper.fetcher import Fetcher
from core.scraper.turnstile import TurnstileChallengeHandler
from core.security import validate_hhmm
from core.services.delivery import AlertFn, DeliveryWorker, GroupOriginResolver, SendFn
from core.services.finale_service import FinaleService
from core.services.news_service import LlmGenerateFn, NewsService, ResolveProviderIdFn
from core.services.queries import QueryService
from core.services.tracker import MatchTrackerService
from core.storage import StorageBundle

logger = logging.getLogger("cs2_results.runtime")


def parse_daily_hhmm(raw: str, *, default: tuple[int, int] = (8, 30)) -> tuple[int, int]:
    """Safely parse a configured ``HH:MM`` time string using ``core.security.validate_hhmm``."""
    parsed = validate_hhmm(raw)
    if parsed is not None:
        return parsed
    logger.warning(
        "[cs2.runtime] 无效的每日定时时间 %r，回退默认值 %02d:%02d",
        raw,
        default[0],
        default[1],
    )
    return default


def next_daily_run_at(
    now: datetime,
    hour: int,
    minute: int,
    *,
    last_run_date: date | None = None,
) -> datetime:
    """Return the next daily trigger timestamp, preventing same-day sub-ms double-fire."""
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now or (last_run_date is not None and target.date() <= last_run_date):
        target += timedelta(days=1)
    return target


async def _run_interval(
    job: Callable[[], Awaitable[Any]],
    *,
    seconds: float,
    initial_delay: float,
    name: str,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run ``job`` periodically with graceful ``stop_event`` / cancellation support."""
    interval = max(1.0, float(seconds))
    delay = max(0.0, float(initial_delay))

    async def _sleep(duration: float) -> bool:
        if duration <= 0:
            return bool(stop_event is not None and stop_event.is_set())
        if stop_event is None:
            await asyncio.sleep(duration)
            return False
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=duration)
            return True
        except asyncio.TimeoutError:
            return stop_event.is_set()

    if await _sleep(delay):
        return

    while stop_event is None or not stop_event.is_set():
        try:
            await job()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.runtime] 周期任务 %s 失败: %s", name, exc)
        if await _sleep(interval):
            return


async def _run_daily(
    job: Callable[[], Awaitable[Any]],
    *,
    hour: int,
    minute: int,
    name: str,
    stop_event: asyncio.Event | None = None,
    clock: Callable[[], datetime] | None = None,
) -> None:
    """Run ``job`` once per Beijing calendar day at ``hour:minute``, immune to sub-ms double-fire."""
    h = int(hour)
    m = int(minute)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"无效的每日任务触发时间: {h:02d}:{m:02d}")

    now_fn = clock or (lambda: datetime.now(CN_TZ))
    last_run_date: date | None = None

    while stop_event is None or not stop_event.is_set():
        now = now_fn()
        target = next_daily_run_at(now, h, m, last_run_date=last_run_date)

        # Wait until wall clock has truly reached or passed target (guards early timer wakeups).
        while True:
            remaining = (target - now_fn()).total_seconds()
            if remaining <= 0:
                break
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=remaining)
                    return
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(remaining)

        if stop_event is not None and stop_event.is_set():
            return

        # Record target date BEFORE awaiting job() so sub-ms completion can never fire twice today.
        last_run_date = target.date()
        try:
            await job()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.runtime] 每日任务 %s 失败: %s", name, exc)


class PluginRuntime:
    """Single explicit runtime container for all v2.0 CS2 plugin services and tasks."""

    def __init__(
        self,
        cfg: Config,
        data_dir: Path | str,
        *,
        t2i_fallback: T2IFallback | None = None,
        send_fn: SendFn | None = None,
        resolve_group_origin: GroupOriginResolver | None = None,
        alert_fn: AlertFn | None = None,
        llm_generate_fn: LlmGenerateFn | None = None,
        resolve_provider_id_fn: ResolveProviderIdFn | None = None,
        provider_instances_fn: Callable[[], Any] | None = None,
        storage: StorageBundle | None = None,
        fetcher: Fetcher | None = None,
        renderer: CardRenderer | None = None,
        startup_delay: float = 10.0,
    ) -> None:
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self._resolve_group_origin = resolve_group_origin
        self._alert_fn = alert_fn
        self._startup_delay = max(0.0, float(startup_delay))

        # Instance-owned runtime state (ZERO module globals)
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._cooldowns: dict[tuple[str, int], float] = {}
        self._stop_event = asyncio.Event()
        self._started = False
        self._closed = False

        # Core infrastructure & services
        self.storage: StorageBundle = (
            storage if storage is not None else StorageBundle(self.data_dir)
        )
        self.fetcher: Fetcher = (
            fetcher
            if fetcher is not None
            else Fetcher(
                cfg,
                self.storage.cache,
                challenge_handler=TurnstileChallengeHandler(cfg, self.storage.cache.data_dir),
            )
        )
        if renderer is not None:
            self.renderer: CardRenderer = renderer
            if t2i_fallback is not None:
                self.renderer.bind_t2i_fallback(t2i_fallback)
        else:
            self.renderer = CardRenderer.from_config(cfg, t2i_fallback=t2i_fallback)

        self.delivery = DeliveryWorker(
            cfg,
            self.storage,
            send_fn=send_fn,
            resolve_group_origin=resolve_group_origin,
            alert_fn=alert_fn,
        )
        self.finale = FinaleService(
            cfg,
            self.storage,
            self.fetcher,
            self.renderer,
            alert_fn=alert_fn,
        )
        self.tracker = MatchTrackerService(
            cfg,
            self.storage,
            self.fetcher,
            self.renderer,
            alert_fn=alert_fn,
            finale_service=self.finale,
        )
        self.news = NewsService(
            cfg,
            self.storage,
            self.fetcher,
            self.renderer,
            llm_generate_fn=llm_generate_fn,
            resolve_provider_id_fn=resolve_provider_id_fn,
            resolve_group_origin=resolve_group_origin,
            provider_instances_fn=provider_instances_fn,
        )
        self.queries = QueryService(
            cfg,
            self.storage,
            self.fetcher,
            self.renderer,
            tracker=self.tracker,
            news=self.news,
            delivery=self.delivery,
            finale=self.finale,
            spawn_background=self._spawn_background,
            cooldowns=self._cooldowns,
        )

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def started(self) -> bool:
        return self._started

    @property
    def background_tasks(self) -> frozenset[asyncio.Task[Any]]:
        return frozenset(self._background_tasks)

    def _spawn_background(
        self,
        coro: Coroutine[Any, Any, Any],
        name: str,
    ) -> asyncio.Task[Any]:
        """Track a named background task with deduplication and stdlib exception logging."""
        task_name = f"cs2:{name}"
        if self._closed:
            coro.close()
            raise RuntimeError(f"PluginRuntime is closed; cannot spawn task {task_name}")

        existing = next(
            (t for t in self._background_tasks if t.get_name() == task_name and not t.done()),
            None,
        )
        if existing is not None:
            coro.close()
            return existing

        task = asyncio.create_task(coro, name=task_name)
        self._background_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(t)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except asyncio.CancelledError:
                return
            if exc is not None:
                logger.error("[cs2] 后台任务 %s 异常", t.get_name(), exc_info=exc)

        task.add_done_callback(_done)
        return task

    def spawn_background(
        self,
        coro: Coroutine[Any, Any, Any],
        name: str,
    ) -> asyncio.Task[Any]:
        """Public wrapper for tracking background tasks owned by this runtime."""
        return self._spawn_background(coro, name)

    def _sync_origin_resolver(self) -> Callable[[int], str | None] | None:
        resolver = self._resolve_group_origin
        if resolver is None or inspect.iscoroutinefunction(resolver):
            return None
        return resolver  # type: ignore[return-value]

    async def _startup_refresh(self) -> None:
        """Deferred post-startup initialization (whitelist, logo prewarm, roster, VRS, morning catch-up)."""
        if self._startup_delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._startup_delay)
                return
            except asyncio.TimeoutError:
                pass
        if self._closed or self._stop_event.is_set():
            return

        sync_resolver = self._sync_origin_resolver()
        if sync_resolver is not None:
            try:
                await self.storage.subs.resolve_pending_news_groups(sync_resolver)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.runtime] 同步待补全资讯订阅群失败: %s", exc)

        subs = await self.storage.subs.get_subscriptions()
        if not subs:
            return

        try:
            await self.tracker.refresh_whitelist()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.runtime] 启动刷新白名单失败: %s", exc)

        if self._closed:
            return

        self._spawn_background(self.tracker.prewarm_logos(), "prewarm-startup")
        self._spawn_background(self.tracker.refresh_roster(), "roster-startup")
        if self.cfg.cs2_vrs_enabled:
            self._spawn_background(self.tracker.refresh_vrs(), "vrs-startup")
        if self.cfg.cs2_morning_report_enabled:
            self._spawn_background(
                self.tracker.run_morning_report(startup_catchup=True),
                "morning-catchup",
            )

    async def _job_featured(self) -> None:
        """Daily top-tier event whitelist refresh + logo prewarm + roster check."""
        subs = await self.storage.subs.get_subscriptions()
        if not subs:
            return
        await self.tracker.refresh_whitelist()
        await self.tracker.prewarm_logos()
        await self.tracker.refresh_roster()

    async def start(self) -> None:
        """Initialize storage, sync configured subscriptions, and start all background workers."""
        if self._closed:
            raise RuntimeError("PluginRuntime 已关闭，不能重复启动")
        if self._started:
            return

        await self.storage.initialize()
        added_subs, removed_subs = await self.storage.subs.sync_config_subscriptions(
            self.cfg.cs2_subscribed_groups,
            origin_resolver=self._sync_origin_resolver(),
        )
        if added_subs or removed_subs:
            logger.info(
                "[cs2.runtime] 已从配置同步订阅群: 新增 %d 个, 移除 %d 个",
                added_subs,
                removed_subs,
            )

        self._stop_event.clear()
        self._started = True

        self._spawn_background(self.tracker.poll_loop(), "poll-loop")
        self._spawn_background(
            self.delivery.run_loop(limit=50, stop_event=self._stop_event),
            "outbox-loop",
        )
        self._spawn_background(self._startup_refresh(), "startup-refresh")

        if self.cfg.cs2_news_enabled:
            self._spawn_background(
                self.news.poll_loop(
                    initial_delay=self._startup_delay,
                    stop_event=self._stop_event,
                ),
                "news-poll",
            )

        warm_seconds = float(self.cfg.cs2_event_warm_interval) * 60.0
        self._spawn_background(
            _run_interval(
                self.tracker.warm_events,
                seconds=warm_seconds,
                initial_delay=warm_seconds,
                name="event-warm",
                stop_event=self._stop_event,
            ),
            "event-warm-loop",
        )
        self._spawn_background(
            _run_daily(
                self._job_featured,
                hour=self.cfg.cs2_featured_refresh_hour,
                minute=0,
                name="featured-refresh",
                stop_event=self._stop_event,
            ),
            "featured-loop",
        )
        self._spawn_background(
            _run_daily(
                self.tracker.run_cleanup,
                hour=self.cfg.cs2_cache_cleanup_hour,
                minute=20,
                name="cache-cleanup",
                stop_event=self._stop_event,
            ),
            "cleanup-loop",
        )
        if self.cfg.cs2_vrs_enabled:
            self._spawn_background(
                _run_daily(
                    self.tracker.refresh_vrs,
                    hour=self.cfg.cs2_vrs_refresh_hour,
                    minute=30,
                    name="vrs-refresh",
                    stop_event=self._stop_event,
                ),
                "vrs-loop",
            )
        if self.cfg.cs2_morning_report_enabled:
            hour, minute = parse_daily_hhmm(self.cfg.cs2_morning_report_time, default=(8, 30))
            self._spawn_background(
                _run_daily(
                    self.tracker.run_morning_report,
                    hour=hour,
                    minute=minute,
                    name="morning-report",
                    stop_event=self._stop_event,
                ),
                "morning-report-loop",
            )

        subs = sorted(await self.storage.subs.get_subscriptions())
        logger.info("[cs2.runtime] 插件运行时已启动，目标群 %s", subs)

    async def stop(self) -> None:
        """Gracefully cancel all background tasks and close fetcher, renderer, and SQLite."""
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        self.delivery.stop()
        self.news.stop()

        tasks = list(self._background_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()

        for label, step in (
            ("queries", self.queries.shutdown),
            ("fetcher", self.fetcher.shutdown),
            ("renderer", self.renderer.shutdown),
            ("storage", self.storage.close),
        ):
            try:
                await step()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.runtime] 关闭 %s 时异常: %s", label, exc)

        self._cooldowns.clear()
        self._started = False
        logger.info("[cs2.runtime] 插件运行时已彻底停止")


__all__ = [
    "PluginRuntime",
    "_run_daily",
    "_run_interval",
    "next_daily_run_at",
    "parse_daily_hhmm",
]
