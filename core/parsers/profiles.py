"""HLTV 选手画像、战队画像、世界/VRS 排行榜、H2H 交手与搜索解析器（selectolax）。

本模块保持完全自包含（不依赖同层其他解析子模块），所有 HTML 解析入口统一检测
Cloudflare 拦截页并抛出 :class:`core.domain.errors.ParseError`，避免静默返回空数据。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urljoin

try:
    from selectolax.parser import HTMLParser, Node
except ImportError:  # selectolax 1.x removes the old Modest backend.
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
    from selectolax.lexbor import LexborNode as Node

from core.domain.errors import ParseError
from core.domain.models import (
    CN_TZ,
    H2HMatch,
    H2HResult,
    PlayerProfile,
    PlayerRecentMatch,
    PlayerStats,
    RankingEntry,
    SearchPlayer,
    SearchTeam,
    TeamProfile,
    TeamRecentMatch,
    TeamRosterPlayer,
)

Html = str | HTMLParser

HLTV_BASE = "https://www.hltv.org"
CS2_RELEASE_UNIX_MS = 1695772800000  # 2023-09-27 00:00:00 UTC

# ————————————————————————— 本地基础工具 —————————————————————————

_CF_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "access denied",
    "checking your browser",
)

_CF_BODY_MARKERS: tuple[str, ...] = (
    "sorry, you have been blocked",
    "challenges.cloudflare.com",
    "cf-browser-verification",
    "/cdn-cgi/challenge-platform/",
    "enable javascript and cookies to continue",
    "performing security verification",
)

_KNOWN_ROLE_LABELS: frozenset[str] = frozenset(
    {
        "firepower",
        "entrying",
        "trading",
        "opening",
        "closing",
        "clutching",
        "sniping",
        "utility",
    }
)

_REGION_CODE_MAP: dict[str, str] = {
    "eu": "Europe",
    "europe": "Europe",
    "am": "Americas",
    "americas": "Americas",
    "na": "North America",
    "sa": "South America",
    "as": "Asia",
    "asia": "Asia",
    "oc": "Oceania",
    "oceania": "Oceania",
}

_RATING_VERSION_RE = re.compile(r"\bRating\s*(3\.0|2\.1|2\.0|1\.0)\b", re.IGNORECASE)
_VERSIONED_RATING_VAL_RE = re.compile(
    r"\b(Rating\s*(?:3\.0|2\.1|2\.0|1\.0))\s*(?:\||:)?\s*(-?\d+\.\d+)\b",
    re.IGNORECASE,
)
_UNVERSIONED_RATING_VAL_RE = re.compile(
    r"\bRating(?!\s*(?:3\.0|2\.1|2\.0|1\.0)\b)\s*(?:\||:)?\s*(-?\d+\.\d+)\b",
    re.IGNORECASE,
)


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _txt(node: Node | None) -> str:
    return _norm(node.text()) if node is not None else ""


def _norm_label(text: str | None) -> str:
    return _norm(text).rstrip(":").strip().casefold()


def _norm_team_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (name or "").casefold())


def _team_exact_match(a: str | None, b: str | None) -> bool:
    """严格标准化战队名称比对（绝不使用双向子串包含，避免主队/青训队误匹配）。"""
    na, nb = _norm_team_key(a), _norm_team_key(b)
    return bool(na and nb and na == nb)


def _safe_href(href: str | None) -> str:
    raw = (href or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("//"):
        return f"https:{raw}"
    return urljoin(f"{HLTV_BASE}/", raw)


def _safe_int(value: str | None) -> int | None:
    """安全解析整数，支持千分位逗号（``"12,345" -> 12345``），并拒绝小数如 ``"0.75"``。"""
    if not value:
        return None
    cleaned = value.replace("\u2212", "-")
    match = re.search(r"(?<![.\d])(-?(?:\d{1,3}(?:,\d{3})+|\d+))(?!\.\d)", cleaned)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def _safe_float(value: str | None) -> float | None:
    """安全解析浮点数，支持正负号、Unicode 负号、千分位逗号及百分号后缀。"""
    if not value:
        return None
    cleaned = value.replace("\u2212", "-")
    match = re.search(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", cleaned)
    if not match:
        return None
    return float(match.group(0).replace(",", ""))


def _safe_ts_ms(raw: str | None) -> int | None:
    """解析非负毫秒时间戳，拒绝负数或非数字输入以防 Windows ``fromtimestamp`` 崩溃。"""
    text = (raw or "").strip()
    if not text or not text.isdigit():
        return None
    value = int(text)
    if value < 0:
        return None
    return value


def _is_cf_challenge_str(raw: str) -> bool:
    sample = raw[:24000].casefold()
    if any(marker in sample for marker in _CF_BODY_MARKERS):
        return True
    if "cloudflare ray id" in sample and (
        "blocked" in sample or "access denied" in sample or "attention required" in sample
    ):
        return True
    title_match = re.search(r"<title[^>]*>(.*?)</title>", sample, re.DOTALL)
    if title_match:
        title_text = title_match.group(1)
        if "hltv.org" not in title_text and any(m in title_text for m in _CF_TITLE_MARKERS):
            return True
    return False


def _is_cf_challenge(t: HTMLParser, raw_html: str | None = None) -> bool:
    if t.css_first("#cf-wrapper, #challenge-running, #challenge-form, #challenge-stage") is not None:
        return True
    title = _txt(t.css_first("title")).casefold()
    if title and "hltv.org" not in title and any(m in title for m in _CF_TITLE_MARKERS):
        return True
    sample = raw_html[:24000] if raw_html is not None else (t.html or "")[:24000]
    return _is_cf_challenge_str(sample)


def _parse_tree(html_or_tree: Html, *, source: str = "") -> HTMLParser:
    if isinstance(html_or_tree, HTMLParser):
        t = html_or_tree
        raw_html = None
    else:
        raw_html = html_or_tree or ""
        t = HTMLParser(raw_html)
    if _is_cf_challenge(t, raw_html):
        raise ParseError(
            "Cloudflare challenge page detected",
            source=source,
            code="cloudflare_challenge",
        )
    return t


def _logo_variant_rank(cls: str) -> int:
    """浅底卡片队标变体优先级（越小越优：day-only > 通用 > night-only）。"""
    if "day-only" in cls:
        return 0
    if "night-only" in cls:
        return 2
    return 1


def _pick_img_logo(container: Node | None, *, require_teamlogo: bool = False) -> str | None:
    if container is None:
        return None
    best: str | None = None
    best_rank = 99
    for img in container.css("img"):
        u = (
            img.attributes.get("data-cookieblock-src")
            or img.attributes.get("src")
            or ""
        ).strip()
        if not u:
            continue
        if require_teamlogo and "teamlogo/" not in u:
            continue
        rank = _logo_variant_rank(img.attributes.get("class") or "")
        if rank < best_rank:
            best, best_rank = u, rank
            if rank == 0:
                break
    return best


def _pick_card_team_logo(card: Node, team: str, img_sel: str = "img") -> str | None:
    target = _norm(team).casefold()
    if not target:
        return None
    best: str | None = None
    best_rank = 99
    for img in card.css(img_sel):
        title = _norm(img.attributes.get("title") or img.attributes.get("alt") or "").casefold()
        if title != target:
            continue
        u = (
            img.attributes.get("data-cookieblock-src")
            or img.attributes.get("src")
            or ""
        ).strip()
        if not u or "teamlogo/" not in u:
            continue
        rank = _logo_variant_rank(img.attributes.get("class") or "")
        if rank < best_rank:
            best, best_rank = u, rank
            if rank == 0:
                break
    return best


def _extract_team_id_from_href(href: str | None) -> str | None:
    if not href:
        return None
    if m := re.search(r"/team/(\d+)(?:/|\?|$)", href):
        return m.group(1)
    if m := re.search(r"[?&]teamId=(\d+)\b", href):
        return m.group(1)
    return None


def _extract_player_id_from_href(href: str | None) -> str | None:
    if not href:
        return None
    if m := re.search(r"/(?:stats/)?players?/(\d+)(?:/|\?|$)", href):
        return m.group(1)
    return None


def _extract_match_ref(href: str | None) -> tuple[str, str]:
    """从 HLTV 比赛/统计链接中提取 ``(kind, id)``。

    支持：
    - ``/stats/matches/mapstatsid/{id}/...`` -> ``("mapstats", id)``
    - ``/stats/matches/{id}/...`` -> ``("stats_match", id)``
    - ``/matches/{id}/...`` -> ``("match", id)``
    """
    if not href:
        return "", ""
    if m := re.search(r"/stats/matches/mapstatsid/(\d+)(?:/|\?|$)", href):
        return "mapstats", m.group(1)
    if m := re.search(r"/stats/matches/(\d+)(?:/|\?|$)", href):
        return "stats_match", m.group(1)
    if m := re.search(r"/matches/(\d+)(?:/|\?|$)", href):
        return "match", m.group(1)
    return "", ""


def _extract_rating_version(text: str | None) -> str:
    """从 DOM 标签中准确识别 Rating 版本（``Rating 3.0`` / ``Rating 2.1`` / ``Rating 2.0`` / ``Rating 1.0``）。"""
    if not text:
        return ""
    if m := _RATING_VERSION_RE.search(text):
        return f"Rating {m.group(1)}"
    if re.search(r"\bRating\b", text, re.IGNORECASE):
        return "Rating"
    return ""


# ————————————————————————— 1. 排行榜解析 (HLTV / VRS) —————————————————————————


def _extract_ranking_date(t: HTMLParser) -> str:
    for sel in (
        ".regional-ranking-header-text",
        ".ranking-header-text",
        ".regional-ranking-header",
        ".standard-headline",
    ):
        node = t.css_first(sel)
        if node is None:
            continue
        raw = re.sub(r"\s*Beta\s*$", "", _txt(node), flags=re.IGNORECASE).strip()
        if not raw:
            continue
        if m := re.search(r"ranking\s+on\s+(.+)$", raw, re.IGNORECASE):
            return m.group(1).strip()
        if sel == ".regional-ranking-header-text":
            return raw
    return ""


def _extract_rank_number(block: Node) -> int | None:
    """从 `.position` 精确提取 `#N` 排名，绝不把前置升降徽章（如 `+2`）误作名次。"""
    pos = block.css_first(".position")
    if pos is None:
        return None
    pos_text = _txt(pos)
    if not pos_text:
        return None
    if m := re.search(r"#\s*(\d+)", pos_text):
        return int(m.group(1))
    # 无 '#' 前缀时，剥离升降变化（如 (+2) / +2 / -1）后仅接受纯正整数
    cleaned = re.sub(r"\((?:[+-]?\d+|NEW|-)\)", " ", pos_text, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?:^|\s)[+-]\d+(?=\s|$)", " ", cleaned).strip()
    if cleaned.isdigit():
        return int(cleaned)
    return None


def _extract_rank_change(block: Node) -> str | None:
    ch_el = block.css_first(".ranking-header .change") or block.css_first(".change")
    if ch_el is not None:
        ch_raw = _txt(ch_el)
        if ch_raw:
            return ch_raw
    pos = block.css_first(".position")
    if pos is not None:
        pos_text = _txt(pos)
        if cm := re.search(r"\(([+-]?\d+|NEW|-)\)", pos_text, re.IGNORECASE):
            return cm.group(1).strip()
        if cm := re.search(r"(?:^|\s)([+-]\d+|NEW)(?=\s|$)", pos_text, re.IGNORECASE):
            return cm.group(1).strip()
    return None


def _extract_ranked_team_id(block: Node) -> str | None:
    """从 `.ranked-team` 准确提取 HLTV 战队主页链接中的 `team_id`。"""
    for sel in (
        ".more a.moreLink[href*='/team/']",
        ".more a[href*='/team/']",
        ".ranking-header a[href*='/team/']",
        "a[href*='/team/']",
        "a[href*='teamId=']",
    ):
        link = block.css_first(sel)
        if link is None:
            continue
        tid = _extract_team_id_from_href(link.attributes.get("href"))
        if tid:
            return tid
    return None


def _extract_ranked_players(block: Node) -> tuple[list[tuple[str, str]], list[str]]:
    players: list[tuple[str, str]] = []
    player_ids: list[str] = []
    seen: set[str] = set()
    for a in block.css("a[href*='/player/']"):
        pid = _extract_player_id_from_href(a.attributes.get("href"))
        if not pid or pid in seen:
            continue
        seen.add(pid)
        player_ids.append(pid)
        nick = _txt(a.css_first(".nick")) or _txt(a)
        if nick:
            players.append((pid, nick))
    return players, player_ids


def _pick_ranking_team_logo(block: Node) -> str | None:
    logo = _pick_img_logo(block.css_first(".team-logo"), require_teamlogo=True)
    if logo:
        return logo
    return _pick_img_logo(block, require_teamlogo=True)


def _pick_ranking_country(block: Node) -> str | None:
    flag = block.css_first("img.flag") or block.css_first(".flag")
    if flag is None:
        return None
    return (flag.attributes.get("title") or flag.attributes.get("alt") or "").strip() or None


def _parse_ranking_blocks(
    html_or_tree: Html,
    *,
    source: str,
) -> tuple[list[RankingEntry], str]:
    t = _parse_tree(html_or_tree, source=source)
    date_text = _extract_ranking_date(t)
    entries: list[RankingEntry] = []

    for block in t.css(".ranked-team"):
        name_el = (
            block.css_first(".teamLine .name")
            or block.css_first(".ranking-header .name")
            or block.css_first(".name")
        )
        name = _txt(name_el)
        if not name:
            continue

        rank = _extract_rank_number(block)
        points: int | None = None
        pt_node = (
            block.css_first(".teamLine .points")
            or block.css_first(".ranking-header .points")
            or block.css_first(".points")
        )
        if pt_node is not None:
            points = _safe_int(_txt(pt_node))

        team_id = _extract_ranked_team_id(block)
        players, player_ids = _extract_ranked_players(block)
        region = _txt(block.css_first(".teamLine .region")) or _txt(block.css_first(".region"))
        rank_change = _extract_rank_change(block)
        logo_url = _pick_ranking_team_logo(block)
        country = _pick_ranking_country(block)

        entries.append(
            RankingEntry(
                rank=rank,
                name=name,
                team_id=team_id,
                points=points,
                region=region,
                players=players,
                player_ids=player_ids,
                logo_url=logo_url,
                rank_change=rank_change,
                country=country,
                source=source,
            )
        )

    return entries, date_text


def parse_ranking(html_or_tree: Html) -> tuple[list[RankingEntry], str]:
    """解析 HLTV 世界排行榜（``/ranking/teams``），返回 ``(entries, date_text)``。"""
    return _parse_ranking_blocks(html_or_tree, source="hltv")


def parse_vrs_ranking(html_or_tree: Html) -> tuple[list[RankingEntry], str]:
    """解析 Valve 世界排名（``/valve-ranking/teams``），返回 ``(entries, date_text)``。"""
    return _parse_ranking_blocks(html_or_tree, source="vrs")


# ————————————————————————— 2. H2H 历史交手解析 —————————————————————————


def _extract_result_row_team_ids(container: Node, team_nodes: list[Node]) -> tuple[str, str]:
    row_t1_id = (container.attributes.get("data-team1-id") or "").strip()
    row_t2_id = (container.attributes.get("data-team2-id") or "").strip()

    def _id_from_team_node(node: Node) -> str:
        tid = (node.attributes.get("data-team-id") or "").strip()
        if tid:
            return tid
        link = node.css_first("a[href*='/team/']")
        if link is not None:
            return _extract_team_id_from_href(link.attributes.get("href")) or ""
        parent = node.parent
        if parent is not None:
            ptid = (parent.attributes.get("data-team-id") or "").strip()
            if ptid:
                return ptid
            if parent.tag == "a":
                return _extract_team_id_from_href(parent.attributes.get("href")) or ""
        return ""

    if not row_t1_id and len(team_nodes) >= 1:
        row_t1_id = _id_from_team_node(team_nodes[0])
    if not row_t2_id and len(team_nodes) >= 2:
        row_t2_id = _id_from_team_node(team_nodes[1])
    return row_t1_id, row_t2_id


def _side_matches_team(
    row_name: str,
    row_id: str,
    target_name: str,
    target_id: str,
) -> bool:
    if target_id and row_id:
        return row_id == target_id
    return _team_exact_match(row_name, target_name)


def parse_h2h_results(
    html_or_tree: Html,
    team1_name: str,
    team2_name: str,
    *,
    team1_id: str = "",
    team2_id: str = "",
) -> list[H2HMatch]:
    """解析两队交手历史页（``/results?team=id1&team=id2``），返回按时间倒序的 :class:`H2HMatch` 列表。

    修复：
    - 使用精确标准化名称与可选 ``team_id`` 比对，杜绝 ``Spirit``/``Spirit Academy`` 等子串翻转；
    - BO2 平局（``s1 == s2``）或缺失 ``.team-won`` 时，``winner`` 设为 ``""``，不再默认判给第一队。
    """
    t = _parse_tree(html_or_tree, source="h2h_results")
    t1_id = str(team1_id or "").strip()
    t2_id = str(team2_id or "").strip()

    by_id: dict[str, H2HMatch] = {}

    for c in t.css(".result-con"):
        date_ms = _safe_ts_ms(c.attributes.get("data-zonedgrouping-entry-unix"))
        if date_ms is None:
            continue
        link = c.css_first("a[href*='/matches/']")
        href = (link.attributes.get("href", "") or "") if link is not None else ""
        _, mid = _extract_match_ref(href)
        if not mid or mid in by_id:
            continue

        team_nodes = c.css(".team")
        if len(team_nodes) < 2:
            continue
        row_t1, row_t2 = _txt(team_nodes[0]), _txt(team_nodes[1])
        if not row_t1 or not row_t2:
            continue
        row_id1, row_id2 = _extract_result_row_team_ids(c, team_nodes)

        is_t1_t2 = _side_matches_team(row_t1, row_id1, team1_name, t1_id) and _side_matches_team(
            row_t2, row_id2, team2_name, t2_id
        )
        is_t2_t1 = _side_matches_team(row_t1, row_id1, team2_name, t2_id) and _side_matches_team(
            row_t2, row_id2, team1_name, t1_id
        )
        if not (is_t1_t2 or is_t2_t1):
            continue

        score_match = re.match(r"(\d+)\s*-\s*(\d+)", _txt(c.css_first(".result-score")))
        s1, s2 = (int(score_match.group(1)), int(score_match.group(2))) if score_match else (0, 0)

        won_is_row1 = "team-won" in (team_nodes[0].attributes.get("class") or "").split()
        won_is_row2 = "team-won" in (team_nodes[1].attributes.get("class") or "").split()
        if not won_is_row1 and not won_is_row2:
            won_text = _txt(c.css_first(".team-won"))
            if won_text:
                won_is_row1 = _team_exact_match(won_text, row_t1)
                won_is_row2 = _team_exact_match(won_text, row_t2)

        if is_t1_t2:
            sc1, sc2 = s1, s2
        else:
            sc1, sc2 = s2, s1

        if s1 == s2 or (won_is_row1 == won_is_row2):
            winner_side = ""
        elif is_t1_t2:
            winner_side = "team1" if won_is_row1 else "team2"
        else:
            winner_side = "team2" if won_is_row1 else "team1"

        dt = datetime.fromtimestamp(date_ms / 1000, CN_TZ)
        by_id[mid] = H2HMatch(
            match_id=mid,
            url=_safe_href(href),
            date_ms=date_ms,
            event_name=_txt(c.css_first(".event-name")),
            team1=team1_name,
            team2=team2_name,
            score1=sc1,
            score2=sc2,
            winner=winner_side,
            is_cs2=date_ms >= CS2_RELEASE_UNIX_MS,
            date_text=f"{dt.year}-{dt.month:02d}-{dt.day:02d}",
        )

    matches = list(by_id.values())
    matches.sort(key=lambda m: m.date_ms, reverse=True)
    return matches


def build_h2h_result(
    matches: list[H2HMatch],
    team1_name: str,
    team2_name: str,
    *,
    team1_id: str = "",
    team2_id: str = "",
    team1_logo: str | None = None,
    team2_logo: str | None = None,
    now_ms: int | None = None,
    window_days: int = 180,
) -> H2HResult:
    """将 :class:`H2HMatch` 列表按近 ``window_days`` 天窗口汇总为 :class:`H2HResult`（含历史 1 场回退）。"""
    ordered = sorted(matches, key=lambda m: m.date_ms, reverse=True)
    ref_now = now_ms if now_ms is not None else int(time.time() * 1000)
    cutoff_ms = ref_now - (window_days * 86400 * 1000)

    recent = [m for m in ordered if m.date_ms >= cutoff_ms]
    if recent:
        final_matches = recent
        is_fallback = False
        fallback_date = ""
    elif ordered:
        final_matches = [ordered[0]]
        is_fallback = True
        fallback_date = ordered[0].date_text
    else:
        final_matches = []
        is_fallback = False
        fallback_date = ""

    return H2HResult(
        team1=team1_name,
        team2=team2_name,
        team1_id=str(team1_id or ""),
        team2_id=str(team2_id or ""),
        team1_logo=team1_logo,
        team2_logo=team2_logo,
        total_matches=len(final_matches),
        team1_wins=sum(1 for m in final_matches if m.winner == "team1"),
        team2_wins=sum(1 for m in final_matches if m.winner == "team2"),
        cs2_matches=sum(1 for m in final_matches if m.is_cs2),
        cs2_team1_wins=sum(1 for m in final_matches if m.is_cs2 and m.winner == "team1"),
        cs2_team2_wins=sum(1 for m in final_matches if m.is_cs2 and m.winner == "team2"),
        matches=final_matches,
        is_fallback=is_fallback,
        fallback_date=fallback_date,
    )


def parse_h2h_summary(
    html_or_tree: Html,
    team1_name: str,
    team2_name: str,
    *,
    team1_id: str = "",
    team2_id: str = "",
    now_ms: int | None = None,
    window_days: int = 180,
) -> H2HResult:
    """解析 H2H 交手页并附带队标提取，返回完整的 :class:`H2HResult`。"""
    t = _parse_tree(html_or_tree, source="h2h_results")
    matches = parse_h2h_results(
        t,
        team1_name,
        team2_name,
        team1_id=team1_id,
        team2_id=team2_id,
    )
    team1_logo: str | None = None
    team2_logo: str | None = None
    for c in t.css(".result-con"):
        if team1_logo and team2_logo:
            break
        if not team1_logo:
            team1_logo = _pick_card_team_logo(c, team1_name, "img")
        if not team2_logo:
            team2_logo = _pick_card_team_logo(c, team2_name, "img")
    return build_h2h_result(
        matches,
        team1_name,
        team2_name,
        team1_id=team1_id,
        team2_id=team2_id,
        team1_logo=team1_logo,
        team2_logo=team2_logo,
        now_ms=now_ms,
        window_days=window_days,
    )


# ————————————————————————— 3. 选手画像、统计与单场解析 —————————————————————————


def _stat_value_only(node: Node | None) -> str:
    """严格提取指标值节点，绝不退回包含 ``<b>Rating 3.0</b>`` 标签的整块文本。"""
    if node is None:
        return ""
    value_node = node.css_first(".statsVal") or node.css_first(".stats-val")
    if value_node is not None:
        return _txt(value_node)
    label_node = node.css_first("b")
    raw = _txt(node)
    if label_node is not None:
        label_txt = _txt(label_node)
        if label_txt and raw.startswith(label_txt):
            return raw[len(label_txt) :].strip()
    return ""


def _parse_maps_count(text: str | None) -> int | None:
    if not text:
        return None
    if m := re.search(r"(\d{1,3}(?:,\d{3})+|\d+)\s*maps?\b", text, re.IGNORECASE):
        return int(m.group(1).replace(",", ""))
    return None


def parse_player_profile(
    html_or_tree: Html,
    player_id: str,
    url: str = "",
) -> PlayerProfile:
    """解析 HLTV 选手主页（``/player/{id}/{nick}``）返回 :class:`PlayerProfile`。"""
    t = _parse_tree(html_or_tree, source=url or f"player:{player_id}")
    resolved_id = str(player_id or "").strip() or (_extract_player_id_from_href(url) or "")

    nick = _txt(t.css_first(".playerNickname")) or _txt(t.css_first(".playerName"))
    realname = _txt(t.css_first(".playerRealname"))

    age_node = (
        t.css_first(".playerAge .listRight span[itemprop='text']")
        or t.css_first(".playerAge .listRight span")
        or t.css_first(".playerAge .listRight")
        or t.css_first(".playerAge")
    )
    age_text = _txt(age_node)
    if age_text:
        if age_match := re.search(r"(\d+\s*years(?:\s*old)?)", age_text, re.IGNORECASE):
            age_text = age_match.group(1).strip()

    flag = t.css_first(".player-summary-stat-box-left-flag img") or t.css_first(".playerFlagName img")
    country = (
        (flag.attributes.get("title") or flag.attributes.get("alt") or "").strip()
        if flag is not None
        else ""
    )

    team = ""
    team_id = ""
    team_link = t.css_first(".playerTeam a[href*='/team/']")
    if team_link is not None:
        team = _txt(team_link)
        team_id = _extract_team_id_from_href(team_link.attributes.get("href")) or ""

    team_logo_wrap = t.css_first(".player-summary-stat-box-left-team-logo-wrapper")
    team_logo = _pick_img_logo(team_logo_wrap, require_teamlogo=False)

    avatar_img = t.css_first(".player-summary-stat-box-left-bodyshot")
    avatar: str | None = None
    if avatar_img is not None:
        avatar = (
            avatar_img.attributes.get("data-cookieblock-src")
            or avatar_img.attributes.get("src")
            or None
        )

    rating: float | None = None
    rating_version = ""
    adr: float | None = None
    kast: float | None = None
    impact: float | None = None
    round_swing: float | None = None
    kpr: float | None = None
    dpr: float | None = None
    kd_recent: float | None = None
    role_stats: list[tuple[str, int]] = []
    seen_roles: set[str] = set()

    attrs = t.css_first(".playerpage-container-attributes")
    if attrs is not None:
        for stat in attrs.css(".player-stat"):
            label = _txt(stat.css_first("b"))
            if not label:
                continue
            label_cf = _norm_label(label)
            value_text = _stat_value_only(stat)

            if label_cf == "rating" or label_cf.startswith("rating "):
                detected_ver = _extract_rating_version(label)
                if detected_ver:
                    rating_version = detected_ver
                rating = _safe_float(value_text)
                continue
            if label_cf in ("adr", "damage / round", "damage/round"):
                adr = _safe_float(value_text)
                continue
            if label_cf == "kast":
                kast = _safe_float(value_text)
                continue
            if label_cf == "impact":
                impact = _safe_float(value_text)
                continue
            if label_cf in ("round swing", "roundswing", "swing"):
                round_swing = _safe_float(value_text)
                continue
            if label_cf in ("kpr", "kills / round", "kills/round"):
                kpr = _safe_float(value_text)
                continue
            if label_cf in ("dpr", "deaths / round", "deaths/round"):
                dpr = _safe_float(value_text)
                continue
            if label_cf in ("k/d", "kd", "k/d ratio", "kd ratio"):
                kd_recent = _safe_float(value_text)
                continue

            # 仅收录明确的角色评分项（已知七维标签或带 /100 标尺，且排除百分比标量指标）
            is_role_stat = label_cf in _KNOWN_ROLE_LABELS or (
                "/100" in value_text and "%" not in value_text
            )
            if is_role_stat and label_cf not in seen_roles:
                role_val = _safe_int(value_text)
                if role_val is not None:
                    seen_roles.add(label_cf)
                    role_stats.append((label, role_val))

    stats_url = ""
    for a_node in t.css("a[href*='/stats/players/']"):
        href = (a_node.attributes.get("href", "") or "").strip()
        if re.search(r"/stats/players/\d+/[^/?#]+(?:\?.*)?$", href):
            if "event=" in href and "startDate=" not in href:
                continue
            candidate = _safe_href(href)
            if "startDate=" in candidate:
                stats_url = candidate
                break
            if not stats_url:
                stats_url = candidate

    recent_matches: list[PlayerRecentMatch] = []
    for box in t.css(".playerpage-matchbox"):
        score_node = box.css_first(".playerpage-match-result")
        if score_node is None:
            continue
        score = _txt(score_node)
        if not score:
            continue
        opponent = _txt(box.css_first(".playerpage-matchbox-team .text-ellipsis")) or _txt(
            box.css_first(".playerpage-matchbox-team")
        )
        event = _txt(box.css_first(".playerpage-matchbox-bottom"))
        classes = set((box.attributes.get("class") or "").split())
        if "won-matchbox" in classes:
            result = "win"
        elif "lost-matchbox" in classes:
            result = "loss"
        elif "draw-matchbox" in classes or "tied-matchbox" in classes:
            result = "draw"
        else:
            sm = re.match(r"(\d+)\s*:\s*(\d+)", score)
            result = "draw" if (sm and sm.group(1) == sm.group(2)) else "unknown"
        rating_text = _txt(box.css_first(".playerpage-match-rating"))
        raw_href = (box.attributes.get("href", "") or "").strip()
        _, mid = _extract_match_ref(raw_href)
        recent_matches.append(
            PlayerRecentMatch(
                opponent=opponent,
                score=score,
                result=result,
                event=event,
                rating=_safe_float(rating_text),
                url=_safe_href(raw_href),
                match_id=mid,
            )
        )
        if len(recent_matches) >= 5:
            break

    achievement_text = _txt(t.css_first(".playerAchievement .listRight")) or _txt(
        t.css_first(".playerAchievement")
    )
    major_wins = 0
    major_mvps = 0
    if match := re.search(r"(\d+)\s*x\s+Major winner", achievement_text, re.IGNORECASE):
        major_wins = int(match.group(1))
    if match := re.search(r"(\d+)\s*x\s+Major MVP", achievement_text, re.IGNORECASE):
        major_mvps = int(match.group(1))

    prize_text = _txt(t.css_first(".playerPrizeMoney .listRight")) or _txt(
        t.css_first(".playerPrizeMoney")
    )
    stats_period = _txt(t.css_first(".stats-window"))
    maps = _parse_maps_count(stats_period)

    kd = kd_recent
    kd_scope = "近期统计" if kd_recent is not None else ""
    all_time_text = " ".join(_txt(node) for node in t.css(".all-time-stat"))
    if kd is None and (
        match := re.search(r"(\d+(?:\.\d+)?)\s*Average KDR", all_time_text, re.IGNORECASE)
    ):
        kd = float(match.group(1))
        kd_scope = "生涯统计"

    return PlayerProfile(
        player_id=resolved_id,
        nick=nick,
        realname=realname,
        age_text=age_text,
        country=country,
        team=team,
        team_id=team_id,
        team_logo=team_logo,
        avatar=avatar,
        rating=rating,
        kd=kd,
        kd_scope=kd_scope,
        adr=adr,
        kast=kast,
        impact=impact,
        kpr=kpr,
        dpr=dpr,
        maps=maps,
        stats_period=stats_period,
        stats_url=stats_url,
        role_stats=role_stats,
        recent_matches=recent_matches,
        major_wins=major_wins,
        major_mvps=major_mvps,
        top20_text=_txt(t.css_first(".playerTop20 .listRight")) or _txt(t.css_first(".playerTop20")),
        prize_money=prize_text,
        round_swing=round_swing,
        rating_version=rating_version,
    )


def _detect_summary_rating_version(t: HTMLParser, rating_node: Node) -> str:
    """从 `.player-summary-stat-box` 周边节点准确检测 Rating 版本，绝不硬编码 3.0。"""
    for sel in (
        ".player-summary-stat-box-rating-text",
        ".player-summary-stat-box-rating-header",
        ".player-summary-stat-box-rating-wrapper",
        ".player-summary-stat-box-rating-data",
    ):
        node = t.css_first(sel)
        if node is not None:
            ver = _extract_rating_version(_txt(node))
            if ver:
                return ver
    parent = rating_node.parent
    for _ in range(3):
        if parent is None:
            break
        ver = _extract_rating_version(_txt(parent))
        if ver:
            return ver
        parent = parent.parent
    box = t.css_first(".player-summary-stat-box")
    if box is not None:
        ver = _extract_rating_version(_txt(box))
        if ver:
            return ver
    return "Rating"


def parse_player_stats_roles(html_or_tree: Html) -> list[tuple[str, int]]:
    """从 ``/stats/players/...`` 提取七维能力角色分。"""
    t = _parse_tree(html_or_tree, source="player_stats_roles")
    role_stats: list[tuple[str, int]] = []
    seen: set[str] = set()
    wrappers = t.css(".role-stats-section-title-wrapper.stats-side-combined")
    if not wrappers:
        wrappers = t.css(".role-stats-section-title-wrapper")
    for wrapper in wrappers:
        score = _safe_int(_txt(wrapper.css_first(".role-stats-section-score-value")))
        if score is None:
            continue
        label = _txt(wrapper.css_first(".tooltip-attributes b")).rstrip(": ").strip()
        if not label:
            title_node = wrapper.css_first(".role-stats-section-title")
            if title_node is not None:
                if m := re.match(r"([A-Za-z]+)", _txt(title_node)):
                    label = m.group(1)
        key = label.casefold()
        if label and key not in seen:
            seen.add(key)
            role_stats.append((label, score))
    return role_stats


def parse_player_stats(html_or_tree: Html) -> PlayerStats:
    """从 ``/stats/players/...`` 解析统计面板与角色评分，返回 :class:`PlayerStats`。

    修复：
    - 千分位逗号整数（``12,345`` -> ``12345``）不截断；
    - 精确标准化标签匹配，杜绝 ``Kills / round`` 碰撞 ``Total kills``；
    - 动态检测 Rating 版本（3.0 / 2.1 / 2.0），回退正则绝不误捕标签数字 ``3.0`` / ``2.1``；
    - ``Round swing`` 独立解析为带符号浮点 ``round_swing``，不混入 ``impact`` 或 ``role_stats``。
    """
    t = _parse_tree(html_or_tree, source="player_stats")
    pairs: list[tuple[str, str]] = []
    detected_rating_version = ""

    rating_node = t.css_first(".player-summary-stat-box-rating-data-text")
    if rating_node is not None:
        detected_rating_version = _detect_summary_rating_version(t, rating_node)
        rating_val = _txt(rating_node)
        if rating_val:
            pairs.append((detected_rating_version, rating_val))

    map_count_node = t.css_first(".player-summary-stat-box-right-map-count")
    if map_count_node is not None:
        maps_count = _parse_maps_count(_txt(map_count_node))
        if maps_count is not None:
            pairs.append(("Maps played", str(maps_count)))

    for wrapper in t.css(".player-summary-stat-box-data-wrapper"):
        val_node = (
            wrapper.css_first(".player-summary-stat-box-data.traditionalData")
            or wrapper.css_first(".player-summary-stat-box-data:not(.hidden)")
            or wrapper.css_first(".player-summary-stat-box-data")
        )
        label_node = (
            wrapper.css_first(
                ".player-summary-stat-box-data-text.traditionalData .player-summary-tooltip b"
            )
            or wrapper.css_first(
                ".player-summary-stat-box-data-text:not(.hidden) .player-summary-tooltip b"
            )
            or wrapper.css_first(".player-summary-tooltip b")
        )
        label = _txt(label_node)
        if not label:
            txt_node = (
                wrapper.css_first(".player-summary-stat-box-data-text.traditionalData")
                or wrapper.css_first(".player-summary-stat-box-data-text:not(.hidden)")
                or wrapper.css_first(".player-summary-stat-box-data-text")
            )
            if txt_node is not None:
                tooltip_txt = _txt(txt_node.css_first(".player-summary-tooltip"))
                raw_txt = _txt(txt_node)
                if tooltip_txt and raw_txt.endswith(tooltip_txt):
                    raw_txt = raw_txt[: -len(tooltip_txt)].strip()
                label = raw_txt
        value = _txt(val_node)
        if label and value:
            pairs.append((label, value))

    for box in t.css(".summaryStatBreakdown"):
        label = _txt(
            box.css_first(".summaryStatBreakdownSubHeader b")
            or box.css_first(".summaryStatBreakdownSubHeader")
        )
        value = _txt(box.css_first(".summaryStatBreakdownDataValue"))
        if label:
            if _norm_label(label).startswith("rating") and not detected_rating_version:
                detected_rating_version = _extract_rating_version(label)
            if value:
                pairs.append((label, value))

    for row in t.css(".stats-row"):
        label = _txt(
            row.css_first(".stats-name")
            or row.css_first(".stats-description")
            or row.css_first("dt")
        )
        value = _txt(
            row.css_first(".stats-val")
            or row.css_first(".stats-value")
            or row.css_first("dd")
        )
        if label:
            if _norm_label(label).startswith("rating") and not detected_rating_version:
                detected_rating_version = _extract_rating_version(label)
            if value:
                pairs.append((label, value))

    has_modern_summary = t.css_first(".player-summary-stat-box") is not None
    allow_body_fallback = not has_modern_summary or t.css_first(".stats-rows") is not None
    body_text = (
        _txt(t.css_first(".stats-rows") or t.body or t.root) if allow_body_fallback else ""
    )

    def find_exact(*labels: str, body_labels: tuple[str, ...] | None = None) -> str:
        wanted = {_norm_label(lbl) for lbl in labels}
        for label, value in pairs:
            if _norm_label(label) in wanted:
                return value
        if not body_text:
            return ""
        fallback_labels = body_labels if body_labels is not None else labels
        for label in fallback_labels:
            # 拒绝紧随 '/' 的标签碰撞（如 Kills / round），支持千分位逗号和带符号百分比
            pattern = (
                rf"(?<![A-Za-z0-9/]){re.escape(label)}(?!\s*/)"
                rf"\s*(?:\||:)?\s*([+-]?(?:\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.\d+)?%?)"
            )
            if m := re.search(pattern, body_text, re.IGNORECASE):
                return m.group(1)
        return ""

    rating: float | None = None
    rating_version = detected_rating_version
    for candidate_ver in ("Rating 3.0", "Rating 2.1", "Rating 2.0", "Rating 1.0", "Rating"):
        cand_cf = candidate_ver.casefold()
        for label, value in pairs:
            lbl_ver = _extract_rating_version(label)
            if _norm_label(label) == cand_cf or (lbl_ver and lbl_ver.casefold() == cand_cf):
                if lbl_ver and not rating_version:
                    rating_version = lbl_ver
                parsed = _safe_float(value)
                if parsed is not None:
                    rating = parsed
                    rating_version = lbl_ver or candidate_ver
                    break
        if rating is not None:
            break

    if rating is None and body_text:
        if vm := _VERSIONED_RATING_VAL_RE.search(body_text):
            rating_version = _extract_rating_version(vm.group(1)) or rating_version
            rating = _safe_float(vm.group(2))
        elif um := _UNVERSIONED_RATING_VAL_RE.search(body_text):
            rating_version = rating_version or "Rating"
            rating = _safe_float(um.group(1))
        elif not rating_version:
            rating_version = _extract_rating_version(body_text)

    role_stats = parse_player_stats_roles(t)

    return PlayerStats(
        rating=rating,
        kd=_safe_float(find_exact("K/D Ratio", "KD Ratio", "K/D", "KD")),
        kills=_safe_int(
            find_exact("Total kills", "Kills", body_labels=("Total kills",))
        ),
        deaths=_safe_int(
            find_exact("Total deaths", "Deaths", body_labels=("Total deaths",))
        ),
        maps=_safe_int(find_exact("Maps played", "Total maps")),
        adr=_safe_float(find_exact("ADR", "Damage / round", "Damage/round")),
        kast=_safe_float(find_exact("KAST")),
        impact=_safe_float(find_exact("Impact")),
        kpr=_safe_float(find_exact("KPR", "Kills / round", "Kills/round")),
        dpr=_safe_float(find_exact("DPR", "Deaths / round", "Deaths/round")),
        role_stats=role_stats,
        round_swing=_safe_float(find_exact("Round swing", "Roundswing")),
        rating_version=rating_version,
    )


def enrich_player_profile_stats(
    profile: PlayerProfile,
    stats_or_html: Html | PlayerStats,
    *,
    is_career_fallback: bool = False,
) -> PlayerStats:
    """用 ``/stats/players/...`` 的统计数据回填 :class:`PlayerProfile`。"""
    was_empty_recent = is_career_fallback or (
        profile.maps in (None, 0) and profile.rating is None and not profile.role_stats
    )
    scope_label = "生涯统计" if was_empty_recent else "近期统计"

    stats = (
        stats_or_html
        if isinstance(stats_or_html, PlayerStats)
        else parse_player_stats(stats_or_html)
    )
    stats.scope = scope_label

    if stats.adr is not None:
        profile.adr = stats.adr
    if stats.kast is not None:
        profile.kast = stats.kast
    if stats.impact is not None:
        profile.impact = stats.impact
    if stats.round_swing is not None:
        profile.round_swing = stats.round_swing
    if stats.kpr is not None:
        profile.kpr = stats.kpr
    if stats.dpr is not None:
        profile.dpr = stats.dpr

    if stats.kd is not None:
        profile.kd = stats.kd
        profile.kd_scope = scope_label
    elif (
        (profile.kd is None or (not was_empty_recent and profile.kd_scope == "生涯统计"))
        and stats.kills is not None
        and stats.deaths is not None
        and stats.deaths > 0
    ):
        profile.kd = round(stats.kills / stats.deaths, 2)
        profile.kd_scope = scope_label
    elif (
        (profile.kd is None or (not was_empty_recent and profile.kd_scope == "生涯统计"))
        and stats.kpr is not None
        and stats.dpr is not None
        and stats.dpr > 0
    ):
        profile.kd = round(stats.kpr / stats.dpr, 2)
        profile.kd_scope = scope_label

    if stats.kills is not None and profile.kills is None:
        profile.kills = stats.kills
    if stats.deaths is not None and profile.deaths is None:
        profile.deaths = stats.deaths
    if stats.maps is not None and (
        profile.maps is None or (profile.maps == 0 and stats.maps > 0)
    ):
        profile.maps = stats.maps
        if was_empty_recent and profile.maps > 0:
            profile.stats_period = f"(Career • {profile.maps} maps)"

    if stats.rating is not None and profile.rating is None:
        profile.rating = stats.rating
        if stats.rating_version:
            profile.rating_version = stats.rating_version
    elif stats.rating_version and not profile.rating_version:
        profile.rating_version = stats.rating_version

    if not profile.role_stats and stats.role_stats:
        profile.role_stats = list(stats.role_stats)

    return stats


@dataclass
class _RawPlayerMatchRow:
    opponent: str
    rating: float | None
    team: str = ""
    date: str = ""
    map_name: str = ""
    is_best_of: bool = False
    best_of_num: int = 1
    series_maps_hint: int | None = None
    kills: int | None = None
    deaths: int | None = None
    score: str = ""
    result: str = "unknown"
    group: str = ""
    is_first: bool = False
    match_id: str = ""
    ref_kind: str = ""
    url: str = ""


def _extract_stats_table_team(cell: Node | None) -> str:
    if cell is None:
        return ""
    for sel in (
        ".gtSmartphone-only a span",
        ".gtSmartphone-only a",
        "a[href*='/teams/'] span",
        "a[href*='/teams/']",
        "a[href*='/team/'] span",
        "a[href*='/team/']",
        "a span",
        "a",
    ):
        node = cell.css_first(sel)
        if node is not None:
            text = re.sub(r"\s*\(\d+\)\s*$", "", _txt(node)).strip()
            if text:
                return text
    container = cell.css_first(".gtSmartphone-only") or cell
    return re.sub(r"\s*\(\d+\)\s*$", "", _txt(container)).strip()


def _extract_stats_table_score(cell: Node | None) -> int | None:
    if cell is None:
        return None
    score_node = (
        cell.css_first(".gtSmartphone-only .statsMapPlayed")
        or cell.css_first(".statsMapPlayed")
        or cell.css_first(".gtSmartphone-only")
        or cell
    )
    if match := re.search(r"\((\d+)\)", _txt(score_node)):
        return int(match.group(1))
    return None


def _extract_row_match_ref(row: Node) -> tuple[str, str, str]:
    """从单场战绩行提取 ``(ref_kind, match_id, url)``，优先 match/stats_match，兼容 mapstatsid。"""
    best_kind = ""
    best_id = ""
    best_href = ""
    for a in row.css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        kind, mid = _extract_match_ref(href)
        if not mid:
            continue
        if kind in ("match", "stats_match"):
            return kind, mid, _safe_href(href)
        if not best_id:
            best_kind, best_id, best_href = kind, mid, _safe_href(href)
    return best_kind, best_id, best_href


def parse_player_matches(html_or_tree: Html) -> list[PlayerRecentMatch]:
    """解析 ``/stats/players/matches/{playerId}/{nick}`` 的 ``table.stats-table``。

    - 支持 ``/matches/{id}/``、``/stats/matches/{id}/`` 及 ``/stats/matches/mapstatsid/{id}/``；
    - 严格使用标准化精确对手匹配，避免主队/青训队串组；
    - 将同场系列赛的多张单图聚合为单条 :class:`PlayerRecentMatch`。
    """
    t = _parse_tree(html_or_tree, source="player_matches")
    table = t.css_first("table.stats-table") or t.css_first(".stats-table")
    if table is None:
        return []

    raw_rows: list[_RawPlayerMatchRow] = []
    for row in table.css("tbody tr") or table.css("tr"):
        if row.css_first("th") is not None:
            continue
        tds = row.css("td")
        if len(tds) < 4:
            continue

        classes = set((row.attributes.get("class") or "").split())
        group = "group-1" if "group-1" in classes else "group-2" if "group-2" in classes else ""
        is_first = "first" in classes

        time_cell = row.css_first("td.time") or tds[0]
        date = _txt(time_cell)
        ref_kind, match_id, url = _extract_row_match_ref(row)

        team = _extract_stats_table_team(tds[1])
        opponent = _extract_stats_table_team(tds[2])
        s1 = _extract_stats_table_score(tds[1])
        s2 = _extract_stats_table_score(tds[2])
        score = f"{s1} : {s2}" if (s1 is not None and s2 is not None) else ""
        if s1 is not None and s2 is not None:
            result = "win" if s1 > s2 else "loss" if s1 < s2 else "draw"
        else:
            result = "unknown"

        map_full_node = (
            row.css_first(".stats-match-map-result-mapname.dynamic-map-name-full")
            or row.css_first(".dynamic-map-name-full")
            or row.css_first(".stats-match-map-result-mapname")
            or row.css_first("td.statsMapPlayed")
            or tds[3]
        )
        map_name = _txt(map_full_node)
        bo_match = re.search(r"\bbest\s*of\s*(\d+)\b|^\s*bo\s*(\d+)\s*$", map_name, re.IGNORECASE)
        is_best_of = bo_match is not None
        best_of_num = int(bo_match.group(1) or bo_match.group(2)) if bo_match else 1

        series_maps_hint: int | None = None
        if is_best_of and s1 is not None and s2 is not None and 1 <= (s1 + s2) <= best_of_num:
            series_maps_hint = s1 + s2

        kd_cell = row.css_first("td.statsCenterText") or (tds[4] if len(tds) > 4 else None)
        kills: int | None = None
        deaths: int | None = None
        if kd_cell is not None:
            if kd_match := re.search(r"(\d[\d,]*)\s*-\s*(\d[\d,]*)", _txt(kd_cell)):
                kills = int(kd_match.group(1).replace(",", ""))
                deaths = int(kd_match.group(2).replace(",", ""))

        rating_cell = (
            row.css_first("td.ratingPositive")
            or row.css_first("td.ratingNegative")
            or row.css_first("td.ratingNeutral")
            or tds[-1]
        )
        rating = _safe_float(_txt(rating_cell))

        raw_rows.append(
            _RawPlayerMatchRow(
                opponent=opponent,
                rating=rating,
                team=team,
                date=date,
                map_name=map_name,
                is_best_of=is_best_of,
                best_of_num=best_of_num,
                series_maps_hint=series_maps_hint,
                kills=kills,
                deaths=deaths,
                score=score,
                result=result,
                group=group,
                is_first=is_first,
                match_id=match_id,
                ref_kind=ref_kind,
                url=url,
            )
        )

    if not raw_rows:
        return []

    grouped: list[list[_RawPlayerMatchRow]] = []
    for r in raw_rows:
        if not grouped:
            grouped.append([r])
            continue
        cur = grouped[-1]
        prev = cur[-1]
        head = cur[0]

        new_series = False
        if r.is_first:
            new_series = True
        elif r.is_best_of:
            same_explicit_group = bool(r.group and r.group == prev.group)
            footer_summary = (
                not r.group
                and not prev.group
                and len(cur) >= 2
                and _team_exact_match(r.opponent, prev.opponent)
                and (not r.date or not prev.date or r.date == prev.date)
            )
            if any(x.is_best_of for x in cur) or not (same_explicit_group or footer_summary):
                new_series = True
        elif r.group and prev.group:
            if r.group != prev.group or (
                r.opponent and prev.opponent and not _team_exact_match(r.opponent, prev.opponent)
            ):
                new_series = True
        else:
            # 同一系列赛的不同单图拥有各自不同的 mapstatsid，仅比较系列赛级 match/stats_match ID
            same_series_id_space = r.ref_kind == prev.ref_kind and r.ref_kind in (
                "match",
                "stats_match",
            )
            if same_series_id_space and r.match_id and prev.match_id and r.match_id != prev.match_id:
                new_series = True
            elif not _team_exact_match(r.opponent, prev.opponent):
                new_series = True
            elif r.date and prev.date and r.date != prev.date:
                new_series = True
            elif head.is_best_of:
                max_child_maps = head.series_maps_hint or head.best_of_num
                non_bo_count = sum(1 for x in cur if not x.is_best_of)
                if non_bo_count >= max_child_maps:
                    new_series = True

        if new_series:
            grouped.append([r])
        else:
            cur.append(r)

    series_list: list[PlayerRecentMatch] = []
    for s in grouped:
        bo_rows = [r for r in s if r.is_best_of and r.rating is not None]
        non_bo_rows = [r for r in s if not r.is_best_of]
        if bo_rows:
            bo = bo_rows[0]
            rating = round(bo.rating, 2) if bo.rating is not None else None
            kills = bo.kills
            deaths = bo.deaths
            if (kills is None or deaths is None) and non_bo_rows:
                valid_kd = [
                    (r.kills, r.deaths)
                    for r in non_bo_rows
                    if r.kills is not None and r.deaths is not None
                ]
                if valid_kd:
                    kills = sum(k for k, _ in valid_kd)
                    deaths = sum(d for _, d in valid_kd)
            maps_count = len(non_bo_rows) or bo.series_maps_hint or 1
            rep = bo
        else:
            valid_ratings = [r.rating for r in s if r.rating is not None]
            rating = round(sum(valid_ratings) / len(valid_ratings), 2) if valid_ratings else None
            valid_kd = [
                (r.kills, r.deaths)
                for r in s
                if r.kills is not None and r.deaths is not None
            ]
            kills = sum(k for k, _ in valid_kd) if valid_kd else None
            deaths = sum(d for _, d in valid_kd) if valid_kd else None
            maps_count = len(s)
            rep = s[0]

        preferred_row = next(
            (r for r in s if r.ref_kind in ("match", "stats_match") and r.match_id),
            None,
        ) or next((r for r in s if r.match_id), rep)

        series_list.append(
            PlayerRecentMatch(
                opponent=rep.opponent,
                score=rep.score,
                result=rep.result,
                date=rep.date,
                rating=rating,
                url=preferred_row.url,
                team=rep.team,
                map_name=rep.map_name,
                is_best_of=bool(bo_rows),
                kills=kills,
                deaths=deaths,
                maps_count=maps_count,
                match_id=preferred_row.match_id,
            )
        )

    return series_list


def _match_ref_matches(target: PlayerRecentMatch, cand: PlayerRecentMatch) -> bool:
    t_kind, t_id = _extract_match_ref(target.url)
    c_kind, c_id = _extract_match_ref(cand.url)
    if not t_id:
        t_id = target.match_id.strip()
    if not c_id:
        c_id = cand.match_id.strip()
    if not t_id or not c_id:
        return False
    if t_kind and c_kind and t_kind != c_kind:
        return False
    return t_id == c_id


def enrich_player_profile_matches(
    profile: PlayerProfile,
    matches_or_html: Html | list[PlayerRecentMatch],
) -> list[PlayerRecentMatch]:
    """用 ``/stats/players/matches/{id}/{nick}`` 回填 :class:`PlayerProfile` 近 5 场 Rating。

    修复：
    - 绝不无条件覆盖已有 90 天或生涯回退的 ``profile.kd`` / ``kills`` / ``deaths`` / ``kd_scope``；
      仅当 ``profile.kd is None`` 时才估算并明确标注作用域（如 ``"近 N 场统计"``）；
    - 场次关联支持 ``/matches/{id}/`` 与 ``/stats/matches/mapstatsid/{id}/``；
    - 对手比对严格使用精确标准化匹配，绝不在对手为空时盲目匹配。
    """
    series_list = (
        list(matches_or_html)
        if isinstance(matches_or_html, list)
        else parse_player_matches(matches_or_html)
    )
    if not series_list:
        return []

    cursor = 0
    for match in profile.recent_matches:
        if match.rating is not None:
            continue
        for idx in range(cursor, min(len(series_list), cursor + 5)):
            cand = series_list[idx]
            if cand.rating is None:
                continue
            matched = False
            if _match_ref_matches(match, cand):
                matched = True
            elif _team_exact_match(match.opponent, cand.opponent):
                matched = True
            elif (
                cand.team
                and profile.team
                and not _team_exact_match(profile.team, cand.team)
                and _team_exact_match(match.opponent, cand.team)
            ):
                matched = True
            if matched:
                match.rating = round(cand.rating, 2)
                if not match.date and cand.date:
                    match.date = cand.date
                if not match.match_id and cand.match_id:
                    match.match_id = cand.match_id
                cursor = idx + 1
                break

    if profile.kd is None:
        valid_kd = [
            (s.kills, s.deaths)
            for s in series_list
            if s.kills is not None and s.deaths is not None
        ]
        if valid_kd:
            total_kills = sum(k for k, _ in valid_kd)
            total_deaths = sum(d for _, d in valid_kd)
            if total_deaths > 0:
                if profile.kills is None:
                    profile.kills = total_kills
                if profile.deaths is None:
                    profile.deaths = total_deaths
                profile.kd = round(total_kills / total_deaths, 2)
                profile.kd_scope = f"近 {len(valid_kd)} 场统计"

    return series_list


# ————————————————————————— 4. 战队画像解析 —————————————————————————


def _profile_stat_node(t: HTMLParser, label: str) -> Node | None:
    wanted = label.casefold()
    for node in t.css(".profile-team-stat"):
        if _txt(node.css_first("b")).casefold() == wanted:
            return node
    for node in t.css(".profile-team-stat"):
        if wanted in _txt(node).casefold():
            return node
    return None


def _clean_region_text(raw: str) -> str:
    """剥离排名数字（如 ``#15``）和括号，只保留干净地区名。"""
    cleaned = re.sub(r"#\s*\d+", "", raw or "")
    cleaned = re.sub(r"[()\[\]]+", " ", cleaned)
    cleaned = re.sub(r"\b\d+\b", "", cleaned)
    return _norm(cleaned)


def _extract_region_name(regional: Node | None) -> str:
    """从 `.regional-rank`（或任意 `.region-*` 节点 / `title` / `href`）干净提取赛区名。"""
    if regional is None:
        return ""

    # 1. 优先解析标准 title（如 "#15 in Europe on the Valve ranking"）
    title = (regional.attributes.get("title") or "").strip()
    if title:
        if m := re.search(
            r"\bin\s+([A-Za-z][A-Za-z &/-]*?)(?:\s+on\b|\s+ranking\b|$)",
            title,
            re.IGNORECASE,
        ):
            name = _clean_region_text(m.group(1))
            if name:
                return name

    # 2. 次选解析链接路径（如 "/valve-ranking/teams/region/North%20America"）
    href = (regional.attributes.get("href") or "").strip()
    if not href:
        link = regional.css_first("a[href*='/region/']")
        href = (link.attributes.get("href") or "").strip() if link is not None else ""
    if href:
        if m := re.search(r"/region/([^/?#]+)", href, re.IGNORECASE):
            seg = unquote(m.group(1)).replace("-", " ").replace("_", " ")
            name = _clean_region_text(seg)
            if name:
                return name

    # 3. 兼容任意 `.region-*` 子节点或自身节点（不硬编码 `.region-eu`）
    region_code = ""
    for candidate in (regional, *regional.css("[class*='region-']")):
        classes = (candidate.attributes.get("class") or "").split()
        matched_code = ""
        for cls in classes:
            if m := re.match(r"^region-([a-z-]+)$", cls, re.IGNORECASE):
                matched_code = m.group(1).casefold()
                break
        if candidate is not regional and matched_code:
            child_text = _clean_region_text(_txt(candidate))
            if child_text:
                return child_text
        if matched_code and not region_code:
            region_code = matched_code

    # 4. 剥离 `#N` 后的文本（如 "(AM #4)" -> "AM"；纯 "(#8)" -> ""）
    text_clean = _clean_region_text(_txt(regional))
    if text_clean and re.search(r"[A-Za-z]", text_clean):
        return text_clean

    if region_code:
        return _REGION_CODE_MAP.get(region_code, region_code.upper())
    return ""


def _classify_table_heading(text: str) -> str:
    low = _norm(text).casefold()
    if not low:
        return "unknown"
    if any(kw in low for kw in ("recent result", "results for", "past match")):
        return "results"
    if any(kw in low for kw in ("upcoming match", "upcoming for", "next match")):
        return "upcoming"
    return "unknown"


def _table_heading_kind(table_node: Node) -> str:
    # 先看表容器内部标题
    for sel in ("caption", "h1", "h2", "h3", "h4", ".standard-headline", ".table-headline"):
        inner = table_node.css_first(sel)
        if inner is not None:
            kind = _classify_table_heading(_txt(inner))
            if kind != "unknown":
                return kind

    # 再向前扫描同级标题节点，遇到上一张 .match-table 即停止
    def _scan_prev_siblings(start: Node) -> str:
        sib = start.prev
        seen_elements = 0
        while sib is not None and seen_elements < 4:
            if sib.tag == "-text":
                sib = sib.prev
                continue
            sib_cls = set((sib.attributes.get("class") or "").split())
            if "match-table" in sib_cls or sib.css_first(".match-table") is not None:
                break
            seen_elements += 1
            kind = _classify_table_heading(_txt(sib))
            if kind != "unknown":
                return kind
            sib = sib.prev
        return "unknown"

    kind = _scan_prev_siblings(table_node)
    if kind != "unknown":
        return kind

    parent = table_node.parent
    if parent is not None and len(parent.css(".match-table")) == 1:
        return _scan_prev_siblings(parent)
    return "unknown"


def _table_has_scored_rows(table_node: Node) -> bool:
    for row in table_node.css("tr.team-row"):
        score_nodes = row.css(".score-cell .score")
        if sum(1 for n in score_nodes if _txt(n).isdigit()) >= 2:
            return True
        cell = row.css_first(".team-center-cell")
        if cell is not None and re.search(r"\d+\s*:\s*\d+", _txt(cell)):
            return True
    return False


def _select_recent_results_table(t: HTMLParser) -> Node | None:
    """根据表头语义（``Recent results`` vs ``Upcoming matches``）与有效比分行选择近期战绩表。"""
    tables = t.css("#matchesBox .match-table") or t.css(".match-table")
    if not tables:
        return None

    classified = [(tbl, _table_heading_kind(tbl)) for tbl in tables]

    # 1. 显式标注为 Recent results 的表（优先带有效比分的）
    explicit_results = [tbl for tbl, kind in classified if kind == "results"]
    if explicit_results:
        for tbl in explicit_results:
            if _table_has_scored_rows(tbl):
                return tbl
        return explicit_results[0]

    # 2. 排除显式 Upcoming matches 的表，在剩余无表头表格中挑选含真实比分的表
    candidates = [tbl for tbl, kind in classified if kind != "upcoming"]
    for tbl in candidates:
        if _table_has_scored_rows(tbl):
            return tbl
    return None


def parse_team_profile(
    html_or_tree: Html,
    team_id: str,
    url: str = "",
) -> TeamProfile:
    """解析 HLTV 战队主页（``/team/{id}/{slug}``）返回 :class:`TeamProfile`。

    修复：
    - 当本队排在右侧（``ours=False``）时，按本队视角输出 ``f"{our_score} : {their_score}"``；
    - 兼容所有 ``.region-*`` 赛区节点与 ``title``/``href``，绝不混入 ``#N`` 排名数字；
    - 按表头语义（``Recent results`` vs ``Upcoming matches``）选表，不再盲取 ``tables[-1]``。
    """
    t = _parse_tree(html_or_tree, source=url or f"team:{team_id}")
    resolved_id = str(team_id or "").strip() or (_extract_team_id_from_href(url) or "")

    name = _txt(t.css_first(".profile-team-name"))
    country = _txt(t.css_first(".team-country"))
    logo_url = _pick_img_logo(t.css_first(".profile-team-logo-container"), require_teamlogo=False)

    world_rank: int | None = None
    regional_rank: int | None = None
    region = ""
    world_stat = _profile_stat_node(t, "World ranking")
    if world_stat is not None:
        world_text = _txt(world_stat.css_first(".right"))
        nums = [int(x) for x in re.findall(r"#(\d+)", world_text)]
        if nums:
            world_rank = nums[0]
        if len(nums) > 1:
            regional_rank = nums[1]
        regional = world_stat.css_first(".regional-rank")
        if regional is not None:
            if regional_rank is None:
                if rm := re.search(r"#(\d+)", _txt(regional)):
                    regional_rank = int(rm.group(1))
            region = _extract_region_name(regional)

    vrs_rank: int | None = None
    vrs_regional_rank: int | None = None
    vrs_region = ""
    vrs_stat = _profile_stat_node(t, "Valve ranking")
    if vrs_stat is not None:
        right_text = _txt(vrs_stat.css_first(".right"))
        nums = [int(x) for x in re.findall(r"#(\d+)", right_text)]
        if nums:
            vrs_rank = nums[0]
        if len(nums) > 1:
            vrs_regional_rank = nums[1]
        regional = vrs_stat.css_first(".regional-rank")
        if regional is not None:
            if vrs_regional_rank is None:
                if rm := re.search(r"#(\d+)", _txt(regional)):
                    vrs_regional_rank = int(rm.group(1))
            vrs_region = _extract_region_name(regional)

    average_age: float | None = None
    age_stat = _profile_stat_node(t, "Average player age")
    if age_stat is not None:
        average_age = _safe_float(_txt(age_stat.css_first(".right")))

    coach = ""
    coach_stat = _profile_stat_node(t, "Coach")
    if coach_stat is not None:
        coach_link = coach_stat.css_first("a[href*='/coach/']") or coach_stat.css_first(".right")
        coach = _txt(coach_link)

    roster: list[TeamRosterPlayer] = []
    for first_cell in t.css(".playersBox-first-cell"):
        link = first_cell.css_first("a[href*='/player/']")
        if link is None:
            continue
        pid = _extract_player_id_from_href(link.attributes.get("href"))
        if not pid:
            continue
        nick = _txt(first_cell)
        if not nick:
            continue
        row = first_cell.parent
        status = _txt(row.css_first(".status-cell")) if row is not None else ""
        rating = _safe_float(_txt(row.css_first(".rating-cell"))) if row is not None else None
        roster.append(TeamRosterPlayer(player_id=pid, nick=nick, status=status, rating=rating))

    recent_results: list[TeamRecentMatch] = []
    results_table = _select_recent_results_table(t)
    if results_table is not None:
        current_event = ""
        for row in results_table.css("tr"):
            classes = set((row.attributes.get("class") or "").split())
            if "event-header-cell" in classes:
                current_event = _txt(row)
                continue
            if "team-row" not in classes:
                continue
            cell = row.css_first(".team-center-cell")
            teams: list[tuple[str, str]] = []
            if cell is not None:
                for side in (1, 2):
                    link = cell.css_first(f".team-name.team-{side}")
                    if link is None:
                        continue
                    tid = _extract_team_id_from_href(link.attributes.get("href"))
                    tname = _txt(link)
                    if tid and tname:
                        teams.append((tid, tname))
                if len(teams) < 2:
                    seen_ids: set[str] = set()
                    teams = []
                    for link in cell.css("a[href*='/team/']"):
                        tid = _extract_team_id_from_href(link.attributes.get("href"))
                        tname = _txt(link)
                        if not tid or not tname or tid in seen_ids:
                            continue
                        seen_ids.add(tid)
                        teams.append((tid, tname))
            if len(teams) < 2:
                continue

            score_nodes = row.css(".score-cell .score")
            score_values = [int(_txt(n)) for n in score_nodes if _txt(n).isdigit()]
            if len(score_values) >= 2:
                first_score, second_score = score_values[:2]
            else:
                score_match = re.search(r"(\d+)\s*:\s*(\d+)", _txt(cell))
                if not score_match:
                    continue
                first_score, second_score = int(score_match.group(1)), int(score_match.group(2))

            first_id, first_name = teams[0]
            second_id, second_name = teams[1]
            if resolved_id and resolved_id in (first_id, second_id):
                ours = first_id == resolved_id
            elif name:
                first_is_us = _team_exact_match(first_name, name)
                second_is_us = _team_exact_match(second_name, name)
                if second_is_us and not first_is_us:
                    ours = False
                else:
                    ours = True
            else:
                ours = True

            if ours:
                our_score, their_score = first_score, second_score
                opponent = second_name
            else:
                our_score, their_score = second_score, first_score
                opponent = first_name

            result = (
                "win"
                if our_score > their_score
                else "loss"
                if our_score < their_score
                else "draw"
            )
            match_link = row.css_first(".matchpage-button-cell a") or row.css_first(
                ".stats-button-cell a"
            )
            raw_href = (
                (match_link.attributes.get("href", "") or "").strip()
                if match_link is not None
                else ""
            )
            recent_results.append(
                TeamRecentMatch(
                    opponent=opponent,
                    score=f"{our_score} : {their_score}",
                    result=result,
                    event=current_event,
                    date=_txt(row.css_first(".date-cell")),
                    url=_safe_href(raw_href),
                )
            )
            if len(recent_results) >= 5:
                break

    matches_text = _txt(t.css_first("#matchesBox"))
    win_rate = ""
    win_streak = ""
    if match := re.search(r"(\d+)\s*Current win streak", matches_text, re.IGNORECASE):
        win_streak = match.group(1)
    if match := re.search(r"(\d+(?:\.\d+)?%)\s*Win rate", matches_text, re.IGNORECASE):
        win_rate = match.group(1)

    return TeamProfile(
        team_id=resolved_id,
        name=name,
        country=country,
        logo_url=logo_url,
        world_rank=world_rank,
        regional_rank=regional_rank,
        region=region,
        vrs_rank=vrs_rank,
        vrs_regional_rank=vrs_regional_rank,
        vrs_region=vrs_region,
        average_age=average_age,
        coach=coach,
        win_rate=win_rate,
        win_streak=win_streak,
        roster=roster,
        recent_results=recent_results,
    )


# ————————————————————————— 5. 搜索接口 JSON 解析 —————————————————————————


def parse_search(data: Any) -> tuple[list[SearchPlayer], list[SearchTeam]]:
    """解析 HLTV ``/search?term=...`` 返回的 JSON（支持原始 JSON 字符串、字节串或已解码对象）。"""
    payload: Any = data
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", errors="replace")
    if isinstance(payload, str):
        if _is_cf_challenge_str(payload):
            raise ParseError(
                "Cloudflare challenge page detected",
                source="search",
                code="cloudflare_challenge",
            )
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return [], []

    root: dict[str, Any] | None = None
    if isinstance(payload, list):
        for el in payload:
            if isinstance(el, dict) and ("players" in el or "teams" in el):
                root = el
                break
    elif isinstance(payload, dict):
        root = payload
    if not isinstance(root, dict):
        return [], []

    players: list[SearchPlayer] = []
    for p in root.get("players") or ():
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        nick = str(p.get("nickName") or p.get("nick") or "").strip()
        if not pid or not nick:
            continue
        team = p.get("team") if isinstance(p.get("team"), dict) else None
        team_name = str(team.get("name")).strip() if team and team.get("name") else None
        team_logo: str | None = None
        if team:
            raw_logo = team.get("teamLogoDay") or team.get("teamLogoNight")
            team_logo = str(raw_logo).strip() if raw_logo else None
        fullname = " ".join(
            part
            for part in (
                str(p.get("firstName") or "").strip(),
                str(p.get("lastName") or "").strip(),
            )
            if part
        ) or str(p.get("fullname") or "").strip()
        players.append(
            SearchPlayer(
                id=pid,
                nick=nick,
                fullname=fullname,
                team=team_name,
                team_logo=team_logo,
                retired=bool(p.get("retired")),
            )
        )

    teams: list[SearchTeam] = []
    for tm in root.get("teams") or ():
        if not isinstance(tm, dict):
            continue
        tid = str(tm.get("id") or "").strip()
        name = str(tm.get("name") or "").strip()
        if not tid or not name:
            continue
        raw_logo = (
            tm.get("teamLogoDay")
            or tm.get("teamLogoNight")
            or tm.get("logo_url")
            or tm.get("logo")
        )
        logo_url = str(raw_logo).strip() if raw_logo else None
        teams.append(SearchTeam(id=tid, name=name, logo_url=logo_url))

    return players, teams


__all__ = [
    "CS2_RELEASE_UNIX_MS",
    "HLTV_BASE",
    "Html",
    "build_h2h_result",
    "enrich_player_profile_matches",
    "enrich_player_profile_stats",
    "parse_h2h_results",
    "parse_h2h_summary",
    "parse_player_matches",
    "parse_player_profile",
    "parse_player_stats",
    "parse_player_stats_roles",
    "parse_ranking",
    "parse_search",
    "parse_team_profile",
    "parse_vrs_ranking",
]
