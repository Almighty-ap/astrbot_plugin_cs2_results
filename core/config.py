"""cs2_results v2.0 插件配置（与 ``_conf_schema.json`` 100% 严格对齐）。

未知旧版配置键（如 v1.8 已移除字段）会被静默忽略，确保老配置平滑升级无报错。
"""

from __future__ import annotations

import logging
import re as _re
from collections.abc import Iterable as _Iterable
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .security import validate_hhmm

_logger = logging.getLogger("cs2_results.config")


class Config(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # —— 群权限与推送目标 ——
    cs2_subscribed_groups: list[int] = Field(default_factory=list)
    cs2_debug_groups: list[int] = Field(default_factory=list)

    # —— 轮询频率 ——
    cs2_live_poll_interval: int = Field(default=2, ge=1, le=1440)
    cs2_matches_scan_interval: int = Field(default=5, ge=1, le=1440)
    cs2_matches_idle_scan_interval: int = Field(default=10, ge=1, le=1440)
    cs2_max_followed: int = Field(default=10, ge=1, le=100)
    cs2_featured_refresh_hour: int = Field(default=4, ge=0, le=23)
    cs2_featured_sticky_days: int = Field(default=3, ge=0)
    cs2_ongoing_lead_days: int = Field(default=3, ge=0, le=30)
    cs2_event_warm_interval: int = Field(default=30, ge=1, le=1440)
    cs2_event_warm_cap: int = Field(default=1, ge=1, le=100)

    # —— /cs2 日程 的「比赛日」聚类切分 ——
    cs2_match_day_gap_hours: float = Field(default=6.0, ge=1, le=24)
    cs2_match_day_max_span_hours: float = Field(default=20.0, ge=6, le=48)
    cs2_match_day_tail_hours: float = Field(default=6.0, ge=0, le=12)
    cs2_recap_max_age_hours: float = Field(default=24.0, ge=0, le=96)

    # —— 赛事 logo 发现与冷却 ——
    cs2_events_logo_fetch_cap: int = Field(default=8, ge=1, le=100)
    cs2_events_logo_prewarm_cap: int = Field(default=30, ge=1, le=500)
    cs2_logo_fail_cooldown: int = Field(default=1800, ge=0)

    # —— 页面与 logo 缓存 TTL ——
    cs2_cache_matches_ttl: int = Field(default=180, ge=0)
    cs2_cache_events_ttl: int = Field(default=21600, ge=0)
    cs2_cache_results_ttl: int = Field(default=600, ge=0)
    cs2_cache_event_page_ttl: int = Field(default=300, ge=0)
    cs2_logo_keep_days: int = Field(default=45, ge=1)
    cs2_cache_cleanup_hour: int = Field(default=5, ge=0, le=23)

    # —— 陈旧缓存兜底（stale-while-revalidate） ——
    cs2_stale_matches: int = Field(default=1800, ge=0)
    cs2_stale_results: int = Field(default=3600, ge=0)
    cs2_stale_events: int = Field(default=172800, ge=0)
    cs2_stale_event_page: int = Field(default=3600, ge=0)

    # —— 顶级赛事白名单手动覆盖（HLTV event id） ——
    cs2_force_include_events: list[str] = Field(default_factory=list)
    cs2_force_exclude_events: list[str] = Field(default_factory=list)

    # —— 抓取、反爬与浏览器栈（Camoufox + Playwright + Xvfb + Turnstile + curl_cffi） ——
    cs2_headful: bool = False
    cs2_browser_backend: Literal["camoufox", "playwright"] = "camoufox"
    cs2_turnstile_auto_solve: bool = True
    cs2_turnstile_timeout: int = Field(default=90, ge=5, le=120)
    cs2_camoufox_os: Literal["windows", "linux", "macos"] = "windows"
    cs2_use_curl_cffi: bool = True
    cs2_proxy_url: str = ""
    cs2_request_min_gap: float = Field(default=90, ge=0, le=3600)
    cs2_rpm_limit: int = Field(default=60, ge=1, le=600)
    cs2_nav_timeout: int = Field(default=45000, ge=1000, le=120000)
    cs2_challenge_retries: int = Field(default=3, ge=1, le=10)
    cs2_challenge_grace_ms: int = Field(default=1500, ge=0, le=30000)
    cs2_challenge_backoff_base_min: int = Field(default=5, ge=1, le=1440)
    cs2_challenge_backoff_max_min: int = Field(default=60, ge=1, le=10080)
    cs2_fetch_budget_seconds: float = Field(default=60.0, ge=5, le=600)
    cs2_browser_recycle_uses: int = Field(default=1, ge=0, le=100000)
    cs2_browser_recycle_hours: float = Field(default=1.0, ge=0, le=168)
    cs2_browser_idle_timeout: int = Field(default=300, ge=0, le=86400)
    cs2_render_idle_timeout: int = Field(default=60, ge=0, le=86400)

    # —— 补报兜底 & 告警 ——
    cs2_results_backstop: bool = True
    cs2_backstop_window_min: int = Field(default=120, ge=1)
    cs2_startup_backstop_window_min: int = Field(default=720, ge=1)
    cs2_scan_cache_max_age: int = Field(default=120, ge=0, le=600)
    cs2_stuck_follow_hours: float = Field(default=4.0, ge=1.0, le=48.0)
    cs2_alert_after_failures: int = Field(default=5, ge=1)

    # —— 个人级战队 / 选手订阅 ——
    cs2_sub_any_tier: bool = True
    cs2_sub_max_targets_per_user: int = Field(default=20, ge=1, le=200)
    cs2_sub_start_skip_if_maps_done: int = Field(default=1, ge=1, le=5)
    cs2_roster_refresh_hours: float = Field(default=72.0, ge=1.0, le=24 * 30)

    # —— Valve 世界排名（VRS） ——
    cs2_vrs_enabled: bool = True
    cs2_vrs_refresh_hour: int = Field(default=6, ge=0, le=23)
    cs2_vrs_max_age_hours: float = Field(default=20.0, ge=1, le=24 * 30)
    cs2_vrs_min_gap_hours: float = Field(default=6.0, ge=0.5, le=24 * 7)
    cs2_vrs_fail_cooldown_min: int = Field(default=60, ge=1)

    # —— 每日晨报 ——
    cs2_morning_report_enabled: bool = True
    cs2_morning_report_time: str = Field(default="08:30")

    # —— 赛事收官卡 & Major 赛段晋级表 ——
    cs2_event_finale_enabled: bool = True
    cs2_major_stage_recap_enabled: bool = True
    cs2_event_finale_grace_retries: int = Field(default=2, ge=0, le=5)
    cs2_event_finale_grace_interval_min: int = Field(default=30, ge=1, le=240)

    # —— HLTV RSS 资讯推送 ——
    cs2_news_enabled: bool = True
    cs2_news_poll_interval: int = Field(default=15, ge=1, le=1440)
    cs2_news_rss_url: str = "https://www.hltv.org/rss/news"
    cs2_news_translate: bool = True
    cs2_news_provider_id: str = ""
    cs2_news_include_image: bool = True
    cs2_news_include_link: bool = True
    cs2_news_max_seen: int = Field(default=500, ge=10, le=5000)
    cs2_news_max_push_per_poll: int = Field(default=2, ge=1, le=100)
    cs2_news_max_age_hours: float = Field(default=2.0, ge=0, le=168)
    cs2_news_mention_subscriptions: bool = True
    cs2_news_mention_teams: bool = True
    cs2_news_mention_players: bool = True
    cs2_news_mention_max_per_group: int = Field(default=10, ge=0, le=50)

    # —— LLM Function Calling ——
    cs2_llm_tools_enabled: bool = True
    cs2_llm_tool_intent_hint: bool = True
    cs2_llm_tool_max_image_calls: int = Field(default=2, ge=1, le=10)

    # —— 命令保护 / 投递重试 ——
    cs2_command_cooldown: float = Field(default=5.0, ge=0, le=300)
    cs2_delivery_max_attempts: int = Field(default=5, ge=1, le=20)
    cs2_delivery_retry_base_seconds: int = Field(default=30, ge=1, le=86400)
    cs2_delivery_poll_seconds: float = Field(default=2.0, ge=0.5, le=60)
    cs2_delivery_keep_days: int = Field(default=30, ge=1, le=3650)

    # —— 群禁言退避 ——
    cs2_mute_backoff_minutes: int = Field(default=15, ge=1, le=1440)
    cs2_mute_defer_max_hours: float = Field(default=6.0, ge=0.5, le=72)

    @field_validator("cs2_browser_backend", mode="before")
    @classmethod
    def coerce_legacy_browser_backend(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned == "nodriver":
                _logger.warning(
                    "[cs2.config] cs2_browser_backend='nodriver' 已在 v2.0 移除，自动回退为 'camoufox'"
                )
                return "camoufox"
            return cleaned
        return value

    @field_validator("cs2_subscribed_groups", "cs2_debug_groups", mode="before")
    @classmethod
    def normalize_group_inputs(cls, values: object) -> object:
        if values is None:
            return []
        if isinstance(values, int) and not isinstance(values, bool):
            return [values]
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, _Iterable) or isinstance(values, (bytes, bytearray)):
            return values
        normalized: list[object] = []
        for item in values:
            if isinstance(item, str):
                for part in _re.split(r"[\s,，;；]+", item.strip()):
                    if part:
                        normalized.append(part)
            else:
                normalized.append(item)
        return normalized

    @field_validator("cs2_subscribed_groups", "cs2_debug_groups")
    @classmethod
    def validate_group_ids(cls, values: list[int]) -> list[int]:
        if any(value <= 0 for value in values):
            raise ValueError("QQ群号必须是正整数")
        return list(dict.fromkeys(values))

    @field_validator("cs2_force_include_events", "cs2_force_exclude_events", mode="before")
    @classmethod
    def normalize_event_inputs(cls, values: object) -> object:
        if values is None:
            return []
        if isinstance(values, int) and not isinstance(values, bool):
            return [str(values)]
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, _Iterable) or isinstance(values, (bytes, bytearray)):
            return values
        normalized: list[object] = []
        for item in values:
            if isinstance(item, bool):
                normalized.append(item)
            elif isinstance(item, int):
                normalized.append(str(item))
            elif isinstance(item, str):
                for part in _re.split(r"[\s,，;；]+", item.strip()):
                    if part:
                        normalized.append(part)
            else:
                normalized.append(item)
        return normalized

    @field_validator("cs2_force_include_events", "cs2_force_exclude_events")
    @classmethod
    def validate_event_ids(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value or not value.isascii() or not value.isdecimal() for value in cleaned):
            raise ValueError("HLTV event id 必须是 ASCII 数字")
        return list(dict.fromkeys(cleaned))

    @field_validator("cs2_morning_report_time")
    @classmethod
    def validate_morning_report_time(cls, value: str) -> str:
        cleaned = value.strip()
        if validate_hhmm(cleaned) is None:
            raise ValueError("cs2_morning_report_time 必须为严格的 HH:MM 格式 (00:00~23:59)")
        return cleaned

    @field_validator("cs2_proxy_url")
    @classmethod
    def validate_proxy_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("cs2_proxy_url 不是有效 URL") from exc
        if parsed.scheme.lower() not in {
            "http",
            "https",
            "socks4",
            "socks5",
            "socks5h",
        }:
            raise ValueError("cs2_proxy_url 仅支持 http、https、socks4、socks5、socks5h")
        if not parsed.hostname or port is None:
            raise ValueError("cs2_proxy_url 必须包含主机和端口")
        return value

    @model_validator(mode="after")
    def validate_cache_windows(self) -> Config:
        pairs = (
            ("cs2_stale_matches", self.cs2_stale_matches, self.cs2_cache_matches_ttl),
            ("cs2_stale_results", self.cs2_stale_results, self.cs2_cache_results_ttl),
            ("cs2_stale_events", self.cs2_stale_events, self.cs2_cache_events_ttl),
            ("cs2_stale_event_page", self.cs2_stale_event_page, self.cs2_cache_event_page_ttl),
        )
        for name, stale, fresh in pairs:
            if stale and stale < fresh:
                raise ValueError(f"{name} 必须为 0 或不小于对应 fresh TTL")
        if self.cs2_startup_backstop_window_min < self.cs2_backstop_window_min:
            raise ValueError("cs2_startup_backstop_window_min 不能小于 cs2_backstop_window_min")
        if self.cs2_vrs_min_gap_hours > self.cs2_vrs_max_age_hours:
            raise ValueError("cs2_vrs_min_gap_hours 不能大于 cs2_vrs_max_age_hours（否则永不刷新）")
        if self.cs2_challenge_backoff_max_min < self.cs2_challenge_backoff_base_min:
            raise ValueError(
                "cs2_challenge_backoff_max_min 不能小于 cs2_challenge_backoff_base_min"
            )
        return self


__all__ = ["Config"]
