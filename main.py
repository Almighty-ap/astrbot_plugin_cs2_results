"""cs2_results:在指定 QQ 群里,逐张小图播报 HLTV 顶级赛事(featured)的 CS2 战报。

三级轮询(自适应,只有订阅群存在时才请求 HLTV):
- 每天刷新顶级赛事白名单(/events 的 #FEATURED ∪ .big-event)
- 每几分钟扫 /matches,发现白名单赛事的直播 → 加入追踪
- 追踪中的比赛每 1-2 分钟抓比赛页,某张图打完就推一张战报卡

命令(COMMAND_START 见 .env,/cs2 或 cs2 均可):
  /cs2                 图片菜单,展示支持的功能(管理版仅在调试群/超管私聊出现)
  /cs2 订阅 / 退订      (群主/管理员/超管,群内)把本群加入/移出推送
  /cs2 订阅 战队|选手 <名字>  个人订阅(任何群成员):开赛提醒和每张地图赛果都 @ 你
  /cs2 退订 战队|选手 <名字>  移除个人订阅
  /cs2 我的订阅         查看你在本群订阅的战队/选手
  /cs2 赛事            未来 3 个月顶级赛事
  /cs2 日程            当前/下一个「比赛日」的关注赛事比赛(含赛果与直播)。比赛日按
                      时间空档聚类,不按日历日切——欧洲赛事跨午夜的末场仍算同一晚;
                      有上一比赛日赛果时,会一并展示在当前日程上方
  /cs2 赛程 [赛事名]    正在进行/即将开赛赛事的完整赛程(小组赛/淘汰赛)
  /cs2 排名 [vrs|hltv]    查看战队世界排名 TOP 20 榜单 (默认 Valve VRS 榜)
  /cs2 查询 选手 <名字>  选手近期 Rating / K/D、角色分与 Major 荣誉
  /cs2 查询 战队 <名字>  战队阵容、世界 / VRS 排名与近期战绩

管理/调试命令 —— 只在调试群(cfg.cs2_debug_groups,默认为空)或超管私聊可用,
普通群里视为未识别、落回公开帮助卡,不暴露其存在,也不泄露订阅信息:
  /cs2 状态            运行状态、白名单与订阅群信息
  /cs2 测试 [ID或URL]  立即渲染一场比赛的最新战报卡,便于测试
  /cs2 重试投递 [比赛ID] 重新激活全部或指定比赛的死信
  /cs2 刷新名录         强制刷新战队/选手本地名录(抓一次世界排行榜)
  /cs2 刷新VRS          强制刷新 Valve 世界排名总榜(抓一次 /valve-ranking/teams)
  /cs2 验证             测试 Cloudflare 通信并触发 Turnstile 自动穿透解盾
适配 AstrBot + NapCat(OneBot v11)。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from datetime import datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from . import event_finale, hltv, names, store
from . import render as card
from .config import Config
from .delivery import DeliveryWorker, drop_unreachable_subscription
from .fetcher import Fetcher, FetchPriority
from .news import NewsService
from .security import hltv_match_url

MessageEvent = AstrMessageEvent
GroupMessageEvent = AstrMessageEvent

cfg: Config
fetcher: Fetcher
delivery_worker: DeliveryWorker
news_service: NewsService | None = None
bot_context: Context | None = None
group_origin_resolver: Callable[[int], str | None] | None = None
user_origin_resolver: Callable[[int], str | None] | None = None
admin_ids: set[str] = set()
CN = ZoneInfo("Asia/Shanghai")


class _CommandFinished(Exception):
    """Raised by the legacy command object after a final response was sent."""


class _LegacyEvent:
    """Expose the small part of the NoneBot event surface used by the ported core."""

    def __init__(self, event: AstrMessageEvent, *, role: str | None = None) -> None:
        self._event = event
        self._role = role

    @property
    def group_id(self) -> int:
        try:
            return int(self._event.get_group_id() or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def user_id(self) -> int:
        try:
            return int(self._event.get_sender_id() or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def self_id(self) -> int:
        try:
            return int(self._event.get_self_id() or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def is_group(self) -> bool:
        return bool(self._event.get_group_id())

    @property
    def unified_msg_origin(self) -> str:
        return self._event.unified_msg_origin

    @property
    def sender(self) -> SimpleNamespace:
        role = self._role or getattr(self._event, "role", "member") or "member"
        return SimpleNamespace(role=role)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._event, name)


class _CommandContext:
    """Bridge old ``cs2.finish()`` / ``cs2.send()`` calls to AstrBot."""

    def __init__(self, event: AstrMessageEvent, *, stop_event: bool = True) -> None:
        self.event = event
        self.stop_event = stop_event

    @staticmethod
    def _components(payload: Any) -> list[Any]:
        if isinstance(payload, MessageChain):
            return list(payload.chain)
        if isinstance(payload, (list, tuple)):
            out: list[Any] = []
            for item in payload:
                out.extend(_CommandContext._components(item))
            return out
        if isinstance(payload, bytes):
            return [Comp.Image.fromBytes(payload)]
        if isinstance(payload, Path):
            return [Comp.Image.fromFileSystem(str(payload))]
        if isinstance(payload, str) and payload.lower().endswith(
            (".png", ".jpg", ".jpeg", ".webp", ".gif")
        ):
            return [Comp.Image.fromFileSystem(payload)]
        if isinstance(payload, str):
            return [Comp.Plain(payload)]
        return [payload]

    async def send(self, payload: Any) -> None:
        chain = MessageChain(chain=self._components(payload))
        await self.event.send(chain)

    async def finish(self, payload: Any) -> None:
        await self.send(payload)
        if self.stop_event:
            self.event.stop_event()
        raise _CommandFinished


class _LegacyCommand:
    """Context-local command object retained so the ported command core stays small."""

    async def send(self, payload: Any) -> None:
        ctx = _CURRENT_COMMAND.get()
        if ctx is None:
            raise RuntimeError("cs2 command context is not active")
        await ctx.send(payload)

    async def finish(self, payload: Any) -> None:
        ctx = _CURRENT_COMMAND.get()
        if ctx is None:
            raise RuntimeError("cs2 command context is not active")
        await ctx.finish(payload)


cs2 = _LegacyCommand()
_CURRENT_COMMAND: ContextVar[_CommandContext | None] = ContextVar(
    "cs2_current_command", default=None
)

# —— 运行时状态(不持久化)——
_followed: dict[str, hltv.LiveMatch] = {}
_pending_since: dict[str, float] = {}  # (match:mapkey) 首次见到完成但没评分的时间
_over_since: dict[str, float] = {}  # match_id → 首次判定系列赛结束的时间(收尾用)
_generation_alerted: set[str] = set()
_followed_since: dict[str, float] = {}  # match_id → 首次纳入追踪
_last_seen_live: dict[str, float] = {}  # match_id → 上次在 /matches 直播区见到
_score_fp: dict[str, tuple] = {}  # match_id → 最近一次解析的比分指纹
_score_stable: set[str] = set()  # 连续两次指纹相同 → 中盘可略退避
_pre_veto: set[str] = set()  # match_id → 页面正常但尚未选图(0 张真实地图)
_pre_veto_start_unix: dict[str, int] = {}  # match_id → 赛前页上未来开赛时间(ms)
# 非顶级赛事、且经比赛页确认无任何订阅命中(如被订阅选手替补下场)→ 记下,scan 不再反复追
_no_recipient_matches: set[str] = set()
# 名录顺路收集去重:每场比赛只把队名/首发写一次本地名录
_roster_sighted: set[str] = set()
_stat = {
    "last_scan": 0.0,
    "last_poll": "",
    "last_featured": "",
    "fail_streak": 0,
    "last_error": "",
    "sources": {},
    "capacity_followed": 0,
}
_command_last: dict[tuple[str, int], float] = {}
_follow_last: dict[str, float] = {}
_last_backstop = 0.0
_next_scan_at = 0.0
_next_backstop_at = 0.0
_startup_backstop_pending = True  # 首次补报用更宽时间窗
_background_tasks: set[asyncio.Task] = set()
_poll_task: asyncio.Task | None = None

# 个人订阅命令里「战队 / 选手」两类的同义词
_TEAM_WORDS = {"战队", "队", "team", "队伍"}
_PLAYER_WORDS = {"选手", "队员", "player", "选⼿"}
_SUB_WORDS = {"订阅", "sub", "subscribe"}
_UNSUB_WORDS = {"退订", "取消订阅", "取消", "unsub", "unsubscribe"}
_CLEAR_SUB_WORDS = {"清空订阅", "全部退订", "退订全部", "取消全部订阅"}
_ALL_TARGET_WORDS = {"全部", "所有", "all", "清空", "*"}
_MY_SUBS_WORDS = {"我的订阅", "我的", "订阅列表", "个人订阅", "mysubs", "mine"}


_WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _now() -> str:
    return datetime.now(CN).strftime("%Y-%m-%d %H:%M")


def _is_superuser(event: MessageEvent) -> bool:
    return str(event.user_id) in admin_ids


def _live_busy() -> bool:
    """当前是否有正在追踪的直播。有的话,全局节流几乎被逐图轮询占满,不应再让装饰性的
    logo 发现(每个赛事页占一个节流档)去抢额度、拖慢时效性强的战报推送。空闲期(如每日
    4 点白名单刷新时)_followed 为空,预热便能放开发现、一次填满。"""
    return bool(_followed)


def target_groups() -> set[int]:
    return store.get_subscriptions()


def _cooldown_left(event: MessageEvent) -> int:
    """群内按群、私聊按用户限流，避免公开查询并发挤占直播抓取和渲染。"""
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra) and get_extra("cs2_llm_tool_call", False):
        return 0
    if cfg.cs2_command_cooldown <= 0:
        return 0
    scope = (
        ("group", event.group_id)
        if event.is_group
        else ("user", event.user_id)
    )
    now = time.monotonic()
    left = cfg.cs2_command_cooldown - (now - _command_last.get(scope, 0.0))
    if left > 0:
        return max(1, int(left + 0.999))
    _command_last[scope] = now
    # 防无界增长:只保留仍在冷却窗口附近的条目
    keep_for = max(cfg.cs2_command_cooldown * 8, 300.0)
    if len(_command_last) > 64:
        stale = [k for k, t in _command_last.items() if now - t > keep_for]
        for k in stale:
            _command_last.pop(k, None)
    return 0


# 当前小图打到这个回合数就算「随时可能结束」(13 回合制,再拿 2 分即完场)
_ENDGAME_ROUNDS = 11
# 刚开图:再怎么快也要十几分钟才打得完,没必要密集轮询
_EARLY_ROUNDS = 5


def _live_map_phase(match_id: str) -> str:
    """从上一轮已在手的比分指纹推断当前小图打到哪了(零额外抓取)。

    ``_score_fp`` 存的就是每张图的 ``(name, t1, t2, finished, mapstatsid)``,而进行中
    那张图的比分是 scorebot 注入的**实时回合比分**(见 hltv 里的坑注)。这里只拿它
    **定轮询节奏**,不参与完赛判定 —— 判错顶多多抓/少抓一次,不会误报赛果。
    """
    if match_id in _pre_veto:
        return "pre_veto"
    fp = _score_fp.get(match_id)
    if not fp:
        return "unknown"
    live = [m for m in fp[2] if not m[3] and ((m[1] or 0) or (m[2] or 0))]
    if not live:  # 图间空档 / 还没开打
        return "unknown"
    top = max(max(m[1] or 0, m[2] or 0) for m in live)
    if top >= _ENDGAME_ROUNDS:
        return "endgame"
    if top <= _EARLY_ROUNDS:
        return "early"
    return "mid"


# 各局势分到的抓取权重(越大越勤)。权重只在**并发直播之间瓜分同一份额度**,
# 不改变总请求率 —— 见 _follow_poll_interval。
_PHASE_WEIGHT = {"endgame": 2.0, "mid": 1.0, "unknown": 1.0, "early": 0.6, "pre_veto": 0.5}
_STABLE_WEIGHT = 0.8  # 比分连续未变(中盘拉锯)略退避
_FOLLOW_INTERVAL_MIN = 60.0


def _follow_fail_streak(match_id: str) -> int:
    """Return the active fetch/parse failure streak for a followed match."""
    sources: dict = _stat.get("sources", {})
    return max(
        int((sources.get(f"match:{match_id}") or {}).get("fail_streak", 0)),
        int((sources.get(f"match:{match_id}:parse") or {}).get("fail_streak", 0)),
    )


def _follow_weight(match_id: str) -> float:
    phase = _live_map_phase(match_id)
    weight = _PHASE_WEIGHT.get(phase, 1.0)
    if phase not in ("endgame", "early", "pre_veto") and match_id in _score_stable:
        weight = min(weight, _STABLE_WEIGHT)
    return weight


def _follow_poll_interval(match_id: str, now: float | None = None) -> float:
    """单场追踪的自适应轮询间隔(秒)。

    - 等评分 / 系列赛已结束仍有 pending 卡 → 压到约 60s,尽快出图
    - 生成持续失败 / 抓取或解析连续失败 → 指数退避,避免抢占活跃比赛额度
    - **按局势加权瓜分额度**:当前小图有一方 ≥11 回合(随时可能完场)权重加倍,刚开图
      (≤5 回合)和赛前未选图(pre_veto)权重调低。多场并发时总请求率与原来「每场
      ``min_gap*(n+1)``」**完全一致**,只是把额度挪给「随时可能出结果」的场次。

    上限 ``max(600s, base)`` 是防「退避把局势看丢」:刚开图退太久,等回头再看时图
    可能已经打完,反而更慢。轮询循环是串行的(``_poll_once`` 每轮只提交一次抓取),
    真正的硬性限速是抓取层的闸门,所以这里稍微乐观一点不会造成请求堆积。
    """
    base = float(cfg.cs2_live_poll_interval * 60)
    if match_id in _generation_alerted:
        return max(base, 10 * 60)
    pending = any(k.startswith(f"{match_id}:") for k in _pending_since)
    if pending or match_id in _over_since:
        return min(base, 60.0)

    fail_streak = _follow_fail_streak(match_id)
    if fail_streak > 0:
        backoff = max(base, float(cfg.cs2_request_min_gap)) * (2 ** min(fail_streak - 1, 3))
        return min(max(600.0, base), backoff)

    # 新开赛特权通道:仅对尚未尝试抓取的新比赛保留最短间隔,避免失败或赛前 0 图长期霸占额度
    if (
        match_id not in _follow_last
        and match_id not in _score_fp
        and match_id not in _pre_veto
        and not store.already_pushed(match_id, "start")
    ):
        return _FOLLOW_INTERVAL_MIN

    weight = _follow_weight(match_id)
    n = len(_followed)
    if n > 1:
        total = sum(_follow_weight(mid) for mid in _followed) or float(n)
        want = total * cfg.cs2_request_min_gap * (n + 1) / (n * weight)
    else:
        want = base / weight
    interval = max(_FOLLOW_INTERVAL_MIN, min(want, max(600.0, base)))
    if match_id in _pre_veto:
        future_ms = _pre_veto_start_unix.get(match_id, 0)
        if future_ms:
            cur = time.time() if now is None else now
            secs_until = (future_ms - int(cur * 1000)) / 1000.0
            if secs_until > 180.0:
                interval = max(interval, min(max(600.0, base), secs_until - 120.0))
    return interval


def _follow_due_at(match_id: str, now: float | None = None) -> float:
    """Return the next eligible poll timestamp (0.0 only before the first attempt)."""
    if match_id not in _follow_last:
        return 0.0
    return _follow_last[match_id] + _follow_poll_interval(match_id, now=now)


def _match_score_fp(match: hltv.MatchDetail) -> tuple:
    return (
        match.series1,
        match.series2,
        tuple(
            (mp.name, mp.team1_score, mp.team2_score, mp.finished, mp.mapstatsid)
            for mp in match.maps
        ),
    )


def _drop_follow(match_id: str, *, reason: str) -> None:
    """从内存追踪表移除一场比赛(不改 outbox;是否 mark_done 由调用方决定)。"""
    _followed.pop(match_id, None)
    _follow_last.pop(match_id, None)
    _followed_since.pop(match_id, None)
    _last_seen_live.pop(match_id, None)
    _score_fp.pop(match_id, None)
    _score_stable.discard(match_id)
    _pre_veto.discard(match_id)
    _pre_veto_start_unix.pop(match_id, None)
    _over_since.pop(match_id, None)
    _generation_alerted.discard(match_id)
    _stat["sources"].pop(f"match:{match_id}", None)
    _stat["sources"].pop(f"match:{match_id}:parse", None)
    # 清掉该场 pending 评分等待
    for pk in [k for k in _pending_since if k.startswith(f"{match_id}:")]:
        _pending_since.pop(pk, None)
    logger.info(f"[cs2] 停止追踪 {match_id}: {reason}")


def _prune_stuck_follows(now: float) -> None:
    """放弃长期僵死的追踪:已离开 /matches 且超龄、无评分 pending、非 series_over 收尾。"""
    max_age = cfg.cs2_stuck_follow_hours * 3600
    for mid in list(_followed):
        age = now - _followed_since.get(mid, now)
        if age < max_age:
            continue
        if any(k.startswith(f"{mid}:") for k in _pending_since):
            continue
        if mid in _over_since and now - _over_since[mid] < 45 * 60:
            continue
        unseen = now - _last_seen_live.get(mid, 0.0)
        if unseen < min(max_age, 2 * 3600):
            continue
        _drop_follow(mid, reason=f"僵死追踪(已追踪 {age / 3600:.1f}h,离开直播列表 {unseen / 3600:.1f}h)")


def _spawn_background(coro, *, name: str) -> asyncio.Task:
    """登记后台任务，确保异常可见且进程退出时能够有序取消。"""
    task_name = f"cs2:{name}"
    existing = next(
        (task for task in _background_tasks if task.get_name() == task_name and not task.done()),
        None,
    )
    if existing is not None:
        coro.close()
        return existing
    task = asyncio.create_task(coro, name=task_name)
    _background_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            return
        if exc:
            logger.opt(exception=exc).error(f"[cs2] 后台任务 {t.get_name()} 异常")

    task.add_done_callback(_done)
    return task


async def _run_interval(
    job: Callable[[], Awaitable[None]],
    *,
    seconds: float,
    initial_delay: float,
    name: str,
) -> None:
    await asyncio.sleep(initial_delay)
    while True:
        try:
            await job()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 周期任务 {name} 失败: {e}")
        await asyncio.sleep(seconds)


async def _run_daily(
    job: Callable[[], Awaitable[None]], *, hour: int, minute: int, name: str
) -> None:
    while True:
        now = datetime.now(CN)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await job()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 每日任务 {name} 失败: {e}")


# ————————————————————————— 告警/健康 —————————————————————————
def _ok(source: str) -> None:
    sources: dict = _stat["sources"]
    state = sources.setdefault(source, {"fail_streak": 0, "last_error": ""})
    if state["fail_streak"]:
        logger.info(f"[cs2] 抓取恢复正常:{source}")
    state["fail_streak"] = 0
    _stat["fail_streak"] = max((s["fail_streak"] for s in sources.values()), default=0)


async def _fail(source: str, msg: str) -> None:
    # 主动的 Cloudflare 退避不是抓取故障,不应累计失败次数或触发告警。
    if "抓取失败" in msg and fetcher.backoff_remaining_seconds() > 0:
        logger.info(
            f"[cs2] {source}:{msg}(Cloudflare 退避中 "
            f"{fetcher.backoff_remaining_seconds() / 60:.1f} 分钟,不计入失败)"
        )
        return
    sources: dict = _stat["sources"]
    state = sources.setdefault(source, {"fail_streak": 0, "last_error": ""})
    state["fail_streak"] += 1
    state["last_error"] = f"{_now()} {msg}"
    _stat["fail_streak"] = max(s["fail_streak"] for s in sources.values())
    _stat["last_error"] = f"{_now()} {msg}"
    logger.warning(f"[cs2] {source}:{msg}(连续失败 {state['fail_streak']})")
    if state["fail_streak"] == cfg.cs2_alert_after_failures:
        await _alert(
            f"⚠️ cs2_results[{source}] 已连续 {state['fail_streak']} 次抓取失败,"
            f"HLTV 推送可能中断。\n最近错误:{msg}"
        )


async def _alert(text: str) -> None:
    if bot_context is None:
        logger.warning(f"[cs2] 无可用 AstrBot Context,告警仅记录日志:{text}")
        return
    delivered = False
    for uid in admin_ids:
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            logger.debug(f"[cs2] 跳过非数字管理员 ID: {uid}")
            continue
        origin = (
            user_origin_resolver(uid_int)
            if user_origin_resolver is not None
            else store.get_user_origin(uid_int)
        )
        if not origin:
            continue
        try:
            await bot_context.send_message(origin, MessageChain().message(text))
            delivered = True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[cs2] 告警私聊 {uid} 失败: {e}")
    if not delivered:
        logger.warning(f"[cs2] 没有管理员私聊会话可发送告警:{text}")


# ————————————————————————— 抓取/解析核心 —————————————————————————
async def refresh_whitelist() -> None:
    html = await fetcher.get_html(
        hltv.URL_EVENTS, wait_selector="#FEATURED, .events-month", priority="scan"
    )
    if not html:
        await _fail("events", "抓取失败")
        return
    _ok("events")
    etree = hltv.tree(html)
    events = hltv.parse_whitelist(etree)
    if not events:
        await _fail("events:parse", "页面存在但未解析出任何 featured/big event")
        return
    _ok("events:parse")
    excl = set(cfg.cs2_force_exclude_events)
    tuples = [(e.id, e.slug, e.name) for e in events if e.id not in excl]
    known = {e.id for e in events}
    for eid in cfg.cs2_force_include_events:
        if eid not in known and eid not in excl:
            tuples.append((eid, "", f"event {eid}"))
    store.update_whitelist(tuples)
    store.prune_whitelist(cfg.cs2_featured_sticky_days)
    # 登记白名单赛事的结束时间窗口，便于赛事收官后自动触发收官卡检查
    # （Major 的 Stage 1/2/3 等前置赛段统一归并至终局/主赛事，不作为独立赛事触发收官卡）
    featured_ids = hltv.featured_event_ids(etree)
    event_details = {e.id: e for e in hltv.parse_events(etree)}
    now_ts = time.time()
    for eid, slug, ename in tuples:
        det = event_details.get(eid)
        end_unix = det.end_unix if det else 0
        if eid in featured_ids:
            chk = (end_unix / 1000.0) if end_unix > 0 else (now_ts + 3600.0)
        elif end_unix > 0 and end_unix <= now_ts * 1000:
            chk = now_ts
        elif end_unix > 0:
            chk = end_unix / 1000.0
        else:
            chk = now_ts + 3600.0
        _note_watched_event_for_finale(
            eid,
            slug=slug,
            name=ename,
            end_unix=end_unix,
            next_check_at=chk,
            event_details=event_details,
            now_ts=now_ts,
        )
    for eid, info in store.whitelist_view().items():
        if eid not in excl and eid not in featured_ids:
            det = event_details.get(eid)
            if det is None or (det.end_unix and det.end_unix <= now_ts * 1000):
                _note_watched_event_for_finale(
                    eid,
                    slug=info.get("slug", ""),
                    name=info.get("name", ""),
                    end_unix=det.end_unix if det else 0,
                    next_check_at=now_ts,
                    event_details=event_details,
                    now_ts=now_ts,
                )
    _stat["last_featured"] = _now()
    logger.info(f"[cs2] 白名单刷新完成,共 {len(store.whitelist_event_ids())} 个赛事")


async def ensure_logos(match: hltv.MatchDetail) -> None:
    need = [u for u in match.logo_urls() if not store.has_logo(u)]
    if not need:
        return
    await fetcher.get_logos(match.url, need, priority="live")  # 内部逐张落盘


def _event_logo_missing(e: hltv.EventDetail) -> bool:
    u = store.get_event_logo_url(e.id)
    return not (u and store.has_logo(u))


async def ensure_event_logos(events: list[hltv.EventDetail], cap: int = 0) -> None:
    """给赛事列表补齐方形 eventlogo,并回填到 EventDetail.logo。

    listing 页只有横幅,方形 logo 只在各赛事页里 → URL 懒发现(抓一次赛事页,
    存 event_logos.json,之后免重抓),字节按 hash 缓存。抓页较贵,给个单轮上限
    cap(默认取命令级 cs2_events_logo_fetch_cap;预热任务传更大的 cap 一次填满)。

    只在后台任务/预热里 await 调用(会被 120s 节流拖长),命令路径一律走 _bg_*。
    """
    limit = cap or cfg.cs2_events_logo_fetch_cap
    discovered = 0
    for e in events:
        if store.get_event_logo_url(e.id):
            continue
        if discovered >= limit or _live_busy():
            # 有直播在追踪时,别用「每页一个节流档」的赛事页发现抢占直播轮询的额度,
            # 以免拖慢时效性强的单图战报推送。logo 是装饰性的,留到空闲/每日 4 点再补。
            break
        url = f"{hltv.BASE}/events/{e.id}/{e.slug or 'x'}"
        html = await fetcher.get_html(url, wait_selector="body", priority="warm")
        if not html:
            continue
        logo = hltv._pick_logo(hltv.tree(html), "eventlogo", e.name, allow_fallback=True)
        if logo:
            store.set_event_logo_url(e.id, logo)
            discovered += 1

    need = [u for e in events if (u := store.get_event_logo_url(e.id)) and not store.has_logo(u)]
    if need:
        await fetcher.get_logos(hltv.URL_EVENTS, need, priority="warm")  # 内部逐张落盘

    for e in events:
        e.logo = store.get_event_logo_url(e.id)


_ev_logo_bg = False


async def _bg_ensure_event_logos(events: list[hltv.EventDetail], cap: int = 0) -> None:
    """后台补齐赛事 logo(发现方形 URL + 抓字节),不阻塞命令。去重:同一时刻只跑一轮,
    命令被连发也只补一遍。异常只记日志——补不齐就下次再补,命令照样用首字母兜底出图。"""
    global _ev_logo_bg
    if _ev_logo_bg:
        return
    _ev_logo_bg = True
    try:
        await ensure_event_logos(events, cap=cap)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 后台赛事 logo 补齐失败: {e}")
    finally:
        _ev_logo_bg = False


async def _prewarm_logos(attempts: int = 3, retry_delay: float = 420.0) -> None:
    """预热 logo,取不到源页面就隔一会儿重试。

    坑(2026-07-21):预热是一次性的,而启动时机很容易撞上「没网」——Mac 睡醒后
    launchd 立刻拉起 bot,此时代理/网络还没恢复,/matches 抓取 ERR_INTERNET_DISCONNECTED
    → 一张 logo 都收不到,而且要等到次日 4 点的每日任务才会再试,中间所有 /cs2 日程
    都是首字母兜底。故拿不到 /matches 就重试几轮。
    """
    for attempt in range(max(1, attempts)):
        if await _prewarm_logos_once():
            return
        if attempt + 1 < attempts:
            logger.info(f"[cs2] logo 预热没拿到源页面,{retry_delay / 60:.0f} 分钟后重试")
            await asyncio.sleep(retry_delay)


async def _prewarm_logos_once() -> bool:
    """跑一轮预热;拿到 /matches(队标的主来源)才算有效,否则返回 False 让上层重试。

    (1) 窗口内所有顶级赛事的方形 logo → /cs2 赛事 首查通常已有图;
    (2) 今日 /matches + /results 上的队标/赛事 logo → /cs2 日程 首查通常已有图。
    一律用已缓存/陈旧兜底的页面解析,尽量不额外打 HLTV;缺的 logo 走后台抓。"""
    # (1) 赛事方形 logo —— 抓页发现较贵,用预热级大 cap 一次填满,之后每天基本 0 抓
    try:
        html = await fetcher.get_html(
            hltv.URL_EVENTS,
            wait_selector="#FEATURED, .events-month",
            max_age=cfg.cs2_cache_events_ttl,
            stale_age=cfg.cs2_stale_events,
            priority="warm",
        )
        if html:
            now = time.time() * 1000
            window = now + 90 * 86400 * 1000
            evs = [
                e
                for e in hltv.parse_events(html)
                if e.start_unix and e.start_unix <= window and (e.end_unix or e.start_unix) >= now
            ]
            await ensure_event_logos(evs, cap=cfg.cs2_events_logo_prewarm_cap)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 赛事 logo 预热失败: {e}")
    # (2) 今日队标/赛事 logo —— 从已缓存的 /matches + /results 收集,后台补齐缺失的
    try:
        need, seen = [], set()

        def _add(*us: str | None) -> None:
            for u in us:
                if u and u not in seen and not store.has_logo(u):
                    seen.add(u)
                    need.append(u)

        mhtml = await fetcher.get_html(
            hltv.URL_MATCHES,
            wait_selector=".match",
            max_age=cfg.cs2_cache_matches_ttl,
            stale_age=cfg.cs2_stale_matches,
            priority="warm",
        )
        if mhtml:
            mt = hltv.tree(mhtml)  # 建一次树,两个解析器复用(建树占单次解析 50~65%)
            for m in hltv.parse_upcoming_matches(mt):
                _add(m.event_logo, m.team1_logo, m.team2_logo)
            for m in hltv.parse_live_matches(mt):
                _add(m.event_logo, m.team1_logo, m.team2_logo)
        rhtml = await fetcher.get_html(
            hltv.URL_RESULTS,
            wait_selector=".result-con",
            max_age=cfg.cs2_cache_results_ttl,
            stale_age=cfg.cs2_stale_results,
            priority="warm",
        )
        if rhtml:
            for m in hltv.parse_results(rhtml):
                _add(m.event_logo, m.team1_logo, m.team2_logo)
        if need:
            fetcher.spawn_logos(hltv.URL_MATCHES, need, priority="warm")
        return mhtml is not None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 队标预热失败: {e}")
        return False


async def scan_live() -> bool:
    # 短 max_age:刚被 /cs2 日程 等用户命令拉过 /matches 时直接复用,少一次导航。
    html = await fetcher.get_html(
        hltv.URL_MATCHES,
        wait_selector=".match",
        max_age=cfg.cs2_scan_cache_max_age,
        priority="scan",
    )
    if not html:
        await _fail("matches", "抓取失败")
        return False
    _ok("matches")
    wl = store.whitelist_event_ids()
    excl = set(cfg.cs2_force_exclude_events)
    # 个人订阅关注的队(显式战队 ∪ 被订阅选手当前所属队);cs2_sub_any_tier=False 时不扩展。
    watch_teams = _watch_team_keys() if cfg.cs2_sub_any_tier else set()
    now = time.time()
    mtree = hltv.tree(html)
    for lm in hltv.parse_live_matches(mtree):
        top = bool(lm.event_id) and lm.event_id in wl and lm.event_id not in excl
        subbed = (
            bool(_match_team_keys(lm.team1, lm.team2) & watch_teams)
            and lm.match_id not in _no_recipient_matches
        )
        if top or subbed:
            if lm.event_id:
                _note_watched_event_for_finale(
                    lm.event_id, name=lm.event_name, next_check_at=now + 1800, now_ts=now
                )
            if lm.match_id not in _followed:
                tag = "" if top else " (个人订阅)"
                logger.info(f"[cs2] 开始追踪直播:{lm.event_name} · {lm.url}{tag}")
                _followed_since[lm.match_id] = now
            _followed[lm.match_id] = lm
            _last_seen_live[lm.match_id] = now
    if watch_teams:
        for um in hltv.parse_upcoming_matches(mtree):
            if um.event_id and (_match_team_keys(um.team1, um.team2) & watch_teams):
                _note_watched_event_for_finale(
                    um.event_id, name=um.event_name, next_check_at=now + 3600, now_ts=now
                )
    _prune_stuck_follows(now)
    followed_count = len(_followed)
    if followed_count > cfg.cs2_max_followed and _stat["capacity_followed"] != followed_count:
        lower_bound = int(cfg.cs2_request_min_gap * (followed_count + 1))
        logger.warning(
            f"[cs2] 同时追踪 {followed_count} 场，超过容量告警阈值 "
            f"{cfg.cs2_max_followed}；按当前节流单场轮询周期至少约 {lower_bound} 秒"
        )
    _stat["capacity_followed"] = followed_count
    return True


async def scan_backstop(now: float) -> bool:
    """补报:从 /results 找最近结束、但没被完整推送过的白名单比赛,纳入追踪走正常
    推送流程。兜住重启/离线/扫描间隙里结束的比赛(结果入库后比赛立刻离开 /matches,
    普通扫描就再也看不见它了——曾连续两次真实丢报)。/results 走页面缓存,
    idle 时每 cs2_cache_results_ttl 秒最多一次真实请求。

    进程启动后第一次补报使用 cs2_startup_backstop_window_min(默认 12h),
    之后回到 cs2_backstop_window_min。
    """
    global _startup_backstop_pending
    if not cfg.cs2_results_backstop:
        return True
    rhtml = await fetcher.get_html(
        hltv.URL_RESULTS,
        wait_selector=".result-con",
        max_age=cfg.cs2_cache_results_ttl,
        priority="scan",
    )
    if not rhtml:
        return False
    window_min = (
        cfg.cs2_startup_backstop_window_min
        if _startup_backstop_pending
        else cfg.cs2_backstop_window_min
    )
    start_ms = now * 1000 - window_min * 60 * 1000
    added = 0
    for rm in _finished_schedule_rows(rhtml, start_ms):
        eid = rm.event_id or _wl_id_for_result(rm)
        if eid:
            _note_watched_event_for_finale(
                eid, name=rm.event_name, next_check_at=now + 120, now_ts=now
            )
        mid = rm.match_id
        if mid in _followed or store.is_done(mid):
            continue
        logger.info(
            f"[cs2] 补报:{rm.team1} vs {rm.team2}({rm.event_name})已结束但无完整推送记录,纳入追踪"
        )
        _followed[mid] = hltv.LiveMatch(mid, rm.url, rm.event_id, rm.event_name)
        _followed_since.setdefault(mid, now)
        added += 1
    if _startup_backstop_pending:
        _startup_backstop_pending = False
        logger.info(
            f"[cs2] 启动宽窗口补报完成(窗口 {window_min} 分钟,新纳入 {added} 场)"
        )
    return True


async def follow_match(lm: hltv.LiveMatch, now: float) -> None:
    html = await fetcher.get_html(
        lm.url,
        wait_selector=".mapholder, .team1-gradient",
        priority="live",
    )
    if not html:
        await _fail(f"match:{lm.match_id}", "比赛页抓取失败")
        return
    _ok(f"match:{lm.match_id}")
    # 整场只建一棵树:比赛页 1.1MB,建树就占 ~14ms,而下面 parse_match / parse_lineup
    # 都要用它。首发阵容再按需解析一次(~16ms)供三处共用(名录收集 / 选手命中确认 /
    # 开赛卡),此前每处各解析一遍,直播轮询每 tick 每场要白花 30~48ms。
    mtree = hltv.tree(html)
    match = hltv.parse_match(mtree, lm.url)
    _lineups: list[hltv.LineupTeam] | None = None

    def lineups() -> list[hltv.LineupTeam]:
        nonlocal _lineups
        if _lineups is None:
            _lineups = hltv.parse_lineup(mtree)
        return _lineups

    if match.team1 == "Team 1" or match.team2 == "Team 2":
        await _fail(f"match:{lm.match_id}:parse", "比赛页结构无法识别")
        return
    _ok(f"match:{lm.match_id}:parse")
    note_match_vrs(match)  # 顺路收下两队的实时 VRS 名次(赛果一出就变,零额外请求)
    _followed_since.setdefault(lm.match_id, now)

    if match.maps:
        _pre_veto.discard(lm.match_id)
        _pre_veto_start_unix.pop(lm.match_id, None)
        # 成功拉到有效比赛图也算「还活着」,避免仅依赖 /matches 列表导致误杀
        _last_seen_live[lm.match_id] = now

        fp = _match_score_fp(match)
        prev = _score_fp.get(lm.match_id)
        if prev is None:
            _score_fp[lm.match_id] = fp
        elif prev == fp:
            _score_stable.add(lm.match_id)
        else:
            _score_fp[lm.match_id] = fp
            _score_stable.discard(lm.match_id)
    else:
        was_pre_veto = lm.match_id in _pre_veto
        _pre_veto.add(lm.match_id)
        cd_upper = (match.countdown or "").strip().upper()
        if match.start_unix and cd_upper != "LIVE" and match.start_unix > int(now * 1000):
            _pre_veto_start_unix[lm.match_id] = match.start_unix
        else:
            _pre_veto_start_unix.pop(lm.match_id, None)
        if cd_upper == "LIVE" or lm.match_id not in _pre_veto_start_unix:
            _last_seen_live[lm.match_id] = now
        if not was_pre_veto:
            eta = (
                f" (预计 {datetime.fromtimestamp(match.start_unix / 1000, CN).strftime('%H:%M')} CST)"
                if lm.match_id in _pre_veto_start_unix
                else ""
            )
            logger.info(f"[cs2] 比赛尚未选图(等待 BP):{match.team1} vs {match.team2}{eta}")

    await ensure_logos(match)

    # 名录顺路收集(每场一次,零额外抓取):两队名 + 首发 10 人(含当前所属队)并进本地名录。
    # 让转会/替补/新队自动跟上——订阅命令永远查本地,不实时打 HLTV。
    if lm.match_id not in _roster_sighted:
        _roster_sighted.add(lm.match_id)
        try:
            store.note_teams_seen([match.team1, match.team2])
            roster: list[tuple[str, str, str, str]] = []
            for lt in lineups():
                tname = lt.name or (match.team1 if lt.ordinal == 1 else match.team2)
                for pid, nick in lt.players:
                    roster.append((pid, nick, tname, names.team_key(tname)))
            store.set_player_teams(roster)  # 首发 10 人一个事务写完
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[cs2] 名录顺路收集失败: {e}")

    # 个人订阅:算出本场收件群 + 每群 @ 名单。选手命中顺路从已在手的比赛页首发解析确认
    # (零额外抓取)。无任何订阅时,顶级赛事退化为「所有火喇叭群、空 @」= 旧的纯播报。
    _, watch_players = _watch_targets()
    # lineup_player_ids() 内部就是 parse_lineup 再取 id,这里直接从已解析的阵容里取
    player_ids = (
        {pid for lt in lineups() for pid, _ in lt.players} if watch_players else set()
    )
    recipients = resolve_recipients(match.event_id, match.team1, match.team2, player_ids)

    # 非顶级赛事却算不出任何收件人(如靠选手所属队追进来、但该选手本场替补未上)→ 不必再追,
    # 记下避免 scan 反复把它捞回来,省抓取(顶级赛事必有火喇叭群,不会走到这)。
    if not recipients and not _top_tier(match.event_id):
        if len(_no_recipient_matches) < 2000:
            _no_recipient_matches.add(lm.match_id)
        _drop_follow(lm.match_id, reason=f"无收件人(非顶级未命中订阅){match.team1} vs {match.team2}")
        return

    if not match.maps:
        # 尚未完成选图前不提前推开赛提醒,避免延赛或赛前阶段提前误报
        return

    # 开赛提醒:仅在「刚开赛」(已完成图数低于阈值)且未发过时推送;发现得晚(已打了图)
    # 就只标记跳过,不补发陈旧的开赛卡。
    if not store.already_pushed(lm.match_id, "start"):
        finished_ct = sum(1 for mp in match.maps if mp.finished)
        if finished_ct < cfg.cs2_sub_start_skip_if_maps_done:
            await _push_start(match, lineups(), recipients)
        else:
            store.mark_pushed(lm.match_id, "start")

    for i, mp in enumerate(match.maps):
        if not mp.finished:
            continue
        # 去重要查两种键:mapstatsid 可能比胜负标记晚出现,首推可能用了
        # "图名:比分" 回退键,mapstatsid 出现后 key() 会变 → 不查旧键会重复推送。
        alt_key = f"{mp.name}:{mp.team1_score}-{mp.team2_score}"
        if store.already_pushed(lm.match_id, mp.key()) or store.already_pushed(
            lm.match_id, alt_key
        ):
            continue
        pk = f"{lm.match_id}:{mp.key()}"
        has_rating = bool(mp.team1_players or mp.team2_players)
        if not has_rating:
            first = _pending_since.setdefault(pk, now)
            if now - first < 8 * 60:  # 评分偶尔延迟,给最多 8 分钟
                # 等评分期间不要做中盘退避
                _score_stable.discard(lm.match_id)
                continue
        if await _push_map(match, i, recipients):
            store.mark_pushed(lm.match_id, mp.key())
            _pending_since.pop(pk, None)

    if not match.series_over:
        # 之前误判 series_over 留下的计时要清掉,否则真结束时 30 分钟兜底会立即放弃
        _over_since.pop(lm.match_id, None)
    if match.series_over:
        # 关键:结束≠立刻停追。BO1/决胜图打完即 series_over,但 HLTV 评分往往延迟
        # 十几分钟;此时若停追,上面那张"等评分"的战报就永远丢了(曾真实发生)。
        # 只有所有打完的图都推送完毕才停;比赛离开 /matches 没关系,追踪按 URL 轮询。
        pending = [
            mp.name
            for mp in match.maps
            if mp.finished
            and not store.already_pushed(lm.match_id, mp.key())
            and not store.already_pushed(
                lm.match_id, f"{mp.name}:{mp.team1_score}-{mp.team2_score}"
            )
        ]
        first_over = _over_since.setdefault(lm.match_id, now)
        _score_stable.discard(lm.match_id)
        if pending:
            if now - first_over < 30 * 60:
                logger.info(
                    f"[cs2] 系列赛已结束,等待生成剩余战报:"
                    f"{match.team1} vs {match.team2} · {pending}"
                )
            elif lm.match_id not in _generation_alerted:
                _generation_alerted.add(lm.match_id)
                logger.error(
                    f"[cs2] 系列赛结束超 30 分钟仍未生成战报 {pending}:"
                    f"{match.team1} vs {match.team2}；继续低频重试"
                )
                await _alert(
                    f"⚠️ cs2_results 战报生成持续失败:{match.team1} vs {match.team2}"
                    f" · {pending}；系统将继续重试"
                )
            return
        store.mark_done(lm.match_id)  # 补报去重:全部战报已生成入队；投递由 outbox 独立完成
        store.forget_old_pushed()
        if match.event_id:
            st = store.get_finale_state(match.event_id)
            eu = int(st.get("end_unix") or 0) if st else 0
            stage_l = (match.stage or "").lower()
            is_final = "final" in stage_l and "semi" not in stage_l and "quarter" not in stage_l
            major_info = hltv.parse_major_stage_info(match.event_name or "")
            major_stage_check = False
            if major_info and getattr(cfg, "cs2_major_stage_recap_enabled", True):
                if major_info["is_preliminary"]:
                    major_stage_check = (
                        match.best_of >= 3
                        or eu == 0
                        or now * 1000 >= eu - 24 * 3600 * 1000
                    )
                elif match.best_of >= 3 and not store.has_any_major_stage_recap_pushed(
                    match.event_id, "stage3"
                ):
                    # Stage 3 & Playoffs 合页赛事在 Stage 3 决胜 BO3 结束时即触发赛段晋级表检查
                    major_stage_check = True
            if is_final or eu == 0 or now * 1000 >= eu or major_stage_check:
                _note_watched_event_for_finale(
                    match.event_id,
                    name=match.event_name,
                    next_check_at=now + 120,
                    now_ts=now,
                )
        _drop_follow(
            lm.match_id,
            reason=f"系列赛结束 {match.team1} vs {match.team2}",
        )


# ————————————————————————— 个人订阅:关注集 / 收件人 / 开赛卡 —————————————————————————
def _watch_targets() -> tuple[set[str], set[str]]:
    """当前被订阅的 (team_keys, player_ids);轻量 SQL,扫描/推送前查一次。"""
    try:
        return store.distinct_target_keys()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 读取订阅目标失败: {e}")
        return set(), set()


def _match_team_keys(team1: str, team2: str) -> set[str]:
    return {names.cf(team1), names.cf(team2)} - {""}


def _watch_team_keys() -> set[str]:
    """需要在 /matches 上额外关注的队 = 显式战队订阅 ∪ 被订阅选手的当前所属队。"""
    teams, players = _watch_targets()
    keys = set(teams)
    keys |= store.get_player_team_keys(players)  # 一次查完,别每人一个事务
    return keys - {""}


def _top_tier(event_id: str | None) -> bool:
    if not event_id:
        return False
    return (
        event_id in store.whitelist_event_ids()
        and event_id not in set(cfg.cs2_force_exclude_events)
    )


def _is_top_tier_match(m: hltv.ScheduledMatch | hltv.LiveMatch) -> bool:
    """判断比赛是否属于顶级白名单赛事（支持已有 event_id 或通过 slug / 赛事名匹配）。
    若通过 slug 或赛事名匹配成功，会自动回填 m.event_id。
    """
    if m.event_id:
        return _top_tier(m.event_id)

    wl = store.whitelist_view()
    if not wl:
        return False

    path = m.url.rstrip("/").lower() if m.url else ""
    m_name = m.event_name.strip().lower() if m.event_name else ""

    for eid, info in wl.items():
        if not _top_tier(eid):
            continue
        slug = (info.get("slug") or "").strip().lower()
        name = (info.get("name") or "").strip().lower()

        matched = False
        if slug and (path.endswith(slug) or f"/{slug}" in path or f"-{slug}" in path):
            matched = True
        elif name and (m_name == name or name in m_name or m_name in name):
            matched = True

        if matched:
            m.event_id = eid
            return True

    return False


def resolve_recipients(
    event_id: str | None, team1: str, team2: str, player_ids: set[str]
) -> dict[int, set[int]]:
    """本场的 {收件群 → 要 @ 的 QQ 集}。

    - 顶级赛事: 所有未静音的火喇叭群都收(全量/精简模式), 命中个人订阅附带 @;
    - 主队模式群: 仅在命中本群成员订阅了相关战队/选手时才推送;
    - 静音时段: 若群处于免打扰静音期, 不实时下发推送(由晨报聚合);
    - 非顶级: 只有命中个人订阅的群才收(并 @)。
    """
    firehose = target_groups()
    if not firehose:
        return {}
    subs = store.recipients_for(firehose, _match_team_keys(team1, team2), player_ids)
    top = _top_tier(event_id)
    out: dict[int, set[int]] = {}
    for g in firehose:
        if store.is_group_muted_now(g):
            continue
        conf = store.get_group_subscription(g)
        mode = conf.get("mode", "full") if conf else "full"

        if mode == "home":
            if g in subs:
                out[g] = subs[g]
        elif top:
            out[g] = subs.get(g, set())
        elif g in subs:
            out[g] = subs[g]
    return out


async def _push_map(
    match: hltv.MatchDetail, i: int, recipients: dict[int, set[int]]
) -> bool:
    if not recipients:
        return True

    # 精简模式 (concise) 过滤: 仅在系列赛终局（match.series_over 且当前图是已完结的图）时推送
    is_series_final = match.series_over and (
        i == len(match.maps) - 1 or all(mp.finished for mp in match.maps[: i + 1])
    )
    target_recipients: dict[int, set[int]] = {}
    for g, mentions in recipients.items():
        conf = store.get_group_subscription(g)
        mode = conf.get("mode", "full") if conf else "full"
        if mode == "concise" and not is_series_final:
            continue
        target_recipients[g] = mentions

    if not target_recipients:
        return True

    map_key = match.maps[i].key()
    store.prepare_deliveries(
        match.match_id, map_key, list(target_recipients.keys()), mentions=target_recipients
    )
    if store.get_delivery_payload(match.match_id, map_key):
        return True

    when = f"{_now()} 北京时间"
    try:
        png = await card.render_map_card(match, i, when)
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 渲染失败: {e}")
        return False
    store.set_delivery_payload(match.match_id, map_key, png)
    logger.info(f"[cs2] 战报已进入投递队列:{match.team1} vs {match.team2} · 第 {i + 1} 图")
    return True


async def _push_start(
    match: hltv.MatchDetail, lineups: list[hltv.LineupTeam], recipients: dict[int, set[int]]
) -> None:
    """开赛提醒卡:只发给「有相关个人订阅」的群,并 @ 订阅者。火喇叭群本身不收开赛卡。"""
    start_recipients = {g: q for g, q in recipients.items() if q}
    if not start_recipients:
        store.mark_pushed(match.match_id, "start")  # 无人订阅 → 标记,避免每轮重复评估
        return
    store.prepare_deliveries(
        match.match_id, "start", list(start_recipients.keys()), mentions=start_recipients
    )
    if not store.get_delivery_payload(match.match_id, "start"):
        when = f"{_now()} 北京时间"
        try:
            png = await card.render_match_start_card(match, lineups, when, "比赛开始")
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 开赛卡渲染失败: {e}")
            return
        store.set_delivery_payload(match.match_id, "start", png)
        logger.info(
            f"[cs2] 开赛提醒已入队:{match.team1} vs {match.team2} → 群 {sorted(start_recipients)}"
        )
    store.mark_pushed(match.match_id, "start")


# ————————————————————————— 赛事收官卡 (Event Finale) —————————————————————————
_FINALE_INFLIGHT: set[str] = set()


def _find_major_final_event(
    base_key: str,
    *,
    exclude_eid: str = "",
    event_details: dict[str, hltv.EventDetail] | None = None,
) -> tuple[str, str, str, int] | None:
    """按 Major 统一归并键在当前赛事表/白名单中查找对应的终局（主赛事）条目。"""
    if not base_key:
        return None
    candidates: list[tuple[tuple[int, int, int], str, str, str, int]] = []
    seen: set[str] = set()

    def _consider(eid: str, slug: str, name: str, end_unix: int) -> None:
        if not eid or eid == exclude_eid or eid in seen:
            return
        info = hltv.parse_major_stage_info(name, slug)
        if not info or info["base_key"] != base_key or info["is_preliminary"]:
            return
        seen.add(eid)
        score = (1, int(info["stage_order"]), int(end_unix or 0))
        candidates.append((score, eid, slug, info["base_name"] or name, int(end_unix or 0)))

    if event_details:
        for det in event_details.values():
            _consider(det.id, det.slug, det.name, det.end_unix)
    for weid, winfo in store.whitelist_view().items():
        det = event_details.get(weid) if event_details else None
        _consider(
            weid,
            str(winfo.get("slug") or ""),
            str(winfo.get("name") or ""),
            det.end_unix if det else 0,
        )
    if not candidates:
        return None
    _, feid, fslug, fname, fend = max(candidates, key=lambda x: x[0])
    return feid, fslug, fname, fend


def _note_watched_event_for_finale(
    event_id: str,
    *,
    slug: str = "",
    name: str = "",
    end_unix: int = 0,
    next_check_at: float | None = None,
    event_details: dict[str, hltv.EventDetail] | None = None,
    now_ts: float | None = None,
) -> None:
    """登记待收官赛事；若属于 Major 前置赛段（Stage 1/2/3 等），则归并至总赛事。"""
    eid = str(event_id or "").strip()
    if not eid:
        return
    wl_info = store.whitelist_view().get(eid) or {}
    eff_slug = str(slug or wl_info.get("slug") or "").strip()
    eff_name = str(name or wl_info.get("name") or "").strip()
    major_info = hltv.parse_major_stage_info(eff_name, eff_slug)
    if major_info and major_info["is_preliminary"]:
        ts = time.time() if now_ts is None else float(now_ts)
        target = _find_major_final_event(
            major_info["base_key"],
            exclude_eid=eid,
            event_details=event_details,
        )
        if target is not None:
            feid, fslug, fname, fend = target
            fchk = (fend / 1000.0) if fend > 0 else (ts + 3600.0)
            store.note_watched_event(
                feid, slug=fslug, name=fname, end_unix=fend, next_check_at=fchk
            )
            if not getattr(cfg, "cs2_major_stage_recap_enabled", True):
                # 关闭赛段晋级表时，直接静默封存前置赛段，仅由终局主赛事发总冠军卡
                old = store.get_finale_state(eid)
                if old is not None and old.get("finalized_at") is None:
                    store.update_finale_state(
                        eid, slug=eff_slug, name=eff_name, finalized_at=ts
                    )
                return
    store.note_watched_event(
        eid,
        slug=eff_slug,
        name=eff_name,
        end_unix=end_unix,
        next_check_at=next_check_at,
    )


def resolve_event_finale_recipients(
    event_id: str,
    team_keys: set[str],
    player_ids: set[str],
    *,
    mention_team_keys: set[str] | None = None,
    mention_player_ids: set[str] | None = None,
    related_event_ids: Iterable[str] | None = None,
) -> dict[int, set[int]]:
    """计算收官卡的 {收件群 -> 要 @ 的 QQ 集}。

    - 收件群范围：顶级白名单赛事推送全部 full/concise 群；home 群及非白名单赛事仅在
      群内有人订阅了任一参赛战队/选手时推送；
    - @ 人范围：只 @ 订阅了本届「冠军战队」或「赛事 MVP」的成员（由 mention_* 指定），
      不把早早淘汰队伍的粉丝一并 @ 刷屏；
    - 夜间静音群保留在名单中（入队时按静音结束时刻自动顺延，避免错过整届收官）。
    """
    firehose = target_groups()
    if not firehose:
        return {}
    subs = store.recipients_for(firehose, team_keys, player_ids)
    m_tkeys = set(mention_team_keys or ())
    m_pids = set(mention_player_ids or ())
    mention_subs = (
        store.recipients_for(firehose, m_tkeys, m_pids)
        if (m_tkeys or m_pids)
        else {}
    )
    top = _top_tier(event_id) or any(_top_tier(rid) for rid in (related_event_ids or ()))
    out: dict[int, set[int]] = {}
    for g in firehose:
        conf = store.get_group_subscription(g)
        mode = conf.get("mode", "full") if conf else "full"
        if mode == "home":
            if g in subs:
                out[g] = mention_subs.get(g, set())
        elif top:
            out[g] = mention_subs.get(g, set())
        elif g in subs:
            out[g] = mention_subs.get(g, set())
    return out


async def _download_finale_assets(
    parsed: dict[str, Any], event_url: str
) -> tuple[bytes | None, dict[str, bytes]]:
    """补齐收官卡需要的赛事/战队 logo 与 MVP/最佳阵容头像，失败静默降级为首字母占位。"""
    logo_urls: list[str] = []
    ev_logo = (parsed.get("event") or {}).get("logo_url")
    if ev_logo and not store.has_logo(ev_logo):
        logo_urls.append(ev_logo)
    champ = parsed.get("champion")
    if champ and champ.get("logo_url") and not store.has_logo(champ["logo_url"]):
        logo_urls.append(champ["logo_url"])
    for row in parsed.get("placements") or []:
        lu = row.get("logo_url")
        if lu and not store.has_logo(lu) and lu not in logo_urls:
            logo_urls.append(lu)
    if logo_urls:
        try:
            await fetcher.get_logos(event_url, logo_urls, priority="scan")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[cs2] 收官卡 logo 下载异常(忽略降级): {e}")

    mvp_bytes: bytes | None = None
    mvp = parsed.get("mvp")
    if mvp and mvp.get("avatar_url"):
        try:
            mvp_bytes = await fetcher.fetch_impersonated_bytes(
                mvp["avatar_url"], priority="scan"
            )
        except Exception:  # noqa: BLE001
            mvp_bytes = None

    tote_avatars: dict[str, bytes] = {}
    for p in (parsed.get("team_of_the_event") or [])[:5]:
        av_url = p.get("avatar_url")
        if not av_url:
            continue
        key = str(p.get("player_id") or p.get("nick") or "")
        if not key or key in tote_avatars:
            continue
        try:
            img = await fetcher.fetch_impersonated_bytes(av_url, priority="scan")
            if img:
                tote_avatars[key] = img
        except Exception:  # noqa: BLE001
            continue
    return mvp_bytes, tote_avatars


async def _download_stage_recap_assets(
    recap: dict[str, Any], event_url: str
) -> None:
    """补齐 Major 赛段晋级赛况表需要的赛事/战队 logo，失败静默降级为首字母占位。"""
    logo_urls: list[str] = []
    ev_logo = (recap.get("event") or {}).get("logo_url")
    if ev_logo and not store.has_logo(ev_logo):
        logo_urls.append(ev_logo)
    for tm in (recap.get("advanced_teams") or []) + (recap.get("eliminated_teams") or []):
        lu = tm.get("logo_url")
        if lu and not store.has_logo(lu) and lu not in logo_urls:
            logo_urls.append(lu)
    if logo_urls:
        try:
            await fetcher.get_logos(event_url, logo_urls, priority="scan")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[cs2] Major 赛段表 logo 下载异常(忽略降级): {e}")


def _build_stage_recap_caption(recap: dict[str, Any]) -> str:
    ev = recap.get("event") or {}
    ev_name = str(ev.get("name") or recap.get("event_id") or "CS2 Major")
    ev_url = str(ev.get("url") or recap.get("event_url") or "")
    stage_label = str(recap.get("stage_label") or "Stage")
    adv_parts = [
        f"{b['record']} " + "、".join(t["team_name"] for t in b.get("teams") or [])
        for b in (recap.get("advanced_buckets") or [])
        if b.get("teams")
    ]
    elim_parts = [
        f"{b['record']} " + "、".join(t["team_name"] for t in b.get("teams") or [])
        for b in (recap.get("eliminated_buckets") or [])
        if b.get("teams")
    ]
    lines = [f"📊 {ev_name} · {stage_label} 晋级赛况表"]
    if adv_parts:
        lines.append(f"✅ 晋级：{' | '.join(adv_parts)}")
    if elim_parts:
        lines.append(f"❌ 出局：{' | '.join(elim_parts)}")
    if ev_url:
        lines.append(ev_url)
    return "\n".join(lines)


async def _dispatch_major_stage_recap(
    eid: str,
    recap: dict[str, Any],
    *,
    ts: float,
    related_event_ids: Iterable[str] | None = None,
) -> bool:
    """渲染并入队 Major 赛段晋级赛况表；渲染失败返回 False 以便重试，其余情况返回 True。"""
    stage_key = str(recap.get("stage_key") or "").strip()
    if not stage_key:
        return True
    team_keys = {
        str(t.get("team_key") or "")
        for t in (recap.get("teams") or [])
        if t.get("team_key")
    }
    player_ids = set(recap.get("player_ids") or [])
    adv_tkeys = {
        str(t.get("team_key") or "")
        for t in (recap.get("advanced_teams") or [])
        if t.get("team_key")
    }
    recipients = resolve_event_finale_recipients(
        eid,
        team_keys,
        player_ids,
        mention_team_keys=adv_tkeys,
        related_event_ids=related_event_ids,
    )
    unpushed = store.filter_unpushed_stage_recap_groups(eid, stage_key, recipients.keys())
    if not recipients or not unpushed:
        return True

    ev_url = str((recap.get("event") or {}).get("url") or recap.get("event_url") or "")
    await _download_stage_recap_assets(recap, ev_url)
    when = f"{_now()} 北京时间"
    try:
        png = await card.render_major_stage_recap_card(
            recap, when, vrs=vrs_ranks_for_card()
        )
    except Exception as e:  # noqa: BLE001
        logger.exception(
            f"[cs2] Major 赛段晋级表渲染失败 {(recap.get('event') or {}).get('name') or eid} "
            f"{recap.get('stage_label')}: {e}"
        )
        return False

    caption = _build_stage_recap_caption(recap)
    unpushed = store.filter_unpushed_stage_recap_groups(eid, stage_key, recipients.keys())
    if unpushed:
        batch_id = f"event:{eid}"
        map_key = f"stage:{stage_key}"
        mentions_map = {g: recipients[g] for g in unpushed if recipients.get(g)}
        store.prepare_deliveries(batch_id, map_key, unpushed, mentions=mentions_map)
        store.set_delivery_payload(batch_id, map_key, png, caption=caption)
        for g in unpushed:
            mute_end = store.group_mute_end_ts(g, now_ts=ts)
            if mute_end is not None:
                store.defer_delivery(
                    batch_id,
                    map_key,
                    g,
                    mute_end,
                    "群处于夜间免打扰时段，结束后投递",
                )
        store.record_major_stage_recap_pushed(eid, stage_key, unpushed)
        logger.info(
            f"[cs2] Major 赛段晋级表已进入投递队列: "
            f"{(recap.get('event') or {}).get('name') or eid} {recap.get('stage_label')} "
            f"→ 群 {sorted(unpushed)}"
        )
    return True


async def process_event_finale(row: dict[str, Any], now: float | None = None) -> bool:
    """检查单场待观测赛事是否已在 HLTV 结束：

    - CS Major Stage 1/2/3 瑞士轮赛段结束时推送「赛段晋级赛况表」（绝不发总冠军卡）；
    - Stage 3 & Playoffs 合页赛事在 Stage 3 结束时先推送 Stage 3 晋级表，保留监控直至
      Playoffs 结束再推送整届 Major 冠军收官卡；
    - 常规独立赛事与 Major 终局按 2x30m 宽限或降级生成收官卡并入队。
    """
    ts = time.time() if now is None else float(now)
    eid = str(row.get("event_id") or "").strip()
    if not eid or eid in _FINALE_INFLIGHT:
        return True
    _FINALE_INFLIGHT.add(eid)
    try:
        wl_info = store.whitelist_view().get(eid) or {}
        slug = str(row.get("slug") or wl_info.get("slug") or "").strip()
        url = f"{hltv.BASE}/events/{eid}/{slug or 'x'}"
        retry_count = int(row.get("retry_count") or 0)
        end_unix = int(row.get("end_unix") or 0)

        event_html = await fetcher.get_html(
            url,
            wait_selector=".event-hub-title, .placements, .event-header-component",
            max_age=0 if retry_count > 0 else cfg.cs2_cache_event_page_ttl,
            priority="scan",
        )
        if not event_html:
            store.update_finale_state(eid, next_check_at=ts + 15 * 60)
            return False

        parsed = event_finale.parse_event_finale(
            event_html, event_id=eid, event_url=url
        )
        ev_name = (parsed.get("event") or {}).get("name") or str(row.get("name") or "")
        ev_url = (parsed.get("event") or {}).get("url") or url
        stage_group = parsed.get("stage_group") or {}
        stage_recap_enabled = bool(getattr(cfg, "cs2_major_stage_recap_enabled", True))
        stage_recap = (
            event_finale.parse_major_stage_recap(event_html, event_id=eid, event_url=ev_url)
            if stage_recap_enabled
            else None
        )
        sibling_ids_early = [
            str(st.get("event_id") or "").strip()
            for st in (stage_group.get("sibling_stages") or [])
            if st.get("event_id")
        ]

        # 非终局前置赛段（如 Major Stage 1/2/3、Play-In、预选赛）绝不作为独立赛事发放冠军卡；
        # 若属于 Major 瑞士轮赛段且开启赛段晋级表，则在赛段完结后推送晋级赛况表，并将主赛事归并入库。
        if parsed.get("is_preliminary_stage"):
            final_eid = str(stage_group.get("final_event_id") or "").strip()
            if final_eid and final_eid != eid:
                final_end = int(stage_group.get("final_end_unix") or 0)
                final_chk = (final_end / 1000.0) if final_end > 0 else (ts + 3600.0)
                store.note_watched_event(
                    final_eid,
                    slug=str(stage_group.get("final_event_slug") or ""),
                    name=str(stage_group.get("base_name") or ""),
                    end_unix=final_end,
                    next_check_at=final_chk,
                )

            if stage_recap is not None:
                if stage_recap.get("stage_completed"):
                    ok = await _dispatch_major_stage_recap(
                        eid,
                        stage_recap,
                        ts=ts,
                        related_event_ids=sibling_ids_early,
                    )
                    if not ok:
                        store.update_finale_state(eid, slug=slug, name=ev_name, next_check_at=ts + 10 * 60)
                        return False
                    store.update_finale_state(eid, slug=slug, name=ev_name, finalized_at=ts)
                    return True

                if parsed.get("ended"):
                    max_retries = int(getattr(cfg, "cs2_event_finale_grace_retries", 2))
                    if retry_count < max_retries:
                        first_ended = row.get("first_ended_at") or ts
                        store.update_finale_state(
                            eid,
                            slug=slug,
                            name=ev_name,
                            first_ended_at=first_ended,
                            retry_count=retry_count + 1,
                            next_check_at=ts + 15 * 60,
                        )
                        logger.info(
                            f"[cs2] Major 赛段 {ev_name or eid} 已结束但晋级名单尚有 "
                            f"{stage_recap.get('pending_slots', 0)} 个待定槽位，15 分钟后重试"
                        )
                        return True
                    store.update_finale_state(eid, slug=slug, name=ev_name, finalized_at=ts)
                    logger.info(
                        f"[cs2] Major 前置赛段 {ev_name or eid} 未能凑齐完整 16 队晋级名单，封存跳过"
                    )
                    return True

                if end_unix and ts * 1000 > end_unix + 7 * 86_400_000:
                    store.update_finale_state(eid, slug=slug, name=ev_name, finalized_at=ts)
                else:
                    if stage_recap.get("round5_active"):
                        delay = 20 * 60
                    elif not end_unix or ts * 1000 >= end_unix:
                        delay = 30 * 60
                    else:
                        delay = 4 * 3600
                    store.update_finale_state(eid, slug=slug, name=ev_name, next_check_at=ts + delay)
                return True

            store.update_finale_state(eid, slug=slug, name=ev_name, finalized_at=ts)
            logger.info(
                f"[cs2] 跳过非终局赛段收官卡: {ev_name or eid} "
                f"(reason={parsed.get('skip_reason') or 'preliminary'})"
                + (f"，已归并至主赛事 {final_eid}" if final_eid and final_eid != eid else "")
            )
            return True

        # Stage 3 & Playoffs 合页主赛事（如 PGL Major Singapore 2026）：
        # Stage 3 瑞士轮打完即推送 Stage 3 晋级赛况表，但不封存主赛事，继续等待 Playoffs 结束发冠军卡
        if stage_recap is not None and stage_recap.get("stage_completed"):
            ok = await _dispatch_major_stage_recap(
                eid,
                stage_recap,
                ts=ts,
                related_event_ids=sibling_ids_early,
            )
            if not ok and not parsed.get("ended"):
                store.update_finale_state(eid, slug=slug, name=ev_name, next_check_at=ts + 10 * 60)
                return False

        if not parsed.get("ended"):
            if end_unix and ts * 1000 > end_unix + 7 * 86_400_000:
                store.update_finale_state(eid, name=ev_name, finalized_at=ts)
            else:
                if stage_recap is not None and stage_recap.get("round5_active"):
                    delay = 20 * 60
                elif not end_unix or ts * 1000 >= end_unix:
                    delay = 30 * 60
                else:
                    delay = 4 * 3600
                store.update_finale_state(eid, name=ev_name, next_check_at=ts + delay)
            return True

        if not getattr(cfg, "cs2_event_finale_enabled", True):
            store.update_finale_state(eid, slug=slug, name=ev_name, finalized_at=ts)
            return True

        if event_finale.needs_stats_fetch(parsed):
            stats_url = f"{hltv.BASE}/stats?event={eid}"
            stats_html = await fetcher.get_html(
                stats_url,
                wait_selector=".stats-section, .top-players, .player-ratings-table",
                max_age=0 if retry_count > 0 else 600,
                priority="scan",
            )
            if stats_html:
                parsed = event_finale.parse_event_finale(
                    event_html, stats_html=stats_html, event_id=eid, event_url=ev_url
                )
                stage_group = parsed.get("stage_group") or stage_group

        # Major 终局收官时，从本地缓存合并前序赛段（Stage 1/2/3）的参赛战队与选手，
        # 确保仅订阅了早期赛段淘汰队的 home 模式群也能收到整届 Major 收官卡
        sibling_ids: list[str] = []
        if stage_group.get("is_major") and stage_group.get("sibling_stages"):
            cached_stage_htmls: list[str] = []
            for st_info in stage_group["sibling_stages"]:
                st_id = str(st_info.get("event_id") or "").strip()
                if not st_id:
                    continue
                sibling_ids.append(st_id)
                st_url = str(st_info.get("url") or "")
                st_html = (
                    (store.cache_get(st_url, 86400 * 30) if st_url else None)
                    or store.cache_get(f"{hltv.BASE}/events/{st_id}/x", 86400 * 30)
                )
                if st_html:
                    cached_stage_htmls.append(st_html)
            if cached_stage_htmls:
                event_finale.merge_stage_participants(parsed, cached_stage_htmls)

        team_keys = {
            t["team_key"] for t in (parsed.get("teams") or []) if t.get("team_key")
        }
        player_ids = set(parsed.get("player_ids") or [])
        champ_tkey = names.team_key(
            (parsed.get("champion") or {}).get("team_name") or ""
        )
        mention_tkeys = {champ_tkey} if champ_tkey else set()
        mvp_pid = str((parsed.get("mvp") or {}).get("player_id") or "").strip()
        mention_pids = {mvp_pid} if mvp_pid else set()
        recipients = resolve_event_finale_recipients(
            eid,
            team_keys,
            player_ids,
            mention_team_keys=mention_tkeys,
            mention_player_ids=mention_pids,
            related_event_ids=sibling_ids,
        )
        unpushed = store.filter_unpushed_finale_groups(eid, recipients.keys())
        if not recipients or not unpushed:
            store.update_finale_state(eid, name=ev_name, finalized_at=ts)
            return True

        missing = list(parsed.get("missing_sections") or [])
        max_retries = int(getattr(cfg, "cs2_event_finale_grace_retries", 2))
        grace_sec = int(getattr(cfg, "cs2_event_finale_grace_interval_min", 30)) * 60
        if missing and retry_count < max_retries:
            first_ended = row.get("first_ended_at") or ts
            new_retry = retry_count + 1
            store.update_finale_state(
                eid,
                slug=slug,
                name=ev_name,
                first_ended_at=first_ended,
                retry_count=new_retry,
                next_check_at=ts + grace_sec,
            )
            logger.info(
                f"[cs2] 赛事 {ev_name or eid} 已结束但暂缺 {missing}，"
                f"进入第 {new_retry}/{max_retries} 次宽限等待 ({grace_sec // 60} 分钟后重抓)"
            )
            return True

        mvp_bytes, tote_avatars = await _download_finale_assets(parsed, ev_url)
        when = f"{_now()} 北京时间"
        try:
            png = await card.render_event_finale_card(
                parsed,
                when,
                mvp_avatar_bytes=mvp_bytes,
                tote_avatars=tote_avatars,
            )
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 收官卡渲染失败 {ev_name or eid}: {e}")
            store.update_finale_state(eid, next_check_at=ts + 10 * 60)
            return False

        champ_name = ((parsed.get("champion") or {}).get("team_name") or "").strip()
        champ_part = f" | 冠军：{champ_name}" if champ_name else ""
        caption = f"🏆 {ev_name or f'Event {eid}'} 已收官{champ_part}\n{ev_url}"

        unpushed = store.filter_unpushed_finale_groups(eid, recipients.keys())
        if unpushed:
            batch_id = f"event:{eid}"
            mentions_map = {g: recipients[g] for g in unpushed if recipients.get(g)}
            store.prepare_deliveries(batch_id, "finale", unpushed, mentions=mentions_map)
            store.set_delivery_payload(batch_id, "finale", png, caption=caption)
            for g in unpushed:
                mute_end = store.group_mute_end_ts(g, now_ts=ts)
                if mute_end is not None:
                    store.defer_delivery(
                        batch_id,
                        "finale",
                        g,
                        mute_end,
                        "群处于夜间免打扰时段，结束后投递",
                    )
            store.record_event_finale_pushed(eid, unpushed)
            logger.info(
                f"[cs2] 收官卡已进入投递队列: {ev_name or eid} → 群 {sorted(unpushed)}"
                + (f" (降级缺失: {missing})" if missing else "")
            )
        store.update_finale_state(eid, slug=slug, name=ev_name, finalized_at=ts)
        return True
    finally:
        _FINALE_INFLIGHT.discard(eid)


async def check_due_event_finale(now: float) -> bool:
    """每次轮询至多检查 1 场已到期的待收官/待汇总赛段赛事，避免抢占直播轮询额度。"""
    if not (
        getattr(cfg, "cs2_event_finale_enabled", True)
        or getattr(cfg, "cs2_major_stage_recap_enabled", True)
    ):
        return False
    due = store.list_due_finale_events(now=now, limit=5)
    for row in due:
        eid = str(row.get("event_id") or "")
        if not eid or eid in _FINALE_INFLIGHT:
            continue
        if eid in set(cfg.cs2_force_exclude_events):
            store.update_finale_state(eid, finalized_at=now)
            continue
        await process_event_finale(row, now=now)
        return True
    return False


# ————————————————————————— 本地名录刷新 —————————————————————————
async def refresh_roster(
    *, force: bool = False, priority: FetchPriority = "warm"
) -> tuple[int, int] | None:
    """刷新本地名录:抓一次世界排行榜(~226 队 + 全部现役阵容),整体写入。

    订阅命令只查本地名录、绝不实时打 HLTV;名录靠这里低频全量刷新
    (cs2_roster_refresh_hours,默认 72h,每次仅 1 个请求)+ 追踪比赛顺路收集保鲜。
    force=False 时窗口内直接跳过;页面缓存也算(重启不重复抓)。
    """
    now = time.time()
    max_age_s = cfg.cs2_roster_refresh_hours * 3600
    if not force:
        ts = store.get_meta("roster_refreshed_at")
        if ts and now - float(ts) < max_age_s:
            return None
    html = await fetcher.get_html(
        hltv.URL_RANKING,
        wait_selector=".ranked-team",
        max_age=0 if force else max_age_s,
        priority=priority,
    )
    if not html:
        await _fail("ranking", "排行榜抓取失败")
        return None
    _ok("ranking")
    teams = hltv.parse_ranking(html)
    if not teams:
        await _fail("ranking:parse", "排行榜解析为空")
        return None
    _ok("ranking:parse")
    n_teams, n_players = store.upsert_ranking(teams)
    store.set_meta("roster_refreshed_at", str(now))
    logger.info(f"[cs2] 名录刷新完成:{n_teams} 支战队 / {n_players} 名选手")
    return n_teams, n_players


_vrs_inflight = False


async def refresh_vrs_ranking(
    *, force: bool = False, priority: FetchPriority = "warm"
) -> int | None:
    """刷新 Valve 世界排名(VRS)总榜:一次请求拿全榜(~389 队),整体写入本地表。

    HLTV 的 VRS 页是**每天一版**的快照,所以这里的节奏是「一天一次」而不是跟着比赛轮询。
    三道闸门(max_age / min_gap / 失败冷却)都在这里,任何调用方——每日任务、启动补刷、
    命令路径的后台补刷——都过同一道门,所以再多入口也不会把请求打密。返回写入队数。
    """
    global _vrs_inflight
    if not cfg.cs2_vrs_enabled:
        return None
    # 首次刷新时 vrs_refreshed_at 还没写,几条入口(启动补刷、命令后台补刷)的闸门会同时
    # 放行 → 同一页抓两遍。进程内加个在途标记,重入直接退出(事件循环单线程,标记置位
    # 之后才有 await,不会有竞态)。
    if _vrs_inflight:
        return None
    now = time.time()
    if not force:
        ts = store.get_meta("vrs_refreshed_at")
        if ts and now - float(ts) < cfg.cs2_vrs_max_age_hours * 3600:
            return None
        last = store.get_meta("vrs_attempt_at")
        # 从没成功过(首次装/刚清库)时放开 min_gap,否则要等满一个间隔才有名次可显示;
        # 失败冷却仍在下面拦着,所以最坏也就是每小时试一次。
        if ts and last and now - float(last) < cfg.cs2_vrs_min_gap_hours * 3600:
            return None
        failed = store.get_meta("vrs_failed_at")
        if failed and now - float(failed) < cfg.cs2_vrs_fail_cooldown_min * 60:
            return None
    # 先记「尝试过」再抓:抓取挂住/进程被杀也算用掉一次配额,不会重启后连着重试。
    store.set_meta("vrs_attempt_at", str(now))
    _vrs_inflight = True
    try:
        # 页面缓存一律绕开(max_age=0):节流靠上面三道闸门,不靠缓存;走到这里就是真该拉新
        # 的了,命中一份 20 小时前的旧副本反而会把 refreshed_at 刷成现在,把陈旧名次再续 20 小时。
        html = await fetcher.get_html(
            hltv.URL_VRS_RANKING,
            wait_selector=".ranked-team",
            max_age=0,
            priority=priority,
        )
        if not html:
            store.set_meta("vrs_failed_at", str(time.time()))
            await _fail("vrs", "Valve 排名抓取失败")
            return None
        _ok("vrs")
        teams, snapshot = hltv.parse_vrs_ranking(html)
        if not teams:
            store.set_meta("vrs_failed_at", str(time.time()))
            await _fail("vrs:parse", "Valve 排名解析为空")
            return None
        _ok("vrs:parse")
        n = store.upsert_vrs_ranking(teams)
        store.set_meta("vrs_refreshed_at", str(time.time()))
        store.set_meta("vrs_snapshot_date", snapshot)
        logger.info(f"[cs2] Valve 排名刷新完成:{n} 支战队(快照 {snapshot or '未知'})")
        return n
    finally:
        _vrs_inflight = False


def note_match_vrs(match: hltv.MatchDetail) -> None:
    """从比赛页 VRS 面板顺路把两队的最新名次收进本地表(零额外请求)。

    这就是「名次随每场比赛更新」的来路:追踪中的比赛本来就在反复重抓比赛页,面板上写着
    这两支队此刻的 VRS 名次,赛果一出 HLTV 自己就改了,我们跟着写下来即可,不必去刷总榜。
    取哪一格与 render._vrs_panel 的口径一致:
    - HLTV 已结算(settled)→ 中列就是**赛后**名次;
    - 系列赛已分胜负但还没结算 → 按本场胜负从预测里取对应的一档(比留着赛前值准);
    - 还在打 → 左列的当前名次。
    只有赛前/当前那一格的 points 是绝对值(`1238pt`),其余是增减量(`+32pt`),不能当积分写。
    """
    if not (cfg.cs2_vrs_enabled and match.vrs):
        return
    pair = match.vrs.pair(match.team1, match.team2)
    if not pair:
        return
    winner = None
    if match.series_over and match.series1 != match.series2:
        winner = "team1" if match.series1 > match.series2 else "team2"
    rows = []
    for side, name, row in zip(("team1", "team2"), (match.team1, match.team2), pair, strict=True):
        if match.vrs.settled:
            cell, absolute = row.win, False
        elif winner:
            cell, absolute = (row.win if side == winner else row.lose), False
        else:
            cell, absolute = row.current, True
        cell = cell or row.current  # 该档缺失(HLTV 偶发少列)→ 退回当前值,总比不写强
        if not (name and cell and cell.rank):
            continue
        pts = re.match(r"(\d[\d,]*)", cell.points or "") if absolute else None
        rows.append((name, cell.rank, int(pts.group(1).replace(",", "")) if pts else None))
    if rows:
        try:
            store.note_vrs_from_match(rows)
        except Exception as e:  # noqa: BLE001 —— 顺路收集失败不该影响战报推送
            logger.warning(f"[cs2] VRS 顺路收集失败: {e}")


def vrs_ranks_for_card() -> dict[str, int]:
    """给卡片用的 {队名: VRS 名次};顺带在本地表过期时**后台**补刷一次(绝不阻塞命令)。"""
    if not cfg.cs2_vrs_enabled:
        return {}
    try:
        ranks = store.vrs_ranks()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 读取 VRS 名次失败: {e}")
        return {}
    # 同名任务会被 _spawn_background 去重,和启动补刷不会撞在一起;内部自判闸门,不到期即 no-op
    _spawn_background(refresh_vrs_ranking(), name="vrs-refresh")
    return ranks


# ————————————————————————— 定时任务 —————————————————————————
async def _job_featured() -> None:
    if not target_groups():
        return
    await refresh_whitelist()
    # 预热赛事方形 logo + 今日队标:命令路径就几乎不用现场抓,首查即有图。
    # 后台跑(会被 120s 节流拖长),不占任何用户命令等待。
    _spawn_background(_prewarm_logos(), name="prewarm-daily")
    # 名录过期检查(内部按 cs2_roster_refresh_hours 自行判断,不到期为 no-op)
    _spawn_background(refresh_roster(), name="roster-daily")


async def _job_vrs() -> None:
    if target_groups():
        await refresh_vrs_ranking()


async def _render_morning_report_card_data() -> bytes | None:
    """拉取数据并渲染晨报卡片，返回 PNG 字节或 None。"""
    now_dt = datetime.now(CN)

    # 确保顶级赛事白名单已载入内存
    if not store.whitelist_event_ids():
        await refresh_whitelist()

    results_html = await fetcher.get_html(
        hltv.URL_RESULTS,
        wait_selector=".result-con",
        max_age=300,
        priority="warm",
    )
    matches_html = await fetcher.get_html(
        hltv.URL_MATCHES,
        wait_selector=".match",
        max_age=300,
        priority="warm",
    )
    if not results_html or not matches_html:
        logger.warning("[cs2] 晨报数据拉取失败 (results/matches 为空)")
        return None

    all_results = hltv.parse_results(results_html)
    all_upcoming = hltv.parse_upcoming_matches(matches_html)

    now_ts = now_dt.timestamp() * 1000
    # 昨夜今晨战报：过去 24 小时已完赛的顶级赛事（覆盖昨日此时至今日此时全部战报）
    cutoff_ts = now_ts - 24 * 3600 * 1000
    yesterday_finished = [
        m for m in all_results
        if m.start_unix >= cutoff_ts and m.start_unix <= now_ts and _is_top_tier_match(m)
    ]
    yesterday_finished.sort(key=lambda m: m.start_unix)
    if len(yesterday_finished) > 8:
        # 若完赛较多，优先保留昨夜与今晨最新完赛的焦点赛事，避免被昨日白天早场挤占
        yesterday_finished = yesterday_finished[-8:]

    # 今日焦点赛程：覆盖今日未开赛以及次日凌晨与上午（至次日中午 12:00），确保完整包含今晚跨午夜与第二天凌晨的焦点对决
    next_day = now_dt.date() + timedelta(days=1)
    end_of_focus_ts = datetime.combine(next_day, dt_time(12, 0, 0), tzinfo=CN).timestamp() * 1000

    # 包含当前正在进行的赛事（live）与排期待打赛事
    live_matches = hltv.parse_live_matches(matches_html)
    live_converted: list[hltv.ScheduledMatch] = []
    for lm in live_matches:
        if _is_top_tier_match(lm):
            live_converted.append(
                hltv.ScheduledMatch(
                    lm.match_id,
                    lm.event_id,
                    lm.event_name,
                    lm.event_logo,
                    lm.team1,
                    lm.team2,
                    0,
                    "",
                    lm.team1_logo,
                    lm.team2_logo,
                    status="live",
                    url=lm.url,
                )
            )

    upcoming_top = [
        m for m in all_upcoming
        if m.start_unix <= end_of_focus_ts and _is_top_tier_match(m)
    ]
    upcoming_top.sort(key=lambda m: m.start_unix)

    today_matches = live_converted + upcoming_top
    if len(today_matches) > 8:
        today_matches = today_matches[:8]

    # 预加载所有涉及的队伍与赛事 logo，确保图片卡片渲染正常
    need, seen = [], set()
    for m in yesterday_finished + today_matches:
        for u in (m.event_logo, m.team1_logo, m.team2_logo):
            if u and u not in seen and not store.has_logo(u):
                need.append(u)
                seen.add(u)
    if need:
        try:
            await fetcher.get_logos(hltv.URL_MATCHES, need, priority="warm")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[cs2] 晨报队标抓取异常: {e}")

    date_display = f"{now_dt.year}年{now_dt.month}月{now_dt.day}日 {_WEEKDAYS_CN[now_dt.weekday()]}"
    when_text = f"{now_dt.hour:02d}:{now_dt.minute:02d} 北京时间"

    try:
        return await card.render_morning_report_card(
            date_display,
            yesterday_finished,
            today_matches,
            when_text,
        )
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 晨报渲染失败: {e}")
        return None


async def _job_morning_report(force: bool = False) -> None:
    """每日早晨晨报任务。"""
    if not cfg.cs2_morning_report_enabled and not force:
        return
    report_groups = store.get_morning_report_groups()
    active_groups = [g for g in report_groups if g in target_groups()]
    if not active_groups and not force:
        return

    now_dt = datetime.now(CN)
    today_str = f"{now_dt.year}-{now_dt.month:02d}-{now_dt.day:02d}"
    if not force and store.has_morning_report_pushed(today_str):
        return

    png = await _render_morning_report_card_data()
    if not png:
        return

    match_id = f"morning_{today_str}"
    map_key = "daily"
    store.prepare_deliveries(match_id, map_key, active_groups)
    store.set_delivery_payload(match_id, map_key, png)
    store.record_morning_report_pushed(today_str, len(active_groups))
    logger.info(f"[cs2] 每日晨报已推入投递队列: {today_str} → {len(active_groups)} 个群")


def _matches_scan_interval_seconds() -> float:
    """Return the dynamic /matches scan cadence.

    Live tracking keeps the tighter configured cadence (at least five minutes)
    because a newly started map can otherwise be missed for too long.  In idle
    periods the slower interval protects the shared HLTV navigation budget and
    lets the daily warm-up tasks breathe.
    """
    active = max(5 * 60.0, cfg.cs2_matches_scan_interval * 60.0)
    idle = max(active, cfg.cs2_matches_idle_scan_interval * 60.0)
    return active if _followed else idle


def _failure_retry_seconds(normal_interval: float) -> float:
    """Retry quickly for ordinary failures, but not before CF backoff expires."""
    normal = max(60.0, normal_interval)
    return min(normal, max(60.0, fetcher.backoff_remaining_seconds() + 5.0))


async def _poll_once() -> float:
    """公平执行一个到期操作，不把多个上游请求捆在同一轮里。

    抓取层本身会串行和节流；这里每次只提交一个 scan/backstop/follow，避免定时周期
    小于单轮耗时而不断跳过任务。直播比赛按最久未轮询优先，超过容量时也不会饿死
    排在字典后面的比赛。
    """
    global _last_backstop, _next_backstop_at, _next_scan_at
    fetcher.maybe_log_metrics()
    if not target_groups():
        return 30.0

    now = time.time()
    # 有 live 时拉长 /matches 扫描:新开赛发现可慢一点,把导航额度留给逐图轮询
    scan_every = _matches_scan_interval_seconds()
    if _next_backstop_at <= 0:
        # 启动后尽快做一次宽窗口补报
        _next_backstop_at = now + (15 if _startup_backstop_pending else 60)
    if now >= _next_scan_at:
        succeeded = await scan_live()
        _next_scan_at = time.time() + (
            scan_every if succeeded else _failure_retry_seconds(scan_every)
        )
        if succeeded:
            _stat["last_scan"] = time.time()
        _stat["last_poll"] = _now()
        return 0.0

    # 优先跟进活跃直播/新开赛:若有到期的直播场次,必须优先执行,绝不让兜底补报截胡
    if _followed:
        due_matches = [
            (_follow_due_at(candidate.match_id, now), candidate)
            for candidate in _followed.values()
        ]
        due_at, lm = min(due_matches, key=lambda item: item[0])
        if due_at <= now:
            _follow_last[lm.match_id] = now
            await follow_match(lm, now)
            if lm.match_id in _followed:
                _follow_last[lm.match_id] = time.time()
            else:
                _follow_last.pop(lm.match_id, None)
            _stat["last_poll"] = _now()
            return 0.0

    # 补报独立于 /matches 扫描，降低 /results 请求频率。
    # 优先级置于直播到期之后:优先服务当前开赛与小图战报,在直播空档期执行补报。
    backstop_every = max(cfg.cs2_cache_results_ttl, 10 * 60)
    if now >= _next_backstop_at:
        succeeded = False
        try:
            succeeded = await scan_backstop(now)
            if succeeded:
                _last_backstop = time.time()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[cs2] 补报扫描失败: {e}")
        _next_backstop_at = time.time() + (
            backstop_every if succeeded else _failure_retry_seconds(backstop_every)
        )
        _stat["last_poll"] = _now()
        return 0.0

    # 赛事收官 / Major 赛段晋级表检测置于直播与补报之后：不挤占实时赛果，空闲周期检查 1 场到期赛事
    if (
        getattr(cfg, "cs2_event_finale_enabled", True)
        or getattr(cfg, "cs2_major_stage_recap_enabled", True)
    ) and await check_due_event_finale(now):
        _stat["last_poll"] = _now()
        return 0.0

    due = [_next_scan_at, _next_backstop_at]
    for mid in _followed:
        due.append(_follow_due_at(mid, now))
    return max(1.0, min(30.0, min(due) - time.time()))


async def _poll_loop() -> None:
    """单一长期轮询器；取消时立即退出，其他异常退避后继续。"""
    while True:
        try:
            delay = await _poll_once()
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 轮询循环异常，30 秒后重试: {e}")
            await asyncio.sleep(30)


async def _outbox_loop() -> None:
    """持续消费持久化投递队列；不依赖比赛是否仍在直播追踪中。"""
    try:
        while True:
            try:
                result = await delivery_worker.run_once(limit=50)
                if result.dead:
                    await _alert(f"⚠️ cs2_results 新增 {result.dead} 条投递死信，请检查 /cs2 状态")
                delay = 0.2 if result.claimed else cfg.cs2_delivery_poll_seconds
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.exception(f"[cs2] outbox consumer 异常，10 秒后重试: {e}")
                await asyncio.sleep(10)
    finally:
        try:
            delivery_worker.release_claims()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[cs2] 释放 outbox lease 失败: {e}")


async def _job_warm_event() -> None:
    """给"正在进行"赛事的总览页(/cs2 赛程 的数据源)定期保鲜。

    /matches、/results 有 _job_poll 每几分钟保鲜,但赛事总览页(bracket 那一页)只在有人发
    /cs2 赛程 时才现抓,两次查询之间会陈旧最久 cs2_stale_event_page(1 小时)。瑞士轮换轮刚
    抽签的时刻,用户就会看到抽签前的旧对阵图(见记忆 cs2-results-plugin)。这里每隔几分钟把
    进行中赛事的总览页刷成 ≤ 一个保鲜周期新,/cs2 赛程 便总能从新缓存秒回。无进行中赛事时不抓。
    """
    if not target_groups():
        return
    try:
        ongoing = await _ongoing_event_ids(priority="warm")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 赛事总览页保鲜:判定进行中赛事失败: {e}")
        return
    if not ongoing:
        return
    order = sorted(ongoing)
    if len(order) > cfg.cs2_event_warm_cap:
        # 多届同时进行且超过上限:今日活跃(直播/有比赛)的优先保鲜,轮空的本轮先不刷
        try:
            active = [e for e in await _active_whitelist_events(priority="warm") if e in ongoing]
        except Exception:  # noqa: BLE001
            active = []
        order = active + [e for e in order if e not in active]
    wl = store.whitelist_view()
    for eid in order[: cfg.cs2_event_warm_cap]:
        slug = (wl.get(eid) or {}).get("slug", "")
        url = f"{hltv.BASE}/events/{eid}/{slug or 'x'}"
        try:
            # max_age = 保鲜周期:刚被 /cs2 赛程 抓过(仍新)就跳过,否则同步重抓刷新缓存。
            # 不传 stale_age → 过期即真抓(后台任务里同步阻塞无妨,不占用用户命令的等待)。
            await fetcher.get_html(
                url,
                wait_selector=".event-hub-title, .swiss-visual-container, "
                ".slotted-bracket-placeholder",
                max_age=cfg.cs2_cache_event_page_ttl,
                priority="warm",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[cs2] 赛事总览页保鲜失败 {eid}: {e}")


async def _job_cleanup() -> None:
    """每日缓存清理:过期页面、久未使用的 logo、失效的赛事 logo 映射、推送去重表。"""
    pages = store.prune_page_cache(max(cfg.cs2_cache_events_ttl, cfg.cs2_cache_matches_ttl, 86400))
    logos = store.prune_logos(cfg.cs2_logo_keep_days)
    evmap = store.prune_event_logos()
    deliveries = store.prune_delivery_batches(cfg.cs2_delivery_keep_days)
    store.forget_old_pushed()
    _no_recipient_matches.clear()  # 每日清空「无收件人」记忆,让替补/名单变动后能重新评估
    _roster_sighted.clear()  # 顺路收集去重表同样每日清零(重复 upsert 无害,只是省写)
    logger.info(
        f"[cs2] 缓存清理完成:页面 {pages} 个、logo {logos} 个、"
        f"赛事 logo 映射 {evmap} 条、投递批次 {deliveries} 个"
    )


async def startup() -> None:
    global _last_backstop, _next_backstop_at, _next_scan_at, _poll_task, fetcher
    global _startup_backstop_pending, news_service

    if fetcher.closed:
        fetcher = Fetcher(cfg)
        _next_scan_at = 0.0
        _next_backstop_at = 0.0
        _last_backstop = 0.0
        _startup_backstop_pending = True

    added_subs, removed_subs = store.sync_config_subscriptions(
        cfg.cs2_subscribed_groups,
        origin_resolver=group_origin_resolver,
    )
    if added_subs or removed_subs:
        logger.info(
            f"[cs2] 已从配置同步订阅群: 新增 {added_subs} 个, 移除 {removed_subs} 个"
        )

    async def _first() -> None:
        await asyncio.sleep(10)  # 等 NapCat 连上
        if group_origin_resolver is not None:
            store.resolve_pending_news_groups(group_origin_resolver)
        if target_groups():
            try:
                await refresh_whitelist()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[cs2] 启动刷新白名单失败: {e}")
            # 重启后也预热 logo,首查即有图(不必等到每日 4 点的刷新任务)
            _spawn_background(_prewarm_logos(), name="prewarm-startup")
            # 本地名录过期就补一次(内部自判窗口;不到期为 no-op,不额外打 HLTV)
            _spawn_background(refresh_roster(), name="roster-startup")
            # VRS 总榜同理:超龄才抓,重启再频繁也不会多打请求
            _spawn_background(refresh_vrs_ranking(), name="vrs-refresh")

    _poll_task = _spawn_background(_poll_loop(), name="poll-loop")
    _spawn_background(_outbox_loop(), name="outbox-loop")
    _spawn_background(_first(), name="startup-refresh")
    if bot_context is not None:
        news_service = NewsService(cfg, fetcher, bot_context)
        if cfg.cs2_news_enabled:
            _spawn_background(news_service.poll_loop(), name="news-poll")
    _spawn_background(
        _run_interval(
            _job_warm_event,
            seconds=cfg.cs2_event_warm_interval * 60,
            initial_delay=cfg.cs2_event_warm_interval * 60,
            name="event-warm",
        ),
        name="event-warm-loop",
    )
    _spawn_background(
        _run_daily(
            _job_featured,
            hour=cfg.cs2_featured_refresh_hour,
            minute=0,
            name="featured-refresh",
        ),
        name="featured-loop",
    )
    _spawn_background(
        _run_daily(
            _job_cleanup,
            hour=cfg.cs2_cache_cleanup_hour,
            minute=20,
            name="cache-cleanup",
        ),
        name="cleanup-loop",
    )
    if cfg.cs2_vrs_enabled:
        # VRS 总榜每天一版 → 每天定时抓一次即可(内部还有 max_age/min_gap 闸门兜底)
        _spawn_background(
            _run_daily(
                _job_vrs, hour=cfg.cs2_vrs_refresh_hour, minute=30, name="vrs-refresh"
            ),
            name="vrs-loop",
        )
    if cfg.cs2_morning_report_enabled:
        hour, minute = 8, 30
        try:
            parts = cfg.cs2_morning_report_time.split(":")
            hour, minute = int(parts[0]), int(parts[1])
        except Exception:  # noqa: BLE001
            pass
        _spawn_background(
            _run_daily(
                _job_morning_report,
                hour=hour,
                minute=minute,
                name="morning-report",
            ),
            name="morning-report-loop",
        )
    logger.info(f"[cs2] 插件已加载,目标群 {sorted(target_groups())}")


async def shutdown() -> None:
    tasks = list(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await fetcher.shutdown()


# ————————————————————————— 命令 —————————————————————————
def _can_manage_sub(event: MessageEvent) -> bool:
    """能否订阅/退订本群:群主、群管理员,或 AstrBot 管理员均可。"""
    if _is_superuser(event):
        return True
    return bool(event.is_group and event.sender.role in ("owner", "admin"))


def _roster_status_line() -> str:
    ro = store.roster_overview()
    when = (
        datetime.fromtimestamp(ro["refreshed_at"], CN).strftime("%m-%d %H:%M")
        if ro["refreshed_at"]
        else "—"
    )
    return f"本地名录:{ro['teams']} 战队 / {ro['players']} 选手,上次全量刷新 {when}"


def _vrs_status_line() -> str:
    if not cfg.cs2_vrs_enabled:
        return "Valve 排名:已关闭"
    vo = store.vrs_overview()
    when = (
        datetime.fromtimestamp(vo["refreshed_at"], CN).strftime("%m-%d %H:%M")
        if vo["refreshed_at"]
        else "—"
    )
    return (
        f"Valve 排名:{vo['teams']} 队(快照 {vo['snapshot'] or '—'},上次全量刷新 {when};"
        f"其中 {vo['from_match']} 条来自比赛页实时更新)"
    )


def _in_debug_group(event: MessageEvent) -> bool:
    return bool(event.is_group and event.group_id in set(cfg.cs2_debug_groups))


def _admin_ctx(event: MessageEvent) -> bool:
    """能用管理/调试命令(/cs2 状态、/cs2 测试)并看到「管理·调试」版帮助卡的场景:
    调试群内,或超管私聊。

    刻意排除「超管在普通群」——否则超管在普通群误发 /cs2 状态 就会把订阅信息倒进普通群,
    与「不向普通群暴露」的要求相悖。超管要调试请去调试群或私聊机器人。"""
    if _in_debug_group(event):
        return True
    return _is_superuser(event) and not event.is_group


# ————————————————————————— 个人订阅命令 —————————————————————————
def _format_user_targets_inline(targets: list[store.Target]) -> str:
    teams = [t.display for t in targets if t.kind == "team"]
    players = [t.display for t in targets if t.kind == "player"]
    segs: list[str] = []
    if teams:
        segs.append("战队[" + "、".join(teams) + "]")
    if players:
        segs.append("选手[" + "、".join(players) + "]")
    return "；".join(segs) if segs else "无"


def _target_item_matches(query: str, t: store.Target) -> bool:
    if names.target_matches(query, t.display, t.kind):
        return True
    if t.kind == "team":
        return (
            names.team_key(query) == t.target_key
            or names.team_key(names.canonical_team(query)) == t.target_key
        )
    return False


async def _handle_target_clear(event: MessageEvent, kind: str | None = None) -> None:
    """一键清空本人在当前群的全部（或指定类别）个人订阅。"""
    if not event.is_group:
        await cs2.finish("请在群里发这个命令")
    gid = event.group_id
    label = "战队" if kind == "team" else ("选手" if kind == "player" else "战队/选手")
    try:
        removed = store.clear_user_targets(gid, event.user_id, kind=kind)
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 清空个人订阅失败: {e}")
        await cs2.finish("清空订阅失败,请稍后再试")
    if not removed:
        await cs2.finish(f"你在本群当前没有订阅任何{label}")
    shown = _format_user_targets_inline(removed)
    await cs2.finish(f"已清空你在本群的 {len(removed)} 项{label}订阅({shown}) ✅ 后续战报与资讯将不再 @ 你")


async def _handle_target_unsub_any(event: MessageEvent, name: str) -> None:
    """免填「战队/选手」直接按名字或别名在本人已订阅的战队+选手中匹配并退订。"""
    if not event.is_group:
        await cs2.finish("请在群里发这个命令,订阅会绑定到「你 + 本群」")
    gid = event.group_id
    query = (name or "").strip()
    if not query:
        await cs2.finish("用法:/cs2 退订 <战队或选手名> 或 /cs2 退订 全部")
    if query.lower() in _ALL_TARGET_WORDS:
        await _handle_target_clear(event, kind=None)
    mine = store.list_targets(gid, event.user_id)
    if not mine:
        await cs2.finish("你在本群当前没有任何个人订阅(战队/选手)")
    hits = [t for t in mine if _target_item_matches(query, t)]
    if len(hits) > 1:
        exact = [t for t in hits if names.cf(t.display) == names.cf(query)]
        if exact:
            hits = exact
    if not hits:
        await cs2.finish(
            f"你没有订阅「{query}」。你当前订阅了:{_format_user_targets_inline(mine)}\n"
            "💡 可直接发 /cs2 退订 <名字> 退订对应项,或发 /cs2 退订 全部 一键清空"
        )
    removed_labels: list[str] = []
    try:
        for hit in hits:
            if store.remove_target(gid, event.user_id, hit.kind, hit.target_key):
                lbl = "战队" if hit.kind == "team" else "选手"
                removed_labels.append(f"{lbl}「{hit.display}」")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 退订失败: {e}")
        await cs2.finish("退订失败,请稍后再试")
    if not removed_labels:
        await cs2.finish(f"你没有订阅「{query}」")
    await cs2.finish("已退订" + "、".join(removed_labels))


async def _handle_target_sub(event: MessageEvent, kind: str, name: str, add: bool) -> None:
    """/cs2 订阅|退订 战队|选手 <名字>。任何群成员可自助;门槛:本群已开启 /cs2 订阅。"""
    label = "战队" if kind == "team" else "选手"
    if not event.is_group:
        await cs2.finish("请在群里发这个命令,订阅会绑定到「你 + 本群」,比赛时在群里 @ 你")
    gid = event.group_id
    if add and gid not in target_groups():
        await cs2.finish(
            "本群还没开启 CS2 推送。请群主/管理员先发 /cs2 订阅,之后群成员才能订阅具体战队/选手"
        )
    if not name:
        eg = "Vitality" if kind == "team" else "ZywOo"
        await cs2.finish(f"用法:/cs2 {'订阅' if add else '退订'} {label} <名字>,例如 /cs2 {'订阅' if add else '退订'} {label} {eg}")
    if not add and name.strip().lower() in _ALL_TARGET_WORDS:
        await _handle_target_clear(event, kind=kind)
    if add:
        await _target_add(event, gid, kind, label, name)
    else:
        await _target_remove(event, gid, kind, label, name)


async def _finish_add(result: str, label: str, disp: str) -> None:
    if result == "added":
        await cs2.finish(f"已订阅{label}「{disp}」✅ 之后每场比赛开赛和赛果都会在群里 @ 你")
    if result == "exists":
        await cs2.finish(f"你已经订阅过{label}「{disp}」啦")
    if result == "full":
        await cs2.finish(f"你的订阅数量已达上限({cfg.cs2_sub_max_targets_per_user}),先退订一些再来")
    await cs2.finish("订阅保存失败,请稍后再试")


async def _target_add(
    event: GroupMessageEvent, gid: int, kind: str, label: str, name: str
) -> None:
    # 本地名录解析:秒回、零 HLTV 请求。名录 = 世界排行榜低频全量刷新(refresh_roster)
    # + 追踪比赛顺路收集;订阅时绝不实时打 HLTV。
    if kind == "team":
        res = names.resolve_team_local(name, store.all_index_teams())
    else:
        res = names.resolve_player_local(name, store.all_index_players())

    if res.status == "error":
        await cs2.finish(
            "名录还没初始化(机器人刚部署或还没抓过排行榜),几分钟后再试;"
            "管理员也可在调试群发 /cs2 刷新名录"
        )
    if res.status == "none":
        sugg = ""
        if res.candidates:
            shown = [getattr(c, "nick", "") or getattr(c, "name", "") for c in res.candidates]
            sugg = ",是不是想找:" + " / ".join(s for s in shown if s)
        await cs2.finish(
            f"名录里没找到{label}「{name}」{sugg}\n"
            f"名录含 HLTV 世界排名全部战队与现役选手,每 {int(cfg.cs2_roster_refresh_hours)} 小时"
            f"自动刷新,机器人追踪的比赛也会随时补充;太冷门或刚转会的稍后再试"
        )
    if res.status == "ambiguous":
        if kind == "team":
            lines = "\n".join(f"· {t.name}" for t in res.candidates)
        else:
            lines = "\n".join(
                f"· {p.nick}" + (f"({p.team})" if p.team else "")
                for p in res.candidates
            )
        await cs2.finish(f"找到多个{label},请用更精确的写法(原样大小写/昵称原形)重发:\n{lines}")

    # 存储放 try 里;结果消息用 cs2.finish 放 try 外——FinishedException 是 Exception 子类,
    # 若在 try 内 finish 会被 except 吞掉误报「保存失败」。
    r = ""
    disp = ""
    try:
        if kind == "team":
            team = res.team
            disp = team.name
            r = store.add_target(
                gid, event.user_id, "team", names.team_key(team.name), team.name,
                max_per_user=cfg.cs2_sub_max_targets_per_user,
            )
        else:
            p = res.player
            disp = p.nick + (f"(现效力 {p.team})" if p.team else "")
            r = store.add_target(
                gid, event.user_id, "player", p.id, p.nick,
                max_per_user=cfg.cs2_sub_max_targets_per_user,
            )
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 保存订阅失败: {e}")
        await cs2.finish("订阅保存失败,请稍后再试")
    await _finish_add(r, label, disp)


async def _target_remove(
    event: GroupMessageEvent, gid: int, kind: str, label: str, name: str
) -> None:
    # 退订不打 HLTV:只在本人已有订阅里按名字匹配(大小写 + leet 宽松)。
    mine = [t for t in store.list_targets(gid, event.user_id) if t.kind == kind]
    hit = None
    for t in mine:
        if _target_item_matches(name, t):
            hit = t
            break
    if not hit:
        all_mine = store.list_targets(gid, event.user_id)
        cross_hit = next((t for t in all_mine if t.kind != kind and _target_item_matches(name, t)), None)
        if cross_hit:
            other_label = "战队" if cross_hit.kind == "team" else "选手"
            try:
                ok = store.remove_target(gid, event.user_id, cross_hit.kind, cross_hit.target_key)
            except Exception as e:  # noqa: BLE001
                logger.exception(f"[cs2] 退订失败: {e}")
                await cs2.finish("退订失败,请稍后再试")
            if ok:
                await cs2.finish(f"已退订{other_label}「{cross_hit.display}」")
        tail = ("。你订阅的" + label + ":" + "、".join(t.display for t in mine)) if mine else ""
        await cs2.finish(f"你没有订阅{label}「{name}」{tail}")
    try:
        ok = store.remove_target(gid, event.user_id, kind, hit.target_key)
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 退订失败: {e}")
        await cs2.finish("退订失败,请稍后再试")
    await cs2.finish(f"已退订{label}「{hit.display}」" if ok else f"你没有订阅{label}「{hit.display}」")


async def _handle_my_subs(event: MessageEvent) -> None:
    if not event.is_group:
        await cs2.finish("请在群里发这个命令")
    mine = store.list_targets(event.group_id, event.user_id)
    if not mine:
        await cs2.finish("你在本群还没有订阅任何战队/选手。用 /cs2 订阅 战队 <名字> 或 /cs2 订阅 选手 <名字>")
    teams = [t.display for t in mine if t.kind == "team"]
    players = [t.display for t in mine if t.kind == "player"]
    lines = ["你在本群的订阅:"]
    if teams:
        lines.append("战队:" + "、".join(teams))
    if players:
        lines.append("选手:" + "、".join(players))
    lines.append("💡 退订可用:/cs2 退订 <名字> 或 /cs2 退订 全部")
    await cs2.finish("\n".join(lines))


def _get_news_service() -> NewsService | None:
    global news_service
    if news_service is None and bot_context is not None:
        news_service = NewsService(cfg, fetcher, bot_context)
    return news_service


async def _handle_news(event: MessageEvent, action: str, admin: bool) -> None:
    service = _get_news_service()
    if service is None:
        await cs2.finish("资讯服务尚未初始化,请稍后再试")

    if action in ("订阅", "sub", "subscribe"):
        if event.is_group and not _can_manage_sub(event):
            await cs2.finish("只有群主或群管理员能开启本群 HLTV 资讯自动推送哦")
        added = store.news_subscribe(event.unified_msg_origin)
        await cs2.finish(
            "已订阅 HLTV RSS 资讯自动推送" if added else "当前会话已经订阅过 HLTV 资讯"
        )

    if action in ("退订", "unsub", "unsubscribe", "取消", "取消订阅"):
        if event.is_group and not _can_manage_sub(event):
            mine = store.list_targets(event.group_id, event.user_id)
            hint = (
                f"你在本群订阅了:{_format_user_targets_inline(mine)}；如需取消个人 @ 提醒请发 /cs2 退订 <名字> 或 /cs2 退订 全部"
                if mine
                else "你在本群没有个人订阅,不会被资讯 @ 提及"
            )
            await cs2.finish(f"只有群主或群管理员能关闭本群 HLTV 资讯自动推送哦。{hint}")
        removed = store.news_unsubscribe(event.unified_msg_origin)
        await cs2.finish(
            "已取消 HLTV RSS 资讯自动推送" if removed else "当前会话没有订阅 HLTV 资讯"
        )

    if action in ("状态", "status"):
        status = store.news_status()
        enabled = "开启" if cfg.cs2_news_enabled else "关闭"
        await cs2.finish(
            "\n".join(
                [
                    "HLTV RSS 资讯状态",
                    f"自动轮询:{enabled}(每 {cfg.cs2_news_poll_interval} 分钟)",
                    f"订阅会话:{status['subscribers']} 个",
                    f"已记录去重资讯:{status['seen']} 条",
                    f"首次初始化:{'完成' if status['initialized'] else '未完成'}",
                ]
            )
        )

    if action in ("检查", "check", "now"):
        if not admin:
            await cs2.finish("资讯检查仅限调试群或超级管理员私聊使用")
        try:
            matched = await service.check_once()
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.news] 手动检查失败: %s", exc)
            await cs2.finish("资讯检查失败,请查看日志")
        if matched:
            await cs2.finish(
                f"发现并处理 {len(matched)} 条新资讯,"
                f"当前订阅会话 {len(store.news_subscribers())} 个"
            )
        await cs2.finish("暂时没有新的 HLTV 资讯")

    if action in ("帮助", "help"):
        await cs2.finish(
            "HLTV RSS 资讯\n"
            "/cs2 资讯 — 查看最新资讯\n"
            "/cs2 资讯订阅 — 订阅自动推送\n"
            "/cs2 资讯退订 — 取消订阅\n"
            "/cs2 资讯状态 — 查看状态"
        )

    if action not in ("", "最新", "latest"):
        await cs2.finish("未知资讯命令。可用:/cs2 资讯、资讯订阅、资讯退订、资讯状态")
    try:
        item = await service.latest_item()
        if item is None:
            await cs2.finish("RSS 抓取失败或当前没有 HLTV 资讯")
        png = await service.render_item(item)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2.news] 最新资讯渲染失败: %s", exc)
        await cs2.finish("资讯卡片渲染失败,请稍后再试")
    await cs2.finish(png)


def _detail_candidate_lines(kind: str, candidates: list) -> str:
    if kind == "player":
        return "\n".join(
            f"· {p.nick}" + (f"({p.team})" if getattr(p, "team", None) else "")
            for p in candidates
        )
    return "\n".join(f"· {t.name}" for t in candidates)


async def _handle_player_detail(name: str) -> None:
    if not name:
        await cs2.finish(
            "用法:/cs2 查询 选手 <名字>,例如 /cs2 查询 选手 s1mple"
        )
    # 本地 SQLite 优先解析: 毫秒级返回，彻底终结在线搜索排队与 Cloudflare 挑战
    players = store.all_index_players()
    res = names.resolve_player_local(name, players)
    if res.status not in ("ok", "ambiguous"):
        # 仅在本地未命中(或名录未就绪)时才降级 fallback 在线搜索 HLTV
        res = await names.resolve_player(fetcher, name, players)
    if res.status == "error":
        await cs2.finish("HLTV 搜索暂时不可用,请稍后再试")
    if res.status == "ambiguous":
        lines = _detail_candidate_lines("player", res.candidates)
        await cs2.finish(f"找到多个选手,请用更精确的昵称重发:\n{lines}")
    if res.status == "none" or res.player is None:
        await cs2.finish(f"没有找到选手「{name}」")
    player = res.player
    if not player.id.isascii() or not player.id.isdecimal():
        await cs2.finish("选手 ID 无效")

    await cs2.send(f"正在查询 {player.nick} 的近期数据…")
    slug = re.sub(r"[^a-z0-9_-]+", "-", (player.nick or "").casefold()).strip("-") or "x"
    profile_url = f"{hltv.BASE}/player/{player.id}/{slug}"
    matches_url = f"{hltv.BASE}/stats/players/matches/{player.id}/{slug}"

    async def _fetch_optional_matches() -> str | None:
        try:
            # 独立比赛记录页 (/stats/players/matches/...) 受 Cloudflare /stats/ 规则保护，
            # 允许在 curl_cffi 403 时回退至 Camoufox（顺带预热后续渲染所需的浏览器实例），
            # 并设 20 秒总预算；若仍遇 403 阻断或超时则平滑回退至无 Rating 模式
            return await asyncio.wait_for(
                fetcher.get_html(
                    matches_url,
                    wait_selector=".stats-table",
                    max_age=cfg.cs2_cache_event_page_ttl,
                    stale_age=cfg.cs2_stale_event_page,
                    priority="user",
                    allow_browser_fallback=True,
                ),
                timeout=20.0,
            )
        except Exception:
            return None

    try:
        profile_html = await fetcher.get_html(
            profile_url,
            wait_selector=".playerProfile",
            max_age=cfg.cs2_cache_event_page_ttl,
            stale_age=cfg.cs2_stale_event_page,
            priority="user",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] 选手详情抓取失败: %s", exc)
        await cs2.finish("选手详情抓取失败,请稍后再试")
    if isinstance(profile_html, BaseException) or not profile_html:
        await cs2.finish("HLTV 选手页抓取失败(可能被 Cloudflare 挡),稍后再试")
    profile = hltv.parse_player_profile(profile_html, player.id)
    if not profile.nick:
        profile.nick = player.nick

    is_inactive_recent = (
        profile.maps == 0 and profile.rating is None and not profile.role_stats
    )

    async def _fetch_optional_career_stats() -> str | None:
        if not is_inactive_recent:
            return None
        career_url = (
            profile.stats_url
            if (profile.stats_url and "startDate=" not in profile.stats_url)
            else f"{hltv.BASE}/stats/players/{player.id}/{slug}"
        )
        logger.info(
            "[cs2] 选手 %s 近 3 个月 0 图,回退抓取生涯统计页: %s",
            player.nick,
            career_url,
        )
        try:
            return await asyncio.wait_for(
                fetcher.get_html(
                    career_url,
                    wait_selector=".player-summary-stat-box, .stats-row, .summaryStatBreakdown",
                    max_age=cfg.cs2_cache_event_page_ttl,
                    stale_age=cfg.cs2_stale_event_page,
                    priority="user",
                    allow_browser_fallback=True,
                ),
                timeout=45.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[cs2] 选手生涯统计页抓取失败 %s (%s): %s",
                player.nick,
                career_url,
                exc,
            )
            return None

    async def _fetch_single_avatar() -> bytes | None:
        if not profile.avatar:
            return None
        try:
            return await fetcher.fetch_impersonated_bytes(
                profile.avatar, priority="user"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 选手定妆照抓取失败 %s: %s", profile.avatar, exc)
            return None

    async def _fetch_sequential_stats_and_matches() -> tuple[str | None, str | None]:
        career_html = await _fetch_optional_career_stats()
        matches_res = await _fetch_optional_matches()
        return career_html, matches_res

    (career_stats_html, matches_html), avatar_bytes = await asyncio.gather(
        _fetch_sequential_stats_and_matches(),
        _fetch_single_avatar(),
    )
    if isinstance(career_stats_html, str) and career_stats_html:
        hltv.enrich_player_profile_stats(
            profile, career_stats_html, is_career_fallback=True
        )
    if isinstance(matches_html, str) and matches_html:
        hltv.enrich_player_profile_matches(profile, matches_html)
    try:
        png = await card.render_player_profile_card(profile, _now(), avatar_bytes)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] 选手详情卡渲染失败: %s", exc)
        await cs2.finish("选手详情卡渲染失败,请稍后再试")
    await cs2.finish(png)


def _parse_compare_player_queries(raw_args: str) -> list[str]:
    raw_args = (raw_args or "").strip()
    if not raw_args:
        return []
    if re.search(r"\s+vs\s+", raw_args, flags=re.IGNORECASE):
        items = re.split(r"\s+vs\s+", raw_args, flags=re.IGNORECASE)
    elif re.search(r"[、,，/]+", raw_args):
        items = re.split(r"[、,，/]+", raw_args)
    else:
        items = raw_args.split()
    return [x.strip() for x in items if x.strip()]


async def _handle_player_compare(queries: list[str]) -> None:
    if len(queries) < 2:
        await cs2.finish(
            "用法:/cs2 对比 <选手A> <选手B> [选手C]，例如 /cs2 对比 ZywOo donk"
        )
    if len(queries) > 3:
        await cs2.finish(
            "同屏对比最多支持 3 名选手，例如 /cs2 对比 ZywOo donk m0NESY"
        )

    players_index = store.all_index_players()
    resolved: list[hltv.SearchPlayer] = []
    for q in queries:
        res = names.resolve_player_local(q, players_index)
        if res.status not in ("ok", "ambiguous"):
            res = await names.resolve_player(fetcher, q, players_index)
        if res.status == "error":
            await cs2.finish("HLTV 搜索暂时不可用,请稍后再试")
        if res.status == "ambiguous":
            lines = _detail_candidate_lines("player", res.candidates)
            await cs2.finish(f"「{q}」匹配到多个选手,请用更精确的昵称重发:\n{lines}")
        if res.status == "none" or res.player is None:
            await cs2.finish(f"没有找到选手「{q}」")
        if not res.player.id.isascii() or not res.player.id.isdecimal():
            await cs2.finish(f"选手「{q}」ID 无效")
        resolved.append(res.player)

    if len({p.id for p in resolved}) < len(resolved):
        await cs2.finish("对比的选手不能相同哦")

    title_str = " vs ".join(p.nick for p in resolved)
    await cs2.send(f"正在对比 {title_str} 的近期数据…")

    async def _fetch_player_profile_only(
        player: hltv.SearchPlayer,
    ) -> hltv.PlayerProfile | None:
        slug = (
            re.sub(r"[^a-z0-9_-]+", "-", (player.nick or "").casefold()).strip("-")
            or "x"
        )
        profile_url = f"{hltv.BASE}/player/{player.id}/{slug}"
        try:
            profile_html = await fetcher.get_html(
                profile_url,
                wait_selector=".playerProfile",
                max_age=cfg.cs2_cache_event_page_ttl,
                stale_age=cfg.cs2_stale_event_page,
                priority="user",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 对比选手主页抓取失败 %s: %s", player.nick, exc)
            return None
        if not profile_html:
            return None

        profile = hltv.parse_player_profile(profile_html, player.id)
        if not profile.nick:
            profile.nick = player.nick
        return profile

    raw_profiles = await asyncio.gather(
        *(_fetch_player_profile_only(p) for p in resolved)
    )
    profiles: list[hltv.PlayerProfile] = []
    for p, prof in zip(resolved, raw_profiles, strict=False):
        if prof is None:
            await cs2.finish(
                f"HLTV 选手「{p.nick}」页面抓取失败(可能被 Cloudflare 挡),稍后再试"
            )
        profiles.append(prof)

    # Fetcher.get_html 内部受单通道 _FairPriorityGate 串行门禁控制；
    # 使用 stats_serial_lock 让每名选手在真正轮到自己执行时才启动 45s wait_for 计时，
    # 彻底避免前一名选手的浏览器抓取/回收耗时挤占后一名选手的超时窗口。
    stats_serial_lock = asyncio.Lock()

    async def _enrich_one_player(
        player: hltv.SearchPlayer,
        profile: hltv.PlayerProfile,
    ) -> bytes | None:
        slug = (
            re.sub(r"[^a-z0-9_-]+", "-", (player.nick or "").casefold()).strip("-")
            or "x"
        )
        is_career_fallback = (
            profile.maps == 0 and profile.rating is None and not profile.role_stats
        )

        async def _fetch_optional_stats() -> tuple[str | None, bool]:
            if (
                not is_career_fallback
                and profile.adr is not None
                and profile.kast is not None
            ):
                return None, False
            if is_career_fallback:
                stats_url = (
                    profile.stats_url
                    if (profile.stats_url and "startDate=" not in profile.stats_url)
                    else f"{hltv.BASE}/stats/players/{player.id}/{slug}"
                )
                logger.info(
                    "[cs2] 对比选手 %s 近 3 个月 0 图,跳过 90 天统计页并回退生涯统计: %s",
                    player.nick,
                    stats_url,
                )
            elif profile.stats_url and "startDate=" in profile.stats_url:
                stats_url = profile.stats_url
            else:
                end_d = datetime.now(CN).date()
                start_d = end_d - timedelta(days=90)
                stats_url = (
                    f"{hltv.BASE}/stats/players/{player.id}/{slug}"
                    f"?startDate={start_d.isoformat()}&endDate={end_d.isoformat()}"
                )
            async with stats_serial_lock:
                try:
                    html = await asyncio.wait_for(
                        fetcher.get_html(
                            stats_url,
                            wait_selector=".player-summary-stat-box, .stats-row, .summaryStatBreakdown",
                            max_age=cfg.cs2_cache_event_page_ttl,
                            stale_age=cfg.cs2_stale_event_page,
                            priority="user",
                            allow_browser_fallback=True,
                        ),
                        timeout=45.0,
                    )
                    return html, is_career_fallback
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[cs2] 对比选手统计页抓取失败 %s (%s): %s",
                        player.nick,
                        stats_url,
                        exc,
                    )
                    return None, is_career_fallback

        async def _fetch_optional_avatar() -> bytes | None:
            if not profile.avatar:
                return None
            try:
                return await fetcher.fetch_impersonated_bytes(
                    profile.avatar, priority="user"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2] 选手定妆照抓取失败 %s: %s", profile.avatar, exc)
                return None

        (stats_html, career_mode), avatar_bytes = await asyncio.gather(
            _fetch_optional_stats(),
            _fetch_optional_avatar(),
        )
        if isinstance(stats_html, str) and stats_html:
            hltv.enrich_player_profile_stats(
                profile, stats_html, is_career_fallback=career_mode
            )
        return avatar_bytes

    avatars = list(
        await asyncio.gather(
            *(
                _enrich_one_player(p, prof)
                for p, prof in zip(resolved, profiles, strict=False)
            )
        )
    )

    try:
        png = await card.render_player_compare_card(profiles, _now(), avatars)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] 选手对比卡渲染失败: %s", exc)
        await cs2.finish("选手对比卡渲染失败,请稍后再试")
    await cs2.finish(png)


async def _handle_team_detail(name: str) -> None:
    if not name:
        await cs2.finish(
            "用法:/cs2 查询 战队 <名字>,例如 /cs2 查询 战队 NAVI"
        )
    # 本地 SQLite 优先解析: 毫秒级返回，彻底终结在线搜索排队与 Cloudflare 挑战
    teams = store.all_index_teams()
    res = names.resolve_team_local(name, teams)
    if res.status not in ("ok", "ambiguous"):
        # 仅在本地未命中(或名录未就绪)时才降级 fallback 在线检索 HLTV
        res = await names.resolve_team(fetcher, name, teams)
    if res.status == "error":
        await cs2.finish("HLTV 搜索暂时不可用,请稍后再试")
    if res.status == "ambiguous":
        lines = _detail_candidate_lines("team", res.candidates)
        await cs2.finish(f"找到多个战队,请用更精确的名称重发:\n{lines}")
    if res.status == "none" or res.team is None:
        await cs2.finish(f"没有找到战队「{name}」")
    team = res.team
    if not team.id.isascii() or not team.id.isdecimal():
        await cs2.finish("战队 ID 无效")

    await cs2.send(f"正在查询 {team.name} 的阵容与排名…")
    url = f"{hltv.BASE}/team/{team.id}/x"
    try:
        html = await fetcher.get_html(
            url,
            wait_selector=".teamProfile",
            max_age=cfg.cs2_cache_event_page_ttl,
            stale_age=cfg.cs2_stale_event_page,
            priority="user",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] 战队详情抓取失败: %s", exc)
        await cs2.finish("战队详情抓取失败,请稍后再试")
    if not html:
        await cs2.finish("HLTV 战队页抓取失败(可能被 Cloudflare 挡),稍后再试")
    profile = hltv.parse_team_profile(html, team.id)
    if not profile.name:
        profile.name = team.name
    try:
        png = await card.render_team_profile_card(profile, _now())
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] 战队详情卡渲染失败: %s", exc)
        await cs2.finish("战队详情卡渲染失败,请稍后再试")
    await cs2.finish(png)


async def _handle_h2h(t1_query: str, t2_query: str) -> None:
    if not t1_query or not t2_query:
        await cs2.finish("用法:/cs2 交手 <战队A> <战队B>，例如 /cs2 交手 Vitality Spirit")

    teams = store.all_index_teams()
    res1 = names.resolve_team_local(t1_query, teams)
    if res1.status not in ("ok", "ambiguous"):
        res1 = await names.resolve_team(fetcher, t1_query, teams)
    if res1.status == "error":
        await cs2.finish(f"查询战队「{t1_query}」失败，请稍后再试")
    if res1.status == "none" or res1.team is None:
        await cs2.finish(f"未找到战队「{t1_query}」")
    team1 = res1.team

    res2 = names.resolve_team_local(t2_query, teams)
    if res2.status not in ("ok", "ambiguous"):
        res2 = await names.resolve_team(fetcher, t2_query, teams)
    if res2.status == "error":
        await cs2.finish(f"查询战队「{t2_query}」失败，请稍后再试")
    if res2.status == "none" or res2.team is None:
        await cs2.finish(f"未找到战队「{t2_query}」")
    team2 = res2.team

    if team1.id == team2.id:
        await cs2.finish("两支战队不能相同哦")

    await cs2.send(f"正在查询 {team1.name} vs {team2.name} 的交手历史…")
    url = f"{hltv.URL_RESULTS}?team={team1.id}&team={team2.id}"
    try:
        html = await fetcher.get_html(
            url,
            wait_selector=".results-all",
            max_age=3600,
            priority="user",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] H2H 历史抓取失败: %s", exc)
        await cs2.finish("H2H 历史抓取失败，请稍后再试")

    if not html:
        await cs2.finish("未能获取到交手历史页面(可能被 Cloudflare 拦截)，请稍后再试")

    summary = hltv.parse_h2h_results(
        html, team1.name, team2.name, team1_id=team1.id, team2_id=team2.id
    )
    summary.team1_players = store.get_team_roster(team1.name, team1.id)
    summary.team2_players = store.get_team_roster(team2.name, team2.id)

    local_logo1 = store.get_team_logo(team1.name, team1.id) or getattr(team1, "logo", None)
    local_logo2 = store.get_team_logo(team2.name, team2.id) or getattr(team2, "logo", None)
    if local_logo1:
        summary.team1_logo = local_logo1
    if local_logo2:
        summary.team2_logo = local_logo2

    when = f"{_now()} 北京时间"
    try:
        png = await card.render_h2h_card(summary, when)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cs2] H2H 卡片渲染失败: %s", exc)
        await cs2.finish("H2H 卡片渲染失败，请稍后再试")
    await cs2.finish(png)


async def _handle_group_mode(event: MessageEvent, mode_raw: str) -> None:
    if not event.is_group:
        await cs2.finish("请在群聊中使用该命令")
    if not _can_manage_sub(event):
        await cs2.finish("只有群主或群管理员能修改群订阅模式哦")

    m = mode_raw.strip().lower()
    if m in ("全量", "full", "全部"):
        store.set_group_subscription_mode(event.group_id, "full")
        await cs2.finish("本群订阅模式已设为【全量模式】（推送顶级赛事逐图战报、完赛大卡及开赛提醒）✅")
    elif m in ("精简", "concise", "完赛"):
        store.set_group_subscription_mode(event.group_id, "concise")
        await cs2.finish("本群订阅模式已设为【精简模式】（仅在系列赛终局完赛时推送，不发单图小分卡）✅")
    elif m in ("主队", "home", "聚焦"):
        store.set_group_subscription_mode(event.group_id, "home")
        await cs2.finish("本群订阅模式已设为【主队模式】（仅推送本群成员订阅了的主队/选手的比赛）✅")
    else:
        await cs2.finish("用法:/cs2 模式 [全量|精简|主队]\n• 全量: 每图战报+完赛卡\n• 精简: 仅整场系列赛完赛卡\n• 主队: 仅推本群成员订阅的比赛")


async def _handle_group_mute(event: MessageEvent, mute_raw: str) -> None:
    if not event.is_group:
        await cs2.finish("请在群聊中使用该命令")
    if not _can_manage_sub(event):
        await cs2.finish("只有群主或群管理员能设置免打扰静音哦")

    raw = mute_raw.strip()
    if raw in ("开启", "开", "on", "enable"):
        store.set_group_mute(event.group_id, True)
        await cs2.finish("已开启夜间免打扰静音（默认 23:00 ~ 08:00），期间不再实时打扰群聊，次日早晨由晨报聚合 🌙")
    elif raw in ("关闭", "关", "off", "disable"):
        store.set_group_mute(event.group_id, False)
        await cs2.finish("已关闭免打扰静音，全时段实时接收战报推送 🔔")
    elif "-" in raw or "~" in raw:
        sep = "-" if "-" in raw else "~"
        parts = [p.strip() for p in raw.split(sep, 1)]
        if len(parts) == 2 and re.match(r"^\d{1,2}:\d{2}$", parts[0]) and re.match(r"^\d{1,2}:\d{2}$", parts[1]):
            s_h, s_m = parts[0].split(":")
            e_h, e_m = parts[1].split(":")
            start = f"{int(s_h):02d}:{int(s_m):02d}"
            end = f"{int(e_h):02d}:{int(e_m):02d}"
            store.set_group_mute(event.group_id, True, start, end)
            await cs2.finish(f"已设置免打扰静音时段为 {start} ~ {end}，静音期间不再实时推送 🌙")
        else:
            await cs2.finish("时间格式错误，示例:/cs2 静音 23:00-08:00 或 /cs2 静音 开启")
    else:
        await cs2.finish("用法:/cs2 静音 [开启|关闭|23:00-08:00]")


async def _handle_group_morning_report(event: MessageEvent, rep_raw: str) -> None:
    if not event.is_group:
        await cs2.finish("请在群聊中使用该命令")
    if not _can_manage_sub(event):
        await cs2.finish("只有群主或群管理员能设置每日晨报哦")

    raw = rep_raw.strip().lower()
    if raw in ("开启", "开", "on", "enable"):
        store.set_group_morning_report(event.group_id, True)
        await cs2.finish("本群已开启每日晨报（每天北京时间 08:30 汇总昨夜战报与今日焦点赛程）☀️")
    elif raw in ("关闭", "关", "off", "disable"):
        store.set_group_morning_report(event.group_id, False)
        await cs2.finish("本群已关闭每日晨报 🔕")
    else:
        await cs2.finish("用法:/cs2 晨报 [开启|关闭]")


async def _handle_group_settings(event: MessageEvent) -> None:
    if not event.is_group:
        await cs2.finish("请在群聊中使用该命令")
    sub = store.get_group_subscription(event.group_id)
    if not sub:
        await cs2.finish("本群尚未订阅 CS2 战报推送，请群主/管理员发送 /cs2 订阅")

    mode_names = {"full": "全量模式 (逐图+完赛)", "concise": "精简模式 (仅完赛卡)", "home": "主队模式 (仅推送已订阅主队)"}
    cur_mode = mode_names.get(sub.get("mode", "full"), "全量模式")
    mute_status = f"开启 ({sub.get('mute_start')} ~ {sub.get('mute_end')})" if sub.get("mute_enabled") else "已关闭"
    morning_status = "已开启 (08:30)" if sub.get("morning_report") else "已关闭"
    my_targets = store.list_targets(event.group_id)

    lines = [
        "⚙️ 本群 CS2 订阅设置概况",
        f"• 订阅模式: {cur_mode}",
        f"• 免打扰静音: {mute_status}",
        f"• 每日晨报: {morning_status}",
        f"• 本群个人订阅: 共 {len(my_targets)} 条 (战队/选手)",
        "",
        "💡 管理提示: 可用 /cs2 模式、/cs2 静音、/cs2 晨报 进行自定义修改。",
    ]
    await cs2.finish("\n".join(lines))


async def handle_cs2(event: MessageEvent, raw: str) -> None:
    parts = raw.split()
    if len(parts) >= 2 and parts[0] == "取消" and parts[1] == "订阅":
        parts = ["取消订阅", *parts[2:]]
    sub = parts[0] if parts else ""
    admin = _admin_ctx(event)  # 调试群 / 超管私聊:才放行管理命令、才给管理版帮助

    if sub not in (_SUB_WORDS | _UNSUB_WORDS | _CLEAR_SUB_WORDS | _MY_SUBS_WORDS):
        if left := _cooldown_left(event):
            await cs2.finish(f"请求有点密，请 {left} 秒后再试")

    if sub in _CLEAR_SUB_WORDS:
        await _handle_target_clear(event, kind=None)

    if sub in _MY_SUBS_WORDS:
        await _handle_my_subs(event)

    if sub in (_SUB_WORDS | _UNSUB_WORDS):
        add = sub in _SUB_WORDS
        # 个人级:/cs2 订阅|退订 战队|选手 <名字> —— 任何群成员可自助订阅并被 @。
        if len(parts) >= 2 and parts[1] in _TEAM_WORDS | _PLAYER_WORDS:
            kind = "team" if parts[1] in _TEAM_WORDS else "player"
            name = " ".join(parts[2:]).strip()
            await _handle_target_sub(event, kind, name, add)
        # 个人级快捷扩展:/cs2 订阅 列表 | /cs2 退订 <名字> | /cs2 退订 全部
        if len(parts) >= 2:
            if add:
                if parts[1].lower() in ("列表", "list", "我的", "查看"):
                    await _handle_my_subs(event)
                await cs2.finish(
                    "用法:/cs2 订阅 战队 <队名> 或 /cs2 订阅 选手 <选手名>(例如:/cs2 订阅 战队 Vitality)"
                )
            await _handle_target_unsub_any(event, " ".join(parts[1:]).strip())
        # 群级:/cs2 订阅|退订 —— 群主/管理员/超管开关整个群的顶级赛事播报。
        if not event.is_group:
            await cs2.finish("请在群里发这个命令")
        if not add and (sub in ("取消订阅", "取消") or not _can_manage_sub(event)):
            mine = store.list_targets(event.group_id, event.user_id)
            if mine:
                await cs2.finish(
                    f"你在本群订阅了:{_format_user_targets_inline(mine)}\n"
                    "请指定要退订的目标:/cs2 退订 <名字> 或发 /cs2 退订 全部 一键清空"
                    "(直接发 /cs2 退订 为群管理员关闭全群推送命令)"
                )
            if sub in ("取消订阅", "取消"):
                await cs2.finish(
                    "你在本群当前没有任何个人订阅。如需退订指定目标请发:/cs2 退订 <名字>"
                )
        if not _can_manage_sub(event):
            await cs2.finish("只有群主或群管理员能" + ("订阅" if add else "退订") + "哦")
        try:
            ok = store.subscribe(event.group_id) if add else store.unsubscribe(event.group_id)
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 保存{'订阅' if add else '退订'}失败: {e}")
            await cs2.finish("订阅状态暂时无法保存，请稍后再试")
        if add:
            if ok:
                store.set_group_origin(event.group_id, event.unified_msg_origin)
            await cs2.finish("本群已加入 CS2 战报推送 ✅" if ok else "本群早就订阅过啦")
        await cs2.finish("本群已退出 CS2 战报推送" if ok else "本群本来就没订阅")

    if sub in ("我的订阅", "我的", "mysubs", "mine"):
        await _handle_my_subs(event)

    if sub in ("模式", "mode", "推送模式"):
        await _handle_group_mode(event, parts[1] if len(parts) > 1 else "")

    if sub in ("静音", "mute", "免打扰"):
        await _handle_group_mute(event, parts[1] if len(parts) > 1 else "")

    if sub in ("晨报", "morning", "早报"):
        await _handle_group_morning_report(event, parts[1] if len(parts) > 1 else "")

    if sub in ("设置", "本群设置", "settings", "配置"):
        await _handle_group_settings(event)

    # —— 查询(公开)——
    if sub in ("赛事", "events"):
        await _handle_events()

    if sub in ("日程", "schedule", "sched", "今日"):
        await _handle_schedule()

    if sub in ("战况", "match", "赛况", "比分"):
        await _handle_schedule(" ".join(parts[1:]).strip() or None)

    if sub in ("交手", "h2h", "H2H", "对阵历史"):
        raw_args = " ".join(parts[1:]).strip()
        t1, t2 = "", ""
        if re.search(r"\s+vs\s+", raw_args, flags=re.IGNORECASE):
            sub_parts = re.split(r"\s+vs\s+", raw_args, flags=re.IGNORECASE, maxsplit=1)
            t1, t2 = sub_parts[0].strip(), sub_parts[1].strip()
        elif len(parts) >= 3:
            t1, t2 = parts[1].strip(), " ".join(parts[2:]).strip()
        await _handle_h2h(t1, t2)

    if sub in ("对比", "pk", "PK", "compare", "选手对比", "比一比"):
        raw_args = " ".join(parts[1:]).strip()
        await _handle_player_compare(_parse_compare_player_queries(raw_args))

    if sub in ("查询", "query", "查"):
        kind = parts[1] if len(parts) > 1 else ""
        name = " ".join(parts[2:]).strip()
        if kind in _PLAYER_WORDS:
            await _handle_player_detail(name)
        if kind in _TEAM_WORDS:
            await _handle_team_detail(name)
        if kind in ("排名", "rank", "ranking", "排行榜", "榜单"):
            source = name.lower() if name else "vrs"
            await _handle_ranking(source)
        if kind in ("对比", "pk", "PK", "compare", "选手对比", "比一比"):
            await _handle_player_compare(_parse_compare_player_queries(name))
        if kind in ("交手", "h2h", "H2H", "对阵历史"):
            raw_args = name
            t1, t2 = "", ""
            if re.search(r"\s+vs\s+", raw_args, flags=re.IGNORECASE):
                sub_parts = re.split(r"\s+vs\s+", raw_args, flags=re.IGNORECASE, maxsplit=1)
                t1, t2 = sub_parts[0].strip(), sub_parts[1].strip()
            elif len(parts) >= 4:
                t1, t2 = parts[2].strip(), " ".join(parts[3:]).strip()
            await _handle_h2h(t1, t2)
        await cs2.finish(
            "用法:/cs2 查询 选手 <名字> 或 /cs2 查询 战队 <名字> 或 /cs2 对比 <选手A> <选手B> 或 /cs2 排名 [vrs|hltv] 或 /cs2 交手 <队A> <队B>"
        )

    # 兼容旧版直接以实体类型开头的查询写法。
    if sub in ("选手", "player"):
        await _handle_player_detail(" ".join(parts[1:]).strip())

    if sub in ("战队", "team"):
        await _handle_team_detail(" ".join(parts[1:]).strip())

    if sub in ("排名", "rank", "ranking", "排行榜"):
        source = parts[1].lower() if len(parts) > 1 else "vrs"
        await _handle_ranking(source)

    if sub in ("赛程", "bracket", "对阵", "赛程表"):
        await _handle_bracket(" ".join(parts[1:]).strip() or None)

    if sub in ("资讯", "news") or sub.startswith("资讯"):
        if sub in ("资讯", "news"):
            action = parts[1].lower() if len(parts) > 1 else "latest"
        else:
            action = sub.removeprefix("资讯").lower() or "latest"
        await _handle_news(event, action, admin)

    # —— 管理 / 调试:仅调试群或超管私聊。普通场景不匹配 → 落到帮助卡,不暴露其存在 ——
    if admin and sub in ("状态", "status"):
        wl = store.whitelist_view()
        cache = store.cache_overview()
        outbox = store.outbox_overview()
        fetch_stats = fetcher.metrics_snapshot()
        failing = {
            name: state["fail_streak"]
            for name, state in _stat["sources"].items()
            if state["fail_streak"]
        }
        lines = [
            "📊 cs2_results 状态",
            f"订阅群:{sorted(target_groups()) or '无'}",
            f"调试群:{sorted(cfg.cs2_debug_groups) or '无'}",
            f"个人订阅:{len(store.all_targets())} 条(战队/选手)",
            _roster_status_line(),
            _vrs_status_line(),
            f"顶级赛事白名单:{len(wl)} 个",
            f"正在追踪直播:{len(_followed)} 场",
            f"缓存:logo {cache['logos']} 个 / 页面 {cache['pages']} 个,共 {cache['kb']} KB",
            f"投递:待发 {outbox['pending']} / 重试 {outbox['retry']} / "
            f"死信 {outbox['dead']} / 已取消 {outbox['cancelled']}",
            f"资讯投递:待发 {outbox['news_pending']} / 重试 {outbox['news_retry']} / "
            f"死信 {outbox['news_dead']} / 已取消 {outbox['news_cancelled']}",
            f"投递载荷:{outbox['payload_batches']} 批 / {outbox['payload_bytes'] // 1024} KB",
            f"上次刷新白名单:{_stat['last_featured'] or '—'}",
            f"上次轮询:{_stat['last_poll'] or '—'}",
            f"HLTV 抓取窗口:尝试 {fetch_stats['attempts']} / 成功 {fetch_stats['success']} / "
            f"失败 {fetch_stats['errors']} / CF {fetch_stats['challenges']} / "
            f"抑制 {fetch_stats['suppressed']}",
            f"HLTV 频率:{float(fetch_stats['attempts_per_hour']):.1f} 次/小时;"
            f"CF 退避:{float(fetch_stats['backoff_remaining']) / 60:.1f} 分钟",
            f"连续失败:{_stat['fail_streak']}",
            f"失败来源:{failing or '无'}",
            f"最近错误:{_stat['last_error'] or '—'}",
        ]
        await cs2.finish("\n".join(lines))

    if admin and sub in ("验证", "verify", "cloudflare"):
        await _handle_manual_verify()

    if admin and sub in ("测试", "test"):
        await _handle_test(parts[1] if len(parts) > 1 else None)

    if admin and sub in ("重试投递", "retry-delivery"):
        match_id = parts[1] if len(parts) > 1 else None
        if match_id and (not match_id.isascii() or not match_id.isdecimal()):
            await cs2.finish("比赛 ID 必须是 ASCII 数字")
        replayed = store.replay_dead(match_id=match_id)
        await cs2.finish(f"已重新激活 {replayed} 条死信投递")

    if admin and sub in ("刷新名录", "refresh-roster"):
        await cs2.send("正在刷新名录(抓一次世界排行榜)…")
        try:
            result = await refresh_roster(force=True, priority="user")
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] 名录强制刷新失败: {e}")
            result = None
        if result:
            await cs2.finish(f"名录已刷新:{result[0]} 支战队 / {result[1]} 名选手")
        await cs2.finish("名录刷新失败(可能被 HLTV 限流),稍后再试")

    if admin and sub in ("刷新vrs", "刷新VRS", "refresh-vrs"):
        if not cfg.cs2_vrs_enabled:
            await cs2.finish("Valve 排名功能已关闭(CS2_VRS_ENABLED=false)")
        await cs2.send("正在刷新 Valve 世界排名(抓一次总榜)…")
        try:
            n = await refresh_vrs_ranking(force=True, priority="user")
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[cs2] Valve 排名强制刷新失败: {e}")
            n = None
        if n:
            await cs2.finish(f"Valve 排名已刷新:{n} 支战队\n{_vrs_status_line()}")
        await cs2.finish("Valve 排名刷新失败(可能被 HLTV 限流),稍后再试")

    # —— 无子命令 / 未识别 → 图片功能菜单(管理场景多显示「管理·调试」一节)——
    await _send_help(admin)


async def _handle_manual_verify() -> None:
    await cs2.send("正在启动 Cloudflare 通信测试与 Turnstile 自动穿透求解…")
    result = await fetcher.manual_verify()
    if result.ok:
        await cs2.finish(
            f"验证成功: {result.message}\n后续自动抓取将复用新凭证(cf_clearance)"
        )
    else:
        await cs2.finish(f"验证未通过: {result.message}")


async def _send_help(admin: bool) -> None:
    try:
        png = await card.render_help_card(admin, _now())
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 帮助卡渲染失败,降级为文字: {e}")
        lines = [
            "CS2 战报机器人 🎮",
            "/cs2 赛事 —— 未来 3 个月顶级赛事",
            "/cs2 日程 —— 当前/下个比赛日的关注赛事比赛(含赛果与直播)",
            "/cs2 赛程 [赛事名] —— 正在进行赛事的完整赛程(小组赛/淘汰赛)",
            "/cs2 排名 [vrs|hltv] —— 查看战队世界排名 TOP 20 榜单 (默认 Valve VRS)",
            "/cs2 交手 <战队A> <战队B> —— 查询两队历史交手战绩 (CS2 + 全时期)",
            "/cs2 查询 选手 <名字> —— 选手近期 Rating / K/D、角色分与 Major 荣誉",
            "/cs2 查询 战队 <名字> —— 战队阵容、世界 / VRS 排名与近期战绩",
            "/cs2 订阅 / 退订 —— 本群加入/退出推送(群管理员)",
            "/cs2 订阅 战队|选手 <名字> —— 开赛提醒和每张地图赛果都 @ 你",
            "/cs2 我的订阅 —— 查看你在本群订阅的战队/选手",
            "/cs2 模式 [全量|精简|主队] —— 调整群推送模式(群管理员)",
            "/cs2 静音 [开启|关闭|时段] —— 设置群免打扰静音时段(群管理员)",
            "/cs2 晨报 [开启|关闭] —— 开关每日 08:30 晨报(群管理员)",
            "/cs2 设置 —— 查看本群订阅与免打扰设置概况",
            "/cs2 资讯 —— 查看最新 HLTV 资讯卡片",
            "/cs2 资讯订阅 / 资讯退订 —— 管理 RSS 资讯推送",
            "/cs2 资讯状态 —— 查看资讯订阅和去重状态",
        ]
        if admin:
            lines += [
                "/cs2 状态 —— 运行状态(仅调试群)",
                "/cs2 测试 [比赛ID|晨报] —— 立即渲染一张战报卡或每日晨报(仅调试群)",
                "/cs2 重试投递 [比赛ID] —— 重新激活死信(仅调试群)",
                "/cs2 刷新名录 —— 强制刷新战队/选手名录(仅调试群)",
                "/cs2 刷新VRS —— 强制刷新 Valve 世界排名总榜(仅调试群)",
                "/cs2 验证 —— 测试 Cloudflare 通信并触发 Turnstile 自动穿透(仅调试群)",
                "/cs2 资讯检查 —— 立即检查并推送 HLTV RSS 新资讯(仅调试群)",
            ]
        await cs2.finish("\n".join(lines))
    await cs2.finish(png)


async def _handle_ranking(source: str = "vrs") -> None:
    src = "hltv" if str(source or "").lower().strip() in ("hltv",) else "vrs"
    teams, meta = store.get_ranking_overview(source=src, limit=20)
    if not teams:
        label = "HLTV" if src == "hltv" else "Valve VRS"
        if src == "vrs":
            _spawn_background(refresh_vrs_ranking(force=True, priority="user"), name="vrs-refresh")
        else:
            _spawn_background(refresh_roster(force=True, priority="user"), name="roster-refresh")
        await cs2.finish(f"本地 {label} 战队名录正在初始化同步中，已触发后台刷新，请稍后再试")

    when_text = _now()
    try:
        png = await card.render_ranking_card(teams, meta, when_text)
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 排名卡渲染失败: {e}")
        await cs2.finish("排名卡渲染失败，请稍后再试")
    await cs2.finish(png)


async def _handle_events() -> None:
    html = await fetcher.get_html(
        hltv.URL_EVENTS,
        wait_selector="#FEATURED, .events-month",
        max_age=cfg.cs2_cache_events_ttl,
        stale_age=cfg.cs2_stale_events,
        priority="user",
    )
    if not html:
        await cs2.finish("抓 HLTV events 失败(可能被 Cloudflare 挡),稍后再试")
    now = time.time() * 1000
    window = now + 90 * 86400 * 1000
    evs = [
        e
        for e in hltv.parse_events(html)
        if e.start_unix and e.start_unix <= window and (e.end_unix or e.start_unix) >= now
    ]
    evs = hltv.merge_major_events(evs)
    evs.sort(key=lambda e: e.start_unix)
    if not evs:
        await cs2.finish("未来 3 个月暂无顶级赛事")
    # 用缓存里的 logo 立即出图(没有的用首字母兜底),缺失的后台补齐,下次即有图。
    # 绝不再让命令卡在 120s 节流下现抓赛事页(曾导致「首次加载…」十几分钟不出图)。
    for e in evs:
        e.logo = store.get_event_logo_url(e.id)
    if any(_event_logo_missing(e) for e in evs):
        _spawn_background(
            _bg_ensure_event_logos(evs, cap=cfg.cs2_events_logo_fetch_cap),
            name="event-logo-fill",
        )
    try:
        png = await card.render_events_card(evs, _now())
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 赛事卡渲染失败: {e}")
        await cs2.finish("渲染失败，请稍后再试")
    await cs2.finish(png)


# 直播中读缓存比赛页的容忍窗口。大比分只在一张图打完时才变(一张图 25 分钟起),所以
# 20 分钟内的副本几乎必然仍是当前大比分——远比"只写进行中"有用。窗口不能只按
# cs2_live_poll_interval 算:抓取节流(CS2_REQUEST_MIN_GAP,本机 120s)会把单场的实际
# 刷新拉到 5-15 分钟,窄窗口下缓存里明明有 1:0 也会被判过期而丢掉。
_LIVE_SCORE_MAX_AGE = 20 * 60

# 已解析比赛页的记忆库:key = (url, 该份缓存的写入时间),value = 解析结果。
# 页面缓存副本没换过,解析结果就一定一样(parse_match 不依赖当前时间),所以这里
# 命中即可直接复用。此前 /cs2 日程、/cs2 赛程 每次都要把每场直播的 1.1MB 比赛页
# 重解析一遍(~27ms × 直播场数),而缓存副本往往几分钟都没变。
_MATCH_MEMO: OrderedDict[tuple[str, float], hltv.MatchDetail] = OrderedDict()
_MATCH_MEMO_MAX = 24


def _cached_match(url: str, mid: str = "") -> hltv.MatchDetail | None:
    """从页面缓存里取一场比赛的解析结果,零额外请求。

    实时(回合)比分静态页拿不到(scorebot websocket 注入),但直播追踪一直在抓比赛页并
    回写页面缓存 → 进行中的 BO3/BO5 能从这份副本里读出**已打完小场**的大比分。
    真过期(比赛早已结束 / 从未追踪)则返回 None,让调用方退回原状态。
    """
    if not url:
        return None
    max_age = max(cfg.cs2_live_poll_interval * 60 * 3, _LIVE_SCORE_MAX_AGE)
    hit = store.cache_get_with_ts(url, max_age)
    if not hit:
        return None
    ts, cached = hit
    memo_key = (url, ts)
    memo = _MATCH_MEMO.get(memo_key)
    if memo is not None:
        _MATCH_MEMO.move_to_end(memo_key)
        return memo
    try:
        detail = hltv.parse_match(cached, url)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cs2] 解析缓存比赛页失败 {mid or url}: {e}")
        return None
    _MATCH_MEMO[memo_key] = detail
    _MATCH_MEMO.move_to_end(memo_key)
    while len(_MATCH_MEMO) > _MATCH_MEMO_MAX:
        _MATCH_MEMO.popitem(last=False)
    return detail


def _live_schedule_rows(html: hltv.Html, wl: set[str], excl: set[str]) -> list[hltv.ScheduledMatch]:
    """/matches 上白名单赛事的直播比赛 → 日程行(status="live"),带目前大场比分。"""
    rows = []
    for lm in hltv.parse_live_matches(html):
        if not (lm.event_id and lm.event_id in wl and lm.event_id not in excl):
            continue
        sm = hltv.ScheduledMatch(
            lm.match_id,
            lm.event_id,
            lm.event_name,
            lm.event_logo,
            lm.team1,
            lm.team2,
            0,
            "",
            lm.team1_logo,
            lm.team2_logo,
            status="live",
            url=lm.url,
        )
        d = _cached_match(lm.url, lm.match_id)
        if d:
            sm.best_of = f"bo{d.best_of}"
            if d.best_of > 1:  # bo1 无大场概念,不显示 0:0
                sm.score1, sm.score2 = d.series1, d.series2
        rows.append(sm)
    return rows


def _finished_schedule_rows(rhtml: str, start_ms: float) -> list[hltv.ScheduledMatch]:
    """/results 上今天已结束、且属于白名单赛事的比赛(按赛事 slug 后缀/赛事名匹配,
    结果行没有 data-event-id)。比分由 /results 天然给出:bo1 单场、bo3/5 大场。"""
    slugs = {s for s in store.whitelist_slugs() if s}
    names = {(v.get("name") or "").lower() for v in store.whitelist_view().values()}
    names.discard("")
    out = []
    for rm in hltv.parse_results(rhtml):
        if rm.start_unix < start_ms:
            continue
        path = rm.url.rstrip("/")
        if any(path.endswith(s) for s in slugs) or rm.event_name.lower() in names:
            out.append(rm)
    return out


def _cluster_match_days(rows: list[hltv.ScheduledMatch]) -> list[list[hltv.ScheduledMatch]]:
    """把比赛按时间空档聚成「比赛日」——CS2 的一个比赛日不等于一个日历日。

    欧洲赛事常 18:00 开打、跨午夜打到次日 01:30,日内场间隔约 2.5h、日间空档 15h+,
    所以「相邻两场开赛间隔 > gap 就切一刀」能干净地还原真实的一晚。max_span 是兜底:
    ESL 那种多线并行的赛事可能整天不断档,不设上限会把整周连成一段。

    注意:已结束行的 ``start_unix`` 是 /results 的**结束**时间(见 ScheduledMatch),
    比开赛晚 1–2.5h;远小于 gap,不影响切分。live 行没有时间戳,不参与聚类。
    """
    return hltv.cluster_match_days(
        rows,
        gap_ms=cfg.cs2_match_day_gap_hours * 3600_000,
        cap_ms=cfg.cs2_match_day_max_span_hours * 3600_000,
    )


def _match_day_span_text(day: list[hltv.ScheduledMatch]) -> str:
    """比赛日副标题:同日 "7月21日 周二 18:00–23:00";跨午夜 "… 18:00 — 次日 01:30"。"""
    a = datetime.fromtimestamp(day[0].start_unix / 1000, CN)
    b = datetime.fromtimestamp(day[-1].start_unix / 1000, CN)
    head = f"{a.month}月{a.day}日 {_WEEKDAYS_CN[a.weekday()]} {a:%H:%M}"
    if a.date() == b.date():
        return head if a == b else f"{head}–{b:%H:%M}"
    nxt = "次日" if (b.date() - a.date()).days == 1 else f"{b.month}月{b.day}日"
    return f"{head} — {nxt} {b:%H:%M}"


def _previous_match_day_recap(
    days: list[list[hltv.ScheduledMatch]],
    target_index: int,
    now_ms: float,
) -> tuple[list[hltv.ScheduledMatch], str | None]:
    """取目标比赛日紧邻的上一段已结束赛果,供日程卡顶部 recap 使用。

    比赛日按时间空档聚类,不能按自然日取“昨天”:跨午夜的场次仍属于同一段。
    只有前一比赛日仍足够新鲜且确实有已结束比赛时才返回。
    """
    if target_index <= 0 or target_index >= len(days):
        return [], None
    prev = days[target_index - 1]
    finished = [m for m in prev if m.status == "finished"]
    if not finished:
        return [], None
    latest_ms = max(m.start_unix for m in finished)
    if now_ms - latest_ms > cfg.cs2_recap_max_age_hours * 3600_000:
        return [], None
    return finished, f"上个比赛日 · {_match_day_span_text(prev)}"


async def _handle_schedule(team_filter: str | None = None) -> None:
    html = await fetcher.get_html(
        hltv.URL_MATCHES,
        wait_selector=".match",
        max_age=cfg.cs2_cache_matches_ttl,
        stale_age=cfg.cs2_stale_matches,
        priority="user",
    )
    if not html:
        await cs2.finish("抓 /matches 失败(可能被 Cloudflare 挡),稍后再试")
    wl = store.whitelist_event_ids()
    excl = set(cfg.cs2_force_exclude_events)
    now_ms = time.time() * 1000
    # 待开始取全部(不再截到今天 23:59)——比赛日由聚类切,不由日历日切。
    # 过滤未定对阵(队名为空,如未抽签的后续轮),避免"待定 vs 待定"占位。
    mtree = hltv.tree(html)  # 建一次树,待开始 + 直播两个解析器复用
    ups = [
        m
        for m in hltv.parse_upcoming_matches(mtree)
        if m.event_id and m.event_id in wl and m.event_id not in excl and m.team1 and m.team2
    ]
    lives = _live_schedule_rows(mtree, wl, excl)

    fins: list[hltv.ScheduledMatch] = []
    rhtml = await fetcher.get_html(
        hltv.URL_RESULTS,
        wait_selector=".result-con",
        max_age=cfg.cs2_cache_results_ttl,
        stale_age=cfg.cs2_stale_results,
        priority="user",
    )
    if rhtml:
        # 回看窗口要够长,才能让"上一比赛日"整段(含跨午夜那半截)进入聚类
        lookback = now_ms - (cfg.cs2_recap_max_age_hours + 24) * 3600_000
        fins = _finished_schedule_rows(rhtml, lookback)
    else:
        logger.warning("[cs2] /results 抓取失败,日程卡降级为不含已结束比赛")

    if team_filter:
        ups = [
            m
            for m in ups
            if names.team_matches_filter(team_filter, m.team1)
            or names.team_matches_filter(team_filter, m.team2)
        ]
        lives = [
            m
            for m in lives
            if names.team_matches_filter(team_filter, m.team1)
            or names.team_matches_filter(team_filter, m.team2)
        ]
        fins = [
            m
            for m in fins
            if names.team_matches_filter(team_filter, m.team1)
            or names.team_matches_filter(team_filter, m.team2)
        ]

    days = _cluster_match_days(fins + ups)
    if not days and not lives:
        if team_filter:
            await cs2.finish(f"近期没有找到「{team_filter}」的比赛 🌙")
        await cs2.finish("近期没有关注赛事的比赛 🌙")

    tail = cfg.cs2_match_day_tail_hours * 3600_000
    # 「本比赛日」必须还有没打完的事:未开赛的场次,或正在直播的场次。只剩已结束的说明这一晚
    # 收工了,应当翻页到下一比赛日(旧战报走 recap 折叠附在上方)。
    # 坑:tail 是从最后一行的 start_unix 起算,而已结束行的 start_unix 其实是 /results 的
    # **结束**时间(见 _cluster_match_days),等于末场打完后还要再占 tail 小时;凌晨 4:28 打完
    # 的一晚到 7:28 都算"本比赛日",于是 5:20 查 /cs2 日程 只能看到昨晚战报,当晚 18:00 的
    # 排期被压在下一段里(用户报的 bug)。
    cur = next(
        (
            i
            for i, d in enumerate(days)
            if d[0].start_unix <= now_ms <= d[-1].start_unix + tail
            and (lives or any(m.status != "finished" for m in d))
        ),
        None,
    )
    if cur is None and lives and days:
        # 有直播 = 比赛日必然在进行中(直播行没时间戳,聚类看不到它);挂到时间上最近的一段
        cur = min(
            range(len(days)),
            key=lambda i: min(
                abs(days[i][0].start_unix - now_ms), abs(days[i][-1].start_unix - now_ms)
            ),
        )

    recap: list[hltv.ScheduledMatch] = []
    recap_label = None
    if not days:  # 只有直播、拿不到任何带时间戳的场次
        day, title = [], "本比赛日"
        target_index = None
    elif cur is not None:
        day, title = days[cur], "本比赛日"
        target_index = cur
    else:
        nxt = next((i for i, d in enumerate(days) if d[0].start_unix > now_ms), None)
        if nxt is None:  # 只剩过去的比赛日 → 直接展示最后一段战报
            day, title = days[-1], "上个比赛日"
            target_index = len(days) - 1
        else:
            day, title = days[nxt], "下个比赛日"
            target_index = nxt
    if target_index is not None:
        recap, recap_label = _previous_match_day_recap(days, target_index, now_ms)

    rows = day + lives
    subtitle = _match_day_span_text(day) if day else None
    if team_filter:
        title = f"{team_filter} · {title}"

    # 赛事 + 两队队标(全取自列表页卡片,通常已缓存;缺的后台补,当次用首字母兜底,不阻塞出图)
    need, seen = [], set()
    for m in rows + recap:
        for u in (m.event_logo, m.team1_logo, m.team2_logo):
            if u and u not in seen and not store.has_logo(u):
                need.append(u)
                seen.add(u)
    if need:
        fetcher.spawn_logos(hltv.URL_MATCHES, need, priority="warm")
    try:
        png = await card.render_schedule_card(
            rows,
            _now(),
            title=title,
            subtitle=subtitle,
            recap=recap,
            recap_label=recap_label,
            vrs=vrs_ranks_for_card(),
        )
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 日程卡渲染失败: {e}")
        await cs2.finish("渲染失败，请稍后再试")
    await cs2.finish(png)


def _wl_id_for_result(rm: hltv.ScheduledMatch) -> str | None:
    """/results 行没有 event_id,靠 href 赛事 slug 后缀 / 赛事名映射回白名单 id。"""
    path = rm.url.rstrip("/")
    for eid, v in store.whitelist_view().items():
        slug = v.get("slug", "")
        if slug and path.endswith(slug):
            return eid
        if v.get("name") and rm.event_name.lower() == v["name"].lower():
            return eid
    return None


async def _ongoing_event_ids(*, priority: FetchPriority = "user") -> set[str]:
    """当前正在进行的顶级赛事 id。两个来源取并集(均与白名单取交、排除 force_exclude):

    1. HLTV /events 页 #FEATURED 区块 —— HLTV 亲自标注的进行中大赛,整届进行期间都算、
       今天轮空也算(比"今天有比赛"更贴合"正在进行")。
    2. 距首个比赛日 ≤ cs2_ongoing_lead_days 天且尚未结束的即将开赛赛事 —— #FEATURED 只在
       真正开赛后才挂上,故赛前那几天靠这条,让 /cs2 赛程 能提前查到(如开赛前 3 天的
       BLAST Bounty)。用 .big-event 卡的赛事起止时间(parse_events)判定。

    读每日缓存的 /events(几乎总是缓存命中,不额外打 HLTV)。见记忆 hltv-scraping-notes。"""
    wl = store.whitelist_event_ids()
    if not wl:
        logger.info("[cs2] 顶赛事白名单为空,先刷新一次再判定正在进行赛事")
        await refresh_whitelist()
        wl = store.whitelist_event_ids()

    html = await fetcher.get_html(
        hltv.URL_EVENTS,
        wait_selector="#FEATURED, .events-month",
        max_age=cfg.cs2_cache_events_ttl,
        stale_age=cfg.cs2_stale_events,
        priority=priority,
    )
    if not html:
        logger.warning("[cs2] 判定正在进行赛事时抓 /events 失败,暂视为无进行中赛事")
        return set()
    excl = set(cfg.cs2_force_exclude_events)
    etree = hltv.tree(html)  # 建一次树,#FEATURED 与赛事列表两个解析器复用
    ids = {eid for eid in hltv.featured_event_ids(etree) if eid in wl and eid not in excl}
    # 即将开赛(距首个比赛日 ≤ N 天、且未结束)的赛事也计入
    now_ms = time.time() * 1000
    lead_ms = cfg.cs2_ongoing_lead_days * 86_400_000
    today_start_ms = (
        datetime.now(CN).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    for e in hltv.parse_events(etree):
        if e.id not in wl or e.id in excl or not e.start_unix:
            continue
        if e.start_unix <= now_ms + lead_ms and (e.end_unix or e.start_unix) >= today_start_ms:
            ids.add(e.id)
    return ids


async def _active_whitelist_events(*, priority: FetchPriority = "user") -> list[str]:
    """今天有比赛(直播/待开始/已结束)的白名单赛事 id,按今日比赛数降序。

    仅用于给"正在进行"的赛事排序(直播/今日比赛多的排前面);是否"正在进行"由
    _ongoing_event_ids()(#FEATURED)判定。复用已缓存的 /matches + /results,不额外打 HLTV。"""
    from collections import Counter

    wl = store.whitelist_event_ids()
    excl = set(cfg.cs2_force_exclude_events)
    cnt: Counter = Counter()
    # 仅复用本地已缓存的 /matches 与 /results,绝不阻塞在线网络
    mhtml = store.cache_get(hltv.URL_MATCHES, cfg.cs2_stale_matches) or store.cache_get(
        hltv.URL_MATCHES, 86400 * 7
    )
    if mhtml:
        day_end = datetime.now(CN).replace(hour=23, minute=59, second=59, microsecond=0)
        end_ms = day_end.timestamp() * 1000
        mt = hltv.tree(mhtml)  # 建一次树,两个解析器复用
        for m in hltv.parse_upcoming_matches(mt):
            if m.event_id in wl and m.event_id not in excl and m.start_unix <= end_ms:
                cnt[m.event_id] += 1
        for lm in hltv.parse_live_matches(mt):
            if lm.event_id in wl and lm.event_id not in excl:
                cnt[lm.event_id] += 2  # 直播权重高些,优先展示
    rhtml = store.cache_get(hltv.URL_RESULTS, cfg.cs2_stale_results) or store.cache_get(
        hltv.URL_RESULTS, 86400 * 7
    )
    if rhtml:
        start_ms = (
            datetime.now(CN).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
        )
        for rm in _finished_schedule_rows(rhtml, start_ms):
            eid = _wl_id_for_result(rm)
            if eid and eid not in excl:
                cnt[eid] += 1
    return [eid for eid, _ in cnt.most_common()]


async def _bracket_fallback(eid: str, name: str) -> None:
    """无结构化赛程(纯循环赛联赛等)时兜底:抓该赛事的比赛子页 + 结果,按日程卡呈现。"""
    rows: list[hltv.ScheduledMatch] = []
    mhtml = await fetcher.get_html(
        f"{hltv.BASE}/events/{eid}/matches",
        wait_selector=".match",
        max_age=cfg.cs2_cache_event_page_ttl,
        stale_age=cfg.cs2_stale_event_page,
        priority="user",
    )
    if mhtml:
        # 只留双方都已确定的真实比赛;赛事 matches 子页里未定对阵是带 match-id + 未来时间的
        # 空占位(队名为空),不过滤会渲染成一堆"待定 vs 待定"。子页行 event_id 为空,故不能
        # 套 _handle_schedule 的赛事过滤,只按"两队都有"判真实。
        mt = hltv.tree(mhtml)  # 建一次树,两个解析器复用
        rows += [m for m in hltv.parse_upcoming_matches(mt) if m.team1 and m.team2]
        for lm in hltv.parse_live_matches(mt):
            if not (lm.team1 and lm.team2):
                continue
            sm = hltv.ScheduledMatch(
                lm.match_id,
                lm.event_id,
                lm.event_name,
                lm.event_logo,
                lm.team1,
                lm.team2,
                0,
                "",
                lm.team1_logo,
                lm.team2_logo,
                status="live",
                url=lm.url,
            )
            d = _cached_match(lm.url, lm.match_id)  # 进行中的 BO3/BO5:补上目前大比分
            if d:
                sm.best_of = f"bo{d.best_of}"
                if d.best_of > 1:
                    sm.score1, sm.score2 = d.series1, d.series2
            rows.append(sm)
    rhtml = await fetcher.get_html(
        f"{hltv.URL_RESULTS}?event={eid}",
        wait_selector=".result-con",
        max_age=cfg.cs2_cache_results_ttl,
        stale_age=cfg.cs2_stale_results,
        priority="user",
    )
    if rhtml:
        rows += hltv.parse_results(rhtml)
    if not rows:
        await cs2.finish(f"「{name}」暂无可展示的赛程")
    need, seen = [], set()
    for m in rows:
        for u in (m.event_logo, m.team1_logo, m.team2_logo):
            if u and u not in seen and not store.has_logo(u):
                need.append(u)
                seen.add(u)
    if need:
        fetcher.spawn_logos(hltv.URL_MATCHES, need, priority="warm")
    try:
        png = await card.render_schedule_card(
            rows, _now(), title=name, subtitle="全部比赛", vrs=vrs_ranks_for_card()
        )
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 赛程兜底渲染失败: {e}")
        await cs2.finish("渲染失败，请稍后再试")
    await cs2.finish(png)


def _fill_live_series_scores(sched: hltv.EventSchedule, live_urls: dict[str, str]) -> None:
    """给赛程卡里**进行中**的对阵补上目前大比分(BO3/BO5 已打完的小场)。

    赛事页的 bracket/瑞士轮 JSON 只在系列赛结束后才带 matchScore,所以直播中的对阵原本
    只能标「LIVE」。但直播追踪已经把比赛页缓存在本地(见 _cached_match),这里直接读缓存
    补分,零额外请求。比赛页 URL 优先取 /matches 直播行的(与追踪写缓存时用的键一致),
    赛事页 JSON 里的 matchPageURL 作兜底。
    """
    for mu in _iter_matchups(sched):
        if not mu.live:
            continue
        d = _cached_match(live_urls.get(mu.match_id or "") or mu.url, mu.match_id or "")
        if not d:
            continue
        if not mu.best_of:
            mu.best_of = d.best_of
        if d.best_of > 1:  # bo1 无大场概念,别渲染出 0:0
            mu.score1, mu.score2 = d.series1, d.series2


def _iter_matchups(sched: hltv.EventSchedule):
    """赛程结构里的全部对阵(瑞士轮各战绩池 + 各棵对阵树的各轮)。"""
    if sched.swiss:
        for col in sched.swiss.columns:
            for cell in col.cells:
                yield from cell.matchups
    for b in sched.brackets:
        for rnd in b.all_rounds():
            yield from rnd.matchups


_INFLIGHT_SCHEDULES: dict[str, asyncio.Future[bytes]] = {}


async def _recent_finished_event_id(*, priority: FetchPriority = "user") -> str | None:
    """无正在进行的顶级赛事时,从 /results 找最近刚结束(最新产生赛果)的一届白名单赛事 id。"""
    wl = store.whitelist_view()
    if not wl:
        return None
    excl = set(cfg.cs2_force_exclude_events)
    rhtml = (
        store.cache_get(hltv.URL_RESULTS, cfg.cs2_stale_results)
        or store.cache_get(hltv.URL_RESULTS, 86400 * 7)
    )
    if not rhtml:
        rhtml = await fetcher.get_html(
            hltv.URL_RESULTS,
            wait_selector=".result-con",
            max_age=cfg.cs2_cache_results_ttl,
            stale_age=cfg.cs2_stale_results,
            priority=priority,
        )
    if rhtml:
        for rm in hltv.parse_results(rhtml):
            eid = _wl_id_for_result(rm)
            if eid and eid in wl and eid not in excl:
                return eid
    return None


async def _handle_bracket(arg: str | None) -> None:
    wl = store.whitelist_view()
    ongoing = await _ongoing_event_ids()  # 优先在"正在进行(#FEATURED)"的赛事里选/匹配
    excl = set(cfg.cs2_force_exclude_events)
    # 1) 确定目标赛事
    if arg:
        al = arg.lower().strip()
        ongoing_pool = {eid: v for eid, v in wl.items() if eid in ongoing}
        all_pool = {eid: v for eid, v in wl.items() if eid not in excl}

        def _match_pool(pool: dict[str, dict]) -> list[tuple[str, dict]]:
            # 精确匹配(id / slug / 名称)优先;否则按子串,但要求 ≥2 字符,避免单字乱撞
            exact = [
                (eid, v)
                for eid, v in pool.items()
                if al == eid
                or al == (v.get("slug") or "").lower()
                or al == (v.get("name") or "").lower()
            ]
            if exact:
                return exact
            if len(al) >= 2:
                return [
                    (eid, v)
                    for eid, v in pool.items()
                    if al in (v.get("slug") or "").lower() or al in (v.get("name") or "").lower()
                ]
            return []

        matches = _match_pool(ongoing_pool) or _match_pool(all_pool)
        if not matches:
            if ongoing:
                names = "、".join((wl.get(e, {}).get("name") or e) for e in ongoing)
                await cs2.finish(
                    f"「{arg}」不在当前正在进行的赛事里。\n"
                    f"正在进行:{names}。想看未来赛程用 /cs2 赛事。"
                )
            await cs2.finish("当前没有正在进行的顶级赛事 🌙\n想看未来赛程可用 /cs2 赛事。")
        if len(matches) > 1:
            # 若命中的多个条目属于同一届 Major 的不同赛段（如 Stage 2 与主赛 Stage 3 & Playoffs），
            # 视为同一总赛事，自动选中当前最活跃赛段，不再报错让用户重输
            major_keys = {
                hltv.major_base_key(v.get("name", ""), v.get("slug", ""))
                for _, v in matches
            }
            if len(major_keys) == 1 and next(iter(major_keys)) is not None:
                active = await _active_whitelist_events()
                active_rank = {aeid: idx for idx, aeid in enumerate(active)}
                matches.sort(
                    key=lambda item: (
                        0 if item[0] in active_rank else 1,
                        active_rank.get(item[0], 999),
                        0 if item[0] in ongoing else 1,
                        -(
                            (
                                hltv.parse_major_stage_info(
                                    item[1].get("name", ""), item[1].get("slug", "")
                                )
                                or {}
                            ).get("stage_order", 4)
                        ),
                    )
                )
            else:
                # 都在进行中,子串仍撞多个 → 让用户写具体些
                names = "、".join(v.get("name", "") for _, v in matches[:6])
                await cs2.finish(f"「{arg}」匹配到多个赛事:{names}。请写得更具体。")
        eid, v = matches[0]
        slug, name = v.get("slug", ""), v.get("name", "")
    else:
        if not ongoing:
            recent_eid = await _recent_finished_event_id()
            if not recent_eid:
                await cs2.finish("当前没有正在进行的顶级赛事 🌙\n想看未来赛程可用 /cs2 赛事。")
            eid = recent_eid
        elif len(ongoing) == 1:
            eid = next(iter(ongoing))
        else:
            # 多届同时进行时,按今日活跃度(直播/今日比赛多)排序取最活跃的一届;
            # 今日轮空的进行中赛事排在后面但仍可选
            active = [eid for eid in await _active_whitelist_events() if eid in ongoing]
            rest = sorted(eid for eid in ongoing if eid not in active)
            eid = (active + rest)[0]
        v = wl.get(eid, {})
        slug, name = v.get("slug", ""), v.get("name", "")

    # 并发请求合并 (Single-Flight): 若该赛事当前正由前序任务抓取/渲染中，复用结果避免排队雪崩
    fut = _INFLIGHT_SCHEDULES.get(eid)
    if fut is not None and not fut.done():
        try:
            png = await asyncio.shield(fut)
            await cs2.finish(png)
        except Exception:
            pass

    loop = asyncio.get_running_loop()
    inflight_fut: asyncio.Future[bytes] = loop.create_future()
    _INFLIGHT_SCHEDULES[eid] = inflight_fut

    # 2) 抓赛事总览页 + 直播 id
    url = f"{hltv.BASE}/events/{eid}/{slug or 'x'}"
    html = await fetcher.get_html(
        url,
        wait_selector=".event-hub-title, .swiss-visual-container, .slotted-bracket-placeholder",
        max_age=cfg.cs2_cache_event_page_ttl,
        stale_age=cfg.cs2_stale_event_page,
        priority="user",
    )
    if not html:
        _INFLIGHT_SCHEDULES.pop(eid, None)
        await cs2.finish("抓取赛事页失败(可能被 Cloudflare 挡),稍后再试")
    live_ids: set[str] = set()
    mhtml = await fetcher.get_html(
        hltv.URL_MATCHES,
        wait_selector=".match",
        max_age=cfg.cs2_cache_matches_ttl,
        stale_age=cfg.cs2_stale_matches,
        priority="user",
    )
    live_urls: dict[str, str] = {}
    mtree = hltv.tree(mhtml) if mhtml else None
    if mtree is not None:
        # live_match_ids() 就是 parse_live_matches() 取个 id 集合,分开调等于把
        # /matches 白解析一遍;解析一次,两样都从这份结果里取。
        lives = hltv.parse_live_matches(mtree)
        live_ids = {lm.match_id for lm in lives if lm.match_id}
        live_urls = {lm.match_id: lm.url for lm in lives if lm.url}

    # 3) 解析赛程结构(mhtml 供淘汰赛对阵回填排期时间/BO——bracket JSON 未开赛场次缺这两项)
    try:
        sched = hltv.parse_event_schedule(html, eid, live_ids, matches_html=mtree)
    except Exception as e:  # noqa: BLE001
        _INFLIGHT_SCHEDULES.pop(eid, None)
        logger.exception(f"[cs2] 赛程解析失败: {e}")
        await cs2.finish("解析赛事页失败(HLTV 页面结构可能有变),稍后再试")
    _fill_live_series_scores(sched, live_urls)
    if not sched.name:
        sched.name = name
    if not sched.has_structure():
        _INFLIGHT_SCHEDULES.pop(eid, None)
        await _bracket_fallback(eid, sched.name or name)

    # 4) 补齐 logo(赛事 logo + 各队队标,多数已缓存):缺的后台补,当次用首字母兜底,不阻塞出图
    need = [u for u in sched.logo_urls() if not store.has_logo(u)]
    if need:
        fetcher.spawn_logos(url, need, priority="warm")

    # 5) 渲染
    try:
        png = await card.render_event_schedule_card(sched, _now(), vrs=vrs_ranks_for_card())
        if not inflight_fut.done():
            inflight_fut.set_result(png)
    except Exception as e:  # noqa: BLE001
        if not inflight_fut.done():
            inflight_fut.set_exception(e)
        logger.exception(f"[cs2] 赛程卡渲染失败: {e}")
        await cs2.finish("渲染失败，请稍后再试")
    finally:
        _INFLIGHT_SCHEDULES.pop(eid, None)
    await cs2.finish(png)


async def _handle_test(arg: str | None) -> None:
    if arg and arg.strip() in ("晨报", "morning", "早报"):
        await cs2.send("正在生成每日晨报测试卡片…")
        png = await _render_morning_report_card_data()
        if not png:
            await cs2.finish("每日晨报渲染失败，请检查 HLTV 网络或日志")
        await cs2.finish(png)

    # 确定要测试的比赛 URL
    url = hltv_match_url(arg) if arg else None
    if arg and not url:
        await cs2.finish("只接受 HLTV 比赛 ID，或 https://www.hltv.org/matches/... 链接")
    if not url:
        # 没给参数:找一场白名单里的直播(3 分钟内的缓存足够新)
        html = await fetcher.get_html(
            hltv.URL_MATCHES,
            wait_selector=".match",
            max_age=cfg.cs2_cache_matches_ttl,
            priority="user",
        )
        if not html:
            await cs2.finish("抓 /matches 失败(可能被 Cloudflare 挡),稍后再试")
        wl = store.whitelist_event_ids()
        live_all = hltv.parse_live_matches(html)
        live_wl = [lm for lm in live_all if lm.event_id and lm.event_id in wl]
        pick = live_wl or live_all  # 优先白名单直播,没有就拿任意直播方便测试
        if not pick:
            await cs2.finish(
                "当前 HLTV 没有正在直播的比赛。可带比赛 ID/URL 测试,例:/cs2 测试 2395449"
            )
        url = pick[0].url

    match_html = await fetcher.get_html(url, wait_selector=".mapholder", priority="user")
    if not match_html:
        await cs2.finish("抓比赛页失败,稍后再试")
    match = hltv.parse_match(match_html, url)
    note_match_vrs(match)
    await ensure_logos(match)
    finished = [i for i, m in enumerate(match.maps) if m.finished]
    if not finished:
        await cs2.finish(f"{match.team1} vs {match.team2}:还没有打完的图")
    try:
        png = await card.render_map_card(match, finished[-1], f"{_now()} 北京时间(测试)")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[cs2] 测试渲染失败: {e}")
        await cs2.finish("渲染失败，请稍后再试")
    await cs2.finish(png)


class Cs2ResultsPlugin(Star):
    """AstrBot entry point for the migrated CS2 results bot."""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.astrbot_config = config

    async def initialize(self) -> None:
        global cfg, fetcher, delivery_worker, bot_context
        global group_origin_resolver, user_origin_resolver, admin_ids

        bot_context = self.context
        group_origin_resolver = self._resolve_group_origin
        user_origin_resolver = self._resolve_user_origin
        cfg = Config.model_validate(dict(self.astrbot_config))
        raw_admin_ids = self.context.get_config().get("admins_id", []) or []
        admin_ids = {str(item) for item in raw_admin_ids}

        fetcher = Fetcher(cfg)
        delivery_worker = DeliveryWorker(
            cfg,
            context=self.context,
            origin_resolver=self._resolve_group_origin,
        )
        card.bind_html_renderer(self._html_render)
        await startup()
        logger.info("[cs2] AstrBot 适配层已初始化")

    async def terminate(self) -> None:
        global group_origin_resolver, user_origin_resolver
        card.bind_html_renderer(None)
        group_origin_resolver = None
        user_origin_resolver = None
        await shutdown()
        logger.info("[cs2] AstrBot 适配层已停止")

    async def _html_render(self, html: str) -> Any:
        """Render locally first; fall back to AstrBot's t2i service."""
        renderer = globals().get("fetcher")
        if renderer is not None:
            try:
                png = await renderer.render_html(html)
                if png.startswith(b"\x89PNG\r\n\x1a\n"):
                    return png
                logger.warning("[cs2] 本地渲染返回非 PNG 数据,回退远程 t2i")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[cs2] 本地渲染失败({exc}),回退远程 t2i")
        try:
            return await asyncio.wait_for(
                self.html_render(
                    html,
                    {},
                    return_url=False,
                    options={"type": "png", "full_page": True, "scale": "device"},
                ),
                timeout=60,
            )
        except asyncio.TimeoutError:
            logger.warning("[cs2] 远程 t2i 渲染超时(60s),放弃本次渲染")
            raise RuntimeError("remote t2i render timed out") from None

    def _resolve_group_origin(self, group_id: int) -> str | None:
        """Return a proactive-send session for a subscribed QQ group."""
        origin = store.get_group_origin(group_id)
        if origin:
            return origin
        for platform in self.context.platform_manager.platform_insts:
            meta = platform.meta()
            if meta.name == "aiocqhttp":
                return f"{meta.id}:GroupMessage:{group_id}"
        return None

    def _resolve_user_origin(self, user_id: int) -> str | None:
        """Return a proactive-send session for an AstrBot administrator."""
        origin = store.get_user_origin(user_id)
        if origin:
            return origin
        for platform in self.context.platform_manager.platform_insts:
            meta = platform.meta()
            if meta.name == "aiocqhttp":
                return f"{meta.id}:FriendMessage:{user_id}"
        return None

    @staticmethod
    async def _resolve_member_role(event: AstrMessageEvent) -> str | None:
        """Resolve QQ owner/admin roles that aiocqhttp does not expose on the event."""
        try:
            group = await event.get_group()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[cs2] 获取群成员权限失败: %s", exc)
            return None
        if group is None:
            return None
        sender_id = str(event.get_sender_id())
        if str(getattr(group, "group_owner", "") or "") == sender_id:
            return "owner"
        admins = getattr(group, "group_admins", None) or []
        if sender_id in {str(item) for item in admins}:
            return "admin"
        return "member"

    @staticmethod
    def _parse_cs2_args(event: AstrMessageEvent) -> str:
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)
        if parts and parts[0].lstrip("/").casefold() == "cs2":
            return parts[1].strip() if len(parts) > 1 else ""
        return text

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def remember_origins(self, event: AstrMessageEvent) -> None:
        """Remember platform sessions needed for proactive outbox delivery."""
        group_id = event.get_group_id()
        if group_id:
            try:
                gid = int(group_id)
                if gid in target_groups() or store.get_group_origin(gid) is None:
                    store.set_group_origin(gid, event.unified_msg_origin)
            except (TypeError, ValueError):
                logger.debug("[cs2] 无法解析群号: %s", group_id)

        if not group_id and str(event.get_sender_id()) in admin_ids:
            try:
                store.set_user_origin(int(event.get_sender_id()), event.unified_msg_origin)
            except (TypeError, ValueError):
                logger.debug("[cs2] 无法解析管理员 QQ: %s", event.get_sender_id())

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_onebot_notice(self, event: AstrMessageEvent) -> None:
        """Handle group leave and mute notices from NapCat/OneBot v11."""
        raw = getattr(event.message_obj, "raw_message", None)
        if not raw or raw.get("post_type") != "notice":
            return

        notice_type = str(raw.get("notice_type") or "")
        sub_type = str(raw.get("sub_type") or "")
        try:
            group_id = int(raw.get("group_id") or event.get_group_id() or 0)
            user_id = int(raw.get("user_id") or 0)
            self_id = int(raw.get("self_id") or event.get_self_id() or 0)
        except (TypeError, ValueError):
            group_id = 0
            user_id = 0
            self_id = 0
        if group_id <= 0:
            return

        if notice_type == "group_decrease":
            if self_id and user_id == self_id:
                drop_unreachable_subscription(
                    group_id,
                    reason=f"机器人离群 notice sub_type={sub_type}",
                )
                return
            try:
                removed = store.prune_user_targets(group_id, user_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[cs2] 清理退群成员订阅失败 group={group_id} qq={user_id}: {exc}"
                )
                return
            if removed:
                logger.info(
                    f"[cs2] 成员 {user_id} 退群 {group_id},清理 {removed} 条订阅"
                )
            return

        if notice_type != "group_ban":
            return
        if user_id not in (0, self_id):
            return
        worker = globals().get("delivery_worker")
        if worker is None:
            return
        scope = "全员禁言" if user_id == 0 else "机器人被禁言"
        if sub_type == "lift_ban":
            if worker.clear_group_mute(group_id):
                logger.info(f"[cs2] 群 {group_id} 已解除{scope},恢复投递")
            return
        if sub_type == "ban":
            try:
                duration = int(raw.get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0
            worker.note_group_muted(group_id, seconds=duration)

    async def _run_llm_tool_command(
        self,
        event: AstrMessageEvent,
        raw: str,
        summary: str,
    ) -> str:
        if not cfg.cs2_llm_tools_enabled:
            return "CS2 查询工具当前已关闭。"
        used = int(event.get_extra("cs2_llm_tool_calls", 0) or 0)
        if used >= cfg.cs2_llm_tool_max_image_calls:
            return "本次对话已达到 CS2 查询图片数量上限。"

        event.set_extra("cs2_llm_tool_call", True)
        event.set_extra("cs2_llm_tool_calls", used + 1)
        ctx = _CommandContext(event, stop_event=False)
        token = _CURRENT_COMMAND.set(ctx)
        try:
            await handle_cs2(_LegacyEvent(event), raw)
        except _CommandFinished:
            return summary
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.llm] 工具调用失败: %s", exc)
            return "CS2 查询失败，请稍后重试。"
        finally:
            event.set_extra("cs2_llm_tool_call", False)
            _CURRENT_COMMAND.reset(token)
        return summary

    @filter.llm_tool(name="query_cs2_events")
    async def query_cs2_events(
        self,
        event: AstrMessageEvent,
        **_kwargs: Any,
    ) -> str:
        """查询 HLTV 未来三个月的 CS2 顶级赛事、赛事时间和地点。"""
        return await self._run_llm_tool_command(
            event,
            "赛事",
            "已发送 CS2 顶级赛事卡片。",
        )

    @filter.llm_tool(name="query_cs2_schedule")
    async def query_cs2_schedule(
        self,
        event: AstrMessageEvent,
        **_kwargs: Any,
    ) -> str:
        """查询当前或下一个比赛日的 CS2 比赛、比分、直播和赛果。"""
        return await self._run_llm_tool_command(
            event,
            "日程",
            "已发送 CS2 比赛日日程卡片。",
        )

    @filter.llm_tool(name="query_cs2_bracket")
    async def query_cs2_bracket(
        self,
        event: AstrMessageEvent,
        event_name: str = "",
        **_kwargs: Any,
    ) -> str:
        """查询正在进行的 CS2 赛事完整赛程。

        Args:
            event_name(string): 赛事名称，可为空；为空时自动选择当前赛事。
        """
        raw = f"赛程 {event_name}".strip()
        return await self._run_llm_tool_command(
            event,
            raw,
            f"已发送 CS2 赛程卡片{f'：{event_name}' if event_name else ''}。",
        )

    @filter.llm_tool(name="query_cs2_news")
    async def query_cs2_news(
        self,
        event: AstrMessageEvent,
        **_kwargs: Any,
    ) -> str:
        """查询最新一条 HLTV CS2 RSS 资讯。"""
        return await self._run_llm_tool_command(
            event,
            "资讯",
            "已发送最新 HLTV CS2 资讯卡片。",
        )

    @filter.llm_tool(name="query_cs2_match_status")
    async def query_cs2_match_status(
        self,
        event: AstrMessageEvent,
        team: str = "",
        **_kwargs: Any,
    ) -> str:
        """查询指定 CS2 战队近期比赛、当前比分和赛果。

        Args:
            team(string): 战队名称，例如 FaZe、Vitality、TYLOO。
        """
        team = team.strip()
        if not team:
            return "请提供要查询的 CS2 战队名称。"
        return await self._run_llm_tool_command(
            event,
            f"战况 {team}".strip(),
            f"已发送 {team} 的比赛状态卡片。",
        )

    @filter.llm_tool(name="query_cs2_ranking")
    async def query_cs2_ranking(
        self,
        event: AstrMessageEvent,
        source: str = "vrs",
        **_kwargs: Any,
    ) -> str:
        """查询 CS2 战队世界排名榜单卡片（TOP 20）。

        Args:
            source(string): 排名体系，可选 vrs（Valve VRS 区域排名榜，默认）或 hltv（HLTV 积分榜）。
        """
        source = source.strip().lower() or "vrs"
        return await self._run_llm_tool_command(
            event,
            f"排名 {source}".strip(),
            f"已发送 CS2 战队世界排名卡片（{source.upper()} 榜单）。",
        )

    @filter.llm_tool(name="query_cs2_h2h")
    async def query_cs2_h2h(
        self,
        event: AstrMessageEvent,
        team1: str = "",
        team2: str = "",
        **_kwargs: Any,
    ) -> str:
        """查询两支 CS2 战队的历史交手战绩 (Head-to-Head / H2H)。

        Args:
            team1(string): 战队A名称，例如 FaZe、Vitality。
            team2(string): 战队B名称，例如 Spirit、NaVi。
        """
        team1 = team1.strip()
        team2 = team2.strip()
        if not team1 or not team2:
            return "请提供两支对阵战队的名称。"
        raw = f"交手 {team1} vs {team2}".strip()
        return await self._run_llm_tool_command(
            event,
            raw,
            f"已发送 {team1} vs {team2} 的历史交手卡片。",
        )

    @filter.llm_tool(name="query_cs2_player")
    async def query_cs2_player(
        self,
        event: AstrMessageEvent,
        player: str = "",
        **_kwargs: Any,
    ) -> str:
        """查询指定 CS2 选手的个人详情、近期 Rating / K/D 数据、角色分与 Major 荣誉。

        Args:
            player(string): 选手昵称或常用外号，例如 donk、ZywOo、载物、s1mple、m0NESY。
        """
        player = (
            player
            or str(_kwargs.get("name") or _kwargs.get("player_name") or "")
        ).strip()
        if not player:
            return "请提供要查询的 CS2 选手名称。"
        return await self._run_llm_tool_command(
            event,
            f"选手 {player}".strip(),
            f"已发送选手 {player} 的详情卡片。",
        )

    @filter.llm_tool(name="query_cs2_player_compare")
    async def query_cs2_player_compare(
        self,
        event: AstrMessageEvent,
        player1: str = "",
        player2: str = "",
        player3: str = "",
        **_kwargs: Any,
    ) -> str:
        """同屏对比 2~3 名 CS2 选手的六维能力雷达图（Firepower/Entrying/Trading/Opening/Closing/Sniping）、Rating 3.0、ADR、KAST、K/D、大赛荣誉与近期战绩。当用户询问多名选手谁更强、对比两名或三名选手数据或能力 PK 时优先调用。

        Args:
            player1(string): 选手A昵称或常用外号，例如 ZywOo、载物、donk、m0NESY、s1mple。
            player2(string): 选手B昵称或常用外号，例如 donk、m0NESY、小孩、NiKo。
            player3(string): 可选，选手C昵称或常用外号（当用户同时对比 3 名选手如“ZywOo、donk、m0NESY 谁更强”时传入，仅对比 2 人时留空）。
        """
        p1 = (
            player1
            or str(_kwargs.get("player_a") or _kwargs.get("p1") or "")
        ).strip()
        p2 = (
            player2
            or str(_kwargs.get("player_b") or _kwargs.get("p2") or "")
        ).strip()
        p3 = (
            player3
            or str(_kwargs.get("player_c") or _kwargs.get("p3") or "")
        ).strip()
        raw_players = [x for x in (p1, p2, p3) if x]
        if len(raw_players) < 2 and isinstance(_kwargs.get("players"), (list, tuple)):
            raw_players = [str(x).strip() for x in _kwargs["players"] if str(x).strip()]
        if len(raw_players) < 2:
            return "请至少提供两名要对比的 CS2 选手名称。"
        raw_players = raw_players[:3]
        joined = " vs ".join(raw_players)
        return await self._run_llm_tool_command(
            event,
            f"对比 {joined}".strip(),
            f"已发送 {joined} 的选手数据对比卡片。",
        )

    @filter.llm_tool(name="query_cs2_team")
    async def query_cs2_team(
        self,
        event: AstrMessageEvent,
        team: str = "",
        **_kwargs: Any,
    ) -> str:
        """查询指定 CS2 战队的详情、当前阵容名单、教练、世界排名与 VRS 排名及近期战绩。

        Args:
            team(string): 战队名称或常用别名，例如 Vitality、小蜜蜂、Spirit、绿龙、FaZe、NAVI。
        """
        team = (
            team
            or str(_kwargs.get("name") or _kwargs.get("team_name") or "")
        ).strip()
        if not team:
            return "请提供要查询的 CS2 战队名称。"
        return await self._run_llm_tool_command(
            event,
            f"战队 {team}".strip(),
            f"已发送战队 {team} 的详情卡片。",
        )

    @staticmethod
    def _matches_cs2_llm_intent(text: str) -> bool:
        text = (text or "").casefold()
        if not text:
            return False
        if re.search(
            r"cs2|hltv|vrs|major|rating|adr|kast|比赛|赛程|战况|赛况|比分|赛果|战队|选手|阵容|资讯|排名|排行|rank|交手|h2h|晨报|六维",
            text,
        ):
            return True
        if not re.search(
            r"数据|战绩|状态|名单|队员|教练|荣誉|mvp|top|k/?d|近期|最近|现在|目前|哪个队|哪支队|什么队|查|看|对比|比较|pk|vs|谁更强|谁强|谁厉害|哪个强|哪个更强|谁猛|差距",
            text,
        ):
            return False
        for alias in (*names.TEAM_ALIASES, *names.PLAYER_ALIASES):
            if len(alias) < 2:
                continue
            if alias.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", text):
                    return True
            elif alias in text:
                return True
        return False

    @filter.on_llm_request()
    async def add_cs2_llm_tool_hint(self, event: AstrMessageEvent, req: Any) -> None:
        if not cfg.cs2_llm_tools_enabled or not cfg.cs2_llm_tool_intent_hint:
            return
        if not self._matches_cs2_llm_intent(event.message_str or ""):
            return
        req.system_prompt = (getattr(req, "system_prompt", "") or "") + (
            "\n用户在询问 CS2/HLTV 赛事、战况、赛程、排名、交手历史、选手详情、选手对比、战队阵容或资讯。"
            "请优先调用 query_cs2_* 工具获取实时数据，不要凭记忆回答。"
        )

    @filter.command("cs2")
    async def cs2_command(self, event: AstrMessageEvent) -> None:
        """CS2 战报:赛事、日程、赛程与战队/选手订阅。"""
        raw = self._parse_cs2_args(event)
        ctx = _CommandContext(event)
        token = _CURRENT_COMMAND.set(ctx)
        try:
            role = None
            command = raw.split(maxsplit=1)[0] if raw else ""
            if command in ("订阅", "sub", "subscribe", "退订", "unsub", "unsubscribe"):
                role = await self._resolve_member_role(event)
            await handle_cs2(_LegacyEvent(event, role=role), raw)
        except _CommandFinished:
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2] 指令执行失败: %s", exc)
            try:
                await ctx.send("CS2 命令执行失败，请稍后再试")
            except Exception:  # noqa: BLE001
                pass
        finally:
            _CURRENT_COMMAND.reset(token)
