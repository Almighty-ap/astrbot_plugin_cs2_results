"""CS2 结果插件核心领域数据模型（零框架依赖，纯标准库 dataclass）。

覆盖 HLTV 解析、持久化存储、卡片渲染、订阅路由与统一 Outbox 投递全部数据结构。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

CN_TZ = timezone(timedelta(hours=8))

OutboxKind = Literal["map", "start", "morning", "finale", "major_stage", "news"]
DeliveryStatus = Literal["pending", "sent", "retry", "dead", "cancelled", "expired"]
PayloadKind = Literal["image", "text"]
GroupMode = Literal["full", "concise", "home"]
TargetKind = Literal["team", "player"]


def _norm_ws(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _dedup_urls(urls: list[str | None]) -> list[str]:
    return list(dict.fromkeys(u for u in urls if u))


# ————————————————————————— 基础与比赛模型 —————————————————————————


@dataclass
class TeamRef:
    """战队引用（兼任赛事对阵槽位：已确定队名时 ``known=True``，否则用 ``desc`` 占位）。"""

    name: str = ""
    team_id: str = ""
    logo_url: str | None = None
    ranking: int | None = None
    desc: str = ""
    team_key: str = ""

    @property
    def known(self) -> bool:
        return bool(self.name)


@dataclass
class PlayerStat:
    """单图或单场战绩表中的一名选手数据。"""

    nick: str
    rating: float
    kills: int | None = None
    deaths: int | None = None
    player_id: str = ""
    adr: float | None = None
    kast: float | None = None

    @property
    def kd(self) -> str | None:
        """击杀-死亡字符串，如 ``'43-16'``；数据缺失时返回 None。"""
        if self.kills is None or self.deaths is None:
            return None
        return f"{self.kills}-{self.deaths}"


@dataclass
class MapResult:
    """单张地图的比分、半场分布与选手数据。"""

    name: str
    mapstatsid: str | None = None
    team1_score: int | None = None
    team2_score: int | None = None
    winner: str | None = None  # "team1" / "team2" / None
    halves: str = ""  # 如 "(5:7; 4:6)"
    finished: bool = False
    team1_players: list[PlayerStat] = field(default_factory=list)
    team2_players: list[PlayerStat] = field(default_factory=list)
    picked_by: str | None = None  # "team1" / "team2" / "decider" / None

    def key(self) -> str:
        """去重键：优先 mapstatsid，缺失时退回图名与比分。"""
        return self.mapstatsid or f"{self.name}:{self.team1_score}-{self.team2_score}"


@dataclass
class VrsCell:
    """VRS 预测 / 赛果面板中的单个单元格（积分、世界排名与名次涨跌）。"""

    points: str = ""  # "1238pt" / "+32pt" / "-30pt"
    rank: int | None = None
    rank_delta: int | None = None
    trend: str = "unchanged"  # "rising" / "falling" / "unchanged"

    @property
    def signed(self) -> bool:
        """是否为带正负号的增减量格（用于卡片上色）。"""
        return self.points.startswith(("+", "-"))


@dataclass
class VrsRow:
    """VRS 面板里的一支战队行。"""

    name: str
    current: VrsCell | None = None
    win: VrsCell | None = None
    lose: VrsCell | None = None


@dataclass
class VrsMatchForecast:
    """比赛页 Valve 世界排名（VRS）预测 / 赛后结算面板。"""

    settled: bool = False
    rows: list[VrsRow] = field(default_factory=list)

    def pair(self, team1: str, team2: str) -> tuple[VrsRow, VrsRow] | None:
        """按 ``(team1, team2)`` 对齐两行；名称无法匹配时按页面顺序兜底。"""
        if len(self.rows) < 2:
            return None
        first, second = self.rows[0], self.rows[1]
        n1, n2 = _norm_ws(team1).lower(), _norm_ws(team2).lower()
        if _norm_ws(first.name).lower() == n2 and _norm_ws(second.name).lower() == n1:
            return second, first
        return first, second


@dataclass
class LineupTeam:
    """比赛页首发五人阵容。"""

    name: str
    ordinal: int  # 1 或 2
    players: list[tuple[str, str]] = field(default_factory=list)  # [(player_id, nick), ...]
    rank: int | None = None
    logo_url: str | None = None


@dataclass
class MatchDetail:
    """HLTV 单场比赛完整详情。"""

    match_id: str
    url: str
    event_name: str
    event_id: str | None = None
    stage: str = ""
    best_of: int = 3
    is_lan: bool = False
    team1: str = ""
    team2: str = ""
    team1_logo: str | None = None
    team2_logo: str | None = None
    event_logo: str | None = None
    maps: list[MapResult] = field(default_factory=list)
    vrs: VrsMatchForecast | None = None
    start_unix: int = 0
    countdown: str = ""
    lineups: list[LineupTeam] = field(default_factory=list)

    @property
    def series1(self) -> int:
        return sum(1 for m in self.maps if m.finished and m.winner == "team1")

    @property
    def series2(self) -> int:
        return sum(1 for m in self.maps if m.finished and m.winner == "team2")

    @property
    def series_over(self) -> bool:
        need = self.best_of // 2 + 1
        return max(self.series1, self.series2) >= need or (
            self.best_of == 1 and any(m.finished for m in self.maps)
        )

    def logo_urls(self) -> list[str]:
        return _dedup_urls([self.team1_logo, self.team2_logo, self.event_logo])


@dataclass
class LiveMatch:
    """``/matches`` 页面中正在直播的一场比赛。"""

    match_id: str
    url: str
    event_id: str | None = None
    event_name: str = ""
    team1: str = ""
    team2: str = ""
    team1_logo: str | None = None
    team2_logo: str | None = None
    event_logo: str | None = None
    best_of: str = ""
    score1: int | None = None
    score2: int | None = None

    def logo_urls(self) -> list[str]:
        return _dedup_urls([self.team1_logo, self.team2_logo, self.event_logo])


@dataclass
class ScheduledMatch:
    """日程卡单行：待开始 / 进行中 / 已结束三种状态共用。"""

    match_id: str
    event_id: str | None = None
    event_name: str = ""
    event_logo: str | None = None
    team1: str = ""
    team2: str = ""
    start_unix: int = 0  # ms；finished 时为完赛时间戳，live 缺失为 0
    best_of: str = ""  # "bo1" / "bo3" / "bo5" / ""
    team1_logo: str | None = None
    team2_logo: str | None = None
    status: str = "upcoming"  # "upcoming" / "live" / "finished"
    score1: int | None = None
    score2: int | None = None
    winner: str | None = None  # "team1" / "team2" / None
    url: str = ""

    def logo_urls(self) -> list[str]:
        return _dedup_urls([self.team1_logo, self.team2_logo, self.event_logo])


@dataclass
class FinishedMatch:
    """``/results`` 页面解析出的已完赛场次（用于补报、战报回顾与晨报）。"""

    match_id: str
    url: str = ""
    event_id: str | None = None
    event_name: str = ""
    event_logo: str | None = None
    team1: str = ""
    team2: str = ""
    team1_logo: str | None = None
    team2_logo: str | None = None
    score1: int = 0
    score2: int = 0
    winner: str | None = None  # "team1" / "team2" / None
    best_of: str = ""
    finished_unix: int = 0  # ms

    def logo_urls(self) -> list[str]:
        return _dedup_urls([self.team1_logo, self.team2_logo, self.event_logo])

    def to_scheduled(self) -> ScheduledMatch:
        """转换为 ``status='finished'`` 的 :class:`ScheduledMatch` 以便复用日程卡渲染。"""
        return ScheduledMatch(
            match_id=self.match_id,
            event_id=self.event_id,
            event_name=self.event_name,
            event_logo=self.event_logo,
            team1=self.team1,
            team2=self.team2,
            start_unix=self.finished_unix,
            best_of=self.best_of,
            team1_logo=self.team1_logo,
            team2_logo=self.team2_logo,
            status="finished",
            score1=self.score1,
            score2=self.score2,
            winner=self.winner,
            url=self.url,
        )


# ————————————————————————— 赛事与赛程模型 —————————————————————————


@dataclass
class EventSummary:
    """HLTV 赛事摘要（涵盖白名单引用与 ``/events`` 顶级赛事卡片元数据）。"""

    event_id: str
    name: str
    slug: str = ""
    start_unix: int = 0  # ms
    end_unix: int = 0  # ms
    date_text: str = ""
    teams: str = ""
    prize: str = ""
    location: str = ""
    logo_url: str | None = None
    featured: bool = False
    status: str = ""

    @property
    def id(self) -> str:
        return self.event_id


@dataclass
class BracketMatch:
    """淘汰赛对阵树 / 瑞士轮通用的单场对阵节点。"""

    match_id: str | None = None
    url: str = ""
    start_unix: int = 0  # ms；未排期为 0
    best_of: int = 3
    team1: TeamRef = field(default_factory=TeamRef)
    team2: TeamRef = field(default_factory=TeamRef)
    score1: int | None = None
    score2: int | None = None
    winner: str | None = None  # "team1" / "team2" / None
    finished: bool = False
    live: bool = False

    def logo_urls(self) -> list[str]:
        return _dedup_urls([self.team1.logo_url, self.team2.logo_url])


@dataclass
class BracketRound:
    """淘汰赛对阵树的一轮（如 1/4 决赛、半决赛、总决赛）。"""

    name: str
    matchups: list[BracketMatch] = field(default_factory=list)
    stage: str = ""  # 归一化英文阶段名（quarterfinal / semifinal / grandfinal …）
    requires_opponent_selection: bool = False

    def is_pending(self) -> bool:
        """本轮是否尚未产生可展示的真实对阵。"""
        if not self.requires_opponent_selection:
            return not any(
                mu.finished or mu.live or mu.match_id or mu.start_unix for mu in self.matchups
            )
        return not any(
            mu.finished
            or mu.live
            or (mu.team1.known and mu.team2.known and bool(mu.match_id or mu.start_unix))
            for mu in self.matchups
        )


@dataclass
class Bracket:
    """单败或双败淘汰赛对阵树。"""

    kind: str  # "single" / "double"
    name: str
    upper: list[BracketRound] = field(default_factory=list)
    lower: list[BracketRound] = field(default_factory=list)
    finals: list[BracketRound] = field(default_factory=list)

    def all_rounds(self) -> list[BracketRound]:
        return self.upper + self.lower + self.finals

    def is_pending(self) -> bool:
        """整棵对阵树是否均尚未确定对阵。"""
        return all(r.is_pending() for r in self.all_rounds())

    def known_rounds(self) -> list[BracketRound]:
        """已产生对阵的轮次。"""
        return [r for r in self.all_rounds() if not r.is_pending()]

    def pending_rounds(self) -> list[BracketRound]:
        """尚未产生对阵的轮次。"""
        return [r for r in self.all_rounds() if r.is_pending()]

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = []
        for rnd in self.all_rounds():
            for mu in rnd.matchups:
                urls.extend(mu.logo_urls())
        return _dedup_urls(urls)


@dataclass
class SwissRecord:
    """瑞士轮单个战绩分组块（普通对阵池或晋级 / 淘汰队伍列表）。"""

    record: str  # 如 "2:0" / "3-0"
    kind: str = "normal"  # "normal" / "advanced" / "eliminated"
    matchups: list[BracketMatch] = field(default_factory=list)
    teams: list[TeamRef] = field(default_factory=list)

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = []
        for mu in self.matchups:
            urls.extend(mu.logo_urls())
        urls.extend(t.logo_url for t in self.teams)
        return _dedup_urls(urls)


@dataclass
class SwissColumn:
    """瑞士轮中的一列（一轮比赛）。"""

    status: str = "upcoming"  # "finished" / "active" / "upcoming"
    records: list[SwissRecord] = field(default_factory=list)

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = []
        for rec in self.records:
            urls.extend(rec.logo_urls())
        return _dedup_urls(urls)


@dataclass
class SwissGroup:
    """瑞士轮赛段整体结构。"""

    columns: list[SwissColumn] = field(default_factory=list)
    name: str = ""

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = []
        for col in self.columns:
            urls.extend(col.logo_urls())
        return _dedup_urls(urls)


@dataclass
class GroupStanding:
    """小组循环赛积分表。"""

    name: str
    header: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)

    def logo_urls(self) -> list[str]:
        return _dedup_urls([str(r["logo"]) for r in self.rows if r.get("logo")])


@dataclass
class EventSchedule:
    """赛事详情页的完整赛程结构（瑞士轮 / 淘汰赛对阵树 / 小组积分表）。"""

    event_id: str
    name: str
    logo_url: str | None = None
    date_text: str = ""
    prize: str = ""
    location: str = ""
    status: str = ""
    swiss: SwissGroup | None = None
    brackets: list[Bracket] = field(default_factory=list)
    groups: list[GroupStanding] = field(default_factory=list)

    def has_structure(self) -> bool:
        return bool(self.swiss or self.brackets or self.groups)

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = [self.logo_url]
        if self.swiss:
            urls.extend(self.swiss.logo_urls())
        for bracket in self.brackets:
            urls.extend(bracket.logo_urls())
        for group in self.groups:
            urls.extend(group.logo_urls())
        return _dedup_urls(urls)


# ————————————————————————— 选手、战队、排行与交手模型 —————————————————————————


@dataclass
class PlayerRecentMatch:
    """选手近期单场 / 系列赛战绩。"""

    opponent: str
    score: str = ""
    result: str = "unknown"  # "win" / "loss" / "draw" / "unknown"
    event: str = ""
    date: str = ""
    rating: float | None = None
    url: str = ""
    team: str = ""
    map_name: str = ""
    is_best_of: bool = False
    kills: int | None = None
    deaths: int | None = None
    maps_count: int = 1
    match_id: str = ""


@dataclass
class PlayerStats:
    """从 ``/stats/players/...`` 解析的选手统计指标与七维角色评分。"""

    rating: float | None = None
    kd: float | None = None
    kills: int | None = None
    deaths: int | None = None
    maps: int | None = None
    adr: float | None = None
    kast: float | None = None
    impact: float | None = None
    kpr: float | None = None
    dpr: float | None = None
    role_stats: list[tuple[str, int]] = field(default_factory=list)
    scope: str = ""
    round_swing: float | None = None
    rating_version: str = ""


@dataclass
class PlayerProfile:
    """HLTV 选手主页完整画像。"""

    player_id: str
    nick: str
    realname: str = ""
    age_text: str = ""
    country: str = ""
    team: str = ""
    team_id: str = ""
    team_logo: str | None = None
    avatar: str | None = None
    rating: float | None = None
    kd: float | None = None
    kd_scope: str = ""
    adr: float | None = None
    kast: float | None = None
    impact: float | None = None
    kpr: float | None = None
    dpr: float | None = None
    kills: int | None = None
    deaths: int | None = None
    maps: int | None = None
    stats_period: str = ""
    stats_url: str = ""
    role_stats: list[tuple[str, int]] = field(default_factory=list)
    recent_matches: list[PlayerRecentMatch] = field(default_factory=list)
    major_wins: int = 0
    major_mvps: int = 0
    top20_text: str = ""
    prize_money: str = ""
    round_swing: float | None = None
    rating_version: str = ""

    def to_stats(self) -> PlayerStats:
        """抽取当前画像中的统计面板为 :class:`PlayerStats`。"""
        return PlayerStats(
            rating=self.rating,
            kd=self.kd,
            kills=self.kills,
            deaths=self.deaths,
            maps=self.maps,
            adr=self.adr,
            kast=self.kast,
            impact=self.impact,
            kpr=self.kpr,
            dpr=self.dpr,
            role_stats=list(self.role_stats),
            scope=self.kd_scope,
            round_swing=self.round_swing,
            rating_version=self.rating_version,
        )


@dataclass
class TeamRosterPlayer:
    """战队主页现役 / 替补阵容成员。"""

    player_id: str
    nick: str
    status: str = ""
    rating: float | None = None


@dataclass
class TeamRecentMatch:
    """战队主页近期比赛记录。"""

    opponent: str
    score: str = ""
    result: str = "unknown"  # "win" / "loss" / "draw" / "unknown"
    event: str = ""
    date: str = ""
    url: str = ""


@dataclass
class TeamProfile:
    """HLTV 战队主页完整画像。"""

    team_id: str
    name: str
    country: str = ""
    logo_url: str | None = None
    world_rank: int | None = None
    regional_rank: int | None = None
    region: str = ""
    vrs_rank: int | None = None
    vrs_regional_rank: int | None = None
    vrs_region: str = ""
    average_age: float | None = None
    coach: str = ""
    win_rate: str = ""
    win_streak: str = ""
    roster: list[TeamRosterPlayer] = field(default_factory=list)
    recent_results: list[TeamRecentMatch] = field(default_factory=list)


@dataclass
class RankingEntry:
    """排行榜条目（统一承载 HLTV 世界榜与 Valve VRS 全球榜）。"""

    rank: int | None
    name: str
    team_id: str | None = None
    points: int | None = None
    region: str = ""  # EU / AM / AS / ""
    players: list[tuple[str, str]] = field(default_factory=list)  # [(player_id, nick), ...]
    player_ids: list[str] = field(default_factory=list)
    logo_url: str | None = None
    rank_change: str | None = None
    country: str | None = None
    source: str = "hltv"  # "hltv" / "vrs" / "match_vrs" / "valve_github"
    updated_at: float = 0.0

    @property
    def resolved_player_ids(self) -> list[str]:
        """返回去重保序的选手 ID 列表（兼容 ``player_ids`` 与 ``players`` 二者）。"""
        if self.player_ids:
            return list(dict.fromkeys(self.player_ids))
        return list(dict.fromkeys(pid for pid, _ in self.players if pid))


@dataclass
class SearchPlayer:
    """HLTV ``/search?term=`` 返回的选手搜索候选。"""

    id: str
    nick: str
    fullname: str = ""
    team: str | None = None
    team_logo: str | None = None
    retired: bool = False


@dataclass
class SearchTeam:
    """HLTV ``/search?term=`` 返回的战队搜索候选。"""

    id: str
    name: str
    logo_url: str | None = None


@dataclass
class H2HMatch:
    """两队历史交手记录中的单场比赛。"""

    match_id: str
    url: str
    date_ms: int
    event_name: str
    team1: str
    team2: str
    score1: int
    score2: int
    winner: str  # "team1" / "team2"
    is_cs2: bool = True
    date_text: str = ""


@dataclass
class H2HResult:
    """两队历史交手汇总（含总胜负、CS2 胜负与近期交手列表）。"""

    team1: str
    team2: str
    team1_id: str = ""
    team2_id: str = ""
    team1_logo: str | None = None
    team2_logo: str | None = None
    total_matches: int = 0
    team1_wins: int = 0
    team2_wins: int = 0
    cs2_matches: int = 0
    cs2_team1_wins: int = 0
    cs2_team2_wins: int = 0
    matches: list[H2HMatch] = field(default_factory=list)
    team1_players: list[str] = field(default_factory=list)
    team2_players: list[str] = field(default_factory=list)
    is_fallback: bool = False
    fallback_date: str = ""

    def logo_urls(self) -> list[str]:
        return _dedup_urls([self.team1_logo, self.team2_logo])


# ————————————————————————— 赛事收官与 Major 赛段晋级模型 —————————————————————————


@dataclass
class FinalePlacement:
    """赛事收官名次表中的一行（冠军 / Top 8 名次）。"""

    rank: str  # "1st" / "2nd" / "3-4th"
    rank_num: int
    team_name: str
    team_id: str = ""
    logo_url: str | None = None
    prize: str = ""


@dataclass
class FinalePlayerAward:
    """赛事 MVP 或最佳阵容 / EVP 获奖选手。"""

    nick: str
    player_id: str = ""
    full_name: str = ""
    player_url: str = ""
    avatar_url: str | None = None
    team_name: str = ""
    rating: float | None = None
    rating_label: str = "Rating"
    maps: int | None = None
    role: str = ""  # "MVP" / "EVP" / 位置名 / ""
    coin_type: str = ""  # "gold" / "silver" / ""


@dataclass
class LinkedEventStage:
    """HLTV Grouped events 中的关联赛段信息。"""

    event_id: str
    slug: str = ""
    url: str = ""
    stage_label: str = ""
    full_name: str = ""
    start_unix: int = 0
    end_unix: int = 0
    start_text: str = ""
    end_text: str = ""


@dataclass
class EventStageGroup:
    """多赛段赛事（如 CS Major Stage 1~3 & Playoffs）的归并元信息。"""

    is_major: bool = False
    base_name: str = ""
    base_key: str = ""
    final_event_id: str = ""
    final_event_slug: str = ""
    final_event_url: str = ""
    final_end_unix: int = 0
    group_start_unix: int = 0
    group_end_unix: int = 0
    merged_date_text: str = ""
    sibling_stages: list[LinkedEventStage] = field(default_factory=list)


@dataclass
class EventFinaleData:
    """赛事收官卡完整结构化数据（冠军、Top 8、MVP 与最佳阵容）。"""

    event_id: str
    event_url: str = ""
    event_name: str = ""
    date_text: str = ""
    prize: str = ""
    location: str = ""
    logo_url: str | None = None
    status: str = ""
    ended: bool = False
    is_preliminary_stage: bool = False
    skip_reason: str = ""
    champion: FinalePlacement | None = None
    placements: list[FinalePlacement] = field(default_factory=list)
    mvp: FinalePlayerAward | None = None
    team_of_the_event: list[FinalePlayerAward] = field(default_factory=list)
    team_of_the_event_source: str = ""  # "team_of_the_event" / "stats_top_players" / "evp" / ""
    teams: list[TeamRef] = field(default_factory=list)
    player_ids: list[str] = field(default_factory=list)
    linked_events: list[LinkedEventStage] = field(default_factory=list)
    stage_group: EventStageGroup | None = None
    missing_sections: list[str] = field(default_factory=list)
    degraded: bool = False

    def needs_stats_fetch(self) -> bool:
        """已完赛且非前置赛段时，判断是否仍需补抓 ``/stats?event={id}`` 获取最佳阵容。"""
        if not self.ended or self.is_preliminary_stage:
            return False
        return self.team_of_the_event_source not in (
            "team_of_the_event",
            "stats_top_players",
        ) or len(self.team_of_the_event) < 5

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = [self.logo_url]
        if self.champion:
            urls.append(self.champion.logo_url)
        urls.extend(p.logo_url for p in self.placements)
        urls.extend(t.logo_url for t in self.teams)
        return _dedup_urls(urls)


@dataclass
class MajorStageTeamRow:
    """CS Major 瑞士轮赛段晋级 / 出局战况表中的一支战队条目。"""

    team_name: str
    record: str  # "3-0" / "3-1" / "3-2" / "2-3" / "1-3" / "0-3"
    outcome: Literal["advanced", "eliminated"]
    record_label: str = ""
    team_id: str = ""
    team_key: str = ""
    logo_url: str | None = None


@dataclass
class MajorStageRecapData:
    """CS Major 瑞士轮赛段（Stage 1 / 2 / 3）晋级与出局赛况表数据。"""

    event_id: str
    event_url: str = ""
    event_name: str = ""
    raw_name: str = ""
    date_text: str = ""
    location: str = ""
    prize: str = ""
    logo_url: str | None = None
    ended: bool = False
    stage_completed: bool = False
    is_combined_with_playoffs: bool = False
    stage_key: str = ""  # "stage1" / "stage2" / "stage3" / "swiss"
    stage_label: str = ""
    next_stage_label: str = ""
    advanced: list[MajorStageTeamRow] = field(default_factory=list)
    eliminated: list[MajorStageTeamRow] = field(default_factory=list)
    pending_slots: int = 0
    unfinished_matchups: int = 0
    round5_active: bool = False
    teams: list[TeamRef] = field(default_factory=list)
    player_ids: list[str] = field(default_factory=list)
    source: str = ""  # "swiss" / "placements"

    def by_record(
        self, outcome: Literal["advanced", "eliminated"]
    ) -> dict[str, list[MajorStageTeamRow]]:
        """按战绩分桶返回晋级或出局战队映射。"""
        rows = self.advanced if outcome == "advanced" else self.eliminated
        buckets: dict[str, list[MajorStageTeamRow]] = {}
        for row in rows:
            buckets.setdefault(row.record, []).append(row)
        return buckets

    def logo_urls(self) -> list[str]:
        urls: list[str | None] = [self.logo_url]
        urls.extend(row.logo_url for row in self.advanced)
        urls.extend(row.logo_url for row in self.eliminated)
        urls.extend(t.logo_url for t in self.teams)
        return _dedup_urls(urls)


# ————————————————————————— 资讯、Outbox 与订阅持久化模型 —————————————————————————


@dataclass(frozen=True)
class NewsItem:
    """HLTV RSS 单条原始资讯。"""

    guid: str
    title: str
    description: str = ""
    link: str = ""
    image_url: str = ""
    pub_time: datetime | None = None


@dataclass(frozen=True)
class TranslatedNews:
    """经过分类与（可选）LLM 翻译总结后的资讯展示模型。"""

    item: NewsItem
    category: str = "综合"
    title_zh: str = ""
    summary_zh: str = ""
    pub_time_text: str = ""
    translated: bool = False

    @property
    def display_title(self) -> str:
        return self.title_zh or self.item.title

    @property
    def display_summary(self) -> str:
        return self.summary_zh or self.item.description


@dataclass(frozen=True, slots=True)
class OutboxBatch:
    """统一 Outbox 投递批次（共享一份已持久化的图片 / 文本 payload）。"""

    batch_key: str
    kind: OutboxKind
    created_at: float
    updated_at: float
    payload_path: str | None = None
    payload_sha256: str | None = None
    payload_size: int | None = None
    payload_updated_at: float | None = None
    payload_kind: PayloadKind = "image"
    caption: str | None = None
    entity_id: str = ""
    sub_key: str = ""


@dataclass(frozen=True, slots=True)
class OutboxDelivery:
    """统一 Outbox 单目标投递记录（支持群聊与私聊 UMO，支持按 kind 区分投递类型）。"""

    batch_key: str
    kind: OutboxKind
    target_umo: str
    group_id: int
    status: DeliveryStatus = "pending"
    attempts: int = 0
    last_error: str | None = None
    next_retry_at: float | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    sent_at: float | None = None
    cancelled_at: float | None = None
    claim_owner: str | None = None
    claim_until: float | None = None
    mentions: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class GroupSubscription:
    """群级 CS2 订阅配置。"""

    group_id: int
    mode: GroupMode = "full"
    mute_enabled: bool = False
    mute_start: str = "23:00"
    mute_end: str = "08:00"
    morning_report: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class PersonalTarget:
    """个人级战队 / 选手订阅条目。"""

    group_id: int
    qq_user_id: int
    kind: TargetKind
    target_key: str  # team=normalized key; player=HLTV player id
    display: str
    created_at: float = 0.0


__all__ = [
    "CN_TZ",
    "Bracket",
    "BracketMatch",
    "BracketRound",
    "DeliveryStatus",
    "EventFinaleData",
    "EventSchedule",
    "EventStageGroup",
    "EventSummary",
    "FinalePlacement",
    "FinalePlayerAward",
    "FinishedMatch",
    "GroupMode",
    "GroupStanding",
    "GroupSubscription",
    "H2HMatch",
    "H2HResult",
    "LineupTeam",
    "LinkedEventStage",
    "LiveMatch",
    "MajorStageRecapData",
    "MajorStageTeamRow",
    "MapResult",
    "MatchDetail",
    "NewsItem",
    "OutboxBatch",
    "OutboxDelivery",
    "OutboxKind",
    "PayloadKind",
    "PersonalTarget",
    "PlayerProfile",
    "PlayerRecentMatch",
    "PlayerStat",
    "PlayerStats",
    "RankingEntry",
    "ScheduledMatch",
    "SearchPlayer",
    "SearchTeam",
    "SwissColumn",
    "SwissGroup",
    "SwissRecord",
    "TargetKind",
    "TeamProfile",
    "TeamRecentMatch",
    "TeamRef",
    "TeamRosterPlayer",
    "TranslatedNews",
    "VrsCell",
    "VrsMatchForecast",
    "VrsRow",
]
