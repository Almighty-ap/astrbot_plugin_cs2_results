"""Profile, player comparison, ranking, and head-to-head card builders.

Built exclusively on :mod:`core.rendering.theme` and :mod:`core.domain`:
- Zero direct coupling to storage or scraping layers.
- Every scraped text value passes through auto-escaping primitives (:func:`esc`
  / :func:`esc_text`) so raw HLTV content can never inject HTML.
- Honors :func:`core.domain.majors.player_titles` with ``player_id`` and
  ``hltv_major_wins`` so nickname collisions never grant false Major stars.
- Passes explicit ``min_width`` (including ``min_width=1060`` for two-column
  ranking cards) so :class:`core.rendering.engine.CardRenderer` auto-sizes the
  viewport without horizontal clipping.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..domain import majors
from ..domain.models import (
    H2HMatch,
    H2HResult,
    PlayerProfile,
    PlayerRecentMatch,
    RankingEntry,
    TeamProfile,
    TeamRecentMatch,
)
from .theme import (
    ACCENT,
    ACCENT_BG,
    ACCENT_D,
    ACCENT_RGB,
    BAD,
    BORDER,
    BORDER_S,
    CARD,
    COMPARE_THEMES,
    DARK,
    DARK2,
    FAINT,
    GOOD,
    INK,
    INNER,
    LINE,
    MUTE,
    PANEL,
    RADAR_DIMENSIONS,
    ROW,
    SUB,
    LogoResolver,
    RawHtml,
    card_shell,
    delta_pill,
    esc,
    esc_text,
    logo_resolver_scope,
    major_stars,
    player_photo,
    rank_medal,
    rating_color,
    render_radar_svg,
    team_logo_img,
    trophy_badge,
    vrs_badge,
    vrs_scope,
)

if TYPE_CHECKING:
    from .engine import CardRenderer

# ── Shared styling & formatting helpers ─────────────────────────────────────
_PROFILE_CSS = f"""
.pf-metric-grid {{
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-top: 24px;
}}
.pf-metric {{
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 15px 14px;
  min-width: 0;
}}
.pf-metric-lbl {{
  font-size: 12.5px;
  font-weight: 700;
  color: var(--cs2-mute);
  text-transform: uppercase;
  letter-spacing: 0.3px;
}}
.pf-metric-val {{
  font-size: 25px;
  font-weight: 800;
  color: var(--cs2-ink);
  line-height: 1.15;
  margin-top: 6px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.pf-metric-sub {{
  font-size: 12.5px;
  color: var(--cs2-mute);
  margin-top: 4px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.pf-strip {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}}
.pf-stat-chip {{
  display: inline-flex;
  align-items: center;
  gap: 7px;
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 999px;
  padding: 5px 12px;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}}
.pf-stat-chip-k {{
  color: var(--cs2-mute);
  font-weight: 700;
}}
.pf-stat-chip-v {{
  color: var(--cs2-ink);
  font-weight: 800;
}}
.pf-split {{
  display: flex;
  gap: 18px;
  margin-top: 18px;
  align-items: stretch;
}}
.pf-box {{
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 18px 20px;
  min-width: 0;
}}
.pf-box-title {{
  font-size: 15.5px;
  font-weight: 800;
  color: var(--cs2-ink);
}}
.pf-box-sub {{
  font-size: 12.5px;
  color: var(--cs2-mute);
  font-weight: 500;
}}
.pf-role-row {{
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 11px;
}}
.pf-role-lbl {{
  width: 122px;
  flex: none;
  font-size: 13.5px;
  font-weight: 700;
  color: var(--cs2-row);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.pf-bar-track {{
  flex: 1;
  height: 9px;
  background: var(--cs2-panel);
  border-radius: 999px;
  overflow: hidden;
}}
.pf-bar-fill {{
  height: 100%;
  background: var(--cs2-accent);
  border-radius: 999px;
}}
.pf-role-val {{
  width: 36px;
  flex: none;
  text-align: right;
  font-size: 13.5px;
  font-weight: 800;
  color: var(--cs2-accent-d);
  font-variant-numeric: tabular-nums;
}}
.pf-chip-wrap {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}}
.pf-ach-chip {{
  display: inline-flex;
  align-items: center;
  background: var(--cs2-accent-bg);
  border: 1px solid rgba({ACCENT_RGB},0.24);
  border-radius: 11px;
  padding: 6px 12px;
  font-size: 13.5px;
  font-weight: 700;
  color: var(--cs2-accent-d);
}}
.pf-recent-sec {{
  margin-top: 26px;
  border-top: 1px solid var(--cs2-line);
  padding-top: 18px;
}}
.pf-recent-row {{
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 13px 4px;
  border-top: 1px solid var(--cs2-border-r);
}}
.pf-recent-opp {{
  width: 170px;
  flex: none;
  min-width: 0;
  font-size: 16px;
  font-weight: 700;
  color: var(--cs2-row);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.pf-recent-detail {{
  flex: 1;
  min-width: 0;
  font-size: 13.5px;
  color: var(--cs2-mute);
  line-height: 1.35;
  overflow-wrap: anywhere;
}}
.pf-recent-score {{
  width: 68px;
  flex: none;
  text-align: right;
  font-size: 15.5px;
  font-weight: 800;
  color: var(--cs2-row);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}}
.pf-recent-rating {{
  width: 66px;
  flex: none;
  text-align: right;
  font-size: 15.5px;
  font-weight: 800;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}}
.pf-team-card {{
  display: inline-flex;
  align-items: center;
  gap: 11px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 11px 15px;
  max-width: 300px;
}}
.pf-rank-box {{
  text-align: right;
  border-radius: 15px;
  padding: 9px 15px;
  min-width: 84px;
}}
.pf-roster-head {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) 130px 110px;
  gap: 12px;
  padding: 0 4px 10px;
  border-bottom: 1px solid var(--cs2-line);
  font-size: 12.5px;
  font-weight: 800;
  color: var(--cs2-mute);
}}
.pf-roster-row {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) 130px 110px;
  gap: 12px;
  align-items: center;
  padding: 13px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
}}
.pf-roster-row:last-child {{
  border-bottom: none;
}}
""".strip()

_COMPARE_CSS = """
.cmp-hero-2 {
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 20px;
  padding: 20px 22px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
}
.cmp-hero-grid {
  display: grid;
  gap: 14px;
}
.cmp-hero-card {
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 15px 15px;
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.cmp-vs {
  width: 46px;
  height: 46px;
  border-radius: 50%;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 15px;
  font-weight: 900;
  color: var(--cs2-accent-d);
  box-shadow: 0 6px 16px -8px rgba(28,25,23,0.22);
}
.cmp-team-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 11px;
  padding: 4px 10px;
  max-width: 100%;
  min-width: 0;
}
.cmp-metrics-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.cmp-metric-card {
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 14px 16px;
  min-width: 0;
}
.cmp-radar-split {
  display: flex;
  gap: 16px;
  margin-top: 20px;
  align-items: stretch;
}
.cmp-radar-panel {
  flex: 0 0 430px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 18px 18px 14px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}
.cmp-bars-panel {
  flex: 1;
  min-width: 0;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}
.cmp-recent-grid {
  display: grid;
  gap: 14px;
  margin-top: 12px;
}
.cmp-recent-col {
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 14px 15px;
  min-width: 0;
}
.cmp-recent-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 2px;
  border-top: 1px solid var(--cs2-border-r);
}
.cmp-recent-row:first-child {
  border-top: none;
}
""".strip()

_RANKING_CSS = """
.rk-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  align-items: start;
}
.rk-col {
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 8px 16px;
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.rk-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
  min-width: 0;
}
.rk-row:last-child {
  border-bottom: none;
}
.rk-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.rk-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}
.rk-name-wrap {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  flex: 1;
}
.rk-name {
  font-size: 15px;
  font-weight: 800;
  color: var(--cs2-ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.rk-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
}
.rk-tag {
  font-size: 11px;
  font-weight: 700;
  color: var(--cs2-mute);
  background: var(--cs2-panel);
  border-radius: 5px;
  padding: 1px 6px;
  line-height: 1.3;
  white-space: nowrap;
  flex: none;
}
.rk-pts {
  font-size: 13px;
  font-weight: 700;
  color: var(--cs2-accent-d);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.rk-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.rk-roster {
  font-size: 11.5px;
  color: var(--cs2-mute);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
""".strip()

_H2H_CSS = f"""
.h2h-panel {{
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 24px 24px;
}}
.h2h-sides {{
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}}
.h2h-side {{
  flex: 1;
  min-width: 0;
}}
.h2h-mid {{
  text-align: center;
  flex: none;
  padding: 0 10px;
  max-width: 260px;
}}
.h2h-team-name {{
  font-size: 23px;
  font-weight: 800;
  color: var(--cs2-ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.h2h-roster {{
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 10px;
}}
.h2h-player-chip {{
  font-size: 12px;
  font-weight: 600;
  background: rgba(255,255,255,0.85);
  color: var(--cs2-row);
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--cs2-border-s);
  white-space: nowrap;
}}
.h2h-bar {{
  margin-top: 20px;
  height: 10px;
  background: rgba(28,25,23,0.08);
  border-radius: 999px;
  overflow: hidden;
  display: flex;
}}
.h2h-list {{
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 6px 16px;
}}
.h2h-match-row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
}}
.h2h-match-row:last-child {{
  border-bottom: none;
}}
.h2h-notice {{
  background: rgba({ACCENT_RGB},0.08);
  border: 1px solid rgba({ACCENT_RGB},0.22);
  border-radius: 11px;
  padding: 10px 14px;
  margin-bottom: 12px;
  font-size: 13.5px;
  color: var(--cs2-accent-d);
  font-weight: 600;
}}
""".strip()

_ROLE_CN_MAP: dict[str, str] = {
    "firepower": "火力",
    "entrying": "突破",
    "trading": "补枪",
    "opening": "首杀",
    "clutching": "残局",
    "closing": "残局",
    "sniping": "狙击",
    "utility": "道具",
}


def _player_major_titles(profile: PlayerProfile) -> int:
    """Resolve Major titles while guarding against nickname collisions."""
    return majors.player_titles(
        profile.nick,
        player_id=profile.player_id,
        hltv_major_wins=profile.major_wins,
    )


def _is_career_scope(profile: PlayerProfile) -> bool:
    """Return True when the profile fell back to career / all-time stats."""
    probe = f"{profile.stats_period} {profile.kd_scope}".casefold()
    return any(kw in probe for kw in ("career", "生涯", "all time", "all-time"))


def _rating_label(profile: PlayerProfile) -> str:
    """Return HLTV rating version label (defaults to ``Rating 3.0``)."""
    ver = str(profile.rating_version or "").strip()
    if not ver:
        return "Rating 3.0"
    if ver.lower().startswith("rating"):
        return ver
    return f"Rating {ver}"


def _round_swing_value(profile: PlayerProfile) -> float | None:
    """Extract optional Rating 3.0 ``round_swing`` signed percentage."""
    val = profile.round_swing
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fmt_round_swing(val: float | None) -> str:
    if val is None:
        return "—"
    if abs(val) < 1e-9:
        return "0.00%"
    return f"{val:+.2f}%"


def _result_pill(result: str) -> RawHtml:
    res = (result or "").strip().lower()
    if res == "win":
        return RawHtml(f'<span style="color:{GOOD};font-weight:800;">胜</span>')
    if res == "loss":
        return RawHtml(f'<span style="color:{BAD};font-weight:800;">负</span>')
    if res == "draw":
        return RawHtml(f'<span style="color:{MUTE};font-weight:800;">平</span>')
    return RawHtml(f'<span style="color:{MUTE};font-weight:700;">—</span>')


def _metric_card(
    label: str,
    value: str,
    sub: str = "",
    *,
    value_color: str | None = None,
) -> RawHtml:
    val_style = f' style="color:{esc_text(value_color)};"' if value_color else ""
    sub_html = f'<div class="pf-metric-sub">{esc(sub)}</div>' if sub else ""
    return RawHtml(
        '<div class="pf-metric">'
        f'<div class="pf-metric-lbl">{esc(label)}</div>'
        f'<div class="pf-metric-val"{val_style}>{esc(value)}</div>'
        f"{sub_html}"
        "</div>"
    )


def _recent_match_rows(
    items: Sequence[PlayerRecentMatch | TeamRecentMatch],
    *,
    show_rating: bool = False,
) -> RawHtml:
    if not items:
        return RawHtml(
            f'<div style="padding:18px 4px;color:{MUTE};font-size:15px;">暂无近期比赛</div>'
        )
    rows: list[str] = []
    for item in items[:5]:
        bits = [x for x in (item.date, item.event) if x]
        map_name = getattr(item, "map_name", "")
        if map_name:
            bits.append(str(map_name))
        detail = " · ".join(bits)
        rating_html = ""
        if show_rating:
            m_rating = getattr(item, "rating", None)
            if m_rating is not None:
                r_val = f"{float(m_rating):.2f}"
                r_col = rating_color(float(m_rating))
            else:
                r_val = "—"
                r_col = MUTE
            rating_html = (
                f'<div class="pf-recent-rating" style="color:{r_col};">{esc_text(r_val)}</div>'
            )
        opp = item.opponent or "TBD"
        score_txt = item.score or "—"
        rows.append(
            '<div class="pf-recent-row">'
            f'<div style="width:32px;flex:none;text-align:center;">{_result_pill(item.result)}</div>'
            f'<div class="pf-recent-opp">vs {esc(opp)}</div>'
            f'<div class="pf-recent-detail">{esc(detail)}</div>'
            f'<div class="pf-recent-score">{esc(score_txt)}</div>'
            f"{rating_html}"
            "</div>"
        )
    return RawHtml("".join(rows))


def _clean_role_stats(profile: PlayerProfile) -> list[tuple[str, int]]:
    """Return bounded 0..100 role stats excluding non-role metrics like Round swing."""
    cleaned: list[tuple[str, int]] = []
    for label, val in profile.role_stats:
        lbl = str(label or "").strip()
        if not lbl or val is None:
            continue
        if lbl.casefold() in ("round swing", "round_swing", "swing"):
            continue
        try:
            score = max(0, min(round(float(val)), 100))
        except (TypeError, ValueError):
            continue
        cleaned.append((lbl, score))
    return cleaned


def _player_role_map(profile: PlayerProfile) -> dict[str, int]:
    """Normalize role stats to lowercase keys, aliasing ``clutching`` <-> ``closing``."""
    out: dict[str, int] = {}
    for lbl, score in _clean_role_stats(profile):
        key = lbl.casefold()
        out[key] = score
        if key == "clutching" and "closing" not in out:
            out["closing"] = score
        elif key == "closing" and "clutching" not in out:
            out["clutching"] = score
    return out


# ── 1. Player Profile Card ──────────────────────────────────────────────────
def build_player_profile_html(
    profile: PlayerProfile,
    when_text: str,
    avatar: bytes | str | None = None,
    *,
    avatar_bytes: bytes | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the warm player detail card HTML with rating, role stats, and achievements."""
    with logo_resolver_scope(logo_resolver):
        avatar_source: bytes | str | None = (
            avatar if avatar is not None else (avatar_bytes if avatar_bytes is not None else profile.avatar)
        )
        identity = " · ".join(x for x in (profile.realname, profile.country, profile.age_text) if x)
        team = profile.team or "无现役战队"
        major_wins = _player_major_titles(profile)
        stars_html = major_stars(major_wins, size=16)

        rating_lbl = _rating_label(profile)
        rating_txt = f"{profile.rating:.2f}" if profile.rating is not None else "—"
        rating_col = rating_color(profile.rating) if profile.rating is not None else None
        kd_txt = f"{profile.kd:.2f}" if profile.kd is not None else "—"
        maps_txt = str(profile.maps) if profile.maps is not None else "—"
        stat_period = profile.stats_period or "近期统计"
        kd_period = profile.kd_scope or stat_period
        is_career = _is_career_scope(profile)
        maps_sub = "生涯样本" if is_career else "计入样本"
        major_txt = f"{major_wins} 冠 / {profile.major_mvps} MVP"

        # Header badge, title, and current team box
        hdr_badge = player_photo(avatar_source, profile.nick, width=84, height=104)
        scope_pill = (
            '<span class="pill pill-warn" style="margin-left:8px;font-size:11.5px;">生涯数据</span>'
            if is_career
            else ""
        )
        hdr_title = RawHtml(
            '<span style="display:inline-flex;align-items:center;flex-wrap:wrap;gap:4px;">'
            f'<span>{esc(profile.nick)}</span>{stars_html}{scope_pill}</span>'
        )
        team_badge = team_logo_img(profile.team_logo, team, size=38, bg=DARK2, fg=CARD)
        hdr_right = RawHtml(
            '<div class="pf-team-card">'
            f"{team_badge}"
            '<div style="text-align:right;min-width:0;">'
            f'<div style="font-size:11.5px;color:{MUTE};font-weight:700;letter-spacing:0.3px;">'
            "CURRENT TEAM</div>"
            f'<div style="font-size:16.5px;color:{INK};font-weight:800;max-width:210px;'
            f'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{esc(team)}</div>'
            "</div></div>"
        )

        # Optional secondary telemetry strip (ADR / KAST / Round Swing / Impact / KPR / DPR)
        extra_chips: list[str] = []
        if profile.adr is not None:
            extra_chips.append(
                f'<span class="pf-stat-chip"><span class="pf-stat-chip-k">ADR</span>'
                f'<span class="pf-stat-chip-v">{profile.adr:.1f}</span></span>'
            )
        if profile.kast is not None:
            extra_chips.append(
                f'<span class="pf-stat-chip"><span class="pf-stat-chip-k">KAST</span>'
                f'<span class="pf-stat-chip-v">{profile.kast:.1f}%</span></span>'
            )
        rs_val = _round_swing_value(profile)
        if rs_val is not None:
            rs_col = GOOD if rs_val > 0 else (BAD if rs_val < 0 else SUB)
            extra_chips.append(
                f'<span class="pf-stat-chip"><span class="pf-stat-chip-k">Round Swing</span>'
                f'<span class="pf-stat-chip-v" style="color:{rs_col};">'
                f"{esc_text(_fmt_round_swing(rs_val))}</span></span>"
            )
        elif profile.impact is not None:
            extra_chips.append(
                f'<span class="pf-stat-chip"><span class="pf-stat-chip-k">Impact</span>'
                f'<span class="pf-stat-chip-v">{profile.impact:.2f}</span></span>'
            )
        if profile.kpr is not None:
            extra_chips.append(
                f'<span class="pf-stat-chip"><span class="pf-stat-chip-k">KPR</span>'
                f'<span class="pf-stat-chip-v">{profile.kpr:.2f}</span></span>'
            )
        if profile.dpr is not None:
            extra_chips.append(
                f'<span class="pf-stat-chip"><span class="pf-stat-chip-k">DPR</span>'
                f'<span class="pf-stat-chip-v">{profile.dpr:.2f}</span></span>'
            )
        strip_html = f'<div class="pf-strip">{"".join(extra_chips)}</div>' if extra_chips else ""

        # Role stats bars
        role_items = _clean_role_stats(profile)
        role_bars = "".join(
            '<div class="pf-role-row">'
            f'<div class="pf-role-lbl">'
            f'{esc(f"{_ROLE_CN_MAP[lbl.casefold()]} · {lbl}" if lbl.casefold() in _ROLE_CN_MAP else lbl)}'
            "</div>"
            '<div class="pf-bar-track">'
            f'<div class="pf-bar-fill" style="width:{val}%;"></div>'
            "</div>"
            f'<div class="pf-role-val">{val}</div>'
            "</div>"
            for lbl, val in role_items
        )
        role_panel = (
            '<div class="pf-box" style="flex:0 0 360px;">'
            '<div class="pf-box-title">角色评分</div>'
            f'<div class="pf-box-sub" style="margin-top:3px;">{esc(stat_period)}</div>'
            + (
                role_bars
                or f'<div style="margin-top:16px;color:{MUTE};font-size:14px;">暂无角色评分</div>'
            )
            + "</div>"
        )

        # Achievements
        ach_list: list[str] = []
        if major_wins > 0:
            ach_list.append(f"{major_wins} 次 Major 冠军")
        if profile.major_mvps > 0:
            ach_list.append(f"{profile.major_mvps} 次 Major MVP")
        if profile.top20_text:
            for token in re.split(r",\s*", profile.top20_text):
                cleaned_tok = token.strip()
                if cleaned_tok:
                    ach_list.append(f"Top 20 {cleaned_tok}")
        if profile.prize_money:
            ach_list.append(f"奖金 {profile.prize_money}")

        ach_html = (
            '<div class="pf-chip-wrap">'
            + "".join(f'<span class="pf-ach-chip">{esc(item)}</span>' for item in ach_list)
            + "</div>"
            if ach_list
            else (
                f'<div style="margin-top:14px;color:{MUTE};font-size:14px;">'
                "暂无 Major 冠军 / MVP 记录</div>"
            )
        )

        has_ratings = any(m.rating is not None for m in profile.recent_matches[:5])
        recent_sub = "最近 5 场 · 比分 / Rating" if has_ratings else "最近 5 场 · 赛果 / 比分"

        body = RawHtml(
            '<div class="pf-metric-grid">'
            f"{_metric_card(rating_lbl, rating_txt, stat_period, value_color=rating_col)}"
            f'{_metric_card("K/D", kd_txt, kd_period)}'
            f'{_metric_card("Maps", maps_txt, maps_sub)}'
            f'{_metric_card("Major", major_txt, "冠军 / MVP")}'
            "</div>"
            f"{strip_html}"
            '<div class="pf-split">'
            f"{role_panel}"
            '<div class="pf-box" style="flex:1;">'
            '<div class="pf-box-title">大赛履历</div>'
            f"{ach_html}"
            "</div>"
            "</div>"
            '<div class="pf-recent-sec">'
            '<div class="flex-between" style="margin-bottom:6px;">'
            f'<div style="font-size:18px;font-weight:800;color:{INK};">近期比赛</div>'
            f'<div style="font-size:13px;color:{MUTE};">{esc(recent_sub)}</div>'
            "</div>"
            f"{_recent_match_rows(profile.recent_matches, show_rating=has_ratings)}"
            "</div>"
        )

        return str(
            card_shell(
                hdr_title,
                body,
                subtitle=identity or "HLTV Player",
                when_text=when_text,
                min_width=920,
                extra_css=_PROFILE_CSS,
                header_badge=hdr_badge,
                header_right=hdr_right,
                footer_right=RawHtml('数据 · <span class="accent-strong">hltv.org/player</span>'),
                pad="40px 44px 36px",
            )
        )


async def render_player_profile_card(
    renderer: CardRenderer,
    profile: PlayerProfile,
    when_text: str,
    avatar: bytes | str | None = None,
    *,
    avatar_bytes: bytes | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the player detail card into PNG bytes."""
    html = build_player_profile_html(
        profile,
        when_text,
        avatar,
        avatar_bytes=avatar_bytes,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=920)


# ── 2. Player Comparison Card (2~3 Players + 6-Axis Radar) ──────────────────
def _distinct_winner_max(
    vals: Sequence[float | None],
    *,
    require_positive: bool = True,
) -> float | None:
    """Return the winning maximum only when there is a strict, non-tied winner.

    Prevents false highlighting on all-zero dimensions, single-sample rows, or
    equal ties. Set ``require_positive=False`` for signed metrics like Round swing.
    """
    valid = [v for v in vals if v is not None]
    if len(valid) < 2:
        return None
    max_v = max(valid)
    if require_positive and max_v <= 0:
        return None
    if valid.count(max_v) >= len(valid):
        return None
    return max_v


def _build_compare_hero(
    profiles: Sequence[PlayerProfile],
    avatars: Sequence[bytes | str | None],
    career_flags: Sequence[bool],
) -> RawHtml:
    if len(profiles) == 2:
        p0, p1 = profiles[0], profiles[1]
        av0 = player_photo(avatars[0] if avatars[0] is not None else p0.avatar, p0.nick, width=76, height=94)
        av1 = player_photo(avatars[1] if avatars[1] is not None else p1.avatar, p1.nick, width=76, height=94)
        id0 = " · ".join(x for x in (p0.realname, p0.country, p0.age_text) if x) or "HLTV Player"
        id1 = " · ".join(x for x in (p1.realname, p1.country, p1.age_text) if x) or "HLTV Player"
        t0 = p0.team or "无现役战队"
        t1 = p1.team or "无现役战队"
        st0 = major_stars(_player_major_titles(p0), size=14, side="right")
        st1 = major_stars(_player_major_titles(p1), size=14, side="left")
        th0, th1 = COMPARE_THEMES[0], COMPARE_THEMES[1]
        sc0 = (
            '<span class="pill pill-warn" style="font-size:11px;padding:2px 8px;">生涯回退</span>'
            if career_flags[0]
            else ""
        )
        sc1 = (
            '<span class="pill pill-warn" style="font-size:11px;padding:2px 8px;">生涯回退</span>'
            if career_flags[1]
            else ""
        )

        return RawHtml(
            '<div class="cmp-hero-2">'
            '<div style="flex:1;min-width:0;display:flex;align-items:center;gap:14px;">'
            f'<div style="width:5px;height:86px;border-radius:999px;background:{th0["stroke"]};flex:none;"></div>'
            f"{av0}"
            '<div style="flex:1;min-width:0;">'
            f'<div style="display:flex;align-items:center;gap:4px;font-size:25px;font-weight:800;color:{INK};min-width:0;">'
            f'<span class="truncate">{esc(p0.nick)}</span>{st0}</div>'
            f'<div class="truncate" style="font-size:13.5px;color:{SUB};margin-top:4px;">{esc(id0)}</div>'
            '<div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-top:9px;">'
            '<div class="cmp-team-chip">'
            f"{team_logo_img(p0.team_logo, t0, size=20, bg=DARK2, fg=CARD)}"
            f'<span class="truncate" style="font-size:13px;font-weight:700;color:{INK};">{esc(t0)}</span>'
            f"</div>{sc0}</div>"
            "</div></div>"
            '<div style="flex:none;padding:0 4px;"><div class="cmp-vs">VS</div></div>'
            '<div style="flex:1;min-width:0;display:flex;align-items:center;justify-content:flex-end;gap:14px;">'
            '<div style="flex:1;min-width:0;text-align:right;display:flex;flex-direction:column;align-items:flex-end;">'
            f'<div style="display:flex;align-items:center;justify-content:flex-end;gap:4px;font-size:25px;font-weight:800;color:{INK};max-width:100%;min-width:0;">'
            f'{st1}<span class="truncate">{esc(p1.nick)}</span></div>'
            f'<div class="truncate" style="font-size:13.5px;color:{SUB};margin-top:4px;max-width:100%;">{esc(id1)}</div>'
            '<div style="display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:6px;margin-top:9px;max-width:100%;">'
            f"{sc1}"
            '<div class="cmp-team-chip">'
            f'<span class="truncate" style="font-size:13px;font-weight:700;color:{INK};">{esc(t1)}</span>'
            f"{team_logo_img(p1.team_logo, t1, size=20, bg=DARK2, fg=CARD)}"
            "</div></div></div>"
            f"{av1}"
            f'<div style="width:5px;height:86px;border-radius:999px;background:{th1["stroke"]};flex:none;"></div>'
            "</div></div>"
        )

    cols: list[str] = []
    for idx, p in enumerate(profiles[:3]):
        th = COMPARE_THEMES[idx % len(COMPARE_THEMES)]
        av_src = avatars[idx] if idx < len(avatars) and avatars[idx] is not None else p.avatar
        av = player_photo(av_src, p.nick, width=64, height=80)
        ident = " · ".join(x for x in (p.country, p.age_text) if x) or p.realname or "HLTV Player"
        team = p.team or "无现役战队"
        st = major_stars(_player_major_titles(p), size=13, side="right")
        sc = (
            '<span class="pill pill-warn" style="font-size:10.5px;padding:1px 7px;">生涯回退</span>'
            if career_flags[idx]
            else ""
        )
        cols.append(
            f'<div class="cmp-hero-card" style="border-top:4px solid {th["stroke"]};">'
            f"{av}"
            '<div style="flex:1;min-width:0;">'
            f'<div style="display:flex;align-items:center;gap:4px;font-size:20px;font-weight:800;color:{INK};min-width:0;">'
            f'<span class="truncate">{esc(p.nick)}</span>{st}</div>'
            f'<div class="truncate" style="font-size:12.5px;color:{SUB};margin-top:4px;">{esc(ident)}</div>'
            '<div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-top:8px;">'
            '<div class="cmp-team-chip">'
            f"{team_logo_img(p.team_logo, team, size=18, bg=DARK2, fg=CARD)}"
            f'<span class="truncate" style="font-size:12.5px;font-weight:700;color:{INK};">{esc(team)}</span>'
            f"</div>{sc}</div>"
            "</div></div>"
        )
    return RawHtml(
        f'<div class="cmp-hero-grid" style="grid-template-columns:repeat({len(cols)},minmax(0,1fr));">'
        + "".join(cols)
        + "</div>"
    )


def _build_compare_role_rows(
    profiles: Sequence[PlayerProfile],
    role_maps: Sequence[dict[str, int]],
) -> RawHtml:
    dims = list(RADAR_DIMENSIONS)
    if any("utility" in rm for rm in role_maps):
        dims.append(("Utility", "道具"))

    rows: list[str] = []
    is_two = len(profiles) == 2
    for idx_d, (en, cn) in enumerate(dims):
        vals: list[float | None] = [
            float(rm[en.casefold()]) if en.casefold() in rm else None for rm in role_maps
        ]
        win_max = _distinct_winner_max(vals, require_positive=True)
        mt = "margin-top:0;" if idx_d == 0 else "margin-top:12px;"

        if is_two:
            v0, v1 = vals[0], vals[1]
            s0 = str(round(v0)) if v0 is not None else "—"
            s1 = str(round(v1)) if v1 is not None else "—"
            w0 = max(0, min(round(v0 or 0), 100))
            w1 = max(0, min(round(v1 or 0), 100))
            best0 = win_max is not None and v0 is not None and v0 == win_max
            best1 = win_max is not None and v1 is not None and v1 == win_max
            c0 = COMPARE_THEMES[0]["text"] if best0 else SUB
            c1 = COMPARE_THEMES[1]["text"] if best1 else SUB
            fw0 = "800" if best0 else "600"
            fw1 = "800" if best1 else "600"
            rows.append(
                f'<div style="{mt}">'
                '<div style="display:flex;align-items:center;justify-content:space-between;font-size:13px;margin-bottom:5px;">'
                f'<span class="tabular" style="width:42px;font-weight:{fw0};color:{c0};">{s0}</span>'
                f'<span style="font-weight:700;color:{ROW};">{esc(cn)} · {esc(en)}</span>'
                f'<span class="tabular" style="width:42px;text-align:right;font-weight:{fw1};color:{c1};">{s1}</span>'
                "</div>"
                '<div style="display:flex;align-items:center;gap:6px;">'
                f'<div style="flex:1;height:8px;background:{PANEL};border-radius:999px;overflow:hidden;display:flex;justify-content:flex-end;">'
                f'<div style="width:{w0}%;height:100%;background:{COMPARE_THEMES[0]["stroke"]};border-radius:999px;"></div>'
                "</div>"
                f'<div style="width:2px;height:10px;background:{BORDER};flex:none;"></div>'
                f'<div style="flex:1;height:8px;background:{PANEL};border-radius:999px;overflow:hidden;">'
                f'<div style="width:{w1}%;height:100%;background:{COMPARE_THEMES[1]["stroke"]};border-radius:999px;"></div>'
                "</div></div></div>"
            )
        else:
            score_pills: list[str] = []
            bar_tracks: list[str] = []
            for p_idx, v in enumerate(vals):
                th = COMPARE_THEMES[p_idx % len(COMPARE_THEMES)]
                v_str = str(round(v)) if v is not None else "—"
                is_best = win_max is not None and v is not None and v == win_max
                bg = th["bg"] if is_best else "transparent"
                bd = f"1px solid {th['border']}" if is_best else "1px solid transparent"
                fw = "800" if is_best else "600"
                col = th["text"] if is_best else SUB
                score_pills.append(
                    f'<span class="tabular" style="display:inline-flex;align-items:center;gap:4px;'
                    f"padding:2px 7px;border-radius:999px;background:{bg};border:{bd};"
                    f'font-size:12.5px;font-weight:{fw};color:{col};">'
                    f'<span style="width:6px;height:6px;border-radius:50%;background:{th["stroke"]};"></span>'
                    f"{v_str}</span>"
                )
                w_pct = max(0, min(round(v or 0), 100))
                bar_tracks.append(
                    f'<div style="flex:1;height:7px;background:{PANEL};border-radius:999px;overflow:hidden;">'
                    f'<div style="width:{w_pct}%;height:100%;background:{th["stroke"]};border-radius:999px;"></div>'
                    "</div>"
                )
            rows.append(
                f'<div style="{mt}">'
                '<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:5px;">'
                f'<span style="font-size:13px;font-weight:700;color:{ROW};">{esc(cn)} · {esc(en)}</span>'
                f'<div style="display:flex;align-items:center;gap:6px;">{"".join(score_pills)}</div>'
                "</div>"
                f'<div style="display:flex;align-items:center;gap:6px;">{"".join(bar_tracks)}</div>'
                "</div>"
            )
    return RawHtml("".join(rows))


def _build_compare_metric_cards(
    profiles: Sequence[PlayerProfile],
    career_flags: Sequence[bool],
) -> RawHtml:
    """Build the head-to-head core metric grid (Rating 3.0, Round Swing, ADR, KAST, K/D, Maps, Major)."""
    versions = {_rating_label(p) for p in profiles if (p.rating_version or "").strip()}
    rating_title = next(iter(versions)) if len(versions) == 1 else "Rating 3.0"

    round_swings = [_round_swing_value(p) for p in profiles]
    has_round_swing = any(rs is not None for rs in round_swings)
    has_kpr = any(p.kpr is not None for p in profiles)

    major_counts = [_player_major_titles(p) for p in profiles]

    # Tuple: (label, sub_label, raw_vals, disp_vals, require_positive)
    metrics_spec: list[tuple[str, str, list[float | None], list[str], bool]] = [
        (
            rating_title,
            "综合评分",
            [p.rating for p in profiles],
            [f"{p.rating:.2f}" if p.rating is not None else "—" for p in profiles],
            True,
        ),
    ]
    if has_round_swing:
        metrics_spec.append(
            (
                "Round Swing",
                "回合胜率影响",
                round_swings,
                [_fmt_round_swing(rs) for rs in round_swings],
                False,
            )
        )
    metrics_spec.extend(
        [
            (
                "ADR",
                "局均伤害",
                [p.adr for p in profiles],
                [f"{p.adr:.1f}" if p.adr is not None else "—" for p in profiles],
                True,
            ),
            (
                "KAST",
                "参战贡献率",
                [p.kast for p in profiles],
                [f"{p.kast:.1f}%" if p.kast is not None else "—" for p in profiles],
                True,
            ),
            (
                "K/D Ratio",
                "击杀死亡比",
                [p.kd for p in profiles],
                [f"{p.kd:.2f}" if p.kd is not None else "—" for p in profiles],
                True,
            ),
        ]
    )
    if has_round_swing and has_kpr:
        metrics_spec.append(
            (
                "KPR",
                "局均击杀",
                [p.kpr for p in profiles],
                [f"{p.kpr:.2f}" if p.kpr is not None else "—" for p in profiles],
                True,
            )
        )
    metrics_spec.extend(
        [
            (
                "Maps",
                "统计样本图数",
                [float(p.maps) if p.maps is not None else None for p in profiles],
                [
                    f"{p.maps} (生涯)" if (p.maps is not None and is_c) else (str(p.maps) if p.maps is not None else "—")
                    for p, is_c in zip(profiles, career_flags, strict=True)
                ],
                True,
            ),
            (
                "Major 荣誉",
                "冠军 / MVP",
                [float(mc * 100 + p.major_mvps) for mc, p in zip(major_counts, profiles, strict=True)],
                [
                    f"{mc} 冠 / {p.major_mvps} MVP"
                    for mc, p in zip(major_counts, profiles, strict=True)
                ],
                True,
            ),
        ]
    )

    cards: list[str] = []
    is_two = len(profiles) == 2
    total_cards = len(metrics_spec)
    for idx_m, (label, sub_label, raw_vals, disp_vals, req_pos) in enumerate(metrics_spec):
        win_max = _distinct_winner_max(raw_vals, require_positive=req_pos)
        span_style = (
            ' style="grid-column:1 / -1;"'
            if (total_cards % 2 == 1 and idx_m == total_cards - 1)
            else ""
        )

        if is_two:
            v0, v1 = raw_vals[0], raw_vals[1]
            d0, d1 = disp_vals[0], disp_vals[1]
            win0 = win_max is not None and v0 is not None and v0 == win_max
            win1 = win_max is not None and v1 is not None and v1 == win_max
            c0 = COMPARE_THEMES[0]["text"] if win0 else INK
            c1 = COMPARE_THEMES[1]["text"] if win1 else INK
            bg0 = COMPARE_THEMES[0]["bg"] if win0 else "transparent"
            bg1 = COMPARE_THEMES[1]["bg"] if win1 else "transparent"
            bd0 = f"1px solid {COMPARE_THEMES[0]['border']}" if win0 else "1px solid transparent"
            bd1 = f"1px solid {COMPARE_THEMES[1]['border']}" if win1 else "1px solid transparent"

            if v0 is not None and v1 is not None:
                if req_pos and (v0 + v1) > 0:
                    pct0 = max(12, min(88, round(v0 / (v0 + v1) * 100)))
                    pct1 = 100 - pct0
                elif not req_pos and abs(v0 - v1) > 1e-9:
                    # Signed scale (e.g. Round Swing): shift relative to min so higher gets wider share.
                    lo = min(v0, v1) - 1.0
                    s0, s1 = v0 - lo, v1 - lo
                    pct0 = max(15, min(85, round(s0 / (s0 + s1) * 100)))
                    pct1 = 100 - pct0
                else:
                    pct0, pct1 = 50, 50
            else:
                pct0, pct1 = 50, 50

            cards.append(
                f'<div class="cmp-metric-card"{span_style}>'
                '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">'
                f'<div class="tabular" style="padding:4px 10px;border-radius:10px;background:{bg0};'
                f'border:{bd0};font-size:19px;font-weight:800;color:{c0};white-space:nowrap;">{esc(d0)}</div>'
                '<div style="text-align:center;min-width:0;">'
                f'<div style="font-size:13px;font-weight:800;color:{INK};text-transform:uppercase;">{esc(label)}</div>'
                f'<div style="font-size:11.5px;color:{MUTE};margin-top:2px;">{esc(sub_label)}</div>'
                "</div>"
                f'<div class="tabular" style="padding:4px 10px;border-radius:10px;background:{bg1};'
                f'border:{bd1};font-size:19px;font-weight:800;color:{c1};white-space:nowrap;">{esc(d1)}</div>'
                "</div>"
                f'<div style="margin-top:10px;height:6px;background:{PANEL};border-radius:999px;overflow:hidden;display:flex;">'
                f'<div style="width:{pct0}%;height:100%;background:{COMPARE_THEMES[0]["stroke"]};"></div>'
                f'<div style="width:{pct1}%;height:100%;background:{COMPARE_THEMES[1]["stroke"]};"></div>'
                "</div></div>"
            )
        else:
            cells: list[str] = []
            for p_idx, (p, v, d) in enumerate(zip(profiles, raw_vals, disp_vals, strict=True)):
                th = COMPARE_THEMES[p_idx % len(COMPARE_THEMES)]
                is_win = win_max is not None and v is not None and v == win_max
                bg = th["bg"] if is_win else PANEL
                bd = f"1px solid {th['border']}" if is_win else f"1px solid {BORDER_S}"
                col = th["text"] if is_win else INK
                cells.append(
                    f'<div style="flex:1;min-width:0;background:{bg};border:{bd};border-radius:12px;'
                    'padding:8px 9px;text-align:center;">'
                    f'<div class="truncate" style="font-size:11.5px;font-weight:700;color:{MUTE};">{esc(p.nick)}</div>'
                    f'<div class="truncate tabular" style="font-size:16.5px;font-weight:800;color:{col};margin-top:4px;">{esc(d)}</div>'
                    "</div>"
                )
            cards.append(
                f'<div class="cmp-metric-card"{span_style}>'
                '<div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:9px;">'
                f'<span style="font-size:13.5px;font-weight:800;color:{INK};text-transform:uppercase;">{esc(label)}</span>'
                f'<span style="font-size:12px;color:{MUTE};">{esc(sub_label)}</span>'
                "</div>"
                f'<div style="display:flex;gap:8px;">{"".join(cells)}</div>'
                "</div>"
            )

    return RawHtml('<div class="cmp-metrics-grid">' + "".join(cards) + "</div>")


def _build_compare_recent_columns(profiles: Sequence[PlayerProfile]) -> RawHtml:
    cols: list[str] = []
    for idx, p in enumerate(profiles[:3]):
        th = COMPARE_THEMES[idx % len(COMPARE_THEMES)]
        matches = p.recent_matches[:5]
        wins = sum(1 for m in matches if m.result == "win")
        losses = sum(1 for m in matches if m.result == "loss")
        rec_tag = f"{wins}胜 {losses}负" if matches else "暂无记录"

        if not matches:
            rows_html = f'<div style="padding:14px 4px;font-size:13.5px;color:{MUTE};">暂无近期比赛记录</div>'
        else:
            items: list[str] = []
            for m in matches:
                r_badge = ""
                if m.rating is not None:
                    r_col = rating_color(m.rating)
                    r_badge = (
                        f'<span class="tabular" style="font-size:13px;font-weight:800;color:{r_col};'
                        f'margin-left:6px;">{m.rating:.2f}</span>'
                    )
                items.append(
                    '<div class="cmp-recent-row">'
                    '<div style="display:flex;align-items:center;gap:8px;min-width:0;flex:1;">'
                    f'<span style="width:22px;flex:none;text-align:center;font-size:13.5px;">{_result_pill(m.result)}</span>'
                    f'<span class="truncate" style="font-size:13.5px;font-weight:700;color:{ROW};">'
                    f"vs {esc(m.opponent or 'TBD')}</span>"
                    "</div>"
                    f'<div class="tabular" style="display:flex;align-items:center;flex:none;font-size:13.5px;font-weight:800;color:{INK};">'
                    f'<span>{esc(m.score or "—")}</span>{r_badge}'
                    "</div></div>"
                )
            rows_html = "".join(items)

        cols.append(
            '<div class="cmp-recent-col">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;'
            f'margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid {BORDER_S};">'
            '<div style="display:flex;align-items:center;gap:7px;min-width:0;">'
            f'<span style="width:8px;height:8px;border-radius:50%;background:{th["stroke"]};flex:none;"></span>'
            f'<span class="truncate" style="font-size:14.5px;font-weight:800;color:{INK};">{esc(p.nick)}</span>'
            "</div>"
            f'<span style="font-size:12px;font-weight:700;color:{th["text"]};background:{th["bg"]};'
            f'padding:2px 8px;border-radius:999px;white-space:nowrap;">近 {len(matches)} 场 · {rec_tag}</span>'
            "</div>"
            f"{rows_html}</div>"
        )

    return RawHtml(
        f'<div class="cmp-recent-grid" style="grid-template-columns:repeat({len(cols)},minmax(0,1fr));">'
        + "".join(cols)
        + "</div>"
    )


def build_player_compare_html(
    profiles: Sequence[PlayerProfile],
    when_text: str,
    avatars: Sequence[bytes | str | None] | None = None,
    *,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the 2~3 player 6-axis radar & head-to-head comparison card HTML."""
    profile_list = list(profiles)[:3]
    if len(profile_list) < 2:
        raise ValueError("build_player_compare_html requires at least 2 PlayerProfile items")

    avatar_list: list[bytes | str | None] = list(avatars or [])
    while len(avatar_list) < len(profile_list):
        avatar_list.append(None)

    with logo_resolver_scope(logo_resolver):
        career_flags = [_is_career_scope(p) for p in profile_list]
        if all(career_flags):
            period_text = "生涯统计窗口（近 3 个月无比赛）"
            scope_pill_html = '<span class="pill pill-warn" style="margin-top:2px;">生涯回退</span>'
        elif any(career_flags):
            recent_period = next(
                (
                    p.stats_period
                    for p, is_c in zip(profile_list, career_flags, strict=True)
                    if p.stats_period and not is_c
                ),
                "近 3 个月统计",
            )
            period_text = f"{recent_period} · 休赛选手自动回退生涯数据"
            scope_pill_html = '<span class="pill pill-warn" style="margin-top:2px;">含生涯回退</span>'
        else:
            period_text = (
                next((p.stats_period for p in profile_list if p.stats_period), "")
                or "近 3 个月统计窗口"
            )
            scope_pill_html = ""

        top_badge = "三人同屏 · 巅峰对决" if len(profile_list) == 3 else "六维雷达 · 正面PK"

        legend_pills = "".join(
            f'<span style="display:inline-flex;align-items:center;gap:6px;padding:4px 10px;'
            f'border-radius:999px;background:{COMPARE_THEMES[idx]["bg"]};'
            f'border:1px solid {COMPARE_THEMES[idx]["border"]};font-size:12.5px;'
            f'font-weight:800;color:{COMPARE_THEMES[idx]["text"]};">'
            f'<span style="width:8px;height:8px;border-radius:50%;background:{COMPARE_THEMES[idx]["stroke"]};"></span>'
            f"{esc(p.nick)}</span>"
            for idx, p in enumerate(profile_list)
        )

        role_maps = [_player_role_map(p) for p in profile_list]
        # Pass empty mapping for all-zero role profiles so render_radar_svg does not bold 0s.
        radar_series: list[dict[str, float]] = [
            {k: float(v) for k, v in rm.items()} if any(v > 0 for v in rm.values()) else {}
            for rm in role_maps
        ]
        has_any_radar = any(bool(s) for s in radar_series)
        radar_svg = render_radar_svg(radar_series, dimensions=RADAR_DIMENSIONS, themes=COMPARE_THEMES)
        radar_empty_note = (
            ""
            if has_any_radar
            else (
                f'<div style="text-align:center;font-size:12.5px;color:{MUTE};margin-top:6px;">'
                "暂无有效六维角色评分（休赛或样本不足）</div>"
            )
        )

        hero_html = _build_compare_hero(profile_list, avatar_list, career_flags)
        metrics_html = _build_compare_metric_cards(profile_list, career_flags)
        role_rows = _build_compare_role_rows(profile_list, role_maps)
        recent_cols = _build_compare_recent_columns(profile_list)

        hdr_title = RawHtml(
            '选手数据对比 <span style="font-weight:500;color:var(--cs2-sub);">· PLAYER COMPARISON</span>'
        )
        hdr_right = RawHtml(
            f'<span class="pill pill-accent" style="font-size:13.5px;padding:7px 14px;">{esc_text(top_badge)}</span>'
            f"{scope_pill_html}"
        )

        body = RawHtml(
            f"{hero_html}"
            '<div style="margin-top:22px;">'
            '<div class="flex-between" style="margin-bottom:11px;">'
            f'<div style="font-size:16.5px;font-weight:800;color:{INK};">正面核心数据 · HEAD-TO-HEAD METRICS</div>'
            f'<div style="font-size:12.5px;color:{MUTE};">占优指标高亮显示</div>'
            "</div>"
            f"{metrics_html}"
            "</div>"
            '<div class="cmp-radar-split">'
            '<div class="cmp-radar-panel">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">'
            f'<div style="font-size:15.5px;font-weight:800;color:{INK};">六维角色雷达</div>'
            f'<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">{legend_pills}</div>'
            "</div>"
            f"{radar_svg}{radar_empty_note}"
            "</div>"
            '<div class="cmp-bars-panel"><div>'
            '<div class="flex-between" style="margin-bottom:14px;">'
            f'<div style="font-size:15.5px;font-weight:800;color:{INK};">六维能力分拆</div>'
            f'<div style="font-size:12px;color:{MUTE};">0–100 角色评分</div>'
            "</div>"
            f"{role_rows}"
            "</div></div></div>"
            f'<div style="margin-top:22px;border-top:1px solid {LINE};padding-top:18px;">'
            '<div class="flex-between">'
            f'<div style="font-size:16.5px;font-weight:800;color:{INK};">近期比赛状态 · RECENT 5 MATCHES</div>'
            f'<div style="font-size:12.5px;color:{MUTE};">最近 5 场完赛记录</div>'
            "</div>"
            f"{recent_cols}"
            "</div>"
        )

        card_min_w = 1020 if len(profile_list) == 3 else 940
        return str(
            card_shell(
                hdr_title,
                body,
                subtitle=f"{period_text} · 数据来源 HLTV",
                when_text=when_text,
                min_width=card_min_w,
                extra_css=_COMPARE_CSS,
                header_right=hdr_right,
                footer_right=RawHtml('数据 · <span class="accent-strong">hltv.org/player</span>'),
                pad="38px 42px 34px",
            )
        )


async def render_player_compare_card(
    renderer: CardRenderer,
    profiles: Sequence[PlayerProfile],
    when_text: str,
    avatars: Sequence[bytes | str | None] | None = None,
    *,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the 2~3 player comparison card into PNG bytes."""
    profile_list = list(profiles)[:3]
    html = build_player_compare_html(
        profile_list,
        when_text,
        avatars,
        logo_resolver=logo_resolver,
    )
    min_w = 1020 if len(profile_list) == 3 else 940
    return await renderer.render(html, min_width=min_w)


# ── 3. Team Profile Card ────────────────────────────────────────────────────
def build_team_profile_html(
    profile: TeamProfile,
    when_text: str,
    *,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the warm team detail card HTML with rankings, roster, and recent results."""
    with logo_resolver_scope(logo_resolver):
        world_rank = f"#{profile.world_rank}" if profile.world_rank else "—"
        regional = (
            f"#{profile.regional_rank} {profile.region}".strip()
            if profile.regional_rank
            else "—"
        )
        vrs_rank = f"#{profile.vrs_rank}" if profile.vrs_rank else "—"
        vrs_sub = (
            f"{profile.vrs_region} #{profile.vrs_regional_rank}".strip()
            if profile.vrs_regional_rank
            else "VRS"
        )
        avg_age = f"{profile.average_age:.1f}" if profile.average_age is not None else "—"
        coach = profile.coach or "—"
        team_stars = major_stars(majors.team_titles(profile.name), size=16)

        hdr_badge = team_logo_img(profile.logo_url, profile.name, size=72, bg=DARK, fg=CARD)
        hdr_title = RawHtml(
            '<span style="display:inline-flex;align-items:center;gap:4px;min-width:0;">'
            f'<span class="truncate">{esc(profile.name)}</span>{team_stars}</span>'
        )
        hdr_right = RawHtml(
            '<div style="display:flex;gap:10px;">'
            f'<div class="pf-rank-box" style="background:{ACCENT_BG};border:1px solid rgba({ACCENT_RGB},0.22);">'
            f'<div style="font-size:11.5px;color:{ACCENT_D};font-weight:800;">HLTV</div>'
            f'<div class="tabular" style="font-size:23px;color:{ACCENT_D};font-weight:900;">{esc(world_rank)}</div>'
            "</div>"
            f'<div class="pf-rank-box" style="background:{INNER};border:1px solid {BORDER};">'
            f'<div style="font-size:11.5px;color:{MUTE};font-weight:800;">VRS</div>'
            f'<div class="tabular" style="font-size:23px;color:{INK};font-weight:900;">{esc(vrs_rank)}</div>'
            "</div></div>"
        )

        roster_rows_list: list[str] = []
        for player in profile.roster:
            p_rating = f"{player.rating:.2f}" if player.rating is not None else "—"
            p_col = rating_color(player.rating) if player.rating is not None else MUTE
            status_txt = player.status or "现役"
            is_starter = status_txt.strip().upper() in ("STARTER", "现役", "ACTIVE")
            status_col = GOOD if is_starter else MUTE
            p_stars = major_stars(
                majors.player_titles(player.nick, player_id=player.player_id),
                size=11,
            )
            roster_rows_list.append(
                '<div class="pf-roster-row">'
                '<div style="display:flex;align-items:center;min-width:0;">'
                f'<span class="truncate" style="font-size:17.5px;font-weight:800;color:{ROW};">'
                f"{esc(player.nick)}</span>{p_stars}</div>"
                f'<div style="font-size:13px;font-weight:700;color:{status_col};white-space:nowrap;">'
                f"{esc(status_txt)}</div>"
                f'<div class="tabular" style="text-align:right;font-size:17.5px;font-weight:800;color:{p_col};">'
                f"{esc_text(p_rating)}</div>"
                "</div>"
            )
        roster_rows = "".join(roster_rows_list) or (
            f'<div style="padding:18px 4px;color:{MUTE};font-size:15px;">暂无阵容数据</div>'
        )

        win_rate_sub = f"近况 {profile.win_rate or '—'} 胜率"
        win_streak_txt = profile.win_streak or "0"
        body = RawHtml(
            '<div class="pf-metric-grid">'
            f'{_metric_card("世界排名", world_rank, "HLTV")}'
            f'{_metric_card("地区排名", regional, "HLTV")}'
            f'{_metric_card("Valve 排名", vrs_rank, vrs_sub)}'
            f'{_metric_card("平均年龄", avg_age, win_rate_sub)}'
            "</div>"
            '<div class="pf-box" style="margin-top:18px;">'
            '<div class="flex-between" style="margin-bottom:10px;">'
            f'<div style="font-size:17.5px;font-weight:800;color:{INK};">当前阵容</div>'
            f'<div style="font-size:12.5px;color:{MUTE};">HLTV Rating 3.0 · 队内周期</div>'
            "</div>"
            '<div class="pf-roster-head"><div>选手</div><div>状态</div>'
            '<div style="text-align:right;">Rating 3.0</div></div>'
            f"{roster_rows}"
            "</div>"
            '<div class="pf-recent-sec">'
            '<div class="flex-between" style="margin-bottom:6px;">'
            f'<div style="font-size:18px;font-weight:800;color:{INK};">近期战绩</div>'
            f'<div style="font-size:13px;color:{MUTE};">最近 5 场 · 比分 · 当前连胜 {esc(win_streak_txt)}</div>'
            "</div>"
            f"{_recent_match_rows(profile.recent_results)}"
            "</div>"
        )

        return str(
            card_shell(
                hdr_title,
                body,
                subtitle=f"{profile.country or 'International'} · 教练 {coach}",
                when_text=when_text,
                min_width=920,
                extra_css=_PROFILE_CSS,
                header_badge=hdr_badge,
                header_right=hdr_right,
                footer_right=RawHtml('数据 · <span class="accent-strong">hltv.org/team</span>'),
                pad="40px 44px 36px",
            )
        )


async def render_team_profile_card(
    renderer: CardRenderer,
    profile: TeamProfile,
    when_text: str,
    *,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the team detail card into PNG bytes."""
    html = build_team_profile_html(profile, when_text, logo_resolver=logo_resolver)
    return await renderer.render(html, min_width=920)


# ── 4. World Ranking Card (Valve VRS & HLTV) ────────────────────────────────
def _normalize_ranking_entry(item: RankingEntry | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, Mapping):
        raw_players = item.get("players") or []
        nicks = [
            str(p[1] if isinstance(p, (tuple, list)) and len(p) >= 2 else p).strip()
            for p in raw_players
            if p
        ]
        return {
            "rank": item.get("rank"),
            "name": str(item.get("name") or ""),
            "points": item.get("points"),
            "region": str(item.get("region") or "").strip(),
            "players": [n for n in nicks if n],
            "logo_url": item.get("logo_url"),
            "country": str(item.get("country") or "").strip(),
            "rank_change": item.get("rank_change"),
            "source": str(item.get("source") or "").strip(),
        }
    nicks = [nick.strip() for _, nick in item.players if nick and nick.strip()]
    return {
        "rank": item.rank,
        "name": item.name or "",
        "points": item.points,
        "region": (item.region or "").strip(),
        "players": nicks,
        "logo_url": item.logo_url,
        "country": (item.country or "").strip(),
        "rank_change": item.rank_change,
        "source": (item.source or "").strip(),
    }


def _ranking_row(entry: dict[str, Any]) -> RawHtml:
    rk = int(entry["rank"] or 0)
    name = entry["name"]
    pts = entry["points"]
    reg = entry["region"]
    players: list[str] = entry["players"]
    logo_url = entry["logo_url"]
    country = entry["country"]
    rank_change = entry["rank_change"]

    medal = rank_medal(rk)
    logo = team_logo_img(logo_url, name, size=32, bg=DARK2, fg=CARD)
    stars = major_stars(majors.team_titles(name), size=10, side="right")

    meta_bits: list[str] = []
    if reg:
        meta_bits.append(f'<span class="rk-tag">{esc(reg)}</span>')
    if pts is not None:
        try:
            pts_str = f"{int(pts):,} pts"
        except (TypeError, ValueError):
            pts_str = f"{pts} pts"
        meta_bits.append(f'<span class="rk-pts">{esc_text(pts_str)}</span>')
    change_html = delta_pill(rank_change)
    if change_html:
        meta_bits.append(str(change_html))

    country_html = f'<span class="rk-tag">{esc(country)}</span>' if country else ""
    roster_text = " · ".join(players) if players else "暂无在役名单"

    return RawHtml(
        '<div class="rk-row">'
        f"{medal}{logo}"
        '<div class="rk-body">'
        '<div class="rk-top">'
        f'<div class="rk-name-wrap"><span class="rk-name">{esc(name)}</span>{stars}</div>'
        f'<div class="rk-meta">{"".join(meta_bits)}</div>'
        "</div>"
        '<div class="rk-sub">'
        f'{country_html}<span class="rk-roster">{esc(roster_text)}</span>'
        "</div></div></div>"
    )


def build_ranking_html(
    entries: Sequence[RankingEntry | Mapping[str, Any]],
    when_text: str,
    *,
    source: str | None = None,
    total_teams: int | None = None,
    snapshot: str = "",
    meta: Mapping[str, Any] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the CS2 world ranking card HTML (supports both ``"vrs"`` and ``"hltv"``).

    Always embeds ``min_width=1060`` so :class:`CardRenderer` allocates an
    unclipped two-column viewport.
    """
    normalized = [_normalize_ranking_entry(item) for item in entries]
    meta_map = meta or {}
    raw_src = (
        source
        or str(meta_map.get("source") or "")
        or (normalized[0]["source"] if normalized else "")
        or "vrs"
    ).strip().lower()
    is_vrs = raw_src != "hltv"

    total = total_teams if total_teams is not None else (meta_map.get("total_teams") or len(normalized))
    snap = (snapshot or str(meta_map.get("snapshot") or "")).strip()

    if is_vrs:
        title = "Valve VRS 世界排名"
        sub = "Valve Regional Standings · 官方区域排名总榜"
        if snap:
            sub = f"{sub} · {snap}"
        tag_label = "Valve VRS 榜单"
        footer_right = RawHtml(
            'Valve · <span class="accent-strong">Regional Standings</span>'
        )
    else:
        title = "HLTV 战队世界排名"
        sub = "Counter-Strike 战队官方积分排名"
        if snap:
            sub = f"{sub} · {snap}"
        tag_label = "HLTV 官方榜"
        footer_right = RawHtml('HLTV · <span class="accent-strong">hltv.org</span>')

    with logo_resolver_scope(logo_resolver):
        if not normalized:
            grid_html = RawHtml(
                f'<div class="inner-card" style="padding:46px 24px;text-align:center;'
                f'color:{MUTE};font-size:16px;">暂无本地排名数据，正在同步名录中…</div>'
            )
        else:
            half = (len(normalized) + 1) // 2
            left_items = normalized[:half]
            right_items = normalized[half:]
            left_rows = "".join(str(_ranking_row(t)) for t in left_items)
            if right_items:
                right_rows = "".join(str(_ranking_row(t)) for t in right_items)
                grid_html = RawHtml(
                    '<div class="rk-grid">'
                    f'<div class="rk-col">{left_rows}</div>'
                    f'<div class="rk-col">{right_rows}</div>'
                    "</div>"
                )
            else:
                grid_html = RawHtml(
                    '<div style="max-width:560px;margin:0 auto;">'
                    f'<div class="rk-col">{left_rows}</div>'
                    "</div>"
                )

        hdr_right = RawHtml(
            f'<span class="pill pill-accent" style="font-size:13.5px;padding:7px 14px;">'
            f"{esc_text(tag_label)} · TOP {len(normalized)}</span>"
            f'<div style="font-size:13px;color:{MUTE};">已收录 {esc(str(total))} 支战队</div>'
        )

        return str(
            card_shell(
                title,
                grid_html,
                subtitle=sub,
                when_text=when_text,
                min_width=1060,
                extra_css=_RANKING_CSS,
                header_badge=trophy_badge(60),
                header_right=hdr_right,
                footer_right=footer_right,
                pad="36px 40px 32px",
            )
        )


async def render_ranking_card(
    renderer: CardRenderer,
    entries: Sequence[RankingEntry | Mapping[str, Any]],
    when_text: str,
    *,
    source: str | None = None,
    total_teams: int | None = None,
    snapshot: str = "",
    meta: Mapping[str, Any] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the VRS / HLTV world ranking card into PNG bytes."""
    html = build_ranking_html(
        entries,
        when_text,
        source=source,
        total_teams=total_teams,
        snapshot=snapshot,
        meta=meta,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=1060)


# ── 5. Head-to-Head (H2H) Card ──────────────────────────────────────────────
def _h2h_match_row(m: H2HMatch, *, show_era: bool) -> RawHtml:
    w1 = m.winner == "team1"
    w2 = m.winner == "team2"
    is_draw = not w1 and not w2
    s1_style = f"font-weight:800;color:{ACCENT_D};" if w1 else f"color:{INK};font-weight:600;"
    s2_style = f"font-weight:800;color:{ACCENT_D};" if w2 else f"color:{INK};font-weight:600;"
    draw_tag = (
        '<span class="pill pill-muted" style="font-size:11px;padding:1px 7px;margin-right:6px;">平</span>'
        if is_draw
        else ""
    )
    era_tag = (
        (
            '<span class="pill pill-accent" style="font-size:10.5px;padding:1px 6px;">CS2</span>'
            if m.is_cs2
            else '<span class="pill pill-muted" style="font-size:10.5px;padding:1px 6px;">CS:GO</span>'
        )
        if show_era
        else ""
    )
    return RawHtml(
        '<div class="h2h-match-row">'
        '<div style="display:flex;align-items:center;gap:10px;min-width:0;flex:1;">'
        f'<span class="tabular" style="font-size:13px;font-weight:600;color:{FAINT};white-space:nowrap;">'
        f"{esc(m.date_text)}</span>"
        f"{era_tag}"
        f'<span class="truncate" style="font-size:15px;font-weight:600;color:{INK};">'
        f"{esc(m.event_name)}</span>"
        "</div>"
        '<div class="tabular" style="display:flex;align-items:center;font-size:16px;white-space:nowrap;flex:none;">'
        f"{draw_tag}"
        f'<span style="{s1_style}">{esc(m.score1)}</span>'
        f'<span style="color:{MUTE};padding:0 5px;">:</span>'
        f'<span style="{s2_style}">{esc(m.score2)}</span>'
        "</div></div>"
    )


def build_h2h_html(
    result: H2HResult,
    when_text: str,
    *,
    vrs: Mapping[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the warm two-team Head-to-Head history card HTML."""
    with vrs_scope(vrs), logo_resolver_scope(logo_resolver):
        badge1 = team_logo_img(result.team1_logo, result.team1, size=70, bg=DARK, fg=CARD)
        badge2 = team_logo_img(result.team2_logo, result.team2, size=70, bg=DARK, fg=CARD)

        total = max(0, int(result.total_matches))
        w1 = max(0, int(result.team1_wins))
        w2 = max(0, int(result.team2_wins))
        draws = max(0, total - w1 - w2)

        if total > 0:
            pct1 = round(w1 / total * 100)
            pct2 = round(w2 / total * 100)
            pct_draw = max(0, 100 - pct1 - pct2)
            if draws == 0:
                pct2 = 100 - pct1
                pct_draw = 0
        else:
            pct1, pct2, pct_draw = 50, 50, 0

        tstars1 = major_stars(majors.team_titles(result.team1), size=14, side="right")
        tstars2 = major_stars(majors.team_titles(result.team2), size=14, side="left")
        vrs1 = vrs_badge(name=result.team1, size=13)
        vrs2 = vrs_badge(name=result.team2, size=13)

        if result.team1_players:
            chips1 = "".join(
                f'<span class="h2h-player-chip">{esc(p)}</span>' for p in result.team1_players
            )
            roster1_html = f'<div class="h2h-roster">{chips1}</div>'
        else:
            roster1_html = f'<div style="font-size:12px;color:{FAINT};margin-top:8px;">暂无阵容数据</div>'

        if result.team2_players:
            chips2 = "".join(
                f'<span class="h2h-player-chip">{esc(p)}</span>' for p in result.team2_players
            )
            roster2_html = f'<div class="h2h-roster" style="justify-content:flex-end;">{chips2}</div>'
        else:
            roster2_html = (
                f'<div style="font-size:12px;color:{FAINT};margin-top:8px;text-align:right;">暂无阵容数据</div>'
            )

        cs2_chip = ""
        if result.cs2_matches > 0 and (
            result.cs2_matches != total
            or result.cs2_team1_wins != w1
            or result.cs2_team2_wins != w2
        ):
            cs2_chip = (
                f'<div style="margin-top:7px;"><span class="pill pill-muted" style="font-size:11.5px;">'
                f"CS2 时代 {result.cs2_team1_wins} – {result.cs2_team2_wins} ({result.cs2_matches} 场)"
                "</span></div>"
            )

        if result.is_fallback:
            mid_html = (
                '<div class="h2h-mid">'
                '<span class="pill pill-accent">近 6 个月无交锋</span>'
                f'<div style="font-size:14px;font-weight:700;color:{INK};margin-top:8px;">展示最近 1 场历史交锋</div>'
                f'<div style="font-size:12px;color:{FAINT};margin-top:3px;">{esc(result.fallback_date)}</div>'
                f"{cs2_chip}</div>"
            )
        elif total > 0:
            score_summary = (
                f"{w1} 胜 · {draws} 平 · {w2} 胜"
                if draws > 0
                else f"{result.team1} {w1} 胜 – {w2} 胜 {result.team2}"
            )
            mid_html = (
                '<div class="h2h-mid">'
                f'<div style="font-size:12.5px;font-weight:700;color:{MUTE};letter-spacing:0.4px;">近 6 个月交手</div>'
                f'<div class="tabular" style="font-size:24px;font-weight:800;color:{INK};margin-top:4px;">'
                f'{total} <span style="font-size:13px;font-weight:600;color:{SUB};">场</span></div>'
                f'<div style="font-size:13px;font-weight:700;color:{ACCENT_D};margin-top:4px;">'
                f"{esc(score_summary)}</div>"
                f"{cs2_chip}</div>"
            )
        else:
            mid_html = (
                '<div class="h2h-mid">'
                f'<div style="font-size:13.5px;font-weight:600;color:{FAINT};">近 6 个月无交手记录</div>'
                f"{cs2_chip}</div>"
            )

        top_tag = "历史回退" if result.is_fallback else "宿敌对决"
        if result.is_fallback:
            section_title = (
                f"两队最近 1 场历史交锋 ({result.fallback_date})"
                if result.fallback_date
                else "两队最近 1 场历史交锋"
            )
            fallback_notice = (
                '<div class="h2h-notice">'
                "近 6 个月两队无交锋记录，已自动回退展示最近 1 场历史交手"
                + (f"（{esc(result.fallback_date)}）" if result.fallback_date else "")
                + "</div>"
            )
        else:
            n_m = len(result.matches)
            section_title = f"近 6 个月交锋记录 (共 {n_m} 场)" if n_m else "近 6 个月交锋记录"
            fallback_notice = ""

        shown_matches = result.matches[:8]
        eras = {m.is_cs2 for m in shown_matches}
        show_era = len(eras) > 1 or (bool(shown_matches) and not shown_matches[0].is_cs2)
        if shown_matches:
            match_rows = "".join(str(_h2h_match_row(m, show_era=show_era)) for m in shown_matches)
        else:
            match_rows = (
                f'<div style="padding:20px;text-align:center;color:{FAINT};font-size:15px;">'
                "近 6 个月及历史暂无两队正赛交锋记录</div>"
            )

        draw_bar = (
            f'<div style="width:{pct_draw}%;background:{FAINT};height:100%;"></div>'
            if pct_draw > 0
            else ""
        )

        hdr_title = RawHtml(
            '战队交手历史 <span style="font-weight:500;color:var(--cs2-sub);">· HEAD TO HEAD (近 6 个月)</span>'
        )
        hdr_right = RawHtml(
            f'<span class="pill pill-accent" style="font-size:14px;padding:7px 15px;">{esc_text(top_tag)}</span>'
        )

        body = RawHtml(
            '<div class="h2h-panel">'
            '<div class="h2h-sides">'
            '<div class="h2h-side">'
            '<div style="display:flex;align-items:center;gap:14px;">'
            f"{badge1}"
            '<div style="min-width:0;">'
            '<div style="display:flex;align-items:center;gap:5px;min-width:0;">'
            f'<span class="h2h-team-name">{esc(result.team1)}</span>{tstars1}{vrs1}</div>'
            f'<div style="font-size:13.5px;color:{MUTE};margin-top:3px;">胜率 '
            f'<span class="tabular" style="color:{ACCENT_D};font-weight:700;">{pct1}%</span></div>'
            "</div></div>"
            f"{roster1_html}"
            "</div>"
            f"{mid_html}"
            '<div class="h2h-side" style="display:flex;flex-direction:column;align-items:flex-end;">'
            '<div style="display:flex;align-items:center;justify-content:flex-end;gap:14px;width:100%;">'
            '<div style="min-width:0;text-align:right;">'
            '<div style="display:flex;align-items:center;justify-content:flex-end;gap:5px;min-width:0;">'
            f'{vrs2}{tstars2}<span class="h2h-team-name">{esc(result.team2)}</span></div>'
            f'<div style="font-size:13.5px;color:{MUTE};margin-top:3px;">胜率 '
            f'<span class="tabular" style="color:{ACCENT_D};font-weight:700;">{pct2}%</span></div>'
            "</div>"
            f"{badge2}"
            "</div>"
            f"{roster2_html}"
            "</div></div>"
            '<div class="h2h-bar">'
            f'<div style="width:{pct1}%;background:{ACCENT};height:100%;"></div>'
            f"{draw_bar}"
            f'<div style="width:{pct2}%;background:#4A6984;height:100%;"></div>'
            "</div></div>"
            '<div style="margin-top:26px;">'
            f'<div style="font-size:18px;font-weight:700;color:{INK};letter-spacing:-0.2px;margin-bottom:12px;">'
            f"{esc(section_title)}</div>"
            f"{fallback_notice}"
            f'<div class="h2h-list">{match_rows}</div>'
            "</div>"
        )

        return str(
            card_shell(
                hdr_title,
                body,
                subtitle="数据来源 HLTV",
                when_text=when_text,
                min_width=920,
                extra_css=_H2H_CSS,
                header_right=hdr_right,
                pad="42px 46px 36px",
            )
        )


async def render_h2h_card(
    renderer: CardRenderer,
    result: H2HResult,
    when_text: str,
    *,
    vrs: Mapping[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the Head-to-Head card into PNG bytes."""
    html = build_h2h_html(result, when_text, vrs=vrs, logo_resolver=logo_resolver)
    return await renderer.render(html, min_width=920)


__all__ = [
    "build_h2h_html",
    "build_player_compare_html",
    "build_player_profile_html",
    "build_ranking_html",
    "build_team_profile_html",
    "render_h2h_card",
    "render_player_compare_card",
    "render_player_profile_card",
    "render_ranking_card",
    "render_team_profile_card",
]
