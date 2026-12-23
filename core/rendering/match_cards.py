"""Match map result and match-start notification card builders.

Built on :mod:`core.rendering.theme` so all scraped HLTV fields are escaped by
default, volatile footer timestamps are annotated for :class:`PngCache`
normalization, and card widths stay safe against horizontal clipping.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from typing import TYPE_CHECKING

from core.domain import majors
from core.domain.models import (
    CN_TZ,
    LineupTeam,
    MapResult,
    MatchDetail,
    PlayerStat,
    VrsCell,
    VrsRow,
)

from .theme import (
    ACCENT,
    ACCENT_RGB,
    CARD,
    DARK,
    DARK2,
    LogoResolver,
    RawHtml,
    esc_text,
    join_html,
    logo_resolver_scope,
    lookup_vrs_rank,
    major_stars,
    team_logo_img,
    vrs_badge,
    vrs_scope,
)
from .theme import card_shell as _card_shell

if TYPE_CHECKING:
    from .engine import CardRenderer

_DEFAULT_MATCH_MIN_WIDTH = 920
_BO5_MATCH_MIN_WIDTH = 960

_MATCH_CARD_CSS = f"""
.mc-score-panel {{
  padding: 22px 24px;
}}
.mc-score-head {{
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
}}
.mc-score-cap {{
  font-size: 15px;
  color: var(--cs2-mute);
  font-weight: 500;
  letter-spacing: 0.2px;
}}
.mc-score-line {{
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 26px;
}}
.mc-score-team {{
  display: inline-flex;
  align-items: center;
  flex: none;
}}
.mc-chips {{
  display: flex;
  gap: 12px;
  margin-top: 22px;
}}
.mc-chip {{
  flex: 1;
  min-width: 0;
  border: 1px solid var(--cs2-border);
  border-radius: 14px;
  background: var(--cs2-inner);
  padding: 13px 14px;
  display: flex;
  flex-direction: column;
  gap: 9px;
}}
.mc-chip-cur {{
  border: 1.5px solid var(--cs2-accent);
  background: var(--cs2-accent-bg);
}}
.mc-chip-tbd {{
  background: var(--cs2-inner2);
}}
.mc-chip-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.mc-chip-name {{
  font-size: 15px;
  font-weight: 600;
  color: var(--cs2-ink);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.mc-chip-cur .mc-chip-name {{
  font-weight: 700;
  color: var(--cs2-accent-d);
}}
.mc-chip-tbd .mc-chip-name {{
  color: var(--cs2-faint2);
}}
.mc-chip-score {{
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-variant-numeric: tabular-nums;
  color: var(--cs2-sub);
}}
.mc-chip-cur .mc-chip-score {{
  font-weight: 600;
}}
.mc-chip-win {{
  color: var(--cs2-accent-d);
  font-weight: 700;
}}
.mc-chip-lose {{
  color: var(--cs2-faint2);
}}
.mc-chip-tbd-txt {{
  font-size: 14px;
  color: var(--cs2-faint3);
}}
.mc-pick {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex: none;
}}
.mc-pick-lbl {{
  font-size: 11.5px;
  font-weight: 600;
  color: var(--cs2-mute);
  letter-spacing: 0.2px;
}}
.mc-chip-cur .mc-pick-lbl {{
  color: var(--cs2-accent-d);
}}
.mc-chip-tbd .mc-pick-lbl {{
  color: var(--cs2-faint2);
}}
.mc-map-bar {{
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-top: 26px;
  padding: 0 2px;
}}
.mc-map-left {{
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}}
.mc-map-title {{
  display: flex;
  align-items: center;
  gap: 11px;
  flex-wrap: wrap;
}}
.mc-map-no {{
  font-size: 15px;
  color: var(--cs2-mute);
  font-weight: 500;
}}
.mc-map-name {{
  font-size: 21px;
  font-weight: 600;
  color: var(--cs2-ink);
  letter-spacing: -0.2px;
}}
.mc-map-halves {{
  font-size: 14px;
  color: var(--cs2-faint);
  font-variant-numeric: tabular-nums;
}}
.mc-map-res {{
  font-size: 20px;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.2px;
  text-align: right;
  white-space: nowrap;
  flex: none;
}}
.mc-res-team-win {{
  font-weight: 600;
  color: var(--cs2-ink);
}}
.mc-res-team-lose {{
  color: var(--cs2-sub);
}}
.mc-res-sc-win {{
  font-weight: 700;
  color: var(--cs2-accent);
}}
.mc-res-sc-lose {{
  font-weight: 700;
  color: var(--cs2-sub);
}}
.mc-ratings-grid {{
  margin-top: 24px;
}}
.mc-tbl-team {{
  display: flex;
  align-items: center;
  min-width: 0;
  flex: 1;
  gap: 6px;
}}
.mc-tbl-tname {{
  font-size: 18px;
  font-weight: 600;
  color: var(--cs2-ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.tbl-head-win .mc-tbl-tname {{
  color: var(--cs2-accent-d);
}}
.mc-player-left {{
  display: flex;
  align-items: center;
  min-width: 0;
  flex: 1;
}}
.mc-player-nick {{
  font-size: 16px;
  color: var(--cs2-row);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.mc-player-stats {{
  display: flex;
  align-items: center;
  gap: 14px;
  flex: none;
}}
.mc-player-kd {{
  font-size: 14px;
  color: var(--cs2-mute);
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.3px;
  min-width: 52px;
  text-align: right;
}}
.mc-player-rating {{
  font-size: 17px;
  min-width: 38px;
  text-align: right;
}}
.mc-vrs {{
  margin-top: 24px;
}}
.mc-vrs-head {{
  display: flex;
  align-items: center;
  padding: 12px 20px;
  background: var(--cs2-panel);
  border-bottom: 1px solid var(--cs2-border-r);
}}
.mc-vrs-title-wrap {{
  flex: 1.5;
  min-width: 0;
  display: flex;
  align-items: baseline;
  gap: 9px;
}}
.mc-vrs-title {{
  font-size: 15px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: 0.2px;
  flex: none;
}}
.mc-vrs-note {{
  font-size: 12px;
  color: var(--cs2-mute);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.mc-vrs-col-head {{
  flex: 1;
  text-align: center;
  font-size: 13px;
  color: var(--cs2-mute);
  font-weight: 600;
  letter-spacing: 0.3px;
}}
.mc-vrs-row {{
  display: flex;
  align-items: center;
  padding: 13px 20px;
  border-top: 1px solid var(--cs2-border-s);
}}
.mc-vrs-row:first-child {{
  border-top: none;
}}
.mc-vrs-team {{
  flex: 1.5;
  display: flex;
  align-items: center;
  gap: 11px;
  min-width: 0;
}}
.mc-vrs-tname {{
  font-size: 17px;
  color: var(--cs2-ink);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.mc-vrs-cell {{
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
}}
.mc-vrs-pts {{
  font-size: 18px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.2px;
  font-variant-numeric: tabular-nums;
}}
.mc-vrs-pos {{
  color: var(--cs2-good);
}}
.mc-vrs-neg {{
  color: var(--cs2-bad);
}}
.mc-vrs-empty {{
  font-size: 17px;
  color: var(--cs2-faint3);
}}
.mc-start-pill {{
  font-size: 14.5px;
  padding: 7px 16px;
  letter-spacing: 0.3px;
}}
.mc-vs-panel {{
  padding: 30px 26px;
  display: flex;
  align-items: center;
  gap: 18px;
}}
.mc-vs-col {{
  display: flex;
  flex-direction: column;
  gap: 9px;
  flex: 1;
  min-width: 0;
}}
.mc-vs-left {{
  align-items: flex-start;
  text-align: left;
}}
.mc-vs-right {{
  align-items: flex-end;
  text-align: right;
}}
.mc-vs-name-row {{
  display: flex;
  align-items: center;
  max-width: 100%;
}}
.mc-vs-left .mc-vs-name-row {{
  justify-content: flex-start;
}}
.mc-vs-right .mc-vs-name-row {{
  justify-content: flex-end;
}}
.mc-vs-name {{
  font-size: 26px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.3px;
  line-height: 1.12;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.mc-vs-rank {{
  font-size: 14px;
  color: var(--cs2-mute);
  font-weight: 500;
}}
.mc-vs-roster {{
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
}}
.mc-vs-player {{
  display: flex;
  align-items: center;
  padding: 2px 0;
}}
.mc-vs-left .mc-vs-player {{
  justify-content: flex-start;
}}
.mc-vs-right .mc-vs-player {{
  justify-content: flex-end;
}}
.mc-vs-nick {{
  font-size: 16px;
  color: var(--cs2-sub);
  letter-spacing: -0.1px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}}
.mc-vs-tbd {{
  font-size: 14px;
  color: var(--cs2-faint);
  padding: 3px 0;
}}
.mc-vs-center {{
  flex: none;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 0 8px;
}}
.mc-vs-word {{
  font-size: 40px;
  font-weight: 800;
  color: var(--cs2-accent);
  letter-spacing: 1px;
  line-height: 1;
}}
.mc-vs-time {{
  font-size: 14px;
  color: var(--cs2-mute);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}}
.mc-start-badge {{
  border: 1px solid rgba({ACCENT_RGB},0.24);
}}
""".strip()


def _safe_dt(ms: int) -> datetime | None:
    if not ms or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, CN_TZ)
    except (OSError, OverflowError, ValueError):
        return None


def _fmt_score(value: int | None) -> str:
    return str(value) if value is not None else "—"


def _match_subtitle(match: MatchDetail) -> str:
    parts: list[str] = []
    if match.stage:
        parts.append(str(match.stage))
    parts.append(f"BO{match.best_of}")
    parts.append("LAN" if match.is_lan else "线上")
    return " · ".join(parts)


def _pick_tag(match: MatchDetail, mp: MapResult, *, size: int = 16) -> RawHtml:
    """Render map picker badge (`[logo] Picked` or `[event logo] Decider`)."""
    if not mp.picked_by:
        return RawHtml("")
    if mp.picked_by == "decider":
        logo, name, label = match.event_logo, match.event_name, "Decider"
    elif mp.picked_by == "team1":
        logo, name, label = match.team1_logo, match.team1, "Picked"
    else:
        logo, name, label = match.team2_logo, match.team2, "Picked"
    badge = team_logo_img(logo, name, size=size, bg=DARK2, fg=CARD)
    return RawHtml(f'<span class="mc-pick">{badge}<span class="mc-pick-lbl">{label}</span></span>')


def _score_team(name: str, logo: str | None, *, won: bool, side: str) -> RawHtml:
    badge = team_logo_img(logo, name, size=52, bg=ACCENT if won else DARK2, fg=CARD)
    stars = major_stars(majors.team_titles(name), size=20, side=side)
    inner = join_html([stars, badge]) if side == "left" else join_html([badge, stars])
    return RawHtml(f'<span class="mc-score-team">{inner}</span>')


def _score_panel(
    caption: str,
    b1: RawHtml,
    s1: int | None,
    s2: int | None,
    *,
    win1: bool,
    win2: bool,
    b2: RawHtml,
    chips: RawHtml | None = None,
) -> RawHtml:
    c1 = "score-win" if win1 else "score-lose"
    c2 = "score-win" if win2 else "score-lose"
    chips_html = RawHtml(f'<div class="mc-chips">{chips}</div>') if chips else RawHtml("")
    return RawHtml(
        '<div class="panel mc-score-panel">'
        '<div class="mc-score-head">'
        f'<div class="mc-score-cap">{esc_text(caption)}</div>'
        f'<div class="mc-score-line">{b1}'
        f'<span class="score-big">'
        f'<span class="{c1}">{esc_text(_fmt_score(s1))}</span>'
        '<span class="score-sep"> – </span>'
        f'<span class="{c2}">{esc_text(_fmt_score(s2))}</span>'
        f"</span>{b2}</div>"
        f"</div>{chips_html}</div>"
    )


def _series_panel(match: MatchDetail, map_index: int, s1: int, s2: int) -> RawHtml:
    b1 = _score_team(match.team1, match.team1_logo, won=s1 > s2, side="left")
    b2 = _score_team(match.team2, match.team2_logo, won=s2 > s1, side="right")

    chip_items: list[RawHtml] = []
    for i, mp in enumerate(match.maps):
        is_cur = i == map_index
        map_name = esc_text(mp.name or "?")
        pick = _pick_tag(match, mp, size=15)
        head = RawHtml(f'<div class="mc-chip-head"><span class="mc-chip-name">{map_name}</span>{pick}</div>')

        if mp.finished and mp.winner:
            t1_won = mp.winner == "team1"
            t2_won = mp.winner == "team2"
            bl = team_logo_img(
                match.team1_logo,
                match.team1,
                size=16,
                dim=not t1_won,
                bg=ACCENT if t1_won else DARK2,
                fg=CARD,
            )
            br = team_logo_img(
                match.team2_logo,
                match.team2,
                size=16,
                dim=not t2_won,
                bg=ACCENT if t2_won else DARK2,
                fg=CARD,
            )
            cls1 = "mc-chip-win" if t1_won else "mc-chip-lose"
            cls2 = "mc-chip-win" if t2_won else "mc-chip-lose"
            score_row = RawHtml(
                f'<div class="mc-chip-score">{bl}'
                f'<span><span class="{cls1}">{esc_text(_fmt_score(mp.team1_score))}</span>'
                '<span class="score-sep"> – </span>'
                f'<span class="{cls2}">{esc_text(_fmt_score(mp.team2_score))}</span></span>'
                f"{br}</div>"
            )
            chip_cls = "mc-chip mc-chip-cur" if is_cur else "mc-chip"
            chip_items.append(RawHtml(f'<div class="{chip_cls}">{head}{score_row}</div>'))
        else:
            chip_cls = "mc-chip mc-chip-cur" if is_cur else "mc-chip mc-chip-tbd"
            chip_items.append(
                RawHtml(f'<div class="{chip_cls}">{head}<div class="mc-chip-tbd-txt">待定</div></div>')
            )

    return _score_panel(
        f"系列赛进程 · BO{match.best_of}",
        b1,
        s1,
        s2,
        win1=s1 > s2,
        win2=s2 > s1,
        b2=b2,
        chips=join_html(chip_items),
    )


def _bo1_result_panel(match: MatchDetail, mp: MapResult) -> RawHtml:
    s1 = mp.team1_score if mp.team1_score is not None else 0
    s2 = mp.team2_score if mp.team2_score is not None else 0
    t1w = mp.winner == "team1"
    t2w = mp.winner == "team2"
    b1 = _score_team(match.team1, match.team1_logo, won=t1w, side="left")
    b2 = _score_team(match.team2, match.team2_logo, won=t2w, side="right")
    cap = f"{mp.name} · BO{match.best_of}" if mp.name else f"比赛结果 · BO{match.best_of}"
    return _score_panel(cap, b1, s1, s2, win1=t1w, win2=t2w, b2=b2)


def _rating_table(
    team: str,
    logo: str | None,
    players: list[PlayerStat],
    *,
    result: str | None = None,
    show_vrs: bool = False,
) -> RawHtml:
    won = result == "win"
    tbl_cls = "tbl tbl-win" if won else "tbl"
    head_cls = "tbl-head tbl-head-win" if won else "tbl-head tbl-head-lose"
    badge = team_logo_img(logo, team, size=26, bg=ACCENT if won else DARK2, fg=CARD)
    stars = major_stars(majors.team_titles(team), size=12)
    vrs_html = vrs_badge(name=team, size=12) if show_vrs else RawHtml("")

    if result == "win":
        tag = RawHtml('<span class="win-tag">WIN</span>')
    elif result == "lose":
        tag = RawHtml('<span class="lose-tag">LOSE</span>')
    else:
        tag = RawHtml("")

    row_items: list[RawHtml] = []
    for player in sorted(players, key=lambda x: x.rating, reverse=True):
        kd = player.kd
        kd_html = (
            RawHtml(f'<span class="mc-player-kd">{esc_text(kd)}</span>')
            if kd
            else RawHtml('<span class="mc-player-kd"></span>')
        )
        p_stars = major_stars(
            majors.player_titles(player.nick, player_id=player.player_id or None),
            size=11,
        )
        r_cls = "rating-good" if float(player.rating) >= 1.0 else "rating-bad"
        rating_txt = f"{float(player.rating):.2f}"
        row_items.append(
            RawHtml(
                '<div class="tbl-row">'
                '<span class="mc-player-left">'
                f'<span class="mc-player-nick">{esc_text(player.nick)}</span>{p_stars}'
                "</span>"
                f'<div class="mc-player-stats">{kd_html}'
                f'<span class="{r_cls} mc-player-rating">{esc_text(rating_txt)}</span>'
                "</div></div>"
            )
        )

    rows_html = (
        join_html(row_items)
        if row_items
        else RawHtml('<div class="tbl-empty">评分待更新</div>')
    )
    return RawHtml(
        f'<div class="{tbl_cls}">'
        f'<div class="{head_cls}">{badge}'
        f'<span class="mc-tbl-team">'
        f'<span class="mc-tbl-tname">{esc_text(team or "TBD")}</span>{stars}{vrs_html}'
        f"</span>{tag}</div>"
        f"<div>{rows_html}</div></div>"
    )


def _vrs_cell_html(cell: VrsCell | None) -> RawHtml:
    if cell is None:
        return RawHtml('<span class="mc-vrs-empty">—</span>')
    pts_html = RawHtml("")
    if cell.points:
        pts_cls = "mc-vrs-pts"
        if cell.signed:
            pts_cls += " mc-vrs-pos" if cell.points.startswith("+") else " mc-vrs-neg"
        pts_html = RawHtml(f'<span class="{pts_cls}">{esc_text(cell.points)}</span>')
    pill_html = vrs_badge(cell.rank, delta=cell.rank_delta, pill=True) if cell.rank else RawHtml("")
    if not pts_html and not pill_html:
        return RawHtml('<span class="mc-vrs-empty">—</span>')
    return join_html([pts_html, pill_html])


def _vrs_panel(match: MatchDetail) -> RawHtml:
    """Render Valve VRS forecast / post-match settled panel if present."""
    forecast = match.vrs
    if forecast is None:
        return RawHtml("")
    pair = forecast.pair(match.team1, match.team2)
    if not pair:
        return RawHtml("")
    row1, row2 = pair

    winner: str | None = None
    if match.series_over and match.series1 != match.series2:
        winner = "team1" if match.series1 > match.series2 else "team2"

    if forecast.settled:
        title, note = "VRS 赛果", "本场对 Valve 世界排名的影响"
        labels = ("赛前", "赛果")

        def pick_cells(r: VrsRow, won: bool) -> list[VrsCell | None]:
            return [r.current, r.win]

    elif winner:
        title, note = "VRS 赛果", "HLTV 尚未结算，按本场胜负取预测值"
        labels = ("赛前", "赛果 · 预计")

        def pick_cells(r: VrsRow, won: bool) -> list[VrsCell | None]:
            return [r.current, r.win if won else r.lose]

    else:
        title, note = "VRS 预测", "本场对 Valve 世界排名的预计影响"
        labels = ("当前", "若获胜", "若失利")

        def pick_cells(r: VrsRow, won: bool) -> list[VrsCell | None]:
            return [r.current, r.win, r.lose]

    head_cols = join_html(
        RawHtml(f'<div class="mc-vrs-col-head">{esc_text(lb)}</div>') for lb in labels
    )

    def render_row(row: VrsRow, name: str, logo: str | None, won: bool) -> RawHtml:
        badge = team_logo_img(logo, name, size=24, bg=DARK2, fg=CARD)
        val_cols = join_html(
            RawHtml(f'<div class="mc-vrs-cell">{_vrs_cell_html(c)}</div>')
            for c in pick_cells(row, won)
        )
        return RawHtml(
            '<div class="mc-vrs-row">'
            f'<div class="mc-vrs-team">{badge}'
            f'<span class="mc-vrs-tname">{esc_text(name or row.name)}</span></div>'
            f"{val_cols}</div>"
        )

    rows = join_html(
        [
            render_row(row1, match.team1, match.team1_logo, winner == "team1"),
            render_row(row2, match.team2, match.team2_logo, winner == "team2"),
        ]
    )
    return RawHtml(
        '<div class="inner-card mc-vrs">'
        '<div class="mc-vrs-head">'
        '<div class="mc-vrs-title-wrap">'
        f'<span class="mc-vrs-title">{esc_text(title)}</span>'
        f'<span class="mc-vrs-note">{esc_text(note)}</span>'
        f"</div>{head_cols}</div>"
        f"<div>{rows}</div></div>"
    )


def _map_card_min_width(match: MatchDetail) -> int:
    return _BO5_MATCH_MIN_WIDTH if len(match.maps) >= 5 else _DEFAULT_MATCH_MIN_WIDTH


def build_map_card_html(
    match: MatchDetail,
    map_index: int,
    when_text: str,
    *,
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build HTML for a single finished map report card."""
    mp = match.maps[map_index]
    idx = map_index if map_index >= 0 else len(match.maps) + map_index
    upto = [x for x in match.maps[: idx + 1] if x.finished]
    s1 = sum(1 for x in upto if x.winner == "team1")
    s2 = sum(1 for x in upto if x.winner == "team2")

    with ExitStack() as stack:
        if vrs is not None:
            stack.enter_context(vrs_scope(vrs))
        if logo_resolver is not None:
            stack.enter_context(logo_resolver_scope(logo_resolver))

        event_name = str(match.event_name or "CS2 比赛")
        event_badge = team_logo_img(match.event_logo, event_name, size=60, bg=DARK, fg=CARD)

        result_panel = (
            _bo1_result_panel(match, mp)
            if match.best_of <= 1
            else _series_panel(match, idx, s1, s2)
        )

        t1_win = mp.winner == "team1"
        t2_win = mp.winner == "team2"
        map_no = f"第 {idx + 1} 张" if match.best_of > 1 else "单图"
        halves_html = (
            RawHtml(f'<div class="mc-map-halves">半场 {esc_text(mp.halves)}</div>')
            if mp.halves
            else RawHtml("")
        )
        pick_html = _pick_tag(match, mp, size=18)

        if match.best_of > 1:
            n1_cls = "mc-res-team-win" if t1_win else "mc-res-team-lose"
            n2_cls = "mc-res-team-win" if t2_win else "mc-res-team-lose"
            sc1_cls = "mc-res-sc-win" if t1_win else "mc-res-sc-lose"
            sc2_cls = "mc-res-sc-win" if t2_win else "mc-res-sc-lose"
            map_result = RawHtml(
                '<div class="mc-map-res">'
                f'<span class="{n1_cls}">{esc_text(match.team1)}</span> '
                f'<span class="{sc1_cls}">{esc_text(_fmt_score(mp.team1_score))}</span>'
                '<span class="score-sep"> – </span>'
                f'<span class="{sc2_cls}">{esc_text(_fmt_score(mp.team2_score))}</span> '
                f'<span class="{n2_cls}">{esc_text(match.team2)}</span>'
                "</div>"
            )
        else:
            map_result = RawHtml("")

        map_bar = RawHtml(
            '<div class="mc-map-bar">'
            '<div class="mc-map-left">'
            '<div class="mc-map-title">'
            f'<span class="mc-map-no">{esc_text(map_no)}</span>'
            f'<span class="mc-map-name">{esc_text(mp.name or "TBD")}</span>'
            f"{pick_html}</div>{halves_html}</div>"
            f"{map_result}</div>"
        )

        show_inline_vrs = match.vrs is None
        res1 = ("win" if t1_win else "lose") if mp.winner else None
        res2 = ("win" if t2_win else "lose") if mp.winner else None
        ratings_grid = RawHtml(
            '<div class="grid-2 mc-ratings-grid">'
            f"{_rating_table(match.team1, match.team1_logo, mp.team1_players, result=res1, show_vrs=show_inline_vrs)}"
            f"{_rating_table(match.team2, match.team2_logo, mp.team2_players, result=res2, show_vrs=show_inline_vrs)}"
            "</div>"
        )

        vrs_html = _vrs_panel(match)
        body = join_html([result_panel, map_bar, ratings_grid, vrs_html])
        min_w = _map_card_min_width(match)
        return str(
            _card_shell(
                event_name,
                body,
                subtitle=_match_subtitle(match),
                when_text=str(when_text),
                min_width=min_w,
                extra_css=_MATCH_CARD_CSS,
                header_badge=event_badge,
            )
        )


def _resolve_lineup_pair(
    match: MatchDetail, lineups: list[LineupTeam] | None
) -> tuple[LineupTeam | None, LineupTeam | None]:
    items = list(lineups if lineups is not None else match.lineups)
    if not items:
        return None, None
    by_ord = {t.ordinal: t for t in items}
    l1, l2 = by_ord.get(1), by_ord.get(2)
    if l1 is not None or l2 is not None:
        return l1, l2
    n1 = (match.team1 or "").strip().casefold()
    n2 = (match.team2 or "").strip().casefold()
    for item in items:
        key = (item.name or "").strip().casefold()
        if key and key == n1 and l1 is None:
            l1 = item
        elif key and key == n2 and l2 is None:
            l2 = item
    if l1 is None and len(items) >= 1:
        l1 = items[0]
    if l2 is None and len(items) >= 2:
        l2 = items[1]
    return l1, l2


def _resolve_start_text(match: MatchDetail, explicit: str) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    countdown = (match.countdown or "").strip()
    if countdown:
        return "比赛开始" if countdown.upper() == "LIVE" else countdown
    dt = _safe_dt(match.start_unix)
    if dt is not None:
        today = datetime.now(CN_TZ).date()
        if dt.date() == today:
            return f"{dt.strftime('%H:%M')} 开赛"
        return f"{dt.month}月{dt.day}日 {dt.strftime('%H:%M')}"
    return "即将开赛"


def _start_team_col(
    name: str,
    logo: str | None,
    rank: int | None,
    players: list[tuple[str, str]],
    *,
    align: str,
    has_vrs_panel: bool,
) -> RawHtml:
    badge = team_logo_img(logo, name or "待定", size=76, bg=DARK, fg=CARD)
    side = "right" if align == "left" else "left"
    col_cls = "mc-vs-col mc-vs-left" if align == "left" else "mc-vs-col mc-vs-right"

    tstars = major_stars(majors.team_titles(name), size=14, side=side)
    tname = RawHtml(f'<span class="mc-vs-name">{esc_text(name or "待定")}</span>')
    name_inner = join_html([tname, tstars]) if side == "right" else join_html([tstars, tname])
    name_row = RawHtml(f'<div class="mc-vs-name-row">{name_inner}</div>')

    rank_html = RawHtml("")
    if rank and int(rank) > 0:
        rank_html = RawHtml(f'<div class="mc-vs-rank">世界第 {int(rank)} 位</div>')
    elif not has_vrs_panel:
        vrs_rk = lookup_vrs_rank(name)
        if vrs_rk:
            rank_html = RawHtml(f'<div class="mc-vs-rank">VRS #{int(vrs_rk)}</div>')

    nick_rows: list[RawHtml] = []
    for pid, nk in players:
        st = major_stars(majors.player_titles(nk, player_id=pid or None), size=10, side=side)
        txt = RawHtml(f'<span class="mc-vs-nick">{esc_text(nk)}</span>')
        inner = join_html([txt, st]) if side == "right" else join_html([st, txt])
        nick_rows.append(RawHtml(f'<div class="mc-vs-player">{inner}</div>'))

    roster_inner = (
        join_html(nick_rows)
        if nick_rows
        else RawHtml('<div class="mc-vs-tbd">阵容待定</div>')
    )
    return RawHtml(
        f'<div class="{col_cls}">{badge}{name_row}{rank_html}'
        f'<div class="mc-vs-roster">{roster_inner}</div></div>'
    )


def build_match_start_html(
    match: MatchDetail,
    when_text: str,
    *,
    lineups: list[LineupTeam] | None = None,
    start_text: str = "",
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build HTML for a match-start / upcoming subscribed matchup card."""
    with ExitStack() as stack:
        if vrs is not None:
            stack.enter_context(vrs_scope(vrs))
        if logo_resolver is not None:
            stack.enter_context(logo_resolver_scope(logo_resolver))

        l1, l2 = _resolve_lineup_pair(match, lineups)
        name1 = match.team1 or (l1.name if l1 else "")
        name2 = match.team2 or (l2.name if l2 else "")
        logo1 = match.team1_logo or (l1.logo_url if l1 else None)
        logo2 = match.team2_logo or (l2.logo_url if l2 else None)
        p1 = l1.players if l1 else []
        p2 = l2.players if l2 else []
        r1 = l1.rank if l1 else None
        r2 = l2.rank if l2 else None

        event_name = str(match.event_name or "CS2 比赛")
        event_badge = team_logo_img(match.event_logo, event_name, size=60, bg=DARK, fg=CARD)
        pill = RawHtml('<span class="pill pill-accent mc-start-pill mc-start-badge">开赛提醒</span>')
        resolved_start = _resolve_start_text(match, start_text)
        has_vrs_panel = match.vrs is not None and match.vrs.pair(name1, name2) is not None

        vs_panel = RawHtml(
            '<div class="panel mc-vs-panel">'
            f"{_start_team_col(name1, logo1, r1, p1, align='left', has_vrs_panel=has_vrs_panel)}"
            '<div class="mc-vs-center">'
            '<div class="mc-vs-word">VS</div>'
            f'<div class="mc-vs-time">{esc_text(resolved_start)}</div>'
            "</div>"
            f"{_start_team_col(name2, logo2, r2, p2, align='right', has_vrs_panel=has_vrs_panel)}"
            "</div>"
        )
        vrs_html = _vrs_panel(match)
        body = join_html([vs_panel, vrs_html])
        return str(
            _card_shell(
                event_name,
                body,
                subtitle=_match_subtitle(match),
                when_text=str(when_text),
                min_width=_DEFAULT_MATCH_MIN_WIDTH,
                extra_css=_MATCH_CARD_CSS,
                header_badge=event_badge,
                header_right=pill,
            )
        )


async def render_map_card(
    renderer: CardRenderer,
    match: MatchDetail,
    map_index: int,
    when_text: str,
    *,
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render a map result card to PNG bytes via ``renderer``."""
    html = build_map_card_html(
        match,
        map_index,
        when_text,
        vrs=vrs,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=_map_card_min_width(match))


async def render_match_start_card(
    renderer: CardRenderer,
    match: MatchDetail,
    when_text: str,
    *,
    lineups: list[LineupTeam] | None = None,
    start_text: str = "",
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render a match-start notification card to PNG bytes via ``renderer``."""
    html = build_match_start_html(
        match,
        when_text,
        lineups=lineups,
        start_text=start_text,
        vrs=vrs,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=_DEFAULT_MATCH_MIN_WIDTH)


__all__ = [
    "build_map_card_html",
    "build_match_start_html",
    "render_map_card",
    "render_match_start_card",
]
