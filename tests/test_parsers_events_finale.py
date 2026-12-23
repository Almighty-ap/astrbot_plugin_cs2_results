"""HLTV 赛事赛程（events.py）与赛事收官 / Major 瑞士轮赛况（finale.py）单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.domain.errors import ParseError
from core.domain.models import EventSummary
from core.parsers import events, finale


def _escape_attr(data: dict) -> str:
    return json.dumps(data).replace('"', "&quot;")


def _swiss_team_nodes(prefix: str, count: int) -> str:
    return "".join(
        f'<div class="swiss-visual-team">'
        f'<img class="swiss-visual-team-logo" title="{prefix}{i}" '
        f'src="https://img-cdn.hltv.org/teamlogo/{prefix}{i}.png">'
        f"</div>"
        for i in range(1, count + 1)
    )


# ————————————————————————— Fixtures 测试 —————————————————————————


def test_events_normal_fixture_whitelist_and_events(fixtures_dir: Path) -> None:
    html = (fixtures_dir / "events_normal.html").read_text(encoding="utf-8")

    wl = events.parse_whitelist(html)
    assert [e.event_id for e in wl] == ["9001", "9002"]
    assert wl[0].name == "Featured Cup"
    assert wl[0].slug == "featured-cup"
    assert wl[0].featured is True

    assert wl[1].name == "Major 2026"
    assert wl[1].slug == "major-2026"
    assert wl[1].featured is False
    assert wl[1].location == "Shanghai, China"
    assert wl[1].date_text == "Jul 21st - Jul 26th"
    assert wl[1].start_unix == 1784563200000
    assert wl[1].end_unix == 1784995200000
    assert wl[1].prize == "$1,000,000"
    assert wl[1].teams == "16"

    assert events.featured_event_ids(html) == {"9001"}

    evs = events.parse_events(html)
    assert len(evs) == 1
    assert evs[0].id == "9002"
    assert len(events.parse_events(html, now_ms=1783000000000, window_days=90)) == 1
    assert events.parse_events(html, now_ms=1790000000000, window_days=90) == []


def test_cloudflare_challenge_raises_parse_error(fixtures_dir: Path) -> None:
    cf_html = (fixtures_dir / "cloudflare_challenge.html").read_text(encoding="utf-8")
    cf_tree = events.to_tree(cf_html)

    for payload in (cf_html, cf_tree):
        for call in (
            lambda p=payload: events.parse_whitelist(p),
            lambda p=payload: events.parse_events(p),
            lambda p=payload: events.featured_event_ids(p),
            lambda p=payload: events.parse_event_schedule(p, "9001", set()),
            lambda p=payload: finale.parse_event_finale(p, event_id="9001"),
            lambda p=payload: finale.parse_major_stage_recap(p, event_id="9001"),
        ):
            with pytest.raises(ParseError) as exc_info:
                call()
            assert exc_info.value.code == "cloudflare_blocked"


def test_fields_missing_fixture_graceful_parsing(fixtures_dir: Path) -> None:
    html = (fixtures_dir / "fields_missing.html").read_text(encoding="utf-8")

    evs = events.parse_events(html)
    assert len(evs) == 1
    assert evs[0].event_id == "9010"
    assert evs[0].name == "Minimal Event"
    assert evs[0].slug == "minimal-event"
    assert evs[0].start_unix == 0
    assert evs[0].teams == ""

    wl = events.parse_whitelist(html)
    assert len(wl) == 1 and wl[0].event_id == "9010"


def test_whitelist_merges_featured_and_big_event_skipping_flags() -> None:
    html = """
    <html><body>
      <section id="FEATURED">
        <a href="/events/9100/iem-cologne-2026?tab=info">
          <img class="flag" title="Germany" src="/img/static/flags/30x20/DE.gif">
          <img class="featured-logo" title="IEM Cologne 2026" src="https://img-cdn.hltv.org/eventlogo/9100.png">
        </a>
      </section>
      <a class="big-event" href="/events/9100/iem-cologne-2026">
        <span class="big-event-name">IEM Cologne 2026</span>
        <span class="big-event-location">Cologne, Germany</span>
        <table class="additional-info">
          <tr>
            <td class="col-value col-date">
              Aug 1st - Aug 10th
              <span data-unix="1785542400000"></span>
              <span data-unix="1786320000000"></span>
            </td>
            <td class="col-value">$1,000,000</td>
            <td class="col-value">24</td>
          </tr>
        </table>
      </a>
    </body></html>
    """
    wl = events.parse_whitelist(html)
    assert len(wl) == 1
    ev = wl[0]
    assert ev.event_id == "9100"
    assert ev.name == "IEM Cologne 2026"
    assert ev.slug == "iem-cologne-2026"
    assert ev.featured is True
    assert ev.prize == "$1,000,000"
    assert ev.teams == "24"
    assert ev.logo_url == "https://img-cdn.hltv.org/eventlogo/9100.png"


# ————————————————————————— Major 识别与合并测试 —————————————————————————


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("CCT Major", "cct-major"),
        ("CCT Season 2 Europe Major", "cct-season-2-europe-major"),
        ("ESL Major Series", "esl-major-series"),
        ("ESL Major Series One Katowice", "esl-major-series-one-katowice"),
        ("FireMajor", "firemajor"),
        ("FireMajor 2025", "firemajor-2025"),
        ("Random Org Major 2026", "random-org-major-2026"),
        ("BLAST.tv Austin Major 2025 Europe RMR", "blasttv-austin-major-2025-europe-rmr"),
        ("PGL Major Copenhagen 2024 Closed Qualifier", "pgl-major-copenhagen-2024-closed-qualifier"),
        ("PGL Major Copenhagen 2024 Showmatch", "pgl-major-copenhagen-2024-showmatch"),
        ("ESL Impact League Major", "esl-impact-league-major"),
        ("IEM Cologne 2026", "iem-cologne-2026"),
    ],
)
def test_major_detection_rejects_non_valve_events(name: str, slug: str) -> None:
    assert events.parse_major_stage_info(name, slug) is None
    assert events.major_base_key(name, slug) is None


def test_major_base_key_unified_across_name_slug_punctuation_and_diacritics() -> None:
    from_name = events.parse_major_stage_info("BLAST.tv Austin Major 2025 Stage 1")
    from_slug = events.parse_major_stage_info("", "blasttv-austin-major-2025-stage-2")
    from_short = events.parse_major_stage_info("Stage 2", "blasttv-austin-major-2025-stage-2")

    assert from_name is not None and from_slug is not None and from_short is not None
    assert (
        from_name["base_key"]
        == from_slug["base_key"]
        == from_short["base_key"]
        == "blasttv austin major 2025"
    )
    assert from_short["stage_order"] == 2
    assert from_short["is_preliminary"] is True

    krakow_name = events.parse_major_stage_info("PGL Major Kraków 2017")
    krakow_slug = events.parse_major_stage_info("", "pgl-major-krakow-2017")
    assert krakow_name is not None and krakow_slug is not None
    assert krakow_name["base_key"] == krakow_slug["base_key"] == "pgl major krakow 2017"


@pytest.mark.parametrize(
    ("title", "expected_base", "expected_order", "expected_prelim", "expected_label"),
    [
        ("BLAST.tv Austin Major 2025 (Stage 1)", "BLAST.tv Austin Major 2025", 1, True, "Stage 1"),
        (
            "PGL Major Copenhagen 2024 (Opening Stage)",
            "PGL Major Copenhagen 2024",
            1,
            True,
            "Opening Stage",
        ),
        (
            "PGL Major Singapore 2026 (Stage 3 & Playoffs)",
            "PGL Major Singapore 2026",
            4,
            False,
            "Stage 3 & Playoffs",
        ),
        ("IEM Cologne Major 2026 (Playoffs)", "IEM Cologne Major 2026", 4, False, "Playoffs"),
        (
            "StarLadder Budapest Major 2025 [Stage 2]",
            "StarLadder Budapest Major 2025",
            2,
            True,
            "Stage 2",
        ),
    ],
)
def test_major_parenthesized_stage_suffixes(
    title: str,
    expected_base: str,
    expected_order: int,
    expected_prelim: bool,
    expected_label: str,
) -> None:
    info = events.parse_major_stage_info(title)
    assert info is not None
    assert info["base_name"] == expected_base
    assert info["stage_order"] == expected_order
    assert info["is_preliminary"] is expected_prelim
    assert info["stage_label"] == expected_label


def test_merge_major_events_team_count_and_full_date_span() -> None:
    s1 = EventSummary(
        event_id="8001",
        name="BLAST.tv Austin Major 2025 (Stage 1)",
        slug="blasttv-austin-major-2025-stage-1",
        start_unix=1748908800000,
        end_unix=1749168000000,
        date_text="Jun 3rd - 6th 2025",
        teams="16",
        prize="",
        location="Austin, USA",
        featured=True,
    )
    s2 = EventSummary(
        event_id="8002",
        name="BLAST.tv Austin Major 2025 Stage 2",
        slug="blasttv-austin-major-2025-stage-2",
        start_unix=1749254400000,
        end_unix=1749513600000,
        date_text="Jun 7th - 10th 2025",
        teams="16",
        location="Austin, USA",
    )
    s3 = EventSummary(
        event_id="8003",
        name="BLAST.tv Austin Major 2025 Stage 3",
        slug="blasttv-austin-major-2025-stage-3",
        start_unix=1749686400000,
        end_unix=1749945600000,
        date_text="Jun 12th - 15th 2025",
        teams="16",
        location="Austin, USA",
    )
    playoffs = EventSummary(
        event_id="8004",
        name="BLAST.tv Austin Major 2025 Playoffs",
        slug="blasttv-austin-major-2025",
        start_unix=1750291200000,
        end_unix=1750550400000,
        date_text="Jun 19th - 22nd 2025",
        teams="8",
        prize="$1,250,000",
        location="Austin, USA",
    )
    non_major = EventSummary(
        event_id="9999",
        name="CCT Major",
        slug="cct-major",
        start_unix=1750000000000,
        end_unix=1750100000000,
        date_text="Jun 15th - Jun 16th",
        teams="16",
        prize="$50,000",
    )

    merged = events.merge_major_events([s1, s2, s3, playoffs, non_major])
    assert len(merged) == 2
    mj = merged[0]
    assert mj.event_id == "8004"
    assert mj.name == "BLAST.tv Austin Major 2025"
    assert mj.teams == "32"
    assert mj.date_text == "Jun 3rd - Jun 22nd 2025"
    assert mj.start_unix == s1.start_unix
    assert mj.end_unix == playoffs.end_unix
    assert mj.prize == "$1,250,000"
    assert mj.featured is True
    assert merged[1].event_id == "9999"

    # 跨月简写日期合并与 2-stage 24 队合并
    m2 = events.merge_major_events(
        [
            EventSummary("7001", "Perfect World Shanghai Major 2024 Opening Stage", "", 100, 200, "Nov 30th - Dec 3rd", "16"),
            EventSummary("7002", "Perfect World Shanghai Major 2024 Elimination Stage", "", 300, 400, "Dec 5th - 8th", "16"),
            EventSummary("7003", "Perfect World Shanghai Major 2024 Playoffs", "", 500, 900, "Dec 12th - 15th", "8", "$1,250,000"),
        ]
    )
    assert len(m2) == 1
    assert m2[0].teams == "24"
    assert m2[0].date_text == "Nov 30th - Dec 15th"


# ————————————————————————— 赛程 / 独立瑞士轮队标 / 现代 Bracket 测试 —————————————————————————


def test_standalone_swiss_cluster_logos_upgraded_without_brackets() -> None:
    popup = _escape_attr(
        {
            "team1": {
                "type": "SlotTeam.Known",
                "team": {
                    "id": 7532,
                    "name": "BIG",
                    "teamLogo": {
                        "dayLogoURL": "https://img-cdn.hltv.org/teamlogo/big_day_invert.svg",
                        "nightLogoURL": "https://img-cdn.hltv.org/teamlogo/big_night_white.svg",
                    },
                },
            },
            "team2": {"type": "SlotTeam.Known", "team": {"id": 999, "name": "EYEBALLERS"}},
            "match": {"matchId": 55501, "matchPageURL": "/matches/55501/big-vs-eye", "numberOfMaps": 3},
            "score": {"team1Score": 2, "team2Score": 0},
        }
    )
    html = f"""
    <html><body>
      <h1 class="event-hub-title">BLAST.tv Austin Major 2025 Stage 1</h1>
      <div class="team-box">
        <div class="team-name"><a href="/team/999/eyeballers">EYEBALLERS</a></div>
        <img class="logo day-only" title="EYEBALLERS" src="https://img-cdn.hltv.org/teamlogo/eye_day.svg">
        <img class="logo night-only" title="EYEBALLERS" src="https://img-cdn.hltv.org/teamlogo/eye_night.svg">
      </div>
      <div class="swiss-visual-container">
        <div class="swiss-visual-column finished">
          <div class="swiss-visual-matchups-wrapper">
            <div class="swiss-visual-matchups-title">0:0</div>
            <div class="swiss-visual-matchup" data-match-details-popup-json="{popup}">
              <div class="swiss-visual-team"><img class="swiss-visual-team-logo" title="BIG" src="https://img-cdn.hltv.org/teamlogo/big_white.svg"></div>
              <div class="swiss-visual-team"><img class="swiss-visual-team-logo" title="EYEBALLERS" src="https://img-cdn.hltv.org/teamlogo/eye_white.svg"></div>
            </div>
          </div>
        </div>
        <div class="swiss-visual-column finished">
          <div class="swiss-visual-matchups-wrapper advanced">
            <div class="swiss-visual-matchups-title">3:0</div>
            <div class="swiss-matchups-team-wrapper">
              <div class="swiss-visual-team"><img class="swiss-visual-team-logo" title="BIG" src="https://img-cdn.hltv.org/teamlogo/big_white.svg"></div>
              <div class="swiss-visual-team"><img class="swiss-visual-team-logo" title="EYEBALLERS" src="https://img-cdn.hltv.org/teamlogo/eye_white.svg"></div>
            </div>
          </div>
        </div>
      </div>
    </body></html>
    """
    sched = events.parse_event_schedule(html, "8001", set())
    assert sched.brackets == []
    assert sched.swiss is not None
    adv_teams = sched.swiss.columns[1].records[0].teams
    assert adv_teams[0].logo_url == "https://img-cdn.hltv.org/teamlogo/big_day_invert.svg"
    assert adv_teams[1].logo_url == "https://img-cdn.hltv.org/teamlogo/eye_day.svg"


def test_modern_bracket_json_gsl_and_matches_tree_enrichment() -> None:
    se_json = _escape_attr(
        {
            "type": "Bracket.SingleElimination",
            "name": "Playoffs",
            "rounds": [
                {
                    "roundName": {"name": "Quarter-finals", "shortName": "QF"},
                    "slot1": {
                        "slotId": {"id": "Quarterfinals1"},
                        "matchup": {
                            "team1": {"type": "SlotTeam.Known", "team": {"id": 1, "name": "Vitality"}},
                            "team2": {"type": "SlotTeam.Known", "team": {"id": 2, "name": "Spirit"}},
                            "match": {"matchId": 1001, "numberOfMaps": 3},
                            "score": {"team1Score": 2, "team2Score": 1},
                        },
                    },
                    "slot2": {
                        "slotId": {"id": "Quarterfinals2"},
                        "matchup": {
                            "team1": {"type": "SlotTeam.Known", "team": {"id": 3, "name": "FaZe"}},
                            "team2": {"type": "SlotTeam.Known", "team": {"id": 4, "name": "NAVI"}},
                            "match": {"matchId": 1002, "numberOfMaps": 3},
                            "score": {"team1Score": 1, "team2Score": 0},
                        },
                    },
                },
                {
                    "roundName": {"name": "Grand Final"},
                    "slot1": {
                        "matchup": {
                            "team1": {"type": "SlotTeam.Known", "team": {"name": "Vitality"}},
                            "team2": {"type": "SlotTeam.Known", "team": {"name": "FaZe"}},
                        }
                    },
                },
            ],
        }
    )
    gsl_json = _escape_attr(
        {
            "type": "Bracket.DoubleElimination4",
            "name": "Group A",
            "openingMatches": {
                "roundName": {"name": "Opening round"},
                "slot1": {
                    "matchup": {
                        "team1": {"name": "MOUZ"},
                        "team2": {"name": "G2"},
                        "match": {"matchId": 2001, "numberOfMaps": 3},
                        "score": {"team1Score": 2, "team2Score": 0},
                    }
                },
            },
            "eliminationMatch": {
                "roundName": {"name": "Elimination match"},
                "slot1": {
                    "matchup": {
                        "team1": {"name": "G2"},
                        "team2": {"name": "Astralis"},
                        "match": {"matchId": 2002, "numberOfMaps": 3},
                    }
                },
            },
            "deciderMatch": {
                "roundName": {"name": "Decider match"},
                "slot1": {
                    "matchup": {
                        "team1": {"description": "Winner of Elim"},
                        "team2": {"description": "Loser of Winners"},
                    }
                },
            },
        }
    )
    overview_html = (
        '<h1 class="event-hub-title">IEM Cologne 2026</h1>'
        f'<div class="slotted-bracket-placeholder" data-slotted-bracket-json="{se_json}"></div>'
        f'<div class="slotted-bracket-placeholder" data-slotted-bracket-json="{gsl_json}"></div>'
    )
    matches_html = (
        '<div class="match"><a href="/matches/1099/v-f"></a><div data-event-id="9100"></div>'
        '<div class="match-time" data-unix="1790000000000"></div>'
        '<div class="match-meta">bo5</div><div class="match-stage">Grand Final</div>'
        '<div class="match-teamname">Vitality</div><div class="match-teamname">FaZe</div></div>'
    )

    sched = events.parse_event_schedule(
        overview_html,
        "9100",
        {"1002"},
        matches_tree=events.to_tree(matches_html),
    )
    assert len(sched.brackets) == 2
    se, de = sched.brackets
    assert se.kind == "single" and se.upper[0].name == "八强赛"
    assert se.upper[0].matchups[0].finished is True and se.upper[0].matchups[0].winner == "team1"
    assert se.upper[0].matchups[1].live is True and se.upper[0].matchups[1].finished is False
    # matches_tree 回填总决赛开赛时间与 BO5
    gf_mu = se.upper[1].matchups[0]
    assert gf_mu.start_unix == 1790000000000 and gf_mu.best_of == 5
    # GSL 双败小组赛三层结构齐全
    assert de.kind == "double" and len(de.upper) == 1 and len(de.lower) == 1 and len(de.finals) == 1


# ————————————————————————— Event Finale 回归测试 —————————————————————————


def test_finale_spot_prize_major_base_key_punctuation_match() -> None:
    html = """
    <html><head><link rel="canonical" href="https://www.hltv.org/events/8001/blasttv-austin-major-2025-stage-1"></head>
    <body>
      <h1 class="event-hub-title">BLAST.tv Austin Major 2025 Stage 1</h1>
      <div class="event-hub-indicator event-ended">Finished</div>
      <div class="placements">
        <div class="placement">
          <div>1-2nd</div>
          <div class="team"><a href="/team/9565/vitality">Vitality</a></div>
          <div class="prize spot-prizes">
            <a href="/events/8002/blasttv-austin-major-2025-stage-2">Stage 2</a>
          </div>
        </div>
      </div>
    </body></html>
    """
    data = finale.parse_event_finale(html)
    assert data.is_preliminary_stage is True
    assert data.stage_group is not None and data.stage_group.is_major is True
    assert data.stage_group.base_key == "blasttv austin major 2025"
    assert any(st.event_id == "8002" for st in data.stage_group.sibling_stages)


def test_finale_linked_events_does_not_suppress_independent_events_and_ignores_flags() -> None:
    html = """
    <html><head><link rel="canonical" href="https://www.hltv.org/events/7100/blast-premier-spring-groups-2025"></head>
    <body>
      <h1 class="event-hub-title">BLAST Premier Spring Groups 2025</h1>
      <div class="event-hub-indicator event-ended">Finished</div>
      <div class="linked-events-container">
        <a class="linked-event" href="/events/7101/blast-premier-spring-final-2025">
          <img class="flag" title="Denmark" src="/img/static/flags/30x20/DK.gif">
          <img class="logo" title="BLAST Premier Spring Final 2025" src="https://img-cdn.hltv.org/eventlogo/7101.png">
          <div class="linked-event-title">Spring Final</div>
          <div class="linked-event-info"><span data-unix="1750000000000">Jun 15th</span></div>
        </a>
        <a class="linked-event" href="/events/7102/blast-premier-spring-groups-2025-showmatch">
          <img class="flag" title="Denmark" src="/img/static/flags/30x20/DK.gif">
          <div class="linked-event-title">Showmatch</div>
        </a>
        <a class="linked-event" href="/events/7103/esl-impact-league-season-7">
          <img class="logo" title="ESL Impact League Season 7" src="https://img-cdn.hltv.org/eventlogo/7103.png">
          <div class="linked-event-title">ESL Impact</div>
        </a>
        <a class="linked-event" href="/events/7104/blast-premier-spring-groups-2025-fe">
          <img class="logo" title="BLAST Premier Spring Groups 2025 Fe" src="https://img-cdn.hltv.org/eventlogo/7104.png">
          <div class="linked-event-title">Fe</div>
        </a>
      </div>
      <div class="placements">
        <div class="placement">
          <div>1st</div>
          <div class="team"><a href="/team/9565/vitality">Vitality</a></div>
          <div class="prize">$50,000</div>
        </div>
      </div>
    </body></html>
    """
    data = finale.parse_event_finale(html)
    assert data.is_preliminary_stage is False
    assert data.champion is not None and data.champion.team_name == "Vitality"
    assert data.stage_group is not None and data.stage_group.sibling_stages == []

    # .flag img[title] 必须被忽略
    by_id = {le.event_id: le for le in data.linked_events}
    assert by_id["7101"].full_name == "BLAST Premier Spring Final 2025"
    assert by_id["7102"].full_name == "Showmatch"


def test_finale_linked_events_groups_genuine_play_in_substage() -> None:
    html = """
    <html><head><link rel="canonical" href="https://www.hltv.org/events/7200/iem-cologne-2026-play-in"></head>
    <body>
      <h1 class="event-hub-title">IEM Cologne 2026 Play-In</h1>
      <div class="linked-events-container">
        <a class="linked-event" href="/events/7201/iem-cologne-2026">
          <img class="flag" title="Germany" src="/img/static/flags/30x20/DE.gif">
          <img class="logo" title="IEM Cologne 2026" src="https://img-cdn.hltv.org/eventlogo/7201.png">
          <div class="linked-event-title">Main Event</div>
        </a>
      </div>
    </body></html>
    """
    data = finale.parse_event_finale(html)
    assert data.is_preliminary_stage is True
    assert data.skip_reason == "grouped_preliminary_stage"
    assert data.stage_group is not None and data.stage_group.final_event_id == "7201"


@pytest.mark.parametrize(
    "title",
    [
        "Regional Finals Closed Qualifier",
        "World Final Play-In",
        "BLAST Premier World Final 2024 Play-In",
        "CCT Global Finals Open Qualifier",
    ],
)
def test_finale_prelim_label_beats_final_label_precedence(title: str) -> None:
    html = f"""
    <html><body>
      <h1 class="event-hub-title">{title}</h1>
      <div class="event-hub-indicator event-ended">Finished</div>
      <div class="placements">
        <div class="placement">
          <div>1st</div>
          <div class="team"><a href="/team/1/team-a">Team A</a></div>
          <div class="prize">$5,000</div>
        </div>
      </div>
    </body></html>
    """
    data = finale.parse_event_finale(html, event_id="7300")
    assert data.is_preliminary_stage is True
    assert data.champion is None


def test_finale_evp_single_dedup_mvp_rating_21_and_club_share_prize() -> None:
    html = """
    <html><body>
      <h1 class="event-hub-title">ESL Pro League Season 21</h1>
      <div class="event-hub-indicator event-ended">Finished</div>
      <div class="placements">
        <div class="placement">
          <div>1st</div>
          <div class="team"><a href="/team/9565/vitality">Vitality</a></div>
          <div class="prize club-share">$150,000</div>
          <div class="prize spot-prizes"><a href="/events/9999/ewc-2025">EWC 2025</a></div>
        </div>
        <div class="placement">
          <div>2nd</div>
          <div class="team"><a href="/team/4494/mouz">MOUZ</a></div>
          <div class="prize club-share">$75,000</div>
        </div>
      </div>
      <div class="standard-box mvp">
        <div class="player-name"><a href="/player/11893/zywoo">Mathieu 'ZywOo' Herbaut</a></div>
        <div class="mvp-text">Rating 2.1: 1.38</div>
      </div>
      <div class="standard-box evp">
        <div class="evp-wrapper">
          <a href="/player/11893/zywoo">
            <div class="evp-name-top">ZywOo</div>
            <div class="evp-rating-number">1.38</div>
          </a>
        </div>
        <div class="evp-wrapper">
          <a href="/player/21167/donk">
            <div class="evp-name-top">donk</div>
            <div class="evp-rating-number">1.31</div>
          </a>
        </div>
      </div>
    </body></html>
    """
    data = finale.parse_event_finale(html, event_id="7400")
    assert data.is_preliminary_stage is False
    assert data.skip_reason == ""
    assert data.champion is not None
    assert data.champion.team_name == "Vitality"
    assert data.champion.prize == "$150,000"

    assert data.mvp is not None
    assert data.mvp.rating == 1.38
    assert data.mvp.rating_label == "Rating 2.1"
    assert data.mvp.role == "MVP"

    # EVP 每人仅出现一次，且完整保留 player_id 与 player_url
    assert data.team_of_the_event_source == "evp"
    assert len(data.team_of_the_event) == 2
    assert data.team_of_the_event[0].nick == "ZywOo"
    assert data.team_of_the_event[0].player_id == "11893"
    assert data.team_of_the_event[0].player_url == "https://www.hltv.org/player/11893/zywoo"
    assert data.team_of_the_event[1].nick == "donk"
    assert data.team_of_the_event[1].player_id == "21167"
    assert finale.needs_stats_fetch(data) is True


def test_finale_true_spot_prize_only_feeder_stage_still_skipped() -> None:
    html = """
    <html><body>
      <h1 class="event-hub-title">Regional Cup</h1>
      <div class="event-hub-indicator event-ended">Finished</div>
      <div class="placements">
        <div class="placement">
          <div>1st</div>
          <div class="team"><a href="/team/1/team-a">Team A</a></div>
          <div class="prize spot-prizes"><a href="/events/9000/main-event">Main Event</a></div>
        </div>
      </div>
    </body></html>
    """
    data = finale.parse_event_finale(html, event_id="7450")
    assert data.champion is None
    assert data.is_preliminary_stage is True
    assert data.skip_reason == "spot_prize_feeder_stage"


def test_finale_bracket_champion_fallback_respects_live_ids_and_grand_final_only() -> None:
    de_live = {
        "type": "Bracket.DoubleElimination8",
        "name": "Playoffs",
        "lowerFinal": {
            "roundName": {"name": "Lower final"},
            "slot1": {
                "matchup": {
                    "team1": {"name": "FaZe"},
                    "team2": {"name": "MOUZ"},
                    "match": {"matchId": 8801, "numberOfMaps": 3},
                    "score": {"team1Score": 2, "team2Score": 0},
                }
            },
        },
        "grandFinal": {
            "roundName": {"name": "Grand final"},
            "slot1": {
                "matchup": {
                    "team1": {"name": "Vitality"},
                    "team2": {"name": "FaZe"},
                    "match": {"matchId": 8802, "numberOfMaps": 5},
                    "score": {"team1Score": 1, "team2Score": 0},
                }
            },
        },
    }
    html_live = (
        '<h1 class="event-hub-title">IEM Dallas 2026</h1>'
        f'<div class="slotted-bracket-placeholder" data-slotted-bracket-json="{_escape_attr(de_live)}"></div>'
    )
    # live_ids 命中时绝不将 1-0 领先方或 Lower Final 胜者加冕冠军
    assert finale.parse_event_finale(html_live, event_id="7500", live_ids={"8802"}).champion is None
    # 即使未传 live_ids，BO5 1-0 也未达到胜场门槛，绝不误判冠军
    assert finale.parse_event_finale(html_live, event_id="7500").champion is None

    # 当 Grand Final 真正 3-1 完赛且非 live 时正确兜底冠军
    de_done = json.loads(json.dumps(de_live))
    de_done["grandFinal"]["slot1"]["matchup"]["score"] = {"team1Score": 3, "team2Score": 1}
    html_done = (
        '<h1 class="event-hub-title">IEM Dallas 2026</h1>'
        '<div class="event-hub-indicator event-ended">Finished</div>'
        f'<div class="slotted-bracket-placeholder" data-slotted-bracket-json="{_escape_attr(de_done)}"></div>'
    )
    res = finale.parse_event_finale(html_done, event_id="7500", live_ids=set())
    assert res.champion is not None and res.champion.team_name == "Vitality"


def test_merge_stage_participants_deduplicates_teams_and_players() -> None:
    base_html = """
    <html><body>
      <h1 class="event-hub-title">BLAST.tv Austin Major 2025 Playoffs</h1>
      <div class="team-box">
        <div class="team-name"><a href="/team/9565/vitality">Vitality</a></div>
        <div class="lineup-box"><a href="/player/11893/zywoo">ZywOo</a></div>
      </div>
    </body></html>
    """
    stage1_html = """
    <html><body>
      <div class="team-box">
        <div class="team-name"><a href="/team/9565/vitality">Vitality</a></div>
        <div class="lineup-box"><a href="/player/11893/zywoo">ZywOo</a></div>
      </div>
      <div class="team-box">
        <div class="team-name"><a href="/team/4991/fnatic">fnatic</a></div>
        <div class="lineup-box"><a href="/player/7528/krimz">KRIMZ</a></div>
      </div>
    </body></html>
    """
    parsed = finale.parse_event_finale(base_html, event_id="8004")
    merged = finale.merge_stage_participants(parsed, [stage1_html])
    assert [t.name for t in merged.teams] == ["Vitality", "fnatic"]
    assert merged.player_ids == ["11893", "7528"]


# ————————————————————————— Major 瑞士轮赛段赛况回归测试 —————————————————————————


def test_major_stage_recap_rejects_unfinished_00_and_live_10_with_nested_22() -> None:
    mu_00 = _escape_attr(
        {"match": {"matchId": 9101, "numberOfMaps": 3}, "score": {"team1Score": 0, "team2Score": 0}}
    )
    mu_10 = _escape_attr(
        {"match": {"matchId": 9102, "numberOfMaps": 3}, "score": {"team1Score": 1, "team2Score": 0}}
    )
    mu_done = _escape_attr(
        {"match": {"matchId": 9103, "numberOfMaps": 3}, "score": {"team1Score": 2, "team2Score": 1}}
    )
    html = f"""
    <html><body>
      <h1 class="event-hub-title">BLAST.tv Austin Major 2025 Stage 1</h1>
      <div class="swiss-visual-container">
        <div class="swiss-visual-column active">
          <div class="swiss-visual-matchups-wrapper">
            <div class="title-box"><div class="swiss-visual-matchups-title">2:2</div></div>
            <div class="swiss-visual-matchup" data-match-details-popup-json="{mu_00}"></div>
            <div class="swiss-visual-matchup" data-match-details-popup-json="{mu_10}"></div>
            <div class="swiss-visual-matchup" data-match-details-popup-json="{mu_done}"></div>
          </div>
        </div>
        <div class="swiss-visual-column">
          <div class="swiss-visual-matchups-wrapper advanced">
            <div class="swiss-visual-matchups-title">3:0</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("A", 2)}</div>
            <div class="swiss-visual-matchups-title">3:1</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("B", 3)}</div>
            <div class="swiss-visual-matchups-title">3:2</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("C", 3)}</div>
          </div>
          <div class="swiss-visual-matchups-wrapper eliminated">
            <div class="swiss-visual-matchups-title">2:3</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("D", 3)}</div>
            <div class="swiss-visual-matchups-title">1:3</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("E", 3)}</div>
            <div class="swiss-visual-matchups-title">0:3</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("F", 2)}</div>
          </div>
        </div>
      </div>
    </body></html>
    """
    recap = finale.parse_major_stage_recap(html, event_id="8001")
    assert recap is not None
    assert recap.unfinished_matchups == 2
    assert recap.round5_active is True
    assert recap.stage_completed is False


def test_major_stage_recap_dq_tolerance_and_two_stage_vs_three_stage_majors() -> None:
    # 2-stage Major Elimination Stage，1 队退赛（共 15 队）且 ended=True -> 允许 stage_completed=True
    html_2stage_dq = f"""
    <html><body>
      <h1 class="event-hub-title">Perfect World Shanghai Major 2024 Elimination Stage</h1>
      <div class="event-hub-indicator event-ended">Finished</div>
      <div class="linked-events-container">
        <a class="linked-event" href="/events/7001/perfect-world-shanghai-major-2024-opening-stage">
          <img class="logo" title="Perfect World Shanghai Major 2024 Opening Stage" src=".../eventlogo/7001.png">
          <div class="linked-event-title">Opening Stage</div>
        </a>
        <a class="linked-event" href="/events/7003/perfect-world-shanghai-major-2024-playoffs">
          <img class="logo" title="Perfect World Shanghai Major 2024 Playoffs" src=".../eventlogo/7003.png">
          <div class="linked-event-title">Playoffs</div>
        </a>
      </div>
      <div class="swiss-visual-container">
        <div class="swiss-visual-column finished">
          <div class="swiss-visual-matchups-wrapper advanced">
            <div class="swiss-visual-matchups-title">3:0</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("A", 2)}</div>
            <div class="swiss-visual-matchups-title">3:1</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("B", 3)}</div>
            <div class="swiss-visual-matchups-title">3:2</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("C", 3)}</div>
          </div>
          <div class="swiss-visual-matchups-wrapper eliminated">
            <div class="swiss-visual-matchups-title">2:3</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("D", 3)}</div>
            <div class="swiss-visual-matchups-title">1:3</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("E", 3)}</div>
            <div class="swiss-visual-matchups-title">0:3</div>
            <div class="swiss-matchups-team-wrapper">{_swiss_team_nodes("F", 1)}</div>
          </div>
        </div>
      </div>
    </body></html>
    """
    recap_2 = finale.parse_major_stage_recap(html_2stage_dq, event_id="7002")
    assert recap_2 is not None
    assert recap_2.ended is True
    assert recap_2.stage_completed is True
    assert len(recap_2.advanced) == 8 and len(recap_2.eliminated) == 7
    assert recap_2.stage_key == "stage2"
    assert recap_2.next_stage_label == "晋级 Playoffs 淘汰赛"

    # 若未结束（ended=False）且仅 15 队，绝不能提前判完
    html_not_ended = html_2stage_dq.replace('event-ended">Finished', '">Ongoing')
    recap_ongoing = finale.parse_major_stage_recap(html_not_ended, event_id="7002")
    assert recap_ongoing is not None and recap_ongoing.stage_completed is False

    # 2-stage 合页主赛事（仅关联 Opening Stage）-> stage2 / Elimination Stage
    html_2stage_combined = """
    <html><body>
      <h1 class="event-hub-title">PGL Major Copenhagen 2024</h1>
      <div class="linked-events-container">
        <a class="linked-event" href="/events/6001/pgl-major-copenhagen-2024-opening-stage">
          <img class="logo" title="PGL Major Copenhagen 2024 Opening Stage" src=".../eventlogo/6001.png">
          <div class="linked-event-title">Opening Stage</div>
        </a>
      </div>
      <div class="swiss-visual-container"></div>
    </body></html>
    """
    recap_c2 = finale.parse_major_stage_recap(html_2stage_combined, event_id="6002")
    assert recap_c2 is not None
    assert recap_c2.stage_key == "stage2"
    assert recap_c2.stage_label == "Elimination Stage"
    assert recap_c2.is_combined_with_playoffs is True

    # 3-stage Major Stage 2 -> 晋级 Stage 3
    html_3stage_s2 = """
    <html><body>
      <h1 class="event-hub-title">BLAST.tv Austin Major 2025 Stage 2</h1>
      <div class="linked-events-container">
        <a class="linked-event" href="/events/8001/blasttv-austin-major-2025-stage-1">
          <img class="logo" title="BLAST.tv Austin Major 2025 Stage 1" src=".../eventlogo/8001.png">
          <div class="linked-event-title">Stage 1</div>
        </a>
        <a class="linked-event" href="/events/8003/blasttv-austin-major-2025-stage-3">
          <img class="logo" title="BLAST.tv Austin Major 2025 Stage 3" src=".../eventlogo/8003.png">
          <div class="linked-event-title">Stage 3</div>
        </a>
        <a class="linked-event" href="/events/8004/blasttv-austin-major-2025">
          <img class="logo" title="BLAST.tv Austin Major 2025" src=".../eventlogo/8004.png">
          <div class="linked-event-title">Playoffs</div>
        </a>
      </div>
      <div class="swiss-visual-container"></div>
    </body></html>
    """
    recap_3 = finale.parse_major_stage_recap(html_3stage_s2, event_id="8002")
    assert recap_3 is not None
    assert recap_3.stage_key == "stage2"
    assert recap_3.next_stage_label == "晋级 Stage 3"

    # 纯 Playoffs 与非 Major 均返回 None
    assert (
        finale.parse_major_stage_recap(
            '<h1 class="event-hub-title">BLAST.tv Austin Major 2025 Playoffs</h1>',
            event_id="8004",
        )
        is None
    )
    assert (
        finale.parse_major_stage_recap(
            '<h1 class="event-hub-title">CCT Major Stage 1</h1>'
            '<div class="swiss-visual-container"></div>',
            event_id="9999",
        )
        is None
    )
