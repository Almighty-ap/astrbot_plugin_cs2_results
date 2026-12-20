"""HLTV 赛事收官（冠军 / Top 8 / MVP / 最佳阵容 / 多赛段归并）与 Major 瑞士轮赛段赛况解析器。

纯静态解析模块（零网络、零数据库依赖），直接返回 ``core.domain.models`` 中的
:class:`EventFinaleData`、:class:`EventStageGroup` 与 :class:`MajorStageRecapData`。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any, Literal

from core.domain.models import (
    EventFinaleData,
    EventStageGroup,
    FinalePlacement,
    FinalePlayerAward,
    LinkedEventStage,
    MajorStageRecapData,
    MajorStageTeamRow,
    TeamRef,
)
from core.parsers.events import (
    Html,
    HTMLParser,
    Node,
    assert_not_cloudflare,
    event_meta,
    fold_diacritics,
    format_date_span,
    is_cloudflare_page,
    logo_variant_rank,
    norm_ws,
    normalize_event_key,
    parse_brackets,
    parse_major_stage_info,
    pick_logo,
    safe_href,
    safe_ts_ms,
    team_key,
    to_tree,
    txt,
)
from core.security import HLTV_BASE

# ————————————————————————— 正则与常量 —————————————————————————

_ENDED_STATUS_WORDS = frozenset({"finished", "ended", "completed", "event ended"})
_PLACE_NUM_RE = re.compile(r"^#?(\d+)")
_RANGE_PLACE_RE = re.compile(r"^\s*#?(\d+)(?:st|nd|rd|th)?\s*[-–—/]\s*(\d+)", re.I)
_SOLE_FIRST_RE = re.compile(r"^\s*#?1(?:st)?\s*$", re.I)
_TEAM_ID_RE = re.compile(r"/team/(\d+)/")
_PLAYER_ID_RE = re.compile(r"/(?:stats/)?players?/(\d+)/")
_EVENT_ID_RE = re.compile(r"/events/(\d+)(?:/|$|\?|#)")
_QUOTED_NICK_RE = re.compile(r"'([^']+)'")
_RATING_NUM_RE = re.compile(r"\b([012]\.\d{2})\b")
_MVP_RATING_TEXT_RE = re.compile(
    r"(Rating(?:\s*[23]\.[01])?)\s*[:：]?\s*([012]\.\d{2})",
    re.I,
)
_NON_MONETARY_PRIZE_RE = re.compile(r"^(?:-|—|–|n/a|tbd|tba|none|\$0|0)$", re.I)

# 三级赛段角色判定优先级（严格修复 _PRELIM_LABEL_RE 与 _FINAL_LABEL_RE 冲突）：
# 1. _COMBINED_FINAL_LABEL_RE：显式终局合页/总决阶段（如 "Stage 3 & Playoffs"、"Champions Stage"）
# 2. _PRELIM_LABEL_RE：所有前置赛段/预选赛关键词（必须在 \bfinals?\b 之前匹配！
#    从而保证 "Regional Finals Closed Qualifier"、"World Final Play-In" 判定为前置赛段）
# 3. _FINAL_LABEL_RE：普通决赛/主赛段关键词
_COMBINED_FINAL_LABEL_RE = re.compile(
    r"(?:^|\b)(?:stage\s*[23]\s*(?:&|and|\+)\s*playoffs?|stage\s*(?:4|iv)|"
    r"champions(?:\s+stage)?)(?:\b|$)",
    re.I,
)
_QUALIFIER_OR_PLAYIN_RE = re.compile(
    r"(?:^|\b)(?:play[\s-]*in|closed\s+qualifier|open\s+qualifier|"
    r"qualifiers?|rmr|regional\s+major\s+ranking|last\s+chance)(?:\b|$)",
    re.I,
)
_PRELIM_LABEL_RE = re.compile(
    r"(?:^|\b)(?:play[\s-]*in|closed\s+qualifier|open\s+qualifier|"
    r"qualifiers?|rmr|regional\s+major\s+ranking|last\s+chance|"
    r"stage\s*(?:1|2|3|i|ii|iii)|opening(?:\s+stage)?|elimination(?:\s+stage)?|"
    r"contenders(?:\s+stage)?|challengers(?:\s+stage)?|legends(?:\s+stage)?|"
    r"group\s+stage)(?:\b|$)",
    re.I,
)
_FINAL_LABEL_RE = re.compile(
    r"(?:^|\b)(?:playoffs?(?:\s+stage)?|main(?:\s+stage|\s+event)?|finals?)(?:\b|$)",
    re.I,
)

# 侧赛 / 独立分部关键词（防止与主赛事在 .linked-events-container 中误归并）
_SIDE_SHOWMATCH_RE = re.compile(
    r"\b(?:showmatch|all[\s-]*star|exhibition|charity|1v1|2v2)\b",
    re.I,
)
_SIDE_DIVISION_RE = re.compile(
    r"\b(?:esl\s+impact|impact(?:\s+league)?|fe|female|women|academy|junior|youth|rising|talent)\b",
    re.I,
)

# 仅剥离同一届赛事内部的真实子赛段后缀（绝不剥离 "Spring Groups" / "Spring Final" / "Showdown" 等独立赛事名）
_REGION_OPT = (
    r"(?:(?:europe|eu|north\s+america|na|south\s+america|sa|americas|"
    r"asia|east\s+asia|oceania|china|cis|middle\s+east)\s+)?"
)
_SUBSTAGE_CORE = (
    rf"(?:stage\s*[23]\s*(?:&|and|\+)\s*playoffs?|"
    rf"stage\s*(?:1|2|3|4|i|ii|iii|iv)|"
    rf"{_REGION_OPT}(?:closed\s+qualifier|open\s+qualifier|qualifiers?|rmr|play[\s-]*in|last\s+chance)|"
    rf"opening(?:\s+stage)?|elimination(?:\s+stage)?|"
    rf"contenders(?:\s+stage)?|challengers(?:\s+stage)?|legends(?:\s+stage)?|"
    rf"champions(?:\s+stage)?|playoffs?(?:\s+stage)?|"
    rf"main(?:\s+stage|\s+event)?|group\s+stage|swiss(?:\s+stage)?|knockout(?:\s+stage)?)"
)
_SUBSTAGE_SUFFIX_RE = re.compile(
    rf"(?:[\s\-–—:,|]+(?:\(\s*{_SUBSTAGE_CORE}\s*\)|\[\s*{_SUBSTAGE_CORE}\s*\]|{_SUBSTAGE_CORE})"
    rf"|\s*\(\s*{_SUBSTAGE_CORE}\s*\)|\s*\[\s*{_SUBSTAGE_CORE}\s*\])$",
    re.I,
)
_PURE_SUBSTAGE_RE = re.compile(rf"^\s*{_SUBSTAGE_CORE}\s*$", re.I)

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
_PLACEMENT_TO_SWISS_BUCKET: tuple[tuple[re.Pattern[str], Literal["advanced", "eliminated"], str], ...] = (
    (re.compile(r"^\s*1\s*[-–—]\s*2(?:nd)?\s*$", re.I), "advanced", "3-0"),
    (re.compile(r"^\s*3\s*[-–—]\s*5(?:th)?\s*$", re.I), "advanced", "3-1"),
    (re.compile(r"^\s*6\s*[-–—]\s*8(?:th)?\s*$", re.I), "advanced", "3-2"),
    (re.compile(r"^\s*9\s*[-–—]\s*11(?:th)?\s*$", re.I), "eliminated", "2-3"),
    (re.compile(r"^\s*12\s*[-–—]\s*14(?:th)?\s*$", re.I), "eliminated", "1-3"),
    (re.compile(r"^\s*15\s*[-–—]\s*16(?:th)?\s*$", re.I), "eliminated", "0-3"),
)


# ————————————————————————— 通用 DOM 工具 —————————————————————————


def _is_flag_img(img: Node) -> bool:
    cls = (img.attributes.get("class") or "").lower().split()
    if "flag" in cls:
        return True
    src = (
        img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or ""
    ).lower()
    return "/flags/" in src


def _img_url(img: Node | None) -> str | None:
    if img is None or _is_flag_img(img):
        return None
    u = (img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or "").strip()
    return safe_href(u) or None


def _pick_node_logo(node: Node, title: str = "") -> str | None:
    """在局部容器内挑选最优浅底队标（跳过国旗图，优先 day-only 变体，兼容 title 匹配）。"""
    best_u: str | None = None
    best_rank = 99
    title_l = norm_ws(title).lower()
    for img in node.css("img"):
        if _is_flag_img(img):
            continue
        u = _img_url(img)
        if not u or ("teamlogo/" not in u and "eventlogo/" not in u):
            continue
        rank = logo_variant_rank(img.attributes.get("class") or "")
        it = norm_ws(img.attributes.get("title") or img.attributes.get("alt") or "").lower()
        if title_l and it and it != title_l:
            rank += 10
        if rank < best_rank:
            best_u = u
            best_rank = rank
    return best_u


def _extract_event_logo(t: HTMLParser, name: str) -> str | None:
    exact = pick_logo(t, "eventlogo", name, allow_fallback=False)
    if exact:
        return exact
    og = t.css_first("meta[property='og:image']")
    if og is not None:
        content = (og.attributes.get("content") or "").strip()
        if "eventlogo/" in content:
            return safe_href(content)
    return pick_logo(t, "eventlogo", name, allow_fallback=True)


def _extract_event_id_and_url(
    t: HTMLParser, event_id: str = "", event_url: str = ""
) -> tuple[str, str]:
    eid = str(event_id or "").strip()
    url = str(event_url or "").strip()
    canonical = ""
    can_node = t.css_first("link[rel='canonical']")
    if can_node is not None:
        canonical = (can_node.attributes.get("href") or "").strip()
    if not canonical:
        hub_top = t.css_first("a.event-hub-top[href*='/events/']")
        if hub_top is not None:
            canonical = safe_href(hub_top.attributes.get("href"))
    if not canonical:
        sb = t.css_first("a.sidebar-single-line-item[href*='/events/']")
        if sb is not None:
            href = (sb.attributes.get("href") or "").strip().split("#")[0]
            canonical = safe_href(href)

    if not url and canonical:
        url = canonical
    if not eid:
        for candidate in (url, canonical):
            m = _EVENT_ID_RE.search(candidate)
            if m:
                eid = m.group(1)
                break
    if not url and eid:
        url = f"{HLTV_BASE}/events/{eid}/x"
    elif url:
        url = safe_href(url)
    return eid, url


def _extract_event_name(t: HTMLParser, meta_name: str) -> str:
    if meta_name:
        return meta_name
    og_title = t.css_first("meta[property='og:title']")
    if og_title is not None:
        cand = norm_ws((og_title.attributes.get("content") or "").split("|")[0])
        if cand:
            return cand
    return txt(t.css_first("h1"))


def _is_event_ended(t: HTMLParser) -> tuple[bool, str]:
    ind = t.css_first(".event-hub-indicator")
    if ind is None:
        return False, ""
    cls = (ind.attributes.get("class") or "").lower()
    text = txt(ind)
    tl = text.lower()
    if "event-ended" in cls or tl in _ENDED_STATUS_WORDS:
        return True, text or "Finished"
    return False, text


def _parse_rank_num(rank_text: str) -> int:
    m = _PLACE_NUM_RE.match((rank_text or "").strip())
    return int(m.group(1)) if m else 999


def _parse_event_dates(t: HTMLParser) -> tuple[int, int, str, str]:
    """解析赛事头部起止时间戳及原始日期文案，返回 ``(start_unix, end_unix, start_text, end_text)``。"""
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
    start_unix = safe_ts_ms(spans[0].attributes.get("data-unix"))
    end_unix = safe_ts_ms(spans[-1].attributes.get("data-unix")) or start_unix
    return start_unix, end_unix, txt(spans[0]), txt(spans[-1])


# ————————————————————————— Grouped Events & 赛段角色识别 —————————————————————————


def _extract_linked_event_name(anchor: Node, stage_label: str) -> str:
    """提取关联赛事真实全名，显式忽略 ``.flag`` 国旗图片的 ``title``。"""
    fallback = ""
    for img in anchor.css("img[title]"):
        if _is_flag_img(img):
            continue
        title = norm_ws(img.attributes.get("title"))
        if not title:
            continue
        src = (
            img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or ""
        ).lower()
        cls = (img.attributes.get("class") or "").lower()
        if "eventlogo/" in src or "event-logo" in cls or "logo" in cls:
            return title
        if not fallback:
            fallback = title
    return fallback or stage_label


def _parse_linked_events(t: HTMLParser) -> list[LinkedEventStage]:
    """解析 HLTV 赛事页的 Grouped events（``.linked-events-container a.linked-event``）。"""
    nodes = t.css(".linked-events-container a.linked-event[href*='/events/']") or t.css(
        "a.linked-event[href*='/events/']"
    )
    out: list[LinkedEventStage] = []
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
        url = safe_href(href)
        stage_label = txt(a.css_first(".linked-event-title"))
        full_name = _extract_linked_event_name(a, stage_label)

        start_unix = 0
        end_unix = 0
        start_text = ""
        end_text = ""
        info = a.css_first(".linked-event-info")
        spans = info.css("span[data-unix]") if info is not None else a.css("span[data-unix]")
        if spans:
            start_unix = safe_ts_ms(spans[0].attributes.get("data-unix"))
            end_unix = safe_ts_ms(spans[-1].attributes.get("data-unix")) or start_unix
            start_text = txt(spans[0])
            end_text = txt(spans[-1])

        out.append(
            LinkedEventStage(
                event_id=eid,
                slug=slug,
                url=url,
                stage_label=stage_label,
                full_name=full_name,
                start_unix=start_unix,
                end_unix=end_unix,
                start_text=start_text,
                end_text=end_text,
            )
        )
    return out


def _classify_stage_role(stage_label: str, full_name: str, slug: str) -> tuple[int, bool]:
    """判定赛段顺序与是否前置赛段，返回 ``(stage_order, is_preliminary)``。

    优先级：显式终局合页/总决 > 前置赛段与预选赛关键词 > 普通决赛/主赛事关键词。
    """
    mj = parse_major_stage_info(full_name, slug)
    if mj is not None:
        lbl = norm_ws(stage_label)
        if lbl:
            if _COMBINED_FINAL_LABEL_RE.search(lbl):
                return 4, False
            if _PRELIM_LABEL_RE.search(lbl):
                if re.search(r"\bstage\s*(?:3|iii)\b", lbl, re.I):
                    return 3, True
                if re.search(r"\b(?:stage\s*(?:2|ii)|elimination|legends)\b", lbl, re.I):
                    return 2, True
                return 1, True
            if _FINAL_LABEL_RE.search(lbl):
                return 4, False
        return int(mj["stage_order"]), bool(mj["is_preliminary"])

    probe = norm_ws(stage_label) or norm_ws(full_name) or (slug or "").replace("-", " ")
    if _COMBINED_FINAL_LABEL_RE.search(probe):
        return 4, False
    if _PRELIM_LABEL_RE.search(probe):
        if re.search(r"\bstage\s*(?:3|iii)\b", probe, re.I):
            return 3, True
        if re.search(r"\b(?:stage\s*(?:2|ii)|elimination|legends)\b", probe, re.I):
            return 2, True
        return 1, True
    if _FINAL_LABEL_RE.search(probe):
        return 4, False
    return 4, False


def _division_flags(text: str) -> tuple[bool, bool]:
    folded = fold_diacritics(text or "")
    return bool(_SIDE_SHOWMATCH_RE.search(folded)), bool(_SIDE_DIVISION_RE.search(folded))


def _strip_substage_suffix(text: str) -> str:
    """剥离真实子赛段后缀（反复剥离以防出现 ``(Stage 1) - Qualifier`` 等嵌套写法）。"""
    cur = norm_ws(text)
    for _ in range(3):
        m = _SUBSTAGE_SUFFIX_RE.search(cur)
        if not m:
            break
        nxt = cur[: m.start()].strip(" -–—:,|")
        if not nxt:
            break
        cur = nxt
    return cur


def _tournament_base_key(name: str, slug: str = "") -> str:
    """提取非 Major 赛事的归一化基础系列键（仅剥离真子赛段后缀，保留 Spring Groups/Final 等独立名）。"""
    raw_name = norm_ws(name)
    slug_words = (slug or "").strip().replace("-", " ")
    for cand in (raw_name, slug_words):
        if not cand:
            continue
        if _PURE_SUBSTAGE_RE.match(cand):
            continue
        stripped = _strip_substage_suffix(cand)
        key = normalize_event_key(stripped)
        if key:
            return key
    return ""


def _is_pure_stage_reference(stage_label: str, full_name: str, slug: str) -> bool:
    """判断关联链接是否仅为省略了赛事主体名的纯赛段短标签（如 ``Stage 2`` / ``Play-In``）。"""
    name_clean = norm_ws(full_name)
    slug_words = norm_ws((slug or "").replace("-", " "))
    name_pure = (not name_clean) or bool(_PURE_SUBSTAGE_RE.match(name_clean))
    slug_pure = (not slug_words) or bool(_PURE_SUBSTAGE_RE.match(slug_words))
    label_pure = bool(stage_label and _PURE_SUBSTAGE_RE.match(norm_ws(stage_label)))
    return name_pure and slug_pure and (label_pure or bool(name_clean) or bool(slug_words))


def _is_same_tournament_stage(
    *,
    cur_name: str,
    cur_slug: str,
    cur_major: dict[str, Any] | None,
    linked: LinkedEventStage,
) -> bool:
    """严格校验 ``.linked-events-container`` 中的关联赛事是否属于同一届赛事的同源赛段。

    确保独立 Tier-1 赛事（如 ``Spring Groups`` vs ``Spring Final``）及同期侧赛
    （如 ``Showmatch``、``ESL Impact``、``Fe``、``Academy``）绝不会被错误归并或静默屏蔽。
    """
    le_name = linked.full_name or linked.stage_label
    le_probe = f"{linked.full_name} {linked.stage_label} {linked.slug.replace('-', ' ')}"
    cur_probe = f"{cur_name} {cur_slug.replace('-', ' ')}"

    cur_show, cur_div = _division_flags(cur_probe)
    le_show, le_div = _division_flags(le_probe)
    if cur_show != le_show or cur_div != le_div:
        return False

    le_major = parse_major_stage_info(le_name, linked.slug)
    if cur_major is not None:
        if le_major is not None:
            return str(le_major["base_key"]) == str(cur_major["base_key"])
        return _is_pure_stage_reference(linked.stage_label, linked.full_name, linked.slug)

    if le_major is not None:
        # 当前页非 Major 但关联页是 Major（如 Major RMR / 侧赛关联到 Major 主页）
        return False

    cur_base = _tournament_base_key(cur_name, cur_slug)
    if not cur_base:
        return False

    if _is_pure_stage_reference(linked.stage_label, linked.full_name, linked.slug):
        return True

    le_base = _tournament_base_key(linked.full_name, linked.slug)
    if not le_base:
        return False
    return cur_base == le_base


# ————————————————————————— 名次表、冠军与对阵树兜底 —————————————————————————


def _is_meaningful_prize(text: str) -> bool:
    clean = norm_ws(text)
    if not clean:
        return False
    return not bool(_NON_MONETARY_PRIZE_RE.match(clean))


def _is_group_or_third_place_bracket(bracket_name: str) -> bool:
    bn = norm_ws(bracket_name).lower()
    if re.match(r"^group\b", bn) or "小组" in bn:
        return True
    return any(
        tok in bn
        for tok in ("3rd place", "third place", "consolidation", "季军", "decider")
    )


def _is_grand_final_round(bracket_kind: str, round_obj: Any, *, is_last_upper: bool) -> bool:
    """严格判定轮次是否为最终总决赛（绝不将败者组决赛 / 胜者组决赛 / 季军赛误判为冠军战）。"""
    stage = (round_obj.stage or "").lower()
    rn = (round_obj.name or "").lower()

    disallowed_stage = ("lower", "upper", "consolidation", "semi", "quarter", "third", "3rd")
    disallowed_name = (
        "lower",
        "upper",
        "consolidation",
        "semi",
        "quarter",
        "3rd",
        "third",
        "败者",
        "胜者",
        "季军",
        "半决赛",
        "八强",
    )
    if any(tok in stage for tok in disallowed_stage):
        return False
    if any(tok in rn for tok in disallowed_name):
        return False

    if bracket_kind == "double":
        return stage == "grandfinal" or "grand" in rn or "总决赛" in rn

    # 单败淘汰赛：必须是最后一轮且阶段/名称明确为决赛或总决赛
    if not is_last_upper:
        return False
    return (
        stage in ("grandfinal", "final")
        or "grand" in rn
        or "final" in rn
        or "总决赛" in rn
        or "决赛" in rn
    )


def _fallback_champion_from_brackets(
    t: HTMLParser,
    team_logo_map: dict[str, str],
    *,
    live_ids: set[str] | None = None,
) -> FinalePlacement | None:
    try:
        brackets = parse_brackets(t, live_ids or set())
    except Exception:  # noqa: BLE001
        return None

    for b in reversed(brackets):
        if _is_group_or_third_place_bracket(b.name):
            continue
        candidate_rounds = (
            [(rnd, False) for rnd in reversed(b.finals)]
            if b.kind == "double"
            else ([(b.upper[-1], True)] if b.upper else [])
        )
        for rnd, is_last_upper in candidate_rounds:
            if not _is_grand_final_round(b.kind, rnd, is_last_upper=is_last_upper):
                continue
            if len(rnd.matchups) != 1:
                continue
            mu = rnd.matchups[0]
            if mu.live or not mu.finished or mu.winner not in ("team1", "team2"):
                continue
            # 二次校验系列赛胜场门槛，杜绝 live_ids 缺失时把 BO3 1-0 / BO5 2-1 误判为夺冠
            if mu.best_of >= 3 and mu.score1 is not None and mu.score2 is not None:
                need = mu.best_of // 2 + 1
                if max(mu.score1, mu.score2) < need:
                    continue
            win_team = mu.team1 if mu.winner == "team1" else mu.team2
            if win_team.name:
                return FinalePlacement(
                    rank="1st",
                    rank_num=1,
                    team_name=win_team.name,
                    team_id=win_team.team_id,
                    logo_url=win_team.logo_url or team_logo_map.get(team_key(win_team.name)),
                    prize="",
                )
    return None


def _parse_placements(
    t: HTMLParser,
    team_logo_map: dict[str, str],
    *,
    allow_bracket_fallback: bool = True,
    live_ids: set[str] | None = None,
) -> tuple[FinalePlacement | None, list[FinalePlacement], dict[str, Any]]:
    """解析 ``.placements .placement`` 区块，返回 ``(champion, top8, placement_meta)``。

    - 严格区分唯一冠军（``1st``）与并列晋级名次（``1-2nd``、``1-4th``）；
    - 正确识别 ``.prize.club-share`` 俱乐部奖金分成，避免把带俱乐部奖金 + 晋级名额的正式大赛
      误判为 ``spot_prize_feeder_stage``。
    """
    all_rows: list[dict[str, Any]] = []
    seen_rows: set[tuple[str, str]] = set()
    all_spot_targets: list[dict[str, str]] = []
    seen_spot_ids: set[str] = set()

    placement_nodes = t.css(".placements .placement") or t.css(".placements-holder .placement")
    for pl in placement_nodes:
        team_a = pl.css_first(".team a[href*='/team/'], .team a")
        team_name = txt(team_a) if team_a is not None else txt(pl.css_first(".team"))
        if not team_name:
            continue
        href = (team_a.attributes.get("href") or "") if team_a is not None else ""
        m_id = _TEAM_ID_RE.search(href)
        team_id = m_id.group(1) if m_id else ""

        rank_text = ""
        for ch in pl.iter():
            if ch.tag == "div" and not ch.attributes.get("class"):
                cand = txt(ch)
                if cand and _PLACE_NUM_RE.match(cand):
                    rank_text = cand
                    break
        if not rank_text:
            rank_text = txt(pl.css_first(".position, .placement-rank, .rank"))
        rank_num = _parse_rank_num(rank_text)
        is_tied_range = bool(_RANGE_PLACE_RE.match(rank_text or ""))
        is_sole_first = bool(_SOLE_FIRST_RE.match(rank_text or "")) and not is_tied_range

        player_cash_prize = ""
        club_share_prize = ""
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
                        "url": safe_href(shref),
                        "label": txt(sa),
                    }
                    spot_targets.append(target)
                    if seid not in seen_spot_ids:
                        seen_spot_ids.add(seid)
                        all_spot_targets.append(target)
                continue
            ptxt = txt(pr)
            if "club-share" in pcls:
                if _is_meaningful_prize(ptxt) and not club_share_prize:
                    club_share_prize = ptxt
                continue
            if _is_meaningful_prize(ptxt) and not player_cash_prize:
                player_cash_prize = ptxt

        has_monetary_prize = bool(player_cash_prize or club_share_prize)
        prize = player_cash_prize or club_share_prize
        if not prize:
            for pr in pl.css(".prize"):
                ptxt = txt(pr)
                if ptxt:
                    prize = ptxt
                    break

        tkey = team_key(team_name)
        dedup_key = (rank_text, tkey)
        if dedup_key in seen_rows:
            continue
        seen_rows.add(dedup_key)
        logo_url = _pick_node_logo(pl, team_name) or team_logo_map.get(tkey)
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
                "_has_monetary_prize": has_monetary_prize,
                "_spot_targets": spot_targets,
            }
        )

    all_rows.sort(key=lambda item: item["rank_num"])
    rank1_rows = [row for row in all_rows if row["rank_num"] == 1]
    has_tied_first = len(rank1_rows) > 1 or any(row["_is_tied_range"] for row in rank1_rows)
    top_has_spot_prize_only = bool(rank1_rows) and all(
        bool(row["_spot_targets"]) and not row["_has_monetary_prize"] for row in rank1_rows
    )

    def _to_placement(row: dict[str, Any]) -> FinalePlacement:
        return FinalePlacement(
            rank=row["rank"],
            rank_num=row["rank_num"],
            team_name=row["team_name"],
            team_id=row["team_id"],
            logo_url=row["logo_url"],
            prize=row["prize"],
        )

    top8 = [_to_placement(row) for row in all_rows if row["rank_num"] <= 8][:8]

    champion: FinalePlacement | None = None
    if (
        len(rank1_rows) == 1
        and rank1_rows[0]["_is_sole_first"]
        and not (rank1_rows[0]["_spot_targets"] and not rank1_rows[0]["_has_monetary_prize"])
    ):
        champion = _to_placement(rank1_rows[0])

    if champion is None and allow_bracket_fallback and not rank1_rows:
        champion = _fallback_champion_from_brackets(t, team_logo_map, live_ids=live_ids)

    placement_meta = {
        "has_tied_first": has_tied_first,
        "top_has_spot_prize_only": top_has_spot_prize_only,
        "spot_prize_targets": all_spot_targets,
    }
    return champion, top8, placement_meta


# ————————————————————————— 参赛队伍、MVP、最佳阵容 / EVP —————————————————————————


def _parse_team_boxes(
    t: HTMLParser,
) -> tuple[list[TeamRef], dict[str, str], dict[str, str], set[str], dict[str, str]]:
    """解析参赛战队区块（``.team-box``），返回战队列表与选手反查表。"""
    teams: list[TeamRef] = []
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
        tname = txt(name_node)
        if not tname:
            continue
        a_team = box.css_first(".team-name a[href*='/team/']")
        href = (a_team.attributes.get("href") or "") if a_team is not None else ""
        m_id = _TEAM_ID_RE.search(href)
        tid = m_id.group(1) if m_id else ""
        tkey = team_key(tname)
        logo = _pick_node_logo(box, tname)
        if logo and tkey not in team_logo_map:
            team_logo_map[tkey] = logo
        if tkey not in seen_keys:
            seen_keys.add(tkey)
            teams.append(
                TeamRef(
                    name=tname,
                    team_id=tid,
                    logo_url=logo,
                    team_key=tkey,
                )
            )
        for pa in box.css(".lineup-box a[href*='/player/'], .player a[href*='/player/']"):
            phref = pa.attributes.get("href") or ""
            pnick = txt(pa)
            mp = _PLAYER_ID_RE.search(phref)
            if mp:
                pid = mp.group(1)
                player_ids.add(pid)
                pid_to_team.setdefault(pid, tname)
            if pnick:
                nick_to_team.setdefault(pnick.casefold(), tname)

    return teams, pid_to_team, nick_to_team, player_ids, team_logo_map


def _extract_nick(full_text: str, href: str = "") -> str:
    m = _QUOTED_NICK_RE.search(full_text or "")
    if m:
        return norm_ws(m.group(1))
    cleaned = norm_ws(full_text)
    if cleaned:
        return cleaned
    if href:
        seg = href.split("?", 1)[0].split("#", 1)[0].rstrip("/").split("/")[-1]
        if seg and not seg.isdigit():
            return seg
    return ""


def _parse_float(text: str) -> float | None:
    m = _RATING_NUM_RE.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_int(text: str) -> int | None:
    m = re.search(r"\d[\d,]*", text or "")
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _parse_mvp(
    t: HTMLParser,
    pid_to_team: dict[str, str],
    nick_to_team: dict[str, str],
) -> FinalePlayerAward | None:
    box = t.css_first(".standard-box.mvp, .event-mvp, .mvp-box")
    if box is None:
        return None
    pa = box.css_first(".player-name a[href*='/player/'], a[href*='/player/']")
    if pa is None:
        return None
    href = (pa.attributes.get("href") or "").strip()
    m_pid = _PLAYER_ID_RE.search(href)
    player_id = m_pid.group(1) if m_pid else ""
    full_name = txt(pa)
    nick = _extract_nick(full_name, href)
    if not nick:
        return None
    player_url = safe_href(href)

    avatar_url: str | None = None
    for sel in (
        ".mvp-picture img",
        "img.mvp-photo",
        "img[src*='player']",
        "img[src*='gallerypicture']",
    ):
        cand = box.css_first(sel)
        avatar_url = _img_url(cand)
        if avatar_url:
            break

    coin_img = box.css_first("img.mvp-coin")
    coin_src = ((coin_img.attributes.get("src") or "") if coin_img is not None else "").lower()
    coin_type = "gold" if "gold" in coin_src else ("silver" if "silver" in coin_src else "")

    rating: float | None = None
    rating_label = "Rating"
    graph = box.css_first(".chart .graph[data-chartjs-config], [data-chartjs-config]")
    if graph is not None:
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
        if rnode is not None:
            mr = _RATING_NUM_RE.search(txt(rnode))
            if mr:
                rating = float(mr.group(1))
    if rating is None:
        mr = _MVP_RATING_TEXT_RE.search(txt(box))
        if mr:
            rating_label = norm_ws(mr.group(1))
            rating = float(mr.group(2))

    team_name = ""
    if player_id and player_id in pid_to_team:
        team_name = pid_to_team[player_id]
    elif nick.casefold() in nick_to_team:
        team_name = nick_to_team[nick.casefold()]
    else:
        team_name = txt(box.css_first(".mvp-team, .team-name"))

    return FinalePlayerAward(
        nick=nick,
        player_id=player_id,
        full_name=full_name,
        player_url=player_url,
        avatar_url=avatar_url,
        team_name=team_name,
        rating=rating,
        rating_label=rating_label,
        role="MVP",
        coin_type=coin_type,
    )


def _pick_player_avatar(card: Node) -> str | None:
    for sel in (
        ".evp-image-container img",
        ".playerPicture img",
        "img[src*='player']",
        "img.img",
        "img",
    ):
        for img in card.css(sel):
            url = _img_url(img)
            if url:
                return url
    return None


def _parse_explicit_tote(
    t: HTMLParser,
    pid_to_team: dict[str, str],
    nick_to_team: dict[str, str],
) -> list[FinalePlayerAward]:
    """解析显式 Team of the Event / All-Stars 区块（若页面存在）。"""
    container: Node | None = t.css_first(
        ".team-of-the-event, .allstar-team, .all-star-team, [data-team-of-the-event]"
    )
    if container is None:
        for box in t.css(".standard-box, .stats-section, section"):
            head = box.css_first(".standard-headline, .box-headline, h2, h3")
            ht = txt(head).lower()
            if "team of the event" in ht or "all-star" in ht or "allstar" in ht:
                container = box
                break
    if container is None:
        return []

    cards = container.css(".player-card, .allstar-player, .tote-player, .top-x-box")
    if not cards:
        cards = container.css("a[href*='/player/'], a[href*='/stats/players/']")

    players: list[FinalePlayerAward] = []
    seen_pids: set[str] = set()
    seen_nicks: set[str] = set()
    for card in cards:
        pa = (
            card
            if card.tag == "a"
            else card.css_first("a[href*='/player/'], a[href*='/stats/players/']")
        )
        if pa is None:
            continue
        href = (pa.attributes.get("href") or "").strip()
        mp = _PLAYER_ID_RE.search(href)
        pid = mp.group(1) if mp else ""
        nick_node = card.css_first(".nick, .name, .player-nick, .evp-name-top") or pa
        nick = _extract_nick(txt(nick_node), href)
        if not nick:
            continue
        nick_key = nick.casefold()
        if (pid and pid in seen_pids) or nick_key in seen_nicks:
            continue
        if pid:
            seen_pids.add(pid)
        seen_nicks.add(nick_key)

        rating = _parse_float(txt(card.css_first(".rating, .rating-value, .stat-value"))) or _parse_float(
            txt(card)
        )
        role = txt(card.css_first(".role, .player-role, .position"))
        avatar_url = _pick_player_avatar(card)
        team_name = txt(card.css_first(".team-name, .team"))
        if not team_name:
            team_name = pid_to_team.get(pid, "") or nick_to_team.get(nick_key, "")

        players.append(
            FinalePlayerAward(
                nick=nick,
                player_id=pid,
                player_url=safe_href(href),
                avatar_url=avatar_url,
                team_name=team_name,
                rating=rating,
                maps=_parse_int(txt(card.css_first(".maps, .average"))),
                role=role,
            )
        )
        if len(players) >= 5:
            break
    return players


def _parse_stats_top_players(
    stats_t: HTMLParser,
    pid_to_team: dict[str, str],
    nick_to_team: dict[str, str],
) -> list[FinalePlayerAward]:
    """从 ``/stats?event={id}`` 的 Top players 区块提取 Rating Top 5 选手。"""
    players: list[FinalePlayerAward] = []
    seen_pids: set[str] = set()
    seen_nicks: set[str] = set()

    for box in stats_t.css(".top-x-box"):
        pa = box.css_first(
            "a.name[href*='/stats/players/'], a[href*='/stats/players/'], a[href*='/player/']"
        )
        if pa is None:
            continue
        href = (pa.attributes.get("href") or "").strip()
        mp = _PLAYER_ID_RE.search(href)
        pid = mp.group(1) if mp else ""
        nick = txt(pa)
        if not nick:
            continue
        nick_key = nick.casefold()
        if (pid and pid in seen_pids) or nick_key in seen_nicks:
            continue
        if pid:
            seen_pids.add(pid)
        seen_nicks.add(nick_key)

        rating_node = box.css_first(".rating .bold") or box.css_first(".rating")
        rating = _parse_float(txt(rating_node))
        maps_node = box.css_first(".average .bold") or box.css_first(".average")
        maps = _parse_int(txt(maps_node))
        avatar_url = _pick_player_avatar(box)
        team_name = pid_to_team.get(pid, "") or nick_to_team.get(nick_key, "")

        players.append(
            FinalePlayerAward(
                nick=nick,
                player_id=pid,
                player_url=safe_href(href),
                avatar_url=avatar_url,
                team_name=team_name,
                rating=rating,
                maps=maps,
                role="",
            )
        )
        if len(players) >= 5:
            break
    return players


def _parse_evp_players(
    t: HTMLParser,
    pid_to_team: dict[str, str],
    nick_to_team: dict[str, str],
) -> list[FinalePlayerAward]:
    """从赛事页 ``.standard-box.evp`` 提取至多 5 名 EVP 选手作为最佳阵容兜底。

    仅按外层 ``.evp-wrapper`` 容器遍历（不存在 wrapper 时才回退 ``a[href*='/player/']``），
    从容器内提取真实选手链接 ``player_id`` / ``player_url``，并按 ``player_id`` 与规范化昵称双重去重，
    彻底修复原 ``.evp-wrapper, a[href*='/player/']`` 导致的重复条目与 ID 丢失问题。
    """
    evp_box = t.css_first(".standard-box.evp")
    if evp_box is None:
        return []

    wrappers = evp_box.css(".evp-wrapper")
    items = wrappers if wrappers else evp_box.css("a[href*='/player/']")

    players: list[FinalePlayerAward] = []
    seen_pids: set[str] = set()
    seen_nicks: set[str] = set()
    for item in items:
        pa = item if item.tag == "a" else item.css_first("a[href*='/player/']")
        href = (pa.attributes.get("href") or "").strip() if pa is not None else ""
        mp = _PLAYER_ID_RE.search(href)
        pid = mp.group(1) if mp else ""

        nick = txt(item.css_first(".evp-name-top")) or _extract_nick(
            txt(pa if pa is not None else item), href
        )
        if not nick:
            continue
        nick_key = nick.casefold()
        if (pid and pid in seen_pids) or nick_key in seen_nicks:
            continue
        if pid:
            seen_pids.add(pid)
        seen_nicks.add(nick_key)

        rating = _parse_float(txt(item.css_first(".evp-rating-number, .rating")))
        avatar_url = _pick_player_avatar(item)
        team_name = pid_to_team.get(pid, "") or nick_to_team.get(nick_key, "")

        players.append(
            FinalePlayerAward(
                nick=nick,
                player_id=pid,
                player_url=safe_href(href),
                avatar_url=avatar_url,
                team_name=team_name,
                rating=rating,
                maps=None,
                role="EVP",
            )
        )
        if len(players) >= 5:
            break
    return players


# ————————————————————————— 多赛段归并分析 —————————————————————————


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
    linked_events: list[LinkedEventStage],
    placement_meta: dict[str, Any],
    champion: FinalePlacement | None,
) -> tuple[bool, str, EventStageGroup]:
    """分析当前赛事页在多赛段分组（Major 四赛段 / IEM Play-In 等）中的角色。"""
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
            "stage_label": str(cur_major["stage_label"]) if cur_major else "",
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
        leid = le.event_id.strip()
        if not leid or leid in seen_ids:
            continue
        if not _is_same_tournament_stage(
            cur_name=name,
            cur_slug=slug,
            cur_major=cur_major,
            linked=le,
        ):
            continue
        seen_ids.add(leid)
        le_name = le.full_name or le.stage_label
        lm = parse_major_stage_info(le_name, le.slug)
        if group_major is None and lm is not None:
            group_major = lm
        order, prelim = _classify_stage_role(le.stage_label, le_name, le.slug)
        all_stages.append(
            {
                "event_id": leid,
                "slug": le.slug,
                "url": le.url or f"{HLTV_BASE}/events/{leid}/{le.slug or 'x'}",
                "stage_label": le.stage_label,
                "full_name": le_name,
                "start_unix": le.start_unix,
                "end_unix": le.end_unix,
                "start_text": le.start_text,
                "end_text": le.end_text,
                "stage_order": order,
                "is_preliminary": prelim,
            }
        )

    # 若页面未展示 Grouped events 但名次表的 .spot-prizes 直接指向同届 Major 下一赛段，也纳入分组
    # 依赖统一归一化 base_key，修复 "blast.tv austin major 2025" vs "blasttv austin major 2025" 失配
    for target in placement_meta.get("spot_prize_targets") or []:
        tid = str(target.get("event_id") or "").strip()
        if not tid or tid in seen_ids:
            continue
        tslug = str(target.get("slug") or "")
        tlabel = str(target.get("label") or "")
        tm = parse_major_stage_info("", tslug) or parse_major_stage_info(tlabel, tslug)
        same_major = (
            group_major is not None
            and tm is not None
            and str(tm["base_key"]) == str(group_major["base_key"])
        )
        if not same_major:
            continue
        seen_ids.add(tid)
        order, prelim = _classify_stage_role(tlabel, str(tm["base_name"]), tslug)
        all_stages.append(
            {
                "event_id": tid,
                "slug": tslug,
                "url": str(target.get("url") or f"{HLTV_BASE}/events/{tid}/{tslug or 'x'}"),
                "stage_label": tlabel,
                "full_name": str(tm["base_name"]),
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

    name_probe = norm_ws(name) or slug.replace("-", " ")
    is_preliminary_stage = False
    skip_reason = ""

    if len(all_stages) > 1 and final_stage["event_id"] and final_stage["event_id"] != eid:
        is_preliminary_stage = True
        skip_reason = "grouped_preliminary_stage"
    elif cur_major is not None and bool(cur_major["is_preliminary"]):
        is_preliminary_stage = True
        skip_reason = "major_preliminary_stage"
    elif not _COMBINED_FINAL_LABEL_RE.search(name_probe) and _QUALIFIER_OR_PLAYIN_RE.search(
        name_probe
    ):
        # 显式 Play-In / Closed Qualifier / Open Qualifier / Qualifier / RMR 永远属于前置赛段，
        # 即使名称里同时包含 "Finals"（如 "Regional Finals Closed Qualifier"、"World Final Play-In"）
        is_preliminary_stage = True
        skip_reason = "qualifier_or_preliminary_stage"
    elif (
        not _COMBINED_FINAL_LABEL_RE.search(name_probe)
        and _PRELIM_LABEL_RE.search(name_probe)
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
            merged_date_text = format_date_span(st_txt, et_txt)

    base_name = (
        str(group_major["base_name"])
        if group_major is not None
        else (str(final_stage["full_name"]) or name)
    )
    base_key = str(group_major["base_key"]) if group_major is not None else ""
    sibling_stages = [
        LinkedEventStage(
            event_id=str(st["event_id"]),
            slug=str(st["slug"]),
            url=str(st["url"]),
            stage_label=str(st["stage_label"]),
            full_name=str(st["full_name"]),
            start_unix=int(st["start_unix"]),
            end_unix=int(st["end_unix"]),
            start_text=str(st["start_text"]),
            end_text=str(st["end_text"]),
        )
        for st in all_stages
        if st["event_id"] and st["event_id"] != eid
    ]

    stage_group = EventStageGroup(
        is_major=group_major is not None,
        base_name=base_name,
        base_key=base_key,
        final_event_id=str(final_stage["event_id"] or eid),
        final_event_slug=str(final_stage["slug"]),
        final_event_url=str(final_stage["url"]),
        final_end_unix=int(final_stage["end_unix"] or final_stage["start_unix"]),
        group_start_unix=int(group_start_unix),
        group_end_unix=int(group_end_unix),
        merged_date_text=merged_date_text,
        sibling_stages=sibling_stages,
    )
    return is_preliminary_stage, skip_reason, stage_group


# ————————————————————————— 赛事收官主入口 —————————————————————————


def merge_stage_participants(
    finale: EventFinaleData, stage_htmls: Iterable[Html]
) -> EventFinaleData:
    """将前序赛段页面中的参赛战队与选手并入终局 :class:`EventFinaleData`（原地去重追加并返回）。"""
    teams: list[TeamRef] = list(finale.teams)
    seen_tkeys = {tm.team_key for tm in teams if tm.team_key}
    player_ids: set[str] = set(finale.player_ids)

    for html in stage_htmls:
        if not html:
            continue
        st_tree = to_tree(html)
        if is_cloudflare_page(html, st_tree):
            continue
        st_teams, _, _, st_pids, _ = _parse_team_boxes(st_tree)
        for tm in st_teams:
            if tm.team_key and tm.team_key not in seen_tkeys:
                seen_tkeys.add(tm.team_key)
                teams.append(tm)
        player_ids.update(st_pids)

    finale.teams = teams
    finale.player_ids = sorted(player_ids)
    return finale


def needs_stats_fetch(finale: EventFinaleData) -> bool:
    """判断已完赛收官解析结果是否仍需补抓 ``/stats?event={id}`` 以补齐最佳阵容。"""
    return finale.needs_stats_fetch()


def parse_event_finale(
    event_html: Html,
    *,
    stats_html: Html | None = None,
    event_id: str = "",
    event_url: str = "",
    live_ids: set[str] | None = None,
) -> EventFinaleData:
    """解析 HLTV 赛事页（+ 可选 stats 页）为 :class:`EventFinaleData`。

    - 遇到 Cloudflare 拦截页时抛出 :class:`ParseError`；
    - 任一业务区块缺失时不抛异常，而是记录到 ``missing_sections`` 并置 ``degraded=True``；
    - 可传入 ``live_ids``，避免在名次表尚未填写时将进行中的总决赛 ``1-0`` 误判为冠军。
    """
    t = to_tree(event_html)
    assert_not_cloudflare(event_html, t, source=f"/events/{event_id or 'unknown'}")

    meta = event_meta(t)
    name = _extract_event_name(t, meta.get("name") or "")
    eid, eurl = _extract_event_id_and_url(t, event_id=event_id, event_url=event_url)
    clean_url = eurl.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    slug = clean_url.split("/")[-1] if clean_url else ""
    if slug in (eid, "x"):
        slug = ""

    ended, status_text = _is_event_ended(t)
    event_logo = _extract_event_logo(t, name) or meta.get("logo_url")
    start_unix, end_unix, start_text, end_text = _parse_event_dates(t)
    linked_events = _parse_linked_events(t)

    teams, pid_to_team, nick_to_team, player_ids, team_logo_map = _parse_team_boxes(t)
    champion, placements, placement_meta = _parse_placements(
        t,
        team_logo_map,
        allow_bracket_fallback=True,
        live_ids=live_ids,
    )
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
        champion = None

    display_name = name
    display_date = meta.get("date_text") or ""
    if not is_preliminary_stage and stage_group.is_major:
        if stage_group.base_name:
            display_name = stage_group.base_name
        if stage_group.merged_date_text:
            display_date = stage_group.merged_date_text

    seen_tkeys = {tm.team_key for tm in teams if tm.team_key}
    for row in placements:
        tkey = team_key(row.team_name)
        if tkey and tkey not in seen_tkeys:
            seen_tkeys.add(tkey)
            teams.append(
                TeamRef(
                    name=row.team_name,
                    team_id=row.team_id,
                    logo_url=row.logo_url,
                    team_key=tkey,
                )
            )

    mvp = _parse_mvp(t, pid_to_team, nick_to_team)
    if mvp is not None and mvp.player_id:
        player_ids.add(mvp.player_id)

    stats_t: HTMLParser | None = None
    if stats_html:
        cand_stats = to_tree(stats_html)
        if not is_cloudflare_page(stats_html, cand_stats):
            stats_t = cand_stats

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
        if p.player_id:
            player_ids.add(p.player_id)

    missing_sections: list[str] = []
    if champion is None:
        missing_sections.append("champion")
    if len(placements) < 2:
        missing_sections.append("placements")
    if mvp is None:
        missing_sections.append("mvp")
    if not tote:
        missing_sections.append("team_of_the_event")

    return EventFinaleData(
        event_id=eid,
        event_url=eurl,
        event_name=display_name,
        date_text=display_date,
        prize=meta.get("prize") or "",
        location=meta.get("location") or "",
        logo_url=event_logo,
        status=status_text or meta.get("status") or "",
        ended=ended,
        is_preliminary_stage=is_preliminary_stage,
        skip_reason=skip_reason,
        champion=champion,
        placements=placements,
        mvp=mvp,
        team_of_the_event=tote,
        team_of_the_event_source=tote_source,
        teams=teams,
        player_ids=sorted(player_ids),
        linked_events=linked_events,
        stage_group=stage_group,
        missing_sections=missing_sections,
        degraded=bool(missing_sections),
    )


# ————————————————————————— Major 瑞士轮赛段晋级赛况表 —————————————————————————


def _normalize_swiss_record(text: str) -> str:
    m = _SWISS_RECORD_RE.match(text or "")
    return f"{m.group(1)}-{m.group(2)}" if m else ""


def _is_placeholder_team(name: str, logo_url: str | None) -> bool:
    clean = norm_ws(name)
    if not clean or clean in ("?", "TBD", "TBA", "-"):
        return True
    lu = (logo_url or "").lower()
    return "teamplaceholder" in lu


def _swiss_team_info(
    node: Node, team_lookup: dict[str, TeamRef]
) -> TeamRef | None:
    """从 ``.swiss-visual-team`` 节点提取战队信息，占位符返回 None。"""
    best_logo: str | None = None
    best_rank = 99
    tname = ""
    raw_src = ""
    for img in node.css("img"):
        if _is_flag_img(img):
            continue
        src = _img_url(img) or ""
        title = norm_ws(img.attributes.get("title") or img.attributes.get("alt") or "")
        if not raw_src and src:
            raw_src = src
        if not tname and title:
            tname = title
        if not src or "teamlogo/" not in src:
            continue
        rank = logo_variant_rank(img.attributes.get("class") or "")
        if rank < best_rank:
            best_logo = src
            best_rank = rank
            if title:
                tname = title

    if _is_placeholder_team(tname, best_logo or raw_src):
        return None
    tkey = team_key(tname)
    known = team_lookup.get(tkey)
    if known is not None:
        return TeamRef(
            name=known.name or tname,
            team_id=known.team_id,
            logo_url=known.logo_url or best_logo,
            team_key=tkey,
        )
    return TeamRef(
        name=tname,
        logo_url=best_logo,
        team_key=tkey,
    )


def _coerce_int_score(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    raw = str(val).strip()
    return int(raw) if raw.isdigit() else None


def _swiss_matchup_finished(m_node: Node, live_ids: set[str] | None = None) -> bool:
    """严格判定 ``.swiss-visual-matchup`` 对阵是否真正完赛。

    绝不仅凭 ``score is not None`` 判完（防止 ``0-0``、平分或直播中的 BO3 ``1-0`` / BO1 ``7-5`` 误判）。
    """
    live_set = live_ids or set()
    has_dom_winner = (
        m_node.css_first(".swiss-visual-match-winner, .swiss-visual-match-loser") is not None
    )
    raw = m_node.attributes.get("data-match-details-popup-json") or ""
    if not raw:
        return has_dom_winner

    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return has_dom_winner
    if not isinstance(data, dict):
        return has_dom_winner

    match = data.get("match")
    match = match if isinstance(match, dict) else {}
    ref = data.get("ref")
    ref = ref if isinstance(ref, dict) else {}

    raw_mid = match.get("matchId")
    if raw_mid is None:
        raw_mid = ref.get("matchId")
        if isinstance(raw_mid, dict):
            raw_mid = raw_mid.get("matchId")
    mid = (
        str(int(raw_mid))
        if isinstance(raw_mid, (int, float)) and not isinstance(raw_mid, bool)
        else (str(raw_mid).strip() if raw_mid else "")
    )
    if mid and mid in live_set:
        return False

    has_result_id = bool(ref.get("resultId"))
    if has_result_id:
        return True

    try:
        bo = int(match.get("numberOfMaps") or 0)
    except (TypeError, ValueError):
        bo = 0

    result = data.get("result")
    result = result if isinstance(result, dict) else None
    ms = (result.get("matchScore") if result else None) or data.get("score")
    ms = ms if isinstance(ms, dict) else None

    if ms is not None:
        s1 = _coerce_int_score(ms.get("team1Score"))
        s2 = _coerce_int_score(ms.get("team2Score"))
        t1_win = ms.get("team1Winner")
        if s1 is not None and s2 is not None:
            if s1 == 0 and s2 == 0:
                return False
            if s1 == s2 and t1_win is None:
                return False
            if bo >= 3:
                need = bo // 2 + 1
                return max(s1, s2) >= need
            if bo == 1:
                if has_dom_winner or (t1_win is not None and s1 != s2):
                    return True
                return s1 != s2 and max(s1, s2) >= 13 and abs(s1 - s2) >= 2
            # bo 未知：接受明确胜负标记、CS2 常规局分 >=13 或 BO3 胜场（2-0 / 2-1）
            if has_dom_winner or (t1_win is not None and s1 != s2 and max(s1, s2) > 0):
                return True
            if s1 != s2 and (
                (max(s1, s2) >= 13 and abs(s1 - s2) >= 2)
                or (max(s1, s2) >= 2 and min(s1, s2) <= 1)
            ):
                return True
            return False

    return has_dom_winner


def _extract_swiss_stage_buckets(
    t: HTMLParser,
    team_lookup: dict[str, TeamRef],
    *,
    live_ids: set[str] | None = None,
) -> tuple[dict[str, list[TeamRef]], dict[str, list[TeamRef]], int, int, bool]:
    """从 ``.swiss-visual-container`` 提取 3-0/3-1/3-2 晋级与 2-3/1-3/0-3 出局分桶。"""
    cont = t.css_first(".swiss-visual-container")
    adv_map: dict[str, list[TeamRef]] = {rec: [] for rec, _ in _ADV_RECORD_ORDER}
    elim_map: dict[str, list[TeamRef]] = {rec: [] for rec, _ in _ELIM_RECORD_ORDER}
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
                w_titles = [
                    _normalize_swiss_record(txt(ch))
                    for ch in w.iter()
                    if "swiss-visual-matchups-title" in (ch.attributes.get("class") or "").lower()
                ]
                w_titles = [rt for rt in w_titles if rt]
                if not w_titles:
                    # 兼容将 .swiss-visual-matchups-title 包裹在子容器内的 DOM 结构
                    w_titles = [
                        _normalize_swiss_record(txt(tn))
                        for tn in w.css(".swiss-visual-matchups-title")
                    ]
                    w_titles = [rt for rt in w_titles if rt]
                is_2_2 = "2-2" in w_titles
                for mu in w.css(".swiss-visual-matchup"):
                    if not _swiss_matchup_finished(mu, live_ids=live_ids):
                        unfinished_matchups += 1
                        if is_2_2:
                            round5_active = True
                continue

            direct_titles: list[str] = []
            team_wrappers: list[Node] = []
            for ch in w.iter():
                ch_cls = (ch.attributes.get("class") or "").lower()
                if "swiss-visual-matchups-title" in ch_cls:
                    rec = _normalize_swiss_record(txt(ch))
                    if rec:
                        direct_titles.append(rec)
                elif "swiss-matchups-team-wrapper" in ch_cls:
                    team_wrappers.append(ch)

            if not direct_titles:
                for tn in w.css(".swiss-visual-matchups-title"):
                    parent_cls = (
                        (tn.parent.attributes.get("class") or "").lower() if tn.parent else ""
                    )
                    if "swiss-visual-matchups-title" in parent_cls:
                        continue
                    rec = _normalize_swiss_record(txt(tn))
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
                    dedup = info.team_key or info.name.casefold()
                    if dedup in seen_set:
                        continue
                    seen_set.add(dedup)
                    target_map[rec].append(info)

    return adv_map, elim_map, pending_slots, unfinished_matchups, round5_active


def _extract_placement_stage_buckets(
    t: HTMLParser, team_lookup: dict[str, TeamRef]
) -> tuple[dict[str, list[TeamRef]], dict[str, list[TeamRef]]]:
    """当页面缺失 ``.swiss-visual-container`` 时，从 ``.placements`` 按 1-2nd..15-16th 回退映射战绩档。"""
    adv_map: dict[str, list[TeamRef]] = {rec: [] for rec, _ in _ADV_RECORD_ORDER}
    elim_map: dict[str, list[TeamRef]] = {rec: [] for rec, _ in _ELIM_RECORD_ORDER}
    seen: set[str] = set()
    nodes = t.css(".placements .placement") or t.css(".placements-holder .placement")
    for pl in nodes:
        team_a = pl.css_first(".team a[href*='/team/'], .team a")
        tname = txt(team_a) if team_a is not None else txt(pl.css_first(".team"))
        if _is_placeholder_team(tname, None):
            continue
        rank_text = ""
        for ch in pl.iter():
            if ch.tag == "div" and not ch.attributes.get("class"):
                cand = txt(ch)
                if cand and _PLACE_NUM_RE.match(cand):
                    rank_text = cand
                    break
        if not rank_text:
            rank_text = txt(pl.css_first(".position, .placement-rank, .rank"))
        if not rank_text:
            continue

        matched_kind: Literal["advanced", "eliminated"] | None = None
        matched_rec = ""
        for pat, kind, rec in _PLACEMENT_TO_SWISS_BUCKET:
            if pat.match(rank_text):
                matched_kind, matched_rec = kind, rec
                break
        if matched_kind is None or not matched_rec:
            continue

        tkey = team_key(tname)
        if not tkey or tkey in seen:
            continue
        seen.add(tkey)
        known = team_lookup.get(tkey)
        href = (team_a.attributes.get("href") or "") if team_a is not None else ""
        m_id = _TEAM_ID_RE.search(href)
        info = TeamRef(
            name=(known.name if known and known.name else tname),
            team_id=(known.team_id if known and known.team_id else (m_id.group(1) if m_id else "")),
            logo_url=(known.logo_url if known and known.logo_url else _pick_node_logo(pl, tname)),
            team_key=tkey,
        )
        if matched_kind == "advanced":
            adv_map[matched_rec].append(info)
        else:
            elim_map[matched_rec].append(info)
    return adv_map, elim_map


def _format_spot_next_label(spot_labels: list[str]) -> str:
    for sl in spot_labels:
        sl_clean = norm_ws(sl)
        if not sl_clean:
            continue
        if re.search(r"playoff|champions", sl_clean, re.I):
            return "晋级 Playoffs 淘汰赛"
        return f"晋级 {sl_clean}"
    return ""


def _resolve_major_stage_identity(
    *,
    cur_name: str,
    cur_slug: str,
    cur_major: dict[str, Any],
    linked_events: list[LinkedEventStage],
    has_swiss: bool,
    spot_labels: list[str],
) -> tuple[str, str, str, bool] | None:
    """判定 Major 瑞士轮赛段的 ``(stage_key, stage_label, next_stage_label, is_combined)``。

    同时干净支持 2 赛段 Major（Opening/Elimination 或 Challengers/Legends）与
    3 赛段 Major（Stage 1/2/3），纯 Playoffs 页返回 None。
    """
    stage_order = int(cur_major.get("stage_order") or 4)
    is_prelim = bool(cur_major.get("is_preliminary"))
    raw_label = str(cur_major.get("stage_label") or "").strip()
    raw_label_low = raw_label.lower()

    same_linked = [
        le
        for le in linked_events
        if _is_same_tournament_stage(
            cur_name=cur_name,
            cur_slug=cur_slug,
            cur_major=cur_major,
            linked=le,
        )
    ]

    linked_roles: list[tuple[int, bool, str]] = []
    for le in same_linked:
        lo, lp = _classify_stage_role(le.stage_label, le.full_name, le.slug)
        lbl = (le.stage_label or le.full_name or le.slug).lower()
        linked_roles.append((lo, lp, lbl))

    linked_prelim_orders = {lo for lo, lp, _ in linked_roles if lp}
    linked_all_orders = {lo for lo, _, _ in linked_roles}
    has_stage3_sibling = (3 in linked_prelim_orders) or any(
        "stage 3" in lbl or "stage-3" in lbl for _, _, lbl in linked_roles
    )
    has_opening_naming = any("opening" in lbl for _, _, lbl in linked_roles)
    has_challengers_naming = any("challenger" in lbl for _, _, lbl in linked_roles)
    has_elimination_naming = any("elimination" in lbl for _, _, lbl in linked_roles)
    has_legends_naming = any("legend" in lbl for _, _, lbl in linked_roles)

    if not is_prelim:
        if not has_swiss:
            return None
        if (
            2 in linked_prelim_orders
            or (1 in linked_prelim_orders and len(linked_prelim_orders) >= 2)
            or "stage 3" in raw_label_low
        ):
            return "stage3", "Stage 3", "晋级 Playoffs 淘汰赛", True
        if 1 in linked_prelim_orders or "stage 2" in raw_label_low:
            if has_opening_naming:
                return "stage2", "Elimination Stage", "晋级 Playoffs 淘汰赛", True
            if has_challengers_naming:
                return "stage2", "Legends Stage", "晋级 Playoffs 淘汰赛", True
            return "stage2", "Stage 2", "晋级 Playoffs 淘汰赛", True
        return "swiss", "小组赛瑞士轮", "晋级 Playoffs 淘汰赛", True

    next_lbl = _format_spot_next_label(spot_labels)

    if stage_order == 1:
        if not next_lbl:
            if "opening" in raw_label_low or has_elimination_naming:
                next_lbl = "晋级 Elimination Stage"
            elif "challenger" in raw_label_low or has_legends_naming:
                next_lbl = "晋级 Legends Stage"
            else:
                next_lbl = "晋级 Stage 2"
        return "stage1", raw_label or "Stage 1", next_lbl, False

    if stage_order == 2:
        if not next_lbl:
            is_two_stage = (
                "elimination" in raw_label_low
                or "legends" in raw_label_low
                or (4 in linked_all_orders and not has_stage3_sibling)
            )
            next_lbl = "晋级 Playoffs 淘汰赛" if is_two_stage else "晋级 Stage 3"
        return "stage2", raw_label or "Stage 2", next_lbl, False

    if stage_order == 3:
        return "stage3", raw_label or "Stage 3", next_lbl or "晋级 Playoffs 淘汰赛", False

    return None


def _build_stage_rows(
    bucket_map: dict[str, list[TeamRef]],
    order: tuple[tuple[str, str], ...],
    outcome: Literal["advanced", "eliminated"],
) -> list[MajorStageTeamRow]:
    rows: list[MajorStageTeamRow] = []
    for rec, rec_label in order:
        for tm in bucket_map.get(rec) or []:
            rows.append(
                MajorStageTeamRow(
                    team_name=tm.name,
                    record=rec,
                    outcome=outcome,
                    record_label=rec_label,
                    team_id=tm.team_id,
                    team_key=tm.team_key,
                    logo_url=tm.logo_url,
                )
            )
    return rows


def parse_major_stage_recap(
    event_html: Html,
    *,
    event_id: str = "",
    event_url: str = "",
    live_ids: set[str] | None = None,
) -> MajorStageRecapData | None:
    """解析 Valve CS Major 瑞士轮赛段（Stage 1/2/3 或 Opening/Elimination）晋级赛况表。

    - 遇到 Cloudflare 拦截页抛出 :class:`ParseError`；
    - 纯 Playoffs 淘汰赛与非 Valve CS Major 赛事返回 None；
    - 严格校验瑞士轮胜负完赛状态，同时在 ``ended=True`` 且因退赛/DQ 导致总队数略偏离标准 16 队
      ``(2,3,3,3,3,2)`` 时仍允许正确标记 ``stage_completed=True``。
    """
    t = to_tree(event_html)
    assert_not_cloudflare(event_html, t, source=f"/events/{event_id or 'unknown'}")

    meta = event_meta(t)
    name = _extract_event_name(t, meta.get("name") or "")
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
        t, team_logo_map, allow_bracket_fallback=False, live_ids=live_ids
    )

    spot_labels = [
        str(item.get("label") or "")
        for item in (placement_meta.get("spot_prize_targets") or [])
        if item.get("label")
    ]
    identity = _resolve_major_stage_identity(
        cur_name=name,
        cur_slug=slug,
        cur_major=cur_major,
        linked_events=linked_events,
        has_swiss=has_swiss,
        spot_labels=spot_labels,
    )
    if identity is None:
        return None
    stage_key, stage_label, next_stage_label, is_combined = identity

    # 汇总浅底高清队标与 team_id，优先使用 .team-box / .placements 的 day-only 变体
    team_lookup: dict[str, TeamRef] = {}
    for tm in teams:
        if tm.team_key:
            team_lookup[tm.team_key] = tm
    for row in placements:
        tkey = team_key(row.team_name)
        if not tkey:
            continue
        prev = team_lookup.get(tkey)
        if prev is None:
            team_lookup[tkey] = TeamRef(
                name=row.team_name,
                team_id=row.team_id,
                logo_url=row.logo_url,
                team_key=tkey,
            )
        elif not prev.logo_url and row.logo_url:
            prev.logo_url = row.logo_url

    source = ""
    pending_slots = 0
    unfinished_matchups = 0
    round5_active = False
    if has_swiss:
        adv_map, elim_map, pending_slots, unfinished_matchups, round5_active = (
            _extract_swiss_stage_buckets(t, team_lookup, live_ids=live_ids)
        )
        source = "swiss"
    else:
        adv_map, elim_map = _extract_placement_stage_buckets(t, team_lookup)
        source = "placements"

    swiss_total = sum(len(v) for v in adv_map.values()) + sum(len(v) for v in elim_map.values())
    if source == "swiss" and swiss_total == 0 and not is_combined:
        p_adv, p_elim = _extract_placement_stage_buckets(t, team_lookup)
        if sum(len(v) for v in p_adv.values()) + sum(len(v) for v in p_elim.values()) > 0:
            adv_map, elim_map = p_adv, p_elim
            source = "placements"

    advanced_rows = _build_stage_rows(adv_map, _ADV_RECORD_ORDER, "advanced")
    eliminated_rows = _build_stage_rows(elim_map, _ELIM_RECORD_ORDER, "eliminated")

    seen_tkeys = {tm.team_key for tm in teams if tm.team_key}
    for row in advanced_rows + eliminated_rows:
        if row.team_key and row.team_key not in seen_tkeys:
            seen_tkeys.add(row.team_key)
            teams.append(
                TeamRef(
                    name=row.team_name,
                    team_id=row.team_id,
                    logo_url=row.logo_url,
                    team_key=row.team_key,
                )
            )

    ended, _ = _is_event_ended(t)
    has_full_16 = (
        len(adv_map["3-0"]) == 2
        and len(adv_map["3-1"]) == 3
        and len(adv_map["3-2"]) == 3
        and len(elim_map["2-3"]) == 3
        and len(elim_map["1-3"]) == 3
        and len(elim_map["0-3"]) == 2
    )
    all_matches_done = unfinished_matchups == 0 or (ended and source == "placements")
    # 标准 16 队满编即判完结；若赛事已正式结束（ended=True）但因退赛/DQ 导致总队数略少于 16，
    # 只要无待定槽位、无未完赛场次且晋级/出局池均已基本落位，也允许判完结。
    has_ended_dq_tolerance = (
        ended
        and len(advanced_rows) >= 6
        and len(eliminated_rows) >= 6
        and (len(advanced_rows) + len(eliminated_rows)) >= 12
    )
    stage_completed = (
        pending_slots == 0
        and all_matches_done
        and (has_full_16 or has_ended_dq_tolerance)
    )

    event_logo = _extract_event_logo(t, name) or meta.get("logo_url")
    return MajorStageRecapData(
        event_id=eid,
        event_url=eurl,
        event_name=str(cur_major["base_name"] or name),
        raw_name=name,
        date_text=meta.get("date_text") or "",
        location=meta.get("location") or "",
        prize=meta.get("prize") or "",
        logo_url=event_logo,
        ended=ended,
        stage_completed=stage_completed,
        is_combined_with_playoffs=is_combined,
        stage_key=stage_key,
        stage_label=stage_label,
        next_stage_label=next_stage_label,
        advanced=advanced_rows,
        eliminated=eliminated_rows,
        pending_slots=pending_slots,
        unfinished_matchups=unfinished_matchups,
        round5_active=round5_active,
        teams=teams,
        player_ids=sorted(player_ids),
        source=source,
    )


__all__ = [
    "merge_stage_participants",
    "needs_stats_fetch",
    "parse_event_finale",
    "parse_major_stage_recap",
]
