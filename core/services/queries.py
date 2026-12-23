"""v2.0 Query & Command Service (``QueryService``).

Framework-agnostic command dispatcher returning structured :class:`CommandResult`
instances:
- ZERO ``_CommandFinished(Exception)`` control-flow hacks.
- ZERO ``ContextVar`` request globals.
- ZERO module-level mutable state (all caches, single-flight futures, memo tables,
  and cooldown trackers live on the service/runtime instance).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from core.config import Config
from core.domain.errors import CommandResult, Cs2Error, FetchError, ParseError, RenderError
from core.domain.models import (
    CN_TZ,
    BracketMatch,
    EventSchedule,
    EventSummary,
    GroupMode,
    GroupSubscription,
    MatchDetail,
    PersonalTarget,
    PlayerProfile,
    ScheduledMatch,
    SearchPlayer,
    SearchTeam,
)
from core.parsers import common as common_parser
from core.parsers import events as events_parser
from core.parsers import matches as matches_parser
from core.parsers import profiles as profiles_parser
from core.rendering import (
    CardRenderer,
    render_event_schedule_card,
    render_events_card,
    render_h2h_card,
    render_help_card,
    render_map_card,
    render_morning_report_card,
    render_player_compare_card,
    render_player_profile_card,
    render_ranking_card,
    render_schedule_card,
    render_team_profile_card,
)
from core.scraper.fetcher import Fetcher
from core.scraper.gate import FetchPriority
from core.security import HLTV_BASE, hltv_match_url, validate_hhmm
from core.services import aliases as names
from core.storage import StorageBundle

logger = logging.getLogger("cs2_results.services.queries")

# Command keyword sets (all ASCII entries are lowercase; dispatch normalizes case)
TEAM_WORDS: frozenset[str] = frozenset({"战队", "队", "team", "队伍"})
PLAYER_WORDS: frozenset[str] = frozenset({"选手", "队员", "player", "选⼿"})
SUB_WORDS: frozenset[str] = frozenset({"订阅", "sub", "subscribe"})
UNSUB_WORDS: frozenset[str] = frozenset({"退订", "取消订阅", "取消", "unsub", "unsubscribe"})
CLEAR_SUB_WORDS: frozenset[str] = frozenset({"清空订阅", "全部退订", "退订全部", "取消全部订阅"})
ALL_TARGET_WORDS: frozenset[str] = frozenset({"全部", "所有", "all", "清空", "*"})
MY_SUBS_WORDS: frozenset[str] = frozenset({"我的订阅", "我的", "订阅列表", "个人订阅", "mysubs", "mine"})

# Admin-gated group subcommands (first token, lowercased) used by adapters for role pre-resolution
GROUP_ADMIN_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "订阅",
        "sub",
        "subscribe",
        "退订",
        "unsub",
        "unsubscribe",
        "取消",
        "取消订阅",
        "模式",
        "mode",
        "推送模式",
        "静音",
        "mute",
        "免打扰",
        "晨报",
        "morning",
        "早报",
        "资讯订阅",
        "资讯退订",
        "资讯取消",
        "资讯取消订阅",
        "资讯",
        "news",
    }
)

_WEEKDAYS_CN: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_LIVE_SCORE_MAX_AGE = 20 * 60
_MATCH_MEMO_MAX = 24
_COMPARE_TOTAL_BUDGET_SECONDS = 55.0
_COMPARE_PROFILE_CONCURRENCY = 3
_COMPARE_ENRICH_CONCURRENCY = 2
_MUTE_SPLIT_RE = re.compile(r"\s*[-~～—]+\s*")
_VRS_POINTS_RE = re.compile(r"(\d+)")

SpawnBgFn = Callable[[Coroutine[Any, Any, Any], str], asyncio.Task[Any]]


@dataclass(frozen=True, slots=True)
class CommandContext:
    """Framework-agnostic execution context for ``QueryService`` commands."""

    is_group: bool = False
    group_id: int = 0
    user_id: int = 0
    unified_msg_origin: str = ""
    member_role: str = "member"
    is_superuser: bool = False
    from_llm_tool: bool = False
    progress_cb: Callable[[str], Awaitable[None]] | None = None

    @property
    def can_manage_group(self) -> bool:
        """Whether caller may manage group-level push/news/settings."""
        if self.is_superuser:
            return True
        return bool(self.is_group and self.member_role in ("owner", "admin"))

    def is_admin_context(self, cfg: Config) -> bool:
        """Admin/debug commands are allowed ONLY in debug groups or superuser DM."""
        if self.is_group and self.group_id in set(cfg.cs2_debug_groups):
            return True
        return bool(self.is_superuser and not self.is_group)


def _now_text() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M")


def _fmt_bytes(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n // 1024} KB"


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    """Mark any failed single-flight Future exception retrieved so Python never warns."""
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:  # noqa: BLE001
            pass


def _format_user_targets_inline(targets: Sequence[PersonalTarget]) -> str:
    teams = [t.display for t in targets if t.kind == "team"]
    players = [t.display for t in targets if t.kind == "player"]
    segs: list[str] = []
    if teams:
        segs.append("战队[" + "、".join(teams) + "]")
    if players:
        segs.append("选手[" + "、".join(players) + "]")
    return "；".join(segs) if segs else "无"


def _target_item_matches(query: str, target: PersonalTarget) -> bool:
    if names.target_matches(query, target.display, target.kind):
        return True
    if target.kind == "team":
        return (
            names.team_key(query) == target.target_key
            or names.team_key(names.canonical_team(query)) == target.target_key
        )
    return False


def _detail_candidate_lines(kind: str, candidates: Sequence[Any]) -> str:
    if kind == "player":
        return "\n".join(
            f"· {p.nick}" + (f"({p.team})" if getattr(p, "team", None) else "")
            for p in candidates
        )
    return "\n".join(f"· {t.name}" for t in candidates)


def _parse_compare_player_queries(raw_args: str) -> list[str]:
    text = (raw_args or "").strip()
    if not text:
        return []
    if re.search(r"\s+vs\s+", text, flags=re.IGNORECASE):
        items = re.split(r"\s+vs\s+", text, flags=re.IGNORECASE)
    elif re.search(r"[、,，/]+", text):
        items = re.split(r"[、,，/]+", text)
    else:
        items = text.split()
    return [x.strip() for x in items if x.strip()]


def _iter_matchups(sched: EventSchedule) -> Iterator[BracketMatch]:
    if sched.swiss:
        for col in sched.swiss.columns:
            for rec in col.records:
                yield from rec.matchups
    for bracket in sched.brackets:
        for rnd in bracket.all_rounds():
            yield from rnd.matchups


def _match_day_span_text(day: Sequence[ScheduledMatch]) -> str:
    a = datetime.fromtimestamp(day[0].start_unix / 1000, CN_TZ)
    b = datetime.fromtimestamp(day[-1].start_unix / 1000, CN_TZ)
    head = f"{a.month}月{a.day}日 {_WEEKDAYS_CN[a.weekday()]} {a:%H:%M}"
    if a.date() == b.date():
        return head if a == b else f"{head}–{b:%H:%M}"
    nxt = "次日" if (b.date() - a.date()).days == 1 else f"{b.month}月{b.day}日"
    return f"{head} — {nxt} {b:%H:%M}"


def _wl_id_for_result(
    rm_event_id: str | None,
    rm_url: str,
    rm_event_name: str,
    wl_view: dict[str, dict[str, Any]],
) -> str | None:
    if rm_event_id and rm_event_id in wl_view:
        return rm_event_id
    path = (rm_url or "").rstrip("/")
    ev_lower = (rm_event_name or "").strip().lower()
    for eid, info in wl_view.items():
        slug = str(info.get("slug") or "")
        if slug and path.endswith(slug):
            return eid
        wname = str(info.get("name") or "").strip().lower()
        if wname and ev_lower and ev_lower == wname:
            return eid
    return None


def _parse_vrs_points_int(text: str | None) -> int | None:
    m = _VRS_POINTS_RE.search(text or "")
    return int(m.group(1)) if m else None


def _slugify_nick(nick: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", (nick or "").casefold()).strip("-") or "x"


class QueryService:
    """Handles all public & admin CS2 commands and returns structured :class:`CommandResult`."""

    def __init__(
        self,
        cfg: Config,
        storage: StorageBundle,
        fetcher: Fetcher,
        renderer: CardRenderer,
        *,
        tracker: Any | None = None,
        news: Any | None = None,
        delivery: Any | None = None,
        finale: Any | None = None,
        spawn_background: SpawnBgFn | None = None,
        cooldowns: dict[tuple[str, int], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self.storage = storage
        self.fetcher = fetcher
        self.renderer = renderer
        self.tracker = tracker
        self.news = news
        self.delivery = delivery
        self.finale = finale
        self._spawn_bg_fn = spawn_background

        # Instance-scoped mutable state (ZERO module globals)
        self._cooldowns: dict[tuple[str, int], float] = (
            cooldowns if cooldowns is not None else {}
        )
        self._inflight_schedules: dict[str, asyncio.Future[CommandResult]] = {}
        self._match_memo: OrderedDict[tuple[str, float], MatchDetail] = OrderedDict()
        self._ev_logo_bg_running = False
        self._local_bg_tasks: set[asyncio.Task[Any]] = set()

    def attach_services(
        self,
        *,
        tracker: Any | None = None,
        news: Any | None = None,
        delivery: Any | None = None,
        finale: Any | None = None,
        spawn_background: SpawnBgFn | None = None,
    ) -> None:
        if tracker is not None:
            self.tracker = tracker
        if news is not None:
            self.news = news
        if delivery is not None:
            self.delivery = delivery
        if finale is not None:
            self.finale = finale
        if spawn_background is not None:
            self._spawn_bg_fn = spawn_background

    @property
    def _logo_resolver(self) -> Callable[[str | None], str | None]:
        return self.storage.cache.logo_data_uri

    def _spawn_background(
        self,
        coro: Coroutine[Any, Any, Any],
        name: str,
    ) -> asyncio.Task[Any] | None:
        if self._spawn_bg_fn is not None:
            return self._spawn_bg_fn(coro, name)
        try:
            task = asyncio.create_task(coro, name=f"cs2:query:{name}")
        except RuntimeError:
            coro.close()
            return None
        self._local_bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._local_bg_tasks.discard(t)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except asyncio.CancelledError:
                return
            if exc is not None:
                logger.error("[cs2.queries] 后台任务 %s 异常", t.get_name(), exc_info=exc)

        task.add_done_callback(_done)
        return task

    async def shutdown(self) -> None:
        """Cancel any locally spawned query helper tasks and clear in-memory caches."""
        tasks = list(self._local_bg_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._local_bg_tasks.clear()
        self._inflight_schedules.clear()
        self._match_memo.clear()

    async def _notify_progress(self, ctx: CommandContext, message: str) -> None:
        if ctx.progress_cb is None or not message:
            return
        try:
            await ctx.progress_cb(message)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[cs2.queries] 进度提示发送失败: %s", exc)

    def _live_busy(self) -> bool:
        if self.tracker is None:
            return False
        snap_fn = getattr(self.tracker, "status_snapshot", None)
        if callable(snap_fn):
            try:
                snap = snap_fn()
                if isinstance(snap, dict):
                    return bool(snap.get("followed_count") or snap.get("followed"))
            except Exception:  # noqa: BLE001
                return False
        return bool(getattr(self.tracker, "_followed", None))

    def check_cooldown(self, ctx: CommandContext) -> int:
        """Shared per-group/per-user cooldown check (enforced for BOTH commands & LLM tools)."""
        cooldown = float(self.cfg.cs2_command_cooldown)
        if cooldown <= 0:
            return 0
        scope = ("group", ctx.group_id) if (ctx.is_group and ctx.group_id > 0) else ("user", ctx.user_id)
        now = time.monotonic()
        last = self._cooldowns.get(scope)
        if last is not None:
            left = cooldown - (now - last)
            if left > 0:
                return max(1, int(left + 0.999))
        self._cooldowns[scope] = now
        keep_for = max(cooldown * 8.0, 300.0)
        if len(self._cooldowns) > 64:
            stale = [k for k, ts in self._cooldowns.items() if now - ts > keep_for]
            for k in stale:
                self._cooldowns.pop(k, None)
        return 0

    async def _vrs_ranks(self) -> dict[str, int] | None:
        if not self.cfg.cs2_vrs_enabled:
            return None
        try:
            return await self.storage.catalog.vrs_ranks()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.queries] 读取 VRS 排名失败: %s", exc)
            return None

    # ————————————————————————— Top-Level Dispatch —————————————————————————

    async def handle_command(self, ctx: CommandContext, raw: str) -> CommandResult:
        """Dispatch a ``/cs2 ...`` command string and return a structured :class:`CommandResult`."""
        parts = (raw or "").split()
        if len(parts) >= 2 and parts[0] == "取消" and parts[1] == "订阅":
            parts = ["取消订阅", *parts[2:]]
        sub = parts[0] if parts else ""
        sub_low = sub.lower()
        admin = ctx.is_admin_context(self.cfg)

        if sub_low not in (SUB_WORDS | UNSUB_WORDS | CLEAR_SUB_WORDS | MY_SUBS_WORDS):
            left = self.check_cooldown(ctx)
            if left > 0:
                return CommandResult.error(
                    f"请求有点密，请 {left} 秒后再试",
                    error_code="rate_limited",
                )

        if sub_low in CLEAR_SUB_WORDS:
            return await self._handle_target_clear(ctx, kind=None)

        if sub_low in MY_SUBS_WORDS:
            return await self._handle_my_subs(ctx)

        if sub_low in (SUB_WORDS | UNSUB_WORDS):
            return await self._handle_sub_dispatch(ctx, sub_low, parts)

        if sub_low in ("模式", "mode", "推送模式"):
            return await self._handle_group_mode(ctx, " ".join(parts[1:]).strip())

        if sub_low in ("静音", "mute", "免打扰"):
            return await self._handle_group_mute(ctx, " ".join(parts[1:]).strip())

        if sub_low in ("晨报", "morning", "早报"):
            return await self._handle_group_morning_report(ctx, " ".join(parts[1:]).strip())

        if sub_low in ("设置", "本群设置", "settings", "配置"):
            return await self._handle_group_settings(ctx)

        # —— Public Queries ——
        if sub_low in ("赛事", "events"):
            return await self._handle_events()

        if sub_low in ("日程", "schedule", "sched", "今日"):
            return await self._handle_schedule(team_filter=None)

        if sub_low in ("战况", "match", "赛况", "比分"):
            return await self._handle_schedule(team_filter=" ".join(parts[1:]).strip() or None)

        if sub_low in ("交手", "h2h", "对阵历史"):
            t1, t2 = self._split_h2h_args(parts[1:])
            return await self._handle_h2h(ctx, t1, t2)

        if sub_low in ("对比", "pk", "compare", "选手对比", "比一比"):
            raw_args = " ".join(parts[1:]).strip()
            return await self._handle_player_compare(ctx, _parse_compare_player_queries(raw_args))

        if sub_low in ("查询", "query", "查"):
            kind_raw = parts[1].lower() if len(parts) > 1 else ""
            name = " ".join(parts[2:]).strip()
            if kind_raw in PLAYER_WORDS:
                return await self._handle_player_detail(ctx, name)
            if kind_raw in TEAM_WORDS:
                return await self._handle_team_detail(ctx, name)
            if kind_raw in ("排名", "rank", "ranking", "排行榜", "榜单"):
                source = name.lower() if name else "vrs"
                return await self._handle_ranking(source)
            if kind_raw in ("对比", "pk", "compare", "选手对比", "比一比"):
                return await self._handle_player_compare(ctx, _parse_compare_player_queries(name))
            if kind_raw in ("交手", "h2h", "对阵历史"):
                t1, t2 = self._split_h2h_args(parts[2:])
                return await self._handle_h2h(ctx, t1, t2)
            return CommandResult.error(
                "用法:/cs2 查询 选手 <名字> 或 /cs2 查询 战队 <名字> 或 /cs2 对比 <选手A> <选手B> "
                "或 /cs2 排名 [vrs|hltv] 或 /cs2 交手 <队A> <队B>",
                error_code="invalid_usage",
            )

        if sub_low in PLAYER_WORDS:
            return await self._handle_player_detail(ctx, " ".join(parts[1:]).strip())

        if sub_low in TEAM_WORDS:
            return await self._handle_team_detail(ctx, " ".join(parts[1:]).strip())

        if sub_low in ("排名", "rank", "ranking", "排行榜"):
            source = parts[1].lower() if len(parts) > 1 else "vrs"
            return await self._handle_ranking(source)

        if sub_low in ("赛程", "bracket", "对阵", "赛程表"):
            return await self._handle_bracket(" ".join(parts[1:]).strip() or None)

        if sub_low in ("资讯", "news") or sub_low.startswith("资讯"):
            if sub_low in ("资讯", "news"):
                action = parts[1].lower() if len(parts) > 1 else "latest"
            else:
                action = sub_low.removeprefix("资讯") or "latest"
            return await self._handle_news(ctx, action, admin)

        # —— Admin / Debug (debug groups or superuser DM only) ——
        if admin and sub_low in ("状态", "status"):
            return await self._handle_status()

        if admin and sub_low in ("验证", "verify", "cloudflare"):
            return await self._handle_verify(ctx)

        if admin and sub_low in ("测试", "test"):
            return await self._handle_test(ctx, parts[1] if len(parts) > 1 else None)

        if admin and sub_low in ("重试投递", "retry-delivery"):
            batch_id = " ".join(parts[1:]).strip() or None
            return await self._handle_retry_delivery(batch_id)

        if admin and sub_low in ("刷新名录", "refresh-roster"):
            return await self._handle_refresh_roster(ctx)

        if admin and sub_low in ("刷新vrs", "refresh-vrs"):
            return await self._handle_refresh_vrs(ctx)

        # Fallback: help card (hiding admin commands when not in admin context)
        return await self._handle_help(admin)

    @staticmethod
    def _split_h2h_args(tokens: Sequence[str]) -> tuple[str, str]:
        raw_args = " ".join(tokens).strip()
        if not raw_args:
            return "", ""
        if re.search(r"\s+vs\s+", raw_args, flags=re.IGNORECASE):
            sub_parts = re.split(r"\s+vs\s+", raw_args, flags=re.IGNORECASE, maxsplit=1)
            return sub_parts[0].strip(), sub_parts[1].strip()
        if len(tokens) >= 2:
            return tokens[0].strip(), " ".join(tokens[1:]).strip()
        return "", ""

    # ————————————————————————— Subscriptions & Personal Targets —————————————————————————

    async def _handle_sub_dispatch(
        self,
        ctx: CommandContext,
        sub_low: str,
        parts: list[str],
    ) -> CommandResult:
        add = sub_low in SUB_WORDS
        if len(parts) >= 2:
            arg1_low = parts[1].lower()
            if arg1_low in (TEAM_WORDS | PLAYER_WORDS):
                kind = "team" if arg1_low in TEAM_WORDS else "player"
                name = " ".join(parts[2:]).strip()
                return await self._handle_target_sub(ctx, kind, name, add)
            if add:
                if arg1_low in ("列表", "list", "我的", "查看"):
                    return await self._handle_my_subs(ctx)
                return CommandResult.error(
                    "用法:/cs2 订阅 战队 <队名> 或 /cs2 订阅 选手 <选手名>"
                    "(例如:/cs2 订阅 战队 Vitality)",
                    error_code="invalid_usage",
                )
            return await self._handle_target_unsub_any(ctx, " ".join(parts[1:]).strip())

        # Group-level /cs2 订阅 | /cs2 退订
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群里发这个命令", error_code="group_only")

        if not add and (sub_low in ("取消订阅", "取消") or not ctx.can_manage_group):
            mine = await self.storage.subs.list_targets(ctx.group_id, ctx.user_id)
            if mine:
                return CommandResult.text(
                    f"你在本群订阅了:{_format_user_targets_inline(mine)}\n"
                    "请指定要退订的目标:/cs2 退订 <名字> 或发 /cs2 退订 全部 一键清空"
                    "(直接发 /cs2 退订 为群管理员关闭全群推送命令)"
                )
            if sub_low in ("取消订阅", "取消"):
                return CommandResult.text(
                    "你在本群当前没有任何个人订阅。如需退订指定目标请发:/cs2 退订 <名字>"
                )

        if not ctx.can_manage_group:
            return CommandResult.error(
                "只有群主或群管理员能" + ("订阅" if add else "退订") + "哦",
                error_code="forbidden",
            )

        try:
            ok = (
                await self.storage.subs.subscribe(ctx.group_id)
                if add
                else await self.storage.subs.unsubscribe(ctx.group_id)
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 保存%s失败: %s", "订阅" if add else "退订", exc)
            return CommandResult.error("订阅状态暂时无法保存，请稍后再试", error_code="storage_error")

        if add:
            if ok and ctx.unified_msg_origin:
                try:
                    await self.storage.subs.set_group_origin(ctx.group_id, ctx.unified_msg_origin)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2.queries] 记录群 UMO 失败: %s", exc)
            return CommandResult.text(
                "本群已加入 CS2 战报推送 ✅" if ok else "本群早就订阅过啦"
            )
        return CommandResult.text(
            "本群已退出 CS2 战报推送" if ok else "本群本来就没订阅"
        )

    async def _handle_target_clear(
        self,
        ctx: CommandContext,
        kind: str | None = None,
    ) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群里发这个命令", error_code="group_only")
        label = "战队" if kind == "team" else ("选手" if kind == "player" else "战队/选手")
        try:
            removed = await self.storage.subs.clear_user_targets(
                ctx.group_id,
                ctx.user_id,
                kind=kind,  # type: ignore[arg-type]
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 清空个人订阅失败: %s", exc)
            return CommandResult.error("清空订阅失败，请稍后再试", error_code="storage_error")
        if not removed:
            return CommandResult.text(f"你在本群当前没有订阅任何{label}")
        shown = _format_user_targets_inline(removed)
        return CommandResult.text(
            f"已清空你在本群的 {len(removed)} 项{label}订阅({shown}) ✅ 后续战报与资讯将不再 @ 你"
        )

    async def _handle_target_unsub_any(self, ctx: CommandContext, name: str) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error(
                "请在群里发这个命令，订阅会绑定到「你 + 本群」",
                error_code="group_only",
            )
        query = (name or "").strip()
        if not query:
            return CommandResult.error(
                "用法:/cs2 退订 <战队或选手名> 或 /cs2 退订 全部",
                error_code="invalid_usage",
            )
        if query.lower() in ALL_TARGET_WORDS:
            return await self._handle_target_clear(ctx, kind=None)

        mine = await self.storage.subs.list_targets(ctx.group_id, ctx.user_id)
        if not mine:
            return CommandResult.text("你在本群当前没有任何个人订阅(战队/选手)")
        hits = [t for t in mine if _target_item_matches(query, t)]
        if len(hits) > 1:
            exact = [t for t in hits if names.cf(t.display) == names.cf(query)]
            if exact:
                hits = exact
        if not hits:
            return CommandResult.text(
                f"你没有订阅「{query}」。你当前订阅了:{_format_user_targets_inline(mine)}\n"
                "💡 可直接发 /cs2 退订 <名字> 退订对应项，或发 /cs2 退订 全部 一键清空"
            )
        removed_labels: list[str] = []
        try:
            for hit in hits:
                if await self.storage.subs.remove_target(
                    ctx.group_id, ctx.user_id, hit.kind, hit.target_key
                ):
                    lbl = "战队" if hit.kind == "team" else "选手"
                    removed_labels.append(f"{lbl}「{hit.display}」")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 退订失败: %s", exc)
            return CommandResult.error("退订失败，请稍后再试", error_code="storage_error")
        if not removed_labels:
            return CommandResult.text(f"你没有订阅「{query}」")
        return CommandResult.text("已退订" + "、".join(removed_labels))

    async def _handle_target_sub(
        self,
        ctx: CommandContext,
        kind: str,
        name: str,
        add: bool,
    ) -> CommandResult:
        label = "战队" if kind == "team" else "选手"
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error(
                "请在群里发这个命令，订阅会绑定到「你 + 本群」，比赛时在群里 @ 你",
                error_code="group_only",
            )
        subs = await self.storage.subs.get_subscriptions()
        if add and ctx.group_id not in subs:
            return CommandResult.error(
                "本群还没开启 CS2 推送。请群主/管理员先发 /cs2 订阅，之后群成员才能订阅具体战队/选手",
                error_code="not_subscribed",
            )
        if not name:
            eg = "Vitality" if kind == "team" else "ZywOo"
            verb = "订阅" if add else "退订"
            return CommandResult.error(
                f"用法:/cs2 {verb} {label} <名字>，例如 /cs2 {verb} {label} {eg}",
                error_code="invalid_usage",
            )
        if not add and name.strip().lower() in ALL_TARGET_WORDS:
            return await self._handle_target_clear(ctx, kind=kind)
        if add:
            return await self._target_add(ctx, kind, label, name)
        return await self._target_remove(ctx, kind, label, name)

    async def _target_add(
        self,
        ctx: CommandContext,
        kind: str,
        label: str,
        name: str,
    ) -> CommandResult:
        if kind == "team":
            catalog_teams = await self.storage.catalog.all_index_teams()
            res: Any = names.resolve_team_local(name, catalog_teams)
        else:
            catalog_players = await self.storage.catalog.all_index_players()
            res = names.resolve_player_local(name, catalog_players)

        if res.status == "error":
            return CommandResult.error(
                "名录还没初始化(机器人刚部署或还没抓过排行榜)，几分钟后再试；"
                "管理员也可在调试群发 /cs2 刷新名录",
                error_code="catalog_uninitialized",
            )
        if res.status == "none":
            sugg = ""
            if res.candidates:
                shown = [getattr(c, "nick", "") or getattr(c, "name", "") for c in res.candidates]
                sugg = "，是不是想找:" + " / ".join(s for s in shown if s)
            return CommandResult.error(
                f"名录里没找到{label}「{name}」{sugg}\n"
                f"名录含 HLTV 世界排名全部战队与现役选手，每 {int(self.cfg.cs2_roster_refresh_hours)} 小时"
                f"自动刷新，机器人追踪的比赛也会随时补充；太冷门或刚转会的稍后再试",
                error_code="not_found",
            )
        if res.status == "ambiguous":
            lines = _detail_candidate_lines(kind, res.candidates)
            return CommandResult.error(
                f"找到多个{label}，请用更精确的写法(原样大小写/昵称原形)重发:\n{lines}",
                error_code="ambiguous",
            )

        try:
            if kind == "team":
                team: SearchTeam = res.team
                disp = team.name
                result = await self.storage.subs.add_target(
                    ctx.group_id,
                    ctx.user_id,
                    "team",
                    names.team_key(team.name),
                    team.name,
                    max_per_user=self.cfg.cs2_sub_max_targets_per_user,
                )
            else:
                player: SearchPlayer = res.player
                disp = player.nick + (f"(现效力 {player.team})" if player.team else "")
                result = await self.storage.subs.add_target(
                    ctx.group_id,
                    ctx.user_id,
                    "player",
                    player.id,
                    player.nick,
                    max_per_user=self.cfg.cs2_sub_max_targets_per_user,
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 保存个人订阅失败: %s", exc)
            return CommandResult.error("订阅保存失败，请稍后再试", error_code="storage_error")

        if result == "added":
            return CommandResult.text(
                f"已订阅{label}「{disp}」✅ 之后每场比赛开赛和赛果都会在群里 @ 你"
            )
        if result == "exists":
            return CommandResult.text(f"你已经订阅过{label}「{disp}」啦")
        if result == "full":
            return CommandResult.error(
                f"你的订阅数量已达上限({self.cfg.cs2_sub_max_targets_per_user})，先退订一些再来",
                error_code="limit_reached",
            )
        return CommandResult.error("订阅保存失败，请稍后再试", error_code="storage_error")

    async def _target_remove(
        self,
        ctx: CommandContext,
        kind: str,
        label: str,
        name: str,
    ) -> CommandResult:
        all_mine = await self.storage.subs.list_targets(ctx.group_id, ctx.user_id)
        mine = [t for t in all_mine if t.kind == kind]
        hit = next((t for t in mine if _target_item_matches(name, t)), None)
        if hit is None:
            cross_hit = next(
                (t for t in all_mine if t.kind != kind and _target_item_matches(name, t)),
                None,
            )
            if cross_hit is not None:
                other_label = "战队" if cross_hit.kind == "team" else "选手"
                try:
                    ok = await self.storage.subs.remove_target(
                        ctx.group_id, ctx.user_id, cross_hit.kind, cross_hit.target_key
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("[cs2.queries] 退订失败: %s", exc)
                    return CommandResult.error("退订失败，请稍后再试", error_code="storage_error")
                if ok:
                    return CommandResult.text(f"已退订{other_label}「{cross_hit.display}」")
            tail = ("。你订阅的" + label + ":" + "、".join(t.display for t in mine)) if mine else ""
            return CommandResult.text(f"你没有订阅{label}「{name}」{tail}")

        try:
            ok = await self.storage.subs.remove_target(
                ctx.group_id, ctx.user_id, hit.kind, hit.target_key
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 退订失败: %s", exc)
            return CommandResult.error("退订失败，请稍后再试", error_code="storage_error")
        return CommandResult.text(
            f"已退订{label}「{hit.display}」" if ok else f"你没有订阅{label}「{hit.display}」"
        )

    async def _handle_my_subs(self, ctx: CommandContext) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群里发这个命令", error_code="group_only")
        mine = await self.storage.subs.list_targets(ctx.group_id, ctx.user_id)
        if not mine:
            return CommandResult.text(
                "你在本群还没有订阅任何战队/选手。用 /cs2 订阅 战队 <名字> 或 /cs2 订阅 选手 <名字>"
            )
        teams = [t.display for t in mine if t.kind == "team"]
        players = [t.display for t in mine if t.kind == "player"]
        lines = ["你在本群的订阅:"]
        if teams:
            lines.append("战队:" + "、".join(teams))
        if players:
            lines.append("选手:" + "、".join(players))
        lines.append("💡 退订可用:/cs2 退订 <名字> 或 /cs2 退订 全部")
        return CommandResult.text("\n".join(lines))

    # ————————————————————————— Group Settings (Mode / Mute / Morning / Settings) —————————————————————————

    async def _handle_group_mode(self, ctx: CommandContext, mode_raw: str) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群聊中使用该命令", error_code="group_only")
        if not ctx.can_manage_group:
            return CommandResult.error("只有群主或群管理员能修改群订阅模式哦", error_code="forbidden")

        m = (mode_raw or "").strip().lower()
        mode_map: dict[str, tuple[GroupMode, str]] = {
            "全量": ("full", "本群订阅模式已设为【全量模式】（推送顶级赛事逐图战报、完赛大卡及开赛提醒）✅"),
            "full": ("full", "本群订阅模式已设为【全量模式】（推送顶级赛事逐图战报、完赛大卡及开赛提醒）✅"),
            "全部": ("full", "本群订阅模式已设为【全量模式】（推送顶级赛事逐图战报、完赛大卡及开赛提醒）✅"),
            "精简": ("concise", "本群订阅模式已设为【精简模式】（仅在系列赛终局完赛时推送，不发单图小分卡）✅"),
            "concise": ("concise", "本群订阅模式已设为【精简模式】（仅在系列赛终局完赛时推送，不发单图小分卡）✅"),
            "完赛": ("concise", "本群订阅模式已设为【精简模式】（仅在系列赛终局完赛时推送，不发单图小分卡）✅"),
            "主队": ("home", "本群订阅模式已设为【主队模式】（仅推送本群成员订阅了的主队/选手的比赛）✅"),
            "home": ("home", "本群订阅模式已设为【主队模式】（仅推送本群成员订阅了的主队/选手的比赛）✅"),
            "聚焦": ("home", "本群订阅模式已设为【主队模式】（仅推送本群成员订阅了的主队/选手的比赛）✅"),
        }
        chosen = mode_map.get(m)
        if chosen is None:
            return CommandResult.error(
                "用法:/cs2 模式 [全量|精简|主队]\n"
                "• 全量: 每图战报+完赛卡\n"
                "• 精简: 仅整场系列赛完赛卡\n"
                "• 主队: 仅推本群成员订阅的比赛",
                error_code="invalid_usage",
            )
        mode_val, reply_text = chosen
        updated = await self.storage.subs.set_group_subscription_mode(ctx.group_id, mode_val)
        if not updated:
            return CommandResult.error(
                "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                error_code="not_subscribed",
            )
        return CommandResult.text(reply_text)

    async def _handle_group_mute(self, ctx: CommandContext, mute_raw: str) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群聊中使用该命令", error_code="group_only")
        if not ctx.can_manage_group:
            return CommandResult.error("只有群主或群管理员能设置免打扰静音哦", error_code="forbidden")

        raw = (mute_raw or "").strip()
        raw_low = raw.lower()
        if raw_low in ("开启", "开", "on", "enable"):
            updated = await self.storage.subs.set_group_mute(ctx.group_id, True)
            if not updated:
                return CommandResult.error(
                    "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                    error_code="not_subscribed",
                )
            sub = await self.storage.subs.get_group_subscription(ctx.group_id)
            window = f"{sub.mute_start} ~ {sub.mute_end}" if sub else "23:00 ~ 08:00"
            return CommandResult.text(
                f"已开启夜间免打扰静音（{window}），期间不再实时打扰群聊，次日早晨由晨报聚合 🌙"
            )

        if raw_low in ("关闭", "关", "off", "disable"):
            updated = await self.storage.subs.set_group_mute(ctx.group_id, False)
            if not updated:
                return CommandResult.error(
                    "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                    error_code="not_subscribed",
                )
            return CommandResult.text("已关闭免打扰静音，全时段实时接收战报推送 🔔")

        if any(sep in raw for sep in ("-", "~", "～", "—")):
            parts = _MUTE_SPLIT_RE.split(raw, maxsplit=1)
            if len(parts) != 2:
                return CommandResult.error(
                    "时间格式错误，示例:/cs2 静音 23:00-08:00 或 /cs2 静音 开启",
                    error_code="invalid_time",
                )
            start_parsed = validate_hhmm(parts[0])
            end_parsed = validate_hhmm(parts[1])
            if start_parsed is None or end_parsed is None:
                return CommandResult.error(
                    "时间格式错误，请输入合法的 24 小时制 HH:MM（00:00~23:59），"
                    "例如 /cs2 静音 23:00-08:00",
                    error_code="invalid_time",
                )
            start = f"{start_parsed[0]:02d}:{start_parsed[1]:02d}"
            end = f"{end_parsed[0]:02d}:{end_parsed[1]:02d}"
            if start == end:
                return CommandResult.error(
                    "静音开始时间与结束时间不能相同，请重新设置（例如 23:00-08:00）",
                    error_code="invalid_time",
                )
            updated = await self.storage.subs.set_group_mute(ctx.group_id, True, start, end)
            if not updated:
                return CommandResult.error(
                    "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                    error_code="not_subscribed",
                )
            return CommandResult.text(
                f"已设置免打扰静音时段为 {start} ~ {end}，静音期间不再实时推送 🌙"
            )

        return CommandResult.error(
            "用法:/cs2 静音 [开启|关闭|23:00-08:00]",
            error_code="invalid_usage",
        )

    async def _handle_group_morning_report(
        self,
        ctx: CommandContext,
        rep_raw: str,
    ) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群聊中使用该命令", error_code="group_only")
        if not ctx.can_manage_group:
            return CommandResult.error("只有群主或群管理员能设置每日晨报哦", error_code="forbidden")

        raw = (rep_raw or "").strip().lower()
        if raw in ("开启", "开", "on", "enable"):
            updated = await self.storage.subs.set_group_morning_report(ctx.group_id, True)
            if not updated:
                return CommandResult.error(
                    "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                    error_code="not_subscribed",
                )
            return CommandResult.text(
                f"本群已开启每日晨报（每天北京时间 {self.cfg.cs2_morning_report_time} "
                f"汇总昨夜战报与今日焦点赛程）☀️"
            )
        if raw in ("关闭", "关", "off", "disable"):
            updated = await self.storage.subs.set_group_morning_report(ctx.group_id, False)
            if not updated:
                return CommandResult.error(
                    "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                    error_code="not_subscribed",
                )
            return CommandResult.text("本群已关闭每日晨报 🔕")
        return CommandResult.error("用法:/cs2 晨报 [开启|关闭]", error_code="invalid_usage")

    async def _handle_group_settings(self, ctx: CommandContext) -> CommandResult:
        if not ctx.is_group or ctx.group_id <= 0:
            return CommandResult.error("请在群聊中使用该命令", error_code="group_only")
        sub: GroupSubscription | None = await self.storage.subs.get_group_subscription(ctx.group_id)
        if sub is None:
            return CommandResult.error(
                "本群尚未开启战报订阅，请先发送 /cs2 订阅",
                error_code="not_subscribed",
            )

        mode_names = {
            "full": "全量模式 (逐图+完赛)",
            "concise": "精简模式 (仅完赛卡)",
            "home": "主队模式 (仅推送已订阅主队)",
        }
        cur_mode = mode_names.get(sub.mode, "全量模式")
        mute_status = (
            f"开启 ({sub.mute_start} ~ {sub.mute_end})" if sub.mute_enabled else "已关闭"
        )
        morning_status = (
            f"已开启 ({self.cfg.cs2_morning_report_time})" if sub.morning_report else "已关闭"
        )
        group_targets = await self.storage.subs.list_targets(ctx.group_id)

        lines = [
            "⚙️ 本群 CS2 订阅设置概况",
            f"• 订阅模式: {cur_mode}",
            f"• 免打扰静音: {mute_status}",
            f"• 每日晨报: {morning_status}",
            f"• 本群个人订阅: 共 {len(group_targets)} 条 (战队/选手)",
            "",
            "💡 管理提示: 可用 /cs2 模式、/cs2 静音、/cs2 晨报 进行自定义修改。",
        ]
        return CommandResult.text("\n".join(lines))

    # ————————————————————————— Help & News —————————————————————————

    async def _handle_help(self, admin: bool) -> CommandResult:
        morning_time = self.cfg.cs2_morning_report_time
        try:
            png = await render_help_card(
                self.renderer,
                _now_text(),
                is_admin=admin,
                morning_report_time=morning_time,
            )
            return CommandResult.image(png, summary="已发送 CS2 帮助菜单卡片。")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 帮助卡渲染失败，降级为文字: %s", exc)

        lines = [
            "CS2 战报机器人 🎮",
            "/cs2 赛事 —— 未来 3 个月顶级赛事",
            "/cs2 日程 —— 当前/下个比赛日的关注赛事比赛(含赛果与直播)",
            "/cs2 赛程 [赛事名] —— 正在进行赛事的完整赛程(小组赛/淘汰赛)",
            "/cs2 战况 <战队> —— 指定战队近期赛程与赛果",
            "/cs2 排名 [vrs|hltv] —— 查看战队世界排名 TOP 20 榜单 (默认 Valve VRS)",
            "/cs2 交手 <战队A> <战队B> —— 查询两队历史交手战绩 (CS2 + 全时期)",
            "/cs2 查询 选手 <名字> —— 选手近期 Rating / K/D、角色分与 Major 荣誉",
            "/cs2 查询 战队 <名字> —— 战队阵容、世界 / VRS 排名与近期战绩",
            "/cs2 对比 <选手A> <选手B> [选手C] —— 2~3 名选手六维雷达数据对比",
            "/cs2 订阅 / 退订 —— 本群加入/退出推送(群管理员)",
            "/cs2 订阅 战队|选手 <名字> —— 开赛提醒和每张地图赛果都 @ 你",
            "/cs2 我的订阅 —— 查看你在本群订阅的战队/选手",
            "/cs2 模式 [全量|精简|主队] —— 调整群推送模式(群管理员)",
            "/cs2 静音 [开启|关闭|时段] —— 设置群免打扰静音时段(群管理员)",
            f"/cs2 晨报 [开启|关闭] —— 开关每日 {morning_time} 晨报(群管理员)",
            "/cs2 设置 —— 查看本群订阅与免打扰设置概况",
            "/cs2 资讯 —— 查看最新 HLTV 资讯卡片",
            "/cs2 资讯订阅 / 资讯退订 —— 管理 RSS 资讯推送",
            "/cs2 资讯状态 —— 查看资讯订阅和去重状态",
        ]
        if admin:
            lines += [
                "/cs2 状态 —— 运行状态(仅调试群)",
                "/cs2 测试 [比赛ID|URL|晨报] —— 立即渲染一张战报卡或每日晨报(仅调试群)",
                "/cs2 重试投递 [batch_id] —— 重新激活死信投递(仅调试群)",
                "/cs2 刷新名录 —— 强制刷新战队/选手名录(仅调试群)",
                "/cs2 刷新VRS —— 强制刷新 Valve 世界排名总榜(仅调试群)",
                "/cs2 验证 —— 只读探测 HLTV 连通性与风控状态(仅调试群)",
                "/cs2 资讯检查 —— 立即检查并推送 HLTV RSS 新资讯(仅调试群)",
            ]
        return CommandResult.text("\n".join(lines))

    async def _handle_news(
        self,
        ctx: CommandContext,
        action: str,
        admin: bool,
    ) -> CommandResult:
        act = (action or "").strip().lower()

        if act in ("订阅", "sub", "subscribe"):
            if ctx.is_group and not ctx.can_manage_group:
                return CommandResult.error(
                    "只有群主或群管理员能开启本群 HLTV 资讯自动推送哦",
                    error_code="forbidden",
                )
            if not ctx.unified_msg_origin:
                return CommandResult.error("无法识别当前会话，订阅失败", error_code="invalid_context")
            added = await self.storage.catalog.news_subscribe(ctx.unified_msg_origin)
            return CommandResult.text(
                "已订阅 HLTV RSS 资讯自动推送" if added else "当前会话已经订阅过 HLTV 资讯"
            )

        if act in ("退订", "unsub", "unsubscribe", "取消", "取消订阅"):
            if ctx.is_group and not ctx.can_manage_group:
                mine = await self.storage.subs.list_targets(ctx.group_id, ctx.user_id)
                hint = (
                    f"你在本群订阅了:{_format_user_targets_inline(mine)}；"
                    "如需取消个人 @ 提醒请发 /cs2 退订 <名字> 或 /cs2 退订 全部"
                    if mine
                    else "你在本群没有个人订阅，不会被资讯 @ 提及"
                )
                return CommandResult.error(
                    f"只有群主或群管理员能关闭本群 HLTV 资讯自动推送哦。{hint}",
                    error_code="forbidden",
                )
            if not ctx.unified_msg_origin:
                return CommandResult.error("无法识别当前会话，退订失败", error_code="invalid_context")
            removed = await self.storage.catalog.news_unsubscribe(ctx.unified_msg_origin)
            return CommandResult.text(
                "已取消 HLTV RSS 资讯自动推送" if removed else "当前会话没有订阅 HLTV 资讯"
            )

        if act in ("状态", "status"):
            status = await self.storage.catalog.news_status()
            enabled = "开启" if self.cfg.cs2_news_enabled else "关闭"
            return CommandResult.text(
                "\n".join(
                    [
                        "HLTV RSS 资讯状态",
                        f"自动轮询:{enabled}(每 {self.cfg.cs2_news_poll_interval} 分钟)",
                        f"订阅会话:{status['subscribers']} 个",
                        f"已记录去重资讯:{status['seen']} 条",
                        f"首次初始化:{'完成' if status['initialized'] else '未完成'}",
                    ]
                )
            )

        if act in ("帮助", "help"):
            return CommandResult.text(
                "HLTV RSS 资讯\n"
                "/cs2 资讯 — 查看最新资讯\n"
                "/cs2 资讯订阅 — 订阅自动推送\n"
                "/cs2 资讯退订 — 取消订阅\n"
                "/cs2 资讯状态 — 查看状态"
            )

        if self.news is None:
            return CommandResult.error("资讯服务尚未初始化，请稍后再试", error_code="service_unavailable")

        if act in ("检查", "check", "now"):
            if not admin:
                return CommandResult.error(
                    "资讯检查仅限调试群或超级管理员私聊使用",
                    error_code="forbidden",
                )
            try:
                matched = await self.news.check_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("[cs2.queries] 手动资讯检查失败: %s", exc)
                return CommandResult.error("资讯检查失败，请查看日志", error_code="news_error")
            if matched:
                subs = await self.storage.catalog.news_subscribers()
                return CommandResult.text(
                    f"发现并处理 {len(matched)} 条新资讯，当前订阅会话 {len(subs)} 个"
                )
            return CommandResult.text("暂时没有新的 HLTV 资讯")

        if act not in ("", "最新", "latest"):
            return CommandResult.error(
                "未知资讯命令。可用:/cs2 资讯、资讯订阅、资讯退订、资讯状态",
                error_code="invalid_usage",
            )

        try:
            latest_card_fn = getattr(self.news, "latest_news_card", None)
            if callable(latest_card_fn):
                card_pair = await latest_card_fn()
                if not card_pair:
                    return CommandResult.error(
                        "RSS 抓取失败或当前没有 HLTV 资讯",
                        error_code="news_empty",
                    )
                _translated, png = card_pair
                return CommandResult.image(png, summary="已发送最新 HLTV CS2 资讯卡片。")
            item = await self.news.latest_item()
            if item is None:
                return CommandResult.error(
                    "RSS 抓取失败或当前没有 HLTV 资讯",
                    error_code="news_empty",
                )
            png = await self.news.render_item(item)
            return CommandResult.image(png, summary="已发送最新 HLTV CS2 资讯卡片。")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 最新资讯渲染失败: %s", exc)
            return CommandResult.error("资讯卡片渲染失败，请稍后再试", error_code="render_error")

    # ————————————————————————— Ranking / Events / Schedule / Bracket —————————————————————————

    async def _handle_ranking(self, source: str = "vrs") -> CommandResult:
        src = "hltv" if str(source or "").strip().lower() == "hltv" else "vrs"
        teams, meta = await self.storage.catalog.get_ranking_overview(source=src, limit=20)
        if not teams:
            label = "HLTV" if src == "hltv" else "Valve VRS"
            if self.tracker is not None:
                if src == "vrs" and hasattr(self.tracker, "refresh_vrs"):
                    self._spawn_background(
                        self.tracker.refresh_vrs(force=True, priority="user"),
                        "vrs-refresh",
                    )
                elif src == "hltv" and hasattr(self.tracker, "refresh_roster"):
                    self._spawn_background(
                        self.tracker.refresh_roster(force=True, priority="user"),
                        "roster-refresh",
                    )
            return CommandResult.error(
                f"本地 {label} 战队名录正在初始化同步中，已触发后台刷新，请稍后再试",
                error_code="catalog_empty",
            )

        try:
            png = await render_ranking_card(
                self.renderer,
                teams,
                _now_text(),
                source=src,
                meta=meta,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 排名卡渲染失败: %s", exc)
            return CommandResult.error("排名卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(
            png,
            summary=f"已发送 CS2 战队世界排名卡片（{src.upper()} 榜单）。",
        )

    async def _ensure_event_logos(
        self,
        events: Sequence[EventSummary],
        cap: int = 0,
    ) -> None:
        limit = cap or self.cfg.cs2_events_logo_fetch_cap
        discovered = 0
        for ev in events:
            if await self.storage.catalog.get_event_logo_url(ev.id):
                continue
            if discovered >= limit or self._live_busy():
                break
            url = f"{HLTV_BASE}/events/{ev.id}/{ev.slug or 'x'}"
            try:
                html = await self.fetcher.get_html(url, wait_selector="body", priority="warm")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2.queries] 补齐赛事 logo 抓页失败 %s: %s", ev.id, exc)
                continue
            if not html:
                continue
            try:
                logo = events_parser.pick_logo(
                    events_parser.to_tree(html), "eventlogo", ev.name, allow_fallback=True
                )
            except Exception:  # noqa: BLE001
                logo = None
            if logo:
                await self.storage.catalog.set_event_logo_url(ev.id, logo)
                discovered += 1

        need: list[str] = []
        for ev in events:
            url = await self.storage.catalog.get_event_logo_url(ev.id)
            if url and not self.storage.cache.has_logo(url):
                need.append(url)
        if need:
            await self.fetcher.get_logos(common_parser.URL_EVENTS, need, priority="warm")

    async def _bg_ensure_event_logos(
        self,
        events: Sequence[EventSummary],
        cap: int = 0,
    ) -> None:
        if self._ev_logo_bg_running:
            return
        self._ev_logo_bg_running = True
        try:
            await self._ensure_event_logos(events, cap=cap)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.queries] 后台赛事 logo 补齐失败: %s", exc)
        finally:
            self._ev_logo_bg_running = False

    async def _handle_events(self) -> CommandResult:
        try:
            html = await self.fetcher.get_html(
                common_parser.URL_EVENTS,
                wait_selector="#FEATURED, .events-month",
                max_age=self.cfg.cs2_cache_events_ttl,
                stale_age=self.cfg.cs2_stale_events,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] 抓取 /events 失败: %s", exc)
            return CommandResult.error(
                "抓 HLTV events 失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )
        if not html:
            return CommandResult.error(
                "抓 HLTV events 失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )

        try:
            parsed = events_parser.parse_events(html)
        except ParseError as exc:
            logger.warning("[cs2.queries] 解析 /events 失败: %s", exc)
            return CommandResult.error(
                "HLTV 赛事页面解析失败(可能触发反爬验证)，稍后再试",
                error_code="parse_error",
            )

        now_ms = time.time() * 1000
        window_ms = now_ms + 90 * 86400 * 1000
        excl = set(self.cfg.cs2_force_exclude_events)
        evs = [
            e
            for e in parsed
            if e.id not in excl
            and e.start_unix
            and e.start_unix <= window_ms
            and (e.end_unix or e.start_unix) >= now_ms
        ]
        evs = events_parser.merge_major_events(evs)
        evs.sort(key=lambda e: e.start_unix)
        if not evs:
            return CommandResult.text("未来 3 个月暂无顶级赛事")

        missing_any = False
        for ev in evs:
            cached_url = await self.storage.catalog.get_event_logo_url(ev.id)
            if cached_url:
                ev.logo_url = cached_url
            if not (ev.logo_url and self.storage.cache.has_logo(ev.logo_url)):
                missing_any = True

        if missing_any:
            self._spawn_background(
                self._bg_ensure_event_logos(list(evs), cap=self.cfg.cs2_events_logo_fetch_cap),
                "event-logo-fill",
            )

        try:
            png = await render_events_card(
                self.renderer,
                evs,
                _now_text(),
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 赛事卡渲染失败: %s", exc)
            return CommandResult.error("赛事卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(png, summary="已发送 CS2 顶级赛事卡片。")

    def _cached_match(self, url: str, mid: str = "") -> MatchDetail | None:
        if not url:
            return None
        max_age = max(self.cfg.cs2_live_poll_interval * 60 * 3, _LIVE_SCORE_MAX_AGE)
        hit = self.storage.cache.cache_get_with_ts(url, max_age)
        if not hit:
            return None
        ts, cached = hit
        memo_key = (url, ts)
        memo = self._match_memo.get(memo_key)
        if memo is not None:
            self._match_memo.move_to_end(memo_key)
            return memo
        try:
            detail = matches_parser.parse_match(cached, match_id=mid, url=url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.queries] 解析缓存比赛页失败 %s: %s", mid or url, exc)
            return None
        self._match_memo[memo_key] = detail
        self._match_memo.move_to_end(memo_key)
        while len(self._match_memo) > _MATCH_MEMO_MAX:
            self._match_memo.popitem(last=False)
        return detail

    def _live_schedule_rows(
        self,
        tree: Any,
        wl: set[str],
        excl: set[str],
        *,
        require_whitelist: bool = True,
    ) -> list[ScheduledMatch]:
        rows: list[ScheduledMatch] = []
        for lm in matches_parser.parse_live_matches(tree):
            if not (lm.event_id and lm.event_id not in excl):
                continue
            if require_whitelist and lm.event_id not in wl:
                continue
            sm = ScheduledMatch(
                match_id=lm.match_id,
                event_id=lm.event_id,
                event_name=lm.event_name,
                event_logo=lm.event_logo,
                team1=lm.team1,
                team2=lm.team2,
                start_unix=0,
                best_of=lm.best_of,
                team1_logo=lm.team1_logo,
                team2_logo=lm.team2_logo,
                status="live",
                score1=lm.score1,
                score2=lm.score2,
                url=lm.url,
            )
            detail = self._cached_match(lm.url, lm.match_id)
            if detail is not None:
                sm.best_of = f"bo{detail.best_of}"
                if detail.best_of > 1:
                    sm.score1, sm.score2 = detail.series1, detail.series2
            rows.append(sm)
        return rows

    def _finished_schedule_rows(
        self,
        rhtml: str,
        start_ms: float,
        wl_view: dict[str, dict[str, Any]],
        excl: set[str],
        *,
        require_whitelist: bool = True,
    ) -> list[ScheduledMatch]:
        """Parse finished ``/results`` rows for whitelisted events, strictly respecting ``excl``.

        ``require_whitelist=False`` is used for a team-filtered 战况 query: a team's
        matches in non-top-tier events (e.g. ZOWIE eXTREMESLAND) must still show up.
        """
        out: list[ScheduledMatch] = []
        try:
            finished_items = matches_parser.parse_results(rhtml)
        except ParseError as exc:
            logger.warning("[cs2.queries] 解析 /results 失败: %s", exc)
            return out

        for rm in finished_items:
            if rm.finished_unix < start_ms:
                continue
            if rm.event_id and rm.event_id in excl:
                continue
            eid = _wl_id_for_result(rm.event_id, rm.url, rm.event_name, wl_view)
            if require_whitelist:
                if not eid or eid in excl:
                    continue
            elif eid and eid in excl:
                continue
            sched = rm.to_scheduled()
            if not sched.event_id:
                sched.event_id = eid or (rm.event_id or "")
            out.append(sched)
        return out

    def _cluster_match_days(
        self,
        rows: list[ScheduledMatch],
    ) -> list[list[ScheduledMatch]]:
        return common_parser.cluster_match_days(
            rows,
            gap_ms=self.cfg.cs2_match_day_gap_hours * 3600_000,
            cap_ms=self.cfg.cs2_match_day_max_span_hours * 3600_000,
        )

    def _previous_match_day_recap(
        self,
        days: list[list[ScheduledMatch]],
        target_index: int,
        now_ms: float,
    ) -> tuple[list[ScheduledMatch], str]:
        if target_index <= 0 or target_index >= len(days):
            return [], ""
        prev = days[target_index - 1]
        finished = [m for m in prev if m.status == "finished"]
        if not finished:
            return [], ""
        latest_ms = max(m.start_unix for m in finished)
        if now_ms - latest_ms > self.cfg.cs2_recap_max_age_hours * 3600_000:
            return [], ""
        return finished, f"上个比赛日 · {_match_day_span_text(prev)}"

    async def _handle_schedule(self, team_filter: str | None = None) -> CommandResult:
        try:
            html = await self.fetcher.get_html(
                common_parser.URL_MATCHES,
                wait_selector=".match",
                max_age=self.cfg.cs2_cache_matches_ttl,
                stale_age=self.cfg.cs2_stale_matches,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] 抓取 /matches 失败: %s", exc)
            return CommandResult.error(
                "抓 /matches 失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )
        if not html:
            return CommandResult.error(
                "抓 /matches 失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )

        wl_view = await self.storage.catalog.whitelist_view()
        wl = set(wl_view.keys())
        excl = set(self.cfg.cs2_force_exclude_events)
        now_ms = time.time() * 1000

        try:
            mtree = common_parser.parse_tree(html)
            ups = [
                m
                for m in matches_parser.parse_upcoming_matches(mtree)
                if m.event_id
                and (team_filter or m.event_id in wl)
                and m.event_id not in excl
                and m.team1
                and m.team2
            ]
            lives = self._live_schedule_rows(
                mtree, wl, excl, require_whitelist=not team_filter
            )
        except ParseError as exc:
            logger.warning("[cs2.queries] 解析 /matches 失败: %s", exc)
            return CommandResult.error(
                "HLTV /matches 解析失败(可能触发反爬验证)，稍后再试",
                error_code="parse_error",
            )

        fins: list[ScheduledMatch] = []
        rhtml: str | None = None
        try:
            rhtml = await self.fetcher.get_html(
                common_parser.URL_RESULTS,
                wait_selector=".result-con",
                max_age=self.cfg.cs2_cache_results_ttl,
                stale_age=self.cfg.cs2_stale_results,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] /results 抓取失败，日程卡降级为不含已结束比赛: %s", exc)

        if rhtml:
            lookback = now_ms - (self.cfg.cs2_recap_max_age_hours + 24) * 3600_000
            fins = self._finished_schedule_rows(
                rhtml, lookback, wl_view, excl, require_whitelist=not team_filter
            )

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

        days = self._cluster_match_days(fins + ups)
        if not days and not lives:
            if team_filter:
                return CommandResult.text(f"近期没有找到「{team_filter}」的比赛 🌙")
            return CommandResult.text("近期没有关注赛事的比赛 🌙")

        tail = self.cfg.cs2_match_day_tail_hours * 3600_000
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
            cur = min(
                range(len(days)),
                key=lambda i: min(
                    abs(days[i][0].start_unix - now_ms),
                    abs(days[i][-1].start_unix - now_ms),
                ),
            )

        recap: list[ScheduledMatch] = []
        recap_label = ""
        target_index: int | None
        if not days:
            day, title = [], "本比赛日"
            target_index = None
        elif cur is not None:
            day, title = days[cur], "本比赛日"
            target_index = cur
        else:
            nxt = next((i for i, d in enumerate(days) if d[0].start_unix > now_ms), None)
            if nxt is None:
                day, title = days[-1], "上个比赛日"
                target_index = len(days) - 1
            else:
                day, title = days[nxt], "下个比赛日"
                target_index = nxt

        if target_index is not None:
            recap, recap_label = self._previous_match_day_recap(days, target_index, now_ms)

        rows = day + lives
        subtitle = _match_day_span_text(day) if day else ""
        if team_filter:
            title = f"{team_filter} · {title}"

        need: list[str] = []
        seen: set[str] = set()
        for m in rows + recap:
            for u in m.logo_urls():
                if u not in seen and not self.storage.cache.has_logo(u):
                    need.append(u)
                    seen.add(u)
        if need:
            self.fetcher.spawn_logos(common_parser.URL_MATCHES, need, priority="warm")

        vrs = await self._vrs_ranks()
        try:
            png = await render_schedule_card(
                self.renderer,
                rows,
                _now_text(),
                title=title,
                subtitle=subtitle,
                recap=recap,
                recap_label=recap_label,
                vrs=vrs,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 日程卡渲染失败: %s", exc)
            return CommandResult.error("日程卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        summary = (
            f"已发送 {team_filter} 的比赛状态卡片。"
            if team_filter
            else "已发送 CS2 比赛日日程卡片。"
        )
        return CommandResult.image(png, summary=summary)

    async def _ongoing_event_ids(self, *, priority: FetchPriority = "user") -> set[str]:
        wl = await self.storage.catalog.whitelist_event_ids()
        if not wl and self.tracker is not None and hasattr(self.tracker, "refresh_whitelist"):
            logger.info("[cs2.queries] 顶级赛事白名单为空，先刷新一次再判定进行中赛事")
            try:
                await self.tracker.refresh_whitelist()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.queries] 白名单按需刷新失败: %s", exc)
            wl = await self.storage.catalog.whitelist_event_ids()

        try:
            html = await self.fetcher.get_html(
                common_parser.URL_EVENTS,
                wait_selector="#FEATURED, .events-month",
                max_age=self.cfg.cs2_cache_events_ttl,
                stale_age=self.cfg.cs2_stale_events,
                priority=priority,
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] 判定进行中赛事时抓 /events 失败: %s", exc)
            return set()
        if not html:
            return set()

        excl = set(self.cfg.cs2_force_exclude_events)
        try:
            etree = events_parser.to_tree(html)
            ids = {
                eid
                for eid in events_parser.featured_event_ids(etree)
                if eid in wl and eid not in excl
            }
            now_ms = time.time() * 1000
            lead_ms = self.cfg.cs2_ongoing_lead_days * 86_400_000
            today_start_ms = (
                datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                * 1000
            )
            for ev in events_parser.parse_events(etree):
                if ev.id not in wl or ev.id in excl or not ev.start_unix:
                    continue
                if ev.start_unix <= now_ms + lead_ms and (ev.end_unix or ev.start_unix) >= today_start_ms:
                    ids.add(ev.id)
            return ids
        except ParseError as exc:
            logger.warning("[cs2.queries] 解析 /events 进行中赛事失败: %s", exc)
            return set()

    async def _active_whitelist_events(self) -> list[str]:
        wl_view = await self.storage.catalog.whitelist_view()
        wl = set(wl_view.keys())
        excl = set(self.cfg.cs2_force_exclude_events)
        cnt: Counter[str] = Counter()

        mhtml = self.storage.cache.cache_get(
            common_parser.URL_MATCHES, self.cfg.cs2_stale_matches
        ) or self.storage.cache.cache_get(common_parser.URL_MATCHES, 86400 * 7)
        if mhtml:
            try:
                day_end = datetime.now(CN_TZ).replace(hour=23, minute=59, second=59, microsecond=0)
                end_ms = day_end.timestamp() * 1000
                mt = common_parser.parse_tree(mhtml)
                for m in matches_parser.parse_upcoming_matches(mt):
                    if m.event_id and m.event_id in wl and m.event_id not in excl and m.start_unix <= end_ms:
                        cnt[m.event_id] += 1
                for lm in matches_parser.parse_live_matches(mt):
                    if lm.event_id and lm.event_id in wl and lm.event_id not in excl:
                        cnt[lm.event_id] += 2
            except ParseError:
                pass

        rhtml = self.storage.cache.cache_get(
            common_parser.URL_RESULTS, self.cfg.cs2_stale_results
        ) or self.storage.cache.cache_get(common_parser.URL_RESULTS, 86400 * 7)
        if rhtml:
            start_ms = (
                datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                * 1000
            )
            for rm in self._finished_schedule_rows(rhtml, start_ms, wl_view, excl):
                if rm.event_id and rm.event_id not in excl:
                    cnt[rm.event_id] += 1

        return [eid for eid, _ in cnt.most_common()]

    async def _recent_finished_event_id(self, *, priority: FetchPriority = "user") -> str | None:
        wl_view = await self.storage.catalog.whitelist_view()
        if not wl_view:
            return None
        excl = set(self.cfg.cs2_force_exclude_events)
        rhtml = self.storage.cache.cache_get(
            common_parser.URL_RESULTS, self.cfg.cs2_stale_results
        ) or self.storage.cache.cache_get(common_parser.URL_RESULTS, 86400 * 7)
        if not rhtml:
            try:
                rhtml = await self.fetcher.get_html(
                    common_parser.URL_RESULTS,
                    wait_selector=".result-con",
                    max_age=self.cfg.cs2_cache_results_ttl,
                    stale_age=self.cfg.cs2_stale_results,
                    priority=priority,
                )
            except FetchError:
                rhtml = None
        if not rhtml:
            return None
        try:
            for rm in matches_parser.parse_results(rhtml):
                eid = _wl_id_for_result(rm.event_id, rm.url, rm.event_name, wl_view)
                if eid and eid in wl_view and eid not in excl:
                    return eid
        except ParseError:
            return None
        return None

    def _fill_live_series_scores(
        self,
        sched: EventSchedule,
        live_urls: dict[str, str],
    ) -> None:
        for mu in _iter_matchups(sched):
            if not mu.live:
                continue
            detail = self._cached_match(
                live_urls.get(mu.match_id or "") or mu.url,
                mu.match_id or "",
            )
            if detail is None:
                continue
            if not mu.best_of:
                mu.best_of = detail.best_of
            if detail.best_of > 1:
                mu.score1, mu.score2 = detail.series1, detail.series2

    async def _bracket_fallback(self, eid: str, name: str) -> CommandResult:
        rows: list[ScheduledMatch] = []
        try:
            mhtml = await self.fetcher.get_html(
                f"{HLTV_BASE}/events/{eid}/matches",
                wait_selector=".match",
                max_age=self.cfg.cs2_cache_event_page_ttl,
                stale_age=self.cfg.cs2_stale_event_page,
                priority="user",
            )
        except FetchError:
            mhtml = None
        if mhtml:
            try:
                mt = common_parser.parse_tree(mhtml)
                rows.extend(
                    m for m in matches_parser.parse_upcoming_matches(mt) if m.team1 and m.team2
                )
                for lm in matches_parser.parse_live_matches(mt):
                    if not (lm.team1 and lm.team2):
                        continue
                    sm = ScheduledMatch(
                        match_id=lm.match_id,
                        event_id=lm.event_id,
                        event_name=lm.event_name,
                        event_logo=lm.event_logo,
                        team1=lm.team1,
                        team2=lm.team2,
                        start_unix=0,
                        best_of=lm.best_of,
                        team1_logo=lm.team1_logo,
                        team2_logo=lm.team2_logo,
                        status="live",
                        score1=lm.score1,
                        score2=lm.score2,
                        url=lm.url,
                    )
                    detail = self._cached_match(lm.url, lm.match_id)
                    if detail is not None:
                        sm.best_of = f"bo{detail.best_of}"
                        if detail.best_of > 1:
                            sm.score1, sm.score2 = detail.series1, detail.series2
                    rows.append(sm)
            except ParseError:
                pass

        try:
            rhtml = await self.fetcher.get_html(
                f"{common_parser.URL_RESULTS}?event={eid}",
                wait_selector=".result-con",
                max_age=self.cfg.cs2_cache_results_ttl,
                stale_age=self.cfg.cs2_stale_results,
                priority="user",
            )
        except FetchError:
            rhtml = None
        if rhtml:
            try:
                rows.extend(rm.to_scheduled() for rm in matches_parser.parse_results(rhtml))
            except ParseError:
                pass

        if not rows:
            return CommandResult.text(f"「{name}」暂无可展示的赛程")

        need: list[str] = []
        seen: set[str] = set()
        for m in rows:
            for u in m.logo_urls():
                if u not in seen and not self.storage.cache.has_logo(u):
                    need.append(u)
                    seen.add(u)
        if need:
            self.fetcher.spawn_logos(common_parser.URL_MATCHES, need, priority="warm")

        vrs = await self._vrs_ranks()
        try:
            png = await render_schedule_card(
                self.renderer,
                rows,
                _now_text(),
                title=name,
                subtitle="全部比赛",
                vrs=vrs,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 赛程兜底渲染失败: %s", exc)
            return CommandResult.error("渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(png, summary=f"已发送 CS2 赛程卡片：{name}。")

    async def _build_bracket_result(
        self,
        eid: str,
        slug: str,
        name: str,
    ) -> CommandResult:
        url = f"{HLTV_BASE}/events/{eid}/{slug or 'x'}"
        try:
            html = await self.fetcher.get_html(
                url,
                wait_selector=".event-hub-title, .swiss-visual-container, .slotted-bracket-placeholder",
                max_age=self.cfg.cs2_cache_event_page_ttl,
                stale_age=self.cfg.cs2_stale_event_page,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] 抓取赛事页失败 %s: %s", eid, exc)
            return CommandResult.error(
                "抓取赛事页失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )
        if not html:
            return CommandResult.error(
                "抓取赛事页失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )

        live_ids: set[str] = set()
        live_urls: dict[str, str] = {}
        mtree: Any = None
        try:
            mhtml = await self.fetcher.get_html(
                common_parser.URL_MATCHES,
                wait_selector=".match",
                max_age=self.cfg.cs2_cache_matches_ttl,
                stale_age=self.cfg.cs2_stale_matches,
                priority="user",
            )
        except FetchError:
            mhtml = None
        if mhtml:
            try:
                mtree = common_parser.parse_tree(mhtml)
                lives = matches_parser.parse_live_matches(mtree)
                live_ids = {lm.match_id for lm in lives if lm.match_id}
                live_urls = {lm.match_id: lm.url for lm in lives if lm.url}
            except ParseError:
                mtree = None

        try:
            sched = events_parser.parse_event_schedule(
                html,
                eid,
                live_ids=live_ids,
                matches_tree=mtree,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 赛程解析失败 %s: %s", eid, exc)
            return CommandResult.error(
                "解析赛事页失败(HLTV 页面结构可能有变)，稍后再试",
                error_code="parse_error",
            )

        self._fill_live_series_scores(sched, live_urls)
        if not sched.name:
            sched.name = name
        if not sched.has_structure():
            return await self._bracket_fallback(eid, sched.name or name)

        need = [u for u in sched.logo_urls() if not self.storage.cache.has_logo(u)]
        if need:
            self.fetcher.spawn_logos(url, need, priority="warm")

        vrs = await self._vrs_ranks()
        try:
            png = await render_event_schedule_card(
                self.renderer,
                sched,
                _now_text(),
                vrs=vrs,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 赛程卡渲染失败 %s: %s", eid, exc)
            return CommandResult.error("赛程卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(
            png,
            summary=f"已发送 CS2 赛程卡片：{sched.name or name}。",
        )

    async def _handle_bracket(self, arg: str | None) -> CommandResult:
        wl = await self.storage.catalog.whitelist_view()
        ongoing = await self._ongoing_event_ids()
        excl = set(self.cfg.cs2_force_exclude_events)

        if arg:
            al = arg.lower().strip()
            ongoing_pool = {eid: v for eid, v in wl.items() if eid in ongoing}
            all_pool = {eid: v for eid, v in wl.items() if eid not in excl}

            def _match_pool(pool: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
                exact = [
                    (eid, v)
                    for eid, v in pool.items()
                    if al == eid
                    or al == str(v.get("slug") or "").lower()
                    or al == str(v.get("name") or "").lower()
                ]
                if exact:
                    return exact
                if len(al) >= 2:
                    return [
                        (eid, v)
                        for eid, v in pool.items()
                        if al in str(v.get("slug") or "").lower()
                        or al in str(v.get("name") or "").lower()
                    ]
                return []

            matched = _match_pool(ongoing_pool) or _match_pool(all_pool)
            if not matched:
                if ongoing:
                    ev_names = "、".join(str(wl.get(e, {}).get("name") or e) for e in sorted(ongoing))
                    return CommandResult.error(
                        f"「{arg}」不在当前正在进行的赛事里。\n"
                        f"正在进行:{ev_names}。想看未来赛程用 /cs2 赛事。",
                        error_code="event_not_found",
                    )
                return CommandResult.text(
                    "当前没有正在进行的顶级赛事 🌙\n想看未来赛程可用 /cs2 赛事。"
                )

            if len(matched) > 1:
                major_keys = {
                    events_parser.major_base_key(
                        str(v.get("name") or ""), str(v.get("slug") or "")
                    )
                    for _, v in matched
                }
                if len(major_keys) == 1 and next(iter(major_keys)) is not None:
                    active = await self._active_whitelist_events()
                    active_rank = {aeid: idx for idx, aeid in enumerate(active)}
                    matched.sort(
                        key=lambda item: (
                            0 if item[0] in active_rank else 1,
                            active_rank.get(item[0], 999),
                            0 if item[0] in ongoing else 1,
                            -(
                                int(
                                    (
                                        events_parser.parse_major_stage_info(
                                            str(item[1].get("name") or ""),
                                            str(item[1].get("slug") or ""),
                                        )
                                        or {}
                                    ).get("stage_order", 4)
                                )
                            ),
                        )
                    )
                else:
                    ev_names = "、".join(str(v.get("name") or "") for _, v in matched[:6])
                    return CommandResult.error(
                        f"「{arg}」匹配到多个赛事:{ev_names}。请写得更具体。",
                        error_code="ambiguous_event",
                    )

            eid, info = matched[0]
            slug, name = str(info.get("slug") or ""), str(info.get("name") or "")
        else:
            if not ongoing:
                recent_eid = await self._recent_finished_event_id()
                if not recent_eid:
                    return CommandResult.text(
                        "当前没有正在进行的顶级赛事 🌙\n想看未来赛程可用 /cs2 赛事。"
                    )
                eid = recent_eid
            elif len(ongoing) == 1:
                eid = next(iter(ongoing))
            else:
                active = [aeid for aeid in await self._active_whitelist_events() if aeid in ongoing]
                rest = sorted(oeid for oeid in ongoing if oeid not in active)
                eid = (active + rest)[0]
            info = wl.get(eid, {})
            slug, name = str(info.get("slug") or ""), str(info.get("name") or "")

        # Single-flight coalescing on instance-scoped self._inflight_schedules:
        # strictly wrapped in try...finally with set_result/set_exception -> zero duplicates, zero hangs!
        existing = self._inflight_schedules.get(eid)
        if existing is not None and not existing.done():
            try:
                return await asyncio.shield(existing)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                return CommandResult.error("赛事赛程获取失败，请稍后再试", error_code="bracket_error")

        loop = asyncio.get_running_loop()
        inflight_fut: asyncio.Future[CommandResult] = loop.create_future()
        inflight_fut.add_done_callback(_consume_future_exception)
        self._inflight_schedules[eid] = inflight_fut
        try:
            result = await self._build_bracket_result(eid, slug, name)
            if not inflight_fut.done():
                inflight_fut.set_result(result)
            return result
        except BaseException as exc:
            if not inflight_fut.done():
                if isinstance(exc, Exception):
                    inflight_fut.set_exception(exc)
                else:
                    inflight_fut.set_exception(RuntimeError("bracket request cancelled"))
            raise
        finally:
            if self._inflight_schedules.get(eid) is inflight_fut:
                self._inflight_schedules.pop(eid, None)

    # ————————————————————————— H2H / Player / Team / Compare —————————————————————————

    async def _handle_h2h(
        self,
        ctx: CommandContext,
        t1_query: str,
        t2_query: str,
    ) -> CommandResult:
        if not t1_query or not t2_query:
            return CommandResult.error(
                "用法:/cs2 交手 <战队A> <战队B>，例如 /cs2 交手 Vitality Spirit",
                error_code="invalid_usage",
            )

        teams = await self.storage.catalog.all_index_teams()

        async def _resolve_one(query: str) -> tuple[SearchTeam | None, CommandResult | None]:
            res = names.resolve_team_local(query, teams)
            if res.status not in ("ok", "ambiguous"):
                res = await names.resolve_team(self.fetcher, query, teams)
            if res.status == "error":
                return None, CommandResult.error(
                    f"查询战队「{query}」失败，请稍后再试",
                    error_code="search_error",
                )
            if res.status == "ambiguous":
                lines = _detail_candidate_lines("team", res.candidates)
                return None, CommandResult.error(
                    f"「{query}」匹配到多个战队，请用更精确的名称重发:\n{lines}",
                    error_code="ambiguous_team",
                )
            if res.status == "none" or res.team is None:
                return None, CommandResult.error(
                    f"未找到战队「{query}」",
                    error_code="team_not_found",
                )
            if not res.team.id.isascii() or not res.team.id.isdecimal():
                return None, CommandResult.error(
                    f"战队「{query}」ID 无效",
                    error_code="invalid_team_id",
                )
            return res.team, None

        team1, err1 = await _resolve_one(t1_query)
        if err1 is not None or team1 is None:
            return err1 or CommandResult.error(f"未找到战队「{t1_query}」", error_code="team_not_found")

        team2, err2 = await _resolve_one(t2_query)
        if err2 is not None or team2 is None:
            return err2 or CommandResult.error(f"未找到战队「{t2_query}」", error_code="team_not_found")

        if team1.id == team2.id:
            return CommandResult.error("两支战队不能相同哦", error_code="same_team")

        await self._notify_progress(ctx, f"正在查询 {team1.name} vs {team2.name} 的交手历史…")
        url = f"{common_parser.URL_RESULTS}?team={team1.id}&team={team2.id}"
        try:
            html = await self.fetcher.get_html(
                url,
                wait_selector=".results-all",
                max_age=3600,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] H2H 历史抓取失败: %s", exc)
            return CommandResult.error("H2H 历史抓取失败，请稍后再试", error_code="fetch_error")
        if not html:
            return CommandResult.error(
                "未能获取到交手历史页面(可能被 Cloudflare 拦截)，请稍后再试",
                error_code="fetch_error",
            )

        try:
            summary = profiles_parser.parse_h2h_summary(
                html,
                team1.name,
                team2.name,
                team1_id=team1.id,
                team2_id=team2.id,
            )
        except ParseError as exc:
            logger.warning("[cs2.queries] H2H 解析失败: %s", exc)
            return CommandResult.error("交手历史页面解析失败，请稍后再试", error_code="parse_error")

        summary.team1_players = await self.storage.catalog.get_team_roster(team1.name, team1.id)
        summary.team2_players = await self.storage.catalog.get_team_roster(team2.name, team2.id)

        local_logo1 = await self.storage.catalog.get_team_logo(team1.name, team1.id) or team1.logo_url
        local_logo2 = await self.storage.catalog.get_team_logo(team2.name, team2.id) or team2.logo_url
        if local_logo1:
            summary.team1_logo = local_logo1
        if local_logo2:
            summary.team2_logo = local_logo2

        need_logos = [u for u in summary.logo_urls() if not self.storage.cache.has_logo(u)]
        if need_logos:
            self.fetcher.spawn_logos(url, need_logos, priority="warm")

        vrs = await self._vrs_ranks()
        try:
            png = await render_h2h_card(
                self.renderer,
                summary,
                f"{_now_text()} 北京时间",
                vrs=vrs,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] H2H 卡片渲染失败: %s", exc)
            return CommandResult.error("H2H 卡片渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(
            png,
            summary=f"已发送 {team1.name} vs {team2.name} 的历史交手卡片。",
        )

    async def _handle_player_detail(self, ctx: CommandContext, name: str) -> CommandResult:
        if not name:
            return CommandResult.error(
                "用法:/cs2 查询 选手 <名字>，例如 /cs2 查询 选手 s1mple",
                error_code="invalid_usage",
            )
        players = await self.storage.catalog.all_index_players()
        res = names.resolve_player_local(name, players)
        if res.status not in ("ok", "ambiguous"):
            res = await names.resolve_player(self.fetcher, name, players)
        if res.status == "error":
            return CommandResult.error("HLTV 搜索暂时不可用，请稍后再试", error_code="search_error")
        if res.status == "ambiguous":
            lines = _detail_candidate_lines("player", res.candidates)
            return CommandResult.error(
                f"找到多个选手，请用更精确的昵称重发:\n{lines}",
                error_code="ambiguous_player",
            )
        if res.status == "none" or res.player is None:
            return CommandResult.error(f"没有找到选手「{name}」", error_code="player_not_found")

        player = res.player
        if not player.id.isascii() or not player.id.isdecimal():
            return CommandResult.error("选手 ID 无效", error_code="invalid_player_id")

        await self._notify_progress(ctx, f"正在查询 {player.nick} 的近期数据…")
        slug = _slugify_nick(player.nick)
        profile_url = f"{HLTV_BASE}/player/{player.id}/{slug}"
        matches_url = f"{HLTV_BASE}/stats/players/matches/{player.id}/{slug}"

        try:
            profile_html = await self.fetcher.get_html(
                profile_url,
                wait_selector=".playerProfile",
                max_age=self.cfg.cs2_cache_event_page_ttl,
                stale_age=self.cfg.cs2_stale_event_page,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] 选手详情抓取失败 %s: %s", player.nick, exc)
            return CommandResult.error("选手详情抓取失败，请稍后再试", error_code="fetch_error")
        if not profile_html:
            return CommandResult.error(
                "HLTV 选手页抓取失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )

        try:
            profile = profiles_parser.parse_player_profile(profile_html, player.id)
        except ParseError as exc:
            logger.warning("[cs2.queries] 选手主页解析失败 %s: %s", player.nick, exc)
            return CommandResult.error("HLTV 选手页解析失败，请稍后再试", error_code="parse_error")
        if not profile.nick:
            profile.nick = player.nick

        is_inactive_recent = (
            profile.maps in (None, 0) and profile.rating is None and not profile.role_stats
        )

        async def _fetch_optional_career_stats() -> str | None:
            if not is_inactive_recent:
                return None
            career_url = (
                profile.stats_url
                if (profile.stats_url and "startDate=" not in profile.stats_url)
                else f"{HLTV_BASE}/stats/players/{player.id}/{slug}"
            )
            try:
                return await asyncio.wait_for(
                    self.fetcher.get_html(
                        career_url,
                        wait_selector=".player-summary-stat-box, .stats-row, .summaryStatBreakdown",
                        max_age=self.cfg.cs2_cache_event_page_ttl,
                        stale_age=self.cfg.cs2_stale_event_page,
                        priority="user",
                        allow_fallback=True,
                    ),
                    timeout=20.0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.queries] 选手生涯统计页抓取失败 %s: %s", player.nick, exc)
                return None

        async def _fetch_optional_matches() -> str | None:
            try:
                return await asyncio.wait_for(
                    self.fetcher.get_html(
                        matches_url,
                        wait_selector=".stats-table",
                        max_age=self.cfg.cs2_cache_event_page_ttl,
                        stale_age=self.cfg.cs2_stale_event_page,
                        priority="user",
                        allow_fallback=True,
                    ),
                    timeout=15.0,
                )
            except Exception:  # noqa: BLE001
                return None

        async def _fetch_avatar() -> bytes | None:
            if not profile.avatar:
                return None
            try:
                return await asyncio.wait_for(
                    self.fetcher.fetch_bytes(profile.avatar, priority="user"),
                    timeout=10.0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.queries] 选手定妆照抓取失败 %s: %s", profile.avatar, exc)
                return None

        career_html, matches_html, avatar_bytes = await asyncio.gather(
            _fetch_optional_career_stats(),
            _fetch_optional_matches(),
            _fetch_avatar(),
        )
        if isinstance(career_html, str) and career_html:
            try:
                profiles_parser.enrich_player_profile_stats(
                    profile, career_html, is_career_fallback=True
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.queries] 选手生涯统计解析失败 %s: %s", player.nick, exc)
        if isinstance(matches_html, str) and matches_html:
            try:
                profiles_parser.enrich_player_profile_matches(profile, matches_html)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.queries] 选手近场战绩解析失败 %s: %s", player.nick, exc)

        if profile.team_logo and not self.storage.cache.has_logo(profile.team_logo):
            self.fetcher.spawn_logos(profile_url, [profile.team_logo], priority="warm")

        try:
            png = await render_player_profile_card(
                self.renderer,
                profile,
                _now_text(),
                avatar_bytes=avatar_bytes,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 选手详情卡渲染失败: %s", exc)
            return CommandResult.error("选手详情卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(png, summary=f"已发送选手 {profile.nick} 的详情卡片。")

    async def _handle_player_compare(
        self,
        ctx: CommandContext,
        queries: list[str],
    ) -> CommandResult:
        if len(queries) < 2:
            return CommandResult.error(
                "用法:/cs2 对比 <选手A> <选手B> [选手C]，例如 /cs2 对比 ZywOo donk",
                error_code="invalid_usage",
            )
        if len(queries) > 3:
            return CommandResult.error(
                "同屏对比最多支持 3 名选手，例如 /cs2 对比 ZywOo donk m0NESY",
                error_code="too_many_players",
            )

        deadline = time.monotonic() + _COMPARE_TOTAL_BUDGET_SECONDS

        def _remaining(cap: float) -> float:
            return max(0.0, min(cap, deadline - time.monotonic()))

        players_index = await self.storage.catalog.all_index_players()
        resolved: list[SearchPlayer] = []
        for q in queries:
            res = names.resolve_player_local(q, players_index)
            if res.status not in ("ok", "ambiguous"):
                budget = _remaining(12.0)
                if budget <= 0.5:
                    return CommandResult.error("选手对比查询超时，请稍后再试", error_code="timeout")
                try:
                    res = await asyncio.wait_for(
                        names.resolve_player(self.fetcher, q, players_index),
                        timeout=budget,
                    )
                except asyncio.TimeoutError:
                    return CommandResult.error("HLTV 搜索超时，请稍后再试", error_code="timeout")
            if res.status == "error":
                return CommandResult.error("HLTV 搜索暂时不可用，请稍后再试", error_code="search_error")
            if res.status == "ambiguous":
                lines = _detail_candidate_lines("player", res.candidates)
                return CommandResult.error(
                    f"「{q}」匹配到多个选手，请用更精确的昵称重发:\n{lines}",
                    error_code="ambiguous_player",
                )
            if res.status == "none" or res.player is None:
                return CommandResult.error(f"没有找到选手「{q}」", error_code="player_not_found")
            if not res.player.id.isascii() or not res.player.id.isdecimal():
                return CommandResult.error(f"选手「{q}」ID 无效", error_code="invalid_player_id")
            resolved.append(res.player)

        if len({p.id for p in resolved}) < len(resolved):
            return CommandResult.error("对比的选手不能相同哦", error_code="duplicate_player")

        title_str = " vs ".join(p.nick for p in resolved)
        await self._notify_progress(ctx, f"正在对比 {title_str} 的近期数据…")

        # Stage 1: Fetch player profiles concurrently with bounded semaphore & bounded total timeout
        profile_sem = asyncio.Semaphore(_COMPARE_PROFILE_CONCURRENCY)

        async def _fetch_profile_one(player: SearchPlayer) -> PlayerProfile | None:
            slug = _slugify_nick(player.nick)
            profile_url = f"{HLTV_BASE}/player/{player.id}/{slug}"
            async with profile_sem:
                budget = _remaining(20.0)
                if budget <= 0.5:
                    return None
                try:
                    html = await asyncio.wait_for(
                        self.fetcher.get_html(
                            profile_url,
                            wait_selector=".playerProfile",
                            max_age=self.cfg.cs2_cache_event_page_ttl,
                            stale_age=self.cfg.cs2_stale_event_page,
                            priority="user",
                        ),
                        timeout=budget,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2.queries] 对比选手主页抓取失败 %s: %s", player.nick, exc)
                    return None
                if not html:
                    return None
                try:
                    prof = profiles_parser.parse_player_profile(html, player.id)
                except ParseError as exc:
                    logger.warning("[cs2.queries] 对比选手主页解析失败 %s: %s", player.nick, exc)
                    return None
                if not prof.nick:
                    prof.nick = player.nick
                return prof

        raw_profiles = await asyncio.gather(*(_fetch_profile_one(p) for p in resolved))
        profiles: list[PlayerProfile] = []
        for player, prof in zip(resolved, raw_profiles, strict=False):
            if prof is None:
                return CommandResult.error(
                    f"HLTV 选手「{player.nick}」页面抓取失败(可能被 Cloudflare 拦截或超时)，稍后再试",
                    error_code="fetch_error",
                )
            profiles.append(prof)

        # Stage 2: Optional stats enrichment & avatars concurrently with bounded semaphore,
        # strict remaining budget, and clean graceful fallback if stats page is blocked/timed-out.
        enrich_sem = asyncio.Semaphore(_COMPARE_ENRICH_CONCURRENCY)

        async def _enrich_one(
            player: SearchPlayer,
            profile: PlayerProfile,
        ) -> bytes | None:
            slug = _slugify_nick(player.nick)
            is_career_fallback = (
                profile.maps in (None, 0) and profile.rating is None and not profile.role_stats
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
                        else f"{HLTV_BASE}/stats/players/{player.id}/{slug}"
                    )
                elif profile.stats_url and "startDate=" in profile.stats_url:
                    stats_url = profile.stats_url
                else:
                    end_d = datetime.now(CN_TZ).date()
                    start_d = end_d - timedelta(days=90)
                    stats_url = (
                        f"{HLTV_BASE}/stats/players/{player.id}/{slug}"
                        f"?startDate={start_d.isoformat()}&endDate={end_d.isoformat()}"
                    )
                async with enrich_sem:
                    budget = _remaining(15.0)
                    if budget <= 1.0:
                        return None, is_career_fallback
                    try:
                        html = await asyncio.wait_for(
                            self.fetcher.get_html(
                                stats_url,
                                wait_selector=".player-summary-stat-box, .stats-row, .summaryStatBreakdown",
                                max_age=self.cfg.cs2_cache_event_page_ttl,
                                stale_age=self.cfg.cs2_stale_event_page,
                                priority="user",
                                allow_fallback=True,
                            ),
                            timeout=budget,
                        )
                        return html, is_career_fallback
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[cs2.queries] 对比选手统计页抓取失败(优雅降级) %s: %s",
                            player.nick,
                            exc,
                        )
                        return None, is_career_fallback

            async def _fetch_optional_avatar() -> bytes | None:
                if not profile.avatar:
                    return None
                budget = _remaining(8.0)
                if budget <= 0.5:
                    return None
                try:
                    return await asyncio.wait_for(
                        self.fetcher.fetch_bytes(profile.avatar, priority="user"),
                        timeout=budget,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2.queries] 选手定妆照抓取失败 %s: %s", profile.avatar, exc)
                    return None

            (stats_html, career_mode), avatar_bytes = await asyncio.gather(
                _fetch_optional_stats(),
                _fetch_optional_avatar(),
            )
            if isinstance(stats_html, str) and stats_html:
                try:
                    profiles_parser.enrich_player_profile_stats(
                        profile, stats_html, is_career_fallback=career_mode
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2.queries] 对比统计解析失败(优雅降级) %s: %s", player.nick, exc)
            return avatar_bytes

        enrich_budget = _remaining(25.0)
        if enrich_budget > 1.0:
            try:
                avatars = list(
                    await asyncio.wait_for(
                        asyncio.gather(
                            *(
                                _enrich_one(p, prof)
                                for p, prof in zip(resolved, profiles, strict=False)
                            )
                        ),
                        timeout=enrich_budget,
                    )
                )
            except asyncio.TimeoutError:
                logger.warning("[cs2.queries] 对比选手扩展统计整体超时，回退至已抓取主页数据")
                avatars = [None] * len(profiles)
        else:
            avatars = [None] * len(profiles)

        try:
            png = await render_player_compare_card(
                self.renderer,
                profiles,
                _now_text(),
                avatars,
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 选手对比卡渲染失败: %s", exc)
            return CommandResult.error("选手对比卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(
            png,
            summary=f"已发送 {title_str} 的选手数据对比卡片。",
        )

    async def _handle_team_detail(self, ctx: CommandContext, name: str) -> CommandResult:
        if not name:
            return CommandResult.error(
                "用法:/cs2 查询 战队 <名字>，例如 /cs2 查询 战队 NAVI",
                error_code="invalid_usage",
            )
        teams = await self.storage.catalog.all_index_teams()
        res = names.resolve_team_local(name, teams)
        if res.status not in ("ok", "ambiguous"):
            res = await names.resolve_team(self.fetcher, name, teams)
        if res.status == "error":
            return CommandResult.error("HLTV 搜索暂时不可用，请稍后再试", error_code="search_error")
        if res.status == "ambiguous":
            lines = _detail_candidate_lines("team", res.candidates)
            return CommandResult.error(
                f"找到多个战队，请用更精确的名称重发:\n{lines}",
                error_code="ambiguous_team",
            )
        if res.status == "none" or res.team is None:
            return CommandResult.error(f"没有找到战队「{name}」", error_code="team_not_found")

        team = res.team
        if not team.id.isascii() or not team.id.isdecimal():
            return CommandResult.error("战队 ID 无效", error_code="invalid_team_id")

        await self._notify_progress(ctx, f"正在查询 {team.name} 的阵容与排名…")
        url = f"{HLTV_BASE}/team/{team.id}/x"
        try:
            html = await self.fetcher.get_html(
                url,
                wait_selector=".teamProfile",
                max_age=self.cfg.cs2_cache_event_page_ttl,
                stale_age=self.cfg.cs2_stale_event_page,
                priority="user",
            )
        except FetchError as exc:
            logger.warning("[cs2.queries] 战队详情抓取失败 %s: %s", team.name, exc)
            return CommandResult.error("战队详情抓取失败，请稍后再试", error_code="fetch_error")
        if not html:
            return CommandResult.error(
                "HLTV 战队页抓取失败(可能被 Cloudflare 拦截)，稍后再试",
                error_code="fetch_error",
            )

        try:
            profile = profiles_parser.parse_team_profile(html, team.id, url=url)
        except ParseError as exc:
            logger.warning("[cs2.queries] 战队主页解析失败 %s: %s", team.name, exc)
            return CommandResult.error("HLTV 战队页解析失败，请稍后再试", error_code="parse_error")
        if not profile.name:
            profile.name = team.name

        if profile.logo_url and not self.storage.cache.has_logo(profile.logo_url):
            self.fetcher.spawn_logos(url, [profile.logo_url], priority="warm")

        try:
            png = await render_team_profile_card(
                self.renderer,
                profile,
                _now_text(),
                logo_resolver=self._logo_resolver,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 战队详情卡渲染失败: %s", exc)
            return CommandResult.error("战队详情卡渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(png, summary=f"已发送战队 {profile.name} 的详情卡片。")

    # ————————————————————————— Admin / Debug Commands —————————————————————————

    async def _roster_status_line(self) -> str:
        ro = await self.storage.catalog.roster_overview()
        when = (
            datetime.fromtimestamp(ro["refreshed_at"], CN_TZ).strftime("%m-%d %H:%M")
            if ro.get("refreshed_at")
            else "—"
        )
        return f"本地名录:{ro['teams']} 战队 / {ro['players']} 选手，上次全量刷新 {when}"

    async def _vrs_status_line(self) -> str:
        if not self.cfg.cs2_vrs_enabled:
            return "Valve 排名:已关闭"
        vo = await self.storage.catalog.vrs_overview()
        when = (
            datetime.fromtimestamp(vo["refreshed_at"], CN_TZ).strftime("%m-%d %H:%M")
            if vo.get("refreshed_at")
            else "—"
        )
        return (
            f"Valve 排名:{vo['teams']} 队(快照 {vo['snapshot'] or '—'}，上次全量刷新 {when}；"
            f"其中 {vo['from_match']} 条来自比赛页实时更新)"
        )

    async def _handle_status(self) -> CommandResult:
        subs = sorted(await self.storage.subs.get_subscriptions())
        all_targets = await self.storage.subs.all_targets()
        wl = await self.storage.catalog.whitelist_view()
        roster_line = await self._roster_status_line()
        vrs_line = await self._vrs_status_line()
        outbox = await self.storage.outbox.overview()
        cache = self.storage.cache.cache_overview()
        fetch_stats = self.fetcher.status_snapshot()
        render_stats = self.renderer.status_snapshot()

        tracker_snap: dict[str, Any] = {}
        if self.tracker is not None and hasattr(self.tracker, "status_snapshot"):
            try:
                raw_snap = self.tracker.status_snapshot()
                if isinstance(raw_snap, dict):
                    tracker_snap = raw_snap
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.queries] 读取 tracker status_snapshot 失败: %s", exc)

        followed_cnt = int(tracker_snap.get("followed_count", 0))
        last_featured = str(tracker_snap.get("last_featured") or "—")
        last_poll = str(tracker_snap.get("last_poll") or "—")
        fail_streak = int(tracker_snap.get("fail_streak", 0))
        raw_sources = tracker_snap.get("sources") or {}
        failing_sources = {
            name: state.get("fail_streak", 0)
            for name, state in raw_sources.items()
            if isinstance(state, dict) and state.get("fail_streak")
        }
        last_error = str(tracker_snap.get("last_error") or "—")

        kind_labels = {
            "map": "单图战报",
            "start": "开赛提醒",
            "morning": "每日晨报",
            "finale": "赛事收官",
            "major_stage": "Major赛段",
            "news": "RSS资讯",
        }
        by_kind_lines: list[str] = []
        by_kind = outbox.get("by_kind") or {}
        for kind, label in kind_labels.items():
            counts = by_kind.get(kind) or {}
            total_k = sum(int(counts.get(s, 0)) for s in ("pending", "retry", "dead", "expired", "sent", "cancelled"))
            if total_k == 0:
                continue
            by_kind_lines.append(
                f"  · {label}({kind}): 待发 {counts.get('pending', 0)} / 重试 {counts.get('retry', 0)} / "
                f"死信 {counts.get('dead', 0)} / 过期 {counts.get('expired', 0)} / "
                f"已发 {counts.get('sent', 0)} / 取消 {counts.get('cancelled', 0)}"
            )

        db_total_bytes = (
            int(cache.get("db_bytes", 0))
            + int(cache.get("wal_bytes", 0))
            + int(cache.get("shm_bytes", 0))
        )
        rcache = render_stats.get("cache") or {}
        browser_state = (
            f"运行中(空闲 {render_stats.get('idle_age_s')}s / 上限 {render_stats.get('idle_timeout_s')}s)"
            if render_stats.get("browser_running")
            else f"空闲已释放(上限 {render_stats.get('idle_timeout_s')}s)"
        )

        lines = [
            "📊 cs2_results v2.0 状态",
            f"订阅群:{subs or '无'}",
            f"调试群:{sorted(self.cfg.cs2_debug_groups) or '无'}",
            f"个人订阅:{len(all_targets)} 条(战队/选手)",
            roster_line,
            vrs_line,
            f"顶级赛事白名单:{len(wl)} 个",
            f"正在追踪直播:{followed_cnt} 场",
            f"磁盘占用:页面 {cache['pages']} 个({_fmt_bytes(cache['pages_bytes'])}) / "
            f"logo {cache['logos']} 个({_fmt_bytes(cache['logos_bytes'])}) / "
            f"outbox {cache['outbox_files']} 份({_fmt_bytes(cache['outbox_bytes'])}) / "
            f"DB+WAL {_fmt_bytes(db_total_bytes)} / 总计 {_fmt_bytes(cache['total_bytes'])}",
            f"内存缓存:页面 {cache['page_mem_entries']} 条({_fmt_bytes(cache['page_mem_bytes'])}) / "
            f"logo URI {cache['logo_mem_entries']} 条({_fmt_bytes(cache['logo_mem_bytes'])})",
            f"统一 Outbox:待发 {outbox['pending']} / 重试 {outbox['retry']} / "
            f"死信 {outbox['dead']} / 过期 {outbox['expired']} / "
            f"已发 {outbox['sent']} / 取消 {outbox['cancelled']} "
            f"(到期 {outbox['due']} / 占锁 {outbox['claimed']} / 载荷 {outbox['payload_batches']} 批 {_fmt_bytes(outbox['payload_bytes'])})",
            *by_kind_lines,
            f"渲染引擎:后端 {render_stats.get('backend')} · {browser_state} · "
            f"本地 {render_stats.get('local_renders', 0)} / T2I {render_stats.get('t2i_renders', 0)} / "
            f"本地失败 {render_stats.get('local_failures', 0)} · "
            f"PNG缓存 {rcache.get('entries', 0)}/{rcache.get('max_entries', 0)} "
            f"({_fmt_bytes(int(rcache.get('bytes', 0)))}, 命中 {rcache.get('hits', 0)} / 未中 {rcache.get('misses', 0)})",
            f"HLTV 抓取窗口:尝试 {fetch_stats['attempts']} / 成功 {fetch_stats['success']} / "
            f"失败 {fetch_stats['errors']} / CF {fetch_stats['challenges']} / "
            f"抑制 {fetch_stats['suppressed']}",
            f"HLTV 节流:{float(fetch_stats['attempts_per_hour']):.1f} 次/小时 · "
            f"RPM {fetch_stats.get('rpm_used', 0)}/{fetch_stats.get('rpm_limit', 0)} · "
            f"门禁活跃 {fetch_stats.get('gate_active', 0)} / 排队 {fetch_stats.get('gate_queued', 0)} · "
            f"CF 退避 {float(fetch_stats['backoff_remaining']) / 60:.1f} 分钟",
            f"上次刷新白名单:{last_featured} · 上次轮询:{last_poll}",
            f"连续失败:{fail_streak} · 失败来源:{failing_sources or '无'}",
            f"最近错误:{last_error}",
        ]
        return CommandResult.text("\n".join(lines))

    async def _handle_verify(self, ctx: CommandContext) -> CommandResult:
        await self._notify_progress(ctx, "正在执行 HLTV 只读连通性与风控状态探测…")
        try:
            probe = await self.fetcher.check_health()
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 连通性探测异常: %s", exc)
            return CommandResult.error(f"连通性探测异常: {exc}", error_code="health_check_error")

        backoff_min = self.fetcher.backoff_remaining_seconds() / 60.0
        if probe.ok:
            return CommandResult.text(
                f"HLTV 连通性探测通过 ✅ (HTTP {probe.status_code or 200}, "
                f"耗时 {probe.latency_ms:.0f} ms)\n{probe.message}"
            )
        status_note = f"HTTP {probe.status_code}" if probe.status_code else "无响应"
        extra = f"\n当前退避剩余: {backoff_min:.1f} 分钟" if backoff_min > 0 else ""
        return CommandResult.error(
            f"HLTV 连通性探测未通过 ({status_note}, 耗时 {probe.latency_ms:.0f} ms): "
            f"{probe.message}{extra}",
            error_code="blocked" if probe.blocked else "network_error",
        )

    async def _render_morning_report_preview(self) -> bytes | None:
        if self.tracker is not None:
            for attr in ("render_morning_report_card_data", "render_morning_report"):
                fn = getattr(self.tracker, attr, None)
                if callable(fn):
                    return await fn()

        now = datetime.now(CN_TZ)
        date_str = now.strftime("%Y-%m-%d")
        yesterday_start_ms = (
            (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            * 1000
        )
        today_end_ms = now.replace(hour=23, minute=59, second=59, microsecond=0).timestamp() * 1000
        wl_view = await self.storage.catalog.whitelist_view()
        wl = set(wl_view.keys())
        excl = set(self.cfg.cs2_force_exclude_events)

        yesterday_matches: list[ScheduledMatch] = []
        today_matches: list[ScheduledMatch] = []

        try:
            rhtml = await self.fetcher.get_html(
                common_parser.URL_RESULTS,
                wait_selector=".result-con",
                max_age=self.cfg.cs2_cache_results_ttl,
                stale_age=self.cfg.cs2_stale_results,
                priority="user",
            )
        except FetchError:
            rhtml = None
        if rhtml:
            yesterday_matches = self._finished_schedule_rows(rhtml, yesterday_start_ms, wl_view, excl)

        try:
            mhtml = await self.fetcher.get_html(
                common_parser.URL_MATCHES,
                wait_selector=".match",
                max_age=self.cfg.cs2_cache_matches_ttl,
                stale_age=self.cfg.cs2_stale_matches,
                priority="user",
            )
        except FetchError:
            mhtml = None
        if mhtml:
            try:
                mtree = common_parser.parse_tree(mhtml)
                today_matches = [
                    m
                    for m in matches_parser.parse_upcoming_matches(mtree)
                    if m.event_id
                    and m.event_id in wl
                    and m.event_id not in excl
                    and m.team1
                    and m.team2
                    and (not m.start_unix or m.start_unix <= today_end_ms)
                ]
                today_matches.extend(self._live_schedule_rows(mtree, wl, excl))
            except ParseError:
                pass

        vrs = await self._vrs_ranks()
        try:
            return await render_morning_report_card(
                self.renderer,
                date_str,
                yesterday_matches,
                today_matches,
                _now_text(),
                report_time=self.cfg.cs2_morning_report_time,
                vrs=vrs,
                logo_resolver=self._logo_resolver,
            )
        finally:
            self.storage.cache.end_render_touches()

    async def _handle_test(self, ctx: CommandContext, arg: str | None) -> CommandResult:
        if arg and arg.strip().lower() in ("晨报", "morning", "早报"):
            await self._notify_progress(ctx, "正在生成每日晨报测试卡片…")
            try:
                png = await self._render_morning_report_preview()
            except Exception as exc:  # noqa: BLE001
                logger.exception("[cs2.queries] 每日晨报测试渲染失败: %s", exc)
                png = None
            if not png:
                return CommandResult.error(
                    "每日晨报渲染失败，请检查 HLTV 网络或日志",
                    error_code="render_error",
                )
            return CommandResult.image(png, summary="已生成每日晨报测试卡片。")

        url = hltv_match_url(arg) if arg else None
        if arg and not url:
            return CommandResult.error(
                "只接受 HLTV 比赛 ID，或 https://www.hltv.org/matches/... 链接",
                error_code="invalid_url",
            )

        if not url:
            try:
                html = await self.fetcher.get_html(
                    common_parser.URL_MATCHES,
                    wait_selector=".match",
                    max_age=self.cfg.cs2_cache_matches_ttl,
                    priority="user",
                )
            except FetchError:
                html = None
            if not html:
                return CommandResult.error(
                    "抓 /matches 失败(可能被 Cloudflare 拦截)，稍后再试",
                    error_code="fetch_error",
                )
            wl = await self.storage.catalog.whitelist_event_ids()
            excl = set(self.cfg.cs2_force_exclude_events)
            try:
                live_all = matches_parser.parse_live_matches(html)
            except ParseError:
                return CommandResult.error("解析 /matches 失败，请稍后再试", error_code="parse_error")
            live_wl = [
                lm
                for lm in live_all
                if lm.event_id and lm.event_id in wl and lm.event_id not in excl
            ]
            pick = live_wl or live_all
            if not pick:
                return CommandResult.error(
                    "当前 HLTV 没有正在直播的比赛。可带比赛 ID/URL 测试，例:/cs2 测试 2395449",
                    error_code="no_live_match",
                )
            url = pick[0].url

        try:
            match_html = await self.fetcher.get_html(
                url,
                wait_selector=".mapholder",
                priority="user",
            )
        except FetchError:
            match_html = None
        if not match_html:
            return CommandResult.error("抓比赛页失败，稍后再试", error_code="fetch_error")

        try:
            match = matches_parser.parse_match(match_html, url=url)
        except ParseError as exc:
            logger.warning("[cs2.queries] 测试比赛页解析失败 %s: %s", url, exc)
            return CommandResult.error("比赛页解析失败，请稍后再试", error_code="parse_error")

        if match.vrs and match.vrs.rows:
            vrs_pairs: list[tuple[str, int, int | None]] = []
            for row in match.vrs.rows:
                cell = row.current
                if row.name and cell and cell.rank:
                    vrs_pairs.append((row.name, cell.rank, _parse_vrs_points_int(cell.points)))
            if vrs_pairs:
                try:
                    await self.storage.catalog.note_vrs_from_match(vrs_pairs)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[cs2.queries] 写入测试比赛 VRS 失败: %s", exc)

        need = [u for u in match.logo_urls() if not self.storage.cache.has_logo(u)]
        if need:
            try:
                await self.fetcher.get_logos(match.url, need, priority="live")
            except Exception:  # noqa: BLE001
                pass

        finished = [i for i, m in enumerate(match.maps) if m.finished]
        if not finished:
            return CommandResult.error(
                f"{match.team1} vs {match.team2}:还没有打完的图",
                error_code="no_finished_map",
            )

        vrs = await self._vrs_ranks()
        try:
            png = await render_map_card(
                self.renderer,
                match,
                finished[-1],
                f"{_now_text()} 北京时间(测试)",
                vrs=vrs,
                logo_resolver=self._logo_resolver,
            )
        except (RenderError, Cs2Error, Exception) as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 测试渲染失败: %s", exc)
            return CommandResult.error("渲染失败，请稍后再试", error_code="render_error")
        finally:
            self.storage.cache.end_render_touches()

        return CommandResult.image(
            png,
            summary=f"已生成 {match.team1} vs {match.team2} 测试战报卡片。",
        )

    async def _handle_retry_delivery(self, batch_id: str | None) -> CommandResult:
        try:
            replayed = await self.storage.outbox.replay_dead(batch_id=batch_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 重试死信投递失败: %s", exc)
            return CommandResult.error(f"重试投递失败: {exc}", error_code="storage_error")
        scope = f"（批次 {batch_id}）" if batch_id else ""
        return CommandResult.text(f"已重新激活 {replayed} 条死信投递{scope}")

    async def _handle_refresh_roster(self, ctx: CommandContext) -> CommandResult:
        if self.tracker is None or not hasattr(self.tracker, "refresh_roster"):
            return CommandResult.error("追踪服务尚未初始化", error_code="service_unavailable")
        await self._notify_progress(ctx, "正在刷新名录(抓一次世界排行榜)…")
        try:
            result = await self.tracker.refresh_roster(force=True, priority="user")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] 名录强制刷新失败: %s", exc)
            result = None
        if result:
            return CommandResult.text(f"名录已刷新:{result[0]} 支战队 / {result[1]} 名选手")
        return CommandResult.error("名录刷新失败(可能被 HLTV 限流)，稍后再试", error_code="refresh_failed")

    async def _handle_refresh_vrs(self, ctx: CommandContext) -> CommandResult:
        if not self.cfg.cs2_vrs_enabled:
            return CommandResult.error(
                "Valve 排名功能已关闭(cs2_vrs_enabled=false)",
                error_code="feature_disabled",
            )
        if self.tracker is None or not hasattr(self.tracker, "refresh_vrs"):
            return CommandResult.error("追踪服务尚未初始化", error_code="service_unavailable")
        await self._notify_progress(ctx, "正在刷新 Valve 世界排名(优先 Valve GitHub 官方源)…")
        try:
            count = await self.tracker.refresh_vrs(force=True, priority="user")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.queries] Valve 排名强制刷新失败: %s", exc)
            count = None
        if count:
            vrs_line = await self._vrs_status_line()
            return CommandResult.text(f"Valve 排名已刷新:{count} 支战队\n{vrs_line}")
        return CommandResult.error(
            "Valve 排名刷新失败(可能被限流或网络异常)，稍后再试",
            error_code="refresh_failed",
        )


__all__ = [
    "ALL_TARGET_WORDS",
    "CLEAR_SUB_WORDS",
    "GROUP_ADMIN_SUBCOMMANDS",
    "MY_SUBS_WORDS",
    "PLAYER_WORDS",
    "SUB_WORDS",
    "TEAM_WORDS",
    "UNSUB_WORDS",
    "CommandContext",
    "QueryService",
]
