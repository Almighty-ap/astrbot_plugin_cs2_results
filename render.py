"""把战报/赛程/赛事渲染成 PNG(AstrBot 内置 html_render/T2I)。

三张卡片统一采用「暖米色」设计稿风格:
米色页面(#E9E5DC)托起一张略偏白的圆角卡(#FAF9F5),赤陶色(#C4704E)为强调色。
- 赛果卡:赛事/阶段/BOx、系列赛进程(BO3/5,地图 chip)、本图比分+半场、两队各 5 人 Rating。
- 赛程卡:今日比赛(已结束/进行中/待开始),按赛事分组;已结束显示赛果(胜绿负红)。
- 赛事卡:未来 3 个月顶级赛事列表。
渲染成图片,固定浅色主题,无需适配深色模式。评分 ≥1.0 绿、<1.0 红(与设计稿一致)。

赛程/日程卡的队名旁跟一个 `#N` = Valve 世界排名(VRS),名次由调用方传进来(见 _vrs_tag);
战报卡/开赛卡不加,那两张已有整块 VRS 面板(_vrs_panel),再标一遍是重复。
"""

from __future__ import annotations

import base64
import html as _html
import math
import re
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from . import majors, store
from .hltv import (
    Bracket,
    BracketRound,
    EventDetail,
    EventSchedule,
    GroupStanding,
    H2HSummary,
    LineupTeam,
    MapResult,
    MatchDetail,
    Matchup,
    PlayerProfile,
    PlayerStat,
    ScheduledMatch,
    SlotTeam,
    SwissStage,
    TeamProfile,
    VrsCell,
    VrsRow,
    cluster_match_days,
)

CN_TZ = ZoneInfo("Asia/Shanghai")

# —— 卡片西文字体(可变字体,base64 内嵌到 @font-face,不依赖系统/网络)——
# 内嵌是渲染真正生效的保证(不依赖 Chromium 能否读到系统字体);中文无对应字形,
# 自动回退 Noto Sans SC / PingFang SC。
# 默认用仓库自带的 Hanken Grotesk(设计稿指定字体,SIL OFL 可再分发,许可见同目录
# OFL.txt);想换别的字体,把任意一个 .ttf 丢进 assets/fonts/local/(已 gitignore,
# 不会被提交)即可覆盖默认——按文件名排序取第一个。
_FONT_DIR = Path(__file__).with_name("assets") / "fonts"


def _font_file() -> Path:
    local = sorted((_FONT_DIR / "local").glob("*.ttf"))
    return local[0] if local else _FONT_DIR / "HankenGrotesk-Variable.ttf"


@lru_cache(maxsize=1)
def _font_face() -> str:
    """把西文可变字体读一次、base64 内嵌成 @font-face;缺文件则空串(回退系统字体)。"""
    try:
        data = base64.b64encode(_font_file().read_bytes()).decode()
    except OSError:
        return ""
    return (
        "@font-face{font-family:'CS2 Card Sans';"
        f"src:url(data:font/ttf;base64,{data}) format('truetype');"
        "font-weight:100 900;font-style:normal;font-display:swap;}"
    )


# —— 设计稿配色(暖米色主题)——
PAGE = "#E9E5DC"  # 页面背景(卡片四周留白,衬出投影)
CARD = "#FAF9F5"  # 卡片表面
PANEL = "#F0EDE5"  # 系列赛面板 / 表头底
INNER = "#FDFCF9"  # 内层小卡(地图 chip / 评分表)底
INNER2 = "#F4F1EA"  # 待定 chip 底
INK = "#1F1C17"  # 主文字(暖近黑)
ROW = "#38352E"  # 选手名等正文
DARK = "#26231C"  # 深色圆徽(事件/队占位)
DARK2 = "#2A251C"  # 深色小圆徽
SUB = "#7A756A"  # 次级文字
MUTE = "#8C8578"  # 更淡标签
FAINT = "#A8A296"  # 最淡(半场/脚注)
FAINT2 = "#9B9488"  # 待定队名 / 落后比分
FAINT3 = "#B4AEA1"  # 待定值 / 破折号
ACCENT = "#C4704E"  # 赤陶主色
ACCENT_RGB = "196,112,78"  # ACCENT 的 rgb 分量,供胜方半透明渐变叠层用
ACCENT_D = "#A85638"  # 深赤陶(胜方文字)
ACCENT_BG = "#F3E8E1"  # 浅赤陶底(胜方高亮)
GOOD = "#5E7052"  # 好评分(橄榄绿)/ 晋级
BAD = "#BB5A40"  # 差评分(赤红)/ 淘汰
WIN_C = "#9C4529"  # WIN 文字:胜方表头赤陶底(ACCENT_BG)加深
LOSE_C = "#615A4C"  # LOSE 文字:负方表头米灰底(PANEL)加深
GOOD_BG = "rgba(94,112,82,0.11)"  # 晋级带底(浅橄榄绿)
GOOD_BD = "rgba(94,112,82,0.30)"  # 晋级带边
BAD_BG = "rgba(187,90,64,0.09)"  # 淘汰带底(浅赤红)
BAD_BD = "rgba(187,90,64,0.28)"  # 淘汰带边
STAR = "#C8963A"  # Major 冠军星标(暖金,几冠几颗)
BORDER = "rgba(31,28,23,0.08)"
BORDER_R = "rgba(31,28,23,0.07)"  # 行分隔线
BORDER_S = "rgba(31,28,23,0.06)"  # 更浅分隔线
LINE = "rgba(31,28,23,0.1)"  # 表头下的主分隔线
# 拉丁/数字用内嵌西文字体(见 _font_file);中文无对应字形,自动回退 Noto Sans SC / PingFang SC
FONT = (
    '"CS2 Card Sans","Noto Sans SC",-apple-system,BlinkMacSystemFont,'
    '"PingFang SC","Helvetica Neue",sans-serif'
)

_SHADOW = "0 1px 0 rgba(255,255,255,0.6) inset,0 24px 50px -30px rgba(31,28,23,0.32)"

# 渲染结果内存缓存:HTML 没变就不必再截一次图(重复命令、多个群同问,直接秒回)。
# key = sha1(html),值 = (时间戳, png)。容量/时效都很小,防的是重复渲染不是持久化。
_PNG_CACHE: dict[str, tuple[float, bytes]] = {}
_PNG_TTL = 600
_PNG_MAX = 32
HTMLRenderer = Callable[[str], Awaitable[Any]]
_HTML_RENDERER: HTMLRenderer | None = None


def bind_html_renderer(renderer: HTMLRenderer | None) -> None:
    """Bind AstrBot ``Star.html_render`` without introducing a hard import cycle."""
    global _HTML_RENDERER
    _HTML_RENDERER = renderer


async def _read_render_result(result: Any) -> bytes:
    """Normalize AstrBot's path/URL/bytes render result into PNG bytes."""
    if isinstance(result, bytes):
        return result
    if isinstance(result, Path):
        return await _read_local_file(result)
    if not isinstance(result, str):
        raise TypeError(f"unsupported html_render result: {type(result)!r}")

    value = result.strip()
    if value.startswith(("http://", "https://")):
        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.get(value, timeout=30) as response:
                response.raise_for_status()
                return await response.read()
    if value.startswith("file://"):
        from urllib.parse import unquote, urlparse

        path = urlparse(value).path
        if path.startswith("/") and len(path) > 2 and path[2] == ":":
            path = path[1:]
        return await _read_local_file(Path(unquote(path)))
    return await _read_local_file(Path(value))


async def _read_local_file(path: Path) -> bytes:
    import asyncio

    return await asyncio.to_thread(path.read_bytes)


async def _render_png(html: str) -> bytes:
    """Use AstrBot's built-in text-to-image renderer and cache the PNG bytes."""
    import hashlib
    import time as _time

    if _HTML_RENDERER is None:
        raise RuntimeError("AstrBot html_render has not been bound")

    key = hashlib.sha1(html.encode()).hexdigest()
    store.end_render_touches()
    hit = _PNG_CACHE.get(key)
    now = _time.time()
    if hit and now - hit[0] < _PNG_TTL:
        return hit[1]

    try:
        rendered = await _HTML_RENDERER(html)
        png = await _read_render_result(rendered)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            head = png[:120].decode("utf-8", "replace").replace("\n", " ")
            raise RuntimeError(
                f"html_render returned a non-PNG payload: {head!r}"
            )
    except BaseException:
        raise

    if len(_PNG_CACHE) >= _PNG_MAX:
        oldest = min(_PNG_CACHE, key=lambda k: _PNG_CACHE[k][0])
        _PNG_CACHE.pop(oldest, None)
    _PNG_CACHE[key] = (now, png)
    return png

def _esc(s: str) -> str:
    return _html.escape(s or "")


def _rating_color(r: float) -> str:
    # 设计稿:1.0 为基准线,≥1.0 绿、<1.0 红(样例 1.01 绿 / 0.81 红)。
    return GOOD if r >= 1.0 else BAD


# ———————————————————— 通用:外壳 + 徽标 ————————————————————
def _shell(body: str, pad: str, min_width: str = "") -> str:
    """米色页面 + 圆角卡外壳;pad = 卡片内边距(如 "44px 48px 40px")。

    font-family 必须写在 <style> 里而非内联 style="...":字体栈里的双引号会把
    双引号包裹的 style 属性提前截断,导致整个字体声明失效(回退衬线体)。"""
    wrap_min = f"min-width:{min_width};" if min_width else ""
    card_min = f"min-width:{min_width};" if min_width else ""
    return f"""<style>{_font_face()}
*{{margin:0;padding:0;box-sizing:border-box;}}
html,body{{background:{PAGE};min-width:fit-content;min-height:fit-content;height:auto;width:100%;display:flex;justify-content:center;align-items:flex-start;}}
body{{font-family:{FONT};}}
</style>
<div style="background:{PAGE};padding:clamp(28px,7vw,56px) clamp(24px,5vw,60px);
     display:flex;justify-content:center;width:100%;align-items:flex-start;min-height:fit-content;{wrap_min}
     color:{INK};-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;">
 <div style="width:100%;max-width:1200px;height:fit-content;{card_min}background:{CARD};border:1px solid {BORDER};
      border-radius:24px;
      box-shadow:{_SHADOW};padding:{pad};">
{body}
 </div>
</div>"""


def _logo_plain(url: Optional[str], size: int) -> Optional[str]:
    """有 logo 就透明直贴(不加底色);无则 None。多数队标透明背景,直接贴在卡上更干净。

    纯白队标(Spirit、EYEBALLERS 等)贴米色卡面看不见的问题,已在解析层解决:
    hltv._pick_logo 优先取 HLTV 的 day-only(浅底)变体,纯白队标据此取到深色版,
    故这里无需再描边/加底,保持干净直贴即可。"""
    uri = store.logo_data_uri(url)
    if not uri:
        return None
    return (
        f'<img src="{uri}" width="{size}" height="{size}" '
        f'style="object-fit:contain;display:block;" alt="">'
    )


def _circle(text: str, size: int, bg: str, fg: str) -> str:
    """彩色圆形首字母徽标(无 logo 时的回退,保留设计稿的圆徽节奏)。"""
    initials = _esc((text or "?")[:1].upper())
    fs = max(9, round(size * 0.42))
    return (
        f'<div style="width:{size}px;height:{size}px;border-radius:50%;background:{bg};'
        f"color:{fg};display:inline-flex;align-items:center;justify-content:center;"
        f'font-size:{fs}px;font-weight:700;flex:none;">{initials}</div>'
    )


def _badge(url: Optional[str], text: str, size: int, bg: str, fg: str) -> str:
    """logo 优先(透明直贴、居中于 size 方框),否则彩色圆首字母。"""
    img = _logo_plain(url, size)
    if img:
        return (
            f'<span style="width:{size}px;height:{size}px;display:inline-flex;'
            f'align-items:center;justify-content:center;flex:none;">{img}</span>'
        )
    return _circle(text, size, bg, fg)


# Major 冠军星标:数据来自 majors.py(静态名录,半年一更),几冠画几颗星。
# 用内嵌 SVG 而不是「★」字符——西文字体没有该字形会回退到中文字体,
# 大小/基线/颜色都不可控;SVG 则尺寸精确、颜色统一。
_STAR_PATH = "M12 2.6l2.95 5.98 6.6.96-4.78 4.66 1.13 6.57L12 17.67l-5.9 3.1 1.13-6.57L2.45 9.54l6.6-.96z"


def _stars(n: int, size: int = 11, side: str = "right") -> str:
    """n 座 Major 冠军 → n 颗金星;n<=0 返回空串(没拿过就什么都不加)。
    side="left" 用于右对齐的一侧(星在名字左边,间距挪到右侧)。"""
    if n <= 0:
        return ""
    star = (
        f'<svg viewBox="0 0 24 24" width="{size}" height="{size}" fill="{STAR}" '
        f'style="display:block;flex:none;"><path d="{_STAR_PATH}"/></svg>'
    )
    margin = "margin-right:6px;" if side == "left" else "margin-left:6px;"
    return (
        f'<span style="display:inline-flex;align-items:center;gap:1.5px;flex:none;'
        f'{margin}">{star * n}</span>'
    )


# ———————————————————— Valve 世界排名(VRS)角标 ————————————————————
# 日程卡/赛程卡上凡是出现队名的地方都跟一个 `#12`。名次由调用方(命令处理器)从本地
# vrs_ranking 表整表读出后传进来 —— 渲染层不查库、更不抓 HLTV。
# 用 ContextVar 而不是层层传参:队名藏在 6 层嵌套的组件里(赛程卡:
# build → _bracket_section → _bracket_row → _round_grid → _round_col → _bracket_cell →
# _mu_team_row),透传会把每个组件的签名都污染一遍。build_*_html 是纯同步的(中途没有
# await),ContextVar 在这里既够用又不会被并发渲染串味。
_VRS_RANKS: ContextVar[Optional[dict[str, int]]] = ContextVar("cs2_vrs_ranks", default=None)


@contextmanager
def _vrs_scope(ranks: Optional[dict[str, int]]):
    token = _VRS_RANKS.set(ranks or None)
    try:
        yield
    finally:
        _VRS_RANKS.reset(token)


def _vrs_rank(name: str) -> Optional[int]:
    ranks = _VRS_RANKS.get()
    return ranks.get((name or "").strip().casefold()) if ranks else None


def _vrs_tag(name: str, size: float = 12.5, dim: bool = False) -> str:
    """队名旁的 `#12` 角标;查不到名次(未上榜/表还没建好)就什么都不加。"""
    rank = _vrs_rank(name)
    if not rank:
        return ""
    color = FAINT3 if dim else MUTE
    return (
        f'<span style="flex:none;font-size:{size}px;font-weight:600;color:{color};'
        f'font-variant-numeric:tabular-nums;letter-spacing:-0.2px;">#{rank}</span>'
    )


def _dim(html: str) -> str:
    """把队标置灰调浅——表示已结束比赛的败者。日程/赛程/战报卡统一用此处理。"""
    return (
        f'<span style="display:inline-flex;flex:none;filter:grayscale(100%);'
        f'opacity:0.4;">{html}</span>'
    )


def _result_badge(url: Optional[str], text: str, size: int, won: bool) -> str:
    """比分两侧的队标:胜者正常显示,败者置灰调浅(灰度 + 降透明度)以示落败。"""
    badge = _badge(url, text, size, ACCENT if won else DARK2, CARD)
    return badge if won else _dim(badge)


# ———————————————————— 胜方赤陶渐变叠层(已结束比赛) ————————————————————
# 已结束比赛:负方队标置灰(见 _dim),胜方一侧再叠一层赤陶渐变背景——实色落在胜方
# 队标/队名处,朝外侧「像素化消散」(参考设计稿的像素渐变质感)。做法:一层平滑赤陶
# 铺底 + 一层棋盘遮罩的像素点,像素点用 mask「棋盘 ∩ 方向渐变」(intersect)只出现在
# 消散带由 T2I 浏览器渲染;叠层绝对定位、z-index:0,压在内容之下。
_CHECK = "conic-gradient(#000 0 25%,#0000 0 50%,#000 0 75%,#0000 0)"  # 4px 棋盘 → 像素颗粒


def _win_overlay(
    anchor: str,
    width: str,
    fade: str,
    wash: str,
    band: str,
    dot_a: float = 0.5,
    px: int = 7,
    inset: str = "top:0;bottom:0;",
) -> str:
    """胜方渐变叠层。anchor=贴边("left:0;"/"right:0;")、width=覆盖宽度、fade=渐变方向;
    wash=平滑铺底的色标串,band=限定像素点范围的遮罩色标串;px=棋盘格边长(行越矮要越小,
    否则颗粒糊成色块),inset=上下贴边方式。须放在 position:relative 的容器内,容器内容
    另置于 z-index:1 之上。"""
    smooth = (
        f'<div style="position:absolute;inset:0;background:linear-gradient({fade},{wash});"></div>'
    )
    pixels = (
        f'<div style="position:absolute;inset:0;background:rgba({ACCENT_RGB},{dot_a});'
        f"-webkit-mask-image:{_CHECK},linear-gradient({fade},{band});"
        f"-webkit-mask-size:{px}px {px}px,100% 100%;-webkit-mask-repeat:repeat,no-repeat;"
        f"-webkit-mask-composite:source-in;"
        f"mask-image:{_CHECK},linear-gradient({fade},{band});"
        f'mask-size:{px}px {px}px,100% 100%;mask-repeat:repeat,no-repeat;'
        f'mask-composite:intersect;"></div>'
    )
    return (
        f'<div style="position:absolute;{inset}{anchor}width:{width};z-index:0;'
        f'pointer-events:none;">{smooth}{pixels}</div>'
    )


# 叠层的内缘必须**贴住比分列的外沿**,不能简单按行宽 50% 贴边——比分列并不在行的正中:
# 两种行的最左/最右列都不等宽,比分列因此整体右偏,50% 的边界会同时错开左右两侧(右方获胜
# 时渐变压到比分数字上、左方获胜时又够不到队标,用户报的错位)。用 calc 从行中线推到比分列
# 边界即可对齐,偏移量由各自的列模板算出(推导见下面两个函数)。色标也一律改用 px 而非 %:
# 内缘对齐后左右两个盒子宽度天然不等,再用 % 会让浓度带落在不同距离上,又是一种错位。
def _win_wash_sched(side: str) -> str:
    """日程行:胜方队标/队名处最浓,朝外侧(时间/状态侧)像素消散;比分数字一侧留干净。

    列模板:外层 ``74px | 1fr | 54px``,中层 ``1fr 24px 64px 24px 1fr`` gap 12。
    记行宽 W,则比分列 = ``W/2-22 … W/2+42``(中层被两侧 74/54 的差挤得右偏 10px),
    故左叠层宽 ``50%-22px``、右叠层宽 ``50%-42px``;两侧队标都落在离内缘 12–36px 处。
    """
    anchor = "left:0;" if side == "left" else "right:0;"
    fade = "to left" if side == "left" else "to right"  # 0=内侧(比分)→ 外侧
    width = "calc(50% - 22px)" if side == "left" else "calc(50% - 42px)"
    a = ACCENT_RGB
    wash = f"rgba({a},0) 0,rgba({a},0.19) 22px,rgba({a},0.19) 180px,rgba({a},0) 430px"
    band = "transparent 100px,#000 250px,transparent 440px"
    return _win_overlay(anchor, width, fade, wash, band, dot_a=0.42)


def _win_wash_recap(side: str) -> str:
    """战报摘要行:与 _win_wash_sched 同一套语言(胜方一侧起、朝外侧像素消散),但行高只有
    主排期的一半 —— 棋盘缩到 5px 才不会糊成整块色斑,浓度压低一档以免抢走下方主排期的
    视觉重量;上下各留 2px,让相邻两行同侧获胜时不连成一大片。

    列模板 ``56px | 1fr | 44px | 1fr`` gap 10:比分列 = ``W/2+11 … W/2+55``(右偏 11px),
    故左叠层宽 ``50%+11px``、右叠层宽 ``50%-55px``;两侧队标都落在离内缘 10–28px 处。
    """
    anchor = "left:0;" if side == "left" else "right:0;"
    fade = "to left" if side == "left" else "to right"
    width = "calc(50% + 11px)" if side == "left" else "calc(50% - 55px)"
    a = ACCENT_RGB
    wash = f"rgba({a},0) 0,rgba({a},0.16) 14px,rgba({a},0.16) 150px,rgba({a},0) 380px"
    band = "transparent 80px,#000 210px,transparent 390px"
    return _win_overlay(
        anchor, width, fade, wash, band, dot_a=0.34, px=5, inset="top:2px;bottom:2px;"
    )


def _win_wash_swiss(side: str) -> str:
    """瑞士轮小卡:胜方队标(外缘)最浓,朝中间比分像素消散。"""
    anchor = "left:0;" if side == "left" else "right:0;"
    fade = "to right" if side == "left" else "to left"  # 实色在外缘 → 向中间消散
    a = ACCENT_RGB
    wash = f"rgba({a},0.2) 0%,rgba({a},0) 60%"
    band = "transparent 12%,#000 34%,transparent 62%"
    return _win_overlay(anchor, "54%", fade, wash, band)


def _win_wash_row() -> str:
    """淘汰赛胜方整行:从队标(左)向比分(右)像素消散。"""
    a = ACCENT_RGB
    wash = f"rgba({a},0.2) 0%,rgba({a},0) 70%"
    band = "transparent 16%,#000 40%,transparent 74%"
    return _win_overlay("left:0;", "100%", "to right", wash, band)


def _pick_tag(match: "MatchDetail", mp: MapResult, size: int = 16, color: str = MUTE) -> str:
    """地图归属标记:选图方队标 + "Picked";决胜图用赛事 logo + "Decider"。
    BO1 / 未知(picked_by 为空)→ 空串。"""
    if not mp.picked_by:
        return ""
    if mp.picked_by == "decider":
        logo, name, label = match.event_logo, match.event_name, "Decider"
    else:
        logo = match.team1_logo if mp.picked_by == "team1" else match.team2_logo
        name = match.team1 if mp.picked_by == "team1" else match.team2
        label = "Picked"
    badge = _badge(logo, name, size, DARK2, CARD)
    fs = max(11, round(size * 0.72))
    return (
        f'<span style="display:inline-flex;align-items:center;gap:5px;flex:none;">{badge}'
        f'<span style="font-size:{fs}px;color:{color};font-weight:600;'
        f'letter-spacing:0.2px;">{label}</span></span>'
    )


# ———————————————————— 通用:VRS(Valve 世界排名)面板 ————————————————————
# 战报卡(每张小场)与开赛卡共用。数据来自比赛页的 VRS 面板(hltv.parse_vrs):
# 赛前是「当前 / 若获胜 / 若失利」三档预测,系列赛结束后 HLTV 自己换成实际增减。
def _vrs_num(c: Optional[VrsCell]) -> str:
    """一格:积分(增减带正负号并上色)+ 名次 pill(带名次变化)。"""
    if c is None:
        return f'<span style="font-size:17px;color:{FAINT3};">—</span>'
    color = INK
    if c.signed:
        color = GOOD if c.points.startswith("+") else BAD
    pts = (
        f'<span style="font-size:19px;font-weight:700;color:{color};letter-spacing:-0.2px;'
        f'font-variant-numeric:tabular-nums;">{_esc(c.points)}</span>'
        if c.points
        else ""
    )
    pill = ""
    if c.rank:
        up = c.rank_delta is not None and c.rank_delta > 0
        down = c.rank_delta is not None and c.rank_delta < 0
        bg, fg = (GOOD_BG, GOOD) if up else (BAD_BG, BAD) if down else (INNER2, SUB)
        delta = (
            f'<span style="font-size:12px;font-weight:600;margin-left:4px;">'
            f"{c.rank_delta:+d}</span>"
            if (up or down)
            else ""
        )
        pill = (
            f'<span style="display:inline-flex;align-items:center;background:{bg};color:{fg};'
            f"font-size:13px;font-weight:600;padding:3px 9px;border-radius:999px;"
            f'font-variant-numeric:tabular-nums;flex:none;">#{c.rank}{delta}</span>'
        )
    return (
        f'<span style="display:inline-flex;align-items:center;gap:8px;">{pts}{pill}</span>'
    )


def _vrs_panel(match: MatchDetail) -> str:
    """VRS 面板;比赛页没有该模块(低级别赛事/未上榜)时返回空串,卡片自动不显示。"""
    v = match.vrs
    if v is None:
        return ""
    pair = v.pair(match.team1, match.team2)
    if not pair:
        return ""
    row1, row2 = pair
    winner = None
    if match.series_over and match.series1 != match.series2:
        winner = "team1" if match.series1 > match.series2 else "team2"

    if v.settled:  # HLTV 已结算:左列=赛前,中列=本场实际增减
        title, note = "VRS 赛果", "本场对 Valve 世界排名的影响"
        labels = ["赛前", "赛果"]

        def cells(r: VrsRow, won: bool) -> list:
            return [r.current, r.win]

    elif winner:  # 系列赛已结束但 HLTV 还没结算 → 取预测里与胜负对应的那一档
        title, note = "VRS 赛果", "HLTV 尚未结算,按本场胜负取预测值"
        labels = ["赛前", "赛果 · 预计"]

        def cells(r: VrsRow, won: bool) -> list:
            return [r.current, r.win if won else r.lose]

    else:  # 赛前/进行中:三档预测
        title, note = "VRS 预测", "本场对 Valve 世界排名的预计影响"
        labels = ["当前", "若获胜", "若失利"]

        def cells(r: VrsRow, won: bool) -> list:
            return [r.current, r.win, r.lose]

    head = "".join(
        f'<div style="flex:1;text-align:center;font-size:13px;color:{MUTE};'
        f'font-weight:600;letter-spacing:0.3px;">{lb}</div>'
        for lb in labels
    )

    def team_row(row: VrsRow, name: str, logo: Optional[str], won: bool, first: bool) -> str:
        top = "" if first else f"border-top:1px solid {BORDER_S};"
        vals = "".join(
            f'<div style="flex:1;display:flex;align-items:center;justify-content:center;">'
            f"{_vrs_num(c)}</div>"
            for c in cells(row, won)
        )
        return (
            f'<div style="display:flex;align-items:center;padding:13px 20px;{top}">'
            f'<div style="flex:1.5;display:flex;align-items:center;gap:11px;min-width:0;">'
            f"{_badge(logo, name, 24, DARK2, CARD)}"
            f'<span style="font-size:17px;color:{INK};font-weight:500;overflow:hidden;'
            f'text-overflow:ellipsis;white-space:nowrap;">{_esc(name)}</span></div>'
            f"{vals}</div>"
        )

    return (
        f'<div style="margin-top:24px;border:1px solid {BORDER};border-radius:16px;'
        f'overflow:hidden;background:{INNER};">'
        f'<div style="display:flex;align-items:center;padding:12px 20px;background:{PANEL};'
        f'border-bottom:1px solid {BORDER_R};">'
        f'<div style="flex:1.5;min-width:0;display:flex;align-items:baseline;gap:9px;">'
        f'<span style="font-size:15px;font-weight:700;color:{INK};letter-spacing:0.2px;">{title}</span>'
        f'<span style="font-size:12px;color:{MUTE};overflow:hidden;text-overflow:ellipsis;'
        f'white-space:nowrap;">{note}</span></div>{head}</div>'
        f'{team_row(row1, match.team1, match.team1_logo, winner == "team1", True)}'
        f'{team_row(row2, match.team2, match.team2_logo, winner == "team2", False)}'
        f"</div>"
    )


# ———————————————————— 赛果卡(战报) ————————————————————
def _score_team(name: str, badge: str, side: str) -> str:
    """大比分面板两侧的队伍:队标 + Major 冠军星。星在**外侧**(左队在左、右队在右),
    与队标同一行居中——不挤中间的大比分。队标 52px,星相应放大到 20px。"""
    stars = _stars(majors.team_titles(name), 20, side)
    inner = f"{stars}{badge}" if side == "left" else f"{badge}{stars}"
    return f'<span style="display:flex;align-items:center;flex:none;">{inner}</span>'


def _score_panel(
    caption: str, b1: str, s1: int, s2: int, c1: str, c2: str, b2: str, chips: str = ""
) -> str:
    """居中面板:小标题 + 「队标 大比分 队标」;chips 非空时下方再排地图 chip 行。
    BO1 赛果与 BO3/5 系列赛进程共用此版式(居中、放大)。"""
    chips_html = (
        f'<div style="display:flex;gap:12px;margin-top:22px;">{chips}</div>' if chips else ""
    )
    return (
        f'<div style="margin-top:26px;background:{PANEL};border:1px solid {BORDER};'
        f'border-radius:18px;padding:22px 24px;">'
        f'<div style="display:flex;flex-direction:column;align-items:center;gap:12px;">'
        f'<div style="font-size:15px;color:{MUTE};font-weight:500;letter-spacing:0.2px;">{caption}</div>'
        f'<div style="display:flex;align-items:center;justify-content:center;gap:26px;">{b1}'
        f'<span style="font-size:46px;font-weight:700;font-variant-numeric:tabular-nums;letter-spacing:1px;">'
        f'<span style="color:{c1};">{s1}</span> <span style="color:{FAINT3};">–</span> '
        f'<span style="color:{c2};">{s2}</span></span>{b2}</div></div>'
        f"{chips_html}</div>"
    )


def _series_panel(match: MatchDetail, map_index: int, s1: int, s2: int) -> str:
    if match.best_of <= 1:
        return ""
    b1 = _score_team(
        match.team1, _badge(match.team1_logo, match.team1, 52, ACCENT if s1 > s2 else DARK2, CARD), "left"
    )
    b2 = _score_team(
        match.team2, _badge(match.team2_logo, match.team2, 52, ACCENT if s2 > s1 else DARK2, CARD), "right"
    )
    c1 = ACCENT if s1 > s2 else FAINT2
    c2 = ACCENT if s2 > s1 else FAINT2

    def _chip_head(name: str, name_style: str, pick: str) -> str:
        # 图名一行:名字靠左、选图标记("[队标] picked")靠右
        return (
            f'<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">'
            f'<span style="{name_style}min-width:0;overflow:hidden;text-overflow:ellipsis;'
            f'white-space:nowrap;">{name}</span>{pick}</div>'
        )

    chips = ""
    for i, mp in enumerate(match.maps):
        cur = i == map_index
        name = _esc(mp.name) or "?"
        if mp.finished and mp.winner:
            # 比分两侧各贴对应队标(左=team1,右=team2),败者队标置灰调浅
            bl = _result_badge(match.team1_logo, match.team1, 16, mp.winner == "team1")
            br = _result_badge(match.team2_logo, match.team2, 16, mp.winner == "team2")
            c_s1 = ACCENT_D if mp.winner == "team1" else FAINT2
            c_s2 = ACCENT_D if mp.winner == "team2" else FAINT2

            def _score_row(
                base_color: str,
                weight: str,
                bl: str = bl,
                br: str = br,
                mp: MapResult = mp,
                c_s1: str = c_s1,
                c_s2: str = c_s2,
            ) -> str:
                # 胜方分数用强调色,败方分数调浅;整体基色随 chip 状态(当前图/普通)
                return (
                    f'<div style="display:flex;align-items:center;gap:8px;">{bl}'
                    f'<span style="font-size:14px;{weight}font-variant-numeric:tabular-nums;color:{base_color};">'
                    f'<span style="color:{c_s1};">{mp.team1_score}</span>'
                    f'<span style="color:{FAINT3};"> – </span>'
                    f'<span style="color:{c_s2};">{mp.team2_score}</span></span>{br}</div>'
                )

            if cur:
                head = _chip_head(
                    name,
                    f"font-size:15px;font-weight:700;color:{ACCENT_D};",
                    _pick_tag(match, mp, 15, ACCENT_D),
                )
                chips += (
                    f'<div style="flex:1;min-width:0;border:1.5px solid {ACCENT};border-radius:14px;'
                    f'background:{ACCENT_BG};padding:14px;display:flex;flex-direction:column;gap:9px;">'
                    f"{head}{_score_row(SUB, 'font-weight:600;')}</div>"
                )
            else:
                head = _chip_head(
                    name,
                    f"font-size:15px;font-weight:600;color:{INK};",
                    _pick_tag(match, mp, 15, MUTE),
                )
                chips += (
                    f'<div style="flex:1;min-width:0;border:1px solid {BORDER};border-radius:14px;'
                    f'background:{INNER};padding:14px;display:flex;flex-direction:column;gap:9px;">'
                    f"{head}{_score_row(SUB, '')}</div>"
                )
        else:
            head = _chip_head(
                name,
                f"font-size:15px;font-weight:600;color:{FAINT2};",
                _pick_tag(match, mp, 15, FAINT2),
            )
            chips += (
                f'<div style="flex:1;min-width:0;border:1px solid {BORDER};border-radius:14px;'
                f'background:{INNER2};padding:14px;display:flex;flex-direction:column;gap:9px;">'
                f"{head}"
                f'<div style="font-size:14px;color:{FAINT3};">待定</div></div>'
            )

    return _score_panel(f"系列赛进程 · BO{match.best_of}", b1, s1, s2, c1, c2, b2, chips)


def _bo1_result_panel(match: MatchDetail, m: MapResult) -> str:
    """BO1 没有系列赛进程,用同款「居中大比分 + 两队队标」面板展示本图赛果。"""
    s1 = m.team1_score if m.team1_score is not None else 0
    s2 = m.team2_score if m.team2_score is not None else 0
    t1w, t2w = (m.winner == "team1"), (m.winner == "team2")
    b1 = _score_team(
        match.team1, _badge(match.team1_logo, match.team1, 52, ACCENT if t1w else DARK2, CARD), "left"
    )
    b2 = _score_team(
        match.team2, _badge(match.team2_logo, match.team2, 52, ACCENT if t2w else DARK2, CARD), "right"
    )
    c1 = ACCENT if t1w else FAINT2
    c2 = ACCENT if t2w else FAINT2
    cap = f"{_esc(m.name)} · BO{match.best_of}" if m.name else f"比赛结果 · BO{match.best_of}"
    return _score_panel(cap, b1, s1, s2, c1, c2, b2)


def build_card_html(match: MatchDetail, map_index: int, when_text: str) -> str:
    m = match.maps[map_index]
    upto = [x for x in match.maps[: map_index + 1] if x.finished]
    s1 = sum(1 for x in upto if x.winner == "team1")
    s2 = sum(1 for x in upto if x.winner == "team2")

    parts = []
    if match.stage:
        parts.append(_esc(match.stage))
    parts.append(f"BO{match.best_of}")
    parts.append("LAN" if match.is_lan else "线上")
    subtitle = " · ".join(parts)

    event_badge = _badge(match.event_logo, match.event_name, 60, DARK, CARD)

    # 本图小结:胜方队名加重(近黑)、比分赤陶;负方灰。
    t1_win = m.winner == "team1"
    t2_win = m.winner == "team2"
    n1 = f"font-weight:600;color:{INK};" if t1_win else f"color:{SUB};"
    n2 = f"font-weight:600;color:{INK};" if t2_win else f"color:{SUB};"
    sc1 = f"color:{ACCENT};" if t1_win else f"color:{SUB};"
    sc2 = f"color:{ACCENT};" if t2_win else f"color:{SUB};"
    map_no = f"第 {map_index + 1} 张" if match.best_of > 1 else "单图"
    half = (
        f'<div style="font-size:14px;color:{FAINT};margin-top:5px;">半场 {_esc(m.halves)}</div>'
        if m.halves
        else ""
    )

    # 顶部结果面板:BO3/5 = 系列赛进程大比分;BO1 = 本图赛果(同款居中大版式)
    result_panel = (
        _bo1_result_panel(match, m)
        if match.best_of <= 1
        else _series_panel(match, map_index, s1, s2)
    )
    # 本图小结右侧的「队名+本图比分」:BO1 已在上方大面板展示,避免重复 → 省略
    map_result = (
        (
            f'<div style="font-size:21px;font-variant-numeric:tabular-nums;letter-spacing:-0.2px;text-align:right;">'
            f'<span style="{n1}">{_esc(match.team1)}</span> <span style="font-weight:700;{sc1}">{m.team1_score}</span>'
            f'<span style="color:{FAINT3};"> – </span>'
            f'<span style="font-weight:700;{sc2}">{m.team2_score}</span> <span style="{n2}">{_esc(match.team2)}</span>'
            f"</div>"
        )
        if match.best_of > 1
        else ""
    )

    body = f"""
  <div style="display:flex;align-items:center;gap:18px;">
   {event_badge}
   <div style="display:flex;flex-direction:column;gap:3px;min-width:0;">
    <div style="font-size:30px;font-weight:700;color:{INK};letter-spacing:-0.4px;line-height:1.1;">{_esc(match.event_name) or "CS2 比赛"}</div>
    <div style="font-size:17px;color:{SUB};font-weight:500;">{subtitle}</div>
   </div>
  </div>

  {result_panel}

  <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-top:26px;padding:0 2px;">
   <div>
    <div style="display:flex;align-items:center;gap:11px;">
     <span style="font-size:15px;color:{MUTE};font-weight:500;">{map_no}</span>
     <span style="font-size:21px;font-weight:600;color:{INK};letter-spacing:-0.2px;">{_esc(m.name)}</span>
     {_pick_tag(match, m, 18, MUTE)}
    </div>
    {half}
   </div>
   {map_result}
  </div>

  <div style="display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-top:24px;">
   {_rating_table(match.team1, match.team1_logo, m.team1_players, ("win" if t1_win else "lose") if m.winner else None)}
   {_rating_table(match.team2, match.team2_logo, m.team2_players, ("win" if t2_win else "lose") if m.winner else None)}
  </div>

  {_vrs_panel(match)}

  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:30px;
       padding-top:20px;border-top:1px solid {BORDER};">
   <div style="font-size:14px;color:{FAINT};">{_esc(when_text)}</div>
   <div style="font-size:14px;color:{MUTE};">HLTV · <span style="color:{ACCENT};font-weight:600;">hltv.org</span></div>
  </div>"""
    return _shell(body, "44px 48px 40px")


def _rating_table(
    team: str, logo: Optional[str], players: list[PlayerStat], result: Optional[str] = None
) -> str:
    """result: "win" / "lose" / None(未决)。胜方高亮 + 绿 WIN 徽标,负方红 LOSE 徽标。"""
    won = result == "win"
    head_bg = ACCENT_BG if won else PANEL
    head_border = "rgba(196,112,78,0.25)" if won else BORDER_R
    card_border = "1.5px solid rgba(196,112,78,0.5)" if won else f"1px solid {BORDER}"
    name_color = ACCENT_D if won else INK
    badge = _badge(logo, team, 26, ACCENT if won else DARK2, CARD)
    if result == "win":
        tag = (
            f'<span style="font-size:13px;font-weight:800;letter-spacing:0.8px;'
            f'color:{WIN_C};margin-left:7px;">WIN</span>'
        )
    elif result == "lose":
        tag = (
            f'<span style="font-size:13px;font-weight:800;letter-spacing:0.8px;'
            f'color:{LOSE_C};margin-left:7px;">LOSE</span>'
        )
    else:
        tag = ""

    rows = ""
    for idx, p in enumerate(sorted(players, key=lambda x: x.rating, reverse=True)):
        top = "" if idx == 0 else f"border-top:1px solid {BORDER_S};"
        kd = p.kd
        kd_span = (
            f'<span style="font-size:14px;color:{MUTE};font-variant-numeric:tabular-nums;'
            f'letter-spacing:0.3px;min-width:52px;text-align:right;">{kd}</span>'
            if kd
            else '<span style="min-width:52px;"></span>'
        )
        rows += (
            f'<div style="display:flex;justify-content:space-between;align-items:center;padding:13px 20px;{top}">'
            f'<span style="display:flex;align-items:center;min-width:0;">'
            f'<span style="font-size:16px;color:{ROW};overflow:hidden;text-overflow:ellipsis;'
            f'white-space:nowrap;">{_esc(p.nick)}</span>'
            f"{_stars(majors.player_titles(p.nick), 11)}</span>"
            f'<div style="display:flex;align-items:center;gap:14px;">{kd_span}'
            f'<span style="font-size:17px;font-weight:600;color:{_rating_color(p.rating)};'
            f'font-variant-numeric:tabular-nums;min-width:38px;text-align:right;">{p.rating:.2f}</span></div></div>'
        )
    if not rows:
        rows = f'<div style="padding:15px 20px;color:{FAINT};font-size:15px;">评分待更新</div>'

    return (
        f'<div style="border:{card_border};border-radius:16px;overflow:hidden;background:{INNER};">'
        f'<div style="display:flex;align-items:center;gap:11px;padding:15px 20px;background:{head_bg};'
        f'border-bottom:1px solid {head_border};">{badge}'
        f'<span style="display:flex;align-items:center;min-width:0;">'
        f'<span style="font-size:18px;font-weight:600;color:{name_color};overflow:hidden;'
        f'text-overflow:ellipsis;white-space:nowrap;">{_esc(team)}</span>'
        f"{_stars(majors.team_titles(team), 12)}</span>{tag}</div>"
        f"<div>{rows}</div></div>"
    )


async def render_map_card(match: MatchDetail, map_index: int, when_text: str) -> bytes:
    return await _render_png(build_card_html(match, map_index, when_text))


# ———————————————————— 开赛卡(订阅的战队/选手比赛开始) ————————————————————
def _start_team_col(
    name: str, logo: Optional[str], rank: Optional[int],
    players: list[tuple[str, str]], align: str,
) -> str:
    badge = _badge(logo, name, 76, DARK, CARD)
    rank_html = (
        f'<div style="font-size:14px;color:{MUTE};font-weight:500;">世界第 {rank} 位</div>'
        if rank
        else ""
    )
    ai = "flex-start" if align == "left" else "flex-end"
    ta = "left" if align == "left" else "right"
    # 星标随列对齐镜像:左列星在名字右侧,右列星在名字左侧(始终朝向卡片中间)
    side = "right" if align == "left" else "left"

    def _nick_row(nk: str) -> str:
        st = _stars(majors.player_titles(nk), 10, side)
        txt = (
            f'<span style="font-size:16px;color:{SUB};letter-spacing:-0.1px;">{_esc(nk)}</span>'
        )
        inner = f"{txt}{st}" if side == "right" else f"{st}{txt}"
        return (
            f'<div style="display:flex;align-items:center;justify-content:{ai};'
            f'padding:3px 0;">{inner}</div>'
        )

    nicks = "".join(
        _nick_row(nk) for _pid, nk in players
    ) or f'<div style="font-size:14px;color:{FAINT};padding:3px 0;">阵容待定</div>'
    tstars = _stars(majors.team_titles(name), 14, side)
    tname = (
        f'<span style="font-size:26px;font-weight:700;color:{INK};letter-spacing:-0.3px;'
        f'line-height:1.1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">'
        f'{_esc(name) or "待定"}</span>'
    )
    name_row = (
        f'<div style="display:flex;align-items:center;justify-content:{ai};max-width:100%;">'
        f'{tname}{tstars}</div>'
        if side == "right"
        else (
            f'<div style="display:flex;align-items:center;justify-content:{ai};max-width:100%;">'
            f"{tstars}{tname}</div>"
        )
    )
    return (
        f'<div style="display:flex;flex-direction:column;align-items:{ai};gap:9px;flex:1;'
        f'min-width:0;text-align:{ta};">{badge}{name_row}{rank_html}'
        f'<div style="margin-top:12px;display:flex;flex-direction:column;">{nicks}</div></div>'
    )


def build_match_start_html(
    match: MatchDetail,
    lineups: list[LineupTeam],
    when_text: str,
    start_text: str,
) -> str:
    by_ord = {t.ordinal: t for t in lineups}
    l1, l2 = by_ord.get(1), by_ord.get(2)
    p1 = l1.players if l1 else []
    p2 = l2.players if l2 else []
    r1 = l1.rank if l1 else None
    r2 = l2.rank if l2 else None

    parts = []
    if match.stage:
        parts.append(_esc(match.stage))
    parts.append(f"BO{match.best_of}")
    parts.append("LAN" if match.is_lan else "线上")
    subtitle = " · ".join(parts)
    event_badge = _badge(match.event_logo, match.event_name, 60, DARK, CARD)

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div style="display:flex;align-items:center;gap:18px;min-width:0;">
    {event_badge}
    <div style="display:flex;flex-direction:column;gap:3px;min-width:0;">
     <div style="font-size:30px;font-weight:700;color:{INK};letter-spacing:-0.4px;line-height:1.1;">{_esc(match.event_name) or "CS2 比赛"}</div>
     <div style="font-size:17px;color:{SUB};font-weight:500;">{subtitle}</div>
    </div>
   </div>
   <div style="flex:none;background:{ACCENT_BG};color:{ACCENT_D};font-size:15px;font-weight:700;
        padding:8px 16px;border-radius:999px;letter-spacing:0.3px;">开赛提醒</div>
  </div>

  <div style="margin-top:30px;background:{PANEL};border:1px solid {BORDER};border-radius:18px;
       padding:30px 26px;display:flex;align-items:center;gap:16px;">
   {_start_team_col(match.team1, match.team1_logo, r1, p1, "left")}
   <div style="flex:none;display:flex;flex-direction:column;align-items:center;gap:8px;padding:0 4px;">
    <div style="font-size:40px;font-weight:800;color:{ACCENT};letter-spacing:1px;">VS</div>
    <div style="font-size:14px;color:{MUTE};white-space:nowrap;">{_esc(start_text)}</div>
   </div>
   {_start_team_col(match.team2, match.team2_logo, r2, p2, "right")}
  </div>

  {_vrs_panel(match)}

  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:28px;
       padding-top:20px;border-top:1px solid {BORDER};">
   <div style="font-size:14px;color:{FAINT};">{_esc(when_text)}</div>
   <div style="font-size:14px;color:{MUTE};">HLTV · <span style="color:{ACCENT};font-weight:600;">hltv.org</span></div>
  </div>"""
    return _shell(body, "44px 48px 40px")


async def render_match_start_card(
    match: MatchDetail,
    lineups: list[LineupTeam],
    when_text: str,
    start_text: str,
) -> bytes:
    return await _render_png(build_match_start_html(match, lineups, when_text, start_text))


# ———————————————————— 赛事列表卡(/cs2 赛事) ————————————————————
def _fmt_range(start_ms: int, end_ms: int) -> str:
    """毫秒时间戳 → "7月21日 – 7月26日"(北京时间);跨年补年份。"""
    if not start_ms:
        return ""
    s = datetime.fromtimestamp(start_ms / 1000, CN_TZ)
    txt = f"{s.month}月{s.day}日"
    if s.year != datetime.now(CN_TZ).year:
        txt = f"{s.year}年" + txt
    if end_ms and end_ms != start_ms:
        e = datetime.fromtimestamp(end_ms / 1000, CN_TZ)
        txt += f" – {e.month}月{e.day}日"
    return txt


def build_events_html(events: list[EventDetail], when_text: str) -> str:
    rows = ""
    n = len(events)
    for i, e in enumerate(events):
        date = _fmt_range(e.start_unix, e.end_unix) or _esc(e.date_text)
        teams = f"{e.teams} 支队伍" if e.teams.isdigit() else _esc(e.teams)
        badge = _badge(e.logo, e.name, 56, ACCENT, CARD)
        bb = "" if i == n - 1 else f"border-bottom:1px solid {BORDER_R};"
        rows += (
            f'<div style="display:flex;align-items:center;gap:20px;padding:22px 4px;{bb}">'
            f"{badge}"
            f'<div style="flex:1;min-width:0;">'
            f'<div style="font-size:22px;font-weight:600;color:{INK};letter-spacing:-0.2px;">{_esc(e.name)}</div>'
            f'<div style="font-size:16px;color:{MUTE};margin-top:3px;">{_esc(e.location)}</div></div>'
            f'<div style="text-align:right;flex:none;">'
            f'<div style="font-size:20px;color:{INK};font-variant-numeric:tabular-nums;">{date}</div>'
            f'<div style="font-size:16px;color:{MUTE};margin-top:3px;">{teams}</div></div></div>'
        )

    body = f"""
  <div style="display:flex;align-items:flex-start;justify-content:space-between;">
   <div>
    <div style="font-size:27px;letter-spacing:-0.4px;color:{INK};"><span style="font-weight:700;">顶级赛事</span> <span style="font-weight:500;color:{SUB};">· 未来 3 个月</span></div>
    <div style="font-size:15px;color:{FAINT};margin-top:6px;">数据来源 HLTV · {_esc(when_text)}</div>
   </div>
   <div style="font-size:17px;color:{MUTE};font-weight:500;white-space:nowrap;padding-top:4px;">共 <span style="color:{INK};font-weight:600;">{n}</span> 项</div>
  </div>
  <div style="margin-top:22px;border-top:1px solid {LINE};">
{rows}
  </div>"""
    return _shell(body, "40px 48px 30px")


async def render_events_card(events: list[EventDetail], when_text: str) -> bytes:
    return await _render_png(build_events_html(events, when_text))


# ———————————————————— 今日赛程卡(/cs2 日程) ————————————————————
def _fmt_time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, CN_TZ).strftime("%H:%M")


def _event_mark(logo: Optional[str], size: int = 24) -> str:
    """赛事分组头的小标记:有 logo 用 logo,否则赤陶圆角方块(菱形点)。"""
    img = _logo_plain(logo, size)
    if img:
        return (
            f'<span style="width:{size}px;height:{size}px;display:inline-flex;'
            f'align-items:center;justify-content:center;flex:none;">{img}</span>'
        )
    dot = round(size * 0.375)
    return (
        f'<span style="width:{size}px;height:{size}px;border-radius:7px;background:{ACCENT};'
        f"display:inline-flex;align-items:center;justify-content:center;flex:none;"
        f'box-shadow:0 1px 2px rgba(196,112,78,0.4);">'
        f'<span style="width:{dot}px;height:{dot}px;background:{CARD};border-radius:2px;'
        f'transform:rotate(45deg);"></span></span>'
    )


def _sched_logo(url: Optional[str], name: str = "", size: int = 22, dim: bool = False) -> str:
    """队标;有缓存 logo 用 logo,缺图则回退到深色首字母圆徽(与赛程/战报卡一致,不再留空白
    ——HLTV 图床受 Cloudflare 限流,队标字节常抓不到,留空看着像坏图)。无队名的占位(如
    未定对阵)仍用等大空占位,保证队标列竖直对齐。dim=已结束比赛的败者,置灰调浅。"""
    img = _logo_plain(url, size)
    if img:
        inner = (
            f'<span style="display:inline-flex;align-items:center;justify-content:center;'
            f'width:{size}px;height:{size}px;">{img}</span>'
        )
    elif name:
        inner = _circle(name, size, DARK2, CARD)
    else:
        return f'<span style="display:inline-block;width:{size}px;height:{size}px;"></span>'
    return _dim(inner) if dim else inner


def _sched_center(m: ScheduledMatch) -> str:
    """行中列:待开始 = "vs";进行中 = 目前大比分(赤陶)或 "vs";已结束 = 赛果,
    胜方绿 / 负方红(bo1 单场比分、bo3/5 大场比分,由 /results 天然给出)。"""
    if m.status == "finished" and m.score1 is not None and m.score2 is not None:
        c1 = GOOD if m.winner == "team1" else BAD
        c2 = GOOD if m.winner == "team2" else BAD
        return (
            f'<span style="font-size:18px;font-weight:700;font-variant-numeric:tabular-nums;'
            f'white-space:nowrap;"><span style="color:{c1};">{m.score1}</span>'
            f'<span style="color:{FAINT3};font-weight:500;padding:0 3px;">:</span>'
            f'<span style="color:{c2};">{m.score2}</span></span>'
        )
    if m.status == "live" and m.score1 is not None and m.score2 is not None:
        return (
            f'<span style="font-size:18px;font-weight:700;color:{ACCENT};'
            f'font-variant-numeric:tabular-nums;white-space:nowrap;">'
            f'{m.score1}<span style="font-weight:500;padding:0 3px;">:</span>{m.score2}</span>'
        )
    return f'<span style="font-size:13px;color:{FAINT};font-weight:500;">vs</span>'


def _sched_left(m: ScheduledMatch) -> str:
    """行左列:开始/结束时间;进行中显示 LIVE 徽标(卡上拿不到开赛时间)。"""
    if m.status == "live":
        return (
            f'<div style="display:inline-flex;align-items:center;gap:6px;">'
            f'<span style="width:7px;height:7px;border-radius:50%;background:{ACCENT};"></span>'
            f'<span style="font-size:14px;color:{ACCENT};font-weight:700;'
            f'letter-spacing:0.5px;">LIVE</span></div>'
        )
    color = FAINT if m.status == "finished" else ACCENT
    return (
        f'<div style="font-size:18px;color:{color};font-weight:500;'
        f'font-variant-numeric:tabular-nums;">{_fmt_time(m.start_unix)}</div>'
    )


def _sched_divider(status: str) -> str:
    """状态分割线:已结束 / 进行中 / 待开始 段落之间,细线夹一个小标签。"""
    label = {"finished": "已结束", "live": "进行中", "upcoming": "待开始"}.get(status, "")
    color = ACCENT if status == "live" else FAINT
    dot = (
        f'<span style="width:5px;height:5px;border-radius:50%;background:{ACCENT};"></span>'
        if status == "live"
        else ""
    )
    line = f'<span style="flex:1;height:1px;background:{LINE};"></span>'
    return (
        f'<div style="display:flex;align-items:center;gap:10px;padding:9px 4px;">'
        f'{line}{dot}<span style="font-size:12px;color:{color};font-weight:600;'
        f'letter-spacing:2px;">{label}</span>{line}</div>'
    )


def _sched_row(m: ScheduledMatch, last: bool) -> str:
    t1 = _esc(m.team1) if m.team1 else "待定"
    t2 = _esc(m.team2) if m.team2 else "待定"
    bo = m.best_of.upper() if m.best_of else ""
    right = {"finished": "已结束", "live": bo or "进行中"}.get(m.status, bo)
    right_color = ACCENT if m.status == "live" else FAINT
    name_color = SUB if m.status == "finished" else INK  # 已结束整行收敛,让比分红绿成为焦点
    bb = "" if last else f"border-bottom:1px solid {BORDER_R};"
    # 已结束比赛:败者队标置灰调浅(胜者正常);进行中/待开始两队均正常
    dim1 = m.status == "finished" and m.winner == "team2"
    dim2 = m.status == "finished" and m.winner == "team1"
    # 已结束:胜方一侧叠赤陶像素渐变(队名后最浓、朝外侧消散);外层容器 relative 承托叠层
    won = m.status == "finished" and m.winner in ("team1", "team2")
    wash = _win_wash_sched("left" if m.winner == "team1" else "right") if won else ""
    # 中间用固定列:队1名 | 队1标 | vs/比分 | 队2标 | 队2名 —— 队标/中列固定 → 竖直对齐
    return (
        f'<div style="position:relative;overflow:hidden;{bb}">{wash}'
        f'<div style="position:relative;z-index:1;display:grid;grid-template-columns:74px 1fr 54px;'
        f'align-items:center;padding:16px 4px;">'
        f"{_sched_left(m)}"
        f'<div style="display:grid;grid-template-columns:1fr 24px 64px 24px 1fr;align-items:center;gap:12px;">'
        f'<span style="display:flex;align-items:baseline;justify-content:flex-end;gap:9px;min-width:0;">'
        f"{_vrs_tag(m.team1, dim=dim1)}"
        f'<span style="min-width:0;font-size:18px;font-weight:500;color:{name_color};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{t1}</span></span>'
        f'<span style="display:flex;justify-content:center;">{_sched_logo(m.team1_logo, m.team1, dim=dim1)}</span>'
        f'<span style="display:flex;justify-content:center;">{_sched_center(m)}</span>'
        f'<span style="display:flex;justify-content:center;">{_sched_logo(m.team2_logo, m.team2, dim=dim2)}</span>'
        f'<span style="display:flex;align-items:baseline;justify-content:flex-start;gap:9px;min-width:0;">'
        f'<span style="min-width:0;font-size:18px;font-weight:500;color:{name_color};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{t2}</span>'
        f"{_vrs_tag(m.team2, dim=dim2)}</span></div>"
        f'<div style="text-align:right;font-size:14px;color:{right_color};font-weight:500;white-space:nowrap;">{right}</div></div></div>'
    )


def _recap_row(m: ScheduledMatch) -> str:
    """战报摘要的一行(紧凑版 _sched_row):时间 · 队标+队名 比分 队名+队标。

    空档期(上一比赛日已打完、下一比赛日还没开)时附在卡片顶部,让"昨晚打成啥样"
    和"接下来看什么"能一眼看全,又不跟主排期抢视觉重量——整行走 SUB/FAINT 弱化。
    """
    t1 = _esc(m.team1) if m.team1 else "待定"
    t2 = _esc(m.team2) if m.team2 else "待定"
    c1 = GOOD if m.winner == "team1" else BAD
    c2 = GOOD if m.winner == "team2" else BAD
    score = (
        f'<span style="color:{c1};">{m.score1}</span>'
        f'<span style="color:{FAINT3};font-weight:500;padding:0 2px;">:</span>'
        f'<span style="color:{c2};">{m.score2}</span>'
        if m.score1 is not None and m.score2 is not None
        else f'<span style="color:{FAINT};">–</span>'
    )
    # 与主排期的已结束行同款处理:胜方一侧叠赤陶像素渐变、败方队标置灰,一眼看出谁赢了
    # (紧凑行用 _win_wash_recap:同样的方向与消散,颗粒和浓度按行高缩了一档)。
    won = m.winner in ("team1", "team2")
    wash = _win_wash_recap("left" if m.winner == "team1" else "right") if won else ""
    return (
        f'<div style="position:relative;overflow:hidden;border-radius:10px;">{wash}'
        f'<div style="position:relative;z-index:1;display:grid;'
        f'grid-template-columns:56px 1fr 44px 1fr;align-items:center;gap:10px;padding:7px 2px;">'
        f'<span style="font-size:14px;color:{FAINT};font-variant-numeric:tabular-nums;">'
        f"{_fmt_time(m.start_unix)}</span>"
        f'<span style="display:flex;align-items:center;justify-content:flex-end;gap:7px;min-width:0;">'
        f'{_vrs_tag(m.team1, size=11, dim=m.winner == "team2")}'
        f'<span style="font-size:15px;color:{SUB};overflow:hidden;text-overflow:ellipsis;'
        f'white-space:nowrap;">{t1}</span>{_sched_logo(m.team1_logo, m.team1, size=18, dim=m.winner == "team2")}</span>'
        f'<span style="text-align:center;font-size:15px;font-weight:700;'
        f'font-variant-numeric:tabular-nums;white-space:nowrap;">{score}</span>'
        f'<span style="display:flex;align-items:center;gap:7px;min-width:0;">'
        f'{_sched_logo(m.team2_logo, m.team2, size=18, dim=m.winner == "team1")}'
        f'<span style="font-size:15px;color:{SUB};overflow:hidden;text-overflow:ellipsis;'
        f'white-space:nowrap;">{t2}</span>'
        f'{_vrs_tag(m.team2, size=11, dim=m.winner == "team1")}</span></div></div>'
    )


def _recap_block(recap: list[ScheduledMatch], label: str) -> str:
    """战报摘要区块:浅色底 + 标题行 + 若干紧凑赛果行。"""
    rows = "".join(_recap_row(m) for m in sorted(recap, key=lambda m: m.start_unix))
    return (
        f'<div style="margin-top:24px;padding:14px 18px 10px;border-radius:14px;'
        f'background:rgba(31,28,23,0.035);border:1px solid {BORDER_R};">'
        f'<div style="font-size:13px;color:{MUTE};font-weight:600;letter-spacing:1px;'
        f'padding-bottom:6px;">{_esc(label)}</div>{rows}</div>'
    )


def build_schedule_html(
    matches: list[ScheduledMatch],
    when_text: str,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    recap: Optional[list[ScheduledMatch]] = None,
    recap_label: Optional[str] = None,
    vrs: Optional[dict[str, int]] = None,
) -> str:
    with _vrs_scope(vrs):
        return _build_schedule_html(matches, when_text, title, subtitle, recap, recap_label)


def _build_schedule_html(
    matches: list[ScheduledMatch],
    when_text: str,
    title: Optional[str],
    subtitle: Optional[str],
    recap: Optional[list[ScheduledMatch]],
    recap_label: Optional[str],
) -> str:
    # 组内排序:已结束 → 进行中 → 待开始,各按时间序(live 常无时间戳,靠状态位保序)
    rank = {"finished": 0, "live": 1, "upcoming": 2}
    matches = sorted(matches, key=lambda m: (rank.get(m.status, 2), m.start_unix))
    # 按赛事分组;/results 行没有 event_id,统一用赛事名归组,避免同一赛事分成两组
    groups: list[list] = []  # [event_name, event_logo, rows]
    index: dict[str, int] = {}
    for m in matches:
        key = (m.event_name or m.event_id or "").lower()
        if key not in index:
            index[key] = len(groups)
            groups.append([m.event_name, m.event_logo, []])
        g = groups[index[key]]
        g[1] = g[1] or m.event_logo  # 组内任一行有赛事 logo 就用上
        g[2].append(m)

    blocks = ""
    for gi, (ename, elogo, ms) in enumerate(groups):
        mt = "26px" if gi == 0 else "30px"
        rows = ""
        for j, m in enumerate(ms):
            nxt = ms[j + 1] if j + 1 < len(ms) else None
            cut = nxt is not None and nxt.status != m.status  # 状态切换处插分割线
            rows += _sched_row(m, last=(nxt is None or cut))
            if cut and nxt is not None:
                rows += _sched_divider(nxt.status)
        blocks += (
            f'<div style="display:flex;align-items:center;gap:11px;margin-top:{mt};">'
            f"{_event_mark(elogo)}"
            f'<span style="font-size:19px;font-weight:700;color:{INK};letter-spacing:-0.2px;">{_esc(ename)}</span></div>'
            f'<div style="margin-top:14px;border-top:1px solid {LINE};">{rows}</div>'
        )

    n_fin = sum(1 for m in matches if m.status == "finished")
    n_live = sum(1 for m in matches if m.status == "live")
    n_up = len(matches) - n_fin - n_live
    counts = []
    if n_fin:
        counts.append(f'已结束 <span style="color:{INK};font-weight:600;">{n_fin}</span>')
    if n_live:
        counts.append(f'进行中 <span style="color:{ACCENT};font-weight:600;">{n_live}</span>')
    counts.append(f'待开始 <span style="color:{INK};font-weight:600;">{n_up}</span>')
    today = datetime.now(CN_TZ)
    if title:
        head_main = f'<span style="font-weight:700;">{_esc(title)}</span>' + (
            f' <span style="font-weight:500;color:{SUB};">· {_esc(subtitle)}</span>'
            if subtitle
            else ""
        )
    else:
        head_main = (
            f'<span style="font-weight:700;">今日赛程</span> '
            f'<span style="font-weight:500;color:{SUB};">· {today.month}月{today.day}日</span>'
        )
    body = f"""
  <div style="display:flex;align-items:flex-start;justify-content:space-between;">
   <div>
    <div style="font-size:27px;letter-spacing:-0.4px;color:{INK};">{head_main}</div>
    <div style="font-size:15px;color:{FAINT};margin-top:6px;">关注赛事 · 数据来源 HLTV · {_esc(when_text)}</div>
   </div>
   <div style="font-size:17px;color:{MUTE};font-weight:500;white-space:nowrap;padding-top:4px;">{" · ".join(counts)} 场</div>
  </div>
{_recap_block(recap, recap_label) if recap and recap_label else ""}
{blocks}"""
    return _shell(body, "40px 48px 38px")


async def render_schedule_card(
    matches: list[ScheduledMatch],
    when_text: str,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    recap: Optional[list[ScheduledMatch]] = None,
    recap_label: Optional[str] = None,
    vrs: Optional[dict[str, int]] = None,
) -> bytes:
    return await _render_png(
        build_schedule_html(matches, when_text, title, subtitle, recap, recap_label, vrs)
    )


# ═══════════════════ 赛程卡(/cs2 赛程 · 整届赛事结构:小组赛/瑞士轮 + 淘汰赛)═══════════════════
# 一张卡里按阶段呈现某届正在进行的赛事的完整赛程:瑞士轮(逐轮战绩列)、淘汰赛(对阵树)。
# 沿用暖米色审美;紧凑的对阵单元(bracket cell)与瑞士轮小卡是本卡新增的可复用组件。

_WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _fmt_dt(ms: int) -> str:
    """毫秒 → 北京时间的排期标注;不显示年份,显示 "M月D日 周X HH:MM"。"""
    if not ms:
        return "待定"
    d = datetime.fromtimestamp(ms / 1000, CN_TZ)
    return f"{d.month}月{d.day}日 {_WEEKDAYS_CN[d.weekday()]} {d.strftime('%H:%M')}"


def _slot_name(team: SlotTeam) -> str:
    return _esc(team.name) if team.known else (_esc(team.desc) if team.desc else "待定")


def _slot_badge(team: SlotTeam, size: int, dim: bool = False) -> str:
    """对阵占位徽标:确定用队标/首字母;未定用淡色空心占位,保持对齐。
    dim=已结束比赛的败者,置灰调浅。"""
    if team.known:
        badge = _badge(team.logo, team.name, size, DARK2, CARD)
        return _dim(badge) if dim else badge
    return (
        f'<span style="width:{size}px;height:{size}px;border-radius:50%;flex:none;'
        f'border:1.5px dashed {BORDER};display:inline-block;"></span>'
    )


# ———————————————————— 淘汰赛对阵单元 + 对阵树 ————————————————————
def _mu_foot(mu: Matchup, compact: bool = False, base_ms: int = 0) -> str:
    """对阵格脚注:时间 + BOx。

    compact=按比赛日分列时用,日期已在列头,格内只留时刻;但比赛日会跨午夜(欧洲赛事
    常打到次日 01:30),这种场次标上"次日",免得与列头日期打架。base_ms=该列的基准日。
    """
    bo = f"BO{mu.best_of}" if mu.best_of else ""
    if compact and not (mu.live or mu.finished):
        if mu.start_unix:
            d = datetime.fromtimestamp(mu.start_unix / 1000, CN_TZ)
            cross = (
                base_ms
                and d.date() != datetime.fromtimestamp(base_ms / 1000, CN_TZ).date()
            )
            prefix = "次日 " if cross else ""
            left = (
                f'<span style="color:{SUB};font-variant-numeric:tabular-nums;">'
                f"{prefix}{d:%H:%M}</span>"
            )
        else:
            left = f'<span style="color:{FAINT};">待定</span>'
        bo_html = f'<span style="color:{MUTE};">{bo}</span>' if bo else ""
        return (
            f'<div style="display:flex;align-items:center;justify-content:space-between;'
            f'margin-top:9px;font-size:12.5px;font-weight:500;">{left}{bo_html}</div>'
        )
    if mu.live:
        left = (
            f'<span style="display:inline-flex;align-items:center;gap:5px;">'
            f'<span style="width:6px;height:6px;border-radius:50%;background:{ACCENT};"></span>'
            f'<span style="color:{ACCENT};font-weight:700;letter-spacing:0.5px;">LIVE</span></span>'
        )
    elif mu.finished:
        left = f'<span style="color:{FAINT};">已结束</span>'
    else:
        left = f'<span style="color:{SUB};">{_fmt_dt(mu.start_unix)}</span>'
    bo_html = f'<span style="color:{MUTE};">{bo}</span>' if bo else ""
    return (
        f'<div style="display:flex;align-items:center;justify-content:space-between;'
        f'margin-top:9px;font-size:12.5px;font-weight:500;">{left}{bo_html}</div>'
    )


def _mu_team_row(
    team: SlotTeam,
    score: Optional[int],
    win: bool,
    lose: bool,
    size: int = 22,
    lead: bool = False,
) -> str:
    """lead=直播中暂时领先:只把比分点亮成赤陶,不动队名/不叠胜方渐变(还没赢)。"""
    name_col = INK if win else (SUB if lose else ROW)
    name_wt = "700" if win else "500"
    if not team.known:
        name_col, name_wt = FAINT2, "500"
    sc = ""
    if score is not None:
        sc_col = ACCENT if (win or lead) else (FAINT3 if lose else SUB)
        sc = (
            f'<span style="font-size:16px;font-weight:700;color:{sc_col};'
            f'font-variant-numeric:tabular-nums;min-width:16px;text-align:right;">{score}</span>'
        )
    return (
        f'<div style="display:flex;align-items:center;gap:9px;">'
        f"{_slot_badge(team, size, dim=lose)}"
        f'<span style="flex:1;min-width:0;font-size:15px;font-weight:{name_wt};color:{name_col};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_slot_name(team)}</span>'
        f'{_vrs_tag(team.name, size=11, dim=lose) if team.known else ""}{sc}</div>'
    )


def _bracket_team_row(
    team: SlotTeam, score: Optional[int], win: bool, lose: bool, lead: bool = False
) -> str:
    """淘汰赛对阵行;胜方整行叠一层赤陶像素渐变(从队标向比分消散)。"""
    row = _mu_team_row(team, score, win, lose, lead=lead)
    if not win:
        return row
    return (
        f'<div style="position:relative;overflow:hidden;border-radius:8px;">{_win_wash_row()}'
        f'<div style="position:relative;z-index:1;">{row}</div></div>'
    )


def _bracket_cell(mu: Matchup, compact: bool = False, base_ms: int = 0) -> str:
    w1 = mu.winner == "team1"
    w2 = mu.winner == "team2"
    accent = mu.live
    border = f"1.5px solid {ACCENT}" if accent else f"1px solid {BORDER}"
    bg = ACCENT_BG if accent else INNER
    # 直播中且已有大比分(BO3/BO5 打完了小场):领先方比分点亮,平手时两边都中性
    live_sc = mu.live and mu.score1 is not None and mu.score2 is not None
    l1 = bool(live_sc and mu.score1 > mu.score2)
    l2 = bool(live_sc and mu.score2 > mu.score1)
    return (
        f'<div style="border:{border};border-radius:13px;background:{bg};padding:12px 13px;">'
        f"{_bracket_team_row(mu.team1, mu.score1, w1, w2, l1)}"
        f'<div style="height:1px;background:{BORDER_S};margin:9px 0;"></div>'
        f"{_bracket_team_row(mu.team2, mu.score2, w2, w1, l2)}"
        f"{_mu_foot(mu, compact, base_ms)}</div>"
    )


def _round_col(rnd: BracketRound, extra_html: str = "") -> str:
    cells = "".join(_bracket_cell(m) for m in rnd.matchups)
    pos = "position:relative;" if extra_html else ""
    return (
        f'<div style="flex:1;min-width:186px;display:flex;flex-direction:column;">'
        f'<div style="font-size:13px;font-weight:700;color:{MUTE};letter-spacing:0.3px;'
        f'text-align:center;padding-bottom:12px;">{_esc(rnd.name)}</div>'
        f'<div style="flex:1;{pos}display:flex;flex-direction:column;justify-content:space-around;gap:14px;">'
        f"{cells}{extra_html}</div></div>"
    )


def _third_place_block(third: BracketRound) -> str:
    """季军赛小块:放进总决赛所在列的下半区留白——一个小标题 + 一个对阵框,不再单独成节。"""
    cells = "".join(_bracket_cell(m) for m in third.matchups)
    return (
        f"<div>"
        f'<div style="font-size:13px;font-weight:700;color:{MUTE};letter-spacing:0.3px;'
        f'text-align:center;padding-bottom:12px;">季军赛</div>'
        f"{cells}</div>"
    )


def _day_head(ms: int) -> str:
    d = datetime.fromtimestamp(ms / 1000, CN_TZ)
    return f"{d.month}月{d.day}日 {_WEEKDAYS_CN[d.weekday()]}"


def _round_day_columns(rnd: BracketRound) -> Optional[str]:
    """单轮多场 → **按比赛日分列**:一天一列,列头标日期,格内只留开赛时刻。

    「胜者挑对手」的赛制(BLAST Bounty)只公布下一轮,于是常出现"只有一轮已知、这一轮
    16 场、摊在 4 个晚上"的情形。按比赛日分列比无脑网格直观得多——一眼看出"周二这
    4 场、周三那 4 场";列数不合适(1 列或多于 5 列会挤)时返回 None,交给网格兜底。
    比赛日的定义与 /cs2 日程 共用 ``hltv.cluster_match_days``。
    """
    days = cluster_match_days(rnd.matchups)
    rest = [m for m in rnd.matchups if not m.start_unix]
    n = len(days) + (1 if rest else 0)
    if not 2 <= n <= 5:
        return None
    groups = [(_day_head(d[0].start_unix), d[0].start_unix, d) for d in days]
    if rest:
        groups.append(("待定", 0, rest))
    cols = ""
    for head, base, ms in groups:
        cells = "".join(_bracket_cell(m, compact=True, base_ms=base) for m in ms)
        cols += (
            f'<div style="flex:1;min-width:176px;display:flex;flex-direction:column;">'
            f'<div style="font-size:12.5px;font-weight:600;color:{SUB};text-align:center;'
            f'padding-bottom:10px;border-bottom:1px solid {BORDER_S};margin-bottom:12px;'
            f'white-space:nowrap;">{_esc(head)}</div>'
            f'<div style="display:flex;flex-direction:column;gap:12px;">{cells}</div></div>'
        )
    return (
        f'<div style="flex:1;display:flex;flex-direction:column;">'
        f'<div style="font-size:13px;font-weight:700;color:{MUTE};letter-spacing:0.3px;'
        f'text-align:center;padding-bottom:14px;">{_esc(rnd.name)}</div>'
        f'<div style="display:flex;gap:22px;align-items:flex-start;">{cols}</div></div>'
    )


def _round_grid(rnd: BracketRound) -> str:
    """单轮多场的兜底布局:等宽网格(比赛日分不出合适列数时用)。"""
    cols = 3 if len(rnd.matchups) >= 9 else 2
    cells = "".join(_bracket_cell(m) for m in rnd.matchups)
    return (
        f'<div style="flex:1;display:flex;flex-direction:column;">'
        f'<div style="font-size:13px;font-weight:700;color:{MUTE};letter-spacing:0.3px;'
        f'text-align:center;padding-bottom:12px;">{_esc(rnd.name)}</div>'
        f'<div style="display:grid;grid-template-columns:repeat({cols},minmax(186px,1fr));gap:12px 16px;">'
        f"{cells}</div></div>"
    )


# 单轮超过这么多场就不再堆成一根长柱(优先按比赛日分列,分不出来才用等宽网格)
_ROUND_GRID_MIN = 6


def _bracket_row(
    rounds: list[BracketRound], tier: str = "", third: Optional[BracketRound] = None
) -> str:
    if not rounds:
        return ""
    third_html = _third_place_block(third) if third else ""
    if len(rounds) == 1 and len(rounds[0].matchups) >= _ROUND_GRID_MIN:
        cols = _round_day_columns(rounds[0]) or _round_grid(rounds[0])
        if third:  # 网格布局没有"末列",季军赛退化成追加的一列
            cols += f'<div style="flex:none;min-width:186px;">{third_html}</div>'
    else:
        if third and len(rounds) >= 3:
            # 树够深时末列(总决赛)下方有大片留白:季军赛绝对定位在列高 3/4 处,
            # 纵向与下半区半决赛齐平;总决赛本体不参与分配,仍居中——对称构图不破坏。
            third_html = (
                '<div style="position:absolute;top:75%;left:0;right:0;'
                f'transform:translateY(-50%);">{third_html}</div>'
            )
        # 浅树(≤2 列)没有那片留白,季军赛作为末列第二个 flex 项由 space-around 均布
        cols = "".join(
            _round_col(r, third_html if r is rounds[-1] else "") for r in rounds
        )
    tier_html = (
        f'<div style="font-size:13px;font-weight:600;color:{ACCENT_D};'
        f'letter-spacing:1px;margin:2px 0 14px 2px;">{_esc(tier)}</div>'
        if tier
        else ""
    )
    return f'{tier_html}<div style="flex:1;display:flex;gap:16px;align-items:stretch;">{cols}</div>'


def _bracket_summary(rounds: list[BracketRound], lead: str) -> str:
    """赛制概要:尚未产生对阵的轮次用一行 round chips 交代,代替整片"待定 vs 待定"。"""
    chips = ""
    for r in rounds:
        bo_vals = {mu.best_of for mu in r.matchups if mu.best_of}
        bo = f"BO{bo_vals.pop()}" if len(bo_vals) == 1 else ""
        chips += (
            f'<div style="display:inline-flex;align-items:center;gap:8px;background:{INNER};'
            f'border:1px solid {BORDER};border-radius:11px;padding:9px 15px;">'
            f'<span style="font-size:15px;font-weight:600;color:{INK};">{_esc(r.name)}</span>'
            + (
                f'<span style="font-size:12px;font-weight:600;color:{MUTE};">{bo}</span>'
                if bo
                else ""
            )
            + "</div>"
        )
    lead_html = (
        f'<div style="font-size:14px;color:{SUB};margin-bottom:14px;">{_esc(lead)}</div>'
        if lead
        else ""
    )
    return (
        f'<div style="margin-top:18px;">'
        f"{lead_html}"
        f'<div style="display:flex;flex-wrap:wrap;gap:10px;">{chips}</div></div>'
    )


# HLTV 会把季军赛单独挂成一个 bracket placeholder(如 EWC 的 "3rd Place Decider Match"),
# 名字带这些关键词、且整棵树只有一场 —— 这类树不值得单独一节,并入主淘汰赛渲染。
_THIRD_PLACE_RE = re.compile(r"3rd\s*place|third\s*place|consolidation|bronze", re.I)


def _third_place_round(b: Bracket) -> Optional[BracketRound]:
    """若 b 是"独立成树的季军赛"则返回其唯一轮次(名字统一成「季军赛」),否则 None。"""
    rounds = [r for r in b.all_rounds() if r.matchups]
    if len(rounds) != 1 or len(rounds[0].matchups) != 1:
        return None
    text = f"{b.name} {rounds[0].name}"
    if not (_THIRD_PLACE_RE.search(text) or "季军" in text):
        return None
    rounds[0].name = "季军赛"
    return rounds[0]


def _adopt_third_place(
    brackets: list[Bracket],
) -> tuple[list[Bracket], dict[int, BracketRound]]:
    """把独立成树的季军赛摘出来挂到主淘汰赛树上。

    返回 (去掉季军赛树后的列表, {id(宿主树): 季军赛轮})。宿主取页面顺序上它前面最近的
    一棵主树(HLTV 把季军赛紧跟主淘汰赛之后挂),排最前则取其后第一棵;没有可挂靠的
    主树、或宿主已挂过一场(理论上不会发生)时保持原样,仍单独成节兜底。
    """
    third_at: dict[int, BracketRound] = {}
    for i, b in enumerate(brackets):
        r = _third_place_round(b)
        if r is not None:
            third_at[i] = r
    if not third_at or len(third_at) == len(brackets):
        return brackets, {}
    kept_all = [(i, b) for i, b in enumerate(brackets) if i not in third_at]
    kept = [b for _, b in kept_all]
    # 宿主只在主淘汰赛树里选:季军赛挂到小组面板上没有意义
    hosts = [(i, b) for i, b in kept_all if not _is_group_bracket(b)] or kept_all
    adopted: dict[int, BracketRound] = {}
    for i, r in third_at.items():
        prev = [b for j, b in hosts if j < i]
        host = prev[-1] if prev else hosts[0][1]
        if id(host) in adopted:
            kept.append(brackets[i])  # 宿主已有一场季军赛:极罕见,保底单独成节
            continue
        adopted[id(host)] = r
    return kept, adopted


def _is_group_bracket(b: Bracket) -> bool:
    """小组赛对阵树(Group A/B/… 或含「小组」):版式上与主淘汰赛分开,进小组网格。"""
    name = (b.name or "").strip()
    return bool(re.match(r"group\b", name, re.I)) or "小组" in name


def _known_rounds(
    rounds: list[BracketRound], group_like: bool = False
) -> list[BracketRound]:
    rs = [r for r in rounds if not r.is_pending()]
    if group_like:
        rs = [
            r
            for r in rs
            if any(
                mu.finished or mu.live or (mu.team1.known and mu.team2.known)
                for mu in r.matchups
            )
        ]
    return rs


def _bracket_row_cols(
    rounds: list[BracketRound], third: Optional[BracketRound] = None
) -> int:
    if not rounds:
        return 0
    if len(rounds) == 1 and len(rounds[0].matchups) >= _ROUND_GRID_MIN:
        days = cluster_match_days(rounds[0].matchups)
        rest = [m for m in rounds[0].matchups if not m.start_unix]
        n = len(days) + (1 if rest else 0)
        cols = n if 2 <= n <= 5 else (3 if len(rounds[0].matchups) >= 9 else 2)
        return cols + (1 if third else 0)
    return len(rounds)


def _can_pair_lower_finals(
    lo: list[BracketRound], fi: list[BracketRound]
) -> bool:
    return (
        len(lo) == 1
        and len(fi) == 1
        and len(lo[0].matchups) < _ROUND_GRID_MIN
        and len(fi[0].matchups) < _ROUND_GRID_MIN
    )


def _bracket_max_cols(
    b: Bracket, third: Optional[BracketRound] = None, group_like: bool = False
) -> int:
    if b.is_pending():
        return 1
    if b.kind == "single":
        return _bracket_row_cols(_known_rounds(b.upper, group_like), third)
    up = _known_rounds(b.upper, group_like)
    lo = _known_rounds(b.lower, group_like)
    fi = _known_rounds(b.finals, group_like)
    if _can_pair_lower_finals(lo, fi):
        return max(_bracket_row_cols(up), 2)
    return max(
        _bracket_row_cols(up),
        _bracket_row_cols(lo),
        _bracket_row_cols(fi, third),
    )


def _bracket_tree(
    b: Bracket, third_live: Optional[BracketRound] = None, group_like: bool = False
) -> str:
    """一棵对阵树的树体(不含分节标题 / chips 尾巴),主淘汰赛节与小组面板共用。

    ``group_like``:小组树只画真实产生过对阵的轮次——HLTV 的固定树里常带一串
    **实际不会打**的收尾轮次(胜者组决赛/季军赛/总决赛等,小组只打到出线为止),
    这些轮次要么全待定、要么被 /matches 排期回填错挂上主赛段的时间,展示纯属冗余。
    """
    if b.kind == "single":
        return _bracket_row(_known_rounds(b.upper, group_like), third=third_live)
    up = _known_rounds(b.upper, group_like)
    lo = _known_rounds(b.lower, group_like)
    fi = _known_rounds(b.finals, group_like)
    # 4 队 GSL 双败小组常见形态:胜者组 2 轮,而败者组与决赛阶段各只有 1 轮。
    # 将败者组与决赛阶段左右并排在同一行,与上方胜者组两列严格对齐,大幅缩短面板高度。
    if _can_pair_lower_finals(lo, fi):
        parts = []
        if up:
            parts.append(_bracket_row(up, "胜者组 Upper Bracket"))
        left_col = (
            f'<div style="flex:1;min-width:186px;display:flex;flex-direction:column;">'
            f'{_bracket_row(lo, "败者组 Lower Bracket")}</div>'
        )
        right_col = (
            f'<div style="flex:1;min-width:186px;display:flex;flex-direction:column;">'
            f'{_bracket_row(fi, "决赛阶段 Finals", third=third_live)}</div>'
        )
        parts.append(
            f'<div style="display:flex;gap:16px;align-items:stretch;">{left_col}{right_col}</div>'
        )
        return '<div style="display:flex;flex-direction:column;gap:26px;">' + "".join(parts) + "</div>"
    # 季军赛挂到最后一个非空分组(通常是决赛阶段)的末列下
    tiers = [
        (up, "胜者组 Upper Bracket"),
        (lo, "败者组 Lower Bracket"),
        (fi, "决赛阶段 Finals"),
    ]
    last_idx = max((i for i, (rs, _) in enumerate(tiers) if rs), default=-1)
    parts = []
    for i, (rounds, tier) in enumerate(tiers):
        if rounds:
            parts.append(_bracket_row(rounds, tier, third=third_live if i == last_idx else None))
    return '<div style="display:flex;flex-direction:column;gap:26px;">' + "".join(parts) + "</div>"


def _bracket_section(b: Bracket, third: Optional[BracketRound] = None) -> str:
    """主淘汰赛树一节:已产生对阵的轮次画成树,尚未产生的轮次收成一行赛制 chips。

    BLAST Bounty 这类「胜者挑对手」的赛制只公布下一轮,后面几轮长期是空的 —— 把空轮次
    铺成"待定 vs 待定"既占版面又没信息,故拆成"已知树 + 后续轮次摘要"两截。

    ``third``:HLTV 单独挂树的季军赛(见 ``_adopt_third_place``),并入本节渲染——
    已排期的画在总决赛同列下方,尚未产生的收进末尾的赛制 chips。
    小组树不走这里,见 ``_group_stage_section``。
    """
    kind_cn = "单败淘汰" if b.kind == "single" else "双败淘汰"
    caption = " · ".join(x for x in (b.name, kind_cn) if x) or kind_cn
    if b.is_pending():
        extra = [third] if third else []
        return _section("淘汰赛", caption) + _bracket_summary(
            b.all_rounds() + extra, "对阵将在前一阶段结束后产生,当前赛制:"
        )
    third_live = third if third is not None and not third.is_pending() else None
    body = _bracket_tree(b, third_live)
    rest = b.pending_rounds()
    if third is not None and third_live is None:
        rest = [*rest, third]
    tail = (
        _bracket_summary(rest, "")
        if rest
        else ""
    )
    return (
        _section("淘汰赛", caption)
        + f'<div style="margin-top:18px;">{body}</div>'
        + tail
    )


def _group_panel(b: Bracket) -> str:
    """单个小组的面板:米灰底 + 组名标题条,内部是过滤后的小组对阵树。"""
    if b.is_pending():
        body = _bracket_summary(b.all_rounds(), "对阵将在小组抽签/前一阶段后产生:")
    else:
        body = _bracket_tree(b, group_like=True)
    kind_cn = "单败淘汰" if b.kind == "single" else "双败淘汰"
    return (
        f'<div style="background:{PANEL};border:1px solid {BORDER};border-radius:18px;'
        f'padding:20px 22px 24px;">'
        f'<div style="display:flex;align-items:baseline;gap:10px;padding-bottom:13px;'
        f'border-bottom:1px solid {LINE};margin-bottom:18px;">'
        f'<span style="font-size:19px;font-weight:700;color:{INK};letter-spacing:-0.2px;">'
        f"{_esc(b.name)}</span>"
        f'<span style="font-size:12.5px;font-weight:600;color:{MUTE};">{kind_cn}</span></div>'
        f"{body}</div>"
    )


def _group_stage_section(groups: list[Bracket]) -> str:
    """小组赛总节:组内 ≤2 列时 2 组左右并列(或 2×2 网格);组内 ≥3 列(如 8 队大组)
    或只有 1 组时单列纵向排布,防止多列对阵树撑破半宽面板。"""
    kinds = {g.kind for g in groups}
    kind_cn = (
        "双败淘汰" if kinds == {"double"} else "单败淘汰" if kinds == {"single"} else ""
    )
    caption = " · ".join(x for x in (f"{len(groups)} 个小组", kind_cn) if x)
    panels = "".join(_group_panel(g) for g in groups)
    max_cols = max((_bracket_max_cols(g, group_like=True) for g in groups), default=1)
    if len(groups) == 1 or max_cols >= 3:
        grid = f'<div style="display:flex;flex-direction:column;gap:20px;">{panels}</div>'
    else:
        panel_min = 434 if max_cols >= 2 else 260
        grid = (
            f'<div style="display:grid;grid-template-columns:repeat(2,minmax({panel_min}px,1fr));'
            f'gap:20px;align-items:start;">{panels}</div>'
        )
    return _section("小组赛", caption) + f'<div style="margin-top:20px;">{grid}</div>'


# ———————————————————— 瑞士轮 ————————————————————
def _swiss_score(mu: Matchup) -> str:
    """瑞士轮小卡中列:已结束=胜负比分(胜方赤陶),直播=目前大比分 + LIVE,未开始=时间/vs。"""
    if mu.finished and mu.score1 is not None:
        c1 = ACCENT if mu.winner == "team1" else FAINT3
        c2 = ACCENT if mu.winner == "team2" else FAINT3
        return (
            f'<span style="font-size:14px;font-weight:700;font-variant-numeric:tabular-nums;'
            f'white-space:nowrap;"><span style="color:{c1};">{mu.score1}</span>'
            f'<span style="color:{FAINT3};font-weight:500;">:</span>'
            f'<span style="color:{c2};">{mu.score2}</span></span>'
        )
    if mu.live:
        live_tag = (
            f'<span style="font-size:11px;font-weight:700;color:{ACCENT};'
            f'letter-spacing:0.5px;">LIVE</span>'
        )
        if mu.score1 is None or mu.score2 is None:
            return live_tag
        # 大比分已有(BO3/BO5 打完了小场)→ 比分为主、LIVE 收成脚标,别只写"进行中"
        c1 = ACCENT if mu.score1 > mu.score2 else FAINT3
        c2 = ACCENT if mu.score2 > mu.score1 else FAINT3
        return (
            f'<span style="display:inline-flex;flex-direction:column;align-items:center;gap:1px;">'
            f'<span style="font-size:14px;font-weight:700;font-variant-numeric:tabular-nums;'
            f'white-space:nowrap;"><span style="color:{c1};">{mu.score1}</span>'
            f'<span style="color:{FAINT3};font-weight:500;">:</span>'
            f'<span style="color:{c2};">{mu.score2}</span></span>'
            f'<span style="font-size:9px;font-weight:700;color:{ACCENT};'
            f'letter-spacing:0.5px;opacity:0.72;">LIVE</span></span>'
        )
    return f'<span style="font-size:12px;color:{FAINT};font-weight:500;">vs</span>'


def _swiss_mu(mu: Matchup) -> str:
    """瑞士轮一场:队标 + 队名 + 中间比分/vs。
    已结束的对阵:败者队标置灰调浅。"""
    b1 = _slot_badge(mu.team1, 24, dim=(mu.finished and mu.winner == "team2"))
    b2 = _slot_badge(mu.team2, 24, dim=(mu.finished and mu.winner == "team1"))
    n1 = (
        f'<span style="font-size:13px;font-weight:600;color:{INK};min-width:0;'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">'
        f"{_slot_name(mu.team1)}</span>"
    )
    n2 = (
        f'<span style="font-size:13px;font-weight:600;color:{INK};min-width:0;'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right;">'
        f"{_slot_name(mu.team2)}</span>"
    )
    left = (
        f'<span style="display:flex;align-items:center;gap:6px;min-width:0;">{b1}{n1}</span>'
    )
    right = (
        f'<span style="display:flex;align-items:center;justify-content:flex-end;gap:6px;'
        f'min-width:0;">{n2}{b2}</span>'
    )
    live_bd = f"1.5px solid {ACCENT}" if mu.live else f"1px solid {BORDER}"
    bg = ACCENT_BG if mu.live else INNER
    # 已结束:胜方队标一侧叠赤陶像素渐变(外缘最浓、向中间消散);容器 relative 承托叠层
    won = mu.finished and mu.winner in ("team1", "team2")
    wash = _win_wash_swiss("left" if mu.winner == "team1" else "right") if won else ""
    if mu.live:
        schedule = f"LIVE · {_fmt_dt(mu.start_unix)}"
    elif mu.finished:
        schedule = f"已结束 · {_fmt_dt(mu.start_unix)}"
    else:
        schedule = _fmt_dt(mu.start_unix)
    bo = f"BO{mu.best_of}" if mu.best_of else ""
    foot = " · ".join(x for x in (schedule, bo) if x)
    return (
        f'<div style="position:relative;overflow:hidden;border:{live_bd};border-radius:11px;'
        f'background:{bg};">{wash}'
        f'<div style="position:relative;z-index:1;padding:8px 10px;'
        f'display:grid;grid-template-columns:minmax(0,1fr) 44px minmax(0,1fr);'
        f'align-items:center;gap:7px;">'
        f'{left}<span style="display:flex;justify-content:center;">{_swiss_score(mu)}</span>{right}'
        f'<div style="grid-column:1 / -1;display:flex;justify-content:center;'
        f'border-top:1px solid {BORDER_S};margin-top:6px;padding-top:5px;'
        f'font-size:11px;color:{MUTE};font-variant-numeric:tabular-nums;white-space:nowrap;">'
        f"{_esc(foot)}</div></div></div>"
    )


def _swiss_outcome_band(cell) -> str:
    """晋级 / 淘汰的结果带:绿 / 红底色块 + 「已晋级 3:0」标签 + 队标行。
    仿 HLTV——把已定生死的队伍单独成带(绿顶红底),不与本轮对阵混为一谈。"""
    adv = cell.kind == "advanced"
    color, bg, bd = (GOOD, GOOD_BG, GOOD_BD) if adv else (BAD, BAD_BG, BAD_BD)
    label = "已晋级" if adv else "已淘汰"
    logos = "".join(
        f'<span style="width:26px;height:26px;display:inline-flex;align-items:center;'
        f'justify-content:center;flex:none;">'
        f"{_logo_plain(t.logo, 26) or _circle(t.name, 26, DARK2, CARD)}</span>"
        for t in cell.teams
    )
    rec = (
        f'<span style="margin-left:auto;font-size:13px;font-weight:700;color:{color};'
        f'font-variant-numeric:tabular-nums;letter-spacing:0.5px;">{_esc(cell.record)}</span>'
        if cell.record
        else ""
    )
    return (
        f'<div style="border:1px solid {bd};border-radius:12px;background:{bg};padding:10px 12px;">'
        f'<div style="display:flex;align-items:center;gap:7px;margin-bottom:9px;">'
        f'<span style="width:6px;height:6px;border-radius:50%;background:{color};flex:none;"></span>'
        f'<span style="font-size:12px;font-weight:700;color:{color};letter-spacing:1.5px;">{label}</span>'
        f"{rec}</div>"
        f'<div style="display:flex;flex-wrap:wrap;gap:8px;">{logos}</div></div>'
    )


def _swiss_record_pill(rec: str) -> str:
    """战绩池顶部的居中胶囊(如 2:0 / 2:1)。"""
    return (
        f'<div style="text-align:center;margin-bottom:12px;">'
        f'<span style="display:inline-block;background:{PANEL};border-radius:10px;'
        f"padding:5px 17px;font-size:17px;font-weight:700;color:{SUB};"
        f'font-variant-numeric:tabular-nums;letter-spacing:1.5px;">{_esc(rec)}</span></div>'
        if rec
        else ""
    )


def _swiss_pool(cell) -> str:
    """已抽签的战绩池(如 2:0):居中战绩胶囊 + 该池对阵卡(已排期/进行/已完赛)。"""
    inner = "".join(_swiss_mu(m) for m in cell.matchups)
    return (
        f'<div style="display:flex;flex-direction:column;">{_swiss_record_pill(cell.record)}'
        f'<div style="display:flex;flex-direction:column;gap:8px;">{inner}</div></div>'
    )


def _swiss_pool_cluster(cell) -> str:
    """未抽签的下一轮分组池(如 2:1):只展示池中队伍,不配对——配对要等本轮打完才产生。
    未落位的名额用虚线占位,提示该池还会有队伍加入(仿 HLTV「TBD 分组池」)。"""
    badges = "".join(_slot_badge(t, 28) for t in cell.teams)
    box = (
        f'<div style="border:1px dashed {BORDER};border-radius:12px;background:{INNER2};'
        f'padding:11px 12px;">'
        f'<div style="font-size:11px;font-weight:600;color:{MUTE};letter-spacing:1px;'
        f'margin-bottom:9px;">对阵待定</div>'
        f'<div style="display:flex;flex-wrap:wrap;gap:8px;">{badges}</div></div>'
    )
    return (
        f'<div style="display:flex;flex-direction:column;">{_swiss_record_pill(cell.record)}'
        f"{box}</div>"
    )


def _swiss_group_divider() -> str:
    """同一轮里不同战绩池(如 2:1 / 1:2)之间的分割线,让分组更直观。"""
    return f'<div style="height:1px;background:{LINE};margin:18px 4px;flex:none;"></div>'


def _cell_has_known(cell) -> bool:
    """该战绩块是否含已确定的队伍(晋级/淘汰带、分组池成员里有确定队;或对阵里有确定队)。
    注意分组池成员含占位(未知),故须看 `t.known` 而非「是否有 teams」。"""
    if any(t.known for t in cell.teams):
        return True
    return any(m.team1.known or m.team2.known or m.finished or m.live for m in cell.matchups)


def _swiss_section(sw: SwissStage) -> str:
    cols = ""
    for i, col in enumerate(sw.columns):
        # 整列都还没有任何确定的队伍(如更后面的全 TBD 轮)→ 跳过,保持卡片干净
        if not any(_cell_has_known(c) for c in col.cells):
            continue
        adv = [c for c in col.cells if c.kind == "advanced" and c.teams]
        elim = [c for c in col.cells if c.kind == "eliminated" and c.teams]
        pools = [c for c in col.cells if c.kind == "normal" and (c.matchups or c.teams)]

        adv_html = "".join(_swiss_outcome_band(c) for c in adv)
        elim_html = "".join(_swiss_outcome_band(c) for c in elim)
        pool_html = ""
        for pi, c in enumerate(pools):
            if pi:
                pool_html += _swiss_group_divider()
            # 已抽签→对阵卡;未抽签→只列池成员(不配对)
            pool_html += _swiss_pool(c) if c.matchups else _swiss_pool_cluster(c)
        # 保险:即便列被判为「有内容」,若三种渲染块都为空也跳过,绝不留孤零零的轮次标题
        if not (adv_html or elim_html or pool_html):
            continue

        # 列内竖向布局:晋级带顶、对阵池居中、淘汰带底 —— 复刻 HLTV 的「绿升红沉」。
        adv_block = f'<div style="margin-bottom:16px;">{adv_html}</div>' if adv_html else ""
        elim_block = f'<div style="margin-top:16px;">{elim_html}</div>' if elim_html else ""
        middle = (
            f'<div style="flex:1;display:flex;flex-direction:column;">{adv_block}'
            f'<div style="flex:1;display:flex;flex-direction:column;justify-content:center;">'
            f"{pool_html}</div>{elim_block}</div>"
        )

        matchups = [mu for c in col.cells for mu in c.matchups]
        if any(mu.live for mu in matchups):
            head_col, head_txt = ACCENT_D, f"第 {i + 1} 轮 · 进行中"
        elif matchups and all(mu.finished for mu in matchups):
            head_col, head_txt = MUTE, f"第 {i + 1} 轮 · 已结束"
        elif matchups and any(mu.start_unix for mu in matchups):
            head_col, head_txt = SUB, f"第 {i + 1} 轮 · 即将开始"
        elif col.status == "active":
            head_col, head_txt = ACCENT_D, f"第 {i + 1} 轮 · 进行中"
        elif col.status == "finished":
            head_col, head_txt = MUTE, f"第 {i + 1} 轮"
        else:
            head_col, head_txt = FAINT2, f"第 {i + 1} 轮"
        cols += (
            f'<div style="flex:1;min-width:176px;display:flex;flex-direction:column;">'
            f'<div style="font-size:12.5px;font-weight:700;color:{head_col};text-align:center;'
            f'letter-spacing:0.3px;padding-bottom:16px;">{head_txt}</div>'
            f"{middle}</div>"
        )
    if not cols:  # 全部轮次都还没确定队伍(赛事未开打)→ 不铺空节
        return ""
    # align-items:stretch → 各列等高;晋级带顶/淘汰带底靠内层 flex 撑开,呈对角分布
    return (
        _section("小组赛", "瑞士轮 Swiss Stage")
        + f'<div style="margin-top:18px;display:flex;gap:14px;align-items:stretch;">{cols}</div>'
    )


def _swiss_active_cols(sw: Optional[SwissStage]) -> int:
    if not sw:
        return 0
    n = 0
    for col in sw.columns:
        if not any(_cell_has_known(c) for c in col.cells):
            continue
        has_adv = any(c.kind == "advanced" and c.teams for c in col.cells)
        has_elim = any(c.kind == "eliminated" and c.teams for c in col.cells)
        has_pool = any(c.kind == "normal" and (c.matchups or c.teams) for c in col.cells)
        if has_adv or has_elim or has_pool:
            n += 1
    return n


def _schedule_card_min_width(
    sched: EventSchedule,
    live_br: list[Bracket],
    thirds: dict[int, BracketRound],
    group_br: list[Bracket],
) -> str:
    """根据赛程中最大并列列数动态计算卡片 min_width,防止多列对阵在默认窄视口下溢出。"""
    req_content = 0
    for b in live_br:
        t_round = thirds.get(id(b))
        t_live = t_round if t_round is not None and not t_round.is_pending() else None
        cols = _bracket_max_cols(b, t_live, group_like=False)
        if cols >= 3:
            req_content = max(req_content, cols * 204 + (cols - 1) * 16)
    if group_br:
        g_cols = max((_bracket_max_cols(g, group_like=True) for g in group_br), default=1)
        if len(group_br) >= 2 and g_cols == 2:
            req_content = max(req_content, 984)  # 1080px 宽屏卡,容纳 2×2 列小组并排
        elif len(group_br) >= 2 and g_cols == 1:
            req_content = max(req_content, 584)
        elif g_cols >= 3:
            req_content = max(req_content, g_cols * 204 + (g_cols - 1) * 16 + 46)
    s_cols = _swiss_active_cols(sched.swiss)
    if s_cols >= 5:
        req_content = max(req_content, 984)
    elif s_cols == 4:
        req_content = max(req_content, 784)
    elif s_cols == 3:
        req_content = max(req_content, 584)
    if sched.groups and len(sched.groups) >= 2:
        req_content = max(req_content, 640)
    if req_content <= 0:
        return ""
    card_w = min(1200, max(680, req_content + 96))
    return f"{card_w}px"


# ———————————————————— 循环赛积分表(兜底)————————————————————
def _group_section(groups: list[GroupStanding]) -> str:
    blocks = ""
    for g in groups:
        rows = ""
        for r in g.rows:
            badge = _badge(r.get("logo"), r.get("name", ""), 24, DARK2, CARD)
            vals = "".join(
                f'<span style="font-size:14px;color:{SUB};font-variant-numeric:tabular-nums;'
                f'min-width:34px;text-align:center;">{_esc(v)}</span>'
                for v in r.get("cells", [])[:5]
            )
            rows += (
                f'<div style="display:flex;align-items:center;gap:11px;padding:11px 4px;'
                f'border-top:1px solid {BORDER_S};">'
                f'<span style="font-size:14px;color:{MUTE};width:20px;">{_esc(str(r.get("rank", "")))}</span>'
                f'{badge}<span style="flex:1;min-width:0;font-size:15px;color:{INK};font-weight:500;'
                f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_esc(r.get("name", ""))}</span>'
                f'{_vrs_tag(r.get("name", ""), size=11)}{vals}</div>'
            )
        blocks += (
            f'<div style="flex:1;min-width:300px;background:{INNER};border:1px solid {BORDER};'
            f'border-radius:16px;padding:8px 16px 14px;">'
            f'<div style="font-size:16px;font-weight:700;color:{INK};padding:10px 4px 4px;">{_esc(g.name)}</div>'
            f"{rows}</div>"
        )
    return (
        _section("小组赛", "Groups")
        + f'<div style="margin-top:18px;display:flex;flex-wrap:wrap;gap:16px;">{blocks}</div>'
    )


# ———————————————————— 组合成卡 ————————————————————
def _section(cn: str, en: str) -> str:
    return (
        f'<div style="display:flex;align-items:baseline;gap:12px;margin-top:36px;'
        f'padding-bottom:14px;border-bottom:1px solid {LINE};">'
        f'<span style="font-size:23px;font-weight:700;color:{INK};letter-spacing:-0.3px;">{_esc(cn)}</span>'
        f'<span style="font-size:14px;font-weight:500;color:{MUTE};letter-spacing:0.3px;">{_esc(en)}</span></div>'
    )


def _status_pill(status: str) -> str:
    s = (status or "").strip()
    if s.lower() == "live":
        return (
            f'<span style="display:inline-flex;align-items:center;gap:6px;background:{ACCENT_BG};'
            f'border-radius:999px;padding:5px 13px;">'
            f'<span style="width:7px;height:7px;border-radius:50%;background:{ACCENT};"></span>'
            f'<span style="font-size:13px;font-weight:700;color:{ACCENT_D};letter-spacing:0.5px;">进行中</span></span>'
        )
    cn = {"upcoming": "即将开始", "concluded": "已结束", "ongoing": "进行中"}.get(s.lower(), s)
    if not cn:
        return ""
    return (
        f'<span style="display:inline-flex;align-items:center;background:{PANEL};'
        f'border-radius:999px;padding:5px 13px;font-size:13px;font-weight:600;color:{SUB};">{_esc(cn)}</span>'
    )


def build_event_schedule_html(
    sched: EventSchedule, when_text: str, vrs: Optional[dict[str, int]] = None
) -> str:
    with _vrs_scope(vrs):
        return _build_event_schedule_html(sched, when_text)


def _build_event_schedule_html(sched: EventSchedule, when_text: str) -> str:
    badge = _badge(sched.logo, sched.name, 62, DARK, CARD)
    meta_bits = [b for b in (sched.date_text, sched.location) if b]
    meta = " · ".join(_esc(b) for b in meta_bits)
    prize = (
        f'<div style="font-size:16px;color:{INK};font-weight:600;'
        f'font-variant-numeric:tabular-nums;">{_esc(sched.prize)}</div>'
        if sched.prize
        else ""
    )

    swiss_html = _swiss_section(sched.swiss) if sched.swiss else ""
    group_html = _group_section(sched.groups) if sched.groups else ""
    # 独立成树的季军赛并入主淘汰赛节渲染(总决赛下方一框),不再单独占一节
    brackets, thirds = _adopt_third_place(sched.brackets)
    # 小组树(Group A/B/…)与主淘汰赛分开:小组进网格节(2 组并列 / 4 组 2×2)
    group_br = [b for b in brackets if _is_group_bracket(b)]
    main_br = [b for b in brackets if not _is_group_bracket(b)]
    groups_sec = _group_stage_section(group_br) if group_br else ""
    # 已排定对阵的阶段在上、空架阶段在下(赛事页可能同时挂 Stage 1/Stage 2 两棵树)
    live_br = [b for b in main_br if not b.is_pending()]
    pending_br = [b for b in main_br if b.is_pending()]
    # 淘汰赛对阵已排定(有确定队伍/已开打)时置于小组赛之上——此时观众更关心淘汰赛走势;
    # 仍是空架(全 TBD)时垫在末尾,只作赛制概要。
    sections = (
        "".join(_bracket_section(b, thirds.get(id(b))) for b in live_br)
        + groups_sec
        + swiss_html
        + group_html
        + "".join(_bracket_section(b, thirds.get(id(b))) for b in pending_br)
    )
    if not sections:
        sections = (
            f'<div style="margin-top:40px;text-align:center;font-size:16px;color:{MUTE};'
            f'padding:30px;">暂无可展示的赛程结构</div>'
        )

    body = f"""
  <div style="display:flex;align-items:center;gap:18px;">
   {badge}
   <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:5px;">
    <div style="font-size:30px;font-weight:700;color:{INK};letter-spacing:-0.4px;line-height:1.1;">{_esc(sched.name) or "赛程"}</div>
    <div style="font-size:15px;color:{SUB};font-weight:500;">{meta}</div>
   </div>
   <div style="display:flex;flex-direction:column;align-items:flex-end;gap:7px;flex:none;">
    {_status_pill(sched.status)}
    {prize}
   </div>
  </div>
{sections}
  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:34px;
       padding-top:20px;border-top:1px solid {BORDER};">
   <div style="font-size:14px;color:{FAINT};">{_esc(when_text)}</div>
   <div style="font-size:14px;color:{MUTE};">HLTV · <span style="color:{ACCENT};font-weight:600;">hltv.org</span></div>
  </div>"""
    min_w = _schedule_card_min_width(sched, live_br, thirds, group_br)
    return _shell(body, "44px 48px 40px", min_width=min_w)


async def render_event_schedule_card(
    sched: EventSchedule, when_text: str, vrs: Optional[dict[str, int]] = None
) -> bytes:
    return await _render_png(build_event_schedule_html(sched, when_text, vrs))


# ═══════════════════ 帮助卡(/cs2 功能菜单)═══════════════════
# 发 /cs2(无子命令)时用图片展示支持的功能,而非一段文字。两版:
# 公开版(查询 + 订阅)对所有群;管理版(多一节「管理·调试」)只在调试群/超管私聊出现。

# HLTV 的品牌标识:蓝底方块里的「流星 / 彗星」——一道扫向右上的白色曲刃,左下收成
# 卷钩状的彗头,外侧一圈由大到小的尾迹圆点。下面这条路径是照 HLTV 官方 logo(TopLogo2x
# 的方形图标)逐像素描摹、化简、平滑得来的矢量(0–24 viewBox),再按卡片配色改成
# 白色描在赤陶方块上(而非直接贴原图),与三张战报卡的暖米色主题统一。
_HLTV_SWOOSH = (
    "M20.87 7.83 C20.09 8.48 17.65 10.78 15.91 12.0 C14.17 13.22 11.52 14.44 10.43 15.13 "
    "C9.34 15.83 9.56 15.74 9.39 16.17 C9.22 16.61 9.22 17.3 9.39 17.74 C9.56 18.17 10.82 18.61 10.43 18.78 "
    "C10.04 18.95 7.78 19.04 7.04 18.78 C6.3 18.52 6.13 17.7 6.0 17.22 C5.87 16.74 5.83 16.39 6.26 15.91 "
    "C6.69 15.43 7.48 14.87 8.61 14.35 C9.74 13.83 11.78 13.3 13.04 12.78 C14.3 12.26 14.91 12.0 16.17 11.22 "
    "C17.43 10.44 19.83 8.65 20.61 8.09 C21.39 7.52 21.65 7.18 20.87 7.83 Z"
)
# 尾迹圆点(cx, cy, r),沿弧线由大到小
_HLTV_DOTS = (
    (4.67, 17.50, 0.78),
    (4.30, 13.27, 0.66),
    (5.97, 9.27, 0.62),
    (9.00, 6.78, 0.52),
    (12.26, 6.45, 0.46),
    (14.87, 7.04, 0.42),
    (16.57, 8.22, 0.34),
)
# 把描摹坐标(含圆点)整体居中并放大填满图标框
_HLTV_TF = "translate(12 12) scale(1.26) translate(-12.24 -12.48)"


def _help_badge(size: int = 64) -> str:
    """赤陶圆角方块 + 白色 HLTV 流星标识(照官方 logo 描摹的矢量,按卡片配色改色)。"""
    icon = round(size * 0.52)
    dots = "".join(f'<circle cx="{x}" cy="{y}" r="{r}"/>' for x, y, r in _HLTV_DOTS)
    return (
        f'<span style="width:{size}px;height:{size}px;border-radius:{round(size * 0.28)}px;'
        f"background:{ACCENT};display:inline-flex;align-items:center;justify-content:center;"
        f'flex:none;box-shadow:0 5px 14px -5px rgba(196,112,78,0.65);">'
        f'<svg width="{icon}" height="{icon}" viewBox="0 0 24 24" fill="{CARD}">'
        f'<g transform="{_HLTV_TF}"><path d="{_HLTV_SWOOSH}"/>{dots}</g>'
        f"</svg></span>"
    )


def _cmd_pill(cmd: str) -> str:
    return (
        f'<span style="display:inline-block;background:{INNER};border:1px solid {BORDER};'
        f"border-radius:9px;padding:7px 14px;font-size:17px;font-weight:600;color:{ACCENT_D};"
        f'white-space:nowrap;">{_esc(cmd)}</span>'
    )


def _help_tag(text: str) -> str:
    return (
        f'<span style="display:inline-block;margin-left:10px;background:{PANEL};'
        f"border-radius:999px;padding:3px 11px;font-size:12.5px;font-weight:600;"
        f'color:{MUTE};vertical-align:middle;white-space:nowrap;">{_esc(text)}</span>'
    )


def _cmd_row(cmd: str, desc: str, last: bool, tag: str = "") -> str:
    # 命令列宽要容得下最长的 pill(/cs2 订阅 战队 <名字>),否则会盖住右侧描述
    bb = "" if last else f"border-bottom:1px solid {BORDER_R};"
    return (
        f'<div style="display:flex;align-items:center;gap:22px;padding:15px 4px;{bb}">'
        f'<div style="width:228px;flex:none;">{_cmd_pill(cmd)}</div>'
        f'<div style="flex:1;min-width:0;font-size:17px;color:{ROW};line-height:1.4;">'
        f"{_esc(desc)}{_help_tag(tag) if tag else ''}</div></div>"
    )


def _help_section(cn: str, en: str, rows: str) -> str:
    return (
        f'<div style="margin-top:28px;">'
        f'<div style="display:flex;align-items:baseline;gap:10px;padding-bottom:4px;">'
        f'<span style="font-size:18px;font-weight:700;color:{INK};letter-spacing:-0.2px;">{_esc(cn)}</span>'
        f'<span style="font-size:13px;font-weight:500;color:{MUTE};letter-spacing:0.3px;">{_esc(en)}</span></div>'
        f'<div style="border-top:1px solid {LINE};">{rows}</div></div>'
    )


def _callout_row(title: str, text: str) -> str:
    return (
        f'<div style="display:flex;align-items:flex-start;gap:13px;">'
        f'<span style="width:9px;height:9px;border-radius:50%;background:{ACCENT};margin-top:6px;flex:none;"></span>'
        f'<div style="font-size:15.5px;color:{ROW};line-height:1.55;">'
        f'<span style="font-weight:700;color:{ACCENT_D};">{_esc(title)}</span> — {_esc(text)}</div></div>'
    )


def _image_data_uri(data: Optional[bytes]) -> str:
    if not data:
        return ""
    if data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _player_photo(data: Optional[bytes], text: str, width: int = 84, height: int = 104) -> str:
    """选手定妆照:优先内嵌图片,缺失时回退首字母圆徽。"""
    uri = _image_data_uri(data)
    if uri:
        return (
            f'<div style="width:{width}px;height:{height}px;flex:none;background:{DARK};'
            f'border-radius:18px;overflow:hidden;display:flex;align-items:flex-end;'
            f'justify-content:center;">'
            f'<img src="{uri}" style="display:block;width:100%;height:100%;'
            f'object-fit:contain;object-position:center bottom;" alt=""></div>'
        )
    return _circle(text, width, DARK, CARD)


def build_news_html(
    *,
    category: str,
    title: str,
    original_title: str,
    summary: str,
    image_bytes: Optional[bytes],
    pub_time_text: str,
    link: str,
) -> str:
    """Build the HLTV RSS news card using the shared warm visual language."""
    image = _image_data_uri(image_bytes)
    image_html = (
        f'<img src="{image}" style="display:block;width:100%;max-height:430px;'
        f'object-fit:cover;border-radius:18px;border:1px solid {BORDER};margin-top:26px;">'
        if image
        else ""
    )
    original = ""
    if original_title and original_title.strip() != title.strip():
        original = (
            f'<div style="font-size:15px;color:{MUTE};font-weight:500;line-height:1.45;'
            f'margin-top:8px;">{_esc(original_title)}</div>'
        )
    link_html = (
        f'<span style="color:{ACCENT};font-weight:600;">hltv.org · 查看原文</span>'
        if link
        else f'<span style="color:{MUTE};">hltv.org</span>'
    )
    body = f"""
  <div style="display:flex;align-items:center;gap:18px;">
   {_help_badge(62)}
   <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;">
    <div style="font-size:28px;font-weight:700;color:{INK};letter-spacing:-0.3px;line-height:1.1;">
     HLTV 资讯速递
    </div>
    <div style="font-size:15px;color:{SUB};font-weight:500;">Counter-Strike 新闻与转会动态</div>
   </div>
   <div style="display:inline-flex;align-items:center;background:{ACCENT_BG};border:1px solid rgba(196,112,78,0.22);
        border-radius:999px;padding:7px 15px;font-size:14px;font-weight:700;color:{ACCENT_D};white-space:nowrap;">
    {_esc(category)}
   </div>
  </div>
  <div style="margin-top:34px;font-size:34px;line-height:1.25;font-weight:700;color:{INK};
       letter-spacing:-0.45px;">{_esc(title)}</div>
  {original}
  <div style="margin-top:24px;background:{INNER};border:1px solid {BORDER};border-radius:18px;
       padding:22px 24px;font-size:17px;line-height:1.75;color:{ROW};">
   {_esc(summary)}
  </div>
  {image_html}
  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:30px;
       padding-top:18px;border-top:1px solid {BORDER};font-size:14px;color:{FAINT};">
   <span>{_esc(pub_time_text)}</span>
   {link_html}
  </div>"""
    return _shell(body, "42px 46px 36px")


async def render_news_card(
    *,
    category: str,
    title: str,
    original_title: str,
    summary: str,
    image_bytes: Optional[bytes],
    pub_time_text: str,
    link: str,
) -> bytes:
    return await _render_png(
        build_news_html(
            category=category,
            title=title,
            original_title=original_title,
            summary=summary,
            image_bytes=image_bytes,
            pub_time_text=pub_time_text,
            link=link,
        )
    )


def _profile_result_pill(result: str) -> str:
    if result == "win":
        return f'<span style="color:{GOOD};font-weight:800;">胜</span>'
    if result == "loss":
        return f'<span style="color:{BAD};font-weight:800;">负</span>'
    if result == "draw":
        return f'<span style="color:{MUTE};font-weight:800;">平</span>'
    return f'<span style="color:{MUTE};font-weight:700;">—</span>'


def _profile_metric(label: str, value: str, sub: str = "") -> str:
    sub_html = (
        f'<div style="font-size:13px;color:{MUTE};margin-top:4px;">{_esc(sub)}</div>'
        if sub
        else ""
    )
    return (
        f'<div style="flex:1;min-width:0;background:{INNER};border:1px solid {BORDER};'
        f'border-radius:16px;padding:16px 14px;">'
        f'<div style="font-size:13px;font-weight:700;color:{MUTE};'
        f'text-transform:uppercase;">{_esc(label)}</div>'
        f'<div style="font-size:26px;font-weight:800;color:{INK};line-height:1.15;'
        f'margin-top:7px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
        f"{_esc(value)}</div>{sub_html}</div>"
    )


def _profile_recent_rows(items: list, *, show_rating: bool = False) -> str:
    if not items:
        return f'<div style="padding:20px 4px;color:{MUTE};font-size:15px;">暂无近期比赛</div>'
    rows: list[str] = []
    for item in items:
        detail = " · ".join(x for x in (item.date, item.event) if x)
        rating = ""
        if show_rating:
            rating_value = f"{item.rating:.2f}" if item.rating is not None else "—"
            rating_color = _rating_color(item.rating) if item.rating is not None else MUTE
            rating = (
                f'<div style="width:70px;flex:none;text-align:right;font-size:16px;'
                f'font-weight:800;color:{rating_color};white-space:nowrap;">'
                f"{rating_value}</div>"
            )
        rows.append(
            f'<div style="display:flex;align-items:center;gap:14px;padding:14px 4px;'
            f'border-top:1px solid {BORDER_R};">'
            f'<div style="width:36px;flex:none;text-align:center;">'
            f"{_profile_result_pill(item.result)}</div>"
            f'<div style="width:160px;min-width:0;font-size:17px;font-weight:700;'
            f'color:{ROW};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
            f"vs {_esc(item.opponent or 'TBD')}</div>"
            f'<div style="flex:1;min-width:0;font-size:14px;color:{MUTE};'
            f'line-height:1.35;white-space:normal;overflow:visible;">'
            f"{_esc(detail)}</div>"
            f'<div style="width:64px;flex:none;text-align:right;font-size:16px;font-weight:800;'
            f'color:{ROW};white-space:nowrap;">{_esc(item.score or "—")}</div>'
            f"{rating}</div>"
        )
    return "".join(rows)


def build_player_profile_html(
    profile: PlayerProfile, when_text: str, avatar_bytes: Optional[bytes] = None
) -> str:
    """Build the warm player detail card with recent rating, K/D and achievements."""
    identity = " · ".join(x for x in (profile.realname, profile.country, profile.age_text) if x)
    team = profile.team or "无现役战队"
    kd_text = f"{profile.kd:.2f}" if profile.kd is not None else "—"
    maps_text = str(profile.maps) if profile.maps is not None else "—"
    rating_text = f"{profile.rating:.2f}" if profile.rating is not None else "—"
    stat_period = profile.stats_period or "近期统计"
    kd_period = profile.kd_scope or "近期统计"
    major_text = f"{profile.major_wins} 冠 / {profile.major_mvps} MVP"
    avatar_html = _player_photo(avatar_bytes, profile.nick)
    role_bars = "".join(
        f'<div style="display:flex;align-items:center;gap:13px;margin-top:12px;">'
        f'<div style="width:88px;flex:none;font-size:14px;font-weight:700;color:{ROW};">'
        f"{_esc(label)}</div>"
        f'<div style="flex:1;height:9px;background:{PANEL};border-radius:999px;overflow:hidden;">'
        f'<div style="width:{max(0, min(value, 100))}%;height:100%;background:{ACCENT};'
        f'border-radius:999px;"></div></div>'
        f'<div style="width:38px;text-align:right;font-size:14px;font-weight:800;'
        f'color:{ACCENT_D};">{value}</div></div>'
        for label, value in profile.role_stats
    )
    role_panel = (
        f'<div style="flex:0 0 360px;background:{INNER};border:1px solid {BORDER};'
        f'border-radius:18px;padding:20px 22px;">'
        f'<div style="font-size:15px;font-weight:800;color:{INK};">角色评分</div>'
        f'<div style="font-size:12px;color:{MUTE};margin-top:3px;">{_esc(stat_period)}</div>'
        + (
            role_bars
            or f'<div style="margin-top:18px;color:{MUTE};font-size:14px;">暂无角色评分</div>'
        )
        + "</div>"
    )
    achievement_chips = []
    if profile.major_wins:
        achievement_chips.append(f"{profile.major_wins} 次 Major 冠军")
    if profile.major_mvps:
        achievement_chips.append(f"{profile.major_mvps} 次 Major MVP")
    top20_items = [item.strip() for item in re.split(r",\s*", profile.top20_text) if item.strip()]
    achievement_chips.extend(f"Top 20 {item}" for item in top20_items)
    if profile.prize_money:
        achievement_chips.append(f"奖金 {profile.prize_money}")
    achievements = "".join(
        f'<span style="display:inline-flex;align-items:center;background:{ACCENT_BG};'
        f'border:1px solid rgba(196,112,78,0.22);border-radius:12px;padding:7px 13px;'
        f'font-size:14px;font-weight:700;color:{ACCENT_D};margin-right:8px;margin-top:8px;">'
        f"{_esc(item)}</span>"
        for item in achievement_chips
    )
    achievements_empty = (
        f'<div style="margin-top:8px;color:{MUTE};font-size:14px;">'
        "暂无 Major 冠军 / MVP 记录</div>"
    )
    has_ratings = any(m.rating is not None for m in profile.recent_matches)
    recent_subtitle = "最近 5 场 · 比分 / Rating" if has_ratings else "最近 5 场 · 赛果 / 比分"
    body = f"""
  <div style="display:flex;align-items:center;gap:20px;">
   {avatar_html}
   <div style="flex:1;min-width:0;">
    <div style="font-size:34px;font-weight:800;color:{INK};line-height:1.08;
         white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(profile.nick)}</div>
    <div style="font-size:15px;color:{SUB};margin-top:7px;white-space:nowrap;
         overflow:hidden;text-overflow:ellipsis;">{_esc(identity or 'HLTV player')}</div>
   </div>
   <div style="display:flex;align-items:center;gap:11px;background:{INNER};border:1px solid {BORDER};
        border-radius:16px;padding:12px 15px;">
    {_badge(profile.team_logo, team, 38, DARK2, CARD)}
    <div style="text-align:right;">
     <div style="font-size:12px;color:{MUTE};font-weight:700;">CURRENT TEAM</div>
     <div style="font-size:17px;color:{INK};font-weight:800;max-width:240px;
          white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(team)}</div>
    </div>
   </div>
  </div>
  <div style="display:flex;gap:12px;margin-top:30px;">
   {_profile_metric("Rating 3.0", rating_text, stat_period)}
   {_profile_metric("K/D", kd_text, kd_period)}
   {_profile_metric("Maps", maps_text, "计入样本")}
   {_profile_metric("Major", major_text, "冠军 / MVP")}
  </div>
  <div style="display:flex;gap:18px;margin-top:18px;align-items:stretch;">
   {role_panel}
   <div style="flex:1;min-width:0;background:{INNER};border:1px solid {BORDER};
        border-radius:18px;padding:20px 22px;">
    <div style="font-size:15px;font-weight:800;color:{INK};">大赛履历</div>
    <div style="min-height:36px;">{achievements or achievements_empty}</div>
   </div>
  </div>
  <div style="margin-top:28px;border-top:1px solid {LINE};padding-top:18px;">
   <div style="display:flex;align-items:baseline;justify-content:space-between;">
    <div style="font-size:18px;font-weight:800;color:{INK};">近期比赛</div>
    <div style="font-size:13px;color:{MUTE};">{recent_subtitle}</div>
   </div>
   {_profile_recent_rows(profile.recent_matches, show_rating=has_ratings)}
  </div>
  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:26px;
       padding-top:18px;border-top:1px solid {BORDER};font-size:14px;color:{FAINT};">
   <span>{_esc(when_text)}</span>
   <span>数据 · <span style="color:{ACCENT};font-weight:700;">hltv.org/player</span></span>
  </div>"""
    return _shell(body, "42px 48px 38px")


async def render_player_profile_card(
    profile: PlayerProfile, when_text: str, avatar_bytes: Optional[bytes] = None
) -> bytes:
    return await _render_png(build_player_profile_html(profile, when_text, avatar_bytes))


# ———————————————————— 选手六维雷达与正面数据对比 (2~3 人) ————————————————————
_COMPARE_THEMES: tuple[dict[str, str], ...] = (
    {
        "stroke": ACCENT,
        "text": ACCENT_D,
        "bg": ACCENT_BG,
        "fill": "rgba(196,112,78,0.22)",
        "border": "rgba(196,112,78,0.34)",
    },
    {
        "stroke": "#4A6984",
        "text": "#355068",
        "bg": "#E7EFF5",
        "fill": "rgba(74,105,132,0.22)",
        "border": "rgba(74,105,132,0.34)",
    },
    {
        "stroke": GOOD,
        "text": "#45543B",
        "bg": "#E9EFE6",
        "fill": "rgba(94,112,82,0.22)",
        "border": "rgba(94,112,82,0.34)",
    },
)

_RADAR_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("Firepower", "火力"),
    ("Entrying", "突破"),
    ("Trading", "补枪"),
    ("Opening", "首杀"),
    ("Closing", "残局"),
    ("Sniping", "狙击"),
)


def _player_role_map(profile: PlayerProfile) -> dict[str, int]:
    out: dict[str, int] = {}
    for label, val in profile.role_stats:
        key = (label or "").strip().casefold()
        if key and val is not None:
            score = max(0, min(int(val), 100))
            out[key] = score
            if key == "clutching" and "closing" not in out:
                out["closing"] = score
            elif key == "closing" and "clutching" not in out:
                out["clutching"] = score
    return out


def _build_player_radar_svg(profiles: list[PlayerProfile]) -> str:
    """构造内联双色/三色重叠 SVG 正六边形雷达图。"""
    cx, cy = 210.0, 172.0
    radius = 104.0
    role_maps = [_player_role_map(p) for p in profiles[:3]]

    angles = [-90.0 + i * 60.0 for i in range(6)]
    unit_vecs = [(math.cos(math.radians(a)), math.sin(math.radians(a))) for a in angles]

    grid_polys: list[str] = []
    for level in (100, 80, 60, 40, 20):
        r = radius * (level / 100.0)
        pts = " ".join(f"{cx + r * ux:.1f},{cy + r * uy:.1f}" for ux, uy in unit_vecs)
        if level == 100:
            grid_polys.append(
                f'<polygon points="{pts}" fill="rgba(255,255,255,0.65)" '
                f'stroke="rgba(31,28,23,0.14)" stroke-width="1.3"/>'
            )
        else:
            grid_polys.append(
                f'<polygon points="{pts}" fill="none" '
                f'stroke="rgba(31,28,23,0.08)" stroke-width="1" stroke-dasharray="3 3"/>'
            )

    axis_lines = "".join(
        f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{cx + radius * ux:.1f}" '
        f'y2="{cy + radius * uy:.1f}" stroke="rgba(31,28,23,0.10)" stroke-width="1"/>'
        for ux, uy in unit_vecs
    )

    scale_ticks = "".join(
        f'<text x="{cx + 4:.1f}" y="{cy - radius * (lvl / 100.0) + 9:.1f}" '
        f'font-size="9.5" font-weight="600" fill="{FAINT}">{lvl}</text>'
        for lvl in (40, 80)
    )

    player_layers: list[str] = []
    for idx, rmap in enumerate(role_maps):
        th = _COMPARE_THEMES[idx % len(_COMPARE_THEMES)]
        vals = [rmap.get(en.casefold(), 0) for en, _ in _RADAR_DIMENSIONS]
        has_any = any(v > 0 for v in vals)
        coords: list[tuple[float, float]] = []
        for (ux, uy), v in zip(unit_vecs, vals, strict=False):
            r_val = radius * (max(v, 4) / 100.0) if has_any else 0.0
            coords.append((cx + r_val * ux, cy + r_val * uy))
        if has_any:
            pts = " ".join(f"{vx:.1f},{vy:.1f}" for vx, vy in coords)
            player_layers.append(
                f'<polygon points="{pts}" fill="{th["fill"]}" '
                f'stroke="{th["stroke"]}" stroke-width="2.6" stroke-linejoin="round"/>'
            )
            for vx, vy in coords:
                player_layers.append(
                    f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="4.0" '
                    f'fill="{th["stroke"]}" stroke="{CARD}" stroke-width="1.5"/>'
                )

    vertex_labels: list[str] = []
    for i, ((en, cn), (ux, uy)) in enumerate(
        zip(_RADAR_DIMENSIONS, unit_vecs, strict=False)
    ):
        if i == 0:
            lx, ly1, ly2, anchor = cx, cy - radius - 25.0, cy - radius - 10.0, "middle"
        elif i == 3:
            lx, ly1, ly2, anchor = cx, cy + radius + 17.0, cy + radius + 33.0, "middle"
        elif i in (1, 2):
            lx = cx + radius * ux + 12.0
            ly1 = cy + radius * uy - 4.0
            ly2 = cy + radius * uy + 12.0
            anchor = "start"
        else:
            lx = cx + radius * ux - 12.0
            ly1 = cy + radius * uy - 4.0
            ly2 = cy + radius * uy + 12.0
            anchor = "end"

        raw_vals = [rmap.get(en.casefold()) for rmap in role_maps]
        valid_vals = [v for v in raw_vals if v is not None]
        max_v = max(valid_vals) if valid_vals else None
        tspans: list[str] = []
        for idx, v in enumerate(raw_vals):
            if idx > 0:
                tspans.append(f'<tspan fill="{FAINT}" font-weight="600"> / </tspan>')
            th = _COMPARE_THEMES[idx % len(_COMPARE_THEMES)]
            v_str = str(v) if v is not None else "—"
            weight = "800" if (v is not None and max_v is not None and v == max_v) else "600"
            tspans.append(f'<tspan fill="{th["text"]}" font-weight="{weight}">{v_str}</tspan>')

        vertex_labels.append(
            f'<text x="{lx:.1f}" y="{ly1:.1f}" text-anchor="{anchor}" '
            f'font-size="12" font-weight="700" fill="{INK}">{_esc(cn)} {_esc(en)}</text>'
            f'<text x="{lx:.1f}" y="{ly2:.1f}" text-anchor="{anchor}" '
            f'font-size="12">{"".join(tspans)}</text>'
        )

    return (
        '<svg viewBox="0 0 420 340" width="100%" height="auto" '
        'style="display:block;max-width:420px;margin:0 auto;overflow:visible;">'
        f'{"".join(grid_polys)}{axis_lines}{scale_ticks}'
        f'{"".join(player_layers)}{"".join(vertex_labels)}</svg>'
    )


def _build_compare_role_rows(profiles: list[PlayerProfile]) -> str:
    """构造右侧六维（及可选 Utility）能力分项对比条。"""
    role_maps = [_player_role_map(p) for p in profiles[:3]]
    dims = list(_RADAR_DIMENSIONS)
    if any("utility" in rm for rm in role_maps):
        dims.append(("Utility", "道具"))

    rows: list[str] = []
    is_two = len(profiles) == 2
    for idx_d, (en, cn) in enumerate(dims):
        vals = [rm.get(en.casefold()) for rm in role_maps]
        valid = [v for v in vals if v is not None]
        max_v = max(valid) if valid else None
        has_distinct_winner = (
            len(valid) >= 2 and max_v is not None and max_v > 0 and valid.count(max_v) < len(valid)
        )
        mt = "margin-top:0;" if idx_d == 0 else "margin-top:13px;"

        if is_two:
            v0, v1 = vals[0], vals[1]
            s0 = str(v0) if v0 is not None else "—"
            s1 = str(v1) if v1 is not None else "—"
            w0 = max(0, min(v0 or 0, 100))
            w1 = max(0, min(v1 or 0, 100))
            best0 = has_distinct_winner and v0 is not None and v0 == max_v
            best1 = has_distinct_winner and v1 is not None and v1 == max_v
            c0 = _COMPARE_THEMES[0]["text"] if best0 else SUB
            c1 = _COMPARE_THEMES[1]["text"] if best1 else SUB
            fw0 = "800" if best0 else "600"
            fw1 = "800" if best1 else "600"
            rows.append(
                f'<div style="{mt}">'
                f' <div style="display:flex;align-items:center;justify-content:space-between;font-size:13px;margin-bottom:5px;">'
                f'  <span style="width:42px;font-weight:{fw0};color:{c0};font-variant-numeric:tabular-nums;">{s0}</span>'
                f'  <span style="font-weight:700;color:{ROW};">{_esc(cn)} · {_esc(en)}</span>'
                f'  <span style="width:42px;text-align:right;font-weight:{fw1};color:{c1};font-variant-numeric:tabular-nums;">{s1}</span>'
                f' </div>'
                f' <div style="display:flex;align-items:center;gap:6px;">'
                f'  <div style="flex:1;height:8px;background:{PANEL};border-radius:999px;overflow:hidden;display:flex;justify-content:flex-end;">'
                f'   <div style="width:{w0}%;height:100%;background:{_COMPARE_THEMES[0]["stroke"]};border-radius:999px;"></div>'
                f'  </div>'
                f'  <div style="width:2px;height:10px;background:{BORDER};flex:none;"></div>'
                f'  <div style="flex:1;height:8px;background:{PANEL};border-radius:999px;overflow:hidden;">'
                f'   <div style="width:{w1}%;height:100%;background:{_COMPARE_THEMES[1]["stroke"]};border-radius:999px;"></div>'
                f'  </div>'
                f' </div>'
                f'</div>'
            )
        else:
            score_pills: list[str] = []
            bar_tracks: list[str] = []
            for p_idx, v in enumerate(vals):
                th = _COMPARE_THEMES[p_idx % len(_COMPARE_THEMES)]
                v_str = str(v) if v is not None else "—"
                is_best = has_distinct_winner and v is not None and v == max_v
                bg = th["bg"] if is_best else "transparent"
                bd = f"1px solid {th['border']}" if is_best else "1px solid transparent"
                fw = "800" if is_best else "600"
                col = th["text"] if is_best else SUB
                score_pills.append(
                    f'<span style="display:inline-flex;align-items:center;gap:4px;padding:2px 7px;'
                    f'border-radius:999px;background:{bg};border:{bd};font-size:12.5px;'
                    f'font-weight:{fw};color:{col};font-variant-numeric:tabular-nums;">'
                    f'<span style="width:6px;height:6px;border-radius:50%;background:{th["stroke"]};"></span>'
                    f'{v_str}</span>'
                )
                w_pct = max(0, min(v or 0, 100))
                bar_tracks.append(
                    f'<div style="flex:1;height:7px;background:{PANEL};border-radius:999px;overflow:hidden;">'
                    f'<div style="width:{w_pct}%;height:100%;background:{th["stroke"]};border-radius:999px;"></div>'
                    f'</div>'
                )
            rows.append(
                f'<div style="{mt}">'
                f' <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:5px;">'
                f'  <span style="font-size:13px;font-weight:700;color:{ROW};">{_esc(cn)} · {_esc(en)}</span>'
                f'  <div style="display:flex;align-items:center;gap:6px;">{"".join(score_pills)}</div>'
                f' </div>'
                f' <div style="display:flex;align-items:center;gap:6px;">{"".join(bar_tracks)}</div>'
                f'</div>'
            )
    return "".join(rows)


def _build_compare_metric_cards(profiles: list[PlayerProfile]) -> str:
    """构造正面核心指标对比卡片网格（Rating / ADR / KAST / K/D / Maps / Major）。"""
    metrics_spec = [
        (
            "Rating 3.0",
            "综合评分",
            [p.rating for p in profiles],
            [f"{p.rating:.2f}" if p.rating is not None else "—" for p in profiles],
        ),
        (
            "ADR",
            "局均伤害",
            [p.adr for p in profiles],
            [f"{p.adr:.1f}" if p.adr is not None else "—" for p in profiles],
        ),
        (
            "KAST",
            "参战贡献率",
            [p.kast for p in profiles],
            [f"{p.kast:.1f}%" if p.kast is not None else "—" for p in profiles],
        ),
        (
            "K/D Ratio",
            "击杀死亡比",
            [p.kd for p in profiles],
            [f"{p.kd:.2f}" if p.kd is not None else "—" for p in profiles],
        ),
        (
            "Maps",
            "统计样本图数",
            [float(p.maps) if p.maps is not None else None for p in profiles],
            [
                f"{p.maps} (生涯)"
                if p.maps is not None
                and any(
                    kw in (p.stats_period or "").casefold()
                    for kw in ("career", "生涯")
                )
                else (str(p.maps) if p.maps is not None else "—")
                for p in profiles
            ],
        ),
        (
            "Major 荣誉",
            "冠军 / MVP",
            [
                float(max(p.major_wins, majors.player_titles(p.nick)) * 100 + p.major_mvps)
                for p in profiles
            ],
            [
                f"{max(p.major_wins, majors.player_titles(p.nick))} 冠 / {p.major_mvps} MVP"
                for p in profiles
            ],
        ),
    ]

    cards: list[str] = []
    is_two = len(profiles) == 2
    for label, sub_label, raw_vals, disp_vals in metrics_spec:
        valid = [v for v in raw_vals if v is not None]
        max_v = max(valid) if valid else None
        has_distinct_winner = len(valid) >= 2 and max_v is not None and valid.count(max_v) < len(valid)

        if is_two:
            v0, v1 = raw_vals[0], raw_vals[1]
            d0, d1 = disp_vals[0], disp_vals[1]
            win0 = has_distinct_winner and v0 is not None and v0 == max_v
            win1 = has_distinct_winner and v1 is not None and v1 == max_v
            c0 = _COMPARE_THEMES[0]["text"] if win0 else INK
            c1 = _COMPARE_THEMES[1]["text"] if win1 else INK
            bg0 = _COMPARE_THEMES[0]["bg"] if win0 else "transparent"
            bg1 = _COMPARE_THEMES[1]["bg"] if win1 else "transparent"
            bd0 = f"1px solid {_COMPARE_THEMES[0]['border']}" if win0 else "1px solid transparent"
            bd1 = f"1px solid {_COMPARE_THEMES[1]['border']}" if win1 else "1px solid transparent"

            if v0 is not None and v1 is not None and (v0 + v1) > 0:
                pct0 = max(12, min(88, round(v0 / (v0 + v1) * 100)))
                pct1 = 100 - pct0
            else:
                pct0, pct1 = 50, 50

            cards.append(
                f'<div style="background:{INNER};border:1px solid {BORDER};border-radius:16px;padding:14px 16px;">'
                f' <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">'
                f'  <div style="padding:4px 10px;border-radius:10px;background:{bg0};border:{bd0};'
                f'       font-size:20px;font-weight:800;color:{c0};font-variant-numeric:tabular-nums;white-space:nowrap;">{_esc(d0)}</div>'
                f'  <div style="text-align:center;min-width:0;">'
                f'   <div style="font-size:13px;font-weight:800;color:{INK};text-transform:uppercase;">{_esc(label)}</div>'
                f'   <div style="font-size:11.5px;color:{MUTE};margin-top:2px;">{_esc(sub_label)}</div>'
                f'  </div>'
                f'  <div style="padding:4px 10px;border-radius:10px;background:{bg1};border:{bd1};'
                f'       font-size:20px;font-weight:800;color:{c1};font-variant-numeric:tabular-nums;white-space:nowrap;">{_esc(d1)}</div>'
                f' </div>'
                f' <div style="margin-top:10px;height:6px;background:{PANEL};border-radius:999px;overflow:hidden;display:flex;">'
                f'  <div style="width:{pct0}%;height:100%;background:{_COMPARE_THEMES[0]["stroke"]};"></div>'
                f'  <div style="width:{pct1}%;height:100%;background:{_COMPARE_THEMES[1]["stroke"]};"></div>'
                f' </div>'
                f'</div>'
            )
        else:
            cells: list[str] = []
            for p_idx, (p, v, d) in enumerate(
                zip(profiles, raw_vals, disp_vals, strict=False)
            ):
                th = _COMPARE_THEMES[p_idx % len(_COMPARE_THEMES)]
                is_win = has_distinct_winner and v is not None and v == max_v
                bg = th["bg"] if is_win else PANEL
                bd = f"1px solid {th['border']}" if is_win else f"1px solid {BORDER_S}"
                col = th["text"] if is_win else INK
                cells.append(
                    f'<div style="flex:1;min-width:0;background:{bg};border:{bd};border-radius:12px;'
                    f'padding:8px 10px;text-align:center;">'
                    f' <div style="font-size:11.5px;font-weight:700;color:{MUTE};white-space:nowrap;'
                    f'      overflow:hidden;text-overflow:ellipsis;">{_esc(p.nick)}</div>'
                    f' <div style="font-size:17px;font-weight:800;color:{col};margin-top:4px;'
                    f'      font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;'
                    f'      text-overflow:ellipsis;">{_esc(d)}</div>'
                    f'</div>'
                )
            cards.append(
                f'<div style="background:{INNER};border:1px solid {BORDER};border-radius:16px;padding:14px 16px;">'
                f' <div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:10px;">'
                f'  <span style="font-size:14px;font-weight:800;color:{INK};text-transform:uppercase;">{_esc(label)}</span>'
                f'  <span style="font-size:12px;color:{MUTE};">{_esc(sub_label)}</span>'
                f' </div>'
                f' <div style="display:flex;gap:8px;">{"".join(cells)}</div>'
                f'</div>'
            )

    return (
        '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;">'
        + "".join(cards)
        + "</div>"
    )


def _build_compare_hero(
    profiles: list[PlayerProfile], avatars: list[Optional[bytes]]
) -> str:
    """构造顶部选手对称头卡（2 人左右镜像对称 / 3 人三列并排）。"""
    if len(profiles) == 2:
        p0, p1 = profiles[0], profiles[1]
        av0 = _player_photo(avatars[0] if len(avatars) > 0 else None, p0.nick, 76, 94)
        av1 = _player_photo(avatars[1] if len(avatars) > 1 else None, p1.nick, 76, 94)
        id0 = " · ".join(x for x in (p0.realname, p0.country, p0.age_text) if x) or "HLTV Player"
        id1 = " · ".join(x for x in (p1.realname, p1.country, p1.age_text) if x) or "HLTV Player"
        t0 = p0.team or "无现役战队"
        t1 = p1.team or "无现役战队"
        st0 = _stars(max(p0.major_wins, majors.player_titles(p0.nick)), 14, "right")
        st1 = _stars(max(p1.major_wins, majors.player_titles(p1.nick)), 14, "left")
        th0, th1 = _COMPARE_THEMES[0], _COMPARE_THEMES[1]

        return f"""
  <div style="margin-top:22px;background:{PANEL};border:1px solid {BORDER};border-radius:20px;padding:22px 24px;
       display:flex;align-items:center;justify-content:space-between;gap:16px;">
   <!-- 左选手 -->
   <div style="flex:1;min-width:0;display:flex;align-items:center;gap:16px;">
    <div style="width:5px;height:88px;border-radius:999px;background:{th0['stroke']};flex:none;"></div>
    {av0}
    <div style="flex:1;min-width:0;">
     <div style="display:flex;align-items:center;gap:6px;font-size:26px;font-weight:800;color:{INK};
          white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
      <span>{_esc(p0.nick)}</span>{st0}
     </div>
     <div style="font-size:13.5px;color:{SUB};margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
      {_esc(id0)}
     </div>
     <div style="display:inline-flex;align-items:center;gap:8px;margin-top:10px;background:{INNER};
          border:1px solid {BORDER};border-radius:12px;padding:5px 11px;max-width:100%;">
      {_badge(p0.team_logo, t0, 22, DARK2, CARD)}
      <span style="font-size:13.5px;font-weight:700;color:{INK};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
       {_esc(t0)}
      </span>
     </div>
    </div>
   </div>

   <!-- VS 徽章 -->
   <div style="flex:none;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:0 6px;">
    <div style="width:48px;height:48px;border-radius:50%;background:{INNER};border:1px solid {BORDER};
         display:flex;align-items:center;justify-content:center;font-size:16px;font-weight:900;color:{ACCENT_D};
         box-shadow:0 6px 16px -8px rgba(31,28,23,0.22);">VS</div>
   </div>

   <!-- 右选手 (镜像对称) -->
   <div style="flex:1;min-width:0;display:flex;align-items:center;justify-content:flex-end;gap:16px;">
    <div style="flex:1;min-width:0;text-align:right;display:flex;flex-direction:column;align-items:flex-end;">
     <div style="display:flex;align-items:center;justify-content:flex-end;gap:6px;font-size:26px;font-weight:800;
          color:{INK};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;">
      {st1}<span>{_esc(p1.nick)}</span>
     </div>
     <div style="font-size:13.5px;color:{SUB};margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;">
      {_esc(id1)}
     </div>
     <div style="display:inline-flex;align-items:center;gap:8px;margin-top:10px;background:{INNER};
          border:1px solid {BORDER};border-radius:12px;padding:5px 11px;max-width:100%;">
      <span style="font-size:13.5px;font-weight:700;color:{INK};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
       {_esc(t1)}
      </span>
      {_badge(p1.team_logo, t1, 22, DARK2, CARD)}
     </div>
    </div>
    {av1}
    <div style="width:5px;height:88px;border-radius:999px;background:{th1['stroke']};flex:none;"></div>
   </div>
  </div>"""

    cols: list[str] = []
    for idx, p in enumerate(profiles[:3]):
        th = _COMPARE_THEMES[idx % len(_COMPARE_THEMES)]
        av = _player_photo(avatars[idx] if idx < len(avatars) else None, p.nick, 64, 80)
        ident = " · ".join(x for x in (p.country, p.age_text) if x) or p.realname or "HLTV Player"
        team = p.team or "无现役战队"
        st = _stars(max(p.major_wins, majors.player_titles(p.nick)), 13, "right")
        cols.append(
            f'<div style="background:{PANEL};border:1px solid {BORDER};border-top:4px solid {th["stroke"]};'
            f'border-radius:18px;padding:16px 16px;display:flex;align-items:center;gap:13px;min-width:0;">'
            f' {av}'
            f' <div style="flex:1;min-width:0;">'
            f'  <div style="display:flex;align-items:center;gap:5px;font-size:21px;font-weight:800;color:{INK};'
            f'       white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
            f'   <span>{_esc(p.nick)}</span>{st}'
            f'  </div>'
            f'  <div style="font-size:12.5px;color:{SUB};margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
            f'   {_esc(ident)}'
            f'  </div>'
            f'  <div style="display:inline-flex;align-items:center;gap:6px;margin-top:8px;background:{INNER};'
            f'       border:1px solid {BORDER};border-radius:10px;padding:4px 9px;max-width:100%;">'
            f'   {_badge(p.team_logo, team, 20, DARK2, CARD)}'
            f'   <span style="font-size:12.5px;font-weight:700;color:{INK};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
            f'    {_esc(team)}'
            f'   </span>'
            f'  </div>'
            f' </div>'
            f'</div>'
        )
    return (
        f'<div style="margin-top:22px;display:grid;grid-template-columns:repeat({len(cols)},minmax(0,1fr));gap:14px;">'
        + "".join(cols)
        + "</div>"
    )


def _build_compare_recent_columns(profiles: list[PlayerProfile]) -> str:
    """构造底部 2~3 列近期 5 场比赛状态对比面板。"""
    cols: list[str] = []
    for idx, p in enumerate(profiles[:3]):
        th = _COMPARE_THEMES[idx % len(_COMPARE_THEMES)]
        matches = p.recent_matches[:5]
        wins = sum(1 for m in matches if m.result == "win")
        losses = sum(1 for m in matches if m.result == "loss")
        rec_tag = f"{wins}胜 {losses}负" if matches else "暂无记录"

        if not matches:
            rows_html = f'<div style="padding:14px 4px;font-size:13.5px;color:{MUTE};">暂无近期比赛记录</div>'
        else:
            row_items: list[str] = []
            for m_idx, m in enumerate(matches):
                bt = "" if m_idx == 0 else f"border-top:1px solid {BORDER_R};"
                r_badge = ""
                if m.rating is not None:
                    r_col = _rating_color(m.rating)
                    r_badge = (
                        f'<span style="font-size:13px;font-weight:800;color:{r_col};'
                        f'margin-left:6px;font-variant-numeric:tabular-nums;">{m.rating:.2f}</span>'
                    )
                row_items.append(
                    f'<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 2px;{bt}">'
                    f' <div style="display:flex;align-items:center;gap:8px;min-width:0;flex:1;">'
                    f'  <span style="width:24px;flex:none;text-align:center;font-size:13.5px;">{_profile_result_pill(m.result)}</span>'
                    f'  <span style="font-size:14px;font-weight:700;color:{ROW};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
                    f'   vs {_esc(m.opponent or "TBD")}'
                    f'  </span>'
                    f' </div>'
                    f' <div style="display:flex;align-items:center;flex:none;font-size:13.5px;font-weight:800;color:{INK};font-variant-numeric:tabular-nums;">'
                    f'  <span>{_esc(m.score or "—")}</span>{r_badge}'
                    f' </div>'
                    f'</div>'
                )
            rows_html = "".join(row_items)

        cols.append(
            f'<div style="background:{INNER};border:1px solid {BORDER};border-radius:16px;padding:14px 16px;min-width:0;">'
            f' <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid {BORDER_S};">'
            f'  <div style="display:flex;align-items:center;gap:7px;min-width:0;">'
            f'   <span style="width:8px;height:8px;border-radius:50%;background:{th["stroke"]};flex:none;"></span>'
            f'   <span style="font-size:14.5px;font-weight:800;color:{INK};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(p.nick)}</span>'
            f'  </div>'
            f'  <span style="font-size:12px;font-weight:700;color:{th["text"]};background:{th["bg"]};padding:2px 8px;border-radius:999px;white-space:nowrap;">'
            f'   近 {len(matches)} 场 · {rec_tag}'
            f'  </span>'
            f' </div>'
            f' {rows_html}'
            f'</div>'
        )

    return (
        f'<div style="display:grid;grid-template-columns:repeat({len(cols)},minmax(0,1fr));gap:14px;margin-top:12px;">'
        + "".join(cols)
        + "</div>"
    )


def build_player_compare_html(
    profiles: list[PlayerProfile],
    when_text: str,
    avatars: Optional[list[Optional[bytes]]] = None,
) -> str:
    """构造 2~3 名选手的六维雷达与正面数据同屏对比卡 HTML。"""
    if len(profiles) < 2:
        raise ValueError("build_player_compare_html requires at least 2 PlayerProfile items")
    profiles = profiles[:3]
    avatar_list = list(avatars or [])
    while len(avatar_list) < len(profiles):
        avatar_list.append(None)

    career_flags = [
        any(kw in (p.stats_period or "").casefold() for kw in ("career", "生涯"))
        for p in profiles
    ]
    if all(career_flags):
        period_text = "生涯统计窗口（近 3 个月无比赛）"
    elif any(career_flags):
        recent_period = next(
            (
                p.stats_period
                for p, is_c in zip(profiles, career_flags, strict=False)
                if p.stats_period and not is_c
            ),
            "近 3 个月统计",
        )
        period_text = f"{recent_period} · 0 图休赛选手自动回退生涯数据"
    else:
        period_text = (
            next((p.stats_period for p in profiles if p.stats_period), "")
            or "近 3 个月统计窗口"
        )
    top_badge = "三人同屏 · 巅峰对决" if len(profiles) == 3 else "六维雷达 · 正面PK"

    legend_pills = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:6px;padding:4px 10px;'
        f'border-radius:999px;background:{_COMPARE_THEMES[idx]["bg"]};'
        f'border:1px solid {_COMPARE_THEMES[idx]["border"]};font-size:12.5px;'
        f'font-weight:800;color:{_COMPARE_THEMES[idx]["text"]};">'
        f'<span style="width:8px;height:8px;border-radius:50%;background:{_COMPARE_THEMES[idx]["stroke"]};"></span>'
        f'{_esc(p.nick)}</span>'
        for idx, p in enumerate(profiles)
    )

    hero_html = _build_compare_hero(profiles, avatar_list)
    metrics_html = _build_compare_metric_cards(profiles)
    radar_svg = _build_player_radar_svg(profiles)
    role_rows = _build_compare_role_rows(profiles)
    recent_cols = _build_compare_recent_columns(profiles)

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div>
    <div style="font-size:27px;letter-spacing:-0.4px;color:{INK};">
     <span style="font-weight:800;">选手数据对比</span>
     <span style="font-weight:500;color:{SUB};">· PLAYER COMPARISON</span>
    </div>
    <div style="font-size:14.5px;color:{FAINT};margin-top:5px;">
     {_esc(period_text)} · 数据来源 HLTV
    </div>
   </div>
   <div style="background:{ACCENT_BG};color:{ACCENT_D};border:1px solid rgba(196,112,78,0.22);
        font-size:14px;font-weight:700;padding:7px 15px;border-radius:999px;white-space:nowrap;">
    {top_badge}
   </div>
  </div>

  {hero_html}

  <div style="margin-top:22px;">
   <div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:12px;">
    <div style="font-size:17px;font-weight:800;color:{INK};">正面核心数据 · HEAD-TO-HEAD METRICS</div>
    <div style="font-size:12.5px;color:{MUTE};">占优指标高亮显示</div>
   </div>
   {metrics_html}
  </div>

  <div style="display:flex;gap:16px;margin-top:20px;align-items:stretch;">
   <!-- 左侧：重叠 SVG 六维雷达图 -->
   <div style="flex:0 0 430px;background:{INNER};border:1px solid {BORDER};border-radius:18px;
        padding:18px 18px 14px;display:flex;flex-direction:column;justify-content:space-between;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
     <div style="font-size:15.5px;font-weight:800;color:{INK};">六维角色雷达</div>
     <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">{legend_pills}</div>
    </div>
    {radar_svg}
   </div>

   <!-- 右侧：六维分项对称条 -->
   <div style="flex:1;min-width:0;background:{INNER};border:1px solid {BORDER};border-radius:18px;
        padding:18px 20px;display:flex;flex-direction:column;justify-content:space-between;">
    <div>
     <div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:14px;">
      <div style="font-size:15.5px;font-weight:800;color:{INK};">六维能力分拆</div>
      <div style="font-size:12px;color:{MUTE};">0–100 角色评分</div>
     </div>
     {role_rows}
    </div>
   </div>
  </div>

  <div style="margin-top:22px;border-top:1px solid {LINE};padding-top:18px;">
   <div style="display:flex;align-items:baseline;justify-content:space-between;">
    <div style="font-size:17px;font-weight:800;color:{INK};">近期比赛状态 · RECENT 5 MATCHES</div>
    <div style="font-size:12.5px;color:{MUTE};">最近 5 场完赛记录</div>
   </div>
   {recent_cols}
  </div>

  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:24px;
       padding-top:16px;border-top:1px solid {BORDER};font-size:14px;color:{FAINT};">
   <span>{_esc(when_text)}</span>
   <span>数据 · <span style="color:{ACCENT};font-weight:700;">hltv.org/player</span></span>
  </div>"""
    return _shell(body, "40px 44px 36px")


async def render_player_compare_card(
    profiles: list[PlayerProfile],
    when_text: str,
    avatars: Optional[list[Optional[bytes]]] = None,
) -> bytes:
    return await _render_png(build_player_compare_html(profiles, when_text, avatars))


def build_team_profile_html(profile: TeamProfile, when_text: str) -> str:
    """Build the warm team detail card with rankings, roster and recent results."""
    world_rank = f"#{profile.world_rank}" if profile.world_rank else "—"
    regional = (
        f"#{profile.regional_rank} {profile.region}".strip()
        if profile.regional_rank
        else "—"
    )
    vrs_rank = f"#{profile.vrs_rank}" if profile.vrs_rank else "—"
    avg_age = f"{profile.average_age:.1f}" if profile.average_age is not None else "—"
    coach = profile.coach or "—"
    roster_head = (
        f'<div style="display:grid;grid-template-columns:minmax(0,1fr) 130px 110px;'
        f'gap:12px;padding:0 4px 10px;border-bottom:1px solid {LINE};font-size:13px;'
        f'font-weight:800;color:{MUTE};">'
        f'<div>选手</div><div>状态</div><div style="text-align:right;">Rating 3.0</div></div>'
    )
    roster_rows_list: list[str] = []
    for player in profile.roster:
        player_rating = f"{player.rating:.2f}" if player.rating is not None else "—"
        rating_color = _rating_color(player.rating) if player.rating is not None else MUTE
        roster_rows_list.append(
            f'<div style="display:grid;grid-template-columns:minmax(0,1fr) 130px 110px;'
            f'gap:12px;align-items:center;padding:14px 4px;border-bottom:1px solid {BORDER_R};">'
            f'<div style="font-size:18px;font-weight:800;color:{ROW};white-space:nowrap;'
            f'overflow:hidden;text-overflow:ellipsis;">{_esc(player.nick)}</div>'
            f'<div style="font-size:13px;font-weight:700;'
            f'color:{GOOD if player.status == "STARTER" else MUTE};'
            f'white-space:nowrap;">{_esc(player.status or "现役")}</div>'
            f'<div style="text-align:right;font-size:18px;font-weight:800;'
            f'color:{rating_color};">{player_rating}</div></div>'
        )
    roster_rows = "".join(roster_rows_list)
    roster_rows = roster_rows or (
        f'<div style="padding:20px 4px;color:{MUTE};font-size:15px;">暂无阵容数据</div>'
    )
    body = f"""
  <div style="display:flex;align-items:center;gap:20px;">
   {_badge(profile.logo, profile.name, 76, DARK, CARD)}
   <div style="flex:1;min-width:0;">
    <div style="font-size:34px;font-weight:800;color:{INK};line-height:1.08;
         white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(profile.name)}</div>
    <div style="font-size:15px;color:{SUB};margin-top:7px;">
     {_esc(profile.country or "International")} · 教练 {_esc(coach)}
    </div>
   </div>
   <div style="display:flex;gap:10px;">
    <div style="text-align:right;background:{ACCENT_BG};border:1px solid rgba(196,112,78,0.22);
         border-radius:16px;padding:10px 16px;">
     <div style="font-size:12px;color:{ACCENT_D};font-weight:800;">HLTV</div>
     <div style="font-size:24px;color:{ACCENT_D};font-weight:900;">{_esc(world_rank)}</div>
    </div>
    <div style="text-align:right;background:{INNER};border:1px solid {BORDER};
         border-radius:16px;padding:10px 16px;">
     <div style="font-size:12px;color:{MUTE};font-weight:800;">VRS</div>
     <div style="font-size:24px;color:{INK};font-weight:900;">{_esc(vrs_rank)}</div>
    </div>
   </div>
  </div>
  <div style="display:flex;gap:12px;margin-top:30px;">
   {_profile_metric("世界排名", world_rank, "HLTV")}
   {_profile_metric("地区排名", regional, "HLTV")}
   {_profile_metric("Valve 排名", vrs_rank, f"{profile.vrs_region} #{profile.vrs_regional_rank}" if profile.vrs_regional_rank else "VRS")}
   {_profile_metric("平均年龄", avg_age, f"近况 {profile.win_rate or '—'} 胜率")}
  </div>
  <div style="display:flex;gap:18px;margin-top:18px;align-items:stretch;">
   <div style="flex:1;min-width:0;background:{INNER};border:1px solid {BORDER};
        border-radius:18px;padding:20px 22px;">
    <div style="display:flex;align-items:baseline;justify-content:space-between;
         margin-bottom:10px;">
     <div style="font-size:18px;font-weight:800;color:{INK};">当前阵容</div>
     <div style="font-size:13px;color:{MUTE};">HLTV Rating 3.0 · 队内周期</div>
    </div>
    {roster_head}{roster_rows}
   </div>
  </div>
  <div style="margin-top:28px;border-top:1px solid {LINE};padding-top:18px;">
   <div style="display:flex;align-items:baseline;justify-content:space-between;">
    <div style="font-size:18px;font-weight:800;color:{INK};">近期战绩</div>
    <div style="font-size:13px;color:{MUTE};">
     最近 5 场 · 比分 · 当前连胜 {_esc(profile.win_streak or "0")}
    </div>
   </div>
   {_profile_recent_rows(profile.recent_results)}
  </div>
  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:26px;
       padding-top:18px;border-top:1px solid {BORDER};font-size:14px;color:{FAINT};">
   <span>{_esc(when_text)}</span>
   <span>数据 · <span style="color:{ACCENT};font-weight:700;">hltv.org/team</span></span>
  </div>"""
    return _shell(body, "42px 48px 38px")


async def render_team_profile_card(profile: TeamProfile, when_text: str) -> bytes:
    return await _render_png(build_team_profile_html(profile, when_text))


def _ranking_team_row(t: dict, is_last: bool = False) -> str:
    rk = int(t.get("rank") or 0)
    name = str(t.get("name") or "")
    pts = t.get("points")
    reg = str(t.get("region") or "").strip()
    players = t.get("players") or []
    logo_url = t.get("logo_url")
    country = str(t.get("country") or "").strip()
    rank_change = str(t.get("rank_change") or "").strip()

    if rk == 1:
        rk_badge = (
            '<div style="width:28px;height:28px;border-radius:8px;background:#D48B28;color:#FFF;'
            'display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:900;'
            'box-shadow:0 3px 8px -2px rgba(212,139,40,0.55);flex:none;">1</div>'
        )
    elif rk == 2:
        rk_badge = (
            '<div style="width:28px;height:28px;border-radius:8px;background:#7A828A;color:#FFF;'
            'display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:900;'
            'box-shadow:0 3px 8px -2px rgba(122,130,138,0.55);flex:none;">2</div>'
        )
    elif rk == 3:
        rk_badge = (
            '<div style="width:28px;height:28px;border-radius:8px;background:#A56837;color:#FFF;'
            'display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:900;'
            'box-shadow:0 3px 8px -2px rgba(165,104,55,0.55);flex:none;">3</div>'
        )
    else:
        rk_badge = (
            f'<div style="width:28px;height:28px;border-radius:8px;background:{PANEL};color:{SUB};'
            f'display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;'
            f'flex:none;">{rk}</div>'
        )

    team_badge = _badge(logo_url, name, 32, DARK2, CARD)
    stars = _stars(majors.team_titles(name), 10, "right")

    meta_tags = []
    if reg:
        meta_tags.append(
            f'<span style="font-size:11px;font-weight:700;color:{MUTE};background:{PANEL};'
            f'border-radius:4px;padding:1px 5px;line-height:1.2;">{_esc(reg)}</span>'
        )
    if pts is not None:
        meta_tags.append(
            f'<span style="font-size:13px;font-weight:700;color:{ACCENT_D};'
            f'font-variant-numeric:tabular-nums;white-space:nowrap;">{pts:,} pts</span>'
        )
    if rank_change:
        if rank_change.startswith("+") or (rank_change.isdigit() and int(rank_change) > 0):
            val = rank_change.lstrip("+")
            meta_tags.append(
                f'<span style="font-size:11px;font-weight:800;color:#2E7D32;background:rgba(46,125,50,0.10);'
                f'border:1px solid rgba(46,125,50,0.25);border-radius:4px;padding:1px 5px;'
                f'display:inline-flex;align-items:center;gap:1px;font-variant-numeric:tabular-nums;line-height:1.2;">'
                f'↑{_esc(val)}</span>'
            )
        elif rank_change.startswith("-") and len(rank_change) > 1 and rank_change[1:].isdigit():
            val = rank_change.lstrip("-")
            meta_tags.append(
                f'<span style="font-size:11px;font-weight:800;color:#C62828;background:rgba(198,40,40,0.09);'
                f'border:1px solid rgba(198,40,40,0.25);border-radius:4px;padding:1px 5px;'
                f'display:inline-flex;align-items:center;gap:1px;font-variant-numeric:tabular-nums;line-height:1.2;">'
                f'↓{_esc(val)}</span>'
            )
        elif rank_change.upper() == "NEW":
            meta_tags.append(
                '<span style="font-size:10px;font-weight:800;color:#B36B15;background:rgba(212,139,40,0.12);'
                'border:1px solid rgba(212,139,40,0.30);border-radius:4px;padding:1px 4px;'
                'line-height:1.2;">NEW</span>'
            )
        elif rank_change in ("-", "0"):
            meta_tags.append(
                f'<span style="font-size:12px;font-weight:700;color:{FAINT};padding:0 2px;">-</span>'
            )
        else:
            meta_tags.append(
                f'<span style="font-size:11px;font-weight:700;color:{MUTE};background:{PANEL};'
                f'border-radius:4px;padding:1px 5px;line-height:1.2;">{_esc(rank_change)}</span>'
            )
    meta_html = "".join(meta_tags)

    country_pill = ""
    if country:
        country_pill = (
            f'<span style="font-size:10px;font-weight:700;color:{MUTE};background:{PANEL};'
            f'border-radius:4px;padding:1px 5px;line-height:1.3;flex:none;white-space:nowrap;">'
            f'{_esc(country)}</span>'
        )

    roster_text = " · ".join(_esc(p) for p in players) if players else "暂无在役名单"
    bb = "" if is_last else f"border-bottom:1px solid {BORDER_R};"

    return (
        f'<div style="display:flex;align-items:center;gap:10px;padding:10px 4px;{bb}">'
        f"{rk_badge}"
        f"{team_badge}"
        f'<div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:3px;">'
        f'<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">'
        f'<div style="display:flex;align-items:center;gap:4px;min-width:0;flex:1;">'
        f'<span style="font-size:15px;font-weight:800;color:{INK};white-space:nowrap;'
        f'overflow:hidden;text-overflow:ellipsis;min-width:0;">{_esc(name)}</span>'
        f"{stars}</div>"
        f'<div style="display:flex;align-items:center;gap:6px;flex:none;">{meta_html}</div></div>'
        f'<div style="display:flex;align-items:center;gap:6px;min-width:0;">'
        f"{country_pill}"
        f'<span style="font-size:11px;color:{MUTE};white-space:nowrap;overflow:hidden;'
        f'text-overflow:ellipsis;min-width:0;">{roster_text}</span></div>'
        f"</div></div>"
    )


def build_ranking_html(teams: list[dict], meta: dict, when_text: str) -> str:
    """Build the warm CS2 world ranking leaderboard card (TOP 15 / TOP 20)."""
    src = str(meta.get("source") or "hltv").lower().strip()
    total = meta.get("total_teams") or len(teams)
    snapshot = str(meta.get("snapshot") or "").strip()

    if src == "vrs":
        title = "Valve VRS 世界排名"
        sub = "Valve Regional Standings · 官方区域排名总榜"
        if snapshot:
            sub += f" · {snapshot}"
        tag_label = "Valve VRS 榜单"
        source_note = f'Valve · <span style="color:{ACCENT};font-weight:600;">Regional Standings</span>'
    else:
        title = "HLTV 战队世界排名"
        sub = "Counter-Strike 战队官方积分排名"
        tag_label = "HLTV 官方榜"
        source_note = f'HLTV · <span style="color:{ACCENT};font-weight:600;">hltv.org</span>'

    trophy_svg = (
        f'<span style="width:60px;height:60px;border-radius:18px;background:{ACCENT};'
        f'display:inline-flex;align-items:center;justify-content:center;flex:none;'
        f'box-shadow:0 5px 14px -5px rgba(196,112,78,0.65);">'
        f'<svg width="32" height="32" viewBox="0 0 24 24" fill="{CARD}">'
        f'<path d="M19 5h-2V3H7v2H5c-1.1 0-2 .9-2 2v1c0 2.55 1.92 4.63 4.39 4.94A5.01 5.01 0 0 0 11 15.9V19H8v2h8v-2h-3v-3.1'
        f'c1.78-.46 3.19-1.93 3.61-3.96C19.08 11.63 21 9.55 21 7V7c0-1.1-.9-2-2-2zM5 8V7h2v3.82C5.84 10.4 5 9.3 5 8zm14 0'
        f'c0 1.3-.84 2.4-2 2.82V7h2v1z"/></svg></span>'
    )

    min_w = "640px"
    if not teams:
        columns_html = (
            f'<div style="margin-top:28px;background:{INNER};border:1px solid {BORDER};'
            f'border-radius:18px;padding:48px 24px;text-align:center;color:{MUTE};font-size:16px;">'
            f'暂无本地排名数据，正在同步名录中…</div>'
        )
    else:
        half = (len(teams) + 1) // 2
        left_teams = teams[:half]
        right_teams = teams[half:]

        left_rows = "".join(
            _ranking_team_row(t, is_last=(i == len(left_teams) - 1))
            for i, t in enumerate(left_teams)
        )
        right_rows = "".join(
            _ranking_team_row(t, is_last=(i == len(right_teams) - 1))
            for i, t in enumerate(right_teams)
        ) if right_teams else ""

        col_style = (
            f'background:{INNER};border:1px solid {BORDER};border-radius:18px;'
            f'padding:10px 16px;display:flex;flex-direction:column;'
        )

        if right_rows:
            min_w = "1060px"
            columns_html = (
                f'<div style="margin-top:28px;display:grid;grid-template-columns:repeat(2, minmax(0, 1fr));gap:16px;align-items:start;">'
                f'<div style="{col_style}">{left_rows}</div>'
                f'<div style="{col_style}">{right_rows}</div>'
                f'</div>'
            )
        else:
            min_w = "640px"
            columns_html = (
                f'<div style="margin-top:28px;max-width:560px;margin-left:auto;margin-right:auto;">'
                f'<div style="{col_style}">{left_rows}</div>'
                f'</div>'
            )

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div style="display:flex;align-items:center;gap:18px;min-width:0;">
    {trophy_svg}
    <div style="display:flex;flex-direction:column;gap:4px;min-width:0;">
     <div style="font-size:28px;font-weight:700;color:{INK};letter-spacing:-0.3px;line-height:1.1;">
      {_esc(title)}
     </div>
     <div style="font-size:15px;color:{SUB};font-weight:500;">{_esc(sub)}</div>
    </div>
   </div>
   <div style="text-align:right;flex:none;">
    <div style="display:inline-flex;align-items:center;background:{ACCENT_BG};
         border:1px solid rgba(196,112,78,0.22);border-radius:999px;padding:7px 15px;
         font-size:14px;font-weight:700;color:{ACCENT_D};white-space:nowrap;">
     {_esc(tag_label)} · TOP {len(teams)}
    </div>
    <div style="font-size:13px;color:{MUTE};margin-top:5px;">已收录 {_esc(str(total))} 支战队</div>
   </div>
  </div>

  {columns_html}

  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:28px;
       padding-top:18px;border-top:1px solid {BORDER};font-size:14px;color:{FAINT};">
   <span>{_esc(when_text)}</span>
   <div style="color:{MUTE};">{source_note}</div>
  </div>"""
    return _shell(body, "36px 40px 32px", min_width=min_w)


async def render_ranking_card(teams: list[dict], meta: dict, when_text: str) -> bytes:
    return await _render_png(build_ranking_html(teams, meta, when_text))



def build_help_html(admin: bool, when_text: str) -> str:
    callout = (
        f'<div style="margin-top:24px;background:{ACCENT_BG};border:1px solid rgba(196,112,78,0.22);'
        f'border-radius:16px;padding:16px 20px;display:flex;flex-direction:column;gap:12px;">'
        + _callout_row(
            "自动播报",
            "顶级赛事直播时,每打完一张地图即时推送一张战报卡(大场比分 + 双方十人 Rating)"
            "到订阅群,无需手动查询。",
        )
        + _callout_row(
            "订阅 @ 到人",
            "订阅战队 / 选手后,不限赛事级别,每场比赛的开赛提醒和每张地图赛果"
            "都会在群里 @ 你。",
        )
        + "</div>"
    )

    query_rows = (
        _cmd_row("/cs2 赛事", "未来 3 个月的顶级赛事一览", False)
        + _cmd_row("/cs2 日程", "今日关注赛事的比赛 · 赛果 / 直播 / 待开始;无赛则看下个比赛日", False)
        + _cmd_row("/cs2 战况 <战队>", "查询指定战队近期比赛、当前比分与赛果", False)
        + _cmd_row("/cs2 排名 [vrs|hltv]", "查看战队世界排名 TOP 20 榜单 (Valve VRS / HLTV)", False)
        + _cmd_row("/cs2 交手 <队A> <队B>", "两队历史交手战绩 (CS2 时代战绩与历史全战绩)", False)
        + _cmd_row("/cs2 对比 <选手A> <选手B> [选手C]", "2~3 名选手六维雷达与 Rating / ADR / KAST 同屏对比", False)
        + _cmd_row("/cs2 查询 选手 <名字>", "查看选手近期 Rating / K/D、角色分和 Major 荣誉", False)
        + _cmd_row("/cs2 查询 战队 <名字>", "查看阵容、世界 / VRS 排名和近期战绩", False)
        + _cmd_row("/cs2 赛程", "正在进行 / 即将开赛赛事的完整对阵 · 小组赛 / 淘汰赛,可指定其一", True)
    )
    sub_rows = (
        _cmd_row("/cs2 订阅", "把本群加入自动战报推送", False, tag="群管理员")
        + _cmd_row("/cs2 模式 [全量|精简|主队]", "切换群推送模式:逐图战报 / 仅完赛卡 / 仅主队", False, tag="群管理员")
        + _cmd_row("/cs2 静音 [开启|关闭|时段]", "设置夜间免打扰静音时段 (默认 23:00~08:00)", False, tag="群管理员")
        + _cmd_row("/cs2 晨报 [开启|关闭]", "每日 08:30 定时推送昨夜战报与今日赛程", False, tag="群管理员")
        + _cmd_row("/cs2 设置", "查看本群订阅模式、免打扰及晨报设置概况", False)
        + _cmd_row("/cs2 订阅 战队 <名字>", "订阅某战队,开赛和赛果都会在群里 @ 你", False)
        + _cmd_row("/cs2 订阅 选手 <名字>", "订阅某选手(s1mple / m0nesy 这类写法都认)", False)
        + _cmd_row("/cs2 我的订阅", "查看你在本群订阅的战队 / 选手", False)
        + _cmd_row("/cs2 退订 …", "退订本群,或退订某战队 / 选手", True)
    )
    news_rows = (
        _cmd_row("/cs2 资讯", "查看最新资讯卡片，命中个人订阅时自动 @", False)
        + _cmd_row("/cs2 资讯订阅", "订阅 HLTV RSS 自动推送", False)
        + _cmd_row("/cs2 资讯退订", "取消 HLTV RSS 自动推送", False)
        + _cmd_row("/cs2 资讯状态", "查看新闻与自动推送状态", True)
    )
    sections = (
        _help_section("查询", "Query", query_rows)
        + _help_section("订阅", "Subscribe", sub_rows)
        + _help_section("资讯", "HLTV RSS", news_rows)
    )
    if admin:
        admin_rows = (
            _cmd_row("/cs2 状态", "运行状态、白名单与订阅群信息", False, tag="仅调试群")
            + _cmd_row("/cs2 测试 [比赛ID|晨报]", "立即渲染一张战报卡或每日晨报", False, tag="仅调试群")
            + _cmd_row("/cs2 重试投递", "重新激活全部或指定比赛的死信", False, tag="仅调试群")
            + _cmd_row("/cs2 刷新名录", "强制刷新战队 / 选手名录(抓一次世界排行榜)", False, tag="仅调试群")
            + _cmd_row("/cs2 刷新VRS", "强制刷新 Valve 世界排名总榜(平时每天自动抓一次)", False, tag="仅调试群")
            + _cmd_row("/cs2 验证", "测试 Cloudflare 通信并触发 Turnstile 自动穿透解盾", False, tag="仅调试群")
            + _cmd_row("/cs2 资讯检查", "立即检查并推送 HLTV RSS 新资讯", True, tag="仅调试群")
        )
        sections += _help_section("管理 · 调试", "Admin", admin_rows)

    body = f"""
  <div style="display:flex;align-items:center;gap:18px;">
   {_help_badge(64)}
   <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;">
    <div style="font-size:30px;font-weight:700;color:{INK};letter-spacing:-0.4px;line-height:1.1;">CS2 战报机器人</div>
    <div style="font-size:17px;color:{SUB};font-weight:500;">HLTV 顶级赛事 · 逐图战报播报</div>
   </div>
   <div style="font-size:14px;color:{MUTE};font-weight:500;white-space:nowrap;padding-top:4px;">前缀 <span style="color:{ACCENT};font-weight:700;">/cs2</span></div>
  </div>
  {callout}
{sections}
  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:32px;
       padding-top:20px;border-top:1px solid {BORDER};">
   <div style="font-size:14px;color:{FAINT};">{_esc(when_text)}</div>
   <div style="display:flex;align-items:center;gap:18px;font-size:14px;color:{MUTE};">
    <div>开源 · <span style="color:{ACCENT};font-weight:600;">github.com/Almighty-ap/astrbot_plugin_cs2_results</span></div>
    <div>数据 · <span style="color:{ACCENT};font-weight:600;">hltv.org</span></div>
   </div>
  </div>"""
    return _shell(body, "44px 48px 38px")


async def render_help_card(admin: bool, when_text: str) -> bytes:
    return await _render_png(build_help_html(admin, when_text))


# ———————————————————— 战队交手历史 (H2H) ————————————————————
def build_h2h_html(summary: H2HSummary, when_text: str) -> str:
    badge1 = _badge(summary.team1_logo, summary.team1, 72, DARK, CARD)
    badge2 = _badge(summary.team2_logo, summary.team2, 72, DARK, CARD)

    total = summary.total_matches
    w1, w2 = summary.team1_wins, summary.team2_wins
    pct1 = round(w1 / max(total, 1) * 100) if total else 50
    pct2 = 100 - pct1 if total else 50

    tstars1 = _stars(majors.team_titles(summary.team1), 14, "right")
    tstars2 = _stars(majors.team_titles(summary.team2), 14, "left")

    if summary.team1_players:
        chips1 = "".join(
            f'<span style="font-size:12px;font-weight:600;background:rgba(255,255,255,0.85);color:{ROW};padding:3px 8px;border-radius:6px;border:1px solid {BORDER_S};white-space:nowrap;">{_esc(p)}</span>'
            for p in summary.team1_players
        )
        roster1_html = f'<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:10px;">{chips1}</div>'
    else:
        roster1_html = f'<div style="font-size:12px;color:{FAINT};margin-top:8px;">暂无阵容数据</div>'

    if summary.team2_players:
        chips2 = "".join(
            f'<span style="font-size:12px;font-weight:600;background:rgba(255,255,255,0.85);color:{ROW};padding:3px 8px;border-radius:6px;border:1px solid {BORDER_S};white-space:nowrap;">{_esc(p)}</span>'
            for p in summary.team2_players
        )
        roster2_html = f'<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:10px;justify-content:flex-end;">{chips2}</div>'
    else:
        roster2_html = f'<div style="font-size:12px;color:{FAINT};margin-top:8px;text-align:right;">暂无阵容数据</div>'

    if summary.is_fallback:
        mid_html = f"""
    <div style="text-align:center;flex:none;padding:0 12px;max-width:240px;">
     <div style="font-size:12px;font-weight:700;color:{ACCENT_D};background:{ACCENT_BG};padding:4px 12px;border-radius:999px;display:inline-block;white-space:nowrap;">
      近 6 个月无交锋
     </div>
     <div style="font-size:14px;font-weight:700;color:{INK};margin-top:8px;">展示最近 1 场历史交锋</div>
     <div style="font-size:12px;color:{FAINT};margin-top:3px;">{_esc(summary.fallback_date)}</div>
    </div>
    """
    elif total > 0:
        mid_html = f"""
    <div style="text-align:center;flex:none;padding:0 12px;max-width:240px;">
     <div style="font-size:12.5px;font-weight:700;color:{MUTE};letter-spacing:0.5px;">近 6 个月交手</div>
     <div style="font-size:24px;font-weight:800;color:{INK};margin-top:4px;">
      {total} <span style="font-size:13px;font-weight:600;color:{SUB};">场</span>
     </div>
     <div style="font-size:13px;font-weight:700;color:{ACCENT_D};margin-top:4px;white-space:nowrap;">
      {_esc(summary.team1)} {w1} 胜 - {w2} 胜 {_esc(summary.team2)}
     </div>
    </div>
    """
    else:
        mid_html = f"""
    <div style="text-align:center;flex:none;padding:0 12px;max-width:240px;">
     <div style="font-size:13.5px;font-weight:600;color:{FAINT};">近 6 个月无交手记录</div>
    </div>
    """

    top_tag = "历史回退" if summary.is_fallback else "宿敌对决"

    if summary.is_fallback:
        section_title = f"两队最近 1 场历史交锋 ({_esc(summary.fallback_date)})"
        fallback_notice = (
            f'<div style="background:rgba(196,112,78,0.08);border:1px solid rgba(196,112,78,0.2);'
            f'border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13.5px;color:{ACCENT_D};'
            f'display:flex;align-items:center;gap:8px;">'
            f'<span>ℹ️</span> <span>近 6 个月两队无交锋记录，已自动回退展示最近 1 场历史交手（{_esc(summary.fallback_date)}）</span>'
            f'</div>'
        )
    else:
        n_m = len(summary.matches)
        section_title = f"近 6 个月交锋记录 (共 {n_m} 场)" if n_m else "近 6 个月交锋记录"
        fallback_notice = ""

    match_rows = ""
    for idx, m in enumerate(summary.matches[:8]):
        bb = "" if idx == min(len(summary.matches), 8) - 1 else f"border-bottom:1px solid {BORDER_R};"
        s1_style = f"font-weight:700;color:{ACCENT_D};" if m.winner == "team1" else f"color:{INK};"
        s2_style = f"font-weight:700;color:{ACCENT_D};" if m.winner == "team2" else f"color:{INK};"

        match_rows += (
            f'<div style="display:flex;align-items:center;justify-content:space-between;padding:12px 6px;{bb}">'
            f' <div style="display:flex;align-items:center;gap:12px;min-width:0;flex:1;">'
            f'  <span style="font-size:13px;font-weight:600;color:{FAINT};white-space:nowrap;">{_esc(m.date_text)}</span>'
            f'  <span style="font-size:15px;font-weight:600;color:{INK};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_esc(m.event_name)}</span>'
            f' </div>'
            f' <div style="font-size:16px;font-variant-numeric:tabular-nums;white-space:nowrap;padding-left:16px;">'
            f'  <span style="{s1_style}">{m.score1}</span> <span style="color:{MUTE};">:</span> <span style="{s2_style}">{m.score2}</span>'
            f' </div>'
            f'</div>'
        )

    if not match_rows:
        match_rows = f'<div style="padding:20px;text-align:center;color:{FAINT};font-size:15px;">近 6 个月及历史暂无两队正赛交锋记录</div>'

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div>
    <div style="font-size:27px;letter-spacing:-0.4px;color:{INK};"><span style="font-weight:700;">战队交手历史</span> <span style="font-weight:500;color:{SUB};">· HEAD TO HEAD (近 6 个月)</span></div>
    <div style="font-size:15px;color:{FAINT};margin-top:6px;">数据来源 HLTV · {_esc(when_text)}</div>
   </div>
   <div style="background:{ACCENT_BG};color:{ACCENT_D};font-size:15px;font-weight:700;padding:8px 16px;border-radius:999px;">{top_tag}</div>
  </div>

  <div style="margin-top:24px;background:{PANEL};border:1px solid {BORDER};border-radius:18px;padding:26px 24px;">
   <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:12px;">
    <!-- 左队 -->
    <div style="flex:1;min-width:0;">
     <div style="display:flex;align-items:center;gap:14px;">
      {badge1}
      <div style="min-width:0;">
       <div style="font-size:23px;font-weight:700;color:{INK};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:flex;align-items:center;gap:6px;">{_esc(summary.team1)}{tstars1}</div>
       <div style="font-size:13.5px;color:{MUTE};margin-top:3px;">胜率 <span style="color:{ACCENT_D};font-weight:700;">{pct1}%</span></div>
      </div>
     </div>
     {roster1_html}
    </div>

    <!-- 中间小结 -->
    {mid_html}

    <!-- 右队 -->
    <div style="flex:1;min-width:0;display:flex;flex-direction:column;align-items:flex-end;">
     <div style="display:flex;align-items:center;justify-content:flex-end;gap:14px;width:100%;">
      <div style="min-width:0;text-align:right;">
       <div style="font-size:23px;font-weight:700;color:{INK};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:flex;align-items:center;justify-content:flex-end;gap:6px;">{tstars2}{_esc(summary.team2)}</div>
       <div style="font-size:13.5px;color:{MUTE};margin-top:3px;">胜率 <span style="color:{ACCENT_D};font-weight:700;">{pct2}%</span></div>
      </div>
      {badge2}
     </div>
     {roster2_html}
    </div>
   </div>

   <!-- 胜负进度条 -->
   <div style="margin-top:22px;height:10px;background:rgba(31,28,23,0.08);border-radius:999px;overflow:hidden;display:flex;">
    <div style="width:{pct1}%;background:{ACCENT};height:100%;"></div>
    <div style="width:{pct2}%;background:#4A6984;height:100%;"></div>
   </div>
  </div>

  <div style="margin-top:26px;">
   <div style="font-size:18px;font-weight:700;color:{INK};letter-spacing:-0.2px;margin-bottom:12px;">{section_title}</div>
   {fallback_notice}
   <div style="background:{PANEL};border:1px solid {BORDER};border-radius:14px;padding:8px 16px;">
    {match_rows}
   </div>
  </div>

  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:28px;padding-top:18px;border-top:1px solid {BORDER};">
   <div style="font-size:14px;color:{FAINT};">{_esc(when_text)}</div>
   <div style="font-size:14px;color:{MUTE};">HLTV · <span style="color:{ACCENT};font-weight:600;">hltv.org</span></div>
  </div>"""
    return _shell(body, "44px 48px 38px")


async def render_h2h_card(summary: H2HSummary, when_text: str) -> bytes:
    return await _render_png(build_h2h_html(summary, when_text))


# ———————————————————— 每日晨报 (Daily Morning Report) ————————————————————
def build_morning_report_html(
    date_str: str,
    yesterday_matches: list[ScheduledMatch],
    today_matches: list[ScheduledMatch],
    when_text: str,
) -> str:
    base_date = None
    m_date = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", date_str)
    if m_date:
        try:
            base_date = date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
        except ValueError:
            pass
    if base_date is None:
        base_date = datetime.now(CN_TZ).date()

    recap_rows = ""
    for idx, m in enumerate(yesterday_matches[:8]):
        bb = "" if idx == min(len(yesterday_matches), 8) - 1 else f"border-bottom:1px solid {BORDER_R};"
        w1 = m.winner == "team1"
        w2 = m.winner == "team2"
        s1_col = ACCENT_D if w1 else INK
        s2_col = ACCENT_D if w2 else INK
        b1 = _badge(m.team1_logo, m.team1, 32, DARK, CARD)
        b2 = _badge(m.team2_logo, m.team2, 32, DARK, CARD)

        recap_rows += (
            f'<div style="display:flex;align-items:center;justify-content:space-between;padding:12px 6px;{bb}">'
            f' <div style="min-width:0;flex:1;">'
            f'  <div style="font-size:13px;color:{FAINT};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_esc(m.event_name)}</div>'
            f'  <div style="display:flex;align-items:center;gap:8px;margin-top:3px;">'
            f'   {b1}<span style="font-size:15px;font-weight:{700 if w1 else 500};color:{s1_col};">{_esc(m.team1)}</span>'
            f'   <span style="font-size:13px;color:{MUTE};">vs</span>'
            f'   {b2}<span style="font-size:15px;font-weight:{700 if w2 else 500};color:{s2_col};">{_esc(m.team2)}</span>'
            f'  </div>'
            f' </div>'
            f' <div style="font-size:18px;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap;padding-left:16px;">'
            f'  <span style="color:{s1_col};">{m.score1 if m.score1 is not None else "-"}</span>'
            f'  <span style="color:{MUTE};">:</span>'
            f'  <span style="color:{s2_col};">{m.score2 if m.score2 is not None else "-"}</span>'
            f' </div>'
            f'</div>'
        )
    if not recap_rows:
        recap_rows = f'<div style="padding:16px;text-align:center;color:{FAINT};font-size:14px;">昨夜今晨暂无完赛的顶级赛事</div>'

    schedule_rows = ""
    for idx, m in enumerate(today_matches[:8]):
        bb = "" if idx == min(len(today_matches), 8) - 1 else f"border-bottom:1px solid {BORDER_R};"
        dt = datetime.fromtimestamp(m.start_unix / 1000, CN_TZ) if m.start_unix else None

        is_live = getattr(m, "status", "") == "live" or not m.start_unix
        if is_live:
            time_text = "进行中"
            time_badge_style = "font-size:13px;font-weight:700;color:#b91c1c;background:#fee2e2;padding:3px 8px;border-radius:6px;white-space:nowrap;"
        elif dt:
            is_next_day = dt.date() > base_date
            prefix = "次日 " if is_next_day else ""
            time_text = f"{prefix}{dt.hour:02d}:{dt.minute:02d}"
            time_badge_style = f"font-size:13.5px;font-weight:700;color:{ACCENT_D};background:{ACCENT_BG};padding:3px 8px;border-radius:6px;white-space:nowrap;"
        else:
            time_text = "待定"
            time_badge_style = f"font-size:13px;font-weight:600;color:{FAINT};background:rgba(31,28,23,0.06);padding:3px 8px;border-radius:6px;white-space:nowrap;"

        b1 = _badge(m.team1_logo, m.team1, 32, DARK, CARD)
        b2 = _badge(m.team2_logo, m.team2, 32, DARK, CARD)
        bo_text = m.best_of.upper() if m.best_of else "BO3"

        schedule_rows += (
            f'<div style="display:flex;align-items:center;justify-content:space-between;padding:12px 6px;{bb}">'
            f' <div style="display:flex;align-items:center;gap:12px;min-width:0;flex:1;">'
            f'  <div style="{time_badge_style}">{time_text}</div>'
            f'  <div style="min-width:0;">'
            f'   <div style="font-size:12.5px;color:{FAINT};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_esc(m.event_name)}</div>'
            f'   <div style="display:flex;align-items:center;gap:8px;margin-top:2px;">'
            f'    {b1}<span style="font-size:15px;font-weight:600;color:{INK};">{_esc(m.team1)}</span>'
            f'    <span style="font-size:13px;color:{MUTE};">vs</span>'
            f'    {b2}<span style="font-size:15px;font-weight:600;color:{INK};">{_esc(m.team2)}</span>'
            f'   </div>'
            f'  </div>'
            f' </div>'
            f' <div style="font-size:13px;font-weight:600;color:{MUTE};background:rgba(31,28,23,0.06);padding:3px 8px;border-radius:6px;white-space:nowrap;">'
            f'  {bo_text}'
            f' </div>'
            f'</div>'
        )
    if not schedule_rows:
        schedule_rows = f'<div style="padding:16px;text-align:center;color:{FAINT};font-size:14px;">今日暂无已排期的焦点赛事</div>'

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div>
    <div style="font-size:28px;letter-spacing:-0.4px;color:{INK};"><span style="font-weight:700;">CS2 每日晨报</span> <span style="font-weight:500;color:{SUB};">· Daily Digest</span></div>
    <div style="font-size:15px;color:{FAINT};margin-top:6px;">{_esc(date_str)} · 今日电竞赛况速递</div>
   </div>
   <div style="background:{ACCENT_BG};color:{ACCENT_D};font-size:14px;font-weight:700;padding:8px 16px;border-radius:999px;">08:30 晨报</div>
  </div>

  <div style="margin-top:24px;">
   <div style="font-size:17px;font-weight:700;color:{INK};letter-spacing:-0.2px;margin-bottom:10px;display:flex;align-items:center;gap:6px;">
    <span>昨夜今晨战报</span> <span style="font-size:13px;color:{MUTE};font-weight:500;">(Overnight Results)</span>
   </div>
   <div style="background:{PANEL};border:1px solid {BORDER};border-radius:14px;padding:6px 16px;">
    {recap_rows}
   </div>
  </div>

  <div style="margin-top:24px;">
   <div style="font-size:17px;font-weight:700;color:{INK};letter-spacing:-0.2px;margin-bottom:10px;display:flex;align-items:center;gap:6px;">
    <span>今日焦点赛程</span> <span style="font-size:13px;color:{MUTE};font-weight:500;">(Today's Matches)</span>
   </div>
   <div style="background:{PANEL};border:1px solid {BORDER};border-radius:14px;padding:6px 16px;">
    {schedule_rows}
   </div>
  </div>

  <div style="display:flex;align-items:center;justify-content:space-between;margin-top:28px;padding-top:18px;border-top:1px solid {BORDER};">
   <div style="font-size:14px;color:{FAINT};">{_esc(when_text)}</div>
   <div style="font-size:14px;color:{MUTE};">HLTV · <span style="color:{ACCENT};font-weight:600;">hltv.org</span> · 祝您今日愉快</div>
  </div>"""
    return _shell(body, "42px 46px 36px")


async def render_morning_report_card(
    date_str: str,
    yesterday_matches: list[ScheduledMatch],
    today_matches: list[ScheduledMatch],
    when_text: str,
) -> bytes:
    return await _render_png(build_morning_report_html(date_str, yesterday_matches, today_matches, when_text))


# ———————————————————— 赛事收官卡 (Event Finale) ————————————————————
_FINALE_MISSING_LABELS = {
    "champion": "冠军信息",
    "placements": "最终名次表 (Top 8)",
    "mvp": "赛事 MVP",
    "team_of_the_event": "赛事最佳阵容",
}

_FINALE_TOTE_SUBTITLES = {
    "team_of_the_event": "Team of the Event",
    "stats_top_players": "HLTV Event Stats · Top 5",
    "evp": "HLTV EVP 精选五人",
}


def _finale_avatar(data: Optional[bytes], text: str, size: int = 40) -> str:
    uri = _image_data_uri(data)
    if uri:
        return (
            f'<div style="width:{size}px;height:{size}px;flex:none;background:{DARK};'
            f'border-radius:12px;overflow:hidden;display:flex;align-items:flex-end;'
            f'justify-content:center;">'
            f'<img src="{uri}" style="display:block;width:100%;height:100%;'
            f'object-fit:cover;object-position:center top;" alt=""></div>'
        )
    return _circle(text, size, DARK2, CARD)


def _finale_rank_pill(rank: str, rank_num: int) -> str:
    if rank_num == 1:
        bg, fg = ACCENT_BG, ACCENT_D
    elif rank_num == 2:
        bg, fg = PANEL, INK
    else:
        bg, fg = "rgba(31,28,23,0.05)", SUB
    return (
        f'<span style="display:inline-flex;align-items:center;justify-content:center;'
        f'min-width:52px;padding:3px 8px;border-radius:8px;background:{bg};color:{fg};'
        f'font-size:12.5px;font-weight:700;font-variant-numeric:tabular-nums;flex:none;">'
        f'{_esc(rank)}</span>'
    )


def build_event_finale_html(
    finale: dict[str, Any],
    when_text: str,
    *,
    mvp_avatar_bytes: Optional[bytes] = None,
    tote_avatars: Optional[dict[str, bytes]] = None,
) -> str:
    """构造赛事收官卡纯 HTML，严格复用暖米色 CSS 主题变量并支持逐区块降级。"""
    ev = finale.get("event") or {}
    ev_name = str(ev.get("name") or finale.get("event_id") or "CS2 赛事")
    ev_url = str(ev.get("url") or finale.get("event_url") or "https://www.hltv.org/events")
    meta_parts = [p for p in (ev.get("date_text"), ev.get("location"), ev.get("prize")) if p]
    meta_line = " · ".join(str(p) for p in meta_parts) or "HLTV 赛事收官战报"
    ev_badge = _badge(ev.get("logo_url"), ev_name, 56, ACCENT, CARD)

    champion = finale.get("champion")
    placements = list(finale.get("placements") or [])
    mvp = finale.get("mvp")
    tote = list(finale.get("team_of_the_event") or [])
    tote_src = str(finale.get("team_of_the_event_source") or "")
    missing = list(finale.get("missing_sections") or [])

    # 1) 冠军区（缺失时也保留标题或以最小结构呈现）
    if champion:
        cname = str(champion.get("team_name") or "TBD")
        cprize = str(champion.get("prize") or "")
        cbadge = _badge(champion.get("logo_url"), cname, 58, DARK, CARD)
        cstars = _stars(majors.team_titles(cname), size=14)
        prize_chip = (
            f'<div style="font-size:20px;font-weight:800;color:{ACCENT_D};'
            f'font-variant-numeric:tabular-nums;">{_esc(cprize)}</div>'
            if cprize
            else ""
        )
        champ_html = f"""
  <div style="margin-top:24px;background:linear-gradient(135deg,{ACCENT_BG} 0%,{INNER} 100%);
       border:1px solid rgba(196,112,78,0.28);border-radius:18px;padding:22px 24px;
       display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div style="display:flex;align-items:center;gap:18px;min-width:0;">
    {cbadge}
    <div style="min-width:0;">
     <div style="font-size:12px;font-weight:800;color:{ACCENT_D};letter-spacing:0.7px;text-transform:uppercase;">
      Champion · 本届冠军
     </div>
     <div style="display:flex;align-items:center;margin-top:4px;min-width:0;">
      <span style="font-size:30px;font-weight:800;color:{INK};letter-spacing:-0.4px;
            white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(cname)}</span>
      {cstars}
     </div>
    </div>
   </div>
   <div style="text-align:right;flex:none;">
    {prize_chip}
    <div style="margin-top:4px;display:inline-block;background:{CARD};border:1px solid rgba(196,112,78,0.22);
         color:{ACCENT_D};font-size:12px;font-weight:700;padding:3px 10px;border-radius:999px;">
     1st Place
    </div>
   </div>
  </div>"""
    else:
        champ_html = f"""
  <div style="margin-top:24px;background:{PANEL};border:1px solid {BORDER};border-radius:16px;
       padding:18px 22px;font-size:15px;color:{MUTE};text-align:center;">
   冠军信息暂未公布
  </div>"""

    # 2) MVP 与最佳阵容区块（缺失某区块时不留空白占位，另一区块自动拉宽）
    mvp_html = ""
    if mvp:
        mnick = str(mvp.get("nick") or "MVP")
        mteam = str(mvp.get("team_name") or "")
        mrating = mvp.get("rating")
        mr_txt = f"{float(mrating):.2f}" if mrating is not None else "—"
        mr_col = _rating_color(float(mrating)) if mrating is not None else MUTE
        mr_label = str(mvp.get("rating_label") or "Rating")
        mcoin = "金牌 MVP" if mvp.get("coin_type") == "gold" else "HLTV MVP"
        mvp_uri = _image_data_uri(mvp_avatar_bytes)
        mvp_flex = "flex:0 0 330px;" if tote else "flex:1;"
        if mvp_uri and tote:
            # 赛事 MVP 图通常为横向摄影照片，铺满顶部裁切框避免黑边与留白空洞
            photo_block = (
                f'<div style="margin-top:14px;width:100%;height:158px;border-radius:14px;'
                f'overflow:hidden;background:{DARK};border:1px solid {BORDER};">'
                f'<img src="{mvp_uri}" style="display:block;width:100%;height:100%;'
                f'object-fit:cover;object-position:center 22%;" alt=""></div>'
            )
            info_block = f"""
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:14px;">
     <div style="min-width:0;">
      <div style="font-size:24px;font-weight:800;color:{INK};line-height:1.15;
           white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(mnick)}</div>
      <div style="font-size:14px;color:{SUB};font-weight:600;margin-top:4px;
           white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(mteam or 'HLTV MVP')}</div>
     </div>
     <div style="display:inline-flex;flex-direction:column;align-items:flex-end;
          background:{PANEL};border-radius:12px;padding:7px 12px;flex:none;">
      <span style="font-size:20px;font-weight:800;color:{mr_col};line-height:1.1;font-variant-numeric:tabular-nums;">{mr_txt}</span>
      <span style="font-size:11.5px;color:{MUTE};font-weight:600;margin-top:2px;">{_esc(mr_label)}</span>
     </div>
    </div>"""
        else:
            mphoto = (
                f'<div style="width:92px;height:92px;flex:none;background:{DARK};'
                f'border-radius:16px;overflow:hidden;border:1px solid {BORDER};">'
                f'<img src="{mvp_uri}" style="display:block;width:100%;height:100%;'
                f'object-fit:cover;object-position:center 22%;" alt=""></div>'
                if mvp_uri
                else _circle(mnick, 76, DARK, CARD)
            )
            photo_block = ""
            info_block = f"""
    <div style="display:flex;align-items:center;gap:16px;margin-top:16px;flex:1;">
     {mphoto}
     <div style="flex:1;min-width:0;">
      <div style="font-size:24px;font-weight:800;color:{INK};line-height:1.15;
           white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(mnick)}</div>
      <div style="font-size:14px;color:{SUB};font-weight:600;margin-top:4px;
           white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(mteam or 'HLTV MVP')}</div>
      <div style="margin-top:10px;display:inline-flex;align-items:baseline;gap:6px;
           background:{PANEL};border-radius:10px;padding:5px 10px;">
       <span style="font-size:18px;font-weight:800;color:{mr_col};font-variant-numeric:tabular-nums;">{mr_txt}</span>
       <span style="font-size:12px;color:{MUTE};font-weight:600;">{_esc(mr_label)}</span>
      </div>
     </div>
    </div>"""
        mvp_html = f"""
   <div style="{mvp_flex}min-width:0;background:{INNER};border:1px solid {BORDER};
        border-radius:18px;padding:18px 20px;display:flex;flex-direction:column;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
     <div style="font-size:15px;font-weight:800;color:{INK};">赛事 MVP</div>
     <span style="background:{ACCENT_BG};color:{ACCENT_D};font-size:11.5px;font-weight:700;
           padding:3px 9px;border-radius:999px;">{_esc(mcoin)}</span>
    </div>
    {photo_block}
    {info_block}
   </div>"""

    tote_html = ""
    if tote:
        avatars = tote_avatars or {}
        tote_sub = _FINALE_TOTE_SUBTITLES.get(tote_src, "Team of the Event")
        tote_rows = ""
        for idx, p in enumerate(tote[:5]):
            pnick = str(p.get("nick") or "")
            pid = str(p.get("player_id") or "")
            pteam = str(p.get("team_name") or "")
            prole = str(p.get("role") or "")
            prating = p.get("rating")
            pr_txt = f"{float(prating):.2f}" if prating is not None else "—"
            pr_col = _rating_color(float(prating)) if prating is not None else MUTE
            sub_info = " · ".join(x for x in (pteam, prole) if x)
            p_img = _finale_avatar(avatars.get(pid) or avatars.get(pnick), pnick, size=36)
            bb = "" if idx == min(len(tote), 5) - 1 else f"border-bottom:1px solid {BORDER_R};"
            tote_rows += (
                f'<div style="display:flex;align-items:center;justify-content:space-between;'
                f'gap:10px;padding:8px 2px;{bb}">'
                f' <div style="display:flex;align-items:center;gap:10px;min-width:0;">'
                f'  {p_img}'
                f'  <div style="min-width:0;">'
                f'   <div style="font-size:15px;font-weight:700;color:{INK};white-space:nowrap;'
                f'        overflow:hidden;text-overflow:ellipsis;">{_esc(pnick)}</div>'
                + (
                    f'<div style="font-size:12px;color:{MUTE};white-space:nowrap;'
                    f'     overflow:hidden;text-overflow:ellipsis;">{_esc(sub_info)}</div>'
                    if sub_info
                    else ""
                )
                + f'  </div>'
                f' </div>'
                f' <div style="font-size:15.5px;font-weight:800;color:{pr_col};'
                f'      font-variant-numeric:tabular-nums;flex:none;">{pr_txt}</div>'
                f'</div>'
            )
        tote_html = f"""
   <div style="flex:1;min-width:0;background:{INNER};border:1px solid {BORDER};
        border-radius:18px;padding:18px 20px;">
    <div style="display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:8px;">
     <div style="font-size:15px;font-weight:800;color:{INK};">赛事最佳阵容</div>
     <div style="font-size:12px;color:{MUTE};font-weight:600;">{_esc(tote_sub)}</div>
    </div>
    {tote_rows}
   </div>"""

    awards_section = ""
    if mvp_html or tote_html:
        awards_section = f"""
  <div style="display:flex;gap:18px;margin-top:18px;align-items:stretch;">
   {mvp_html}
   {tote_html}
  </div>"""

    # 3) Top 8 最终名次表（缺名次时进入极简版，不渲染空名次表）
    placements_section = ""
    if "placements" not in missing and placements:
        cells = ""
        for row in placements[:8]:
            tname = str(row.get("team_name") or "")
            rank_str = str(row.get("rank") or "")
            rank_num = int(row.get("rank_num") or 99)
            prize = str(row.get("prize") or "")
            tbadge = _badge(row.get("logo_url"), tname, 26, DARK2, CARD)
            rpill = _finale_rank_pill(rank_str, rank_num)
            fw = "700" if rank_num <= 2 else "600"
            cells += (
                f'<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;'
                f'background:{INNER};border:1px solid {BORDER};border-radius:12px;padding:10px 12px;min-width:0;">'
                f' <div style="display:flex;align-items:center;gap:9px;min-width:0;">'
                f'  {rpill}{tbadge}'
                f'  <span style="font-size:14.5px;font-weight:{fw};color:{INK};white-space:nowrap;'
                f'        overflow:hidden;text-overflow:ellipsis;">{_esc(tname)}</span>'
                f' </div>'
                f' <span style="font-size:13px;font-weight:600;color:{SUB};font-variant-numeric:tabular-nums;'
                f'       white-space:nowrap;flex:none;">{_esc(prize)}</span>'
                f'</div>'
            )
        cols = 2 if len(placements) > 4 else 1
        placements_section = f"""
  <div style="margin-top:22px;">
   <div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:10px;">
    <div style="font-size:16px;font-weight:800;color:{INK};">最终名次</div>
    <div style="font-size:12.5px;color:{MUTE};font-weight:500;">Final Placements · Top 8</div>
   </div>
   <div style="background:{PANEL};border:1px solid {BORDER};border-radius:16px;padding:12px;
        display:grid;grid-template-columns:repeat({cols},minmax(0,1fr));gap:10px;">
    {cells}
   </div>
  </div>"""

    # 4) 降级提示行（只要任一区块暂缺，卡尾明确告知“部分数据暂缺”）
    degrade_notice = ""
    if missing:
        labels = "、".join(_FINALE_MISSING_LABELS.get(k, k) for k in missing)
        degrade_notice = f"""
  <div style="margin-top:20px;background:{ACCENT_BG};border:1px solid rgba(196,112,78,0.22);
       border-radius:12px;padding:10px 14px;font-size:13px;color:{ACCENT_D};font-weight:600;">
   部分数据暂缺（{_esc(labels)}暂未公布或未解析到，已按现有数据生成）
  </div>"""

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div style="display:flex;align-items:center;gap:16px;min-width:0;">
    {ev_badge}
    <div style="min-width:0;">
     <div style="font-size:26px;font-weight:800;color:{INK};letter-spacing:-0.4px;line-height:1.15;
          white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(ev_name)}</div>
     <div style="font-size:14.5px;color:{SUB};margin-top:5px;white-space:nowrap;
          overflow:hidden;text-overflow:ellipsis;">{_esc(meta_line)}</div>
    </div>
   </div>
   <div style="background:{ACCENT_BG};border:1px solid rgba(196,112,78,0.22);color:{ACCENT_D};
        font-size:13.5px;font-weight:700;padding:7px 15px;border-radius:999px;white-space:nowrap;flex:none;">
    赛事收官 · Finale
   </div>
  </div>
  {champ_html}
  {awards_section}
  {placements_section}
  {degrade_notice}
  <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;margin-top:24px;
       padding-top:16px;border-top:1px solid {BORDER};font-size:13.5px;color:{FAINT};">
   <span style="white-space:nowrap;">{_esc(when_text)}</span>
   <span style="color:{ACCENT};font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_esc(ev_url)}</span>
  </div>"""
    return _shell(body, "40px 46px 34px")


async def render_event_finale_card(
    finale: dict[str, Any],
    when_text: str,
    *,
    mvp_avatar_bytes: Optional[bytes] = None,
    tote_avatars: Optional[dict[str, bytes]] = None,
) -> bytes:
    return await _render_png(
        build_event_finale_html(
            finale,
            when_text,
            mvp_avatar_bytes=mvp_avatar_bytes,
            tote_avatars=tote_avatars,
        )
    )


# ———————————————————— Major 赛段晋级赛况表 ————————————————————
def _stage_recap_team_card(
    team: dict[str, Any], *, advanced: bool, highlight: bool = False
) -> str:
    tname = str(team.get("team_name") or "TBD")
    logo = team.get("logo_url")
    badge = _badge(logo, tname, 30, DARK2, CARD)
    if not advanced:
        badge = f'<span style="display:inline-flex;flex:none;opacity:0.78;">{badge}</span>'
    stars = _stars(majors.team_titles(tname), size=10) if advanced else ""
    vrs_html = _vrs_tag(tname, size=11, dim=not advanced)
    if highlight and advanced:
        bg = f"linear-gradient(135deg,rgba(94,112,82,0.10) 0%,{INNER} 100%)"
        bd = GOOD_BD
    elif highlight and not advanced:
        bg = f"linear-gradient(135deg,rgba(187,90,64,0.06) 0%,{INNER} 100%)"
        bd = BAD_BD
    else:
        bg = INNER
        bd = BORDER
    name_col = INK if advanced else SUB
    name_wt = "700" if advanced else "600"
    meta_html = ""
    if vrs_html or stars:
        meta_html = (
            '<div style="display:flex;align-items:center;gap:2px;margin-top:2px;line-height:1;">'
            f"{vrs_html}{stars}</div>"
        )
    return (
        f'<div style="display:flex;align-items:center;gap:10px;'
        f'background:{bg};border:1px solid {bd};border-radius:12px;padding:10px 12px;min-width:0;">'
        f" {badge}"
        f' <div style="display:flex;flex-direction:column;justify-content:center;min-width:0;flex:1;">'
        f'  <div style="font-size:14.5px;font-weight:{name_wt};color:{name_col};line-height:1.2;'
        f'       white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(tname)}</div>'
        f"  {meta_html}"
        f" </div>"
        f"</div>"
    )


def _stage_recap_bucket_row(
    bucket: dict[str, Any], *, advanced: bool
) -> str:
    rec = str(bucket.get("record") or "")
    teams = list(bucket.get("teams") or [])
    if not teams:
        return ""
    is_extreme = rec in ("3-0", "0-3")

    if advanced:
        if rec == "3-0":
            pill_style = f"background:{GOOD};color:{CARD};border:1px solid {GOOD};"
        elif rec == "3-1":
            pill_style = f"background:{GOOD_BG};color:{GOOD};border:1px solid {GOOD_BD};"
        else:
            pill_style = f"background:{INNER};color:{GOOD};border:1px solid {GOOD_BD};"
    else:
        if rec == "0-3":
            pill_style = f"background:{BAD};color:{CARD};border:1px solid {BAD};"
        elif rec == "1-3":
            pill_style = f"background:{BAD_BG};color:{BAD};border:1px solid {BAD_BD};"
        else:
            pill_style = f"background:{INNER};color:{BAD};border:1px solid {BAD_BD};"

    cols = 2 if len(teams) <= 2 else 3
    cards = "".join(
        _stage_recap_team_card(tm, advanced=advanced, highlight=is_extreme)
        for tm in teams
    )
    return (
        f'<div style="display:flex;align-items:stretch;gap:10px;">'
        f' <div style="flex:0 0 68px;border-radius:12px;{pill_style}'
        f'      display:flex;align-items:center;justify-content:center;'
        f'      padding:8px 4px;text-align:center;">'
        f'  <span style="font-size:19px;font-weight:800;line-height:1;'
        f'        font-variant-numeric:tabular-nums;letter-spacing:-0.4px;">{_esc(rec)}</span>'
        f" </div>"
        f' <div style="flex:1;min-width:0;display:grid;'
        f'      grid-template-columns:repeat({cols},minmax(0,1fr));gap:9px;">'
        f"  {cards}"
        f" </div>"
        f"</div>"
    )


def build_major_stage_recap_html(
    recap: dict[str, Any],
    when_text: str,
    *,
    vrs: Optional[dict[str, int]] = None,
) -> str:
    """构造 CS Major 瑞士轮赛段（Stage 1/2/3）晋级赛况表纯 HTML。"""
    ev = recap.get("event") or {}
    ev_name = str(ev.get("name") or recap.get("event_id") or "CS2 Major")
    ev_url = str(ev.get("url") or recap.get("event_url") or "https://www.hltv.org/events")
    stage_label = str(recap.get("stage_label") or "Stage")
    next_stage_label = str(recap.get("next_stage_label") or "晋级下一赛段")

    meta_parts = [p for p in (f"{stage_label} 赛段汇总", ev.get("date_text"), ev.get("location")) if p]
    meta_line = " · ".join(str(p) for p in meta_parts)
    ev_badge = _badge(ev.get("logo_url"), ev_name, 56, ACCENT, CARD)

    adv_buckets = list(recap.get("advanced_buckets") or [])
    elim_buckets = list(recap.get("eliminated_buckets") or [])
    adv_count = sum(len(b.get("teams") or []) for b in adv_buckets)
    elim_count = sum(len(b.get("teams") or []) for b in elim_buckets)
    adv_dist = " · ".join(
        f"{b['record']} ({len(b.get('teams') or [])})" for b in adv_buckets if b.get("teams")
    )
    elim_dist = " · ".join(
        f"{b['record']} ({len(b.get('teams') or [])})" for b in elim_buckets if b.get("teams")
    )

    with _vrs_scope(vrs):
        adv_rows = "".join(
            _stage_recap_bucket_row(b, advanced=True) for b in adv_buckets
        )
        elim_rows = "".join(
            _stage_recap_bucket_row(b, advanced=False) for b in elim_buckets
        )

    summary_html = f"""
  <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-top:22px;">
   <div style="background:{GOOD_BG};border:1px solid {GOOD_BD};border-radius:16px;padding:15px 18px;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
     <span style="font-size:12px;font-weight:800;color:{GOOD};letter-spacing:0.6px;text-transform:uppercase;">
      Advanced · 晋级区
     </span>
     <span style="background:{CARD};border:1px solid {GOOD_BD};color:{GOOD};font-size:12px;font-weight:700;
           padding:2px 9px;border-radius:999px;font-variant-numeric:tabular-nums;">{adv_count} 支战队</span>
    </div>
    <div style="font-size:19px;font-weight:800;color:{INK};margin-top:6px;">{_esc(next_stage_label)}</div>
    <div style="font-size:12.5px;color:{SUB};font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums;">
     {_esc(adv_dist or '3-0 / 3-1 / 3-2')}
    </div>
   </div>
   <div style="background:{BAD_BG};border:1px solid {BAD_BD};border-radius:16px;padding:15px 18px;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
     <span style="font-size:12px;font-weight:800;color:{BAD};letter-spacing:0.6px;text-transform:uppercase;">
      Eliminated · 淘汰区
     </span>
     <span style="background:{CARD};border:1px solid {BAD_BD};color:{BAD};font-size:12px;font-weight:700;
           padding:2px 9px;border-radius:999px;font-variant-numeric:tabular-nums;">{elim_count} 支战队</span>
    </div>
    <div style="font-size:19px;font-weight:800;color:{INK};margin-top:6px;">止步 {_esc(stage_label)}</div>
    <div style="font-size:12.5px;color:{SUB};font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums;">
     {_esc(elim_dist or '2-3 / 1-3 / 0-3')}
    </div>
   </div>
  </div>"""

    adv_section = f"""
  <div style="margin-top:22px;">
   <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
    <div style="display:flex;align-items:center;gap:8px;">
     <span style="width:8px;height:8px;border-radius:999px;background:{GOOD};display:inline-block;"></span>
     <span style="font-size:16px;font-weight:800;color:{INK};">晋级名单</span>
     <span style="font-size:12px;color:{MUTE};font-weight:600;letter-spacing:0.3px;">Advanced</span>
    </div>
    <span style="background:{GOOD_BG};border:1px solid {GOOD_BD};color:{GOOD};font-size:12px;
          font-weight:700;padding:3px 10px;border-radius:999px;">{_esc(next_stage_label)}</span>
   </div>
   <div style="background:{PANEL};border:1px solid {BORDER};border-radius:18px;padding:12px;
        display:flex;flex-direction:column;gap:10px;">
    {adv_rows}
   </div>
  </div>"""

    elim_section = f"""
  <div style="margin-top:20px;">
   <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
    <div style="display:flex;align-items:center;gap:8px;">
     <span style="width:8px;height:8px;border-radius:999px;background:{BAD};display:inline-block;"></span>
     <span style="font-size:16px;font-weight:800;color:{INK};">出局名单</span>
     <span style="font-size:12px;color:{MUTE};font-weight:600;letter-spacing:0.3px;">Eliminated</span>
    </div>
    <span style="background:{BAD_BG};border:1px solid {BAD_BD};color:{BAD};font-size:12px;
          font-weight:700;padding:3px 10px;border-radius:999px;">止步 {_esc(stage_label)}</span>
   </div>
   <div style="background:{PANEL};border:1px solid {BORDER};border-radius:18px;padding:12px;
        display:flex;flex-direction:column;gap:10px;">
    {elim_rows}
   </div>
  </div>"""

    body = f"""
  <div style="display:flex;align-items:center;justify-content:space-between;gap:18px;">
   <div style="display:flex;align-items:center;gap:16px;min-width:0;">
    {ev_badge}
    <div style="min-width:0;">
     <div style="font-size:26px;font-weight:800;color:{INK};letter-spacing:-0.4px;line-height:1.15;
          white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{_esc(ev_name)}</div>
     <div style="font-size:14.5px;color:{SUB};margin-top:5px;white-space:nowrap;
          overflow:hidden;text-overflow:ellipsis;">{_esc(meta_line)}</div>
    </div>
   </div>
   <div style="background:{ACCENT_BG};border:1px solid rgba(196,112,78,0.22);color:{ACCENT_D};
        font-size:13.5px;font-weight:700;padding:7px 15px;border-radius:999px;white-space:nowrap;flex:none;">
    {_esc(stage_label)} · 晋级赛况
   </div>
  </div>
  {summary_html}
  {adv_section}
  {elim_section}
  <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;margin-top:24px;
       padding-top:16px;border-top:1px solid {BORDER};font-size:13.5px;color:{FAINT};">
   <span style="white-space:nowrap;">{_esc(when_text)} · CS2 Major 瑞士轮赛段汇总</span>
   <span style="color:{ACCENT};font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{_esc(ev_url)}</span>
  </div>"""
    return _shell(body, "38px 40px 32px")


async def render_major_stage_recap_card(
    recap: dict[str, Any],
    when_text: str,
    *,
    vrs: Optional[dict[str, int]] = None,
) -> bytes:
    return await _render_png(build_major_stage_recap_html(recap, when_text, vrs=vrs))

