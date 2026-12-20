"""v2.0 Match Tracker Service: whitelist/VRS/roster refresh, live match tracking,
backstop recovery, morning report, event warming, and daily maintenance.

All runtime state lives strictly inside :class:`MatchTrackerService` instances owned by
``PluginRuntime`` (zero module-level mutable state).

Key v2.0 fixes:
- ``concise`` mode: pushes ONLY the actual deciding/final map (highest finished non-Default
  map index when ``series_over`` is True) — never every map on ``scan_backstop`` or late
  ratings — and tracks ``concise`` delivery separately from ``full`` ``pushed_maps`` so
  deciding maps finishing 1 poll before ``series_over`` flips True are NEVER silently lost.
- ``_prune_stuck_follows``: tracks ``_last_progress_at[mid]`` updated ONLY when the
  score / finished-map / rating fingerprint actually changes (never merely because
  ``.mapholder`` is non-empty), and expires stale ``_pending_since`` entries after
  ``cs2_stuck_follow_hours``.
- Night-mute vs non-top-tier blacklisting: never adds ``match_id`` to
  ``_no_recipient_matches`` when ``resolve_recipients()`` is empty solely because eligible
  groups are currently night-muted.
- Startup ordering: ``poll_loop()`` (and ``poll_once()``) ensures initial
  ``refresh_whitelist()`` completes when whitelist is empty BEFORE the first ``scan_live()``.
- Fair scheduling in ``poll_once()``: bounds consecutive live-follow bursts and alternates
  overdue background slots so ``scan_backstop`` and ``check_due_events`` are never starved.
- ``warm_events()``: skips warming whenever live matches are actively tracked
  (``_live_busy()``).
- Config enforcement: respects ``cs2_force_exclude_events`` across ``scan_backstop``,
  schedule/result filtering, and morning reports; respects ``cs2_sub_any_tier`` in
  ``resolve_recipients``; triggers ``alert_fn`` when ``len(_followed) > cfg.cs2_max_followed``.
- Official Valve VRS first: ``refresh_vrs()`` tries ``fetcher.fetch_vrs_official_snapshot()``
  first (zero-CF GitHub), falling back to HLTV ``/valve-ranking/teams`` only if unavailable.
- Morning Report: supports startup catch-up if missed today (guarded by
  ``storage.catalog.has_morning_report_pushed``), defers custom night-muted groups via
  ``next_retry_at`` instead of bypassing mute, and passes ``report_time=cfg.cs2_morning_report_time``.
- Payload-first outbox: renders PNG FIRST, then commits atomically via
  ``storage.outbox.prepare_and_commit_batch(...)`` (zero NULL-payload orphan rows).
- Daily cleanup: runs ``storage.cache.prune(...)``, ``storage.outbox.prune(...)``,
  ``storage.catalog.prune_old(...)``, and ``storage.db.maintenance()``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from datetime import time as dt_time
from typing import Any

from core.config import Config
from core.domain.errors import ParseError
from core.domain.models import (
    CN_TZ,
    EventSummary,
    FinishedMatch,
    LineupTeam,
    LiveMatch,
    MapResult,
    MatchDetail,
    RankingEntry,
    ScheduledMatch,
)
from core.parsers.common import (
    URL_EVENTS,
    URL_MATCHES,
    URL_RANKING,
    URL_RESULTS,
    URL_VRS_RANKING,
    parse_tree,
)
from core.parsers.events import (
    featured_event_ids,
    parse_events,
    parse_whitelist,
    pick_logo,
)
from core.parsers.events import to_tree as events_to_tree
from core.parsers.matches import (
    parse_live_matches,
    parse_match,
    parse_results,
    parse_upcoming_matches,
)
from core.parsers.profiles import parse_ranking, parse_vrs_ranking
from core.rendering.digest_cards import render_morning_report_card
from core.rendering.engine import CardRenderer
from core.rendering.match_cards import render_map_card, render_match_start_card
from core.scraper.fetcher import FetcherProtocol
from core.scraper.gate import FetchPriority
from core.security import HLTV_BASE, validate_hhmm
from core.services.aliases import cf, team_key
from core.storage import StorageBundle, make_batch_key

logger = logging.getLogger("cs2_results.services.tracker")

AlertFn = Callable[[str], Awaitable[Any] | Any]

_WEEKDAYS_CN: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_ENDGAME_ROUNDS = 11
_EARLY_ROUNDS = 5
_PHASE_WEIGHT: dict[str, float] = {
    "endgame": 2.0,
    "mid": 1.0,
    "unknown": 1.0,
    "early": 0.6,
    "pre_veto": 0.5,
}
_STABLE_WEIGHT = 0.8
_FOLLOW_INTERVAL_MIN = 60.0
_MAX_CONSECUTIVE_FOLLOWS = 3
_CONCISE_FINAL_PUSH_KEY = "concise:final"
_VRS_ABS_PTS_RE = re.compile(r"(\d[\d,]*)")


def _now_text(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts), CN_TZ)
    return dt.strftime("%Y-%m-%d %H:%M")


def _match_team_keys(team1: str, team2: str) -> set[str]:
    return {cf(team1), cf(team2)} - {""}


def _match_progress_fp(match: MatchDetail) -> tuple[Any, ...]:
    """Fingerprint of observable match progress (scores, finished maps, ratings, series_over)."""
    return (
        match.series1,
        match.series2,
        match.series_over,
        tuple(
            (
                mp.name,
                mp.team1_score,
                mp.team2_score,
                mp.finished,
                mp.mapstatsid,
                bool(mp.team1_players or mp.team2_players),
            )
            for mp in match.maps
        ),
    )


def _is_default_map(mp: MapResult) -> bool:
    return (mp.name or "").strip().upper() == "DEFAULT"


def _final_map_index(match: MatchDetail) -> int | None:
    """Return the deciding/final map index when ``match.series_over`` is True.

    Prefers the highest finished non-Default map index so ``concise`` groups receive
    ONLY the actual deciding map (never earlier maps on ``scan_backstop`` or late ratings).
    """
    if not match.series_over:
        return None
    non_default = [i for i, mp in enumerate(match.maps) if mp.finished and not _is_default_map(mp)]
    if non_default:
        return non_default[-1]
    any_finished = [i for i, mp in enumerate(match.maps) if mp.finished]
    return any_finished[-1] if any_finished else None


class MatchTrackerService:
    """Stateful v2.0 CS2 match polling, reporting, catalog refresh, and maintenance service."""

    def __init__(
        self,
        cfg: Config,
        storage: StorageBundle,
        fetcher: FetcherProtocol,
        renderer: CardRenderer,
        alert_fn: AlertFn | None = None,
        finale_service: Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.storage = storage
        self.fetcher = fetcher
        self.renderer = renderer
        self._alert_fn = alert_fn
        self.finale_service = finale_service

        # Instance-scoped runtime tracking state (zero module-level mutable globals).
        self._followed: dict[str, LiveMatch] = {}
        self._pending_since: dict[str, float] = {}
        self._over_since: dict[str, float] = {}
        self._generation_alerted: set[str] = set()
        self._followed_since: dict[str, float] = {}
        self._last_seen_live: dict[str, float] = {}
        self._last_progress_at: dict[str, float] = {}
        self._score_fp: dict[str, tuple[Any, ...]] = {}
        self._score_stable: set[str] = set()
        self._pre_veto: set[str] = set()
        self._pre_veto_start_unix: dict[str, int] = {}
        self._no_recipient_matches: set[str] = set()
        self._roster_sighted: set[str] = set()
        self._start_pushed: set[str] = set()
        self._concise_pushed_matches: set[str] = set()
        self._follow_last: dict[str, float] = {}

        self._last_backstop: float = 0.0
        self._next_scan_at: float = 0.0
        self._next_backstop_at: float = 0.0
        self._next_finale_at: float = 0.0
        self._startup_backstop_pending: bool = True
        self._initial_whitelist_done: bool = False
        self._consecutive_follows: int = 0
        self._last_background_slot: str = "finale"

        self._vrs_inflight: bool = False
        self._ev_logo_bg: bool = False
        self._stat: dict[str, Any] = {
            "last_scan": 0.0,
            "last_poll": "",
            "last_featured": "",
            "fail_streak": 0,
            "last_error": "",
            "sources": {},
            "capacity_followed": 0,
        }

    # ———————————————————— Health, Alerts & Introspection ————————————————————

    def _live_busy(self) -> bool:
        """Whether live matches are currently tracked (suppresses non-essential warming)."""
        return bool(self._followed)

    @property
    def is_live_busy(self) -> bool:
        return self._live_busy()

    @property
    def followed_matches(self) -> dict[str, LiveMatch]:
        return dict(self._followed)

    async def _alert(self, text: str) -> None:
        if self._alert_fn is None:
            return
        try:
            res = self._alert_fn(text)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.tracker] 发送告警失败: %s", exc)

    def _ok(self, source: str) -> None:
        sources: dict[str, dict[str, Any]] = self._stat["sources"]
        state = sources.setdefault(source, {"fail_streak": 0, "last_error": ""})
        if state["fail_streak"]:
            logger.info("[cs2] 抓取恢复正常: %s", source)
        state["fail_streak"] = 0
        self._stat["fail_streak"] = max((int(s["fail_streak"]) for s in sources.values()), default=0)

    async def _fail(self, source: str, msg: str) -> None:
        if "抓取失败" in msg and self.fetcher.backoff_remaining_seconds() > 0:
            logger.info(
                "[cs2] %s: %s (Cloudflare 退避中 %.1f 分钟，不计入失败)",
                source,
                msg,
                self.fetcher.backoff_remaining_seconds() / 60.0,
            )
            return
        sources: dict[str, dict[str, Any]] = self._stat["sources"]
        state = sources.setdefault(source, {"fail_streak": 0, "last_error": ""})
        state["fail_streak"] = int(state["fail_streak"]) + 1
        ts_str = _now_text()
        state["last_error"] = f"{ts_str} {msg}"
        self._stat["fail_streak"] = max(int(s["fail_streak"]) for s in sources.values())
        self._stat["last_error"] = f"{ts_str} {msg}"
        logger.warning("[cs2] %s: %s (连续失败 %d)", source, msg, state["fail_streak"])
        if state["fail_streak"] == self.cfg.cs2_alert_after_failures:
            await self._alert(
                f"⚠️ cs2_results[{source}] 已连续 {state['fail_streak']} 次抓取失败，"
                f"HLTV 推送可能中断。\n最近错误: {msg}"
            )

    def status_snapshot(self) -> dict[str, Any]:
        """Return a structured runtime status snapshot for ``/cs2 状态`` and diagnostics."""
        sources = {k: dict(v) for k, v in self._stat["sources"].items()}
        return {
            "followed_count": len(self._followed),
            "followed_ids": sorted(self._followed.keys()),
            "followed": [
                {
                    "match_id": lm.match_id,
                    "event_id": lm.event_id,
                    "event_name": lm.event_name,
                    "team1": lm.team1,
                    "team2": lm.team2,
                    "phase": self._live_map_phase(lm.match_id),
                }
                for lm in self._followed.values()
            ],
            "pending_ratings": len(self._pending_since),
            "over_matches": sorted(self._over_since.keys()),
            "no_recipient_cached": len(self._no_recipient_matches),
            "last_scan": self._stat["last_scan"],
            "last_poll": self._stat["last_poll"],
            "last_featured": self._stat["last_featured"],
            "last_backstop": self._last_backstop,
            "fail_streak": self._stat["fail_streak"],
            "last_error": self._stat["last_error"],
            "sources": sources,
            "capacity_followed": self._stat["capacity_followed"],
            "max_followed": self.cfg.cs2_max_followed,
            "startup_backstop_pending": self._startup_backstop_pending,
            "initial_whitelist_done": self._initial_whitelist_done,
        }

    # ———————————————————— Finale Service Bridges ————————————————————

    async def _note_watched_event(
        self,
        event_id: str,
        *,
        slug: str = "",
        name: str = "",
        end_unix: int = 0,
        next_check_at: float | None = None,
        force_earlier: bool = False,
        event_details: Mapping[str, EventSummary] | None = None,
        now: float | None = None,
    ) -> None:
        eid = str(event_id or "").strip()
        if not eid or eid in set(self.cfg.cs2_force_exclude_events):
            return
        if self.finale_service is not None and hasattr(self.finale_service, "note_watched_event"):
            await self.finale_service.note_watched_event(
                eid,
                slug=slug,
                name=name,
                end_unix=end_unix,
                next_check_at=next_check_at,
                force_earlier=force_earlier,
                event_details=event_details,
                now=now,
            )
            return
        await self.storage.catalog.note_watched_event(
            eid,
            slug=slug,
            name=name,
            end_unix=end_unix,
            next_check_at=next_check_at,
            force_earlier=force_earlier,
            now=now,
        )

    async def _notify_series_finished(self, match: MatchDetail, *, now: float) -> None:
        if not match.event_id:
            return
        if self.finale_service is not None and hasattr(self.finale_service, "on_series_finished"):
            await self.finale_service.on_series_finished(match, now=now)
            return
        await self._note_watched_event(
            match.event_id,
            name=match.event_name,
            next_check_at=now + 120.0,
            force_earlier=True,
            now=now,
        )

    async def _check_due_finale(self, now: float) -> bool:
        if not (self.cfg.cs2_event_finale_enabled or self.cfg.cs2_major_stage_recap_enabled):
            return False
        if self.finale_service is None:
            return False
        if hasattr(self.finale_service, "check_due_events"):
            return bool(await self.finale_service.check_due_events(now=now))
        if callable(self.finale_service):
            res = self.finale_service(now)
            if inspect.isawaitable(res):
                return bool(await res)
            return bool(res)
        return False

    # ———————————————————— Adaptive Live Polling Cadence & Pruning ————————————————————

    def _live_map_phase(self, match_id: str) -> str:
        if match_id in self._pre_veto:
            return "pre_veto"
        fp = self._score_fp.get(match_id)
        if not fp or len(fp) < 4:
            return "unknown"
        maps_fp = fp[3]
        live = [m for m in maps_fp if not m[3] and ((m[1] or 0) or (m[2] or 0))]
        if not live:
            return "unknown"
        top = max(max(m[1] or 0, m[2] or 0) for m in live)
        if top >= _ENDGAME_ROUNDS:
            return "endgame"
        if top <= _EARLY_ROUNDS:
            return "early"
        return "mid"

    def _follow_fail_streak(self, match_id: str) -> int:
        sources: dict[str, dict[str, Any]] = self._stat.get("sources", {})
        return max(
            int((sources.get(f"match:{match_id}") or {}).get("fail_streak", 0)),
            int((sources.get(f"match:{match_id}:parse") or {}).get("fail_streak", 0)),
        )

    def _follow_weight(self, match_id: str) -> float:
        phase = self._live_map_phase(match_id)
        weight = _PHASE_WEIGHT.get(phase, 1.0)
        if phase not in ("endgame", "early", "pre_veto") and match_id in self._score_stable:
            weight = min(weight, _STABLE_WEIGHT)
        return weight

    def _follow_poll_interval(self, match_id: str, now: float | None = None) -> float:
        base = float(self.cfg.cs2_live_poll_interval * 60)
        if match_id in self._generation_alerted:
            return max(base, 10.0 * 60.0)
        pending = any(k.startswith(f"{match_id}:") for k in self._pending_since)
        if pending or match_id in self._over_since:
            return min(base, 60.0)

        fail_streak = self._follow_fail_streak(match_id)
        if fail_streak > 0:
            backoff = max(base, float(self.cfg.cs2_request_min_gap)) * (2 ** min(fail_streak - 1, 3))
            return min(max(600.0, base), backoff)

        if (
            match_id not in self._follow_last
            and match_id not in self._score_fp
            and match_id not in self._pre_veto
            and match_id not in self._start_pushed
        ):
            return _FOLLOW_INTERVAL_MIN

        weight = self._follow_weight(match_id)
        n = len(self._followed)
        if n > 1:
            total = sum(self._follow_weight(mid) for mid in self._followed) or float(n)
            want = total * self.cfg.cs2_request_min_gap * (n + 1) / (n * weight)
        else:
            want = base / weight
        interval = max(_FOLLOW_INTERVAL_MIN, min(want, max(600.0, base)))
        if match_id in self._pre_veto:
            future_ms = self._pre_veto_start_unix.get(match_id, 0)
            if future_ms:
                cur = time.time() if now is None else now
                secs_until = (future_ms - int(cur * 1000)) / 1000.0
                if secs_until > 180.0:
                    interval = max(interval, min(max(600.0, base), secs_until - 120.0))
        return interval

    def _follow_due_at(self, match_id: str, now: float | None = None) -> float:
        if match_id not in self._follow_last:
            return 0.0
        return self._follow_last[match_id] + self._follow_poll_interval(match_id, now=now)

    def _drop_follow(self, match_id: str, *, reason: str) -> None:
        self._followed.pop(match_id, None)
        self._follow_last.pop(match_id, None)
        self._followed_since.pop(match_id, None)
        self._last_seen_live.pop(match_id, None)
        self._last_progress_at.pop(match_id, None)
        self._score_fp.pop(match_id, None)
        self._score_stable.discard(match_id)
        self._pre_veto.discard(match_id)
        self._pre_veto_start_unix.pop(match_id, None)
        self._over_since.pop(match_id, None)
        self._generation_alerted.discard(match_id)
        self._start_pushed.discard(match_id)
        self._stat["sources"].pop(f"match:{match_id}", None)
        self._stat["sources"].pop(f"match:{match_id}:parse", None)
        for pk in [k for k in self._pending_since if k.startswith(f"{match_id}:")]:
            self._pending_since.pop(pk, None)
        logger.info("[cs2] 停止追踪 %s: %s", match_id, reason)

    def _prune_stuck_follows(self, now: float) -> list[str]:
        """Drop matches making zero actual progress past ``cs2_stuck_follow_hours``.

        - Expires ``_pending_since`` entries older than ``cs2_stuck_follow_hours`` so
          forfeited/abandoned maps waiting on ratings never lock a match in memory forever.
        - Uses ``_last_progress_at[mid]`` (updated ONLY when score/finished-map/rating
          fingerprint actually changes — never just because ``.mapholder`` exists).
        """
        max_age = float(self.cfg.cs2_stuck_follow_hours) * 3600.0

        expired_pending = [
            pk for pk, started in list(self._pending_since.items()) if now - started >= max_age
        ]
        for pk in expired_pending:
            self._pending_since.pop(pk, None)

        pruned: list[str] = []
        for mid in list(self._followed):
            followed_at = self._followed_since.get(mid, now)
            last_progress = self._last_progress_at.get(mid, followed_at)
            idle_progress = now - last_progress
            if idle_progress < max_age:
                continue
            if any(k.startswith(f"{mid}:") for k in self._pending_since):
                continue
            if mid in self._over_since and now - self._over_since[mid] < min(max_age, 45.0 * 60.0):
                continue
            age = now - followed_at
            unseen = now - self._last_seen_live.get(mid, followed_at)
            self._drop_follow(
                mid,
                reason=(
                    f"僵死追踪(无实质进展 {idle_progress / 3600:.1f}h，"
                    f"已追踪 {age / 3600:.1f}h，离开直播列表 {unseen / 3600:.1f}h)"
                ),
            )
            pruned.append(mid)
        return pruned

    # ———————————————————— Catalog Refresh: Whitelist, VRS, Roster ————————————————————

    async def refresh_whitelist(self) -> int:
        """Fetch HLTV ``/events`` and update the SQLite whitelist and watched finale events."""
        html = await self.fetcher.get_html(
            URL_EVENTS,
            wait_selector="#FEATURED, .events-month",
            priority="scan",
        )
        if not html:
            await self._fail("events", "抓取失败")
            return 0
        self._ok("events")

        etree = events_to_tree(html)
        try:
            events = parse_whitelist(etree)
            feat_ids = featured_event_ids(etree)
            parsed_events = parse_events(etree)
        except ParseError as exc:
            await self._fail("events:parse", f"赛事页解析失败: {exc}")
            return 0

        if not events:
            await self._fail("events:parse", "页面存在但未解析出任何 featured/big event")
            return 0
        self._ok("events:parse")

        excl = set(self.cfg.cs2_force_exclude_events)
        tuples: list[tuple[str, str, str]] = [
            (e.event_id, e.slug, e.name) for e in events if e.event_id not in excl
        ]
        known = {e.event_id for e in events}
        for eid in self.cfg.cs2_force_include_events:
            if eid not in known and eid not in excl:
                tuples.append((eid, "", f"event {eid}"))

        await self.storage.catalog.update_whitelist(tuples)
        await self.storage.catalog.prune_whitelist(self.cfg.cs2_featured_sticky_days)

        event_details = {e.event_id: e for e in parsed_events}
        now_ts = time.time()
        for eid, slug, ename in tuples:
            det = event_details.get(eid)
            end_unix = det.end_unix if det else 0
            if eid in feat_ids:
                chk = (end_unix / 1000.0) if end_unix > 0 else (now_ts + 3600.0)
            elif end_unix > 0 and end_unix <= now_ts * 1000:
                chk = now_ts
            elif end_unix > 0:
                chk = end_unix / 1000.0
            else:
                chk = now_ts + 3600.0
            await self._note_watched_event(
                eid,
                slug=slug,
                name=ename,
                end_unix=end_unix,
                next_check_at=chk,
                force_earlier=False,
                event_details=event_details,
                now=now_ts,
            )

        wl_view = await self.storage.catalog.whitelist_view()
        for eid, info in wl_view.items():
            if eid not in excl and eid not in feat_ids:
                det = event_details.get(eid)
                if det is None or (det.end_unix and det.end_unix <= now_ts * 1000):
                    await self._note_watched_event(
                        eid,
                        slug=str(info.get("slug") or ""),
                        name=str(info.get("name") or ""),
                        end_unix=det.end_unix if det else 0,
                        next_check_at=now_ts,
                        force_earlier=False,
                        event_details=event_details,
                        now=now_ts,
                    )

        self._initial_whitelist_done = True
        self._stat["last_featured"] = _now_text(now_ts)
        total = len(await self.storage.catalog.whitelist_event_ids())
        logger.info("[cs2] 白名单刷新完成，共 %d 个赛事", total)
        return total

    async def refresh_vrs(
        self,
        *,
        force: bool = False,
        priority: FetchPriority = "warm",
    ) -> int | None:
        """Refresh global Valve VRS rankings.

        Tries ``fetcher.fetch_vrs_official_snapshot()`` FIRST (zero-CF Valve GitHub VRS),
        falling back to HLTV ``/valve-ranking/teams`` only if official VRS is unavailable.
        """
        if not self.cfg.cs2_vrs_enabled or self._vrs_inflight:
            return None

        now = time.time()
        if not force:
            ts = await self.storage.catalog.get_meta("vrs_refreshed_at")
            if ts and now - float(ts) < self.cfg.cs2_vrs_max_age_hours * 3600.0:
                return None
            last = await self.storage.catalog.get_meta("vrs_attempt_at")
            if ts and last and now - float(last) < self.cfg.cs2_vrs_min_gap_hours * 3600.0:
                return None
            failed = await self.storage.catalog.get_meta("vrs_failed_at")
            if failed and now - float(failed) < self.cfg.cs2_vrs_fail_cooldown_min * 60.0:
                return None

        await self.storage.catalog.set_meta("vrs_attempt_at", str(now))
        self._vrs_inflight = True
        try:
            teams: list[RankingEntry] = []
            snapshot = ""
            source_label = ""

            # 1) Primary source: Official Valve GitHub VRS (zero Cloudflare exposure).
            snap_fn = getattr(self.fetcher, "fetch_vrs_official_snapshot", None)
            if callable(snap_fn):
                try:
                    res = await snap_fn()
                    if res is not None:
                        off_teams, off_snap = res
                        if off_teams:
                            teams = list(off_teams)
                            snapshot = str(off_snap or "")
                            source_label = "valve_github"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2] 官方 Valve GitHub VRS 获取失败，将回退 HLTV: %s", exc)
            elif hasattr(self.fetcher, "fetch_vrs_official"):
                try:
                    off_only = await self.fetcher.fetch_vrs_official()
                    if off_only:
                        teams = list(off_only)
                        source_label = "valve_github"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[cs2] 官方 Valve GitHub VRS 获取失败，将回退 HLTV: %s", exc)

            # 2) Fallback source: HLTV /valve-ranking/teams only if official snapshot unavailable.
            if not teams:
                html = await self.fetcher.get_html(
                    URL_VRS_RANKING,
                    wait_selector=".ranked-team",
                    max_age=0,
                    priority=priority,
                )
                if not html:
                    await self.storage.catalog.set_meta("vrs_failed_at", str(time.time()))
                    await self._fail("vrs", "Valve 排名抓取失败")
                    return None
                self._ok("vrs")
                try:
                    parsed_teams, snapshot = parse_vrs_ranking(html)
                except ParseError as exc:
                    await self.storage.catalog.set_meta("vrs_failed_at", str(time.time()))
                    await self._fail("vrs:parse", f"Valve 排名解析失败: {exc}")
                    return None
                if not parsed_teams:
                    await self.storage.catalog.set_meta("vrs_failed_at", str(time.time()))
                    await self._fail("vrs:parse", "Valve 排名解析为空")
                    return None
                self._ok("vrs:parse")
                teams = parsed_teams
                source_label = "hltv"
            else:
                self._ok("vrs")
                self._ok("vrs:parse")

            count = await self.storage.catalog.upsert_vrs_ranking(teams)
            await self.storage.catalog.set_meta("vrs_refreshed_at", str(time.time()))
            await self.storage.catalog.set_meta("vrs_snapshot_date", snapshot)
            logger.info(
                "[cs2] Valve 排名刷新完成 (%s): %d 支战队 (快照 %s)",
                source_label,
                count,
                snapshot or "未知",
            )
            return count
        finally:
            self._vrs_inflight = False

    async def refresh_roster(
        self,
        *,
        force: bool = False,
        priority: FetchPriority = "warm",
    ) -> tuple[int, int] | None:
        """Refresh local team index & active player rosters from HLTV ``/ranking/teams``."""
        now = time.time()
        max_age_s = float(self.cfg.cs2_roster_refresh_hours) * 3600.0
        if not force:
            ts = await self.storage.catalog.get_meta("roster_refreshed_at")
            if ts and now - float(ts) < max_age_s:
                return None

        html = await self.fetcher.get_html(
            URL_RANKING,
            wait_selector=".ranked-team",
            max_age=0 if force else max_age_s,
            priority=priority,
        )
        if not html:
            await self._fail("ranking", "排行榜抓取失败")
            return None
        self._ok("ranking")

        try:
            teams, _snapshot = parse_ranking(html)
        except ParseError as exc:
            await self._fail("ranking:parse", f"排行榜解析失败: {exc}")
            return None
        if not teams:
            await self._fail("ranking:parse", "排行榜解析为空")
            return None
        self._ok("ranking:parse")

        n_teams, n_players = await self.storage.catalog.upsert_ranking(teams)
        await self.storage.catalog.set_meta("roster_refreshed_at", str(now))
        logger.info("[cs2] 名录刷新完成: %d 支战队 / %d 名选手", n_teams, n_players)
        return n_teams, n_players

    async def note_match_vrs(self, match: MatchDetail) -> None:
        """Harvest live/post-match VRS ranks shown on a match page (zero extra requests)."""
        if not (self.cfg.cs2_vrs_enabled and match.vrs):
            return
        pair = match.vrs.pair(match.team1, match.team2)
        if not pair:
            return
        winner: str | None = None
        if match.series_over and match.series1 != match.series2:
            winner = "team1" if match.series1 > match.series2 else "team2"

        rows: list[tuple[str, int, int | None]] = []
        for side, name, row in zip(
            ("team1", "team2"), (match.team1, match.team2), pair, strict=True
        ):
            if match.vrs.settled:
                cell, absolute = row.win, False
            elif winner:
                cell, absolute = (row.win if side == winner else row.lose), False
            else:
                cell, absolute = row.current, True
            cell = cell or row.current
            if not (name and cell and cell.rank):
                continue
            pts_match = _VRS_ABS_PTS_RE.match(cell.points or "") if absolute else None
            pts_val = int(pts_match.group(1).replace(",", "")) if pts_match else None
            rows.append((name, int(cell.rank), pts_val))

        if rows:
            try:
                await self.storage.catalog.note_vrs_from_match(rows)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2] VRS 顺路收集失败: %s", exc)

    # ———————————————————— Logo Prewarming ————————————————————

    async def ensure_match_logos(self, match: MatchDetail) -> None:
        need = [u for u in match.logo_urls() if u and not self.storage.cache.has_logo(u)]
        if need:
            await self.fetcher.get_logos(match.url, need, priority="live")

    async def ensure_event_logos(self, events: list[EventSummary], cap: int = 0) -> None:
        limit = cap or self.cfg.cs2_events_logo_fetch_cap
        discovered = 0
        for ev in events:
            if await self.storage.catalog.get_event_logo_url(ev.event_id):
                continue
            if discovered >= limit or self._live_busy():
                break
            url = f"{HLTV_BASE}/events/{ev.event_id}/{ev.slug or 'x'}"
            html = await self.fetcher.get_html(url, wait_selector="body", priority="warm")
            if not html:
                continue
            logo = pick_logo(events_to_tree(html), "eventlogo", ev.name, allow_fallback=True)
            if logo:
                await self.storage.catalog.set_event_logo_url(ev.event_id, logo)
                discovered += 1

        need: list[str] = []
        for ev in events:
            url_cached = await self.storage.catalog.get_event_logo_url(ev.event_id)
            if url_cached and not self.storage.cache.has_logo(url_cached):
                need.append(url_cached)
            if url_cached:
                ev.logo_url = url_cached
        if need:
            await self.fetcher.get_logos(URL_EVENTS, need, priority="warm")

    async def prewarm_logos(self, attempts: int = 3, retry_delay: float = 420.0) -> None:
        for attempt in range(max(1, attempts)):
            if await self._prewarm_logos_once():
                return
            if attempt + 1 < attempts:
                logger.info("[cs2] logo 预热没拿到源页面，%.0f 分钟后重试", retry_delay / 60.0)
                await asyncio.sleep(retry_delay)

    async def _prewarm_logos_once(self) -> bool:
        try:
            html = await self.fetcher.get_html(
                URL_EVENTS,
                wait_selector="#FEATURED, .events-month",
                max_age=self.cfg.cs2_cache_events_ttl,
                stale_age=self.cfg.cs2_stale_events,
                priority="warm",
            )
            if html:
                evs = parse_events(html, now_ms=int(time.time() * 1000), window_days=90)
                await self.ensure_event_logos(evs, cap=self.cfg.cs2_events_logo_prewarm_cap)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 赛事 logo 预热失败: %s", exc)

        try:
            need: list[str] = []
            seen: set[str] = set()

            def _add(*urls: str | None) -> None:
                for u in urls:
                    if u and u not in seen and not self.storage.cache.has_logo(u):
                        seen.add(u)
                        need.append(u)

            mhtml = await self.fetcher.get_html(
                URL_MATCHES,
                wait_selector=".match",
                max_age=self.cfg.cs2_cache_matches_ttl,
                stale_age=self.cfg.cs2_stale_matches,
                priority="warm",
            )
            if mhtml:
                mt = parse_tree(mhtml)
                for m in parse_upcoming_matches(mt):
                    _add(m.event_logo, m.team1_logo, m.team2_logo)
                for lm in parse_live_matches(mt):
                    _add(lm.event_logo, lm.team1_logo, lm.team2_logo)

            rhtml = await self.fetcher.get_html(
                URL_RESULTS,
                wait_selector=".result-con",
                max_age=self.cfg.cs2_cache_results_ttl,
                stale_age=self.cfg.cs2_stale_results,
                priority="warm",
            )
            if rhtml:
                for rm in parse_results(rhtml):
                    _add(rm.event_logo, rm.team1_logo, rm.team2_logo)

            if need:
                self.fetcher.spawn_logos(URL_MATCHES, need, priority="warm")
            return mhtml is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 队标预热失败: %s", exc)
            return False

    # ———————————————————— Whitelist, Targets & Recipient Routing ————————————————————

    async def _watch_targets(self) -> tuple[set[str], set[str]]:
        try:
            return await self.storage.subs.distinct_target_keys()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 读取订阅目标失败: %s", exc)
            return set(), set()

    async def _watch_team_keys(self) -> set[str]:
        teams, players = await self._watch_targets()
        keys = set(teams)
        if players:
            keys |= await self.storage.catalog.get_player_team_keys(players)
        return keys - {""}

    async def _top_tier(self, event_id: str | None) -> bool:
        if not event_id:
            return False
        if event_id in set(self.cfg.cs2_force_exclude_events):
            return False
        wl = await self.storage.catalog.whitelist_event_ids()
        return event_id in wl

    def _wl_id_for_match(
        self,
        url: str,
        event_name: str,
        wl_view: Mapping[str, Mapping[str, Any]],
        excl: set[str],
    ) -> str | None:
        """Resolve an event_id from whitelist metadata via URL slug or event name.

        Strictly excludes any event ID present in ``cfg.cs2_force_exclude_events``.
        """
        path = (url or "").rstrip("/").lower()
        m_name = (event_name or "").strip().lower()
        for eid, info in wl_view.items():
            if eid in excl:
                continue
            slug = str(info.get("slug") or "").strip().lower()
            name = str(info.get("name") or "").strip().lower()
            if slug and (path.endswith(slug) or f"/{slug}" in path or f"-{slug}" in path):
                return eid
            if name and m_name and (m_name == name or name in m_name or m_name in name):
                return eid
        return None

    def _is_top_tier_with_view(
        self,
        match_obj: ScheduledMatch | LiveMatch | FinishedMatch,
        wl_view: Mapping[str, Mapping[str, Any]],
        excl: set[str],
    ) -> bool:
        if match_obj.event_id:
            return match_obj.event_id in wl_view and match_obj.event_id not in excl
        eid = self._wl_id_for_match(match_obj.url, match_obj.event_name, wl_view, excl)
        if eid is not None:
            match_obj.event_id = eid
            return True
        return False

    def _filter_finished_rows(
        self,
        rhtml: str,
        start_ms: float,
        wl_view: Mapping[str, Mapping[str, Any]],
        excl: set[str],
        watch_teams: set[str] | None = None,
    ) -> list[FinishedMatch]:
        """Filter ``/results`` rows by time window, whitelist, personal subs, and ``force_exclude``."""
        try:
            all_rows = parse_results(rhtml)
        except ParseError as exc:
            logger.warning("[cs2] 解析 /results 失败: %s", exc)
            return []

        # Also identify excluded event slugs/names if present in whitelist_view so
        # rows lacking explicit data-event-id cannot slip past cs2_force_exclude_events.
        excl_slugs: set[str] = set()
        excl_names: set[str] = set()
        for eid in excl:
            info = wl_view.get(eid)
            if not info:
                continue
            s = str(info.get("slug") or "").strip().lower()
            n = str(info.get("name") or "").strip().lower()
            if s:
                excl_slugs.add(s)
            if n:
                excl_names.add(n)

        out: list[FinishedMatch] = []
        wt = watch_teams or set()
        for rm in all_rows:
            if rm.finished_unix < start_ms:
                continue
            if rm.event_id and rm.event_id in excl:
                continue
            path = (rm.url or "").rstrip("/").lower()
            en_low = (rm.event_name or "").strip().lower()
            if any(path.endswith(s) or f"/{s}" in path for s in excl_slugs):
                continue
            if en_low and en_low in excl_names:
                continue

            is_top = self._is_top_tier_with_view(rm, wl_view, excl)
            is_sub = bool(wt) and bool(_match_team_keys(rm.team1, rm.team2) & wt)
            if is_top or is_sub:
                out.append(rm)
        return out

    async def resolve_recipients(
        self,
        event_id: str | None,
        team1: str,
        team2: str,
        player_ids: set[str],
        *,
        now: float | None = None,
        include_muted: bool = False,
    ) -> dict[int, set[int]]:
        """Compute ``{group_id -> set[qq_user_id]}`` for a match.

        - Respects ``cfg.cs2_sub_any_tier`` and ``cfg.cs2_force_exclude_events``.
        - Top-tier matches go to all unmuted ``full`` / ``concise`` groups, and to unmuted
          ``home`` groups that have a matching personal subscription.
        - Non-top-tier matches only go to groups with matching personal subscriptions when
          ``cfg.cs2_sub_any_tier`` is ``True`` (never when ``False``).
        - Pass ``include_muted=True`` to inspect whether eligible groups exist despite
          currently being in a quiet-hours mute window (preventing false blacklisting).
        """
        firehose = await self.storage.subs.get_subscriptions()
        if not firehose:
            return {}

        excl = set(self.cfg.cs2_force_exclude_events)
        if event_id and event_id in excl:
            return {}

        top = await self._top_tier(event_id)
        allow_any_tier = bool(self.cfg.cs2_sub_any_tier)
        if not top and not allow_any_tier:
            return {}

        subs = await self.storage.subs.recipients_for(
            firehose, _match_team_keys(team1, team2), player_ids
        )
        group_confs = {
            sub.group_id: sub for sub in await self.storage.subs.list_group_subscriptions()
        }
        ts = time.time() if now is None else float(now)

        out: dict[int, set[int]] = {}
        for g in firehose:
            if not include_muted and await self.storage.subs.is_group_muted_now(g, now_ts=ts):
                continue
            conf = group_confs.get(g)
            mode = conf.mode if conf is not None else "full"
            if mode == "home":
                if g in subs and (top or allow_any_tier):
                    out[g] = set(subs[g])
            elif top:
                out[g] = set(subs.get(g, set()))
            elif allow_any_tier and g in subs:
                out[g] = set(subs[g])
        return out

    # ———————————————————— Live Scan, Backstop & Match Following ————————————————————

    async def _check_capacity_alert(self) -> None:
        followed_count = len(self._followed)
        if (
            followed_count > self.cfg.cs2_max_followed
            and self._stat["capacity_followed"] != followed_count
        ):
            lower_bound = int(self.cfg.cs2_request_min_gap * (followed_count + 1))
            msg = (
                f"⚠️ cs2_results 同时追踪 {followed_count} 场比赛，超过容量告警阈值 "
                f"{self.cfg.cs2_max_followed}；按当前节流单场轮询周期至少约 {lower_bound} 秒"
            )
            logger.warning("[cs2] %s", msg)
            await self._alert(msg)
        self._stat["capacity_followed"] = followed_count

    async def scan_live(self, *, now: float | None = None) -> bool:
        """Scan ``/matches`` for live top-tier and personally subscribed matches."""
        html = await self.fetcher.get_html(
            URL_MATCHES,
            wait_selector=".match",
            max_age=self.cfg.cs2_scan_cache_max_age,
            priority="scan",
        )
        if not html:
            await self._fail("matches", "抓取失败")
            return False
        self._ok("matches")

        ts = time.time() if now is None else float(now)
        try:
            mtree = parse_tree(html)
            live_matches = parse_live_matches(mtree, page_fetched_at=ts)
            upcoming_matches = parse_upcoming_matches(mtree, page_fetched_at=ts)
        except ParseError as exc:
            await self._fail("matches:parse", f"/matches 解析失败: {exc}")
            return False
        self._ok("matches:parse")

        wl = await self.storage.catalog.whitelist_event_ids()
        excl = set(self.cfg.cs2_force_exclude_events)
        watch_teams = await self._watch_team_keys() if self.cfg.cs2_sub_any_tier else set()

        for lm in live_matches:
            if lm.event_id and lm.event_id in excl:
                continue
            top = bool(lm.event_id) and lm.event_id in wl and lm.event_id not in excl
            subbed = (
                bool(watch_teams)
                and bool(_match_team_keys(lm.team1, lm.team2) & watch_teams)
                and lm.match_id not in self._no_recipient_matches
            )
            if top or subbed:
                if lm.event_id:
                    await self._note_watched_event(
                        lm.event_id,
                        name=lm.event_name,
                        next_check_at=ts + 1800.0,
                        force_earlier=False,
                        now=ts,
                    )
                if lm.match_id not in self._followed:
                    tag = "" if top else " (个人订阅)"
                    logger.info("[cs2] 开始追踪直播: %s · %s%s", lm.event_name, lm.url, tag)
                    self._followed_since[lm.match_id] = ts
                    self._last_progress_at[lm.match_id] = ts
                self._followed[lm.match_id] = lm
                self._last_seen_live[lm.match_id] = ts

        if watch_teams:
            for um in upcoming_matches:
                if (
                    um.event_id
                    and um.event_id not in excl
                    and (_match_team_keys(um.team1, um.team2) & watch_teams)
                ):
                    await self._note_watched_event(
                        um.event_id,
                        name=um.event_name,
                        next_check_at=ts + 3600.0,
                        force_earlier=False,
                        now=ts,
                    )

        self._prune_stuck_follows(ts)
        await self._check_capacity_alert()
        return True

    async def scan_backstop(self, now: float | None = None) -> bool:
        """Recover finished matches from ``/results`` missed during downtime or scan gaps.

        Respects ``cs2_force_exclude_events`` and passes ``force_earlier=False`` to
        ``note_watched_event`` so future ``end_unix`` backoff is never clobbered.
        """
        if not self.cfg.cs2_results_backstop:
            return True
        ts = time.time() if now is None else float(now)

        rhtml = await self.fetcher.get_html(
            URL_RESULTS,
            wait_selector=".result-con",
            max_age=self.cfg.cs2_cache_results_ttl,
            priority="scan",
        )
        if not rhtml:
            return False

        window_min = (
            self.cfg.cs2_startup_backstop_window_min
            if self._startup_backstop_pending
            else self.cfg.cs2_backstop_window_min
        )
        start_ms = ts * 1000.0 - window_min * 60.0 * 1000.0
        wl_view = await self.storage.catalog.whitelist_view()
        excl = set(self.cfg.cs2_force_exclude_events)
        watch_teams = await self._watch_team_keys() if self.cfg.cs2_sub_any_tier else set()

        added = 0
        for rm in self._filter_finished_rows(
            rhtml, start_ms, wl_view, excl, watch_teams=watch_teams
        ):
            eid = rm.event_id or self._wl_id_for_match(rm.url, rm.event_name, wl_view, excl)
            if eid and eid in excl:
                continue
            if eid:
                await self._note_watched_event(
                    eid,
                    name=rm.event_name,
                    next_check_at=ts + 120.0,
                    force_earlier=False,
                    now=ts,
                )
            mid = rm.match_id
            if (
                mid in self._followed
                or mid in self._no_recipient_matches
                or await self.storage.catalog.is_done(mid)
            ):
                continue
            logger.info(
                "[cs2] 补报: %s vs %s (%s) 已结束但无完整推送记录，纳入追踪",
                rm.team1,
                rm.team2,
                rm.event_name,
            )
            self._followed[mid] = LiveMatch(
                match_id=mid,
                url=rm.url,
                event_id=eid,
                event_name=rm.event_name,
                team1=rm.team1,
                team2=rm.team2,
                team1_logo=rm.team1_logo,
                team2_logo=rm.team2_logo,
                event_logo=rm.event_logo,
                best_of=rm.best_of,
            )
            self._followed_since.setdefault(mid, ts)
            self._last_progress_at.setdefault(mid, ts)
            added += 1

        if self._startup_backstop_pending:
            self._startup_backstop_pending = False
            logger.info("[cs2] 启动宽窗口补报完成 (窗口 %d 分钟，新纳入 %d 场)", window_min, added)
        await self._check_capacity_alert()
        return True

    async def _push_start(
        self,
        match: MatchDetail,
        lineups: list[LineupTeam],
        recipients: dict[int, set[int]],
        *,
        now: float,
    ) -> bool:
        """Render & enqueue a match-start card ONLY for groups with personal ``@`` mentions."""
        start_recipients = {g: q for g, q in recipients.items() if q}
        if not start_recipients:
            await self.storage.catalog.mark_pushed(match.match_id, "start")
            self._start_pushed.add(match.match_id)
            return True

        # Payload-first: render PNG BEFORE creating any outbox batch/deliveries.
        when = f"{_now_text(now)} 北京时间"
        vrs_map = await self.storage.catalog.vrs_ranks() if self.cfg.cs2_vrs_enabled else None
        try:
            png = await render_match_start_card(
                self.renderer,
                match,
                when,
                lineups=lineups,
                start_text="比赛开始",
                vrs=vrs_map,
                logo_resolver=self.storage.cache.logo_data_uri,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2] 开赛卡渲染失败: %s", exc)
            return False
        finally:
            self.storage.cache.end_render_touches()

        batch_key = make_batch_key("start", match.match_id, "start")
        await self.storage.outbox.prepare_and_commit_batch(
            batch_key,
            "start",
            png,
            list(start_recipients.keys()),
            entity_id=match.match_id,
            sub_key="start",
            mentions=start_recipients,
            allow_add_targets=True,
        )
        await self.storage.catalog.mark_pushed(match.match_id, "start")
        self._start_pushed.add(match.match_id)
        logger.info(
            "[cs2] 开赛提醒已入队: %s vs %s -> 群 %s",
            match.team1,
            match.team2,
            sorted(start_recipients),
        )
        return True

    async def _push_map(
        self,
        match: MatchDetail,
        map_index: int,
        target_recipients: dict[int, set[int]],
        *,
        now: float,
    ) -> bool:
        """Render PNG FIRST, then commit map result deliveries atomically to outbox."""
        if not target_recipients:
            return True

        map_key = match.maps[map_index].key()
        when = f"{_now_text(now)} 北京时间"
        vrs_map = await self.storage.catalog.vrs_ranks() if self.cfg.cs2_vrs_enabled else None
        try:
            png = await render_map_card(
                self.renderer,
                match,
                map_index,
                when,
                vrs=vrs_map,
                logo_resolver=self.storage.cache.logo_data_uri,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2] 战报卡渲染失败 %s map=%d: %s", match.match_id, map_index, exc)
            return False
        finally:
            self.storage.cache.end_render_touches()

        batch_key = make_batch_key("map", match.match_id, map_key)
        await self.storage.outbox.prepare_and_commit_batch(
            batch_key,
            "map",
            png,
            list(target_recipients.keys()),
            entity_id=match.match_id,
            sub_key=map_key,
            mentions=target_recipients,
            allow_add_targets=True,
        )
        logger.info(
            "[cs2] 战报已进入投递队列: %s vs %s · 第 %d 图 -> 群 %s",
            match.team1,
            match.team2,
            map_index + 1,
            sorted(target_recipients),
        )
        return True

    async def follow_match(self, lm: LiveMatch, now: float | None = None) -> None:
        """Poll a tracked match page, update progress/roster/VRS, and dispatch map cards."""
        ts = time.time() if now is None else float(now)
        html = await self.fetcher.get_html(
            lm.url,
            wait_selector=".mapholder, .team1-gradient",
            priority="live",
        )
        if not html:
            await self._fail(f"match:{lm.match_id}", "比赛页抓取失败")
            return
        self._ok(f"match:{lm.match_id}")

        try:
            mtree = parse_tree(html)
            match = parse_match(mtree, match_id=lm.match_id, url=lm.url)
        except ParseError as exc:
            await self._fail(f"match:{lm.match_id}:parse", f"比赛页解析失败: {exc}")
            return

        if not match.team1 or not match.team2:
            await self._fail(f"match:{lm.match_id}:parse", "比赛页缺少有效战队名")
            return
        self._ok(f"match:{lm.match_id}:parse")

        await self.note_match_vrs(match)
        self._followed_since.setdefault(lm.match_id, ts)
        self._last_progress_at.setdefault(lm.match_id, ts)

        # Track actual score / finished-map / rating progress (NEVER refresh progress
        # merely because .mapholder is non-empty!).
        if match.maps:
            self._pre_veto.discard(lm.match_id)
            self._pre_veto_start_unix.pop(lm.match_id, None)
            fp = _match_progress_fp(match)
            prev = self._score_fp.get(lm.match_id)
            if prev is None:
                self._score_fp[lm.match_id] = fp
            elif prev == fp:
                self._score_stable.add(lm.match_id)
            else:
                self._score_fp[lm.match_id] = fp
                self._score_stable.discard(lm.match_id)
                self._last_progress_at[lm.match_id] = ts
        else:
            was_pre_veto = lm.match_id in self._pre_veto
            self._pre_veto.add(lm.match_id)
            cd_upper = (match.countdown or "").strip().upper()
            if match.start_unix and cd_upper != "LIVE" and match.start_unix > int(ts * 1000):
                self._pre_veto_start_unix[lm.match_id] = match.start_unix
            else:
                self._pre_veto_start_unix.pop(lm.match_id, None)
            if not was_pre_veto:
                eta = (
                    f" (预计 {datetime.fromtimestamp(match.start_unix / 1000, CN_TZ).strftime('%H:%M')} CST)"
                    if lm.match_id in self._pre_veto_start_unix
                    else ""
                )
                logger.info(
                    "[cs2] 比赛尚未选图(等待 BP): %s vs %s%s", match.team1, match.team2, eta
                )

        await self.ensure_match_logos(match)

        # Harvest team names + starting 10 players once per match (zero extra requests).
        lineups = match.lineups
        if lm.match_id not in self._roster_sighted:
            self._roster_sighted.add(lm.match_id)
            try:
                await self.storage.catalog.note_teams_seen([match.team1, match.team2])
                roster: list[tuple[str, str, str, str]] = []
                for lt in lineups:
                    tname = lt.name or (match.team1 if lt.ordinal == 1 else match.team2)
                    for pid, nick in lt.players:
                        roster.append((pid, nick, tname, team_key(tname)))
                if roster:
                    await self.storage.catalog.set_player_teams(roster)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2] 名录顺路收集失败: %s", exc)

        _, watch_players = await self._watch_targets()
        player_ids = (
            {pid for lt in lineups for pid, _ in lt.players} if watch_players else set()
        )
        recipients = await self.resolve_recipients(
            match.event_id, match.team1, match.team2, player_ids, now=ts
        )

        is_top = await self._top_tier(match.event_id)
        if not recipients and not is_top:
            # Check whether eligible groups exist and are merely night-muted right now!
            all_eligible = await self.resolve_recipients(
                match.event_id,
                match.team1,
                match.team2,
                player_ids,
                now=ts,
                include_muted=True,
            )
            if all_eligible:
                logger.debug(
                    "[cs2] 非顶级比赛 %s (%s vs %s) 的全部命中群均在静音时段，不加入黑名单",
                    lm.match_id,
                    match.team1,
                    match.team2,
                )
                return
            if len(self._no_recipient_matches) < 2000:
                self._no_recipient_matches.add(lm.match_id)
            self._drop_follow(
                lm.match_id,
                reason=f"无收件人(非顶级未命中订阅) {match.team1} vs {match.team2}",
            )
            return

        if not match.maps:
            return

        # Match-start notification card.
        if lm.match_id not in self._start_pushed:
            if await self.storage.catalog.already_pushed(lm.match_id, "start"):
                self._start_pushed.add(lm.match_id)
            else:
                finished_ct = sum(
                    1 for mp in match.maps if mp.finished and not _is_default_map(mp)
                )
                if finished_ct < self.cfg.cs2_sub_start_skip_if_maps_done:
                    await self._push_start(match, lineups, recipients, now=ts)
                else:
                    await self.storage.catalog.mark_pushed(lm.match_id, "start")
                    self._start_pushed.add(lm.match_id)

        # Partition active recipients into per-map (full/home) vs series-finale-only (concise).
        group_confs = {
            sub.group_id: sub for sub in await self.storage.subs.list_group_subscriptions()
        }
        per_map_recipients: dict[int, set[int]] = {}
        concise_recipients: dict[int, set[int]] = {}
        for g, mentions in recipients.items():
            conf = group_confs.get(g)
            mode = conf.mode if conf is not None else "full"
            if mode == "concise":
                concise_recipients[g] = mentions
            else:
                per_map_recipients[g] = mentions

        final_idx = _final_map_index(match)
        concise_pushed = (
            lm.match_id in self._concise_pushed_matches
            or await self.storage.catalog.already_pushed(lm.match_id, _CONCISE_FINAL_PUSH_KEY)
        )
        if concise_pushed:
            self._concise_pushed_matches.add(lm.match_id)

        for i, mp in enumerate(match.maps):
            if not mp.finished:
                continue
            if _is_default_map(mp) and i != final_idx:
                continue

            alt_key = f"{mp.name}:{mp.team1_score}-{mp.team2_score}"
            full_already_pushed = await self.storage.catalog.already_pushed(
                lm.match_id, mp.key()
            ) or await self.storage.catalog.already_pushed(lm.match_id, alt_key)

            needs_full = bool(per_map_recipients) and not full_already_pushed
            needs_concise = (
                bool(concise_recipients)
                and match.series_over
                and final_idx is not None
                and i == final_idx
                and not concise_pushed
            )

            # When all groups are muted (no active recipients), mark full map key pushed so
            # night-muted matches finish cleanly without stalling in pending (covered by morning report).
            if not recipients:
                if not full_already_pushed:
                    await self.storage.catalog.mark_pushed(lm.match_id, mp.key())
                continue

            if not needs_full and not needs_concise:
                continue

            pk = f"{lm.match_id}:{mp.key()}"
            has_rating = bool(mp.team1_players or mp.team2_players) or _is_default_map(mp)
            if not has_rating:
                first = self._pending_since.setdefault(pk, ts)
                if ts - first < 8.0 * 60.0:
                    self._score_stable.discard(lm.match_id)
                    continue

            batch_targets: dict[int, set[int]] = {}
            if needs_full:
                batch_targets.update(per_map_recipients)
            if needs_concise:
                batch_targets.update(concise_recipients)

            if await self._push_map(match, i, batch_targets, now=ts):
                if needs_full:
                    await self.storage.catalog.mark_pushed(lm.match_id, mp.key())
                if needs_concise:
                    await self.storage.catalog.mark_pushed(lm.match_id, _CONCISE_FINAL_PUSH_KEY)
                    self._concise_pushed_matches.add(lm.match_id)
                    concise_pushed = True
                self._pending_since.pop(pk, None)

        if not match.series_over:
            self._over_since.pop(lm.match_id, None)
            return

        # Series is over: verify ALL required full AND concise cards are enqueued before stopping.
        pending: list[str] = []
        for i, mp in enumerate(match.maps):
            if not mp.finished:
                continue
            if _is_default_map(mp) and i != final_idx:
                continue
            alt_key = f"{mp.name}:{mp.team1_score}-{mp.team2_score}"
            full_done = (not per_map_recipients) or (
                await self.storage.catalog.already_pushed(lm.match_id, mp.key())
                or await self.storage.catalog.already_pushed(lm.match_id, alt_key)
            )
            concise_done = (
                (not concise_recipients)
                or (final_idx is None)
                or (i != final_idx)
                or concise_pushed
            )
            if not (full_done and concise_done):
                pending.append(mp.name)

        first_over = self._over_since.setdefault(lm.match_id, ts)
        self._score_stable.discard(lm.match_id)
        if pending:
            if ts - first_over < 30.0 * 60.0:
                logger.info(
                    "[cs2] 系列赛已结束，等待生成剩余战报: %s vs %s · %s",
                    match.team1,
                    match.team2,
                    pending,
                )
            elif lm.match_id not in self._generation_alerted:
                self._generation_alerted.add(lm.match_id)
                logger.error(
                    "[cs2] 系列赛结束超 30 分钟仍未生成战报 %s: %s vs %s；继续低频重试",
                    pending,
                    match.team1,
                    match.team2,
                )
                await self._alert(
                    f"⚠️ cs2_results 战报生成持续失败: {match.team1} vs {match.team2}"
                    f" · {pending}；系统将继续重试"
                )
            return

        await self.storage.catalog.mark_done(lm.match_id)
        await self.storage.catalog.forget_old_pushed()
        await self._notify_series_finished(match, now=ts)
        self._drop_follow(
            lm.match_id,
            reason=f"系列赛结束 {match.team1} vs {match.team2}",
        )

    # ———————————————————— Event Warming (Skipped While Live Busy) ————————————————————

    async def ongoing_event_ids(self, *, priority: FetchPriority = "warm") -> set[str]:
        """Return currently ongoing / imminently starting whitelisted event IDs."""
        wl = await self.storage.catalog.whitelist_event_ids()
        if not wl:
            logger.info("[cs2] 顶级赛事白名单为空，先刷新一次再判定正在进行赛事")
            await self.refresh_whitelist()
            wl = await self.storage.catalog.whitelist_event_ids()

        html = await self.fetcher.get_html(
            URL_EVENTS,
            wait_selector="#FEATURED, .events-month",
            max_age=self.cfg.cs2_cache_events_ttl,
            stale_age=self.cfg.cs2_stale_events,
            priority=priority,
        )
        if not html:
            logger.warning("[cs2] 判定正在进行赛事时抓 /events 失败，暂视为无进行中赛事")
            return set()

        excl = set(self.cfg.cs2_force_exclude_events)
        etree = events_to_tree(html)
        try:
            feat = featured_event_ids(etree)
            events = parse_events(etree)
        except ParseError as exc:
            logger.warning("[cs2] 解析 /events 失败: %s", exc)
            return set()

        ids = {eid for eid in feat if eid in wl and eid not in excl}
        now_ms = time.time() * 1000.0
        lead_ms = self.cfg.cs2_ongoing_lead_days * 86_400_000.0
        today_start_ms = (
            datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            * 1000.0
        )
        for ev in events:
            if ev.event_id not in wl or ev.event_id in excl or not ev.start_unix:
                continue
            if (
                ev.start_unix <= now_ms + lead_ms
                and (ev.end_unix or ev.start_unix) >= today_start_ms
            ):
                ids.add(ev.event_id)
        return ids

    async def active_whitelist_events(self) -> list[str]:
        """Rank whitelisted events by today's match activity using local page cache only."""
        wl_view = await self.storage.catalog.whitelist_view()
        wl = set(wl_view.keys())
        excl = set(self.cfg.cs2_force_exclude_events)
        cnt: Counter[str] = Counter()

        mhtml = self.storage.cache.cache_get(
            URL_MATCHES, self.cfg.cs2_stale_matches
        ) or self.storage.cache.cache_get(URL_MATCHES, 86400 * 7)
        if mhtml:
            day_end = datetime.now(CN_TZ).replace(hour=23, minute=59, second=59, microsecond=0)
            end_ms = day_end.timestamp() * 1000.0
            try:
                mt = parse_tree(mhtml)
                for m in parse_upcoming_matches(mt):
                    if m.event_id in wl and m.event_id not in excl and m.start_unix <= end_ms:
                        cnt[m.event_id] += 1
                for lm in parse_live_matches(mt):
                    if lm.event_id in wl and lm.event_id not in excl:
                        cnt[lm.event_id] += 2
            except ParseError:
                pass

        rhtml = self.storage.cache.cache_get(
            URL_RESULTS, self.cfg.cs2_stale_results
        ) or self.storage.cache.cache_get(URL_RESULTS, 86400 * 7)
        if rhtml:
            start_ms = (
                datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                * 1000.0
            )
            for rm in self._filter_finished_rows(rhtml, start_ms, wl_view, excl):
                eid = rm.event_id or self._wl_id_for_match(rm.url, rm.event_name, wl_view, excl)
                if eid and eid not in excl:
                    cnt[eid] += 1
        return [eid for eid, _ in cnt.most_common()]

    async def warm_events(self) -> int:
        """Warm ongoing event overview pages for ``/cs2 赛程``, skipping when live-busy."""
        if self._live_busy():
            logger.debug(
                "[cs2] 当前正在追踪 %d 场直播，跳过赛事总览页保鲜", len(self._followed)
            )
            return 0
        if not await self.storage.subs.get_subscriptions():
            return 0

        try:
            ongoing = await self.ongoing_event_ids(priority="warm")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 赛事总览页保鲜: 判定进行中赛事失败: %s", exc)
            return 0
        if not ongoing:
            return 0

        order = sorted(ongoing)
        if len(order) > self.cfg.cs2_event_warm_cap:
            try:
                active = [e for e in await self.active_whitelist_events() if e in ongoing]
            except Exception:  # noqa: BLE001
                active = []
            order = active + [e for e in order if e not in active]

        wl_view = await self.storage.catalog.whitelist_view()
        warmed = 0
        for eid in order[: self.cfg.cs2_event_warm_cap]:
            if self._live_busy():
                break
            slug = str((wl_view.get(eid) or {}).get("slug") or "")
            url = f"{HLTV_BASE}/events/{eid}/{slug or 'x'}"
            try:
                html = await self.fetcher.get_html(
                    url,
                    wait_selector=(
                        ".event-hub-title, .swiss-visual-container, "
                        ".slotted-bracket-placeholder"
                    ),
                    max_age=self.cfg.cs2_cache_event_page_ttl,
                    priority="warm",
                )
                if html:
                    warmed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2] 赛事总览页保鲜失败 %s: %s", eid, exc)
        return warmed

    # ———————————————————— Daily Morning Report ————————————————————

    async def render_morning_report(self, *, now: float | None = None) -> bytes | None:
        """Fetch recent results & today's top-tier schedule and render the Morning Report PNG."""
        ts = time.time() if now is None else float(now)
        now_dt = datetime.fromtimestamp(ts, CN_TZ)

        if not await self.storage.catalog.whitelist_event_ids():
            await self.refresh_whitelist()

        results_html = await self.fetcher.get_html(
            URL_RESULTS,
            wait_selector=".result-con",
            max_age=300,
            priority="warm",
        )
        matches_html = await self.fetcher.get_html(
            URL_MATCHES,
            wait_selector=".match",
            max_age=300,
            priority="warm",
        )
        if not results_html or not matches_html:
            logger.warning("[cs2] 晨报数据拉取失败 (results/matches 为空)")
            return None

        try:
            mtree = parse_tree(matches_html)
            all_results = parse_results(results_html)
            all_upcoming = parse_upcoming_matches(mtree, page_fetched_at=ts)
            live_matches = parse_live_matches(mtree, page_fetched_at=ts)
        except ParseError as exc:
            logger.warning("[cs2] 晨报页面解析失败: %s", exc)
            return None

        wl_view = await self.storage.catalog.whitelist_view()
        excl = set(self.cfg.cs2_force_exclude_events)

        now_ms = ts * 1000.0
        cutoff_ms = now_ms - 24.0 * 3600.0 * 1000.0
        yesterday_finished: list[ScheduledMatch] = [
            rm.to_scheduled()
            for rm in all_results
            if cutoff_ms <= rm.finished_unix <= now_ms
            and self._is_top_tier_with_view(rm, wl_view, excl)
        ]
        yesterday_finished.sort(key=lambda m: m.start_unix)
        if len(yesterday_finished) > 8:
            yesterday_finished = yesterday_finished[-8:]

        next_day = now_dt.date() + timedelta(days=1)
        end_of_focus_ms = (
            datetime.combine(next_day, dt_time(12, 0, 0), tzinfo=CN_TZ).timestamp() * 1000.0
        )

        live_converted: list[ScheduledMatch] = []
        for lm in live_matches:
            if self._is_top_tier_with_view(lm, wl_view, excl):
                live_converted.append(
                    ScheduledMatch(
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
                )

        upcoming_top = [
            m
            for m in all_upcoming
            if m.start_unix <= end_of_focus_ms and self._is_top_tier_with_view(m, wl_view, excl)
        ]
        upcoming_top.sort(key=lambda m: m.start_unix)

        today_matches = (live_converted + upcoming_top)[:8]

        need: list[str] = []
        seen: set[str] = set()
        for m in yesterday_finished + today_matches:
            for u in (m.event_logo, m.team1_logo, m.team2_logo):
                if u and u not in seen and not self.storage.cache.has_logo(u):
                    need.append(u)
                    seen.add(u)
        if need:
            try:
                await self.fetcher.get_logos(URL_MATCHES, need, priority="warm")
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2] 晨报队标抓取异常: %s", exc)

        date_display = (
            f"{now_dt.year}年{now_dt.month}月{now_dt.day}日 {_WEEKDAYS_CN[now_dt.weekday()]}"
        )
        when_text = f"{now_dt.hour:02d}:{now_dt.minute:02d} 北京时间"
        vrs_map = await self.storage.catalog.vrs_ranks() if self.cfg.cs2_vrs_enabled else None

        try:
            return await render_morning_report_card(
                self.renderer,
                date_display,
                yesterday_finished,
                today_matches,
                when_text,
                report_time=self.cfg.cs2_morning_report_time,
                vrs=vrs_map,
                logo_resolver=self.storage.cache.logo_data_uri,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2] 晨报渲染失败: %s", exc)
            return None
        finally:
            self.storage.cache.end_render_touches()

    async def run_morning_report(
        self,
        *,
        force: bool = False,
        startup_catchup: bool = False,
        now: float | None = None,
    ) -> bool:
        """Render & enqueue the daily Morning Report (with startup catch-up & mute respect).

        - When ``startup_catchup=True`` (and ``not force``), only fires if Beijing wall clock
          has already reached ``cfg.cs2_morning_report_time`` today and today's report has not
          been pushed yet.
        - Respects custom per-group quiet-hours windows by deferring ``next_retry_at`` until
          ``group_mute_end_ts`` instead of bypassing mute.
        - Payload-first: renders PNG before committing outbox rows.
        """
        if not self.cfg.cs2_morning_report_enabled and not force:
            return False

        ts = time.time() if now is None else float(now)
        now_dt = datetime.fromtimestamp(ts, CN_TZ)
        today_str = now_dt.strftime("%Y-%m-%d")

        if startup_catchup and not force:
            parsed_hm = validate_hhmm(self.cfg.cs2_morning_report_time) or (8, 30)
            scheduled_today = now_dt.replace(
                hour=parsed_hm[0], minute=parsed_hm[1], second=0, microsecond=0
            )
            if now_dt < scheduled_today:
                return False

        if not force and await self.storage.catalog.has_morning_report_pushed(today_str):
            return False

        report_groups = await self.storage.subs.get_morning_report_groups()
        active_subs = await self.storage.subs.get_subscriptions()
        active_groups = [g for g in report_groups if g in active_subs]
        if not active_groups and not force:
            return False

        png = await self.render_morning_report(now=ts)
        if not png:
            return False

        if active_groups:
            deferred_until: dict[int, float] = {}
            for g in active_groups:
                mute_end = await self.storage.subs.group_mute_end_ts(g, now_ts=ts)
                if mute_end is not None:
                    deferred_until[g] = mute_end

            batch_key = make_batch_key("morning", today_str, "daily")
            await self.storage.outbox.prepare_and_commit_batch(
                batch_key,
                "morning",
                png,
                active_groups,
                entity_id=today_str,
                sub_key="daily",
                deferred_until=deferred_until,
                defer_reason="muted: 群处于免打扰时段，结束后投递晨报",
                allow_add_targets=True,
            )
            await self.storage.catalog.record_morning_report_pushed(today_str, len(active_groups))
            logger.info(
                "[cs2] 每日晨报已推入投递队列: %s -> %d 个群 (静音顺延 %d 个)",
                today_str,
                len(active_groups),
                len(deferred_until),
            )
        return True

    # ———————————————————— Daily Maintenance / Cleanup ————————————————————

    async def run_cleanup(self, *, now: float | None = None) -> dict[str, Any]:
        """Run daily cache, outbox, catalog pruning and SQLite WAL maintenance."""
        ts = time.time() if now is None else float(now)
        page_max_age = float(
            max(self.cfg.cs2_cache_events_ttl, self.cfg.cs2_cache_matches_ttl, 86400)
        )
        cache_stats = self.storage.cache.prune(
            page_max_age=page_max_age,
            logo_keep_days=self.cfg.cs2_logo_keep_days,
            now=ts,
        )
        outbox_stats = await self.storage.outbox.prune(
            self.cfg.cs2_delivery_keep_days,
            now=ts,
        )
        catalog_stats = await self.storage.catalog.prune_old(
            whitelist_sticky_days=self.cfg.cs2_featured_sticky_days,
            pushed_keep=400,
            event_logo_keep_days=180,
            now=ts,
        )
        db_stats = await self.storage.db.maintenance()

        self._no_recipient_matches.clear()
        self._roster_sighted.clear()
        self._concise_pushed_matches.clear()

        logger.info(
            "[cs2] 每日清理完成: 页面 %d / logo %d / outbox批次 %d (孤儿 %d) / "
            "白名单 %d / Major缓存 %d / WAL checkpoint=%s",
            cache_stats.get("pages_disk", 0),
            cache_stats.get("logos_disk", 0),
            outbox_stats.get("batches_deleted", 0),
            outbox_stats.get("orphans_deleted", 0),
            catalog_stats.get("whitelist_pruned", 0),
            catalog_stats.get("major_stage_pruned", 0),
            db_stats.get("checkpoint"),
        )
        return {
            "cache": cache_stats,
            "outbox": outbox_stats,
            "catalog": catalog_stats,
            "db": db_stats,
        }

    # ———————————————————— Fair Single-Step Poller & Main Poll Loop ————————————————————

    def _matches_scan_interval_seconds(self) -> float:
        active = max(5.0 * 60.0, float(self.cfg.cs2_matches_scan_interval) * 60.0)
        idle = max(active, float(self.cfg.cs2_matches_idle_scan_interval) * 60.0)
        return active if self._followed else idle

    def _failure_retry_seconds(self, normal_interval: float) -> float:
        normal = max(60.0, float(normal_interval))
        return min(normal, max(60.0, self.fetcher.backoff_remaining_seconds() + 5.0))

    async def _ensure_initial_whitelist(self) -> None:
        if self._initial_whitelist_done:
            return
        if not await self.storage.subs.get_subscriptions():
            return
        wl = await self.storage.catalog.whitelist_event_ids()
        if not wl:
            try:
                await self.refresh_whitelist()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2] 启动前首次刷新白名单失败: %s", exc)
        self._initial_whitelist_done = True

    async def _run_backstop_slot(
        self,
        now: float,
        backstop_every: float,
        *,
        clock: Callable[[], float],
    ) -> None:
        succeeded = False
        try:
            succeeded = await self.scan_backstop(now)
            if succeeded:
                self._last_backstop = clock()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 补报扫描失败: %s", exc)
        after = clock()
        self._next_backstop_at = after + (
            backstop_every if succeeded else self._failure_retry_seconds(backstop_every)
        )
        self._last_background_slot = "backstop"
        self._consecutive_follows = 0
        self._stat["last_poll"] = _now_text(after)

    async def _run_finale_slot(
        self,
        now: float,
        *,
        clock: Callable[[], float],
    ) -> bool:
        did_work = False
        try:
            did_work = await self._check_due_finale(now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2] 赛事收官检查失败: %s", exc)
        if did_work:
            after = clock()
            self._last_background_slot = "finale"
            self._consecutive_follows = 0
            self._next_finale_at = after
            self._stat["last_poll"] = _now_text(after)
            return True
        self._next_finale_at = now + 60.0
        return False

    async def poll_once(self, *, now: float | None = None) -> float:
        """Execute ONE due polling operation with starvation-free fair scheduling."""
        self.fetcher.maybe_log_metrics()
        if not await self.storage.subs.get_subscriptions():
            return 30.0

        await self._ensure_initial_whitelist()

        ts = time.time() if now is None else float(now)
        clock: Callable[[], float] = time.time if now is None else (lambda: ts)
        scan_every = self._matches_scan_interval_seconds()
        backstop_every = float(max(self.cfg.cs2_cache_results_ttl, 10 * 60))
        if self._next_backstop_at <= 0.0:
            self._next_backstop_at = ts + (15.0 if self._startup_backstop_pending else 60.0)

        # 1) Periodic /matches live scan.
        if ts >= self._next_scan_at:
            succeeded = await self.scan_live(now=ts)
            after = clock()
            self._next_scan_at = after + (
                scan_every if succeeded else self._failure_retry_seconds(scan_every)
            )
            if succeeded:
                self._stat["last_scan"] = after
            self._consecutive_follows = 0
            self._stat["last_poll"] = _now_text(after)
            return 0.0

        backstop_due = self.cfg.cs2_results_backstop and ts >= self._next_backstop_at
        finale_due = (
            (self.cfg.cs2_event_finale_enabled or self.cfg.cs2_major_stage_recap_enabled)
            and self.finale_service is not None
            and ts >= self._next_finale_at
        )

        # Determine earliest due live match (if any).
        earliest_live: tuple[float, LiveMatch] | None = None
        if self._followed:
            earliest_live = min(
                ((self._follow_due_at(lm.match_id, ts), lm) for lm in self._followed.values()),
                key=lambda item: item[0],
            )
        live_due = earliest_live is not None and earliest_live[0] <= ts

        # 2) Fair scheduling yield: when live matches continuously fire, guarantee that
        #    overdue backstop and event finale checks run at least once every
        #    _MAX_CONSECUTIVE_FOLLOWS live polls, alternating fairly between them.
        should_yield_to_bg = live_due and (backstop_due or finale_due) and (
            self._consecutive_follows >= _MAX_CONSECUTIVE_FOLLOWS
            or (backstop_due and (ts - self._next_backstop_at) >= backstop_every)
            or (
                finale_due
                and self._next_finale_at > 0.0
                and (ts - self._next_finale_at) >= 120.0
            )
        )
        if should_yield_to_bg:
            if backstop_due and finale_due:
                if self._last_background_slot == "backstop":
                    if await self._run_finale_slot(ts, clock=clock):
                        return 0.0
                    await self._run_backstop_slot(ts, backstop_every, clock=clock)
                    return 0.0
                await self._run_backstop_slot(ts, backstop_every, clock=clock)
                return 0.0
            if backstop_due:
                await self._run_backstop_slot(ts, backstop_every, clock=clock)
                return 0.0
            if finale_due and await self._run_finale_slot(ts, clock=clock):
                return 0.0
            self._consecutive_follows = 0

        # 3) Live match follow slot (highest priority during normal cadence).
        if live_due and earliest_live is not None:
            _, lm = earliest_live
            self._follow_last[lm.match_id] = ts
            await self.follow_match(lm, now=ts)
            after = clock()
            if lm.match_id in self._followed:
                self._follow_last[lm.match_id] = after
            else:
                self._follow_last.pop(lm.match_id, None)
            self._consecutive_follows += 1
            self._stat["last_poll"] = _now_text(after)
            return 0.0

        # 4) Backstop / Finale background slots when no live match is currently due.
        if backstop_due and finale_due:
            if self._last_background_slot == "backstop":
                if await self._run_finale_slot(ts, clock=clock):
                    return 0.0
                await self._run_backstop_slot(ts, backstop_every, clock=clock)
                return 0.0
            await self._run_backstop_slot(ts, backstop_every, clock=clock)
            return 0.0

        if backstop_due:
            await self._run_backstop_slot(ts, backstop_every, clock=clock)
            return 0.0

        if finale_due and await self._run_finale_slot(ts, clock=clock):
            return 0.0

        due: list[float] = [self._next_scan_at]
        if self.cfg.cs2_results_backstop:
            due.append(self._next_backstop_at)
        if (
            self.cfg.cs2_event_finale_enabled or self.cfg.cs2_major_stage_recap_enabled
        ) and self.finale_service is not None:
            due.append(self._next_finale_at)
        for mid in self._followed:
            due.append(self._follow_due_at(mid, ts))
        return max(1.0, min(30.0, min(due) - clock()))

    async def poll_loop(self) -> None:
        """Long-running single polling loop; guarantees initial whitelist before first scan."""
        await self._ensure_initial_whitelist()
        while True:
            try:
                delay = await self.poll_once()
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("[cs2] 轮询循环异常，30 秒后重试: %s", exc)
                await asyncio.sleep(30.0)


__all__ = ["MatchTrackerService"]
