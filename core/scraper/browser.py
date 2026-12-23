"""Camoufox / Playwright / Xvfb 反检测浏览器过盾栈（v2.0 过盾层配套）。

v2.0 的 compliant scraper 只依赖 aiohttp，没有浏览器通道。要真正把 Cloudflare
Turnstile 过掉并拿到 ``cf_clearance``，必须补回 v1.8 的浏览器栈：

* 首选 **Camoufox**（C++ 级反检测 Firefox 内核，``os`` 伪装 windows/linux/macos，
  WebGL 画布指纹完整保留，``geoip=False``）。
* 回退 **Playwright Chromium**（``--disable-blink-features=AutomationControlled``、
  去掉 ``--enable-automation``、补 UA、补 navigator.webdriver 等指纹伪装脚本）。
* Linux 无 DISPLAY 且 ``cs2_headful`` 时自动拉起私有 **Xvfb**。

过盾成功后把 ``storage_state``（含全新 ``cf_clearance``）**原子写入**
``<data_dir>/playwright_storage_state.json`` —— v2.0 的 ``DomainCookieStore`` 会按
domain/path/expiry 读取该文件，于是后续 aiohttp 通道自动带上真凭证。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.config import Config

from .http_client import PAGE_HOSTS, STORAGE_STATE_FILENAME, is_allowed_url, resolve_proxy
from .turnstile import TurnstileAutoSolver

_logger = logging.getLogger("cs2_results.scraper.browser")

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 反检测初始化脚本：抹掉 navigator.webdriver / headless 等自动化指纹。
_STEALTH_INIT_SCRIPT = """
(() => {
  try { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); } catch (e) {}
  try { Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] }); } catch (e) {}
  try { Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] }); } catch (e) {}
  try { Object.defineProperty(navigator, 'platform', { get: () => 'Win32' }); } catch (e) {}
  try { Object.defineProperty(screen, 'colorDepth', { get: () => 24 }); } catch (e) {}
})();
"""


class BrowserSolver:
    """用反检测浏览器（Camoufox → Playwright Chromium）实际过 Cloudflare 盾。"""

    def __init__(self, cfg: Config, data_dir: Any) -> None:
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self._browser: Any = None
        self._context: Any = None
        self._pw: Any = None
        self._camoufox_cm: Any = None
        self._xvfb_proc: Any = None
        self._display: str = ""
        self._lock = asyncio.Lock()

    # —————————————————————————— 路径 / 配置 ——————————————————————————

    def _storage_state_file(self) -> Path:
        return self.data_dir / STORAGE_STATE_FILENAME

    def _proxy_url(self) -> str | None:
        return resolve_proxy(self.cfg)

    @staticmethod
    def _browser_proxy(proxy_url: str | None) -> dict[str, str]:
        """Playwright 只认 socks5://，把 socks5h:// 归一化（仍由代理端解析域名）。"""
        if not proxy_url:
            return {}
        value = proxy_url.strip()
        if value.startswith("socks5h://"):
            value = "socks5://" + value[len("socks5h://") :]
        return {"server": value}

    def _headful_enabled(self) -> bool:
        return bool(getattr(self.cfg, "cs2_headful", False))

    def _chromium_launch_args(self) -> list[str]:
        """Chromium 指纹伪装启动参数。"""
        args = ["--disable-blink-features=AutomationControlled"]
        if self._headful_enabled():
            if os.name == "nt":
                args += ["--window-position=0,0", "--window-size=1366,900"]
            else:
                args += ["--window-position=-32000,-32000", "--window-size=1366,900"]
        return args

    def _camoufox_options(self, headless: bool | str) -> dict[str, Any]:
        """Camoufox 反检测指纹选项（OS 伪装 + WebGL 保留 + 内存友好 prefs）。"""
        opts: dict[str, Any] = {
            "headless": headless,
            "geoip": False,
            "os": str(getattr(self.cfg, "cs2_camoufox_os", "windows") or "windows"),
            "firefox_user_prefs": {
                # 限制单进程渲染（2C2G 主机控内存）
                "browser.tabs.remote.maxAttributeContentProcesses": 1,
                "dom.ipc.processCount": 1,
                "dom.ipc.processCount.webIsolated": 1,
                "browser.cache.memory.enable": True,
                "browser.cache.memory.capacity": 2048,
                "browser.cache.disk.enable": False,
                "browser.safebrowsing.malware.enabled": False,
                "browser.safebrowsing.phishing.enabled": False,
                "browser.safebrowsing.downloads.enabled": False,
                "browser.safebrowsing.blockedURIs.enabled": False,
                "browser.safebrowsing.provider.google4.updateURL": "",
                "browser.safebrowsing.provider.google.updateURL": "",
                "media.peerconnection.enabled": False,
                "image.mem.decode_bytes_at_a_time": 16384,
                "javascript.options.mem.gc_frequency": 10,
                # 注意: 严禁设置 webgl.disabled: True —— Cloudflare Turnstile 依赖
                # WebGL 画布指纹进行人机校验，禁掉反而必被判定为机器人。
            },
        }
        try:
            from camoufox.addons import DefaultAddons

            opts["exclude_addons"] = [DefaultAddons.UBO]
        except Exception:  # noqa: BLE001
            pass
        proxy = self._proxy_url()
        if proxy:
            opts["proxy"] = self._browser_proxy(proxy)
        return opts

    # —————————————————————————— Xvfb ——————————————————————————

    async def _ensure_display(self) -> str | None:
        """Linux 无 DISPLAY 且 headful 时拉起私有 Xvfb，返回 DISPLAY。"""
        if os.name == "nt":
            return None
        existing = os.environ.get("DISPLAY")
        if existing:
            return existing
        if not self._headful_enabled() or not shutil.which("Xvfb"):
            return None
        if self._display:
            return self._display
        for num in range(99, 110):
            if await asyncio.to_thread(Path(f"/tmp/.X{num}-lock").exists):
                continue
            try:
                self._xvfb_proc = await asyncio.to_thread(
                    subprocess.Popen,  # noqa: S603
                    ["Xvfb", f":{num}", "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                await asyncio.sleep(0.6)
                if self._xvfb_proc.poll() is not None:
                    continue
                self._display = f":{num}"
                _logger.info("[cs2.scraper] 已为有头浏览器启动 Xvfb %s", self._display)
                return self._display
            except Exception:  # noqa: BLE001
                continue
        return None

    # —————————————————————————— 浏览器生命周期 ——————————————————————————

    async def _ensure_browser(self) -> Any:
        if self._browser is not None:
            return self._browser
        backend = str(getattr(self.cfg, "cs2_browser_backend", "camoufox") or "camoufox").lower()
        headful = self._headful_enabled()
        display = await self._ensure_display()

        if backend == "camoufox":
            try:
                from camoufox.async_api import AsyncCamoufox

                headless: bool | str = not headful
                if not headful and sys.platform.startswith("linux") and shutil.which("Xvfb"):
                    headless = "virtual"
                cm = AsyncCamoufox(**self._camoufox_options(headless))
                self._browser = await cm.start()
                self._camoufox_cm = cm
                _logger.info(
                    "[cs2.scraper] Camoufox 反检测内核已启动 (os=%s, headless=%s)",
                    getattr(self.cfg, "cs2_camoufox_os", "windows"),
                    not headful,
                )
                return self._browser
            except Exception as exc:  # noqa: BLE001
                _logger.warning("[cs2.scraper] Camoufox 启动失败(%s),回退 Playwright Chromium", exc)

        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        launch: dict[str, Any] = {
            "headless": not headful,
            "args": self._chromium_launch_args(),
            "ignore_default_args": ["--enable-automation"],
        }
        if display:
            env = os.environ.copy()
            env["DISPLAY"] = display
            launch["env"] = env
        self._browser = await self._pw.chromium.launch(**launch)
        _logger.info("[cs2.scraper] Playwright Chromium 浏览器已启动")
        return self._browser

    async def _ensure_context(self, browser: Any) -> Any:
        if self._context is not None:
            return self._context
        options: dict[str, Any] = {
            "locale": "en-US",
            "viewport": {"width": 1366, "height": 900},
        }
        if self._pw is not None:
            options["user_agent"] = _UA
        proxy = self._proxy_url()
        if proxy:
            options["proxy"] = self._browser_proxy(proxy)
        state_file = self._storage_state_file()
        if state_file.is_file():
            options["storage_state"] = str(state_file)
        context = await browser.new_context(**options)
        try:
            await context.add_init_script(_STEALTH_INIT_SCRIPT)
        except Exception:  # noqa: BLE001
            pass
        self._context = context
        return context

    @staticmethod
    async def _guard_top_level_navigation(page: Any) -> None:
        """Abort a disallowed main-frame redirect before the request is sent."""

        async def _guard(route: Any, request: Any) -> None:
            try:
                if request.is_navigation_request() and request.frame == page.main_frame:
                    if not is_allowed_url(request.url, PAGE_HOSTS):
                        _logger.warning("[cs2.scraper] 已阻止非 HLTV 重定向: %s", request.url)
                        await route.abort("blockedbyclient")
                        return
                await route.continue_()
            except Exception:  # noqa: BLE001
                try:
                    await route.continue_()
                except Exception:  # noqa: BLE001
                    pass

        await page.route("**/*", _guard)

    async def _save_storage_state(self, context: Any) -> None:
        """Persist cookies/local storage（含新收割的 cf_clearance）原子落盘。"""
        state_file = self._storage_state_file()
        tmp_file = state_file.with_name(f".{state_file.name}.tmp")
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(tmp_file))
            await asyncio.to_thread(os.replace, tmp_file, state_file)
            _logger.info("[cs2.scraper] 已保存验证凭证状态: %s", state_file)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _logger.warning("[cs2.scraper] 保存验证凭证状态失败: %s", exc)
        finally:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass

    async def has_cf_clearance(self, context: Any | None = None) -> bool:
        ctx = context or self._context
        if ctx is None:
            return False
        return (await TurnstileAutoSolver.cf_clearance_value(ctx)) is not None

    # —————————————————————————— 过盾主入口 ——————————————————————————

    async def solve_url(self, url: str) -> str | None:
        """打开 ``url`` 并走完整过盾流程；成功返回放行后的 HTML，否则 ``None``。"""
        if not is_allowed_url(url, PAGE_HOSTS):
            raise ValueError(f"blocked disallowed URL: {url!r}")
        async with self._lock:
            page = None
            try:
                browser = await self._ensure_browser()
                context = await self._ensure_context(browser)
                page = await context.new_page()
                await self._guard_top_level_navigation(page)
                await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=int(getattr(self.cfg, "cs2_nav_timeout", 45000)),
                )
                title = await page.title()
                html = await page.content()
                if TurnstileAutoSolver.is_challenge(title, html):
                    if not bool(getattr(self.cfg, "cs2_turnstile_auto_solve", True)):
                        return None
                    solved = await TurnstileAutoSolver.solve(
                        page,
                        timeout=float(getattr(self.cfg, "cs2_turnstile_timeout", 90)),
                    )
                    if not solved:
                        return None
                    html = await page.content()
                    await self._save_storage_state(context)
                if TurnstileAutoSolver.is_challenge(await page.title(), html):
                    return None
                if not is_allowed_url(page.url, PAGE_HOSTS):
                    _logger.warning("[cs2.scraper] 过盾后页面跳转到非白名单: %s", page.url)
                    return None
                return html
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _logger.warning("[cs2.scraper] 浏览器过盾异常 %s: %s", url, exc)
                return None
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:  # noqa: BLE001
                        pass

    async def close(self) -> None:
        """Close context, browser, Playwright driver and Xvfb."""
        for name, fn in (
            ("context", getattr(self._context, "close", None)),
            ("browser", getattr(self._browser, "close", None)),
        ):
            if fn is not None:
                try:
                    await fn()
                except Exception as exc:  # noqa: BLE001
                    _logger.debug("[cs2.scraper] 关闭 %s 失败: %s", name, exc)
        self._context = None
        self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None
        if self._camoufox_cm is not None:
            try:
                await self._camoufox_cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._camoufox_cm = None
        if self._xvfb_proc is not None and self._xvfb_proc.poll() is None:
            try:
                self._xvfb_proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._xvfb_proc = None


__all__ = ["BrowserSolver"]
