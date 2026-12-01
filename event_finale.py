"""HLTV 赛事收官数据独立解析模块。

纯 HTML 解析（零网络、零数据库依赖），输入赛事详情页 HTML（及可选的赛事统计页 HTML），
输出结构化 dict，便于直接用缓存 HTML fixture 进行毫秒级单元测试。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from . import names
from .hltv import (
    BASE,
    Html,
    HTMLParser,
    Node,
    _event_meta,
    _logo_variant_rank,
    _norm,
    _pick_logo,
    _txt,
    parse_brackets,
    parse_major_stage_info,
    tree,
)

_ENDED_STATUS_WORDS = frozenset({"finished", "ended", "completed", "event ended"})
_PLACE_NUM_RE = re.compile(r"^(\d+)")
_RANGE_PLACE_RE = re.compile(r"^\s*#?(\d+)(?:st|nd|rd|th)?\s*[-–—/]\s*(\d+)", re.I)
_SOLE_FIRST_RE = re.compile(r"^\s*#?1(?:st)?\s*$", re.I)
_TEAM_ID_RE = re.compile(r"/team/(\d+)/")
_PLAYER_ID_RE = re.compile(r"/(?:stats/)?players?/(\d+)/")
_EVENT_ID_RE = re.compile(r"/events/(\d+)(?:/|$|\?)")
_QUOTED_NICK_RE = re.compile(r"'([^']+)'")
_RATING_NUM_RE = re.compile(r"\b([012]\.\d{2})\b")
_YEAR_TAIL_RE = re.compile(r"\b((?:19|20)\d{2})\s*$")
_PRELIM_LABEL_RE = re.compile(
    r"(?:^|\b)(?:stage\s*(?:1|2|3|i|ii|iii)|opening(?:\s+stage)?|elimination(?:\s+stage)?|"
    r"challengers(?:\s+stage)?|legends(?:\s+stage)?|play[\s-]*in|"
    r"closed\s+qualifier|open\s+qualifier|qualifier|qualifiers|rmr)(?:\b|$)",
    re.I,
)
_FINAL_LABEL_RE = re.compile(
    r"(?:^|\b)(?:stage\s*3\s*(?:&|and)\s*playoffs?|stage\s*(?:4|iv)|"
    r"playoffs?(?:\s+stage)?|champions(?:\s+stage)?|main(?:\s+stage|\s+event)?|finals?)(?:\b|$)",
    re.I,
)


def _img_url(img: Optional[Node]) -> Optional[str]:
    if img is None:
        return None
    u = img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or ""
    u = u.strip()
    if u.startswith("//"):
        return f"https:{u}"
    if u.startswith("/"):
        return f"{BASE}{u}"
    return u or None


def _pick_node_logo(node: Node, title: str = "") -> Optional[str]:
    """在一个局部容器内挑选最优队标（优先 day-only 变体，兼容 title 匹配）。"""
    best_u: Optional[str] = None
    best_rank = 99
    title_l = (title or "").lower()
    for img in node.css("img"):
        u = _img_url(img)
        if not u or ("teamlogo/" not in u and "eventlogo/" not in u):
            continue
        cls = img.attributes.get("class") or ""
        rank = _logo_variant_rank(cls)
        it = (img.attributes.get("title") or img.attributes.get("alt") or "").lower()
        if title_l and it and it != title_l:
            rank += 10
        if rank < best_rank:
            best_u = u
            best_rank = rank
    return best_u


def _extract_event_logo(t: HTMLParser, name: str) -> Optional[str]:
    exact = _pick_logo(t, "eventlogo", name, allow_fallback=False)
    if exact:
        return exact
    og = t.css_first("meta[property='og:image']")
    if og:
        content = (og.attributes.get("content") or "").strip()
        if "eventlogo/" in content:
            return content
    return _pick_logo(t, "eventlogo", name, allow_fallback=True)


def _extract_event_id_and_url(
    t: HTMLParser, event_id: str = "", event_url: str = ""
) -> tuple[str, str]:
    eid = str(event_id or "").strip()
    url = str(event_url or "").strip()
    canonical = ""
    can_node = t.css_first("link[rel='canonical']")
    if can_node:
        canonical = (can_node.attributes.get("href") or "").strip()
    if not canonical:
        hub_top = t.css_first("a.event-hub-top[href*='/events/']")
        if hub_top:
            href = (hub_top.attributes.get("href") or "").strip()
            canonical = f"{BASE}{href}" if href.startswith("/") else href
    if not canonical:
        sb = t.css_first("a.sidebar-single-line-item[href*='/events/']")
        if sb:
            href = (sb.attributes.get("href") or "").strip().split("#")[0]
            canonical = f"{BASE}{href}" if href.startswith("/") else href

    if not url and canonical:
        url = canonical
    if not eid:
        for candidate in (url, canonical):
            m = _EVENT_ID_RE.search(candidate)
            if m:
                eid = m.group(1)
                break
    if not url and eid:
        url = f"{BASE}/events/{eid}/x"
    elif url.startswith("/"):
        url = f"{BASE}{url}"
    return eid, url


def _is_event_ended(t: HTMLParser) -> tuple[bool, str]:
    ind = t.css_first(".event-hub-indicator")
    if ind is None:
        return False, ""
    cls = (ind.attributes.get("class") or "").lower()
    text = _txt(ind)
    tl = text.lower()
    if "event-ended" in cls or tl in _ENDED_STATUS_WORDS:
        return True, text or "Finished"
    return False, text


def _parse_rank_num(rank_text: str) -> int:
    m = _PLACE_NUM_RE.match((rank_text or "").strip())
    return int(m.group(1)) if m else 999


def _parse_event_dates(t: HTMLParser) -> tuple[int, int, str, str]:
    """解析赛事头部起止时间戳及原始日期文案，返回 (start_unix, end_unix, start_text, end_text)。"""
    date_node = t.css_first(".event-header-component .eventdate")
    if date_node is None:
        for cand in t.css(".eventdate"):
            if cand.css("span[data-unix]"):
                date_node = cand
                break
    if date_node is None:
        return 0, 0, "", ""
    spans = date_node.css("span[data-unix]")
    if not spans:
        return 0, 0, "", ""
    su = (spans[0].attributes.get("data-unix") or "").strip()
    eu = (spans[-1].attributes.get("data-unix") or "").strip()
    start_unix = int(su) if su.isdigit() else 0
    end_unix = int(eu) if eu.isdigit() else start_unix
    start_text = _txt(spans[0])
    end_text = _txt(spans[-1])
    return start_unix, end_unix, start_text, end_text


def _parse_linked_events(t: HTMLParser) -> list[dict[str, Any]]:
    """解析 HLTV 赛事页的 Grouped events (.linked-events-container a.linked-event)。"""
    nodes = t.css(".linked-events-container a.linked-event[href*='/events/']") or t.css(
        "a.linked-event[href*='/events/']"
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in nodes:
        href = (a.attributes.get("href") or "").strip()
        m = _EVENT_ID_RE.search(href)
        if not m:
            continue
        eid = m.group(1)
        if eid in seen:
            continue
        seen.add(eid)
        clean_href = href.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        slug = clean_href.split("/")[-1] if clean_href else ""
        if slug == eid:
            slug = ""
        url = f"{BASE}{href}" if href.startswith("/") else href
        stage_label = _txt(a.css_first(".linked-event-title"))
        # 注意：HLTV 的 linked-event img 中 alt 可能是当前页名称，title 才是关联赛段的真实全名
        img = a.css_first("img[title]")
        full_name = _norm((img.attributes.get("title") or "") if img else "")
        if not full_name:
            full_name = stage_label

        start_unix = end_unix = 0
        start_text = end_text = ""
        info = a.css_first(".linked-event-info")
        spans = info.css("span[data-unix]") if info else a.css("span[data-unix]")
        if spans:
            su = (spans[0].attributes.get("data-unix") or "").strip()
            eu = (spans[-1].attributes.get("data-unix") or "").strip()
            start_unix = int(su) if su.isdigit() else 0
            end_unix = int(eu) if eu.isdigit() else start_unix
            start_text = _txt(spans[0])
            end_text = _txt(spans[-1])
        out.append(
            {
                "event_id": eid,
                "slug": slug,
                "url": url,
                "stage_label": stage_label,
                "full_name": full_name,
                "start_unix": start_unix,
                "end_unix": end_unix,
                "start_text": start_text,
                "end_text": end_text,
            }
        )
    return out


def _classify_stage_role(stage_label: str, full_name: str, slug: str) -> tuple[int, bool]:
    """判定赛段在多赛段赛事中的顺序与是否前置赛段，返回 (stage_order, is_preliminary)。"""
    mj = parse_major_stage_info(full_name, slug)
    if mj is not None:
        # 若 linked-event-title 显式标了 "Stage 1" / "Stage 3 & Playoffs"，优先校验标签
        lbl = _norm(stage_label)
        if lbl:
            if _FINAL_LABEL_RE.search(lbl):
                return 4, False
            if re.search(r"\bstage\s*(?:3|iii)\b", lbl, re.I):
                return 3, True
            if re.search(r"\b(?:stage\s*(?:2|ii)|elimination|legends)\b", lbl, re.I):
                return 2, True
            if re.search(r"\b(?:stage\s*(?:1|i)|opening|challengers)\b", lbl, re.I):
                return 1, True
        return int(mj["stage_order"]), bool(mj["is_preliminary"])

    probe = _norm(stage_label) or _norm(full_name) or (slug or "").replace("-", " ")
    if _FINAL_LABEL_RE.search(probe):
        return 4, False
    if _PRELIM_LABEL_RE.search(probe):
        if re.search(r"\bstage\s*(?:3|iii)\b", probe, re.I):
            return 3, True
        if re.search(r"\bstage\s*(?:2|ii)\b", probe, re.I):
            return 2, True
        return 1, True
    return 4, False


def _format_merged_date_text(start_text: str, end_text: str) -> str:
    st = _norm(start_text)
    et = _norm(end_text)
    if not st or not et:
        return st or et
    if st == et:
        return et
    ms = _YEAR_TAIL_RE.search(st)
    me = _YEAR_TAIL_RE.search(et)
    if ms and me and ms.group(1) == me.group(1):
        st = st[: ms.start()].strip()
    return f"{st} - {et}"


def _parse_placements(
    t: HTMLParser,
    team_logo_map: dict[str, str],
    *,
    allow_bracket_fallback: bool = True,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """解析 .placements/.placement 区块，返回 (champion, top8_placements, placement_meta)。

    严格区分唯一冠军（如 ``1st``）与并列晋级名次（如 ``1-2nd``、``1-4th``）以及仅颁布
    下阶段晋级资格（``.spot-prizes``）的前置赛段，避免将 3-0 晋级队误判为总冠军。
    """
    all_rows: list[dict[str, Any]] = []
    seen_rows: set[tuple[str, str]] = set()
    all_spot_targets: list[dict[str, str]] = []
    seen_spot_ids: set[str] = set()
    placement_nodes = t.css(".placements .placement") or t.css(".placements-holder .placement")
    for pl in placement_nodes:
        team_a = pl.css_first(".team a[href*='/team/'], .team a")
        team_name = _txt(team_a) if team_a else _txt(pl.css_first(".team"))
        if not team_name:
            continue
        href = (team_a.attributes.get("href") or "") if team_a else ""
        m_id = _TEAM_ID_RE.search(href)
        team_id = m_id.group(1) if m_id else ""

        rank_text = ""
        for ch in pl.iter():
            if ch.tag == "div" and not ch.attributes.get("class"):
                cand = _txt(ch)
                if cand and _PLACE_NUM_RE.match(cand):
                    rank_text = cand
                    break
        if not rank_text:
            pos_node = pl.css_first(".position, .placement-rank, .rank")
            rank_text = _txt(pos_node)
        rank_num = _parse_rank_num(rank_text)
        is_tied_range = bool(_RANGE_PLACE_RE.match(rank_text or ""))
        is_sole_first = bool(_SOLE_FIRST_RE.match(rank_text or "")) and not is_tied_range

        cash_prize = ""
        spot_targets: list[dict[str, str]] = []
        for pr in pl.css(".prize"):
            pcls = (pr.attributes.get("class") or "").lower()
            if "spot-prizes" in pcls:
                for sa in pr.css("a[href*='/events/']"):
                    shref = (sa.attributes.get("href") or "").strip()
                    ms = _EVENT_ID_RE.search(shref)
                    if not ms:
                        continue
                    seid = ms.group(1)
                    sclean = shref.split("?", 1)[0].split("#", 1)[0].rstrip("/")
                    sslug = sclean.split("/")[-1] if sclean else ""
                    if sslug == seid:
                        sslug = ""
                    target = {
                        "event_id": seid,
                        "slug": sslug,
                        "url": f"{BASE}{shref}" if shref.startswith("/") else shref,
                        "label": _txt(sa),
                    }
                    spot_targets.append(target)
                    if seid not in seen_spot_ids:
                        seen_spot_ids.add(seid)
                        all_spot_targets.append(target)
                continue
            if "club-share" in pcls:
                continue
            ptxt = _txt(pr)
            if ptxt and not cash_prize:
                cash_prize = ptxt

        prize = cash_prize
        if not prize:
            for pr in pl.css(".prize"):
                ptxt = _txt(pr)
                if ptxt:
                    prize = ptxt
                    break

        dedup_key = (rank_text, names.team_key(team_name))
        if dedup_key in seen_rows:
            continue
        seen_rows.add(dedup_key)
        logo_url = _pick_node_logo(pl, team_name) or team_logo_map.get(names.team_key(team_name))
        all_rows.append(
            {
                "rank": rank_text or f"#{len(all_rows) + 1}",
                "rank_num": rank_num,
                "team_name": team_name,
                "team_id": team_id,
                "logo_url": logo_url,
                "prize": prize,
                "_is_tied_range": is_tied_range,
                "_is_sole_first": is_sole_first,
                "_cash_prize": cash_prize,
                "_spot_targets": spot_targets,
            }
        )

    all_rows.sort(key=lambda item: item["rank_num"])
    rank1_rows = [row for row in all_rows if row["rank_num"] == 1]
    has_tied_first = len(rank1_rows) > 1 or any(row["_is_tied_range"] for row in rank1_rows)
    top_has_spot_prize_only = bool(rank1_rows) and all(
        bool(row["_spot_targets"]) and not row["_cash_prize"] for row in rank1_rows
    )

    def _public_row(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "rank": row["rank"],
            "rank_num": row["rank_num"],
            "team_name": row["team_name"],
            "team_id": row["team_id"],
            "logo_url": row["logo_url"],
            "prize": row["prize"],
        }

    top8 = [_public_row(row) for row in all_rows if row["rank_num"] <= 8][:8]

    champion: Optional[dict[str, Any]] = None
    if (
        len(rank1_rows) == 1
        and rank1_rows[0]["_is_sole_first"]
        and not (rank1_rows[0]["_spot_targets"] and not rank1_rows[0]["_cash_prize"])
    ):
        champion = _public_row(rank1_rows[0])

    # 仅在 .placements 没有提供第 1 名条目（如刚完赛尚未填表）且允许回退时，才从单场 Grand Final 兜底
    if champion is None and allow_bracket_fallback and not rank1_rows:
        champion = _fallback_champion_from_brackets(t, team_logo_map)

    placement_meta = {
        "has_tied_first": has_tied_first,
        "top_has_spot_prize_only": top_has_spot_prize_only,
        "spot_prize_targets": all_spot_targets,
    }
    return champion, top8, placement_meta


def _fallback_champion_from_brackets(
    t: HTMLParser, team_logo_map: dict[str, str]
) -> Optional[dict[str, Any]]:
    try:
        brackets = parse_brackets(t, set())
    except Exception:  # noqa: BLE001
        return None
    for b in reversed(brackets):
        rounds = b.all_rounds()
        if not rounds:
            continue
        for rnd in reversed(rounds):
            rn = (rnd.name or "").lower()
            if (
                ("grand" in rn or "final" in rn or rnd is rounds[-1])
                and len(rnd.matchups) == 1
            ):
                mu = rnd.matchups[0]
                if mu.finished and mu.winner in ("team1", "team2"):
                    win_team = mu.team1 if mu.winner == "team1" else mu.team2
                    if win_team.name:
                        return {
                            "rank": "1st",
                            "rank_num": 1,
                            "team_name": win_team.name,
                            "team_id": "",
                            "logo_url": win_team.logo
                            or team_logo_map.get(names.team_key(win_team.name)),
                            "prize": "",
                        }
    return None


def _parse_team_boxes(
    t: HTMLParser,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], set[str], dict[str, str]]:
    """解析参赛战队区块 (.team-box)，返回:
    (teams, player_id->team_name, nick_lower->team_name, player_ids, team_key->logo_url)
    """
    teams: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    pid_to_team: dict[str, str] = {}
    nick_to_team: dict[str, str] = {}
    player_ids: set[str] = set()
    team_logo_map: dict[str, str] = {}

    for box in t.css(".team-box"):
        name_node = (
            box.css_first(".team-name .text")
            or box.css_first(".team-name a")
            or box.css_first(".team-name")
        )
        team_name = _txt(name_node)
        if not team_name:
            continue
        a_team = box.css_first(".team-name a[href*='/team/']")
        href = (a_team.attributes.get("href") or "") if a_team else ""
        m_id = _TEAM_ID_RE.search(href)
        team_id = m_id.group(1) if m_id else ""
        tkey = names.team_key(team_name)
        logo = _pick_node_logo(box, team_name)
        if logo and tkey not in team_logo_map:
            team_logo_map[tkey] = logo
        if tkey not in seen_keys:
            seen_keys.add(tkey)
            teams.append(
                {
                    "team_name": team_name,
                    "team_id": team_id,
                    "team_key": tkey,
                    "logo_url": logo,
                }
            )
        for pa in box.css(".lineup-box a[href*='/player/'], .player a[href*='/player/']"):
            phref = pa.attributes.get("href") or ""
            pnick = _txt(pa)
            mp = _PLAYER_ID_RE.search(phref)
            if mp:
                pid = mp.group(1)
                player_ids.add(pid)
                pid_to_team.setdefault(pid, team_name)
            if pnick:
                nick_to_team.setdefault(pnick.lower(), team_name)

    return teams, pid_to_team, nick_to_team, player_ids, team_logo_map


def _extract_nick(full_text: str, href: str = "") -> str:
    m = _QUOTED_NICK_RE.search(full_text or "")
    if m:
        return _norm(m.group(1))
    cleaned = _norm(full_text)
    if cleaned:
        return cleaned
    if href:
        seg = href.rstrip("/").split("/")[-1]
        if seg and not seg.isdigit():
            return seg
    return ""


def _parse_mvp(
    t: HTMLParser, pid_to_team: dict[str, str], nick_to_team: dict[str, str]
) -> Optional[dict[str, Any]]:
    box = t.css_first(".standard-box.mvp, .event-mvp, .mvp-box")
    if box is None:
        return None
    pa = box.css_first(".player-name a[href*='/player/'], a[href*='/player/']")
    if pa is None:
        return None
    href = (pa.attributes.get("href") or "").strip()
    m_pid = _PLAYER_ID_RE.search(href)
    player_id = m_pid.group(1) if m_pid else ""
    full_name = _txt(pa)
    nick = _extract_nick(full_name, href)
    if not nick:
        return None
    player_url = f"{BASE}{href}" if href.startswith("/") else href

    pic_img = box.css_first(".mvp-picture img, img.mvp-photo, img[src*='player'], img[src*='gallerypicture']")
    avatar_url = _img_url(pic_img)

    coin_img = box.css_first("img.mvp-coin")
    coin_src = ((coin_img.attributes.get("src") or "") if coin_img else "").lower()
    coin_type = "gold" if "gold" in coin_src else ("silver" if "silver" in coin_src else "")

    rating: Optional[float] = None
    rating_label = "Rating"
    graph = box.css_first(".chart .graph[data-chartjs-config], [data-chartjs-config]")
    if graph:
        raw_cfg = graph.attributes.get("data-chartjs-config") or ""
        try:
            chart_cfg = json.loads(raw_cfg)
            datasets = chart_cfg.get("data", {}).get("datasets", [])
            if datasets and isinstance(datasets, list):
                for item in datasets[0].get("data", []):
                    cat = str(item.get("category") or "")
                    if cat.lower().startswith("rating"):
                        rating_label = cat
                        val = item.get("value")
                        if val is None:
                            val = item.get("label")
                        if val is not None:
                            rating = float(val)
                        break
        except (ValueError, TypeError, KeyError):
            pass

    if rating is None:
        rnode = box.css_first(".mvp-rating, .rating-value, .rating")
        if rnode:
            mr = _RATING_NUM_RE.search(_txt(rnode))
            if mr:
                rating = float(mr.group(1))
    if rating is None:
        mr = re.search(r"Rating(?:\s*[23]\.0)?\s*[:：]?\s*([012]\.\d{2})", _txt(box), re.I)
        if mr:
            rating = float(mr.group(1))

    team_name = ""
    if player_id and player_id in pid_to_team:
        team_name = pid_to_team[player_id]
    elif nick.lower() in nick_to_team:
        team_name = nick_to_team[nick.lower()]
    else:
        tnode = box.css_first(".mvp-team, .team-name")
        team_name = _txt(tnode)

    return {
        "nick": nick,
        "full_name": full_name,
        "player_id": player_id,
        "player_url": player_url,
        "avatar_url": avatar_url,
        "team_name": team_name,
        "rating": rating,
        "rating_label": rating_label,
        "coin_type": coin_type,
    }


def _parse_float(text: str) -> Optional[float]:
    m = _RATING_NUM_RE.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_int(text: str) -> Optional[int]:
    m = re.search(r"\d+", text or "")
    return int(m.group(0)) if m else None


def _parse_explicit_tote(
    t: HTMLParser, pid_to_team: dict[str, str], nick_to_team: dict[str, str]
) -> list[dict[str, Any]]:
    """解析显式 Team of the Event / All-Stars 区块（若页面存在）。"""
    container: Optional[Node] = t.css_first(
        ".team-of-the-event, .allstar-team, .all-star-team, [data-team-of-the-event]"
    )
    if container is None:
        for box in t.css(".standard-box, .stats-section, section"):
            head = box.css_first(".standard-headline, .box-headline, h2, h3")
            ht = _txt(head).lower()
            if "team of the event" in ht or "all-star" in ht or "allstar" in ht:
                container = box
                break
    if container is None:
        return []

    players: list[dict[str, Any]] = []
    seen: set[str] = set()
    cards = container.css(".player-card, .allstar-player, .tote-player, .top-x-box, a[href*='/player/'], a[href*='/stats/players/']")
    for card in cards:
        pa = card if card.tag == "a" else card.css_first("a[href*='/player/'], a[href*='/stats/players/']")
        if pa is None:
            continue
        href = (pa.attributes.get("href") or "").strip()
        mp = _PLAYER_ID_RE.search(href)
        pid = mp.group(1) if mp else ""
        nick_node = card.css_first(".nick, .name, .player-nick, .evp-name-top") or pa
        nick = _extract_nick(_txt(nick_node), href)
        if not nick:
            continue
        dedup_key = pid or nick.lower()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        rating = _parse_float(_txt(card.css_first(".rating, .rating-value, .stat-value"))) or _parse_float(_txt(card))
        role = _txt(card.css_first(".role, .player-role, .position"))
        avatar_url = _img_url(card.css_first("img[src*='player'], img.img, img"))
        team_name = _txt(card.css_first(".team-name, .team"))
        if not team_name:
            team_name = pid_to_team.get(pid, "") or nick_to_team.get(nick.lower(), "")
        players.append(
            {
                "nick": nick,
                "player_id": pid,
                "player_url": f"{BASE}{href}" if href.startswith("/") else href,
                "avatar_url": avatar_url,
                "team_name": team_name,
                "rating": rating,
                "maps": _parse_int(_txt(card.css_first(".maps, .average"))),
                "role": role,
            }
        )
        if len(players) >= 5:
            break
    return players


def _parse_stats_top_players(
    stats_t: HTMLParser, pid_to_team: dict[str, str], nick_to_team: dict[str, str]
) -> list[dict[str, Any]]:
    """从 /stats?event={id} 的 Top players 区块提取 Rating Top 5 选手。"""
    players: list[dict[str, Any]] = []
    seen: set[str] = set()
    for box in stats_t.css(".top-x-box"):
        pa = box.css_first("a.name[href*='/stats/players/'], a[href*='/stats/players/'], a[href*='/player/']")
        if pa is None:
            continue
        href = (pa.attributes.get("href") or "").strip()
        mp = _PLAYER_ID_RE.search(href)
        pid = mp.group(1) if mp else ""
        nick = _txt(pa)
        if not nick:
            continue
        dedup_key = pid or nick.lower()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        rating_node = box.css_first(".rating .bold") or box.css_first(".rating")
        rating = _parse_float(_txt(rating_node))
        maps_node = box.css_first(".average .bold") or box.css_first(".average")
        maps = _parse_int(_txt(maps_node))
        avatar_url = _img_url(box.css_first(".playerPicture img, img.img"))
        team_name = pid_to_team.get(pid, "") or nick_to_team.get(nick.lower(), "")
        players.append(
            {
                "nick": nick,
                "player_id": pid,
                "player_url": f"{BASE}{href}" if href.startswith("/") else href,
                "avatar_url": avatar_url,
                "team_name": team_name,
                "rating": rating,
                "maps": maps,
                "role": "",
            }
        )
        if len(players) >= 5:
            break
    return players


def _parse_evp_players(
    t: HTMLParser, pid_to_team: dict[str, str], nick_to_team: dict[str, str]
) -> list[dict[str, Any]]:
    """从赛事页 .standard-box.evp 提取至多 5 名 EVP 选手作为最佳阵容兜底。"""
    evp_box = t.css_first(".standard-box.evp")
    if evp_box is None:
        return []
    players: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in evp_box.css(".evp-wrapper, a[href*='/player/']"):
        href = (a.attributes.get("href") or "").strip()
        mp = _PLAYER_ID_RE.search(href)
        pid = mp.group(1) if mp else ""
        nick = _txt(a.css_first(".evp-name-top")) or _extract_nick(_txt(a), href)
        if not nick:
            continue
        dedup_key = pid or nick.lower()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        rating = _parse_float(_txt(a.css_first(".evp-rating-number")))
        avatar_url = _img_url(a.css_first(".evp-image-container img, img"))
        team_name = pid_to_team.get(pid, "") or nick_to_team.get(nick.lower(), "")
        players.append(
            {
                "nick": nick,
                "player_id": pid,
                "player_url": f"{BASE}{href}" if href.startswith("/") else href,
                "avatar_url": avatar_url,
                "team_name": team_name,
                "rating": rating,
                "maps": None,
                "role": "EVP",
            }
        )
        if len(players) >= 5:
            break
    return players


def _analyze_stage_group(
    *,
    eid: str,
    slug: str,
    name: str,
    eurl: str,
    start_unix: int,
    end_unix: int,
    start_text: str,
    end_text: str,
    linked_events: list[dict[str, Any]],
    placement_meta: dict[str, Any],
    champion: Optional[dict[str, Any]],
) -> tuple[bool, str, dict[str, Any]]:
    """分析当前赛事页在多赛段分组（尤其是 CS Major 四赛段）中的角色。

    返回 ``(is_preliminary_stage, skip_reason, stage_group)``：
    - 若当前页属于前置赛段（如 Major Stage 1/2/3、Play-In、Closed Qualifier 等），
      ``is_preliminary_stage=True``，上层应跳过收官卡推送并将监测归并到 ``final_event_id``；
    - 若当前页是分组赛事的终局/主赛事页，``is_preliminary_stage=False``，同时提供
      完整赛程跨度（``merged_date_text``）与前序赛段列表（``sibling_stages``），
      供上层合并整届参赛队伍与起止日期。
    """
    cur_major = parse_major_stage_info(name, slug)
    cur_order, cur_prelim = _classify_stage_role("", name, slug)

    all_stages: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    if eid:
        seen_ids.add(eid)
    all_stages.append(
        {
            "event_id": eid,
            "slug": slug,
            "url": eurl,
            "stage_label": cur_major["stage_label"] if cur_major else "",
            "full_name": name,
            "start_unix": start_unix,
            "end_unix": end_unix,
            "start_text": start_text,
            "end_text": end_text,
            "stage_order": cur_order,
            "is_preliminary": cur_prelim,
        }
    )

    group_major = cur_major
    for le in linked_events:
        leid = str(le.get("event_id") or "").strip()
        if not leid or leid in seen_ids:
            continue
        seen_ids.add(leid)
        le_name = str(le.get("full_name") or le.get("stage_label") or "")
        le_slug = str(le.get("slug") or "")
        le_label = str(le.get("stage_label") or "")
        lm = parse_major_stage_info(le_name, le_slug)
        if group_major is None and lm is not None:
            group_major = lm
        order, prelim = _classify_stage_role(le_label, le_name, le_slug)
        all_stages.append(
            {
                "event_id": leid,
                "slug": le_slug,
                "url": str(le.get("url") or f"{BASE}/events/{leid}/{le_slug or 'x'}"),
                "stage_label": le_label,
                "full_name": le_name,
                "start_unix": int(le.get("start_unix") or 0),
                "end_unix": int(le.get("end_unix") or 0),
                "start_text": str(le.get("start_text") or ""),
                "end_text": str(le.get("end_text") or ""),
                "stage_order": order,
                "is_preliminary": prelim,
            }
        )

    # 若页面未展示 Grouped events 但名次表的 .spot-prize 直接指向同届 Major 下一赛段，也纳入分组
    for target in placement_meta.get("spot_prize_targets") or []:
        tid = str(target.get("event_id") or "").strip()
        if not tid or tid in seen_ids:
            continue
        tslug = str(target.get("slug") or "")
        tlabel = str(target.get("label") or "")
        tm = parse_major_stage_info("", tslug)
        same_major = (
            group_major is not None
            and tm is not None
            and tm["base_key"] == group_major["base_key"]
        )
        if not same_major:
            continue
        seen_ids.add(tid)
        order, prelim = _classify_stage_role(tlabel, tm["base_name"], tslug)
        all_stages.append(
            {
                "event_id": tid,
                "slug": tslug,
                "url": str(target.get("url") or f"{BASE}/events/{tid}/{tslug or 'x'}"),
                "stage_label": tlabel,
                "full_name": tm["base_name"],
                "start_unix": 0,
                "end_unix": 0,
                "start_text": "",
                "end_text": "",
                "stage_order": order,
                "is_preliminary": prelim,
            }
        )

    final_stage = max(
        all_stages,
        key=lambda st: (
            0 if st["is_preliminary"] else 1,
            st["end_unix"] or st["start_unix"],
            st["stage_order"],
        ),
    )

    is_preliminary_stage = False
    skip_reason = ""
    if len(all_stages) > 1 and final_stage["event_id"] and final_stage["event_id"] != eid:
        is_preliminary_stage = True
        skip_reason = "grouped_preliminary_stage"
    elif cur_major is not None and cur_major["is_preliminary"]:
        is_preliminary_stage = True
        skip_reason = "major_preliminary_stage"
    elif (
        _PRELIM_LABEL_RE.search(name or slug.replace("-", " "))
        and not _FINAL_LABEL_RE.search(name or "")
        and (
            placement_meta.get("has_tied_first")
            or placement_meta.get("top_has_spot_prize_only")
            or champion is None
        )
    ):
        is_preliminary_stage = True
        skip_reason = "qualifier_or_preliminary_stage"
    elif placement_meta.get("top_has_spot_prize_only") and champion is None:
        is_preliminary_stage = True
        skip_reason = "spot_prize_feeder_stage"

    starts = [st for st in all_stages if st["start_unix"] > 0]
    ends = [st for st in all_stages if (st["end_unix"] or st["start_unix"]) > 0]
    earliest = min(starts, key=lambda st: st["start_unix"]) if starts else None
    latest = max(ends, key=lambda st: st["end_unix"] or st["start_unix"]) if ends else None
    group_start_unix = earliest["start_unix"] if earliest else start_unix
    group_end_unix = (latest["end_unix"] or latest["start_unix"]) if latest else end_unix
    merged_date_text = ""
    if len(all_stages) > 1 and earliest and latest:
        st_txt = earliest["start_text"]
        et_txt = latest["end_text"] or latest["start_text"]
        if st_txt and et_txt:
            merged_date_text = _format_merged_date_text(st_txt, et_txt)

    base_name = (
        group_major["base_name"]
        if group_major is not None
        else (final_stage["full_name"] or name)
    )
    base_key = group_major["base_key"] if group_major is not None else ""
    sibling_stages = [
        {
            "event_id": st["event_id"],
            "slug": st["slug"],
            "url": st["url"],
            "stage_label": st["stage_label"],
            "full_name": st["full_name"],
            "start_unix": st["start_unix"],
            "end_unix": st["end_unix"],
        }
        for st in all_stages
        if st["event_id"] and st["event_id"] != eid
    ]

    stage_group = {
        "is_major": group_major is not None,
        "base_name": base_name,
        "base_key": base_key,
        "final_event_id": final_stage["event_id"] or eid,
        "final_event_slug": final_stage["slug"],
        "final_event_url": final_stage["url"],
        "final_end_unix": final_stage["end_unix"] or final_stage["start_unix"],
        "group_start_unix": group_start_unix,
        "group_end_unix": group_end_unix,
        "merged_date_text": merged_date_text,
        "sibling_stages": sibling_stages,
    }
    return is_preliminary_stage, skip_reason, stage_group


def merge_stage_participants(
    parsed: dict[str, Any], stage_htmls: Iterable[Html]
) -> dict[str, Any]:
    """将前序赛段页面中的参赛战队与选手并入终局赛事解析结果（原地去重追加并返回）。"""
    teams: list[dict[str, Any]] = list(parsed.get("teams") or [])
    seen_tkeys = {str(item.get("team_key") or "") for item in teams if item.get("team_key")}
    player_ids: set[str] = set(parsed.get("player_ids") or [])

    for html in stage_htmls:
        if not html:
            continue
        st_tree = tree(html)
        st_teams, _, _, st_pids, _ = _parse_team_boxes(st_tree)
        for item in st_teams:
            tkey = str(item.get("team_key") or "")
            if tkey and tkey not in seen_tkeys:
                seen_tkeys.add(tkey)
                teams.append(item)
        player_ids.update(st_pids)

    parsed["teams"] = teams
    parsed["player_ids"] = sorted(player_ids)
    return parsed


def parse_event_finale(
    event_html: Html,
    *,
    stats_html: Optional[Html] = None,
    event_id: str = "",
    event_url: str = "",
) -> dict[str, Any]:
    """解析 HLTV 赛事页（+ 可选 stats 页）为收官卡结构化 dict。

    任一区块缺失时绝不抛出异常，而是记录到 ``missing_sections`` 并设置
    ``degraded=True``，供上层决定宽限重试或降级渲染。
    """
    t = tree(event_html)
    meta = _event_meta(t)
    name = meta.get("name") or ""
    if not name:
        og_title = t.css_first("meta[property='og:title']")
        if og_title:
            name = _norm((og_title.attributes.get("content") or "").split("|")[0])
        if not name:
            name = _txt(t.css_first("h1"))
    eid, eurl = _extract_event_id_and_url(t, event_id=event_id, event_url=event_url)
    clean_url = eurl.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    slug = clean_url.split("/")[-1] if clean_url else ""
    if slug in (eid, "x"):
        slug = ""
    ended, status_text = _is_event_ended(t)
    event_logo = _extract_event_logo(t, name) or meta.get("logo")
    start_unix, end_unix, start_text, end_text = _parse_event_dates(t)
    linked_events = _parse_linked_events(t)

    teams, pid_to_team, nick_to_team, player_ids, team_logo_map = _parse_team_boxes(t)
    champion, placements, placement_meta = _parse_placements(t, team_logo_map)
    is_preliminary_stage, skip_reason, stage_group = _analyze_stage_group(
        eid=eid,
        slug=slug,
        name=name,
        eurl=eurl,
        start_unix=start_unix,
        end_unix=end_unix,
        start_text=start_text,
        end_text=end_text,
        linked_events=linked_events,
        placement_meta=placement_meta,
        champion=champion,
    )
    if is_preliminary_stage:
        # 前置赛段绝不产生赛事总冠军
        champion = None

    display_name = name
    display_date = meta.get("date_text") or ""
    if not is_preliminary_stage and stage_group.get("is_major"):
        if stage_group.get("base_name"):
            display_name = stage_group["base_name"]
        if stage_group.get("merged_date_text"):
            display_date = stage_group["merged_date_text"]

    # 把名次表里出现但 .team-box 未收录的队也并入参赛队列表
    seen_tkeys = {item["team_key"] for item in teams}
    for row in placements:
        tkey = names.team_key(row["team_name"])
        if tkey and tkey not in seen_tkeys:
            seen_tkeys.add(tkey)
            teams.append(
                {
                    "team_name": row["team_name"],
                    "team_id": row["team_id"],
                    "team_key": tkey,
                    "logo_url": row["logo_url"],
                }
            )

    mvp = _parse_mvp(t, pid_to_team, nick_to_team)
    if mvp and mvp["player_id"]:
        player_ids.add(mvp["player_id"])

    stats_t = tree(stats_html) if stats_html else None
    tote_source = ""
    tote = _parse_explicit_tote(t, pid_to_team, nick_to_team)
    if tote:
        tote_source = "team_of_the_event"
    elif stats_t is not None:
        tote = _parse_explicit_tote(stats_t, pid_to_team, nick_to_team)
        if tote:
            tote_source = "team_of_the_event"
        else:
            tote = _parse_stats_top_players(stats_t, pid_to_team, nick_to_team)
            if tote:
                tote_source = "stats_top_players"
    if not tote:
        tote = _parse_evp_players(t, pid_to_team, nick_to_team)
        if tote:
            tote_source = "evp"

    for p in tote:
        if p.get("player_id"):
            player_ids.add(p["player_id"])

    missing_sections: list[str] = []
    if champion is None:
        missing_sections.append("champion")
    if len(placements) < 2:
        missing_sections.append("placements")
    if mvp is None:
        missing_sections.append("mvp")
    if not tote:
        missing_sections.append("team_of_the_event")

    return {
        "event_id": eid,
        "event_url": eurl,
        "ended": ended,
        "is_preliminary_stage": is_preliminary_stage,
        "skip_reason": skip_reason,
        "linked_events": linked_events,
        "stage_group": stage_group,
        "event": {
            "id": eid,
            "name": display_name,
            "date_text": display_date,
            "prize": meta.get("prize") or "",
            "location": meta.get("location") or "",
            "logo_url": event_logo,
            "url": eurl,
            "status": status_text or meta.get("status") or "",
        },
        "champion": champion,
        "placements": placements,
        "mvp": mvp,
        "team_of_the_event": tote,
        "team_of_the_event_source": tote_source,
        "teams": teams,
        "player_ids": sorted(player_ids),
        "missing_sections": missing_sections,
        "degraded": bool(missing_sections),
    }


def needs_stats_fetch(parsed: dict[str, Any]) -> bool:
    """判断已完赛解析结果是否仍需补抓 /stats?event={id} 以获取最佳阵容。"""
    if not parsed.get("ended") or parsed.get("is_preliminary_stage"):
        return False
    src = parsed.get("team_of_the_event_source") or ""
    tote = parsed.get("team_of_the_event") or []
    return src not in ("team_of_the_event", "stats_top_players") or len(tote) < 5


# ————————————————————————— Major 瑞士轮赛段晋级赛况表 —————————————————————————
_SWISS_RECORD_RE = re.compile(r"^\s*(\d)\s*[:\-]\s*(\d)\s*$")
_ADV_RECORD_ORDER: tuple[tuple[str, str], ...] = (
    ("3-0", "全胜晋级"),
    ("3-1", "3胜1负晋级"),
    ("3-2", "压哨晋级"),
)
_ELIM_RECORD_ORDER: tuple[tuple[str, str], ...] = (
    ("2-3", "惜败出局"),
    ("1-3", "1胜3负出局"),
    ("0-3", "全败出局"),
)
_PLACEMENT_TO_SWISS_BUCKET: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"^\s*1\s*[-–—]\s*2(?:nd)?\s*$", re.I), "advanced", "3-0"),
    (re.compile(r"^\s*3\s*[-–—]\s*5(?:th)?\s*$", re.I), "advanced", "3-1"),
    (re.compile(r"^\s*6\s*[-–—]\s*8(?:th)?\s*$", re.I), "advanced", "3-2"),
    (re.compile(r"^\s*9\s*[-–—]\s*11(?:th)?\s*$", re.I), "eliminated", "2-3"),
    (re.compile(r"^\s*12\s*[-–—]\s*14(?:th)?\s*$", re.I), "eliminated", "1-3"),
    (re.compile(r"^\s*15\s*[-–—]\s*16(?:th)?\s*$", re.I), "eliminated", "0-3"),
)


def _normalize_swiss_record(text: str) -> str:
    m = _SWISS_RECORD_RE.match(text or "")
    return f"{m.group(1)}-{m.group(2)}" if m else ""


def _is_placeholder_team(name: str, logo_url: Optional[str]) -> bool:
    clean = _norm(name)
    if not clean or clean in ("?", "TBD", "TBA", "-"):
        return True
    lu = (logo_url or "").lower()
    return "teamplaceholder" in lu


def _swiss_team_info(
    node: Node, team_lookup: dict[str, dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """从 .swiss-visual-team 节点提取战队信息，占位符返回 None。"""
    best_logo: Optional[str] = None
    best_rank = 99
    team_name = ""
    raw_src = ""
    for img in node.css("img"):
        src = (
            img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or ""
        ).strip()
        title = _norm(img.attributes.get("title") or img.attributes.get("alt") or "")
        if not raw_src and src:
            raw_src = src
        if not team_name and title:
            team_name = title
        if not src or "teamlogo/" not in src:
            continue
        rank = _logo_variant_rank(img.attributes.get("class") or "")
        if rank < best_rank:
            best_logo = src
            best_rank = rank
            if title:
                team_name = title

    if _is_placeholder_team(team_name, best_logo or raw_src):
        return None
    tkey = names.team_key(team_name)
    known = team_lookup.get(tkey) or {}
    return {
        "team_name": str(known.get("team_name") or team_name),
        "team_id": str(known.get("team_id") or ""),
        "team_key": tkey,
        "logo_url": known.get("logo_url") or best_logo,
    }


def _swiss_matchup_finished(m_node: Node) -> bool:
    """判定 .swiss-visual-matchup 对阵节点是否已完赛。"""
    if m_node.css_first(".swiss-visual-match-winner, .swiss-visual-match-loser") is not None:
        return True
    raw = m_node.attributes.get("data-match-details-popup-json") or ""
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return False
    ref = data.get("ref")
    if isinstance(ref, dict) and ref.get("resultId"):
        return True
    result = data.get("result")
    ms = (result.get("matchScore") if isinstance(result, dict) else None) or data.get("score")
    if isinstance(ms, dict) and (
        ms.get("team1Score") is not None or ms.get("team2Score") is not None
    ):
        return True
    return False


def _extract_swiss_stage_buckets(
    t: HTMLParser, team_lookup: dict[str, dict[str, Any]]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]], int, int, bool]:
    """从 .swiss-visual-container 提取 3-0/3-1/3-2 晋级与 2-3/1-3/0-3 淘汰分桶。

    返回 ``(adv_map, elim_map, pending_slots, unfinished_matchups, round5_active)``。
    支持 HLTV Col 4 将 ``3:1`` + ``3:2`` 或 ``1:3`` + ``2:3`` 合并在同一 wrapper 内的结构。
    """
    cont = t.css_first(".swiss-visual-container")
    adv_map: dict[str, list[dict[str, Any]]] = {rec: [] for rec, _ in _ADV_RECORD_ORDER}
    elim_map: dict[str, list[dict[str, Any]]] = {rec: [] for rec, _ in _ELIM_RECORD_ORDER}
    if cont is None:
        return adv_map, elim_map, 0, 0, False

    seen_adv: set[str] = set()
    seen_elim: set[str] = set()
    pending_slots = 0
    unfinished_matchups = 0
    round5_active = False

    for col in cont.css(".swiss-visual-column"):
        for w in col.css(".swiss-visual-matchups-wrapper"):
            wc = (w.attributes.get("class") or "").lower()
            is_adv = "advanced" in wc
            is_elim = "eliminated" in wc

            if not (is_adv or is_elim):
                # 统计普通对阵池中未完赛场次及第 5 轮 2-2 生死战是否已激活
                w_titles = [
                    _normalize_swiss_record(_txt(ch))
                    for ch in w.iter()
                    if "swiss-visual-matchups-title" in (ch.attributes.get("class") or "").lower()
                ]
                is_2_2 = "2-2" in w_titles
                matchups = w.css(".swiss-visual-matchup")
                for mu in matchups:
                    if not _swiss_matchup_finished(mu):
                        unfinished_matchups += 1
                        if is_2_2:
                            round5_active = True
                continue

            # 收集顶层标题（跳过 Col 3 嵌套的重复 .swiss-visual-matchups-title）与队伍组
            direct_titles: list[str] = []
            team_wrappers: list[Node] = []
            for ch in w.iter():
                ch_cls = (ch.attributes.get("class") or "").lower()
                if "swiss-visual-matchups-title" in ch_cls:
                    rec = _normalize_swiss_record(_txt(ch))
                    if rec:
                        direct_titles.append(rec)
                elif "swiss-matchups-team-wrapper" in ch_cls:
                    team_wrappers.append(ch)

            if not direct_titles:
                for tn in w.css(".swiss-visual-matchups-title"):
                    parent_cls = (tn.parent.attributes.get("class") or "").lower() if tn.parent else ""
                    if "swiss-visual-matchups-title" in parent_cls:
                        continue
                    rec = _normalize_swiss_record(_txt(tn))
                    if rec:
                        direct_titles.append(rec)
            if not team_wrappers:
                team_wrappers = w.css(".swiss-matchups-team-wrapper")

            if not direct_titles or not team_wrappers:
                continue

            pairs: list[tuple[str, list[Node]]] = []
            if len(direct_titles) == len(team_wrappers):
                for rec, tw in zip(direct_titles, team_wrappers, strict=True):
                    pairs.append((rec, tw.css(".swiss-visual-team")))
            elif len(direct_titles) == 1:
                all_teams: list[Node] = []
                for tw in team_wrappers:
                    all_teams.extend(tw.css(".swiss-visual-team"))
                pairs.append((direct_titles[0], all_teams))
            else:
                for idx, tw in enumerate(team_wrappers):
                    rec = direct_titles[min(idx, len(direct_titles) - 1)]
                    pairs.append((rec, tw.css(".swiss-visual-team")))

            target_map = adv_map if is_adv else elim_map
            seen_set = seen_adv if is_adv else seen_elim
            for rec, team_nodes in pairs:
                if rec not in target_map:
                    continue
                for tn in team_nodes:
                    info = _swiss_team_info(tn, team_lookup)
                    if info is None:
                        pending_slots += 1
                        continue
                    dedup = info["team_key"] or info["team_name"].lower()
                    if dedup in seen_set:
                        continue
                    seen_set.add(dedup)
                    target_map[rec].append(info)

    return adv_map, elim_map, pending_slots, unfinished_matchups, round5_active


def _extract_placement_stage_buckets(
    t: HTMLParser, team_lookup: dict[str, dict[str, Any]]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """当页面缺失 .swiss-visual-container 时，从 .placements 按 1-2nd..15-16th 回退映射战绩档。"""
    adv_map: dict[str, list[dict[str, Any]]] = {rec: [] for rec, _ in _ADV_RECORD_ORDER}
    elim_map: dict[str, list[dict[str, Any]]] = {rec: [] for rec, _ in _ELIM_RECORD_ORDER}
    seen: set[str] = set()
    nodes = t.css(".placements .placement") or t.css(".placements-holder .placement")
    for pl in nodes:
        team_a = pl.css_first(".team a[href*='/team/'], .team a")
        team_name = _txt(team_a) if team_a else _txt(pl.css_first(".team"))
        if _is_placeholder_team(team_name, None):
            continue
        rank_text = ""
        for ch in pl.iter():
            if ch.tag == "div" and not ch.attributes.get("class"):
                cand = _txt(ch)
                if cand and _PLACE_NUM_RE.match(cand):
                    rank_text = cand
                    break
        if not rank_text:
            rank_text = _txt(pl.css_first(".position, .placement-rank, .rank"))
        if not rank_text:
            continue
        matched_kind = ""
        matched_rec = ""
        for pat, kind, rec in _PLACEMENT_TO_SWISS_BUCKET:
            if pat.match(rank_text):
                matched_kind, matched_rec = kind, rec
                break
        if not matched_rec:
            continue
        tkey = names.team_key(team_name)
        if not tkey or tkey in seen:
            continue
        seen.add(tkey)
        known = team_lookup.get(tkey) or {}
        href = (team_a.attributes.get("href") or "") if team_a else ""
        m_id = _TEAM_ID_RE.search(href)
        info = {
            "team_name": str(known.get("team_name") or team_name),
            "team_id": str(known.get("team_id") or (m_id.group(1) if m_id else "")),
            "team_key": tkey,
            "logo_url": known.get("logo_url") or _pick_node_logo(pl, team_name),
        }
        if matched_kind == "advanced":
            adv_map[matched_rec].append(info)
        else:
            elim_map[matched_rec].append(info)
    return adv_map, elim_map


def _resolve_major_stage_identity(
    *,
    cur_major: dict[str, Any],
    linked_events: list[dict[str, Any]],
    has_swiss: bool,
    spot_labels: list[str],
) -> Optional[tuple[str, str, str, bool]]:
    """判定 Major 瑞士轮赛段的 (stage_key, stage_label, next_stage_label, is_combined_with_playoffs)。

    纯 Playoffs（无瑞士轮）返回 None。
    """
    stage_order = int(cur_major.get("stage_order") or 4)
    is_prelim = bool(cur_major.get("is_preliminary"))
    raw_label = str(cur_major.get("stage_label") or "").strip()

    if not is_prelim:
        # 主赛事页（如 Stage 3 & Playoffs 合页 8302）仅在包含瑞士轮时才产出 Stage 3 赛况表；
        # 纯 Playoffs 淘汰赛页直接返回 None（由总冠军收官卡取代）
        if not has_swiss:
            return None
        linked_orders: set[int] = set()
        for le in linked_events:
            lo, lp = _classify_stage_role(
                str(le.get("stage_label") or ""),
                str(le.get("full_name") or ""),
                str(le.get("slug") or ""),
            )
            if lp:
                linked_orders.add(lo)
        if 2 in linked_orders or (1 in linked_orders and len(linked_orders) >= 2) or "stage 3" in raw_label.lower():
            return "stage3", "Stage 3", "晋级 Playoffs 淘汰赛", True
        if 1 in linked_orders:
            return "stage2", "Stage 2", "晋级 Playoffs 淘汰赛", True
        return "swiss", "小组赛瑞士轮", "晋级 Playoffs 淘汰赛", True

    # 独立前置赛段（Stage 1 / Stage 2 / Stage 3）
    next_lbl = ""
    for sl in spot_labels:
        sl_clean = _norm(sl)
        if sl_clean:
            if re.search(r"playoff|champions", sl_clean, re.I):
                next_lbl = "晋级 Playoffs 淘汰赛"
            elif sl_clean.lower().startswith("stage"):
                next_lbl = f"晋级 {sl_clean}"
            else:
                next_lbl = f"晋级 {sl_clean}"
            break

    if stage_order == 1:
        return "stage1", raw_label or "Stage 1", next_lbl or "晋级 Stage 2", False
    if stage_order == 2:
        return "stage2", raw_label or "Stage 2", next_lbl or "晋级 Stage 3", False
    if stage_order == 3:
        return "stage3", raw_label or "Stage 3", next_lbl or "晋级 Playoffs 淘汰赛", False
    return None


def parse_major_stage_recap(
    event_html: Html,
    *,
    event_id: str = "",
    event_url: str = "",
) -> Optional[dict[str, Any]]:
    """解析 CS Major 瑞士轮赛段（Stage 1/2/3）晋级赛况表。

    - 仅适用于 Major 的瑞士轮赛段（含独立 Stage 1/2/3 页与 Stage 3 & Playoffs 合页）；
    - 纯 Playoffs 淘汰赛与非 Major 赛事一律返回 None；
    - 严格校验 3-0 / 3-1 / 3-2 晋级与 2-3 / 1-3 / 0-3 出局全员落位、无 ``?`` 占位且
      瑞士轮对阵全部完赛后，才将 ``stage_completed`` 置为 True。
    """
    t = tree(event_html)
    meta = _event_meta(t)
    name = meta.get("name") or ""
    if not name:
        og_title = t.css_first("meta[property='og:title']")
        if og_title:
            name = _norm((og_title.attributes.get("content") or "").split("|")[0])
        if not name:
            name = _txt(t.css_first("h1"))
    eid, eurl = _extract_event_id_and_url(t, event_id=event_id, event_url=event_url)
    clean_url = eurl.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    slug = clean_url.split("/")[-1] if clean_url else ""
    if slug in (eid, "x"):
        slug = ""

    cur_major = parse_major_stage_info(name, slug)
    if cur_major is None:
        return None

    has_swiss = t.css_first(".swiss-visual-container") is not None
    linked_events = _parse_linked_events(t)
    teams, _, _, player_ids, team_logo_map = _parse_team_boxes(t)
    _, placements, placement_meta = _parse_placements(
        t, team_logo_map, allow_bracket_fallback=False
    )

    spot_labels = [
        str(item.get("label") or "")
        for item in (placement_meta.get("spot_prize_targets") or [])
        if item.get("label")
    ]
    identity = _resolve_major_stage_identity(
        cur_major=cur_major,
        linked_events=linked_events,
        has_swiss=has_swiss,
        spot_labels=spot_labels,
    )
    if identity is None:
        return None
    stage_key, stage_label, next_stage_label, is_combined = identity

    # 汇总高清浅底队标与 team_id，避免瑞士轮单一变体白队标在米色卡片上发灰难辨
    team_lookup: dict[str, dict[str, Any]] = {}
    for tm in teams:
        tkey = str(tm.get("team_key") or "")
        if tkey:
            team_lookup[tkey] = dict(tm)
    for row in placements:
        tkey = names.team_key(row.get("team_name") or "")
        if not tkey:
            continue
        prev = team_lookup.get(tkey)
        if prev is None:
            team_lookup[tkey] = {
                "team_name": row["team_name"],
                "team_id": row["team_id"],
                "team_key": tkey,
                "logo_url": row["logo_url"],
            }
        elif not prev.get("logo_url") and row.get("logo_url"):
            prev["logo_url"] = row["logo_url"]

    source = ""
    pending_slots = 0
    unfinished_matchups = 0
    round5_active = False
    adv_map: dict[str, list[dict[str, Any]]]
    elim_map: dict[str, list[dict[str, Any]]]

    if has_swiss:
        adv_map, elim_map, pending_slots, unfinished_matchups, round5_active = (
            _extract_swiss_stage_buckets(t, team_lookup)
        )
        source = "swiss"
    else:
        adv_map, elim_map = _extract_placement_stage_buckets(t, team_lookup)
        source = "placements"

    # 若瑞士轮容器内尚未解析出任何队伍且是独立前置赛段，尝试用 .placements 补充
    swiss_total = sum(len(v) for v in adv_map.values()) + sum(len(v) for v in elim_map.values())
    if source == "swiss" and swiss_total == 0 and not is_combined:
        p_adv, p_elim = _extract_placement_stage_buckets(t, team_lookup)
        if sum(len(v) for v in p_adv.values()) + sum(len(v) for v in p_elim.values()) > 0:
            adv_map, elim_map = p_adv, p_elim
            source = "placements"

    advanced_buckets = [
        {"record": rec, "label": lbl, "teams": list(adv_map.get(rec) or [])}
        for rec, lbl in _ADV_RECORD_ORDER
    ]
    eliminated_buckets = [
        {"record": rec, "label": lbl, "teams": list(elim_map.get(rec) or [])}
        for rec, lbl in _ELIM_RECORD_ORDER
    ]
    advanced_teams = [tm for b in advanced_buckets for tm in b["teams"]]
    eliminated_teams = [tm for b in eliminated_buckets for tm in b["teams"]]

    # 将赛段内所有已识别队伍并入 teams 供 home 群路由
    seen_tkeys = {str(item.get("team_key") or "") for item in teams if item.get("team_key")}
    for tm in advanced_teams + eliminated_teams:
        tkey = str(tm.get("team_key") or "")
        if tkey and tkey not in seen_tkeys:
            seen_tkeys.add(tkey)
            teams.append(dict(tm))

    ended, _ = _is_event_ended(t)
    # 标准 16 队 CS Major 瑞士轮：8 晋级（3-0:2, 3-1:3, 3-2:3）+ 8 出局（2-3:3, 1-3:3, 0-3:2）
    has_full_16 = (
        len(adv_map["3-0"]) == 2
        and len(adv_map["3-1"]) == 3
        and len(adv_map["3-2"]) == 3
        and len(elim_map["2-3"]) == 3
        and len(elim_map["1-3"]) == 3
        and len(elim_map["0-3"]) == 2
    )
    stage_completed = (
        has_full_16
        and pending_slots == 0
        and (unfinished_matchups == 0 or (ended and source == "placements"))
    )

    event_logo = _extract_event_logo(t, name) or meta.get("logo")
    return {
        "event_id": eid,
        "event_url": eurl,
        "ended": ended,
        "stage_completed": stage_completed,
        "is_combined_with_playoffs": is_combined,
        "stage_key": stage_key,
        "stage_label": stage_label,
        "next_stage_label": next_stage_label,
        "event": {
            "id": eid,
            "name": cur_major["base_name"] or name,
            "raw_name": name,
            "date_text": meta.get("date_text") or "",
            "location": meta.get("location") or "",
            "prize": meta.get("prize") or "",
            "logo_url": event_logo,
            "url": eurl,
        },
        "advanced_buckets": advanced_buckets,
        "eliminated_buckets": eliminated_buckets,
        "advanced_teams": advanced_teams,
        "eliminated_teams": eliminated_teams,
        "pending_slots": pending_slots,
        "unfinished_matchups": unfinished_matchups,
        "round5_active": round5_active,
        "teams": teams,
        "player_ids": sorted(player_ids),
        "source": source,
    }
