"""Events list, daily schedule, full event bracket/Swiss, and Major stage card builders.

Built on :mod:`core.rendering.theme` with strict auto-escaping on all scraped
fields, adaptive ``min_width`` calculation to prevent horizontal viewport
clipping on wide GSL/bracket/Swiss cards, and volatile footer timestamp tagging
for :class:`PngCache`.
"""

from __future__ import annotations

import re
from contextlib import ExitStack
from datetime import datetime
from typing import TYPE_CHECKING

from core.domain import majors
from core.domain.models import (
    CN_TZ,
    Bracket,
    BracketMatch,
    BracketRound,
    EventSchedule,
    EventSummary,
    GroupStanding,
    MajorStageRecapData,
    MajorStageTeamRow,
    ScheduledMatch,
    SwissGroup,
    SwissRecord,
    TeamRef,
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
    major_stars,
    resolve_logo_uri,
    section_header,
    status_pill,
    team_logo_img,
    vrs_badge,
    vrs_scope,
    win_overlay,
)
from .theme import card_shell as _card_shell

if TYPE_CHECKING:
    from .engine import CardRenderer

_DEFAULT_MIN_WIDTH = 920
_MAX_CARD_WIDTH = 2100
_CARD_H_PADDING = 88

_MATCH_DAY_GAP_MS = 6 * 3600_000
_MATCH_DAY_CAP_MS = 20 * 3600_000
_ROUND_GRID_MIN = 6

_WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_THIRD_PLACE_RE = re.compile(r"3rd\s*place|third\s*place|consolidation|bronze", re.I)
_GROUP_BRACKET_RE = re.compile(r"group\b", re.I)

_ADV_RECORD_ORDER = ("3-0", "3-1", "3-2")
_ELIM_RECORD_ORDER = ("2-3", "1-3", "0-3")

_COMMON_CSS = """
.sc-header-count {
  font-size: 16px;
  color: var(--cs2-mute);
  font-weight: 500;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.sc-header-count strong {
  color: var(--cs2-ink);
  font-weight: 700;
}
.sc-header-count .sc-live-num {
  color: var(--cs2-accent);
  font-weight: 700;
}
.sc-empty {
  text-align: center;
  padding: 40px 24px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}
.sc-empty-title {
  font-size: 18px;
  font-weight: 700;
  color: var(--cs2-ink);
}
.sc-empty-sub {
  font-size: 14.5px;
  color: var(--cs2-mute);
}
.sc-vs-sm {
  font-size: 13px;
  color: var(--cs2-faint);
  font-weight: 500;
}
""".strip()

_EVENTS_CSS = _COMMON_CSS + "\n" + """
.sc-events-list {
  border-top: 1px solid var(--cs2-line);
}
.sc-ev-row {
  display: flex;
  align-items: center;
  gap: 20px;
  padding: 20px 4px;
  border-bottom: 1px solid var(--cs2-border-r);
}
.sc-ev-row:last-child {
  border-bottom: none;
}
.sc-ev-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.sc-ev-title-line {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.sc-ev-name {
  font-size: 21px;
  font-weight: 600;
  color: var(--cs2-ink);
  letter-spacing: -0.2px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}
.sc-ev-meta {
  font-size: 15px;
  color: var(--cs2-mute);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sc-ev-right {
  text-align: right;
  flex: none;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 4px;
}
.sc-ev-date {
  font-size: 19px;
  color: var(--cs2-ink);
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.sc-ev-teams {
  font-size: 15px;
  color: var(--cs2-mute);
  white-space: nowrap;
}
""".strip()

_DAILY_SCHED_CSS = _COMMON_CSS + "\n" + f"""
.sc-ev-mark {{
  border-radius: 7px;
  background: var(--cs2-accent);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  box-shadow: 0 1px 2px rgba({ACCENT_RGB},0.40);
}}
.sc-ev-mark-dot {{
  background: var(--cs2-card);
  border-radius: 2px;
  transform: rotate(45deg);
}}
.sc-logo-spacer {{
  display: inline-block;
  flex: none;
}}
.sc-recap-box {{
  margin-bottom: 24px;
  padding: 14px 18px 10px;
  border-radius: 14px;
  background: rgba(28,25,23,0.035);
  border: 1px solid var(--cs2-border-r);
}}
.sc-recap-title {{
  font-size: 13px;
  color: var(--cs2-mute);
  font-weight: 600;
  letter-spacing: 1px;
  padding-bottom: 6px;
}}
.sc-recap-row-wrap {{
  position: relative;
  overflow: hidden;
  border-radius: 10px;
}}
.sc-recap-row {{
  position: relative;
  z-index: 1;
  display: grid;
  grid-template-columns: 56px 1fr 44px 1fr;
  align-items: center;
  gap: 10px;
  padding: 7px 2px;
}}
.sc-recap-time {{
  font-size: 14px;
  color: var(--cs2-faint);
  font-variant-numeric: tabular-nums;
}}
.sc-recap-team-l {{
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 7px;
  min-width: 0;
}}
.sc-recap-team-r {{
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 7px;
  min-width: 0;
}}
.sc-recap-tname {{
  font-size: 15px;
  color: var(--cs2-sub);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}}
.sc-recap-score {{
  text-align: center;
  font-size: 15px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
.sc-group {{
  margin-top: 28px;
}}
.sc-group:first-child {{
  margin-top: 0;
}}
.sc-group-hdr {{
  display: flex;
  align-items: center;
  gap: 11px;
}}
.sc-group-title {{
  font-size: 19px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.2px;
}}
.sc-group-rows {{
  margin-top: 12px;
  border-top: 1px solid var(--cs2-line);
}}
.sc-srow-wrap {{
  position: relative;
  overflow: hidden;
  border-bottom: 1px solid var(--cs2-border-r);
}}
.sc-srow-wrap-last {{
  border-bottom: none;
}}
.sc-srow {{
  position: relative;
  z-index: 1;
  display: grid;
  grid-template-columns: 74px 1fr 58px;
  align-items: center;
  padding: 15px 4px;
}}
.sc-srow-mid {{
  display: grid;
  grid-template-columns: 1fr 24px 64px 24px 1fr;
  align-items: center;
  gap: 12px;
}}
.sc-srow-team-l {{
  display: flex;
  align-items: baseline;
  justify-content: flex-end;
  gap: 9px;
  min-width: 0;
}}
.sc-srow-team-r {{
  display: flex;
  align-items: baseline;
  justify-content: flex-start;
  gap: 9px;
  min-width: 0;
}}
.sc-srow-tname {{
  min-width: 0;
  font-size: 17.5px;
  font-weight: 500;
  color: var(--cs2-ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.sc-srow-tname-fin {{
  color: var(--cs2-sub);
}}
.sc-srow-center {{
  display: flex;
  justify-content: center;
}}
.sc-srow-logo {{
  display: flex;
  justify-content: center;
}}
.sc-srow-time {{
  font-size: 18px;
  font-weight: 500;
  color: var(--cs2-accent);
  font-variant-numeric: tabular-nums;
}}
.sc-srow-time-fin {{
  color: var(--cs2-faint);
}}
.sc-live-inline {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  color: var(--cs2-accent);
  font-weight: 700;
  letter-spacing: 0.5px;
}}
.sc-live-dot {{
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--cs2-accent);
  flex: none;
}}
.sc-srow-score {{
  font-size: 18px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
.sc-srow-score-live {{
  color: var(--cs2-accent);
}}
.sc-sc-good {{
  color: var(--cs2-good);
}}
.sc-sc-bad {{
  color: var(--cs2-bad);
}}
.sc-sc-colon {{
  color: var(--cs2-faint3);
  font-weight: 500;
  padding: 0 3px;
}}
.sc-vs-sm {{
  font-size: 13px;
  color: var(--cs2-faint);
  font-weight: 500;
}}
.sc-srow-right {{
  text-align: right;
  font-size: 14px;
  color: var(--cs2-faint);
  font-weight: 500;
  white-space: nowrap;
}}
.sc-srow-right-live {{
  color: var(--cs2-accent);
}}
.sc-divider {{
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 4px;
}}
.sc-divider-line {{
  flex: 1;
  height: 1px;
  background: var(--cs2-line);
}}
.sc-divider-dot {{
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--cs2-accent);
  flex: none;
}}
.sc-divider-lbl {{
  font-size: 12px;
  color: var(--cs2-faint);
  font-weight: 600;
  letter-spacing: 2px;
}}
.sc-divider-lbl-live {{
  color: var(--cs2-accent);
}}
""".strip()

_EVENT_SCHED_CSS = _COMMON_CSS + "\n" + """
.sc-slot-tbd {{
  border-radius: 50%;
  flex: none;
  border: 1.5px dashed var(--cs2-border);
  display: inline-block;
}}
.sc-prize {{
  font-size: 16px;
  color: var(--cs2-ink);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
/* Event schedule: brackets, GSL, Swiss, round-robin */
.sc-br-wrap {{
  margin-top: 18px;
}}
.sc-br-tiers {{
  display: flex;
  flex-direction: column;
  gap: 24px;
}}
.sc-br-tier-lbl {{
  font-size: 13px;
  font-weight: 600;
  color: var(--cs2-accent-d);
  letter-spacing: 0.8px;
  margin: 2px 0 12px 2px;
}}
.sc-br-row {{
  flex: 1;
  display: flex;
  gap: 16px;
  align-items: stretch;
  justify-content: flex-start;
}}
.sc-br-pair {{
  display: flex;
  gap: 16px;
  align-items: stretch;
  justify-content: flex-start;
}}
.sc-br-pair-col {{
  flex: 1;
  min-width: 190px;
  display: flex;
  flex-direction: column;
}}
.sc-rnd-col {{
  flex: 1;
  min-width: 190px;
  display: flex;
  flex-direction: column;
}}
.sc-rnd-title {{
  font-size: 13px;
  font-weight: 700;
  color: var(--cs2-mute);
  letter-spacing: 0.3px;
  text-align: center;
  padding-bottom: 12px;
}}
.sc-rnd-cells {{
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: space-around;
  gap: 14px;
}}
.sc-rnd-cells-rel {{
  position: relative;
}}
.sc-third-float {{
  position: absolute;
  top: 75%;
  left: 0;
  right: 0;
  transform: translateY(-50%);
}}
.sc-third-col {{
  flex: none;
  min-width: 190px;
}}
.sc-day-cols {{
  display: flex;
  gap: 18px;
  align-items: flex-start;
  justify-content: flex-start;
}}
.sc-day-col {{
  flex: 1;
  min-width: 180px;
  display: flex;
  flex-direction: column;
}}
.sc-day-hdr {{
  font-size: 12.5px;
  font-weight: 600;
  color: var(--cs2-sub);
  text-align: center;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--cs2-border-s);
  margin-bottom: 12px;
  white-space: nowrap;
}}
.sc-day-list {{
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.sc-rnd-grid-2 {{
  display: grid;
  grid-template-columns: repeat(2, minmax(190px, 1fr));
  gap: 12px 16px;
}}
.sc-rnd-grid-3 {{
  display: grid;
  grid-template-columns: repeat(3, minmax(190px, 1fr));
  gap: 12px 16px;
}}
.sc-cell {{
  border: 1px solid var(--cs2-border);
  border-radius: 13px;
  background: var(--cs2-inner);
  padding: 12px 13px;
}}
.sc-cell-live {{
  border: 1.5px solid var(--cs2-accent);
  background: var(--cs2-accent-bg);
}}
.sc-cell-sep {{
  height: 1px;
  background: var(--cs2-border-s);
  margin: 8px 0;
}}
.sc-mu-row-win {{
  position: relative;
  overflow: hidden;
  border-radius: 8px;
}}
.sc-mu-row {{
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 2px 3px;
}}
.sc-mu-name {{
  flex: 1;
  min-width: 0;
  font-size: 14.5px;
  font-weight: 500;
  color: var(--cs2-row);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.sc-mu-name-win {{
  font-weight: 700;
  color: var(--cs2-ink);
}}
.sc-mu-name-lose {{
  color: var(--cs2-sub);
}}
.sc-mu-name-tbd {{
  color: var(--cs2-faint2);
}}
.sc-mu-score {{
  font-size: 15.5px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  min-width: 16px;
  text-align: right;
  color: var(--cs2-sub);
}}
.sc-mu-score-hi {{
  color: var(--cs2-accent);
}}
.sc-mu-score-lo {{
  color: var(--cs2-faint3);
}}
.sc-mu-foot {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 9px;
  font-size: 12px;
  font-weight: 500;
}}
.sc-mu-foot-live {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--cs2-accent);
  font-weight: 700;
  letter-spacing: 0.5px;
}}
.sc-mu-foot-dot {{
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--cs2-accent);
}}
.sc-mu-foot-time {{
  color: var(--cs2-sub);
  font-variant-numeric: tabular-nums;
}}
.sc-mu-foot-fin {{
  color: var(--cs2-faint);
}}
.sc-mu-foot-bo {{
  color: var(--cs2-mute);
}}
.sc-br-summary {{
  margin-top: 18px;
}}
.sc-br-lead {{
  font-size: 14px;
  color: var(--cs2-sub);
  margin-bottom: 12px;
}}
.sc-br-chips {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}}
.sc-br-chip {{
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 11px;
  padding: 9px 15px;
}}
.sc-br-chip-name {{
  font-size: 14.5px;
  font-weight: 600;
  color: var(--cs2-ink);
}}
.sc-br-chip-bo {{
  font-size: 12px;
  font-weight: 600;
  color: var(--cs2-mute);
}}
.sc-gstage-wrap {{
  margin-top: 20px;
}}
.sc-gstage-stack {{
  display: flex;
  flex-direction: column;
  gap: 20px;
}}
.sc-gstage-grid-2 {{
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 20px;
  align-items: start;
}}
.sc-gpanel {{
  background: var(--cs2-panel);
  border: 1px solid var(--cs2-border);
  border-radius: 18px;
  padding: 20px 22px 24px;
  min-width: 0;
}}
.sc-gpanel-hdr {{
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--cs2-line);
  margin-bottom: 16px;
}}
.sc-gpanel-title {{
  font-size: 19px;
  font-weight: 700;
  color: var(--cs2-ink);
  letter-spacing: -0.2px;
}}
.sc-gpanel-kind {{
  font-size: 12.5px;
  font-weight: 600;
  color: var(--cs2-mute);
}}
/* Swiss columns */
.sc-swiss-cols {{
  margin-top: 18px;
  display: flex;
  gap: 14px;
  align-items: stretch;
  justify-content: flex-start;
}}
.sc-swiss-col {{
  flex: 1;
  min-width: 196px;
  display: flex;
  flex-direction: column;
}}
.sc-swiss-head {{
  font-size: 12.5px;
  font-weight: 700;
  text-align: center;
  letter-spacing: 0.3px;
  padding-bottom: 14px;
  color: var(--cs2-faint2);
}}
.sc-swiss-head-live {{
  color: var(--cs2-accent-d);
}}
.sc-swiss-head-fin {{
  color: var(--cs2-mute);
}}
.sc-swiss-head-up {{
  color: var(--cs2-sub);
}}
.sc-swiss-body {{
  flex: 1;
  display: flex;
  flex-direction: column;
}}
.sc-swiss-adv-wrap {{
  margin-bottom: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.sc-swiss-elim-wrap {{
  margin-top: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.sc-swiss-mid {{
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: center;
}}
.sc-swiss-band {{
  border-radius: 12px;
  padding: 10px 12px;
}}
.sc-swiss-band-adv {{
  border: 1px solid var(--cs2-good-bd);
  background: var(--cs2-good-bg);
}}
.sc-swiss-band-elim {{
  border: 1px solid var(--cs2-bad-bd);
  background: var(--cs2-bad-bg);
}}
.sc-swiss-band-hdr {{
  display: flex;
  align-items: center;
  gap: 7px;
  margin-bottom: 9px;
}}
.sc-swiss-band-dot {{
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: none;
}}
.sc-swiss-band-adv .sc-swiss-band-dot {{
  background: var(--cs2-good);
}}
.sc-swiss-band-elim .sc-swiss-band-dot {{
  background: var(--cs2-bad);
}}
.sc-swiss-band-lbl {{
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 1.5px;
}}
.sc-swiss-band-adv .sc-swiss-band-lbl,
.sc-swiss-band-adv .sc-swiss-band-rec {{
  color: var(--cs2-good);
}}
.sc-swiss-band-elim .sc-swiss-band-lbl,
.sc-swiss-band-elim .sc-swiss-band-rec {{
  color: var(--cs2-bad);
}}
.sc-swiss-band-rec {{
  margin-left: auto;
  font-size: 13px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.5px;
}}
.sc-swiss-logos {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}}
.sc-swiss-pill-wrap {{
  text-align: center;
  margin-bottom: 10px;
}}
.sc-swiss-pill {{
  display: inline-block;
  background: var(--cs2-panel);
  border-radius: 10px;
  padding: 5px 16px;
  font-size: 16px;
  font-weight: 700;
  color: var(--cs2-sub);
  font-variant-numeric: tabular-nums;
  letter-spacing: 1.2px;
}}
.sc-swiss-pool {{
  display: flex;
  flex-direction: column;
}}
.sc-swiss-list {{
  display: flex;
  flex-direction: column;
  gap: 8px;
}}
.sc-swiss-cluster {{
  border: 1px dashed var(--cs2-border);
  border-radius: 12px;
  background: var(--cs2-inner2);
  padding: 11px 12px;
}}
.sc-swiss-cluster-lbl {{
  font-size: 11px;
  font-weight: 600;
  color: var(--cs2-mute);
  letter-spacing: 1px;
  margin-bottom: 9px;
}}
.sc-swiss-div {{
  height: 1px;
  background: var(--cs2-line);
  margin: 16px 4px;
  flex: none;
}}
.sc-swiss-mu {{
  position: relative;
  overflow: hidden;
  border: 1px solid var(--cs2-border);
  border-radius: 11px;
  background: var(--cs2-inner);
}}
.sc-swiss-mu-live {{
  border: 1.5px solid var(--cs2-accent);
  background: var(--cs2-accent-bg);
}}
.sc-swiss-mu-in {{
  position: relative;
  z-index: 1;
  padding: 8px 10px;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 44px minmax(0, 1fr);
  align-items: center;
  gap: 7px;
}}
.sc-swiss-tl {{
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}}
.sc-swiss-tr {{
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  min-width: 0;
}}
.sc-swiss-tname {{
  font-size: 13px;
  font-weight: 600;
  color: var(--cs2-ink);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.sc-swiss-tr .sc-swiss-tname {{
  text-align: right;
}}
.sc-swiss-sc-wrap {{
  display: flex;
  justify-content: center;
}}
.sc-swiss-sc {{
  font-size: 14px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
.sc-swiss-sc-hi {{
  color: var(--cs2-accent);
}}
.sc-swiss-sc-lo {{
  color: var(--cs2-faint3);
}}
.sc-swiss-live-col {{
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  gap: 1px;
}}
.sc-swiss-live-lbl {{
  font-size: 11px;
  font-weight: 700;
  color: var(--cs2-accent);
  letter-spacing: 0.5px;
}}
.sc-swiss-live-sub {{
  font-size: 9px;
  font-weight: 700;
  color: var(--cs2-accent);
  letter-spacing: 0.5px;
  opacity: 0.72;
}}
.sc-swiss-foot {{
  grid-column: 1 / -1;
  display: flex;
  justify-content: center;
  border-top: 1px solid var(--cs2-border-s);
  margin-top: 6px;
  padding-top: 5px;
  font-size: 11px;
  color: var(--cs2-mute);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
/* Round-robin group standings */
.sc-rr-wrap {{
  margin-top: 18px;
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
}}
.sc-rr-card {{
  flex: 1;
  min-width: 320px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 16px;
  padding: 10px 16px 14px;
}}
.sc-rr-hdr {{
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 6px 4px 8px;
}}
.sc-rr-title {{
  flex: 1;
  font-size: 16px;
  font-weight: 700;
  color: var(--cs2-ink);
}}
.sc-rr-hcell {{
  font-size: 11.5px;
  font-weight: 600;
  color: var(--cs2-mute);
  min-width: 34px;
  text-align: center;
}}
.sc-rr-row {{
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 10px 4px;
  border-top: 1px solid var(--cs2-border-s);
}}
.sc-rr-rank {{
  font-size: 14px;
  color: var(--cs2-mute);
  width: 22px;
  font-variant-numeric: tabular-nums;
}}
.sc-rr-name {{
  flex: 1;
  min-width: 0;
  font-size: 15px;
  color: var(--cs2-ink);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.sc-rr-val {{
  font-size: 14px;
  color: var(--cs2-sub);
  font-variant-numeric: tabular-nums;
  min-width: 34px;
  text-align: center;
}}
""".strip().replace("{{", "{").replace("}}", "}")

_MAJOR_STAGE_CSS = _COMMON_CSS + "\n" + """
/* Major stage recap */
.sc-stage-pill {{
  font-size: 13.5px;
  padding: 7px 15px;
}}
.sc-mj-sum-card {{
  border-radius: 16px;
  padding: 15px 18px;
}}
.sc-mj-sum-adv {{
  background: var(--cs2-good-bg);
  border: 1px solid var(--cs2-good-bd);
}}
.sc-mj-sum-elim {{
  background: var(--cs2-bad-bg);
  border: 1px solid var(--cs2-bad-bd);
}}
.sc-mj-sum-top {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.sc-mj-sum-tag {{
  font-size: 12px;
  font-weight: 800;
  letter-spacing: 0.6px;
  text-transform: uppercase;
}}
.sc-mj-sum-adv .sc-mj-sum-tag {{
  color: var(--cs2-good);
}}
.sc-mj-sum-elim .sc-mj-sum-tag {{
  color: var(--cs2-bad);
}}
.sc-mj-sum-cnt {{
  background: var(--cs2-card);
  font-size: 12px;
  font-weight: 700;
  padding: 2px 9px;
  border-radius: 999px;
  font-variant-numeric: tabular-nums;
}}
.sc-mj-sum-adv .sc-mj-sum-cnt {{
  border: 1px solid var(--cs2-good-bd);
  color: var(--cs2-good);
}}
.sc-mj-sum-elim .sc-mj-sum-cnt {{
  border: 1px solid var(--cs2-bad-bd);
  color: var(--cs2-bad);
}}
.sc-mj-sum-main {{
  font-size: 19px;
  font-weight: 800;
  color: var(--cs2-ink);
  margin-top: 6px;
}}
.sc-mj-sum-dist {{
  font-size: 12.5px;
  color: var(--cs2-sub);
  font-weight: 600;
  margin-top: 4px;
  font-variant-numeric: tabular-nums;
}}
.sc-mj-notice {{
  margin-top: 16px;
  background: var(--cs2-warn-bg);
  border: 1px solid var(--cs2-warn-bd);
  color: var(--cs2-warn);
  border-radius: 12px;
  padding: 9px 14px;
  font-size: 13px;
  font-weight: 600;
}}
.sc-mj-sec {{
  margin-top: 22px;
}}
.sc-mj-sec-hdr {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}}
.sc-mj-sec-left {{
  display: flex;
  align-items: center;
  gap: 8px;
}}
.sc-mj-dot {{
  width: 8px;
  height: 8px;
  border-radius: 999px;
  flex: none;
}}
.sc-mj-dot-adv {{
  background: var(--cs2-good);
}}
.sc-mj-dot-elim {{
  background: var(--cs2-bad);
}}
.sc-mj-sec-cn {{
  font-size: 16px;
  font-weight: 800;
  color: var(--cs2-ink);
}}
.sc-mj-sec-en {{
  font-size: 12px;
  color: var(--cs2-mute);
  font-weight: 600;
  letter-spacing: 0.3px;
}}
.sc-mj-panel {{
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.sc-mj-bucket {{
  display: flex;
  align-items: stretch;
  gap: 10px;
}}
.sc-mj-rec {{
  flex: 0 0 68px;
  border-radius: 12px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 8px 4px;
  text-align: center;
  font-size: 19px;
  font-weight: 800;
  line-height: 1;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.4px;
}}
.sc-mj-rec-adv-top {{
  background: var(--cs2-good);
  color: var(--cs2-card);
  border: 1px solid var(--cs2-good);
}}
.sc-mj-rec-adv-mid {{
  background: var(--cs2-good-bg);
  color: var(--cs2-good);
  border: 1px solid var(--cs2-good-bd);
}}
.sc-mj-rec-adv-low {{
  background: var(--cs2-inner);
  color: var(--cs2-good);
  border: 1px solid var(--cs2-good-bd);
}}
.sc-mj-rec-elim-top {{
  background: var(--cs2-bad);
  color: var(--cs2-card);
  border: 1px solid var(--cs2-bad);
}}
.sc-mj-rec-elim-mid {{
  background: var(--cs2-bad-bg);
  color: var(--cs2-bad);
  border: 1px solid var(--cs2-bad-bd);
}}
.sc-mj-rec-elim-low {{
  background: var(--cs2-inner);
  color: var(--cs2-bad);
  border: 1px solid var(--cs2-bad-bd);
}}
.sc-mj-grid-2 {{
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 9px;
}}
.sc-mj-grid-3 {{
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 9px;
}}
.sc-mj-team {{
  display: flex;
  align-items: center;
  gap: 10px;
  background: var(--cs2-inner);
  border: 1px solid var(--cs2-border);
  border-radius: 12px;
  padding: 10px 12px;
  min-width: 0;
}}
.sc-mj-team-adv-hi {{
  background: linear-gradient(135deg, rgba(94,112,82,0.10) 0%, var(--cs2-inner) 100%);
  border-color: var(--cs2-good-bd);
}}
.sc-mj-team-elim-hi {{
  background: linear-gradient(135deg, rgba(187,90,64,0.06) 0%, var(--cs2-inner) 100%);
  border-color: var(--cs2-bad-bd);
}}
.sc-mj-logo-muted {{
  display: inline-flex;
  flex: none;
  opacity: 0.78;
}}
.sc-mj-tinfo {{
  display: flex;
  flex-direction: column;
  justify-content: center;
  min-width: 0;
  flex: 1;
}}
.sc-mj-tname {{
  font-size: 14.5px;
  font-weight: 700;
  color: var(--cs2-ink);
  line-height: 1.2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.sc-mj-tname-elim {{
  font-weight: 600;
  color: var(--cs2-sub);
}}
.sc-mj-tmeta {{
  display: flex;
  align-items: center;
  gap: 2px;
  margin-top: 2px;
  line-height: 1;
}}
.sc-mj-empty {{
  text-align: center;
  padding: 14px;
  color: var(--cs2-mute);
  font-size: 14px;
}}
.sc-ftr-url {{
  max-width: 440px;
  display: inline-block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: bottom;
}}
""".strip().replace("{{", "{").replace("}}", "}")


# ── Time & clustering helpers ───────────────────────────────────────────────
def _safe_dt(ms: int) -> datetime | None:
    if not ms or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, CN_TZ)
    except (OSError, OverflowError, ValueError):
        return None


def _fmt_range(start_ms: int, end_ms: int) -> str:
    s = _safe_dt(start_ms)
    if s is None:
        return ""
    txt = f"{s.month}月{s.day}日"
    if s.year != datetime.now(CN_TZ).year:
        txt = f"{s.year}年{txt}"
    if end_ms and end_ms != start_ms:
        e = _safe_dt(end_ms)
        if e is not None:
            end_txt = f"{e.month}月{e.day}日"
            if e.year != s.year:
                end_txt = f"{e.year}年{end_txt}"
            txt += f" – {end_txt}"
    return txt


def _fmt_time(ms: int) -> str:
    dt = _safe_dt(ms)
    return dt.strftime("%H:%M") if dt is not None else "待定"


def _fmt_dt(ms: int) -> str:
    dt = _safe_dt(ms)
    if dt is None:
        return "待定"
    return f"{dt.month}月{dt.day}日 {_WEEKDAYS_CN[dt.weekday()]} {dt.strftime('%H:%M')}"


def _day_head(ms: int) -> str:
    dt = _safe_dt(ms)
    if dt is None:
        return "待定"
    return f"{dt.month}月{dt.day}日 {_WEEKDAYS_CN[dt.weekday()]}"


def _cluster_match_days(items: list[BracketMatch]) -> list[list[BracketMatch]]:
    """Group timed matchups into match days by inter-match start gaps."""
    timed = sorted((m for m in items if m.start_unix and m.start_unix > 0), key=lambda m: m.start_unix)
    days: list[list[BracketMatch]] = []
    for item in timed:
        if (
            days
            and item.start_unix - days[-1][-1].start_unix <= _MATCH_DAY_GAP_MS
            and item.start_unix - days[-1][0].start_unix <= _MATCH_DAY_CAP_MS
        ):
            days[-1].append(item)
        else:
            days.append([item])
    return days


# ── Shared visual overlays & logo helpers ───────────────────────────────────
def _win_wash_sched(side: str) -> RawHtml:
    anchor = "left:0;" if side == "left" else "right:0;"
    fade = "to left" if side == "left" else "to right"
    width = "calc(50% - 22px)" if side == "left" else "calc(50% - 42px)"
    wash = (
        f"rgba({ACCENT_RGB},0) 0,rgba({ACCENT_RGB},0.19) 22px,"
        f"rgba({ACCENT_RGB},0.19) 180px,rgba({ACCENT_RGB},0) 430px"
    )
    band = "transparent 100px,#000 250px,transparent 440px"
    return win_overlay(anchor=anchor, width=width, fade=fade, wash=wash, band=band, dot_alpha=0.42)


def _win_wash_recap(side: str) -> RawHtml:
    anchor = "left:0;" if side == "left" else "right:0;"
    fade = "to left" if side == "left" else "to right"
    width = "calc(50% + 11px)" if side == "left" else "calc(50% - 55px)"
    wash = (
        f"rgba({ACCENT_RGB},0) 0,rgba({ACCENT_RGB},0.16) 14px,"
        f"rgba({ACCENT_RGB},0.16) 150px,rgba({ACCENT_RGB},0) 380px"
    )
    band = "transparent 80px,#000 210px,transparent 390px"
    return win_overlay(
        anchor=anchor,
        width=width,
        fade=fade,
        wash=wash,
        band=band,
        dot_alpha=0.34,
        pixel_size=5,
        inset="top:2px;bottom:2px;",
    )


def _win_wash_swiss(side: str) -> RawHtml:
    anchor = "left:0;" if side == "left" else "right:0;"
    fade = "to right" if side == "left" else "to left"
    wash = f"rgba({ACCENT_RGB},0.20) 0%,rgba({ACCENT_RGB},0) 60%"
    band = "transparent 12%,#000 34%,transparent 62%"
    return win_overlay(anchor=anchor, width="54%", fade=fade, wash=wash, band=band, dot_alpha=0.45)


def _win_wash_row() -> RawHtml:
    return win_overlay(anchor="left:0;", width="100%", fade="to right", dot_alpha=0.45)


def _event_mark(logo: str | None, *, size: int = 24) -> RawHtml:
    px = max(16, int(size))
    uri = resolve_logo_uri(logo)
    if uri:
        return RawHtml(
            f'<span class="logo-box" style="width:{px}px;height:{px}px;">'
            f'<img class="logo-img" src="{esc_text(uri)}" width="{px}" height="{px}" alt="">'
            "</span>"
        )
    dot = max(6, round(px * 0.375))
    return RawHtml(
        f'<span class="sc-ev-mark" style="width:{px}px;height:{px}px;">'
        f'<span class="sc-ev-mark-dot" style="width:{dot}px;height:{dot}px;"></span>'
        "</span>"
    )


def _sched_logo(url: str | None, name: str = "", *, size: int = 22, dim: bool = False) -> RawHtml:
    px = max(12, int(size))
    if resolve_logo_uri(url) or (name and name.strip()):
        return team_logo_img(url, name, size=px, dim=dim, bg=DARK2, fg=CARD)
    return RawHtml(f'<span class="sc-logo-spacer" style="width:{px}px;height:{px}px;"></span>')


def _slot_name(team: TeamRef) -> RawHtml:
    if team.known:
        return esc_text(team.name)
    if team.desc:
        return esc_text(team.desc)
    return RawHtml("待定")


def _slot_badge(team: TeamRef, size: int, *, dim: bool = False) -> RawHtml:
    px = max(12, int(size))
    if team.known:
        return team_logo_img(team.logo_url, team.name, size=px, dim=dim, bg=DARK2, fg=CARD)
    return RawHtml(f'<span class="sc-slot-tbd" style="width:{px}px;height:{px}px;"></span>')


# ═══════════════════ 1. 顶级赛事列表卡 (/cs2 赛事) ═══════════════════
def build_events_html(
    events: list[EventSummary],
    when_text: str,
    *,
    title: str = "顶级赛事",
    subtitle: str = "未来 3 个月 · 数据来源 HLTV",
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build HTML for the upcoming top-tier CS2 events list card."""
    with ExitStack() as stack:
        if logo_resolver is not None:
            stack.enter_context(logo_resolver_scope(logo_resolver))

        count_badge = RawHtml(
            f'<span class="sc-header-count">共 <strong>{len(events)}</strong> 项</span>'
        )
        if not events:
            body = RawHtml(
                '<div class="panel sc-empty">'
                '<div class="sc-empty-title">暂无即将开始的顶级赛事</div>'
                '<div class="sc-empty-sub">未来 3 个月内暂未查询到排期，稍后再试</div>'
                "</div>"
            )
        else:
            row_items: list[RawHtml] = []
            for ev in events:
                date_str = _fmt_range(ev.start_unix, ev.end_unix) or ev.date_text or "日期待定"
                raw_teams = (ev.teams or "").strip()
                teams_str = f"{raw_teams} 支队伍" if raw_teams.isdigit() else raw_teams
                badge = team_logo_img(ev.logo_url, ev.name, size=56, bg=ACCENT, fg=CARD)
                status_html = status_pill(ev.status) if ev.status else RawHtml("")
                meta_parts = [p for p in (ev.location, ev.prize) if p]
                meta_html = (
                    RawHtml(f'<div class="sc-ev-meta">{esc_text(" · ".join(meta_parts))}</div>')
                    if meta_parts
                    else RawHtml("")
                )
                teams_html = (
                    RawHtml(f'<div class="sc-ev-teams">{esc_text(teams_str)}</div>')
                    if teams_str
                    else RawHtml("")
                )
                row_items.append(
                    RawHtml(
                        '<div class="sc-ev-row">'
                        f"{badge}"
                        '<div class="sc-ev-main">'
                        '<div class="sc-ev-title-line">'
                        f'<span class="sc-ev-name">{esc_text(ev.name or "CS2 赛事")}</span>'
                        f"{status_html}</div>"
                        f"{meta_html}</div>"
                        '<div class="sc-ev-right">'
                        f'<div class="sc-ev-date">{esc_text(date_str)}</div>'
                        f"{teams_html}</div></div>"
                    )
                )
            body = RawHtml(f'<div class="sc-events-list">{join_html(row_items)}</div>')

        return str(
            _card_shell(
                str(title),
                body,
                subtitle=str(subtitle),
                footer_left="顶级赛事列表",
                when_text=str(when_text),
                min_width=_DEFAULT_MIN_WIDTH,
                extra_css=_EVENTS_CSS,
                header_right=count_badge,
            )
        )


async def render_events_card(
    renderer: CardRenderer,
    events: list[EventSummary],
    when_text: str,
    *,
    title: str = "顶级赛事",
    subtitle: str = "未来 3 个月 · 数据来源 HLTV",
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the upcoming top events card to PNG bytes via ``renderer``."""
    html = build_events_html(
        events,
        when_text,
        title=title,
        subtitle=subtitle,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=_DEFAULT_MIN_WIDTH)


# ═══════════════════ 2. 今日日程卡 (/cs2 日程) ═══════════════════
def _sched_left(m: ScheduledMatch) -> RawHtml:
    if m.status == "live":
        return RawHtml(
            '<div class="sc-live-inline"><span class="sc-live-dot"></span><span>LIVE</span></div>'
        )
    cls = "sc-srow-time sc-srow-time-fin" if m.status == "finished" else "sc-srow-time"
    return RawHtml(f'<div class="{cls}">{esc_text(_fmt_time(m.start_unix))}</div>')


def _sched_center(m: ScheduledMatch) -> RawHtml:
    if m.status == "finished" and m.score1 is not None and m.score2 is not None:
        c1 = "sc-sc-good" if m.winner == "team1" else "sc-sc-bad"
        c2 = "sc-sc-good" if m.winner == "team2" else "sc-sc-bad"
        return RawHtml(
            '<span class="sc-srow-score">'
            f'<span class="{c1}">{esc_text(m.score1)}</span>'
            '<span class="sc-sc-colon">:</span>'
            f'<span class="{c2}">{esc_text(m.score2)}</span></span>'
        )
    if m.status == "live" and m.score1 is not None and m.score2 is not None:
        return RawHtml(
            '<span class="sc-srow-score sc-srow-score-live">'
            f'{esc_text(m.score1)}<span class="sc-sc-colon">:</span>{esc_text(m.score2)}</span>'
        )
    return RawHtml('<span class="sc-vs-sm">vs</span>')


def _sched_divider(status: str) -> RawHtml:
    label = {"finished": "已结束", "live": "进行中", "upcoming": "待开始"}.get(status, "")
    dot = RawHtml('<span class="sc-divider-dot"></span>') if status == "live" else RawHtml("")
    lbl_cls = "sc-divider-lbl sc-divider-lbl-live" if status == "live" else "sc-divider-lbl"
    return RawHtml(
        '<div class="sc-divider">'
        '<span class="sc-divider-line"></span>'
        f'{dot}<span class="{lbl_cls}">{esc_text(label)}</span>'
        '<span class="sc-divider-line"></span></div>'
    )


def _sched_row(m: ScheduledMatch, *, last: bool) -> RawHtml:
    t1 = esc_text(m.team1) if m.team1 else RawHtml("待定")
    t2 = esc_text(m.team2) if m.team2 else RawHtml("待定")
    bo = (m.best_of or "").strip().upper()
    right_txt = {"finished": "已结束", "live": bo or "进行中"}.get(m.status, bo)
    right_cls = "sc-srow-right sc-srow-right-live" if m.status == "live" else "sc-srow-right"
    tname_cls = "sc-srow-tname sc-srow-tname-fin" if m.status == "finished" else "sc-srow-tname"
    wrap_cls = "sc-srow-wrap sc-srow-wrap-last" if last else "sc-srow-wrap"

    dim1 = m.status == "finished" and m.winner == "team2"
    dim2 = m.status == "finished" and m.winner == "team1"
    won = m.status == "finished" and m.winner in ("team1", "team2")
    wash = _win_wash_sched("left" if m.winner == "team1" else "right") if won else RawHtml("")

    return RawHtml(
        f'<div class="{wrap_cls}">{wash}'
        '<div class="sc-srow">'
        f"{_sched_left(m)}"
        '<div class="sc-srow-mid">'
        '<span class="sc-srow-team-l">'
        f'{vrs_badge(name=m.team1, dim=dim1)}<span class="{tname_cls}">{t1}</span>'
        "</span>"
        f'<span class="sc-srow-logo">{_sched_logo(m.team1_logo, m.team1, dim=dim1)}</span>'
        f'<span class="sc-srow-center">{_sched_center(m)}</span>'
        f'<span class="sc-srow-logo">{_sched_logo(m.team2_logo, m.team2, dim=dim2)}</span>'
        '<span class="sc-srow-team-r">'
        f'<span class="{tname_cls}">{t2}</span>{vrs_badge(name=m.team2, dim=dim2)}'
        "</span></div>"
        f'<div class="{right_cls}">{esc_text(right_txt)}</div>'
        "</div></div>"
    )


def _recap_row(m: ScheduledMatch) -> RawHtml:
    t1 = esc_text(m.team1) if m.team1 else RawHtml("待定")
    t2 = esc_text(m.team2) if m.team2 else RawHtml("待定")
    if m.score1 is not None and m.score2 is not None:
        c1 = "sc-sc-good" if m.winner == "team1" else "sc-sc-bad"
        c2 = "sc-sc-good" if m.winner == "team2" else "sc-sc-bad"
        score_html = RawHtml(
            f'<span class="{c1}">{esc_text(m.score1)}</span>'
            '<span class="sc-sc-colon">:</span>'
            f'<span class="{c2}">{esc_text(m.score2)}</span>'
        )
    else:
        score_html = RawHtml('<span class="faint">–</span>')

    dim1 = m.winner == "team2"
    dim2 = m.winner == "team1"
    won = m.winner in ("team1", "team2")
    wash = _win_wash_recap("left" if m.winner == "team1" else "right") if won else RawHtml("")

    return RawHtml(
        f'<div class="sc-recap-row-wrap">{wash}'
        '<div class="sc-recap-row">'
        f'<span class="sc-recap-time">{esc_text(_fmt_time(m.start_unix))}</span>'
        '<span class="sc-recap-team-l">'
        f'{vrs_badge(name=m.team1, size=11, dim=dim1)}'
        f'<span class="sc-recap-tname">{t1}</span>'
        f"{_sched_logo(m.team1_logo, m.team1, size=18, dim=dim1)}"
        "</span>"
        f'<span class="sc-recap-score">{score_html}</span>'
        '<span class="sc-recap-team-r">'
        f"{_sched_logo(m.team2_logo, m.team2, size=18, dim=dim2)}"
        f'<span class="sc-recap-tname">{t2}</span>'
        f'{vrs_badge(name=m.team2, size=11, dim=dim2)}'
        "</span></div></div>"
    )


def _recap_block(recap: list[ScheduledMatch], label: str) -> RawHtml:
    rows = join_html(_recap_row(m) for m in sorted(recap, key=lambda x: x.start_unix))
    return RawHtml(
        '<div class="sc-recap-box">'
        f'<div class="sc-recap-title">{esc_text(label)}</div>'
        f"{rows}</div>"
    )


def build_schedule_html(
    matches: list[ScheduledMatch],
    when_text: str,
    *,
    title: str = "",
    subtitle: str = "",
    recap: list[ScheduledMatch] | None = None,
    recap_label: str = "",
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build HTML for the daily CS2 match schedule card (with optional recap block)."""
    with ExitStack() as stack:
        if vrs is not None:
            stack.enter_context(vrs_scope(vrs))
        if logo_resolver is not None:
            stack.enter_context(logo_resolver_scope(logo_resolver))

        status_rank = {"finished": 0, "live": 1, "upcoming": 2}
        ordered = sorted(matches, key=lambda m: (status_rank.get(m.status, 2), m.start_unix))

        groups: list[list] = []  # [event_name, event_logo, list[ScheduledMatch]]
        group_idx: dict[str, int] = {}
        for m in ordered:
            key = (m.event_name or m.event_id or "").strip().lower()
            if key not in group_idx:
                group_idx[key] = len(groups)
                groups.append([m.event_name or "CS2 赛事", m.event_logo, []])
            grp = groups[group_idx[key]]
            grp[1] = grp[1] or m.event_logo
            grp[2].append(m)

        group_blocks: list[RawHtml] = []
        for ename, elogo, ms in groups:
            row_parts: list[RawHtml] = []
            for j, m in enumerate(ms):
                nxt = ms[j + 1] if j + 1 < len(ms) else None
                cut = nxt is not None and nxt.status != m.status
                row_parts.append(_sched_row(m, last=(nxt is None or cut)))
                if cut and nxt is not None:
                    row_parts.append(_sched_divider(nxt.status))
            group_blocks.append(
                RawHtml(
                    '<div class="sc-group">'
                    f'<div class="sc-group-hdr">{_event_mark(elogo)}'
                    f'<span class="sc-group-title">{esc_text(ename)}</span></div>'
                    f'<div class="sc-group-rows">{join_html(row_parts)}</div></div>'
                )
            )

        n_fin = sum(1 for m in ordered if m.status == "finished")
        n_live = sum(1 for m in ordered if m.status == "live")
        n_up = len(ordered) - n_fin - n_live
        count_bits: list[RawHtml] = []
        if n_fin:
            count_bits.append(RawHtml(f"已结束 <strong>{n_fin}</strong>"))
        if n_live:
            count_bits.append(RawHtml(f'进行中 <span class="sc-live-num">{n_live}</span>'))
        count_bits.append(RawHtml(f"待开始 <strong>{n_up}</strong>"))
        header_right = RawHtml(
            f'<span class="sc-header-count">{join_html(count_bits, " · ")} 场</span>'
        )

        today = datetime.now(CN_TZ)
        resolved_title = title.strip() if title else "今日赛程"
        if subtitle and subtitle.strip():
            resolved_sub = subtitle.strip()
        elif title:
            resolved_sub = "关注赛事 · 数据来源 HLTV"
        else:
            resolved_sub = f"{today.month}月{today.day}日 · 关注赛事 · 数据来源 HLTV"

        body_parts: list[RawHtml] = []
        if recap:
            body_parts.append(_recap_block(recap, recap_label or "上一比赛日赛果"))
        if group_blocks:
            body_parts.extend(group_blocks)
        else:
            empty_title = "当前时段暂无后续排期" if recap else "今日暂无排期赛事"
            body_parts.append(
                RawHtml(
                    '<div class="panel sc-empty">'
                    f'<div class="sc-empty-title">{empty_title}</div>'
                    '<div class="sc-empty-sub">关注赛事暂未公布新场次，稍后再查</div>'
                    "</div>"
                )
            )

        return str(
            _card_shell(
                resolved_title,
                join_html(body_parts),
                subtitle=resolved_sub,
                footer_left="关注赛事 · 日程",
                when_text=str(when_text),
                min_width=_DEFAULT_MIN_WIDTH,
                extra_css=_DAILY_SCHED_CSS,
                header_right=header_right,
            )
        )


async def render_schedule_card(
    renderer: CardRenderer,
    matches: list[ScheduledMatch],
    when_text: str,
    *,
    title: str = "",
    subtitle: str = "",
    recap: list[ScheduledMatch] | None = None,
    recap_label: str = "",
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the daily match schedule card to PNG bytes via ``renderer``."""
    html = build_schedule_html(
        matches,
        when_text,
        title=title,
        subtitle=subtitle,
        recap=recap,
        recap_label=recap_label,
        vrs=vrs,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=_DEFAULT_MIN_WIDTH)


# ═══════════════════ 3. 赛事完整赛程卡 (/cs2 赛程) ═══════════════════
def _mu_foot(mu: BracketMatch, *, compact: bool = False, base_ms: int = 0) -> RawHtml:
    bo = f"BO{mu.best_of}" if mu.best_of else ""
    bo_html = RawHtml(f'<span class="sc-mu-foot-bo">{esc_text(bo)}</span>') if bo else RawHtml("")

    if compact and not (mu.live or mu.finished):
        dt = _safe_dt(mu.start_unix)
        if dt is not None:
            base_dt = _safe_dt(base_ms)
            cross = base_dt is not None and dt.date() != base_dt.date()
            prefix = "次日 " if cross else ""
            left = RawHtml(f'<span class="sc-mu-foot-time">{esc_text(prefix + dt.strftime("%H:%M"))}</span>')
        else:
            left = RawHtml('<span class="sc-mu-foot-fin">待定</span>')
        return RawHtml(f'<div class="sc-mu-foot">{left}{bo_html}</div>')

    if mu.live:
        left = RawHtml(
            '<span class="sc-mu-foot-live">'
            '<span class="sc-mu-foot-dot"></span><span>LIVE</span></span>'
        )
    elif mu.finished:
        left = RawHtml('<span class="sc-mu-foot-fin">已结束</span>')
    else:
        left = RawHtml(f'<span class="sc-mu-foot-time">{esc_text(_fmt_dt(mu.start_unix))}</span>')
    return RawHtml(f'<div class="sc-mu-foot">{left}{bo_html}</div>')


def _mu_team_row(
    team: TeamRef,
    score: int | None,
    *,
    win: bool,
    lose: bool,
    size: int = 22,
    lead: bool = False,
) -> RawHtml:
    if not team.known:
        name_cls = "sc-mu-name sc-mu-name-tbd"
    elif win:
        name_cls = "sc-mu-name sc-mu-name-win"
    elif lose:
        name_cls = "sc-mu-name sc-mu-name-lose"
    else:
        name_cls = "sc-mu-name"

    sc_html = RawHtml("")
    if score is not None:
        if win or lead:
            sc_cls = "sc-mu-score sc-mu-score-hi"
        elif lose:
            sc_cls = "sc-mu-score sc-mu-score-lo"
        else:
            sc_cls = "sc-mu-score"
        sc_html = RawHtml(f'<span class="{sc_cls}">{esc_text(score)}</span>')

    vrs_html = vrs_badge(name=team.name, size=11, dim=lose) if team.known else RawHtml("")
    return RawHtml(
        '<div class="sc-mu-row">'
        f"{_slot_badge(team, size, dim=lose)}"
        f'<span class="{name_cls}">{_slot_name(team)}</span>'
        f"{vrs_html}{sc_html}</div>"
    )


def _bracket_team_row(
    team: TeamRef,
    score: int | None,
    *,
    win: bool,
    lose: bool,
    lead: bool = False,
) -> RawHtml:
    row = _mu_team_row(team, score, win=win, lose=lose, lead=lead)
    if not win:
        return row
    return RawHtml(f'<div class="sc-mu-row-win">{_win_wash_row()}{row}</div>')


def _bracket_cell(mu: BracketMatch, *, compact: bool = False, base_ms: int = 0) -> RawHtml:
    w1 = mu.winner == "team1"
    w2 = mu.winner == "team2"
    live_sc = mu.live and mu.score1 is not None and mu.score2 is not None
    l1 = bool(live_sc and mu.score1 > mu.score2)
    l2 = bool(live_sc and mu.score2 > mu.score1)
    cell_cls = "sc-cell sc-cell-live" if mu.live else "sc-cell"
    return RawHtml(
        f'<div class="{cell_cls}">'
        f"{_bracket_team_row(mu.team1, mu.score1, win=w1, lose=w2, lead=l1)}"
        '<div class="sc-cell-sep"></div>'
        f"{_bracket_team_row(mu.team2, mu.score2, win=w2, lose=w1, lead=l2)}"
        f"{_mu_foot(mu, compact=compact, base_ms=base_ms)}</div>"
    )


def _round_col(rnd: BracketRound, extra_html: RawHtml | None = None) -> RawHtml:
    cells = join_html(_bracket_cell(m) for m in rnd.matchups)
    extra = extra_html or RawHtml("")
    cells_cls = "sc-rnd-cells sc-rnd-cells-rel" if extra else "sc-rnd-cells"
    return RawHtml(
        '<div class="sc-rnd-col">'
        f'<div class="sc-rnd-title">{esc_text(rnd.name)}</div>'
        f'<div class="{cells_cls}">{cells}{extra}</div></div>'
    )


def _third_place_block(third: BracketRound) -> RawHtml:
    cells = join_html(_bracket_cell(m) for m in third.matchups)
    return RawHtml(f'<div><div class="sc-rnd-title">季军赛</div>{cells}</div>')


def _round_day_columns(rnd: BracketRound) -> RawHtml | None:
    days = _cluster_match_days(rnd.matchups)
    rest = [m for m in rnd.matchups if not m.start_unix or m.start_unix <= 0]
    n_cols = len(days) + (1 if rest else 0)
    if not 2 <= n_cols <= 5:
        return None
    groups: list[tuple[str, int, list[BracketMatch]]] = [
        (_day_head(day[0].start_unix), day[0].start_unix, day) for day in days
    ]
    if rest:
        groups.append(("待定", 0, rest))

    cols: list[RawHtml] = []
    for head, base, ms in groups:
        cells = join_html(_bracket_cell(m, compact=True, base_ms=base) for m in ms)
        cols.append(
            RawHtml(
                '<div class="sc-day-col">'
                f'<div class="sc-day-hdr">{esc_text(head)}</div>'
                f'<div class="sc-day-list">{cells}</div></div>'
            )
        )
    return RawHtml(
        '<div class="sc-rnd-col">'
        f'<div class="sc-rnd-title">{esc_text(rnd.name)}</div>'
        f'<div class="sc-day-cols">{join_html(cols)}</div></div>'
    )


def _round_grid(rnd: BracketRound) -> RawHtml:
    grid_cls = "sc-rnd-grid-3" if len(rnd.matchups) >= 9 else "sc-rnd-grid-2"
    cells = join_html(_bracket_cell(m) for m in rnd.matchups)
    return RawHtml(
        '<div class="sc-rnd-col">'
        f'<div class="sc-rnd-title">{esc_text(rnd.name)}</div>'
        f'<div class="{grid_cls}">{cells}</div></div>'
    )


def _bracket_row(
    rounds: list[BracketRound],
    *,
    tier: str = "",
    third: BracketRound | None = None,
) -> RawHtml:
    if not rounds:
        return RawHtml("")
    third_html = _third_place_block(third) if third is not None else RawHtml("")

    if len(rounds) == 1 and len(rounds[0].matchups) >= _ROUND_GRID_MIN:
        primary = _round_day_columns(rounds[0]) or _round_grid(rounds[0])
        if third is not None:
            cols = join_html([primary, RawHtml(f'<div class="sc-third-col">{third_html}</div>')])
        else:
            cols = primary
    else:
        if third is not None and len(rounds) >= 3:
            third_html = RawHtml(f'<div class="sc-third-float">{third_html}</div>')
        cols = join_html(
            _round_col(r, third_html if r is rounds[-1] else RawHtml("")) for r in rounds
        )

    tier_html = (
        RawHtml(f'<div class="sc-br-tier-lbl">{esc_text(tier)}</div>') if tier else RawHtml("")
    )
    return RawHtml(f'{tier_html}<div class="sc-br-row">{cols}</div>')


def _bracket_summary(
    rounds: list[BracketRound],
    lead: str,
    *,
    third_override: BracketRound | None = None,
) -> RawHtml:
    chips: list[RawHtml] = []
    for rnd in rounds:
        bo_vals = {mu.best_of for mu in rnd.matchups if mu.best_of}
        bo_txt = f"BO{bo_vals.pop()}" if len(bo_vals) == 1 else ""
        display_name = "季军赛" if rnd is third_override else rnd.name
        bo_html = (
            RawHtml(f'<span class="sc-br-chip-bo">{esc_text(bo_txt)}</span>')
            if bo_txt
            else RawHtml("")
        )
        chips.append(
            RawHtml(
                '<div class="sc-br-chip">'
                f'<span class="sc-br-chip-name">{esc_text(display_name)}</span>'
                f"{bo_html}</div>"
            )
        )
    lead_html = RawHtml(f'<div class="sc-br-lead">{esc_text(lead)}</div>') if lead else RawHtml("")
    return RawHtml(
        f'<div class="sc-br-summary">{lead_html}'
        f'<div class="sc-br-chips">{join_html(chips)}</div></div>'
    )


def _is_group_bracket(b: Bracket) -> bool:
    name = (b.name or "").strip()
    return bool(_GROUP_BRACKET_RE.match(name)) or "小组" in name


def _third_place_round(b: Bracket) -> BracketRound | None:
    rounds = [r for r in b.all_rounds() if r.matchups]
    if len(rounds) != 1 or len(rounds[0].matchups) != 1:
        return None
    text = f"{b.name} {rounds[0].name}"
    if not (_THIRD_PLACE_RE.search(text) or "季军" in text):
        return None
    return rounds[0]


def _adopt_third_place(
    brackets: list[Bracket],
) -> tuple[list[Bracket], dict[int, BracketRound]]:
    """Attach standalone 1-match 3rd-place decider brackets to their host main bracket."""
    third_at: dict[int, BracketRound] = {}
    for i, b in enumerate(brackets):
        rnd = _third_place_round(b)
        if rnd is not None:
            third_at[i] = rnd
    if not third_at or len(third_at) == len(brackets):
        return brackets, {}

    kept_all = [(i, b) for i, b in enumerate(brackets) if i not in third_at]
    kept = [b for _, b in kept_all]
    hosts = [(i, b) for i, b in kept_all if not _is_group_bracket(b)] or kept_all
    adopted: dict[int, BracketRound] = {}
    for i, rnd in third_at.items():
        prev = [b for j, b in hosts if j < i]
        host = prev[-1] if prev else hosts[0][1]
        if id(host) in adopted:
            kept.append(brackets[i])
            continue
        adopted[id(host)] = rnd
    return kept, adopted


def _known_rounds(rounds: list[BracketRound], *, group_like: bool = False) -> list[BracketRound]:
    known = [r for r in rounds if not r.is_pending()]
    if group_like:
        known = [
            r
            for r in known
            if any(
                mu.finished or mu.live or (mu.team1.known and mu.team2.known)
                for mu in r.matchups
            )
        ]
    return known


def _bracket_row_cols(
    rounds: list[BracketRound], third: BracketRound | None = None
) -> int:
    if not rounds:
        return 0
    if len(rounds) == 1 and len(rounds[0].matchups) >= _ROUND_GRID_MIN:
        days = _cluster_match_days(rounds[0].matchups)
        rest = [m for m in rounds[0].matchups if not m.start_unix or m.start_unix <= 0]
        n_days = len(days) + (1 if rest else 0)
        cols = n_days if 2 <= n_days <= 5 else (3 if len(rounds[0].matchups) >= 9 else 2)
        return cols + (1 if third is not None else 0)
    return len(rounds)


def _can_pair_lower_finals(lo: list[BracketRound], fi: list[BracketRound]) -> bool:
    """Detect 4-team GSL shape (1 Lower + 1 Finals round) for side-by-side placement."""
    return (
        len(lo) == 1
        and len(fi) == 1
        and len(lo[0].matchups) < _ROUND_GRID_MIN
        and len(fi[0].matchups) < _ROUND_GRID_MIN
    )


def _bracket_max_cols(
    b: Bracket,
    *,
    third: BracketRound | None = None,
    group_like: bool = False,
) -> int:
    if b.is_pending():
        return 1
    if b.kind == "single":
        return _bracket_row_cols(_known_rounds(b.upper, group_like=group_like), third)
    up = _known_rounds(b.upper, group_like=group_like)
    lo = _known_rounds(b.lower, group_like=group_like)
    fi = _known_rounds(b.finals, group_like=group_like)
    if _can_pair_lower_finals(lo, fi):
        return max(_bracket_row_cols(up), 2)
    return max(
        _bracket_row_cols(up),
        _bracket_row_cols(lo),
        _bracket_row_cols(fi, third),
    )


def _bracket_tree(
    b: Bracket,
    *,
    third_live: BracketRound | None = None,
    group_like: bool = False,
) -> RawHtml:
    if b.kind == "single":
        return _bracket_row(_known_rounds(b.upper, group_like=group_like), third=third_live)

    up = _known_rounds(b.upper, group_like=group_like)
    lo = _known_rounds(b.lower, group_like=group_like)
    fi = _known_rounds(b.finals, group_like=group_like)

    if _can_pair_lower_finals(lo, fi):
        parts: list[RawHtml] = []
        if up:
            parts.append(_bracket_row(up, tier="胜者组 Upper Bracket"))
        left_col = RawHtml(
            f'<div class="sc-br-pair-col">{_bracket_row(lo, tier="败者组 Lower Bracket")}</div>'
        )
        right_col = RawHtml(
            '<div class="sc-br-pair-col">'
            f'{_bracket_row(fi, tier="决赛阶段 Finals", third=third_live)}</div>'
        )
        parts.append(RawHtml(f'<div class="sc-br-pair">{left_col}{right_col}</div>'))
        return RawHtml(f'<div class="sc-br-tiers">{join_html(parts)}</div>')

    tiers = [
        (up, "胜者组 Upper Bracket"),
        (lo, "败者组 Lower Bracket"),
        (fi, "决赛阶段 Finals"),
    ]
    last_idx = max((i for i, (rs, _) in enumerate(tiers) if rs), default=-1)
    parts = [
        _bracket_row(rounds, tier=label, third=third_live if i == last_idx else None)
        for i, (rounds, label) in enumerate(tiers)
        if rounds
    ]
    return RawHtml(f'<div class="sc-br-tiers">{join_html(parts)}</div>')


def _bracket_section(b: Bracket, third: BracketRound | None = None) -> RawHtml:
    kind_cn = "单败淘汰" if b.kind == "single" else "双败淘汰"
    caption = " · ".join(x for x in (b.name, kind_cn) if x) or kind_cn
    hdr = section_header("淘汰赛", caption)
    if b.is_pending():
        extra = [third] if third is not None else []
        return join_html(
            [
                hdr,
                _bracket_summary(
                    b.all_rounds() + extra,
                    "对阵将在前一阶段结束后产生，当前赛制：",
                    third_override=third,
                ),
            ]
        )
    third_live = third if third is not None and not third.is_pending() else None
    body = _bracket_tree(b, third_live=third_live)
    rest = b.pending_rounds()
    if third is not None and third_live is None:
        rest = [*rest, third]
    tail = _bracket_summary(rest, "", third_override=third) if rest else RawHtml("")
    return join_html([hdr, RawHtml(f'<div class="sc-br-wrap">{body}</div>'), tail])


def _group_panel(b: Bracket) -> RawHtml:
    if b.is_pending():
        body = _bracket_summary(b.all_rounds(), "对阵将在小组抽签 / 前一阶段后产生：")
    else:
        body = _bracket_tree(b, group_like=True)
    kind_cn = "单败淘汰" if b.kind == "single" else "双败淘汰"
    return RawHtml(
        '<div class="sc-gpanel">'
        '<div class="sc-gpanel-hdr">'
        f'<span class="sc-gpanel-title">{esc_text(b.name)}</span>'
        f'<span class="sc-gpanel-kind">{kind_cn}</span></div>'
        f"{body}</div>"
    )


def _group_stage_section(groups: list[Bracket]) -> RawHtml:
    kinds = {g.kind for g in groups}
    kind_cn = (
        "双败淘汰" if kinds == {"double"} else "单败淘汰" if kinds == {"single"} else ""
    )
    caption = " · ".join(x for x in (f"{len(groups)} 个小组", kind_cn) if x)
    panels = join_html(_group_panel(g) for g in groups)
    max_cols = max((_bracket_max_cols(g, group_like=True) for g in groups), default=1)
    container_cls = "sc-gstage-stack" if (len(groups) == 1 or max_cols >= 3) else "sc-gstage-grid-2"
    return join_html(
        [
            section_header("小组赛", caption),
            RawHtml(f'<div class="sc-gstage-wrap"><div class="{container_cls}">{panels}</div></div>'),
        ]
    )


# ── Swiss Stage rendering ───────────────────────────────────────────────────
def _swiss_score(mu: BracketMatch) -> RawHtml:
    if mu.finished and mu.score1 is not None and mu.score2 is not None:
        c1 = "sc-swiss-sc-hi" if mu.winner == "team1" else "sc-swiss-sc-lo"
        c2 = "sc-swiss-sc-hi" if mu.winner == "team2" else "sc-swiss-sc-lo"
        return RawHtml(
            '<span class="sc-swiss-sc">'
            f'<span class="{c1}">{esc_text(mu.score1)}</span>'
            '<span class="sc-swiss-sc-lo">:</span>'
            f'<span class="{c2}">{esc_text(mu.score2)}</span></span>'
        )
    if mu.live:
        if mu.score1 is None or mu.score2 is None:
            return RawHtml('<span class="sc-swiss-live-lbl">LIVE</span>')
        c1 = "sc-swiss-sc-hi" if mu.score1 > mu.score2 else "sc-swiss-sc-lo"
        c2 = "sc-swiss-sc-hi" if mu.score2 > mu.score1 else "sc-swiss-sc-lo"
        return RawHtml(
            '<span class="sc-swiss-live-col">'
            '<span class="sc-swiss-sc">'
            f'<span class="{c1}">{esc_text(mu.score1)}</span>'
            '<span class="sc-swiss-sc-lo">:</span>'
            f'<span class="{c2}">{esc_text(mu.score2)}</span></span>'
            '<span class="sc-swiss-live-sub">LIVE</span></span>'
        )
    return RawHtml('<span class="sc-vs-sm">vs</span>')


def _swiss_mu(mu: BracketMatch) -> RawHtml:
    b1 = _slot_badge(mu.team1, 24, dim=(mu.finished and mu.winner == "team2"))
    b2 = _slot_badge(mu.team2, 24, dim=(mu.finished and mu.winner == "team1"))
    left = RawHtml(f'<span class="sc-swiss-tl">{b1}<span class="sc-swiss-tname">{_slot_name(mu.team1)}</span></span>')
    right = RawHtml(f'<span class="sc-swiss-tr"><span class="sc-swiss-tname">{_slot_name(mu.team2)}</span>{b2}</span>')

    mu_cls = "sc-swiss-mu sc-swiss-mu-live" if mu.live else "sc-swiss-mu"
    won = mu.finished and mu.winner in ("team1", "team2")
    wash = _win_wash_swiss("left" if mu.winner == "team1" else "right") if won else RawHtml("")

    if mu.live:
        schedule = f"LIVE · {_fmt_dt(mu.start_unix)}"
    elif mu.finished:
        schedule = f"已结束 · {_fmt_dt(mu.start_unix)}"
    else:
        schedule = _fmt_dt(mu.start_unix)
    bo = f"BO{mu.best_of}" if mu.best_of else ""
    foot = " · ".join(x for x in (schedule, bo) if x)

    return RawHtml(
        f'<div class="{mu_cls}">{wash}'
        '<div class="sc-swiss-mu-in">'
        f'{left}<span class="sc-swiss-sc-wrap">{_swiss_score(mu)}</span>{right}'
        f'<div class="sc-swiss-foot">{esc_text(foot)}</div>'
        "</div></div>"
    )


def _swiss_outcome_band(rec: SwissRecord) -> RawHtml:
    adv = rec.kind == "advanced"
    band_cls = "sc-swiss-band sc-swiss-band-adv" if adv else "sc-swiss-band sc-swiss-band-elim"
    label = "已晋级" if adv else "已淘汰"
    logos = join_html(
        team_logo_img(t.logo_url, t.name, size=26, bg=DARK2, fg=CARD) for t in rec.teams
    )
    rec_html = (
        RawHtml(f'<span class="sc-swiss-band-rec">{esc_text(rec.record)}</span>')
        if rec.record
        else RawHtml("")
    )
    return RawHtml(
        f'<div class="{band_cls}">'
        '<div class="sc-swiss-band-hdr">'
        '<span class="sc-swiss-band-dot"></span>'
        f'<span class="sc-swiss-band-lbl">{label}</span>{rec_html}</div>'
        f'<div class="sc-swiss-logos">{logos}</div></div>'
    )


def _swiss_record_pill(rec: str) -> RawHtml:
    if not rec:
        return RawHtml("")
    return RawHtml(
        f'<div class="sc-swiss-pill-wrap"><span class="sc-swiss-pill">{esc_text(rec)}</span></div>'
    )


def _swiss_pool(rec: SwissRecord) -> RawHtml:
    inner = join_html(_swiss_mu(m) for m in rec.matchups)
    return RawHtml(
        f'<div class="sc-swiss-pool">{_swiss_record_pill(rec.record)}'
        f'<div class="sc-swiss-list">{inner}</div></div>'
    )


def _swiss_pool_cluster(rec: SwissRecord) -> RawHtml:
    badges = join_html(_slot_badge(t, 28) for t in rec.teams)
    return RawHtml(
        f'<div class="sc-swiss-pool">{_swiss_record_pill(rec.record)}'
        '<div class="sc-swiss-cluster">'
        '<div class="sc-swiss-cluster-lbl">对阵待定</div>'
        f'<div class="sc-swiss-logos">{badges}</div></div></div>'
    )


def _record_has_known(rec: SwissRecord) -> bool:
    if any(t.known for t in rec.teams):
        return True
    return any(m.team1.known or m.team2.known or m.finished or m.live for m in rec.matchups)


def _swiss_active_cols(sw: SwissGroup | None) -> int:
    if sw is None:
        return 0
    count = 0
    for col in sw.columns:
        if not any(_record_has_known(r) for r in col.records):
            continue
        has_adv = any(r.kind == "advanced" and r.teams for r in col.records)
        has_elim = any(r.kind == "eliminated" and r.teams for r in col.records)
        has_pool = any(r.kind == "normal" and (r.matchups or r.teams) for r in col.records)
        if has_adv or has_elim or has_pool:
            count += 1
    return count


def _swiss_section(sw: SwissGroup) -> RawHtml:
    col_items: list[RawHtml] = []
    for i, col in enumerate(sw.columns):
        if not any(_record_has_known(r) for r in col.records):
            continue
        adv = [r for r in col.records if r.kind == "advanced" and r.teams]
        elim = [r for r in col.records if r.kind == "eliminated" and r.teams]
        pools = [r for r in col.records if r.kind == "normal" and (r.matchups or r.teams)]

        adv_html = join_html(_swiss_outcome_band(r) for r in adv)
        elim_html = join_html(_swiss_outcome_band(r) for r in elim)
        pool_parts: list[RawHtml] = []
        for pi, r in enumerate(pools):
            if pi > 0:
                pool_parts.append(RawHtml('<div class="sc-swiss-div"></div>'))
            pool_parts.append(_swiss_pool(r) if r.matchups else _swiss_pool_cluster(r))
        pool_html = join_html(pool_parts)

        if not (adv_html or elim_html or pool_html):
            continue

        adv_block = RawHtml(f'<div class="sc-swiss-adv-wrap">{adv_html}</div>') if adv_html else RawHtml("")
        elim_block = RawHtml(f'<div class="sc-swiss-elim-wrap">{elim_html}</div>') if elim_html else RawHtml("")
        body = RawHtml(
            f'<div class="sc-swiss-body">{adv_block}'
            f'<div class="sc-swiss-mid">{pool_html}</div>'
            f"{elim_block}</div>"
        )

        matchups = [mu for r in col.records for mu in r.matchups]
        if any(mu.live for mu in matchups):
            head_cls, head_txt = "sc-swiss-head sc-swiss-head-live", f"第 {i + 1} 轮 · 进行中"
        elif matchups and all(mu.finished for mu in matchups):
            head_cls, head_txt = "sc-swiss-head sc-swiss-head-fin", f"第 {i + 1} 轮 · 已结束"
        elif matchups and any(mu.start_unix for mu in matchups):
            head_cls, head_txt = "sc-swiss-head sc-swiss-head-up", f"第 {i + 1} 轮 · 即将开始"
        elif col.status == "active":
            head_cls, head_txt = "sc-swiss-head sc-swiss-head-live", f"第 {i + 1} 轮 · 进行中"
        elif col.status == "finished":
            head_cls, head_txt = "sc-swiss-head sc-swiss-head-fin", f"第 {i + 1} 轮"
        else:
            head_cls, head_txt = "sc-swiss-head", f"第 {i + 1} 轮"

        col_items.append(
            RawHtml(
                '<div class="sc-swiss-col">'
                f'<div class="{head_cls}">{head_txt}</div>'
                f"{body}</div>"
            )
        )

    if not col_items:
        return RawHtml("")

    en_sub = f"{sw.name} · 瑞士轮 Swiss Stage" if sw.name else "瑞士轮 Swiss Stage"
    return join_html(
        [
            section_header("小组赛", en_sub),
            RawHtml(f'<div class="sc-swiss-cols">{join_html(col_items)}</div>'),
        ]
    )


# ── Round-robin Group Standings fallback ────────────────────────────────────
def _group_section(groups: list[GroupStanding]) -> RawHtml:
    cards: list[RawHtml] = []
    for g in groups:
        header_cells = join_html(
            RawHtml(f'<span class="sc-rr-hcell">{esc_text(h)}</span>')
            for h in g.header[:5]
        )
        rows: list[RawHtml] = []
        for r in g.rows:
            name = str(r.get("name") or "")
            logo = r.get("logo_url") or r.get("logo")
            rank_str = str(r.get("rank", ""))
            badge = team_logo_img(logo, name, size=24, bg=DARK2, fg=CARD)
            vals = join_html(
                RawHtml(f'<span class="sc-rr-val">{esc_text(v)}</span>')
                for v in (r.get("cells") or [])[:5]
            )
            rows.append(
                RawHtml(
                    '<div class="sc-rr-row">'
                    f'<span class="sc-rr-rank">{esc_text(rank_str)}</span>'
                    f"{badge}"
                    f'<span class="sc-rr-name">{esc_text(name)}</span>'
                    f"{vrs_badge(name=name, size=11)}{vals}</div>"
                )
            )
        cards.append(
            RawHtml(
                '<div class="sc-rr-card">'
                '<div class="sc-rr-hdr">'
                f'<span class="sc-rr-title">{esc_text(g.name)}</span>'
                f"{header_cells}</div>"
                f"{join_html(rows)}</div>"
            )
        )
    return join_html(
        [
            section_header("小组赛", "Groups"),
            RawHtml(f'<div class="sc-rr-wrap">{join_html(cards)}</div>'),
        ]
    )


def _compute_event_schedule_min_width(
    sched: EventSchedule,
    live_br: list[Bracket],
    thirds: dict[int, BracketRound],
    group_br: list[Bracket],
) -> int:
    """Compute adaptive card ``min_width`` so wide brackets/GSL/Swiss never clip."""
    req_content = 0

    for b in live_br:
        t_round = thirds.get(id(b))
        t_live = t_round if t_round is not None and not t_round.is_pending() else None
        cols = _bracket_max_cols(b, third=t_live, group_like=False)
        if cols >= 3:
            req_content = max(req_content, cols * 212 + (cols - 1) * 16)

    if group_br:
        g_cols = max((_bracket_max_cols(g, group_like=True) for g in group_br), default=1)
        if len(group_br) >= 2 and g_cols == 2:
            req_content = max(req_content, 992)  # 1080px card for 2x2 GSL side-by-side panels
        elif len(group_br) >= 2 and g_cols == 1:
            req_content = max(req_content, 640)
        elif g_cols >= 3:
            req_content = max(req_content, g_cols * 212 + (g_cols - 1) * 16 + 46)

    s_cols = _swiss_active_cols(sched.swiss)
    if s_cols >= 5:
        req_content = max(req_content, s_cols * 224 + (s_cols - 1) * 14)
    elif s_cols == 4:
        req_content = max(req_content, 938)
    elif s_cols == 3:
        req_content = max(req_content, 700)

    if sched.groups and len(sched.groups) >= 2:
        req_content = max(req_content, 720)

    return max(_DEFAULT_MIN_WIDTH, min(_MAX_CARD_WIDTH, req_content + _CARD_H_PADDING))


def _partition_event_schedule(
    sched: EventSchedule,
) -> tuple[list[Bracket], list[Bracket], list[Bracket], dict[int, BracketRound]]:
    brackets, thirds = _adopt_third_place(sched.brackets)
    group_br = [b for b in brackets if _is_group_bracket(b)]
    main_br = [b for b in brackets if not _is_group_bracket(b)]
    live_br = [b for b in main_br if not b.is_pending()]
    pending_br = [b for b in main_br if b.is_pending()]
    return live_br, pending_br, group_br, thirds


def build_event_schedule_html(
    sched: EventSchedule,
    when_text: str,
    *,
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build HTML for a complete event schedule card (playoffs, GSL groups, Swiss)."""
    with ExitStack() as stack:
        if vrs is not None:
            stack.enter_context(vrs_scope(vrs))
        if logo_resolver is not None:
            stack.enter_context(logo_resolver_scope(logo_resolver))

        live_br, pending_br, group_br, thirds = _partition_event_schedule(sched)
        min_w = _compute_event_schedule_min_width(sched, live_br, thirds, group_br)

        ev_name = str(sched.name or "赛程")
        badge = team_logo_img(sched.logo_url, ev_name, size=62, bg=DARK, fg=CARD)
        meta_bits = [b for b in (sched.date_text, sched.location) if b]
        subtitle = " · ".join(meta_bits)

        right_bits: list[RawHtml] = []
        if sched.status:
            right_bits.append(status_pill(sched.status))
        if sched.prize:
            right_bits.append(RawHtml(f'<div class="sc-prize">{esc_text(sched.prize)}</div>'))
        header_right = join_html(right_bits) if right_bits else None

        sections: list[RawHtml] = []
        for b in live_br:
            sections.append(_bracket_section(b, thirds.get(id(b))))
        if group_br:
            sections.append(_group_stage_section(group_br))
        if sched.swiss is not None:
            sw_html = _swiss_section(sched.swiss)
            if sw_html:
                sections.append(sw_html)
        if sched.groups:
            sections.append(_group_section(sched.groups))
        for b in pending_br:
            sections.append(_bracket_section(b, thirds.get(id(b))))

        if sections:
            body = join_html(sections)
        else:
            body = RawHtml(
                '<div class="panel sc-empty">'
                '<div class="sc-empty-title">暂无可展示的赛程结构</div>'
                '<div class="sc-empty-sub">HLTV 尚未公布该赛事对阵树或瑞士轮分组</div>'
                "</div>"
            )

        return str(
            _card_shell(
                ev_name,
                body,
                subtitle=subtitle,
                footer_left="赛事赛程",
                when_text=str(when_text),
                min_width=min_w,
                extra_css=_EVENT_SCHED_CSS,
                header_badge=badge,
                header_right=header_right,
            )
        )


async def render_event_schedule_card(
    renderer: CardRenderer,
    sched: EventSchedule,
    when_text: str,
    *,
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the full event schedule card to PNG bytes via ``renderer``."""
    live_br, _pending_br, group_br, thirds = _partition_event_schedule(sched)
    min_w = _compute_event_schedule_min_width(sched, live_br, thirds, group_br)
    html = build_event_schedule_html(
        sched,
        when_text,
        vrs=vrs,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=min_w)


# ═══════════════════ 4. CS Major 瑞士轮赛段晋级表 ═══════════════════
def _ordered_major_buckets(
    by_rec: dict[str, list[MajorStageTeamRow]],
    canonical: tuple[str, ...],
) -> list[tuple[str, list[MajorStageTeamRow]]]:
    """Order Major Swiss record buckets canonically (3-0/3-1/3-2 or 2-3/1-3/0-3) plus extras."""
    ordered: list[tuple[str, list[MajorStageTeamRow]]] = []
    seen: set[str] = set()
    norm_to_raw: dict[str, list[str]] = {}
    for raw_key in by_rec:
        norm = raw_key.strip().replace(":", "-")
        norm_to_raw.setdefault(norm, []).append(raw_key)

    for target in canonical:
        for raw_key in norm_to_raw.get(target, []):
            rows = by_rec.get(raw_key)
            if rows:
                ordered.append((raw_key, rows))
                seen.add(raw_key)

    for raw_key, rows in by_rec.items():
        if raw_key not in seen and rows:
            ordered.append((raw_key, rows))
    return ordered


def _stage_recap_team_card(
    team: MajorStageTeamRow,
    *,
    advanced: bool,
    highlight: bool = False,
) -> RawHtml:
    tname = team.team_name or "TBD"
    badge = team_logo_img(team.logo_url, tname, size=30, bg=DARK2, fg=CARD)
    if not advanced:
        badge = RawHtml(f'<span class="sc-mj-logo-muted">{badge}</span>')

    stars = major_stars(majors.team_titles(tname), size=10) if advanced else RawHtml("")
    vrs_html = vrs_badge(name=tname, size=11, dim=not advanced)

    card_cls = "sc-mj-team"
    if highlight and advanced:
        card_cls += " sc-mj-team-adv-hi"
    elif highlight and not advanced:
        card_cls += " sc-mj-team-elim-hi"

    name_cls = "sc-mj-tname" if advanced else "sc-mj-tname sc-mj-tname-elim"
    meta_html = (
        RawHtml(f'<div class="sc-mj-tmeta">{vrs_html}{stars}</div>')
        if (vrs_html or stars)
        else RawHtml("")
    )
    return RawHtml(
        f'<div class="{card_cls}">'
        f"{badge}"
        '<div class="sc-mj-tinfo">'
        f'<div class="{name_cls}">{esc_text(tname)}</div>'
        f"{meta_html}</div></div>"
    )


def _stage_recap_bucket_row(
    record: str,
    teams: list[MajorStageTeamRow],
    *,
    advanced: bool,
) -> RawHtml:
    if not teams:
        return RawHtml("")
    norm = record.strip().replace(":", "-")
    is_extreme = norm in ("3-0", "0-3")

    if advanced:
        if norm == "3-0":
            rec_cls = "sc-mj-rec sc-mj-rec-adv-top"
        elif norm == "3-1":
            rec_cls = "sc-mj-rec sc-mj-rec-adv-mid"
        else:
            rec_cls = "sc-mj-rec sc-mj-rec-adv-low"
    else:
        if norm == "0-3":
            rec_cls = "sc-mj-rec sc-mj-rec-elim-top"
        elif norm == "1-3":
            rec_cls = "sc-mj-rec sc-mj-rec-elim-mid"
        else:
            rec_cls = "sc-mj-rec sc-mj-rec-elim-low"

    grid_cls = "sc-mj-grid-2" if len(teams) <= 2 else "sc-mj-grid-3"
    cards = join_html(
        _stage_recap_team_card(tm, advanced=advanced, highlight=is_extreme) for tm in teams
    )
    return RawHtml(
        '<div class="sc-mj-bucket">'
        f'<div class="{rec_cls}">{esc_text(record)}</div>'
        f'<div class="{grid_cls}">{cards}</div></div>'
    )


def build_major_stage_recap_html(
    recap: MajorStageRecapData,
    when_text: str,
    *,
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> str:
    """Build HTML for the CS Major Swiss stage qualified vs eliminated table card."""
    with ExitStack() as stack:
        if vrs is not None:
            stack.enter_context(vrs_scope(vrs))
        if logo_resolver is not None:
            stack.enter_context(logo_resolver_scope(logo_resolver))

        ev_name = str(recap.event_name or recap.raw_name or recap.event_id or "CS2 Major")
        stage_label = str(recap.stage_label or "Stage")
        next_stage_label = str(recap.next_stage_label or "晋级下一赛段")

        meta_parts = [p for p in (f"{stage_label} 赛段汇总", recap.date_text, recap.location) if p]
        subtitle = " · ".join(meta_parts)
        ev_badge = team_logo_img(recap.logo_url, ev_name, size=56, bg=ACCENT, fg=CARD)
        header_right = RawHtml(
            f'<span class="pill pill-accent sc-stage-pill">{esc_text(stage_label)} · 晋级赛况</span>'
        )

        adv_buckets = _ordered_major_buckets(recap.by_record("advanced"), _ADV_RECORD_ORDER)
        elim_buckets = _ordered_major_buckets(recap.by_record("eliminated"), _ELIM_RECORD_ORDER)

        adv_count = sum(len(rows) for _, rows in adv_buckets)
        elim_count = sum(len(rows) for _, rows in elim_buckets)
        adv_dist = " · ".join(f"{rec} ({len(rows)})" for rec, rows in adv_buckets)
        elim_dist = " · ".join(f"{rec} ({len(rows)})" for rec, rows in elim_buckets)

        summary_html = RawHtml(
            '<div class="grid-2">'
            '<div class="sc-mj-sum-card sc-mj-sum-adv">'
            '<div class="sc-mj-sum-top">'
            '<span class="sc-mj-sum-tag">Advanced · 晋级区</span>'
            f'<span class="sc-mj-sum-cnt">{adv_count} 支战队</span></div>'
            f'<div class="sc-mj-sum-main">{esc_text(next_stage_label)}</div>'
            f'<div class="sc-mj-sum-dist">{esc_text(adv_dist or "3-0 / 3-1 / 3-2")}</div>'
            "</div>"
            '<div class="sc-mj-sum-card sc-mj-sum-elim">'
            '<div class="sc-mj-sum-top">'
            '<span class="sc-mj-sum-tag">Eliminated · 淘汰区</span>'
            f'<span class="sc-mj-sum-cnt">{elim_count} 支战队</span></div>'
            f'<div class="sc-mj-sum-main">止步 {esc_text(stage_label)}</div>'
            f'<div class="sc-mj-sum-dist">{esc_text(elim_dist or "2-3 / 1-3 / 0-3")}</div>'
            "</div></div>"
        )

        notice_html = RawHtml("")
        if not recap.stage_completed and (
            recap.pending_slots > 0 or recap.unfinished_matchups > 0
        ):
            bits: list[str] = []
            if recap.unfinished_matchups > 0:
                bits.append(f"剩余 {recap.unfinished_matchups} 场未完赛")
            if recap.pending_slots > 0:
                bits.append(f"尚余 {recap.pending_slots} 个待定席位")
            notice_html = RawHtml(
                f'<div class="sc-mj-notice">赛段进行中（{esc_text("，".join(bits))}）</div>'
            )

        adv_rows = join_html(
            _stage_recap_bucket_row(rec, rows, advanced=True) for rec, rows in adv_buckets
        ) or RawHtml('<div class="sc-mj-empty">暂无晋级战队</div>')

        elim_rows = join_html(
            _stage_recap_bucket_row(rec, rows, advanced=False) for rec, rows in elim_buckets
        ) or RawHtml('<div class="sc-mj-empty">暂无出局战队</div>')

        adv_section = RawHtml(
            '<div class="sc-mj-sec">'
            '<div class="sc-mj-sec-hdr">'
            '<div class="sc-mj-sec-left">'
            '<span class="sc-mj-dot sc-mj-dot-adv"></span>'
            '<span class="sc-mj-sec-cn">晋级名单</span>'
            '<span class="sc-mj-sec-en">Advanced</span></div>'
            f'<span class="pill pill-good">{esc_text(next_stage_label)}</span></div>'
            f'<div class="panel sc-mj-panel">{adv_rows}</div></div>'
        )

        elim_section = RawHtml(
            '<div class="sc-mj-sec">'
            '<div class="sc-mj-sec-hdr">'
            '<div class="sc-mj-sec-left">'
            '<span class="sc-mj-dot sc-mj-dot-elim"></span>'
            '<span class="sc-mj-sec-cn">出局名单</span>'
            '<span class="sc-mj-sec-en">Eliminated</span></div>'
            f'<span class="pill pill-bad">止步 {esc_text(stage_label)}</span></div>'
            f'<div class="panel sc-mj-panel">{elim_rows}</div></div>'
        )

        footer_right = (
            RawHtml(f'<span class="accent-strong sc-ftr-url">{esc_text(recap.event_url)}</span>')
            if recap.event_url
            else None
        )
        body = join_html([summary_html, notice_html, adv_section, elim_section])
        return str(
            _card_shell(
                ev_name,
                body,
                subtitle=subtitle,
                footer_left="CS2 Major 瑞士轮赛段汇总",
                when_text=str(when_text),
                min_width=_DEFAULT_MIN_WIDTH,
                extra_css=_MAJOR_STAGE_CSS,
                header_badge=ev_badge,
                header_right=header_right,
                footer_right=footer_right,
                pad="38px 40px 32px",
            )
        )


async def render_major_stage_recap_card(
    renderer: CardRenderer,
    recap: MajorStageRecapData,
    when_text: str,
    *,
    vrs: dict[str, int] | None = None,
    logo_resolver: LogoResolver | None = None,
) -> bytes:
    """Render the CS Major Swiss stage recap card to PNG bytes via ``renderer``."""
    html = build_major_stage_recap_html(
        recap,
        when_text,
        vrs=vrs,
        logo_resolver=logo_resolver,
    )
    return await renderer.render(html, min_width=_DEFAULT_MIN_WIDTH)


__all__ = [
    "build_event_schedule_html",
    "build_events_html",
    "build_major_stage_recap_html",
    "build_schedule_html",
    "render_event_schedule_card",
    "render_events_card",
    "render_major_stage_recap_card",
    "render_schedule_card",
]
