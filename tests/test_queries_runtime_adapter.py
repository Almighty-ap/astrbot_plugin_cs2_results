"""Unit & integration tests for ``QueryService``, ``PluginRuntime``, ``Cs2ResultsPlugin``, and thin ``main.py``."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api.star import Context, Star

import core.adapters.astrbot as astrbot_mod
import main
from core.adapters.astrbot import Cs2ResultsPlugin
from core.config import Config
from core.domain.errors import CommandResult, FetchBlockedError
from core.domain.models import CN_TZ, RankingEntry
from core.rendering.engine import PNG_MAGIC
from core.runtime import PluginRuntime, _run_daily, next_daily_run_at, parse_daily_hhmm
from core.scraper.fetcher import HealthCheckResult
from core.services.queries import CommandContext
from core.storage import make_batch_key

FAKE_PNG = PNG_MAGIC + b"\x00\x00\x00\rIHDRfake-png-bytes"


class _FakeEvent:
    def __init__(
        self,
        message_str: str = "",
        *,
        group_id: str = "10001",
        sender_id: str = "20001",
        self_id: str = "99999",
        umo: str = "aiocqhttp:GroupMessage:10001",
        role: str = "member",
        group_owner: str = "",
        group_admins: list[str] | None = None,
        raw_message: Any = None,
        is_admin: bool = False,
    ) -> None:
        self.message_str = message_str
        self._group_id = group_id
        self._sender_id = sender_id
        self._self_id = self_id
        self.unified_msg_origin = umo
        self.role = role
        self._group_owner = group_owner
        self._group_admins = group_admins or []
        self._is_admin = is_admin
        self.message_obj = SimpleNamespace(raw_message=raw_message)
        self.sent: list[Any] = []
        self.stopped = False
        self.get_group_calls = 0

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_self_id(self) -> str:
        return self._self_id

    def is_admin(self) -> bool:
        return self._is_admin

    async def get_group(self) -> Any:
        self.get_group_calls += 1
        return SimpleNamespace(
            group_owner=self._group_owner,
            group_admins=self._group_admins,
        )

    async def send(self, chain: Any) -> None:
        self.sent.append(chain)

    def stop_event(self) -> None:
        self.stopped = True


def _make_runtime(
    tmp_path: Path,
    **cfg_overrides: Any,
) -> PluginRuntime:
    defaults: dict[str, Any] = {
        "cs2_command_cooldown": 0.0,
        "cs2_news_enabled": False,
        "cs2_morning_report_time": "09:15",
    }
    defaults.update(cfg_overrides)
    cfg = Config(**defaults)
    return PluginRuntime(cfg, tmp_path / "data", startup_delay=999.0)


# ———————————————————— 1. Thin main.py & Legacy Cutover ————————————————————


def test_thin_main_entry_and_no_legacy_root_modules() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    main_path = repo_root / "main.py"
    lines = main_path.read_text("utf-8").splitlines()
    assert len(lines) < 100
    assert main.Cs2ResultsPlugin is Cs2ResultsPlugin
    assert issubclass(main.Cs2ResultsPlugin, Star)

    # Verify AstrBot package-style loading under both cs2_results and astrbot_plugin_cs2_results.
    for mod_name in (
        "data.plugins.cs2_results.main",
        "data.plugins.astrbot_plugin_cs2_results.main",
    ):
        spec = importlib.util.spec_from_file_location(mod_name, main_path)
        assert spec is not None and spec.loader is not None
        loaded = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = loaded
        try:
            spec.loader.exec_module(loaded)
            assert loaded.Cs2ResultsPlugin is Cs2ResultsPlugin
        finally:
            sys.modules.pop(mod_name, None)

    # All 12 obsolete root monoliths must be gone.
    for obsolete in (
        "config.py",
        "delivery.py",
        "event_finale.py",
        "fetcher.py",
        "hltv.py",
        "majors.py",
        "names.py",
        "news.py",
        "news_entities.py",
        "render.py",
        "security.py",
        "store.py",
    ):
        assert not (repo_root / obsolete).exists(), f"Legacy monolith still exists: {obsolete}"


def test_adopt_adapter_handlers_rehomes_star_map_handlers_and_llm_tools() -> None:
    """Regression: AstrBot star_manager binds handlers by ``data.plugins.<dir>.main``."""
    import types

    old_mod = "core.adapters.astrbot"
    target_mod = "data.plugins.cs2_results.main"

    def fake_handler() -> None:
        return None

    def fake_tool_handler() -> None:
        return None

    fake_handler.__module__ = old_mod
    fake_tool_handler.__module__ = old_mod

    star_meta = SimpleNamespace(module_path=old_mod)
    star_map: dict[str, Any] = {old_mod: star_meta}
    handler_entry = SimpleNamespace(handler_module_path=old_mod, handler=fake_handler)
    unrelated_entry = SimpleNamespace(handler_module_path="other.plugin", handler=lambda: None)
    tool_entry = SimpleNamespace(handler_module_path=old_mod, handler=fake_tool_handler)
    star_handlers_registry = [handler_entry, unrelated_entry]
    llm_tools = SimpleNamespace(func_list=[tool_entry])

    fake_star = types.ModuleType("astrbot.core.star.star")
    fake_star.star_map = star_map  # type: ignore[attr-defined]
    fake_star_handler = types.ModuleType("astrbot.core.star.star_handler")
    fake_star_handler.star_handlers_registry = star_handlers_registry  # type: ignore[attr-defined]
    fake_provider_reg = types.ModuleType("astrbot.core.provider.register")
    fake_provider_reg.llm_tools = llm_tools  # type: ignore[attr-defined]

    injected = {
        "astrbot.core.star": types.ModuleType("astrbot.core.star"),
        "astrbot.core.star.star": fake_star,
        "astrbot.core.star.star_handler": fake_star_handler,
        "astrbot.core.provider": types.ModuleType("astrbot.core.provider"),
        "astrbot.core.provider.register": fake_provider_reg,
    }
    saved = {k: sys.modules.get(k) for k in injected}
    saved_main_name = main.__name__
    try:
        sys.modules.update(injected)
        main.__name__ = target_mod
        main._adopt_adapter_handlers()

        assert old_mod not in star_map
        assert star_map[target_mod] is star_meta
        assert star_meta.module_path == target_mod
        assert handler_entry.handler_module_path == target_mod
        assert fake_handler.__module__ == target_mod
        assert unrelated_entry.handler_module_path == "other.plugin"
        assert tool_entry.handler_module_path == target_mod
        assert fake_tool_handler.__module__ == target_mod
    finally:
        main.__name__ = saved_main_name
        for k, prev in saved.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev


# ———————————————————— 2. Single-Flight _inflight_schedules ————————————————————


def test_inflight_schedules_single_flight_and_error_recovery(tmp_path: Path) -> None:
    async def _run() -> None:
        rt = _make_runtime(tmp_path)
        await rt.storage.initialize()
        try:
            await rt.storage.catalog.update_whitelist([("8001", "iem-cologne", "IEM Cologne")])
            ctx = CommandContext(is_group=True, group_id=10001, user_id=20001)

            async def fake_ongoing(*, priority: str = "user") -> set[str]:
                return {"8001"}

            rt.queries._ongoing_event_ids = fake_ongoing  # type: ignore[method-assign]

            # Case A: 5 concurrent callers -> 1 build, all 5 receive exact same PNG, 0 duplicates
            build_calls = 0

            async def fake_build_ok(eid: str, slug: str, name: str) -> CommandResult:
                nonlocal build_calls
                build_calls += 1
                await asyncio.sleep(0.06)
                return CommandResult.image(FAKE_PNG, summary=f"bracket:{eid}")

            rt.queries._build_bracket_result = fake_build_ok  # type: ignore[method-assign]
            results = await asyncio.gather(
                *(rt.queries.handle_command(ctx, "赛程") for _ in range(5))
            )
            assert build_calls == 1
            assert all(r.ok and r.images == [FAKE_PNG] for r in results)
            assert not rt.queries._inflight_schedules

            # Case B: leader raises unexpected exception -> waiters unblock cleanly, map cleared
            async def fake_build_boom(eid: str, slug: str, name: str) -> CommandResult:
                await asyncio.sleep(0.04)
                raise RuntimeError("boom-during-bracket")

            rt.queries._build_bracket_result = fake_build_boom  # type: ignore[method-assign]
            outcomes = await asyncio.gather(
                rt.queries.handle_command(ctx, "赛程"),
                rt.queries.handle_command(ctx, "赛程"),
                return_exceptions=True,
            )
            # Leader raises RuntimeError; waiter unblocks cleanly with error CommandResult (never hangs)
            assert any(isinstance(o, RuntimeError) for o in outcomes)
            assert any(isinstance(o, CommandResult) and not o.ok for o in outcomes)
            assert not rt.queries._inflight_schedules

            # Case C: leader early-exits with error CommandResult -> waiters receive error cleanly
            async def fake_build_err(eid: str, slug: str, name: str) -> CommandResult:
                await asyncio.sleep(0.04)
                return CommandResult.error("抓取赛事页失败", error_code="fetch_error")

            rt.queries._build_bracket_result = fake_build_err  # type: ignore[method-assign]
            err_results = await asyncio.gather(
                rt.queries.handle_command(ctx, "赛程"),
                rt.queries.handle_command(ctx, "赛程"),
            )
            assert all(not r.ok and r.error_code == "fetch_error" for r in err_results)
            assert not rt.queries._inflight_schedules
        finally:
            await rt.stop()

    asyncio.run(_run())


# ———————————————————— 3. Group Settings, Mute Validation & Case-Insensitivity ————————————————————


def test_group_settings_unsubscribed_guard_mute_validation_and_dynamic_morning_time(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        rt = _make_runtime(tmp_path, cs2_morning_report_time="09:15")
        await rt.storage.initialize()
        try:
            admin_ctx = CommandContext(
                is_group=True,
                group_id=22222,
                user_id=500,
                member_role="admin",
                unified_msg_origin="aiocqhttp:GroupMessage:22222",
            )
            # Unsubscribed group MUST get an error and NEVER falsely confirm changes
            for cmd in ("模式 精简", "mode full", "静音 开启", "静音 23:00-08:00", "晨报 开启"):
                res = await rt.queries.handle_command(admin_ctx, cmd)
                assert not res.ok, f"Expected failure on unsubscribed group for {cmd}"
                assert "本群尚未开启战报订阅" in res.messages[0]
                assert "已设为" not in res.messages[0]

            # Subscribe case-insensitively
            sub_res = await rt.queries.handle_command(admin_ctx, "SUB")
            assert sub_res.ok and "已加入" in sub_res.messages[0]

            # Invalid mute times rejected via validate_hhmm
            for bad in ("静音 25:99", "静音 25:99-08:00", "静音 23:00-24:00", "静音 08:00-08:00"):
                bad_res = await rt.queries.handle_command(admin_ctx, bad)
                assert not bad_res.ok, f"Expected rejection for {bad}"

            # Spaces around '-' and case-insensitive ON/OFF/MODE/MORNING accepted
            res_range = await rt.queries.handle_command(admin_ctx, "静音 23:00 - 08:00")
            assert res_range.ok and "23:00 ~ 08:00" in res_range.messages[0]

            res_off = await rt.queries.handle_command(admin_ctx, "MUTE OFF")
            assert res_off.ok and "已关闭" in res_off.messages[0]

            res_on = await rt.queries.handle_command(admin_ctx, "mute ON")
            assert res_on.ok and "23:00 ~ 08:00" in res_on.messages[0]

            res_mode = await rt.queries.handle_command(admin_ctx, "MODE CONCISE")
            assert res_mode.ok and "精简模式" in res_mode.messages[0]

            res_morn = await rt.queries.handle_command(admin_ctx, "MORNING ON")
            assert res_morn.ok
            assert "09:15" in res_morn.messages[0]
            assert "08:30" not in res_morn.messages[0]

            res_settings = await rt.queries.handle_command(admin_ctx, "SETTINGS")
            assert res_settings.ok
            assert "09:15" in res_settings.messages[0]
            assert "08:30" not in res_settings.messages[0]

            # Personal subscription case-insensitive Team / Player
            await rt.storage.catalog.upsert_ranking(
                [RankingEntry(rank=1, name="Vitality", team_id="9565", players=[("11893", "ZywOo")])]
            )
            member_ctx = CommandContext(is_group=True, group_id=22222, user_id=600, member_role="member")
            res_t = await rt.queries.handle_command(member_ctx, "SUB Team Vitality")
            assert res_t.ok and "Vitality" in res_t.messages[0]
            res_p = await rt.queries.handle_command(member_ctx, "sub Player ZywOo")
            assert res_p.ok and "ZywOo" in res_p.messages[0]
        finally:
            await rt.stop()

    asyncio.run(_run())


# ———————————————————— 4. Retry Delivery, H2H Ambiguous, Exclude Events, Compare, Status/Verify ————————————————————


def test_retry_delivery_h2h_exclude_events_compare_and_admin_diagnostics(tmp_path: Path) -> None:
    async def _run() -> None:
        rt = _make_runtime(
            tmp_path,
            cs2_debug_groups=[90001],
            cs2_force_exclude_events=["7777"],
        )
        await rt.storage.initialize()
        try:
            await rt.storage.subs.subscribe(10001)
            await rt.storage.catalog.news_subscribe("aiocqhttp:GroupMessage:10001")
            await rt.storage.catalog.upsert_ranking(
                [
                    RankingEntry(rank=1, name="Vitality", team_id="9565", players=[("11893", "ZywOo")]),
                    RankingEntry(rank=2, name="Spirit", team_id="7020", players=[("21167", "donk")]),
                ]
            )

            admin_ctx = CommandContext(is_group=True, group_id=90001, user_id=1, is_superuser=True)
            member_ctx = CommandContext(is_group=True, group_id=10001, user_id=2, member_role="member")

            # Seed dead deliveries across event:*, morning:*, news:* and verify /cs2 重试投递 replays each
            for bk, kind, eid, target in (
                (make_batch_key("finale", "8000", "final"), "finale", "8000", 10001),
                (make_batch_key("morning", "2026-12-20", "daily"), "morning", "2026-12-20", 10001),
                (make_batch_key("news", "guid-xyz", ""), "news", "guid-xyz", "aiocqhttp:GroupMessage:10001"),
            ):
                await rt.storage.outbox.prepare_and_commit_batch(
                    bk, kind, FAKE_PNG, [target], entity_id=eid  # type: ignore[arg-type]
                )
                claimed = await rt.storage.outbox.claim_due("w1", 60.0, limit=10)
                for row in claimed:
                    await rt.storage.outbox.mark_failed(
                        row.batch_key, row.target_umo, "err", dead=True, worker_id="w1"
                    )

            for batch_arg in ("event:8000", "morning:2026-12-20", "news:guid-xyz"):
                res_rep = await rt.queries.handle_command(admin_ctx, f"重试投递 {batch_arg}")
                assert res_rep.ok, f"Failed replay for {batch_arg}: {res_rep}"
                assert "已重新激活 1 条死信投递" in res_rep.messages[0]

            # H2H returns disambiguation on "ambiguous" instead of "未找到战队"
            async def fake_search(term: str, priority: str = "user") -> str | None:
                if term.lower() == "ambig":
                    return '{"players": [], "teams": [{"id": 101, "name": "Ambig"}, {"id": 102, "name": "Ambig"}]}'
                return '{"players": [], "teams": []}'

            rt.fetcher.fetch_search = fake_search  # type: ignore[method-assign]
            res_h2h = await rt.queries.handle_command(member_ctx, "交手 Ambig Vitality")
            assert not res_h2h.ok
            assert res_h2h.error_code == "ambiguous_team"
            assert "匹配到多个战队" in res_h2h.messages[0]

            # cs2_force_exclude_events respected in BOTH /cs2 日程 and /cs2 战况
            await rt.storage.catalog.update_whitelist(
                [("7777", "excluded-cup", "Excluded Cup"), ("8888", "allowed-cup", "Allowed Cup")]
            )
            future_ms = int((time.time() + 3600) * 1000)
            now_ms = int(time.time() * 1000)
            matches_html = f"""
            <html><body>
              <div class="match">
                <a href="/matches/101/vitality-vs-spirit-excluded-cup"></a>
                <span class="match-time" data-unix="{future_ms}">18:00</span>
                <span data-event-id="7777">Excluded Cup</span>
                <span data-event-headline="Excluded Cup"></span>
                <span class="match-teamname">Vitality</span>
                <span class="match-teamname">Spirit</span>
                <span class="match-meta">bo3</span>
              </div>
              <div class="match">
                <a href="/matches/102/vitality-vs-faze-allowed-cup"></a>
                <span class="match-time" data-unix="{future_ms + 3600000}">19:00</span>
                <span data-event-id="8888">Allowed Cup</span>
                <span data-event-headline="Allowed Cup"></span>
                <span class="match-teamname">Vitality</span>
                <span class="match-teamname">FaZe</span>
                <span class="match-meta">bo3</span>
              </div>
            </body></html>
            """
            results_html = f"""
            <div class="results-all">
              <div class="result-con" data-zonedgrouping-entry-unix="{now_ms}">
                <a href="/matches/201/spirit-vs-g2-excluded-cup" class="a-reset">
                  <div class="team1"><div class="team">Spirit</div></div>
                  <div class="team2"><div class="team">G2</div></div>
                  <td class="result-score"><span class="score-won">2</span> - <span class="score-lost">0</span></td>
                  <span class="event-name">Excluded Cup</span>
                </a>
              </div>
            </div>
            """
            rendered_htmls: list[str] = []

            async def fake_get_html(url: str, **kwargs: Any) -> str | None:
                if "/matches" in url:
                    return matches_html
                if "/results" in url:
                    return results_html
                if "/stats/players/" in url:
                    raise FetchBlockedError("blocked", url=url, status_code=403)
                if "/player/" in url:
                    return """
                    <div class="playerProfile">
                      <h1 class="playerNickname">ZywOo</h1>
                      <div class="playerTeam"><a href="/team/9565/vitality">Vitality</a></div>
                      <div class="player-stat"><b>Rating 2.1</b><span class="statsVal"><p>1.35</p></span></div>
                      <div class="player-stat"><b>Maps played</b><span class="statsVal"><p>30</p></span></div>
                    </div>
                    """
                return None

            async def fake_render(html: str, **kwargs: Any) -> bytes:
                rendered_htmls.append(html)
                return FAKE_PNG

            rt.fetcher.get_html = fake_get_html  # type: ignore[method-assign]
            rt.renderer.render = fake_render  # type: ignore[method-assign]

            res_sched = await rt.queries.handle_command(member_ctx, "日程")
            assert res_sched.ok and res_sched.images == [FAKE_PNG]
            assert "Allowed Cup" in rendered_htmls[-1]
            assert "Excluded Cup" not in rendered_htmls[-1]

            # Spirit only appeared in excluded event 7777 -> /cs2 战况 Spirit must find NO matches!
            res_team_status = await rt.queries.handle_command(member_ctx, "战况 Spirit")
            assert res_team_status.ok and not res_team_status.images
            assert "没有找到" in res_team_status.messages[0]

            # /cs2 对比 gracefully degrades when /stats/players/ is blocked
            res_cmp = await rt.queries.handle_command(member_ctx, "对比 ZywOo donk")
            assert res_cmp.ok and res_cmp.images == [FAKE_PNG]

            # /cs2 验证 read-only probe & /cs2 状态 unified outbox/cache/scraper/renderer report
            async def fake_health() -> HealthCheckResult:
                return HealthCheckResult(ok=True, status_code=200, message="HLTV 访问正常", latency_ms=25.0)

            rt.fetcher.check_health = fake_health  # type: ignore[method-assign]
            res_v = await rt.queries.handle_command(admin_ctx, "验证")
            assert res_v.ok and "探测通过" in res_v.messages[0]

            res_st = await rt.queries.handle_command(admin_ctx, "状态")
            assert res_st.ok
            st_text = res_st.messages[0]
            assert "统一 Outbox" in st_text and "DB+WAL" in st_text and "渲染引擎" in st_text
        finally:
            await rt.stop()

    asyncio.run(_run())


# ———————————————————— 5. ALL 5 Group-Admin Families & _send_result Security ————————————————————


def test_adapter_five_group_admin_families_and_send_result_no_png_hijack(tmp_path: Path) -> None:
    async def _run() -> None:
        plugin = Cs2ResultsPlugin(
            Context(),
            {"cs2_subscribed_groups": [10001], "cs2_command_cooldown": 0.0, "cs2_news_enabled": False},
            data_dir=tmp_path / "pdata",
        )
        await plugin.initialize()
        try:
            assert plugin.runtime is not None

            # All 5 admin-gated command families (case-insensitive) must invoke _resolve_member_role
            admin_cmds = (
                "/cs2 订阅",
                "/cs2 SUB",
                "/cs2 退订",
                "/cs2 UNSUB",
                "/cs2 取消",
                "/cs2 取消订阅",
                "/cs2 模式 精简",
                "/cs2 MODE full",
                "/cs2 静音 开启",
                "/cs2 MUTE OFF",
                "/cs2 晨报 开启",
                "/cs2 MORNING off",
                "/cs2 资讯订阅",
                "/cs2 资讯退订",
                "/cs2 资讯 SUB",
                "/cs2 news UNSUB",
            )
            for cmd in admin_cmds:
                # Non-admin member: _resolve_member_role called and command rejected (or non-destructive)
                ev_member = _FakeEvent(cmd, group_id="10001", sender_id="20001", group_owner="999")
                await plugin.cs2_command(ev_member)
                assert ev_member.get_group_calls == 1, f"Role not resolved for {cmd}"

                # Owner: _resolve_member_role called and granted owner role
                ev_owner = _FakeEvent(cmd, group_id="10001", sender_id="999", group_owner="999")
                await plugin.cs2_command(ev_owner)
                assert ev_owner.get_group_calls == 1, f"Role not resolved for owner {cmd}"

            # _send_result MUST send plain text ending in .png as Comp.Plain, never Image.fromFileSystem
            ev_sec = _FakeEvent("/cs2")
            sent = await plugin._send_result(
                ev_sec,
                CommandResult(messages=["/etc/secret.png", "note.jpg"], images=[FAKE_PNG]),
                stop_event=True,
            )
            assert sent == 1
            assert ev_sec.stopped is True
            chain = ev_sec.sent[0].chain
            assert isinstance(chain[0], Comp.Plain) and chain[0].text == "/etc/secret.png"
            assert isinstance(chain[1], Comp.Plain) and chain[1].text == "note.jpg"
            assert isinstance(chain[2], Comp.Image) and chain[2].file == FAKE_PNG
        finally:
            await plugin.terminate()

    asyncio.run(_run())


# ———————————————————— 6. remember_origins (0 SQLite writes) & OneBot Notices ————————————————————


def test_remember_origins_zero_writes_and_onebot_notice_safety(tmp_path: Path) -> None:
    async def _run() -> None:
        plugin = Cs2ResultsPlugin(
            Context(),
            {"cs2_subscribed_groups": [10001], "cs2_command_cooldown": 0.0, "cs2_news_enabled": False},
            data_dir=tmp_path / "ndata",
        )
        await plugin.initialize()
        try:
            assert plugin.runtime is not None

            # Count actual SQLite writes during remember_origins
            orig_write = plugin.runtime.storage.db.write
            write_count = 0

            async def counting_write(fn: Any) -> Any:
                nonlocal write_count
                write_count += 1
                return await orig_write(fn)

            plugin.runtime.storage.db.write = counting_write  # type: ignore[method-assign]
            ev = _FakeEvent("hello", group_id="10001", umo="aiocqhttp:GroupMessage:10001")
            await plugin.remember_origins(ev)
            after_first = write_count
            await plugin.remember_origins(ev)
            await plugin.remember_origins(ev)
            assert write_count == after_first, "Unchanged UMO must perform ZERO SQLite writes"
            plugin.runtime.storage.db.write = orig_write  # type: ignore[method-assign]

            # Non-dict raw_message & invalid group IDs must not crash
            for bad_raw in ("plain string", 123, ["list"], None, {"post_type": "notice", "group_id": -1}, {"post_type": "notice", "group_id": "bad"}):
                await plugin.handle_onebot_notice(_FakeEvent(group_id="", raw_message=bad_raw))

            # Enqueue a mute-deferred outbox row, then send lift_ban notice -> clears RAM mute & wakes SQLite row
            future_ts = time.time() + 3600.0
            bk = make_batch_key("map", "999", "Mirage")
            await plugin.runtime.storage.outbox.prepare_and_commit_batch(
                bk,
                "map",
                FAKE_PNG,
                [10001],
                deferred_until={10001: future_ts},
                defer_reason="muted: 群禁言中",
            )
            plugin.runtime.delivery.note_group_muted(10001, seconds=600)
            assert plugin.runtime.delivery.muted_until(10001) > 0

            await plugin.handle_onebot_notice(
                _FakeEvent(
                    group_id="10001",
                    self_id="99999",
                    raw_message={
                        "post_type": "notice",
                        "notice_type": "group_ban",
                        "sub_type": "lift_ban",
                        "group_id": 10001,
                        "user_id": 0,
                        "self_id": 99999,
                    },
                )
            )
            assert plugin.runtime.delivery.muted_until(10001) == 0.0
            delivery_row = await plugin.runtime.storage.outbox.get_delivery(bk, "group:10001")
            assert delivery_row is not None and delivery_row.next_retry_at is not None
            assert delivery_row.next_retry_at <= time.time() + 5.0

            # group_decrease (bot kicked) must unsubscribe BOTH match AND news
            await plugin.runtime.storage.catalog.news_subscribe("aiocqhttp:GroupMessage:10001")
            assert 10001 in await plugin.runtime.storage.subs.get_subscriptions()
            assert "aiocqhttp:GroupMessage:10001" in await plugin.runtime.storage.catalog.news_subscribers()
            await plugin.handle_onebot_notice(
                _FakeEvent(
                    group_id="10001",
                    self_id="99999",
                    raw_message={
                        "post_type": "notice",
                        "notice_type": "group_decrease",
                        "sub_type": "kick_me",
                        "group_id": 10001,
                        "user_id": 99999,
                        "self_id": 99999,
                    },
                )
            )
            assert 10001 not in await plugin.runtime.storage.subs.get_subscriptions()
            assert "aiocqhttp:GroupMessage:10001" not in await plugin.runtime.storage.catalog.news_subscribers()
        finally:
            await plugin.terminate()

    asyncio.run(_run())


# ———————————————————— 7. All 10 LLM Tools: Cooldown, Timeout, Quota, Truthful Error, Uninit Guard ————————————————————


def test_ten_llm_tools_cooldown_timeout_quota_truthful_errors_and_uninit_guard(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        # Uninitialized runtime guard (bad config)
        bad_plugin = Cs2ResultsPlugin(Context(), {"cs2_morning_report_time": "99:99"})
        await bad_plugin.initialize()
        assert bad_plugin.runtime is None
        assert "尚未初始化" in await bad_plugin.query_cs2_events(_FakeEvent("赛事"))
        await bad_plugin.terminate()

        plugin = Cs2ResultsPlugin(
            Context(),
            {
                "cs2_command_cooldown": 0.0,
                "cs2_llm_tool_max_image_calls": 2,
                "cs2_news_enabled": False,
            },
            data_dir=tmp_path / "ldata",
        )
        await plugin.initialize()
        try:
            assert plugin.runtime is not None

            # Verify all 10 tool names exist
            tool_names = (
                "query_cs2_events",
                "query_cs2_schedule",
                "query_cs2_bracket",
                "query_cs2_news",
                "query_cs2_match_status",
                "query_cs2_ranking",
                "query_cs2_h2h",
                "query_cs2_player",
                "query_cs2_player_compare",
                "query_cs2_team",
            )
            for name in tool_names:
                assert callable(getattr(plugin, name, None)), f"Missing LLM tool: {name}"

            # Queue: failure -> text-only -> image #1 -> image #2 -> blocked by quota
            queue: list[CommandResult] = [
                CommandResult.error("HLTV 抓取失败", error_code="fetch_error"),
                CommandResult.text("未来 3 个月暂无顶级赛事"),
                CommandResult.image(FAKE_PNG, summary="卡片一"),
                CommandResult.image(FAKE_PNG, summary="卡片二"),
                CommandResult.image(FAKE_PNG, summary="不应发送"),
            ]

            async def fake_handle(ctx: CommandContext, raw: str) -> CommandResult:
                left = plugin.runtime.queries.check_cooldown(ctx)  # type: ignore[union-attr]
                if left > 0:
                    return CommandResult.error(f"请求有点密，请 {left} 秒后再试", error_code="rate_limited")
                return queue.pop(0)

            plugin.runtime.queries.handle_command = fake_handle  # type: ignore[method-assign]
            ev = _FakeEvent("查 CS2", group_id="30001", sender_id="40001")

            # Truthful error (never lies "已发送卡片") & does NOT burn image quota
            r1 = await plugin.query_cs2_events(ev, unused_extra=123)
            assert r1 == "HLTV 抓取失败" and "已发送" not in r1 and len(ev.sent) == 0

            # Text-only result does NOT burn image quota
            r2 = await plugin.query_cs2_schedule(ev, unused_extra=True)
            assert r2 == "未来 3 个月暂无顶级赛事" and len(ev.sent) == 0

            # Actual image sends #1 and #2 succeed; #3 hits max_image_calls=2
            r3 = await plugin.query_cs2_bracket(ev, event_name="IEM", extra="ok")
            assert r3 == "卡片一" and len(ev.sent) == 1
            r4 = await plugin.query_cs2_player_compare(ev, player1="ZywOo", player2="donk", extra="ok")
            assert r4 == "卡片二" and len(ev.sent) == 2
            r5 = await plugin.query_cs2_team(ev, team="Vitality", extra="ok")
            assert "上限" in r5 and len(ev.sent) == 2

            # Verify remaining tools tolerate **_kwargs cleanly on a fresh event
            ev_more = _FakeEvent("查", group_id="30002", sender_id="40002")
            queue[:] = [
                CommandResult.text("ok-news"),
                CommandResult.text("ok-status"),
                CommandResult.text("ok-rank"),
                CommandResult.text("ok-h2h"),
                CommandResult.text("ok-player"),
            ]
            assert await plugin.query_cs2_news(ev_more, extra=1) == "ok-news"
            assert await plugin.query_cs2_match_status(ev_more, team="FaZe", extra=1) == "ok-status"
            assert await plugin.query_cs2_ranking(ev_more, source="hltv", extra=1) == "ok-rank"
            assert await plugin.query_cs2_h2h(ev_more, team1="FaZe", team2="Spirit", extra=1) == "ok-h2h"
            assert await plugin.query_cs2_player(ev_more, player="s1mple", extra=1) == "ok-player"

            # Shared cooldown enforced between /cs2 command and LLM tools
            plugin.runtime.cfg.cs2_command_cooldown = 10.0
            queue.append(CommandResult.text("cmd-ok"))
            await plugin.cs2_command(_FakeEvent("/cs2 赛事", group_id="55555", sender_id="101"))
            cd_msg = await plugin.query_cs2_events(_FakeEvent("查赛事", group_id="55555", sender_id="102"))
            assert "请求有点密" in cd_msg

            # Outer timeout guard
            plugin.runtime.cfg.cs2_command_cooldown = 0.0
            old_timeout = astrbot_mod._LLM_TOOL_TIMEOUT_SECONDS
            astrbot_mod._LLM_TOOL_TIMEOUT_SECONDS = 0.05
            try:
                async def slow_handle(ctx: CommandContext, raw: str) -> CommandResult:
                    await asyncio.sleep(1.0)
                    return CommandResult.text("late")

                plugin.runtime.queries.handle_command = slow_handle  # type: ignore[method-assign]
                timeout_msg = await plugin.query_cs2_events(_FakeEvent("慢", group_id="66666"))
                assert "超时" in timeout_msg
            finally:
                astrbot_mod._LLM_TOOL_TIMEOUT_SECONDS = old_timeout
        finally:
            await plugin.terminate()

    asyncio.run(_run())


# ———————————————————— 8. Narrow Word-Boundary _matches_cs2_llm_intent ————————————————————


def test_narrow_cs2_llm_intent_matching() -> None:
    positives = (
        "帮我查一下 CS2 近期赛事",
        "HLTV 最新资讯",
        "看看 VRS 世界排名",
        "Vitality 和 Spirit 的 H2H",
        "发一下今天的晨报",
        "看看昨晚战报",
        "Vitality 和 NAVI 历史交手",
        "ZywOo 和 donk 六维雷达对比",
        "ZywOo 和 donk 谁更强",
        "查询 s1mple 最近 rating",
        "FaZe 战队赛程",
        "小蜜蜂今天有比赛吗",
        "绿龙和天禄战况",
        "载物数据怎么样",
        "IEM Cologne 赛程",
    )
    for query in positives:
        assert Cs2ResultsPlugin._matches_cs2_llm_intent(query), f"Should match: {query!r}"

    negatives = (
        "What is your ip address?",
        "Linux operating system tutorial",
        "Let me be frank with you",
        "The majority of users prefer dark mode",
        "怎么处理 pdf",
        "帮我处理这个 pdf 文件",
        "ip address 数据查询",
        "operating system 的排名对比",
        "frank 的数据怎么样",
        "majority vote 谁更强",
        "今天天气怎么样",
        "苹果和华为谁更强",
    )
    for query in negatives:
        assert not Cs2ResultsPlugin._matches_cs2_llm_intent(query), f"False positive: {query!r}"


# ———————————————————— 9. PluginRuntime Clean Reload, _spawn_background._done & _run_daily ————————————————————


def test_runtime_clean_reload_stdlib_logging_and_daily_anti_double_fire(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1) start -> stop -> reload with zero leaked tasks/globals
        rt1 = _make_runtime(tmp_path, cs2_subscribed_groups=[10001])
        await rt1.start()
        assert rt1.started and not rt1.closed
        assert len(rt1.background_tasks) >= 5

        # _spawn_background._done uses stdlib logger.error(..., exc_info=exc), never logger.opt
        captured: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record)

        rt_logger = logging.getLogger("cs2_results.runtime")
        handler = _Capture()
        rt_logger.addHandler(handler)
        try:
            async def boom() -> None:
                raise ValueError("bg-boom-test")

            task = rt1.spawn_background(boom(), "boom-unit")
            await asyncio.sleep(0.05)
            assert task.done()
            assert any(r.exc_info and "bg-boom-test" in str(r.exc_info[1]) for r in captured)
        finally:
            rt_logger.removeHandler(handler)

        await rt1.stop()
        assert rt1.closed and not rt1.started
        assert len(rt1.background_tasks) == 0

        # Reload cleanly on the exact same data directory
        rt2 = _make_runtime(tmp_path, cs2_subscribed_groups=[10001])
        await rt2.start()
        assert await rt2.storage.subs.get_subscriptions() == {10001}
        await rt2.stop()
        assert rt2.closed and len(rt2.background_tasks) == 0

        # 2) _run_daily anti-double-fire & safe HH:MM parsing
        assert parse_daily_hhmm("09:15") == (9, 15)
        assert parse_daily_hhmm("25:99", default=(8, 30)) == (8, 30)

        t_hit = datetime(2026, 12, 20, 8, 30, 0, 0, tzinfo=CN_TZ)
        assert next_daily_run_at(t_hit, 8, 30) == datetime(2026, 12, 21, 8, 30, 0, 0, tzinfo=CN_TZ)
        t_subms_early = datetime(2026, 12, 20, 8, 29, 59, 999500, tzinfo=CN_TZ)
        assert next_daily_run_at(t_subms_early, 8, 30, last_run_date=t_hit.date()) == datetime(
            2026, 12, 21, 8, 30, 0, 0, tzinfo=CN_TZ
        )

        fires = 0
        stop_ev = asyncio.Event()
        ticks = iter(
            [
                datetime(2026, 12, 20, 8, 29, 59, 999000, tzinfo=CN_TZ),
                datetime(2026, 12, 20, 8, 30, 0, 100, tzinfo=CN_TZ),
                datetime(2026, 12, 20, 8, 30, 0, 200, tzinfo=CN_TZ),
            ]
        )
        last_tick = datetime(2026, 12, 20, 8, 30, 0, 200, tzinfo=CN_TZ)

        def fake_clock() -> datetime:
            nonlocal last_tick
            try:
                last_tick = next(ticks)
            except StopIteration:
                pass
            return last_tick

        async def daily_job() -> None:
            nonlocal fires
            fires += 1
            stop_ev.set()

        await asyncio.wait_for(
            _run_daily(daily_job, hour=8, minute=30, name="daily-test", stop_event=stop_ev, clock=fake_clock),
            timeout=2.0,
        )
        assert fires == 1

    asyncio.run(_run())
