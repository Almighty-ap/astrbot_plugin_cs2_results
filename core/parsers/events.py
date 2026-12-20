"""HLTV 赛事列表、白名单、赛事赛程（瑞士轮 / 淘汰赛 / 小组赛）与 Major 多赛段合并解析器。

纯静态解析模块（零网络、零数据库依赖），直接基于 ``selectolax`` 将 HLTV HTML 转为
``core.domain.models`` 中的强类型领域模型。
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Union

try:
    from selectolax.parser import HTMLParser, Node
except ImportError:  # selectolax 1.x removes the old Modest backend.
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
    from selectolax.lexbor import LexborNode as Node

from core.domain.errors import ParseError
from core.domain.models import (
    Bracket,
    BracketMatch,
    BracketRound,
    EventSchedule,
    EventSummary,
    GroupStanding,
    SwissColumn,
    SwissGroup,
    SwissRecord,
    TeamRef,
)
from core.security import HLTV_BASE

Html = Union[str, HTMLParser]

# ————————————————————————— 基础自包含工具 —————————————————————————

_EVENT_ID_RE = re.compile(r"/events/(\d+)(?:/|$|\?|#)")
_MATCH_ID_RE = re.compile(r"/matches/(\d+)(?:/|$|\?|#)")
_YEAR_TAIL_RE = re.compile(r"\b((?:19|20)\d{2})\s*$")
_DATE_SPLIT_RE = re.compile(r"\s*[-–—]\s*")
_INT_NUM_RE = re.compile(r"\d[\d,]*")

_DIACRITIC_TRANSLIT: dict[str, str] = {
    "ł": "l",
    "ø": "o",
    "đ": "d",
    "æ": "ae",
    "œ": "oe",
    "ß": "ss",
    "þ": "th",
}

_CF_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "access denied | www.hltv.org",
    "please wait... | cloudflare",
    "checking your browser",
    "ddos-guard",
)

_CF_DOM_SELECTORS: tuple[str, ...] = (
    "#cf-challenge-running",
    "#challenge-running",
    "#challenge-form",
    "#cf-wrapper",
    ".cf-browser-verification",
    "#turnstile-wrapper",
    "script[src*='/cdn-cgi/challenge-platform']",
    "iframe[src*='challenges.cloudflare.com']",
)

_CF_BODY_MARKERS: tuple[str, ...] = (
    "sorry, you have been blocked",
    "cloudflare ray id",
    "verify you are human",
    "checking if the site connection is secure",
    "enable javascript and cookies to continue",
    "please stand by, while we are checking your browser",
)

_HLTV_CONTENT_SELECTORS: tuple[str, ...] = (
    "#FEATURED",
    "a.big-event",
    ".events-month",
    ".event-hub-title",
    ".event-header-component",
    ".swiss-visual-container",
    ".slotted-bracket-placeholder",
    ".groups-container",
    ".placements",
    ".team-box",
)


def to_tree(html_or_tree: Html) -> HTMLParser:
    """将 ``str | HTMLParser`` 统一转为 ``HTMLParser``，已是树则原样复用。"""
    return html_or_tree if isinstance(html_or_tree, HTMLParser) else HTMLParser(html_or_tree or "")


def norm_ws(text: str | None) -> str:
    """折叠连续空白字符并去除首尾空白。"""
    return re.sub(r"\s+", " ", text or "").strip()


def txt(node: Node | None) -> str:
    """安全提取节点归一化纯文本。"""
    return norm_ws(node.text()) if node is not None else ""


def team_key(name: str) -> str:
    """战队归一化存储键（折叠空白 + casefold，不做 leet 替换）。"""
    return norm_ws(name).casefold()


def safe_href(href: str | None) -> str:
    """将相对或协议相对链接规范化为完整 HTTPS URL。"""
    raw = (href or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        return f"https:{raw}"
    if raw.startswith("/"):
        return f"{HLTV_BASE}{raw}"
    return raw


def safe_ts_ms(value: str | int | float | None) -> int:
    """解析非负毫秒时间戳；负数或非法值返回 0（防 Windows fromtimestamp 崩溃）。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        iv = int(value)
        return iv if iv >= 0 else 0
    raw = str(value).strip()
    if not raw or raw.startswith("-"):
        return 0
    try:
        iv = int(raw)
    except ValueError:
        return 0
    return iv if iv >= 0 else 0


def fold_diacritics(text: str) -> str:
    """剥离变音符号并转写常见扩展拉丁字母（如 ``Kraków`` -> ``Krakow``）。"""
    decomposed = unicodedata.normalize("NFKD", text or "")
    out: list[str] = []
    for ch in decomposed:
        if unicodedata.combining(ch):
            continue
        low = ch.lower()
        if low in _DIACRITIC_TRANSLIT:
            rep = _DIACRITIC_TRANSLIT[low]
            out.append(rep.upper() if ch.isupper() else rep)
        else:
            out.append(ch)
    return "".join(out)


def normalize_event_key(text: str) -> str:
    """将赛事名或 URL slug 归一为一致的比对键。

    剥离变音符号、移除词内标点（``blast.tv`` -> ``blasttv``），再将剩余非字母数字分隔折叠为单空格，
    确保 ``"BLAST.tv Austin Major 2025"`` 与 ``"blasttv-austin-major-2025"`` 生成完全相同的键。
    """
    folded = fold_diacritics(text).lower()
    # 移除词内点号/撇号/冒号（blast.tv -> blasttv, cs:go -> csgo）
    folded = re.sub(r"[.'’‘:]", "", folded)
    # 其余标点与连字符归一为空格
    folded = re.sub(r"[^a-z0-9]+", " ", folded)
    return folded.strip()


def _has_hltv_content(t: HTMLParser) -> bool:
    return any(t.css_first(sel) is not None for sel in _HLTV_CONTENT_SELECTORS)


def is_cloudflare_page(html_or_tree: Html, tree_obj: HTMLParser | None = None) -> bool:
    """检测页面是否为 Cloudflare 拦截页 / Turnstile 质询页。"""
    t = tree_obj if tree_obj is not None else to_tree(html_or_tree)
    if _has_hltv_content(t):
        return False

    title = txt(t.css_first("title")).lower()
    if any(marker in title for marker in _CF_TITLE_MARKERS):
        return True

    if any(t.css_first(sel) is not None for sel in _CF_DOM_SELECTORS):
        return True

    body_text = txt(t.body).lower() if t.body is not None else txt(t.root).lower()
    if any(marker in body_text for marker in _CF_BODY_MARKERS):
        return True

    if isinstance(html_or_tree, str):
        raw_low = html_or_tree[:8192].lower()
        if "cdn-cgi/challenge-platform" in raw_low or "cf-browser-verification" in raw_low:
            return True

    return False


def assert_not_cloudflare(
    html_or_tree: Html, tree_obj: HTMLParser, *, source: str
) -> None:
    """检测到 Cloudflare 拦截页时抛出 :class:`ParseError`，避免静默返回空列表。"""
    if is_cloudflare_page(html_or_tree, tree_obj):
        raise ParseError(
            "Cloudflare challenge or block page detected",
            source=source,
            code="cloudflare_blocked",
        )


def _extract_event_id(href: str) -> str | None:
    m = _EVENT_ID_RE.search(href or "")
    return m.group(1) if m else None


def _extract_match_id(href: str) -> str | None:
    m = _MATCH_ID_RE.search(href or "")
    return m.group(1) if m else None


def _extract_slug(href: str, event_id: str) -> str:
    clean = (href or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
    seg = clean.split("/")[-1] if clean else ""
    return "" if seg == event_id else seg


def _is_flag_img(img: Node) -> bool:
    cls = (img.attributes.get("class") or "").lower().split()
    if "flag" in cls:
        return True
    src = (
        img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or ""
    ).lower()
    return "/flags/" in src


def logo_variant_rank(cls: str) -> int:
    """浅底卡队标变体优先级（越小越适合浅色背景）：day-only(0) < 通用(1) < night-only(2)。"""
    low = (cls or "").lower()
    if "day-only" in low:
        return 0
    if "night-only" in low:
        return 2
    return 1


def _img_src(img: Node | None) -> str | None:
    if img is None:
        return None
    raw = (
        img.attributes.get("data-cookieblock-src") or img.attributes.get("src") or ""
    ).strip()
    return safe_href(raw) or None


def pick_logo(
    t: HTMLParser, kind: str, title: str, *, allow_fallback: bool = False
) -> str | None:
    """从页面 ``<img>`` 中筛选匹配 ``kind``（``teamlogo``/``eventlogo``）与标题的最优浅底 Logo。"""
    title_l = norm_ws(title).lower()
    exact: str | None = None
    exact_rank = 99
    fallback: str | None = None
    fb_rank = 99

    for img in t.css("img"):
        if _is_flag_img(img):
            continue
        url = _img_src(img)
        if not url or f"{kind}/" not in url:
            continue
        rank = logo_variant_rank(img.attributes.get("class") or "")
        it = norm_ws(img.attributes.get("title") or img.attributes.get("alt") or "").lower()
        if title_l and it == title_l:
            if rank < exact_rank:
                exact, exact_rank = url, rank
        elif rank < fb_rank:
            fallback, fb_rank = url, rank

    if exact is not None:
        return exact
    return fallback if allow_fallback else None


def _pick_anchor_event_logo(anchor: Node) -> str | None:
    best: str | None = None
    best_rank = 99
    for img in anchor.css("img"):
        if _is_flag_img(img):
            continue
        url = _img_src(img)
        if not url or "eventlogo/" not in url:
            continue
        rank = logo_variant_rank(img.attributes.get("class") or "")
        if rank < best_rank:
            best, best_rank = url, rank
            if rank == 0:
                break
    return best


def _pick_non_flag_title(anchor: Node) -> str:
    fallback = ""
    for img in anchor.css("img[title]"):
        if _is_flag_img(img):
            continue
        title = norm_ws(img.attributes.get("title"))
        if not title:
            continue
        url = _img_src(img) or ""
        if "eventlogo/" in url:
            return title
        if not fallback:
            fallback = title
    return fallback


# ————————————————————————— /events 白名单与赛事列表 —————————————————————————


def featured_event_ids(html_or_tree: Html) -> set[str]:
    """提取 HLTV ``/events`` 页 ``#FEATURED`` 中正在进行的顶级赛事 ID 集合。"""
    t = to_tree(html_or_tree)
    assert_not_cloudflare(html_or_tree, t, source="/events")
    feat = t.css_first("#FEATURED")
    if feat is None:
        return set()
    out: set[str] = set()
    for a in feat.css("a[href*='/events/']"):
        eid = _extract_event_id(a.attributes.get("href") or "")
        if eid:
            out.add(eid)
    return out


def _parse_big_event_anchor(a: Node, *, featured: bool = False) -> EventSummary | None:
    href = a.attributes.get("href") or ""
    eid = _extract_event_id(href)
    if not eid:
        return None
    slug = _extract_slug(href, eid)
    name = (
        txt(a.css_first(".big-event-name"))
        or txt(a.css_first(".event-name"))
        or txt(a.css_first(".eventname"))
        or _pick_non_flag_title(a)
        or txt(a)
    )
    location = txt(a.css_first(".big-event-location"))
    start_unix = 0
    end_unix = 0
    date_text = ""
    teams = ""
    prize = ""

    info = a.css_first(".additional-info")
    if info is not None:
        date_cell = info.css_first(".col-value.col-date")
        if date_cell is not None:
            date_text = txt(date_cell)
            spans = date_cell.css("span[data-unix]")
            if spans:
                start_unix = safe_ts_ms(spans[0].attributes.get("data-unix"))
                end_unix = safe_ts_ms(spans[-1].attributes.get("data-unix")) or start_unix
        rows = info.css("tr")
        vals = rows[0].css("td.col-value") if rows else []
        if len(vals) >= 3:  # [日期, 奖金, 队伍数]
            prize = txt(vals[1])
            teams = txt(vals[2])

    return EventSummary(
        event_id=eid,
        name=name,
        slug=slug,
        start_unix=start_unix,
        end_unix=end_unix,
        date_text=date_text,
        teams=teams,
        prize=prize,
        location=location,
        logo_url=_pick_anchor_event_logo(a),
        featured=featured,
    )


def parse_whitelist(html_or_tree: Html) -> list[EventSummary]:
    """解析 HLTV ``/events`` 页顶级赛事白名单（``#FEATURED`` ∪ ``.big-event``）。

    若页面被 Cloudflare 拦截，抛出 :class:`ParseError` 而非静默返回空列表。
    同一赛事同时出现在 ``#FEATURED`` 与 ``.big-event`` 时，自动合并完整元数据并保留 ``featured=True``。
    """
    t = to_tree(html_or_tree)
    assert_not_cloudflare(html_or_tree, t, source="/events")

    out: dict[str, EventSummary] = {}

    feat = t.css_first("#FEATURED")
    if feat is not None:
        for a in feat.css("a[href*='/events/']"):
            href = a.attributes.get("href") or ""
            eid = _extract_event_id(href)
            if not eid or eid in out:
                continue
            slug = _extract_slug(href, eid)
            name_el = (
                a.css_first(".big-event-name")
                or a.css_first(".event-name")
                or a.css_first(".eventname")
            )
            name = txt(name_el) if name_el is not None else (_pick_non_flag_title(a) or txt(a))
            out[eid] = EventSummary(
                event_id=eid,
                name=name,
                slug=slug,
                logo_url=_pick_anchor_event_logo(a),
                featured=True,
            )

    for a in t.css("a.big-event[href*='/events/']"):
        ev = _parse_big_event_anchor(a, featured=False)
        if ev is None:
            continue
        existing = out.get(ev.event_id)
        if existing is None:
            out[ev.event_id] = ev
        else:
            ev.featured = existing.featured or ev.featured
            if not ev.name:
                ev.name = existing.name
            if not ev.slug:
                ev.slug = existing.slug
            if not ev.logo_url:
                ev.logo_url = existing.logo_url
            out[ev.event_id] = ev

    return list(out.values())


def parse_events(
    html_or_tree: Html,
    *,
    now_ms: int | None = None,
    window_days: int | None = None,
) -> list[EventSummary]:
    """解析 HLTV ``/events`` 页 ``.big-event`` 顶级赛事卡片列表。

    - 默认不依赖系统时钟过滤（保证静态 fixture 解析确定性）；
    - 当显式传入 ``window_days``（如 ``window_days=90``）时，按 ``[now, now + window_days]`` 过滤未来赛事。
    """
    t = to_tree(html_or_tree)
    assert_not_cloudflare(html_or_tree, t, source="/events")

    feat_ids = featured_event_ids(t)
    out: list[EventSummary] = []
    seen: set[str] = set()
    for a in t.css("a.big-event[href*='/events/']"):
        ev = _parse_big_event_anchor(a)
        if ev is None or ev.event_id in seen:
            continue
        seen.add(ev.event_id)
        if ev.event_id in feat_ids:
            ev.featured = True
        out.append(ev)

    if window_days is not None:
        ref_now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = ref_now + int(window_days) * 86_400_000
        out = [
            ev
            for ev in out
            if ev.start_unix
            and ev.start_unix <= cutoff
            and (ev.end_unix or ev.start_unix) >= ref_now
        ]

    return out


# ————————————————————————— Valve CS Major 多赛段识别与合并 —————————————————————————

# 排除明确的非 Valve CS Major（RMR/预选赛/CCT Major/ESL Major Series/FireMajor/女子赛/表演赛等）
_MAJOR_EXCLUDE_RE = re.compile(
    r"\b(?:"
    r"rmr|regional\s+major\s+ranking|open\s+qualifier|closed\s+qualifier|"
    r"qualifiers?|last\s+chance|showmatch|exhibition|"
    r"cct|esl\s+major|firemajor|"
    r"major\s+(?:series|league|cup|tour|circuit|open|ladder|division|clash|challenge)|"
    r"fe|female|women|impact|academy|junior|youth|collegiate|university|amateur|national"
    r")\b",
    re.I,
)

# Valve 官方 CS Major 常见主办方 / 品牌标识
_VALVE_MAJOR_ORG = (
    r"pgl|blast(?:\.?tv)?|iem|intel\s+extreme\s+masters|starladder|"
    r"perfect\s+world|eleague|faceit|esl\s+one|dreamhack|mlg|"
    r"valve|cs2|cs:?go|counter[\s-]*strike"
)

# 历届及已官宣 Valve CS Major 举办城市（兼容省略主办方前缀的简称写法）
_VALVE_MAJOR_CITY = (
    r"katowice|cologne|cluj[\s-]*napoca|columbus|atlanta|krakow|boston|london|"
    r"berlin|stockholm|antwerp|rio|paris|copenhagen|shanghai|austin|budapest|singapore"
)

# 严格 Valve CS Major 正则：必须包含独立单词 Major，且匹配官方主办方、举办城市或纯 "Major 20xx"
_MAJOR_NAME_RE = re.compile(
    rf"(?:"
    rf"\b(?:{_VALVE_MAJOR_ORG}|{_VALVE_MAJOR_CITY})\b.*\bmajor\b"
    rf"|\bmajor\b.*\b(?:{_VALVE_MAJOR_ORG}|{_VALVE_MAJOR_CITY})\b"
    rf"|^\s*(?:(?:cs2|cs:?go|valve)\s+)?major\s+(?:20\d{{2}})\b"
    rf")",
    re.I,
)


def _stage_suffix_re(core: str) -> re.Pattern[str]:
    """构造同时支持分隔符后缀与括号后缀（如 ``- Stage 1`` / ``(Stage 1)``）的赛段正则。"""
    return re.compile(
        rf"(?:[\s\-–—:,|]+(?:\(\s*{core}\s*\)|\[\s*{core}\s*\]|{core})"
        rf"|\s*\(\s*{core}\s*\)|\s*\[\s*{core}\s*\])$",
        re.I,
    )


_MAJOR_STAGE_SUFFIXES: tuple[tuple[re.Pattern[str], int, bool, str], ...] = (
    (_stage_suffix_re(r"stage\s*3\s*(?:&|and|\+)\s*playoffs?"), 4, False, "Stage 3 & Playoffs"),
    (_stage_suffix_re(r"stage\s*2\s*(?:&|and|\+)\s*playoffs?"), 4, False, "Stage 2 & Playoffs"),
    (_stage_suffix_re(r"stage\s*(?:4|iv)"), 4, False, "Stage 4"),
    (_stage_suffix_re(r"playoffs?(?:\s+stage)?"), 4, False, "Playoffs"),
    (_stage_suffix_re(r"champions(?:\s+stage)?"), 4, False, "Champions Stage"),
    (_stage_suffix_re(r"main(?:\s+stage|\s+event)?"), 4, False, "Main Event"),
    (_stage_suffix_re(r"stage\s*(?:3|iii)"), 3, True, "Stage 3"),
    (_stage_suffix_re(r"stage\s*(?:2|ii)"), 2, True, "Stage 2"),
    (_stage_suffix_re(r"elimination(?:\s+stage)?"), 2, True, "Elimination Stage"),
    (_stage_suffix_re(r"legends(?:\s+stage)?"), 2, True, "Legends Stage"),
    (_stage_suffix_re(r"stage\s*(?:1|i)"), 1, True, "Stage 1"),
    (_stage_suffix_re(r"opening(?:\s+stage)?"), 1, True, "Opening Stage"),
    (_stage_suffix_re(r"challengers(?:\s+stage)?"), 1, True, "Challengers Stage"),
    (_stage_suffix_re(r"contenders(?:\s+stage)?"), 1, True, "Contenders Stage"),
)

_MAJOR_SLUG_SUFFIX_RE = re.compile(
    r"-(?:stage-[23]-(?:and-)?playoffs?|stage-[1-4]|stage-(?:i|ii|iii|iv)|"
    r"opening(?:-stage)?|elimination(?:-stage)?|challengers(?:-stage)?|"
    r"contenders(?:-stage)?|legends(?:-stage)?|champions(?:-stage)?|"
    r"playoffs?(?:-stage)?|main(?:-stage|-event)?)$",
    re.I,
)


def _match_major_stage_suffix(text: str) -> tuple[str, int, bool, str] | None:
    for pat, order, prelim, label in _MAJOR_STAGE_SUFFIXES:
        m = pat.search(text)
        if m:
            stripped = text[: m.start()].strip(" -–—:,|")
            if stripped:
                return stripped, order, prelim, label
            return None
    return None


def parse_major_stage_info(name: str, slug: str = "") -> dict[str, Any] | None:
    """识别 Valve CS Major 及其赛段归属（Stage 1/2/3/4、Opening/Elimination/Playoffs 等）。

    - 严格排除非 Valve 赛事（如 ``CCT Major``、``ESL Major Series``、``FireMajor``）与 RMR/预选赛；
    - 支持括号赛段后缀（如 ``(Stage 1)``、``(Opening Stage)``）；
    - ``base_key`` 统一剥离标点与变音符号，保证从 ``name`` 或 ``slug`` 单独解析时键完全一致。
    """
    raw_name = norm_ws(name)
    raw_slug = (slug or "").strip().lower()
    slug_words = raw_slug.replace("-", " ")
    probe = raw_name or slug_words
    if not probe:
        return None

    probe_folded = fold_diacritics(probe)
    slug_folded = fold_diacritics(slug_words)
    if _MAJOR_EXCLUDE_RE.search(probe_folded) or (
        slug_folded and _MAJOR_EXCLUDE_RE.search(slug_folded)
    ):
        return None
    name_is_major = bool(raw_name and _MAJOR_NAME_RE.search(fold_diacritics(raw_name)))
    slug_is_major = bool(slug_folded and _MAJOR_NAME_RE.search(slug_folded))
    if not (name_is_major or slug_is_major):
        return None

    base_name = raw_name if name_is_major else slug_words
    stage_order = 4
    is_preliminary = False
    stage_label = ""

    target = raw_name if name_is_major else slug_words
    matched = _match_major_stage_suffix(target)
    if matched is not None:
        base_name, stage_order, is_preliminary, stage_label = matched
    elif name_is_major and slug_words:
        # 名称未带赛段后缀时，尝试从 URL slug 补识别赛段角色（保留干净展示名）
        slug_matched = _match_major_stage_suffix(slug_words)
        if slug_matched is not None:
            _, stage_order, is_preliminary, stage_label = slug_matched

    base_slug = _MAJOR_SLUG_SUFFIX_RE.sub("", raw_slug) if raw_slug else ""
    key_source = base_name or base_slug.replace("-", " ")
    base_key = normalize_event_key(key_source)
    if not base_key:
        return None

    return {
        "base_name": base_name or raw_name or base_slug,
        "base_key": base_key,
        "base_slug": base_slug,
        "stage_label": stage_label,
        "stage_order": stage_order,
        "is_preliminary": is_preliminary,
    }


def major_base_key(name: str, slug: str = "") -> str | None:
    """返回 Valve CS Major 赛事的统一归并键；非 Major 返回 None。"""
    info = parse_major_stage_info(name, slug)
    return str(info["base_key"]) if info else None


def _ordinal_day(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        return f"{day}th"
    return f"{day}{({1: 'st', 2: 'nd', 3: 'rd'}).get(day % 10, 'th')}"


def _fmt_unix_date(ms: int) -> str:
    if ms <= 0:
        return ""
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return f"{dt.strftime('%b')} {_ordinal_day(dt.day)} {dt.year}"


def format_date_span(start_text: str, end_text: str) -> str:
    """合并起止日期文本；若起止年份相同则省略起始端重复年份。"""
    st = norm_ws(start_text)
    et = norm_ws(end_text)
    if not st or not et:
        return st or et
    if st == et:
        return et
    ms = _YEAR_TAIL_RE.search(st)
    me = _YEAR_TAIL_RE.search(et)
    if ms and me and ms.group(1) == me.group(1):
        st = st[: ms.start()].strip()
    return f"{st} - {et}"


def _split_date_endpoints(date_text: str) -> tuple[str, str]:
    clean = norm_ws(date_text)
    if not clean:
        return "", ""
    parts = [p.strip() for p in _DATE_SPLIT_RE.split(clean, maxsplit=1) if p.strip()]
    if len(parts) == 2:
        left, right = parts[0], parts[1]
        if right and right[0].isdigit():
            m_month = re.match(r"^([A-Za-z]+)\s+", left)
            if m_month:
                right = f"{m_month.group(1)} {right}"
        return left, right
    return clean, clean


def _parse_team_count(teams_text: str) -> int | None:
    m = _INT_NUM_RE.search(teams_text or "")
    if not m:
        return None
    try:
        val = int(m.group(0).replace(",", ""))
    except ValueError:
        return None
    return val if val > 0 else None


def _merge_major_team_count(items: list[tuple[EventSummary, dict[str, Any]]]) -> str:
    """合并同一届 Major 跨赛段的去重总队伍数（例如 Stage 1/2/3 + Playoffs = 32）。

    标准 CS Major 瑞士轮每阶段 16 队且晋级半数（8 队）进入下一阶段，纯 Playoffs（8 队）不新增队伍。
    若任一卡片已标出全届总数（如 32 / 24），取不低于单卡最大值的准确总队数。
    """
    parsed: list[tuple[int, bool, str, int]] = []
    for ev, info in items:
        cnt = _parse_team_count(ev.teams)
        if cnt is not None:
            parsed.append(
                (
                    int(info["stage_order"]),
                    bool(info["is_preliminary"]),
                    str(info.get("stage_label") or "").lower(),
                    cnt,
                )
            )
    if not parsed:
        return ""

    max_single = max(cnt for _, _, _, cnt in parsed)
    orders_present = {order for order, _, _, _ in parsed}

    # 按赛段序号去重，识别参与瑞士轮进队的独立赛段
    swiss_stage_counts: list[int] = []
    seen_orders: set[int] = set()
    for order, is_prelim, label, cnt in sorted(parsed, key=lambda x: (x[0], -x[3])):
        if order in seen_orders:
            continue
        seen_orders.add(order)
        if is_prelim:
            swiss_stage_counts.append(cnt)
        else:
            # 终局卡片若包含瑞士轮（如 Stage 3 & Playoffs 16 队，或无独立 Stage 3 时主赛事为 16 队）
            is_combined_swiss = (
                "stage 3" in label
                or "stage 2" in label
                or (cnt == 16 and 3 not in orders_present and bool(orders_present & {1, 2}))
            )
            if is_combined_swiss:
                swiss_stage_counts.append(cnt)

    if len(swiss_stage_counts) >= 2:
        total = swiss_stage_counts[0]
        for cnt in swiss_stage_counts[1:]:
            total += cnt // 2 if cnt >= 8 else cnt
        return str(max(total, max_single))

    return str(max_single)


def _merge_major_date_text(
    items: list[tuple[EventSummary, dict[str, Any]]],
    start_unix: int,
    end_unix: int,
    fallback: str,
) -> str:
    starts = [e for e, _ in items if e.start_unix > 0]
    ends = [e for e, _ in items if (e.end_unix or e.start_unix) > 0]

    if starts:
        earliest_ev = min(starts, key=lambda e: e.start_unix)
    else:
        earliest_ev = min(items, key=lambda pair: int(pair[1]["stage_order"]))[0]

    if ends:
        latest_ev = max(ends, key=lambda e: e.end_unix or e.start_unix)
    else:
        latest_ev = max(items, key=lambda pair: int(pair[1]["stage_order"]))[0]

    start_part, _ = _split_date_endpoints(earliest_ev.date_text)
    _, end_part = _split_date_endpoints(latest_ev.date_text)

    if not start_part and start_unix > 0:
        start_part = _fmt_unix_date(start_unix)
    if not end_part and end_unix > 0:
        end_part = _fmt_unix_date(end_unix)

    merged = format_date_span(start_part, end_part)
    return merged or fallback


def _is_cash_prize(prize: str) -> bool:
    p = norm_ws(prize)
    if not p:
        return False
    return "$" in p or "€" in p or "£" in p or bool(re.search(r"\d[\d,]*", p))


def merge_major_events(events: list[EventSummary]) -> list[EventSummary]:
    """将同一届 Valve CS Major 的多个赛段卡片合并为单个总赛事。

    合并规则：
    - 代表条目优先取终局 / 主赛事页（``event_id`` / ``slug`` / 奖金 / Logo）；
    - 起止时间戳与 ``date_text`` 取跨赛段完整时间跨度；
    - ``teams`` 合并为整届去重参赛总队数（如 32 队，而非仅保留 Playoffs 的 8 队）。
    """
    groups: dict[str, list[tuple[EventSummary, dict[str, Any]]]] = {}
    order_slots: list[tuple[str, Any]] = []

    for ev in events:
        info = parse_major_stage_info(ev.name, ev.slug)
        if info is None:
            order_slots.append(("single", ev))
            continue
        key = str(info["base_key"])
        if key not in groups:
            groups[key] = []
            order_slots.append(("major", key))
        groups[key].append((ev, info))

    merged: list[EventSummary] = []
    for kind, payload in order_slots:
        if kind == "single":
            merged.append(payload)
            continue

        items = groups[payload]
        if len(items) == 1:
            ev, info = items[0]
            if info["stage_label"] and info["base_name"] != ev.name:
                merged.append(
                    EventSummary(
                        event_id=ev.event_id,
                        name=str(info["base_name"]),
                        slug=ev.slug,
                        start_unix=ev.start_unix,
                        end_unix=ev.end_unix,
                        date_text=ev.date_text,
                        teams=ev.teams,
                        prize=ev.prize,
                        location=ev.location,
                        logo_url=ev.logo_url,
                        featured=ev.featured,
                        status=ev.status,
                    )
                )
            else:
                merged.append(ev)
            continue

        primary_ev, primary_info = max(
            items,
            key=lambda pair: (
                0 if pair[1]["is_preliminary"] else 1,
                int(pair[1]["stage_order"]),
                pair[0].end_unix or pair[0].start_unix,
            ),
        )
        starts = [e.start_unix for e, _ in items if e.start_unix > 0]
        ends = [
            e.end_unix or e.start_unix
            for e, _ in items
            if (e.end_unix or e.start_unix) > 0
        ]
        start_unix = min(starts) if starts else primary_ev.start_unix
        end_unix = max(ends) if ends else primary_ev.end_unix
        date_text = _merge_major_date_text(items, start_unix, end_unix, primary_ev.date_text)
        teams = _merge_major_team_count(items)
        location = primary_ev.location or next((e.location for e, _ in items if e.location), "")
        prize = (
            primary_ev.prize
            if _is_cash_prize(primary_ev.prize)
            else next(
                (e.prize for e, _ in items if _is_cash_prize(e.prize)),
                primary_ev.prize or next((e.prize for e, _ in items if e.prize), ""),
            )
        )
        logo_url = primary_ev.logo_url or next((e.logo_url for e, _ in items if e.logo_url), None)
        featured = any(e.featured for e, _ in items)
        status = primary_ev.status or next((e.status for e, _ in items if e.status), "")

        merged.append(
            EventSummary(
                event_id=primary_ev.event_id,
                name=str(primary_info["base_name"]),
                slug=primary_ev.slug,
                start_unix=start_unix,
                end_unix=end_unix,
                date_text=date_text,
                teams=teams,
                prize=prize,
                location=location,
                logo_url=logo_url,
                featured=featured,
                status=status,
            )
        )

    return merged


# ————————————————————————— Matchup DTO（瑞士轮 / 淘汰赛共用） —————————————————————————


def _slot_team(
    ts: dict[str, Any] | None,
    *,
    day_logos: dict[str, str] | None = None,
) -> TeamRef:
    ts = ts if isinstance(ts, dict) else {}
    ty = str(ts.get("type") or "").split(".")[-1]
    if ty in ("FixedTeam", "Known") or "name" in ts or "team" in ts:
        tm = ts.get("team") if isinstance(ts.get("team"), dict) else ts
        name = norm_ws(str(tm.get("name") or ""))
        raw_tid = tm.get("id") or tm.get("teamId") or ts.get("teamId")
        tid = (
            str(int(raw_tid))
            if isinstance(raw_tid, (int, float)) and not isinstance(raw_tid, bool)
            else (str(raw_tid).strip() if raw_tid else "")
        )
        tl = (
            tm.get("teamLogo")
            if isinstance(tm.get("teamLogo"), dict)
            else (tm.get("logo") if isinstance(tm.get("logo"), dict) else {})
        )
        day_url: str | None = None
        night_url: str | None = None
        if isinstance(tl, dict):
            day_url = safe_href(str(tl.get("dayLogoURL") or "")) or None
            night_url = safe_href(str(tl.get("nightLogoURL") or "")) or None
            logo = day_url or night_url
        elif isinstance(tl, str):
            logo = safe_href(tl) or None
        else:
            logo = None

        if day_logos is not None and name and day_url:
            day_logos[name.casefold()] = day_url

        raw_rank = tm.get("ranking")
        ranking = int(raw_rank) if isinstance(raw_rank, int) and not isinstance(raw_rank, bool) else None
        return TeamRef(
            name=name,
            team_id=tid,
            logo_url=logo,
            ranking=ranking,
            team_key=team_key(name) if name else "",
        )

    if ty == "OneOf":
        cands = ts.get("candidates")
        cand_names = (
            [norm_ws(str((c or {}).get("name") or "")) for c in cands if isinstance(c, dict)]
            if isinstance(cands, list)
            else []
        )
        cand_names = [n for n in cand_names if n]
        if cand_names:
            return TeamRef(desc=" / ".join(cand_names))

    return TeamRef(desc=norm_ws(str(ts.get("description") or "")))


def _coerce_score(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    raw = str(val).strip()
    if raw.isdigit():
        return int(raw)
    return None


def _extract_matchup_score(
    mu: dict[str, Any],
    live: bool,
    *,
    best_of: int = 0,
    has_result_id: bool = False,
) -> tuple[int | None, int | None, str | None, bool]:
    """提取单场对阵比分、胜者及完赛标记，防止 ``0-0`` 或进行中的 ``1-0`` 被误判为已完赛。"""
    result = mu.get("result")
    result = result if isinstance(result, dict) else None
    ms = (result.get("matchScore") if result else None) or mu.get("score")
    ms = ms if isinstance(ms, dict) else None
    if ms is None:
        return None, None, None, False

    s1 = _coerce_score(ms.get("team1Score"))
    s2 = _coerce_score(ms.get("team2Score"))
    if s1 is None and s2 is None:
        return None, None, None, False

    if live:
        return s1, s2, None, False

    t1_win = ms.get("team1Winner")
    if t1_win is not None:
        winner: str | None = "team1" if bool(t1_win) else "team2"
    elif s1 is not None and s2 is not None and s1 != s2:
        winner = "team1" if s1 > s2 else "team2"
    else:
        winner = None

    # 0-0 或平分且无显式结果 ID / team1Winner 时视为未完赛
    if s1 == 0 and s2 == 0 and not has_result_id and t1_win is None:
        return s1, s2, None, False
    if winner is None and not has_result_id:
        return s1, s2, None, False

    # BO3/BO5 检查是否达到系列赛胜场门槛（防 live_ids 未传入时把 1-0 进行中场误标为完赛）
    if best_of >= 3 and s1 is not None and s2 is not None and not has_result_id:
        need = best_of // 2 + 1
        if max(s1, s2) < need:
            return s1, s2, None, False

    return s1, s2, winner, True


def _matchup(
    mu: dict[str, Any] | None,
    live_ids: set[str],
    *,
    day_logos: dict[str, str] | None = None,
) -> BracketMatch:
    mu = mu if isinstance(mu, dict) else {}
    match = mu.get("match")
    match = match if isinstance(match, dict) else {}
    ref = mu.get("ref")
    ref = ref if isinstance(ref, dict) else {}

    t1 = _slot_team(mu.get("team1"), day_logos=day_logos)
    t2 = _slot_team(mu.get("team2"), day_logos=day_logos)

    raw_mid = match.get("matchId")
    if raw_mid is None:
        raw_mid = ref.get("matchId")
        if isinstance(raw_mid, dict):
            raw_mid = raw_mid.get("matchId")
    mid = (
        str(int(raw_mid))
        if isinstance(raw_mid, (int, float)) and not isinstance(raw_mid, bool)
        else (str(raw_mid).strip() if raw_mid else None)
    )
    purl = str(match.get("matchPageURL") or "").strip()
    url = safe_href(purl) if purl else (f"{HLTV_BASE}/matches/{mid}/x" if mid else "")
    start = safe_ts_ms(match.get("startTime"))
    try:
        bo = int(match.get("numberOfMaps") or 0)
    except (TypeError, ValueError):
        bo = 0

    live = bool(mid and mid in live_ids)
    has_result_id = bool(ref.get("resultId"))
    s1, s2, winner, finished = _extract_matchup_score(
        mu, live, best_of=bo, has_result_id=has_result_id
    )
    return BracketMatch(
        match_id=mid,
        url=url,
        start_unix=start,
        best_of=bo,
        team1=t1,
        team2=t2,
        score1=s1,
        score2=s2,
        winner=winner,
        finished=finished,
        live=live,
    )


# ————————————————————————— 瑞士轮解析与独立页队标升级 —————————————————————————


def _swiss_cluster_team(node: Node) -> TeamRef:
    """晋级 / 淘汰块或分组池中的单支战队节点（仅有队标 img，取浅底最优变体）。"""
    best: str | None = None
    best_rank = 99
    title = ""
    for img in node.css("img"):
        if _is_flag_img(img):
            continue
        url = _img_src(img)
        if not url or "teamlogo/" not in url:
            continue
        rank = logo_variant_rank(img.attributes.get("class") or "")
        if rank < best_rank:
            best, best_rank = url, rank
            title = norm_ws(img.attributes.get("title") or img.attributes.get("alt") or "")
    return TeamRef(
        name=title,
        logo_url=best,
        team_key=team_key(title) if title else "",
    )


def parse_swiss(
    html_or_tree: Html,
    live_ids: set[str] | None = None,
    *,
    day_logos: dict[str, str] | None = None,
) -> SwissGroup | None:
    """解析 ``.swiss-visual-container`` 为 :class:`SwissGroup`。"""
    t = to_tree(html_or_tree)
    live_set = live_ids or set()
    cont = t.css_first(".swiss-visual-container")
    if cont is None:
        return None

    stage = SwissGroup()
    for col in cont.css(".swiss-visual-column"):
        classes = (col.attributes.get("class") or "").split()
        status = next((c for c in ("finished", "active", "upcoming") if c in classes), "upcoming")
        column = SwissColumn(status=status)

        for w in col.css(".swiss-visual-matchups-wrapper"):
            wc = (w.attributes.get("class") or "").lower()
            kind = (
                "advanced"
                if "advanced" in wc
                else "eliminated"
                if "eliminated" in wc
                else "normal"
            )
            titles = [txt(x) for x in w.css(".swiss-visual-matchups-title") if txt(x)]
            record = " / ".join(dict.fromkeys(titles))
            rec = SwissRecord(record=record, kind=kind)
            pool_slots: list[TeamRef] = []

            for m in w.css(".swiss-visual-matchup"):
                raw = m.attributes.get("data-match-details-popup-json")
                if raw:
                    try:
                        data = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(data, dict):
                        continue
                    if "team1" in data or "team2" in data:
                        matchup = _matchup(data, live_set, day_logos=day_logos)
                    else:
                        ref = data.get("ref")
                        ref = ref if isinstance(ref, dict) else {}
                        raw_mid = ref.get("matchId")
                        if isinstance(raw_mid, dict):
                            raw_mid = raw_mid.get("matchId")
                        mid = (
                            str(int(raw_mid))
                            if isinstance(raw_mid, (int, float))
                            and not isinstance(raw_mid, bool)
                            else (str(raw_mid).strip() if raw_mid else None)
                        )
                        match = data.get("match")
                        match = match if isinstance(match, dict) else {}
                        start = safe_ts_ms(match.get("startTime"))
                        try:
                            bo = int(match.get("numberOfMaps") or 0)
                        except (TypeError, ValueError):
                            bo = 0
                        teams = [_swiss_cluster_team(s) for s in m.css(".swiss-visual-team")[:2]]
                        while len(teams) < 2:
                            teams.append(TeamRef())
                        purl = str(match.get("matchPageURL") or "").strip()
                        url = safe_href(purl) if purl else (f"{HLTV_BASE}/matches/{mid}/x" if mid else "")
                        live = bool(mid and mid in live_set)
                        has_result_id = bool(ref.get("resultId"))
                        s1, s2, winner, finished = _extract_matchup_score(
                            data, live, best_of=bo, has_result_id=has_result_id
                        )
                        matchup = BracketMatch(
                            match_id=mid,
                            url=url,
                            start_unix=start,
                            best_of=bo,
                            team1=teams[0],
                            team2=teams[1],
                            score1=s1,
                            score2=s2,
                            winner=winner,
                            finished=finished,
                            live=live,
                        )
                    rec.matchups.append(matchup)
                else:
                    pool_slots.extend(
                        _swiss_cluster_team(s) for s in m.css(".swiss-visual-team")[:2]
                    )

            for tw in w.css(".swiss-matchups-team-wrapper .swiss-visual-team"):
                st = _swiss_cluster_team(tw)
                if st.logo_url or st.name:
                    rec.teams.append(st)

            if kind == "normal" and not rec.matchups and pool_slots:
                rec.teams = pool_slots
            if rec.matchups or rec.teams:
                column.records.append(rec)

        if column.records:
            stage.columns.append(column)

    return stage if stage.columns else None


def _collect_page_day_logos(t: HTMLParser) -> dict[str, tuple[int, str]]:
    """扫描页面上的非瑞士轮单变体 ``teamlogo/`` 图片，提取最适合浅色背景的队标映射。"""
    best: dict[str, tuple[int, str]] = {}
    for img in t.css("img"):
        if _is_flag_img(img):
            continue
        url = _img_src(img)
        if not url or "teamlogo/" not in url:
            continue
        title = norm_ws(img.attributes.get("title") or img.attributes.get("alt") or "")
        if not title:
            continue
        cls = (img.attributes.get("class") or "").lower()
        # 瑞士轮簇内单变体白队标记为最低优先级，避免覆盖真正的 day-only / 非白队标
        if "swiss-visual-team-logo" in cls and "day-only" not in cls:
            rank = 3
        else:
            rank = logo_variant_rank(cls)
        key = title.casefold()
        prev = best.get(key)
        if prev is None or rank < prev[0]:
            best[key] = (rank, url)
    return best


def _fill_cluster_logos(
    swiss: SwissGroup | None,
    brackets: list[Bracket],
    page_tree: HTMLParser | None = None,
    *,
    day_logos: dict[str, str] | None = None,
) -> None:
    """将瑞士轮晋级/淘汰带、分组池及新格式对阵里的单变体白队标升级为浅底可见版。

    无论页面是否存在淘汰赛对阵树（``brackets == []``，如 Major Stage 1 / Stage 2 独立瑞士轮页），
    都执行队标升级：依次汇总 ``dayLogoURL``、页面 ``day-only`` 队标与对阵队标并覆盖单变体白标。
    """
    if swiss is None:
        return

    # key -> (rank, url): 0 = dayLogoURL / day-only, 1 = 非白通用队标, 2 = night-only
    best: dict[str, tuple[int, str]] = {}

    def _offer(name: str, url: str | None, rank: int) -> None:
        if not name or not url:
            return
        key = name.casefold()
        prev = best.get(key)
        if prev is None or rank < prev[0]:
            best[key] = (rank, url)

    if page_tree is not None:
        for key, (rank, url) in _collect_page_day_logos(page_tree).items():
            if rank <= 1:
                best[key] = (rank, url)

    if day_logos:
        for key, url in day_logos.items():
            _offer(key, url, 0)

    def _collect_matchup(mu: BracketMatch) -> None:
        for tm in (mu.team1, mu.team2):
            if tm.name and tm.logo_url:
                _offer(tm.name, tm.logo_url, 1)

    for col in swiss.columns:
        for rec in col.records:
            for mu in rec.matchups:
                _collect_matchup(mu)

    for bracket in brackets:
        for rnd in bracket.all_rounds():
            for mu in rnd.matchups:
                _collect_matchup(mu)

    if not best:
        return

    for col in swiss.columns:
        for rec in col.records:
            for tm in rec.teams:
                if not tm.name:
                    continue
                cand = best.get(tm.name.casefold())
                if cand is not None:
                    tm.logo_url = cand[1]
            for mu in rec.matchups:
                for tm in (mu.team1, mu.team2):
                    if not tm.name:
                        continue
                    cand = best.get(tm.name.casefold())
                    # 仅在找到更高优先级浅底队标（rank 0: dayLogoURL / day-only）或原队标缺失时升级
                    if cand is not None and (cand[0] == 0 or not tm.logo_url):
                        tm.logo_url = cand[1]


# ————————————————————————— 淘汰赛（Bracket JSON，兼容 GSL / 双败 / 单败） —————————————————————————

_CN_ROUND: dict[str, str] = {
    "grand final": "总决赛",
    "grandfinal": "总决赛",
    "final": "决赛",
    "semi-finals": "半决赛",
    "semifinals": "半决赛",
    "semi finals": "半决赛",
    "quarter-finals": "八强赛",
    "quarterfinals": "八强赛",
    "quarter finals": "八强赛",
    "round of 16": "十六强",
    "round of 32": "三十二强",
    "round of 8": "八强赛",
    "opening round": "首轮",
    "opening matches": "首轮",
    "winners match": "胜者组决赛",
    "winners final": "胜者组决赛",
    "elimination match": "败者组淘汰赛",
    "decider match": "决胜赛",
    "consolidation final": "季军赛",
    "lower final": "败者组决赛",
    "lower semis": "败者组半决赛",
    "upper final": "胜者组决赛",
    "upper semifinals": "胜者组半决赛",
    "upper quarterfinals": "胜者组八强",
    "elimination round": "淘汰轮",
}


def _pretty_round(raw: str) -> str:
    """将 slotId 前缀或 roundName 转为中文轮次名。"""
    cleaned = (raw or "").strip()
    if cleaned.lower() in _CN_ROUND:
        return _CN_ROUND[cleaned.lower()]
    s = re.sub(r"\d+$", "", cleaned).strip()
    s = re.sub(r"Match$", "", s).strip()
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"(?<=[A-Za-z])(?=\d)", " ", s)
    key = re.sub(r"\s+", " ", s.lower()).strip()
    if key in _CN_ROUND:
        return _CN_ROUND[key]
    return s.title() if s else "对阵"


def _norm_stage(s: str) -> str:
    """归一化英文阶段名（用于与 ``/matches`` 的 ``.match-stage`` 对齐）。"""
    cleaned = re.sub(r"[^a-z]", "", (s or "").lower())
    if cleaned.startswith("match"):
        cleaned = cleaned[len("match") :]
    return cleaned[:-1] if cleaned.endswith("s") else cleaned


def _bo_int(s: str) -> int:
    m = re.search(r"\d+", s or "")
    return int(m.group(0)) if m else 0


def _extract_slots(rnd: dict[str, Any]) -> list[dict[str, Any]]:
    """提取轮次中的 slot 列表，兼容历史 ``slots`` 数组与新版平铺 ``slot1``, ``slot2``..."""
    if not isinstance(rnd, dict):
        return []
    raw_slots = rnd.get("slots")
    if isinstance(raw_slots, list):
        return [s for s in raw_slots if isinstance(s, dict)]

    slot_keys = [k for k in rnd if re.match(r"^slot\d+$", k, re.IGNORECASE)]
    if slot_keys:

        def _slot_sort_key(k: str) -> int:
            m = re.search(r"\d+", k)
            return int(m.group(0)) if m else 0

        slot_keys.sort(key=_slot_sort_key)
        return [rnd[k] for k in slot_keys if isinstance(rnd[k], dict)]

    slots: list[dict[str, Any]] = []
    for v in rnd.values():
        if isinstance(v, dict) and ("matchup" in v or "slotId" in v):
            slots.append(v)
    return slots


def _extract_round_name(rnd: dict[str, Any]) -> str:
    """提取轮次名称，兼容 ``roundName`` 为 dict (``{"name": ...}``) 或 str。"""
    if not isinstance(rnd, dict):
        return ""
    rn = rnd.get("roundName")
    if isinstance(rn, dict):
        return str(rn.get("name") or rn.get("shortName") or "")
    if isinstance(rn, str):
        return rn
    return ""


def _round_from_slots(
    slots: list[dict[str, Any]],
    name_hint: str,
    live_ids: set[str],
    *,
    day_logos: dict[str, str] | None = None,
) -> BracketRound:
    matchups: list[BracketMatch] = []
    for s in slots or []:
        if not isinstance(s, dict):
            continue
        mu = s.get("matchup")
        if mu is None:
            continue
        matchups.append(_matchup(mu, live_ids, day_logos=day_logos))
    ids = [
        str((s.get("slotId") or {}).get("id") or "")
        for s in (slots or [])
        if isinstance(s, dict)
    ]
    raw = name_hint or (ids[0] if ids else "")
    label = _pretty_round(raw) if raw else "对阵"
    return BracketRound(name=label, matchups=matchups, stage=_norm_stage(raw))


_DE_ORDER: tuple[tuple[str, str, str], ...] = (
    ("openingMatches", "u", "首轮"),
    ("openingRound", "u", "首轮"),
    ("upperRound1", "u", "胜者组首轮"),
    ("upperQuarterfinals", "u", "胜者组八强"),
    ("upperSemifinals", "u", "胜者组半决赛"),
    ("winnersMatch", "u", "胜者组决赛"),
    ("upperFinal", "u", "胜者组决赛"),
    ("eliminationMatch", "l", "败者组淘汰赛"),
    ("lowerRound1", "l", "败者组第一轮"),
    ("lowerRound2", "l", "败者组第二轮"),
    ("lowerRound3", "l", "败者组第三轮"),
    ("lowerSemis", "l", "败者组半决赛"),
    ("lowerFinal", "l", "败者组决赛"),
    ("deciderMatch", "f", "决胜赛"),
    ("consolidationFinal", "f", "季军赛"),
    ("grandFinal", "f", "总决赛"),
)


def _bracket_from_json(
    j: dict[str, Any],
    live_ids: set[str],
    *,
    day_logos: dict[str, str] | None = None,
) -> Bracket | None:
    kind_type = str(j.get("type") or "").split(".")[-1]
    name = norm_ws(str(j.get("name") or ""))

    if "SingleElimination" in kind_type:
        upper: list[BracketRound] = []
        for rnd in j.get("rounds") or []:
            if not isinstance(rnd, dict):
                continue
            slots = _extract_slots(rnd)
            hint = _extract_round_name(rnd)
            br = _round_from_slots(slots, hint, live_ids, day_logos=day_logos)
            if br.matchups:
                upper.append(br)
        return Bracket(kind="single", name=name or "Playoffs", upper=upper) if upper else None

    up: list[BracketRound] = []
    lo: list[BracketRound] = []
    fi: list[BracketRound] = []
    used: set[str] = set()

    for key, grp, cn in _DE_ORDER:
        rnd = j.get(key)
        if not isinstance(rnd, dict):
            continue
        used.add(key)
        slots = _extract_slots(rnd)
        hint = _extract_round_name(rnd) or key
        br = _round_from_slots(slots, hint, live_ids, day_logos=day_logos)
        br.name = cn
        if not br.stage:
            br.stage = _norm_stage(key)
        if not br.matchups:
            continue
        (up if grp == "u" else lo if grp == "l" else fi).append(br)

    for key, val in j.items():
        if key in used or not isinstance(val, dict):
            continue
        slots = _extract_slots(val)
        if not slots:
            continue
        hint = _extract_round_name(val) or key
        br = _round_from_slots(slots, hint, live_ids, day_logos=day_logos)
        if not br.matchups:
            continue
        kl = key.lower()
        if kl.startswith(("upper", "opening", "winner")):
            up.append(br)
        elif kl.startswith(("lower", "elimination", "loser")):
            lo.append(br)
        else:
            fi.append(br)

    if up or lo or fi:
        return Bracket(
            kind="double",
            name=name or "Double Elimination",
            upper=up,
            lower=lo,
            finals=fi,
        )
    return None


def parse_brackets(
    html_or_tree: Html,
    live_ids: set[str] | None = None,
    *,
    day_logos: dict[str, str] | None = None,
) -> list[Bracket]:
    """解析页面上全部 ``.slotted-bracket-placeholder`` 淘汰赛 / GSL 对阵树。"""
    t = to_tree(html_or_tree)
    live_set = live_ids or set()
    out: list[Bracket] = []
    for ph in t.css(".slotted-bracket-placeholder"):
        raw = ph.attributes.get("data-slotted-bracket-json")
        if not raw:
            continue
        try:
            j = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(j, dict):
            continue
        bracket = _bracket_from_json(j, live_set, day_logos=day_logos)
        if bracket is not None:
            out.append(bracket)
    return out


# ————————————————————————— 循环赛积分表（兜底） —————————————————————————


def parse_groups(html_or_tree: Html) -> list[GroupStanding]:
    """解析 ``.groups-container .group`` 小组循环赛积分表（自动跳过瑞士轮容器）。"""
    t = to_tree(html_or_tree)
    cont = t.css_first(".groups-container")
    if cont is None:
        return []

    out: list[GroupStanding] = []
    for g in cont.css(".group"):
        if "swiss-mode" in (g.attributes.get("class") or "").lower():
            continue
        tbl = g.css_first("table")
        if tbl is None:
            continue
        trs = tbl.css("tr")
        if len(trs) < 2:
            continue
        header = [txt(c) for c in trs[0].css("td, th")]
        name = header[0] if header else txt(g.css_first(".group-name"))
        rows: list[dict[str, Any]] = []
        for tr in trs[1:]:
            cells = tr.css("td")
            if not cells:
                continue
            tname = txt(tr.css_first(".team-name, .teamName, .team")) or txt(cells[0])
            logo: str | None = None
            best_rank = 99
            for img in tr.css("img"):
                if _is_flag_img(img):
                    continue
                u = _img_src(img)
                if not u or "teamlogo/" not in u:
                    continue
                rank = logo_variant_rank(img.attributes.get("class") or "")
                if rank < best_rank:
                    logo, best_rank = u, rank
            vals = [txt(c) for c in cells[1:]]
            if tname:
                rows.append({"rank": len(rows) + 1, "name": tname, "logo": logo, "cells": vals})
        if rows:
            out.append(GroupStanding(name=name or "Group", header=header, rows=rows))
    return out


# ————————————————————————— 赛事元信息与 /matches 排期回填 —————————————————————————


def event_meta(t: HTMLParser) -> dict[str, Any]:
    """提取 HLTV 赛事详情页头部元信息（名称 / 日期 / 奖金 / 地点 / 状态 / Logo）。"""
    name = txt(t.css_first(".event-hub-title"))
    date_text = ""
    for e in t.css(".eventdate"):
        tx = txt(e)
        if re.search(r"\d", tx) and tx.lower() != "date":
            date_text = tx
            break

    prize = txt(t.css_first(".prizepool.text-ellipsis"))
    if not prize or "prize pool" in prize.lower():
        prize = ""
        for e in t.css(".prizepool"):
            tx = txt(e)
            if ("$" in tx or tx.replace(",", "").isdigit()) and "prize pool" not in tx.lower():
                prize = tx
                break

    location = txt(t.css_first(".location .text-ellipsis")) or txt(t.css_first(".event-location"))
    status = txt(t.css_first(".event-hub-indicator"))
    logo_url = pick_logo(t, "eventlogo", name, allow_fallback=True)
    return {
        "name": name,
        "date_text": date_text,
        "prize": prize,
        "location": location,
        "status": status,
        "logo_url": logo_url,
    }


@dataclass(frozen=True)
class _SchedEntry:
    start: int
    bo: int
    stage: str
    teams: frozenset[str]
    match_id: str = ""


def _event_match_index(matches_html: Html, event_id: str) -> list[_SchedEntry]:
    t = to_tree(matches_html)
    if is_cloudflare_page(matches_html, t):
        return []

    by_id: dict[str, _SchedEntry] = {}
    for c in t.css(".match"):
        evd = c.css_first("[data-event-id]")
        if evd is None or evd.attributes.get("data-event-id") != event_id:
            continue
        a = c.css_first("a[href*='/matches/']")
        mid = _extract_match_id(a.attributes.get("href") or "") if a is not None else None
        if not mid or mid in by_id:
            continue
        mt = c.css_first(".match-time")
        start = safe_ts_ms(mt.attributes.get("data-unix")) if mt is not None else 0
        bo = _bo_int(txt(c.css_first(".match-meta")))
        stage = _norm_stage(txt(c.css_first(".match-stage")))
        t_names = [n for n in (txt(x).casefold() for x in c.css(".match-teamname")) if n]
        by_id[mid] = _SchedEntry(
            match_id=mid,
            start=start,
            bo=bo,
            stage=stage,
            teams=frozenset(t_names),
        )
    return list(by_id.values())


def _enrich_swiss_schedule(swiss: SwissGroup | None, entries: list[_SchedEntry]) -> None:
    if swiss is None or not entries:
        return
    by_id = {entry.match_id: entry for entry in entries if entry.match_id}
    for col in swiss.columns:
        for rec in col.records:
            for mu in rec.matchups:
                entry = by_id.get(mu.match_id or "")
                if entry is None:
                    continue
                if entry.start and not mu.start_unix:
                    mu.start_unix = entry.start
                if entry.bo:
                    mu.best_of = entry.bo


def _enrich_bracket_schedule(brackets: list[Bracket], entries: list[_SchedEntry]) -> None:
    if not brackets or not entries:
        return
    by_pair = {e.teams: e for e in entries if len(e.teams) == 2}
    by_stage: dict[str, list[_SchedEntry]] = {}
    for e in entries:
        by_stage.setdefault(e.stage, []).append(e)
    for grp in by_stage.values():
        grp.sort(key=lambda e: (e.start == 0, e.start))

    def _apply(mu: BracketMatch, e: _SchedEntry) -> None:
        if e.start and not mu.start_unix:
            mu.start_unix = e.start
        if e.bo:
            mu.best_of = e.bo

    tree_teams: dict[int, set[str]] = {}
    pending: list[tuple[Bracket, BracketRound, BracketMatch]] = []
    for b in brackets:
        b_names = tree_teams.setdefault(id(b), set())
        for rnd in b.all_rounds():
            for mu in rnd.matchups:
                b_names.update(tm.name.casefold() for tm in (mu.team1, mu.team2) if tm.known)
                has_t1 = mu.team1.known
                has_t2 = mu.team2.known
                if has_t1 and has_t2:
                    e = by_pair.get(
                        frozenset({mu.team1.name.casefold(), mu.team2.name.casefold()})
                    )
                    if e is not None:
                        _apply(mu, e)
                        pool = by_stage.get(e.stage)
                        if pool and e in pool:
                            pool.remove(e)
                        continue
                    if rnd.requires_opponent_selection:
                        continue
                elif rnd.requires_opponent_selection and (has_t1 or has_t2):
                    continue
                pending.append((b, rnd, mu))

    stage_trees: dict[str, set[int]] = {}
    for b, rnd, _mu in pending:
        stage_trees.setdefault(rnd.stage, set()).add(id(b))

    for b, rnd, mu in pending:
        pool = by_stage.get(rnd.stage)
        if not pool:
            continue
        unique_tree = stage_trees[rnd.stage] == {id(b)}
        known = {tm.name.casefold() for tm in (mu.team1, mu.team2) if tm.known}
        chosen: _SchedEntry | None = None
        for cand in pool:
            if known and cand.teams:
                ok = known <= cand.teams
            elif cand.teams:
                homes = [tid for tid in stage_trees[rnd.stage] if cand.teams <= tree_teams[tid]]
                ok = homes == [id(b)] or unique_tree
            else:
                ok = unique_tree
            if ok:
                chosen = cand
                break
        if chosen is None:
            continue
        pool.remove(chosen)
        _apply(mu, chosen)


def _requires_opponent_selection(event_name: str) -> bool:
    """BLAST Bounty 采用每轮结束后由胜者挑对手的赛制。"""
    return "blast bounty" in (event_name or "").casefold()


def parse_event_schedule(
    html_or_tree: Html,
    event_id: str,
    live_ids: set[str] | None = None,
    *,
    matches_tree: Html | None = None,
) -> EventSchedule:
    """解析赛事总览页为 :class:`EventSchedule`（瑞士轮 / 淘汰赛 / 小组循环赛）。

    - 检测 Cloudflare 拦截页并抛出 :class:`ParseError`；
    - 独立瑞士轮页（``brackets == []``，如 Major Stage 1/2）同样执行浅底队标升级；
    - 可选传入 ``matches_tree``（``/matches`` 页面或已解析树）回填未开赛场次的排期时间与 BO。
    """
    t = to_tree(html_or_tree)
    assert_not_cloudflare(html_or_tree, t, source=f"/events/{event_id}")

    live_set = live_ids or set()
    meta = event_meta(t)
    day_logos: dict[str, str] = {}

    swiss = parse_swiss(t, live_set, day_logos=day_logos)
    brackets = parse_brackets(t, live_set, day_logos=day_logos)

    req_sel = _requires_opponent_selection(meta["name"])
    for b in brackets:
        for rnd in b.all_rounds():
            rnd.requires_opponent_selection = req_sel

    # 有实际对阵的阶段排前面，空占位阶段排后面
    brackets.sort(key=lambda b: (b.is_pending(), 0))

    # 无论是否存在淘汰赛对阵树（含独立瑞士轮页），一律升级瑞士轮浅底队标
    if swiss is not None:
        _fill_cluster_logos(swiss, brackets, t, day_logos=day_logos)

    entries = _event_match_index(matches_tree, event_id) if matches_tree is not None else []
    if brackets and entries:
        _enrich_bracket_schedule(brackets, entries)
    if swiss is not None and entries:
        _enrich_swiss_schedule(swiss, entries)

    groups = [] if swiss is not None else parse_groups(t)
    return EventSchedule(
        event_id=event_id,
        name=meta["name"],
        logo_url=meta["logo_url"],
        date_text=meta["date_text"],
        prize=meta["prize"],
        location=meta["location"],
        status=meta["status"],
        swiss=swiss,
        brackets=brackets,
        groups=groups,
    )


__all__ = [
    "Html",
    "assert_not_cloudflare",
    "event_meta",
    "featured_event_ids",
    "fold_diacritics",
    "format_date_span",
    "is_cloudflare_page",
    "logo_variant_rank",
    "major_base_key",
    "merge_major_events",
    "norm_ws",
    "normalize_event_key",
    "parse_brackets",
    "parse_event_schedule",
    "parse_events",
    "parse_groups",
    "parse_major_stage_info",
    "parse_swiss",
    "parse_whitelist",
    "pick_logo",
    "safe_href",
    "safe_ts_ms",
    "team_key",
    "to_tree",
    "txt",
]
