"""Shared warm-beige HLTV visual design system and auto-escaping HTML primitives.

Every Wave 2 card builder should compose HTML using the shared ``BASE_CSS``
classes and helpers exported here so that:
- All cards share one cohesive warm-beige paper aesthetic (``#F6F3EC`` page,
  ``#FFFDF9`` card surface, ``#1C1917`` ink, ``#C8622E`` terracotta accent).
- Every untrusted text value is escaped by default via :func:`esc`, while
  intentional HTML fragments are explicitly typed with :class:`RawHtml`.
- Layout regressions (horizontal negative-x clipping on wide cards, fixed
  228px command pill overlaps) are eliminated at the stylesheet level.
"""

from __future__ import annotations

import base64
import html as _html
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# ── Warm-beige HLTV visual palette ──────────────────────────────────────────
PAGE = "#F6F3EC"  # Outer paper canvas
CARD = "#FFFDF9"  # Elevated card surface
PANEL = "#F0ECE3"  # Recessed panel / table header background
INNER = "#FCFBF7"  # Inner sub-card / chip surface
INNER2 = "#F3EFE7"  # Pending chip / neutral subtle pill background
INK = "#1C1917"  # Primary ink
ROW = "#38352E"  # Body / player name text
DARK = "#26231C"  # Dark circular emblem background
DARK2 = "#2A251C"  # Small dark emblem background
SUB = "#78716C"  # Secondary text
MUTE = "#8C8578"  # Muted labels
FAINT = "#A8A29E"  # Footnotes / timestamps
FAINT2 = "#9B9488"  # TBD team / trailing score
FAINT3 = "#B4AEA1"  # Dashes / placeholders
ACCENT = "#C8622E"  # Signature terracotta accent
ACCENT_RGB = "200,98,46"
ACCENT_D = "#A64E22"  # Deeper terracotta for high-contrast text
ACCENT_BG = "#F5E9E1"  # Light terracotta highlight wash
GOOD = "#5E7052"  # Olive green (rating >= 1.0 / qualified / positive delta)
BAD = "#BB5A40"  # Terracotta red (rating < 1.0 / eliminated / negative delta)
WIN_C = "#9C4529"  # WIN tag text
LOSE_C = "#615A4C"  # LOSE tag text
GOOD_BG = "rgba(94,112,82,0.11)"
GOOD_BD = "rgba(94,112,82,0.30)"
BAD_BG = "rgba(187,90,64,0.09)"
BAD_BD = "rgba(187,90,64,0.28)"
WARN = "#B36B15"
WARN_BG = "rgba(212,139,40,0.12)"
WARN_BD = "rgba(212,139,40,0.30)"
STAR = "#C8963A"  # Major champion gold star
GOLD = "#D48B28"
SILVER = "#7A828A"
BRONZE = "#A56837"
BORDER = "rgba(28,25,23,0.08)"
BORDER_R = "rgba(28,25,23,0.07)"
BORDER_S = "rgba(28,25,23,0.06)"
LINE = "rgba(28,25,23,0.11)"
SHADOW = "0 1px 0 rgba(255,255,255,0.75) inset,0 24px 50px -30px rgba(28,25,23,0.28)"

FONT_FAMILY = (
    '"CS2 Card Sans","Hanken Grotesk","Noto Sans SC",-apple-system,'
    'BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Helvetica Neue",sans-serif'
)
FONT = FONT_FAMILY

COMPARE_THEMES: tuple[dict[str, str], ...] = (
    {
        "stroke": ACCENT,
        "text": ACCENT_D,
        "bg": ACCENT_BG,
        "fill": "rgba(200,98,46,0.22)",
        "border": "rgba(200,98,46,0.34)",
    },
    {
        "stroke": "#4A6984",
        "text": "#355068",
        "bg": "#E7EFF5",
        "fill": "rgba(74,105,132,0.22)",
        "border": "rgba(74,105,132,0.34)",
    },
    {
        "stroke": GOOD,
        "text": "#45543B",
        "bg": "#E9EFE6",
        "fill": "rgba(94,112,82,0.22)",
        "border": "rgba(94,112,82,0.34)",
    },
)

RADAR_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("Firepower", "火力"),
    ("Entrying", "突破"),
    ("Trading", "补枪"),
    ("Opening", "首杀"),
    ("Closing", "残局"),
    ("Sniping", "狙击"),
)

# ── Local font loading (cached once per process) ────────────────────────────
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FONT_DIR = _REPO_ROOT / "assets" / "fonts"
FONT_MARKER_START = "/* cs2-inline-font-start */"
FONT_MARKER_END = "/* cs2-inline-font-end */"


def find_font_file(font_dir: Path | None = None) -> Path | None:
    """Return custom local ``.ttf`` if present, else bundled Hanken Grotesk."""
    base = font_dir or DEFAULT_FONT_DIR
    local_dir = base / "local"
    if local_dir.is_dir():
        local_fonts = sorted(local_dir.glob("*.ttf"))
        if local_fonts:
            return local_fonts[0]
    default_font = base / "HankenGrotesk-Variable.ttf"
    if default_font.is_file():
        return default_font
    return None


@lru_cache(maxsize=4)
def _cached_font_face(font_dir_str: str, use_file_uri: bool) -> str:
    font_path = find_font_file(Path(font_dir_str))
    if font_path is None:
        return ""
    if use_file_uri:
        src = f"url({font_path.resolve().as_uri()})"
    else:
        try:
            encoded = base64.b64encode(font_path.read_bytes()).decode("ascii")
        except OSError:
            return ""
        src = f"url(data:font/ttf;base64,{encoded})"
    return (
        f"{FONT_MARKER_START}\n"
        "@font-face{"
        "font-family:'CS2 Card Sans';"
        f"src:{src} format('truetype');"
        "font-weight:100 900;font-style:normal;font-display:swap;"
        "}\n"
        f"{FONT_MARKER_END}\n"
    )


def font_face_css(*, font_dir: Path | None = None, use_file_uri: bool = False) -> str:
    """Return cached ``@font-face`` CSS for local offline rendering."""
    resolved = str((font_dir or DEFAULT_FONT_DIR).resolve())
    return _cached_font_face(resolved, use_file_uri)


def clear_font_cache() -> None:
    """Clear the cached ``@font-face`` payload (useful in tests or hot reload)."""
    _cached_font_face.cache_clear()


# ── Auto-escaping primitives & URL sanitization ─────────────────────────────
class RawHtml(str):
    """Typed marker for intentional, already-safe HTML fragments.

    Passing a plain ``str`` into :func:`esc` or any component helper escapes it
    automatically; wrapping a trusted fragment in ``RawHtml(...)`` preserves it
    verbatim without double-escaping.
    """

    __slots__ = ()


_SAFE_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|webp|gif|avif|svg\+xml);base64,[A-Za-z0-9+/=]+$",
    re.ASCII,
)
_CTRL_OR_WS_RE = re.compile(r"[\x00-\x20\x7f]")
_UNSAFE_CSS_TAG_RE = re.compile(r"<\s*/?\s*(?:style|script)\b", re.IGNORECASE)
_SAFE_CSS_PAD_RE = re.compile(r"^[0-9a-zA-Z.%(),\s-]+$")
_SIGNED_NUM_RE = re.compile(r"^([+-])(\d+(?:\.\d+)?)$")
_UNSIGNED_POS_RE = re.compile(r"^(\d+(?:\.\d+)?)$")


def esc(value: object) -> RawHtml:
    """Escape any non-``RawHtml`` value for safe HTML text/attribute insertion."""
    if isinstance(value, RawHtml):
        return value
    if value is None:
        return RawHtml("")
    return RawHtml(_html.escape(str(value), quote=True))


def esc_text(value: object) -> RawHtml:
    """Unconditionally escape ``value`` as plain text even if typed ``RawHtml``."""
    if value is None:
        return RawHtml("")
    return RawHtml(_html.escape(str(value), quote=True))


def join_html(parts: Iterable[object], sep: str | RawHtml = "") -> RawHtml:
    """Join fragments while auto-escaping every non-``RawHtml`` item."""
    escaped_sep = str(esc(sep))
    return RawHtml(escaped_sep.join(str(esc(part)) for part in parts))


def safe_url(
    url: str | None,
    *,
    allow_data_image: bool = True,
    allow_http: bool = True,
) -> str:
    """Validate a URL for safe embedding in HTML attributes.

    Allows only clean ``http(s)://`` URLs (no credentials, no control chars or
    whitespace) and strictly base64-encoded ``data:image/...`` URIs. Rejects
    ``javascript:``, ``vbscript:``, ``file:``, ``data:text/html``, and malformed
    values by returning ``""``.
    """
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if _CTRL_OR_WS_RE.search(cleaned):
        return ""
    lower = cleaned.lower()
    if lower.startswith("data:"):
        if not allow_data_image:
            return ""
        if _SAFE_DATA_IMAGE_RE.fullmatch(cleaned):
            return cleaned
        return ""
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return ""
    if not allow_http:
        return ""
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return ""
    return cleaned


def image_data_uri(data: bytes | None) -> str:
    """Sniff image bytes (PNG/JPEG/GIF/WEBP/SVG) and return a base64 data URI."""
    if not data:
        return ""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif data[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        mime = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        head = data[:256].lstrip().lstrip(b"\xef\xbb\xbf").lstrip().lower()
        if head.startswith((b"<?xml", b"<svg")) or b"<svg" in head:
            mime = "image/svg+xml"
        else:
            mime = "image/png"
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _sanitize_css(css: str) -> str:
    """Prevent premature ``</style>`` breakout or ``<script>`` injection inside CSS."""
    if not css:
        return ""
    return _UNSAFE_CSS_TAG_RE.sub("/*blocked*/", css)


# ── Context-scoped lookup hooks (decoupled from storage layer) ──────────────
LogoResolver = Callable[[str], str | None]
_VRS_RANKS: ContextVar[Mapping[str, int] | None] = ContextVar("cs2_vrs_ranks", default=None)
_LOGO_RESOLVER: ContextVar[LogoResolver | None] = ContextVar("cs2_logo_resolver", default=None)


@contextmanager
def vrs_scope(ranks: Mapping[str, int] | None):
    """Bind a normalized team-name -> VRS rank map for nested card builders."""
    normalized = (
        {str(k).strip().casefold(): int(v) for k, v in ranks.items() if k and v}
        if ranks
        else None
    )
    token = _VRS_RANKS.set(normalized)
    try:
        yield
    finally:
        _VRS_RANKS.reset(token)


def lookup_vrs_rank(name: str) -> int | None:
    """Look up a team's VRS world rank from the active :func:`vrs_scope`."""
    ranks = _VRS_RANKS.get()
    if not ranks or not name:
        return None
    return ranks.get(name.strip().casefold())


@contextmanager
def logo_resolver_scope(resolver: LogoResolver | None):
    """Bind a logo URL -> ``data:image/...`` resolver for nested card builders."""
    token = _LOGO_RESOLVER.set(resolver)
    try:
        yield
    finally:
        _LOGO_RESOLVER.reset(token)


def resolve_logo_uri(
    logo: str | bytes | None,
    *,
    resolver: LogoResolver | None = None,
    allow_remote: bool = False,
) -> str:
    """Resolve raw bytes, a ``data:image/`` URI, or a cached URL into a safe src."""
    if logo is None:
        return ""
    if isinstance(logo, (bytes, bytearray)):
        return image_data_uri(bytes(logo))
    if not isinstance(logo, str):
        return ""
    raw = logo.strip()
    if not raw:
        return ""
    if raw.lower().startswith("data:"):
        return safe_url(raw, allow_data_image=True, allow_http=False)
    active_resolver = resolver if resolver is not None else _LOGO_RESOLVER.get()
    if active_resolver is not None:
        try:
            resolved = active_resolver(raw)
        except Exception:  # noqa: BLE001
            resolved = None
        if resolved:
            return safe_url(resolved, allow_data_image=True, allow_http=allow_remote)
    if allow_remote:
        return safe_url(raw, allow_data_image=True, allow_http=True)
    return ""


# ── Shared stylesheet (BASE_CSS) ────────────────────────────────────────────
# Note: Never place adjacent double-braces in BASE_CSS so remote Jinja2 T2I
# templates cannot misinterpret CSS as template expressions.
BASE_CSS = f"""
:root {{
  --cs2-page: {PAGE};
  --cs2-card: {CARD};
  --cs2-panel: {PANEL};
  --cs2-inner: {INNER};
  --cs2-inner2: {INNER2};
  --cs2-ink: {INK};
  --cs2-row: {ROW};
  --cs2-dark: {DARK};
  --cs2-dark2: {DARK2};
  --cs2-sub: {SUB};
  --cs2-mute: {MUTE};
  --cs2-faint: {FAINT};
  --cs2-faint2: {FAINT2};
  --cs2-faint3: {FAINT3};
  --cs2-accent: {ACCENT};
  --cs2-accent-d: {ACCENT_D};
  --cs2-accent-bg: {ACCENT_BG};
  --cs2-good: {GOOD};
  --cs2-good-bg: {GOOD_BG};
  --cs2-good-bd: {GOOD_BD};
  --cs2-bad: {BAD};
  --cs2-bad-bg: {BAD_BG};
  --cs2-bad-bd: {BAD_BD};
  --cs2-warn: {WARN};
  --cs2-warn-bg: {WARN_BG};
  --cs2-warn-bd: {WARN_BD};
  --cs2-win: {WIN_C};
  --cs2-lose: {LOSE_C};
  --cs2-star: {STAR};
  --cs2-border: {BORDER};
  --cs2-border-r: {BORDER_R};
  --cs2-border-s: {BORDER_S};
  --cs2-line: {LINE};
  --cs2-shadow: {SHADOW};
}}
* {{ margin: 0; padding: 0; box-sizing: border-box; }}
html, body {{
  background: var(--cs2-page);
  color: var(--cs2-ink);
  font-family: {FONT_FAMILY};
  width: 100%;
  min-width: fit-content;
  height: auto;
  min-height: fit-content;
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}}
/* Block layout + auto horizontal margins prevents negative-x clipping on wide cards. */
.cs2-page {{
  background: var(--cs2-page);
  padding: 36px 44px;
  width: 100%;
  min-width: fit-content;
  display: block;
}}
.card {{
  width: 100%;
  max-width: 1200px;
  margin: 0 auto;
  background: var(--cs2-card);
  border: 1px solid var(--cs2-border);
  border-radius: 24px;
  box-shadow: var(--cs2-shadow);
  padding: 40px 44px 36px;
}}
.hdr {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}}
.hdr-left {{
  display: flex;
  align-items: center;
  gap: 18px;
  min-width: 0;
  flex: 1;
}}
.hdr-main {{
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}}
.hdr-title {{
  font-size: 29px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.35px;
  line-height: 1.15;
  overflow-wrap: anywhere;
}}
.hdr-sub {{
  font-size: 16px;
  color: var(--cs2-sub);
  font-weight: 500;
  line-height: 1.35;
}}
.hdr-right {{
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
  flex: none;
  text-align: right;
}}
.card-body {{
  margin-top: 24px;
}}
.card-body-flush {{
  margin-top: 0;
}}
.ftr {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-top: 30px;
  padding-top: 18px;
  border-top: 1px solid var(--cs2-border);
  font-size: 14px;
}}
.ftr-left {{
  color: var(--cs2-faint);
  min-width: 0;
}}
.ftr-time {{
  color: var(--cs2-faint);
  font-variant-numeric: tabular-nums;
}}
.ftr-right {{
  color: var(--cs2-mute);
  flex: none;
  white-space: nowrap;
}}
.sec-hdr {{
  display: flex;
  align-items: baseline;
  gap: 11px;
  margin-top: 28px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--cs2-line);
}}
.sec-cn {{
  font-size: 20px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.25px;
}}
.sec-en {{
  font-size: 13.5px;
  font-weight: 500;
  color: var(--cs2-mute);
  letter-spacing: 0.3px;
}}
.panel {{
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 20px 24px;
}}
.inner-card {{
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  overflow: hidden;
}}
.callout {{
  background: var(--cs2-accent-bg);
  border: 1px solid rgba({ACCENT_RGB},0.22);
  border-radius: 16px;
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  gap: 11px;
}}
.pill {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border-radius: 999px;
  padding: 4px 11px;
  font-size: 12.5px;
  font-weight: 700;
  line-height: 1.25;
  white-space: nowrap;
  flex: none;
  font-variant-numeric: tabular-nums;
}}
.pill-accent {{
  background: var(--cs2-accent-bg);
  color: var(--cs2-accent-d);
  border: 1px solid rgba({ACCENT_RGB},0.24);
}}
.pill-good {{
  background: var(--cs2-good-bg);
  color: var(--cs2-good);
  border: 1px solid var(--cs2-good-bd);
}}
.pill-bad {{
  background: var(--cs2-bad-bg);
  color: var(--cs2-bad);
  border: 1px solid var(--cs2-bad-bd);
}}
.pill-warn {{
  background: var(--cs2-warn-bg);
  color: var(--cs2-warn);
  border: 1px solid var(--cs2-warn-bd);
}}
.pill-muted {{
  background: var(--cs2-panel);
  color: var(--cs2-sub);
  border: 1px solid var(--cs2-border);
}}
.pill-live {{
  background: var(--cs2-accent-bg);
  color: var(--cs2-accent-d);
  border: 1px solid rgba({ACCENT_RGB},0.26);
  letter-spacing: 0.4px;
}}
.pill-dot {{
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--cs2-accent);
  flex: none;
}}
.badge {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
}}
.logo-box {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
}}
.logo-img {{
  object-fit: contain;
  display: block;
}}
.badge-circle {{
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  flex: none;
  line-height: 1;
}}
.badge-dim {{
  filter: grayscale(100%);
  opacity: 0.4;
}}
.tbl {{
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  overflow: hidden;
  background: var(--cs2-inner);
}}
.tbl-win {{
  border: 1.5px solid rgba({ACCENT_RGB},0.50);
}}
.tbl-head {{
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 14px 18px;
  background: var(--cs2-panel);
  border-bottom: 1px solid var(--cs2-border-r);
}}
.tbl-head-win {{
  background: var(--cs2-accent-bg);
  border-bottom-color: rgba({ACCENT_RGB},0.25);
}}
.tbl-head-lose {{
  background: var(--cs2-panel);
  border-bottom-color: var(--cs2-border-r);
}}
.tbl-row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  border-top: 1px solid var(--cs2-border-s);
}}
.tbl-row:first-child {{
  border-top: none;
}}
.tbl-empty {{
  padding: 16px 20px;
  color: var(--cs2-faint);
  font-size: 15px;
}}
.team-row {{
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
  position: relative;
}}
.team-row:last-child {{
  border-bottom: none;
}}
.team-main {{
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
}}
.team-name {{
  font-size: 15.5px;
  font-weight: 600;
  color: var(--cs2-ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}}
.team-meta {{
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
}}
.team-sub {{
  font-size: 12px;
  color: var(--cs2-mute);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}}
.score-pill {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  padding: 4px 12px;
  border-radius: 10px;
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  font-size: 15px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  flex: none;
}}
.score-big {{
  font-size: 46px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  letter-spacing: 1px;
  line-height: 1;
}}
.score-win {{ color: var(--cs2-accent); }}
.score-lose {{ color: var(--cs2-faint2); }}
.score-sep {{ color: var(--cs2-faint3); font-weight: 500; }}
.tabular {{ font-variant-numeric: tabular-nums; }}
.rating-good {{ color: var(--cs2-good); font-weight: 600; font-variant-numeric: tabular-nums; }}
.rating-bad {{ color: var(--cs2-bad); font-weight: 600; font-variant-numeric: tabular-nums; }}
.win-tag {{
  font-size: 12.5px;
  font-weight: 800;
  letter-spacing: 0.8px;
  color: var(--cs2-win);
  flex: none;
}}
.lose-tag {{
  font-size: 12.5px;
  font-weight: 800;
  letter-spacing: 0.8px;
  color: var(--cs2-lose);
  flex: none;
}}
.vrs-tag {{
  flex: none;
  font-weight: 600;
  color: var(--cs2-mute);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.2px;
}}
.vrs-tag-dim {{
  color: var(--cs2-faint3);
}}
.stars-wrap {{
  display: inline-flex;
  align-items: center;
  gap: 1.5px;
  flex: none;
}}
.stars-right {{ margin-left: 6px; }}
.stars-left {{ margin-right: 6px; }}
.rank-medal {{
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 800;
  flex: none;
  font-variant-numeric: tabular-nums;
}}
.rank-1 {{
  background: {GOLD};
  color: #FFFFFF;
  font-size: 14px;
  box-shadow: 0 3px 8px -2px rgba(212,139,40,0.55);
}}
.rank-2 {{
  background: {SILVER};
  color: #FFFFFF;
  font-size: 14px;
  box-shadow: 0 3px 8px -2px rgba(122,130,138,0.55);
}}
.rank-3 {{
  background: {BRONZE};
  color: #FFFFFF;
  font-size: 14px;
  box-shadow: 0 3px 8px -2px rgba(165,104,55,0.55);
}}
.rank-n {{
  background: var(--cs2-panel);
  color: var(--cs2-sub);
  font-size: 12px;
  font-weight: 700;
}}
/* Flex-wrap + auto width fixes the legacy 228px fixed command-pill overlap bug. */
.cmd-row {{
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 10px 18px;
  padding: 14px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
}}
.cmd-row:last-child {{
  border-bottom: none;
}}
.cmd-pill-wrap {{
  flex: 0 1 auto;
  min-width: 240px;
  max-width: 100%;
}}
.cmd-pill {{
  display: inline-block;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 9px;
  padding: 6px 13px;
  font-size: 16px;
  font-weight: 600;
  color: var(--cs2-accent-d);
  line-height: 1.3;
  white-space: normal;
  overflow-wrap: anywhere;
}}
.cmd-desc {{
  flex: 1 1 320px;
  min-width: 0;
  font-size: 16.5px;
  color: var(--cs2-row);
  line-height: 1.45;
}}
.cmd-tag {{
  display: inline-block;
  margin-left: 8px;
  background: var(--cs2-panel);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 12px;
  font-weight: 600;
  color: var(--cs2-mute);
  vertical-align: middle;
  white-space: nowrap;
}}
.grid-2 {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; }}
.grid-3 {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }}
.flex-row {{ display: flex; align-items: center; gap: 10px; }}
.flex-between {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; }}
.flex-col {{ display: flex; flex-direction: column; gap: 6px; }}
.truncate {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }}
.muted {{ color: var(--cs2-mute); }}
.faint {{ color: var(--cs2-faint); }}
.accent {{ color: var(--cs2-accent); }}
.accent-strong {{ color: var(--cs2-accent); font-weight: 600; }}
.win-overlay {{ position: absolute; z-index: 0; pointer-events: none; }}
.win-overlay-smooth {{ position: absolute; inset: 0; }}
.win-overlay-pixels {{ position: absolute; inset: 0; }}
""".strip()


# ── Shared vector constants ─────────────────────────────────────────────────
_STAR_PATH = (
    "M12 2.6l2.95 5.98 6.6.96-4.78 4.66 1.13 6.57L12 17.67"
    "l-5.9 3.1 1.13-6.57L2.45 9.54l6.6-.96z"
)
_HLTV_SWOOSH = (
    "M20.87 7.83 C20.09 8.48 17.65 10.78 15.91 12.0 C14.17 13.22 11.52 14.44 10.43 15.13 "
    "C9.34 15.83 9.56 15.74 9.39 16.17 C9.22 16.61 9.22 17.3 9.39 17.74 "
    "C9.56 18.17 10.82 18.61 10.43 18.78 C10.04 18.95 7.78 19.04 7.04 18.78 "
    "C6.3 18.52 6.13 17.7 6.0 17.22 C5.87 16.74 5.83 16.39 6.26 15.91 "
    "C6.69 15.43 7.48 14.87 8.61 14.35 C9.74 13.83 11.78 13.3 13.04 12.78 "
    "C14.3 12.26 14.91 12.0 16.17 11.22 C17.43 10.44 19.83 8.65 20.61 8.09 "
    "C21.39 7.52 21.65 7.18 20.87 7.83 Z"
)
_HLTV_DOTS: tuple[tuple[float, float, float], ...] = (
    (4.67, 17.50, 0.78),
    (4.30, 13.27, 0.66),
    (5.97, 9.27, 0.62),
    (9.00, 6.78, 0.52),
    (12.26, 6.45, 0.46),
    (14.87, 7.04, 0.42),
    (16.57, 8.22, 0.34),
)
_HLTV_TF = "translate(12 12) scale(1.26) translate(-12.24 -12.48)"
_CHECK_PATTERN = "conic-gradient(#000 0 25%,#0000 0 50%,#000 0 75%,#0000 0)"
_DEFAULT_FOOTER_RIGHT = RawHtml('HLTV · <span class="accent-strong">hltv.org</span>')


# ── Component builders (all return RawHtml; all text escaped by default) ───
def rating_color(rating: float) -> str:
    """Return olive green for rating >= 1.0 and terracotta red otherwise."""
    return GOOD if float(rating) >= 1.0 else BAD


def badge_circle(
    text: str,
    *,
    size: int = 28,
    bg: str = DARK2,
    fg: str = CARD,
    dim: bool = False,
) -> RawHtml:
    """Render a circular monogram fallback emblem."""
    px = max(12, int(size))
    initial = ((text or "").strip()[:1] or "?").upper()
    fs = max(9, round(px * 0.42))
    dim_cls = " badge-dim" if dim else ""
    return RawHtml(
        f'<span class="badge-circle{dim_cls}" '
        f'style="width:{px}px;height:{px}px;background:{esc_text(bg)};'
        f'color:{esc_text(fg)};font-size:{fs}px;">{esc_text(initial)}</span>'
    )


def team_logo_img(
    logo: str | bytes | None,
    name: str = "",
    *,
    size: int = 28,
    dim: bool = False,
    bg: str = DARK2,
    fg: str = CARD,
    resolver: LogoResolver | None = None,
    circle_fallback: bool = True,
    allow_remote: bool = False,
) -> RawHtml:
    """Render a safe team/event logo image or circular initial fallback.

    Accepts pre-encoded ``data:image/...`` URIs, raw image ``bytes``, or URLs
    resolved via ``resolver`` / :func:`logo_resolver_scope`. Untrusted or
    unresolved URLs gracefully fall back to :func:`badge_circle` so offline
    rendering never produces broken-image icons.
    """
    px = max(12, int(size))
    uri = resolve_logo_uri(logo, resolver=resolver, allow_remote=allow_remote)
    if uri:
        dim_cls = " badge-dim" if dim else ""
        return RawHtml(
            f'<span class="logo-box{dim_cls}" style="width:{px}px;height:{px}px;">'
            f'<img class="logo-img" src="{esc_text(uri)}" width="{px}" height="{px}" alt="">'
            f"</span>"
        )
    if circle_fallback:
        return badge_circle(name, size=px, bg=bg, fg=fg, dim=dim)
    return RawHtml("")


def player_photo(
    data: bytes | str | None,
    name: str = "",
    *,
    width: int = 84,
    height: int = 104,
) -> RawHtml:
    """Render a framed player portrait (bytes/data URI) or monogram fallback."""
    w = max(32, int(width))
    h = max(32, int(height))
    uri = resolve_logo_uri(data)
    if uri:
        return RawHtml(
            f'<div style="width:{w}px;height:{h}px;flex:none;background:{DARK};'
            f'border-radius:18px;overflow:hidden;display:flex;align-items:flex-end;'
            f'justify-content:center;">'
            f'<img src="{esc_text(uri)}" style="display:block;width:100%;height:100%;'
            f'object-fit:contain;object-position:center bottom;" alt=""></div>'
        )
    return badge_circle(name, size=w, bg=DARK, fg=CARD)


def hltv_brand_badge(size: int = 60) -> RawHtml:
    """Render the terracotta rounded-square HLTV swoosh emblem."""
    px = max(24, int(size))
    radius = round(px * 0.28)
    icon = round(px * 0.52)
    dots = "".join(f'<circle cx="{x}" cy="{y}" r="{r}"/>' for x, y, r in _HLTV_DOTS)
    return RawHtml(
        f'<span class="badge" style="width:{px}px;height:{px}px;border-radius:{radius}px;'
        f"background:{ACCENT};box-shadow:0 5px 14px -5px rgba({ACCENT_RGB},0.65);\">"
        f'<svg width="{icon}" height="{icon}" viewBox="0 0 24 24" fill="{CARD}">'
        f'<g transform="{_HLTV_TF}"><path d="{_HLTV_SWOOSH}"/>{dots}</g></svg></span>'
    )


def trophy_badge(size: int = 60) -> RawHtml:
    """Render the terracotta rounded-square trophy icon for rankings/finales."""
    px = max(24, int(size))
    radius = round(px * 0.28)
    icon = round(px * 0.53)
    return RawHtml(
        f'<span class="badge" style="width:{px}px;height:{px}px;border-radius:{radius}px;'
        f"background:{ACCENT};box-shadow:0 5px 14px -5px rgba({ACCENT_RGB},0.65);\">"
        f'<svg width="{icon}" height="{icon}" viewBox="0 0 24 24" fill="{CARD}">'
        '<path d="M19 5h-2V3H7v2H5c-1.1 0-2 .9-2 2v1c0 2.55 1.92 4.63 4.39 4.94'
        "A5.01 5.01 0 0 0 11 15.9V19H8v2h8v-2h-3v-3.1"
        "c1.78-.46 3.19-1.93 3.61-3.96C19.08 11.63 21 9.55 21 7V7"
        "c0-1.1-.9-2-2-2zM5 8V7h2v3.82C5.84 10.4 5 9.3 5 8zm14 0"
        'c0 1.3-.84 2.4-2 2.82V7h2v1z"/></svg></span>'
    )


def major_stars(count: int, *, size: int = 11, side: str = "right") -> RawHtml:
    """Render ``count`` gold SVG Major championship stars (empty if <= 0)."""
    n = min(max(int(count or 0), 0), 20)
    if n <= 0:
        return RawHtml("")
    px = max(8, int(size))
    star = (
        f'<svg viewBox="0 0 24 24" width="{px}" height="{px}" fill="{STAR}" '
        f'style="display:block;flex:none;"><path d="{_STAR_PATH}"/></svg>'
    )
    side_cls = "stars-left" if side == "left" else "stars-right"
    return RawHtml(f'<span class="stars-wrap {side_cls}">{star * n}</span>')


def vrs_badge(
    rank: int | None = None,
    *,
    name: str | None = None,
    delta: int | None = None,
    size: float = 12.5,
    dim: bool = False,
    pill: bool = False,
) -> RawHtml:
    """Render a Valve VRS world rank tag (``#12``) or rank-change pill.

    When ``rank`` is omitted and ``name`` is given, looks up the team's rank in
    the active :func:`vrs_scope`.
    """
    resolved_rank = rank if rank is not None else (lookup_vrs_rank(name) if name else None)
    if resolved_rank is None or int(resolved_rank) <= 0:
        return RawHtml("")
    rk = int(resolved_rank)
    if pill or delta is not None:
        if delta is not None and delta > 0:
            cls = "pill pill-good"
            delta_html = f'<span style="font-size:11.5px;margin-left:2px;">{delta:+d}</span>'
        elif delta is not None and delta < 0:
            cls = "pill pill-bad"
            delta_html = f'<span style="font-size:11.5px;margin-left:2px;">{delta:+d}</span>'
        else:
            cls = "pill pill-muted"
            delta_html = ""
        return RawHtml(f'<span class="{cls}">#{rk}{delta_html}</span>')
    cls = "vrs-tag vrs-tag-dim" if dim else "vrs-tag"
    fs = max(9.0, float(size))
    return RawHtml(f'<span class="{cls}" style="font-size:{fs:g}px;">#{rk}</span>')


def delta_pill(
    delta: int | float | str | None,
    *,
    prefix_arrow: bool = True,
    unit: str = "",
) -> RawHtml:
    """Render a signed rank/point/stat change pill (``↑3``, ``↓2``, ``NEW``, ``-``)."""
    if delta is None:
        return RawHtml("")
    unit_escaped = str(esc_text(unit)) if unit else ""

    if isinstance(delta, (int, float)) and not isinstance(delta, bool):
        if delta > 0:
            num_txt = f"{delta:g}" if isinstance(delta, float) else str(delta)
            prefix = "↑" if prefix_arrow else "+"
            return RawHtml(f'<span class="pill pill-good">{prefix}{num_txt}{unit_escaped}</span>')
        if delta < 0:
            abs_val = abs(delta)
            num_txt = f"{abs_val:g}" if isinstance(abs_val, float) else str(abs_val)
            prefix = "↓" if prefix_arrow else "-"
            return RawHtml(f'<span class="pill pill-bad">{prefix}{num_txt}{unit_escaped}</span>')
        return RawHtml('<span class="faint tabular" style="font-weight:700;padding:0 3px;">-</span>')

    text = str(delta).strip()
    if not text:
        return RawHtml("")
    upper = text.upper()
    if upper == "NEW":
        return RawHtml('<span class="pill pill-warn">NEW</span>')
    if text in ("-", "—", "0", "+0", "-0", "±0"):
        return RawHtml('<span class="faint tabular" style="font-weight:700;padding:0 3px;">-</span>')

    signed_match = _SIGNED_NUM_RE.fullmatch(text)
    if signed_match:
        sign, digits = signed_match.groups()
        if float(digits) == 0.0:
            return RawHtml(
                '<span class="faint tabular" style="font-weight:700;padding:0 3px;">-</span>'
            )
        if sign == "+":
            prefix = "↑" if prefix_arrow else "+"
            return RawHtml(f'<span class="pill pill-good">{prefix}{digits}{unit_escaped}</span>')
        prefix = "↓" if prefix_arrow else "-"
        return RawHtml(f'<span class="pill pill-bad">{prefix}{digits}{unit_escaped}</span>')

    pos_match = _UNSIGNED_POS_RE.fullmatch(text)
    if pos_match:
        digits = pos_match.group(1)
        if float(digits) > 0.0:
            prefix = "↑" if prefix_arrow else "+"
            return RawHtml(f'<span class="pill pill-good">{prefix}{digits}{unit_escaped}</span>')
        return RawHtml('<span class="faint tabular" style="font-weight:700;padding:0 3px;">-</span>')

    return RawHtml(f'<span class="pill pill-muted">{esc_text(text)}{unit_escaped}</span>')


def section_header(title_cn: str, title_en: str = "") -> RawHtml:
    """Render a section heading with Chinese title, English subtitle, and rule."""
    en_html = f'<span class="sec-en">{esc(title_en)}</span>' if title_en else ""
    return RawHtml(f'<div class="sec-hdr"><span class="sec-cn">{esc(title_cn)}</span>{en_html}</div>')


def status_pill(status: str) -> RawHtml:
    """Render an event/match status pill (live/upcoming/concluded/custom)."""
    raw = (status or "").strip()
    if not raw:
        return RawHtml("")
    lower = raw.lower()
    if lower in ("live", "ongoing"):
        return RawHtml(
            '<span class="pill pill-live"><span class="pill-dot"></span>进行中</span>'
        )
    label = {"upcoming": "即将开始", "concluded": "已结束", "finished": "已结束"}.get(lower, raw)
    return RawHtml(f'<span class="pill pill-muted">{esc_text(label)}</span>')


def score_pill(
    score1: object,
    score2: object,
    *,
    winner: str | None = None,
    sep: str = "–",
) -> RawHtml:
    """Render a tabular score pill with automatic escaping and winner emphasis."""
    c1 = "score-win" if winner == "team1" else ("score-lose" if winner == "team2" else "")
    c2 = "score-win" if winner == "team2" else ("score-lose" if winner == "team1" else "")
    s1 = f'<span class="{c1}">{esc(score1)}</span>' if c1 else str(esc(score1))
    s2 = f'<span class="{c2}">{esc(score2)}</span>' if c2 else str(esc(score2))
    return RawHtml(
        f'<span class="score-pill">{s1}<span class="score-sep">{esc(sep)}</span>{s2}</span>'
    )


def rank_medal(rank: int) -> RawHtml:
    """Render a #1/#2/#3 gold/silver/bronze medal or neutral rank badge."""
    rk = max(0, int(rank))
    cls = {1: "rank-1", 2: "rank-2", 3: "rank-3"}.get(rk, "rank-n")
    return RawHtml(f'<span class="rank-medal {cls}">{rk}</span>')


def cmd_row(cmd: str, desc: str | RawHtml, *, tag: str = "") -> RawHtml:
    """Render a responsive help command row without fixed-width pill overlap."""
    tag_html = f'<span class="cmd-tag">{esc_text(tag)}</span>' if tag else ""
    return RawHtml(
        '<div class="cmd-row">'
        f'<div class="cmd-pill-wrap"><span class="cmd-pill">{esc_text(cmd)}</span></div>'
        f'<div class="cmd-desc">{esc(desc)}{tag_html}</div>'
        "</div>"
    )


def win_overlay(
    *,
    anchor: str = "left:0;",
    width: str = "50%",
    fade: str = "to right",
    wash: str = "",
    band: str = "",
    dot_alpha: float = 0.42,
    pixel_size: int = 7,
    inset: str = "top:0;bottom:0;",
) -> RawHtml:
    """Render the signature terracotta pixelated fade overlay behind winning teams."""
    px = max(3, int(pixel_size))
    alpha = max(0.0, min(1.0, float(dot_alpha)))
    wash_val = wash or f"rgba({ACCENT_RGB},0.20) 0%,rgba({ACCENT_RGB},0) 70%"
    band_val = band or "transparent 16%,#000 40%,transparent 74%"
    smooth = (
        f'<div class="win-overlay-smooth" '
        f'style="background:linear-gradient({fade},{wash_val});"></div>'
    )
    pixels = (
        f'<div class="win-overlay-pixels" style="background:rgba({ACCENT_RGB},{alpha:g});'
        f"-webkit-mask-image:{_CHECK_PATTERN},linear-gradient({fade},{band_val});"
        f"-webkit-mask-size:{px}px {px}px,100% 100%;"
        "-webkit-mask-repeat:repeat,no-repeat;-webkit-mask-composite:source-in;"
        f"mask-image:{_CHECK_PATTERN},linear-gradient({fade},{band_val});"
        f"mask-size:{px}px {px}px,100% 100%;"
        'mask-repeat:repeat,no-repeat;mask-composite:intersect;"></div>'
    )
    return RawHtml(
        f'<div class="win-overlay" style="{inset}{anchor}width:{width};">'
        f"{smooth}{pixels}</div>"
    )


def _extract_role_map(item: Any, max_value: float) -> dict[str, float]:
    """Normalize a dict mapping or duck-typed ``.role_stats`` object into scores."""
    out: dict[str, float] = {}
    pairs: Iterable[tuple[Any, Any]]
    if isinstance(item, Mapping):
        pairs = item.items()
    else:
        role_stats = getattr(item, "role_stats", None)
        if role_stats is None:
            return out
        pairs = role_stats.items() if isinstance(role_stats, Mapping) else role_stats
    for label, val in pairs:
        if val is None:
            continue
        key = str(label or "").strip().casefold()
        if not key:
            continue
        try:
            score = max(0.0, min(float(val), max_value))
        except (TypeError, ValueError):
            continue
        out[key] = score
        if key == "clutching" and "closing" not in out:
            out["closing"] = score
        elif key == "closing" and "clutching" not in out:
            out["clutching"] = score
    return out


def render_radar_svg(
    series: Sequence[Mapping[str, float | int | None] | Any],
    *,
    dimensions: Sequence[tuple[str, str]] = RADAR_DIMENSIONS,
    themes: Sequence[Mapping[str, str]] = COMPARE_THEMES,
    max_value: float = 100.0,
    size: tuple[int, int] = (420, 340),
) -> RawHtml:
    """Render an inline overlapping hexagonal/polygonal SVG radar chart.

    Accepts either plain ``dict[str, int | float | None]`` mappings or duck-typed
    player profile objects exposing ``.role_stats``. Supports 1 to 3+ overlaid
    series cleanly with escaped labels and bounded numeric geometry.
    """
    dims = list(dimensions)
    if len(dims) < 3:
        dims = list(RADAR_DIMENSIONS)
    n_axes = len(dims)
    scale_max = max(1.0, float(max_value))
    vb_w = max(240, int(size[0]))
    vb_h = max(220, int(size[1]))
    cx = vb_w / 2.0
    cy = vb_h / 2.0 + 2.0
    radius = min(vb_w, vb_h) * 0.305

    role_maps = [_extract_role_map(item, scale_max) for item in series[:3]]
    angles = [-90.0 + i * (360.0 / n_axes) for i in range(n_axes)]
    unit_vecs = [(math.cos(math.radians(a)), math.sin(math.radians(a))) for a in angles]

    grid_polys: list[str] = []
    for level in (100, 80, 60, 40, 20):
        r = radius * (level / 100.0)
        pts = " ".join(f"{cx + r * ux:.1f},{cy + r * uy:.1f}" for ux, uy in unit_vecs)
        if level == 100:
            grid_polys.append(
                f'<polygon points="{pts}" fill="rgba(255,255,255,0.65)" '
                'stroke="rgba(28,25,23,0.14)" stroke-width="1.3"/>'
            )
        else:
            grid_polys.append(
                f'<polygon points="{pts}" fill="none" '
                'stroke="rgba(28,25,23,0.08)" stroke-width="1" stroke-dasharray="3 3"/>'
            )

    axis_lines = "".join(
        f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{cx + radius * ux:.1f}" '
        f'y2="{cy + radius * uy:.1f}" stroke="rgba(28,25,23,0.10)" stroke-width="1"/>'
        for ux, uy in unit_vecs
    )

    scale_ticks = "".join(
        f'<text x="{cx + 4:.1f}" y="{cy - radius * (lvl / 100.0) + 9:.1f}" '
        f'font-size="9.5" font-weight="600" fill="{FAINT}">{round(scale_max * lvl / 100)}</text>'
        for lvl in (40, 80)
    )

    active_themes = themes if themes else COMPARE_THEMES
    player_layers: list[str] = []
    for idx, rmap in enumerate(role_maps):
        th = active_themes[idx % len(active_themes)]
        stroke = esc_text(th.get("stroke", ACCENT))
        fill = esc_text(th.get("fill", f"rgba({ACCENT_RGB},0.22)"))
        vals = [rmap.get(en.casefold(), 0.0) for en, _ in dims]
        has_any = any(v > 0.0 for v in vals)
        if not has_any:
            continue
        coords: list[tuple[float, float]] = []
        for (ux, uy), v in zip(unit_vecs, vals, strict=True):
            ratio = max(v / scale_max, 0.04)
            r_val = radius * ratio
            coords.append((cx + r_val * ux, cy + r_val * uy))
        pts = " ".join(f"{vx:.1f},{vy:.1f}" for vx, vy in coords)
        player_layers.append(
            f'<polygon points="{pts}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="2.6" stroke-linejoin="round"/>'
        )
        for vx, vy in coords:
            player_layers.append(
                f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="4.0" '
                f'fill="{stroke}" stroke="{CARD}" stroke-width="1.5"/>'
            )

    vertex_labels: list[str] = []
    for (en, cn), (ux, uy) in zip(dims, unit_vecs, strict=True):
        if abs(ux) < 0.15 and uy < 0:
            lx, ly1, ly2, anchor = cx, cy - radius - 25.0, cy - radius - 10.0, "middle"
        elif abs(ux) < 0.15 and uy > 0:
            lx, ly1, ly2, anchor = cx, cy + radius + 17.0, cy + radius + 33.0, "middle"
        elif ux > 0:
            lx = cx + radius * ux + 12.0
            ly1 = cy + radius * uy - 4.0
            ly2 = cy + radius * uy + 12.0
            anchor = "start"
        else:
            lx = cx + radius * ux - 12.0
            ly1 = cy + radius * uy - 4.0
            ly2 = cy + radius * uy + 12.0
            anchor = "end"

        raw_vals = [rmap.get(en.casefold()) for rmap in role_maps]
        valid_vals = [v for v in raw_vals if v is not None]
        max_v = max(valid_vals) if valid_vals else None
        tspans: list[str] = []
        for idx, v in enumerate(raw_vals):
            if idx > 0:
                tspans.append(f'<tspan fill="{FAINT}" font-weight="600"> / </tspan>')
            th = active_themes[idx % len(active_themes)]
            txt_color = esc_text(th.get("text", ACCENT_D))
            if v is None:
                v_str = "—"
            elif abs(v - round(v)) < 1e-6:
                v_str = str(round(v))
            else:
                v_str = f"{v:.1f}"
            weight = "800" if (v is not None and max_v is not None and v == max_v) else "600"
            tspans.append(f'<tspan fill="{txt_color}" font-weight="{weight}">{v_str}</tspan>')

        label_text = f"{esc_text(cn)} {esc_text(en)}".strip()
        val_line = (
            f'<text x="{lx:.1f}" y="{ly2:.1f}" text-anchor="{anchor}" '
            f'font-size="12">{"".join(tspans)}</text>'
            if tspans
            else ""
        )
        vertex_labels.append(
            f'<text x="{lx:.1f}" y="{ly1:.1f}" text-anchor="{anchor}" '
            f'font-size="12" font-weight="700" fill="{INK}">{label_text}</text>'
            f"{val_line}"
        )

    return RawHtml(
        f'<svg viewBox="0 0 {vb_w} {vb_h}" width="100%" height="auto" '
        f'style="display:block;max-width:{vb_w}px;margin:0 auto;overflow:visible;">'
        f'{"".join(grid_polys)}{axis_lines}{scale_ticks}'
        f'{"".join(player_layers)}{"".join(vertex_labels)}</svg>'
    )


def card_shell(
    title: str | RawHtml,
    body: RawHtml | str,
    *,
    subtitle: str | RawHtml = "",
    footer_left: str | RawHtml = "",
    when_text: str = "",
    min_width: int = 920,
    extra_css: str = "",
    header_badge: RawHtml | None = None,
    header_right: RawHtml | None = None,
    footer_right: str | RawHtml | None = None,
    include_fonts: bool = True,
    pad: str = "",
) -> RawHtml:
    """Wrap card contents in the shared warm-beige HTML5 document shell.

    - Plain ``str`` arguments (``title``, ``subtitle``, ``body``, ``footer_left``,
      ``when_text``) are automatically HTML-escaped via :func:`esc`.
    - Intentional HTML fragments MUST be wrapped in :class:`RawHtml`.
    - Embeds ``data-min-width`` on the outer page wrapper so :class:`CardRenderer`
      automatically sizes the viewport without clipping wide cards.
    - Marks ``when_text`` with ``data-cs2-volatile="when"`` so the PNG LRU cache
      normalizes volatile footer timestamps instead of busting cache every minute.
    """
    safe_min_w = max(360, min(int(min_width), 2200))
    safe_max_w = max(1200, safe_min_w)

    font_css = font_face_css() if include_fonts else ""
    safe_extra = _sanitize_css(extra_css)
    style_block = f"<style>\n{font_css}{BASE_CSS}\n{safe_extra}\n</style>"

    # Optional standard header
    has_header = bool(title or subtitle or header_badge or header_right)
    if has_header:
        badge_html = str(esc(header_badge)) if header_badge else ""
        title_html = f'<div class="hdr-title">{esc(title)}</div>' if title else ""
        sub_html = f'<div class="hdr-sub">{esc(subtitle)}</div>' if subtitle else ""
        right_html = f'<div class="hdr-right">{esc(header_right)}</div>' if header_right else ""
        header_html = (
            '<header class="hdr">'
            f'<div class="hdr-left">{badge_html}'
            f'<div class="hdr-main">{title_html}{sub_html}</div></div>'
            f"{right_html}</header>"
        )
        body_cls = "card-body"
    else:
        header_html = ""
        body_cls = "card-body-flush"

    # Standard footer with volatile timestamp annotation
    ftr_right_val = _DEFAULT_FOOTER_RIGHT if footer_right is None else footer_right
    left_bits: list[str] = []
    if footer_left:
        left_bits.append(f"<span>{esc(footer_left)}</span>")
    if when_text:
        left_bits.append(
            f'<span class="ftr-time" data-cs2-volatile="when">{esc_text(when_text)}</span>'
        )
    has_footer = bool(left_bits or ftr_right_val)
    if has_footer:
        left_joined = " · ".join(left_bits)
        footer_html = (
            '<footer class="ftr">'
            f'<div class="ftr-left">{left_joined}</div>'
            f'<div class="ftr-right">{esc(ftr_right_val)}</div>'
            "</footer>"
        )
    else:
        footer_html = ""

    card_styles = [f"min-width:{safe_min_w}px", f"max-width:{safe_max_w}px"]
    if pad and _SAFE_CSS_PAD_RE.fullmatch(pad.strip()):
        card_styles.append(f"padding:{pad.strip()}")
    card_style_attr = ";".join(card_styles) + ";"

    return RawHtml(
        "<!DOCTYPE html>"
        '<html lang="zh-CN">'
        "<head>"
        '<meta charset="utf-8">'
        f"{style_block}"
        "</head>"
        "<body>"
        f'<div class="cs2-page" data-min-width="{safe_min_w}">'
        f'<div class="card" style="{card_style_attr}">'
        f"{header_html}"
        f'<div class="{body_cls}">{esc(body)}</div>'
        f"{footer_html}"
        "</div>"
        "</div>"
        "</body>"
        "</html>"
    )
