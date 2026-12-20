"""Comprehensive tests for v2.0 MatchTrackerService and FinaleService."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.config import Config
from core.domain.models import CN_TZ, LiveMatch, MapResult, MatchDetail, RankingEntry
from core.services import finale_service as finale_mod
from core.services import tracker as tracker_mod
from core.services.finale_service import FinaleService
from core.services.tracker import MatchTrackerService
from core.storage import StorageBundle

PNG_DUMMY = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class FakeRenderer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.fail_when: Any = None

    async def render(self, html: str, *, min_width: int = 920) -> bytes:
        self.calls.append((html, min_width))
        if callable(self.fail_when) and self.fail_when(html):
            raise RuntimeError("simulated render failure")
        return PNG_DUMMY


class FakeFetcher:
    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        self.get_html_calls: list[dict[str, Any]] = []
        self.vrs_official: tuple[list[RankingEntry], str] | None = None
        self.vrs_official_calls: int = 0
        self.logo_calls: list[list[str]] = []
        self.closed = False

    async def get_html(
        self,
        url: str,
        wait_selector: str = "body",
        max_age: float = 0,
        stale_age: float = 0,
        priority: str = "user",
        *,
        allow_fallback: bool = True,
        allow_browser_fallback: bool | None = None,
    ) -> str | None:
        self.get_html_calls.append(
            {
                "url": url,
                "max_age": max_age,
                "stale_age": stale_age,
                "priority": priority,
            }
        )
        return self.pages.get(url)

    async def fetch_search(self, term: str, priority: str = "user") -> str | None:
        return None

    async def fetch_conditional_text(self, url: str, **kwargs: Any) -> Any:
        return None

    async def fetch_bytes(self, url: str, **kwargs: Any) -> bytes | None:
        return None

    async def get_logos(
        self, warm_url: str, logo_urls: list[str], priority: str = "warm"
    ) -> dict[str, bytes]:
        self.logo_calls.append(list(logo_urls))
        return {}

    def spawn_logos(
        self, warm_url: str, logo_urls: list[str], priority: str = "warm"
    ) -> None:
        self.logo_calls.append(list(logo_urls))

    async def fetch_vrs_official(
        self, *, request_timeout: float = 8.0
    ) -> list[RankingEntry] | None:
        return self.vrs_official[0] if self.vrs_official is not None else None

    async def fetch_vrs_official_snapshot(
        self, *, request_timeout: float = 8.0
    ) -> tuple[list[RankingEntry], str] | None:
        self.vrs_official_calls += 1
        return self.vrs_official

    async def check_health(self, url: str = "") -> Any:
        return None

    def backoff_remaining_seconds(self) -> float:
        return 0.0

    def status_snapshot(self) -> dict[str, Any]:
        return {}

    def maybe_log_metrics(self) -> None:
        pass

    async def shutdown(self) -> None:
        self.closed = True

    async def close(self) -> None:
        self.closed = True


def _make_match_html(
    *,
    event_id: str = "8001",
    event_name: str = "IEM Katowice",
    team1: str = "Vitality",
    team2: str = "Spirit",
    best_of: int = 3,
    stage: str = "Playoffs",
    maps: list[dict[str, Any]],
) -> str:
    mh_parts: list[str] = []
    stats_parts: list[str] = []
    for m in maps:
        name = m["name"]
        s1 = m.get("s1")
        s2 = m.get("s2")
        winner = m.get("winner")
        msid = m.get("msid")
        played_cls = "results played" if m.get("played", True) else "results"
        l_cls = "results-left won" if winner == "team1" else "results-left"
        r_cls = "results-right won" if winner == "team2" else "results-right"
        stats_link = f'<a href="/stats/matches/mapstatsid/{msid}/x">Stats</a>' if msid else ""
        s1_html = f'<div class="results-team-score">{s1}</div>' if s1 is not None else ""
        s2_html = f'<div class="results-team-score">{s2}</div>' if s2 is not None else ""
        mh_parts.append(
            f"""
            <div class="mapholder">
              <div class="mapname">{name}</div>
              <div class="{played_cls}">
                <div class="{l_cls}">{s1_html}</div>
                <div class="results-center-half-score">(6:6; 7:2)</div>
                <div class="{r_cls}">{s2_html}</div>
              </div>
              {stats_link}
            </div>
            """
        )
        if msid and m.get("ratings", True):
            stats_parts.append(
                f"""
                <div id="{msid}-content">
                  <table class="totalstats">
                    <tr>
                      <td class="players"><a href="/player/11893/zywoo"><span class="player-nick">ZywOo</span></a></td>
                      <td class="kd traditional-data">22-12</td>
                      <td class="rating traditional-data">1.45</td>
                    </tr>
                  </table>
                  <table class="totalstats">
                    <tr>
                      <td class="players"><a href="/player/21167/donk"><span class="player-nick">donk</span></a></td>
                      <td class="kd traditional-data">18-16</td>
                      <td class="rating traditional-data">1.12</td>
                    </tr>
                  </table>
                </div>
                """
            )
    return f"""
    <html><body>
      <div class="timeAndEvent">
        <div class="event"><a href="/events/{event_id}/iem-katowice">{event_name}</a></div>
      </div>
      <div class="team1-gradient"><div class="teamName">{team1}</div></div>
      <div class="team2-gradient"><div class="teamName">{team2}</div></div>
      <div class="veto-box"><div class="preformatted-text">Best of {best_of} (LAN) * {stage}</div></div>
      {''.join(mh_parts)}
      {''.join(stats_parts)}
    </body></html>
    """


def _make_events_html(events: list[tuple[str, str, str, int, int]]) -> str:
    feat: list[str] = []
    cards: list[str] = []
    for eid, slug, name, start_ms, end_ms in events:
        feat.append(f'<a href="/events/{eid}/{slug}"><div class="event-name">{name}</div></a>')
        cards.append(
            f"""
            <a class="big-event" href="/events/{eid}/{slug}">
              <div class="big-event-name">{name}</div>
              <div class="additional-info">
                <div class="col-value col-date">
                  <span data-unix="{start_ms}">May 1</span> - <span data-unix="{end_ms}">May 10</span>
                </div>
                <table><tr>
                  <td class="col-value">May 1-10</td>
                  <td class="col-value">$1,000,000</td>
                  <td class="col-value">16</td>
                </tr></table>
              </div>
            </a>
            """
        )
    return (
        f'<html><body><div id="FEATURED">{"".join(feat)}</div>'
        f'<div class="events-month">{"".join(cards)}</div></body></html>'
    )


def _make_matches_html(
    live: list[tuple[str, str, str, str, str]],
    upcoming: list[tuple[str, str, str, str, str, int]] | None = None,
) -> str:
    live_html: list[str] = []
    for mid, eid, ename, t1, t2 in live:
        live_html.append(
            f"""
            <div class="liveMatch">
              <a href="/matches/{mid}/{t1.lower()}-vs-{t2.lower()}">
                <div data-event-id="{eid}" data-event-headline="{ename}">{ename}</div>
                <div class="match-teamname">{t1}</div>
                <div class="match-teamname">{t2}</div>
                <div class="match-meta">bo3</div>
                <div class="match-time-live">LIVE</div>
              </a>
            </div>
            """
        )
    up_html: list[str] = []
    for mid, eid, ename, t1, t2, ts_ms in upcoming or []:
        up_html.append(
            f"""
            <div class="upcomingMatch">
              <a href="/matches/{mid}/{t1.lower()}-vs-{t2.lower()}">
                <div data-event-id="{eid}" data-event-headline="{ename}">{ename}</div>
                <div class="match-teamname">{t1}</div>
                <div class="match-teamname">{t2}</div>
                <div class="match-meta">bo3</div>
                <div class="match-time" data-unix="{ts_ms}">18:00</div>
              </a>
            </div>
            """
        )
    return f"<html><body>{''.join(live_html)}{''.join(up_html)}</body></html>"


def _make_results_html(rows: list[tuple[str, str, str, str, str, int, int, int]]) -> str:
    parts: list[str] = []
    for mid, slug, ename, t1, t2, s1, s2, ts_ms in rows:
        parts.append(
            f"""
            <div class="result-con" data-zonedgrouping-entry-unix="{ts_ms}">
              <a href="/matches/{mid}/{t1.lower()}-vs-{t2.lower()}-{slug}">
                <div class="team1"><div class="team">{t1}</div></div>
                <div class="team2"><div class="team">{t2}</div></div>
                <div class="result-score"><span>{s1}</span> - <span>{s2}</span></div>
                <div class="event-name">{ename}</div>
                <div class="map-text">bo3</div>
              </a>
            </div>
            """
        )
    return f"<html><body><div class='results-all'>{''.join(parts)}</div></body></html>"


def _make_event_page_html(
    *,
    eid: str,
    slug: str,
    name: str,
    ended: bool = False,
    stage_completed: bool = True,
    with_swiss: bool = True,
    with_champion: bool = False,
    champion_name: str = "Vitality",
    linked: list[tuple[str, str, str, int, int]] | None = None,
    teams_extra: list[tuple[str, str]] | None = None,
    end_ms: int = 0,
    include_mvp: bool = True,
) -> str:
    swiss_html = ""
    if with_swiss:
        adv_teams = [
            ("3-0", ["Vitality", "Spirit"]),
            ("3-1", ["NAVI", "MOUZ", "FaZe"]),
            ("3-2", ["G2", "FURIA", "Aurora" if stage_completed else "TBD"]),
        ]
        elim_teams = [
            ("2-3", ["Liquid", "Astralis", "HEROIC"]),
            ("1-3", ["Falcons", "MongolZ", "VP"]),
            ("0-3", ["TYLOO", "B8"]),
        ]

        def _bucket(cls: str, items: list[tuple[str, list[str]]]) -> str:
            blocks: list[str] = []
            for rec, tlist in items:
                t_nodes = "".join(
                    f'<div class="swiss-visual-team">'
                    f'<img title="{tn}" src="https://img-cdn.hltv.org/teamlogo/{tn}.svg"></div>'
                    for tn in tlist
                )
                blocks.append(
                    f'<div class="swiss-visual-matchups-title">{rec}</div>'
                    f'<div class="swiss-matchups-team-wrapper">{t_nodes}</div>'
                )
            return (
                f'<div class="swiss-visual-column">'
                f'<div class="swiss-visual-matchups-wrapper {cls}">{"".join(blocks)}</div>'
                f"</div>"
            )

        swiss_html = (
            '<div class="swiss-visual-container">'
            + _bucket("advanced", adv_teams)
            + _bucket("eliminated", elim_teams)
            + "</div>"
        )

    linked_html = ""
    if linked:
        l_parts = [
            f'<a class="linked-event" href="/events/{leid}/{lslug}">'
            f'<div class="linked-event-title">{llabel}</div>'
            f'<div class="linked-event-info">'
            f'<span data-unix="{ls}">Jun 1</span><span data-unix="{le}">Jun 20</span>'
            f"</div></a>"
            for leid, lslug, llabel, ls, le in linked
        ]
        linked_html = f'<div class="linked-events-container">{"".join(l_parts)}</div>'

    date_html = (
        f'<div class="eventdate"><span data-unix="{end_ms - 86400_000}">Jun 1</span> - '
        f'<span data-unix="{end_ms}">Jun 10</span></div>'
        if end_ms
        else ""
    )
    status_html = (
        '<div class="event-hub-indicator">Event ended</div>'
        if ended
        else '<div class="event-hub-indicator">Ongoing</div>'
    )
    place_html = ""
    if with_champion:
        place_html = f"""
        <div class="placements">
          <div class="placement"><div>1st</div>
            <div class="team"><a href="/team/9565/vitality">{champion_name}</a></div>
            <div class="prize">$500,000</div></div>
          <div class="placement"><div>2nd</div>
            <div class="team"><a href="/team/7020/spirit">Spirit</a></div>
            <div class="prize">$170,000</div></div>
        </div>
        """
    mvp_html = ""
    if with_champion and include_mvp:
        mvp_html = """
        <div class="mvp-box">
          <a href="/player/11893/zywoo">Mathieu 'ZywOo' Herbaut</a>
          <div>Rating 3.0: 1.38</div>
        </div>
        <div class="standard-box evp">
          <div class="evp-wrapper">
            <a href="/player/21167/donk"><span class="evp-name-top">donk</span></a>
            <span class="evp-rating-number">1.30</span>
          </div>
        </div>
        """
    tbox_html = "".join(
        f'<div class="team-box"><div class="team-name">'
        f'<a href="/team/{tid}/{tn.lower()}">{tn}</a></div></div>'
        for tid, tn in (teams_extra or [])
    )
    return f"""
    <html><head><link rel="canonical" href="https://www.hltv.org/events/{eid}/{slug}"></head>
    <body>
      <div class="event-header-component">
        <div class="event-hub-title">{name}</div>
        {date_html}
        {status_html}
      </div>
      {linked_html}
      {tbox_html}
      {place_html}
      {mvp_html}
      {swiss_html}
    </body></html>
    """


# ———————————————————— MatchTrackerService Tests ————————————————————


def test_zero_module_level_mutable_state() -> None:
    for mod in (tracker_mod, finale_mod):
        for name, value in vars(mod).items():
            if name.startswith("__"):
                continue
            assert not isinstance(value, (list, set)), f"Mutable global {mod.__name__}.{name}"
            if isinstance(value, dict):
                assert name.isupper(), f"Mutable dict global {mod.__name__}.{name}"


def test_concise_mode_backstop_and_late_rating_only_pushes_deciding_map(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            await storage.catalog.update_whitelist([("8001", "iem-katowice", "IEM Katowice")])
            await storage.subs.subscribe(100)
            await storage.subs.set_group_subscription_mode(100, "full")
            await storage.subs.subscribe(200)
            await storage.subs.set_group_subscription_mode(200, "concise")

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            tracker = MatchTrackerService(cfg, storage, fetcher, renderer)

            # Backstop: completed 2-0 BO3 with both maps unpushed -> concise gets ONLY Map 2.
            url = "https://www.hltv.org/matches/5001/vitality-vs-spirit"
            fetcher.pages[url] = _make_match_html(
                maps=[
                    {"name": "Mirage", "s1": 13, "s2": 8, "winner": "team1", "msid": "101"},
                    {"name": "Inferno", "s1": 13, "s2": 9, "winner": "team1", "msid": "102"},
                ]
            )
            lm = LiveMatch(match_id="5001", url=url, event_id="8001", event_name="IEM Katowice")
            tracker._followed["5001"] = lm
            await tracker.follow_match(lm, now=1_700_000_000.0)

            d_map1 = await storage.outbox.list_deliveries("map:5001:101")
            d_map2 = await storage.outbox.list_deliveries("map:5001:102")
            assert {d.group_id for d in d_map1} == {100}
            assert {d.group_id for d in d_map2} == {100, 200}
            assert await storage.catalog.is_done("5001")

            # Late rating: Map 1 rating arrives on the same poll Map 2 finishes (series_over=True).
            url2 = "https://www.hltv.org/matches/5002/vitality-vs-spirit"
            fetcher.pages[url2] = _make_match_html(
                maps=[
                    {"name": "Ancient", "s1": 13, "s2": 11, "winner": "team1", "msid": "201", "ratings": False},
                    {"name": "Nuke", "s1": 9, "s2": 8, "played": False},
                ]
            )
            lm2 = LiveMatch(match_id="5002", url=url2, event_id="8001", event_name="IEM Katowice")
            tracker._followed["5002"] = lm2
            await tracker.follow_match(lm2, now=1_700_001_000.0)
            assert await storage.outbox.get_batch("map:5002:201") is None  # waiting for rating

            # Both Map 1 ratings AND Map 2 finish on next poll -> concise STILL gets ONLY Map 2!
            fetcher.pages[url2] = _make_match_html(
                maps=[
                    {"name": "Ancient", "s1": 13, "s2": 11, "winner": "team1", "msid": "201", "ratings": True},
                    {"name": "Nuke", "s1": 13, "s2": 10, "winner": "team1", "msid": "202", "ratings": True},
                ]
            )
            await tracker.follow_match(lm2, now=1_700_001_120.0)
            assert {d.group_id for d in await storage.outbox.list_deliveries("map:5002:201")} == {100}
            assert {d.group_id for d in await storage.outbox.list_deliveries("map:5002:202")} == {100, 200}

    asyncio.run(_run())


def test_concise_mode_recovers_when_deciding_map_finishes_before_series_over(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            await storage.catalog.update_whitelist([("8001", "iem-katowice", "IEM Katowice")])
            await storage.subs.subscribe(100)
            await storage.subs.set_group_subscription_mode(100, "full")
            await storage.subs.subscribe(200)
            await storage.subs.set_group_subscription_mode(200, "concise")

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            tracker = MatchTrackerService(cfg, storage, fetcher, renderer)

            url = "https://www.hltv.org/matches/5010/vitality-vs-spirit"
            # Poll T: deciding map finished=True while series_over is still False (best_of=5)
            fetcher.pages[url] = _make_match_html(
                best_of=5,
                maps=[
                    {"name": "Mirage", "s1": 13, "s2": 7, "winner": "team1", "msid": "511"},
                    {"name": "Nuke", "s1": 13, "s2": 10, "winner": "team1", "msid": "512"},
                ],
            )
            lm = LiveMatch(match_id="5010", url=url, event_id="8001", event_name="IEM Katowice")
            tracker._followed["5010"] = lm
            await tracker.follow_match(lm, now=1_700_000_100.0)
            assert {d.group_id for d in await storage.outbox.list_deliveries("map:5010:512")} == {100}
            assert "5010" in tracker._followed

            # Poll T+1: HLTV flips series_over=True (best_of=3) -> concise group gets Map 2!
            fetcher.pages[url] = _make_match_html(
                best_of=3,
                maps=[
                    {"name": "Mirage", "s1": 13, "s2": 7, "winner": "team1", "msid": "511"},
                    {"name": "Nuke", "s1": 13, "s2": 10, "winner": "team1", "msid": "512"},
                ],
            )
            await tracker.follow_match(lm, now=1_700_000_200.0)
            assert {d.group_id for d in await storage.outbox.list_deliveries("map:5010:512")} == {
                100,
                200,
            }
            assert await storage.catalog.is_done("5010")
            assert "5010" not in tracker._followed

    asyncio.run(_run())


def test_payload_first_outbox_zero_null_orphans_on_render_failure(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            await storage.catalog.update_whitelist([("8001", "iem-katowice", "IEM Katowice")])
            await storage.subs.subscribe(100)
            await storage.subs.add_target(100, 42, "team", "vitality", "Vitality")

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            renderer.fail_when = lambda _h: True
            tracker = MatchTrackerService(cfg, storage, fetcher, renderer)

            url = "https://www.hltv.org/matches/5020/vitality-vs-spirit"
            fetcher.pages[url] = _make_match_html(
                best_of=1,
                maps=[{"name": "Dust2", "s1": 13, "s2": 5, "winner": "team1", "msid": "521"}],
            )
            lm = LiveMatch(match_id="5020", url=url, event_id="8001", event_name="IEM Katowice")
            tracker._followed["5020"] = lm
            await tracker.follow_match(lm, now=1_700_000_300.0)

            assert await storage.outbox.get_batch("map:5020:521") is None
            assert (await storage.outbox.overview())["batches"] == 0
            assert not await storage.catalog.already_pushed("5020", "521")
            assert "5020" in tracker._followed

            renderer.fail_when = None
            await tracker.follow_match(lm, now=1_700_000_360.0)
            batch = await storage.outbox.get_batch("map:5020:521")
            assert batch is not None and batch.payload_path is not None
            assert await storage.catalog.is_done("5020")

    asyncio.run(_run())


def test_prune_stuck_follows_tracks_real_progress_and_expires_pending_since(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False, cs2_stuck_follow_hours=4.0)
        async with StorageBundle(tmp_path) as storage:
            await storage.catalog.update_whitelist([("8001", "iem-katowice", "IEM Katowice")])
            await storage.subs.subscribe(100)

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            tracker = MatchTrackerService(cfg, storage, fetcher, renderer)

            t0 = 1_700_000_000.0
            # Match A: static non-empty .mapholder + stuck _pending_since -> MUST prune at > 4h.
            url_a = "https://www.hltv.org/matches/5031/vitality-vs-spirit"
            fetcher.pages[url_a] = _make_match_html(
                maps=[{"name": "Ancient", "s1": 5, "s2": 3, "played": False}]
            )
            lm_a = LiveMatch(match_id="5031", url=url_a, event_id="8001", event_name="IEM Katowice")
            tracker._followed["5031"] = lm_a
            tracker._followed_since["5031"] = t0
            tracker._last_progress_at["5031"] = t0
            tracker._pending_since["5031:ghost"] = t0

            # Match B: score progresses at t0 + 3.5h -> MUST NOT prune at t0 + 4.1h.
            url_b = "https://www.hltv.org/matches/5032/navi-vs-faze"
            fetcher.pages[url_b] = _make_match_html(
                team1="NAVI",
                team2="FaZe",
                maps=[{"name": "Mirage", "s1": 5, "s2": 3, "played": False}],
            )
            lm_b = LiveMatch(match_id="5032", url=url_b, event_id="8001", event_name="IEM Katowice")
            tracker._followed["5032"] = lm_b
            tracker._followed_since["5032"] = t0
            tracker._last_progress_at["5032"] = t0

            await tracker.follow_match(lm_a, now=t0 + 3600.0)
            await tracker.follow_match(lm_a, now=t0 + 7200.0)
            assert tracker._last_progress_at["5031"] == t0

            await tracker.follow_match(lm_b, now=t0 + 3600.0)
            fetcher.pages[url_b] = _make_match_html(
                team1="NAVI",
                team2="FaZe",
                maps=[{"name": "Mirage", "s1": 8, "s2": 4, "played": False}],
            )
            await tracker.follow_match(lm_b, now=t0 + 3.5 * 3600.0)
            assert tracker._last_progress_at["5032"] == t0 + 3.5 * 3600.0

            pruned = tracker._prune_stuck_follows(t0 + 4.1 * 3600.0)
            assert "5031" in pruned
            assert "5031" not in tracker._followed
            assert "5031:ghost" not in tracker._pending_since
            assert "5032" not in pruned
            assert "5032" in tracker._followed

    asyncio.run(_run())


def test_night_mute_does_not_blacklist_non_top_tier_match(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False, cs2_sub_any_tier=True)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(300)
            await storage.subs.set_group_mute(300, True, "23:00", "08:00")
            await storage.subs.add_target(300, 9001, "team", "team alpha", "Team Alpha")

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            tracker = MatchTrackerService(cfg, storage, fetcher, renderer)

            muted_ts = datetime(2026, 6, 1, 2, 0, 0, tzinfo=CN_TZ).timestamp()
            # Eligible group is night-muted -> MUST NOT be added to _no_recipient_matches
            url_m = "https://www.hltv.org/matches/6001/alpha-vs-beta"
            fetcher.pages[url_m] = _make_match_html(
                event_id="7777",
                event_name="Tier3 Cup",
                team1="Team Alpha",
                team2="Team Beta",
                maps=[{"name": "Anubis", "s1": 3, "s2": 2, "played": False}],
            )
            lm_m = LiveMatch(match_id="6001", url=url_m, event_id="7777", event_name="Tier3 Cup")
            tracker._followed["6001"] = lm_m
            await tracker.follow_match(lm_m, now=muted_ts)
            assert "6001" not in tracker._no_recipient_matches

            # Unsubscribed non-top-tier match -> SHOULD be blacklisted and dropped
            url_u = "https://www.hltv.org/matches/6002/gamma-vs-delta"
            fetcher.pages[url_u] = _make_match_html(
                event_id="7777",
                event_name="Tier3 Cup",
                team1="Team Gamma",
                team2="Team Delta",
                maps=[{"name": "Anubis", "s1": 3, "s2": 2, "played": False}],
            )
            lm_u = LiveMatch(match_id="6002", url=url_u, event_id="7777", event_name="Tier3 Cup")
            tracker._followed["6002"] = lm_u
            await tracker.follow_match(lm_u, now=muted_ts)
            assert "6002" in tracker._no_recipient_matches
            assert "6002" not in tracker._followed

    asyncio.run(_run())


def test_startup_ordering_and_fair_scheduling_no_starvation(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False, cs2_live_poll_interval=1)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(101)

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            now_ms = int(time.time() * 1000)
            fetcher.pages["https://www.hltv.org/events"] = _make_events_html(
                [("8001", "iem-katowice", "IEM Katowice", now_ms - 86400_000, now_ms + 86400_000)]
            )
            fetcher.pages["https://www.hltv.org/matches"] = _make_matches_html(
                [("9001", "8001", "IEM Katowice", "Vitality", "Spirit")]
            )
            fetcher.pages["https://www.hltv.org/results"] = _make_results_html([])

            finale_calls: list[float] = []

            class DummyFinale:
                async def note_watched_event(self, *args: Any, **kwargs: Any) -> None:
                    pass

                async def check_due_events(self, *, now: float | None = None) -> bool:
                    finale_calls.append(float(now or 0.0))
                    return True

            tracker = MatchTrackerService(
                cfg, storage, fetcher, renderer, finale_service=DummyFinale()
            )

            # Startup ordering: initial refresh_whitelist runs BEFORE first scan_live
            await tracker.poll_once(now=1_700_000_000.0)
            urls = [c["url"] for c in fetcher.get_html_calls]
            assert urls[0] == "https://www.hltv.org/events"
            assert urls[1] == "https://www.hltv.org/matches"
            assert "9001" in tracker._followed

            # Fair scheduling: 5 constantly-due live matches MUST NOT starve backstop or finale
            for mid in ("9001", "9002", "9003", "9004", "9005"):
                u = (
                    "https://www.hltv.org/matches/9001/vitality-vs-spirit"
                    if mid == "9001"
                    else f"https://www.hltv.org/matches/{mid}/a-vs-b"
                )
                fetcher.pages[u] = _make_match_html(
                    maps=[{"name": "Mirage", "s1": 7, "s2": 6, "played": False}]
                )
                tracker._followed[mid] = LiveMatch(match_id=mid, url=u, event_id="8001")

            tracker._next_scan_at = 1_700_099_999.0
            tracker._next_backstop_at = 1_700_000_000.0
            tracker._next_finale_at = 1_700_000_000.0

            base = 1_700_000_100.0
            for step in range(10):
                await tracker.poll_once(now=base + step)
            assert tracker._last_backstop > 0.0
            assert len(finale_calls) >= 1

    asyncio.run(_run())


def test_warm_events_skips_when_live_busy(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(101)
            now_ms = int(time.time() * 1000)
            await storage.catalog.update_whitelist([("8001", "iem-katowice", "IEM Katowice")])

            fetcher = FakeFetcher()
            fetcher.pages["https://www.hltv.org/events"] = _make_events_html(
                [("8001", "iem-katowice", "IEM Katowice", now_ms - 86400_000, now_ms + 86400_000)]
            )
            fetcher.pages["https://www.hltv.org/events/8001/iem-katowice"] = (
                "<html><body><div class='event-hub-title'>IEM Katowice</div></body></html>"
            )
            tracker = MatchTrackerService(cfg, storage, fetcher, FakeRenderer())

            tracker._followed["999"] = LiveMatch(
                match_id="999", url="https://www.hltv.org/matches/999/a-vs-b", event_id="8001"
            )
            assert await tracker.warm_events() == 0
            assert fetcher.get_html_calls == []

            tracker._followed.clear()
            assert await tracker.warm_events() == 1
            assert any(
                c["url"] == "https://www.hltv.org/events/8001/iem-katowice"
                for c in fetcher.get_html_calls
            )

    asyncio.run(_run())


def test_refresh_vrs_prefers_valve_github_first_with_hltv_fallback(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=True)
        async with StorageBundle(tmp_path) as storage:
            fetcher = FakeFetcher()
            tracker = MatchTrackerService(cfg, storage, fetcher, FakeRenderer())

            fetcher.vrs_official = (
                [RankingEntry(rank=1, name="Vitality", points=1950, source="valve_github")],
                "2026-06-01",
            )
            assert await tracker.refresh_vrs(force=True) == 1
            assert fetcher.vrs_official_calls == 1
            assert fetcher.get_html_calls == []  # zero HLTV requests!
            assert (await storage.catalog.vrs_ranks())["vitality"] == 1

            # Fallback to HLTV /valve-ranking/teams only when official snapshot unavailable
            fetcher.vrs_official = None
            fetcher.pages["https://www.hltv.org/valve-ranking/teams"] = """
            <html><body>
              <div class="regional-ranking-header">Valve Regional Standings on June 2nd, 2026</div>
              <div class="ranked-team standard-box">
                <span class="position">#1</span>
                <span class="name">Spirit</span>
                <span class="points">(1980 points)</span>
              </div>
            </body></html>
            """
            assert await tracker.refresh_vrs(force=True) == 1
            assert fetcher.get_html_calls[-1]["url"] == "https://www.hltv.org/valve-ranking/teams"
            assert (await storage.catalog.vrs_ranks())["spirit"] == 1

    asyncio.run(_run())


def test_config_enforcement_exclude_sub_any_tier_and_capacity_alert(tmp_path: Path) -> None:
    async def _run() -> None:
        alerts: list[str] = []

        async def _alert_cb(msg: str) -> None:
            alerts.append(msg)

        cfg = Config(
            cs2_vrs_enabled=False,
            cs2_sub_any_tier=False,
            cs2_force_exclude_events=["8002"],
            cs2_max_followed=1,
        )
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(101)
            await storage.subs.add_target(101, 77, "team", "team alpha", "Team Alpha")
            await storage.catalog.update_whitelist(
                [
                    ("8001", "iem-katowice", "IEM Katowice"),
                    ("8002", "excluded-cup", "Excluded Cup"),
                ]
            )
            fetcher = FakeFetcher()
            tracker = MatchTrackerService(
                cfg, storage, fetcher, FakeRenderer(), alert_fn=_alert_cb
            )

            now_ts = datetime(2026, 6, 1, 14, 0, 0, tzinfo=CN_TZ).timestamp()
            # cs2_sub_any_tier=False blocks non-top-tier personal sub recipients
            assert (
                await tracker.resolve_recipients("7777", "Team Alpha", "Team Beta", set(), now=now_ts)
                == {}
            )
            # cs2_force_exclude_events blocks excluded event in scan_backstop
            fetcher.pages["https://www.hltv.org/results"] = _make_results_html(
                [
                    ("7001", "excluded-cup", "Excluded Cup", "Vitality", "Spirit", 2, 0, int(now_ts * 1000) - 60_000),
                    ("7002", "iem-katowice", "IEM Katowice", "Vitality", "Spirit", 2, 1, int(now_ts * 1000) - 60_000),
                ]
            )
            await tracker.scan_backstop(now=now_ts)
            assert "7001" not in tracker._followed
            assert "7002" in tracker._followed

            # len(_followed) > cs2_max_followed triggers alert_fn
            fetcher.pages["https://www.hltv.org/matches"] = _make_matches_html(
                [
                    ("7003", "8001", "IEM Katowice", "NAVI", "FaZe"),
                    ("7004", "8001", "IEM Katowice", "G2", "MOUZ"),
                ]
            )
            await tracker.scan_live(now=now_ts)
            assert len(tracker._followed) == 3
            assert any("超过容量告警阈值" in msg for msg in alerts)

    asyncio.run(_run())


def test_morning_report_catchup_mute_deferral_report_time_and_cleanup(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(
            cs2_vrs_enabled=False,
            cs2_morning_report_enabled=True,
            cs2_morning_report_time="09:15",
        )
        async with StorageBundle(tmp_path) as storage:
            await storage.catalog.update_whitelist([("8001", "iem-katowice", "IEM Katowice")])
            await storage.subs.subscribe(101)
            await storage.subs.subscribe(102)
            await storage.subs.set_group_mute(102, True, "23:00", "10:00")

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            fetcher.pages["https://www.hltv.org/matches"] = _make_matches_html([])
            fetcher.pages["https://www.hltv.org/results"] = _make_results_html([])
            tracker = MatchTrackerService(cfg, storage, fetcher, renderer)

            # Before configured 09:15 -> startup catch-up does NOT fire early
            before_ts = datetime(2026, 6, 1, 8, 30, 0, tzinfo=CN_TZ).timestamp()
            assert await tracker.run_morning_report(startup_catchup=True, now=before_ts) is False

            # After 09:15 -> fires, passes custom report_time, defers 102 until 10:00 CST
            after_ts = datetime(2026, 6, 1, 9, 20, 0, tzinfo=CN_TZ).timestamp()
            assert await tracker.run_morning_report(startup_catchup=True, now=after_ts) is True
            assert "09:15" in renderer.calls[-1][0]

            delivs = {
                d.group_id: d
                for d in await storage.outbox.list_deliveries("morning:2026-06-01:daily")
            }
            assert delivs[101].status == "pending"
            assert delivs[102].status == "retry"
            expected_10am = datetime(2026, 6, 1, 10, 0, 0, tzinfo=CN_TZ).timestamp()
            assert delivs[102].next_retry_at == expected_10am

            # Guarded by has_morning_report_pushed on same day
            assert await tracker.run_morning_report(startup_catchup=True, now=after_ts + 300) is False

            # Daily run_cleanup exercises cache/outbox/catalog prune + db.maintenance
            summary = await tracker.run_cleanup(now=after_ts)
            assert set(summary.keys()) == {"cache", "outbox", "catalog", "db"}
            assert "checkpoint" in summary["db"]

    asyncio.run(_run())


# ———————————————————— FinaleService Tests ————————————————————


def test_finale_next_check_not_clobbered_and_fresh_fetch_after_series_end(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            fetcher = FakeFetcher()
            finale = FinaleService(cfg, storage, fetcher, FakeRenderer())

            now_ts = 1_700_000_000.0
            future_end_ms = int((now_ts + 3 * 86400) * 1000)

            await finale.note_watched_event(
                "9100", slug="iem-x", name="IEM X", end_unix=future_end_ms, now=now_ts
            )
            # Routine scan_live / scan_backstop passes force_earlier=False -> preserves future end_unix!
            await finale.note_watched_event(
                "9100", next_check_at=now_ts + 120.0, force_earlier=False, now=now_ts
            )
            st = await storage.catalog.get_finale_state("9100")
            assert st is not None and st["next_check_at"] >= now_ts + 3 * 86400 - 1.0

            # Grand Final finishes -> on_series_finished pulls earlier & flags fresh max_age=0 fetch
            gf = MatchDetail(
                match_id="999",
                url="https://www.hltv.org/matches/999/a-vs-b",
                event_name="IEM X",
                event_id="9100",
                stage="Grand Final",
                best_of=3,
                team1="Vitality",
                team2="Spirit",
                maps=[
                    MapResult(name="Mirage", finished=True, winner="team1"),
                    MapResult(name="Inferno", finished=True, winner="team1"),
                ],
            )
            await finale.on_series_finished(gf, now=now_ts)
            st2 = await storage.catalog.get_finale_state("9100")
            assert st2 is not None and st2["next_check_at"] == now_ts + 120.0

            fetcher.pages["https://www.hltv.org/events/9100/iem-x"] = _make_event_page_html(
                eid="9100",
                slug="iem-x",
                name="IEM X",
                ended=False,
                with_swiss=False,
                end_ms=future_end_ms,
            )
            await finale.process_event_finale("9100", now=now_ts + 120.0)
            assert fetcher.get_html_calls[-1]["max_age"] == 0
            # Does NOT sleep 4 hours right after Grand Final trigger
            st3 = await storage.catalog.get_finale_state("9100")
            assert st3 is not None and st3["next_check_at"] <= now_ts + 120.0 + 15 * 60

    asyncio.run(_run())


def test_finale_end_unix_persisted_and_14_day_cap_on_zero_end_unix(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            fetcher = FakeFetcher()
            finale = FinaleService(cfg, storage, fetcher, FakeRenderer())

            now_ts = 1_700_000_000.0
            discovered_end_ms = int((now_ts + 2 * 86400) * 1000)

            await finale.note_watched_event("9101", slug="ev-1", name="Event 1", end_unix=0, now=now_ts)
            fetcher.pages["https://www.hltv.org/events/9101/ev-1"] = _make_event_page_html(
                eid="9101",
                slug="ev-1",
                name="Event 1",
                ended=False,
                with_swiss=False,
                end_ms=discovered_end_ms,
            )
            await finale.process_event_finale("9101", now=now_ts + 60.0)
            st1 = await storage.catalog.get_finale_state("9101")
            assert st1 is not None and st1["end_unix"] == discovered_end_ms

            # Event with end_unix == 0 permanently -> finalized past 14-day max-age cap
            await finale.note_watched_event("9102", slug="ev-2", name="Forever", end_unix=0, now=now_ts)
            fetcher.pages["https://www.hltv.org/events/9102/ev-2"] = _make_event_page_html(
                eid="9102", slug="ev-2", name="Forever", ended=False, with_swiss=False, end_ms=0
            )
            await finale.process_event_finale("9102", now=now_ts + 14.2 * 86400.0)
            st2 = await storage.catalog.get_finale_state("9102")
            assert st2 is not None and st2["finalized_at"] is not None

    asyncio.run(_run())


def test_finale_major_30d_sqlite_merge_stage_recap_loss_and_new_subscriber(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(cs2_vrs_enabled=False)
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(500)
            await storage.subs.set_group_subscription_mode(500, "home")
            await storage.subs.add_target(500, 12345, "team", "earlyelim", "EarlyElim")
            await storage.subs.subscribe(600)
            await storage.subs.set_group_subscription_mode(600, "full")
            await storage.catalog.update_whitelist(
                [
                    ("9201", "pgl-major-2026-stage-1", "PGL Major 2026 Stage 1"),
                    ("9202", "pgl-major-2026-stage-2", "PGL Major 2026 Stage 2"),
                    ("9203", "pgl-major-2026", "PGL Major 2026"),
                ]
            )

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            finale = FinaleService(cfg, storage, fetcher, renderer)
            now_ts = 1_700_000_000.0
            playoffs_end_ms = int((now_ts + 10 * 86400) * 1000)

            # 3-stage Major: Stage 1 ends and persists EarlyElim into 30-day SQLite major_stage_cache
            s1_url = "https://www.hltv.org/events/9201/pgl-major-2026-stage-1"
            fetcher.pages[s1_url] = _make_event_page_html(
                eid="9201",
                slug="pgl-major-2026-stage-1",
                name="PGL Major 2026 Stage 1",
                ended=True,
                stage_completed=True,
                linked=[
                    ("9202", "pgl-major-2026-stage-2", "Stage 2", int(now_ts * 1000), int((now_ts + 4 * 86400) * 1000)),
                    ("9203", "pgl-major-2026", "Stage 3 & Playoffs", int((now_ts + 5 * 86400) * 1000), playoffs_end_ms),
                ],
                teams_extra=[("8888", "EarlyElim")],
                end_ms=int(now_ts * 1000),
            )
            await finale.note_watched_event("9201", slug="pgl-major-2026-stage-1", name="PGL Major 2026 Stage 1", now=now_ts)
            await finale.process_event_finale("9201", now=now_ts + 10.0)
            assert await storage.catalog.load_major_stage_cache("9201", now=now_ts + 10.0) is not None

            # Wipe FileCache completely to verify 30-day SQLite cache is independent of FileCache!
            storage.cache.prune(page_max_age=0, logo_keep_days=0, now=now_ts + 86400 * 6)

            # Newly subscribed group 601 joins after Stage 1 recap -> allow_add_targets=True adds it!
            await storage.subs.subscribe(601)
            recap_s1 = finale_mod.parse_major_stage_recap(fetcher.pages[s1_url], event_id="9201", event_url=s1_url)
            assert recap_s1 is not None
            renders_before = len(renderer.calls)
            assert await finale._dispatch_major_stage_recap("9201", recap_s1, ts=now_ts + 20.0) is True
            assert len(renderer.calls) == renders_before  # reused existing verified payload
            assert {
                d.group_id for d in await storage.outbox.list_deliveries("major_stage:9201:stage1")
            } == {500, 600, 601}

            # Stage 3 & Playoffs ends on same poll while Stage 3 recap render fails!
            s3_url = "https://www.hltv.org/events/9203/pgl-major-2026"
            fetcher.pages[s3_url] = _make_event_page_html(
                eid="9203",
                slug="pgl-major-2026",
                name="PGL Major 2026",
                ended=True,
                stage_completed=True,
                with_champion=True,
                linked=[
                    ("9201", "pgl-major-2026-stage-1", "Stage 1", int(now_ts * 1000), int(now_ts * 1000)),
                    ("9202", "pgl-major-2026-stage-2", "Stage 2", int((now_ts + 2 * 86400) * 1000), int((now_ts + 4 * 86400) * 1000)),
                ],
                teams_extra=[("9565", "Vitality")],
                end_ms=playoffs_end_ms,
            )
            renderer.fail_when = lambda h: "晋级赛况" in h
            await finale.process_event_finale("9203", now=now_ts + 86400 * 6)

            # Finale card pushed to home group 500 via merged Stage 1 cache, AND NOT finalized yet!
            f_delivs = await storage.outbox.list_deliveries("finale:9203:finale")
            assert {d.group_id for d in f_delivs} == {500, 600, 601}
            st_mid = await storage.catalog.get_finale_state("9203")
            assert st_mid is not None and st_mid["finalized_at"] is None

            # Retry with renderer healthy -> Stage 3 recap succeeds and event finalizes cleanly!
            renderer.fail_when = None
            await finale.process_event_finale("9203", now=now_ts + 86400 * 6 + 600)
            st_done = await storage.catalog.get_finale_state("9203")
            assert st_done is not None and st_done["finalized_at"] is not None
            assert await storage.catalog.has_any_major_stage_recap_pushed("9203", "stage3")

    asyncio.run(_run())


def test_finale_premature_finalization_2stage_major_grace_interval_and_single_parse(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = Config(
            cs2_vrs_enabled=False,
            cs2_event_finale_grace_retries=2,
            cs2_event_finale_grace_interval_min=45,
        )
        async with StorageBundle(tmp_path) as storage:
            await storage.subs.subscribe(500)
            await storage.subs.set_group_subscription_mode(500, "home")
            await storage.subs.add_target(500, 12345, "team", "earlyelim", "EarlyElim")

            fetcher = FakeFetcher()
            renderer = FakeRenderer()
            finale = FinaleService(cfg, storage, fetcher, renderer)
            now_ts = 1_700_000_000.0

            # 1) Missing sections + temporarily empty recipients -> grace retry BEFORE finalized_at!
            await finale.note_watched_event("9300", slug="small-cup", name="Small Cup", now=now_ts)
            fetcher.pages["https://www.hltv.org/events/9300/small-cup"] = _make_event_page_html(
                eid="9300",
                slug="small-cup",
                name="Small Cup",
                ended=True,
                with_swiss=False,
                with_champion=False,
            )
            await finale.process_event_finale("9300", now=now_ts + 10.0)
            st_9300 = await storage.catalog.get_finale_state("9300")
            assert st_9300 is not None
            assert st_9300["finalized_at"] is None
            assert st_9300["retry_count"] == 1
            assert st_9300["next_check_at"] == (now_ts + 10.0) + 45 * 60

            # 2) Preliminary stage retry respects cs2_event_finale_grace_interval_min (45m)
            #    AND parses event_html into HTMLParser ONCE per check!
            await finale.note_watched_event(
                "9400", slug="pgl-major-2027-stage-1", name="PGL Major 2027 Stage 1", now=now_ts
            )
            fetcher.pages["https://www.hltv.org/events/9400/pgl-major-2027-stage-1"] = (
                _make_event_page_html(
                    eid="9400",
                    slug="pgl-major-2027-stage-1",
                    name="PGL Major 2027 Stage 1",
                    ended=True,
                    stage_completed=False,
                )
            )
            parse_calls = 0
            orig_to_tree = finale_mod.to_tree

            def _counting_to_tree(arg: Any) -> Any:
                nonlocal parse_calls
                parse_calls += 1
                return orig_to_tree(arg)

            with patch.object(finale_mod, "to_tree", side_effect=_counting_to_tree):
                await finale.process_event_finale("9400", now=now_ts + 100.0)
            assert parse_calls == 1
            st_9400 = await storage.catalog.get_finale_state("9400")
            assert st_9400 is not None and st_9400["next_check_at"] == (now_ts + 100.0) + 45 * 60

            # 3) 2-stage Major ("stage2") dynamic tracking: once pushed, on_series_finished
            #    does NOT re-trigger on non-final Playoffs matches!
            await storage.subs.subscribe(600)
            await storage.catalog.update_whitelist(
                [("9500", "perfect-world-shanghai-major-2026", "Perfect World Shanghai Major 2026")]
            )
            future_end_ms = int((now_ts + 5 * 86400) * 1000)
            s2_url = "https://www.hltv.org/events/9500/perfect-world-shanghai-major-2026"
            fetcher.pages[s2_url] = _make_event_page_html(
                eid="9500",
                slug="perfect-world-shanghai-major-2026",
                name="Perfect World Shanghai Major 2026",
                ended=False,
                stage_completed=True,
                linked=[
                    (
                        "9499",
                        "perfect-world-shanghai-major-2026-opening",
                        "Opening Stage",
                        int((now_ts - 4 * 86400) * 1000),
                        int((now_ts - 1 * 86400) * 1000),
                    ),
                ],
                end_ms=future_end_ms,
            )
            await finale.note_watched_event(
                "9500",
                slug="perfect-world-shanghai-major-2026",
                name="Perfect World Shanghai Major 2026",
                end_unix=future_end_ms,
                now=now_ts,
            )
            await finale.process_event_finale("9500", now=now_ts + 50.0)
            assert await storage.catalog.has_any_major_stage_recap_pushed("9500", "stage2")

            # Now a Quarterfinal finishes -> MUST NOT force_earlier because stage2 already pushed!
            st_before = await storage.catalog.get_finale_state("9500")
            qf = MatchDetail(
                match_id="9555",
                url="https://www.hltv.org/matches/9555/a-vs-b",
                event_name="Perfect World Shanghai Major 2026",
                event_id="9500",
                stage="Quarterfinal",
                best_of=3,
                team1="Vitality",
                team2="Spirit",
                maps=[
                    MapResult(name="Mirage", finished=True, winner="team1"),
                    MapResult(name="Inferno", finished=True, winner="team1"),
                ],
            )
            await finale.on_series_finished(qf, now=now_ts + 60.0)
            st_after = await storage.catalog.get_finale_state("9500")
            assert st_before is not None and st_after is not None
            assert st_after["next_check_at"] == st_before["next_check_at"]

            # 4) cs2_sub_any_tier=False respected by FinaleService.resolve_finale_recipients
            finale_top_only = FinaleService(Config(cs2_sub_any_tier=False), storage, fetcher, renderer)
            assert await finale_top_only.resolve_finale_recipients("99999", {"earlyelim"}, set()) == {}

    asyncio.run(_run())
