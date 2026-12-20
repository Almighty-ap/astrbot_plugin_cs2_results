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

__all__ = ["Cs2ResultsPlugin"]
