"""Thin AstrBot plugin entry shell for ``cs2_results`` v2.0.

Exposes :class:`Cs2ResultsPlugin` identically whether the plugin directory is
installed as ``cs2_results`` or ``astrbot_plugin_cs2_results`` (or imported
directly during tests).
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_ROOT = str(Path(__file__).resolve().parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

from core.adapters.astrbot import Cs2ResultsPlugin  # noqa: E402


def _adopt_adapter_handlers() -> None:
    """把 core.adapters.astrbot 里装饰器登记的 handler 归属到插件 main 模块名下。

    AstrBot star_manager 只按 ``metadata.module_path``（``data.plugins.<dir>.main``）
    精确匹配并给 handler 绑定插件实例（``functools.partial(raw_handler, star_cls)``）。
    v2.0 把插件类拆到 ``core.adapters.astrbot`` 后，装饰器登记的
    ``handler_module_path`` 仍是 ``core.adapters.astrbot``，never matched → handler
    未绑定（调用时报 missing 'event'/'req'）也不会被 star_map 调度。
    """
    try:
        from astrbot.core.provider.register import llm_tools
        from astrbot.core.star.star import star_map
        from astrbot.core.star.star_handler import star_handlers_registry
    except Exception:  # unit-test stub without astrbot runtime
        return

    old = "core.adapters.astrbot"

    # Star.__init_subclass__ 用 cls.__module__ 作为 star_map 的 key。v2.0 的类定义在
    # core.adapters.astrbot，而 star_manager 查的 path 是 data.plugins.<dir>.main，
    # `path in star_map` 为 False → 会走 legacy 分支且永不绑定 handler 实例。
    # 把这条 StarMetadata 的 key / module_path 迁回本 main 模块。
    metadata = star_map.pop(old, None)
    if metadata is not None:
        metadata.module_path = __name__
        star_map[__name__] = metadata
    for handler in list(star_handlers_registry):
        if getattr(handler, "handler_module_path", None) != old:
            continue
        handler.handler_module_path = __name__
        try:
            handler.handler.__module__ = __name__
        except Exception:  # noqa: BLE001
            pass

    for tool in list(getattr(llm_tools, "func_list", [])):
        handler = getattr(tool, "handler", None)
        if handler is not None and getattr(handler, "__module__", None) == old:
            tool.handler_module_path = __name__
            try:
                handler.__module__ = __name__
            except Exception:  # noqa: BLE001
                pass


_adopt_adapter_handlers()

__all__ = ["Cs2ResultsPlugin"]
