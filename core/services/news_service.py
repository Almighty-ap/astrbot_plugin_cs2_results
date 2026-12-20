"""v2.0 HLTV RSS NewsService: polling, translation, entity mentions, caching, and outbox push.

Key v2.0 fixes:
- Serializes ``check_once()`` behind an ``asyncio.Lock`` so background ``poll_loop()``
  and manual ``/cs2 资讯检查`` never run overlapping RSS fetches or LLM translations.
- Strictly validates RSS XML via ``core.parsers.rss.parse_rss()`` BEFORE persisting to
  ``storage.catalog.news_set_http_cache(...)`` (preventing Cloudflare/HTML cache poisoning).
- Wraps every LLM translation call in ``asyncio.wait_for(..., timeout=30.0)`` with
  input descriptions truncated to ``<= 1200`` chars and clean fallback to English.
- Fixes ``_resolve_provider_id`` / ``select_chat_provider_id`` to call ``provider.meta()``
  when callable in BOTH ``list`` and ``dict`` provider collections, never selecting
  embedding / TTS / STT / rerank models.
- Normalizes all ``datetime`` values defensively to UTC-aware objects so ``latest_item()``
  and sorting never crash with ``TypeError`` on naive vs aware datetimes.
- Fixes backlog flood control:
  - Measures age against ``now`` (UTC), NOT ``latest_pub``, and applies even when
    ``len(candidates) == 1`` (preventing stale post-downtime spam).
  - When a burst exceeds ``cs2_news_max_push_per_poll``, marks ONLY the actually enqueued
    and expired items as seen — keeping fresh overflow queued for the next poll.
- Respects group quiet-hours mute via ``storage.subs.group_mute_end_ts(gid, now_ts=...)``
  when enqueuing news, deferring ``next_retry_at`` until mute ends.
- Caches the latest rendered news entry ``(guid, TranslatedNews, png)`` so repeated
  ``/cs2 资讯`` requests do not burn duplicate LLM calls or cover-image downloads.
- Commits news batches via ``storage.outbox.prepare_and_commit_batch(kind="news", ...)``
  so rendering finishes BEFORE outbox rows exist (zero NULL-payload orphan rows).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from core.config import Config
from core.domain.errors import ParseError
from core.domain.models import CN_TZ, NewsItem, PayloadKind, TranslatedNews
from core.parsers.rss import (
    RSS_URL_DEFAULT,
    TRANSLATE_PROMPT,
    classify_news_category,
    format_news_time,
    parse_llm_translation,
    parse_rss,
)
from core.rendering.digest_cards import render_news_card
from core.rendering.engine import CardRenderer
from core.scraper.fetcher import FetcherProtocol
from core.services.entities import NewsEntityMatcher
from core.storage import StorageBundle, group_id_from_umo, make_batch_key

logger = logging.getLogger("cs2_results.services.news")

DEFAULT_LLM_TIMEOUT = 30.0
DEFAULT_MAX_DESCRIPTION_CHARS = 1200
_RENDER_CACHE_MAX_ENTRIES = 8

_EPOCH_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)
_META_ERROR = object()

_CHAT_PROVIDER_TYPES = frozenset({"chat", "chat_completion", "llm", "text_generation"})
_NON_CHAT_PROVIDER_MARKERS = (
    "embed",
    "tts",
    "text_to_speech",
    "stt",
    "speech_to_text",
    "asr",
    "rerank",
    "audio",
    "whisper",
    "moderation",
    "image_generation",
)

LlmGenerateFn = Callable[..., Awaitable[Any]]
ResolveProviderIdFn = Callable[..., Any]
GroupOriginResolver = Callable[[int], str | Awaitable[str | None] | None]


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def normalize_utc(dt: datetime | None) -> datetime | None:
    """Defensively normalize any naive or aware ``datetime`` to UTC-aware ``datetime``."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _pub_sort_key(item: NewsItem) -> datetime:
    return normalize_utc(item.pub_time) or _EPOCH_MIN_UTC


def truncate_description(text: str, *, max_chars: int = DEFAULT_MAX_DESCRIPTION_CHARS) -> str:
    """Truncate article description to ``<= max_chars`` characters before LLM prompt formatting."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "(无)"
    limit = max(1, int(max_chars))
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 3:
        return cleaned[:limit]
    cut = cleaned[: limit - 3].rstrip()
    return f"{cut}..." if cut else cleaned[:limit]


def _extract_provider_meta(provider: Any) -> Any:
    meta_attr = getattr(provider, "meta", None)
    if callable(meta_attr):
        try:
            return meta_attr()
        except Exception:  # noqa: BLE001
            return _META_ERROR
    return meta_attr


def _normalize_provider_type(raw_type: Any) -> str:
    if raw_type is None:
        return ""
    enum_val = getattr(raw_type, "value", None)
    if enum_val is not None:
        return str(enum_val).strip().lower()
    enum_name = getattr(raw_type, "name", None)
    if enum_name is not None:
        return str(enum_name).strip().lower()
    return str(raw_type).strip().lower()


def _meta_field(meta: Any, key: str) -> Any:
    if meta is None:
        return None
    if isinstance(meta, Mapping):
        return meta.get(key)
    return getattr(meta, key, None)


def _is_chat_provider(provider: Any, meta: Any, fallback_id: str = "") -> bool:
    if meta is _META_ERROR:
        return False
    raw_type = _meta_field(meta, "type")
    if raw_type is None:
        raw_type = _meta_field(meta, "provider_type")
    if raw_type is None:
        raw_type = getattr(provider, "provider_type", None) or getattr(provider, "type", None)

    norm_type = _normalize_provider_type(raw_type)
    if norm_type:
        if any(bad in norm_type for bad in _NON_CHAT_PROVIDER_MARKERS):
            return False
        if norm_type in _CHAT_PROVIDER_TYPES or "chat" in norm_type:
            return True
        return False

    # Type missing/None: reject if class name or ID indicates embedding/TTS/STT/rerank.
    hint = f"{type(provider).__name__} {fallback_id}".lower()
    if any(bad in hint for bad in _NON_CHAT_PROVIDER_MARKERS):
        return False
    return True


def select_chat_provider_id(instances: Any) -> str | None:
    """Pick the first valid chat LLM provider ID from a list/tuple/dict of providers.

    Always invokes ``provider.meta()`` when callable in BOTH ``list`` and ``dict``
    collections, ensuring embedding, TTS, STT, and rerank providers are never selected.
    """
    if callable(instances):
        try:
            instances = instances()
        except Exception:  # noqa: BLE001
            return None

    if isinstance(instances, (list, tuple)):
        for provider in instances:
            meta = _extract_provider_meta(provider)
            if meta is _META_ERROR:
                continue
            raw_id = _meta_field(meta, "id") or getattr(provider, "id", None)
            pid = str(raw_id or "").strip()
            if not pid:
                continue
            if _is_chat_provider(provider, meta, fallback_id=pid):
                return pid
        return None

    if isinstance(instances, Mapping):
        for raw_pid, provider in instances.items():
            meta = _extract_provider_meta(provider)
            if meta is _META_ERROR:
                continue
            pid = str(raw_pid or "").strip() or str(_meta_field(meta, "id") or "").strip()
            if not pid:
                continue
            if _is_chat_provider(provider, meta, fallback_id=pid):
                return pid
        return None

    return None


def _llm_fn_mode(
    fn: Callable[..., Any],
) -> Literal["prompt_only", "kw_chat_provider", "positional_pair"]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return "positional_pair"
    params = list(sig.parameters.values())
    has_var_pos = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    pos_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    kw_only_names = {p.name for p in params if p.kind is inspect.Parameter.KEYWORD_ONLY}
    if not has_var_pos and len(pos_params) == 0 and {"chat_provider_id", "prompt"} <= kw_only_names:
        return "kw_chat_provider"
    if not has_var_pos and not has_var_kw and len(pos_params) == 1 and not kw_only_names:
        return "prompt_only"
    return "positional_pair"


def _resolver_takes_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            if param.default is inspect.Parameter.empty:
                return True
    return False


class NewsService:
    """Async HLTV RSS news polling, translation, rendering, and outbox enqueue service."""

    def __init__(
        self,
        cfg: Config,
        storage: StorageBundle,
        fetcher: FetcherProtocol,
        renderer: CardRenderer,
        llm_generate_fn: LlmGenerateFn | None = None,
        resolve_provider_id_fn: ResolveProviderIdFn | None = None,
        resolve_group_origin: GroupOriginResolver | None = None,
        *,
        llm_timeout: float = DEFAULT_LLM_TIMEOUT,
        max_description_chars: int = DEFAULT_MAX_DESCRIPTION_CHARS,
        provider_instances_fn: Callable[[], Any] | None = None,
    ) -> None:
        self._cfg = cfg
        self._storage = storage
        self._fetcher = fetcher
        self._renderer = renderer
        self._llm_generate_fn = llm_generate_fn
        self._resolve_provider_id_fn = resolve_provider_id_fn
        self._resolve_group_origin = resolve_group_origin
        self._provider_instances_fn = provider_instances_fn
        self._llm_timeout = max(0.1, float(llm_timeout))
        self._max_description_chars = max(1, int(max_description_chars))

        self._check_lock = asyncio.Lock()
        self._render_cache_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        # Cached latest rendered article: (guid, TranslatedNews, png_bytes), plus small LRU
        # so burst overflow polls do not evict the newest article cached for /cs2 资讯.
        self._latest_cache: tuple[str, TranslatedNews, bytes] | None = None
        self._render_cache: OrderedDict[str, tuple[TranslatedNews, bytes]] = OrderedDict()

    @property
    def latest_cache(self) -> tuple[str, TranslatedNews, bytes] | None:
        """Read-only view of the cached ``(guid, TranslatedNews, png)`` entry."""
        return self._latest_cache

    def clear_cache(self) -> None:
        """Clear the in-memory latest news translation/render cache."""
        self._latest_cache = None
        self._render_cache.clear()

    def stop(self) -> None:
        """Request ``poll_loop()`` to exit cleanly."""
        self._stop_event.set()

    # ———————————————————— Polling Loop ————————————————————

    async def _sleep_interruptible(
        self,
        seconds: float,
        stop_event: asyncio.Event | None,
    ) -> None:
        if seconds <= 0:
            return
        if self._stop_event.is_set() or (stop_event is not None and stop_event.is_set()):
            return
        waiters: list[asyncio.Task[Any]] = [asyncio.create_task(self._stop_event.wait())]
        if stop_event is not None:
            waiters.append(asyncio.create_task(stop_event.wait()))
        try:
            _done, pending = await asyncio.wait(
                waiters,
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for task in waiters:
                task.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            raise

    async def poll_loop(
        self,
        *,
        initial_delay: float = 10.0,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Periodically poll HLTV RSS and enqueue new cards into the unified outbox."""
        self._stop_event.clear()
        await self._sleep_interruptible(max(0.0, float(initial_delay)), stop_event)
        while not self._stop_event.is_set() and (
            stop_event is None or not stop_event.is_set()
        ):
            if self._cfg.cs2_news_enabled:
                try:
                    await self.check_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.exception("[cs2.news] 轮询失败: %s", exc)
            await self._sleep_interruptible(
                float(self._cfg.cs2_news_poll_interval) * 60.0,
                stop_event,
            )

    # ———————————————————— RSS Fetching (Validated Before Caching) ————————————————————

    async def fetch_items(self) -> list[NewsItem]:
        """Fetch HLTV RSS with conditional headers, validating XML before writing cache."""
        rss_url = (self._cfg.cs2_news_rss_url or RSS_URL_DEFAULT).strip() or RSS_URL_DEFAULT
        cached = await self._storage.catalog.news_http_cache()
        cached_xml = str(cached.get("xml") or "")
        cached_items: list[NewsItem] = []
        has_valid_cached = False
        if cached_xml:
            try:
                cached_items = parse_rss(cached_xml)
                has_valid_cached = True
            except ParseError as exc:
                logger.warning("[cs2.news] 本地 RSS HTTP 缓存损坏，忽略旧 ETag 重拉: %s", exc)

        result = await self._fetcher.fetch_conditional_text(
            rss_url,
            accept="application/rss+xml, application/xml;q=0.9, */*;q=0.8",
            etag=str(cached.get("etag") or "") if has_valid_cached else "",
            last_modified=str(cached.get("last_modified") or "") if has_valid_cached else "",
            priority="scan",
        )
        if result.not_modified:
            return cached_items
        if not result.text:
            return []

        # CRITICAL FIX: Validate XML strictly BEFORE caching to prevent CF/HTML poisoning.
        try:
            items = parse_rss(result.text)
        except ParseError as exc:
            logger.warning("[cs2.news] RSS 响应不是合法 XML，拒绝写入缓存: %s", exc)
            return []

        await self._storage.catalog.news_set_http_cache(
            etag=result.etag,
            last_modified=result.last_modified,
            xml=result.text,
        )
        return items

    async def latest_item(self) -> NewsItem | None:
        """Return the newest ``NewsItem`` safely across naive and aware datetimes."""
        items = await self.fetch_items()
        if not items:
            return None
        return max(items, key=_pub_sort_key)

    # ———————————————————— Backlog Flood Control ————————————————————

    def _partition_backlog_items(
        self,
        new_items: Sequence[NewsItem],
        *,
        now: datetime | None = None,
    ) -> tuple[list[NewsItem], list[NewsItem], list[NewsItem]]:
        """Split unseen items (oldest -> newest) into ``(to_push, expired, overflow)``.

        - Measures article age relative to ``now`` (UTC), NOT ``latest_pub``.
        - Applies max-age expiration even when ``len(new_items) == 1`` (preventing stale
          articles after downtime from being pushed).
        - Keeps fresh overflow items beyond ``cs2_news_max_push_per_poll`` UNMARKED so
          the next poll delivers breaking news bursts without permanent drops.
        """
        if not new_items:
            return [], [], []

        now_utc = normalize_utc(now) if now is not None else datetime.now(timezone.utc)
        assert now_utc is not None

        ordered = sorted(new_items, key=_pub_sort_key)
        max_age_hours = float(self._cfg.cs2_news_max_age_hours or 0.0)

        fresh: list[NewsItem] = []
        expired: list[NewsItem] = []
        if max_age_hours > 0:
            cutoff = now_utc - timedelta(hours=max_age_hours)
            for item in ordered:
                pub_utc = normalize_utc(item.pub_time)
                if pub_utc is not None and pub_utc < cutoff:
                    expired.append(item)
                else:
                    fresh.append(item)
        else:
            fresh = ordered

        max_push = max(1, int(self._cfg.cs2_news_max_push_per_poll or 2))
        if len(fresh) > max_push:
            to_push = fresh[-max_push:]
            overflow = fresh[:-max_push]
        else:
            to_push = fresh
            overflow = []

        if expired or overflow:
            logger.info(
                "[cs2.news] 发现 %d 条未读资讯：本轮推送 %d 条，过时跳过 %d 条，留待下轮 %d 条",
                len(ordered),
                len(to_push),
                len(expired),
                len(overflow),
            )
        return to_push, expired, overflow

    # ———————————————————— Poll Check & Outbox Enqueue ————————————————————

    async def check_once(self, *, now: datetime | None = None) -> list[NewsItem]:
        """Serialized single RSS poll: fetch, filter backlog, render & enqueue, mark seen."""
        async with self._check_lock:
            return await self._check_once_locked(now=now)

    async def _check_once_locked(self, *, now: datetime | None = None) -> list[NewsItem]:
        items = await self.fetch_items()
        if not items:
            return []

        initialized = await self._storage.catalog.news_initialized()
        if not initialized:
            await self._storage.catalog.news_mark_seen(
                [item.guid for item in items],
                keep=self._cfg.cs2_news_max_seen,
                initialized=True,
            )
            logger.info("[cs2.news] 首次运行，记录 %d 条历史资讯但不推送", len(items))
            return []

        seen = set(await self._storage.catalog.news_seen_guids())
        new_items = [item for item in items if item.guid not in seen]
        if not new_items:
            return []

        new_items.sort(key=_pub_sort_key)

        # Promote any config-synced groups whose UMO recently became known.
        resolve_pending = getattr(self._storage.subs, "resolve_pending_news_groups", None)
        if callable(resolve_pending):
            try:
                sync_resolver = (
                    self._resolve_group_origin
                    if (
                        self._resolve_group_origin is not None
                        and not inspect.iscoroutinefunction(self._resolve_group_origin)
                    )
                    else None
                )
                await resolve_pending(origin_resolver=sync_resolver)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2.news] 解析待定资讯订阅群失败: %s", exc)

        subscribers = await self._storage.catalog.news_subscribers()
        if not subscribers:
            await self._storage.catalog.news_mark_seen(
                [item.guid for item in new_items],
                keep=self._cfg.cs2_news_max_seen,
                initialized=True,
            )
            logger.info("[cs2.news] 发现 %d 条新资讯，但没有订阅会话", len(new_items))
            return new_items

        now_utc = normalize_utc(now) if now is not None else datetime.now(timezone.utc)
        assert now_utc is not None
        now_ts = now_utc.timestamp()

        to_push, expired_items, _overflow = self._partition_backlog_items(
            new_items,
            now=now_utc,
        )
        matcher = (
            await self._build_matcher() if (to_push and self._mention_enabled()) else None
        )

        pushed: list[NewsItem] = []
        try:
            for item in to_push:
                try:
                    await self.enqueue_item(
                        item,
                        subscribers,
                        matcher=matcher,
                        now=now_ts,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.exception("[cs2.news] 资讯入队失败 (%s): %s", item.guid, exc)
                    continue
                pushed.append(item)
        finally:
            # Mark ONLY expired items + successfully enqueued items as seen;
            # keep fresh overflow items unseen so the next poll delivers them.
            seen_guids = [item.guid for item in expired_items] + [item.guid for item in pushed]
            if seen_guids:
                await self._storage.catalog.news_mark_seen(
                    seen_guids,
                    keep=self._cfg.cs2_news_max_seen,
                    initialized=True,
                )

        return pushed

    async def enqueue_item(
        self,
        item: NewsItem,
        subscribers: Sequence[str],
        *,
        matcher: NewsEntityMatcher | None = None,
        now: float | None = None,
    ) -> bool:
        """Render an article FIRST and atomically commit its unified outbox batch.

        Respects per-group quiet-hours mute via ``storage.subs.group_mute_end_ts`` and
        uses ``storage.outbox.prepare_and_commit_batch(kind="news", ...)`` so zero
        NULL-payload orphan rows can ever be created.
        """
        sub_list = list(dict.fromkeys(str(u).strip() for u in subscribers if str(u or "").strip()))
        if not sub_list:
            return False

        ts = time.time() if now is None else float(now)
        batch_key = make_batch_key("news", item.guid)

        mention_map = await self._compute_mentions_for_subscribers(
            item,
            sub_list,
            matcher=matcher,
        )
        deferred_until: dict[str, float] = {}
        for umo in sub_list:
            gid = group_id_from_umo(umo)
            if gid <= 0:
                continue
            mute_end = await self._storage.subs.group_mute_end_ts(gid, now_ts=ts)
            if mute_end is not None:
                deferred_until[umo] = mute_end

        existing_batch = await self._storage.outbox.get_batch(batch_key)
        if existing_batch is not None and existing_batch.payload_path:
            await self._storage.outbox.prepare_batch(
                batch_key,
                "news",
                sub_list,
                payload_kind=existing_batch.payload_kind,
                entity_id=item.guid,
                mentions=mention_map or None,
                deferred_until=deferred_until or None,
                defer_reason="muted: 群处于免打扰时段，结束后投递",
            )
            return True

        payload_kind: PayloadKind = "image"
        try:
            _, png = await self.render_item_with_meta(item)
            payload_bytes = png
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.news] 资讯卡片渲染失败，退化为纯文本入队: %s", exc)
            payload_bytes = self._fallback_text(item).encode("utf-8")
            payload_kind = "text"

        await self._storage.outbox.prepare_and_commit_batch(
            batch_key,
            "news",
            payload_bytes,
            sub_list,
            payload_kind=payload_kind,
            caption=None,
            entity_id=item.guid,
            sub_key="",
            mentions=mention_map or None,
            deferred_until=deferred_until or None,
            defer_reason="muted: 群处于免打扰时段，结束后投递",
        )
        logger.info("[cs2.news] 资讯已原子提交至 outbox: %s (%s)", batch_key, payload_kind)
        return True

    # ———————————————————— Entity Mentions ————————————————————

    def _mention_enabled(self) -> bool:
        return bool(
            self._cfg.cs2_news_mention_subscriptions
            and self._cfg.cs2_news_mention_max_per_group > 0
        )

    async def _build_matcher(self) -> NewsEntityMatcher:
        targets = await self._storage.subs.all_targets()
        return NewsEntityMatcher.from_targets(targets)

    def _match_entities(
        self,
        item: NewsItem,
        matcher: NewsEntityMatcher,
    ) -> tuple[set[str], set[str]]:
        teams, players = matcher.match(f"{item.title} {item.description}")
        if not self._cfg.cs2_news_mention_teams:
            teams = set()
        if not self._cfg.cs2_news_mention_players:
            players = set()
        return teams, players

    async def _compute_mentions_for_subscribers(
        self,
        item: NewsItem,
        subscribers: Sequence[str],
        *,
        matcher: NewsEntityMatcher | None = None,
    ) -> dict[str, list[int]]:
        if not self._mention_enabled():
            return {}
        group_umos: list[tuple[str, int]] = []
        for umo in subscribers:
            gid = group_id_from_umo(umo)
            if gid > 0:
                group_umos.append((umo, gid))
        if not group_umos:
            return {}

        active_matcher = matcher or await self._build_matcher()
        teams, players = self._match_entities(item, active_matcher)
        if not teams and not players:
            return {}

        unique_gids = sorted({gid for _, gid in group_umos})
        recipients_by_group = await self._storage.subs.recipients_for(
            unique_gids,
            teams,
            players,
        )
        max_mentions = self._cfg.cs2_news_mention_max_per_group
        out: dict[str, list[int]] = {}
        for umo, gid in group_umos:
            qq_set = recipients_by_group.get(gid)
            if qq_set:
                out[umo] = sorted(qq_set)[:max_mentions]
        return out

    async def mentions_for_item(
        self,
        item: NewsItem,
        group_id: int,
        *,
        matcher: NewsEntityMatcher | None = None,
    ) -> list[int]:
        """Return sorted QQ user IDs to ``@``-mention in ``group_id`` for ``item``."""
        if not self._mention_enabled() or int(group_id) <= 0:
            return []
        active_matcher = matcher or await self._build_matcher()
        teams, players = self._match_entities(item, active_matcher)
        if not teams and not players:
            return []
        recipients = (
            await self._storage.subs.recipients_for([int(group_id)], teams, players)
        ).get(int(group_id), set())
        return sorted(recipients)[: self._cfg.cs2_news_mention_max_per_group]

    # ———————————————————— Translation & Rendering (With Latest Cache) ————————————————————

    async def _resolve_provider_id(
        self,
        *,
        provider_instances: Any = None,
        subscribers: Sequence[str] | None = None,
    ) -> str | None:
        """Resolve an LLM chat provider ID, filtering out embedding/TTS/STT/rerank models."""
        configured = (self._cfg.cs2_news_provider_id or "").strip()
        if configured:
            return configured

        if provider_instances is not None:
            return select_chat_provider_id(provider_instances)

        if self._resolve_provider_id_fn is not None:
            try:
                if _resolver_takes_arg(self._resolve_provider_id_fn):
                    subs = (
                        list(subscribers)
                        if subscribers is not None
                        else await self._storage.catalog.news_subscribers()
                    )
                    for umo in subs:
                        try:
                            res = await _maybe_await(self._resolve_provider_id_fn(umo))
                        except Exception:  # noqa: BLE001
                            continue
                        picked = self._extract_resolved_provider_id(res)
                        if picked:
                            return picked
                    if not subs:
                        try:
                            res = await _maybe_await(self._resolve_provider_id_fn(""))
                            picked = self._extract_resolved_provider_id(res)
                            if picked:
                                return picked
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    res = await _maybe_await(self._resolve_provider_id_fn())
                    picked = self._extract_resolved_provider_id(res)
                    if picked:
                        return picked
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2.news] 解析 LLM 提供商失败: %s", exc)

        if self._provider_instances_fn is not None:
            try:
                instances = await _maybe_await(self._provider_instances_fn())
                return select_chat_provider_id(instances)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2.news] 枚举 LLM 提供商失败: %s", exc)

        return None

    @staticmethod
    def _extract_resolved_provider_id(result: Any) -> str | None:
        if result is None:
            return None
        if isinstance(result, str):
            cleaned = result.strip()
            return cleaned or None
        if isinstance(result, (list, tuple, Mapping)) or callable(result):
            return select_chat_provider_id(result)
        return None

    async def _translate(self, item: NewsItem) -> tuple[str, str, bool]:
        """Translate title & truncated description via LLM with hard 30s timeout and fallback."""
        if not self._cfg.cs2_news_translate or self._llm_generate_fn is None:
            return "", "", False

        call_mode = _llm_fn_mode(self._llm_generate_fn)
        provider_id: str | None = None
        if call_mode != "prompt_only":
            provider_id = await self._resolve_provider_id()
            if not provider_id:
                logger.warning("[cs2.news] 未找到可用 chat LLM 提供商，回退英文原文")
                return "", "", False

        prompt = TRANSLATE_PROMPT.format(
            title=item.title,
            description=truncate_description(
                item.description,
                max_chars=self._max_description_chars,
            ),
        )

        if call_mode == "prompt_only":
            coro = self._llm_generate_fn(prompt)
        elif call_mode == "kw_chat_provider":
            coro = self._llm_generate_fn(chat_provider_id=provider_id, prompt=prompt)
        else:
            coro = self._llm_generate_fn(provider_id, prompt)

        try:
            response = await asyncio.wait_for(coro, timeout=self._llm_timeout)
        except TimeoutError:
            logger.warning(
                "[cs2.news] LLM 翻译超时 (%.1fs)，回退英文原文: %s",
                self._llm_timeout,
                item.title,
            )
            return "", "", False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.news] LLM 翻译失败 (%s)，回退英文原文: %s", item.title, exc)
            return "", "", False

        if isinstance(response, str):
            raw_text = response
        else:
            raw_text = str(
                getattr(response, "completion_text", None)
                or getattr(response, "text", None)
                or ""
            )

        title_zh, summary_zh = parse_llm_translation(raw_text, "", "")
        translated = bool(title_zh or summary_zh)
        return title_zh, summary_zh, translated

    async def translate_item(self, item: NewsItem) -> TranslatedNews:
        """Build a :class:`TranslatedNews` model with category, timestamp, and optional LLM text."""
        title_zh, summary_zh, translated = await self._translate(item)
        return TranslatedNews(
            item=item,
            category=classify_news_category(item),
            title_zh=title_zh,
            summary_zh=summary_zh,
            pub_time_text=format_news_time(normalize_utc(item.pub_time)),
            translated=translated,
        )

    async def _fetch_cover_image(self, image_url: str) -> bytes | None:
        if not self._cfg.cs2_news_include_image or not image_url:
            return None
        try:
            return await self._fetcher.fetch_bytes(image_url, priority="warm")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.news] 资讯配图下载跳过 (%s): %s", image_url, exc)
            return None

    async def render_item_with_meta(
        self,
        item: NewsItem,
        *,
        use_cache: bool = True,
    ) -> tuple[TranslatedNews, bytes]:
        """Translate and render a news card PNG, reusing the latest-item cache on same GUID."""
        if use_cache:
            cached = self._render_cache.get(item.guid)
            if cached is not None:
                self._render_cache.move_to_end(item.guid)
                return cached

        async with self._render_cache_lock:
            if use_cache:
                cached = self._render_cache.get(item.guid)
                if cached is not None:
                    self._render_cache.move_to_end(item.guid)
                    return cached

            translated = await self.translate_item(item)
            image_bytes = await self._fetch_cover_image(item.image_url)
            when_text = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M")

            png = await render_news_card(
                self._renderer,
                translated,
                summary=translated.display_summary or "(无摘要)",
                image=image_bytes if image_bytes is not None else "",
                link=item.link if self._cfg.cs2_news_include_link else "",
                when_text=when_text,
            )
            self._render_cache[item.guid] = (translated, png)
            self._render_cache.move_to_end(item.guid)
            while len(self._render_cache) > _RENDER_CACHE_MAX_ENTRIES:
                self._render_cache.popitem(last=False)
            if (
                self._latest_cache is None
                or self._latest_cache[0] == item.guid
                or _pub_sort_key(item) >= _pub_sort_key(self._latest_cache[1].item)
            ):
                self._latest_cache = (item.guid, translated, png)
            return translated, png

    async def render_item(self, item: NewsItem, *, use_cache: bool = True) -> bytes:
        """Render a news item card into PNG bytes (cached per latest GUID)."""
        _, png = await self.render_item_with_meta(item, use_cache=use_cache)
        return png

    async def latest_news_card(self) -> tuple[TranslatedNews, bytes] | None:
        """Fetch and render the latest HLTV news card (cache-backed for ``/cs2 资讯``)."""
        item = await self.latest_item()
        if item is None:
            return None
        return await self.render_item_with_meta(item)

    @staticmethod
    def _fallback_text(item: NewsItem) -> str:
        lines = [
            f"HLTV 资讯 · {classify_news_category(item)}",
            "",
            item.title,
        ]
        if item.description:
            lines += ["", item.description]
        if item.link:
            lines += ["", item.link]
        lines += ["", format_news_time(normalize_utc(item.pub_time))]
        return "\n".join(lines)


__all__ = [
    "DEFAULT_LLM_TIMEOUT",
    "DEFAULT_MAX_DESCRIPTION_CHARS",
    "GroupOriginResolver",
    "LlmGenerateFn",
    "NewsService",
    "ResolveProviderIdFn",
    "normalize_utc",
    "select_chat_provider_id",
    "truncate_description",
]
