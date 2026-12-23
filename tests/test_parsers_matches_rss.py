"""核心解析器单元测试：common / matches / rss 及全量比赛夹具验证。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.domain.errors import ParseError
from core.domain.models import FinishedMatch, LiveMatch, MatchDetail, NewsItem, ScheduledMatch
from core.parsers import common, matches, rss


def _read_fixture(fixtures_dir: Path, name: str) -> str:
    return (fixtures_dir / name).read_text(encoding="utf-8")


# ————————————————————————— common.py —————————————————————————


def test_common_safe_href_and_tree() -> None:
    tree = common.parse_tree("<div><span>  Hello   HLTV  </span></div>")
    assert common.parse_tree(tree) is tree
    assert common.txt(tree.css_first("span")) == "Hello HLTV"
    assert common.txt(None) == ""

    assert common.safe_href("/matches/1001/a-vs-b") == "https://www.hltv.org/matches/1001/a-vs-b"
    assert (
        common.safe_href("https://www.hltv.org/matches/1001/a-vs-b")
        == "https://www.hltv.org/matches/1001/a-vs-b"
    )
    assert common.safe_href("//img-cdn.hltv.org/logo.png") == "https://img-cdn.hltv.org/logo.png"
    assert common.safe_href("matches/1001/slug") == "https://www.hltv.org/matches/1001/slug"
    assert common.safe_href("javascript:alert(1)") == ""
    assert common.safe_href("data:text/html,boom") == ""
    assert common.safe_href("") == ""
    assert common.safe_href(None) == ""


def test_common_safe_int_float_and_ts_ms() -> None:
    # 千分位整数不可截断
    assert common.safe_int("12,345") == 12345
    assert common.safe_int("1,234,567") == 1234567
    assert common.safe_int("-1,200") == -1200
    assert common.safe_int("+42") == 42
    assert common.safe_int("0") == 0
    assert common.safe_int("1.35") is None
    assert common.safe_int("Rating 3.0") is None
    assert common.safe_int("12,34") is None
    assert common.safe_int(True) is None

    # 浮点数解析与 NaN/Inf 防护
    assert common.safe_float("1.35") == 1.35
    assert common.safe_float("75.4%") == 75.4
    assert common.safe_float("+3.21%") == 3.21
    assert common.safe_float("-0.85") == -0.85
    assert common.safe_float("1,234.5") == 1234.5
    assert common.safe_float("NaN") is None
    assert common.safe_float("inf") is None
    assert common.safe_float("Rating 3.0") is None

    # 拒绝负时间戳与越界时间戳（防 Windows datetime.fromtimestamp OSError）
    assert common.safe_ts_ms("1783612800000") == 1783612800000
    assert common.safe_ts_ms("4102444800000") == 4102444800000
    assert common.safe_ts_ms("-1") == 0
    assert common.safe_ts_ms("-1783612800000") == 0
    assert common.safe_ts_ms("0") == 0
    assert common.safe_ts_ms("999999999999999999") == 0
    assert common.safe_ts_ms("invalid") == 0
    assert common.safe_ts_ms(None) == 0


def test_common_is_cloudflare_page(fixtures_dir: Path) -> None:
    cf_html = _read_fixture(fixtures_dir, "cloudflare_challenge.html")
    assert common.is_cloudflare_page(cf_html) is True
    assert common.is_cloudflare_page(common.parse_tree(cf_html)) is True
    assert (
        common.is_cloudflare_page(
            "<html><head><title>Just a moment...</title></head><body>Checking</body></html>"
        )
        is True
    )
    assert (
        common.is_cloudflare_page(
            '<html><body><script src="/cdn-cgi/challenge-platform/h/b/orchestrate"></script></body></html>'
        )
        is True
    )

    for fname in (
        "matches_normal.html",
        "results_normal.html",
        "match_detail_normal.html",
        "match_vrs_result.html",
        "fields_missing.html",
    ):
        assert common.is_cloudflare_page(_read_fixture(fixtures_dir, fname)) is False


# ————————————————————————— matches.py 夹具测试 —————————————————————————


def test_matches_normal_fixture(fixtures_dir: Path) -> None:
    tree = common.parse_tree(_read_fixture(fixtures_dir, "matches_normal.html"))
    live = matches.parse_live_matches(tree)
    upcoming = matches.parse_upcoming_matches(tree)

    assert len(live) == 1
    assert isinstance(live[0], LiveMatch)
    assert live[0].match_id == "1001"
    assert live[0].team1 == "Alpha"
    assert live[0].team2 == "Beta"
    assert live[0].event_id == "9002"
    assert live[0].event_name == "Major 2026"
    assert live[0].best_of == "bo3"
    assert live[0].url == "https://www.hltv.org/matches/1001/alpha-vs-beta-major-2026"
    assert live[0].team1_logo == "https://cdn.example/teamlogo/alpha-day.png"
    assert live[0].team2_logo == "https://cdn.example/teamlogo/beta-day.png"
    assert matches.live_match_ids(tree) == {"1001"}

    assert len(upcoming) == 1
    assert isinstance(upcoming[0], ScheduledMatch)
    assert upcoming[0].match_id == "1002"
    assert upcoming[0].team1 == "Gamma"
    assert upcoming[0].team2 == "Delta"
    assert upcoming[0].start_unix == 4102444800000
    assert upcoming[0].best_of == "bo1"
    assert upcoming[0].status == "upcoming"
    assert upcoming[0].url == "https://www.hltv.org/matches/1002/gamma-vs-delta-major-2026"
    assert upcoming[0].event_logo == "https://cdn.example/eventlogo/major.png"


def test_results_normal_fixture(fixtures_dir: Path) -> None:
    res = matches.parse_results(_read_fixture(fixtures_dir, "results_normal.html"))
    assert len(res) == 1
    item = res[0]
    assert isinstance(item, FinishedMatch)
    assert item.match_id == "999"
    assert item.team1 == "Alpha"
    assert item.team2 == "Beta"
    assert item.score1 == 2
    assert item.score2 == 1
    assert item.winner == "team1"
    assert item.event_name == "Major 2026"
    assert item.finished_unix == 1783612800000
    assert item.url == "https://www.hltv.org/matches/999/alpha-vs-beta-major-2026"
    sched = item.to_scheduled()
    assert sched.status == "finished"
    assert sched.url == item.url


def test_match_detail_and_vrs_result_fixtures(fixtures_dir: Path) -> None:
    detail = matches.parse_match(
        _read_fixture(fixtures_dir, "match_detail_normal.html"),
        "1001",
        "https://www.hltv.org/matches/1001/alpha-vs-beta",
    )
    assert isinstance(detail, MatchDetail)
    assert detail.match_id == "1001"
    assert detail.team1 == "Alpha"
    assert detail.team2 == "Beta"
    assert detail.best_of == 3
    assert detail.is_lan is True
    assert detail.stage == "Grand Final"
    assert detail.event_id == "9002"
    assert detail.event_name == "Major 2026"
    assert len(detail.maps) == 1
    m0 = detail.maps[0]
    assert m0.name == "Mirage"
    assert m0.finished is True
    assert m0.team1_score == 13
    assert m0.team2_score == 8
    assert m0.winner == "team1"
    assert m0.picked_by == "team1"
    assert m0.halves == "(7:5; 6:3)"
    assert m0.mapstatsid == "777"
    assert len(m0.team1_players) == 1 and m0.team1_players[0].nick == "alice"
    assert m0.team1_players[0].rating == 1.35 and m0.team1_players[0].kd == "20-12"
    assert len(m0.team2_players) == 1 and m0.team2_players[0].nick == "bob"
    assert m0.team2_players[0].rating == 0.81 and m0.team2_players[0].kd == "12-20"
    assert detail.series1 == 1 and detail.series2 == 0 and detail.series_over is False
    assert detail.vrs is not None and detail.vrs.settled is False
    pair = detail.vrs.pair("Alpha", "Beta")
    assert pair is not None
    assert pair[0].win is not None and pair[0].win.rank_delta == 5
    assert pair[1].lose is not None and pair[1].lose.rank_delta == -2

    vrs_detail = matches.parse_match(_read_fixture(fixtures_dir, "match_vrs_result.html"), "1002")
    assert vrs_detail.team1 == "Alpha" and vrs_detail.team2 == "Beta"
    assert vrs_detail.vrs is not None and vrs_detail.vrs.settled is True
    vpair = vrs_detail.vrs.pair("Alpha", "Beta")
    assert vpair is not None
    assert vpair[0].name == "Alpha"
    assert vpair[0].win is not None and vpair[0].win.points == "+41pt"
    assert vpair[0].win.rank_delta == 7
    assert vpair[1].name == "Beta"
    assert vpair[1].win is not None and vpair[1].win.points == "-31pt"


def test_cloudflare_and_fields_missing_fixtures(fixtures_dir: Path) -> None:
    cf_html = _read_fixture(fixtures_dir, "cloudflare_challenge.html")
    for fn in (
        matches.parse_live_matches,
        matches.parse_upcoming_matches,
        matches.parse_results,
        matches.parse_lineup,
    ):
        with pytest.raises(ParseError) as exc_info:
            fn(cf_html)
        assert exc_info.value.code == "cloudflare_blocked"

    with pytest.raises(ParseError) as exc_info:
        matches.parse_match(cf_html, "1001")
    assert exc_info.value.code == "cloudflare_blocked"

    fm_html = _read_fixture(fixtures_dir, "fields_missing.html")
    assert matches.parse_results(fm_html) == []
    fm_detail = matches.parse_match(fm_html, "5")
    assert fm_detail.team1 == "" and fm_detail.team2 == ""
    assert len(fm_detail.maps) == 1
    assert fm_detail.maps[0].name == "Ancient"
    assert fm_detail.maps[0].finished is False
    assert fm_detail.best_of >= 3


# ————————————————————————— matches.py 专项回归测试 —————————————————————————


def test_live_vs_delayed_and_stale_upcoming_classification() -> None:
    now = time.time()
    past_10m_ms = int((now - 600) * 1000)
    future_10m_ms = int((now + 600) * 1000)

    html = f"""
    <html><body>
      <div class="liveMatchesSection">
        <div class="liveMatch">
          <a href="/matches/2001/vitality-vs-spirit"></a>
          <span class="match-time" data-unix="{past_10m_ms}">18:00</span>
          <span data-event-id="8001" data-event-headline="IEM Cologne"></span>
          <span class="match-teamname">Vitality</span>
          <span class="match-teamname">Spirit</span>
          <span class="match-meta">bo3</span>
        </div>
        <div class="live-match">
          <a href="/matches/2002/tba-vs-spirit"></a>
          <span class="match-teamname">TBA</span>
          <span class="match-teamname">Spirit</span>
        </div>
      </div>
      <div class="upcomingMatchesSection">
        <div class="upcomingMatch">
          <a href="/matches/2003/faze-vs-navi"></a>
          <span class="match-time" data-unix="{past_10m_ms}">18:00</span>
          <span data-event-id="8001" data-event-headline="IEM Cologne"></span>
          <span class="match-teamname">FaZe</span>
          <span class="match-teamname">NAVI</span>
          <span class="match-meta">bo3</span>
        </div>
        <div class="upcomingMatch">
          <a href="/matches/2004/g2-vs-tbd"></a>
          <span class="match-time" data-unix="{future_10m_ms}">18:30</span>
          <span class="match-teamname">G2</span>
          <span class="match-teamname">TBD</span>
        </div>
      </div>
      <!-- 30 分钟旧缓存页上的裸 .match 卡片：绝不能误判为直播 -->
      <div class="match">
        <a href="/matches/2005/mouz-vs-falcons"></a>
        <span class="match-time" data-unix="{past_10m_ms}">18:00</span>
        <span data-event-id="8001" data-event-headline="IEM Cologne"></span>
        <span class="match-teamname">MOUZ</span>
        <span class="match-teamname">Falcons</span>
      </div>
    </body></html>
    """
    live = matches.parse_live_matches(html, page_fetched_at=now - 1800)
    assert [m.match_id for m in live] == ["2001"]

    up_stale = matches.parse_upcoming_matches(html, page_fetched_at=now - 1800)
    assert {m.match_id for m in up_stale} == {"2003", "2005"}
    assert all(m.url.startswith("https://www.hltv.org/matches/") for m in up_stale)

    up_now = matches.parse_upcoming_matches(html)
    assert [m.match_id for m in up_now] == ["2003"]
    assert up_now[0].url == "https://www.hltv.org/matches/2003/faze-vs-navi"


def test_parse_results_rejects_negative_timestamps() -> None:
    html = """
    <html><body>
      <div class="result-con" data-zonedgrouping-entry-unix="-1000">
        <a href="/matches/888/alpha-vs-beta"></a>
        <span class="team team-won">Alpha</span>
        <span class="team">Beta</span>
        <span class="result-score">2 - 0</span>
      </div>
    </body></html>
    """
    assert matches.parse_results(html) == []


def test_parse_match_missing_skeleton_raises_parse_error() -> None:
    for broken in ("", "<html><body>404 Not Found</body></html>"):
        with pytest.raises(ParseError) as exc_info:
            matches.parse_match(broken, "9999")
        assert exc_info.value.code == "missing_skeleton"


def test_parse_match_bo3_without_veto_never_finishes_after_map1() -> None:
    html = """
    <html><body>
      <div class="team1-gradient"><span class="teamName">Vitality</span></div>
      <div class="team2-gradient"><span class="teamName">Spirit</span></div>
      <div class="mapholder">
        <span class="mapname">Mirage</span>
        <div class="results played">
          <div class="results-left won"><span class="results-team-score">13</span></div>
          <div class="results-right lost"><span class="results-team-score">9</span></div>
          <a href="/stats/matches/mapstatsid/101/x">STATS</a>
        </div>
      </div>
      <div class="mapholder"><span class="mapname">Inferno</span></div>
      <div class="mapholder"><span class="mapname">Nuke</span></div>
    </body></html>
    """
    detail = matches.parse_match(html, "3001")
    assert detail.best_of == 3
    assert detail.series1 == 1 and detail.series2 == 0
    assert detail.series_over is False


def test_parse_match_default_map_advantage_counts_toward_bo5_series() -> None:
    html = """
    <html><body>
      <div class="veto-box"><div class="preformatted-text">Best of 5 (LAN) * Grand Final</div></div>
      <div class="team1-gradient"><span class="teamName">Vitality</span></div>
      <div class="team2-gradient"><span class="teamName">FaZe</span></div>
      <div class="mapholder">
        <span class="mapname">Default</span>
        <div class="results played">
          <div class="results-left won"><span class="results-team-score">1</span></div>
          <div class="results-right lost"><span class="results-team-score">0</span></div>
        </div>
      </div>
      <div class="mapholder">
        <span class="mapname">Mirage</span>
        <div class="results played">
          <div class="results-left won"><span class="results-team-score">13</span></div>
          <div class="results-right lost"><span class="results-team-score">7</span></div>
          <a href="/stats/matches/mapstatsid/201/x">STATS</a>
        </div>
      </div>
      <div class="mapholder">
        <span class="mapname">Inferno</span>
        <div class="results played">
          <div class="results-left won"><span class="results-team-score">13</span></div>
          <div class="results-right lost"><span class="results-team-score">10</span></div>
          <a href="/stats/matches/mapstatsid/202/x">STATS</a>
        </div>
      </div>
    </body></html>
    """
    detail = matches.parse_match(html, "3002")
    assert detail.best_of == 5
    assert detail.series1 == 3 and detail.series2 == 0
    assert detail.series_over is True


def test_parse_match_simulated_veto_and_veto_picks_edge_cases() -> None:
    html = """
    <html><body>
      <div class="veto-box"><div class="preformatted-text">BO3 (LAN)</div></div>
      <div class="veto-box simulated-veto">1. Vitality picked Inferno</div>
      <div class="veto-box">Simulated Veto: 1. FaZe picked Nuke</div>
      <div class="veto-box">
        <div class="padding">
          <div>1. Vitality Picked Dust-2.</div>
          <div>2. FaZe PICKED Anubis (Vitality chose CT).</div>
          <div>3. Ancient-2 was left over.</div>
        </div>
      </div>
      <div class="team1-gradient"><span class="teamName">Vitality</span></div>
      <div class="team2-gradient"><span class="teamName">FaZe</span></div>
      <div class="mapholder simulated-map"><span class="mapname">Inferno</span></div>
      <div class="mapholder"><span class="mapname">Dust-2</span></div>
      <div class="mapholder"><span class="mapname">Anubis</span></div>
      <div class="mapholder"><span class="mapname">Ancient-2</span></div>
    </body></html>
    """
    detail = matches.parse_match(html, "3003")
    assert detail.best_of == 3
    assert [m.name for m in detail.maps] == ["Dust-2", "Anubis", "Ancient-2"]
    assert [m.picked_by for m in detail.maps] == ["team1", "team2", "decider"]


def test_map_players_selects_traditional_rating_over_hidden_eco_adjusted() -> None:
    html = """
    <html><body>
      <div class="veto-box"><div class="preformatted-text">Best of 1</div></div>
      <div class="team1-gradient"><span class="teamName">Vitality</span></div>
      <div class="team2-gradient"><span class="teamName">FaZe</span></div>
      <div class="mapholder">
        <span class="mapname">Mirage</span>
        <div class="results played">
          <div class="results-left won"><span class="results-team-score">13</span></div>
          <div class="results-right lost"><span class="results-team-score">5</span></div>
          <a href="/stats/matches/mapstatsid/555/v-vs-f">STATS</a>
        </div>
      </div>
      <div id="555-content">
        <table class="totalstats">
          <tr>
            <td class="players"><a href="/player/11893/zywoo"><span class="player-nick">ZywOo</span></a></td>
            <td class="kd eco-adjusted-data hidden">99-1</td>
            <td class="kd traditional-data">24-10</td>
            <td class="rating eco-adjusted-data hidden">1.99</td>
            <td class="rating traditional-data">1.52</td>
          </tr>
        </table>
        <table class="totalstats">
          <tr>
            <td class="players"><span class="player-nick">karrigan</span></td>
            <td class="kd hidden">1-99</td>
            <td class="kd">10-20</td>
            <td class="rating hidden">0.10</td>
            <td class="rating">0.72</td>
          </tr>
        </table>
      </div>
    </body></html>
    """
    detail = matches.parse_match(html, "3004")
    p1 = detail.maps[0].team1_players[0]
    p2 = detail.maps[0].team2_players[0]
    assert p1.nick == "ZywOo" and p1.rating == 1.52 and p1.kd == "24-10" and p1.player_id == "11893"
    assert p2.nick == "karrigan" and p2.rating == 0.72 and p2.kd == "10-20"


def test_parse_vrs_requires_explicit_settled_and_applies_falling_sign() -> None:
    html = """
    <html><body>
      <span class="headline">VRS forecast</span>
      <div class="vrs-forecast-container">
        <div class="vrs-forecast-team-name">Alpha</div>
        <div class="vrs-forecast-team-name">Beta</div>
        <div class="vrs-forecast-left-numbers">
          <div class="vrs-forecast-header current">current</div>
          <div class="vrs-forecast-numbers-wrapper">
            <div class="vrs-forecast-points">1500pt</div>
            <div class="vrs-forecast-ranking unchanged">#5</div>
          </div>
          <div class="vrs-forecast-numbers-wrapper">
            <div class="vrs-forecast-points">1400pt</div>
            <div class="vrs-forecast-ranking unchanged">#8</div>
          </div>
        </div>
        <div class="vrs-forecast-middle">
          <div class="vrs-forecast-header win-header">If team wins</div>
          <div class="vrs-forecast-numbers-wrapper">
            <div class="vrs-forecast-points">-15pt</div>
            <div class="vrs-forecast-ranking falling">#7</div>
            <span class="vrs-forecast-small-points">2</span>
          </div>
          <div class="vrs-forecast-numbers-wrapper">
            <div class="vrs-forecast-points">+20pt</div>
            <div class="vrs-forecast-ranking rising">#6</div>
            <span class="vrs-forecast-small-points">2</span>
          </div>
        </div>
      </div>
    </body></html>
    """
    vrs = matches.parse_vrs(html)
    assert vrs is not None
    assert vrs.settled is False
    assert vrs.rows[0].win is not None and vrs.rows[0].win.rank_delta == -2
    assert vrs.rows[1].win is not None and vrs.rows[1].win.rank_delta == 2


# ————————————————————————— rss.py 测试 —————————————————————————


def test_parse_rss_strict_xml_validation(fixtures_dir: Path) -> None:
    cf_html = _read_fixture(fixtures_dir, "cloudflare_challenge.html")
    with pytest.raises(ParseError) as exc_info:
        rss.parse_rss(cf_html)
    assert exc_info.value.code == "cloudflare_blocked"

    for invalid in (
        "",
        "   ",
        "<!doctype html><html><body>502 Bad Gateway</body></html>",
        "<html><body><p>Not RSS</p></body></html>",
        "<rss><channel><item><broken></rss>",
        "<error><code>403</code></error>",
        "<rss version='2.0'></rss>",
    ):
        with pytest.raises(ParseError):
            rss.parse_rss(invalid)


def test_parse_rss_utc_normalization_and_clean_text() -> None:
    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
      <channel>
        <title>HLTV News</title>
        <item>
          <guid>https://www.hltv.org/news/40001/a</guid>
          <title>donk &amp;amp; m0NESY: rating &amp;lt; 1.0 and ADR &amp;gt; 80</title>
          <description>&amp;lt;p&amp;gt;First&amp;lt;/p&amp;gt;&amp;lt;p&amp;gt;&amp;lt;b&amp;gt;donk&amp;lt;/b&amp;gt;'s stats &amp;lt; 2.0 &amp;amp; &amp;gt; 1.0&amp;lt;/p&amp;gt;</description>
          <link>https://www.hltv.org/news/40001/a</link>
          <pubDate>Mon, 20 Dec 2026 12:00:00 +0200</pubDate>
          <media:content url="https://img-cdn.hltv.org/gallerypicture/123.jpg" />
        </item>
        <item>
          <guid>https://www.hltv.org/news/40002/b</guid>
          <title>&lt;b&gt;Vitality&lt;/b&gt; win Major</title>
          <description>Naive timestamp test</description>
          <link>/news/40002/b</link>
          <pubDate>Mon, 20 Dec 2026 09:00:00</pubDate>
        </item>
      </channel>
    </rss>
    """
    items = rss.parse_rss(xml_text)
    assert len(items) == 2
    assert isinstance(items[0], NewsItem)
    assert items[0].title == "donk & m0NESY: rating < 1.0 and ADR > 80"
    assert items[0].description == "First donk's stats < 2.0 & > 1.0"
    assert items[0].image_url == "https://img-cdn.hltv.org/gallerypicture/123.jpg"
    assert items[0].pub_time == datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    assert items[1].pub_time == datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
    assert items[1].link == "https://www.hltv.org/news/40002/b"
    # offset-naive 与 offset-aware 统一为 UTC 后可直接比较
    assert items[0].pub_time > items[1].pub_time

    assert rss._clean_text("rating < 1.0 and ADR > 80") == "rating < 1.0 and ADR > 80"
    assert rss._clean_text("&amp;lt;p&amp;gt;Hello &amp;amp; World&amp;lt;/p&amp;gt;") == "Hello & World"
    assert rss._clean_text("<script>alert(1)</script><p>Safe</p>") == "Safe"


@pytest.mark.parametrize(
    ("headline", "expected"),
    [
        ("Valve releases CS2 update", "综合"),
        ("CS2 update released with new patch notes", "综合"),
        ("ESL releases IEM Cologne schedule", "综合"),
        ("4 teams left", "综合"),
        ("Only 4 teams left at Budapest Major", "综合"),
        ("Train returns", "综合"),
        ("Train returns to Active Duty map pool", "综合"),
        ("IEM returns to Katowice in 2026", "综合"),
        ("s1mple returns to action at IEM Dallas", "综合"),
        ("Vitality join Spirit in the semi-finals", "综合"),
        ("NAVI show signs of life against Vitality", "综合"),
        ("G2 leave the tournament in 9-12th place", "综合"),
        ("Official: Falcons bench Magisk", "下放/替补"),
        ("s1mple to stand in for FaZe at IEM Dallas", "下放/替补"),
        ("G2 demote HooXi to inactive roster", "下放/替补"),
        ("Official: NiKo leaves G2", "离队"),
        ("ropz departs FaZe", "离队"),
        ("Astralis part ways with br0", "离队"),
        ("Liquid release skullz", "离队"),
        ("Complexity releases CS2 roster", "离队"),
        ("NiKo has left G2", "离队"),
        ("Vitality sign ropz", "签约/加入"),
        ("Official: m0NESY joins Falcons", "签约/加入"),
        ("MOUZ promote xertioN from NXT", "签约/加入"),
        ("FURIA acquire molodoy", "签约/加入"),
        ("G2 complete roster with HeavyGod", "签约/加入"),
        ("dev1ce returns to Astralis", "签约/加入"),
    ],
)
def test_classify_news_category(headline: str, expected: str) -> None:
    assert rss.classify_news_category(headline) == expected


def test_parse_llm_translation_strips_think_and_markdown() -> None:
    t1, s1 = rss.parse_llm_translation(
        "<think>step 1\nstep 2</think>\n"
        "**标题**：**Falcons 签下 m0NESY**\n"
        "**总结**：Falcons 正式签下狙击手 m0NESY。他将出战下一届大赛。",
        "fb_title",
        "fb_summary",
    )
    assert t1 == "Falcons 签下 m0NESY"
    assert s1 == "Falcons 正式签下狙击手 m0NESY。他将出战下一届大赛。"

    assert rss.parse_llm_translation("<think>unclosed reasoning", "fb_t", "fb_s") == (
        "fb_t",
        "fb_s",
    )
    assert rss.parse_llm_translation(
        "```markdown\n**标题：** Vitality 夺冠\n**总结：** 决赛 3-0 横扫对手。\n```",
        "fb_t",
        "fb_s",
    ) == ("Vitality 夺冠", "决赛 3-0 横扫对手。")
    assert rss.parse_llm_translation(
        "**标题：Falcons 签下 m0NESY**\n**总结：官宣加盟。**",
        "fb_t",
        "fb_s",
    ) == ("Falcons 签下 m0NESY", "官宣加盟。")
    assert rss.parse_llm_translation("", "fb_t", "fb_s") == ("fb_t", "fb_s")
