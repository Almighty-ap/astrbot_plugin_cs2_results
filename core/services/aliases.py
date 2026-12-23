"""Team and player alias normalization, fuzzy filtering, and strict resolution.

This module is intentionally decoupled from ``store`` and ``fetcher``: callers pass
duck-typed / protocol ``catalog`` data (sequences, zero-arg callables, or catalog
objects) and an async ``search_fn`` callable (or object exposing ``fetch_search``).

Matching invariants:
- Team matching NEVER runs digit-to-letter ``deleet`` (avoiding collisions such as
  ``B8`` -> ``bb`` or ``G2`` / ``9z`` -> ``gz``).
- Player matching uses casefold plus asymmetric ``deleet`` (only on nicknames with
  length >= 3 containing at least one letter, so ``s1mple`` accepts ``simple`` while
  ``s1mple`` does not match ``Simple``, and ``910`` / ``B8`` / ``G2`` / ``9z`` are
  never mangled).
- Short aliases (``len <= 3``) require exact matches in filter/unsubscribe checks.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar, Union

from core.domain.models import SearchPlayer, SearchTeam

_T = TypeVar("_T")

# Unidirectional digit -> canonical letter table for player leet-speak only.
_LEET: dict[str, str] = {
    "0": "o",
    "1": "i",
    "2": "z",
    "3": "e",
    "4": "a",
    "5": "s",
    "6": "g",
    "7": "t",
    "8": "b",
    "9": "g",
}

# Generic words that must never act as loose prefix/word-boundary filter matches.
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "by",
        "clan",
        "club",
        "esport",
        "esports",
        "for",
        "gaming",
        "in",
        "of",
        "on",
        "pro",
        "team",
        "the",
        "to",
        "vs",
    }
)

ResolveStatus = Literal["ok", "ambiguous", "none", "error"]


class TeamCatalogProtocol(Protocol):
    def all_index_teams(self) -> Sequence[Mapping[str, Any]]: ...


class PlayerCatalogProtocol(Protocol):
    def all_index_players(self) -> Sequence[Mapping[str, Any]]: ...


class SearchFetcherProtocol(Protocol):
    async def fetch_search(self, term: str) -> str | None: ...


SearchPayload = Union[
    str,
    None,
    tuple[Sequence[SearchPlayer], Sequence[SearchTeam]],
]
SearchFn = Callable[[str], Awaitable[SearchPayload]]
SearchSource = Union[SearchFn, SearchFetcherProtocol]

TeamCatalog = Union[
    Sequence[Mapping[str, Any]],
    Callable[[], Sequence[Mapping[str, Any]]],
    TeamCatalogProtocol,
]
PlayerCatalog = Union[
    Sequence[Mapping[str, Any]],
    Callable[[], Sequence[Mapping[str, Any]]],
    PlayerCatalogProtocol,
]


@dataclass
class PlayerResolution:
    status: ResolveStatus
    player: SearchPlayer | None = None
    candidates: list[SearchPlayer] = field(default_factory=list)


@dataclass
class TeamResolution:
    status: ResolveStatus
    team: SearchTeam | None = None
    candidates: list[SearchTeam] = field(default_factory=list)


def cf(s: str) -> str:
    """Trim and casefold a string."""
    return (s or "").strip().casefold()


def _norm_space(s: str) -> str:
    """Collapse internal whitespace and casefold."""
    return re.sub(r"\s+", " ", (s or "").strip()).casefold()


def deleet(s: str) -> str:
    """Convert leet-speak digits to letters for player nicknames.

    Guards against collapsing short 2-char tags (``B8``, ``G2``, ``9z``, ``C9``)
    and pure numeric identifiers (``910``, ``911``, ``259``).
    """
    norm = cf(s)
    if len(norm) <= 2 or not any(ch.isalpha() for ch in norm):
        return norm
    return "".join(_LEET.get(ch, ch) for ch in norm)


def team_key(name: str) -> str:
    """Canonical storage key for team subscriptions (casefolded team name)."""
    return _norm_space(name)


def team_name_matches(query: str, team_name: str) -> bool:
    """Exact normalized team-name match (never applies digit-to-letter deleet)."""
    q = _norm_space(query)
    t = _norm_space(team_name)
    if not q or not t:
        return False
    return q == t


def nick_matches(query: str, nick: str) -> bool:
    """Player nickname match: casefold equality or asymmetric leet normalization."""
    q = cf(query)
    n = cf(nick)
    if not q or not n:
        return False
    return q == n or q == deleet(n)


# —————————————————————— Alias Tables ——————————————————————

# Team nicknames / abbreviations / Chinese community slang -> official HLTV team name
_RAW_TEAM_ALIASES: dict[str, str] = {
    # Vitality
    "小蜜蜂": "Vitality",
    "小峰": "Vitality",
    "蜜蜂": "Vitality",
    "vita": "Vitality",
    "vitality": "Vitality",
    "team vitality": "Vitality",
    # Spirit
    "绿龙": "Spirit",
    "雪碧": "Spirit",
    "ts": "Spirit",
    "spirit": "Spirit",
    "team spirit": "Spirit",
    # FaZe
    "银河战舰": "FaZe",
    "法则": "FaZe",
    "faze": "FaZe",
    "faze clan": "FaZe",
    # Natus Vincere
    "navi": "Natus Vincere",
    "na'vi": "Natus Vincere",
    "黄黑军团": "Natus Vincere",
    "natus vincere": "Natus Vincere",
    # MOUZ
    "老鼠": "MOUZ",
    "老鼠队": "MOUZ",
    "mouz": "MOUZ",
    "mousesports": "MOUZ",
    # G2
    "g2": "G2",
    "武士": "G2",
    "g2 esports": "G2",
    # Virtus.pro
    "vp": "Virtus.pro",
    "virtus pro": "Virtus.pro",
    "virtus.pro": "Virtus.pro",
    # Astralis
    "a队": "Astralis",
    "ast": "Astralis",
    "astralis": "Astralis",
    # Ninjas in Pyjamas
    "nip": "Ninjas in Pyjamas",
    "睡衣忍者": "Ninjas in Pyjamas",
    "忍者": "Ninjas in Pyjamas",
    "ninjas in pyjamas": "Ninjas in Pyjamas",
    # FURIA
    "黑豹": "FURIA",
    "巴西黑豹": "FURIA",
    "furia": "FURIA",
    "furia esports": "FURIA",
    # The MongolZ
    "mongolz": "The MongolZ",
    "the mongolz": "The MongolZ",
    "蒙古": "The MongolZ",
    "蒙古队": "The MongolZ",
    # TYLOO
    "天禄": "TYLOO",
    "天禄队": "TYLOO",
    "tyloo": "TYLOO",
    # Lynn Vision
    "lvg": "Lynn Vision",
    "lynn vision": "Lynn Vision",
    # HEROIC
    "x队": "HEROIC",
    "英雄": "HEROIC",
    "heroic": "HEROIC",
    # Complexity
    "col": "Complexity",
    "蓝星": "Complexity",
    "complexity": "Complexity",
    # Aurora (acquired the Turkish Eternal Fire core in 2025)
    "极光": "Aurora",
    "aurora": "Aurora",
    "aurora gaming": "Aurora",
    "欧若拉": "Aurora",
    "土耳其": "Aurora",
    "土耳其队": "Aurora",
    # Eternal Fire (legacy org / alias preserved)
    "ef": "Eternal Fire",
    "永恒之火": "Eternal Fire",
    "eternal fire": "Eternal Fire",
    # Liquid
    "液体": "Liquid",
    "tl": "Liquid",
    "team liquid": "Liquid",
    "liquid": "Liquid",
    # Cloud9
    "c9": "Cloud9",
    "cloud9": "Cloud9",
    # Falcons
    "猎鹰": "Falcons",
    "falcons": "Falcons",
    "team falcons": "Falcons",
    # 3DMAX
    "3d": "3DMAX",
    "3dmax": "3DMAX",
    # Rare Atom
    "ra": "Rare Atom",
    "稀有原子": "Rare Atom",
    "rare atom": "Rare Atom",
    # Steel Helmet
    "钢盔": "Steel Helmet",
    "steel helmet": "Steel Helmet",
    # Fnatic (unified casing matching majors.py)
    "fnatic": "Fnatic",
    "橙黑军团": "Fnatic",
    # BIG
    "big": "BIG",
    # ENCE
    "ence": "ENCE",
    # GamerLegion
    "gl": "GamerLegion",
    "gamerlegion": "GamerLegion",
    # paiN
    "pain": "paiN",
    "pain gaming": "paiN",
    # Imperial
    "帝国": "Imperial",
    "imperial": "Imperial",
    # M80
    "m80": "M80",
    # FlyQuest
    "flyquest": "FlyQuest",
    "绿叶": "FlyQuest",
    "灰狗": "FlyQuest",
    # Wildcard
    "wildcard": "Wildcard",
    "外卡": "Wildcard",
    # PARIVISION
    "parivision": "PARIVISION",
    "pv": "PARIVISION",
    # BetBoom
    "bb": "BetBoom",
    "betboom": "BetBoom",
    # AMKAL
    "amkal": "AMKAL",
    # Sashi
    "sashi": "Sashi",
    # OG
    "og": "OG",
    # SAW
    "saw": "SAW",
    # B8
    "b8": "B8",
    # 100 Thieves
    "100t": "100 Thieves",
    "100 thieves": "100 Thieves",
    # BC.Game
    "bcg": "BC.Game",
    "bcgame": "BC.Game",
    "bc.game": "BC.Game",
    "bc game": "BC.Game",
    # 2025/2026 notable active orgs
    "legacy": "Legacy",
    "mibr": "MIBR",
    "9z": "9z",
    "9z team": "9z",
    "passion ua": "Passion UA",
    "nrg": "NRG",
    "nrg esports": "NRG",
    "nemiga": "Nemiga",
    "monte": "Monte",
    "sinners": "SINNERS",
    "ecstatic": "ECSTATIC",
    "metizport": "Metizport",
    "9ine": "9INE",
    "sangal": "Sangal",
    "fluxo": "Fluxo",
    "red canids": "RED Canids",
    "sharks": "Sharks",
    "gentle mates": "Gentle Mates",
}

# Player nicknames / Chinese community slang -> official HLTV player nick
_RAW_PLAYER_ALIASES: dict[str, str] = {
    # ZywOo
    "载物": "ZywOo",
    "贼物": "ZywOo",
    "大裂谷": "ZywOo",
    "番茄": "ZywOo",
    "zywoo": "ZywOo",
    # s1mple
    "森破": "s1mple",
    "简单男孩": "s1mple",
    "simple": "s1mple",
    "s1": "s1mple",
    "s1mple": "s1mple",
    # m0NESY
    "小孩": "m0NESY",
    "孩贼王": "m0NESY",
    "太子": "m0NESY",
    "孩神": "m0NESY",
    "海参": "m0NESY",
    "monesy": "m0NESY",
    "m0nesy": "m0NESY",
    # karrigan
    "大表哥": "karrigan",
    "卡利甘": "karrigan",
    "karrigan": "karrigan",
    "刀锋女王": "karrigan",
    "千早爱烟": "karrigan",
    "凯圣帝君": "karrigan",
    # Twistzz
    "总监": "Twistzz",
    "发型总监": "Twistzz",
    "扭扭": "Twistzz",
    "twistzz": "Twistzz",
    "监哥": "Twistzz",
    "弓箭手": "Twistzz",
    "贼贼": "Twistzz",
    # rain
    "雨神": "rain",
    "rain": "rain",
    # Ex3rcice
    "ex3": "Ex3rcice",
    "ex3rcice": "Ex3rcice",
    "exercise": "Ex3rcice",
    "练习哥": "Ex3rcice",
    "练*哥": "Ex3rcice",
    # donk
    "洞克": "donk",
    "东克": "donk",
    "绿龙大爹": "donk",
    "donk": "donk",
    "狗洞": "donk",
    "洞可": "donk",
    # sh1ro
    "息肉": "sh1ro",
    "若子": "sh1ro",
    "shiro": "sh1ro",
    "细弱": "sh1ro",
    "sh1ro": "sh1ro",
    # cadiaN
    "cadian": "cadiaN",
    "点子": "cadiaN",
    "点圣": "cadiaN",
    "出生点": "cadiaN",
    # broky
    "箱子": "broky",
    "布罗基": "broky",
    "小箱": "broky",
    "箱神": "broky",
    "broky": "broky",
    "切除": "broky",
    # ropz
    "肉铺子": "ropz",
    "车主": "ropz",
    "罗宾": "ropz",
    "罗斌": "ropz",
    "ropz": "ropz",
    "911": "ropz",
    # frozen
    "寒冰": "frozen",
    "冰雪奇缘": "frozen",
    "frozen": "frozen",
    "寒王": "frozen",
    # b1t
    "大b哥": "b1t",
    "大b": "b1t",
    "b1t": "b1t",
    "bit": "b1t",
    "bot": "b1t",
    # jL
    "jl": "jL",
    # iM
    "阿努比斯跑打": "iM",
    "im": "iM",
    "pm": "iM",
    "pm2.5": "iM",
    # Aleksib
    "小李子": "Aleksib",
    "李神": "Aleksib",
    "李子": "Aleksib",
    "处理": "Aleksib",
    "aleksib": "Aleksib",
    # zweih
    "紫薇": "zweih",
    "哲伟": "zweih",
    "zweih": "zweih",
    # w0nderful
    "玩的福": "w0nderful",
    "王德发": "w0nderful",
    "wonderful": "w0nderful",
    "w0nderful": "w0nderful",
    "pdf": "w0nderful",
    # chopper
    "大超": "chopper",
    "天道超": "chopper",
    "chopper": "chopper",
    # zont1x
    "宗主": "zont1x",
    "宗宗": "zont1x",
    "zont1x": "zont1x",
    "zontix": "zont1x",
    "啊啊啊啊": "zont1x",
    # device
    "阿汤哥": "device",
    "阿汤": "device",
    "玩机爸": "device",
    "device": "device",
    "流脓": "device",
    "人类极限": "device",
    "dev1ce": "device",
    # NiKo
    "尼公子": "NiKo",
    "尼古拉科维奇": "NiKo",
    "小科维奇": "NiKo",
    "niko": "NiKo",
    "大虾": "NiKo",
    "软脚虾": "NiKo",
    "夜店王子": "NiKo",
    "老尼": "NiKo",
    "我尼": "NiKo",
    "虾哥": "NiKo",
    # huNter-
    "表哥": "huNter-",
    "猎人": "huNter-",
    "hunter": "huNter-",
    "hunter-": "huNter-",
    # Snax
    "白熊": "Snax",
    "snax": "Snax",
    # malbsMd
    "马尔布斯": "malbsMd",
    "危地马拉战神": "malbsMd",
    "malbsmd": "malbsMd",
    "malbs": "malbsMd",
    # HeavyGod (2025/2026 G2)
    "heavygod": "HeavyGod",
    "重神": "HeavyGod",
    "胖神": "HeavyGod",
    # torzsi
    "托子": "torzsi",
    "托神": "torzsi",
    "托出": "torzsi",
    "torzsi": "torzsi",
    # xertioN
    "谢逊": "xertioN",
    "xertion": "xertioN",
    # Jimpphat (2025/2026 MOUZ)
    "jimpphat": "Jimpphat",
    "jimi": "Jimpphat",
    "吉米": "Jimpphat",
    "小吉米": "Jimpphat",
    # siuhy
    "修嗨": "siuhy",
    "小夫": "siuhy",
    "索嗨": "siuhy",
    "苏一": "siuhy",
    "休一": "siuhy",
    "siuhy": "siuhy",
    # Brollan
    "宝蓝": "Brollan",
    "brollan": "Brollan",
    # Jame
    "上帝": "Jame",
    "大詹": "Jame",
    "jame": "Jame",
    # FL1T
    "大天使长": "FL1T",
    "fl1t": "FL1T",
    # fame
    "菲姆": "fame",
    "fame": "fame",
    # n0rb3r7
    "诺伯特": "n0rb3r7",
    "诺博": "n0rb3r7",
    "norbert": "n0rb3r7",
    "n0rb3r7": "n0rb3r7",
    # tabseN
    "元首": "tabseN",
    "tabsen": "tabseN",
    # Chinese players
    "小鬼": "somebody",
    "孙宝迪": "somebody",
    "somebody": "somebody",
    "白菜": "Attacker",
    "attacker": "Attacker",
    "蛋神": "Danking",
    "蛋出": "Danking",
    "中门载物杀手": "Danking",
    "danking": "Danking",
    "茄子": "qz",
    "qz": "qz",
    "老队长": "captainMo",
    "mo": "captainMo",
    "captainmo": "captainMo",
    "259": "advent",
    "小鸡": "advent",
    "advent": "advent",
    "果酱年轻": "JamYoung",
    "杨易": "JamYoung",
    "jamyoung": "JamYoung",
    "西瓜": "westmelon",
    "westmelon": "westmelon",
    "大舅子": "Starry",
    "国产niko": "Starry",
    "starry": "Starry",
    "勾哥": "Jee",
    "jee": "Jee",
    "勾ee": "Jee",
    "pee": "Jee",
    "莫西雨": "Moseyuh",
    "moseyuh": "Moseyuh",
    "mercury": "Mercury",
    "汉堡": "Mercury",
    "emiliaqaq": "EmiliaQAQ",
    "emilia": "EmiliaQAQ",
    "艾米莉亚": "EmiliaQAQ",
    "z4kr": "z4kr",
    "扎克": "z4kr",
    "c4llm3su3": "C4LLM3SU3",
    "su3": "C4LLM3SU3",
    "苏弟": "C4LLM3SU3",
    # Aurora Turkish core (ex-Eternal Fire)
    "狠人": "XANTARES",
    "土耳其雨姐": "XANTARES",
    "xantares": "XANTARES",
    "左手": "woxic",
    "woxic": "woxic",
    "major": "MAJ3R",
    "maj3r": "MAJ3R",
    "维卡迪亚": "Wicadia",
    "wicadia": "Wicadia",
    "礼神": "Wicadia",
    "jottaaa": "jottAAA",
    "jotta": "jottAAA",
    # kyousuke (2025/2026 Falcons / Spirit Academy grad)
    "kyousuke": "kyousuke",
    "kyosuke": "kyousuke",
    "京介": "kyousuke",
    # FURIA 2025/2026 core
    "kscerato": "KSCERATO",
    "卡神": "KSCERATO",
    "卡塞拉托": "KSCERATO",
    "yuurih": "yuurih",
    "尤里": "yuurih",
    "fallen": "FalleN",
    "教父": "FalleN",
    "巴西教父": "FalleN",
    "佛冷": "FalleN",
    "molodoy": "molodoy",
    "年轻哥": "molodoy",
    "莫洛多伊": "molodoy",
    "yekindar": "YEKINDAR",
    "狂哥": "YEKINDAR",
    # The MongolZ 2025/2026 core
    "森祖": "Senzu",
    "senzu": "Senzu",
    "4k": "Techno",
    "techno": "Techno",
    "techno4k": "Techno",
    "布里茨": "bLitz",
    "blitz": "bLitz",
    "910": "910",
    "九幺零": "910",
    "蒙古狙": "910",
    "mzinho": "mzinho",
    "小m": "mzinho",
    "蒙古小孩": "mzinho",
    # CIS / EU / NA / SA notable players
    "电子哥": "electroNic",
    "电子": "electroNic",
    "electronic": "electroNic",
    "p元帅": "Perfecto",
    "perfecto": "Perfecto",
    "胖球": "Boombl4",
    "boombl4": "Boombl4",
    "鸡哥": "EliGE",
    "elige": "EliGE",
    "树懒": "NAF",
    "naf": "NAF",
    "ultimate": "ultimate",
    "豆豆": "apEX",
    "憨豆": "apEX",
    "apex": "apEX",
    "豆战胜佛": "apEX",
    "阿斌": "Spinx",
    "斯宾克斯": "Spinx",
    "spinx": "Spinx",
    "火仔": "flameZ",
    "flamez": "flameZ",
    "妹子": "mezii",
    "奶爸": "mezii",
    "mezii": "mezii",
    "马西西": "magixx",
    "magixx": "magixx",
    "tn1r": "tN1R",
    "tnir": "tN1R",
    "蛇": "stavn",
    "stavn": "stavn",
    "狗蛇": "stavn",
    "小天使": "stavn",
    "小狗使": "stavn",
    "鼠": "jabbi",
    "jabbi": "jabbi",
    "野榜": "Staehr",
    "staehr": "Staehr",
    "大壮": "blameF",
    "blamef": "blameF",
    "k0nfig": "k0nfig",
    "konfig": "k0nfig",
    "太阳神": "SunPayus",
    "sunpayus": "SunPayus",
    "马登": "Maden",
    "maden": "Maden",
    "龙哥": "TeSeS",
    "龙": "TeSeS",
    "神龙": "TeSeS",
    "teses": "TeSeS",
    "术士": "sjuush",
    "sjuush": "sjuush",
    "拍拍": "degster",
    "拍拍熊": "degster",
    "degster": "degster",
    "k3": "kyxsan",
    "kyxsan": "kyxsan",
    "nertz": "NertZ",
    "护工": "Hallzerk",
    "大汉": "Hallzerk",
    "hallzerk": "Hallzerk",
    "jt": "JT",
    "南非常规大师": "JT",
    "呼吸": "HooXi",
    "呼吸哥": "HooXi",
    "丹麦呼吸": "HooXi",
    "hooxi": "HooXi",
    "magisk": "Magisk",
    "魔男": "Magisk",
    "fl4mus": "FL4MUS",
    "flamus": "FL4MUS",
    "icy": "ICY",
    "matys": "MATYS",
    "makazze": "makazze",
    "jcobbb": "jcobbb",
    "biguzera": "biguzera",
    "insani": "insani",
    "nqz": "nqz",
    # Legends
    "coldzera": "coldzera",
    "冷神": "coldzera",
    "dupreeh": "dupreeh",
    "阿杜": "dupreeh",
    "gla1ve": "gla1ve",
    "诸葛雷夫": "gla1ve",
    "xyp9x": "Xyp9x",
    "九爷": "Xyp9x",
    "kennys": "kennyS",
    "k神": "kennyS",
    "f0rest": "f0rest",
    "老fo": "f0rest",
    "get_right": "GeT_RiGhT",
    "getright": "GeT_RiGhT",
    "狗头人": "GeT_RiGhT",
    "olofmeister": "olofmeister",
    "奥拉夫": "olofmeister",
    "stewie2k": "Stewie2K",
    "2k": "Stewie2K",
}


def _build_alias_table(raw: Mapping[str, str]) -> dict[str, str]:
    table: dict[str, str] = {_norm_space(k): v for k, v in raw.items()}
    # Guarantee every canonical target has a normalized self-entry.
    for target in set(table.values()):
        table.setdefault(_norm_space(target), target)
    return table


_TEAM_ALIASES: dict[str, str] = _build_alias_table(_RAW_TEAM_ALIASES)
_PLAYER_ALIASES: dict[str, str] = _build_alias_table(_RAW_PLAYER_ALIASES)
TEAM_ALIASES: dict[str, str] = _TEAM_ALIASES
PLAYER_ALIASES: dict[str, str] = _PLAYER_ALIASES


def canonical_team(name: str) -> str:
    """Resolve a team nickname/abbreviation to its formal HLTV name, or return stripped input."""
    q = _norm_space(name)
    return _TEAM_ALIASES.get(q, (name or "").strip())


def canonical_player(nick: str) -> str:
    """Resolve a player nickname/slang to its formal HLTV nick, or return stripped input."""
    q = _norm_space(nick)
    return _PLAYER_ALIASES.get(q, (nick or "").strip())


def team_alias_variants(name: str) -> set[str]:
    """Return all normalized aliases that resolve to a team's formal name."""
    formal = _norm_space(canonical_team(name))
    return {alias for alias, target in _TEAM_ALIASES.items() if _norm_space(target) == formal}


def player_alias_variants(nick: str) -> set[str]:
    """Return all normalized aliases that resolve to a player's formal nick."""
    formal = _norm_space(nick)
    return {alias for alias, target in _PLAYER_ALIASES.items() if _norm_space(target) == formal}


def _word_boundary_contains(needle: str, haystack: str) -> bool:
    """Return True if ``needle`` appears at token boundaries inside ``haystack``."""
    if not needle or not haystack:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None


def target_matches(query: str, display: str, kind: str = "team") -> bool:
    """Check whether ``query`` matches a subscribed target (used for unsubscribe).

    Accepts ONLY:
    1. Exact normalized match (plus asymmetric ``deleet`` for players only).
    2. Exact alias match (canonical or variant).
    3. Safe ASCII prefix of ``display`` with ``len(query) >= 4`` (excluding stopwords).
    """
    q = _norm_space(query)
    disp = _norm_space(display)
    if not q or not disp:
        return False

    if kind == "team":
        if team_name_matches(q, disp):
            return True
        canon_q = _norm_space(canonical_team(query))
        canon_d = _norm_space(canonical_team(display))
        if canon_q and (team_name_matches(canon_q, disp) or (canon_d and canon_q == canon_d)):
            return True
        if q in team_alias_variants(display):
            return True
    elif kind == "player":
        if nick_matches(query, display):
            return True
        canon_q = _norm_space(canonical_player(query))
        if canon_q and nick_matches(canon_q, display):
            return True
        if q in player_alias_variants(display):
            return True
    elif q == disp:
        return True

    if len(q) >= 4 and q.isascii() and q not in _STOPWORDS and disp.startswith(q):
        return True
    return False


def team_matches_filter(filter_str: str, team_name: str) -> bool:
    """Return True if ``team_name`` matches a schedule/results filter ``filter_str``.

    Rules:
    - Exact normalized match always succeeds.
    - Short aliases (``len <= 3``) match ONLY by exact equality (never bidirectional
      substring matching, so ``ra`` never matches ``Astralis``/``Aurora`` and ``ts``
      never matches ``G2 Esports``/``mousesports``).
    - Full names allow word-boundary matches or ``>= 4``-char unidirectional substring
      matches (and ``>= 2``-char non-ASCII substring matches against CJK aliases).
    """
    q = _norm_space(filter_str)
    t = _norm_space(team_name)
    if not q or not t:
        return False
    if q == t:
        return True

    canon_t = _norm_space(_TEAM_ALIASES.get(t, ""))
    canon_q = _norm_space(_TEAM_ALIASES.get(q, ""))
    if canon_q:
        if canon_q == t or (canon_t and canon_q == canon_t):
            return True
        if len(canon_q) >= 4 and (canon_q in t or _word_boundary_contains(canon_q, t)):
            return True
        if len(canon_q) <= 3 and _word_boundary_contains(canon_q, t):
            return True

    variants = team_alias_variants(team_name)
    if q in variants:
        return True

    if q.isascii():
        if len(q) >= 4:
            if q in t:
                return True
            if any(len(v) >= 4 and q in v for v in variants):
                return True
        elif q not in _STOPWORDS and q not in _TEAM_ALIASES and _word_boundary_contains(q, t):
            return True
    elif len(q) >= 2:
        if q in t:
            return True
        if any(not v.isascii() and q in v for v in variants):
            return True

    return False


# —————————————————————— Rank & Tiebreaking Helpers ——————————————————————


def _tiebreak_exact(query: str, strong: list[_T], name_of: Callable[[_T], str]) -> list[_T]:
    """Prefer the unique exact-case match when multiple casefold/leet candidates exist."""
    q = (query or "").strip()
    exact = [c for c in strong if name_of(c) == q]
    return exact if len(exact) == 1 else strong


def _dedup_players(players: Iterable[SearchPlayer]) -> list[SearchPlayer]:
    out: list[SearchPlayer] = []
    seen: set[str] = set()
    for p in players:
        if p.id in seen:
            continue
        seen.add(p.id)
        out.append(p)
    return out


def _dedup_teams(teams: Iterable[SearchTeam]) -> list[SearchTeam]:
    out: list[SearchTeam] = []
    seen: set[str] = set()
    for t in teams:
        if t.id in seen:
            continue
        seen.add(t.id)
        out.append(t)
    return out


def _rank_value(value: Any) -> int | None:
    """Normalize a catalog rank into a positive integer, or None if missing/invalid."""
    try:
        rank = int(value)
    except (TypeError, ValueError):
        return None
    return rank if rank > 0 else None


def _team_rank_lookup(
    teams: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Build ``(by_id, by_key)`` world-rank maps, populating BOTH maps for every team."""
    by_id: dict[str, int] = {}
    by_key: dict[str, int] = {}
    for team in teams or ():
        rank = _rank_value(team.get("rank"))
        if rank is None:
            continue
        team_id = str(team.get("team_id") or "").strip()
        if team_id and (team_id not in by_id or rank < by_id[team_id]):
            by_id[team_id] = rank
        key = team_key(str(team.get("team_key") or team.get("name") or ""))
        if key and (key not in by_key or rank < by_key[key]):
            by_key[key] = rank
    return by_id, by_key


def _claimed_team_keys(teams: Sequence[Mapping[str, Any]] | None) -> set[str]:
    """Return team keys already bound to a ranked numeric HLTV ``team_id``."""
    claimed: set[str] = set()
    for team in teams or ():
        if _rank_value(team.get("rank")) is None:
            continue
        team_id = str(team.get("team_id") or "").strip()
        if not (team_id and team_id.isascii() and team_id.isdecimal()):
            continue
        key = team_key(str(team.get("team_key") or team.get("name") or ""))
        if key:
            claimed.add(key)
    return claimed


def _rank_team_candidate(
    candidate: SearchTeam,
    rank_by_id: Mapping[str, int],
    rank_by_key: Mapping[str, int],
    claimed_keys: frozenset[str] | set[str],
) -> int | None:
    """Resolve a candidate team's rank without letting unranked namesake IDs inherit rank."""
    if candidate.id in rank_by_id:
        return rank_by_id[candidate.id]
    key = team_key(candidate.name)
    if (
        candidate.id
        and candidate.id.isascii()
        and candidate.id.isdecimal()
        and key in claimed_keys
    ):
        return None
    return rank_by_key.get(key)


def _player_rank_lookup(
    players: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Build ``(by_id, by_team)`` team-rank maps for players."""
    by_id: dict[str, int] = {}
    by_team: dict[str, int] = {}
    for player in players or ():
        rank = _rank_value(player.get("team_rank"))
        if rank is None:
            continue
        player_id = str(player.get("player_id") or "").strip()
        if player_id and (player_id not in by_id or rank < by_id[player_id]):
            by_id[player_id] = rank
        key = team_key(str(player.get("team_key") or player.get("team") or ""))
        if key and (key not in by_team or rank < by_team[key]):
            by_team[key] = rank
    return by_id, by_team


def _choose_by_rank(
    candidates: list[_T],
    rank_of: Callable[[_T], int | None],
) -> tuple[_T | None, list[_T]]:
    """Pick the unique best-ranked candidate, or return rank-ordered candidates on ties."""
    ranked = [(candidate, _rank_value(rank_of(candidate))) for candidate in candidates]
    known = [(candidate, rank) for candidate, rank in ranked if rank is not None]
    if not known:
        return None, candidates
    best_rank = min(rank for _, rank in known)
    winners = [candidate for candidate, rank in known if rank == best_rank]
    if len(winners) == 1:
        return winners[0], []
    ordered = [
        candidate
        for candidate, _ in sorted(
            ranked,
            key=lambda item: (item[1] is None, item[1] if item[1] is not None else 0),
        )
    ]
    return None, ordered


def _resolve_hits(
    query: str,
    alias: str | None,
    hits: list[_T],
    name_of: Callable[[_T], str],
    rank_of: Callable[[_T], int | None],
) -> tuple[ResolveStatus, _T | None, list[_T]]:
    """Disambiguate 1+ hits: exact query case -> world rank -> exact alias case."""
    if len(hits) == 1:
        return "ok", hits[0], []

    narrowed = _tiebreak_exact(query, hits, name_of)
    if len(narrowed) == 1:
        return "ok", narrowed[0], []

    chosen, ordered = _choose_by_rank(narrowed, rank_of)
    if chosen is not None:
        return "ok", chosen, []

    if alias and alias != query.strip():
        alias_exact = _tiebreak_exact(alias, ordered, name_of)
        if len(alias_exact) == 1:
            return "ok", alias_exact[0], []

    return "ambiguous", None, ordered[:8]


# —————————————————————— Suggestions ——————————————————————


def _suggest_teams(
    query: str,
    items: Sequence[SearchTeam],
    limit: int = 6,
) -> list[SearchTeam]:
    """Suggest nearby teams on miss (never applies deleet to team names)."""
    q = _norm_space(query)
    if not q:
        return []
    out: list[SearchTeam] = []
    seen: set[str] = set()
    for it in items:
        if q in _norm_space(it.name):
            out.append(it)
            seen.add(it.id)
            if len(out) >= limit:
                return out
    if len(q) >= 2:
        for alias_key, target in _TEAM_ALIASES.items():
            if q in alias_key:
                for it in items:
                    if it.id not in seen and team_name_matches(target, it.name):
                        out.append(it)
                        seen.add(it.id)
                        if len(out) >= limit:
                            return out
    return out


def _suggest_players(
    query: str,
    items: Sequence[SearchPlayer],
    limit: int = 6,
) -> list[SearchPlayer]:
    """Suggest nearby players on miss (casefold + player deleet + alias prefix)."""
    q = cf(query)
    dq = deleet(query)
    if not q:
        return []
    out: list[SearchPlayer] = []
    seen: set[str] = set()
    for it in items:
        n = it.nick
        if q in cf(n) or (len(dq) >= 3 and dq in deleet(n)):
            out.append(it)
            seen.add(it.id)
            if len(out) >= limit:
                return out
    if len(q) >= 2:
        for alias_key, target in _PLAYER_ALIASES.items():
            if q in alias_key:
                for it in items:
                    if it.id not in seen and nick_matches(target, it.nick):
                        out.append(it)
                        seen.add(it.id)
                        if len(out) >= limit:
                            return out
    return out


# —————————————————————— Catalog & Search Adapters ——————————————————————


def _load_teams(catalog: TeamCatalog | None) -> list[Mapping[str, Any]]:
    if catalog is None:
        return []
    if callable(catalog):
        return list(catalog() or ())
    if hasattr(catalog, "all_index_teams"):
        return list(catalog.all_index_teams() or ())
    return list(catalog)


def _load_players(catalog: PlayerCatalog | None) -> list[Mapping[str, Any]]:
    if catalog is None:
        return []
    if callable(catalog):
        return list(catalog() or ())
    if hasattr(catalog, "all_index_players"):
        return list(catalog.all_index_players() or ())
    return list(catalog)


def parse_search_payload(json_text: str) -> tuple[list[SearchPlayer], list[SearchTeam]]:
    """Parse HLTV ``/search?term=`` JSON into ``(players, teams)``."""
    try:
        data = json.loads(json_text)
    except (TypeError, ValueError):
        return [], []
    root: dict[str, Any] | None = None
    if isinstance(data, list):
        for el in data:
            if isinstance(el, dict) and ("players" in el or "teams" in el):
                root = el
                break
    elif isinstance(data, dict):
        root = data
    if not isinstance(root, dict):
        return [], []

    players: list[SearchPlayer] = []
    for p in root.get("players") or ():
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        nick = str(p.get("nickName") or "").strip()
        if not pid or not nick:
            continue
        team = p.get("team") if isinstance(p.get("team"), dict) else None
        team_name = str(team.get("name")).strip() if team and team.get("name") else None
        team_logo = None
        if team:
            team_logo = team.get("teamLogoDay") or team.get("teamLogoNight")
        full = " ".join(
            part
            for part in (
                str(p.get("firstName") or "").strip(),
                str(p.get("lastName") or "").strip(),
            )
            if part
        )
        players.append(
            SearchPlayer(pid, nick, full, team_name, team_logo, bool(p.get("retired")))
        )

    teams: list[SearchTeam] = []
    for tm in root.get("teams") or ():
        if not isinstance(tm, dict):
            continue
        tid = str(tm.get("id") or "").strip()
        name = str(tm.get("name") or "").strip()
        if not tid or not name:
            continue
        logo_url = tm.get("teamLogoDay") or tm.get("teamLogoNight")
        teams.append(SearchTeam(tid, name, logo_url))
    return players, teams


async def _run_search(
    search_fn: SearchSource,
    term: str,
) -> tuple[list[SearchPlayer], list[SearchTeam]] | None:
    if callable(search_fn):
        payload = await search_fn(term)
    else:
        payload = await search_fn.fetch_search(term)
    if payload is None:
        return None
    if isinstance(payload, str):
        return parse_search_payload(payload)
    players, teams = payload
    return list(players), list(teams)


# —————————————————————— Local & Online Resolution ——————————————————————


def resolve_team_local(query: str, catalog: TeamCatalog) -> TeamResolution:
    """Resolve a team against the local catalog (zero network requests)."""
    q = (query or "").strip()
    if not q:
        return TeamResolution("none")
    team_rows = _load_teams(catalog)
    if not team_rows:
        return TeamResolution("error")

    cands: list[SearchTeam] = []
    local_rank_by_cand_id: dict[str, int | None] = {}
    for t in team_rows:
        name = str(t.get("name") or "")
        if not name:
            continue
        cand_id = str(t.get("team_id") or t.get("team_key") or "")
        cands.append(SearchTeam(cand_id, name, t.get("logo_url")))
        row_rank = _rank_value(t.get("rank"))
        prev = local_rank_by_cand_id.get(cand_id)
        if cand_id not in local_rank_by_cand_id or (
            row_rank is not None and (prev is None or row_rank < prev)
        ):
            local_rank_by_cand_id[cand_id] = row_rank

    rank_by_id, rank_by_key = _team_rank_lookup(team_rows)
    claimed_keys = _claimed_team_keys(team_rows)

    def rank_of(candidate: SearchTeam) -> int | None:
        if candidate.id in local_rank_by_cand_id:
            return local_rank_by_cand_id[candidate.id]
        return _rank_team_candidate(candidate, rank_by_id, rank_by_key, claimed_keys)

    alias = _TEAM_ALIASES.get(_norm_space(q))
    if alias:
        hits = [t for t in cands if team_name_matches(alias, t.name)]
        if hits:
            status, team, candidates = _resolve_hits(q, alias, hits, lambda t: t.name, rank_of)
            return TeamResolution(status, team=team, candidates=candidates)

    strong = [t for t in cands if team_name_matches(q, t.name)]
    if strong:
        status, team, candidates = _resolve_hits(q, alias, strong, lambda t: t.name, rank_of)
        return TeamResolution(status, team=team, candidates=candidates)

    return TeamResolution("none", candidates=_suggest_teams(q, cands))


def resolve_player_local(query: str, catalog: PlayerCatalog) -> PlayerResolution:
    """Resolve a player against the local catalog (zero network requests)."""
    q = (query or "").strip()
    if not q:
        return PlayerResolution("none")
    player_rows = _load_players(catalog)
    if not player_rows:
        return PlayerResolution("error")

    cands = [
        SearchPlayer(
            str(p.get("player_id") or ""),
            str(p.get("nick") or ""),
            "",
            p.get("team"),
            None,
        )
        for p in player_rows
        if p.get("player_id") and p.get("nick")
    ]
    rank_by_id, rank_by_team = _player_rank_lookup(player_rows)

    def rank_of(candidate: SearchPlayer) -> int | None:
        return rank_by_id.get(candidate.id) or rank_by_team.get(team_key(candidate.team or ""))

    alias = _PLAYER_ALIASES.get(_norm_space(q))
    if alias:
        hits = [p for p in cands if nick_matches(alias, p.nick)]
        if hits:
            status, player, candidates = _resolve_hits(q, alias, hits, lambda p: p.nick, rank_of)
            return PlayerResolution(status, player=player, candidates=candidates)

    strong = [p for p in cands if nick_matches(q, p.nick)]
    if strong:
        status, player, candidates = _resolve_hits(q, alias, strong, lambda p: p.nick, rank_of)
        return PlayerResolution(status, player=player, candidates=candidates)

    return PlayerResolution("none", candidates=_suggest_players(q, cands))


async def resolve_player(
    search_fn: SearchSource,
    query: str,
    catalog: PlayerCatalog | None = None,
) -> PlayerResolution:
    """Resolve a player via HLTV search, searching canonical aliases first."""
    q = (query or "").strip()
    if not q:
        return PlayerResolution("none")

    alias = _PLAYER_ALIASES.get(_norm_space(q))
    primary_term = alias if (alias and cf(alias) != cf(q)) else q

    first = await _run_search(search_fn, primary_term)
    if first is None:
        return PlayerResolution("error")
    found_players, _ = first
    found_players = _dedup_players(found_players)

    player_rows = _load_players(catalog)
    rank_by_id, rank_by_team = _player_rank_lookup(player_rows)

    def rank_of(candidate: SearchPlayer) -> int | None:
        return rank_by_id.get(candidate.id) or rank_by_team.get(team_key(candidate.team or ""))

    if alias:
        alias_hits = [p for p in found_players if nick_matches(alias, p.nick)]
        if alias_hits:
            status, player, candidates = _resolve_hits(
                q, alias, alias_hits, lambda p: p.nick, rank_of
            )
            return PlayerResolution(status, player=player, candidates=candidates)

        # Fallback: also query raw ASCII input if canonical alias search missed.
        if q.isascii() and cf(q) != cf(primary_term):
            second = await _run_search(search_fn, q)
            if second is not None:
                raw_players, _ = second
                found_players = _dedup_players([*found_players, *raw_players])
                alias_hits = [p for p in found_players if nick_matches(alias, p.nick)]
                if alias_hits:
                    status, player, candidates = _resolve_hits(
                        q, alias, alias_hits, lambda p: p.nick, rank_of
                    )
                    return PlayerResolution(status, player=player, candidates=candidates)

    if not found_players:
        return PlayerResolution("none")

    strong = [p for p in found_players if nick_matches(q, p.nick)]
    if strong:
        status, player, candidates = _resolve_hits(q, alias, strong, lambda p: p.nick, rank_of)
        return PlayerResolution(status, player=player, candidates=candidates)

    return PlayerResolution("ambiguous", candidates=found_players[:6])


async def resolve_team(
    search_fn: SearchSource,
    query: str,
    catalog: TeamCatalog | None = None,
) -> TeamResolution:
    """Resolve a team via HLTV search, searching canonical aliases first."""
    q = (query or "").strip()
    if not q:
        return TeamResolution("none")

    alias = _TEAM_ALIASES.get(_norm_space(q))
    primary_term = alias if (alias and cf(alias) != cf(q)) else q

    first = await _run_search(search_fn, primary_term)
    if first is None:
        return TeamResolution("error")
    _, found_teams = first
    found_teams = _dedup_teams(found_teams)

    team_rows = _load_teams(catalog)
    rank_by_id, rank_by_key = _team_rank_lookup(team_rows)
    claimed_keys = _claimed_team_keys(team_rows)

    def rank_of(candidate: SearchTeam) -> int | None:
        return _rank_team_candidate(candidate, rank_by_id, rank_by_key, claimed_keys)

    if alias:
        alias_hits = [t for t in found_teams if team_name_matches(alias, t.name)]
        if alias_hits:
            status, team, candidates = _resolve_hits(q, alias, alias_hits, lambda t: t.name, rank_of)
            return TeamResolution(status, team=team, candidates=candidates)

        # Fallback: also query raw ASCII input if canonical alias search missed.
        if q.isascii() and cf(q) != cf(primary_term):
            second = await _run_search(search_fn, q)
            if second is not None:
                _, raw_teams = second
                found_teams = _dedup_teams([*found_teams, *raw_teams])
                alias_hits = [t for t in found_teams if team_name_matches(alias, t.name)]
                if alias_hits:
                    status, team, candidates = _resolve_hits(
                        q, alias, alias_hits, lambda t: t.name, rank_of
                    )
                    return TeamResolution(status, team=team, candidates=candidates)

    if not found_teams:
        return TeamResolution("none")

    strong = [t for t in found_teams if team_name_matches(q, t.name)]
    if strong:
        status, team, candidates = _resolve_hits(q, alias, strong, lambda t: t.name, rank_of)
        return TeamResolution(status, team=team, candidates=candidates)

    return TeamResolution("ambiguous", candidates=found_teams[:6])


__all__ = [
    "PLAYER_ALIASES",
    "TEAM_ALIASES",
    "PlayerCatalog",
    "PlayerCatalogProtocol",
    "PlayerResolution",
    "ResolveStatus",
    "SearchFetcherProtocol",
    "SearchFn",
    "SearchPayload",
    "SearchPlayer",
    "SearchSource",
    "SearchTeam",
    "TeamCatalog",
    "TeamCatalogProtocol",
    "TeamResolution",
    "canonical_player",
    "canonical_team",
    "cf",
    "deleet",
    "nick_matches",
    "parse_search_payload",
    "player_alias_variants",
    "resolve_player",
    "resolve_player_local",
    "resolve_team",
    "resolve_team_local",
    "target_matches",
    "team_alias_variants",
    "team_key",
    "team_matches_filter",
    "team_name_matches",
]
