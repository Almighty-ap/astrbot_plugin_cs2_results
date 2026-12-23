"""HLTV RSS 资讯解析、严格 XML 校验、分类规则与 LLM 翻译输出清洗。"""

from __future__ import annotations

import email.utils
import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from core.domain.errors import ParseError
from core.domain.models import CN_TZ, NewsItem
from core.parsers.common import (
    URL_RSS_NEWS,
    HTMLParser,
    is_cloudflare_page,
    norm_ws,
    safe_href,
)

RSS_URL_DEFAULT = URL_RSS_NEWS
MEDIA_NS = "{http://search.yahoo.com/mrss/}"
ATOM_NS = "{http://www.w3.org/2005/Atom}"

TRANSLATE_PROMPT = (
    "你是 CS 电竞资讯翻译助手。请把下面的 HLTV 新闻标题和摘要翻译成自然流畅的中文，"
    "并做简要总结。\n"
    "输出格式(严格遵守):\n"
    "标题:<中文标题>\n"
    "总结:<2~3 句中文总结>\n"
    "要求:\n"
    "- 选手 ID、战队名、赛事名保留英文原文\n"
    "- 不要编造原文没有的信息\n"
    "- 不要输出任何多余内容\n\n"
    "新闻标题:{title}\n"
    "新闻摘要:{description}"
)

_BLOCK_TAG_SELECTOR = (
    "p, div, br, li, ul, ol, h1, h2, h3, h4, h5, h6, tr, td, th, blockquote, hr, section, article"
)
_HTML_DOC_PREFIX_RE = re.compile(r"^\s*(?:<!doctype\s+html\b|<html\b)", re.IGNORECASE)

# ————————————————————————— 资讯分类规则（收紧误报边界） —————————————————————————

_BENCH_RE = re.compile(
    r"\b(?:bench(?:es|ed|ing)?|moved?\s+to\s+(?:the\s+)?bench|on\s+the\s+bench|"
    r"demot(?:e|es|ed|ing)|stand-?ins?|stands?\s+in\s+for|inactive\s+(?:roster|lineup))\b",
    re.IGNORECASE,
)

_DEPART_STRONG_RE = re.compile(
    r"\b(?:parts?\s+ways(?:\s+with)?|steps?\s+down(?:\s+from)?|"
    r"becomes?\s+(?:a\s+)?free\s+agent|contract\s+expir(?:es|ed)|"
    r"terminat(?:e|es|ed)\s+(?:his|their|the)?\s*contract)\b",
    re.IGNORECASE,
)
_DEPART_VERB_RE = re.compile(
    r"\bdeparts?\b(?!\s+(?:the\s+)?(?:tournament|event|major|playoffs?|stage|competition|lan|server|early))|"
    r"\b(?:leave|leaves)\b(?!\s+(?:the\s+)?(?:tournament|event|major|playoffs?|stage|competition|"
    r"no\s+doubt|room|behind|it|us|fans|viewers|spectators|everyone|with|"
    r"for\s+(?:home|the\s+airport)))",
    re.IGNORECASE,
)
_LEFT_ROSTER_RE = re.compile(
    r"\bleft\s+(?:the\s+)?(?:roster|lineup|team|squad|org|organization|"
    r"starting\s+lineup|active\s+roster)\b",
    re.IGNORECASE,
)
_HAS_LEFT_TEAM_RE = re.compile(
    r"(?<!\bteams\s)(?<!\bplayers\s)(?<!\bspots\s)(?<!\bmatches\s)(?<!\bmaps\s)"
    r"(?<!\bdays\s)(?<!\bweeks\s)(?<!\bmonths\s)(?<!\brounds\s)(?<!\bseconds\s)"
    r"\b(?:has|have|had)\s+left\s+"
    r"(?!(?:the\s+)?(?:tournament|event|major|playoffs?|stage|competition|behind|out|over|"
    r"in|at|for|to|with|without|standing|speechless|empty|on|no)\b)"
    r"[A-Z][A-Za-z0-9.\-]{1,}"
)

_RELEASE_RE = re.compile(r"\breleas(?:e|es|ed)\b", re.IGNORECASE)
_RELEASE_NON_ORG_PREFIX_RE = re.compile(
    r"(?:\b(?:valve|hltv|esl|blast|pgl|faceit|starladder|dreamhack|perfect\s+world|"
    r"steam|counter-strike|cs2)\s+(?:has\s+|have\s+|officially\s+)?$|"
    r"\b(?:update|patch|hotfix|skins?|stickers?|case|capsule|schedule|calendar|"
    r"ranking|rankings|vrs|statement|trailer|documentary|report|video|fragmovie|"
    r"vlog|podcast|episode|article|map|collection|armory|beta|merch|jersey|"
    r"rulebook|rules)\s+(?:(?:is|was|were|has\s+been|have\s+been)\s+)?$)",
    re.IGNORECASE,
)
_RELEASE_ROSTER_OBJ_RE = re.compile(
    r"^\s+(?:(?:its|their|the|entire|full|cs2|cs:go|counter-strike|main|academy|female|fe)\s+){0,3}"
    r"(?:roster|lineup|team|squad|division|coach|head\s+coach|player|players|"
    r"duo|trio|quartet|quintet|igl|awper|rifler|core)\b",
    re.IGNORECASE,
)
_RELEASE_NON_ROSTER_OBJ_RE = re.compile(
    r"^\s+(?:(?:a|an|the|new|its|their|full|official|latest|major|first|second|cs2|cs:go|"
    r"counter-strike|202\d)\s+){0,3}"
    r"(?:game|update|patch|hotfix|beta|armory|case|capsule|stickers?|skins?|collection|"
    r"map|maps|video|trailer|documentary|vlog|movie|fragmovie|ranking|rankings|vrs|"
    r"schedule|calendar|dates|bracket|groups?|format|rulebook|rules|statement|report|"
    r"podcast|episode|interview|article|merch|jersey|highlights?|details|info|information|"
    r"numbers|stats|data|tickets?|song|music|kit|top\s+\d+)\b",
    re.IGNORECASE,
)

_SIGN_RE = re.compile(r"\b(?:re-?sign(?:s|ed|ing)?|sign(?:s|ed|ing)?)\b", re.IGNORECASE)
_SIGN_NON_ROSTER_AFTER_RE = re.compile(r"^\s+(?:of\b|up\b|session\b)", re.IGNORECASE)

_JOIN_RE = re.compile(r"\bjoin(?:s|ed)?\b", re.IGNORECASE)
_JOIN_NON_ROSTER_AFTER_RE = re.compile(
    r"^(?:\s+(?:the\s+)?(?:playoffs?|semi-?finals?|quarter-?finals?|grand\s+finals?|"
    r"finals?|stage\s*\d|main\s+event|major|event|tournament|list|club|broadcast|desk|"
    r"talent|caster|cast|group\s+stage|upper\s+bracket|lower\s+bracket)\b|"
    r".{0,45}\b(?:in|at)\s+(?:the\s+)?(?:playoffs?|semi-?finals?|quarter-?finals?|"
    r"grand\s+finals?|finals?|stage\s*\d|main\s+event|major|lan|group\s+stage|"
    r"top\s+\d|elimination|opening|legends|champions|upper\s+bracket|lower\s+bracket)\b)",
    re.IGNORECASE,
)

_ACQUIRE_RE = re.compile(
    r"\bacquir(?:e|es|ed)\b(?!\s+(?:the\s+)?(?:broadcast|media|streaming|tv|naming)?\s*"
    r"(?:rights|license|sponsorship|sponsor))",
    re.IGNORECASE,
)
_PROMOTE_RE = re.compile(
    r"\bpromot(?:e|es|ed)\b(?!\s+(?:the\s+)?(?:event|tournament|major|brand|sponsor|betting|gambling|merch))",
    re.IGNORECASE,
)
_COMPLETE_ROSTER_RE = re.compile(
    r"\b(?:completes?|finaliz(?:e|es|ed)|unveils?)\s+"
    r"(?:the\s+|their\s+|its\s+|new\s+)?(?:roster|lineup|starting\s+five)\b",
    re.IGNORECASE,
)

_RETURN_TO_ROSTER_RE = re.compile(
    r"\breturns?\s+to\s+(?:the\s+)?(?:active\s+|starting\s+|main\s+)?(?:roster|lineup|starting\s+five|squad)\b",
    re.IGNORECASE,
)
_RETURN_TO_RE = re.compile(r"\breturns?\s+to\s+([A-Za-z0-9#][A-Za-z0-9.\- ]{0,40})", re.IGNORECASE)
_RETURN_NON_PLAYER_SUBJ_RE = re.compile(
    r"\b(?:train|overpass|cache|cobblestone|tuscan|dust\s*2|mirage|inferno|nuke|ancient|"
    r"anubis|vertigo|iem|esl|blast|pgl|major|cs2?|counter-strike|valve|hltv|pro\s+league|"
    r"dreamhack|starladder|faceit|fissure|betboom|cct|yalla|thunderpick|skyesports|elisa|"
    r"draculan|season|lan|circuit|tour|event|tournament|series|map)\b",
    re.IGNORECASE,
)
_RETURN_NON_TEAM_TARGET_RE = re.compile(
    r"^(?:active\s+duty|map\s+pool|action|lan|form|winning|top\s+\d|#\d|playoffs?|"
    r"major|cs2?|counter-strike|pro\s+league|home|"
    r"the\s+(?:top|server|map|stage|spotlight|summit|active|major)|"
    r"competitive|competition|tier\s+\d|"
    r"katowice|cologne|rio|london|paris|dallas|austin|budapest|shanghai|chengdu|"
    r"sydney|melbourne|copenhagen|stockholm|antwerp|malta|lisbon|belgrade|bucharest|"
    r"astana|cluj|krakow|berlin|boston|atlanta|columbus|new\s+york|las\s+vegas|"
    r"china|brazil|europe|asia|north\s+america|australia|germany|poland|denmark|"
    r"sweden|uk|usa|france|spain|portugal|serbia|romania|kazakhstan|hungary)\b",
    re.IGNORECASE,
)

# ————————————————————————— LLM 翻译输出清洗正则 —————————————————————————

_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking|reasoning)\b[^>]*>.*?</(?:think|thinking|reasoning)>",
    re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_THINK_RE = re.compile(
    r"<(?:think|thinking|reasoning)\b[^>]*>.*$",
    re.IGNORECASE | re.DOTALL,
)
_CODE_FENCE_RE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*\n(.*?)\n\s*```\s*$", re.DOTALL)
_TITLE_LINE_RE = re.compile(
    r"^(?:[\s>*#\-•]*)(?:\*{1,2}|_{1,2})?\s*标题\s*(?:[:：]\s*(?:\*{1,2}|_{1,2})?|(?:\*{1,2}|_{1,2})\s*[:：])\s*(.+)$",
    re.MULTILINE,
)
_SUMMARY_LINE_RE = re.compile(
    r"^(?:[\s>*#\-•]*)(?:\*{1,2}|_{1,2})?\s*(?:总结|摘要)\s*(?:[:：]\s*(?:\*{1,2}|_{1,2})?|(?:\*{1,2}|_{1,2})\s*[:：])\s*([\s\S]+)$",
    re.MULTILINE,
)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _node_text(node: ET.Element, tag: str) -> str:
    element = node.find(tag)
    if element is None or element.text is None:
        return ""
    return element.text.strip()


def _clean_text(text: str) -> str:
    """安全清洗 RSS 富文本：先反转义（兼容双重转义），再经 selectolax 剥离 HTML 标签。

    相比 ``re.sub(r"<[^>]+>", ...)``，HTML5 解析器不会破坏 ``rating < 1.0 and ADR > 80``
    等字面量大小比较表达式。
    """
    if not text:
        return ""
    unescaped = str(text)
    for _ in range(3):
        nxt = html.unescape(unescaped)
        if nxt == unescaped:
            break
        unescaped = nxt

    if "<" not in unescaped:
        return norm_ws(unescaped)

    tree = HTMLParser(unescaped)
    for bad in tree.css("script, style"):
        bad.decompose()
    for blk in tree.css(_BLOCK_TAG_SELECTOR):
        if blk.parent is not None:
            blk.insert_before(" ")
            blk.insert_after(" ")
    return norm_ws(tree.text(separator=""))


clean_rss_text = _clean_text


def _parse_pub_time_utc(raw_date: str) -> datetime | None:
    """将 RFC 2822 / ISO 8601 发布时间统一规范化为带时区的 UTC ``datetime``。"""
    cleaned = norm_ws(raw_date)
    if not cleaned:
        return None
    dt: datetime | None = None
    try:
        dt = email.utils.parsedate_to_datetime(cleaned)
    except (TypeError, ValueError):
        dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_media_image(node: ET.Element) -> str:
    for tag in (f"{MEDIA_NS}content", f"{MEDIA_NS}thumbnail"):
        el = node.find(tag)
        if el is not None:
            u = safe_href(el.get("url"))
            if u:
                return u
    enc = node.find("enclosure")
    if enc is not None:
        mime = (enc.get("type") or "").lower()
        if not mime or mime.startswith("image/"):
            u = safe_href(enc.get("url"))
            if u:
                return u
    return ""


def parse_rss(xml_text: str) -> list[NewsItem]:
    """严格校验并解析 HLTV RSS（或 Atom）XML，保持源顺序输出 :class:`NewsItem`。

    对空内容、Cloudflare 拦截页、HTML 错误页或畸形 XML 均抛出 :class:`ParseError`，
    防止调用方把脏响应写入 HTTP 缓存。
    """
    if not isinstance(xml_text, str):
        raise ParseError(
            f"Expected RSS XML string, got {type(xml_text).__name__}",
            source="rss",
        )
    cleaned = xml_text.lstrip("\ufeff").strip()
    if not cleaned:
        raise ParseError("Empty RSS payload", source="rss")

    if is_cloudflare_page(cleaned):
        raise ParseError(
            "Cloudflare challenge or block page returned instead of RSS XML",
            source="rss",
            code="cloudflare_blocked",
        )

    if _HTML_DOC_PREFIX_RE.match(cleaned[:512]):
        raise ParseError("HTML document returned instead of RSS XML", source="rss")

    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise ParseError(f"Invalid RSS XML: {exc}", source="rss") from exc

    root_name = _local_tag(root.tag).lower()
    if root_name not in ("rss", "feed", "rdf"):
        raise ParseError(f"Unexpected XML root element: {root.tag!r}", source="rss")

    if root_name == "rss":
        channel = next((c for c in root if _local_tag(c.tag).lower() == "channel"), None)
        if channel is None:
            raise ParseError("RSS document missing <channel> element", source="rss")
        item_nodes = [c for c in channel if _local_tag(c.tag).lower() == "item"]
    elif root_name == "rdf":
        item_nodes = [el for el in root.iter() if _local_tag(el.tag).lower() == "item"]
    else:
        item_nodes = [c for c in root if _local_tag(c.tag).lower() == "entry"]

    items: list[NewsItem] = []
    for node in item_nodes:
        is_atom = _local_tag(node.tag).lower() == "entry"
        if is_atom:
            link_el = node.find(f"{ATOM_NS}link") or node.find("link")
            raw_link = (link_el.get("href") or "").strip() if link_el is not None else ""
            guid = (
                _node_text(node, f"{ATOM_NS}id")
                or _node_text(node, "id")
                or raw_link
            )
            raw_title = _node_text(node, f"{ATOM_NS}title") or _node_text(node, "title")
            raw_desc = (
                _node_text(node, f"{ATOM_NS}summary")
                or _node_text(node, "summary")
                or _node_text(node, f"{ATOM_NS}content")
                or _node_text(node, "content")
            )
            raw_date = (
                _node_text(node, f"{ATOM_NS}published")
                or _node_text(node, "published")
                or _node_text(node, f"{ATOM_NS}updated")
                or _node_text(node, "updated")
            )
        else:
            raw_link = _node_text(node, "link")
            guid = _node_text(node, "guid") or raw_link
            raw_title = _node_text(node, "title")
            raw_desc = _node_text(node, "description")
            raw_date = _node_text(node, "pubDate")

        if not guid:
            continue

        items.append(
            NewsItem(
                guid=guid,
                title=_clean_text(raw_title),
                description=_clean_text(raw_desc),
                link=safe_href(raw_link) or raw_link,
                image_url=_extract_media_image(node),
                pub_time=_parse_pub_time_utc(raw_date),
            )
        )
    return items


def _matches_release_departure(text: str) -> bool:
    for m in _RELEASE_RE.finditer(text):
        before = text[max(0, m.start() - 48) : m.start()]
        after = text[m.end() : m.end() + 72]
        if _RELEASE_ROSTER_OBJ_RE.match(after):
            return True
        if _RELEASE_NON_ORG_PREFIX_RE.search(before):
            continue
        if _RELEASE_NON_ROSTER_OBJ_RE.match(after):
            continue
        return True
    return False


def _matches_signing(text: str) -> bool:
    for m in _SIGN_RE.finditer(text):
        after = text[m.end() : m.end() + 24]
        if _SIGN_NON_ROSTER_AFTER_RE.match(after):
            continue
        return True
    for m in _JOIN_RE.finditer(text):
        after = text[m.end() : m.end() + 64]
        if _JOIN_NON_ROSTER_AFTER_RE.match(after):
            continue
        return True
    if _ACQUIRE_RE.search(text) or _PROMOTE_RE.search(text) or _COMPLETE_ROSTER_RE.search(text):
        return True
    if _RETURN_TO_ROSTER_RE.search(text):
        return True
    for m in _RETURN_TO_RE.finditer(text):
        before = text[max(0, m.start() - 48) : m.start()]
        target = m.group(1).strip()
        if _RETURN_NON_PLAYER_SUBJ_RE.search(before):
            continue
        if _RETURN_NON_TEAM_TARGET_RE.match(target):
            continue
        return True
    return False


def _classify_segment(text: str) -> str | None:
    if not text:
        return None
    if _BENCH_RE.search(text):
        return "下放/替补"
    if (
        _DEPART_STRONG_RE.search(text)
        or _DEPART_VERB_RE.search(text)
        or _LEFT_ROSTER_RE.search(text)
        or _HAS_LEFT_TEAM_RE.search(text)
        or _matches_release_departure(text)
    ):
        return "离队"
    if _matches_signing(text):
        return "签约/加入"
    return None


def classify_news_category(item: NewsItem | str, description: str = "") -> str:
    """对 HLTV 资讯做精细化分类（``下放/替补`` / ``离队`` / ``签约/加入`` / ``综合``）。

    优先依据标题判定；已收紧 ``release`` / ``left`` / ``returns`` / ``join`` / ``signs``
    上下文约束，避免将游戏更新、赛事剩余队伍数或地图回归误标为转会动态。
    """
    if isinstance(item, NewsItem):
        title = item.title
        desc = item.description
    else:
        title = str(item or "")
        desc = str(description or "")

    hit = _classify_segment(title)
    if hit is not None:
        return hit
    hit = _classify_segment(desc)
    if hit is not None:
        return hit
    return "综合"


news_category = classify_news_category


def _strip_outer_md(text: str) -> str:
    cleaned = text.strip()
    while len(cleaned) >= 4 and (
        (cleaned.startswith("**") and cleaned.endswith("**"))
        or (cleaned.startswith("__") and cleaned.endswith("__"))
    ):
        cleaned = cleaned[2:-2].strip()
    # 处理 `**标题：内容**` 形式：前置 `**` 已被标签正则消耗，剥离尾部不成对的 `**` / `__`
    for marker in ("**", "__"):
        if cleaned.endswith(marker) and cleaned.count(marker) % 2 == 1:
            cleaned = cleaned[: -len(marker)].strip()
    return cleaned


def parse_llm_translation(
    raw: str,
    fallback_title: str,
    fallback_summary: str,
) -> tuple[str, str]:
    """解析 LLM 翻译输出，剥离 ``<think>`` 思考链与 Markdown 加粗格式。

    字段缺失或输出为空时分别回退至 ``fallback_title`` / ``fallback_summary``。
    """
    if not raw or not isinstance(raw, str):
        return fallback_title, fallback_summary

    cleaned = _THINK_BLOCK_RE.sub("", raw)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned).strip()
    if not cleaned:
        return fallback_title, fallback_summary

    fence = _CODE_FENCE_RE.match(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    if not cleaned:
        return fallback_title, fallback_summary

    title_match = _TITLE_LINE_RE.search(cleaned)
    summary_match = _SUMMARY_LINE_RE.search(cleaned)

    parsed_title = _strip_outer_md(title_match.group(1)) if title_match else ""
    parsed_summary = ""
    if summary_match:
        parsed_summary = _strip_outer_md(summary_match.group(1))
    elif title_match:
        after_title = cleaned[title_match.end() :].strip()
        parsed_summary = _strip_outer_md(after_title)
    else:
        parsed_summary = _strip_outer_md(cleaned)

    return (
        parsed_title or fallback_title,
        parsed_summary or fallback_summary,
    )


def format_news_time(pub_time: datetime | None) -> str:
    """将新闻发布时间格式化为北京时间可读文本。"""
    if pub_time is None:
        return "时间未知"
    aware = (
        pub_time.replace(tzinfo=timezone.utc)
        if pub_time.tzinfo is None or pub_time.utcoffset() is None
        else pub_time
    )
    return aware.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M") + " 北京时间"


__all__ = [
    "ATOM_NS",
    "MEDIA_NS",
    "RSS_URL_DEFAULT",
    "TRANSLATE_PROMPT",
    "_clean_text",
    "classify_news_category",
    "clean_rss_text",
    "format_news_time",
    "news_category",
    "parse_llm_translation",
    "parse_rss",
]
