"""Tests for ``core/parsers/profiles.py`` (ranking, VRS, H2H, player, team, search)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

try:
    from selectolax.parser import HTMLParser
except ImportError:  # selectolax 1.x removes the Modest backend.
    from selectolax.lexbor import LexborHTMLParser as HTMLParser

from core.domain.errors import ParseError
from core.domain.models import (
    PlayerProfile,
    PlayerRecentMatch,
    SearchPlayer,
    SearchTeam,
)
from core.parsers.profiles import (
    build_h2h_result,
    enrich_player_profile_matches,
    enrich_player_profile_stats,
    parse_h2h_results,
    parse_h2h_summary,
    parse_player_matches,
    parse_player_profile,
    parse_player_stats,
    parse_ranking,
    parse_search,
    parse_team_profile,
    parse_vrs_ranking,
)


def _read_fixture(fixtures_dir: Path, name: str) -> str:
    return (fixtures_dir / name).read_text(encoding="utf-8")


# ————————————————————————— 0. Cloudflare & missing-field guards —————————————————————————


def test_cloudflare_challenge_raises_parse_error_across_all_parsers(fixtures_dir: Path) -> None:
    cf_html = _read_fixture(fixtures_dir, "cloudflare_challenge.html")
    cf_tree = HTMLParser(cf_html)

    calls = [
        lambda: parse_ranking(cf_html),
        lambda: parse_vrs_ranking(cf_html),
        lambda: parse_h2h_results(cf_html, "Vitality", "Spirit"),
        lambda: parse_player_profile(cf_html, "7998"),
        lambda: parse_player_stats(cf_html),
        lambda: parse_player_matches(cf_html),
        lambda: parse_team_profile(cf_html, "4608"),
        lambda: parse_search(cf_html),
        lambda: parse_ranking(cf_tree),
        lambda: parse_vrs_ranking(cf_tree),
        lambda: parse_h2h_results(cf_tree, "Vitality", "Spirit"),
        lambda: parse_player_profile(cf_tree, "7998"),
        lambda: parse_player_stats(cf_tree),
        lambda: parse_player_matches(cf_tree),
        lambda: parse_team_profile(cf_tree, "4608"),
    ]
    for fn in calls:
        with pytest.raises(ParseError) as exc_info:
            fn()
        assert exc_info.value.code == "cloudflare_challenge"


def test_fields_missing_fixture_does_not_crash(fixtures_dir: Path) -> None:
    html = _read_fixture(fixtures_dir, "fields_missing.html")
    assert parse_ranking(html)[0] == []
    assert parse_vrs_ranking(html)[0] == []
    assert parse_h2h_results(html, "Alpha", "Beta") == []
    assert parse_player_profile(html, "1").nick == ""
    stats = parse_player_stats(html)
    assert stats.rating is None and stats.kd is None and stats.kills is None
    assert parse_player_matches(html) == []
    assert parse_team_profile(html, "1").name == ""


# ————————————————————————— 1. Ranking & VRS ranking —————————————————————————


def test_ranking_cache_sample_fixture_exact_386_teams(fixtures_dir: Path) -> None:
    html = _read_fixture(fixtures_dir, "ranking_cache_sample.html")
    tree = HTMLParser(html)

    vrs_entries, vrs_date = parse_vrs_ranking(tree)
    hltv_entries, hltv_date = parse_ranking(tree)

    assert len(vrs_entries) == 386
    assert len(hltv_entries) == 386
    assert vrs_date == "October 11th, 2026"
    assert hltv_date == "October 11th, 2026"

    assert all(e.source == "vrs" and e.team_id and e.rank is not None for e in vrs_entries)
    assert all(e.source == "hltv" and e.team_id and e.rank is not None for e in hltv_entries)

    top = vrs_entries[0]
    assert top.rank == 1
    assert top.name == "Vitality"
    assert top.team_id == "9565"
    assert top.points == 1977
    assert top.region == "EU"
    assert top.country == "France"
    assert top.player_ids == ["7322", "11816", "11893", "16693", "18462"]
    assert [nick for _, nick in top.players] == ["apEX", "ropz", "ZywOo", "flameZ", "mezii"]
    assert top.logo_url and "teamlogo/" in top.logo_url


def test_ranking_extracts_hash_rank_not_preceding_rank_change_badge() -> None:
    html = """
    <div class="regional-ranking-header-text">Counter-Strike World ranking on November 2nd, 2026</div>
    <div class="ranked-team">
      <div class="ranking-header">
        <span class="position"><span class="change">+2</span> #5</span>
        <span class="name">Spirit</span>
        <span class="points">(850 points)</span>
      </div>
      <div class="more"><a href="/team/7020" class="moreLink">HLTV Team profile</a></div>
    </div>
    <div class="ranked-team">
      <div class="ranking-header">
        <span class="position">(-3) #12</span>
        <span class="name">MOUZ</span>
      </div>
      <div class="more"><a href="/team/4494/mouz" class="moreLink">HLTV Team profile</a></div>
    </div>
    <div class="ranked-team">
      <div class="ranking-header">
        <span class="position">(+4) 19</span>
        <span class="name">HEROIC</span>
      </div>
      <div class="more"><a href="/team/7175/heroic" class="moreLink">HLTV Team profile</a></div>
    </div>
    <div class="ranked-team">
      <div class="ranking-header">
        <span class="position">+6</span>
        <span class="name">BadgeOnly</span>
      </div>
    </div>
    """
    entries, date_text = parse_ranking(html)
    assert date_text == "November 2nd, 2026"
    assert [(e.name, e.rank, e.rank_change, e.team_id) for e in entries] == [
        ("Spirit", 5, "+2", "7020"),
        ("MOUZ", 12, "-3", "4494"),
        ("HEROIC", 19, "+4", "7175"),
        ("BadgeOnly", None, "+6", None),
    ]
    assert entries[0].points == 850


# ————————————————————————— 2. H2H results —————————————————————————


def test_h2h_academy_teams_never_flip_or_leak() -> None:
    html = """
    <div class="results-all">
      <div class="result-con" data-zonedgrouping-entry-unix="1783612800000">
        <a href="/matches/1001/spirit-vs-spirit-academy"></a>
        <span class="team team-won">Spirit</span>
        <span class="team">Spirit Academy</span>
        <span class="result-score">2 - 0</span>
        <span class="event-name">CIS Cup</span>
      </div>
      <div class="result-con" data-zonedgrouping-entry-unix="1783526400000">
        <a href="/matches/1002/spirit-academy-vs-spirit"></a>
        <span class="team team-won">Spirit Academy</span>
        <span class="team">Spirit</span>
        <span class="result-score">2 - 1</span>
        <span class="event-name">CIS Cup</span>
      </div>
      <div class="result-con" data-zonedgrouping-entry-unix="1783440000000">
        <a href="/matches/1003/navi-junior-vs-navi"></a>
        <span class="team">NAVI Junior</span>
        <span class="team team-won">NAVI</span>
        <span class="result-score">0 - 2</span>
      </div>
      <div class="result-con" data-zonedgrouping-entry-unix="1783353600000">
        <a href="/matches/1004/g2-ares-vs-g2"></a>
        <span class="team">G2 Ares</span>
        <span class="team team-won">G2</span>
        <span class="result-score">1 - 2</span>
      </div>
    </div>
    """
    spirit = parse_h2h_results(html, "Spirit", "Spirit Academy")
    assert [(m.match_id, m.score1, m.score2, m.winner) for m in spirit] == [
        ("1001", 2, 0, "team1"),
        ("1002", 1, 2, "team2"),
    ]
    # Academy row must never match main team vs third team
    assert parse_h2h_results(html, "Spirit", "Vitality") == []

    navi = parse_h2h_results(html, "NAVI", "NAVI Junior")
    assert [(m.match_id, m.score1, m.score2, m.winner) for m in navi] == [
        ("1003", 2, 0, "team1"),
    ]

    g2 = parse_h2h_results(html, "G2", "G2 Ares")
    assert [(m.match_id, m.score1, m.score2, m.winner) for m in g2] == [
        ("1004", 2, 1, "team1"),
    ]


def test_h2h_bo2_draw_and_missing_winner_and_team_id_matching() -> None:
    html = """
    <div class="results-all">
      <div class="result-con" data-zonedgrouping-entry-unix="1783612800000">
        <a href="/matches/2001/alpha-vs-beta-draw"></a>
        <span class="team">Alpha</span>
        <span class="team">Beta</span>
        <span class="result-score">1 - 1</span>
        <span class="event-name">BO2 Group</span>
      </div>
      <div class="result-con" data-zonedgrouping-entry-unix="1783526400000">
        <a href="/matches/2002/alpha-vs-beta-no-won-class"></a>
        <span class="team">Alpha</span>
        <span class="team">Beta</span>
        <span class="result-score">2 - 1</span>
        <span class="event-name">No Won Class</span>
      </div>
      <div class="result-con" data-zonedgrouping-entry-unix="-500">
        <a href="/matches/2003/negative-timestamp"></a>
        <span class="team team-won">Alpha</span>
        <span class="team">Beta</span>
        <span class="result-score">2 - 0</span>
      </div>
      <div class="result-con" data-zonedgrouping-entry-unix="1783440000000"
           data-team1-id="100" data-team2-id="200">
        <a href="/matches/2004/id-matched"></a>
        <span class="team team-won">Alpha Renamed</span>
        <span class="team">Beta Renamed</span>
        <span class="result-score">2 - 0</span>
      </div>
    </div>
    """
    matches = parse_h2h_results(html, "Alpha", "Beta", team1_id="100", team2_id="200")
    assert [(m.match_id, m.score1, m.score2, m.winner) for m in matches] == [
        ("2001", 1, 1, ""),
        ("2002", 2, 1, ""),
        ("2004", 2, 0, "team1"),
    ]

    summary = build_h2h_result(matches, "Alpha", "Beta", now_ms=1783700000000)
    assert summary.total_matches == 3
    assert summary.team1_wins == 1
    assert summary.team2_wins == 0


def test_h2h_results_normal_fixture(fixtures_dir: Path) -> None:
    html = _read_fixture(fixtures_dir, "results_normal.html")
    summary = parse_h2h_summary(html, "Alpha", "Beta", now_ms=1783700000000)
    assert summary.total_matches == 1
    assert summary.team1_wins == 1
    assert summary.team1_logo == "https://cdn.example/teamlogo/alpha.png"
    assert summary.team2_logo == "https://cdn.example/teamlogo/beta.png"


# ————————————————————————— 3. Player profile, stats, matches & enrichment —————————————————————————


def test_player_profile_and_stats_fixtures(fixtures_dir: Path) -> None:
    profile = parse_player_profile(_read_fixture(fixtures_dir, "player_profile_normal.html"), "7998")
    assert profile.player_id == "7998"
    assert profile.nick == "s1mple"
    assert profile.realname == "Oleksandr Kostyliev"
    assert profile.age_text == "29 years"
    assert profile.country == "Ukraine"
    assert profile.team == "BC.Game"
    assert profile.team_id == "12878"
    assert profile.team_logo == "https://cdn.example/teamlogo/bcgame.png"
    assert profile.avatar == "https://cdn.example/player/s1mple.png"
    assert profile.rating == 1.22
    assert profile.rating_version == "Rating 3.0"
    assert profile.maps == 29
    assert profile.kd == 1.36
    assert profile.kd_scope == "生涯统计"
    assert profile.role_stats == [("Firepower", 85), ("Sniping", 89)]
    assert profile.major_wins == 1
    assert profile.major_mvps == 1
    assert len(profile.recent_matches) == 2
    assert profile.recent_matches[0].opponent == "Sashi"
    assert profile.recent_matches[0].match_id == "131503"
    assert profile.recent_matches[0].rating == 1.31
    assert profile.recent_matches[1].opponent == "BBL"
    assert profile.recent_matches[1].match_id == "131529"
    assert profile.recent_matches[1].rating == 1.04

    stats = parse_player_stats(_read_fixture(fixtures_dir, "player_stats_normal.html"))
    assert stats.kd == 1.24
    assert stats.kills == 582
    assert stats.deaths == 469
    assert stats.maps == 29
    assert stats.rating is None
    assert stats.rating_version == ""

    enrich_player_profile_stats(profile, stats)
    assert profile.kd == 1.24
    assert profile.kd_scope == "近期统计"
    assert profile.kills == 582
    assert profile.deaths == 469
    assert profile.to_stats().rating_version == "Rating 3.0"


def test_player_stats_comma_ints_kpr_non_collision_rating_version_and_round_swing() -> None:
    html = """
    <div class="player-summary-stat-box">
      <div class="player-summary-stat-box-rating-wrapper">
        <div class="player-summary-stat-box-rating-text">Rating 2.1</div>
        <div class="player-summary-stat-box-rating-data-text">-</div>
      </div>
      <div class="player-summary-stat-box-right-map-count">1,234 maps</div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">0.75</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Kills / round</b></div>
        </div>
      </div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">0.62</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Deaths / round</b></div>
        </div>
      </div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">−1.08%</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Round swing</b></div>
        </div>
      </div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">84.3</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Damage / round</b></div>
        </div>
      </div>
    </div>
    <div class="stats-rows">
      <div class="stats-row"><span class="stats-name">Total kills</span><span class="stats-val">12,345</span></div>
      <div class="stats-row"><span class="stats-name">Total deaths</span><span class="stats-val">10,234</span></div>
    </div>
    """
    stats = parse_player_stats(html)
    assert stats.rating is None  # NEVER captures "2.1" from header
    assert stats.rating_version == "Rating 2.1"
    assert stats.maps == 1234
    assert stats.kills == 12345
    assert stats.deaths == 10234
    assert stats.kpr == 0.75
    assert stats.dpr == 0.62
    assert stats.adr == 84.3
    assert stats.round_swing == -1.08
    assert stats.impact is None  # Round swing is NEVER conflated with Rating 2.0 Impact


def test_player_stats_kpr_without_total_kills_and_header_regex_safety() -> None:
    kpr_only = """
    <div class="player-summary-stat-box">
      <div class="player-summary-stat-box-rating-wrapper">
        <div class="player-summary-stat-box-rating-text">Rating 3.0</div>
        <div class="player-summary-stat-box-rating-data-text">1.31</div>
      </div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">0.81</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Kills / round</b></div>
        </div>
      </div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">0.60</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Deaths / round</b></div>
        </div>
      </div>
      <div class="player-summary-stat-box-data-wrapper">
        <div class="player-summary-stat-box-data traditionalData">+2.45%</div>
        <div class="player-summary-stat-box-data-text traditionalData">
          <div class="player-summary-tooltip"><b>Round swing</b></div>
        </div>
      </div>
    </div>
    """
    st = parse_player_stats(kpr_only)
    assert st.rating == 1.31
    assert st.rating_version == "Rating 3.0"
    assert st.kills is None  # NEVER 0 from "Kills / round" 0.81
    assert st.deaths is None
    assert st.kpr == 0.81
    assert st.dpr == 0.60
    assert st.round_swing == 2.45
    assert st.impact is None

    # Fallback body text must NEVER capture 3.0 / 2.1 / 2.0 from bare headers
    no_val = parse_player_stats("<div>Rating 3.0 - | Rating 2.1 N/A | Rating 2.0 —</div>")
    assert no_val.rating is None

    with_val = parse_player_stats(
        "<div>Rating 2.1 1.18 | Total kills 12,345 | Kills / round 0.79</div>"
    )
    assert with_val.rating == 1.18
    assert with_val.rating_version == "Rating 2.1"
    assert with_val.kills == 12345


def test_player_profile_round_swing_isolated_from_role_stats_and_inactivity() -> None:
    inactive_html = """
    <div class="playerProfile">
      <div class="playerNickname">veteran</div>
      <span class="stats-window">(Past 3 months • 0 maps)</span>
      <div class="playerpage-container-attributes">
        <div class="player-stat"><b>Rating 3.0</b><span class="statsVal"><p>-</p></span></div>
        <div class="player-stat"><b>Round swing</b><span class="statsVal"><p>+0.00%</p></span></div>
        <div class="player-stat"><b>Firepower</b><span class="statsVal"><p>-</p></span></div>
      </div>
    </div>
    """
    prof = parse_player_profile(inactive_html, "42")
    assert prof.maps == 0
    assert prof.rating is None
    assert prof.rating_version == "Rating 3.0"
    assert prof.round_swing == 0.0
    assert prof.impact is None
    assert prof.role_stats == []  # Round swing MUST NOT pollute role_stats or break inactivity

    # Missing .statsVal on Rating 3.0 stat node must never capture 3.0
    missing_val_html = (
        '<div class="playerProfile"><div class="playerNickname">x</div>'
        '<div class="playerpage-container-attributes">'
        '<div class="player-stat"><b>Rating 3.0</b></div>'
        "</div></div>"
    )
    mv = parse_player_profile(missing_val_html, "43")
    assert mv.rating is None
    assert mv.rating_version == "Rating 3.0"


def test_player_matches_correlation_and_kd_preservation() -> None:
    matches_html = """
    <table class="stats-table"><tbody>
      <tr class="group-1 first">
        <td class="time"><a href="/stats/matches/mapstatsid/55501/vitality-vs-spirit-academy">10/10/26</a></td>
        <td><a href="/stats/teams/9565/vitality">Vitality (13)</a></td>
        <td><a href="/stats/teams/7021/spirit-academy">Spirit Academy (9)</a></td>
        <td class="statsMapPlayed"><div class="dynamic-map-name-full">Mirage</div></td>
        <td class="statsCenterText">22 - 14</td>
        <td class="ratingPositive">1.45</td>
      </tr>
      <tr class="group-2 first">
        <td class="time"><a href="/matches/88802/vitality-vs-spirit">09/10/26</a></td>
        <td><a href="/stats/teams/9565/vitality">Vitality (2)</a></td>
        <td><a href="/stats/teams/7020/spirit">Spirit (1)</a></td>
        <td class="statsMapPlayed"><div class="dynamic-map-name-full">Best of 3</div></td>
        <td class="statsCenterText">60 - 45</td>
        <td class="ratingPositive">1.32</td>
      </tr>
      <tr>
        <td class="time"><a href="/stats/matches/mapstatsid/77701/vitality-vs-faze">08/10/26</a></td>
        <td><a href="/stats/teams/9565/vitality">Vitality (13)</a></td>
        <td><a href="/stats/teams/6667/faze">FaZe (8)</a></td>
        <td class="statsMapPlayed"><div class="dynamic-map-name-full">Inferno</div></td>
        <td class="statsCenterText">20 - 10</td>
        <td class="ratingPositive">1.40</td>
      </tr>
      <tr>
        <td class="time"><a href="/stats/matches/mapstatsid/77702/vitality-vs-faze">08/10/26</a></td>
        <td><a href="/stats/teams/9565/vitality">Vitality (13)</a></td>
        <td><a href="/stats/teams/6667/faze">FaZe (11)</a></td>
        <td class="statsMapPlayed"><div class="dynamic-map-name-full">Nuke</div></td>
        <td class="statsCenterText">18 - 14</td>
        <td class="ratingPositive">1.20</td>
      </tr>
    </tbody></table>
    """
    series = parse_player_matches(matches_html)
    assert len(series) == 3
    assert series[0].opponent == "Spirit Academy" and series[0].match_id == "55501"
    assert series[1].opponent == "Spirit" and series[1].match_id == "88802" and series[1].is_best_of
    # Distinct mapstatsid rows for same opponent/date stay grouped into one BO3 series
    assert series[2].opponent == "FaZe" and series[2].maps_count == 2 and series[2].rating == 1.30
    assert (series[2].kills, series[2].deaths) == (38, 24)

    # 90d K/D must NOT be overwritten; Spirit must NOT match Spirit Academy; empty opponent must NOT match
    prof_90d = PlayerProfile(
        player_id="11893",
        nick="ZywOo",
        team="Vitality",
        kd=1.42,
        kd_scope="近期统计",
        kills=900,
        deaths=634,
        maps=40,
        recent_matches=[
            PlayerRecentMatch(opponent="Spirit", score="2 : 1", result="win"),
            PlayerRecentMatch(opponent="", score="13 : 9", result="win"),
        ],
    )
    enrich_player_profile_matches(prof_90d, matches_html)
    assert prof_90d.recent_matches[0].rating == 1.32  # Skipped Spirit Academy, matched Spirit
    assert prof_90d.recent_matches[1].rating is None  # Empty opponent never matched
    assert (prof_90d.kd, prof_90d.kd_scope, prof_90d.kills, prof_90d.deaths) == (
        1.42,
        "近期统计",
        900,
        634,
    )

    # Career fallback K/D must also be preserved
    prof_career = PlayerProfile(
        player_id="7998",
        nick="s1mple",
        team="BC.Game",
        kd=1.36,
        kd_scope="生涯统计",
        kills=20000,
        deaths=14700,
        maps=1000,
    )
    enrich_player_profile_matches(prof_career, matches_html)
    assert (prof_career.kd, prof_career.kd_scope, prof_career.kills, prof_career.deaths) == (
        1.36,
        "生涯统计",
        20000,
        14700,
    )

    # When profile.kd is genuinely missing, mapstatsid correlates AND K/D gets a clear scope label
    prof_missing = PlayerProfile(
        player_id="11893",
        nick="ZywOo",
        team="Vitality",
        recent_matches=[
            PlayerRecentMatch(
                opponent="AliasName",
                score="13 : 9",
                result="win",
                url="/stats/matches/mapstatsid/55501/vitality-vs-spirit-academy",
            )
        ],
    )
    enrich_player_profile_matches(prof_missing, matches_html)
    assert prof_missing.recent_matches[0].rating == 1.45
    assert prof_missing.kd == round((22 + 60 + 38) / (14 + 45 + 24), 2)
    assert prof_missing.kd_scope == "近 3 场统计"


# ————————————————————————— 4. Team profile —————————————————————————


def test_team_profile_normal_fixture(fixtures_dir: Path) -> None:
    profile = parse_team_profile(_read_fixture(fixtures_dir, "team_profile_normal.html"), "4608")
    assert profile.team_id == "4608"
    assert profile.name == "Natus Vincere"
    assert profile.country == "Europe"
    assert profile.logo_url == "https://cdn.example/teamlogo/navi.png"
    assert (profile.world_rank, profile.regional_rank, profile.region) == (10, 8, "Europe")
    assert (profile.vrs_rank, profile.vrs_regional_rank, profile.vrs_region) == (20, 15, "Europe")
    assert profile.average_age == 24.4
    assert profile.coach == "Andrey 'B1ad3' Gorodenskiy"
    assert profile.win_rate == "40.0%"
    assert profile.win_streak == "0"
    assert len(profile.roster) == 5
    assert profile.roster[0].nick == "b1t" and profile.roster[0].rating == 1.12
    assert len(profile.recent_results) == 2
    assert profile.recent_results[0].opponent == "Vitality"
    assert profile.recent_results[0].score == "1 : 2"
    assert profile.recent_results[0].result == "loss"
    assert profile.recent_results[1].opponent == "G2"
    assert profile.recent_results[1].score == "2 : 0"
    assert profile.recent_results[1].result == "win"


def test_team_profile_inverted_score_non_eu_regions_and_heading_selection() -> None:
    html = """
    <div class="teamProfile">
      <div class="profile-team-name">FURIA</div>
      <div class="profile-team-stats-container">
        <div class="profile-team-stat">
          <b>Valve ranking</b>
          <span class="right">
            <a href="/valve-ranking/teams?teamId=8297">#7</a>
            <a class="regional-rank region-am" href="/valve-ranking/teams/region/Americas">(AM #1)</a>
          </span>
        </div>
        <div class="profile-team-stat">
          <b>World ranking</b>
          <span class="right">#9</span>
          <a class="regional-rank"><span class="region-sa">SA</span> #2</a>
        </div>
      </div>
      <div id="matchesBox">
        <h2 class="standard-headline">Recent results for FURIA</h2>
        <div class="table-container match-table">
          <table><tbody>
            <tr class="event-header-cell">IEM Rio 2026</tr>
            <tr class="team-row">
              <td class="date-cell">10/10/2026</td>
              <td class="team-center-cell">
                <a class="team-name team-1" href="/team/4608/natus-vincere">Natus Vincere</a> 0
                <span>:</span> 2
                <a class="team-name team-2" href="/team/8297/furia">FURIA</a>
              </td>
              <td class="stats-button-cell"><a href="/matches/999001/navi-vs-furia">Match</a></td>
            </tr>
          </tbody></table>
        </div>
        <h2 class="standard-headline">Upcoming matches for FURIA</h2>
        <div class="table-container match-table">
          <table><tbody>
            <tr class="team-row">
              <td class="date-cell">12/10/2026</td>
              <td class="team-center-cell">
                <a class="team-name team-1" href="/team/8297/furia">FURIA</a> - : -
                <a class="team-name team-2" href="/team/9565/vitality">Vitality</a>
              </td>
            </tr>
          </tbody></table>
        </div>
      </div>
    </div>
    """
    prof = parse_team_profile(html, "8297")
    assert (prof.vrs_rank, prof.vrs_regional_rank, prof.vrs_region) == (7, 1, "Americas")
    assert (prof.world_rank, prof.regional_rank, prof.region) == (9, 2, "SA")
    assert "#" not in prof.vrs_region and "#" not in prof.region
    assert len(prof.recent_results) == 1
    match = prof.recent_results[0]
    assert match.opponent == "Natus Vincere"
    assert match.result == "win"
    assert match.score == "2 : 0"  # Our team was side 2 (0:2) -> formatted as 2 : 0!


def test_team_profile_upcoming_only_and_region_class_fallback() -> None:
    html = """
    <div class="teamProfile">
      <div class="profile-team-name">The MongolZ</div>
      <div class="profile-team-stats-container">
        <div class="profile-team-stat">
          <b>Valve ranking</b>
          <span class="right">
            <a href="/valve-ranking/teams?teamId=6248">#5</a>
            <a class="regional-rank region-as">(#1)</a>
          </span>
        </div>
        <div class="profile-team-stat">
          <b>World ranking</b>
          <span class="right">#6</span>
          <a class="regional-rank">(#1)</a>
        </div>
      </div>
      <div id="matchesBox">
        <h2 class="standard-headline">Upcoming matches for The MongolZ</h2>
        <div class="table-container match-table">
          <table><tbody>
            <tr class="team-row">
              <td class="date-cell">15/10/2026</td>
              <td class="team-center-cell">
                <a class="team-name team-1" href="/team/6248/the-mongolz">The MongolZ</a> 18:00
                <a class="team-name team-2" href="/team/9565/vitality">Vitality</a>
              </td>
            </tr>
          </tbody></table>
        </div>
      </div>
    </div>
    """
    prof = parse_team_profile(html, "6248")
    assert (prof.vrs_rank, prof.vrs_regional_rank, prof.vrs_region) == (5, 1, "Asia")
    assert (prof.world_rank, prof.regional_rank, prof.region) == (6, 1, "")
    assert prof.recent_results == []


# ————————————————————————— 5. Search JSON —————————————————————————


def test_parse_search_json_bytes_and_decoded_payloads() -> None:
    payload = [
        {
            "players": [
                {
                    "id": 11893,
                    "nickName": "ZywOo",
                    "firstName": "Mathieu",
                    "lastName": "Herbaut",
                    "team": {"name": "Vitality", "teamLogoDay": "https://cdn.example/vit.png"},
                    "retired": False,
                },
                {"id": "", "nickName": "InvalidNoId"},
            ],
            "teams": [
                {"id": 9565, "name": "Vitality", "teamLogoDay": "https://cdn.example/vit.png"},
                {"id": 7020, "name": "Spirit", "teamLogoNight": "https://cdn.example/spirit.png"},
            ],
        }
    ]
    json_str = json.dumps(payload)
    p1, t1 = parse_search(json_str)
    p2, t2 = parse_search(json_str.encode("utf-8"))
    p3, t3 = parse_search(payload)
    p4, t4 = parse_search(payload[0])

    expected_players = [
        SearchPlayer(
            id="11893",
            nick="ZywOo",
            fullname="Mathieu Herbaut",
            team="Vitality",
            team_logo="https://cdn.example/vit.png",
            retired=False,
        )
    ]
    expected_teams = [
        SearchTeam(id="9565", name="Vitality", logo_url="https://cdn.example/vit.png"),
        SearchTeam(id="7020", name="Spirit", logo_url="https://cdn.example/spirit.png"),
    ]
    assert p1 == p2 == p3 == p4 == expected_players
    assert t1 == t2 == t3 == t4 == expected_teams
    assert parse_search("not-json") == ([], [])
    assert parse_search(None) == ([], [])
