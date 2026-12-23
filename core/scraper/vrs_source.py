"""Lightweight zero-CF Valve Regional Standings (VRS) fetcher from GitHub.

Pulls directly from Valve's official repository
``ValveSoftware/counter-strike_regional_standings`` (raw Markdown/JSON/CSV
snapshots) with a short timeout so callers can obtain official global VRS
rankings without touching Cloudflare, and fall back cleanly to HLTV if GitHub
is unreachable or the upstream layout changes.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

if TYPE_CHECKING:
    import aiohttp

from core.domain.models import RankingEntry
from core.security import redact_proxy_url

from .http_client import DEFAULT_USER_AGENT, is_allowed_url, split_http_proxy

_logger = logging.getLogger("cs2_results.scraper.vrs_source")

VALVE_VRS_REPO = "ValveSoftware/counter-strike_regional_standings"
VALVE_VRS_RAW_URL = (
    f"https://raw.githubusercontent.com/{VALVE_VRS_REPO}/main/live/standings_global.md"
)
VALVE_VRS_LIVE_API_URL = (
    f"https://api.github.com/repos/{VALVE_VRS_REPO}/contents/live"
)
GITHUB_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"raw.githubusercontent.com", "api.github.com", "github.com"}
)

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_STYLE_RE = re.compile(r"[*_`]+")
_COACH_SUFFIX_RE = re.compile(r"\s*\(\s*coach\s*:[^)]*\)\s*", re.IGNORECASE)
_INT_RE = re.compile(r"-?\d[\d,]*")
_DATE_YMD_RE = re.compile(r"(20\d{2})[_-](\d{2})[_-](\d{2})")
_YEAR_DIR_RE = re.compile(r"^20\d{2}$")
_REGION_MAP: dict[str, str] = {
    "europe": "EU",
    "eu": "EU",
    "americas": "AM",
    "america": "AM",
    "na": "AM",
    "sa": "AM",
    "am": "AM",
    "asia": "AS",
    "as": "AS",
    "oceania": "AS",
}


def _clean_md_cell(value: str) -> str:
    text = _MD_LINK_RE.sub(r"\1", value or "")
    text = _MD_STYLE_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value)
    match = _INT_RE.search(str(value or ""))
    if not match:
        return None
    try:
        return int(match.group(0).replace(",", ""))
    except ValueError:
        return None


def _normalize_region(raw: str) -> str:
    cleaned = _clean_md_cell(raw).lower()
    if not cleaned:
        return ""
    for key, code in _REGION_MAP.items():
        if cleaned == key or cleaned.startswith(key + " ") or cleaned.startswith(key + "/"):
            return code
    return cleaned.upper()[:8]


def _parse_roster(raw: Any) -> list[tuple[str, str]]:
    if isinstance(raw, list):
        players: list[tuple[str, str]] = []
        for item in raw:
            if isinstance(item, dict):
                nick = str(item.get("nick") or item.get("name") or "").strip()
                pid = str(item.get("id") or item.get("player_id") or "").strip()
                if nick:
                    players.append((pid, nick))
            else:
                nick = _clean_md_cell(str(item))
                if nick:
                    players.append(("", nick))
        return players
    text = _COACH_SUFFIX_RE.sub("", _clean_md_cell(str(raw or "")))
    if not text:
        return []
    parts = [p.strip() for p in re.split(r"[,;/]+", text) if p.strip()]
    return [("", nick) for nick in parts]


def extract_snapshot_date(source_hint: str) -> str:
    """Extract a ``YYYY-MM-DD`` snapshot date from a filename or Markdown header."""
    match = _DATE_YMD_RE.search(source_hint or "")
    if not match:
        return ""
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"


def parse_valve_vrs_markdown(
    markdown_text: str,
    *,
    updated_at: float | None = None,
) -> list[RankingEntry]:
    """Parse Valve's official Markdown global standings table into :class:`RankingEntry` rows."""
    if not markdown_text:
        return []
    ts = time.time() if updated_at is None else updated_at
    lines = markdown_text.splitlines()
    entries: list[RankingEntry] = []

    header_cols: list[str] | None = None
    in_table = False

    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            if in_table and entries:
                break
            header_cols = None
            in_table = False
            continue

        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if not cells:
            continue

        # Separator row like `| :- | -: |` or `| :--- | :---: |`
        non_empty_cells = [c.replace(" ", "") for c in cells if c.strip()]
        if non_empty_cells and all(re.fullmatch(r":?-+?:?", c) for c in non_empty_cells):
            if header_cols is not None:
                in_table = True
            continue

        if header_cols is None:
            normalized_headers = [_clean_md_cell(c).lower() for c in cells]
            has_team = any("team" in h or h == "name" for h in normalized_headers)
            has_rank_or_pts = any(
                "standing" in h or "rank" in h or "point" in h for h in normalized_headers
            )
            if has_team and has_rank_or_pts:
                header_cols = normalized_headers
            continue

        if not in_table:
            continue

        row_map = {
            header_cols[idx]: cells[idx]
            for idx in range(min(len(header_cols), len(cells)))
        }

        rank_val = None
        points_val = None
        team_name = ""
        region_val = ""
        roster_raw = ""

        for col, cell in row_map.items():
            if rank_val is None and ("standing" in col or col in ("rank", "#", "pos")):
                rank_val = _parse_int(cell)
            elif points_val is None and ("point" in col or "score" in col or "rating" in col):
                points_val = _parse_int(cell)
            elif not team_name and ("team" in col or col == "name"):
                team_name = _clean_md_cell(cell)
            elif not region_val and "region" in col:
                region_val = _normalize_region(cell)
            elif not roster_raw and ("roster" in col or "player" in col):
                roster_raw = cell

        if not team_name:
            continue
        if rank_val is None:
            rank_val = len(entries) + 1

        entries.append(
            RankingEntry(
                rank=rank_val,
                name=team_name,
                team_id=None,
                points=points_val,
                region=region_val,
                players=_parse_roster(roster_raw),
                source="valve_github",
                updated_at=ts,
            )
        )

    return entries


def parse_valve_vrs_csv(
    csv_text: str,
    *,
    updated_at: float | None = None,
) -> list[RankingEntry]:
    """Parse a CSV Valve VRS table into :class:`RankingEntry` rows."""
    if not csv_text or not csv_text.strip():
        return []
    ts = time.time() if updated_at is None else updated_at
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    entries: list[RankingEntry] = []
    for raw_row in reader:
        if not raw_row:
            continue
        row = {str(k or "").strip().lower(): (v or "").strip() for k, v in raw_row.items()}
        name = (
            row.get("team name")
            or row.get("team")
            or row.get("name")
            or ""
        ).strip()
        if not name:
            continue
        rank = _parse_int(row.get("standing") or row.get("rank") or row.get("#"))
        points = _parse_int(row.get("points") or row.get("score"))
        region = _normalize_region(row.get("region") or row.get("subregion") or "")
        players = _parse_roster(row.get("roster") or row.get("players") or "")
        entries.append(
            RankingEntry(
                rank=rank if rank is not None else len(entries) + 1,
                name=name,
                team_id=row.get("team_id") or None,
                points=points,
                region=region,
                players=players,
                source="valve_github",
                updated_at=ts,
            )
        )
    return entries


def parse_valve_vrs_json(
    payload: Any,
    *,
    updated_at: float | None = None,
) -> list[RankingEntry]:
    """Parse a JSON Valve VRS payload (list or wrapped object) into :class:`RankingEntry` rows."""
    ts = time.time() if updated_at is None else updated_at
    rows: list[Any]
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        candidate = (
            payload.get("standings")
            or payload.get("rankings")
            or payload.get("teams")
            or payload.get("data")
        )
        if not isinstance(candidate, list):
            return []
        rows = candidate
    else:
        return []

    entries: list[RankingEntry] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("team_name")
            or item.get("teamName")
            or item.get("team")
            or item.get("name")
            or ""
        ).strip()
        if not name:
            continue
        rank = _parse_int(
            item.get("standing")
            or item.get("rank")
            or item.get("position")
        )
        points = _parse_int(item.get("points") or item.get("score"))
        region = _normalize_region(str(item.get("region") or item.get("subregion") or ""))
        players = _parse_roster(item.get("roster") or item.get("players") or [])
        raw_tid = item.get("team_id") or item.get("teamId")
        entries.append(
            RankingEntry(
                rank=rank if rank is not None else len(entries) + 1,
                name=name,
                team_id=str(raw_tid).strip() if raw_tid is not None and str(raw_tid).strip() else None,
                points=points,
                region=region,
                players=players,
                source="valve_github",
                updated_at=ts,
            )
        )
    return entries


def _parse_by_format(text: str, filename_hint: str) -> list[RankingEntry]:
    hint = (filename_hint or "").lower()
    if hint.endswith(".json") or text.lstrip().startswith(("[", "{")):
        try:
            return parse_valve_vrs_json(json.loads(text))
        except json.JSONDecodeError:
            return []
    if hint.endswith(".csv"):
        return parse_valve_vrs_csv(text)
    entries = parse_valve_vrs_markdown(text)
    if entries:
        return entries
    return parse_valve_vrs_csv(text)


async def _github_get_text(
    session: Any,
    url: str,
    *,
    accept: str,
    request_timeout: float,
    http_proxy: str | None,
    proxy_auth: Any,
) -> tuple[int, str]:
    current_url = url
    try:
        import aiohttp

        timeout: Any = aiohttp.ClientTimeout(total=request_timeout)
    except ImportError:
        timeout = request_timeout
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": accept,
    }
    for _ in range(4):
        if not is_allowed_url(current_url, GITHUB_ALLOWED_HOSTS):
            return 0, ""
        async with session.get(
            current_url,
            headers=headers,
            proxy=http_proxy,
            proxy_auth=proxy_auth,
            allow_redirects=False,
            timeout=timeout,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308) and "location" in resp.headers:
                current_url = urljoin(str(resp.url), resp.headers["location"].strip())
                continue
            return int(resp.status), await resp.text(errors="replace")
    return 0, ""


def _pick_latest_year_dirs(listing: Any) -> list[tuple[str, str]]:
    """Return ``(year_name, api_url)`` pairs sorted descending (e.g. ``2026``, ``2025``)."""
    if not isinstance(listing, list):
        return []
    dirs: list[tuple[str, str]] = []
    for item in listing:
        if not isinstance(item, dict) or item.get("type") != "dir":
            continue
        name = str(item.get("name") or "").strip()
        if not _YEAR_DIR_RE.fullmatch(name):
            continue
        api_url = str(item.get("url") or "").strip()
        if not api_url:
            api_url = f"{VALVE_VRS_LIVE_API_URL}/{name}"
        if is_allowed_url(api_url, GITHUB_ALLOWED_HOSTS):
            dirs.append((name, api_url))
    dirs.sort(key=lambda pair: pair[0], reverse=True)
    return dirs


def _pick_latest_global_file(listing: Any) -> tuple[str, str] | None:
    """Choose the newest global standings file from a GitHub directory listing."""
    if not isinstance(listing, list):
        return None
    candidates: list[tuple[str, str]] = []
    for item in listing:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        name = str(item.get("name") or "")
        lowered = name.lower()
        if not lowered.startswith("standings_global"):
            continue
        if not lowered.endswith((".md", ".json", ".csv")):
            continue
        download_url = str(item.get("download_url") or "").strip()
        if download_url and is_allowed_url(download_url, GITHUB_ALLOWED_HOSTS):
            candidates.append((name, download_url))
    if not candidates:
        return None
    # Prefer dated snapshots sorted descending; fallback to standings_global.md.
    dated = [pair for pair in candidates if _DATE_YMD_RE.search(pair[0])]
    if dated:
        dated.sort(key=lambda pair: pair[0], reverse=True)
        return dated[0]
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0]


async def fetch_valve_vrs_snapshot(
    *,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
    request_timeout: float = 8.0,
) -> tuple[list[RankingEntry], str] | None:
    """Fetch official global Valve VRS rankings and snapshot date from GitHub.

    Returns ``(entries, date_str)`` on success, or ``None`` if GitHub is
    unreachable, timed out, rate-limited, or returned an unrecognized format.
    """
    timeout_s = max(1.0, min(float(request_timeout), 30.0))
    scheme = urlsplit(proxy).scheme.lower() if proxy else ""
    http_proxy: str | None = None
    proxy_creds: tuple[str, str] | None = None
    if proxy and scheme in ("http", "https"):
        http_proxy, proxy_creds = split_http_proxy(proxy)

    aiohttp_mod: Any = None
    try:
        import aiohttp as _aiohttp

        aiohttp_mod = _aiohttp
    except ImportError:
        if session is None:
            _logger.debug("[cs2.vrs] aiohttp 未安装，跳过 GitHub VRS 源")
            return None

    proxy_auth: Any = (
        aiohttp_mod.BasicAuth(*proxy_creds)
        if (proxy_creds is not None and aiohttp_mod is not None)
        else proxy_creds
    )

    owned_session: Any = None
    active_session: Any = session
    if active_session is None:
        connector: Any = None
        if proxy and scheme in ("socks4", "socks5", "socks5h"):
            try:
                from aiohttp_socks import ProxyConnector  # type: ignore[import-not-found]

                connector = ProxyConnector.from_url(proxy)
            except ImportError:
                _logger.debug(
                    "[cs2.vrs] SOCKS 代理 %s 缺少 aiohttp_socks，跳过 GitHub VRS 源",
                    redact_proxy_url(proxy),
                )
                return None
        owned_session = aiohttp_mod.ClientSession(
            connector=connector,
            cookie_jar=aiohttp_mod.DummyCookieJar(),
            trust_env=False,
        )
        active_session = owned_session

    try:
        # 1. Fast path: static raw file `live/standings_global.md`.
        status, text = await _github_get_text(
            active_session,
            VALVE_VRS_RAW_URL,
            accept="text/plain, text/markdown;q=0.9, */*;q=0.8",
            request_timeout=timeout_s,
            http_proxy=http_proxy,
            proxy_auth=proxy_auth,
        )
        if status == 200 and text:
            entries = _parse_by_format(text, "standings_global.md")
            if entries:
                return entries, extract_snapshot_date(text[:500])

        # 2. Discovery path: query `live/` directory for either direct files OR year subdirs
        # (`live/2026/standings_global_2026_12_07.md`).
        api_status, api_text = await _github_get_text(
            active_session,
            VALVE_VRS_LIVE_API_URL,
            accept="application/vnd.github+json",
            request_timeout=timeout_s,
            http_proxy=http_proxy,
            proxy_auth=proxy_auth,
        )
        if api_status != 200 or not api_text:
            return None
        try:
            listing = json.loads(api_text)
        except json.JSONDecodeError:
            return None
        picked = _pick_latest_global_file(listing)
        if picked is None:
            for _year_name, year_api_url in _pick_latest_year_dirs(listing)[:2]:
                yr_status, yr_text = await _github_get_text(
                    active_session,
                    year_api_url,
                    accept="application/vnd.github+json",
                    request_timeout=timeout_s,
                    http_proxy=http_proxy,
                    proxy_auth=proxy_auth,
                )
                if yr_status != 200 or not yr_text:
                    continue
                try:
                    yr_listing = json.loads(yr_text)
                except json.JSONDecodeError:
                    continue
                picked = _pick_latest_global_file(yr_listing)
                if picked is not None:
                    break
        if picked is None:
            return None
        filename, download_url = picked
        file_status, file_text = await _github_get_text(
            active_session,
            download_url,
            accept="text/plain, application/json;q=0.9, */*;q=0.8",
            request_timeout=timeout_s,
            http_proxy=http_proxy,
            proxy_auth=proxy_auth,
        )
        if file_status != 200 or not file_text:
            return None
        entries = _parse_by_format(file_text, filename)
        if not entries:
            return None
        date_str = extract_snapshot_date(filename) or extract_snapshot_date(file_text[:500])
        return entries, date_str
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        _logger.debug(
            "[cs2.vrs] GitHub Valve VRS 拉取失败（将回退 HLTV）: %s",
            redact_proxy_url(str(exc)),
        )
        return None
    finally:
        if owned_session is not None and not owned_session.closed:
            await owned_session.close()


async def fetch_valve_vrs(
    *,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
    request_timeout: float = 8.0,
) -> list[RankingEntry] | None:
    """Fetch official global Valve VRS standings entries from GitHub, or ``None``."""
    snapshot = await fetch_valve_vrs_snapshot(
        session=session,
        proxy=proxy,
        request_timeout=request_timeout,
    )
    if snapshot is None:
        return None
    return snapshot[0]


__all__ = [
    "GITHUB_ALLOWED_HOSTS",
    "VALVE_VRS_LIVE_API_URL",
    "VALVE_VRS_RAW_URL",
    "VALVE_VRS_REPO",
    "extract_snapshot_date",
    "fetch_valve_vrs",
    "fetch_valve_vrs_snapshot",
    "parse_valve_vrs_csv",
    "parse_valve_vrs_json",
    "parse_valve_vrs_markdown",
]
