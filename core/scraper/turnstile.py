"""Cloudflare Turnstile 自动过盾（v2.0 过盾层）。

v2.0 的 compliant scraper 只保留了 ``is_challenge_html`` 检测 + ``ChallengeBackoff``
退避，把 v1.8 的 ``TurnstileAutoSolver`` 过盾能力整块移除了。本模块把这块能力补回
``core/scraper``，接口保持可插拔（实现 :class:`core.scraper.challenge.ChallengeHandler`）。

包含两类能力：

* :class:`TurnstileAutoSolver` —— 自动求解 / 点击 / 等待：
  - ``_page_ready`` 用 document.title + document.readyState + body 文本量判断是否
    真正放行（排除 Loading 过渡标题）；
  - ``_click_widget`` 用 ``input[name="cf-turnstile-response"]`` 的父容器定位
    closed shadow root 里的 Turnstile 组件热区，再用三阶贝塞尔曲线生成拟真
    鼠标轨迹后点击左侧复选框；
  - ``solve`` 记录挑战前已有的 cf_clearance，只在捕获到“新颁发”的 cf_clearance
    或页面真正离开挑战页时判成功（旧 storage_state 的陈旧凭证绝不误判为放行）；
    托管挑战先给 8 秒宽限期，仍不放行才补一次拟真点击。
* :class:`TurnstileChallengeHandler` —— 实现 ``ChallengeHandler`` 协议：Fetcher
  检测到 Cloudflare 挑战时调用 :class:`core.scraper.browser.BrowserSolver` 走
  Camoufox/Playwright 真浏览器过盾，收割 cf_clearance 落盘后再把放行后的 HTML
  回传给 Fetcher。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

from .challenge import is_challenge_html

_logger = logging.getLogger("cs2_results.scraper.turnstile")


class TurnstileAutoSolver:
    """Automatic detector and solver for Cloudflare Turnstile challenges."""

    @staticmethod
    def is_challenge(title: str, html: str = "") -> bool:
        """Check if the title or HTML indicates a Cloudflare challenge/turnstile page."""
        sample_title = (title or "").lower()
        if "just a moment" in sample_title or "attention required" in sample_title:
            return True
        sample_html = (html or "")[:20000].lower()
        if (
            "just a moment" in sample_html
            or "attention required" in sample_html
            or ("cloudflare ray id" in sample_html and "access denied" in sample_html)
            or "sorry, you have been blocked" in sample_html
            or "challenges.cloudflare.com" in sample_html
        ):
            return True
        return is_challenge_html(html or "")

    @staticmethod
    def generate_bezier_trajectory(
        start_x: float,
        start_y: float,
        target_x: float,
        target_y: float,
        steps: int = 20,
    ) -> list[tuple[float, float]]:
        """Generate human-like mouse movement coordinates using a cubic Bezier curve."""
        dx = target_x - start_x
        dy = target_y - start_y
        cx1 = start_x + dx * random.uniform(0.15, 0.45) + random.uniform(-25.0, 25.0)
        cy1 = start_y + dy * random.uniform(0.15, 0.45) + random.uniform(-25.0, 25.0)
        cx2 = start_x + dx * random.uniform(0.55, 0.85) + random.uniform(-15.0, 15.0)
        cy2 = start_y + dy * random.uniform(0.55, 0.85) + random.uniform(-15.0, 15.0)

        points: list[tuple[float, float]] = []
        for i in range(1, steps + 1):
            t = i / steps
            t_eased = t * t * (3.0 - 2.0 * t)
            u = 1.0 - t_eased
            x = (
                (u**3) * start_x
                + 3.0 * (u**2) * t_eased * cx1
                + 3.0 * u * (t_eased**2) * cx2
                + (t_eased**3) * target_x
            )
            y = (
                (u**3) * start_y
                + 3.0 * (u**2) * t_eased * cy1
                + 3.0 * u * (t_eased**2) * cy2
                + (t_eased**3) * target_y
            )
            points.append((round(x, 1), round(y, 1)))
        return points

    @staticmethod
    async def _click_widget(page: Any) -> bool:
        """点击 Turnstile 复选框。

        新版 Cloudflare 挑战把 Turnstile 组件放进 closed shadow root，
        ``query_selector("iframe[src*=challenges.cloudflare.com"]")`` 永远命中不了。
        这里改用隐藏字段 ``input[name=cf-turnstile-response]`` 的父容器定位整个组件，
        再按人类轨迹点击左侧复选框。
        """
        try:
            box = await page.evaluate(
                """() => {
                    const i = document.querySelector('input[name="cf-turnstile-response"]');
                    const host = i && i.parentElement;
                    if (!host) return null;
                    const r = host.getBoundingClientRect();
                    if (r.width < 40 || r.height < 20) return null;
                    return {x: r.x, y: r.y, w: r.width, h: r.height};
                }"""
            )
            if not box:
                return False
            target_x = box["x"] + min(34.0, max(18.0, box["w"] * 0.10))
            target_y = box["y"] + box["h"] / 2.0
            start_x = random.uniform(40.0, 180.0)
            start_y = random.uniform(40.0, 180.0)
            for px, py in TurnstileAutoSolver.generate_bezier_trajectory(
                start_x, start_y, target_x, target_y
            ):
                await page.mouse.move(px, py)
                await asyncio.sleep(random.uniform(0.008, 0.02))
            await asyncio.sleep(random.uniform(0.15, 0.3))
            await page.mouse.click(target_x, target_y)
            return True
        except Exception as exc:  # noqa: BLE001
            _logger.debug("[cs2.scraper] 定位 Turnstile 组件异常: %s", exc)
            return False

    @staticmethod
    async def _page_ready(page: Any) -> tuple[bool, str]:
        """页面是否真正加载完成（排除挑战页与过渡期的 Loading 标题）。"""
        try:
            info = await page.evaluate(
                """() => {
                    const t = document.title || "";
                    const rs = document.readyState || "";
                    const len = document.body ? document.body.innerText.trim().length : 0;
                    return {t, rs, len};
                }"""
            )
        except Exception:
            return False, ""
        title = str((info or {}).get("t") or "")
        ready = (
            (info or {}).get("rs") == "complete"
            and int((info or {}).get("len") or 0) > 500
            and not title.lower().startswith("loading")
            and title.lower() != "about:blank"
            and not TurnstileAutoSolver.is_challenge(title)
        )
        return ready, title

    @staticmethod
    async def cf_clearance_value(context: Any) -> str | None:
        """Return the current ``cf_clearance`` cookie value for hltv.org, if any."""
        try:
            cookies = await context.cookies("https://www.hltv.org")
        except Exception:
            return None
        for cookie in cookies or []:
            if cookie.get("name") == "cf_clearance":
                return str(cookie.get("value") or "") or None
        return None

    @classmethod
    async def solve(cls, page: Any, timeout: float = 90.0) -> bool:  # noqa: ASYNC109
        """等待挑战放行；交互式 Turnstile 会在宽限期后补一次拟真点击。"""
        try:
            _logger.info("[cs2.scraper] 检测到 Cloudflare 挑战,尝试自动求解与穿透…")
            deadline = time.monotonic() + max(10.0, timeout)
            started = time.monotonic()

            # 记录初始 cf_clearance，防止旧 storage_state 携带的陈旧凭证误判为挑战已放行
            initial_clearance = await cls.cf_clearance_value(page.context)

            clicked = False

            while time.monotonic() < deadline:
                # 1. Title 变更离开挑战页即视为放行
                ready, title = await cls._page_ready(page)
                if ready:
                    _logger.info("[cs2.scraper] Cloudflare 挑战已成功放行: %r", title)
                    return True

                # 2. 捕获新颁发的 cf_clearance;若页面仍不跳转则重载一次
                try:
                    cur_clearance = await cls.cf_clearance_value(page.context)
                    if cur_clearance and cur_clearance != initial_clearance:
                        initial_clearance = cur_clearance
                        _logger.info("[cs2.scraper] 已捕获新颁发的 cf_clearance,等待页面跳转…")
                        for _ in range(20):
                            await asyncio.sleep(0.5)
                            ready, title = await cls._page_ready(page)
                            if ready:
                                _logger.info(
                                    "[cs2.scraper] 携带新 cf_clearance 成功进入目标页: %r", title
                                )
                                return True
                        _logger.info("[cs2.scraper] cf_clearance 已颁发但页面未跳转,重载一次")
                        try:
                            await page.reload(wait_until="domcontentloaded", timeout=30000)
                        except Exception:
                            pass
                except Exception:
                    pass

                # 3. 交互式 Managed Challenge: 等 8 秒仍未放行才点复选框,
                #    避免干扰可以自行放行的非交互挑战。
                if not clicked and time.monotonic() - started >= 8.0:
                    clicked = await cls._click_widget(page)
                    if clicked:
                        _logger.info("[cs2.scraper] 已向 Turnstile 复选框发送拟真点击")

                await asyncio.sleep(0.5)

            _logger.warning("[cs2.scraper] Cloudflare 挑战求解等待放行超时")
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _logger.warning("[cs2.scraper] Turnstile 求解异常: %s", exc)
            return False


class TurnstileChallengeHandler:
    """``ChallengeHandler`` 的过盾实现：真浏览器过盾 → 收割 cf_clearance → 返回 HTML。

    用法（在 PluginRuntime 组装 Fetcher 时注入）::

        from core.scraper.turnstile import TurnstileChallengeHandler

        fetcher = Fetcher(
            cfg,
            cache,
            challenge_handler=TurnstileChallengeHandler(cfg, data_dir=cache.data_dir),
        )

    ``handle()`` 返回放行后的 HTML（Fetcher 会校验它不是 challenge/error 页并写入
    缓存）；过盾失败返回 ``None``，由 Fetcher 走原有的 backoff 退避。
    """

    def __init__(self, cfg: Any, data_dir: Any, *, solver: Any = None) -> None:
        self._cfg = cfg
        self._data_dir = data_dir
        self._solver = solver

    def _get_solver(self) -> Any:
        if self._solver is None:
            from .browser import BrowserSolver

            self._solver = BrowserSolver(self._cfg, self._data_dir)
        return self._solver

    async def handle(self, url: str, *, priority: str, reason: str) -> str | None:
        """Handle a detected block for ``url``; return fallback HTML or ``None``."""
        if not bool(getattr(self._cfg, "cs2_turnstile_auto_solve", True)):
            _logger.info("[cs2.scraper] cs2_turnstile_auto_solve=False，跳过错盾: %s", url)
            return None
        try:
            html = await self._get_solver().solve_url(url)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _logger.warning("[cs2.scraper] TurnstileChallengeHandler 过盾异常: %s", exc)
            return None
        if html and not is_challenge_html(html):
            return html
        return None

    async def close(self) -> None:
        if self._solver is not None:
            await self._solver.close()


__all__ = ["TurnstileAutoSolver", "TurnstileChallengeHandler"]
