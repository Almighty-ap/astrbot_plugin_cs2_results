"""Isolated, security-hardened local HTML->PNG card rendering engine.

Key architectural guarantees:
- **Completely decoupled from scraping**: owns its own ``_render_lock``,
  ``_lifecycle_lock``, browser process, and idle watchdog. A 90s Cloudflare
  Turnstile scrape can never stall card rendering.
- **Security hardened**: render contexts run with ``java_script_enabled=False``,
  ``offline=True``, and ``context.route("**/*", abort_non_local)`` so neither
  XSS execution nor SSRF / external network access can occur during rendering.
- **Auto-sizing viewport**: honors ``min_width`` (explicit or parsed from
  ``data-min-width``) with ``max(1080, min_width + 140)`` so 1060px ranking
  cards and 1200px bracket cards never clip horizontally.
- **Lightweight memory footprint (2C2G-safe)**: prefers headless Chromium
  (Playwright) -> headless Camoufox -> slim remote AstrBot T2I fallback
  (stripping ~176KB inline base64 fonts via :func:`strip_inline_fonts`),
  releases the idle browser after ``render_idle_timeout`` (default 60s), and
  caps cached PNGs by both entry count (32) and total bytes (32 MiB) via true
  LRU (:class:`PngCache`).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - unit tests / CI outside AstrBot
    import logging

    logger = logging.getLogger("cs2_results.rendering")

try:
    from ..domain.errors import RenderError
except ImportError:  # pragma: no cover - standalone / Wave 1 parallel init

    class RenderError(RuntimeError):  # type: ignore[no-redef]
        """Raised when local and fallback card rendering both fail."""


from .theme import FONT_MARKER_END, FONT_MARKER_START

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
T2IFallback = Callable[[str], Awaitable[Any]]
RenderBackend = Literal["auto", "playwright", "camoufox", "t2i"]

_MIN_VIEWPORT_WIDTH = 1080
_MAX_VIEWPORT_WIDTH = 2400
_VIEWPORT_GUTTER = 140
_CLEANUP_TIMEOUT = 5.0

_CHROMIUM_RENDER_ARGS: tuple[str, ...] = (
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--no-first-run",
    "--mute-audio",
)

_FIREFOX_RENDER_PREFS: dict[str, Any] = {
    "browser.tabs.remote.maxAttributeContentProcesses": 1,
    "dom.ipc.processCount": 1,
    "dom.ipc.processCount.webIsolated": 1,
    "browser.cache.memory.enable": True,
    "browser.cache.memory.capacity": 2048,
    "browser.cache.disk.enable": False,
    "browser.safebrowsing.malware.enabled": False,
    "browser.safebrowsing.phishing.enabled": False,
    "browser.safebrowsing.downloads.enabled": False,
    "browser.safebrowsing.blockedURIs.enabled": False,
    "media.peerconnection.enabled": False,
    "network.dns.disablePrefetch": True,
    "network.prefetch-next": False,
}

_DATA_MIN_WIDTH_RE = re.compile(r'data-min-width\s*=\s*["\'](\d{3,4})["\']', re.IGNORECASE)
_FONT_MARKER_BLOCK_RE = re.compile(
    re.escape(FONT_MARKER_START) + r".*?" + re.escape(FONT_MARKER_END) + r"\s*",
    re.DOTALL,
)
_INLINE_FONT_FACE_RE = re.compile(
    r"@font-face\s*\{[^}]*url\(\s*['\"]?data:(?:font/|application/(?:font|x-font|vnd\.ms-fontobject|octet-stream))[^}]*\}\s*",
    re.IGNORECASE | re.DOTALL,
)
_EMPTY_STYLE_RE = re.compile(r"<style\b[^>]*>\s*</style>", re.IGNORECASE)
_VOLATILE_WHEN_RE = re.compile(
    r'<(?P<tag>[a-zA-Z][a-zA-Z0-9]*)\b[^>]*\bdata-cs2-volatile=(?P<q>["\'])when(?P=q)[^>]*>.*?</(?P=tag)>',
    re.IGNORECASE | re.DOTALL,
)
_FOOTER_BLOCK_RE = re.compile(r"(<footer\b[^>]*>)(.*?)(</footer>)", re.IGNORECASE | re.DOTALL)
_FOOTER_TIMESTAMP_RE = re.compile(
    r"\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?)?\b"
    r"|\b\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2}\b"
)

_ALLOWED_DATA_URL_PREFIXES: tuple[str, ...] = (
    "data:image/",
    "data:font/",
    "data:application/font",
    "data:application/x-font",
    "data:text/css",
)


# ── Security & slimming helpers ─────────────────────────────────────────────
def is_allowed_render_url(url: str) -> bool:
    """Return True only for ``about:blank`` and safe inline ``data:`` resources.

    Explicitly blocks ``http://``, ``https://``, ``127.0.0.1``, ``localhost``,
    ``file://``, ``ws://``, ``ftp://``, and ``data:text/html`` subrequests.
    """
    cleaned = (url or "").strip().lower()
    if cleaned == "about:blank":
        return True
    return cleaned.startswith(_ALLOWED_DATA_URL_PREFIXES)


async def abort_non_local(route: Any) -> None:
    """Playwright route handler aborting any non-local or network subrequest."""
    request = getattr(route, "request", None)
    url = str(getattr(request, "url", "") or "")
    if is_allowed_render_url(url):
        await route.continue_()
        return
    logger.warning(f"[cs2.render] 拦截渲染期非本地请求: {url[:120]}")
    await route.abort("blockedbyclient")


def strip_inline_fonts(html: str) -> str:
    """Remove embedded base64 ``@font-face`` rules for lightweight remote T2I fallback."""
    if not html:
        return ""
    stripped = _FONT_MARKER_BLOCK_RE.sub("", html)
    stripped = _INLINE_FONT_FACE_RE.sub("", stripped)
    stripped = _EMPTY_STYLE_RE.sub("", stripped)
    return stripped


def normalize_html_for_cache(html: str) -> str:
    """Normalize volatile footer ``when_text`` timestamps before cache hashing.

    Cards regenerated within the 10-minute TTL with identical content but a new
    footer minute stamp (e.g. ``2026-12-20 04:15`` -> ``2026-12-20 04:16``)
    normalize to the exact same digest instead of busting the PNG cache.
    """
    if not html:
        return ""
    normalized, count = _VOLATILE_WHEN_RE.subn(
        r'<\g<tag> data-cs2-volatile="when"></\g<tag>>',
        html,
    )
    if count > 0:
        return normalized
    return _FOOTER_BLOCK_RE.sub(
        lambda m: f"{m.group(1)}{_FOOTER_TIMESTAMP_RE.sub('<ts>', m.group(2))}{m.group(3)}",
        html,
    )


def make_cache_key(
    html: str,
    *,
    viewport_width: int,
    dpr: float,
    explicit_key: str | None = None,
) -> str:
    """Build a stable cache key from an explicit key or normalized HTML."""
    if explicit_key is not None:
        return f"explicit:{explicit_key}"
    normalized = normalize_html_for_cache(html)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"html:{viewport_width}:{dpr:.2f}:{digest}"


def resolve_viewport_width(html: str, min_width: int | None = None) -> int:
    """Compute horizontal viewport width so wide cards never clip left/right.

    Uses ``max(1080, target_width + 140)`` where ``target_width`` honors both
    an explicit ``min_width`` and any ``data-min-width`` embedded by
    :func:`core.rendering.theme.card_shell`.
    """
    detected: int | None = None
    match = _DATA_MIN_WIDTH_RE.search(html or "")
    if match:
        try:
            detected = int(match.group(1))
        except ValueError:
            detected = None

    if min_width is not None:
        target = max(int(min_width), detected or 0)
        width = max(_MIN_VIEWPORT_WIDTH, target + _VIEWPORT_GUTTER)
    elif detected is not None:
        width = max(_MIN_VIEWPORT_WIDTH, detected + _VIEWPORT_GUTTER)
    else:
        width = _MIN_VIEWPORT_WIDTH
    return max(_MIN_VIEWPORT_WIDTH, min(width, _MAX_VIEWPORT_WIDTH))


def validate_png_bytes(data: bytes, *, source: str = "render") -> bytes:
    """Validate that payload begins with the 8-byte PNG magic header."""
    if not isinstance(data, (bytes, bytearray)):
        raise RenderError(f"{source} produced non-bytes payload: {type(data)!r}")
    raw = bytes(data)
    if not raw.startswith(PNG_MAGIC):
        preview = raw[:120].decode("utf-8", "replace").replace("\n", " ")
        raise RenderError(f"{source} returned a non-PNG payload: {preview!r}")
    return raw


async def _read_render_result(result: Any, *, fetch_timeout: float = 30.0) -> bytes:
    """Normalize AstrBot remote T2I path/URL/bytes result into raw PNG bytes."""
    if isinstance(result, (bytes, bytearray)):
        return bytes(result)
    if isinstance(result, Path):
        return await asyncio.to_thread(result.read_bytes)
    if not isinstance(result, str):
        raise RenderError(f"unsupported T2I render result type: {type(result)!r}")

    value = result.strip()
    if not value:
        raise RenderError("T2I fallback returned an empty string")

    if value.startswith(("http://", "https://")):
        import aiohttp

        client_timeout = aiohttp.ClientTimeout(total=fetch_timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.get(value, timeout=client_timeout) as response:
                response.raise_for_status()
                return await response.read()

    if value.startswith("file://"):
        parsed_path = urlparse(value).path
        if parsed_path.startswith("/") and len(parsed_path) > 2 and parsed_path[2] == ":":
            parsed_path = parsed_path[1:]
        return await asyncio.to_thread(Path(unquote(parsed_path)).read_bytes)

    return await asyncio.to_thread(Path(value).read_bytes)


# ── True LRU, byte-bounded, TTL-expiring PNG cache ──────────────────────────
class PngCache:
    """In-memory PNG cache bounded by entry count, total bytes, and TTL."""

    def __init__(
        self,
        *,
        max_entries: int = 32,
        max_bytes: int = 32 * 1024 * 1024,
        ttl: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max(0, int(max_entries))
        self._max_bytes = max(0, int(max_bytes))
        self._ttl = max(0.0, float(ttl))
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._total_bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def ttl(self) -> float:
        return self._ttl

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def __len__(self) -> int:
        return len(self._entries)

    def sweep(self, now: float | None = None) -> int:
        """Remove all expired entries and return how many were evicted."""
        current = self._clock() if now is None else now
        expired_keys = [
            key for key, (expires_at, _payload) in self._entries.items() if expires_at <= current
        ]
        for key in expired_keys:
            _, payload = self._entries.pop(key)
            self._total_bytes -= len(payload)
        if not self._entries:
            self._total_bytes = 0
        return len(expired_keys)

    def get(self, key: str) -> bytes | None:
        """Fetch cached PNG bytes, promoting hit to MRU and sweeping expired keys."""
        now = self._clock()
        self.sweep(now)
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            return None
        expires_at, payload = entry
        if expires_at <= now:
            self._entries.pop(key, None)
            self._total_bytes -= len(payload)
            self._misses += 1
            return None
        self._entries.move_to_end(key)
        self._hits += 1
        return payload

    def put(self, key: str, data: bytes, *, ttl: float | None = None) -> bool:
        """Store PNG bytes under ``key``, evicting LRU entries until within limits."""
        now = self._clock()
        self.sweep(now)
        effective_ttl = self._ttl if ttl is None else max(0.0, float(ttl))
        size = len(data)
        if (
            self._max_entries <= 0
            or self._max_bytes <= 0
            or effective_ttl <= 0.0
            or size > self._max_bytes
        ):
            self.delete(key)
            return False

        existing = self._entries.pop(key, None)
        if existing is not None:
            self._total_bytes -= len(existing[1])

        while self._entries and (
            len(self._entries) >= self._max_entries or self._total_bytes + size > self._max_bytes
        ):
            _, (_, evicted_payload) = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted_payload)
            self._evictions += 1

        self._entries[key] = (now + effective_ttl, data)
        self._total_bytes += size
        return True

    def delete(self, key: str) -> bool:
        """Remove a single entry if present."""
        existing = self._entries.pop(key, None)
        if existing is None:
            return False
        self._total_bytes -= len(existing[1])
        return True

    def clear(self) -> None:
        """Empty the cache completely."""
        self._entries.clear()
        self._total_bytes = 0

    def stats(self) -> dict[str, int]:
        """Return cache telemetry after sweeping expired entries."""
        self.sweep()
        return {
            "entries": len(self._entries),
            "max_entries": self._max_entries,
            "bytes": self._total_bytes,
            "max_bytes": self._max_bytes,
            "hits": self._hits,
            "misses": self._misses,
            "evictions": self._evictions,
        }


# ── Shielded cleanup helper (survives task cancellation without leaks) ──────
async def _await_cleanup_step(
    coro: Awaitable[Any],
    *,
    limit: float = _CLEANUP_TIMEOUT,
    label: str,
) -> tuple[bool, bool]:
    """Await a cleanup coroutine shielded from outer cancellation.

    Returns ``(cancelled, failed)`` where ``cancelled`` records whether an outer
    ``CancelledError`` arrived while waiting and ``failed`` records timeout or
    runtime failure.
    """

    async def _runner() -> None:
        async with asyncio.timeout(limit):
            await coro

    task = asyncio.create_task(_runner())
    cancelled = False
    failed = False
    logged = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except TimeoutError:
            failed = True
            logged = True
            logger.warning(f"[cs2.render] {label}超时({limit:g}s)")
            break
        except Exception as exc:  # noqa: BLE001
            failed = True
            logged = True
            logger.warning(f"[cs2.render] {label}失败: {exc}")
            break
    if task.done() and not task.cancelled():
        exc = task.exception()
        if exc is not None:
            if isinstance(exc, TimeoutError):
                failed = True
                if not logged:
                    logger.warning(f"[cs2.render] {label}超时({limit:g}s)")
            elif isinstance(exc, Exception):
                failed = True
                if not logged:
                    logger.warning(f"[cs2.render] {label}失败: {exc}")
            else:
                raise exc
    return cancelled, failed


# ── Isolated CardRenderer ───────────────────────────────────────────────────
class CardRenderer:
    """Offline headless browser renderer with idle release, cache, and T2I fallback."""

    def __init__(
        self,
        *,
        idle_timeout: float = 60.0,
        render_timeout: float = 45.0,
        t2i_timeout: float = 60.0,
        t2i_fallback: T2IFallback | None = None,
        cache: PngCache | None = None,
        cache_max_entries: int = 32,
        cache_max_bytes: int = 32 * 1024 * 1024,
        cache_ttl: float = 600.0,
        backend: RenderBackend = "auto",
        dpr: float = 2.0,
        settle_ms: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._idle_timeout = max(0.0, float(idle_timeout))
        self._render_timeout = max(1.0, float(render_timeout))
        self._t2i_timeout = max(1.0, float(t2i_timeout))
        self._t2i_fallback = t2i_fallback
        self._cache = (
            cache
            if cache is not None
            else PngCache(
                max_entries=cache_max_entries,
                max_bytes=cache_max_bytes,
                ttl=cache_ttl,
                clock=clock,
            )
        )
        self._backend: RenderBackend = backend
        self._dpr = max(1.0, float(dpr))
        self._settle_ms = max(0, int(settle_ms))
        self._clock = clock

        # Completely isolated locks & browser state (never shared with scraping Fetcher).
        self._render_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._pw: Any = None
        self._camoufox_cm: Any = None
        self._browser: Any = None
        self._active_backend: str | None = None
        self._chromium_unavailable = False
        self._camoufox_unavailable = False

        self._last_activity = 0.0
        self._idle_task: asyncio.Task[None] | None = None
        self._closing = False

        # Telemetry
        self._local_renders = 0
        self._t2i_renders = 0
        self._local_failures = 0

    @classmethod
    def from_config(
        cls,
        cfg: Any,
        *,
        t2i_fallback: T2IFallback | None = None,
        **kwargs: Any,
    ) -> CardRenderer:
        """Create a ``CardRenderer`` reading ``cs2_render_idle_timeout`` from ``cfg``."""
        idle = getattr(cfg, "cs2_render_idle_timeout", 60.0)
        if idle is None:
            idle = 60.0
        return cls(idle_timeout=float(idle), t2i_fallback=t2i_fallback, **kwargs)

    @property
    def cache(self) -> PngCache:
        return self._cache

    @property
    def backend_name(self) -> str | None:
        return self._active_backend

    @property
    def is_browser_running(self) -> bool:
        return self._browser is not None

    @property
    def idle_timeout(self) -> float:
        return self._idle_timeout

    def bind_t2i_fallback(self, fallback: T2IFallback | None) -> None:
        """Bind or clear AstrBot's remote ``html_render`` fallback callback."""
        self._t2i_fallback = fallback

    def status_snapshot(self) -> dict[str, Any]:
        """Return renderer health and cache telemetry for ``/cs2 状态``."""
        idle_age = (
            round(max(0.0, self._clock() - self._last_activity), 1)
            if self._browser is not None and self._last_activity > 0.0
            else None
        )
        return {
            "backend": self._active_backend or self._backend,
            "browser_running": self._browser is not None,
            "idle_timeout_s": self._idle_timeout,
            "idle_age_s": idle_age,
            "local_renders": self._local_renders,
            "t2i_renders": self._t2i_renders,
            "local_failures": self._local_failures,
            "cache": self._cache.stats(),
        }

    async def render(
        self,
        html: str,
        *,
        min_width: int | None = None,
        height: int = 900,
        dpr: float | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - enforced via outer asyncio.timeout
        cache_key: str | None = None,
        use_cache: bool = True,
    ) -> bytes:
        """Render ``html`` to PNG bytes using cache -> local browser -> slim T2I fallback."""
        if self._closing:
            raise RenderError("card renderer is shutting down")

        effective_dpr = self._dpr if dpr is None else max(1.0, float(dpr))
        effective_timeout = self._render_timeout if timeout is None else max(0.05, float(timeout))
        viewport_width = resolve_viewport_width(html, min_width)
        resolved_key = make_cache_key(
            html,
            viewport_width=viewport_width,
            dpr=effective_dpr,
            explicit_key=cache_key,
        )

        if use_cache:
            cached = self._cache.get(resolved_key)
            if cached is not None:
                return cached

        local_exc: Exception | None = None
        if self._backend != "t2i":
            try:
                png = await self._render_local(
                    html,
                    viewport_width=viewport_width,
                    height=max(200, int(height)),
                    dpr=effective_dpr,
                    budget=effective_timeout,
                    cache_key=resolved_key if use_cache else None,
                )
                if use_cache:
                    self._cache.put(resolved_key, png)
                return png
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._local_failures += 1
                local_exc = exc
                if self._t2i_fallback is None:
                    if isinstance(exc, RenderError):
                        raise
                    raise RenderError(f"local card render failed: {exc}") from exc
                logger.warning(f"[cs2.render] 本地渲染失败({exc}), 回退远程 T2I")

        if self._t2i_fallback is None:
            raise RenderError("no local renderer or remote T2I fallback available")

        try:
            png = await self._render_via_t2i(html)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            detail = (
                f"local ({local_exc}) and T2I fallback ({exc}) both failed"
                if local_exc is not None
                else f"T2I fallback failed: {exc}"
            )
            raise RenderError(detail) from exc

        if use_cache:
            self._cache.put(resolved_key, png)
        return png

    async def render_html(
        self,
        html: str,
        *,
        min_width: int | None = None,
        height: int = 900,
        dpr: float | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - forwarded to render()
        cache_key: str | None = None,
        use_cache: bool = True,
    ) -> bytes:
        """Compatibility alias for :meth:`render`."""
        return await self.render(
            html,
            min_width=min_width,
            height=height,
            dpr=dpr,
            timeout=timeout,
            cache_key=cache_key,
            use_cache=use_cache,
        )

    async def _render_local(
        self,
        html: str,
        *,
        viewport_width: int,
        height: int,
        dpr: float,
        budget: float,
        cache_key: str | None,
    ) -> bytes:
        """Acquire ``_render_lock`` inside outer ``asyncio.timeout(budget)`` and render."""
        try:
            async with asyncio.timeout(budget):
                async with self._render_lock:
                    if cache_key is not None:
                        cached = self._cache.get(cache_key)
                        if cached is not None:
                            return cached
                    return await self._render_local_locked(
                        html,
                        viewport_width=viewport_width,
                        height=height,
                        dpr=dpr,
                    )
        except TimeoutError:
            raise RenderError(f"local card render timed out after {budget:g}s") from None

    async def _render_local_locked(
        self,
        html: str,
        *,
        viewport_width: int,
        height: int,
        dpr: float,
    ) -> bytes:
        """Execute offline screenshot while caller holds ``_render_lock``."""
        browser = await self._ensure_browser()
        context: Any = None
        reset_browser = False
        cancelled = False
        try:
            context = await browser.new_context(
                viewport={"width": viewport_width, "height": height},
                device_scale_factor=dpr,
                locale="zh-CN",
                java_script_enabled=False,
                offline=True,
            )
            await context.route("**/*", abort_non_local)
            page = await context.new_page()
            await page.set_content(html, wait_until="load")
            if self._settle_ms > 0:
                await asyncio.sleep(self._settle_ms / 1000.0)
            raw_png = await page.screenshot(full_page=True, type="png")
            png = validate_png_bytes(raw_png, source=f"local:{self._active_backend or 'browser'}")
            self._local_renders += 1
            return png
        except asyncio.CancelledError:
            cancelled = True
            reset_browser = True
            raise
        except RenderError:
            raise
        except Exception as exc:  # noqa: BLE001
            reset_browser = True
            raise RenderError(f"local browser screenshot failed: {exc}") from exc
        finally:
            if context is not None:
                step_cancelled, step_failed = await _await_cleanup_step(
                    self._close_context(context),
                    label="渲染临时 context 关闭",
                )
                cancelled = cancelled or step_cancelled
                if step_failed:
                    reset_browser = True
            if reset_browser:
                step_cancelled, _ = await _await_cleanup_step(
                    self._reset_browser(),
                    limit=_CLEANUP_TIMEOUT * 2,
                    label="异常渲染浏览器重置",
                )
                cancelled = cancelled or step_cancelled
            elif self._browser is not None and not self._closing:
                self._touch_activity()
            if cancelled:
                raise asyncio.CancelledError

    async def _render_via_t2i(self, html: str) -> bytes:
        """Invoke injected AstrBot remote T2I fallback with inline fonts stripped."""
        fallback = self._t2i_fallback
        if fallback is None:
            raise RenderError("remote T2I fallback is not bound")
        slim_html = strip_inline_fonts(html)
        try:
            async with asyncio.timeout(self._t2i_timeout):
                raw_result = await fallback(slim_html)
                payload = await _read_render_result(raw_result, fetch_timeout=30.0)
        except TimeoutError:
            raise RenderError(f"remote T2I render timed out after {self._t2i_timeout:g}s") from None
        png = validate_png_bytes(payload, source="remote:t2i")
        self._t2i_renders += 1
        return png

    # ── Browser lifecycle & backend selection ───────────────────────────────
    async def _ensure_browser(self) -> Any:
        async with self._lifecycle_lock:
            if self._closing:
                raise RenderError("card renderer is shutting down")
            if self._browser is not None:
                is_connected = getattr(self._browser, "is_connected", None)
                if not callable(is_connected) or is_connected():
                    return self._browser
                await self._close_browser_locked()
            return await self._launch_browser_locked()

    async def _launch_browser_locked(self) -> Any:
        """Launch headless Chromium (preferred) or headless Camoufox. Caller holds lifecycle lock."""
        errors: list[str] = []

        if self._backend in ("auto", "playwright") and not self._chromium_unavailable:
            browser = await self._try_launch_playwright(errors)
            if browser is not None:
                self._touch_activity()
                return browser

        if self._backend in ("auto", "camoufox") and not self._camoufox_unavailable:
            browser = await self._try_launch_camoufox(errors)
            if browser is not None:
                self._touch_activity()
                return browser

        detail = "; ".join(errors) if errors else "no backend enabled"
        raise RenderError(f"unable to launch local render browser: {detail}")

    async def _try_launch_playwright(self, errors: list[str]) -> Any | None:
        pw: Any = None
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            self._chromium_unavailable = True
            errors.append(f"playwright not installed ({exc})")
            return None

        try:
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(
                headless=True,
                args=list(_CHROMIUM_RENDER_ARGS),
            )
        except asyncio.CancelledError:
            await self._close_handles(browser=None, pw=pw, camoufox_cm=None)
            raise
        except Exception as exc:  # noqa: BLE001
            await self._close_handles(browser=None, pw=pw, camoufox_cm=None)
            msg = str(exc)
            if "Executable doesn't exist" in msg or "playwright install" in msg:
                self._chromium_unavailable = True
            errors.append(f"playwright chromium failed: {msg}")
            logger.info(f"[cs2.render] Playwright Chromium 不可用({msg}), 尝试备选后端")
            return None

        self._pw = pw
        self._camoufox_cm = None
        self._browser = browser
        self._active_backend = "playwright"
        logger.info("[cs2.render] 本地渲染浏览器已启动(Playwright Chromium headless)")
        return browser

    async def _try_launch_camoufox(self, errors: list[str]) -> Any | None:
        cm: Any = None
        try:
            from camoufox.async_api import AsyncCamoufox
        except ImportError as exc:
            self._camoufox_unavailable = True
            errors.append(f"camoufox not installed ({exc})")
            return None

        try:
            try:
                from camoufox.addons import DefaultAddons

                exclude_addons: list[Any] | None = [DefaultAddons.UBO]
            except Exception:  # noqa: BLE001
                exclude_addons = None

            opts: dict[str, Any] = {
                "headless": True,
                "geoip": False,
                "firefox_user_prefs": dict(_FIREFOX_RENDER_PREFS),
            }
            if exclude_addons:
                opts["exclude_addons"] = exclude_addons

            cm = AsyncCamoufox(**opts)
            browser = await cm.start()
        except asyncio.CancelledError:
            if cm is not None:
                await self._close_camoufox_cm(cm)
            raise
        except Exception as exc:  # noqa: BLE001
            if cm is not None:
                cancelled = await self._close_camoufox_cm(cm)
                if cancelled:
                    raise asyncio.CancelledError from None
            errors.append(f"camoufox headless failed: {exc}")
            logger.warning(f"[cs2.render] Camoufox headless 渲染后端启动失败: {exc}")
            return None

        self._pw = None
        self._camoufox_cm = cm
        self._browser = browser
        self._active_backend = "camoufox"
        logger.info("[cs2.render] 本地渲染浏览器已启动(Camoufox headless)")
        return browser

    # ── Idle watchdog (actually wired & releasing idle render browser) ──────
    def _touch_activity(self) -> None:
        self._last_activity = self._clock()
        if self._idle_timeout <= 0.0 or self._closing or self._browser is None:
            return
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(
                self._idle_watchdog_loop(),
                name="cs2-card-renderer-idle-watchdog",
            )

    async def _idle_watchdog_loop(self) -> None:
        try:
            while not self._closing and self._browser is not None:
                if self._idle_timeout <= 0.0:
                    return
                remaining = self._idle_timeout - (self._clock() - self._last_activity)
                if remaining > 0.0:
                    await asyncio.sleep(min(remaining, 10.0))
                    continue

                try:
                    async with asyncio.timeout(0.5):
                        async with self._render_lock:
                            if self._closing or self._browser is None:
                                return
                            if (self._clock() - self._last_activity) < self._idle_timeout:
                                continue
                            async with self._lifecycle_lock:
                                if self._browser is not None:
                                    backend = self._active_backend or "browser"
                                    await self._close_browser_locked()
                                    logger.info(
                                        f"[cs2.render] 渲染浏览器({backend})空闲超过 "
                                        f"{self._idle_timeout:g}s, 已自动释放内存"
                                    )
                            return
                except TimeoutError:
                    # A render is actively running; re-check after brief pause.
                    await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[cs2.render] 空闲看门狗异常退出: {exc}")

    # ── Safe close / shutdown helpers ───────────────────────────────────────
    async def _reset_browser(self) -> None:
        async with self._lifecycle_lock:
            await self._close_browser_locked()

    async def _close_browser_locked(self) -> None:
        """Close owned browser & driver handles. Caller must hold ``_lifecycle_lock``."""
        browser = self._browser
        pw = self._pw
        cm = self._camoufox_cm
        self._browser = None
        self._pw = None
        self._camoufox_cm = None
        self._active_backend = None
        cancelled = await self._close_handles(browser=browser, pw=pw, camoufox_cm=cm)
        if cancelled:
            raise asyncio.CancelledError

    async def _close_handles(self, *, browser: Any, pw: Any, camoufox_cm: Any) -> bool:
        cancelled = False
        if browser is not None:
            close_fn = getattr(browser, "close", None)
            if callable(close_fn):
                try:
                    res = close_fn()
                except asyncio.CancelledError:
                    cancelled = True
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[cs2.render] 渲染浏览器关闭失败: {exc}")
                else:
                    if inspect.isawaitable(res):
                        step_cancelled, _ = await _await_cleanup_step(
                            res,
                            label="渲染浏览器关闭",
                        )
                        cancelled = cancelled or step_cancelled

        if pw is not None:
            stop_fn = getattr(pw, "stop", None)
            if callable(stop_fn):
                try:
                    res = stop_fn()
                except asyncio.CancelledError:
                    cancelled = True
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[cs2.render] Playwright 驱动关闭失败: {exc}")
                else:
                    if inspect.isawaitable(res):
                        step_cancelled, _ = await _await_cleanup_step(
                            res,
                            label="Playwright 驱动关闭",
                        )
                        cancelled = cancelled or step_cancelled

        if camoufox_cm is not None:
            if await self._close_camoufox_cm(camoufox_cm):
                cancelled = True

        return cancelled

    async def _close_camoufox_cm(self, cm: Any) -> bool:
        cancelled = False
        aexit_failed = False
        aexit = getattr(cm, "__aexit__", None)
        if callable(aexit):
            try:
                res = aexit(None, None, None)
            except asyncio.CancelledError:
                cancelled = True
                aexit_failed = True
            except Exception as exc:  # noqa: BLE001
                aexit_failed = True
                logger.warning(f"[cs2.render] Camoufox 上下文退出失败: {exc}")
            else:
                if inspect.isawaitable(res):
                    step_cancelled, step_failed = await _await_cleanup_step(
                        res,
                        label="Camoufox 渲染驱动关闭",
                    )
                    cancelled = cancelled or step_cancelled
                    aexit_failed = aexit_failed or step_failed

        cm_dict = getattr(cm, "__dict__", None)
        if isinstance(cm_dict, dict) and aexit_failed:
            for attr, method_name, label in (
                ("_playwright", "stop", "Camoufox Playwright 兜底关闭"),
                ("playwright", "stop", "Camoufox Playwright 兜底关闭"),
                ("_connection", "stop_async", "Camoufox Connection 兜底关闭"),
            ):
                target = cm_dict.get(attr)
                method = getattr(target, method_name, None)
                if callable(method):
                    try:
                        res = method()
                    except asyncio.CancelledError:
                        cancelled = True
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[cs2.render] {label}失败: {exc}")
                    else:
                        if inspect.isawaitable(res):
                            step_cancelled, _ = await _await_cleanup_step(res, label=label)
                            cancelled = cancelled or step_cancelled
        return cancelled

    @staticmethod
    async def _close_context(context: Any) -> None:
        close_fn = getattr(context, "close", None)
        if callable(close_fn):
            res = close_fn()
            if inspect.isawaitable(res):
                await res

    async def shutdown(self) -> None:
        """Stop the idle watchdog and cleanly release any active render browser."""
        self._closing = True
        idle_task = self._idle_task
        self._idle_task = None
        if idle_task is not None and not idle_task.done():
            idle_task.cancel()
            await asyncio.gather(idle_task, return_exceptions=True)

        async with self._lifecycle_lock:
            await self._close_browser_locked()

    async def close(self) -> None:
        """Alias for :meth:`shutdown`."""
        await self.shutdown()
