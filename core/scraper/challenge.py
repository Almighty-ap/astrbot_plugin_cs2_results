"""Pure Cloudflare / WAF challenge detection and pluggable block handling.

This module intentionally performs **detection and backoff reporting only**.
It does NOT implement automated CAPTCHA/Turnstile solving, synthetic cursor
clicking, managed-challenge waiting, or browser fingerprint evasion.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from typing import Protocol, runtime_checkable

from core.domain.errors import FetchBlockedError
from core.security import redact_proxy_url

from .gate import ChallengeBackoff

_logger = logging.getLogger("cs2_results.scraper.challenge")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

_CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "ddos-guard",
    "checking your browser",
)

_STRONG_CHALLENGE_HTML_MARKERS = (
    "_cf_chl_opt",
    "/cdn-cgi/challenge-platform/",
    "cf-browser-verification",
    "sorry, you have been blocked",
    "checking if the site connection is secure",
)

_ERROR_TITLE_MARKERS = (
    "access denied",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "internal server error",
    "page not found",
    "web server is down",
    "origin is unreachable",
    "sorry, you have been blocked",
)

_XML_ROOT_RE = re.compile(
    r"^\s*(?:<\?xml\b[^>]*\?>\s*)?(?:<!--.*?-->\s*)*<(?:rss|feed|rdf:rdf|xml)\b",
    re.IGNORECASE | re.DOTALL,
)


def extract_html_title(html_text: str) -> str:
    """Extract and unescape the HTML ``<title>`` text (empty string if absent)."""
    if not html_text:
        return ""
    match = _TITLE_RE.search(html_text[:32000])
    if not match:
        return ""
    return html_lib.unescape(_TAG_RE.sub(" ", match.group(1))).strip()


def is_challenge_html(html: str, status_code: int = 200) -> bool:
    """Detect whether an HTTP response is a Cloudflare / WAF challenge or block page.

    Deliberately avoids false positives on legitimate pages that merely include
    a third-party script reference to ``challenges.cloudflare.com`` while still
    containing normal HLTV document content.
    """
    sample = (html or "")[:24000]
    lowered = sample.lower()
    title = extract_html_title(sample).lower()

    if any(marker in title for marker in _CHALLENGE_TITLE_MARKERS):
        return True

    if any(marker in lowered for marker in _STRONG_CHALLENGE_HTML_MARKERS):
        return True

    if "cloudflare ray id" in lowered and (
        "access denied" in lowered
        or "you have been blocked" in lowered
        or "attention required" in lowered
        or status_code in (403, 429, 503)
    ):
        return True

    if "enable javascript and cookies to continue" in lowered and (
        "cloudflare" in lowered or "cf-" in lowered
    ):
        return True

    # On explicit block/rate-limit HTTP statuses (403 / 429 / 503), treat
    # challenge-styled or empty/non-HLTV responses as blocked.
    if status_code in (403, 429, 503):
        if status_code == 429:
            return True
        if "hltv.org" not in title:
            if not lowered.strip():
                return True
            if (
                "cloudflare" in lowered
                or "cf-turnstile" in lowered
                or "access denied" in lowered
                or "captcha" in lowered
                or "verify you are human" in lowered
            ):
                return True

    return False


def is_error_html(html: str, *, require_hltv_title: bool = True) -> bool:
    """Detect generic server, proxy, or ISP error HTML pages that must not be cached."""
    if not html or not html.strip():
        return True
    title = extract_html_title(html).strip().lower()
    if any(marker in title for marker in _ERROR_TITLE_MARKERS):
        return True
    if require_hltv_title and "hltv.org" not in title:
        return True
    sample = html[:12000].lower()
    return "sorry, you have been blocked" in sample or (
        "cloudflare ray id" in sample and "access denied" in sample
    )


def is_xml_ready(text: str) -> bool:
    """Return True when ``text`` looks like a complete RSS/Atom/XML document.

    Prevents HTML challenge wrappers or proxy error pages from being accepted
    as XML feeds.
    """
    if not text:
        return False
    stripped = text.lstrip("\ufeff \t\r\n")
    if len(stripped) < 40:
        return False
    head = stripped[:4096].lower()
    if head.startswith(("<!doctype html", "<html")):
        return False
    if is_challenge_html(stripped):
        return False
    if _XML_ROOT_RE.match(stripped):
        return ("</rss>" in text.lower()) or ("</feed>" in text.lower()) or ("<item" in head) or (
            "<entry" in head
        ) or ("</rdf:rdf>" in text.lower())
    return False


@runtime_checkable
class ChallengeHandler(Protocol):
    """Pluggable hook invoked when an upstream challenge or block is detected."""

    async def handle(
        self,
        url: str,
        *,
        priority: str,
        reason: str,
    ) -> str | None:
        """Handle a detected block for ``url``; return fallback HTML or ``None``."""
        ...


class DefaultChallengeHandler:
    """Default compliant challenge handler: record backoff and report the block.

    Never attempts automated CAPTCHA/Turnstile bypass or fingerprint evasion.
    """

    def __init__(
        self,
        backoff: ChallengeBackoff | None = None,
        *,
        raise_on_block: bool = True,
    ) -> None:
        self._backoff = backoff
        self._raise_on_block = raise_on_block

    async def handle(
        self,
        url: str,
        *,
        priority: str,
        reason: str,
    ) -> str | None:
        safe_reason = redact_proxy_url(reason)
        retry_after: float | None = None
        if self._backoff is not None:
            retry_after = self._backoff.record_failure()
            _logger.warning(
                "[cs2.scraper] 上游访问受限 (%s, priority=%s)，已触发退避 %.1f 分钟: %s",
                safe_reason,
                priority,
                retry_after / 60.0,
                redact_proxy_url(url),
            )
        else:
            _logger.warning(
                "[cs2.scraper] 上游访问受限 (%s, priority=%s): %s",
                safe_reason,
                priority,
                redact_proxy_url(url),
            )
        if self._raise_on_block:
            raise FetchBlockedError(
                safe_reason,
                url=url,
                retry_after=retry_after,
            )
        return None


__all__ = [
    "ChallengeHandler",
    "DefaultChallengeHandler",
    "extract_html_title",
    "is_challenge_html",
    "is_error_html",
    "is_xml_ready",
]
