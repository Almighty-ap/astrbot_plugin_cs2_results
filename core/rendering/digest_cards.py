"""Morning report, event finale, HLTV news, and help card builders.

Built exclusively on :mod:`core.rendering.theme` and :mod:`core.domain`:
- Zero direct coupling to storage or scraping layers.
- Every untrusted/scraped field (including ``m.best_of``, team/event names,
  dates, news titles/summaries, links, and configurable times) is strictly
  HTML-escaped via :func:`esc` / :func:`esc_text` and :func:`safe_url`.
- Fixes legacy audit regressions:
  - Morning report escapes ``m.best_of``, accepts configurable ``report_time``
    (never hardcoding ``"08:30"``), and enforces single-line ellipsis truncation
    (``overflow:hidden; text-overflow:ellipsis; white-space:nowrap; min-width:0``)
    on every team name span.
  - Help card uses responsive :func:`cmd_row` (eliminating the legacy 228px
    pill overlap on ``/cs2 对比 <选手A> <选手B> [选手C]``), lists all v2.0 public
    commands, and accepts configurable ``morning_report_time``.
  - News card uses clean fluid dynamic width without fixed-width whitespace gaps.
  - Event finale card renders champion banner, Top 8 placements, MVP card with
    rating/photo, EVP badges, and Best 5 / Team of the Event with graceful
    per-section degradation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..domain import majors
from ..domain.models import (
    CN_TZ,
    EventFinaleData,
    FinalePlacement,
    FinalePlayerAward,
    FinishedMatch,
    ScheduledMatch,
    TranslatedNews,
)
from .theme import (
    ACCENT,
    ACCENT_BG,
    ACCENT_D,
    ACCENT_RGB,
    BORDER,
    CARD,
    DARK,
    DARK2,
    FAINT,
    INK,
    INNER,
    MUTE,
    PANEL,
    SUB,
    LogoResolver,
    RawHtml,
    badge_circle,
    card_shell,
    cmd_row,
    esc,
    esc_text,
    hltv_brand_badge,
    logo_resolver_scope,
    major_stars,
    rating_color,
    resolve_logo_uri,
    safe_url,
    section_header,
    team_logo_img,
    vrs_badge,
    vrs_scope,
)

if TYPE_CHECKING:
    from .engine import CardRenderer

# ── 1. Morning Report Card (Daily Digest) ───────────────────────────────────
_MORNING_CSS = """
.mr-section {
  margin-top: 24px;
}
.mr-section:first-child {
  margin-top: 0;
}
.mr-sec-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 10px;
}
.mr-sec-cn {
  font-size: 17px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.2px;
}
.mr-sec-en {
  font-size: 13px;
  color: var(--cs2-mute);
  font-weight: 500;
}
.mr-box {
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 6px 16px;
}
.mr-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
  min-width: 0;
}
.mr-row:last-child {
  border-bottom: none;
}
.mr-left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  flex: 1;
}
.mr-info {
  min-width: 0;
  flex: 1;
  overflow: hidden;
}
.mr-event {
  font-size: 12.5px;
  color: var(--cs2-faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}
.mr-matchup {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 3px;
  min-width: 0;
  overflow: hidden;
}
.mr-team-side {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  max-width: 46%;
  flex: 0 1 auto;
}
.mr-team-name {
  font-size: 15px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}
.mr-vs {
  font-size: 12.5px;
  color: var(--cs2-mute);
  flex: none;
}
.mr-score {
  font-size: 18px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  flex: none;
  padding-left: 8px;
}
.mr-time-badge {
  font-size: 13px;
  font-weight: 700;
  padding: 4px 9px;
  border-radius: 7px;
  white-space: nowrap;
  flex: none;
  font-variant-numeric: tabular-nums;
}
.mr-bo-badge {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--cs2-mute);
  background: rgba(28,25,23,0.06);
  padding: 4px 9px;
  border-radius: 7px;
  white-space: nowrap;
  flex: none;
}
.mr-empty {
  padding: 18px 8px;
  text-align: center;
  color: var(--cs2-faint);
  font-size: 14.5px;
}
""".strip()


def _parse_base_date(date_str: str) -> date:
    m_cn = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", date_str or "")
    if m_cn:
        try:
            return date(int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3)))
        except ValueError:
            pass
    m_iso = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", date_str or "")
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass
    return datetime.now(CN_TZ).date()


def _to_scheduled_match(m: ScheduledMatch | FinishedMatch) -> ScheduledMatch:
    if isinstance(m, FinishedMatch):
        return m.to_scheduled()
    return m


def _morning_recap_row(m: ScheduledMatch) -> RawHtml:
    w1 = m.winner == "team1"
    w2 = m.winner == "team2"
    col1 = ACCENT_D if w1 else INK
    col2 = ACCENT_D if w2 else INK
    fw1 = "700" if w1 else "500"
    fw2 = "700" if w2 else "500"
    t1 = m.team1 or "TBD"
    t2 = m.team2 or "TBD"
    b1 = team_logo_img(m.team1_logo, t1, size=28, bg=DARK, fg=CARD, dim=w2)
    b2 = team_logo_img(m.team2_logo, t2, size=28, bg=DARK, fg=CARD, dim=w1)
    v1 = vrs_badge(name=t1, size=11, dim=w2)
    v2 = vrs_badge(name=t2, size=11, dim=w1)
    s1 = "-" if m.score1 is None else str(m.score1)
    s2 = "-" if m.score2 is None else str(m.score2)

    return RawHtml(
        '<div class="mr-row">'
        '<div class="mr-info">'
        f'<div class="mr-event">{esc(m.event_name)}</div>'
        '<div class="mr-matchup">'
        f'<span class="mr-team-side">{b1}'
        f'<span class="mr-team-name" style="font-weight:{fw1};color:{col1};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;">{esc(t1)}</span>'
        f"{v1}</span>"
        '<span class="mr-vs">vs</span>'
        f'<span class="mr-team-side">{b2}'
        f'<span class="mr-team-name" style="font-weight:{fw2};color:{col2};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;">{esc(t2)}</span>'
        f"{v2}</span>"
        "</div></div>"
        '<div class="mr-score">'
        f'<span style="color:{col1};">{esc(s1)}</span>'
        f'<span style="color:{MUTE};padding:0 3px;">:</span>'
        f'<span style="color:{col2};">{esc(s2)}</span>'
        "</div></div>"
    )


def _morning_schedule_row(m: ScheduledMatch, base_date: date) -> RawHtml:
    dt: datetime | None = None
    if m.start_unix and m.start_unix > 0:
        try:
            dt = datetime.fromtimestamp(m.start_unix / 1000, CN_TZ)
        except (OSError, OverflowError, ValueError):
            dt = None

    if m.status == "live":
        time_html = RawHtml(
            '<span class="pill pill-live" style="font-size:12.5px;padding:4px 10px;">'
            '<span class="pill-dot"></span>进行中</span>'
        )
    elif dt is not None:
        prefix = "次日 " if dt.date() > base_date else ""
        time_txt = f"{prefix}{dt.hour:02d}:{dt.minute:02d}"
        time_html = RawHtml(
            f'<span class="mr-time-badge" style="color:{ACCENT_D};background:{ACCENT_BG};">'
            f"{esc_text(time_txt)}</span>"
        )
    else:
        time_html = RawHtml(
            f'<span class="mr-time-badge" style="color:{FAINT};background:rgba(28,25,23,0.06);">待定</span>'
        )

    t1 = m.team1 or "TBD"
    t2 = m.team2 or "TBD"
    b1 = team_logo_img(m.team1_logo, t1, size=28, bg=DARK, fg=CARD)
    b2 = team_logo_img(m.team2_logo, t2, size=28, bg=DARK, fg=CARD)
    v1 = vrs_badge(name=t1, size=11)
    v2 = vrs_badge(name=t2, size=11)
    bo_text = (m.best_of or "").strip().upper() or "BO3"

    return RawHtml(
        '<div class="mr-row">'
        '<div class="mr-left">'
        f"{time_html}"
        '<div class="mr-info">'
        f'<div class="mr-event">{esc(m.event_name)}</div>'
        '<div class="mr-matchup">'
        f'<span class="mr-team-side">{b1}'
        f'<span class="mr-team-name" style="font-weight:600;color:{INK};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;">{esc(t1)}</span>'
        f"{v1}</span>"
        '<span class="mr-vs">vs</span>'
        f'<span class="mr-team-side">{b2}'
        f'<span class="mr-team-name" style="font-weight:600;color:{INK};'
        f'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;">{esc(t2)}</span>'
        f"{v2}</span>"
        "</div></div></div>"
        f'<span class="mr-bo-badge">{esc(bo_text)}</span>'
        "</div>"
    )


def build_morning_report_html(
    date_str: str,
    yesterday_matches: Sequence[ScheduledMatch | FinishedMatch],
    today_matches: Sequence[ScheduledMatch],
    when_text: str,
    *,
    report_time: str = "08:30",
    vrs: Mapping[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the Daily Morning Report card HTML with escaped fields and ellipsis team names."""
    base_date = _parse_base_date(date_str)
    effective_time = (report_time or "08:30").strip() or "08:30"

    with vrs_scope(vrs), logo_resolver_scope(logo_resolver):
        recap_items = [_to_scheduled_match(m) for m in yesterday_matches[:8]]
        recap_rows = (
            "".join(str(_morning_recap_row(m)) for m in recap_items)
            or '<div class="mr-empty">昨夜今晨暂无完赛的顶级赛事</div>'
        )
        schedule_rows = (
            "".join(str(_morning_schedule_row(m, base_date)) for m in today_matches[:8])
            or '<div class="mr-empty">今日暂无已排期的焦点赛事</div>'
        )

        hdr_title = RawHtml(
            'CS2 每日晨报 <span style="font-weight:500;color:var(--cs2-sub);">· Daily Digest</span>'
        )
        hdr_right = RawHtml(
            '<span class="pill pill-accent" style="font-size:14px;padding:7px 15px;">'
            f"{esc(effective_time)} 晨报</span>"
        )
        body = RawHtml(
            '<div class="mr-section">'
            '<div class="mr-sec-head">'
            '<span class="mr-sec-cn">昨夜今晨战报</span>'
            '<span class="mr-sec-en">(Overnight Results)</span>'
            "</div>"
            f'<div class="mr-box">{recap_rows}</div>'
            "</div>"
            '<div class="mr-section">'
            '<div class="mr-sec-head">'
            '<span class="mr-sec-cn">今日焦点赛程</span>'
            '<span class="mr-sec-en">(Today\'s Matches)</span>'
            "</div>"
            f'<div class="mr-box">{schedule_rows}</div>'
            "</div>"
        )
        return str(
            card_shell(
                hdr_title,
                body,
                subtitle=f"{date_str} · 今日电竞赛况速递",
                when_text=when_text,
                min_width=920,
                extra_css=_MORNING_CSS,
                header_right=hdr_right,
                footer_right=RawHtml(
                    'HLTV · <span class="accent-strong">hltv.org</span> · 祝您今日愉快'
                ),
                pad="40px 44px 34px",
            )
        )


async def render_morning_report_card(
    renderer: CardRenderer,
    date_str: str,
    yesterday_matches: Sequence[ScheduledMatch | FinishedMatch],
    today_matches: Sequence[ScheduledMatch],
    when_text: str,
    *,
    report_time: str = "08:30",
    vrs: Mapping[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the Daily Morning Report card into PNG bytes."""
    html = build_morning_report_html(
        date_str,
        yesterday_matches,
        today_matches,
        when_text,
        report_time=report_time,
        vrs=vrs,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=920)


# ── 2. Event Finale Card (Champion, Top 8, MVP, EVP Badges, Best 5) ─────────
_FINALE_MISSING_LABELS: dict[str, str] = {
    "champion": "冠军信息",
    "placements": "最终名次表 (Top 8)",
    "mvp": "赛事 MVP",
    "team_of_the_event": "赛事最佳阵容",
}

_FINALE_TOTE_SUBTITLES: dict[str, str] = {
    "team_of_the_event": "Team of the Event",
    "stats_top_players": "HLTV Event Stats · Top 5",
    "evp": "HLTV EVP 精选五人",
}

_FINALE_CSS = f"""
.fn-champ {{
  background: linear-gradient(135deg, {ACCENT_BG} 0%, {INNER} 100%);
  border: 1px solid rgba({ACCENT_RGB},0.28);
  border-radius: 18px;
  padding: 22px 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
}}
.fn-awards {{
  display: flex;
  gap: 18px;
  margin-top: 18px;
  align-items: stretch;
}}
.fn-card {{
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 18px 20px;
  min-width: 0;
}}
.fn-tote-row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 2px;
  border-bottom: 1px solid var(--cs2-border-r);
}}
.fn-tote-row:last-child {{
  border-bottom: none;
}}
.fn-evp-strip {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 10px;
}}
.fn-evp-chip {{
  display: inline-flex;
  align-items: center;
  gap: 9px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 13px;
  padding: 8px 12px;
  min-width: 0;
}}
.fn-place-grid {{
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 12px;
  display: grid;
  gap: 10px;
}}
.fn-place-cell {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 12px;
  padding: 10px 12px;
  min-width: 0;
}}
.fn-degrade {{
  margin-top: 18px;
  background: var(--cs2-accent-bg);
  border: 1px solid rgba({ACCENT_RGB},0.22);
  border-radius: 12px;
  padding: 10px 14px;
  font-size: 13px;
  color: var(--cs2-accent-d);
  font-weight: 600;
}}
""".strip()


def _finale_avatar_thumb(source: bytes | str | None, nick: str, *, size: int = 36) -> RawHtml:
    uri = resolve_logo_uri(source)
    if uri:
        return RawHtml(
            f'<div style="width:{size}px;height:{size}px;flex:none;background:{DARK};'
            "border-radius:11px;overflow:hidden;display:flex;align-items:flex-end;"
            'justify-content:center;">'
            f'<img src="{esc_text(uri)}" style="display:block;width:100%;height:100%;'
            'object-fit:cover;object-position:center top;" alt=""></div>'
        )
    return badge_circle(nick, size=size, bg=DARK2, fg=CARD)


def _finale_rank_pill(rank: str, rank_num: int) -> RawHtml:
    if rank_num == 1:
        bg, fg = ACCENT_BG, ACCENT_D
    elif rank_num == 2:
        bg, fg = PANEL, INK
    else:
        bg, fg = "rgba(28,25,23,0.05)", SUB
    return RawHtml(
        '<span class="tabular" style="display:inline-flex;align-items:center;'
        f"justify-content:center;min-width:52px;padding:3px 8px;border-radius:8px;"
        f'background:{bg};color:{fg};font-size:12.5px;font-weight:700;flex:none;">'
        f"{esc(rank)}</span>"
    )


def _as_placement(obj: FinalePlacement | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return {
            "rank": str(obj.get("rank") or ""),
            "rank_num": int(obj.get("rank_num") or 99),
            "team_name": str(obj.get("team_name") or ""),
            "team_id": str(obj.get("team_id") or ""),
            "logo_url": obj.get("logo_url"),
            "prize": str(obj.get("prize") or ""),
        }
    return {
        "rank": obj.rank,
        "rank_num": obj.rank_num,
        "team_name": obj.team_name,
        "team_id": obj.team_id,
        "logo_url": obj.logo_url,
        "prize": obj.prize,
    }


def _as_award(obj: FinalePlayerAward | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        raw_rating = obj.get("rating")
        raw_maps = obj.get("maps")
        return {
            "nick": str(obj.get("nick") or ""),
            "player_id": str(obj.get("player_id") or ""),
            "full_name": str(obj.get("full_name") or ""),
            "avatar_url": obj.get("avatar_url"),
            "team_name": str(obj.get("team_name") or ""),
            "rating": float(raw_rating) if raw_rating is not None else None,
            "rating_label": str(obj.get("rating_label") or "Rating"),
            "maps": int(raw_maps) if raw_maps is not None else None,
            "role": str(obj.get("role") or ""),
            "coin_type": str(obj.get("coin_type") or ""),
        }
    return {
        "nick": obj.nick,
        "player_id": obj.player_id,
        "full_name": obj.full_name,
        "avatar_url": obj.avatar_url,
        "team_name": obj.team_name,
        "rating": obj.rating,
        "rating_label": obj.rating_label or "Rating",
        "maps": obj.maps,
        "role": obj.role,
        "coin_type": obj.coin_type,
    }


def _normalize_finale(finale: EventFinaleData | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(finale, Mapping):
        ev = finale.get("event") or {}
        champ = finale.get("champion")
        mvp = finale.get("mvp")
        return {
            "event_name": str(ev.get("name") or finale.get("event_name") or finale.get("event_id") or "CS2 赛事"),
            "event_url": str(ev.get("url") or finale.get("event_url") or "https://www.hltv.org/events"),
            "date_text": str(ev.get("date_text") or finale.get("date_text") or ""),
            "location": str(ev.get("location") or finale.get("location") or ""),
            "prize": str(ev.get("prize") or finale.get("prize") or ""),
            "logo_url": ev.get("logo_url") or finale.get("logo_url"),
            "champion": _as_placement(champ) if champ else None,
            "placements": [_as_placement(p) for p in (finale.get("placements") or [])],
            "mvp": _as_award(mvp) if mvp else None,
            "team_of_the_event": [_as_award(p) for p in (finale.get("team_of_the_event") or [])],
            "team_of_the_event_source": str(finale.get("team_of_the_event_source") or ""),
            "evps": [_as_award(p) for p in (finale.get("evps") or [])],
            "missing_sections": [str(x) for x in (finale.get("missing_sections") or [])],
        }
    attached_evps = getattr(finale, "evps", None) or []
    return {
        "event_name": finale.event_name or finale.event_id or "CS2 赛事",
        "event_url": finale.event_url or "https://www.hltv.org/events",
        "date_text": finale.date_text,
        "location": finale.location,
        "prize": finale.prize,
        "logo_url": finale.logo_url,
        "champion": _as_placement(finale.champion) if finale.champion else None,
        "placements": [_as_placement(p) for p in finale.placements],
        "mvp": _as_award(finale.mvp) if finale.mvp else None,
        "team_of_the_event": [_as_award(p) for p in finale.team_of_the_event],
        "team_of_the_event_source": finale.team_of_the_event_source,
        "evps": [_as_award(p) for p in attached_evps],
        "missing_sections": list(finale.missing_sections),
    }


def _role_or_evp_pill(role: str, *, force_evp: bool = False) -> RawHtml:
    cleaned = (role or "").strip()
    if force_evp or cleaned.upper() == "EVP":
        return RawHtml(
            '<span class="pill pill-warn" style="font-size:10.5px;padding:1px 7px;">EVP</span>'
        )
    if not cleaned:
        return RawHtml("")
    return RawHtml(
        f'<span class="pill pill-muted" style="font-size:10.5px;padding:1px 7px;">{esc(cleaned)}</span>'
    )


def build_event_finale_html(
    finale: EventFinaleData | Mapping[str, Any],
    when_text: str,
    *,
    mvp_avatar: bytes | str | None = None,
    mvp_avatar_bytes: bytes | None = None,
    tote_avatars: Mapping[str, bytes | str] | None = None,
    evps: Sequence[FinalePlayerAward | Mapping[str, Any]] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the Event Finale card HTML (Champion, MVP, EVP badges, Best 5, Top 8)."""
    data = _normalize_finale(finale)
    ev_name = data["event_name"]
    raw_ev_url = data["event_url"]
    ev_url = safe_url(raw_ev_url, allow_data_image=False, allow_http=True) or "https://www.hltv.org/events"
    meta_parts = [p for p in (data["date_text"], data["location"], data["prize"]) if p]
    meta_line = " · ".join(meta_parts) or "HLTV 赛事收官战报"

    champion = data["champion"]
    placements = data["placements"]
    mvp = data["mvp"]
    tote = data["team_of_the_event"]
    tote_src = data["team_of_the_event_source"]
    missing = data["missing_sections"]
    evp_list = [_as_award(p) for p in evps] if evps is not None else list(data["evps"])
    avatars = tote_avatars or {}

    with logo_resolver_scope(logo_resolver):
        ev_badge = team_logo_img(data["logo_url"], ev_name, size=56, bg=ACCENT, fg=CARD)

        # 1) Champion banner
        if champion:
            cname = champion["team_name"] or "TBD"
            cprize = champion["prize"]
            cbadge = team_logo_img(champion["logo_url"], cname, size=58, bg=DARK, fg=CARD)
            cstars = major_stars(majors.team_titles(cname), size=14)
            prize_chip = (
                f'<div class="tabular" style="font-size:20px;font-weight:800;color:{ACCENT_D};">'
                f"{esc(cprize)}</div>"
                if cprize
                else ""
            )
            champ_html = (
                '<div class="fn-champ">'
                '<div style="display:flex;align-items:center;gap:18px;min-width:0;">'
                f"{cbadge}"
                '<div style="min-width:0;">'
                f'<div style="font-size:12px;font-weight:800;color:{ACCENT_D};letter-spacing:0.7px;'
                'text-transform:uppercase;">Champion · 本届冠军</div>'
                '<div style="display:flex;align-items:center;margin-top:4px;min-width:0;">'
                f'<span class="truncate" style="font-size:29px;font-weight:800;color:{INK};'
                f'letter-spacing:-0.4px;">{esc(cname)}</span>{cstars}'
                "</div></div></div>"
                '<div style="text-align:right;flex:none;">'
                f"{prize_chip}"
                f'<div style="margin-top:4px;display:inline-block;background:{CARD};'
                f'border:1px solid rgba({ACCENT_RGB},0.22);color:{ACCENT_D};'
                'font-size:12px;font-weight:700;padding:3px 10px;border-radius:999px;">'
                "1st Place</div></div></div>"
            )
        else:
            champ_html = (
                '<div class="panel" style="text-align:center;font-size:15px;color:var(--cs2-mute);">'
                "冠军信息暂未公布</div>"
            )

        # 2) MVP card
        mvp_html = ""
        if mvp:
            mnick = mvp["nick"] or "MVP"
            mteam = mvp["team_name"]
            mrating = mvp["rating"]
            mr_txt = f"{mrating:.2f}" if mrating is not None else "—"
            mr_col = rating_color(mrating) if mrating is not None else MUTE
            mr_label = mvp["rating_label"] or "Rating"
            mmaps = mvp["maps"]
            mcoin = "金牌 MVP" if mvp["coin_type"] == "gold" else "HLTV MVP"
            m_stars = major_stars(
                majors.player_titles(mnick, player_id=mvp["player_id"]),
                size=12,
            )
            mvp_src: bytes | str | None = (
                mvp_avatar
                if mvp_avatar is not None
                else (mvp_avatar_bytes if mvp_avatar_bytes is not None else mvp["avatar_url"])
            )
            mvp_uri = resolve_logo_uri(mvp_src)
            mvp_flex = "flex:0 0 330px;" if tote else "flex:1;"
            maps_sub = f" · {mmaps} 图" if mmaps else ""

            if mvp_uri and tote:
                photo_block = (
                    f'<div style="margin-top:14px;width:100%;height:158px;border-radius:14px;'
                    f'overflow:hidden;background:{DARK};border:1px solid {BORDER};">'
                    f'<img src="{esc_text(mvp_uri)}" style="display:block;width:100%;height:100%;'
                    'object-fit:cover;object-position:center 22%;" alt=""></div>'
                )
                info_block = (
                    '<div style="display:flex;align-items:center;justify-content:space-between;'
                    'gap:12px;margin-top:14px;">'
                    '<div style="min-width:0;">'
                    '<div style="display:flex;align-items:center;min-width:0;">'
                    f'<span class="truncate" style="font-size:23px;font-weight:800;color:{INK};'
                    f'line-height:1.15;">{esc(mnick)}</span>{m_stars}</div>'
                    f'<div class="truncate" style="font-size:13.5px;color:{SUB};font-weight:600;'
                    f'margin-top:4px;">{esc(mteam or "HLTV MVP")}{esc_text(maps_sub)}</div>'
                    "</div>"
                    f'<div style="display:inline-flex;flex-direction:column;align-items:flex-end;'
                    f'background:{PANEL};border-radius:12px;padding:7px 12px;flex:none;">'
                    f'<span class="tabular" style="font-size:20px;font-weight:800;color:{mr_col};'
                    f'line-height:1.1;">{esc_text(mr_txt)}</span>'
                    f'<span style="font-size:11.5px;color:{MUTE};font-weight:600;margin-top:2px;">'
                    f"{esc(mr_label)}</span></div></div>"
                )
            else:
                mphoto = (
                    f'<div style="width:92px;height:92px;flex:none;background:{DARK};'
                    f'border-radius:16px;overflow:hidden;border:1px solid {BORDER};">'
                    f'<img src="{esc_text(mvp_uri)}" style="display:block;width:100%;height:100%;'
                    'object-fit:cover;object-position:center 22%;" alt=""></div>'
                    if mvp_uri
                    else str(badge_circle(mnick, size=76, bg=DARK, fg=CARD))
                )
                photo_block = ""
                info_block = (
                    '<div style="display:flex;align-items:center;gap:16px;margin-top:16px;flex:1;">'
                    f"{mphoto}"
                    '<div style="flex:1;min-width:0;">'
                    '<div style="display:flex;align-items:center;min-width:0;">'
                    f'<span class="truncate" style="font-size:23px;font-weight:800;color:{INK};'
                    f'line-height:1.15;">{esc(mnick)}</span>{m_stars}</div>'
                    f'<div class="truncate" style="font-size:13.5px;color:{SUB};font-weight:600;'
                    f'margin-top:4px;">{esc(mteam or "HLTV MVP")}{esc_text(maps_sub)}</div>'
                    '<div style="margin-top:10px;display:inline-flex;align-items:baseline;gap:6px;'
                    f'background:{PANEL};border-radius:10px;padding:5px 10px;">'
                    f'<span class="tabular" style="font-size:18px;font-weight:800;color:{mr_col};">'
                    f"{esc_text(mr_txt)}</span>"
                    f'<span style="font-size:12px;color:{MUTE};font-weight:600;">{esc(mr_label)}</span>'
                    "</div></div></div>"
                )

            mvp_html = (
                f'<div class="fn-card" style="{mvp_flex}display:flex;flex-direction:column;">'
                '<div class="flex-between">'
                f'<div style="font-size:15px;font-weight:800;color:{INK};">赛事 MVP</div>'
                f'<span class="pill pill-accent" style="font-size:11.5px;padding:3px 9px;">'
                f"{esc(mcoin)}</span></div>"
                f"{photo_block}{info_block}</div>"
            )

        # 3) Best 5 / Team of the Event card
        tote_html = ""
        if tote:
            tote_sub = _FINALE_TOTE_SUBTITLES.get(tote_src, "Team of the Event")
            tote_rows_parts: list[str] = []
            for p in tote[:5]:
                pnick = p["nick"]
                pid = p["player_id"]
                pteam = p["team_name"]
                prole = p["role"]
                prating = p["rating"]
                pr_txt = f"{prating:.2f}" if prating is not None else "—"
                pr_col = rating_color(prating) if prating is not None else MUTE
                p_src = avatars.get(pid) or avatars.get(pnick) or p["avatar_url"]
                p_img = _finale_avatar_thumb(p_src, pnick, size=36)
                badge_pill = _role_or_evp_pill(prole, force_evp=(tote_src == "evp"))
                sub_html = (
                    f'<div class="truncate" style="font-size:12px;color:{MUTE};">{esc(pteam)}</div>'
                    if pteam
                    else ""
                )
                tote_rows_parts.append(
                    '<div class="fn-tote-row">'
                    '<div style="display:flex;align-items:center;gap:10px;min-width:0;flex:1;">'
                    f"{p_img}"
                    '<div style="min-width:0;flex:1;">'
                    '<div style="display:flex;align-items:center;gap:6px;min-width:0;">'
                    f'<span class="truncate" style="font-size:15px;font-weight:700;color:{INK};">'
                    f"{esc(pnick)}</span>{badge_pill}</div>"
                    f"{sub_html}</div></div>"
                    f'<div class="tabular" style="font-size:15.5px;font-weight:800;color:{pr_col};'
                    f'flex:none;">{esc_text(pr_txt)}</div></div>'
                )
            tote_html = (
                '<div class="fn-card" style="flex:1;">'
                '<div class="flex-between" style="margin-bottom:8px;">'
                f'<div style="font-size:15px;font-weight:800;color:{INK};">赛事最佳阵容</div>'
                f'<div style="font-size:12px;color:{MUTE};font-weight:600;">{esc(tote_sub)}</div>'
                "</div>"
                f'{"".join(tote_rows_parts)}</div>'
            )

        awards_section = (
            f'<div class="fn-awards">{mvp_html}{tote_html}</div>'
            if (mvp_html or tote_html)
            else ""
        )

        # 4) Dedicated EVP badges strip (when separate EVP list is provided)
        evp_section = ""
        if evp_list:
            evp_chips: list[str] = []
            for p in evp_list[:8]:
                pnick = p["nick"]
                pid = p["player_id"]
                pteam = p["team_name"]
                prating = p["rating"]
                pr_txt = f"{prating:.2f}" if prating is not None else ""
                pr_col = rating_color(prating) if prating is not None else MUTE
                p_src = avatars.get(pid) or avatars.get(pnick) or p["avatar_url"]
                p_img = _finale_avatar_thumb(p_src, pnick, size=30)
                rating_span = (
                    f'<span class="tabular" style="font-size:13.5px;font-weight:800;color:{pr_col};">'
                    f"{esc_text(pr_txt)}</span>"
                    if pr_txt
                    else ""
                )
                team_span = (
                    f'<span style="font-size:11.5px;color:{MUTE};">{esc(pteam)}</span>'
                    if pteam
                    else ""
                )
                evp_chips.append(
                    '<div class="fn-evp-chip">'
                    f"{p_img}"
                    '<div style="display:flex;flex-direction:column;min-width:0;">'
                    '<div style="display:flex;align-items:center;gap:6px;">'
                    f'<span style="font-size:14px;font-weight:700;color:{INK};">{esc(pnick)}</span>'
                    '<span class="pill pill-warn" style="font-size:10px;padding:1px 6px;">EVP</span>'
                    f"{rating_span}</div>"
                    f"{team_span}</div></div>"
                )
            evp_section = (
                '<div style="margin-top:20px;">'
                '<div class="flex-between">'
                f'<div style="font-size:15.5px;font-weight:800;color:{INK};">赛事 EVP</div>'
                f'<div style="font-size:12px;color:{MUTE};font-weight:500;">'
                "Exceptionally Valuable Players</div></div>"
                f'<div class="fn-evp-strip">{"".join(evp_chips)}</div></div>'
            )

        # 5) Top 8 Placements
        placements_section = ""
        if "placements" not in missing and placements:
            cells: list[str] = []
            for row in placements[:8]:
                tname = row["team_name"]
                rank_str = row["rank"]
                rank_num = row["rank_num"]
                prize = row["prize"]
                tbadge = team_logo_img(row["logo_url"], tname, size=26, bg=DARK2, fg=CARD)
                rpill = _finale_rank_pill(rank_str, rank_num)
                fw = "700" if rank_num <= 2 else "600"
                cells.append(
                    '<div class="fn-place-cell">'
                    '<div style="display:flex;align-items:center;gap:9px;min-width:0;">'
                    f"{rpill}{tbadge}"
                    f'<span class="truncate" style="font-size:14.5px;font-weight:{fw};color:{INK};">'
                    f"{esc(tname)}</span></div>"
                    f'<span class="tabular" style="font-size:13px;font-weight:600;color:{SUB};'
                    f'white-space:nowrap;flex:none;">{esc(prize)}</span></div>'
                )
            cols = 2 if len(placements) > 4 else 1
            placements_section = (
                '<div style="margin-top:22px;">'
                '<div class="flex-between" style="margin-bottom:10px;">'
                f'<div style="font-size:16px;font-weight:800;color:{INK};">最终名次</div>'
                f'<div style="font-size:12.5px;color:{MUTE};font-weight:500;">Final Placements · Top 8</div>'
                "</div>"
                f'<div class="fn-place-grid" style="grid-template-columns:repeat({cols},minmax(0,1fr));">'
                f'{"".join(cells)}</div></div>'
            )

        # 6) Graceful degradation notice
        degrade_notice = ""
        if missing:
            labels = "、".join(_FINALE_MISSING_LABELS.get(k, k) for k in missing)
            degrade_notice = (
                '<div class="fn-degrade">'
                f"部分数据暂缺（{esc(labels)}暂未公布或未解析到，已按现有数据生成）</div>"
            )

        hdr_right = RawHtml(
            '<span class="pill pill-accent" style="font-size:13.5px;padding:7px 15px;">'
            "赛事收官 · Finale</span>"
        )
        body = RawHtml(
            f"{champ_html}{awards_section}{evp_section}{placements_section}{degrade_notice}"
        )

        return str(
            card_shell(
                ev_name,
                body,
                subtitle=meta_line,
                when_text=when_text,
                min_width=920,
                extra_css=_FINALE_CSS,
                header_badge=ev_badge,
                header_right=hdr_right,
                footer_right=RawHtml(f'<span class="accent-strong">{esc(ev_url)}</span>'),
                pad="38px 44px 34px",
            )
        )


async def render_event_finale_card(
    renderer: CardRenderer,
    finale: EventFinaleData | Mapping[str, Any],
    when_text: str,
    *,
    mvp_avatar: bytes | str | None = None,
    mvp_avatar_bytes: bytes | None = None,
    tote_avatars: Mapping[str, bytes | str] | None = None,
    evps: Sequence[FinalePlayerAward | Mapping[str, Any]] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the Event Finale card into PNG bytes."""
    html = build_event_finale_html(
        finale,
        when_text,
        mvp_avatar=mvp_avatar,
        mvp_avatar_bytes=mvp_avatar_bytes,
        tote_avatars=tote_avatars,
        evps=evps,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=920)


# ── 3. HLTV News Card ───────────────────────────────────────────────────────
_NEWS_CSS = """
.news-title {
  font-size: 31px;
  line-height: 1.26;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.4px;
  overflow-wrap: anywhere;
}
.news-orig {
  font-size: 14.5px;
  color: var(--cs2-mute);
  font-weight: 500;
  line-height: 1.45;
  margin-top: 8px;
  overflow-wrap: anywhere;
}
.news-summary {
  margin-top: 22px;
  width: 100%;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 20px 24px;
  font-size: 17px;
  line-height: 1.75;
  color: var(--cs2-row);
  overflow-wrap: anywhere;
}
.news-summary p + p {
  margin-top: 10px;
}
.news-cover {
  display: block;
  width: 100%;
  max-height: 430px;
  object-fit: cover;
  border-radius: 16px;
  border: 1px solid var(--cs2-border);
  margin-top: 22px;
}
""".strip()


def _category_pill_class(category: str) -> str:
    cat = (category or "").strip()
    if any(k in cat for k in ("签约", "加入", "官宣")):
        return "pill pill-good"
    if any(k in cat for k in ("离队", "解约", "退役")):
        return "pill pill-bad"
    if any(k in cat for k in ("下放", "替补", "转会")):
        return "pill pill-warn"
    return "pill pill-accent"


def _format_short_link(url: str) -> str:
    """Turn ``https://www.hltv.org/news/12345/foo`` into ``hltv.org/news/12345/foo``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "hltv.org"
    host = (parts.hostname or "hltv.org").removeprefix("www.")
    path = (parts.path or "").rstrip("/")
    combined = f"{host}{path}" if path else host
    if len(combined) > 54:
        return f"{combined[:51]}..."
    return combined


def build_news_html(
    news: TranslatedNews | None = None,
    *,
    category: str | None = None,
    title: str | None = None,
    original_title: str | None = None,
    summary: str | None = None,
    image: bytes | str | None = None,
    image_bytes: bytes | None = None,
    pub_time_text: str | None = None,
    link: str | None = None,
    when_text: str = "",
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build the HLTV RSS news card HTML with clean fluid dynamic width."""
    resolved_category = (
        category
        if category is not None
        else (news.category if news is not None else "综合")
    ) or "综合"
    resolved_title = (
        title
        if title is not None
        else (news.display_title if news is not None else "")
    ) or "HLTV 资讯"
    resolved_orig = (
        original_title
        if original_title is not None
        else (news.item.title if news is not None else "")
    )
    resolved_summary = (
        summary
        if summary is not None
        else (news.display_summary if news is not None else "")
    )
    resolved_pub = (
        pub_time_text
        if pub_time_text is not None
        else (news.pub_time_text if news is not None else "")
    )
    raw_link = (
        link
        if link is not None
        else (news.item.link if news is not None else "")
    )
    validated_link = safe_url(raw_link, allow_data_image=False, allow_http=True)

    cover_src: bytes | str | None = (
        image
        if image is not None
        else (
            image_bytes
            if image_bytes is not None
            else (news.item.image_url if news is not None else None)
        )
    )

    with logo_resolver_scope(logo_resolver):
        cover_uri = resolve_logo_uri(cover_src)
        cover_html = (
            f'<img class="news-cover" src="{esc_text(cover_uri)}" alt="">'
            if cover_uri
            else ""
        )
        orig_html = (
            f'<div class="news-orig">{esc(resolved_orig)}</div>'
            if (resolved_orig and resolved_orig.strip() != resolved_title.strip())
            else ""
        )
        paragraphs = [line.strip() for line in (resolved_summary or "").splitlines() if line.strip()]
        if paragraphs:
            summary_inner = "".join(f"<p>{esc(p)}</p>" for p in paragraphs)
            summary_html = f'<div class="news-summary">{summary_inner}</div>'
        else:
            summary_html = ""

        pill_cls = _category_pill_class(resolved_category)
        hdr_right = RawHtml(
            f'<span class="{pill_cls}" style="font-size:13.5px;padding:6px 14px;">'
            f"{esc(resolved_category)}</span>"
        )
        footer_right = (
            RawHtml(
                f'<span class="accent-strong">{esc(_format_short_link(validated_link))}</span>'
                f'<span style="color:{MUTE};"> · 查看原文</span>'
            )
            if validated_link
            else RawHtml(f'<span style="color:{MUTE};">hltv.org</span>')
        )

        body = RawHtml(
            f'<div class="news-title">{esc(resolved_title)}</div>'
            f"{orig_html}"
            f"{summary_html}"
            f"{cover_html}"
        )
        return str(
            card_shell(
                "HLTV 资讯速递",
                body,
                subtitle="Counter-Strike 新闻与转会动态",
                footer_left=resolved_pub,
                when_text=when_text,
                min_width=820,
                extra_css=_NEWS_CSS,
                header_badge=hltv_brand_badge(58),
                header_right=hdr_right,
                footer_right=footer_right,
                pad="38px 42px 34px",
            )
        )


async def render_news_card(
    renderer: CardRenderer,
    news: TranslatedNews | None = None,
    *,
    category: str | None = None,
    title: str | None = None,
    original_title: str | None = None,
    summary: str | None = None,
    image: bytes | str | None = None,
    image_bytes: bytes | None = None,
    pub_time_text: str | None = None,
    link: str | None = None,
    when_text: str = "",
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the HLTV RSS news card into PNG bytes."""
    html = build_news_html(
        news,
        category=category,
        title=title,
        original_title=original_title,
        summary=summary,
        image=image,
        image_bytes=image_bytes,
        pub_time_text=pub_time_text,
        link=link,
        when_text=when_text,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=820)


# ── 4. Help Card (/cs2 Menu) ────────────────────────────────────────────────
_HELP_CSS = """
.hlp-callout-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}
.hlp-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--cs2-accent);
  margin-top: 7px;
  flex: none;
}
.hlp-callout-txt {
  font-size: 15px;
  color: var(--cs2-row);
  line-height: 1.55;
}
.hlp-callout-key {
  font-weight: 700;
  color: var(--cs2-accent-d);
}
""".strip()


def _callout_item(title: str, text: str) -> RawHtml:
    return RawHtml(
        '<div class="hlp-callout-row">'
        '<span class="hlp-dot"></span>'
        '<div class="hlp-callout-txt">'
        f'<span class="hlp-callout-key">{esc(title)}</span> — {esc(text)}'
        "</div></div>"
    )


def _help_group(cn: str, en: str, rows: Sequence[RawHtml]) -> RawHtml:
    return RawHtml(
        f"{section_header(cn, en)}"
        f'<div>{"".join(str(r) for r in rows)}</div>'
    )


def build_help_html(
    when_text: str = "",
    *,
    is_admin: bool = False,
    morning_report_time: str = "08:30",
) -> str:
    """Build the v2.0 interactive help menu card HTML using responsive :func:`cmd_row`."""
    mr_time = (morning_report_time or "08:30").strip() or "08:30"

    callout = RawHtml(
        '<div class="callout">'
        f'{_callout_item("自动播报", "顶级赛事直播时，每打完一张地图即时推送一张战报卡（大场比分 + 双方十人 Rating）到订阅群，无需手动查询。")}'
        f'{_callout_item("订阅 @ 到人", "订阅战队 / 选手后，不限赛事级别，每场比赛的开赛提醒和每张地图赛果都会在群里 @ 你。")}'
        "</div>"
    )

    query_rows = [
        cmd_row("/cs2 赛事", "未来 3 个月的顶级赛事一览"),
        cmd_row("/cs2 日程", "今日关注赛事的比赛 · 赛果 / 直播 / 待开始；无赛则看下个比赛日"),
        cmd_row("/cs2 赛程 [赛事名]", "正在进行 / 即将开赛赛事的完整对阵 · 小组赛 / 淘汰赛"),
        cmd_row("/cs2 战况 <战队>", "查询指定战队近期比赛、当前比分与赛果"),
        cmd_row("/cs2 排名 [vrs|hltv]", "查看战队世界排名 TOP 20 榜单（Valve VRS / HLTV）"),
        cmd_row("/cs2 交手 <队A> <队B>", "两队历史交手战绩（CS2 时代战绩与近 6 个月 / 历史交锋）"),
        cmd_row(
            "/cs2 对比 <选手A> <选手B> [选手C]",
            "2~3 名选手六维雷达与 Rating 3.0 / ADR / KAST 同屏对比",
        ),
        cmd_row("/cs2 查询 选手 <名字>", "查看选手近期 Rating / K/D、角色分和 Major 荣誉"),
        cmd_row("/cs2 查询 战队 <名字>", "查看阵容、世界 / VRS 排名和近期战绩"),
    ]

    sub_rows = [
        cmd_row("/cs2 订阅", "把本群加入自动战报推送", tag="群管理员"),
        cmd_row("/cs2 模式 [全量|精简|主队]", "切换群推送模式：逐图战报 / 仅完赛卡 / 仅主队", tag="群管理员"),
        cmd_row("/cs2 静音 [开启|关闭|时段]", "设置夜间免打扰静音时段（默认 23:00~08:00）", tag="群管理员"),
        cmd_row(
            "/cs2 晨报 [开启|关闭]",
            f"每日 {mr_time} 定时推送昨夜战报与今日赛程",
            tag="群管理员",
        ),
        cmd_row("/cs2 设置", "查看本群订阅模式、免打扰及晨报设置概况"),
        cmd_row("/cs2 订阅 战队 <名字>", "订阅某战队，开赛提醒和每张地图赛果都会在群里 @ 你"),
        cmd_row("/cs2 订阅 选手 <名字>", "订阅某选手（s1mple / m0nesy / 载物 等别名均支持）"),
        cmd_row("/cs2 我的订阅", "查看你在本群订阅的战队 / 选手"),
        cmd_row("/cs2 退订 [战队|选手 <名字>]", "退订本群，或退订指定战队 / 选手"),
    ]

    news_rows = [
        cmd_row("/cs2 资讯", "查看最新资讯卡片，命中个人订阅时自动 @"),
        cmd_row("/cs2 资讯订阅", "订阅 HLTV RSS 自动推送"),
        cmd_row("/cs2 资讯退订", "取消 HLTV RSS 自动推送"),
        cmd_row("/cs2 资讯状态", "查看资讯订阅与推送状态"),
    ]

    sections: list[RawHtml] = [
        _help_group("查询", "Query", query_rows),
        _help_group("订阅与设置", "Subscribe & Settings", sub_rows),
        _help_group("资讯", "HLTV RSS", news_rows),
    ]

    if is_admin:
        admin_rows = [
            cmd_row("/cs2 状态", "运行状态、渲染器与抓取器健康度、白名单与订阅群信息", tag="仅调试群"),
            cmd_row("/cs2 测试 [比赛ID|晨报]", "立即渲染一张战报卡或每日晨报", tag="仅调试群"),
            cmd_row("/cs2 重试投递 [批次ID]", "重新激活失败的死信投递任务", tag="仅调试群"),
            cmd_row("/cs2 刷新名录", "强制刷新战队 / 选手名录（抓取世界排行榜）", tag="仅调试群"),
            cmd_row("/cs2 刷新VRS", "强制刷新 Valve 世界排名总榜（平时每日自动同步）", tag="仅调试群"),
            cmd_row("/cs2 验证", "检查 HLTV 连通性与 Cloudflare 防护状态", tag="仅调试群"),
            cmd_row("/cs2 资讯检查", "立即检查并推送 HLTV RSS 新资讯", tag="仅调试群"),
        ]
        sections.append(_help_group("管理 · 调试", "Admin", admin_rows))

    hdr_right = RawHtml(
        f'<div style="font-size:14px;color:{MUTE};font-weight:500;white-space:nowrap;">'
        f'前缀 <span style="color:{ACCENT};font-weight:700;">/cs2</span></div>'
    )
    footer_right = RawHtml(
        '开源 · <span class="accent-strong">github.com/Almighty-ap/astrbot_plugin_cs2_results</span>'
        ' &nbsp;·&nbsp; 数据 · <span class="accent-strong">hltv.org</span>'
    )
    body = RawHtml(str(callout) + "".join(str(s) for s in sections))

    return str(
        card_shell(
            "CS2 战报机器人",
            body,
            subtitle="HLTV 顶级赛事 · 逐图战报播报",
            when_text=when_text,
            min_width=940,
            extra_css=_HELP_CSS,
            header_badge=hltv_brand_badge(62),
            header_right=hdr_right,
            footer_right=footer_right,
            pad="40px 44px 36px",
        )
    )


async def render_help_card(
    renderer: CardRenderer,
    when_text: str = "",
    *,
    is_admin: bool = False,
    morning_report_time: str = "08:30",
) -> bytes:
    """Render the help menu card into PNG bytes."""
    html = build_help_html(
        when_text,
        is_admin=is_admin,
        morning_report_time=morning_report_time,
    )
    return await renderer.render(html, min_width=940)


__all__ = [
    "build_event_finale_html",
    "build_help_html",
    "build_morning_report_html",
    "build_news_html",
    "render_event_finale_card",
    "render_help_card",
    "render_morning_report_card",
    "render_news_card",
]
