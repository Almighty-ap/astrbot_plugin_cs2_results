"""HLTV 比赛列表（/matches）、赛果列表（/results）与单场详情（/matches/{id}）解析器。"""

from __future__ import annotations

import re
import time

from core.domain.errors import ParseError
from core.domain.models import (
    FinishedMatch,
    LineupTeam,
    LiveMatch,
    MapResult,
    MatchDetail,
    PlayerStat,
    ScheduledMatch,
    VrsCell,
    VrsMatchForecast,
    VrsRow,
)
from core.parsers.common import (
    Html,
    HTMLParser,
    Node,
    ensure_not_cloudflare,
    extract_event_id,
    extract_match_id,
    extract_player_id,
    img_src,
    node_int,
    norm_ws,
    parse_tree,
    pick_card_team_logo,
    pick_page_logo,
    safe_float,
    safe_href,
    safe_int,
    safe_ts_ms,
    txt,
)

# 精确容器类名集合：故意不包含 HLTV 的星级评分控件类 `.matchLive`
_LIVE_CONTAINER_CLASSES = frozenset(
    {
        "liveMatch",
        "live-match",
        "liveMatch-container",
        "liveMatches",
        "liveMatchesSection",
        "live-matches",
        "live-matches-section",
        "live-matches-wrapper",
        "match-live",
    }
)
_UPCOMING_CONTAINER_CLASSES = frozenset(
    {
        "upcomingMatch",
        "upcoming-match",
        "upcomingMatches",
        "upcomingMatchesSection",
        "upcomingMatchesAll",
        "upcoming-matches",
        "upcoming-matches-section",
        "upcoming-matches-wrapper",
    }
)
_TBA_TEAM_NAMES = frozenset({"", "tba", "tbd", "to be announced", "to be determined", "-"})
_MAP_CODE_BO1 = frozenset(
    {
        "anc",
        "anb",
        "cbl",
        "cch",
        "d2",
        "inf",
        "mir",
        "mrg",
        "nuk",
        "ovp",
        "trn",
        "vtg",
        "ancient",
        "anubis",
        "cache",
        "cobblestone",
        "dust2",
        "inferno",
        "mirage",
        "nuke",
        "overpass",
        "train",
        "vertigo",
    }
)

_SCORE_PAIR_RE = re.compile(r"(\d+)\s*-\s*(\d+)")
_BO_TEXT_RE = re.compile(r"(?:best\s+of\s+(\d+)|\bbo\s*(\d+)\b)", re.IGNORECASE)
_BO_SHORT_RE = re.compile(r"^bo\d+$", re.IGNORECASE)
_MAPSTATS_ID_RE = re.compile(r"mapstatsid/(\d+)(?:/|$|\?)")
_RANK_NUM_RE = re.compile(r"#?(\d+)")
_SIGNED_INT_RE = re.compile(r"[+-]?\d+")
_VETO_LINE_SPLIT_RE = re.compile(r"(?:\r?\n|(?=\b\d+\.\s*))")
_VETO_NUM_PREFIX_RE = re.compile(r"^(\d+)\.\s*(.+)$")
_VETO_PICK_RE = re.compile(
    r"^(.+?)\s+picked\s+([A-Za-z0-9][A-Za-z0-9_\- ]*?)\s*(?:\([^)]*\))?\.?\s*$",
    re.IGNORECASE,
)
_VETO_DECIDER_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9_\- ]*?)\s+was\s+left\s+over\.?\s*$",
    re.IGNORECASE,
)
_SIMULATED_VETO_TEXT_RE = re.compile(r"(?:\bsimulated\s+veto\b|^\s*simulated\b)", re.IGNORECASE)
_QUOTED_NICK_RE = re.compile(r"'([^']+)'")


def _class_tokens(node: Node | None) -> set[str]:
    if node is None:
        return set()
    return set((node.attributes.get("class") or "").split())


def _has_ancestor_class(node: Node, targets: frozenset[str], *, max_depth: int = 6) -> bool:
    cur: Node | None = node
    depth = 0
    while cur is not None and depth <= max_depth:
        if _class_tokens(cur) & targets:
            return True
        cur = cur.parent
        depth += 1
    return False


def _is_valid_team_name(name: str) -> bool:
    cleaned = norm_ws(name)
    return bool(cleaned) and cleaned.casefold() not in _TBA_TEAM_NAMES


def _card_match_link(card: Node) -> tuple[str, str] | None:
    """提取卡片内唯一的 ``(match_id, href)``；若节点包裹了多场不同比赛则跳过。"""
    links: list[Node] = []
    if card.tag == "a" and "/matches/" in (card.attributes.get("href") or ""):
        links.append(card)
    links.extend(card.css("a[href*='/matches/']"))

    found_mid: str | None = None
    found_href = ""
    for a in links:
        href = a.attributes.get("href") or ""
        mid = extract_match_id(href)
        if not mid:
            continue
        if found_mid is None:
            found_mid = mid
            found_href = href
        elif mid != found_mid:
            return None
    if not found_mid:
        return None
    return found_mid, found_href


def _extract_card_live_scores(card: Node) -> tuple[int | None, int | None]:
    for sel in (
        ".currentMapScore",
        ".match-team-score",
        ".mapScore",
        ".livescore",
        ".matchScore span",
    ):
        nodes = card.css(sel)
        vals = [v for v in (node_int(n) for n in nodes) if v is not None]
        if len(vals) >= 2:
            return vals[0], vals[1]
    return None, None


def _card_has_live_marker(card: Node, time_node: Node | None) -> bool:
    if (
        card.css_first(
            ".match-time-live, .match-live, .match-meta-live, "
            ".live-badge, .currentMapScore, .livescore"
        )
        is not None
    ):
        return True
    if time_node is not None and txt(time_node).upper() == "LIVE":
        return True
    s1, s2 = _extract_card_live_scores(card)
    return s1 is not None and s2 is not None


def _extract_card_event(card: Node) -> tuple[str | None, str, str | None]:
    ev_node = card.css_first("[data-event-id]")
    eid = (ev_node.attributes.get("data-event-id") or "").strip() or None if ev_node else None
    if not eid:
        ev_link = card.css_first("a[href*='/events/']")
        if ev_link:
            eid = extract_event_id(ev_link.attributes.get("href"))

    evh = card.css_first("[data-event-headline]")
    ename = norm_ws(evh.attributes.get("data-event-headline") if evh else "")
    if not ename:
        name_node = card.css_first(".match-event-name, .matchEventName")
        if name_node is not None:
            ename = txt(name_node)
        elif ev_node is not None:
            ename = txt(ev_node)

    elogo = img_src(card.css_first(".match-event-logo, .matchEventLogo"))
    return eid, ename, elogo


def _extract_card_teams(card: Node) -> tuple[str, str]:
    nodes = card.css(".match-teamname")
    if len(nodes) < 2:
        nodes = card.css(".matchTeamName")
    if len(nodes) < 2:
        nodes = card.css(".team")
    names = [txt(n) for n in nodes]
    t1 = names[0] if len(names) > 0 else ""
    t2 = names[1] if len(names) > 1 else ""
    return t1, t2


def _extract_card_best_of(card: Node) -> str:
    meta_node = card.css_first(".match-meta:not(.match-meta-live)") or card.css_first(
        ".match-meta, .matchMeta"
    )
    meta = txt(meta_node)
    if meta.casefold() == "live":
        return ""
    return meta


def _iter_match_cards(tree: HTMLParser) -> list[Node]:
    return tree.css(".liveMatch, .live-match, .upcomingMatch, .upcoming-match, .match")


def parse_live_matches(
    tree: Html,
    *,
    page_fetched_at: float | None = None,
) -> list[LiveMatch]:
    """解析 ``/matches`` 页面中正在直播的比赛。

    优先依据 HLTV 真实直播容器（``.liveMatch`` / ``.live-match`` / ``.liveMatches*``）
    与直播标记判定，绝不把延迟开赛的 upcoming 卡片或过期缓存页误判为直播。
    """
    _ = page_fetched_at  # 保留参数签名以统一 /matches 解析接口（直播判定不依赖墙钟回推）
    t = ensure_not_cloudflare(tree, source="matches")
    by_id: dict[str, LiveMatch] = {}

    for card in _iter_match_cards(t):
        link_info = _card_match_link(card)
        if not link_info:
            continue
        mid, href = link_info

        in_live = _has_ancestor_class(card, _LIVE_CONTAINER_CLASSES)
        in_upcoming = _has_ancestor_class(card, _UPCOMING_CONTAINER_CLASSES)
        mt = card.css_first(".match-time, .matchTime")
        has_live_marker = _card_has_live_marker(card, mt)
        start_unix = safe_ts_ms(mt.attributes.get("data-unix")) if mt is not None else 0

        if in_live or has_live_marker:
            is_live = True
        elif in_upcoming:
            is_live = False
        else:
            # 裸 `.match` 卡片（如精简 DOM）：已摘除 `.match-time[data-unix]` 才视为直播；
            # 仍保留排期时间戳的卡片（含延迟开赛或旧缓存）绝不误判为直播。
            is_live = mt is None or start_unix == 0

        if not is_live:
            continue

        team1, team2 = _extract_card_teams(card)
        if not _is_valid_team_name(team1) or not _is_valid_team_name(team2):
            continue

        eid, ename, elogo = _extract_card_event(card)
        t1_logo = pick_card_team_logo(card, team1) or pick_card_team_logo(card, team1, "img")
        t2_logo = pick_card_team_logo(card, team2) or pick_card_team_logo(card, team2, "img")
        best_of = _extract_card_best_of(card)
        score1, score2 = _extract_card_live_scores(card)

        prev = by_id.get(mid)
        if prev is not None:
            if prev.event_id and not eid:
                # 保留已有 event_id，仅回填缺失的细节字段
                if not prev.best_of and best_of:
                    prev.best_of = best_of
                if prev.score1 is None and score1 is not None:
                    prev.score1, prev.score2 = score1, score2
                if not prev.team1_logo and t1_logo:
                    prev.team1_logo = t1_logo
                if not prev.team2_logo and t2_logo:
                    prev.team2_logo = t2_logo
                if not prev.event_logo and elogo:
                    prev.event_logo = elogo
                continue
            # 新卡片带 event_id 或字段更全时合并覆盖
            best_of = best_of or prev.best_of
            if score1 is None:
                score1, score2 = prev.score1, prev.score2
            t1_logo = t1_logo or prev.team1_logo
            t2_logo = t2_logo or prev.team2_logo
            elogo = elogo or prev.event_logo
            ename = ename or prev.event_name

        by_id[mid] = LiveMatch(
            match_id=mid,
            url=safe_href(href),
            event_id=eid,
            event_name=ename,
            team1=team1,
            team2=team2,
            team1_logo=t1_logo,
            team2_logo=t2_logo,
            event_logo=elogo,
            best_of=best_of,
            score1=score1,
            score2=score2,
        )

    return list(by_id.values())


def parse_upcoming_matches(
    tree: Html,
    *,
    page_fetched_at: float | None = None,
) -> list[ScheduledMatch]:
    """解析 ``/matches`` 页面中待开始的比赛（按开赛时间升序，完整填充 ``url``）。"""
    t = ensure_not_cloudflare(tree, source="matches")
    ref_ms = int((page_fetched_at if page_fetched_at is not None else time.time()) * 1000)
    by_id: dict[str, ScheduledMatch] = {}

    for card in _iter_match_cards(t):
        link_info = _card_match_link(card)
        if not link_info:
            continue
        mid, href = link_info

        in_live = _has_ancestor_class(card, _LIVE_CONTAINER_CLASSES)
        in_upcoming = _has_ancestor_class(card, _UPCOMING_CONTAINER_CLASSES)
        mt = card.css_first(".match-time, .matchTime")
        if in_live or _card_has_live_marker(card, mt):
            continue

        start_unix = safe_ts_ms(mt.attributes.get("data-unix")) if mt is not None else 0
        if start_unix <= 0:
            continue
        # 明确处于 .upcomingMatch 容器内时允许延迟开赛场次保留；
        # 裸 .match 卡片要求开赛时间晚于参考时间。
        if not in_upcoming and start_unix <= ref_ms:
            continue

        team1, team2 = _extract_card_teams(card)
        if not _is_valid_team_name(team1) or not _is_valid_team_name(team2):
            continue

        eid, ename, elogo = _extract_card_event(card)
        t1_logo = pick_card_team_logo(card, team1) or pick_card_team_logo(card, team1, "img")
        t2_logo = pick_card_team_logo(card, team2) or pick_card_team_logo(card, team2, "img")
        best_of = _extract_card_best_of(card)

        prev = by_id.get(mid)
        if prev is not None:
            if prev.event_id and not eid:
                if not prev.best_of and best_of:
                    prev.best_of = best_of
                if not prev.team1_logo and t1_logo:
                    prev.team1_logo = t1_logo
                if not prev.team2_logo and t2_logo:
                    prev.team2_logo = t2_logo
                if not prev.event_logo and elogo:
                    prev.event_logo = elogo
                continue
            best_of = best_of or prev.best_of
            t1_logo = t1_logo or prev.team1_logo
            t2_logo = t2_logo or prev.team2_logo
            elogo = elogo or prev.event_logo
            ename = ename or prev.event_name

        by_id[mid] = ScheduledMatch(
            match_id=mid,
            event_id=eid,
            event_name=ename,
            event_logo=elogo,
            team1=team1,
            team2=team2,
            start_unix=start_unix,
            best_of=best_of,
            team1_logo=t1_logo,
            team2_logo=t2_logo,
            status="upcoming",
            url=safe_href(href),
        )

    out = list(by_id.values())
    out.sort(key=lambda m: m.start_unix)
    return out


def live_match_ids(tree: Html, *, page_fetched_at: float | None = None) -> set[str]:
    """提取 ``/matches`` 当前直播中的比赛 ID 集合。"""
    return {m.match_id for m in parse_live_matches(tree, page_fetched_at=page_fetched_at)}


def _parse_result_best_of(card: Node) -> str:
    raw = txt(card.css_first(".map-text")).lower()
    if not raw:
        return ""
    if _BO_SHORT_RE.fullmatch(raw):
        return raw
    if raw in _MAP_CODE_BO1:
        return "bo1"
    return ""


def parse_results(tree: Html) -> list[FinishedMatch]:
    """解析 ``/results`` 页面中已完赛的场次列表（按完赛时间升序）。"""
    t = ensure_not_cloudflare(tree, source="results")
    by_id: dict[str, FinishedMatch] = {}

    for card in t.css(".result-con"):
        # 顶部 Featured results 缺时间戳且与正式列表重复；同时拒绝非法或负时间戳
        finished_unix = safe_ts_ms(card.attributes.get("data-zonedgrouping-entry-unix"))
        if finished_unix <= 0:
            continue

        a = card.css_first("a[href*='/matches/']")
        href = (a.attributes.get("href") or "") if a is not None else ""
        mid = extract_match_id(href)
        if not mid or mid in by_id:
            continue

        team_nodes = card.css(".team")
        if len(team_nodes) < 2:
            continue
        team1 = txt(team_nodes[0])
        team2 = txt(team_nodes[1])
        if not _is_valid_team_name(team1) or not _is_valid_team_name(team2):
            continue

        score_match = _SCORE_PAIR_RE.search(txt(card.css_first(".result-score")))
        if score_match:
            s1, s2 = int(score_match.group(1)), int(score_match.group(2))
        else:
            s1, s2 = 0, 0

        winner: str | None = None
        if "team-won" in _class_tokens(team_nodes[0]):
            winner = "team1"
        elif "team-won" in _class_tokens(team_nodes[1]):
            winner = "team2"
        else:
            won_text = txt(card.css_first(".team-won"))
            if won_text == team1:
                winner = "team1"
            elif won_text == team2:
                winner = "team2"
            elif score_match and s1 != s2:
                winner = "team1" if s1 > s2 else "team2"

        elogo: str | None = None
        for img in card.css("img"):
            u = img_src(img)
            if u and "eventlogo/" in u:
                elogo = u
                break

        evd = card.css_first("[data-event-id]")
        eid = (evd.attributes.get("data-event-id") or "").strip() or None if evd else None
        if not eid:
            eva = card.css_first("a[href*='/events/']")
            if eva is not None:
                eid = extract_event_id(eva.attributes.get("href"))

        by_id[mid] = FinishedMatch(
            match_id=mid,
            url=safe_href(href),
            event_id=eid,
            event_name=txt(card.css_first(".event-name")),
            event_logo=elogo,
            team1=team1,
            team2=team2,
            team1_logo=pick_card_team_logo(card, team1, "img"),
            team2_logo=pick_card_team_logo(card, team2, "img"),
            score1=s1,
            score2=s2,
            winner=winner,
            best_of=_parse_result_best_of(card),
            finished_unix=finished_unix,
        )

    out = list(by_id.values())
    out.sort(key=lambda r: r.finished_unix)
    return out


def _is_simulated_veto_box(node: Node) -> bool:
    cls = (node.attributes.get("class") or "").lower()
    if "simulated" in cls:
        return True
    cur = node.parent
    for _ in range(3):
        if cur is None:
            break
        if "simulated" in (cur.attributes.get("class") or "").lower():
            return True
        cur = cur.parent
    header = txt(node.css_first(".veto-box-header, .box-headline, .headline"))
    if header and "simulated" in header.lower():
        return True
    return bool(_SIMULATED_VETO_TEXT_RE.search(txt(node)))


def _is_simulated_mapholder(node: Node) -> bool:
    cls = (node.attributes.get("class") or "").lower()
    if "simulated" in cls:
        return True
    cur = node.parent
    for _ in range(3):
        if cur is None:
            break
        if "simulated" in (cur.attributes.get("class") or "").lower():
            return True
        cur = cur.parent
    return False


def _parse_veto_picks(tree: HTMLParser, team1: str, team2: str) -> dict[str, str]:
    """解析真实 veto 序列中的选图归属 -> ``{map_name_lower: "team1" | "team2" | "decider"}``。"""
    t1_norm = norm_ws(team1).casefold()
    t2_norm = norm_ws(team2).casefold()

    def resolve_side(name: str) -> str | None:
        n = norm_ws(name).casefold()
        if not n:
            return None
        if n == t1_norm:
            return "team1"
        if n == t2_norm:
            return "team2"
        m1 = bool(t1_norm and (n in t1_norm or t1_norm in n))
        m2 = bool(t2_norm and (n in t2_norm or t2_norm in n))
        if m1 and not m2:
            return "team1"
        if m2 and not m1:
            return "team2"
        return None

    picks: dict[str, str] = {}
    for vb in tree.css(".veto-box"):
        if _is_simulated_veto_box(vb):
            continue

        item_divs = vb.css(".padding > div")
        if item_divs:
            lines = [txt(d) for d in item_divs if txt(d)]
        else:
            raw_text = txt(vb)
            lowered = raw_text.lower()
            if "picked" not in lowered and "left over" not in lowered:
                continue
            lines = [
                seg.strip() for seg in _VETO_LINE_SPLIT_RE.split(raw_text) if seg and seg.strip()
            ]

        for seg in lines:
            m_num = _VETO_NUM_PREFIX_RE.match(seg)
            content = m_num.group(2).strip() if m_num else seg
            m_pick = _VETO_PICK_RE.match(content)
            if m_pick:
                side = resolve_side(m_pick.group(1))
                if side:
                    map_key = norm_ws(m_pick.group(2)).lower()
                    picks[map_key] = side
                continue
            m_dec = _VETO_DECIDER_RE.match(content)
            if m_dec:
                map_key = norm_ws(m_dec.group(1)).lower()
                picks[map_key] = "decider"

    return picks


def _vrs_cell(wrapper: Node | None) -> VrsCell | None:
    """解析单个 ``.vrs-forecast-numbers-wrapper`` 为 :class:`VrsCell`。"""
    if wrapper is None:
        return None
    points = txt(wrapper.css_first(".vrs-forecast-points"))
    rk = wrapper.css_first(".vrs-forecast-ranking")
    rank: int | None = None
    trend = "unchanged"
    if rk is not None:
        m = _RANK_NUM_RE.search(txt(rk))
        rank = int(m.group(1)) if m else None
        cls = (rk.attributes.get("class") or "").lower()
        if "rising" in cls:
            trend = "rising"
        elif "falling" in cls:
            trend = "falling"

    delta: int | None = None
    small = wrapper.css_first(".vrs-forecast-small-points")
    if small is not None:
        dm = _SIGNED_INT_RE.search(txt(small))
        if dm:
            delta = int(dm.group(0))
            if trend == "falling" and delta > 0:
                delta = -delta
            elif trend == "rising" and delta < 0:
                delta = abs(delta)

    if not points and rank is None:
        return None
    return VrsCell(points=points, rank=rank, rank_delta=delta, trend=trend)


def parse_vrs(html_or_tree: Html) -> VrsMatchForecast | None:
    """解析比赛页 VRS 预测 / 赛后结算面板。

    要求显式结算信号（列头 ``before`` / ``result`` 或 ``VRS result`` 标题）才标记
    ``settled=True``，绝不在右列缺失时把赛前预测误判为已结算。
    """
    t = parse_tree(html_or_tree)
    box = t.css_first(".vrs-forecast-container")
    if box is None:
        return None

    names = [txt(n) for n in box.css(".vrs-forecast-team-name")][:2]
    if len(names) < 2:
        return None

    cols: dict[str, list[Node]] = {}
    for key, sel in (
        ("current", ".vrs-forecast-left-numbers"),
        ("win", ".vrs-forecast-middle"),
        ("lose", ".vrs-forecast-right"),
    ):
        col = box.css_first(sel)
        cols[key] = col.css(".vrs-forecast-numbers-wrapper")[:2] if col is not None else []

    headers = [txt(h).lower() for h in box.css(".vrs-forecast-header") if txt(h)]
    has_before_header = any(h == "before" or h.startswith("before") for h in headers)
    has_result_header = any(h == "result" or h.startswith("result") for h in headers)
    has_forecast_header = any(
        "if" in h or "wins" in h or "loses" in h or h == "current" for h in headers
    )

    vrs_headlines = [
        txt(h).lower()
        for h in t.css(".headline, .standard-headline, h2, h3")
        if "vrs" in txt(h).lower()
    ]
    has_vrs_result_headline = any(
        "result" in h and "forecast" not in h for h in vrs_headlines
    )
    has_vrs_forecast_headline = any("forecast" in h for h in vrs_headlines)

    if cols["lose"]:
        settled = False
    else:
        settled = (
            has_before_header
            or has_result_header
            or (
                has_vrs_result_headline
                and not has_forecast_header
                and not has_vrs_forecast_headline
            )
        )

    def _cell(key: str, idx: int) -> VrsCell | None:
        col = cols[key]
        return _vrs_cell(col[idx]) if idx < len(col) else None

    rows = [
        VrsRow(
            name=nm,
            current=_cell("current", i),
            win=_cell("win", i),
            lose=_cell("lose", i),
        )
        for i, nm in enumerate(names)
    ]
    if not any(r.current or r.win or r.lose for r in rows):
        return None
    return VrsMatchForecast(settled=settled, rows=rows)


def _map_players(tree: HTMLParser, mapstatsid: str) -> tuple[list[PlayerStat], list[PlayerStat]]:
    """解析单图双方选手战绩表（优先 ``traditional-data`` 列，避开隐藏的 eco-adjusted 列）。"""
    node = tree.css_first(f'[id="{mapstatsid}-content"]')
    if node is None:
        return [], []
    tables = node.css("table.totalstats")
    teams: list[list[PlayerStat]] = [[], []]
    for idx, tbl in enumerate(tables[:2]):
        for row in tbl.css("tr"):
            if "header-row" in _class_tokens(row):
                continue
            nick_el = row.css_first(".player-nick") or row.css_first("td.players a")
            rat_el = (
                row.css_first("td.rating.traditional-data")
                or row.css_first("td.rating:not(.hidden)")
                or row.css_first("td.rating")
            )
            if nick_el is None or rat_el is None:
                continue
            rating = safe_float(txt(rat_el))
            if rating is None:
                continue

            kills: int | None = None
            deaths: int | None = None
            kd_el = (
                row.css_first("td.kd.traditional-data")
                or row.css_first("td.kd:not(.hidden)")
                or row.css_first("td.kd")
            )
            if kd_el is not None:
                mkd = _SCORE_PAIR_RE.search(txt(kd_el))
                if mkd:
                    kills = int(mkd.group(1))
                    deaths = int(mkd.group(2))

            player_link = row.css_first("td.players a[href*='/player/']") or row.css_first(
                "a[href*='/player/']"
            )
            pid = (
                extract_player_id(player_link.attributes.get("href")) or ""
                if player_link is not None
                else ""
            )

            adr_el = row.css_first("td.adr.traditional-data") or row.css_first(
                "td.adr:not(.hidden)"
            )
            kast_el = row.css_first("td.kast.traditional-data") or row.css_first(
                "td.kast:not(.hidden)"
            )
            adr = safe_float(txt(adr_el)) if adr_el is not None else None
            kast = safe_float(txt(kast_el)) if kast_el is not None else None

            teams[idx].append(
                PlayerStat(
                    nick=txt(nick_el),
                    rating=rating,
                    kills=kills,
                    deaths=deaths,
                    player_id=pid,
                    adr=adr,
                    kast=kast,
                )
            )
    return teams[0], teams[1]


def parse_lineup(html_or_tree: Html) -> list[LineupTeam]:
    """从比赛页解析双方首发五人阵容。"""
    t = ensure_not_cloudflare(html_or_tree, source="match_lineup")
    buckets: dict[int, list[tuple[str, str]]] = {1: [], 2: []}
    seen: set[tuple[int, str]] = set()

    for pc in t.css(".player-compare[data-player-id]"):
        pid = (pc.attributes.get("data-player-id") or "").strip()
        ordi_raw = (pc.attributes.get("data-team-ordinal") or "").strip()
        if not pid or ordi_raw not in ("1", "2"):
            continue
        ordi = int(ordi_raw)
        if (ordi, pid) in seen:
            continue
        seen.add((ordi, pid))

        nick = ""
        img = pc.css_first("img")
        if img is not None:
            alt = img.attributes.get("alt") or img.attributes.get("title") or ""
            m_nick = _QUOTED_NICK_RE.search(alt)
            nick = norm_ws(m_nick.group(1)) if m_nick else ""
        if not nick:
            nick = txt(pc.css_first(".player-nick"))
        buckets[ordi].append((pid, nick))

    names: dict[int, str] = {1: "", 2: ""}
    ranks: dict[int, int | None] = {1: None, 2: None}
    logos: dict[int, str | None] = {1: None, 2: None}
    for i, box in enumerate(t.css(".lineup.standard-box")[:2], start=1):
        a = box.css_first("a[href*='/team/']")
        names[i] = txt(a)
        hd = box.css_first(".box-headline")
        if hd is not None:
            rm = re.search(r"#(\d+)", txt(hd))
            if rm:
                ranks[i] = int(rm.group(1))
        limg = box.css_first("img.logo") or box.css_first("img[title]")
        if limg is not None:
            logos[i] = img_src(limg)

    out: list[LineupTeam] = []
    for ordi in (1, 2):
        if buckets[ordi]:
            out.append(
                LineupTeam(
                    name=names.get(ordi, ""),
                    ordinal=ordi,
                    players=buckets[ordi][:5],
                    rank=ranks[ordi],
                    logo_url=logos[ordi],
                )
            )
    return out


def lineup_player_ids(html_or_tree: Html) -> set[str]:
    """提取比赛页首发阵容中全部 player_id。"""
    return {pid for team in parse_lineup(html_or_tree) for pid, _ in team.players}


def _extract_veto_header_meta(tree: HTMLParser) -> tuple[int | None, str, bool]:
    parsed_bo: int | None = None
    stage = ""
    is_lan = False

    candidates: list[Node] = []
    for vb in tree.css(".veto-box"):
        if _is_simulated_veto_box(vb):
            continue
        pre = vb.css_first(".preformatted-text")
        if pre is not None:
            candidates.append(pre)
        else:
            candidates.append(vb)

    for node in candidates:
        vt = txt(node)
        if not vt:
            continue
        if parsed_bo is None:
            m_bo = _BO_TEXT_RE.search(vt)
            if m_bo:
                raw_n = m_bo.group(1) or m_bo.group(2)
                bo_val = safe_int(raw_n)
                if bo_val and bo_val >= 1:
                    parsed_bo = bo_val
        if not is_lan and "(lan)" in vt.lower():
            is_lan = True
        if not stage and "*" in vt:
            stage = vt.split("*", 1)[1].strip()
        if parsed_bo is not None and stage:
            break

    return parsed_bo, stage, is_lan


def parse_match(
    html_or_tree: Html,
    match_id: str = "",
    url: str = "",
) -> MatchDetail:
    """解析单场比赛详情页 ``/matches/{id}/...``。

    - Cloudflare 拦截页或完全缺失比赛骨架时抛出 :class:`ParseError`（绝不伪造 Team 1 / Team 2）。
    - ``best_of`` 同时结合 veto 赛制文本与 ``.mapholder`` 数量交叉校验，杜绝误默认 BO1。
    - 保留已结算的 ``Default`` 胜者组/弃权图优势（计入 ``series1``/``series2``）。
    """
    if not url and "/matches/" in (match_id or ""):
        url = safe_href(match_id)
        match_id = extract_match_id(url) or ""
    else:
        url = safe_href(url) if url else ""
        match_id = (match_id or extract_match_id(url) or "").strip()

    source = url or match_id or "match"
    t = ensure_not_cloudflare(html_or_tree, source=source)

    def _team_name(primary_sel: str, fallback_sel: str) -> str:
        box = t.css_first(primary_sel) or t.css_first(fallback_sel)
        return txt(box.css_first(".teamName")) if box is not None else ""

    team1 = _team_name(".team1-gradient", ".team1")
    team2 = _team_name(".team2-gradient", ".team2")

    raw_mapholders = [mh for mh in t.css(".mapholder") if not _is_simulated_mapholder(mh)]

    has_teams = bool(team1 and team2)
    has_maps = bool(raw_mapholders)
    if not has_teams and not has_maps:
        raise ParseError(
            "Match page skeleton missing (no teams or map holders found)",
            source=source,
            code="missing_skeleton",
        )

    parsed_bo, stage, is_lan = _extract_veto_header_meta(t)
    mapholder_count = len(raw_mapholders)
    if parsed_bo is not None:
        best_of = max(parsed_bo, mapholder_count)
    else:
        # veto 文本未渲染时绝不静默默认 BO1；依据 mapholder 数量保底至少 BO3（4 张图按 BO5 计）
        inferred = 5 if mapholder_count == 4 else mapholder_count
        best_of = max(3, inferred)

    ev = t.css_first(".timeAndEvent .event a") or t.css_first(".event a[href*='/events/']")
    event_name = txt(ev)
    event_id = extract_event_id(ev.attributes.get("href")) if ev is not None else None

    time_el = t.css_first(".timeAndEvent .time[data-unix]") or t.css_first(
        ".timeAndEvent [data-unix]"
    )
    start_unix = safe_ts_ms(time_el.attributes.get("data-unix")) if time_el is not None else 0
    countdown = txt(t.css_first(".timeAndEvent .countdown") or t.css_first(".countdown"))

    picks = _parse_veto_picks(t, team1, team2)

    maps: list[MapResult] = []
    for mh in raw_mapholders:
        name = txt(mh.css_first(".mapname"))
        if not name or name.upper() in ("TBA", "TBD"):
            continue

        res = mh.css_first(".results")
        played = bool(res is not None and "played" in _class_tokens(res))
        left = mh.css_first(".results-left")
        right = mh.css_first(".results-right")
        ls = node_int(mh.css_first(".results-left .results-team-score"))
        rs = node_int(mh.css_first(".results-right .results-team-score"))

        winner: str | None = None
        if left is not None and "won" in _class_tokens(left):
            winner = "team1"
        elif right is not None and "won" in _class_tokens(right):
            winner = "team2"

        halves = txt(mh.css_first(".results-center-half-score"))
        stats_a = mh.css_first("a[href*='mapstatsid/']")
        msid: str | None = None
        if stats_a is not None:
            m_id = _MAPSTATS_ID_RE.search(stats_a.attributes.get("href") or "")
            msid = m_id.group(1) if m_id else None

        if name.upper() == "DEFAULT":
            # 胜者组/弃权默认图优势（如 1-0）：无 mapstatsid，只要已判胜即计入大场比分
            if winner is None and ls is not None and rs is not None and ls != rs:
                winner = "team1" if ls > rs else "team2"
            default_finished = winner is not None and (
                played or (ls is not None and rs is not None and ls != rs)
            )
            if not default_finished:
                continue
            maps.append(
                MapResult(
                    name=name,
                    mapstatsid=msid,
                    team1_score=ls,
                    team2_score=rs,
                    winner=winner,
                    halves=halves,
                    finished=True,
                    team1_players=[],
                    team2_players=[],
                    picked_by=None,
                )
            )
            continue

        # 实测直播中的普通地图会提前出现 played / 实时比分 / 领先方 won，
        # 仅当 HLTV 入库并生成 mapstatsid 链接时才算完赛。
        finished = (
            played
            and ls is not None
            and rs is not None
            and winner is not None
            and msid is not None
        )
        t1_players, t2_players = _map_players(t, msid) if (finished and msid) else ([], [])
        maps.append(
            MapResult(
                name=name,
                mapstatsid=msid,
                team1_score=ls,
                team2_score=rs,
                winner=winner,
                halves=halves,
                finished=finished,
                team1_players=t1_players,
                team2_players=t2_players,
                picked_by=picks.get(name.lower()),
            )
        )

    return MatchDetail(
        match_id=match_id,
        url=url,
        event_name=event_name,
        event_id=event_id,
        stage=stage,
        best_of=best_of,
        is_lan=is_lan,
        team1=team1,
        team2=team2,
        team1_logo=pick_page_logo(t, "teamlogo", team1),
        team2_logo=pick_page_logo(t, "teamlogo", team2),
        event_logo=pick_page_logo(t, "eventlogo", event_name, allow_fallback=True),
        maps=maps,
        vrs=parse_vrs(t),
        start_unix=start_unix,
        countdown=countdown,
        lineups=parse_lineup(t),
    )


__all__ = [
    "lineup_player_ids",
    "live_match_ids",
    "parse_lineup",
    "parse_live_matches",
    "parse_match",
    "parse_results",
    "parse_upcoming_matches",
    "parse_vrs",
]
