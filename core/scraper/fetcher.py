"""Decoupled HLTV ``Fetcher`` facade with single-flight coalescing, SWR, and RPM limiting.

Zero direct imports from ``core.storage``: cache persistence is injected via
:class:`PageCacheProtocol`, and challenge handling is injected via
:class:`ChallengeHandler` (defaulting to backoff + block reporting with zero
automated CAPTCHA/Turnstile bypass).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import OrderedDict
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from core.config import Config
from core.domain.errors import FetchBlockedError, FetchNetworkError, FetchTimeoutError
from core.domain.models import RankingEntry
from core.security import HLTV_BASE, redact_proxy_url

from .challenge import ChallengeHandler, DefaultChallengeHandler, is_challenge_html, is_error_html
from .gate import (
    PRIORITY_USER,
    PRIORITY_WARM,
    ChallengeBackoff,
    FairPriorityGate,
    FetchPriority,
    RpmLimiter,
    normalize_priority,
)
from .http_client import (
    ASSET_HOSTS,
    PAGE_HOSTS,
    ConditionalTextResult,
    HttpClient,
    require_allowed_url,
    resolve_proxy,
)
from .vrs_source import fetch_valve_vrs, fetch_valve_vrs_snapshot

_logger = logging.getLogger("cs2_results.scraper.fetcher")

_T = TypeVar("_T")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@runtime_checkable
class PageCacheProtocol(Protocol):
    """Minimal cache dependency injected into :class:`Fetcher`."""

    data_dir: Path

    def cache_get(self, url: str, max_age: float) -> str | None: ...

    def cache_set(self, url: str, html: str) -> Any: ...

    def has_logo(self, url: str) -> bool: ...

    def save_logo(self, url: str, data: bytes) -> Any: ...


@dataclass(frozen=True, slots=True)
class HealthCheckResult:
    """Result of a read-only HLTV connectivity probe (for ``/cs2 验证``)."""

    ok: bool
    blocked: bool = False
    status_code: int | None = None
    message: str = ""
    url: str = ""
    latency_ms: float = 0.0


@runtime_checkable
class FetcherProtocol(Protocol):
    """Public scraper interface consumed by services, schedulers, and commands."""

    @property
    def closed(self) -> bool: ...

    async def get_html(
        self,
        url: str,
        wait_selector: str = "body",
        max_age: float = 0,
        stale_age: float = 0,
        priority: FetchPriority = PRIORITY_USER,
        *,
        allow_fallback: bool = True,
        allow_browser_fallback: bool | None = None,
    ) -> str | None: ...

    async def fetch_search(
        self,
        term: str,
        priority: FetchPriority = PRIORITY_USER,
    ) -> str | None: ...

    async def fetch_conditional_text(
        self,
        url: str,
        *,
        accept: str = "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        etag: str = "",
        last_modified: str = "",
        priority: FetchPriority = "scan",
        allow_fallback: bool = True,
    ) -> ConditionalTextResult: ...

    async def fetch_bytes(
        self,
        url: str,
        *,
        accept: str = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        priority: FetchPriority = PRIORITY_WARM,
    ) -> bytes | None: ...

    async def get_logos(
        self,
        warm_url: str,
        logo_urls: list[str],
        priority: FetchPriority = PRIORITY_WARM,
    ) -> dict[str, bytes]: ...

    def spawn_logos(
        self,
        warm_url: str,
        logo_urls: list[str],
        priority: FetchPriority = PRIORITY_WARM,
    ) -> None: ...

    async def fetch_vrs_official(
        self,
        *,
        request_timeout: float = 8.0,
    ) -> list[RankingEntry] | None: ...

    async def check_health(
        self,
        url: str = f"{HLTV_BASE}/matches",
    ) -> HealthCheckResult: ...

    def backoff_remaining_seconds(self) -> float: ...

    def status_snapshot(self) -> dict[str, Any]: ...

    async def shutdown(self) -> None: ...

    async def close(self) -> None: ...


class Fetcher:
    """Coordinated HLTV scraper facade with caching, single-flight coalescing, and throttling."""

    _LOGO_FETCH_CONCURRENCY = 3
    _LOGO_FAILED_MAX_ENTRIES = 2048

    def __init__(
        self,
        cfg: Config,
        cache: PageCacheProtocol,
        *,
        challenge_handler: ChallengeHandler | None = None,
        http_client: HttpClient | None = None,
        gate: FairPriorityGate | None = None,
        rpm_limiter: RpmLimiter | None = None,
        backoff: ChallengeBackoff | None = None,
    ) -> None:
        self.cfg = cfg
        self._cache = cache
        self._gate = gate or FairPriorityGate(cfg.cs2_request_min_gap)
        self._rpm = rpm_limiter or RpmLimiter(cfg.cs2_rpm_limit)
        self._backoff = backoff or ChallengeBackoff(
            base_minutes=cfg.cs2_challenge_backoff_base_min,
            max_minutes=cfg.cs2_challenge_backoff_max_min,
        )
        self._challenge_handler: ChallengeHandler = (
            challenge_handler
            if challenge_handler is not None
            else DefaultChallengeHandler(backoff=self._backoff, raise_on_block=True)
        )
        self._http = http_client or HttpClient(cfg, data_dir=cache.data_dir)
        self._asset_semaphore = asyncio.Semaphore(self._LOGO_FETCH_CONCURRENCY)

        self._closing = False
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._refreshing: set[str] = set()
        self._logo_refreshing: set[str] = set()
        self._logo_failed: OrderedDict[str, float] = OrderedDict()

        # Single-flight request coalescing for concurrent cache-miss fetches.
        self._inflight: dict[str, asyncio.Future[str | None]] = {}
        self._inflight_tasks: dict[str, asyncio.Task[None]] = {}
        self._inflight_waiters: dict[str, int] = {}
        self._inflight_fallback: dict[str, bool] = {}

        self._metrics_started = time.monotonic()
        self._last_metrics_log = self._metrics_started
        self._metrics: dict[str, int] = {
            "attempts": 0,
            "success": 0,
            "errors": 0,
            "challenges": 0,
            "suppressed": 0,
        }

    @property
    def closed(self) -> bool:
        """Whether this fetcher has started or completed shutdown."""
        return self._closing

    @property
    def gate(self) -> FairPriorityGate:
        return self._gate

    @property
    def rpm_limiter(self) -> RpmLimiter:
        return self._rpm

    @property
    def backoff(self) -> ChallengeBackoff:
        return self._backoff

    @property
    def http_client(self) -> HttpClient:
        return self._http

    def backoff_remaining_seconds(self) -> float:
        """Remaining Cloudflare / WAF cooldown duration in seconds."""
        return self._backoff.remaining_seconds()

    def _track_task(
        self,
        coro: Coroutine[Any, Any, _T],
        *,
        name: str,
    ) -> asyncio.Task[_T] | None:
        if self._closing:
            coro.close()
            return None
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    # ————————————————————————— Logo failure LRU/TTL —————————————————————————

    def _prune_logo_failed(self, now: float) -> None:
        cooldown = float(self.cfg.cs2_logo_fail_cooldown)
        if cooldown > 0:
            expired = [url for url, ts in self._logo_failed.items() if now - ts >= cooldown]
            for url in expired:
                self._logo_failed.pop(url, None)
        while len(self._logo_failed) > self._LOGO_FAILED_MAX_ENTRIES:
            self._logo_failed.popitem(last=False)

    def _mark_logo_failed(self, url: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self._prune_logo_failed(ts)
        self._logo_failed[url] = ts
        self._logo_failed.move_to_end(url)
        while len(self._logo_failed) > self._LOGO_FAILED_MAX_ENTRIES:
            self._logo_failed.popitem(last=False)

    def _is_logo_in_cooldown(self, url: str, now: float | None = None) -> bool:
        cooldown = float(self.cfg.cs2_logo_fail_cooldown)
        if cooldown <= 0:
            return False
        ts = self._logo_failed.get(url)
        if ts is None:
            return False
        check_now = time.time() if now is None else now
        if check_now - ts >= cooldown:
            self._logo_failed.pop(url, None)
            return False
        return True

    # ————————————————————————— Challenge handling —————————————————————————

    async def _handle_blocked(
        self,
        url: str,
        *,
        priority: FetchPriority,
        exc: FetchBlockedError,
        allow_fallback: bool,
    ) -> str | None:
        self._metrics["challenges"] += 1
        streak_before = self._backoff.streak

        if not allow_fallback:
            self._backoff.record_failure(retry_after=exc.retry_after)
            return None

        try:
            fallback_html = await self._challenge_handler.handle(
                url,
                priority=priority,
                reason=str(exc),
            )
        except FetchBlockedError as blocked_exc:
            if self._backoff.streak == streak_before:
                self._backoff.record_failure(retry_after=blocked_exc.retry_after or exc.retry_after)
            return None
        except asyncio.CancelledError:
            raise
        except Exception as handler_exc:  # noqa: BLE001
            _logger.warning(
                "[cs2.scraper] challenge_handler 异常 (%s): %s",
                redact_proxy_url(url),
                redact_proxy_url(str(handler_exc)),
            )
            if self._backoff.streak == streak_before:
                self._backoff.record_failure(retry_after=exc.retry_after)
            return None

        if fallback_html and not is_challenge_html(fallback_html) and not is_error_html(
            fallback_html, require_hltv_title=False
        ):
            self._backoff.record_success()
            self._metrics["success"] += 1
            return fallback_html

        if self._backoff.streak == streak_before:
            self._backoff.record_failure(retry_after=exc.retry_after)
        return None

    # ————————————————————————— HTML fetching + SWR + single-flight —————————————————————————

    async def get_html(
        self,
        url: str,
        wait_selector: str = "body",
        max_age: float = 0,
        stale_age: float = 0,
        priority: FetchPriority = PRIORITY_USER,
        *,
        allow_fallback: bool = True,
        allow_browser_fallback: bool | None = None,
    ) -> str | None:
        """Fetch an HLTV HTML page with optional fresh cache, SWR refresh, and single-flight."""
        require_allowed_url(url, PAGE_HOSTS)
        normalized_priority = normalize_priority(priority)
        effective_allow_fallback = (
            allow_fallback if allow_browser_fallback is None else allow_browser_fallback
        )

        if max_age > 0:
            cached = await _maybe_await(self._cache.cache_get(url, max_age))
            if cached:
                return cached

        if stale_age > max_age:
            stale = await _maybe_await(self._cache.cache_get(url, stale_age))
            if stale:
                refresh_priority: FetchPriority = (
                    PRIORITY_WARM
                    if normalized_priority == PRIORITY_USER
                    else normalized_priority
                )
                self._spawn_refresh(url, wait_selector, refresh_priority)
                return stale

        return await self._fetch_coalesced(
            url,
            normalized_priority,
            allow_fallback=effective_allow_fallback,
        )

    def _spawn_refresh(
        self,
        url: str,
        wait_selector: str,
        priority: FetchPriority,
    ) -> None:
        """Spawn a deduplicated SWR background refresh (always ``allow_fallback=False``)."""
        del wait_selector  # Standard HTTP fetcher does not require DOM selectors.
        if self._closing or url in self._refreshing:
            return
        self._refreshing.add(url)

        async def _run() -> None:
            try:
                await self._fetch_coalesced(url, priority, allow_fallback=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _logger.warning(
                    "[cs2.scraper] 后台刷新失败 %s: %s",
                    redact_proxy_url(url),
                    redact_proxy_url(str(exc)),
                )
            finally:
                self._refreshing.discard(url)

        task = self._track_task(_run(), name="cs2-page-refresh")
        if task is None:
            self._refreshing.discard(url)

    async def _run_inflight(
        self,
        url: str,
        priority: FetchPriority,
        allow_fallback: bool,
        future: asyncio.Future[str | None],
    ) -> None:
        try:
            html = await self._fetch_html_once(url, priority, allow_fallback=allow_fallback)
        except asyncio.CancelledError:
            if not future.done():
                future.cancel()
            raise
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "[cs2.scraper] 单飞抓取异常 %s: %s",
                redact_proxy_url(url),
                redact_proxy_url(str(exc)),
            )
            if not future.done():
                future.set_result(None)
        else:
            if not future.done():
                future.set_result(html)
        finally:
            if self._inflight.get(url) is future:
                self._inflight.pop(url, None)
                self._inflight_tasks.pop(url, None)
                self._inflight_waiters.pop(url, None)
                self._inflight_fallback.pop(url, None)

    def _release_inflight_waiter(
        self,
        url: str,
        future: asyncio.Future[str | None],
    ) -> None:
        if self._inflight.get(url) is not future:
            return
        remaining = max(0, self._inflight_waiters.get(url, 1) - 1)
        self._inflight_waiters[url] = remaining
        if remaining == 0:
            task = self._inflight_tasks.get(url)
            if task is not None and not task.done():
                task.cancel()

    async def _fetch_coalesced(
        self,
        url: str,
        priority: FetchPriority,
        *,
        allow_fallback: bool,
    ) -> str | None:
        """Coalesce concurrent cache-miss requests for the same URL into one outbound fetch."""
        if self._closing:
            return None

        while True:
            existing = self._inflight.get(url)
            if existing is not None and not existing.done():
                flight_fallback = self._inflight_fallback.get(url, False)
                self._inflight_waiters[url] = self._inflight_waiters.get(url, 0) + 1
                try:
                    result = await asyncio.shield(existing)
                except asyncio.CancelledError:
                    raise
                finally:
                    self._release_inflight_waiter(url, existing)
                if result is not None or not allow_fallback or flight_fallback:
                    return result
                # Existing flight ran with allow_fallback=False and missed; retry once with fallback.
                continue

            loop = asyncio.get_running_loop()
            future: asyncio.Future[str | None] = loop.create_future()
            self._inflight[url] = future
            self._inflight_waiters[url] = 1
            self._inflight_fallback[url] = allow_fallback
            task = loop.create_task(
                self._run_inflight(url, priority, allow_fallback, future),
                name="cs2-inflight-fetch",
            )
            self._inflight_tasks[url] = task
            try:
                return await asyncio.shield(future)
            finally:
                self._release_inflight_waiter(url, future)

    async def _fetch_html_once(
        self,
        url: str,
        priority: FetchPriority,
        *,
        allow_fallback: bool,
    ) -> str | None:
        if self._closing:
            return None
        if self._backoff.is_blocked(priority):
            self._metrics["suppressed"] += 1
            stale = await _maybe_await(self._cache.cache_get(url, float("inf")))
            if stale:
                _logger.info(
                    "[cs2.scraper] 退避中 (%.0fs)，返回缓存页面: %s",
                    self._backoff.remaining_seconds(),
                    redact_proxy_url(url),
                )
                return stale
            _logger.warning(
                "[cs2.scraper] 退避中 (%.0fs)，暂缓页面抓取: %s",
                self._backoff.remaining_seconds(),
                redact_proxy_url(url),
            )
            return None

        self._metrics["attempts"] += 1
        async with self._gate.slot(priority):
            if self._closing:
                return None
            if self._backoff.is_blocked(priority):
                self._metrics["suppressed"] += 1
                return await _maybe_await(self._cache.cache_get(url, float("inf")))

            await self._rpm.acquire()
            try:
                html = await self._http.fetch_html(url)
            except FetchBlockedError as exc:
                handled = await self._handle_blocked(
                    url,
                    priority=priority,
                    exc=exc,
                    allow_fallback=allow_fallback,
                )
                if handled is not None:
                    await _maybe_await(self._cache.cache_set(url, handled))
                return handled
            except (FetchTimeoutError, FetchNetworkError) as exc:
                self._metrics["errors"] += 1
                _logger.warning(
                    "[cs2.scraper] 页面抓取失败 %s: %s",
                    redact_proxy_url(url),
                    redact_proxy_url(str(exc)),
                )
                return None

            self._backoff.record_success()
            self._metrics["success"] += 1
            await _maybe_await(self._cache.cache_set(url, html))
            return html

    # ————————————————————————— Search / RSS / Binary / Logos —————————————————————————

    async def fetch_search(
        self,
        term: str,
        priority: FetchPriority = PRIORITY_USER,
    ) -> str | None:
        """Query HLTV's typeahead search endpoint and return raw JSON text."""
        cleaned = (term or "").strip()
        if not cleaned or self._closing:
            return None
        normalized_priority = normalize_priority(priority)
        if self._backoff.is_blocked(normalized_priority):
            self._metrics["suppressed"] += 1
            _logger.warning(
                "[cs2.scraper] 退避中 (%.0fs)，暂缓搜索: %r",
                self._backoff.remaining_seconds(),
                cleaned,
            )
            return None

        self._metrics["attempts"] += 1
        async with self._gate.slot(normalized_priority):
            if self._closing:
                return None
            await self._rpm.acquire()
            try:
                payload = await self._http.fetch_search(cleaned)
            except FetchBlockedError as exc:
                await self._handle_blocked(
                    f"{HLTV_BASE}/search",
                    priority=normalized_priority,
                    exc=exc,
                    allow_fallback=False,
                )
                return None
            except (FetchTimeoutError, FetchNetworkError) as exc:
                self._metrics["errors"] += 1
                _logger.warning(
                    "[cs2.scraper] 搜索失败 term=%r: %s",
                    cleaned,
                    redact_proxy_url(str(exc)),
                )
                return None

            self._backoff.record_success()
            self._metrics["success"] += 1
            return payload

    async def fetch_conditional_text(
        self,
        url: str,
        *,
        accept: str = "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        etag: str = "",
        last_modified: str = "",
        priority: FetchPriority = "scan",
        allow_fallback: bool = True,
    ) -> ConditionalTextResult:
        """Fetch RSS/XML/text with ETag / Last-Modified validation and strict 304 handling."""
        require_allowed_url(url, PAGE_HOSTS)
        if self._closing:
            return ConditionalTextResult()
        normalized_priority = normalize_priority(priority)
        if self._backoff.is_blocked(normalized_priority):
            self._metrics["suppressed"] += 1
            _logger.warning(
                "[cs2.scraper] 退避中 (%.0fs)，暂缓文本抓取: %s",
                self._backoff.remaining_seconds(),
                redact_proxy_url(url),
            )
            return ConditionalTextResult()

        self._metrics["attempts"] += 1
        async with self._gate.slot(normalized_priority):
            if self._closing:
                return ConditionalTextResult()
            await self._rpm.acquire()
            try:
                result = await self._http.fetch_conditional_text(
                    url,
                    accept=accept,
                    etag=etag,
                    last_modified=last_modified,
                )
            except FetchBlockedError as exc:
                handled = await self._handle_blocked(
                    url,
                    priority=normalized_priority,
                    exc=exc,
                    allow_fallback=allow_fallback,
                )
                if handled is not None:
                    return ConditionalTextResult(text=handled)
                return ConditionalTextResult()
            except (FetchTimeoutError, FetchNetworkError) as exc:
                self._metrics["errors"] += 1
                _logger.warning(
                    "[cs2.scraper] 文本抓取失败 %s: %s",
                    redact_proxy_url(url),
                    redact_proxy_url(str(exc)),
                )
                return ConditionalTextResult()

            self._backoff.record_success()
            self._metrics["success"] += 1
            return result

    async def fetch_text(
        self,
        url: str,
        *,
        accept: str = "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        priority: FetchPriority = "scan",
        allow_fallback: bool = True,
    ) -> str | None:
        """Convenience wrapper returning the text body from :meth:`fetch_conditional_text`."""
        result = await self.fetch_conditional_text(
            url,
            accept=accept,
            priority=priority,
            allow_fallback=allow_fallback,
        )
        return result.text

    async def _fetch_bytes_via_curl_cffi(self, url: str, *, accept: str) -> bytes | None:
        """Fallback asset download via curl_cffi (browser TLS fingerprint).

        HLTV's img-cdn (imgix) rejects aiohttp's TLS fingerprint with 403 `sig_invalid`
        even for a freshly signed RSS image URL.  The old v1.8 curl_cffi path works.
        """
        if not bool(getattr(self.cfg, "cs2_use_curl_cffi", True)):
            return None
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError:
            return None
        timeout = max(5.0, min(float(getattr(self.cfg, "cs2_nav_timeout", 45000)) / 1000.0, 120.0))
        kwargs: dict[str, Any] = {"impersonate": "chrome", "timeout": timeout}
        proxy = resolve_proxy(self.cfg)
        if proxy:
            kwargs["proxy"] = proxy
        try:
            async with AsyncSession(**kwargs) as session:
                resp = await session.get(
                    url,
                    headers={"Accept": accept, "Referer": "https://www.hltv.org/"},
                )
                content_type = str(resp.headers.get("content-type") or "").lower()
                body = resp.content
                if resp.status_code >= 400 or not body or not content_type.startswith("image/"):
                    _logger.debug(
                        "[cs2.scraper] curl_cffi 图片回退失败 %s: HTTP %s %s",
                        redact_proxy_url(url),
                        resp.status_code,
                        content_type,
                    )
                    return None
                return bytes(body)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _logger.debug("[cs2.scraper] curl_cffi 图片回退异常: %s", exc)
            return None

    async def fetch_bytes(
        self,
        url: str,
        *,
        accept: str = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        priority: FetchPriority = PRIORITY_WARM,
    ) -> bytes | None:
        """Download binary asset bytes from HLTV's asset allowlist under RPM limits."""
        require_allowed_url(url, ASSET_HOSTS)
        if self._closing:
            return None
        normalized_priority = normalize_priority(priority)
        if self._backoff.is_blocked(normalized_priority, allow_high_priority=False):
            self._metrics["suppressed"] += 1
            return None

        async with self._asset_semaphore:
            if self._closing:
                return None
            await self._rpm.acquire()
            try:
                return await self._http.fetch_bytes(
                    url,
                    accept=accept,
                    allowed_hosts=ASSET_HOSTS,
                    require_image=True,
                )
            except FetchBlockedError as exc:
                self._metrics["challenges"] += 1
                self._backoff.record_failure(retry_after=exc.retry_after)
                return None
            except (FetchTimeoutError, FetchNetworkError) as exc:
                _logger.warning(
                    "[cs2.scraper] 资源下载失败 %s: %s",
                    redact_proxy_url(url),
                    redact_proxy_url(str(exc)),
                )
                fallback = await self._fetch_bytes_via_curl_cffi(url, accept=accept)
                if fallback:
                    _logger.info(
                        "[cs2.scraper] curl_cffi 图片回退下载成功: %s",
                        redact_proxy_url(url),
                    )
                    return fallback
                return None

    async def get_logos(
        self,
        warm_url: str,
        logo_urls: list[str],
        priority: FetchPriority = PRIORITY_WARM,
    ) -> dict[str, bytes]:
        """Download missing logo assets, strictly respecting ChallengeBackoff and RPM limits."""
        if not logo_urls or self._closing:
            return {}
        if warm_url:
            require_allowed_url(warm_url, PAGE_HOSTS)
        normalized_priority = normalize_priority(priority)

        unique_urls = [url for url in dict.fromkeys(logo_urls) if url]
        for url in unique_urls:
            require_allowed_url(url, ASSET_HOSTS)
        if not unique_urls:
            return {}

        # Strictly respect active challenge backoff (never hammer asset CDN during cooldown).
        if self._backoff.is_blocked(normalized_priority, allow_high_priority=False):
            self._metrics["suppressed"] += 1
            _logger.debug(
                "[cs2.scraper] 退避中 (%.0fs)，跳过 %d 张 logo 抓取",
                self._backoff.remaining_seconds(),
                len(unique_urls),
            )
            return {}

        now = time.time()
        self._prune_logo_failed(now)
        eligible = [url for url in unique_urls if not self._is_logo_in_cooldown(url, now)]
        if not eligible:
            return {}

        out: dict[str, bytes] = {}

        async def _download_one(url: str) -> None:
            if self._closing or self._backoff.is_blocked(
                normalized_priority, allow_high_priority=False
            ):
                return
            async with self._asset_semaphore:
                if self._closing or self._backoff.is_blocked(
                    normalized_priority, allow_high_priority=False
                ):
                    return
                await self._rpm.acquire()
                try:
                    data = await self._http.download_logo(url)
                except FetchBlockedError as exc:
                    self._metrics["challenges"] += 1
                    self._backoff.record_failure(retry_after=exc.retry_after)
                    self._mark_logo_failed(url)
                    return
                except (FetchTimeoutError, FetchNetworkError) as exc:
                    _logger.debug(
                        "[cs2.scraper] logo 下载失败 %s: %s",
                        redact_proxy_url(url),
                        redact_proxy_url(str(exc)),
                    )
                    self._mark_logo_failed(url)
                    return
                if not data:
                    self._mark_logo_failed(url)
                    return
                await _maybe_await(self._cache.save_logo(url, data))
                self._logo_failed.pop(url, None)
                out[url] = data

        await asyncio.gather(*(_download_one(url) for url in eligible))
        return out

    def spawn_logos(
        self,
        warm_url: str,
        logo_urls: list[str],
        priority: FetchPriority = PRIORITY_WARM,
    ) -> None:
        """Fetch missing logos asynchronously in a tracked, deduplicated background task."""
        if warm_url:
            require_allowed_url(warm_url, PAGE_HOSTS)
        normalized_priority = normalize_priority(priority)
        for url in logo_urls:
            if url:
                require_allowed_url(url, ASSET_HOSTS)

        if self._closing:
            return
        if self._backoff.is_blocked(normalized_priority, allow_high_priority=False):
            self._metrics["suppressed"] += 1
            return

        now = time.time()
        self._prune_logo_failed(now)
        fresh = [
            url
            for url in dict.fromkeys(logo_urls)
            if url
            and url not in self._logo_refreshing
            and not self._is_logo_in_cooldown(url, now)
            and not self._cache.has_logo(url)
        ]
        if not fresh:
            return

        self._logo_refreshing.update(fresh)

        async def _run() -> None:
            try:
                await self.get_logos(warm_url, fresh, normalized_priority)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _logger.warning(
                    "[cs2.scraper] 后台 logo 抓取异常: %s",
                    redact_proxy_url(str(exc)),
                )
            finally:
                self._logo_refreshing.difference_update(fresh)

        task = self._track_task(_run(), name="cs2-logo-fetch")
        if task is None:
            self._logo_refreshing.difference_update(fresh)

    # ————————————————————————— Official Valve VRS (GitHub) —————————————————————————

    async def fetch_vrs_official(
        self,
        *,
        request_timeout: float = 8.0,
    ) -> list[RankingEntry] | None:
        """Fetch official global Valve VRS rankings directly from Valve's GitHub repository."""
        if self._closing:
            return None
        return await fetch_valve_vrs(
            proxy=self._http.proxy_url,
            request_timeout=request_timeout,
        )

    async def fetch_vrs_official_snapshot(
        self,
        *,
        request_timeout: float = 8.0,
    ) -> tuple[list[RankingEntry], str] | None:
        """Fetch official global Valve VRS rankings and snapshot date from GitHub."""
        if self._closing:
            return None
        return await fetch_valve_vrs_snapshot(
            proxy=self._http.proxy_url,
            request_timeout=request_timeout,
        )

    # ————————————————————————— Health & Metrics & Shutdown —————————————————————————

    async def check_health(
        self,
        url: str = f"{HLTV_BASE}/matches",
    ) -> HealthCheckResult:
        """Read-only reachability check for ``/cs2 验证`` (no automated challenge bypass)."""
        require_allowed_url(url, PAGE_HOSTS)
        if self._closing:
            return HealthCheckResult(
                ok=False,
                blocked=False,
                message="抓取器已关闭",
                url=url,
            )
        started = time.monotonic()
        await self._rpm.acquire()
        try:
            await self._http.fetch_html(url)
        except FetchBlockedError as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            return HealthCheckResult(
                ok=False,
                blocked=True,
                status_code=exc.status_code,
                message=(
                    f"目标站点当前返回 Cloudflare / 访问限制 (HTTP {exc.status_code or '?'})，"
                    f"请等待冷却结束或通过可见浏览器完成人工验证: {redact_proxy_url(str(exc))}"
                ),
                url=url,
                latency_ms=round(elapsed_ms, 1),
            )
        except (FetchTimeoutError, FetchNetworkError) as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            return HealthCheckResult(
                ok=False,
                blocked=False,
                status_code=exc.status_code,
                message=f"连接失败: {redact_proxy_url(str(exc))}",
                url=url,
                latency_ms=round(elapsed_ms, 1),
            )

        elapsed_ms = (time.monotonic() - started) * 1000.0
        self._backoff.record_success()
        return HealthCheckResult(
            ok=True,
            blocked=False,
            status_code=200,
            message="HLTV 访问正常",
            url=url,
            latency_ms=round(elapsed_ms, 1),
        )

    def metrics_snapshot(self) -> dict[str, float | int]:
        """Return legacy-compatible core request counters."""
        elapsed = max(1e-6, time.monotonic() - self._metrics_started)
        attempts = self._metrics["attempts"]
        return {
            **self._metrics,
            "window_seconds": elapsed,
            "attempts_per_hour": attempts * 3600.0 / elapsed,
            "backoff_remaining": self._backoff.remaining_seconds(),
            "challenge_streak": self._backoff.streak,
        }

    def status_snapshot(self) -> dict[str, Any]:
        """Return full scraper health & throttling snapshot for ``/cs2 状态``."""
        base = self.metrics_snapshot()
        return {
            **base,
            "rpm_used": self._rpm.used_in_window(),
            "rpm_limit": self._rpm.limit,
            "gate_active": self._gate.active,
            "gate_queued": self._gate.queued,
            "inflight_count": len(self._inflight),
            "logo_failed_count": len(self._logo_failed),
            "background_tasks": len(self._background_tasks),
            "proxy_configured": self._http.proxy_configured,
            "closed": self._closing,
        }

    def maybe_log_metrics(self, *, interval: float = 3600.0) -> None:
        """Periodically emit summary scraper counters and reset the rolling window."""
        now = time.monotonic()
        if now - self._last_metrics_log < interval:
            return
        snap = self.metrics_snapshot()
        _logger.info(
            "[cs2.scraper] HLTV 抓取统计: 尝试 %d / 成功 %d / 失败 %d / 拦截 %d / 退避 %.1f 分钟 / 抑制 %d",
            int(snap["attempts"]),
            int(snap["success"]),
            int(snap["errors"]),
            int(snap["challenges"]),
            float(snap["backoff_remaining"]) / 60.0,
            int(snap["suppressed"]),
        )
        self._metrics = {
            "attempts": 0,
            "success": 0,
            "errors": 0,
            "challenges": 0,
            "suppressed": 0,
        }
        self._metrics_started = now
        self._last_metrics_log = now

    async def shutdown(self) -> None:
        """Cancel background/inflight tasks, close the priority gate, and close HTTP session."""
        if self._closing:
            await self._http.close()
            return
        self._closing = True
        self._gate.close()

        tasks: list[asyncio.Task[Any]] = list(self._background_tasks) + list(
            self._inflight_tasks.values()
        )
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._background_tasks.clear()
        self._inflight.clear()
        self._inflight_tasks.clear()
        self._inflight_waiters.clear()
        self._inflight_fallback.clear()
        self._refreshing.clear()
        self._logo_refreshing.clear()

        await self._http.close()

        close_handler = getattr(self._challenge_handler, "close", None)
        if callable(close_handler):
            try:
                await close_handler()
            except Exception as exc:  # noqa: BLE001
                _logger.debug("[cs2.scraper] 关闭 challenge_handler 失败: %s", exc)

    async def close(self) -> None:
        """Alias for :meth:`shutdown`."""
        await self.shutdown()


__all__ = [
    "Fetcher",
    "FetcherProtocol",
    "HealthCheckResult",
    "PageCacheProtocol",
]
