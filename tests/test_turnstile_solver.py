"""Unit tests for the v2.0 Turnstile 过盾 module (core.scraper.turnstile)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.scraper.turnstile import TurnstileAutoSolver


def test_turnstile_challenge_detection() -> None:
    assert TurnstileAutoSolver.is_challenge("Just a moment...") is True
    assert TurnstileAutoSolver.is_challenge("Attention Required! | Cloudflare") is True
    assert TurnstileAutoSolver.is_challenge("Matches | HLTV.org") is False

    html_blocked = "<html><body>Sorry, you have been blocked by Cloudflare</body></html>"
    assert TurnstileAutoSolver.is_challenge("Access", html_blocked) is True

    html_cf_ray = "<html><body>Cloudflare Ray ID: 89ab12cd Access Denied</body></html>"
    assert TurnstileAutoSolver.is_challenge("", html_cf_ray) is True

    html_turnstile_iframe = (
        '<iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile/if/ov2"></iframe>'
    )
    assert TurnstileAutoSolver.is_challenge("HLTV", html_turnstile_iframe) is True

    html_normal = "<html><head><title>HLTV.org - CS2</title></head><body>Matches list</body></html>"
    assert TurnstileAutoSolver.is_challenge("HLTV.org", html_normal) is False


def test_bezier_trajectory_generation() -> None:
    start_x, start_y = 100.0, 100.0
    target_x, target_y = 500.0, 400.0
    steps = 25

    trajectory = TurnstileAutoSolver.generate_bezier_trajectory(
        start_x=start_x,
        start_y=start_y,
        target_x=target_x,
        target_y=target_y,
        steps=steps,
    )

    assert len(trajectory) == steps
    first_x, first_y = trajectory[0]
    assert abs(first_x - start_x) < 50
    assert abs(first_y - start_y) < 50
    last_x, last_y = trajectory[-1]
    assert last_x == pytest.approx(target_x, abs=0.5)
    assert last_y == pytest.approx(target_y, abs=0.5)


def test_turnstile_solver_success_flow() -> None:
    page = MagicMock()
    state = {"ready": False}

    async def fake_evaluate(script: str, *args: object, **kwargs: object) -> dict[str, object]:
        if state["ready"]:
            return {"t": "Matches | HLTV.org", "rs": "complete", "len": 4200}
        return {"t": "Just a moment...", "rs": "complete", "len": 120}

    page.evaluate = AsyncMock(side_effect=fake_evaluate)
    page.context.cookies = AsyncMock(return_value=[])
    page.mouse = MagicMock()

    async def run() -> bool:
        state["ready"] = True
        return await TurnstileAutoSolver.solve(page, timeout=5)

    assert asyncio.run(run()) is True


def test_click_widget_targets_turnstile_checkbox() -> None:
    page = MagicMock()
    page.evaluate = AsyncMock(return_value={"x": 200, "y": 150, "w": 300, "h": 65})
    mouse = MagicMock()
    mouse.move = AsyncMock()
    mouse.click = AsyncMock()
    page.mouse = mouse

    assert asyncio.run(TurnstileAutoSolver._click_widget(page)) is True
    assert mouse.move.await_count > 0
    mouse.click.assert_awaited_once()
    click_x, click_y = mouse.click.await_args.args
    assert 200.0 <= click_x <= 234.0
    assert click_y == pytest.approx(182.5)


def test_click_widget_returns_false_without_widget() -> None:
    page = MagicMock()
    page.evaluate = AsyncMock(return_value=None)
    page.mouse = MagicMock()

    assert asyncio.run(TurnstileAutoSolver._click_widget(page)) is False


def test_page_ready_rejects_loading_title() -> None:
    page = MagicMock()
    page.evaluate = AsyncMock(
        return_value={
            "t": "Loading https://www.hltv.org/matches",
            "rs": "complete",
            "len": 9999,
        }
    )

    ready, title = asyncio.run(TurnstileAutoSolver._page_ready(page))
    assert ready is False
    assert title.startswith("Loading")


def test_turnstile_solver_timeout_when_element_missing() -> None:
    page = MagicMock()
    page.title = AsyncMock(return_value="Just a moment...")
    page.content = AsyncMock(return_value="<html>Challenge without iframe</html>")
    page.wait_for_selector = AsyncMock(return_value=None)
    page.mouse = MagicMock()
    page.context.cookies = AsyncMock(return_value=[])

    clock = [0.0]

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += secs

    async def run() -> bool:
        with (
            patch("core.scraper.turnstile.time.monotonic", side_effect=_fake_monotonic),
            patch("core.scraper.turnstile.asyncio.sleep", side_effect=_fake_sleep),
        ):
            return await TurnstileAutoSolver.solve(page, timeout=1)

    assert asyncio.run(run()) is False


def test_turnstile_solver_ignores_stale_clearance() -> None:
    page = MagicMock()
    page.title = AsyncMock(return_value="Just a moment...")
    page.query_selector = AsyncMock(return_value=None)
    page.mouse = MagicMock()
    stale_cookies = [{"name": "cf_clearance", "value": "old_stale_token_123"}]
    page.context.cookies = AsyncMock(return_value=stale_cookies)

    clock = [0.0]

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += secs

    async def run() -> bool:
        with (
            patch("core.scraper.turnstile.time.monotonic", side_effect=_fake_monotonic),
            patch("core.scraper.turnstile.asyncio.sleep", side_effect=_fake_sleep),
        ):
            return await TurnstileAutoSolver.solve(page, timeout=0.5)

    assert asyncio.run(run()) is False


def test_turnstile_challenge_handler_uses_solver() -> None:
    from core.scraper.turnstile import TurnstileChallengeHandler

    class _Cfg:
        cs2_turnstile_auto_solve = True

    solver = MagicMock()
    solver.solve_url = AsyncMock(return_value="<html><title>HLTV.org</title><body>ok</body></html>")
    handler = TurnstileChallengeHandler(_Cfg(), "data", solver=solver)

    html = asyncio.run(handler.handle("https://www.hltv.org/matches", priority="user", reason="blocked"))
    assert html is not None
    solver.solve_url.assert_awaited_once()


def test_turnstile_challenge_handler_disabled() -> None:
    from core.scraper.turnstile import TurnstileChallengeHandler

    class _Cfg:
        cs2_turnstile_auto_solve = False

    solver = MagicMock()
    solver.solve_url = AsyncMock()
    handler = TurnstileChallengeHandler(_Cfg(), "data", solver=solver)
    assert asyncio.run(handler.handle("https://www.hltv.org/", priority="user", reason="x")) is None
    solver.solve_url.assert_not_awaited()
