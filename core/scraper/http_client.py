"""Standard async HTTP client (``aiohttp``) for HLTV data retrieval.

Key guarantees:
- Strict allowlist validation on the initial URL AND every redirect hop
  (``allow_redirects=False`` with bounded manual hop following so cookies and
  requests never leak to disallowed hosts).
- Domain-scoped, path-scoped, expiry-checked cookie matching (optional
  ``storage_state.json`` reader that never flattens cookies across hosts).
- Proxy credential redaction on every log line and exception message via
  :func:`core.security.redact_proxy_url`.
- HTTP ``403`` / ``429`` / ``503`` and challenge-body detection BEFORE raising
  generic HTTP errors, plus strict ``304 Not Modified`` handling for RSS feeds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus, unquote, urljoin, urlsplit, urlunsplit

if TYPE_CHECKING:
    import aiohttp

from core.config import Config
from core.domain.errors import FetchBlockedError, FetchNetworkError, FetchTimeoutError
from core.security import HLTV_BASE, redact_proxy_url

from .challenge import is_challenge_html, is_error_html

_logger = logging.getLogger("cs2_results.scraper.http")

PAGE_HOSTS: frozenset[str] = frozenset({"hltv.org", "www.hltv.org"})
ASSET_HOSTS: frozenset[str] = frozenset({"hltv.org", "www.hltv.org", "img-cdn.hltv.org"})
STORAGE_STATE_FILENAME = "playwright_storage_state.json"
DEFAULT_USER_AGENT = "AstrBot-CS2-Results/2.0 (HLTV Reader; +https://github.com)"

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5


@dataclass(frozen=True, slots=True)
class ConditionalTextResult:
    """Result of a conditional GET request (e.g. RSS/XML with ETag / Last-Modified)."""

    text: str | None = None
    etag: str = ""
    last_modified: str = ""
    not_modified: bool = False


@dataclass(frozen=True, slots=True)
class ScopedCookie:
    """A single cookie retaining RFC 6265 scope attributes."""

    name: str
    value: str
    domain: str
    host_only: bool
    path: str = "/"
    expires: float = -1.0
    secure: bool = False

    def matches(self, url: str, *, now: float | None = None) -> bool:
        """Return True iff this cookie is valid and in scope for ``url``."""
        try:
            parsed = urlsplit(url)
        except ValueError:
            return False
        scheme = parsed.scheme.lower()
        if self.secure and scheme != "https":
            return False
        host = (parsed.hostname or "").rstrip(".").lower()
        if not host:
            return False
        cookie_domain = self.domain.lstrip(".").rstrip(".").lower()
        if not cookie_domain:
            return False
        if self.host_only:
            if host != cookie_domain:
                return False
        elif host != cookie_domain and not host.endswith("." + cookie_domain):
            return False

        req_path = parsed.path or "/"
        cookie_path = self.path or "/"
        if cookie_path != "/":
            normalized_cp = cookie_path.rstrip("/")
            if req_path != normalized_cp and not req_path.startswith(normalized_cp + "/"):
                return False

        if self.expires > 0:
            check_now = time.time() if now is None else now
            if self.expires <= check_now:
                return False
        return True


class DomainCookieStore:
    """Read-only, domain-scoped cookie loader backed by a Playwright storage_state file."""

    def __init__(self, state_path: Path | None = None) -> None:
        self._path = state_path
        self._file_sig: tuple[int, int] | None = None
        self._cookies: list[ScopedCookie] = []

    @property
    def path(self) -> Path | None:
        return self._path

    def load_from_dict(self, data: Any) -> list[ScopedCookie]:
        """Parse a storage_state dictionary into scoped cookies."""
        if not isinstance(data, dict):
            return []
        raw_cookies = data.get("cookies")
        if not isinstance(raw_cookies, list):
            return []
        parsed: list[ScopedCookie] = []
        for item in raw_cookies:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "").strip()
            raw_domain = str(item.get("domain") or "").strip()
            if not name or not value or not raw_domain:
                continue
            host_only = not raw_domain.startswith(".")
            domain = raw_domain.lstrip(".").rstrip(".").lower()
            path = str(item.get("path") or "/")
            if not path.startswith("/"):
                path = "/"
            try:
                expires = float(item.get("expires", -1) or -1)
            except (TypeError, ValueError):
                expires = -1.0
            secure = bool(item.get("secure", False))
            parsed.append(
                ScopedCookie(
                    name=name,
                    value=value,
                    domain=domain,
                    host_only=host_only,
                    path=path,
                    expires=expires,
                    secure=secure,
                )
            )
        return parsed

    def _reload_if_changed(self) -> None:
        if self._path is None:
            return
        try:
            stat = self._path.stat()
        except OSError:
            self._cookies = []
            self._file_sig = None
            return
        sig = (stat.st_mtime_ns, stat.st_size)
        if sig == self._file_sig:
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.warning(
                "[cs2.scraper] 忽略损坏的 storage_state 文件 %s: %s",
                self._path.name,
                exc,
            )
            self._cookies = []
            self._file_sig = sig
            return
        self._cookies = self.load_from_dict(data)
        self._file_sig = sig

    def set_cookies(self, cookies: list[ScopedCookie]) -> None:
        """Explicitly set in-memory scoped cookies (useful for tests or DI)."""
        self._cookies = list(cookies)

    def cookies_for_url(self, url: str, *, now: float | None = None) -> dict[str, str]:
        """Return only cookies whose domain, path, scheme, and expiry match ``url``."""
        self._reload_if_changed()
        if not self._cookies:
            return {}
        check_now = time.time() if now is None else now
        matched: dict[str, str] = {}
        # Prefer more specific paths when names collide (longest path wins).
        ordered = sorted(self._cookies, key=lambda c: (len(c.path), not c.host_only))
        for cookie in ordered:
            if cookie.matches(url, now=check_now):
                matched[cookie.name] = cookie.value
        return matched


def is_allowed_url(url: str, hosts: frozenset[str]) -> bool:
    """Return True iff ``url`` is an HTTPS URL on one of the exact allowed ``hosts``."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").rstrip(".").lower()
    return (
        parsed.scheme.lower() == "https"
        and parsed.username is None
        and parsed.password is None
        and "@" not in parsed.netloc
        and port in (None, 443)
        and host in hosts
    )


def require_allowed_url(url: str, hosts: frozenset[str]) -> None:
    """Raise ``ValueError`` if ``url`` is outside the permitted host allowlist."""
    if not is_allowed_url(url, hosts):
        raise ValueError(f"blocked disallowed URL: {redact_proxy_url(url)!r}")


def resolve_proxy(cfg: Config) -> str | None:
    """Resolve outbound proxy from plugin config or standard environment variables."""
    configured = (getattr(cfg, "cs2_proxy_url", "") or "").strip()
    if configured:
        return configured
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return None


def split_http_proxy(
    proxy_url: str | None,
) -> tuple[str | None, tuple[str, str] | None]:
    """Split ``http(s)://user:pass@host:port`` into clean URL and optional ``(user, pass)``."""
    if not proxy_url:
        return None, None
    parsed = urlsplit(proxy_url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return proxy_url.strip(), None
    creds: tuple[str, str] | None = None
    if parsed.username is not None or parsed.password is not None:
        creds = (
            unquote(parsed.username or ""),
            unquote(parsed.password or ""),
        )
    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    netloc = f"{hostname}:{parsed.port}" if parsed.port is not None else hostname
    clean_url = urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))
    return clean_url, creds


def _import_aiohttp() -> Any:
    try:
        import aiohttp
    except ImportError as exc:
        raise FetchNetworkError(
            "aiohttp is required for outbound HTTP requests",
            url="",
        ) from exc
    return aiohttp


def _maybe_aiohttp() -> Any | None:
    try:
        import aiohttp
    except ImportError:
        return None
    return aiohttp


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta seconds or HTTP-date)."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    if raw.isdigit():
        return float(int(raw))
    try:
        target = parsedate_to_datetime(raw)
        delta = target.timestamp() - time.time()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True, slots=True)
class _RawResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes


class HttpClient:
    """Standard async HTTP client built on ``aiohttp.ClientSession``."""

    def __init__(
        self,
        cfg: Config,
        *,
        data_dir: Path | None = None,
        session: aiohttp.ClientSession | None = None,
        cookie_store: DomainCookieStore | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        max_redirects: int = _MAX_REDIRECTS,
    ) -> None:
        self._cfg = cfg
        self._external_session = session
        self._owned_session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        self._user_agent = user_agent
        self._max_redirects = max(0, int(max_redirects))
        if cookie_store is not None:
            self._cookie_store = cookie_store
        elif data_dir is not None:
            self._cookie_store = DomainCookieStore(Path(data_dir) / STORAGE_STATE_FILENAME)
        else:
            self._cookie_store = DomainCookieStore(None)

    @property
    def proxy_url(self) -> str | None:
        return resolve_proxy(self._cfg)

    @property
    def proxy_configured(self) -> bool:
        return bool(self.proxy_url)

    def _timeout_seconds(self) -> float:
        nav_ms = float(getattr(self._cfg, "cs2_nav_timeout", 45000))
        return max(5.0, min(nav_ms / 1000.0, 120.0))

    async def _ensure_session(
        self,
    ) -> tuple[Any, str | None, Any]:
        proxy = self.proxy_url
        scheme = urlsplit(proxy).scheme.lower() if proxy else ""
        http_proxy: str | None = None
        proxy_auth: Any = None
        if proxy and scheme in ("http", "https"):
            http_proxy, creds = split_http_proxy(proxy)
            if creds is not None:
                aiohttp_mod = _maybe_aiohttp()
                proxy_auth = aiohttp_mod.BasicAuth(*creds) if aiohttp_mod is not None else creds

        if self._external_session is not None:
            return self._external_session, http_proxy, proxy_auth

        aiohttp_mod = _import_aiohttp()
        async with self._session_lock:
            if self._owned_session is not None and not self._owned_session.closed:
                return self._owned_session, http_proxy, proxy_auth

            connector: Any = None
            if proxy and scheme in ("socks4", "socks5", "socks5h"):
                try:
                    from aiohttp_socks import ProxyConnector  # type: ignore[import-not-found]
                except ImportError as exc:
                    safe_proxy = redact_proxy_url(proxy)
                    _logger.warning(
                        "[cs2.scraper] 代理 %s 为 SOCKS 协议但未安装 aiohttp_socks",
                        safe_proxy,
                    )
                    raise FetchNetworkError(
                        f"SOCKS proxy configured ({safe_proxy}) but aiohttp_socks is not installed",
                        url="",
                    ) from exc
                connector = ProxyConnector.from_url(proxy)

            timeout = aiohttp_mod.ClientTimeout(total=self._timeout_seconds())
            self._owned_session = aiohttp_mod.ClientSession(
                connector=connector,
                timeout=timeout,
                cookie_jar=aiohttp_mod.DummyCookieJar(),
                trust_env=False,
            )
            return self._owned_session, http_proxy, proxy_auth

    async def _get(
        self,
        url: str,
        *,
        allowed_hosts: frozenset[str],
        headers: dict[str, str],
    ) -> _RawResponse:
        require_allowed_url(url, allowed_hosts)
        session, http_proxy, proxy_auth = await self._ensure_session()
        current_url = url
        aiohttp_mod = _maybe_aiohttp()
        request_timeout: Any = (
            aiohttp_mod.ClientTimeout(total=self._timeout_seconds())
            if aiohttp_mod is not None
            else self._timeout_seconds()
        )
        client_error_types: tuple[type[BaseException], ...] = (
            (aiohttp_mod.ClientError, OSError) if aiohttp_mod is not None else (OSError,)
        )

        for hop in range(self._max_redirects + 1):
            req_headers = {"User-Agent": self._user_agent, **headers}
            scoped_cookies = self._cookie_store.cookies_for_url(current_url)
            try:
                async with session.get(
                    current_url,
                    headers=req_headers,
                    cookies=scoped_cookies or None,
                    proxy=http_proxy,
                    proxy_auth=proxy_auth,
                    allow_redirects=False,
                    timeout=request_timeout,
                ) as resp:
                    status = int(resp.status)
                    resp_headers = {k.lower(): str(v) for k, v in resp.headers.items()}
                    final_url = str(resp.url) or current_url

                    if status in _REDIRECT_STATUSES and "location" in resp_headers:
                        if hop >= self._max_redirects:
                            raise FetchNetworkError(
                                f"too many redirects ({self._max_redirects}) for {redact_proxy_url(url)}",
                                url=final_url,
                                status_code=status,
                            )
                        next_url = urljoin(final_url, resp_headers["location"].strip())
                        if not is_allowed_url(next_url, allowed_hosts):
                            safe_next = redact_proxy_url(next_url)
                            _logger.warning(
                                "[cs2.scraper] 已阻止重定向至非白名单主机: %s -> %s",
                                redact_proxy_url(current_url),
                                safe_next,
                            )
                            raise FetchNetworkError(
                                f"blocked redirect to disallowed host: {safe_next}",
                                url=safe_next,
                                status_code=status,
                            )
                        current_url = next_url
                        continue

                    if not is_allowed_url(final_url, allowed_hosts):
                        safe_final = redact_proxy_url(final_url)
                        raise FetchNetworkError(
                            f"blocked post-redirect host: {safe_final}",
                            url=safe_final,
                            status_code=status,
                        )
                    body = await resp.read()
                    return _RawResponse(
                        url=final_url,
                        status=status,
                        headers=resp_headers,
                        body=body,
                    )
            except asyncio.CancelledError:
                raise
            except (FetchBlockedError, FetchTimeoutError, FetchNetworkError):
                raise
            except (TimeoutError, asyncio.TimeoutError) as exc:
                safe_msg = redact_proxy_url(str(exc) or "request timed out")
                raise FetchTimeoutError(
                    f"HTTP timeout for {redact_proxy_url(current_url)}: {safe_msg}",
                    url=current_url,
                    timeout_seconds=self._timeout_seconds(),
                ) from exc
            except client_error_types as exc:
                safe_msg = redact_proxy_url(str(exc))
                raise FetchNetworkError(
                    f"HTTP client error for {redact_proxy_url(current_url)}: {safe_msg}",
                    url=current_url,
                ) from exc

        raise FetchNetworkError(
            f"redirect loop aborted for {redact_proxy_url(url)}",
            url=url,
        )

    @staticmethod
    def _decode_body(body: bytes, content_type: str) -> str:
        charset = "utf-8"
        if "charset=" in content_type:
            raw_cs = content_type.split("charset=", 1)[1].split(";", 1)[0].strip().strip("\"'")
            if raw_cs:
                charset = raw_cs
        try:
            return body.decode(charset, errors="replace")
        except LookupError:
            return body.decode("utf-8", errors="replace")

    async def fetch_html(
        self,
        url: str,
        *,
        require_hltv_title: bool = True,
    ) -> str:
        """Fetch an HLTV HTML page, detecting blocks before HTTP error checks."""
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = await self._get(url, allowed_hosts=PAGE_HOSTS, headers=headers)
        content_type = resp.headers.get("content-type", "").lower()
        html_text = self._decode_body(resp.body, content_type)
        retry_after = parse_retry_after(resp.headers.get("retry-after"))

        if resp.status in (403, 429, 503) or is_challenge_html(html_text, status_code=resp.status):
            if is_challenge_html(html_text, status_code=resp.status) or resp.status in (403, 429):
                raise FetchBlockedError(
                    f"upstream blocked/challenged (HTTP {resp.status})",
                    url=resp.url,
                    status_code=resp.status,
                    retry_after=retry_after,
                )

        if resp.status >= 400:
            raise FetchNetworkError(
                f"HTTP {resp.status} for {redact_proxy_url(resp.url)}",
                url=resp.url,
                status_code=resp.status,
            )

        if content_type.startswith(("application/json", "text/plain", "image/")):
            raise FetchNetworkError(
                f"unexpected non-HTML content-type {content_type!r}",
                url=resp.url,
                status_code=resp.status,
            )

        if is_error_html(html_text, require_hltv_title=require_hltv_title):
            raise FetchNetworkError(
                f"rejected error HTML document for {redact_proxy_url(resp.url)}",
                url=resp.url,
                status_code=resp.status,
            )
        return html_text

    async def fetch_search(self, term: str) -> str:
        """Query HLTV's typeahead search endpoint and return raw JSON text."""
        cleaned = (term or "").strip()
        if not cleaned:
            raise ValueError("search term must not be empty")
        url = f"{HLTV_BASE}/search?term={quote_plus(cleaned)}"
        headers = {
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{HLTV_BASE}/matches",
        }
        resp = await self._get(url, allowed_hosts=PAGE_HOSTS, headers=headers)
        content_type = resp.headers.get("content-type", "").lower()
        text = self._decode_body(resp.body, content_type)
        retry_after = parse_retry_after(resp.headers.get("retry-after"))

        if resp.status in (403, 429, 503) or is_challenge_html(text, status_code=resp.status):
            if is_challenge_html(text, status_code=resp.status) or resp.status in (403, 429):
                raise FetchBlockedError(
                    f"search blocked/challenged (HTTP {resp.status})",
                    url=resp.url,
                    status_code=resp.status,
                    retry_after=retry_after,
                )

        if resp.status != 200:
            raise FetchNetworkError(
                f"search failed with HTTP {resp.status}",
                url=resp.url,
                status_code=resp.status,
            )
        return text

    async def fetch_conditional_text(
        self,
        url: str,
        *,
        accept: str = "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        etag: str = "",
        last_modified: str = "",
    ) -> ConditionalTextResult:
        """Fetch RSS/XML/text with ``If-None-Match`` / ``If-Modified-Since`` support."""
        headers: dict[str, str] = {"Accept": accept}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        resp = await self._get(url, allowed_hosts=PAGE_HOSTS, headers=headers)
        resp_etag = resp.headers.get("etag", "").strip()
        resp_modified = resp.headers.get("last-modified", "").strip()

        if resp.status == 304:
            return ConditionalTextResult(
                text=None,
                etag=resp_etag or etag,
                last_modified=resp_modified or last_modified,
                not_modified=True,
            )

        content_type = resp.headers.get("content-type", "").lower()
        body_text = self._decode_body(resp.body, content_type)
        retry_after = parse_retry_after(resp.headers.get("retry-after"))

        if resp.status in (403, 429, 503) or is_challenge_html(body_text, status_code=resp.status):
            if is_challenge_html(body_text, status_code=resp.status) or resp.status in (403, 429):
                raise FetchBlockedError(
                    f"conditional text blocked/challenged (HTTP {resp.status})",
                    url=resp.url,
                    status_code=resp.status,
                    retry_after=retry_after,
                )

        if resp.status >= 400:
            raise FetchNetworkError(
                f"HTTP {resp.status} for {redact_proxy_url(resp.url)}",
                url=resp.url,
                status_code=resp.status,
            )

        return ConditionalTextResult(
            text=body_text,
            etag=resp_etag,
            last_modified=resp_modified,
            not_modified=False,
        )

    async def fetch_bytes(
        self,
        url: str,
        *,
        accept: str = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        allowed_hosts: frozenset[str] = ASSET_HOSTS,
        require_image: bool = True,
    ) -> bytes:
        """Download binary asset bytes with strict host allowlist enforcement."""
        headers = {
            "Accept": accept,
            "Referer": f"{HLTV_BASE}/",
        }
        resp = await self._get(url, allowed_hosts=allowed_hosts, headers=headers)
        content_type = resp.headers.get("content-type", "").lower()
        retry_after = parse_retry_after(resp.headers.get("retry-after"))

        if resp.status in (403, 429, 503):
            # imgix signed-logo expiry returns 403 text/plain, distinct from CF HTML blocks.
            if resp.status == 403 and content_type.startswith("text/plain"):
                raise FetchNetworkError(
                    f"asset signature expired or forbidden (HTTP 403 text/plain): {redact_proxy_url(resp.url)}",
                    url=resp.url,
                    status_code=403,
                )
            sample = self._decode_body(resp.body[:24000], content_type)
            if resp.status == 429 or is_challenge_html(sample, status_code=resp.status):
                raise FetchBlockedError(
                    f"asset fetch blocked/challenged (HTTP {resp.status})",
                    url=resp.url,
                    status_code=resp.status,
                    retry_after=retry_after,
                )

        if resp.status >= 400:
            raise FetchNetworkError(
                f"asset HTTP {resp.status} for {redact_proxy_url(resp.url)}",
                url=resp.url,
                status_code=resp.status,
            )

        if not resp.body:
            raise FetchNetworkError(
                f"empty asset response for {redact_proxy_url(resp.url)}",
                url=resp.url,
                status_code=resp.status,
            )

        if require_image and not content_type.startswith("image/"):
            sample = self._decode_body(resp.body[:24000], content_type)
            if is_challenge_html(sample, status_code=resp.status):
                raise FetchBlockedError(
                    "asset response returned challenge HTML",
                    url=resp.url,
                    status_code=resp.status,
                    retry_after=retry_after,
                )
            raise FetchNetworkError(
                f"invalid asset content-type {content_type!r}",
                url=resp.url,
                status_code=resp.status,
            )

        return resp.body

    async def download_logo(self, url: str) -> bytes:
        """Download a team or event logo from the HLTV asset allowlist."""
        return await self.fetch_bytes(
            url,
            allowed_hosts=ASSET_HOSTS,
            require_image=True,
        )

    async def close(self) -> None:
        """Close the internally owned ``aiohttp.ClientSession`` if open."""
        async with self._session_lock:
            session = self._owned_session
            self._owned_session = None
        if session is not None and not session.closed:
            await session.close()


__all__ = [
    "ASSET_HOSTS",
    "DEFAULT_USER_AGENT",
    "PAGE_HOSTS",
    "STORAGE_STATE_FILENAME",
    "ConditionalTextResult",
    "DomainCookieStore",
    "HttpClient",
    "ScopedCookie",
    "is_allowed_url",
    "parse_retry_after",
    "require_allowed_url",
    "resolve_proxy",
    "split_http_proxy",
]
