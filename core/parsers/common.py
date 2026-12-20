"""HLTV 解析器公共工具、安全类型转换与 Cloudflare 拦截识别。

本模块仅依赖标准库、`selectolax` 与 `core.domain.errors`，不依赖网络或存储层。
"""

from __future__ import annotations

import math
import re
from typing import TypeVar
from urllib.parse import urljoin, urlsplit

from core.domain.errors import ParseError
from core.security import HLTV_BASE

try:
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
    from selectolax.lexbor import LexborNode as Node
except ImportError:  # pragma: no cover - selectolax 0.x fallback
    from selectolax.parser import HTMLParser, Node  # type: ignore[no-redef]

Html = str | HTMLParser

URL_EVENTS = f"{HLTV_BASE}/events"
URL_MATCHES = f"{HLTV_BASE}/matches"
URL_RESULTS = f"{HLTV_BASE}/results"
URL_RANKING = f"{HLTV_BASE}/ranking/teams"
URL_VRS_RANKING = f"{HLTV_BASE}/valve-ranking/teams"
URL_RSS_NEWS = f"{HLTV_BASE}/rss/news"

# 比赛日切分常量（单位：ms）：相邻开赛间隔 > 6h 或整段跨度 > 20h 视为新比赛日
MATCH_DAY_GAP_MS = 6 * 3600_000
MATCH_DAY_CAP_MS = 20 * 3600_000

# Windows datetime.fromtimestamp 在负值与公元 3001 年后均会抛 OSError/OverflowError；
# 上限定在公元 3000-01-01T00:00:00Z（含 2100 年测试夹具时间戳 4102444800000）。
MAX_VALID_TS_MS = 32_503_680_000_000

_WS_RE = re.compile(r"\s+")
_INT_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)%?$")
_DIGITS_TS_RE = re.compile(r"^[+-]?\d+$")

_MATCH_ID_RE = re.compile(r"/matches/(\d+)(?:/|$|\?)")
_EVENT_ID_RE = re.compile(r"/events/(\d+)(?:/|$|\?)")
_PLAYER_ID_RE = re.compile(r"/player/(\d+)(?:/|$|\?)")
_TEAM_ID_RE = re.compile(r"/team/(\d+)(?:/|$|\?)")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_CF_DOM_MARKER_RE = re.compile(
    r"""(?:id|class)=["'](?:cf-challenge-running|challenge-running|challenge-stage|"""
    r"""challenge-form|cf-browser-verification|cf-wrapper|cf-error-details)\b""",
    re.IGNORECASE,
)
_HLTV_CONTENT_MARKERS = (
    'class="match',
    'class="livematch',
    'class="upcomingmatch',
    'class="result-con',
    'class="mapholder',
    'class="big-event',
    'class="ranked-team',
    'class="playerprofile',
    'class="teamprofile',
    'class="team1-gradient',
    'class="vrs-forecast-container',
    "<rss",
    "<feed",
)

_T = TypeVar("_T")


def parse_tree(html: Html) -> HTMLParser:
    """将原始 HTML 字符串或已解析的 ``HTMLParser`` 归一为 ``HTMLParser``。"""
    if isinstance(html, HTMLParser):
        return html
    if not isinstance(html, str):
        raise TypeError(f"Expected str or HTMLParser, got {type(html).__name__}")
    return HTMLParser(html)


def norm_ws(text: str | None) -> str:
    """折叠连续空白并去除首尾空白。"""
    return _WS_RE.sub(" ", text or "").strip()


def txt(node: Node | None) -> str:
    """提取节点规范化纯文本；节点为空时返回空串。"""
    if node is None:
        return ""
    return norm_ws(node.text())


def safe_href(href: str | None, *, base: str = HLTV_BASE) -> str:
    """安全规范化相对/绝对链接，避免盲目拼接 ``BASE + href`` 及危险 scheme。

    - ``"/matches/1/a"`` -> ``"https://www.hltv.org/matches/1/a"``
    - ``"https://www.hltv.org/matches/1/a"`` -> 原样返回
    - ``"//img-cdn.hltv.org/a.png"`` -> ``"https://img-cdn.hltv.org/a.png"``
    - ``"javascript:..."`` / ``"data:..."`` -> ``""``
    """
    if not href or not isinstance(href, str):
        return ""
    raw = href.strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    if raw.startswith("//"):
        return f"https:{raw}"
    parsed = urlsplit(raw)
    if parsed.scheme:
        if parsed.scheme.lower() not in ("http", "https"):
            return ""
        return raw
    base_clean = base.rstrip("/") + "/"
    return urljoin(base_clean, raw)


def safe_int(text: str | int | None) -> int | None:
    """安全解析整数字面量，支持千分位逗号（如 ``"12,345"`` -> ``12345``）。

    拒绝浮点数（如 ``"1.35"``）与混杂非数字文本，防止隐式截断。
    """
    if isinstance(text, bool) or text is None:
        return None
    if isinstance(text, int):
        return text
    cleaned = norm_ws(str(text))
    if not cleaned:
        return None
    if not _INT_RE.fullmatch(cleaned):
        return None
    try:
        return int(cleaned.replace(",", ""))
    except ValueError:
        return None


def safe_float(text: str | int | float | None) -> float | None:
    """安全解析浮点数字面量（支持符号、千分位逗号与尾随 ``%``，拒绝 NaN/Inf）。"""
    if isinstance(text, bool) or text is None:
        return None
    if isinstance(text, (int, float)):
        val = float(text)
        return val if math.isfinite(val) else None
    cleaned = norm_ws(str(text))
    if not cleaned:
        return None
    if not _FLOAT_RE.fullmatch(cleaned):
        return None
    try:
        val = float(cleaned.rstrip("%").replace(",", ""))
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def safe_ts_ms(unix_str: str | int | None) -> int:
    """安全解析毫秒级 Unix 时间戳；拒绝负数、非数字及越界值（防 Windows 崩溃）。

    无效值统一返回 ``0``。
    """
    if isinstance(unix_str, bool) or unix_str is None:
        return 0
    if isinstance(unix_str, int):
        val = unix_str
    else:
        cleaned = norm_ws(str(unix_str))
        if not cleaned or not _DIGITS_TS_RE.fullmatch(cleaned):
            return 0
        try:
            val = int(cleaned)
        except ValueError:
            return 0
    if val <= 0 or val > MAX_VALID_TS_MS:
        return 0
    return val


def node_int(node: Node | None) -> int | None:
    """读取节点文本并按 ``safe_int`` 解析。"""
    return safe_int(txt(node))


def is_cloudflare_page(html: Html) -> bool:
    """识别 Cloudflare Turnstile / Managed Challenge / WAF 封禁页面。

    同时接受原始 HTML 字符串与已构建的 ``HTMLParser``，并尽量避免对正常 HLTV 页面误报。
    """
    title = ""
    if isinstance(html, HTMLParser):
        title_node = html.css_first("title")
        title = txt(title_node).lower()
        raw = html.html or ""
    elif isinstance(html, str):
        raw = html
        m_title = _TITLE_RE.search(raw[:65536])
        if m_title:
            title = norm_ws(m_title.group(1)).lower()
    else:
        return False

    if not raw.strip():
        return False

    sample = raw[:131072].lower()

    if (
        "just a moment" in title
        or "attention required" in title
        or "checking your browser" in title
        or "ddos-guard" in title
        or ("one more step" in title and "cloudflare" in title)
        or ("access denied" in title and "cloudflare" in sample)
    ):
        return True

    # 正常放行后的 HLTV 页面也会带 Cloudflare 的 precursor 脚本
    # （/cdn-cgi/challenge-platform/scripts/precursor/main.js），不能只看这一句；
    # 只有标题不是 hltv.org 页面时才按挑战页处理。
    if ("/cdn-cgi/challenge-platform/" in sample or "_cf_chl_opt" in sample) and (
        "hltv.org" not in title
    ):
        return True

    if _CF_DOM_MARKER_RE.search(raw[:65536]):
        return True

    if "sorry, you have been blocked" in sample:
        return True

    has_hltv_content = any(marker in sample for marker in _HLTV_CONTENT_MARKERS)

    if "cloudflare ray id" in sample and not has_hltv_content:
        if any(
            token in sample
            for token in (
                "access denied",
                "blocked",
                "error 10",
                "attention required",
                "unable to access",
                "just a moment",
                "verify you are human",
            )
        ):
            return True

    if "challenges.cloudflare.com" in sample and not has_hltv_content:
        if any(
            token in sample
            for token in (
                "turnstile",
                "just a moment",
                "verify you are human",
                "checking if the site connection is secure",
                "enable javascript and cookies to continue",
            )
        ):
            return True

    return False


def ensure_not_cloudflare(html: Html, *, source: str = "") -> HTMLParser:
    """校验非 Cloudflare 拦截页后返回 ``HTMLParser``；命中拦截页时抛出 ``ParseError``。"""
    if is_cloudflare_page(html):
        raise ParseError(
            "Cloudflare challenge or block page detected",
            source=source,
            code="cloudflare_blocked",
        )
    return parse_tree(html)


def extract_match_id(href: str | None) -> str | None:
    """从链接中提取 HLTV match_id。"""
    m = _MATCH_ID_RE.search(href or "")
    return m.group(1) if m else None


def extract_event_id(href: str | None) -> str | None:
    """从链接中提取 HLTV event_id。"""
    m = _EVENT_ID_RE.search(href or "")
    return m.group(1) if m else None


def extract_player_id(href: str | None) -> str | None:
    """从链接中提取 HLTV player_id。"""
    m = _PLAYER_ID_RE.search(href or "")
    return m.group(1) if m else None


def extract_team_id(href: str | None) -> str | None:
    """从链接中提取 HLTV team_id。"""
    m = _TEAM_ID_RE.search(href or "")
    return m.group(1) if m else None


def img_src(node: Node | None) -> str | None:
    """提取 ``<img>`` 节点的有效地址（优先 ``data-cookieblock-src``，经 ``safe_href`` 规范化）。"""
    if node is None:
        return None
    raw = node.attributes.get("data-cookieblock-src") or node.attributes.get("src") or ""
    cleaned = safe_href(raw)
    return cleaned or None


def logo_variant_rank(cls: str | None) -> int:
    """浅色卡片上队标变体的优先级（越小越优：day-only=0、通用=1、night-only=2）。"""
    tokens = set((cls or "").split())
    if "day-only" in tokens or "day-only" in (cls or ""):
        return 0
    if "night-only" in tokens or "night-only" in (cls or ""):
        return 2
    return 1


def pick_card_team_logo(
    card: Node,
    team: str,
    img_sel: str = "img.match-team-logo",
) -> str | None:
    """从单张比赛卡片中挑选与队名精确匹配的 ``teamlogo``（优先 ``day-only``）。"""
    target = norm_ws(team).casefold()
    if not target:
        return None
    best: str | None = None
    best_rank = 99
    for img in card.css(img_sel):
        title = norm_ws(img.attributes.get("title") or img.attributes.get("alt") or "").casefold()
        if title != target:
            continue
        url = img_src(img)
        if not url or "teamlogo/" not in url:
            continue
        rank = logo_variant_rank(img.attributes.get("class"))
        if rank < best_rank:
            best, best_rank = url, rank
            if rank == 0:
                break
    return best


def pick_page_logo(
    tree: HTMLParser,
    kind: str,
    title: str,
    *,
    allow_fallback: bool = False,
) -> str | None:
    """在整页 ``<img>`` 中筛选 ``kind``（``teamlogo``/``eventlogo``）且标题匹配的图标。"""
    target = norm_ws(title).casefold()
    exact: str | None = None
    exact_rank = 99
    fallback: str | None = None
    fb_rank = 99
    needle = f"{kind}/"
    for img in tree.css("img"):
        url = img_src(img)
        if not url or needle not in url:
            continue
        rank = logo_variant_rank(img.attributes.get("class"))
        img_title = norm_ws(
            img.attributes.get("title") or img.attributes.get("alt") or ""
        ).casefold()
        if target and img_title == target:
            if rank < exact_rank:
                exact, exact_rank = url, rank
        elif rank < fb_rank:
            fallback, fb_rank = url, rank
    if exact is not None:
        return exact
    return fallback if allow_fallback else None


def cluster_match_days(
    items: list[_T],
    gap_ms: float = MATCH_DAY_GAP_MS,
    cap_ms: float = MATCH_DAY_CAP_MS,
    key=lambda x: x.start_unix,
) -> list[list[_T]]:
    """按开赛时间空档把比赛聚成「比赛日」；无时间戳（key <= 0）的条目会被忽略。"""
    timed = sorted((x for x in items if key(x) > 0), key=key)
    days: list[list[_T]] = []
    for item in timed:
        if (
            days
            and key(item) - key(days[-1][-1]) <= gap_ms
            and key(item) - key(days[-1][0]) <= cap_ms
        ):
            days[-1].append(item)
        else:
            days.append([item])
    return days


__all__ = [
    "HLTV_BASE",
    "MATCH_DAY_CAP_MS",
    "MATCH_DAY_GAP_MS",
    "MAX_VALID_TS_MS",
    "URL_EVENTS",
    "URL_MATCHES",
    "URL_RANKING",
    "URL_RESULTS",
    "URL_RSS_NEWS",
    "URL_VRS_RANKING",
    "HTMLParser",
    "Html",
    "Node",
    "cluster_match_days",
    "ensure_not_cloudflare",
    "extract_event_id",
    "extract_match_id",
    "extract_player_id",
    "extract_team_id",
    "img_src",
    "is_cloudflare_page",
    "logo_variant_rank",
    "node_int",
    "norm_ws",
    "parse_tree",
    "pick_card_team_logo",
    "pick_page_logo",
    "safe_float",
    "safe_href",
    "safe_int",
    "safe_ts_ms",
    "txt",
]
