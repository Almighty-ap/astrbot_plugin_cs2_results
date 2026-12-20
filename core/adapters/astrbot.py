"""Native AstrBot Star adapter for ``cs2_results`` v2.0.

Architecture:
- ZERO ``_LegacyEvent``, ZERO ``_LegacyCommand``, ZERO ``ContextVar`` hacks.
- Owns a single explicit :class:`PluginRuntime` instance created in ``initialize()``
  and cleanly torn down in ``terminate()``.
- Explicitly renders ``CommandResult.messages`` via ``Comp.Plain`` and
  ``CommandResult.images`` via ``Comp.Image.fromBytes`` (zero ``.png`` text-path hijack).
- Resolves QQ group owner/admin roles for ALL 5 group-admin command families
  (case-insensitive).
- Enforces shared cooldowns, 60s outer timeout, truthful summaries, and accurate
  per-event actual-image-send counting across all 10 ``@filter.llm_tool`` methods.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from core.config import Config
from core.domain.errors import CommandResult
from core.runtime import PluginRuntime
from core.services.delivery import drop_unreachable_subscription
from core.services.news_service import select_chat_provider_id
from core.services.queries import CommandContext

logger = logging.getLogger("cs2_results.adapters.astrbot")

_LLM_TOOL_TIMEOUT_SECONDS = 60.0
_FALLBACK_EVENT_COUNT_CAP = 256

# ── Narrow CS2/HLTV LLM intent detector ──────────────────────────────────────
# Tier 1: Unambiguous CS2/HLTV standalone signals (strict ASCII word boundaries).
_INTENT_STRONG_ASCII_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"cs2|csgo|cs:go|counter-?strike|hltv|vrs|h2h|kast|"
    r"rating\s*[23]\.[01]|hltv\s+rating|"
    r"(?:cs2|valve|pgl|blast\.?tv|esl)\s+major|"
    r"iem\s+[a-z0-9]+|esl\s+pro\s+league|"
    r"blast\s+(?:premier|bounty|open|rivals|world\s+final|spring|fall)"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

_INTENT_STRONG_CN_RE = re.compile(
    r"战报|晨报|历史交手|交手历史|交手战绩|交手记录|交手|"
    r"六维雷达|六维能力|六维图|战队排名|世界排名|战队阵容|"
    r"选手对比|选手数据|赛程表|对阵图|瑞士轮|淘汰赛对阵|顶级赛事"
)

# Tier 2A: Esports / query context (strict ASCII word boundaries so "address" != "adr",
# "operating" != "rating", "frank" != "rank", "majority" != "major").
_INTENT_CONTEXT_RE = re.compile(
    r"(?:赛事|比赛|赛程|战况|赛况|比分|赛果|战队|选手|阵容|教练|荣誉|战绩|"
    r"排名|排行|榜单|数据|资讯|对比|比较|谁更强|谁强|谁厉害|哪个更强|哪个强|近期|最近)|"
    r"(?<![a-z0-9])(?:major|rating|adr|rank|ranking|mvp|kd|k/d|pk|vs|roster|lineup|bracket)(?![a-z0-9])",
    re.IGNORECASE,
)

# Tier 2B: Unambiguous CS2 team & player identifiers (strictly excluding everyday words
# like "处理", "pdf", "major", "rain", "simple", "spirit", "liquid", "big", "og", etc.).
_UNAMBIGUOUS_ASCII_ENTITIES: tuple[str, ...] = (
    # Teams
    "vitality",
    "team vitality",
    "faze",
    "faze clan",
    "navi",
    "na'vi",
    "natus vincere",
    "mouz",
    "mousesports",
    "g2",
    "g2 esports",
    "virtus.pro",
    "virtus pro",
    "astralis",
    "ninjas in pyjamas",
    "nip",
    "furia",
    "mongolz",
    "the mongolz",
    "tyloo",
    "lynn vision",
    "lvg",
    "falcons",
    "team falcons",
    "3dmax",
    "rare atom",
    "fnatic",
    "ence",
    "gamerlegion",
    "flyquest",
    "parivision",
    "betboom",
    "amkal",
    "sashi",
    "m80",
    "b8",
    "mibr",
    "passion ua",
    "nemiga",
    "ecstatic",
    "metizport",
    "9ine",
    "sangal",
    "fluxo",
    "red canids",
    "100 thieves",
    "bc.game",
    "cloud9",
    "c9",
    "eternal fire",
    "steel helmet",
    "team spirit",
    "team liquid",
    "pain gaming",
    "nrg esports",
    "aurora gaming",
    # Players
    "zywoo",
    "s1mple",
    "m0nesy",
    "monesy",
    "karrigan",
    "twistzz",
    "donk",
    "sh1ro",
    "shiro",
    "cadian",
    "broky",
    "ropz",
    "b1t",
    "aleksib",
    "zweih",
    "w0nderful",
    "chopper",
    "zont1x",
    "zontix",
    "dev1ce",
    "niko",
    "hunter-",
    "snax",
    "malbsmd",
    "heavygod",
    "torzsi",
    "xertion",
    "jimpphat",
    "siuhy",
    "brollan",
    "fl1t",
    "n0rb3r7",
    "tabsen",
    "danking",
    "captainmo",
    "jamyoung",
    "westmelon",
    "moseyuh",
    "emiliaqaq",
    "z4kr",
    "c4llm3su3",
    "xantares",
    "woxic",
    "maj3r",
    "wicadia",
    "jottaaa",
    "kyousuke",
    "kyosuke",
    "kscerato",
    "yuurih",
    "molodoy",
    "yekindar",
    "senzu",
    "techno4k",
    "mzinho",
    "tn1r",
    "stavn",
    "jabbi",
    "staehr",
    "blamef",
    "k0nfig",
    "sunpayus",
    "sjuush",
    "degster",
    "kyxsan",
    "nertz",
    "hallzerk",
    "hooxi",
    "fl4mus",
    "makazze",
    "jcobbb",
    "biguzera",
    "insani",
    "nqz",
    "coldzera",
    "dupreeh",
    "gla1ve",
    "xyp9x",
    "kennys",
    "f0rest",
    "get_right",
    "getright",
    "olofmeister",
    "stewie2k",
    "elige",
    "spinx",
    "flamez",
    "mezii",
    "magixx",
    "boombl4",
    "perfecto",
    "teses",
)

_UNAMBIGUOUS_CN_ENTITIES: tuple[str, ...] = (
    # Teams
    "小蜜蜂",
    "绿龙",
    "天禄",
    "天禄队",
    "银河战舰",
    "黄黑军团",
    "橙黑军团",
    "睡衣忍者",
    "巴西黑豹",
    "蒙古队",
    "稀有原子",
    "老鼠队",
    # Players
    "载物",
    "贼物",
    "大裂谷",
    "森破",
    "简单男孩",
    "孩贼王",
    "孩神",
    "卡利甘",
    "千早爱烟",
    "凯圣帝君",
    "发型总监",
    "洞克",
    "东克",
    "绿龙大爹",
    "洞可",
    "息肉",
    "布罗基",
    "肉铺子",
    "阿努比斯跑打",
    "玩的福",
    "王德发",
    "尼公子",
    "尼古拉科维奇",
    "小科维奇",
    "马尔布斯",
    "危地马拉战神",
    "大天使长",
    "诺伯特",
    "孙宝迪",
    "果酱年轻",
    "莫西雨",
    "土耳其雨姐",
    "维卡迪亚",
    "卡塞拉托",
    "巴西教父",
    "莫洛多伊",
    "九幺零",
    "蒙古狙",
    "蒙古小孩",
    "电子哥",
    "豆战胜佛",
    "斯宾克斯",
    "马西西",
    "丹麦呼吸",
    "诸葛雷夫",
)

_INTENT_ASCII_ENTITY_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(re.escape(tok) for tok in sorted(_UNAMBIGUOUS_ASCII_ENTITIES, key=len, reverse=True))
    + r")(?![a-z0-9])",
    re.IGNORECASE,
)

_INTENT_CN_ENTITY_RE = re.compile(
    "|".join(re.escape(tok) for tok in sorted(_UNAMBIGUOUS_CN_ENTITIES, key=len, reverse=True))
)

# Group admin subcommand families (first token, lowercased)
_GROUP_ADMIN_FIRST_TOKENS: frozenset[str] = frozenset(
    {
        # 1. Group subscribe / unsubscribe
        "订阅",
        "sub",
        "subscribe",
        "退订",
        "unsub",
        "unsubscribe",
        "取消",
        "取消订阅",
        # 2. Group mode
        "模式",
        "mode",
        "推送模式",
        # 3. Group quiet-hours mute
        "静音",
        "mute",
        "免打扰",
        # 4. Group morning report
        "晨报",
        "morning",
        "早报",
        # 5. Group news subscribe / unsubscribe (compact form)
        "资讯订阅",
        "资讯退订",
        "资讯取消",
        "资讯取消订阅",
    }
)
_NEWS_ADMIN_ACTIONS: frozenset[str] = frozenset(
    {"订阅", "sub", "subscribe", "退订", "unsub", "unsubscribe", "取消", "取消订阅"}
)


def _resolve_default_data_dir() -> Path:
    """Resolve AstrBot plugin data directory (matching v1.x ``plugin_data/cs2_results``)."""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path()) / "plugin_data" / "cs2_results"
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parents[2] / "data"


def _safe_pos_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return -1
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return -1
    return parsed if parsed >= 0 else -1


class Cs2ResultsPlugin(Star):
    """Native AstrBot Star plugin for CS2 results, schedules, profiles, news, and LLM tools."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | dict[str, Any] | None = None,
        *,
        data_dir: Path | str | None = None,
    ) -> None:
        super().__init__(context)
        self.astrbot_config = config if config is not None else {}
        self._explicit_data_dir = Path(data_dir) if data_dir is not None else None
        self.runtime: PluginRuntime | None = None
        self._admin_ids: set[str] = set()
        self._init_error: str = ""

        # Per-event LLM actual image send counter (replaces racy event.set_extra flip-flopping).
        self._llm_img_counts_weak: WeakKeyDictionary[Any, int] = WeakKeyDictionary()
        self._llm_img_counts_fallback: OrderedDict[int, int] = OrderedDict()

    # ————————————————————————— Lifecycle —————————————————————————

    async def initialize(self) -> None:
        """Validate config, build explicit :class:`PluginRuntime`, and start background workers."""
        if self.runtime is not None and not self.runtime.closed:
            await self.terminate()

        self._init_error = ""
        try:
            cfg = Config.model_validate(dict(self.astrbot_config or {}))
        except Exception as exc:  # noqa: BLE001
            self._init_error = str(exc)
            self.runtime = None
            logger.error("[cs2] 插件配置校验失败，服务未启动: %s", exc)
            return

        self._admin_ids = self._extract_admin_ids()
        data_dir = self._explicit_data_dir or _resolve_default_data_dir()

        runtime = PluginRuntime(
            cfg,
            data_dir,
            t2i_fallback=self._remote_t2i_render,
            send_fn=self._send_outbox_message,
            resolve_group_origin=self._resolve_group_origin,
            alert_fn=self._send_admin_alert,
            llm_generate_fn=self._llm_generate,
            resolve_provider_id_fn=self._resolve_news_provider_id,
            provider_instances_fn=self._get_provider_instances,
        )
        try:
            await runtime.start()
        except Exception as exc:  # noqa: BLE001
            self._init_error = str(exc)
            self.runtime = None
            logger.exception("[cs2] PluginRuntime 启动失败: %s", exc)
            try:
                await runtime.stop()
            except Exception:  # noqa: BLE001
                pass
            return

        self.runtime = runtime
        logger.info("[cs2] AstrBot v2.0 适配层已初始化")

    async def terminate(self) -> None:
        """Cleanly shut down :class:`PluginRuntime` with zero leaked globals or tasks."""
        runtime = self.runtime
        self.runtime = None
        if runtime is not None:
            runtime.renderer.bind_t2i_fallback(None)
            await runtime.stop()
        self._llm_img_counts_weak.clear()
        self._llm_img_counts_fallback.clear()
        logger.info("[cs2] AstrBot v2.0 适配层已停止")

    def _extract_admin_ids(self) -> set[str]:
        get_config = getattr(self.context, "get_config", None)
        if not callable(get_config):
            return set()
        try:
            raw_cfg = get_config() or {}
            raw_admins = raw_cfg.get("admins_id", []) if isinstance(raw_cfg, dict) else []
            return {str(item).strip() for item in (raw_admins or ()) if str(item).strip()}
        except Exception:  # noqa: BLE001
            return set()

    # ————————————————————————— Injected Platform Callbacks —————————————————————————

    async def _remote_t2i_render(self, slim_html: str) -> Any:
        """Slim-HTML remote T2I fallback bound into :class:`CardRenderer`."""
        return await self.html_render(
            slim_html,
            {},
            return_url=False,
            options={"type": "png", "full_page": True, "scale": "device"},
        )

    async def _send_outbox_message(
        self,
        umo: str,
        payload: bytes,
        caption: str,
        mentions: list[str],
    ) -> bool:
        """Send a fresh, unshared AstrBot MessageChain for a unified outbox delivery."""
        if self.context is None:
            return False

        chain: list[Any] = []
        clean_mentions = [str(qq).strip() for qq in (mentions or ()) if str(qq).strip()]
        for qq in clean_mentions:
            chain.append(Comp.At(qq=qq))
        if clean_mentions and (caption or payload):
            chain.append(Comp.Plain(" "))
        if caption:
            chain.append(Comp.Plain(caption))
        if payload:
            chain.append(Comp.Image.fromBytes(bytes(payload)))
        if not chain:
            return True

        res = await self.context.send_message(umo, MessageChain(chain=chain))
        return False if res is False else True

    def _iter_platforms(self) -> list[Any]:
        pm = getattr(self.context, "platform_manager", None)
        insts = getattr(pm, "platform_insts", None)
        return list(insts) if insts else []

    def _resolve_group_origin(self, group_id: int) -> str | None:
        """Resolve proactive-send UMO for a QQ group (fast cache -> aiocqhttp platform fallback)."""
        gid = _safe_pos_int(group_id)
        if gid <= 0:
            return None
        if self.runtime is not None:
            cached = self.runtime.storage.subs.get_group_origin_cached(gid)
            if cached:
                return cached
        for platform in self._iter_platforms():
            try:
                meta = platform.meta()
                if getattr(meta, "name", "") == "aiocqhttp":
                    return f"{meta.id}:GroupMessage:{gid}"
            except Exception:  # noqa: BLE001
                continue
        return None

    async def _resolve_user_origin(self, user_id: int) -> str | None:
        uid = _safe_pos_int(user_id)
        if uid <= 0:
            return None
        if self.runtime is not None:
            stored = await self.runtime.storage.subs.get_user_origin(uid)
            if stored:
                return stored
        for platform in self._iter_platforms():
            try:
                meta = platform.meta()
                if getattr(meta, "name", "") == "aiocqhttp":
                    return f"{meta.id}:FriendMessage:{uid}"
            except Exception:  # noqa: BLE001
                continue
        return None

    async def _send_admin_alert(self, text: str) -> None:
        if self.context is None or not text:
            logger.warning("[cs2] 无可用 AstrBot Context，告警仅记录日志: %s", text)
            return
        delivered = False
        for uid_str in self._admin_ids:
            uid = _safe_pos_int(uid_str)
            if uid <= 0:
                continue
            origin = await self._resolve_user_origin(uid)
            if not origin:
                continue
            try:
                res = await self.context.send_message(
                    origin,
                    MessageChain(chain=[Comp.Plain(text)]),
                )
                if res is not False:
                    delivered = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2] 告警私聊 %s 失败: %s", uid, exc)
        if not delivered:
            logger.warning("[cs2] 没有管理员私聊会话可发送告警: %s", text)

    async def _llm_generate(self, chat_provider_id: str, prompt: str) -> Any:
        llm_gen = getattr(self.context, "llm_generate", None)
        if callable(llm_gen):
            return await llm_gen(chat_provider_id=chat_provider_id, prompt=prompt)
        get_by_id = getattr(self.context, "get_provider_by_id", None)
        if callable(get_by_id):
            provider = get_by_id(chat_provider_id)
            text_chat = getattr(provider, "text_chat", None)
            if callable(text_chat):
                return await text_chat(prompt=prompt)
        raise RuntimeError("AstrBot Context does not expose llm_generate or provider text_chat")

    async def _resolve_news_provider_id(self, umo: str = "") -> str | None:
        get_curr = getattr(self.context, "get_current_chat_provider_id", None)
        if callable(get_curr):
            try:
                res = get_curr(umo=umo)
                if asyncio.iscoroutine(res):
                    res = await res
                if isinstance(res, str) and res.strip():
                    return res.strip()
            except Exception:  # noqa: BLE001
                pass
        get_using = getattr(self.context, "get_using_provider", None)
        if callable(get_using):
            try:
                provider = get_using(umo=umo or None)
                if provider is not None:
                    picked = select_chat_provider_id([provider])
                    if picked:
                        return picked
            except Exception:  # noqa: BLE001
                pass
        return None

    def _get_provider_instances(self) -> Any:
        get_all = getattr(self.context, "get_all_providers", None)
        if callable(get_all):
            try:
                providers = get_all()
                if providers:
                    return providers
            except Exception:  # noqa: BLE001
                pass
        pm = getattr(self.context, "provider_manager", None)
        return getattr(pm, "provider_insts", None) or getattr(pm, "inst_map", None) or []

    # ————————————————————————— Event Helpers & Explicit Sending —————————————————————————

    @staticmethod
    def _parse_cs2_args(event: AstrMessageEvent) -> str:
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1)
        if parts and parts[0].lstrip("/").casefold() == "cs2":
            return parts[1].strip() if len(parts) > 1 else ""
        return text

    @staticmethod
    def _needs_group_admin_role(raw: str) -> bool:
        """Return True for EVERY admin-gated group subcommand family (case-insensitive)."""
        parts = (raw or "").split()
        if not parts:
            return False
        first = parts[0].lower()
        if first in _GROUP_ADMIN_FIRST_TOKENS:
            return True
        if first in ("资讯", "news"):
            action = parts[1].lower() if len(parts) > 1 else ""
            return action in _NEWS_ADMIN_ACTIONS
        if first.startswith("资讯"):
            return first.removeprefix("资讯") in _NEWS_ADMIN_ACTIONS
        return False

    @staticmethod
    async def _resolve_member_role(event: AstrMessageEvent) -> str | None:
        """Resolve QQ owner/admin role that aiocqhttp may not expose directly on the event."""
        get_group = getattr(event, "get_group", None)
        if callable(get_group):
            try:
                group = await get_group()
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2] 获取群成员权限失败: %s", exc)
                group = None
            if group is not None:
                sender_id = str(event.get_sender_id() or "")
                if sender_id and str(getattr(group, "group_owner", "") or "") == sender_id:
                    return "owner"
                admins = getattr(group, "group_admins", None) or []
                if sender_id and sender_id in {str(item) for item in admins}:
                    return "admin"
                return "member"
        role = getattr(event, "role", None)
        return str(role).lower() if isinstance(role, str) and role else None

    def _is_superuser_event(self, event: AstrMessageEvent) -> bool:
        sender_id = str(event.get_sender_id() or "").strip()
        if sender_id and sender_id in self._admin_ids:
            return True
        is_admin_fn = getattr(event, "is_admin", None)
        if callable(is_admin_fn):
            try:
                return bool(is_admin_fn())
            except Exception:  # noqa: BLE001
                return False
        return False

    def _build_command_context(
        self,
        event: AstrMessageEvent,
        *,
        member_role: str | None = None,
        from_llm_tool: bool = False,
        with_progress: bool = False,
    ) -> CommandContext:
        raw_gid = event.get_group_id()
        gid = _safe_pos_int(raw_gid)
        uid = _safe_pos_int(event.get_sender_id())
        role = member_role or str(getattr(event, "role", "member") or "member").lower()

        progress_cb = None
        if with_progress and not from_llm_tool:
            async def _send_progress(msg: str) -> None:
                if msg:
                    await event.send(MessageChain(chain=[Comp.Plain(msg)]))

            progress_cb = _send_progress

        return CommandContext(
            is_group=gid > 0,
            group_id=gid,
            user_id=uid,
            unified_msg_origin=str(getattr(event, "unified_msg_origin", "") or ""),
            member_role=role,
            is_superuser=self._is_superuser_event(event),
            from_llm_tool=from_llm_tool,
            progress_cb=progress_cb,
        )

    async def _send_result(
        self,
        event: AstrMessageEvent,
        result: CommandResult,
        *,
        stop_event: bool = False,
    ) -> int:
        """Explicitly send ``result.messages`` as ``Comp.Plain`` and ``result.images`` as ``Comp.Image.fromBytes``.

        Never inspects text strings for ``.png`` suffixes (zero text-path hijack).
        Returns the exact number of images sent.
        """
        chain: list[Any] = []
        clean_mentions = [str(qq).strip() for qq in result.mentions if str(qq).strip()]
        for qq in clean_mentions:
            chain.append(Comp.At(qq=qq))
        if clean_mentions and (result.messages or result.images):
            chain.append(Comp.Plain(" "))
        for msg in result.messages:
            if msg:
                chain.append(Comp.Plain(str(msg)))

        images_sent = 0
        for img_bytes in result.images:
            if isinstance(img_bytes, (bytes, bytearray)) and img_bytes:
                chain.append(Comp.Image.fromBytes(bytes(img_bytes)))
                images_sent += 1

        if chain:
            await event.send(MessageChain(chain=chain))

        if stop_event:
            stop_fn = getattr(event, "stop_event", None)
            if callable(stop_fn):
                stop_fn()

        return images_sent

    # ————————————————————————— Passive Listeners —————————————————————————

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def remember_origins(self, event: AstrMessageEvent) -> None:
        """Remember platform sessions for proactive delivery with ZERO SQLite writes when unchanged."""
        runtime = self.runtime
        if runtime is None or runtime.closed:
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo:
            return

        gid = _safe_pos_int(event.get_group_id())
        if gid > 0:
            # SubscriptionRepo.set_group_origin uses its lock-protected in-memory cache
            # and returns False with ZERO SQLite queries/writes whenever UMO is unchanged.
            try:
                await runtime.storage.subs.set_group_origin(gid, umo)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cs2] 记录群 UMO 失败 group=%s: %s", gid, exc)
            return

        sender_str = str(event.get_sender_id() or "").strip()
        if sender_str and sender_str in self._admin_ids:
            uid = _safe_pos_int(sender_str)
            if uid > 0:
                try:
                    await runtime.storage.subs.set_user_origin(uid, umo)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[cs2] 记录管理员 UMO 失败 user=%s: %s", uid, exc)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_onebot_notice(self, event: AstrMessageEvent) -> None:
        """Handle OneBot v11 group kick/leave and ban/unmute notices safely."""
        runtime = self.runtime
        if runtime is None or runtime.closed:
            return

        msg_obj = getattr(event, "message_obj", None)
        raw = getattr(msg_obj, "raw_message", None)
        if not isinstance(raw, dict) or raw.get("post_type") != "notice":
            return

        notice_type = str(raw.get("notice_type") or "")
        sub_type = str(raw.get("sub_type") or "")

        group_id = _safe_pos_int(raw.get("group_id")) or _safe_pos_int(event.get_group_id())
        if group_id <= 0:
            return

        user_id = _safe_nonneg_int(raw.get("user_id"))
        raw_self = raw.get("self_id")
        if raw_self is None:
            get_self = getattr(event, "get_self_id", None)
            raw_self = get_self() if callable(get_self) else 0
        self_id = _safe_pos_int(raw_self)

        if notice_type == "group_decrease":
            if self_id > 0 and user_id == self_id:
                await drop_unreachable_subscription(
                    runtime.storage,
                    group_id,
                    reason=f"机器人离群 notice sub_type={sub_type}",
                )
                return
            if user_id > 0:
                try:
                    removed = await runtime.storage.subs.prune_user_targets(group_id, user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[cs2] 清理退群成员订阅失败 group=%s qq=%s: %s",
                        group_id,
                        user_id,
                        exc,
                    )
                    return
                if removed:
                    logger.info("[cs2] 成员 %s 退群 %s，清理 %s 条订阅", user_id, group_id, removed)
            return

        if notice_type != "group_ban":
            return
        if user_id < 0:
            return
        if user_id != 0 and (self_id <= 0 or user_id != self_id):
            return

        scope = "全员禁言" if user_id == 0 else "机器人被禁言"
        if sub_type == "lift_ban":
            if await runtime.delivery.clear_group_mute(group_id):
                logger.info("[cs2] 群 %s 已解除%s，立即恢复投递", group_id, scope)
            return
        if sub_type == "ban":
            duration = _safe_nonneg_int(raw.get("duration"))
            runtime.delivery.note_group_muted(
                group_id,
                seconds=float(duration) if duration > 0 else None,
            )

    # ————————————————————————— LLM Tools (10 tools) —————————————————————————

    def _get_llm_image_count(self, event: Any) -> int:
        try:
            return int(self._llm_img_counts_weak.get(event, 0))
        except TypeError:
            return int(self._llm_img_counts_fallback.get(id(event), 0))

    def _add_llm_image_count(self, event: Any, delta: int) -> int:
        if delta <= 0:
            return self._get_llm_image_count(event)
        try:
            new_val = int(self._llm_img_counts_weak.get(event, 0)) + delta
            self._llm_img_counts_weak[event] = new_val
            return new_val
        except TypeError:
            key = id(event)
            new_val = int(self._llm_img_counts_fallback.get(key, 0)) + delta
            self._llm_img_counts_fallback[key] = new_val
            self._llm_img_counts_fallback.move_to_end(key)
            while len(self._llm_img_counts_fallback) > _FALLBACK_EVENT_COUNT_CAP:
                self._llm_img_counts_fallback.popitem(last=False)
            return new_val

    async def _run_llm_tool_command(
        self,
        event: AstrMessageEvent,
        raw: str,
        fallback_summary: str,
    ) -> str:
        runtime = self.runtime
        if runtime is None or runtime.closed:
            return "CS2 插件尚未初始化或配置无效，请检查插件配置。"
        if not runtime.cfg.cs2_llm_tools_enabled:
            return "CS2 查询工具当前已关闭。"
        logger.info("[cs2.llm] 工具调用进入: %s", raw)

        max_calls = int(runtime.cfg.cs2_llm_tool_max_image_calls)
        if self._get_llm_image_count(event) >= max_calls:
            return "本次对话已达到 CS2 查询图片数量上限。"

        ctx = self._build_command_context(event, from_llm_tool=True, with_progress=False)
        try:
            result = await asyncio.wait_for(
                runtime.queries.handle_command(ctx, raw),
                timeout=_LLM_TOOL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("[cs2.llm] 工具调用超时 (%.0fs): %s", _LLM_TOOL_TIMEOUT_SECONDS, raw)
            return "CS2 查询超时，请稍后重试。"
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2.llm] 工具调用失败 (%s): %s", raw, exc)
            return "CS2 查询失败，请稍后重试。"

        if not result.ok:
            return result.summary or "\n".join(result.messages) or "CS2 查询失败，请稍后重试。"

        if result.images:
            if self._get_llm_image_count(event) >= max_calls:
                return "本次对话已达到 CS2 查询图片数量上限。"
            sent = await self._send_result(event, result, stop_event=False)
            self._add_llm_image_count(event, sent)
            if sent > 0:
                return result.summary or fallback_summary
            return result.summary or "\n".join(result.messages) or "CS2 卡片发送失败。"

        # Text-only truthful result (e.g. "近期没有关注赛事的比赛"): does NOT consume image quota.
        return result.summary or "\n".join(result.messages) or "查询完成，暂无可展示的卡片数据。"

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
        event_name = str(event_name or "").strip()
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
        team = str(team or _kwargs.get("name") or _kwargs.get("team_name") or "").strip()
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
        src = str(source or "vrs").strip().lower() or "vrs"
        return await self._run_llm_tool_command(
            event,
            f"排名 {src}".strip(),
            f"已发送 CS2 战队世界排名卡片（{src.upper()} 榜单）。",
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
        t1 = str(team1 or _kwargs.get("team_a") or "").strip()
        t2 = str(team2 or _kwargs.get("team_b") or "").strip()
        if not t1 or not t2:
            return "请提供两支对阵战队的名称。"
        return await self._run_llm_tool_command(
            event,
            f"交手 {t1} vs {t2}".strip(),
            f"已发送 {t1} vs {t2} 的历史交手卡片。",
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
        player_name = str(
            player or _kwargs.get("name") or _kwargs.get("player_name") or ""
        ).strip()
        if not player_name:
            return "请提供要查询的 CS2 选手名称。"
        return await self._run_llm_tool_command(
            event,
            f"选手 {player_name}".strip(),
            f"已发送选手 {player_name} 的详情卡片。",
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
        """同屏对比 2~3 名 CS2 选手的六维能力雷达图、Rating 3.0、ADR、KAST、K/D、大赛荣誉与近期战绩。

        Args:
            player1(string): 选手A昵称或常用外号，例如 ZywOo、载物、donk、m0NESY、s1mple。
            player2(string): 选手B昵称或常用外号，例如 donk、m0NESY、小孩、NiKo。
            player3(string): 可选，选手C昵称或常用外号（仅对比 2 人时留空）。
        """
        p1 = str(player1 or _kwargs.get("player_a") or _kwargs.get("p1") or "").strip()
        p2 = str(player2 or _kwargs.get("player_b") or _kwargs.get("p2") or "").strip()
        p3 = str(player3 or _kwargs.get("player_c") or _kwargs.get("p3") or "").strip()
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
        team_name = str(team or _kwargs.get("name") or _kwargs.get("team_name") or "").strip()
        if not team_name:
            return "请提供要查询的 CS2 战队名称。"
        return await self._run_llm_tool_command(
            event,
            f"战队 {team_name}".strip(),
            f"已发送战队 {team_name} 的详情卡片。",
        )

    # ————————————————————————— LLM Intent Hint —————————————————————————

    @staticmethod
    def _matches_cs2_llm_intent(text: str) -> bool:
        """Strict word-boundary CS2/HLTV intent matcher avoiding ordinary-word false positives."""
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        if _INTENT_STRONG_ASCII_RE.search(cleaned) or _INTENT_STRONG_CN_RE.search(cleaned):
            return True
        if not _INTENT_CONTEXT_RE.search(cleaned):
            return False
        return bool(
            _INTENT_ASCII_ENTITY_RE.search(cleaned) or _INTENT_CN_ENTITY_RE.search(cleaned)
        )

    @filter.on_llm_request()
    async def add_cs2_llm_tool_hint(self, event: AstrMessageEvent, req: Any) -> None:
        runtime = self.runtime
        if runtime is None or runtime.closed:
            return
        if not runtime.cfg.cs2_llm_tools_enabled or not runtime.cfg.cs2_llm_tool_intent_hint:
            return
        if not self._matches_cs2_llm_intent(getattr(event, "message_str", "") or ""):
            return
        logger.info(
            "[cs2.llm] 已注入 CS2 工具意图提示: %r",
            (getattr(event, "message_str", "") or "")[:80],
        )
        req.system_prompt = (getattr(req, "system_prompt", "") or "") + (
            "\n用户本轮在询问 CS2/HLTV 赛事、战况、赛程、排名、交手历史、选手详情、选手对比、战队阵容或资讯。"
            "必须调用 query_cs2_* 工具（如 query_cs2_match_status、query_cs2_team）查询实时数据，"
            "不要调用 web_search 或凭记忆回答。"
        )

    # ————————————————————————— Slash Command Entry —————————————————————————

    @filter.command("cs2")
    async def cs2_command(self, event: AstrMessageEvent) -> None:
        """CS2 战报:赛事、日程、赛程、排名、选手对比与订阅管理。"""
        runtime = self.runtime
        if runtime is None or runtime.closed:
            detail = f"（{self._init_error}）" if self._init_error else ""
            await self._send_result(
                event,
                CommandResult.error(f"CS2 插件尚未初始化，请检查配置后重载{detail}"),
                stop_event=True,
            )
            return

        raw = self._parse_cs2_args(event)
        role: str | None = None
        gid = _safe_pos_int(event.get_group_id())
        if gid > 0 and self._needs_group_admin_role(raw):
            role = await self._resolve_member_role(event)

        ctx = self._build_command_context(
            event,
            member_role=role,
            from_llm_tool=False,
            with_progress=True,
        )
        try:
            result = await runtime.queries.handle_command(ctx, raw)
            await self._send_result(event, result, stop_event=True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[cs2] 指令执行失败: %s", exc)
            try:
                await self._send_result(
                    event,
                    CommandResult.error("CS2 命令执行失败，请稍后再试"),
                    stop_event=True,
                )
            except Exception:  # noqa: BLE001
                pass


__all__ = ["Cs2ResultsPlugin"]
