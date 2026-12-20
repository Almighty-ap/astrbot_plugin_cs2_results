"""Comprehensive tests for core/rendering (engine, cache, theme, and all 15 cards)."""

from __future__ import annotations

import asyncio
import sys
import types
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from core.config import Config
from core.domain.errors import RenderError
from core.domain.models import (
    Bracket,
    BracketMatch,
    BracketRound,
    EventFinaleData,
    EventSchedule,
    EventSummary,
    FinalePlacement,
    FinalePlayerAward,
    FinishedMatch,
    GroupStanding,
    H2HMatch,
    H2HResult,
    LineupTeam,
    MajorStageRecapData,
    MajorStageTeamRow,
    MapResult,
    MatchDetail,
    NewsItem,
    PlayerProfile,
    PlayerRecentMatch,
    PlayerStat,
    RankingEntry,
    ScheduledMatch,
    SwissColumn,
    SwissGroup,
    SwissRecord,
    TeamProfile,
    TeamRecentMatch,
    TeamRef,
    TeamRosterPlayer,
    TranslatedNews,
    VrsCell,
    VrsMatchForecast,
    VrsRow,
)
from core.rendering import (
    BASE_CSS,
    PNG_MAGIC,
    CardRenderer,
    PngCache,
    RawHtml,
    abort_non_local,
    build_event_finale_html,
    build_event_schedule_html,
    build_events_html,
    build_h2h_html,
    build_help_html,
    build_major_stage_recap_html,
    build_map_card_html,
    build_match_start_html,
    build_morning_report_html,
    build_news_html,
    build_player_compare_html,
    build_player_profile_html,
    build_ranking_html,
    build_schedule_html,
    build_team_profile_html,
    card_shell,
    delta_pill,
    esc,
    esc_text,
    image_data_uri,
    is_allowed_render_url,
    make_cache_key,
    normalize_html_for_cache,
    render_event_finale_card,
    render_event_schedule_card,
    render_events_card,
    render_h2h_card,
    render_help_card,
    render_major_stage_recap_card,
    render_map_card,
    render_match_start_card,
    render_morning_report_card,
    render_news_card,
    render_player_compare_card,
    render_player_profile_card,
    render_ranking_card,
    render_schedule_card,
    render_team_profile_card,
    resolve_viewport_width,
    safe_url,
    strip_inline_fonts,
    team_logo_img,
    validate_png_bytes,
)
from core.rendering.engine import _read_render_result

XSS = '<script>alert("xss")</script>'
XSS_IMG = '<img src=x onerror=alert(1)>'
XSS_ATTR = '" onmouseover="alert(1)'
FAKE_PNG = PNG_MAGIC + b"\x00\x00\x00\rIHDRFAKEPNG"


# ── Shared test helpers ─────────────────────────────────────────────────────
class _XssAuditParser(HTMLParser):
    """DOM-level audit confirming zero active script tags, event attrs, or unsafe URIs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if lower_tag in ("script", "iframe", "object", "embed"):
            self.violations.append(f"forbidden tag <{lower_tag}>")
        for key, value in attrs:
            k = (key or "").lower()
            v = (value or "").strip().lower()
            if k.startswith("on"):
                self.violations.append(f"event handler attr {k} on <{lower_tag}>")
            if k in ("src", "href", "action", "formaction") and v.startswith(
                ("javascript:", "vbscript:", "data:text/html")
            ):
                self.violations.append(f"unsafe {k}={v[:40]!r} on <{lower_tag}>")


def _assert_xss_safe(html: str, *, label: str = "card") -> None:
    parser = _XssAuditParser()
    parser.feed(html)
    assert not parser.violations, f"{label} XSS violations: {parser.violations}"
    lower = html.lower()
    assert "<script>" not in lower, f"{label} leaked raw <script>"
    assert "<img src=x" not in lower, f"{label} leaked raw <img> payload"
    assert '" onmouseover="' not in lower, f"{label} leaked raw attribute breakout"


class _FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = types.SimpleNamespace(url=url)
        self.continued = False
        self.aborted_reason: str | None = None

    async def continue_(self) -> None:
        self.continued = True

    async def abort(self, reason: str = "failed") -> None:
        self.aborted_reason = reason


class _FakePage:
    def __init__(
        self,
        *,
        payload: bytes = FAKE_PNG,
        delay: float = 0.0,
        captured_html: list[str] | None = None,
    ) -> None:
        self._payload = payload
        self._delay = delay
        self._captured_html = captured_html

    async def set_content(self, html: str, *, wait_until: str = "load") -> None:
        assert wait_until == "load"
        if self._captured_html is not None:
            self._captured_html.append(html)
        if self._delay > 0:
            await asyncio.sleep(self._delay)

    async def screenshot(self, *, full_page: bool = True, type: str = "png") -> bytes:
        assert full_page is True and type == "png"
        return self._payload


class _FakeContext:
    def __init__(
        self,
        *,
        payload: bytes = FAKE_PNG,
        delay: float = 0.0,
        routes: list[tuple[str, Any]],
        captured_html: list[str] | None = None,
    ) -> None:
        self._payload = payload
        self._delay = delay
        self._routes = routes
        self._captured_html = captured_html
        self.closed = False

    async def route(self, pattern: str, handler: Any) -> None:
        self._routes.append((pattern, handler))

    async def new_page(self) -> _FakePage:
        return _FakePage(
            payload=self._payload,
            delay=self._delay,
            captured_html=self._captured_html,
        )

    async def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, *, payload: bytes = FAKE_PNG, delay: float = 0.0) -> None:
        self._payload = payload
        self._delay = delay
        self.connected = True
        self.closed_count = 0
        self.context_kwargs: list[dict[str, Any]] = []
        self.contexts: list[_FakeContext] = []
        self.routes: list[tuple[str, Any]] = []
        self.captured_html: list[str] = []

    def is_connected(self) -> bool:
        return self.connected

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        self.context_kwargs.append(kwargs)
        ctx = _FakeContext(
            payload=self._payload,
            delay=self._delay,
            routes=self.routes,
            captured_html=self.captured_html,
        )
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        self.connected = False
        self.closed_count += 1


def _attach_fake_browser(
    renderer: CardRenderer,
    browser: _FakeBrowser,
    *,
    backend_name: str = "playwright",
) -> None:
    renderer._browser = browser
    renderer._active_backend = backend_name


# ── CardRenderer security, timeout, fallback, validation & lifecycle tests ──
def test_card_renderer_security_context_and_route_filtering() -> None:
    async def _run() -> None:
        browser = _FakeBrowser()
        renderer = CardRenderer(idle_timeout=0.0, settle_ms=0)
        _attach_fake_browser(renderer, browser)

        html = card_shell("Security Test", RawHtml("<p>ok</p>"), min_width=920)
        png = await renderer.render(html)
        assert png == FAKE_PNG
        assert len(browser.context_kwargs) == 1

        ctx_opts = browser.context_kwargs[0]
        assert ctx_opts["java_script_enabled"] is False
        assert ctx_opts["offline"] is True
        assert ctx_opts["viewport"]["width"] == 1080
        assert browser.routes == [("**/*", abort_non_local)]
        assert browser.contexts[0].closed is True

        # Route handler allowlist / SSRF denylist checks
        for allowed in (
            "about:blank",
            "data:image/png;base64,iVBORw0KGgo=",
            "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
            "data:font/ttf;base64,AAAA",
            "data:application/font-woff;base64,AAAA",
            "data:text/css;base64,LmF7fQ==",
        ):
            assert is_allowed_render_url(allowed), f"expected allowed: {allowed}"
            route = _FakeRoute(allowed)
            await abort_non_local(route)
            assert route.continued is True and route.aborted_reason is None

        for blocked in (
            "http://127.0.0.1:6185/api",
            "http://localhost:6099/send",
            "http://[::1]:8080/",
            "http://169.254.169.254/latest/meta-data/",
            "https://www.hltv.org/img/logo.png",
            "file:///etc/passwd",
            "data:text/html,<script>alert(1)</script>",
            "ws://127.0.0.1:8080/ws",
            "ftp://example.com/file",
        ):
            assert not is_allowed_render_url(blocked), f"expected blocked: {blocked}"
            route = _FakeRoute(blocked)
            await abort_non_local(route)
            assert route.continued is False and route.aborted_reason == "blockedbyclient"

        await renderer.shutdown()

    asyncio.run(_run())


def test_card_renderer_outer_timeout_and_slim_t2i_fallback() -> None:
    async def _run() -> None:
        t2i_payloads: list[str] = []
        t2i_png = PNG_MAGIC + b"REMOTE_T2I_PNG"

        async def fake_t2i(slim_html: str) -> bytes:
            t2i_payloads.append(slim_html)
            return t2i_png

        renderer = CardRenderer(idle_timeout=0.0, settle_ms=0, t2i_fallback=fake_t2i)
        full_html = card_shell(
            "Font Strip Check",
            RawHtml("<div class='panel'>body</div>"),
            when_text="2026-12-20 08:30",
        )
        assert "data:font/ttf;base64," in full_html
        slim_preview = strip_inline_fonts(full_html)
        assert "data:font/ttf" not in slim_preview
        assert len(full_html) - len(slim_preview) > 100_000
        assert ".card" in slim_preview

        # Case 1: in-flight screenshot exceeds outer timeout -> falls back to slim T2I
        slow_browser = _FakeBrowser(delay=2.0)
        _attach_fake_browser(renderer, slow_browser)
        out1 = await renderer.render(full_html, use_cache=False, timeout=0.08)
        assert out1 == t2i_png
        assert len(t2i_payloads) == 1
        assert "data:font/ttf" not in t2i_payloads[0]
        assert slow_browser.closed_count == 1  # wedged browser was reset cleanly

        # Case 2: second caller blocked waiting for _render_lock respects outer timeout
        blocking_browser = _FakeBrowser(delay=2.0)
        _attach_fake_browser(renderer, blocking_browser)
        holder = asyncio.create_task(renderer.render(full_html, use_cache=False, timeout=3.0))
        await asyncio.sleep(0.03)
        out2 = await renderer.render(
            card_shell("Waiter", RawHtml("<p>second</p>")),
            use_cache=False,
            timeout=0.08,
        )
        assert out2 == t2i_png
        assert len(t2i_payloads) == 2
        assert "data:font/ttf" not in t2i_payloads[1]
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)

        await renderer.shutdown()

    asyncio.run(_run())


def test_card_renderer_png_magic_validation_and_result_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert validate_png_bytes(FAKE_PNG) == FAKE_PNG
    with pytest.raises(RenderError, match="non-PNG"):
        validate_png_bytes(b"<html>error</html>", source="unit")

    async def _run() -> None:
        # Local non-PNG payload triggers RenderError (and T2I fallback when bound)
        bad_browser = _FakeBrowser(payload=b"<html>not a png</html>")
        r_no_fallback = CardRenderer(idle_timeout=0.0, settle_ms=0)
        _attach_fake_browser(r_no_fallback, bad_browser)
        with pytest.raises(RenderError, match="non-PNG"):
            await r_no_fallback.render("<div>x</div>")
        await r_no_fallback.shutdown()

        # T2I returning non-PNG raises RenderError
        async def bad_t2i(_html: str) -> bytes:
            return b"JFIF_NOT_PNG"

        r_bad_t2i = CardRenderer(backend="t2i", t2i_fallback=bad_t2i)
        with pytest.raises(RenderError, match="non-PNG"):
            await r_bad_t2i.render("<div>x</div>")
        await r_bad_t2i.shutdown()

        # _read_render_result handles Path, local path str, file:// URI, and HTTP URL with ClientTimeout(total=30)
        png_file = tmp_path / "card.png"
        png_file.write_bytes(FAKE_PNG)
        assert await _read_render_result(png_file) == FAKE_PNG
        assert await _read_render_result(str(png_file)) == FAKE_PNG
        assert await _read_render_result(png_file.as_uri()) == FAKE_PNG

        seen_timeouts: list[Any] = []

        class _FakeClientTimeout:
            def __init__(self, *, total: float | None = None) -> None:
                self.total = total

        class _FakeResponse:
            async def __aenter__(self) -> _FakeResponse:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            def raise_for_status(self) -> None:
                return None

            async def read(self) -> bytes:
                return FAKE_PNG

        class _FakeSession:
            def __init__(self, *, timeout: Any = None) -> None:
                seen_timeouts.append(timeout)

            async def __aenter__(self) -> _FakeSession:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            def get(self, url: str, *, timeout: Any = None) -> _FakeResponse:
                assert url == "https://t2i.example/out.png"
                seen_timeouts.append(timeout)
                return _FakeResponse()

        fake_aiohttp = types.ModuleType("aiohttp")
        fake_aiohttp.ClientTimeout = _FakeClientTimeout  # type: ignore[attr-defined]
        fake_aiohttp.ClientSession = _FakeSession  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

        assert await _read_render_result("https://t2i.example/out.png") == FAKE_PNG
        assert len(seen_timeouts) == 2
        assert all(isinstance(t, _FakeClientTimeout) and t.total == 30.0 for t in seen_timeouts)

    asyncio.run(_run())


def test_card_renderer_idle_watchdog_and_shutdown() -> None:
    async def _run() -> None:
        cfg = Config(cs2_render_idle_timeout=45)
        from_cfg = CardRenderer.from_config(cfg)
        assert from_cfg.idle_timeout == 45.0
        await from_cfg.shutdown()

        browser = _FakeBrowser()
        renderer = CardRenderer(idle_timeout=0.08, settle_ms=0)
        _attach_fake_browser(renderer, browser)

        png = await renderer.render("<div>idle watchdog</div>")
        assert png == FAKE_PNG
        assert renderer.is_browser_running is True
        snap = renderer.status_snapshot()
        assert snap["local_renders"] == 1
        assert snap["browser_running"] is True

        await asyncio.sleep(0.22)
        assert renderer.is_browser_running is False
        assert browser.closed_count == 1

        # Shutdown cancels watchdog, closes active browser, and blocks new renders
        browser2 = _FakeBrowser()
        _attach_fake_browser(renderer, browser2)
        renderer._touch_activity()
        await renderer.shutdown()
        assert renderer.is_browser_running is False
        assert browser2.closed_count == 1
        with pytest.raises(RenderError, match="shutting down"):
            await renderer.render("<div>after shutdown</div>")

    asyncio.run(_run())


# ── PngCache & cache-key normalization tests ────────────────────────────────
def test_png_cache_true_lru_bytes_entries_and_ttl_sweep() -> None:
    now = [1000.0]
    cache = PngCache(max_entries=3, max_bytes=100, ttl=60.0, clock=lambda: now[0])

    assert cache.put("k1", b"a" * 40) is True
    assert cache.put("k2", b"b" * 40) is True
    assert cache.total_bytes == 80

    # Access k1 -> moves k1 to MRU; k2 becomes LRU
    assert cache.get("k1") == b"a" * 40

    # Inserting 40B exceeds max_bytes=100 -> must evict LRU (k2), preserving k1
    assert cache.put("k3", b"c" * 40) is True
    assert cache.get("k2") is None
    assert cache.get("k1") == b"a" * 40
    assert cache.get("k3") == b"c" * 40
    assert cache.total_bytes == 80

    # Enforce max_entries=3 with small entries
    cache2 = PngCache(max_entries=2, max_bytes=1024, ttl=60.0, clock=lambda: now[0])
    assert cache2.put("e1", b"11")
    assert cache2.put("e2", b"22")
    assert cache2.get("e1") == b"11"  # e1 MRU, e2 LRU
    assert cache2.put("e3", b"33")
    assert cache2.get("e2") is None
    assert len(cache2) == 2

    # Oversize single entry rejected without corrupting total_bytes
    assert cache.put("giant", b"z" * 101) is False
    assert cache.total_bytes == 80

    # TTL expiration & sweep
    now[0] = 1061.0
    assert cache.sweep() == 2
    assert len(cache) == 0 and cache.total_bytes == 0
    stats = cache.stats()
    assert stats["hits"] >= 3 and stats["evictions"] >= 1


def test_cache_key_normalizes_volatile_when_text() -> None:
    html_t1 = card_shell(
        "Match",
        RawHtml("<div class='panel'>Vitality 2-1 Spirit</div>"),
        when_text="2026-12-20 08:30",
        min_width=920,
    )
    html_t2 = card_shell(
        "Match",
        RawHtml("<div class='panel'>Vitality 2-1 Spirit</div>"),
        when_text="2026-12-20 08:37",
        min_width=920,
    )
    html_diff = card_shell(
        "Match",
        RawHtml("<div class='panel'>Vitality 2-0 Spirit</div>"),
        when_text="2026-12-20 08:37",
        min_width=920,
    )

    assert normalize_html_for_cache(html_t1) == normalize_html_for_cache(html_t2)
    assert make_cache_key(html_t1, viewport_width=1080, dpr=2.0) == make_cache_key(
        html_t2, viewport_width=1080, dpr=2.0
    )
    assert make_cache_key(html_t1, viewport_width=1080, dpr=2.0) != make_cache_key(
        html_diff, viewport_width=1080, dpr=2.0
    )

    # Legacy footer timestamp fallback (without data-cs2-volatile)
    legacy_a = "<div>body 19:30</div><footer>2026-12-20 08:30 · HLTV</footer>"
    legacy_b = "<div>body 19:30</div><footer>2026-12-20 08:31 · HLTV</footer>"
    assert normalize_html_for_cache(legacy_a) == normalize_html_for_cache(legacy_b)

    # End-to-end cache hit inside CardRenderer across changing when_text
    async def _run() -> None:
        browser = _FakeBrowser()
        renderer = CardRenderer(idle_timeout=0.0, settle_ms=0)
        _attach_fake_browser(renderer, browser)
        p1 = await renderer.render(html_t1)
        p2 = await renderer.render(html_t2)
        assert p1 == FAKE_PNG and p2 == FAKE_PNG
        assert len(browser.context_kwargs) == 1  # second call hit LRU cache
        await renderer.shutdown()

    asyncio.run(_run())


# ── Viewport auto-sizing tests (ranking & wide brackets) ────────────────────
def test_resolve_viewport_width_for_ranking_swiss_and_gsl() -> None:
    assert resolve_viewport_width("<div>plain</div>") == 1080
    assert resolve_viewport_width("<div>wide</div>", min_width=1060) == 1200
    assert resolve_viewport_width("<div>ultra</div>", min_width=1200) == 1340

    # Wide ranking card (1060px -> 1200px viewport)
    entries = [
        RankingEntry(rank=i, name=f"Team {i}", points=1000 - i * 10, region="EU", rank_change="+1")
        for i in range(1, 11)
    ]
    ranking_html = build_ranking_html(entries, "2026-12-20 09:00", source="vrs")
    assert 'data-min-width="1060"' in ranking_html
    assert resolve_viewport_width(ranking_html) == 1200

    # 5-column Swiss bracket -> wide viewport (>= 1340px, no horizontal clipping)
    swiss_cols = [
        SwissColumn(
            status="finished" if idx < 4 else "active",
            records=[
                SwissRecord(
                    record=f"{idx}:0",
                    matchups=[
                        BracketMatch(
                            match_id=f"m{idx}",
                            team1=TeamRef(name=f"Alpha{idx}"),
                            team2=TeamRef(name=f"Beta{idx}"),
                            score1=2,
                            score2=0,
                            winner="team1",
                            finished=True,
                        )
                    ],
                )
            ],
        )
        for idx in range(5)
    ]
    swiss_sched = EventSchedule(
        event_id="9001",
        name="Major Opening Stage",
        status="live",
        swiss=SwissGroup(columns=swiss_cols, name="Swiss Stage"),
    )
    swiss_html = build_event_schedule_html(swiss_sched, "2026-12-20 09:00")
    assert resolve_viewport_width(swiss_html) >= 1340

    # 2x2 GSL group stage brackets -> wide viewport (>= 1220px)
    def _gsl_group(label: str) -> Bracket:
        m = BracketMatch(
            match_id=f"g{label}1",
            team1=TeamRef(name=f"{label}1"),
            team2=TeamRef(name=f"{label}2"),
            score1=2,
            score2=1,
            winner="team1",
            finished=True,
        )
        return Bracket(
            kind="double",
            name=f"Group {label}",
            upper=[BracketRound(name="Upper SF", matchups=[m]), BracketRound(name="Upper Final", matchups=[m])],
            lower=[BracketRound(name="Lower Final", matchups=[m])],
        )

    gsl_sched = EventSchedule(
        event_id="9002",
        name="IEM Katowice Group Stage",
        status="live",
        brackets=[_gsl_group("A"), _gsl_group("B")],
    )
    gsl_html = build_event_schedule_html(gsl_sched, "2026-12-20 09:00")
    assert resolve_viewport_width(gsl_html) >= 1220


# ── Theme primitive edge checks ─────────────────────────────────────────────
def test_theme_escaping_and_safe_url_primitives() -> None:
    assert esc(XSS) == "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;"
    assert esc(RawHtml("<b>trusted</b>")) == "<b>trusted</b>"
    assert esc_text(RawHtml("<b>forced</b>")) == "&lt;b&gt;forced&lt;/b&gt;"
    assert safe_url("javascript:alert(1)") == ""
    assert safe_url("data:text/html,<script>1</script>") == ""
    assert safe_url("https://user:pass@hltv.org/a.png") == ""
    assert safe_url("https://www.hltv.org/matches/1/a") == "https://www.hltv.org/matches/1/a"
    assert safe_url(image_data_uri(FAKE_PNG)) != ""
    assert "badge-circle" in team_logo_img("javascript:alert(1)", "Vitality")
    assert "↑3" in delta_pill("+3") and "↓2" in delta_pill(-2) and "NEW" in delta_pill("NEW")
    assert "{{" not in BASE_CSS and "}}" not in BASE_CSS and "{%" not in BASE_CSS


# ── All 15 cards: XSS escaping, feature checks & async render_* wrappers ────
def _sample_match_detail() -> MatchDetail:
    p1 = PlayerStat(nick=f"ZywOo{XSS}", rating=1.42, kills=24, deaths=11, player_id="11893")
    p2 = PlayerStat(nick="adreN", rating=0.95, kills=12, deaths=18, player_id="7433")
    p3 = PlayerStat(nick=f"donk{XSS_IMG}", rating=1.31, kills=21, deaths=14, player_id="21167")
    m1 = MapResult(
        name=f"Mirage{XSS}",
        mapstatsid="180001",
        team1_score=13,
        team2_score=9,
        winner="team1",
        halves=f"(8:4; 5:5){XSS}",
        finished=True,
        team1_players=[p1, p2],
        team2_players=[p3],
        picked_by="team1",
    )
    m2 = MapResult(
        name="Nuke",
        mapstatsid="180002",
        team1_score=13,
        team2_score=10,
        winner="team1",
        halves="(7:5; 6:5)",
        finished=True,
        team1_players=[p1],
        team2_players=[p3],
        picked_by="team2",
    )
    vrs = VrsMatchForecast(
        settled=True,
        rows=[
            VrsRow(
                name=f"Vitality{XSS}",
                current=VrsCell(points="1920pt", rank=1),
                win=VrsCell(points="+24pt", rank=1, rank_delta=0, trend="rising"),
            ),
            VrsRow(
                name=f"Spirit{XSS_IMG}",
                current=VrsCell(points="1880pt", rank=2),
                win=VrsCell(points="-24pt", rank=2, rank_delta=-1, trend="falling"),
            ),
        ],
    )
    return MatchDetail(
        match_id="2379999",
        url="https://www.hltv.org/matches/2379999/vitality-vs-spirit",
        event_name=f"IEM Katowice{XSS}",
        event_id="8001",
        stage=f"Grand Final{XSS_ATTR}",
        best_of=3,
        is_lan=True,
        team1=f"Vitality{XSS}",
        team2=f"Spirit{XSS_IMG}",
        maps=[m1, m2],
        vrs=vrs,
        start_unix=1_766_200_000_000,
        countdown=f"15m{XSS}",
        lineups=[
            LineupTeam(name=f"Vitality{XSS}", ordinal=1, players=[("11893", f"ZywOo{XSS}"), ("7433", "adreN")], rank=1),
            LineupTeam(name=f"Spirit{XSS_IMG}", ordinal=2, players=[("21167", f"donk{XSS_IMG}")], rank=2),
        ],
    )


def test_cards_match_and_schedule_family_xss_and_render() -> None:
    match = _sample_match_detail()
    vrs_map = {match.team1: 1, match.team2: 2, "Vitality": 1, "Spirit": 2}

    # 1. Map card
    map_html = build_map_card_html(match, 0, "2026-12-20 10:00", vrs=vrs_map)
    _assert_xss_safe(map_html, label="map_card")
    assert "24-11" in map_html
    assert 'data-cs2-volatile="when"' in map_html

    # 2. Match start card
    start_html = build_match_start_html(match, "2026-12-20 10:00", vrs=vrs_map)
    _assert_xss_safe(start_html, label="match_start_card")
    assert "Vitality" in start_html

    # 3. Events card
    events = [
        EventSummary(
            event_id="8001",
            name=f"Major 2026{XSS}",
            start_unix=1_766_200_000_000,
            end_unix=1_766_600_000_000,
            teams=f"24{XSS}",
            prize=f"$1,250,000{XSS_IMG}",
            location=f"Cologne{XSS_ATTR}",
            featured=True,
            status="upcoming",
        )
    ]
    events_html = build_events_html(events, "2026-12-20 10:00")
    _assert_xss_safe(events_html, label="events_card")
    assert "Major 2026" in events_html

    # 4. Schedule card (explicitly tests XSS in m.best_of + recap)
    sched_matches = [
        ScheduledMatch(
            match_id="1001",
            event_name=f"BLAST Bounty{XSS}",
            team1=f"Vitality{XSS}",
            team2=f"MOUZ{XSS_IMG}",
            start_unix=1_766_200_000_000,
            best_of=f"bo3{XSS}",
            status="upcoming",
        ),
        ScheduledMatch(
            match_id="1002",
            event_name=f"BLAST Bounty{XSS}",
            team1="NAVI",
            team2="FaZe",
            start_unix=0,
            best_of=f"bo5{XSS_IMG}",
            status="live",
            score1=1,
            score2=1,
        ),
    ]
    recap_matches = [
        ScheduledMatch(
            match_id="1000",
            event_name="BLAST Bounty",
            team1="Spirit",
            team2="G2",
            start_unix=1_766_150_000_000,
            best_of=f"bo3{XSS}",
            status="finished",
            score1=2,
            score2=0,
            winner="team1",
        )
    ]
    sched_html = build_schedule_html(
        sched_matches,
        "2026-12-20 10:00",
        title=f"今日赛程{XSS}",
        recap=recap_matches,
        vrs=vrs_map,
    )
    _assert_xss_safe(sched_html, label="schedule_card")
    assert "&lt;script&gt;" in sched_html

    # 5. Event schedule card (Swiss + Playoffs + Group standings)
    ev_sched = EventSchedule(
        event_id="8001",
        name=f"IEM Katowice{XSS}",
        date_text=f"Dec 20-28{XSS}",
        prize=f"$1,000,000{XSS_IMG}",
        location=f"Poland{XSS_ATTR}",
        status="live",
        brackets=[
            Bracket(
                kind="single",
                name=f"Playoffs{XSS}",
                upper=[
                    BracketRound(
                        name=f"Grand Final{XSS}",
                        stage="grandfinal",
                        matchups=[
                            BracketMatch(
                                match_id="99",
                                team1=TeamRef(name=f"Vitality{XSS}"),
                                team2=TeamRef(name=f"Spirit{XSS_IMG}"),
                                score1=3,
                                score2=1,
                                winner="team1",
                                finished=True,
                            )
                        ],
                    )
                ],
            )
        ],
        groups=[
            GroupStanding(
                name=f"Group A{XSS}",
                header=["W", "L"],
                rows=[{"rank": "1", "name": f"Vitality{XSS}", "cells": ["3", "0"]}],
            )
        ],
    )
    ev_sched_html = build_event_schedule_html(ev_sched, "2026-12-20 10:00", vrs=vrs_map)
    _assert_xss_safe(ev_sched_html, label="event_schedule_card")

    # 6. Major stage recap card
    recap_data = MajorStageRecapData(
        event_id="8800",
        event_name=f"Budapest Major{XSS}",
        stage_label=f"Stage 1{XSS}",
        next_stage_label=f"Stage 2{XSS_IMG}",
        stage_completed=True,
        advanced=[
            MajorStageTeamRow(team_name=f"Vitality{XSS}", record="3-0", outcome="advanced"),
            MajorStageTeamRow(team_name="Spirit", record="3-1", outcome="advanced"),
            MajorStageTeamRow(team_name="MOUZ", record="3-2", outcome="advanced"),
        ],
        eliminated=[
            MajorStageTeamRow(team_name=f"Complexity{XSS_IMG}", record="2-3", outcome="eliminated"),
            MajorStageTeamRow(team_name="paiN", record="1-3", outcome="eliminated"),
            MajorStageTeamRow(team_name="Legacy", record="0-3", outcome="eliminated"),
        ],
    )
    recap_html = build_major_stage_recap_html(recap_data, "2026-12-20 10:00", vrs=vrs_map)
    _assert_xss_safe(recap_html, label="major_stage_recap_card")

    # Async render_* wrappers for all 6 cards in match/schedule family
    async def _run_wrappers() -> None:
        browser = _FakeBrowser()
        renderer = CardRenderer(idle_timeout=0.0, settle_ms=0)
        _attach_fake_browser(renderer, browser)
        assert await render_map_card(renderer, match, 0, "2026-12-20 10:00", vrs=vrs_map) == FAKE_PNG
        assert await render_match_start_card(renderer, match, "2026-12-20 10:00", vrs=vrs_map) == FAKE_PNG
        assert await render_events_card(renderer, events, "2026-12-20 10:00") == FAKE_PNG
        assert await render_schedule_card(renderer, sched_matches, "2026-12-20 10:00", recap=recap_matches) == FAKE_PNG
        assert await render_event_schedule_card(renderer, ev_sched, "2026-12-20 10:00", vrs=vrs_map) == FAKE_PNG
        assert await render_major_stage_recap_card(renderer, recap_data, "2026-12-20 10:00", vrs=vrs_map) == FAKE_PNG
        await renderer.shutdown()

    asyncio.run(_run_wrappers())


def test_cards_profile_family_xss_and_render() -> None:
    # 7. Player profile card (including NA adreN major_wins=0 collision guard)
    adren = PlayerProfile(
        player_id="7433",
        nick="adreN",
        realname=f"Eric Hoag{XSS}",
        age_text="35",
        country=f"USA{XSS}",
        team=f"Liquid{XSS_IMG}",
        rating=1.08,
        rating_version="Rating 3.0",
        round_swing=1.45,
        kd=1.12,
        adr=76.5,
        kast=72.4,
        kpr=0.71,
        dpr=0.63,
        maps=42,
        major_wins=0,
        role_stats=[
            ("Firepower", 78),
            ("Entrying", 65),
            ("Trading", 72),
            ("Opening", 68),
            ("Clutching", 81),
            ("Sniping", 40),
            ("Round swing", 55),
        ],
        recent_matches=[
            PlayerRecentMatch(
                opponent=f"G2{XSS}",
                score="2-1",
                result="win",
                event=f"ESL Pro League{XSS_IMG}",
                date="2026-12-18",
                rating=1.24,
            )
        ],
    )
    zywoo = PlayerProfile(
        player_id="11893",
        nick=f"ZywOo{XSS}",
        realname="Mathieu Herbaut",
        team="Vitality",
        rating=1.38,
        rating_version="Rating 3.0",
        round_swing=4.12,
        kd=1.45,
        adr=91.2,
        kast=78.0,
        maps=60,
        major_wins=2,
        role_stats=[
            ("Firepower", 98),
            ("Entrying", 82),
            ("Trading", 85),
            ("Opening", 92),
            ("Closing", 94),
            ("Sniping", 99),
        ],
    )
    prof_html = build_player_profile_html(adren, "2026-12-20 10:00", avatar=FAKE_PNG)
    _assert_xss_safe(prof_html, label="player_profile_card")
    assert "Rating 3.0" in prof_html
    assert "+1.45%" in prof_html
    assert 'class="stars-wrap' not in prof_html  # NA adreN major_wins=0 must NOT get Major star
    zywoo_html = build_player_profile_html(zywoo, "2026-12-20 10:00")
    _assert_xss_safe(zywoo_html, label="player_profile_zywoo")
    assert 'class="stars-wrap' in zywoo_html

    # 8. Player compare card (radar SVG + 2 players)
    cmp_html = build_player_compare_html([zywoo, adren], "2026-12-20 10:00", avatars=[FAKE_PNG, None])
    _assert_xss_safe(cmp_html, label="player_compare_card")
    assert "<svg" in cmp_html

    # 9. Team profile card
    team = TeamProfile(
        team_id="9565",
        name=f"Vitality{XSS}",
        country=f"Europe{XSS}",
        world_rank=1,
        vrs_rank=1,
        region="EU",
        coach=f"XTQZZZ{XSS_IMG}",
        win_rate="78%",
        win_streak="6",
        average_age=25.4,
        roster=[
            TeamRosterPlayer(player_id="11893", nick=f"ZywOo{XSS}", status="starter", rating=1.38),
            TeamRosterPlayer(player_id="7433", nick="adreN", status="starter", rating=1.01),
        ],
        recent_results=[
            TeamRecentMatch(
                opponent=f"Spirit{XSS_IMG}",
                score="2-1",
                result="win",
                event=f"BLAST{XSS}",
                date="2026-12-19",
            )
        ],
    )
    team_html = build_team_profile_html(team, "2026-12-20 10:00")
    _assert_xss_safe(team_html, label="team_profile_card")

    # 10. Ranking card (both VRS and HLTV)
    rankings = [
        RankingEntry(
            rank=1,
            name=f"Vitality{XSS}",
            points=1980,
            region="EU",
            players=[("11893", f"ZywOo{XSS}")],
            rank_change="+2",
            country=f"FR{XSS}",
            source="vrs",
        ),
        RankingEntry(
            rank=2,
            name=f"Spirit{XSS_IMG}",
            points=1920,
            region="EU",
            players=[("21167", "donk")],
            rank_change="-1",
            country="RU",
            source="vrs",
        ),
        RankingEntry(
            rank=3,
            name="MOUZ",
            points=1810,
            region="EU",
            rank_change="NEW",
            source="vrs",
        ),
    ]
    vrs_rank_html = build_ranking_html(
        rankings, "2026-12-20 10:00", source="vrs", total_teams=336, snapshot="2026-12-19"
    )
    hltv_rank_html = build_ranking_html(
        rankings, "2026-12-20 10:00", source="hltv", total_teams=30
    )
    _assert_xss_safe(vrs_rank_html, label="ranking_vrs_card")
    _assert_xss_safe(hltv_rank_html, label="ranking_hltv_card")
    assert "Valve VRS" in vrs_rank_html
    assert "HLTV" in hltv_rank_html
    assert resolve_viewport_width(vrs_rank_html) == 1200

    # 11. H2H card (includes BO2 draw + fallback note)
    h2h = H2HResult(
        team1=f"Vitality{XSS}",
        team2=f"Spirit{XSS_IMG}",
        total_matches=5,
        team1_wins=3,
        team2_wins=1,
        cs2_matches=4,
        cs2_team1_wins=2,
        cs2_team2_wins=1,
        matches=[
            H2HMatch(
                match_id="1",
                url="https://www.hltv.org/matches/1/a",
                date_ms=1_766_100_000_000,
                event_name=f"IEM{XSS}",
                team1=f"Vitality{XSS}",
                team2=f"Spirit{XSS_IMG}",
                score1=1,
                score2=1,
                winner="draw",
                is_cs2=True,
                date_text="2026-12-10",
            )
        ],
        team1_players=[f"ZywOo{XSS}", "apEX"],
        team2_players=[f"donk{XSS_IMG}", "sh1ro"],
        is_fallback=True,
        fallback_date="2026-12-01",
    )
    h2h_html = build_h2h_html(h2h, "2026-12-20 10:00", vrs={h2h.team1: 1, h2h.team2: 2})
    _assert_xss_safe(h2h_html, label="h2h_card")

    async def _run_wrappers() -> None:
        browser = _FakeBrowser()
        renderer = CardRenderer(idle_timeout=0.0, settle_ms=0)
        _attach_fake_browser(renderer, browser)
        assert await render_player_profile_card(renderer, adren, "2026-12-20 10:00") == FAKE_PNG
        assert await render_player_compare_card(renderer, [zywoo, adren], "2026-12-20 10:00") == FAKE_PNG
        assert await render_team_profile_card(renderer, team, "2026-12-20 10:00") == FAKE_PNG
        assert await render_ranking_card(renderer, rankings, "2026-12-20 10:00", source="vrs") == FAKE_PNG
        assert await render_h2h_card(renderer, h2h, "2026-12-20 10:00") == FAKE_PNG
        await renderer.shutdown()

    asyncio.run(_run_wrappers())


def test_cards_digest_family_xss_custom_report_time_and_help_layout() -> None:
    # 12. Morning report card (custom report_time + XSS in best_of)
    yesterday = [
        FinishedMatch(
            match_id="501",
            event_name=f"BLAST Premier{XSS}",
            team1=f"Vitality{XSS}",
            team2=f"Spirit{XSS_IMG}",
            score1=2,
            score2=1,
            winner="team1",
            best_of=f"bo3{XSS}",
            finished_unix=1_766_120_000_000,
        )
    ]
    today = [
        ScheduledMatch(
            match_id="502",
            event_name=f"BLAST Premier{XSS}",
            team1=f"NAVI{XSS}",
            team2="FaZe",
            start_unix=0,
            best_of=f"bo3{XSS_IMG}",
            status="live",
            score1=1,
            score2=0,
        )
    ]
    morning_html = build_morning_report_html(
        "2026-12-20",
        yesterday,
        today,
        "2026-12-20 09:15",
        report_time="09:15",
        vrs={"NAVI": 3, "FaZe": 5},
    )
    _assert_xss_safe(morning_html, label="morning_report_card")
    assert "09:15" in morning_html
    assert "08:30" not in morning_html  # respects custom report_time instead of hardcoding 08:30

    # 13. Event finale card
    finale = EventFinaleData(
        event_id="8001",
        event_name=f"IEM Katowice 2026{XSS}",
        date_text="Dec 10-20",
        prize=f"$1,000,000{XSS}",
        location=f"Katowice{XSS_ATTR}",
        ended=True,
        champion=FinalePlacement(rank="1st", rank_num=1, team_name=f"Vitality{XSS}", prize="$400,000"),
        placements=[
            FinalePlacement(rank="1st", rank_num=1, team_name=f"Vitality{XSS}", prize="$400,000"),
            FinalePlacement(rank="2nd", rank_num=2, team_name=f"Spirit{XSS_IMG}", prize="$180,000"),
        ],
        mvp=FinalePlayerAward(
            nick=f"ZywOo{XSS}",
            player_id="11893",
            team_name="Vitality",
            rating=1.41,
            maps=14,
            role="MVP",
        ),
        team_of_the_event=[
            FinalePlayerAward(
                nick=f"donk{XSS_IMG}",
                player_id="21167",
                team_name="Spirit",
                rating=1.34,
                maps=12,
                role="Entry",
            )
        ],
        team_of_the_event_source="team_of_the_event",
    )
    evps = [FinalePlayerAward(nick=f"ropz{XSS}", team_name="Vitality", rating=1.22, role="EVP")]
    finale_html = build_event_finale_html(
        finale, "2026-12-20 10:00", mvp_avatar=FAKE_PNG, evps=evps
    )
    _assert_xss_safe(finale_html, label="event_finale_card")

    # 14. News card (XSS + unsafe javascript: link rejected by safe_url)
    news_item = TranslatedNews(
        item=NewsItem(
            guid="n-1",
            title=f"Vitality wins Katowice{XSS}",
            description=f"Summary{XSS_IMG}",
            link="javascript:alert(1)",
        ),
        category=f"转会{XSS}",
        title_zh=f"小蜜蜂夺冠{XSS}",
        summary_zh=f"精彩对决{XSS_IMG}",
        pub_time_text="2026-12-20 09:50",
        translated=True,
    )
    news_html = build_news_html(news_item, when_text="2026-12-20 10:00", image=FAKE_PNG)
    _assert_xss_safe(news_html, label="news_card")
    assert "javascript:" not in news_html.lower()

    # 15. Help card (responsive .cmd-row, no fixed 228px overlap, custom morning_report_time)
    help_pub = build_help_html("2026-12-20 10:00", is_admin=False, morning_report_time=f"07:45{XSS}")
    help_adm = build_help_html("2026-12-20 10:00", is_admin=True, morning_report_time="07:45")
    _assert_xss_safe(help_pub, label="help_public_card")
    _assert_xss_safe(help_adm, label="help_admin_card")
    assert 'class="cmd-row"' in help_pub
    assert "width:228px" not in help_pub
    assert "07:45" in help_adm
    assert "/cs2 验证" in help_adm and "/cs2 验证" not in help_pub

    async def _run_wrappers() -> None:
        browser = _FakeBrowser()
        renderer = CardRenderer(idle_timeout=0.0, settle_ms=0)
        _attach_fake_browser(renderer, browser)
        assert await render_morning_report_card(renderer, "2026-12-20", yesterday, today, "2026-12-20 09:15", report_time="09:15") == FAKE_PNG
        assert await render_event_finale_card(renderer, finale, "2026-12-20 10:00", evps=evps) == FAKE_PNG
        assert await render_news_card(renderer, news_item, when_text="2026-12-20 10:00") == FAKE_PNG
        assert await render_help_card(renderer, "2026-12-20 10:00", is_admin=True) == FAKE_PNG
        await renderer.shutdown()

    asyncio.run(_run_wrappers())


def test_rendering_package_reexports_all_15_cards() -> None:
    import core.rendering as rendering
    from core.rendering import digest_cards, match_cards, profile_cards, schedule_cards

    exported = set(rendering.__all__)
    all_card_symbols: list[str] = []
    for mod in (match_cards, schedule_cards, profile_cards, digest_cards):
        for sym in mod.__all__:
            all_card_symbols.append(sym)
            assert sym in exported, f"{sym} missing from core.rendering.__all__"
            assert getattr(rendering, sym) is getattr(mod, sym)
    assert len(all_card_symbols) == 30  # 15 build_*_html + 15 render_*_card

