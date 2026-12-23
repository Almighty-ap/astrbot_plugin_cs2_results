"""Unit tests for ``core.scraper`` (gate, RPM limiter, backoff, detection, HTTP, VRS, Fetcher)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.config import Config
from core.domain.errors import FetchBlockedError, FetchNetworkError, FetchTimeoutError
from core.scraper import (
    ASSET_HOSTS,
    PAGE_HOSTS,
    PRIORITY_LIVE,
    PRIORITY_SCAN,
    PRIORITY_USER,
    PRIORITY_WARM,
    ChallengeBackoff,
    ConditionalTextResult,
    DefaultChallengeHandler,
    DomainCookieStore,
    FairPriorityGate,
    Fetcher,
    FetcherProtocol,
    HttpClient,
    PageCacheProtocol,
    RpmLimiter,
    extract_snapshot_date,
    fetch_valve_vrs_snapshot,
    is_allowed_url,
    is_challenge_html,
    is_error_html,
    is_xml_ready,
    parse_valve_vrs_csv,
    parse_valve_vrs_json,
    parse_valve_vrs_markdown,
    split_http_proxy,
)
from core.scraper.vrs_source import (
    VALVE_VRS_LIVE_API_URL,
    VALVE_VRS_RAW_URL,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _FakeCache:
    """In-memory implementation of :class:`PageCacheProtocol`."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.pages: dict[str, tuple[float, str]] = {}
        self.logos: dict[str, bytes] = {}

    def cache_get(self, url: str, max_age: float) -> str | None:
        entry = self.pages.get(url)
        if not entry or max_age <= 0:
            return None
        ts, html = entry
        if time.time() - ts <= max_age:
            return html
        return None

    def cache_set(self, url: str, html: str) -> None:
        self.pages[url] = (time.time(), html)

    def has_logo(self, url: str) -> bool:
        return url in self.logos

    def save_logo(self, url: str, data: bytes) -> None:
        self.logos[url] = data


class _FakeResponse:
    def __init__(
        self,
        url: str,
        status: int,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        self.url = url
        self.status = status
        self.headers = headers
        self._body = body

    async def read(self) -> bytes:
        return self._body

    async def text(self, errors: str = "replace") -> str:
        return self._body.decode("utf-8", errors=errors)

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        return self._handler(url, kwargs)

    async def close(self) -> None:
        self.closed = True


# ————————————————————————— FairPriorityGate —————————————————————————


def test_gate_live_not_starved_by_user_burst() -> None:
    async def _run() -> None:
        gate = FairPriorityGate(min_gap=0.03, user_burst_limit=2)
        order: list[str] = []

        async def _enter(label: str, priority: str, hold: float = 0.002) -> None:
            async with gate.slot(priority):
                order.append(label)
                await asyncio.sleep(hold)

        # Initial grant opens and arms min_gap=0.03s.
        await _enter("scan0", PRIORITY_SCAN, hold=0.001)

        t_live = asyncio.create_task(_enter("live1", PRIORITY_LIVE))
        t_u1 = asyncio.create_task(_enter("u1", PRIORITY_USER))
        t_u2 = asyncio.create_task(_enter("u2", PRIORITY_USER))
        t_u3 = asyncio.create_task(_enter("u3", PRIORITY_USER))
        await asyncio.gather(t_live, t_u1, t_u2, t_u3)

        # u1 & u2 may burst without pushing _next_grant_at; live1 MUST run before u3.
        assert order[0] == "scan0"
        assert order.index("live1") < order.index("u3"), f"live starved by user burst: {order}"
        gate.close()

    asyncio.run(_run())


def test_gate_fifo_within_top_tier_and_aging() -> None:
    async def _run() -> None:
        gate = FairPriorityGate(min_gap=0.0, age_grants=2)
        order: list[str] = []

        await gate.acquire(PRIORITY_LIVE)
        t_warm = asyncio.create_task(gate.acquire(PRIORITY_WARM))
        t_u1 = asyncio.create_task(gate.acquire(PRIORITY_USER))
        t_l1 = asyncio.create_task(gate.acquire(PRIORITY_LIVE))
        await asyncio.sleep(0)

        # Release holder -> u1 (rank 0, arrived before l1) runs first.
        gate.release()
        await t_u1
        order.append("u1")

        # Release u1 -> l1 (rank 0) runs next.
        gate.release()
        await t_l1
        order.append("l1")

        # Release l1 -> warm runs cleanly.
        gate.release()
        await t_warm
        order.append("warm")
        gate.release()

        assert order == ["u1", "l1", "warm"]
        gate.close()

    asyncio.run(_run())


def test_gate_cancel_safety_no_deadlock() -> None:
    async def _run() -> None:
        gate = FairPriorityGate(min_gap=0.0)
        await gate.acquire(PRIORITY_LIVE)

        t_cancel = asyncio.create_task(gate.acquire(PRIORITY_USER))
        t_next = asyncio.create_task(gate.acquire(PRIORITY_SCAN))
        await asyncio.sleep(0)

        # Cancel queued waiter.
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel

        # Release hands off directly to t_next without deadlock.
        gate.release()
        await asyncio.wait_for(t_next, timeout=0.5)
        assert gate.active

        # Race cancellation with grant: cancelling a waiter right after release()
        # must still hand off ownership cleanly to the following waiter.
        t_racer = asyncio.create_task(gate.acquire(PRIORITY_USER))
        t_after = asyncio.create_task(gate.acquire(PRIORITY_LIVE))
        await asyncio.sleep(0)
        gate.release()  # grants t_racer synchronously
        t_racer.cancel()
        try:
            await t_racer
        except asyncio.CancelledError:
            pass
        else:
            gate.release()

        await asyncio.wait_for(t_after, timeout=0.5)
        assert gate.active
        gate.release()
        assert not gate.active
        gate.close()

    asyncio.run(_run())


def test_gate_close_cancels_waiters_and_rejects_new() -> None:
    async def _run() -> None:
        gate = FairPriorityGate(min_gap=0.0)
        await gate.acquire(PRIORITY_LIVE)
        queued = asyncio.create_task(gate.acquire(PRIORITY_WARM))
        await asyncio.sleep(0)
        gate.close()
        assert gate.closed
        with pytest.raises(asyncio.CancelledError):
            await queued
        with pytest.raises(RuntimeError):
            await gate.acquire(PRIORITY_USER)

    asyncio.run(_run())


# ————————————————————————— RpmLimiter & ChallengeBackoff —————————————————————————


def test_rpm_limiter_enforces_sliding_window() -> None:
    async def _run() -> None:
        rpm = RpmLimiter(3, window_seconds=0.03)
        assert rpm.limit == 3
        assert rpm.remaining() == 3

        t0 = time.monotonic()
        for _ in range(3):
            await rpm.acquire()
        assert rpm.used_in_window() == 3
        assert rpm.remaining() == 0

        # 4th request must wait for the 0.03s sliding window to expire.
        await rpm.acquire()
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.02, f"expected RPM throttle wait, got {elapsed:.4f}s"

        rpm.reset()
        assert rpm.used_in_window() == 0

    asyncio.run(_run())


def test_challenge_backoff_exponential_schedule_and_is_blocked() -> None:
    clock_now = [1000.0]
    bo = ChallengeBackoff(
        base_minutes=5,
        max_minutes=60,
        jitter=(1.0, 1.0),
        clock=lambda: clock_now[0],
    )
    expected_seconds = [300.0, 600.0, 1200.0, 2400.0, 3600.0, 3600.0]
    for expected in expected_seconds:
        delay = bo.record_failure()
        assert delay == pytest.approx(expected)

    assert bo.streak == 6
    assert bo.is_active
    assert not bo.is_blocked(PRIORITY_LIVE)
    assert not bo.is_blocked(PRIORITY_USER)
    assert bo.is_blocked(PRIORITY_SCAN)
    assert bo.is_blocked(PRIORITY_WARM)
    assert bo.is_blocked(PRIORITY_USER, allow_high_priority=False)
    assert bo.is_blocked(PRIORITY_LIVE, allow_high_priority=False)

    # Advance clock past cooldown.
    clock_now[0] += 3601.0
    assert not bo.is_active
    assert not bo.is_blocked(PRIORITY_WARM)

    # Larger Retry-After is honored up to max_seconds.
    delay_ra = bo.record_failure(retry_after=9999.0)
    assert delay_ra == pytest.approx(3600.0)

    bo.record_success()
    assert bo.streak == 0
    assert bo.remaining_seconds() == 0.0


# ————————————————————————— Challenge & XML Detection —————————————————————————


def test_is_challenge_html_across_all_fixtures() -> None:
    cf_path = FIXTURES_DIR / "cloudflare_challenge.html"
    cf_html = cf_path.read_text(encoding="utf-8")
    assert is_challenge_html(cf_html, status_code=403)
    assert is_challenge_html(cf_html, status_code=200)

    normal_fixtures = [p for p in FIXTURES_DIR.glob("*.html") if p.name != cf_path.name]
    assert len(normal_fixtures) >= 10
    for path in normal_fixtures:
        html = path.read_text(encoding="utf-8")
        assert not is_challenge_html(html, status_code=200), f"false positive on {path.name}"


def test_is_challenge_html_no_false_positive_on_turnstile_script_ref() -> None:
    normal_html = (
        "<!doctype html><html><head>"
        "<title>CS2 Matches | HLTV.org</title>"
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
        "</head><body><main>Normal match list content</main></body></html>"
    )
    assert not is_challenge_html(normal_html, status_code=200)
    assert not is_error_html(normal_html, require_hltv_title=True)


def test_is_xml_ready_detects_rss_and_rejects_html() -> None:
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version=\"2.0\"><channel><title>HLTV</title>"
        "<item><title>News</title></item></channel></rss>"
    )
    atom = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<entry><title>Release</title></entry></feed>"
    )
    assert is_xml_ready(rss)
    assert is_xml_ready(atom)
    assert not is_xml_ready("<html><head><title>Just a moment...</title></head></html>")
    assert not is_xml_ready("<!DOCTYPE html><html><body>error</body></html>")
    assert not is_xml_ready("")


def test_default_challenge_handler_records_backoff_and_raises() -> None:
    async def _run() -> None:
        bo = ChallengeBackoff(base_minutes=5, max_minutes=60, jitter=(1.0, 1.0))
        handler_raise = DefaultChallengeHandler(backoff=bo, raise_on_block=True)
        with pytest.raises(FetchBlockedError) as exc_info:
            await handler_raise.handle(
                "https://www.hltv.org/matches",
                priority="scan",
                reason="HTTP 403",
            )
        assert exc_info.value.retry_after == pytest.approx(300.0)
        assert bo.streak == 1

        handler_none = DefaultChallengeHandler(backoff=bo, raise_on_block=False)
        res = await handler_none.handle(
            "https://www.hltv.org/matches",
            priority="scan",
            reason="HTTP 403",
        )
        assert res is None
        assert bo.streak == 2

    asyncio.run(_run())


# ————————————————————————— DomainCookieStore & HttpClient —————————————————————————


def test_domain_cookie_store_scoping_and_corrupt_json_self_heal(tmp_path: Path) -> None:
    state_file = tmp_path / "playwright_storage_state.json"
    future = time.time() + 3600
    past = time.time() - 60
    state_file.write_text(
        json.dumps(
            {
                "cookies": [
                    {
                        "name": "sub",
                        "value": "a",
                        "domain": ".hltv.org",
                        "path": "/",
                        "expires": future,
                        "secure": True,
                    },
                    {
                        "name": "host_matches",
                        "value": "b",
                        "domain": "www.hltv.org",
                        "path": "/matches",
                        "expires": future,
                        "secure": True,
                    },
                    {
                        "name": "expired",
                        "value": "c",
                        "domain": ".hltv.org",
                        "path": "/",
                        "expires": past,
                        "secure": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    store = DomainCookieStore(state_file)
    assert store.cookies_for_url("https://www.hltv.org/matches/123") == {
        "sub": "a",
        "host_matches": "b",
    }
    assert store.cookies_for_url("https://www.hltv.org/results") == {"sub": "a"}
    assert store.cookies_for_url("https://img-cdn.hltv.org/teamlogo/1.png") == {"sub": "a"}
    assert store.cookies_for_url("http://www.hltv.org/matches") == {}  # secure cookie
    assert store.cookies_for_url("https://evilhltv.org/matches") == {}
    assert store.cookies_for_url("https://github.com/ValveSoftware") == {}

    # Corrupt JSON must not crash; returns empty dict cleanly.
    state_file.write_text("{not valid json", encoding="utf-8")
    assert store.cookies_for_url("https://www.hltv.org/matches") == {}


def test_http_client_allowlist_redirects_304_403_and_redaction() -> None:
    async def _run() -> None:
        assert is_allowed_url("https://www.hltv.org/matches", PAGE_HOSTS)
        assert not is_allowed_url("http://www.hltv.org/matches", PAGE_HOSTS)
        assert not is_allowed_url("https://user:pass@www.hltv.org/matches", PAGE_HOSTS)
        assert not is_allowed_url("https://evil.example/matches", PAGE_HOSTS)
        assert is_allowed_url("https://img-cdn.hltv.org/teamlogo/x.png", ASSET_HOSTS)

        clean_proxy, creds = split_http_proxy("http://myuser:mypass@127.0.0.1:7890")
        assert clean_proxy == "http://127.0.0.1:7890"
        assert creds == ("myuser", "mypass")

        def _handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            if url == "https://hltv.org/matches":
                return _FakeResponse(url, 301, {"Location": "https://www.hltv.org/matches"}, b"")
            if url == "https://www.hltv.org/matches":
                return _FakeResponse(
                    url,
                    200,
                    {"Content-Type": "text/html; charset=utf-8"},
                    b"<html><head><title>Matches | HLTV.org</title></head><body>ok</body></html>",
                )
            if url == "https://www.hltv.org/bad-redir":
                return _FakeResponse(url, 302, {"Location": "https://evil.example/pwn"}, b"")
            if url == "https://www.hltv.org/rss/news":
                if kwargs.get("headers", {}).get("If-None-Match") == '"v1"':
                    return _FakeResponse(url, 304, {"ETag": '"v1"'}, b"")
                return _FakeResponse(
                    url,
                    200,
                    {"Content-Type": "application/rss+xml", "ETag": '"v2"'},
                    b"<rss><channel><item><title>Hi</title></item></channel></rss>",
                )
            if url == "https://www.hltv.org/cf":
                return _FakeResponse(
                    url,
                    403,
                    {"Content-Type": "text/html", "Retry-After": "120"},
                    b"<html><head><title>Just a moment...</title></head></html>",
                )
            if url == "https://img-cdn.hltv.org/teamlogo/expired.png":
                return _FakeResponse(url, 403, {"Content-Type": "text/plain"}, b"Signature expired")
            if url == "https://www.hltv.org/neterr":
                raise OSError("proxy http://myuser:mypass@127.0.0.1:7890 refused")
            if url == "https://www.hltv.org/slow":
                raise TimeoutError("proxy http://myuser:mypass@127.0.0.1:7890 timed out")
            raise AssertionError(f"unexpected URL {url}")

        session = _FakeSession(_handler)
        cfg = Config(cs2_proxy_url="http://myuser:mypass@127.0.0.1:7890")
        client = HttpClient(cfg, session=session)

        # 1. Allowed redirect hltv.org -> www.hltv.org succeeds.
        html = await client.fetch_html("https://hltv.org/matches")
        assert "HLTV.org" in html

        # 2. Disallowed redirect is blocked before following off-allowlist host.
        with pytest.raises(FetchNetworkError):
            await client.fetch_html("https://www.hltv.org/bad-redir")
        assert all("evil.example" not in call["url"] for call in session.calls)

        # 3. Initial disallowed host raises ValueError.
        with pytest.raises(ValueError):
            await client.fetch_html("https://evil.example/matches")

        # 4. Conditional RSS 304 and 200.
        r304 = await client.fetch_conditional_text(
            "https://www.hltv.org/rss/news", etag='"v1"'
        )
        assert isinstance(r304, ConditionalTextResult)
        assert r304.not_modified and r304.text is None and r304.etag == '"v1"'

        r200 = await client.fetch_conditional_text("https://www.hltv.org/rss/news")
        assert not r200.not_modified and r200.etag == '"v2"' and r200.text and "<rss>" in r200.text

        # 5. HTTP 403 challenge detected BEFORE generic HTTP errors.
        with pytest.raises(FetchBlockedError) as blk_exc:
            await client.fetch_html("https://www.hltv.org/cf")
        assert blk_exc.value.status_code == 403
        assert blk_exc.value.retry_after == pytest.approx(120.0)

        # 6. imgix 403 text/plain raises FetchNetworkError (not FetchBlockedError).
        with pytest.raises(FetchNetworkError) as img_exc:
            await client.download_logo("https://img-cdn.hltv.org/teamlogo/expired.png")
        assert not isinstance(img_exc.value, FetchBlockedError)

        # 7. Proxy credentials redacted from network & timeout errors.
        with pytest.raises(FetchNetworkError) as net_exc:
            await client.fetch_html("https://www.hltv.org/neterr")
        assert "myuser" not in str(net_exc.value)
        assert "mypass" not in str(net_exc.value)

        with pytest.raises(FetchTimeoutError) as to_exc:
            await client.fetch_html("https://www.hltv.org/slow")
        assert "myuser" not in str(to_exc.value)
        assert "mypass" not in str(to_exc.value)

        await client.close()

    asyncio.run(_run())


# ————————————————————————— VRS Source Parsers —————————————————————————


def test_vrs_source_markdown_csv_json_parsers() -> None:
    md = """
# Counter-Strike Regional Standings (Global) - 2026-04-06

| Standing | Points | Team Name | Region | Roster |
| :--- | :---: | :--- | :--- | :--- |
| 1 | 2,140 | **Team Vitality** | Europe | apEX, ZywOo, flameZ, mezii, ropz (Coach: XTQZZZ) |
| 2 | 1,985 | [Team Spirit](https://example.com) | EU | chopper, sh1ro, donk, magixx, zont1x |
"""
    md_rows = parse_valve_vrs_markdown(md)
    assert len(md_rows) == 2
    assert md_rows[0].rank == 1
    assert md_rows[0].points == 2140
    assert md_rows[0].name == "Team Vitality"
    assert md_rows[0].region == "EU"
    assert md_rows[0].source == "valve_github"
    assert [nick for _, nick in md_rows[0].players] == ["apEX", "ZywOo", "flameZ", "mezii", "ropz"]
    assert md_rows[1].name == "Team Spirit"
    assert extract_snapshot_date("standings_global_2026_04_06.md") == "2026-04-06"

    csv_text = "Standing,Points,Team Name,Region,Roster\n1,2010,MOUZ,Europe,\"Brollan, torzsi\"\n"
    csv_rows = parse_valve_vrs_csv(csv_text)
    assert len(csv_rows) == 1
    assert csv_rows[0].rank == 1 and csv_rows[0].points == 2010 and csv_rows[0].region == "EU"
    assert csv_rows[0].source == "valve_github"

    json_payload = {
        "standings": [
            {"standing": 1, "points": 1995, "teamName": "FaZe", "region": "Americas", "teamId": 6667}
        ]
    }
    json_rows = parse_valve_vrs_json(json_payload)
    assert len(json_rows) == 1
    assert json_rows[0].name == "FaZe" and json_rows[0].region == "AM"
    assert json_rows[0].team_id == "6667"
    assert json_rows[0].source == "valve_github"

    # Real Valve GitHub single-dash `| :- | -: |` separator format & trailing link column.
    valve_md = (
        "### Standings as of 2026_12_07<br />\n"
        "<br />\n\n"
        "| Standing | Points | Team Name | Roster |  |\n"
        "| :- | -: | :- | :- | :- |\n"
        "| 1 | 1959 | MOUZ | PR, Spinx, torzsi, xelex, xertioN | [details](details/0001.md) |\n"
        "| 2 | 1938 | FURIA | FalleN, KSCERATO, molodoy, YEKINDAR, yuurih | [details](details/0002.md) |\n"
    )
    valve_rows = parse_valve_vrs_markdown(valve_md)
    assert len(valve_rows) == 2
    assert valve_rows[0].rank == 1 and valve_rows[0].points == 1959 and valve_rows[0].name == "MOUZ"
    assert [n for _, n in valve_rows[0].players] == ["PR", "Spinx", "torzsi", "xelex", "xertioN"]
    assert valve_rows[1].rank == 2 and valve_rows[1].name == "FURIA"
    assert extract_snapshot_date(valve_md[:100]) == "2026-12-07"


def test_vrs_source_discovers_year_subdirectory_snapshot() -> None:
    async def _run() -> None:
        raw_2026_url = (
            "https://raw.githubusercontent.com/ValveSoftware/"
            "counter-strike_regional_standings/main/live/2026/standings_global_2026_12_07.md"
        )
        year_api_url = f"{VALVE_VRS_LIVE_API_URL}/2026"
        valve_md = (
            "### Standings as of 2026_12_07<br />\n\n"
            "| Standing | Points | Team Name | Roster |  |\n"
            "| :- | -: | :- | :- | :- |\n"
            "| 1 | 1959 | MOUZ | PR, Spinx, torzsi, xelex, xertioN | [details](d.md) |\n"
        )
        live_listing = json.dumps(
            [
                {"name": "2025", "type": "dir", "url": f"{VALVE_VRS_LIVE_API_URL}/2025"},
                {"name": "2026", "type": "dir", "url": year_api_url},
            ]
        ).encode("utf-8")
        year_listing = json.dumps(
            [
                {
                    "name": "standings_global_2026_11_02.md",
                    "type": "file",
                    "download_url": raw_2026_url.replace("12_07", "11_02"),
                },
                {
                    "name": "standings_global_2026_12_07.md",
                    "type": "file",
                    "download_url": raw_2026_url,
                },
            ]
        ).encode("utf-8")

        def _handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            if url == VALVE_VRS_RAW_URL:
                return _FakeResponse(url, 404, {}, b"404: Not Found")
            if url == VALVE_VRS_LIVE_API_URL:
                return _FakeResponse(url, 200, {"Content-Type": "application/json"}, live_listing)
            if url == year_api_url:
                return _FakeResponse(url, 200, {"Content-Type": "application/json"}, year_listing)
            if url == raw_2026_url:
                return _FakeResponse(
                    url, 200, {"Content-Type": "text/plain"}, valve_md.encode("utf-8")
                )
            raise AssertionError(f"unexpected URL {url}")

        session = _FakeSession(_handler)
        snap = await fetch_valve_vrs_snapshot(session=session)
        assert snap is not None
        entries, date_str = snap
        assert date_str == "2026-12-07"
        assert len(entries) == 1
        assert entries[0].name == "MOUZ" and entries[0].points == 1959

    asyncio.run(_run())


# ————————————————————————— Fetcher Facade —————————————————————————


def test_fetcher_single_flight_and_cancel_isolation(tmp_path: Path) -> None:
    async def _run() -> None:
        cache = _FakeCache(tmp_path)
        assert isinstance(cache, PageCacheProtocol)
        cfg = Config(cs2_request_min_gap=0.0, cs2_rpm_limit=60)

        http = AsyncMock(spec=HttpClient)
        http.proxy_configured = False
        http.proxy_url = None
        http.close = AsyncMock()

        calls = 0

        async def _slow_html(url: str) -> str:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.015)
            return f"<html><title>HLTV.org</title><body>{url}</body></html>"

        http.fetch_html = AsyncMock(side_effect=_slow_html)
        fetcher = Fetcher(cfg, cache, http_client=http)
        assert isinstance(fetcher, FetcherProtocol)

        # 5 concurrent cache misses coalesce into 1 outbound call.
        results = await asyncio.gather(
            *(fetcher.get_html("https://www.hltv.org/matches", max_age=60) for _ in range(5))
        )
        assert calls == 1
        assert all(r and "/matches" in r for r in results)

        # Cancelling caller 1 must NOT abort caller 2 on the same single-flight.
        calls = 0
        t1 = asyncio.create_task(fetcher.get_html("https://www.hltv.org/events", max_age=60))
        t2 = asyncio.create_task(fetcher.get_html("https://www.hltv.org/events", max_age=60))
        await asyncio.sleep(0.005)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        res2 = await t2
        assert res2 and "/events" in res2
        assert calls == 1

        await fetcher.shutdown()

    asyncio.run(_run())


def test_fetcher_swr_preserves_allow_fallback_false(tmp_path: Path) -> None:
    async def _run() -> None:
        cache = _FakeCache(tmp_path)
        url = "https://www.hltv.org/results"
        cache.pages[url] = (
            time.time() - 120.0,
            "<html><title>Results | HLTV.org</title><body>stale-body</body></html>",
        )
        cfg = Config(cs2_request_min_gap=0.0, cs2_rpm_limit=60)
        http = AsyncMock(spec=HttpClient)
        http.proxy_configured = False
        http.proxy_url = None
        http.close = AsyncMock()
        http.fetch_html = AsyncMock(
            return_value="<html><title>Results | HLTV.org</title><body>fresh-body</body></html>"
        )
        fetcher = Fetcher(cfg, cache, http_client=http)

        observed_fallbacks: list[bool] = []
        orig_once = fetcher._fetch_html_once

        async def _spy(target_url: str, priority: Any, *, allow_fallback: bool) -> str | None:
            observed_fallbacks.append(allow_fallback)
            return await orig_once(target_url, priority, allow_fallback=allow_fallback)

        fetcher._fetch_html_once = _spy  # type: ignore[method-assign]

        result = await fetcher.get_html(
            url,
            max_age=30,
            stale_age=600,
            priority=PRIORITY_USER,
            allow_fallback=True,
        )
        assert result and "stale-body" in result

        # Wait briefly for background SWR task to finish.
        await asyncio.sleep(0.02)
        assert observed_fallbacks == [False]
        assert "fresh-body" in (cache.cache_get(url, 60) or "")
        await fetcher.shutdown()

    asyncio.run(_run())


def test_fetcher_logos_respect_backoff_and_bound_failures(tmp_path: Path) -> None:
    async def _run() -> None:
        cache = _FakeCache(tmp_path)
        cfg = Config(cs2_request_min_gap=0.0, cs2_rpm_limit=60, cs2_logo_fail_cooldown=60)
        http = AsyncMock(spec=HttpClient)
        http.proxy_configured = False
        http.proxy_url = None
        http.close = AsyncMock()
        http.download_logo = AsyncMock(return_value=b"\x89PNG\r\n\x1a\nlogo")

        fetcher = Fetcher(cfg, cache, http_client=http)

        # Active backoff suppresses get_logos even when invoked with PRIORITY_USER.
        fetcher.backoff.record_failure()
        blocked_out = await fetcher.get_logos(
            "https://www.hltv.org/matches",
            ["https://img-cdn.hltv.org/teamlogo/1.png"],
            priority=PRIORITY_USER,
        )
        assert blocked_out == {}
        assert http.download_logo.call_count == 0
        fetcher.backoff.record_success()

        # Unblocked: saves successes and records failures into bounded _logo_failed.
        http.download_logo = AsyncMock(
            side_effect=[b"png-bytes", FetchNetworkError("404", status_code=404)]
        )
        out = await fetcher.get_logos(
            "https://www.hltv.org/matches",
            [
                "https://img-cdn.hltv.org/teamlogo/ok.png",
                "https://img-cdn.hltv.org/teamlogo/bad.png",
            ],
        )
        assert out == {"https://img-cdn.hltv.org/teamlogo/ok.png": b"png-bytes"}
        assert cache.has_logo("https://img-cdn.hltv.org/teamlogo/ok.png")
        assert "https://img-cdn.hltv.org/teamlogo/bad.png" in fetcher._logo_failed

        # Cooldown skips the failed logo on immediate retry.
        http.download_logo = AsyncMock(return_value=b"retry-bytes")
        retry_out = await fetcher.get_logos(
            "https://www.hltv.org/matches",
            ["https://img-cdn.hltv.org/teamlogo/bad.png"],
        )
        assert retry_out == {}
        assert http.download_logo.call_count == 0

        # Bounded LRU cap on _logo_failed.
        for idx in range(Fetcher._LOGO_FAILED_MAX_ENTRIES + 40):
            fetcher._mark_logo_failed(f"https://img-cdn.hltv.org/teamlogo/{idx}.png")
        assert len(fetcher._logo_failed) == Fetcher._LOGO_FAILED_MAX_ENTRIES

        await fetcher.shutdown()

    asyncio.run(_run())


def test_fetcher_check_health_status_snapshot_and_shutdown(tmp_path: Path) -> None:
    async def _run() -> None:
        cache = _FakeCache(tmp_path)
        cfg = Config(
            cs2_request_min_gap=0.0,
            cs2_rpm_limit=60,
            cs2_proxy_url="http://secretu:secretp@127.0.0.1:7890",
        )
        http = AsyncMock(spec=HttpClient)
        http.proxy_configured = True
        http.proxy_url = cfg.cs2_proxy_url
        http.close = AsyncMock()
        http.fetch_html = AsyncMock(
            return_value="<html><title>Matches | HLTV.org</title><body>ok</body></html>"
        )

        fetcher = Fetcher(cfg, cache, http_client=http)
        healthy = await fetcher.check_health()
        assert healthy.ok and not healthy.blocked and healthy.status_code == 200

        http.fetch_html = AsyncMock(
            side_effect=FetchBlockedError("HTTP 403 challenge", status_code=403)
        )
        blocked = await fetcher.check_health()
        assert not blocked.ok and blocked.blocked and blocked.status_code == 403

        snap = fetcher.status_snapshot()
        assert snap["rpm_limit"] == 60
        assert snap["proxy_configured"] is True
        assert "secretp" not in json.dumps(snap)

        # Background task is cancelled cleanly by shutdown().
        cancelled = False

        async def _bg() -> None:
            nonlocal cancelled
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled = True
                raise

        fetcher._track_task(_bg(), name="test-bg")
        await asyncio.sleep(0)
        await fetcher.shutdown()
        assert fetcher.closed
        assert cancelled
        assert fetcher.gate.closed
        http.close.assert_awaited()

    asyncio.run(_run())
