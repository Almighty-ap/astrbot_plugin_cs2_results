"""v2.0 Event Finale & Major Swiss Stage Recap service.

All runtime state lives strictly inside :class:`FinaleService` instances owned by
``PluginRuntime`` (zero module-level mutable state).

Key v2.0 fixes:
- Preserves future ``end_unix`` backoff by passing ``force_earlier=False`` during routine
  scans and only pulling ``next_check_at`` earlier (``force_earlier=True``) when a series
  actually finishes.
- Eliminates infinite polling when ``end_unix == 0`` by persisting newly discovered
  ``end_unix`` / ``stage_group.final_end_unix`` back to SQLite ``event_finale_state`` and
  enforcing an explicit 14-day max-age cap from ``first_seen_at``.
- Eliminates the 4-hour post-Grand-Final delay by forcing a fresh ``max_age=0`` event page
  fetch whenever triggered immediately after a Grand Final / series end (or on retries).
- Persists and loads Major multi-stage HTML & participant rosters via the 30-day SQLite
  ``major_stage_cache`` table (never relying on the 24h ``FileCache``).
- Prevents premature finalization when ``recipients`` is temporarily empty while
  ``missing_sections`` still has grace retries remaining, and never sets ``finalized_at``
  when Stage 3 / combined Swiss recap rendering fails on the Playoffs-end poll.
- Passes ``allow_add_targets=True`` to ``storage.outbox.prepare_batch()`` /
  ``prepare_and_commit_batch()`` so newly subscribed groups receive Major stage recaps
  and finale cards without silent drops.
- Dynamically handles both 2-stage and 3-stage Majors using ``recap.stage_key`` (never
  hardcoding ``"stage3"``), respects ``cfg.cs2_event_finale_grace_interval_min`` on
  preliminary stage retries, respects ``cfg.cs2_sub_any_tier``, and parses ``event_html``
  into an ``HTMLParser`` tree ONCE per check.
"""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from core.config import Config
from core.domain.errors import ParseError, StorageError
from core.domain.models import (
    CN_TZ,
    EventFinaleData,
    EventSummary,
    MajorStageRecapData,
    MatchDetail,
    TeamRef,
)
from core.parsers.events import (
    HTMLParser,
    parse_major_stage_info,
    safe_ts_ms,
    to_tree,
)
from core.parsers.finale import (
    merge_stage_participants,
    needs_stats_fetch,
    parse_event_finale,
    parse_major_stage_recap,
)
from core.rendering.digest_cards import render_event_finale_card
from core.rendering.engine import CardRenderer
from core.rendering.schedule_cards import render_major_stage_recap_card
from core.scraper.fetcher import FetcherProtocol
from core.security import HLTV_BASE
from core.services.aliases import team_key
from core.storage import StorageBundle, make_batch_key

logger = logging.getLogger("cs2_results.services.finale")

AlertFn = Callable[[str], Awaitable[Any] | Any]

MAX_WATCH_AGE_SECONDS = 14.0 * 86400.0
POST_END_EXPIRY_SECONDS = 7.0 * 86400.0
_FIRST_SEEN_META_PREFIX = "finale_first_seen:"
_FORCE_FRESH_META_PREFIX = "finale_force_fresh:"
_COMBINED_STAGE_KEYS: tuple[str, ...] = ("stage3", "stage2", "swiss")
_MUTE_DEFER_REASON = "muted: 群处于免打扰时段，结束后投递"


def _now_text(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts), CN_TZ)
    return dt.strftime("%Y-%m-%d %H:%M")


def _unix_to_seconds(value: int | float) -> float:
    val = float(value or 0)
    if val <= 0:
        return 0.0
    return val / 1000.0 if val > 10**11 else val


def _extract_tree_end_unix(tree: HTMLParser) -> int:
    """Extract this event page's own end timestamp (ms) from an already-parsed tree."""
    date_node = tree.css_first(".event-header-component .eventdate")
    if date_node is None:
        for cand in tree.css(".eventdate"):
            if cand.css("span[data-unix]"):
                date_node = cand
                break
    if date_node is None:
        return 0
    spans = date_node.css("span[data-unix]")
    if not spans:
        return 0
    start_unix = safe_ts_ms(spans[0].attributes.get("data-unix"))
    end_unix = safe_ts_ms(spans[-1].attributes.get("data-unix"))
    return end_unix or start_unix


def _build_stage_recap_caption(recap: MajorStageRecapData) -> str:
    ev_name = recap.event_name or recap.event_id or "CS2 Major"
    ev_url = recap.event_url or ""
    stage_label = recap.stage_label or "Stage"

    adv_buckets = recap.by_record("advanced")
    elim_buckets = recap.by_record("eliminated")
    adv_parts = [
        f"{rec} " + "、".join(row.team_name for row in adv_buckets[rec])
        for rec in ("3-0", "3-1", "3-2")
        if adv_buckets.get(rec)
    ]
    elim_parts = [
        f"{rec} " + "、".join(row.team_name for row in elim_buckets[rec])
        for rec in ("2-3", "1-3", "0-3")
        if elim_buckets.get(rec)
    ]
    lines = [f"📊 {ev_name} · {stage_label} 晋级赛况表"]
    if adv_parts:
        lines.append(f"✅ 晋级：{' | '.join(adv_parts)}")
    if elim_parts:
        lines.append(f"❌ 出局：{' | '.join(elim_parts)}")
    if ev_url:
        lines.append(ev_url)
    return "\n".join(lines)


def _build_finale_caption(finale: EventFinaleData, *, fallback_url: str = "") -> str:
    ev_name = finale.event_name or f"Event {finale.event_id}"
    ev_url = finale.event_url or fallback_url
    champ_name = (finale.champion.team_name if finale.champion else "").strip()
    champ_part = f" | 冠军：{champ_name}" if champ_name else ""
    if ev_url:
        return f"🏆 {ev_name} 已收官{champ_part}\n{ev_url}"
    return f"🏆 {ev_name} 已收官{champ_part}"


class FinaleService:
    """Coordinates Event Finale cards and Valve CS Major Swiss Stage Recap cards."""

    def __init__(
        self,
        cfg: Config,
        storage: StorageBundle,
        fetcher: FetcherProtocol,
        renderer: CardRenderer,
        alert_fn: AlertFn | None = None,
    ) -> None:
        self.cfg = cfg
        self.storage = storage
        self.fetcher = fetcher
        self.renderer = renderer
        self._alert_fn = alert_fn

        # Instance-scoped mutable state (zero module-level globals).
        self._inflight: set[str] = set()
        self._fresh_fetch_events: set[str] = set()
        self._first_seen_at: dict[str, float] = {}

    async def _alert(self, text: str) -> None:
        if self._alert_fn is None:
            return
        try:
            res = self._alert_fn(text)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.finale] 发送告警失败: %s", exc)

    # ———————————————————— First-Seen & Fresh-Trigger Metadata ————————————————————

    async def _record_first_seen_if_absent(self, eid: str, ts: float) -> float:
        cached = self._first_seen_at.get(eid)
        if cached is not None and cached > 0:
            return cached
        raw = await self.storage.catalog.get_meta(f"{_FIRST_SEEN_META_PREFIX}{eid}")
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    self._first_seen_at[eid] = val
                    return val
            except ValueError:
                pass
        self._first_seen_at[eid] = ts
        await self.storage.catalog.set_meta(f"{_FIRST_SEEN_META_PREFIX}{eid}", str(ts))
        return ts

    async def _get_or_init_first_seen(
        self,
        eid: str,
        *,
        row: Mapping[str, Any] | None,
        now: float,
    ) -> float:
        if row is not None and row.get("first_seen_at") is not None:
            try:
                val = float(row["first_seen_at"])
                if val > 0:
                    self._first_seen_at[eid] = val
                    return val
            except (TypeError, ValueError):
                pass
        cached = self._first_seen_at.get(eid)
        if cached is not None and cached > 0:
            return cached
        raw = await self.storage.catalog.get_meta(f"{_FIRST_SEEN_META_PREFIX}{eid}")
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    self._first_seen_at[eid] = val
                    return val
            except ValueError:
                pass
        initial = now
        if row is not None and row.get("updated_at") is not None:
            try:
                upd = float(row["updated_at"])
                if 0 < upd < initial:
                    initial = upd
            except (TypeError, ValueError):
                pass
        self._first_seen_at[eid] = initial
        await self.storage.catalog.set_meta(f"{_FIRST_SEEN_META_PREFIX}{eid}", str(initial))
        return initial

    async def _mark_force_fresh(self, eid: str) -> None:
        self._fresh_fetch_events.add(eid)
        await self.storage.catalog.set_meta(f"{_FORCE_FRESH_META_PREFIX}{eid}", "1")

    async def _consume_force_fresh(self, eid: str) -> bool:
        in_mem = eid in self._fresh_fetch_events
        self._fresh_fetch_events.discard(eid)
        raw = await self.storage.catalog.get_meta(f"{_FORCE_FRESH_META_PREFIX}{eid}")
        if raw is not None:
            await self.storage.catalog.delete_meta(f"{_FORCE_FRESH_META_PREFIX}{eid}")
        return in_mem or bool(raw)

    async def _clear_event_meta(self, eid: str) -> None:
        self._first_seen_at.pop(eid, None)
        self._fresh_fetch_events.discard(eid)
        await self.storage.catalog.delete_meta(f"{_FIRST_SEEN_META_PREFIX}{eid}")
        await self.storage.catalog.delete_meta(f"{_FORCE_FRESH_META_PREFIX}{eid}")

    # ———————————————————— Major Stage Resolution & Watch Registration ————————————————————

    async def _find_major_final_event(
        self,
        base_key: str,
        *,
        exclude_eid: str = "",
        event_details: Mapping[str, EventSummary] | None = None,
    ) -> tuple[str, str, str, int] | None:
        if not base_key:
            return None
        candidates: list[tuple[tuple[int, int, int], str, str, str, int]] = []
        seen: set[str] = set()

        def _consider(eid: str, slug: str, name: str, end_unix: int) -> None:
            if not eid or eid == exclude_eid or eid in seen:
                return
            info = parse_major_stage_info(name, slug)
            if not info or info["base_key"] != base_key or info["is_preliminary"]:
                return
            seen.add(eid)
            score = (1, int(info["stage_order"]), int(end_unix or 0))
            candidates.append(
                (score, eid, slug, str(info["base_name"] or name), int(end_unix or 0))
            )

        if event_details:
            for det in event_details.values():
                _consider(det.event_id, det.slug, det.name, det.end_unix)
        wl_view = await self.storage.catalog.whitelist_view()
        for weid, winfo in wl_view.items():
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

    async def note_watched_event(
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
        """Register or refresh an event watched for finale / Major stage recap detection.

        During routine ``scan_live`` / ``scan_backstop`` calls, ``force_earlier`` stays
        ``False`` so future ``end_unix`` backoff is NEVER clobbered back to 2 minutes.
        Only pass ``force_earlier=True`` when a series actually finishes (e.g. Grand Final
        or Major Swiss decider), which also flags the next fetch as ``max_age=0``.
        """
        eid = str(event_id or "").strip()
        if not eid:
            return
        if eid in set(self.cfg.cs2_force_exclude_events):
            return

        ts = time.time() if now is None else float(now)
        wl_info = (await self.storage.catalog.whitelist_view()).get(eid) or {}
        eff_slug = str(slug or wl_info.get("slug") or "").strip()
        eff_name = str(name or wl_info.get("name") or "").strip()

        major_info = parse_major_stage_info(eff_name, eff_slug)
        if major_info and major_info["is_preliminary"]:
            target = await self._find_major_final_event(
                str(major_info["base_key"]),
                exclude_eid=eid,
                event_details=event_details,
            )
            if target is not None:
                feid, fslug, fname, fend = target
                fend_sec = _unix_to_seconds(fend)
                fchk = fend_sec if fend_sec > 0 else (ts + 3600.0)
                await self._record_first_seen_if_absent(feid, ts)
                await self.storage.catalog.note_watched_event(
                    feid,
                    slug=fslug,
                    name=fname,
                    end_unix=fend,
                    next_check_at=fchk,
                    force_earlier=False,
                    now=ts,
                )
                if not self.cfg.cs2_major_stage_recap_enabled:
                    old = await self.storage.catalog.get_finale_state(eid)
                    if old is not None and old.get("finalized_at") is None:
                        await self.storage.catalog.update_finale_state(
                            eid,
                            slug=eff_slug,
                            name=eff_name,
                            finalized_at=ts,
                        )
                        await self._clear_event_meta(eid)
                    return

        await self._record_first_seen_if_absent(eid, ts)
        await self.storage.catalog.note_watched_event(
            eid,
            slug=eff_slug,
            name=eff_name,
            end_unix=int(end_unix or 0),
            next_check_at=next_check_at,
            force_earlier=force_earlier,
            now=ts,
        )
        if force_earlier:
            await self._mark_force_fresh(eid)

    async def on_series_finished(
        self,
        match: MatchDetail,
        *,
        now: float | None = None,
    ) -> None:
        """React to a completed match series by pulling finale / stage recap checks earlier."""
        eid = (match.event_id or "").strip()
        if not eid or eid in set(self.cfg.cs2_force_exclude_events):
            return
        if not (self.cfg.cs2_event_finale_enabled or self.cfg.cs2_major_stage_recap_enabled):
            return

        ts = time.time() if now is None else float(now)
        st = await self.storage.catalog.get_finale_state(eid)
        eu_sec = _unix_to_seconds(int(st.get("end_unix") or 0)) if st else 0.0
        stage_l = (match.stage or "").lower()
        is_final = "final" in stage_l and "semi" not in stage_l and "quarter" not in stage_l

        major_info = parse_major_stage_info(match.event_name or "")
        major_stage_check = False
        if major_info and self.cfg.cs2_major_stage_recap_enabled:
            if major_info["is_preliminary"]:
                major_stage_check = (
                    match.best_of >= 3 or eu_sec == 0.0 or ts >= eu_sec - 86400.0
                )
            elif match.best_of >= 3:
                # Dynamically support BOTH 2-stage ("stage2"/"swiss") and 3-stage ("stage3") Majors!
                cached_stage = await self.storage.catalog.load_major_stage_cache(eid, now=ts)
                known_key = str((cached_stage or {}).get("stage_key") or "").strip().lower()
                keys_to_check = (known_key,) if known_key else _COMBINED_STAGE_KEYS
                already_recapped = False
                for sk in keys_to_check:
                    if await self.storage.catalog.has_any_major_stage_recap_pushed(eid, sk):
                        already_recapped = True
                        break
                if not already_recapped:
                    major_stage_check = True

        if is_final or eu_sec == 0.0 or ts >= eu_sec or major_stage_check:
            await self.note_watched_event(
                eid,
                name=match.event_name,
                next_check_at=ts + 120.0,
                force_earlier=True,
                now=ts,
            )

    # ———————————————————— Recipient Resolution ————————————————————

    async def resolve_finale_recipients(
        self,
        event_id: str,
        team_keys: set[str],
        player_ids: set[str],
        *,
        mention_team_keys: set[str] | None = None,
        mention_player_ids: set[str] | None = None,
        related_event_ids: Iterable[str] | None = None,
    ) -> dict[int, set[int]]:
        """Compute ``{group_id -> set[qq_user_id]}`` for finale & Major stage recap cards.

        - Respects ``cfg.cs2_sub_any_tier`` and ``cfg.cs2_force_exclude_events``.
        - Top-tier whitelisted events go to all ``full`` / ``concise`` groups, and to
          ``home`` groups that have a matching personal subscription.
        - Non-top-tier events only go to groups with matching personal subscriptions when
          ``cfg.cs2_sub_any_tier`` is ``True`` (otherwise skipped completely).
        - Night-muted groups remain in the returned map and are deferred in the outbox
          until their quiet-hours window ends.
        """
        firehose = await self.storage.subs.get_subscriptions()
        if not firehose:
            return {}

        excl = set(self.cfg.cs2_force_exclude_events)
        if event_id in excl:
            return {}

        wl = await self.storage.catalog.whitelist_event_ids()
        top = (event_id in wl) or any(
            (rid in wl and rid not in excl) for rid in (related_event_ids or ())
        )
        allow_any_tier = bool(self.cfg.cs2_sub_any_tier)
        if not top and not allow_any_tier:
            return {}

        subs = await self.storage.subs.recipients_for(firehose, team_keys, player_ids)
        m_tkeys = set(mention_team_keys or ())
        m_pids = set(mention_player_ids or ())
        mention_subs = (
            await self.storage.subs.recipients_for(firehose, m_tkeys, m_pids)
            if (m_tkeys or m_pids)
            else {}
        )

        group_confs = {
            sub.group_id: sub for sub in await self.storage.subs.list_group_subscriptions()
        }

        out: dict[int, set[int]] = {}
        for g in firehose:
            conf = group_confs.get(g)
            mode = conf.mode if conf is not None else "full"
            if mode == "home":
                if g in subs and (top or allow_any_tier):
                    out[g] = set(mention_subs.get(g, set()))
            elif top:
                out[g] = set(mention_subs.get(g, set()))
            elif allow_any_tier and g in subs:
                out[g] = set(mention_subs.get(g, set()))
        return out

    # ———————————————————— Asset Preloading & Major Stage Cache ————————————————————

    async def _download_finale_assets(
        self,
        finale: EventFinaleData,
        event_url: str,
    ) -> tuple[bytes | None, dict[str, bytes]]:
        need_logos = [u for u in finale.logo_urls() if u and not self.storage.cache.has_logo(u)]
        if need_logos:
            try:
                await self.fetcher.get_logos(event_url, need_logos, priority="scan")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2.finale] 收官卡 logo 下载异常(忽略降级): %s", exc)

        mvp_bytes: bytes | None = None
        if finale.mvp and finale.mvp.avatar_url:
            try:
                mvp_bytes = await self.fetcher.fetch_bytes(finale.mvp.avatar_url, priority="scan")
            except Exception:  # noqa: BLE001
                mvp_bytes = None

        tote_avatars: dict[str, bytes] = {}
        for player in finale.team_of_the_event[:5]:
            if not player.avatar_url:
                continue
            key = str(player.player_id or player.nick or "").strip()
            if not key or key in tote_avatars:
                continue
            try:
                img = await self.fetcher.fetch_bytes(player.avatar_url, priority="scan")
                if img:
                    tote_avatars[key] = img
            except Exception:  # noqa: BLE001
                continue
        return mvp_bytes, tote_avatars

    async def _download_stage_recap_assets(
        self,
        recap: MajorStageRecapData,
        event_url: str,
    ) -> None:
        need_logos = [u for u in recap.logo_urls() if u and not self.storage.cache.has_logo(u)]
        if need_logos:
            try:
                await self.fetcher.get_logos(event_url, need_logos, priority="scan")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2.finale] Major 赛段表 logo 下载异常(忽略降级): %s", exc)

    async def _persist_major_stage_snapshot(
        self,
        eid: str,
        *,
        ev_url: str,
        event_html: str,
        finale: EventFinaleData,
        stage_recap: MajorStageRecapData | None,
        ts: float,
    ) -> None:
        """Persist Major stage HTML & participant lists in the 30-day SQLite table."""
        is_major = bool(
            (finale.stage_group and finale.stage_group.is_major) or stage_recap is not None
        )
        if not is_major:
            return

        teams: list[TeamRef] = list(finale.teams)
        seen_tkeys = {tm.team_key for tm in teams if tm.team_key}
        pids: set[str] = set(finale.player_ids)
        stage_key = ""
        if stage_recap is not None:
            stage_key = stage_recap.stage_key
            for tm in stage_recap.teams:
                if tm.team_key and tm.team_key not in seen_tkeys:
                    seen_tkeys.add(tm.team_key)
                    teams.append(tm)
            pids.update(stage_recap.player_ids)

        await self.storage.catalog.save_major_stage_cache(
            eid,
            stage_key=stage_key,
            url=ev_url,
            html=event_html,
            teams=teams,
            player_ids=sorted(pids),
            ttl_days=30.0,
            now=ts,
        )

    async def _merge_major_stage_participants_from_db(
        self,
        finale: EventFinaleData,
        *,
        ts: float,
    ) -> list[str]:
        """Merge sibling Major stages (Stage 1/2/3) from 30-day SQLite ``major_stage_cache``."""
        stage_group = finale.stage_group
        if not (stage_group and stage_group.is_major and stage_group.sibling_stages):
            return []

        sibling_ids: list[str] = []
        cached_htmls: list[str] = []
        seen_tkeys = {tm.team_key for tm in finale.teams if tm.team_key}
        extra_pids: set[str] = set(finale.player_ids)

        for st_info in stage_group.sibling_stages:
            st_id = st_info.event_id.strip()
            if not st_id:
                continue
            sibling_ids.append(st_id)
            cached = await self.storage.catalog.load_major_stage_cache(st_id, now=ts)
            if not cached:
                continue
            st_html = str(cached.get("html") or "")
            if st_html:
                cached_htmls.append(st_html)
            for raw_t in cached.get("teams") or []:
                if not isinstance(raw_t, dict):
                    continue
                tname = str(raw_t.get("name") or "").strip()
                tkey = str(raw_t.get("team_key") or "").strip() or team_key(tname)
                if not tkey or tkey in seen_tkeys:
                    continue
                seen_tkeys.add(tkey)
                finale.teams.append(
                    TeamRef(
                        name=tname,
                        team_id=str(raw_t.get("team_id") or ""),
                        logo_url=raw_t.get("logo_url"),
                        team_key=tkey,
                    )
                )
            for pid in cached.get("player_ids") or []:
                pid_s = str(pid or "").strip()
                if pid_s:
                    extra_pids.add(pid_s)

        if cached_htmls:
            merge_stage_participants(finale, cached_htmls)
        finale.player_ids = sorted(set(finale.player_ids) | extra_pids)
        return sibling_ids

    # ———————————————————— Dispatch Helpers (Payload-First + New Subscribers) ————————————————————

    async def _build_mute_deferrals(
        self,
        group_ids: Iterable[int],
        *,
        ts: float,
    ) -> dict[int, float]:
        deferred: dict[int, float] = {}
        for g in group_ids:
            mute_end = await self.storage.subs.group_mute_end_ts(g, now_ts=ts)
            if mute_end is not None:
                deferred[g] = mute_end
        return deferred

    async def _dispatch_major_stage_recap(
        self,
        eid: str,
        recap: MajorStageRecapData,
        *,
        ts: float,
        related_event_ids: Iterable[str] | None = None,
    ) -> bool:
        """Render & enqueue a Major Swiss stage recap card.

        Returns ``False`` on render failure so the caller retries without prematurely
        finalizing the event. Uses ``allow_add_targets=True`` so newly subscribed groups
        are added cleanly to an existing stage recap batch.
        """
        stage_key = (recap.stage_key or "").strip().lower()
        if not stage_key:
            return True

        team_keys = {tm.team_key for tm in recap.teams if tm.team_key}
        player_ids = set(recap.player_ids)
        adv_tkeys = {
            (row.team_key or team_key(row.team_name))
            for row in recap.advanced
            if (row.team_key or row.team_name)
        }
        recipients = await self.resolve_finale_recipients(
            eid,
            team_keys,
            player_ids,
            mention_team_keys=adv_tkeys,
            related_event_ids=related_event_ids,
        )
        unpushed = await self.storage.catalog.filter_unpushed_stage_recap_groups(
            eid, stage_key, recipients.keys()
        )
        if not recipients or not unpushed:
            return True

        batch_key = make_batch_key("major_stage", eid, stage_key)
        caption = _build_stage_recap_caption(recap)

        # Reuse verified existing payload when adding newly subscribed groups;
        # otherwise render PNG FIRST (payload-first, zero NULL-payload orphan rows).
        existing_payload: bytes | None = None
        try:
            existing_payload = await self.storage.outbox.get_payload(batch_key)
        except StorageError as exc:
            logger.warning("[cs2.finale] 读取已有 Major 赛段 payload 失败，重新渲染: %s", exc)
            existing_payload = None

        png: bytes | None = existing_payload
        if png is None:
            ev_url = recap.event_url or f"{HLTV_BASE}/events/{eid}/x"
            await self._download_stage_recap_assets(recap, ev_url)
            when = f"{_now_text(ts)} 北京时间"
            vrs_map = await self.storage.catalog.vrs_ranks() if self.cfg.cs2_vrs_enabled else None
            try:
                png = await render_major_stage_recap_card(
                    self.renderer,
                    recap,
                    when,
                    vrs=vrs_map,
                    logo_resolver=self.storage.cache.logo_data_uri,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "[cs2.finale] Major 赛段晋级表渲染失败 %s %s: %s",
                    recap.event_name or eid,
                    recap.stage_label,
                    exc,
                )
                return False
            finally:
                self.storage.cache.end_render_touches()

        unpushed = await self.storage.catalog.filter_unpushed_stage_recap_groups(
            eid, stage_key, recipients.keys()
        )
        if not unpushed:
            return True

        mentions_map = {g: recipients[g] for g in unpushed if recipients.get(g)}
        deferred_until = await self._build_mute_deferrals(unpushed, ts=ts)

        if existing_payload is not None:
            await self.storage.outbox.prepare_batch(
                batch_key,
                "major_stage",
                unpushed,
                caption=caption,
                entity_id=eid,
                sub_key=stage_key,
                mentions=mentions_map,
                deferred_until=deferred_until,
                defer_reason=_MUTE_DEFER_REASON,
                allow_add_targets=True,
            )
        else:
            await self.storage.outbox.prepare_and_commit_batch(
                batch_key,
                "major_stage",
                png,
                unpushed,
                caption=caption,
                entity_id=eid,
                sub_key=stage_key,
                mentions=mentions_map,
                deferred_until=deferred_until,
                defer_reason=_MUTE_DEFER_REASON,
                allow_add_targets=True,
            )

        await self.storage.catalog.record_major_stage_recap_pushed(eid, stage_key, unpushed)
        logger.info(
            "[cs2.finale] Major 赛段晋级表已进入投递队列: %s %s -> 群 %s",
            recap.event_name or eid,
            recap.stage_label,
            sorted(unpushed),
        )
        return True

    # ———————————————————— Main Event Finale Processing ————————————————————

    def _is_watch_expired(
        self,
        *,
        end_unix: int,
        first_seen: float,
        ts: float,
    ) -> bool:
        end_sec = _unix_to_seconds(end_unix)
        if end_sec > 0.0 and ts > end_sec + POST_END_EXPIRY_SECONDS:
            return True
        return (ts - first_seen) >= MAX_WATCH_AGE_SECONDS

    def _next_poll_delay(
        self,
        *,
        end_unix: int,
        stage_recap: MajorStageRecapData | None,
        was_fresh_trigger: bool,
        ts: float,
    ) -> float:
        if stage_recap is not None and stage_recap.round5_active:
            return 20.0 * 60.0
        if was_fresh_trigger:
            return 10.0 * 60.0
        end_sec = _unix_to_seconds(end_unix)
        if end_sec <= 0.0 or ts >= end_sec:
            return 30.0 * 60.0
        return 4.0 * 3600.0

    async def process_event_finale(
        self,
        event_id: str | Mapping[str, Any],
        *,
        row: Mapping[str, Any] | None = None,
        now: float | None = None,
        live_ids: set[str] | None = None,
        force_fresh: bool = False,
    ) -> bool:
        """Inspect a watched event and dispatch Major stage recap / Event Finale card.

        Accepts either an ``event_id: str`` or a ``event_finale_state`` row mapping.
        """
        ts = time.time() if now is None else float(now)
        if isinstance(event_id, Mapping):
            state_row: Mapping[str, Any] | None = event_id
            eid = str(event_id.get("event_id") or "").strip()
        else:
            eid = str(event_id or "").strip()
            state_row = row

        if not eid or eid in self._inflight:
            return True
        self._inflight.add(eid)
        try:
            if state_row is None:
                state_row = await self.storage.catalog.get_finale_state(eid)
                if state_row is None:
                    await self.note_watched_event(eid, now=ts)
                    state_row = await self.storage.catalog.get_finale_state(eid) or {
                        "event_id": eid,
                        "slug": "",
                        "name": "",
                        "end_unix": 0,
                        "retry_count": 0,
                        "first_ended_at": None,
                    }

            if eid in set(self.cfg.cs2_force_exclude_events):
                await self.storage.catalog.update_finale_state(eid, finalized_at=ts)
                await self._clear_event_meta(eid)
                return True

            first_seen = await self._get_or_init_first_seen(eid, row=state_row, now=ts)
            wl_info = (await self.storage.catalog.whitelist_view()).get(eid) or {}
            slug = str(state_row.get("slug") or wl_info.get("slug") or "").strip()
            url = f"{HLTV_BASE}/events/{eid}/{slug or 'x'}"
            retry_count = int(state_row.get("retry_count") or 0)
            stored_end_unix = int(state_row.get("end_unix") or 0)

            was_fresh_trigger = force_fresh or await self._consume_force_fresh(eid)
            fetch_max_age = (
                0 if (retry_count > 0 or was_fresh_trigger) else self.cfg.cs2_cache_event_page_ttl
            )
            event_html = await self.fetcher.get_html(
                url,
                wait_selector=".event-hub-title, .placements, .event-header-component",
                max_age=fetch_max_age,
                priority="scan",
            )
            if not event_html:
                if self._is_watch_expired(end_unix=stored_end_unix, first_seen=first_seen, ts=ts):
                    await self.storage.catalog.update_finale_state(eid, finalized_at=ts)
                    await self._clear_event_meta(eid)
                    logger.info("[cs2.finale] 赛事 %s 超出观测上限且无法抓取，已封存", eid)
                    return True
                await self.storage.catalog.update_finale_state(eid, next_check_at=ts + 15.0 * 60.0)
                return False

            # Parse event_html into an HTMLParser tree ONCE per check.
            event_tree = to_tree(event_html)
            try:
                parsed = parse_event_finale(
                    event_tree,
                    event_id=eid,
                    event_url=url,
                    live_ids=live_ids,
                )
                stage_recap_enabled = bool(self.cfg.cs2_major_stage_recap_enabled)
                stage_recap = (
                    parse_major_stage_recap(
                        event_tree,
                        event_id=eid,
                        event_url=parsed.event_url or url,
                        live_ids=live_ids,
                    )
                    if stage_recap_enabled
                    else None
                )
            except ParseError as exc:
                logger.warning("[cs2.finale] 解析赛事页 %s 失败: %s", eid, exc)
                await self.storage.catalog.update_finale_state(eid, next_check_at=ts + 15.0 * 60.0)
                return False

            ev_name = parsed.event_name or str(state_row.get("name") or "")
            ev_url = parsed.event_url or url
            stage_group = parsed.stage_group

            # Persist newly discovered end_unix (from event page or stage_group.final_end_unix)
            # back to SQLite so end_unix == 0 never polls forever.
            tree_end_unix = _extract_tree_end_unix(event_tree)
            sg_end_unix = (
                int(stage_group.final_end_unix or stage_group.group_end_unix or 0)
                if stage_group is not None
                else 0
            )
            discovered_end_unix = tree_end_unix or sg_end_unix
            eff_end_unix = discovered_end_unix if discovered_end_unix > 0 else stored_end_unix
            if eff_end_unix > 0 and eff_end_unix != stored_end_unix:
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                )

            # Persist Major stage data to 30-day SQLite cache immediately.
            await self._persist_major_stage_snapshot(
                eid,
                ev_url=ev_url,
                event_html=event_html,
                finale=parsed,
                stage_recap=stage_recap,
                ts=ts,
            )

            sibling_ids_early = [
                st.event_id.strip()
                for st in (stage_group.sibling_stages if stage_group else [])
                if st.event_id.strip()
            ]

            max_retries = int(self.cfg.cs2_event_finale_grace_retries)
            grace_sec = float(self.cfg.cs2_event_finale_grace_interval_min) * 60.0

            # ———— Branch 1: Preliminary stage (Major Stage 1/2/3, Play-In, Qualifier) ————
            if parsed.is_preliminary_stage:
                final_eid = stage_group.final_event_id.strip() if stage_group else ""
                if final_eid and final_eid != eid and stage_group is not None:
                    final_end = int(stage_group.final_end_unix or 0)
                    final_end_sec = _unix_to_seconds(final_end)
                    final_chk = final_end_sec if final_end_sec > 0.0 else (ts + 3600.0)
                    await self.note_watched_event(
                        final_eid,
                        slug=stage_group.final_event_slug,
                        name=stage_group.base_name,
                        end_unix=final_end,
                        next_check_at=final_chk,
                        force_earlier=False,
                        now=ts,
                    )

                if stage_recap is not None:
                    if stage_recap.stage_completed:
                        ok = await self._dispatch_major_stage_recap(
                            eid,
                            stage_recap,
                            ts=ts,
                            related_event_ids=sibling_ids_early,
                        )
                        if not ok:
                            await self.storage.catalog.update_finale_state(
                                eid,
                                slug=slug,
                                name=ev_name,
                                end_unix=eff_end_unix,
                                next_check_at=ts + 10.0 * 60.0,
                            )
                            return False
                        await self.storage.catalog.update_finale_state(
                            eid,
                            slug=slug,
                            name=ev_name,
                            end_unix=eff_end_unix,
                            finalized_at=ts,
                        )
                        await self._clear_event_meta(eid)
                        return True

                    if parsed.ended:
                        if retry_count < max_retries:
                            first_ended = state_row.get("first_ended_at") or ts
                            await self.storage.catalog.update_finale_state(
                                eid,
                                slug=slug,
                                name=ev_name,
                                end_unix=eff_end_unix,
                                first_ended_at=float(first_ended),
                                retry_count=retry_count + 1,
                                next_check_at=ts + grace_sec,
                            )
                            logger.info(
                                "[cs2.finale] Major 赛段 %s 已结束但晋级名单尚有 %d 个待定槽位，"
                                "%d 分钟后重试 (%d/%d)",
                                ev_name or eid,
                                stage_recap.pending_slots,
                                int(grace_sec // 60),
                                retry_count + 1,
                                max_retries,
                            )
                            return True
                        await self.storage.catalog.update_finale_state(
                            eid,
                            slug=slug,
                            name=ev_name,
                            end_unix=eff_end_unix,
                            finalized_at=ts,
                        )
                        await self._clear_event_meta(eid)
                        logger.info(
                            "[cs2.finale] Major 前置赛段 %s 宽限期满仍未凑齐晋级名单，已封存跳过",
                            ev_name or eid,
                        )
                        return True

                    if self._is_watch_expired(end_unix=eff_end_unix, first_seen=first_seen, ts=ts):
                        await self.storage.catalog.update_finale_state(
                            eid,
                            slug=slug,
                            name=ev_name,
                            end_unix=eff_end_unix,
                            finalized_at=ts,
                        )
                        await self._clear_event_meta(eid)
                        logger.info(
                            "[cs2.finale] Major 前置赛段 %s 超出最大观测周期，已封存",
                            ev_name or eid,
                        )
                        return True

                    delay = self._next_poll_delay(
                        end_unix=eff_end_unix,
                        stage_recap=stage_recap,
                        was_fresh_trigger=was_fresh_trigger,
                        ts=ts,
                    )
                    await self.storage.catalog.update_finale_state(
                        eid,
                        slug=slug,
                        name=ev_name,
                        end_unix=eff_end_unix,
                        next_check_at=ts + delay,
                    )
                    return True

                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    finalized_at=ts,
                )
                await self._clear_event_meta(eid)
                logger.info(
                    "[cs2.finale] 跳过非终局赛段收官卡: %s (reason=%s)%s",
                    ev_name or eid,
                    parsed.skip_reason or "preliminary",
                    f"，已归并至主赛事 {final_eid}" if final_eid and final_eid != eid else "",
                )
                return True

            # ———— Branch 2: Combined Swiss + Playoffs page (Stage 3/2 & Playoffs) ————
            stage_recap_ok = True
            if stage_recap is not None and stage_recap.stage_completed:
                stage_recap_ok = await self._dispatch_major_stage_recap(
                    eid,
                    stage_recap,
                    ts=ts,
                    related_event_ids=sibling_ids_early,
                )
                if not stage_recap_ok and not parsed.ended:
                    await self.storage.catalog.update_finale_state(
                        eid,
                        slug=slug,
                        name=ev_name,
                        end_unix=eff_end_unix,
                        next_check_at=ts + 10.0 * 60.0,
                    )
                    return False

            # ———— Branch 3: Event not ended yet ————
            if not parsed.ended:
                if self._is_watch_expired(end_unix=eff_end_unix, first_seen=first_seen, ts=ts):
                    await self.storage.catalog.update_finale_state(
                        eid,
                        slug=slug,
                        name=ev_name,
                        end_unix=eff_end_unix,
                        finalized_at=ts,
                    )
                    await self._clear_event_meta(eid)
                    logger.info("[cs2.finale] 赛事 %s 超出最大观测周期，已封存", ev_name or eid)
                    return True
                delay = self._next_poll_delay(
                    end_unix=eff_end_unix,
                    stage_recap=stage_recap,
                    was_fresh_trigger=was_fresh_trigger,
                    ts=ts,
                )
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    next_check_at=ts + delay,
                )
                return True

            if not self.cfg.cs2_event_finale_enabled:
                if not stage_recap_ok:
                    await self.storage.catalog.update_finale_state(
                        eid,
                        slug=slug,
                        name=ev_name,
                        end_unix=eff_end_unix,
                        next_check_at=ts + 10.0 * 60.0,
                    )
                    return False
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    finalized_at=ts,
                )
                await self._clear_event_meta(eid)
                return True

            # ———— Branch 4: Main Event Finale ————
            if needs_stats_fetch(parsed):
                stats_url = f"{HLTV_BASE}/stats?event={eid}"
                stats_html = await self.fetcher.get_html(
                    stats_url,
                    wait_selector=".stats-section, .top-players, .player-ratings-table",
                    max_age=0 if (retry_count > 0 or was_fresh_trigger) else 600,
                    priority="scan",
                )
                if stats_html:
                    try:
                        parsed = parse_event_finale(
                            event_tree,
                            stats_html=stats_html,
                            event_id=eid,
                            event_url=ev_url,
                            live_ids=live_ids,
                        )
                    except ParseError as exc:
                        logger.warning("[cs2.finale] stats 页二次解析失败 %s: %s", eid, exc)

            # Merge Stage 1/2/3 participants from 30-day SQLite major_stage_cache.
            sibling_ids = await self._merge_major_stage_participants_from_db(parsed, ts=ts)

            team_keys = {tm.team_key for tm in parsed.teams if tm.team_key}
            player_ids = set(parsed.player_ids)
            champ_tkey = team_key(parsed.champion.team_name) if parsed.champion else ""
            mention_tkeys = {champ_tkey} if champ_tkey else set()
            mvp_pid = (parsed.mvp.player_id or "").strip() if parsed.mvp else ""
            mention_pids = {mvp_pid} if mvp_pid else set()

            recipients = await self.resolve_finale_recipients(
                eid,
                team_keys,
                player_ids,
                mention_team_keys=mention_tkeys,
                mention_player_ids=mention_pids,
                related_event_ids=sibling_ids,
            )
            unpushed = (
                await self.storage.catalog.filter_unpushed_finale_groups(eid, recipients.keys())
                if recipients
                else []
            )
            missing = list(parsed.missing_sections)

            # Case A: Recipients exist and EVERY eligible group was already pushed earlier.
            if recipients and not unpushed:
                if not stage_recap_ok:
                    await self.storage.catalog.update_finale_state(
                        eid,
                        slug=slug,
                        name=ev_name,
                        end_unix=eff_end_unix,
                        next_check_at=ts + 10.0 * 60.0,
                    )
                    return False
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    finalized_at=ts,
                )
                await self._clear_event_meta(eid)
                return True

            # Case B: Missing sections still within grace retries — check BEFORE setting
            # finalized_at even when recipients is temporarily empty (e.g. home-mode teams
            # or MVP haven't populated yet on HLTV right after the Grand Final)!
            if missing and retry_count < max_retries:
                first_ended = state_row.get("first_ended_at") or ts
                new_retry = retry_count + 1
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    first_ended_at=float(first_ended),
                    retry_count=new_retry,
                    next_check_at=ts + grace_sec,
                )
                logger.info(
                    "[cs2.finale] 赛事 %s 已结束但暂缺 %s，进入第 %d/%d 次宽限等待 (%d 分钟后重抓)",
                    ev_name or eid,
                    missing,
                    new_retry,
                    max_retries,
                    int(grace_sec // 60),
                )
                return True

            # Case C: Grace retries exhausted (or nothing missing) and still no recipients.
            if not recipients or not unpushed:
                if not stage_recap_ok:
                    await self.storage.catalog.update_finale_state(
                        eid,
                        slug=slug,
                        name=ev_name,
                        end_unix=eff_end_unix,
                        next_check_at=ts + 10.0 * 60.0,
                    )
                    return False
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    finalized_at=ts,
                )
                await self._clear_event_meta(eid)
                return True

            # Case D: Render PNG FIRST (payload-first outbox), then commit atomically.
            mvp_bytes, tote_avatars = await self._download_finale_assets(parsed, ev_url)
            when = f"{_now_text(ts)} 北京时间"
            try:
                png = await render_event_finale_card(
                    self.renderer,
                    parsed,
                    when,
                    mvp_avatar_bytes=mvp_bytes,
                    tote_avatars=tote_avatars,
                    logo_resolver=self.storage.cache.logo_data_uri,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("[cs2.finale] 收官卡渲染失败 %s: %s", ev_name or eid, exc)
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    next_check_at=ts + 10.0 * 60.0,
                )
                return False
            finally:
                self.storage.cache.end_render_touches()

            caption = _build_finale_caption(parsed, fallback_url=ev_url)
            unpushed = await self.storage.catalog.filter_unpushed_finale_groups(
                eid, recipients.keys()
            )
            if unpushed:
                batch_key = make_batch_key("finale", eid, "finale")
                mentions_map = {g: recipients[g] for g in unpushed if recipients.get(g)}
                deferred_until = await self._build_mute_deferrals(unpushed, ts=ts)
                await self.storage.outbox.prepare_and_commit_batch(
                    batch_key,
                    "finale",
                    png,
                    unpushed,
                    caption=caption,
                    entity_id=eid,
                    sub_key="finale",
                    mentions=mentions_map,
                    deferred_until=deferred_until,
                    defer_reason=_MUTE_DEFER_REASON,
                    allow_add_targets=True,
                )
                await self.storage.catalog.record_event_finale_pushed(eid, unpushed)
                logger.info(
                    "[cs2.finale] 收官卡已进入投递队列: %s -> 群 %s%s",
                    ev_name or eid,
                    sorted(unpushed),
                    f" (降级缺失: {missing})" if missing else "",
                )

            # NEVER set finalized_at if the Stage 3 / combined Swiss recap failed on this poll!
            if not stage_recap_ok:
                await self.storage.catalog.update_finale_state(
                    eid,
                    slug=slug,
                    name=ev_name,
                    end_unix=eff_end_unix,
                    next_check_at=ts + 10.0 * 60.0,
                )
                logger.warning(
                    "[cs2.finale] 赛事 %s 收官卡已入队，但赛段晋级表渲染失败，保留观测等待重试",
                    ev_name or eid,
                )
                return False

            await self.storage.catalog.update_finale_state(
                eid,
                slug=slug,
                name=ev_name,
                end_unix=eff_end_unix,
                finalized_at=ts,
            )
            await self._clear_event_meta(eid)
            return True
        finally:
            self._inflight.discard(eid)

    async def check_due_events(self, *, now: float | None = None) -> bool:
        """Process at most 1 due watched event per call to protect live polling budgets."""
        if not (self.cfg.cs2_event_finale_enabled or self.cfg.cs2_major_stage_recap_enabled):
            return False
        ts = time.time() if now is None else float(now)
        due = await self.storage.catalog.list_due_finale_events(now=ts, limit=5)
        excl = set(self.cfg.cs2_force_exclude_events)
        for row in due:
            eid = str(row.get("event_id") or "").strip()
            if not eid or eid in self._inflight:
                continue
            if eid in excl:
                await self.storage.catalog.update_finale_state(eid, finalized_at=ts)
                await self._clear_event_meta(eid)
                continue
            await self.process_event_finale(eid, row=row, now=ts)
            return True
        return False


__all__ = [
    "MAX_WATCH_AGE_SECONDS",
    "POST_END_EXPIRY_SECONDS",
    "FinaleService",
]
