"""v2.0 decoupled HLTV scraping & throttling layer.

Provides fair priority scheduling, sliding-window RPM limiting, exponential
block backoff, pure challenge detection with pluggable handling, standard
``aiohttp`` transport with strict post-redirect allowlists and proxy credential
redaction, official Valve GitHub VRS fetching, and a single-flight SWR
:class:`Fetcher` facade.
"""

from .browser import BrowserSolver
from .challenge import (
    ChallengeHandler,
    DefaultChallengeHandler,
    extract_html_title,
    is_challenge_html,
    is_error_html,
    is_xml_ready,
)
from .fetcher import Fetcher, FetcherProtocol, HealthCheckResult, PageCacheProtocol
from .gate import (
    PRIORITY_LIVE,
    PRIORITY_RANK,
    PRIORITY_SCAN,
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
    DEFAULT_USER_AGENT,
    PAGE_HOSTS,
    STORAGE_STATE_FILENAME,
    ConditionalTextResult,
    DomainCookieStore,
    HttpClient,
    ScopedCookie,
    is_allowed_url,
    parse_retry_after,
    require_allowed_url,
    resolve_proxy,
    split_http_proxy,
)
from .turnstile import TurnstileAutoSolver, TurnstileChallengeHandler
from .vrs_source import (
    GITHUB_ALLOWED_HOSTS,
    VALVE_VRS_LIVE_API_URL,
    VALVE_VRS_RAW_URL,
    VALVE_VRS_REPO,
    extract_snapshot_date,
    fetch_valve_vrs,
    fetch_valve_vrs_snapshot,
    parse_valve_vrs_csv,
    parse_valve_vrs_json,
    parse_valve_vrs_markdown,
)

__all__ = [
    "ASSET_HOSTS",
    "DEFAULT_USER_AGENT",
    "GITHUB_ALLOWED_HOSTS",
    "PAGE_HOSTS",
    "PRIORITY_LIVE",
    "PRIORITY_RANK",
    "PRIORITY_SCAN",
    "PRIORITY_USER",
    "PRIORITY_WARM",
    "STORAGE_STATE_FILENAME",
    "VALVE_VRS_LIVE_API_URL",
    "VALVE_VRS_RAW_URL",
    "VALVE_VRS_REPO",
    "BrowserSolver",
    "ChallengeBackoff",
    "ChallengeHandler",
    "ConditionalTextResult",
    "DefaultChallengeHandler",
    "DomainCookieStore",
    "FairPriorityGate",
    "FetchPriority",
    "Fetcher",
    "FetcherProtocol",
    "HealthCheckResult",
    "HttpClient",
    "PageCacheProtocol",
    "RpmLimiter",
    "ScopedCookie",
    "TurnstileAutoSolver",
    "TurnstileChallengeHandler",
    "extract_html_title",
    "extract_snapshot_date",
    "fetch_valve_vrs",
    "fetch_valve_vrs_snapshot",
    "is_allowed_url",
    "is_challenge_html",
    "is_error_html",
    "is_xml_ready",
    "normalize_priority",
    "parse_retry_after",
    "parse_valve_vrs_csv",
    "parse_valve_vrs_json",
    "parse_valve_vrs_markdown",
    "require_allowed_url",
    "resolve_proxy",
    "split_http_proxy",
]
