"""Unit tests for ``core.services.aliases`` and ``core.services.entities``."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from core.domain.models import PersonalTarget, SearchPlayer, SearchTeam
from core.services import aliases
from core.services.entities import NewsEntityMatcher


@dataclass(frozen=True)
class _Target:
    kind: str
    target_key: str
    display: str


def _search_payload(
    *,
    players: list[dict] | None = None,
    teams: list[dict] | None = None,
) -> str:
    return json.dumps([{"players": players or [], "teams": teams or []}])


# ———————————————————— core.services.aliases ————————————————————


def test_canonical_cn_slang_and_2025_2026_rosters() -> None:
    team_cases = [
        ("小蜜蜂", "Vitality"),
        ("小峰", "Vitality"),
        ("绿龙", "Spirit"),
        ("天禄", "TYLOO"),
        ("银河战舰", "FaZe"),
        ("黑豹", "FURIA"),
        ("a队", "Astralis"),
        ("老鼠", "MOUZ"),
        ("土耳其", "Aurora"),
        ("土耳其队", "Aurora"),
        ("极光", "Aurora"),
        ("ef", "Eternal Fire"),
        ("永恒之火", "Eternal Fire"),
        ("fnatic", "Fnatic"),
        ("橙黑军团", "Fnatic"),
        ("complexity", "Complexity"),
        ("col", "Complexity"),
        ("UnknownTeam", "UnknownTeam"),
    ]
    for query, expected in team_cases:
        assert aliases.canonical_team(query) == expected

    player_cases = [
        ("载物", "ZywOo"),
        ("森破", "s1mple"),
        ("孩贼王", "m0NESY"),
        ("千早爱烟", "karrigan"),
        ("911", "ropz"),
        ("pdf", "w0nderful"),
        ("虾哥", "NiKo"),
        ("紫薇", "zweih"),
        ("zweih", "zweih"),
        ("元首", "tabseN"),
        ("tabsen", "tabseN"),
        ("kyousuke", "kyousuke"),
        ("京介", "kyousuke"),
        ("jottAAA", "jottAAA"),
        ("jotta", "jottAAA"),
        ("heavygod", "HeavyGod"),
        ("重神", "HeavyGod"),
        ("molodoy", "molodoy"),
        ("Jimpphat", "Jimpphat"),
        ("吉米", "Jimpphat"),
        ("KSCERATO", "KSCERATO"),
        ("卡神", "KSCERATO"),
        ("yuurih", "yuurih"),
        ("FalleN", "FalleN"),
        ("教父", "FalleN"),
        ("910", "910"),
        ("九幺零", "910"),
        ("mzinho", "mzinho"),
        ("小m", "mzinho"),
        ("UnknownPlayer", "UnknownPlayer"),
    ]
    for query, expected in player_cases:
        assert aliases.canonical_player(query) == expected


def test_alias_tables_self_entry_invariant() -> None:
    for target in set(aliases.TEAM_ALIASES.values()):
        assert aliases.TEAM_ALIASES.get(aliases.team_key(target)) == target
    for target in set(aliases.PLAYER_ALIASES.values()):
        assert aliases.PLAYER_ALIASES.get(aliases.cf(target)) == target


def test_deleet_preserves_player_leet_and_prevents_team_collisions() -> None:
    # Asymmetric player leet still works for >=3-char alphabetic nicks
    assert aliases.deleet("s1mple") == "simple"
    assert aliases.deleet("m0NESY") == "monesy"
    assert aliases.deleet("b1t") == "bit"
    assert aliases.nick_matches("simple", "s1mple")
    assert not aliases.nick_matches("s1mple", "Simple")
    assert aliases.nick_matches("bit", "b1t")
    assert not aliases.nick_matches("b1t", "bit")

    # 2-char alphanumeric tags and pure numeric IDs are never collapsed
    assert aliases.deleet("B8") == "b8"
    assert aliases.deleet("B8") != "bb"
    assert aliases.deleet("G2") == "g2"
    assert aliases.deleet("9z") == "9z"
    assert aliases.deleet("G2") != aliases.deleet("9z")
    assert aliases.deleet("910") == "910"
    assert not aliases.nick_matches("gio", "910")
    assert aliases.nick_matches("910", "910")

    # Team matching never applies digit-to-letter deleet
    assert not aliases.team_name_matches("bb", "B8")
    assert not aliases.team_name_matches("gz", "G2")
    assert not aliases.team_name_matches("gz", "9z")
    assert not aliases.team_name_matches("mbo", "M80")
    assert not aliases.team_name_matches("edmax", "3DMAX")
    assert aliases.team_name_matches("B8", "b8")
    assert aliases.team_name_matches("G2", "g2")
    assert aliases.team_name_matches("9z", "9Z")


def test_resolve_team_local_non_collision_and_protocols() -> None:
    catalog = [
        {"team_id": "11241", "name": "B8", "team_key": "b8", "rank": 22},
        {"team_id": "5995", "name": "G2", "team_key": "g2", "rank": 5},
        {"team_id": "9996", "name": "9z", "team_key": "9z", "rank": 29},
        {"team_id": "9565", "name": "Vitality", "team_key": "vitality", "rank": 1},
        {"team_id": "7020", "name": "Spirit", "team_key": "spirit", "rank": 2},
        {"team_id": "11861", "name": "Aurora", "team_key": "aurora", "rank": 7},
        {"team_id": "11251", "name": "Eternal Fire", "team_key": "eternal fire", "rank": 40},
    ]

    # "bb" (BetBoom) must NOT collide with "B8"; "gz" must NOT collide with G2 or 9z
    res_bb = aliases.resolve_team_local("bb", catalog)
    assert res_bb.status == "none"
    assert all(c.name != "B8" for c in res_bb.candidates)
    assert aliases.resolve_team_local("gz", catalog).status == "none"

    for q, expected_name in [
        ("B8", "B8"),
        ("G2", "G2"),
        ("9z", "9z"),
        ("小蜜蜂", "Vitality"),
        ("绿龙", "Spirit"),
        ("土耳其", "Aurora"),
        ("ef", "Eternal Fire"),
    ]:
        res = aliases.resolve_team_local(q, catalog)
        assert res.status == "ok" and res.team is not None
        assert res.team.name == expected_name

    # Duck-typed callable and protocol catalog adapters
    class _CatalogObj:
        def all_index_teams(self) -> list[dict]:
            return catalog

    assert aliases.resolve_team_local("小蜜蜂", lambda: catalog).status == "ok"
    assert aliases.resolve_team_local("绿龙", _CatalogObj()).status == "ok"
    assert aliases.resolve_team_local("Vitality", []).status == "error"
    assert aliases.resolve_team_local("   ", catalog).status == "none"


def test_resolve_player_local_cn_slang_and_new_rosters() -> None:
    players = [
        {"player_id": "11893", "nick": "ZywOo", "team": "Vitality", "team_rank": 1},
        {"player_id": "19230", "nick": "m0NESY", "team": "Falcons", "team_rank": 3},
        {"player_id": "11816", "nick": "ropz", "team": "Vitality", "team_rank": 1},
        {"player_id": "20127", "nick": "w0nderful", "team": "Natus Vincere", "team_rank": 4},
        {"player_id": "22068", "nick": "zweih", "team": "Spirit", "team_rank": 2},
        {"player_id": "5794", "nick": "tabseN", "team": "BIG", "team_rank": 25},
        {"player_id": "24177", "nick": "kyousuke", "team": "Falcons", "team_rank": 3},
        {"player_id": "22361", "nick": "jottAAA", "team": "Aurora", "team_rank": 7},
        {"player_id": "20449", "nick": "HeavyGod", "team": "G2", "team_rank": 5},
        {"player_id": "24144", "nick": "molodoy", "team": "FURIA", "team_rank": 8},
    ]

    for query, expected_id in [
        ("载物", "11893"),
        ("孩贼王", "19230"),
        ("911", "11816"),
        ("pdf", "20127"),
        ("zweih", "22068"),
        ("tabseN", "5794"),
        ("kyousuke", "24177"),
        ("京介", "24177"),
        ("jottAAA", "22361"),
        ("heavygod", "20449"),
        ("molodoy", "24144"),
    ]:
        res = aliases.resolve_player_local(query, players)
        assert res.status == "ok" and res.player is not None
        assert res.player.id == expected_id


def test_team_matches_filter_short_alias_and_substring_guards() -> None:
    # True positives
    for flt, team in [
        ("小蜜蜂", "Vitality"),
        ("绿龙", "Spirit"),
        ("天禄", "TYLOO"),
        ("土耳其", "Aurora"),
        ("ef", "Eternal Fire"),
        ("ra", "Rare Atom"),
        ("ts", "Spirit"),
        ("ts", "Team Spirit"),
        ("vp", "Virtus.pro"),
        ("gl", "GamerLegion"),
        ("bb", "BetBoom"),
        ("b8", "B8"),
        ("g2", "G2"),
        ("g2", "G2 Esports"),
        ("Mongol", "The MongolZ"),
        ("Natus", "Natus Vincere"),
    ]:
        assert aliases.team_matches_filter(flt, team), f"Expected match: ({flt!r}, {team!r})"

    # Eliminated false positives
    for flt, team in [
        ("ra", "Astralis"),
        ("ra", "Aurora"),
        ("ra", "PARIVISION"),
        ("Astralis", "Rare Atom"),
        ("Aurora", "Rare Atom"),
        ("ts", "G2 Esports"),
        ("ts", "G2"),
        ("ts", "MOUZ"),
        ("ts", "mousesports"),
        ("vp", "MVP PK"),
        ("gl", "Eagles"),
        ("bb", "B8"),
        ("b8", "BetBoom"),
        ("g2", "9z"),
        ("in", "Ninjas in Pyjamas"),
        ("the", "The MongolZ"),
        ("小蜜蜂", "Spirit"),
    ]:
        assert not aliases.team_matches_filter(flt, team), f"Unexpected match: ({flt!r}, {team!r})"


def test_target_matches_prevents_overbroad_unsubscribe() -> None:
    # Valid matches (exact, alias, safe >=4-char prefix)
    assert aliases.target_matches("小蜜蜂", "Vitality", "team")
    assert aliases.target_matches("ra", "Rare Atom", "team")
    assert aliases.target_matches("bb", "BetBoom", "team")
    assert aliases.target_matches("vital", "Vitality", "team")
    assert aliases.target_matches("falc", "Falcons", "team")
    assert aliases.target_matches("ninjas", "Ninjas in Pyjamas", "team")
    assert aliases.target_matches("simple", "s1mple", "player")
    assert aliases.target_matches("911", "ropz", "player")
    assert aliases.target_matches("pdf", "w0nderful", "player")

    # Blocked over-broad matches
    assert not aliases.target_matches("in", "Ninjas in Pyjamas", "team")
    assert not aliases.target_matches("the", "The MongolZ", "team")
    assert not aliases.target_matches("fa", "FaZe", "team")
    assert not aliases.target_matches("fa", "Falcons", "team")
    assert not aliases.target_matches("fa", "fame", "player")
    assert not aliases.target_matches("faz", "FaZe", "team")
    assert not aliases.target_matches("team", "Team Vitality", "team")
    assert not aliases.target_matches("bb", "B8", "team")
    assert not aliases.target_matches("ra", "Astralis", "team")
    assert not aliases.target_matches("g2", "9z", "team")


def test_team_rank_lookup_populates_both_maps_and_guards_namesakes() -> None:
    teams = [
        {"team_id": "9565", "name": "Vitality", "team_key": "vitality", "rank": 1},
        {"team_id": "4863", "name": "TYLOO", "team_key": "tyloo", "rank": 33},
    ]
    by_id, by_key = aliases._team_rank_lookup(teams)
    assert by_id == {"9565": 1, "4863": 33}
    assert by_key == {"vitality": 1, "tyloo": 33}

    # Unranked namesake numeric ID must NOT inherit ranked team's rank via by_key
    async def search_tyloo(_term: str) -> str:
        return _search_payload(teams=[{"id": 4863, "name": "TYLOO"}, {"id": 9999, "name": "TYLOO"}])

    res = asyncio.run(aliases.resolve_team(search_tyloo, "tyloo", teams))
    assert res.status == "ok" and res.team is not None
    assert res.team.id == "4863"

    # Local duplicate with one ranked key-only row and one unranked numeric row
    local_mixed = [
        {"team_id": "", "name": "Vitality", "team_key": "vitality", "rank": 1},
        {"team_id": "9999", "name": "Vitality", "team_key": "vitality-alt", "rank": None},
    ]
    res_local = aliases.resolve_team_local("Vitality", local_mixed)
    assert res_local.status == "ok" and res_local.team is not None
    assert res_local.team.id == "vitality"

    # Equal best rank stays ambiguous
    tied = [
        {"team_id": "11", "name": "Acme", "team_key": "acme-1", "rank": 5},
        {"team_id": "22", "name": "Acme", "team_key": "acme-2", "rank": 5},
    ]
    res_tied = aliases.resolve_team_local("Acme", tied)
    assert res_tied.status == "ambiguous"
    assert [c.id for c in res_tied.candidates] == ["11", "22"]


def test_online_ascii_alias_searches_canonical_name_first() -> None:
    # "gl" must search "GamerLegion" FIRST so noisy "/search?term=gl" hits don't hijack it
    team_alias_cases = [
        ("gl", "GamerLegion", 9928, "GamerLegion"),
        ("vp", "Virtus.pro", 5378, "Virtus.pro"),
        ("ef", "Eternal Fire", 11251, "Eternal Fire"),
        ("tl", "Liquid", 5973, "Liquid"),
        ("ra", "Rare Atom", 11514, "Rare Atom"),
        ("pv", "PARIVISION", 12467, "PARIVISION"),
        ("col", "Complexity", 5005, "Complexity"),
    ]
    for query, expected_term, tid, tname in team_alias_cases:
        seen_terms: list[str] = []

        async def _search_team(
            term: str,
            *,
            _tid: int = tid,
            _tname: str = tname,
            _seen: list[str] = seen_terms,
        ) -> str:
            _seen.append(term)
            if term == _tname:
                return _search_payload(teams=[{"id": _tid, "name": _tname}])
            return _search_payload(teams=[{"id": 1, "name": "NoiseTeam"}])

        res = asyncio.run(aliases.resolve_team(_search_team, query))
        assert seen_terms == [expected_term]
        assert res.status == "ok" and res.team is not None
        assert res.team.id == str(tid) and res.team.name == tname

    player_alias_cases = [
        ("s1", "s1mple", 7998, "s1mple"),
        ("pdf", "w0nderful", 20127, "w0nderful"),
        ("911", "ropz", 11816, "ropz"),
    ]
    for query, expected_term, pid, pnick in player_alias_cases:
        seen_terms_p: list[str] = []

        async def _search_player(
            term: str,
            *,
            _pid: int = pid,
            _pnick: str = pnick,
            _seen: list[str] = seen_terms_p,
        ) -> str:
            _seen.append(term)
            if term == _pnick:
                return _search_payload(players=[{"id": _pid, "nickName": _pnick}])
            return _search_payload(players=[{"id": 1, "nickName": "NoisePlayer"}])

        res_p = asyncio.run(aliases.resolve_player(_search_player, query))
        assert seen_terms_p == [expected_term]
        assert res_p.status == "ok" and res_p.player is not None
        assert res_p.player.id == str(pid) and res_p.player.nick == pnick


def test_online_alias_fallback_duck_fetcher_and_error_handling() -> None:
    # Fallback to raw ASCII query when canonical search misses
    calls: list[str] = []

    async def fallback_search(term: str) -> str:
        calls.append(term)
        if term == "b1t":
            return _search_payload(players=[])
        return _search_payload(players=[{"id": 55555, "nickName": "bot"}])

    res_fb = asyncio.run(aliases.resolve_player(fallback_search, "bot"))
    assert calls == ["b1t", "bot"]
    assert res_fb.status == "ok" and res_fb.player is not None and res_fb.player.id == "55555"

    # Duck-typed fetcher object with .fetch_search()
    class _DuckFetcher:
        async def fetch_search(self, _term: str) -> str:
            return _search_payload(teams=[{"id": 4608, "name": "Natus Vincere"}])

    res_duck = asyncio.run(aliases.resolve_team(_DuckFetcher(), "NAVI"))
    assert res_duck.status == "ok" and res_duck.team is not None and res_duck.team.id == "4608"

    # Pre-parsed tuple-returning callable
    async def tuple_search(_term: str) -> tuple[list[SearchPlayer], list[SearchTeam]]:
        return (
            [SearchPlayer("11893", "ZywOo", team="Vitality")],
            [SearchTeam("9565", "Vitality")],
        )

    res_tuple = asyncio.run(aliases.resolve_player(tuple_search, "载物"))
    assert res_tuple.status == "ok" and res_tuple.player is not None and res_tuple.player.id == "11893"

    # Network/fetch error returns "error" immediately without retry
    err_calls: list[str] = []

    async def failing_search(term: str) -> None:
        err_calls.append(term)
        return None

    res_err = asyncio.run(aliases.resolve_team(failing_search, "gl"))
    assert res_err.status == "error" and err_calls == ["GamerLegion"]


def test_exact_case_tiebreak_in_alias_branch() -> None:
    both_nikos = [
        {"player_id": "3741", "nick": "NiKo", "team": "Falcons", "team_rank": None},
        {"player_id": "10264", "nick": "niko", "team": "OG", "team_rank": None},
    ]

    r_upper = aliases.resolve_player_local("NiKo", both_nikos)
    assert r_upper.status == "ok" and r_upper.player is not None and r_upper.player.id == "3741"

    r_lower = aliases.resolve_player_local("niko", both_nikos)
    assert r_lower.status == "ok" and r_lower.player is not None and r_lower.player.id == "10264"

    r_slang = aliases.resolve_player_local("虾哥", both_nikos)
    assert r_slang.status == "ok" and r_slang.player is not None and r_slang.player.id == "3741"

    async def niko_search(_term: str) -> str:
        return _search_payload(
            players=[
                {"id": 3741, "nickName": "NiKo", "team": {"name": "Falcons"}},
                {"id": 10264, "nickName": "niko", "team": {"name": "OG"}},
            ]
        )

    r_on_upper = asyncio.run(aliases.resolve_player(niko_search, "NiKo"))
    assert r_on_upper.status == "ok" and r_on_upper.player is not None and r_on_upper.player.id == "3741"

    r_on_lower = asyncio.run(aliases.resolve_player(niko_search, "niko"))
    assert r_on_lower.status == "ok" and r_on_lower.player is not None and r_on_lower.player.id == "10264"

    r_on_slang = asyncio.run(aliases.resolve_player(niko_search, "虾哥"))
    assert r_on_slang.status == "ok" and r_on_slang.player is not None and r_on_slang.player.id == "3741"


# ———————————————————— core.services.entities ————————————————————


def _full_news_matcher() -> NewsEntityMatcher:
    return NewsEntityMatcher.from_targets(
        [
            # Teams
            _Target("team", "natus vincere", "Natus Vincere"),
            _Target("team", "vitality", "Vitality"),
            _Target("team", "spirit", "Spirit"),
            _Target("team", "g2", "G2"),
            _Target("team", "mouz", "MOUZ"),
            _Target("team", "big", "BIG"),
            _Target("team", "saw", "SAW"),
            _Target("team", "og", "OG"),
            _Target("team", "pain", "paiN"),
            _Target("team", "heroic", "HEROIC"),
            _Target("team", "wildcard", "Wildcard"),
            _Target("team", "legacy", "Legacy"),
            _Target("team", "imperial", "Imperial"),
            _Target("team", "virtus.pro", "Virtus.pro"),
            _Target("team", "gamerlegion", "GamerLegion"),
            _Target("team", "rare atom", "Rare Atom"),
            _Target("team", "betboom", "BetBoom"),
            _Target("team", "liquid", "Liquid"),
            _Target("team", "eternal fire", "Eternal Fire"),
            _Target("team", "parivision", "PARIVISION"),
            _Target("team", "3dmax", "3DMAX"),
            _Target("team", "complexity", "Complexity"),
            _Target("team", "astralis", "Astralis"),
            _Target("team", "fnatic", "Fnatic"),
            _Target("team", "furia", "FURIA"),
            _Target("team", "ninjas in pyjamas", "Ninjas in Pyjamas"),
            # Players
            _Target("player", "7998", "s1mple"),
            _Target("player", "18987", "b1t"),
            _Target("player", "1001", "s1n"),
            _Target("player", "29", "f0rest"),
            _Target("player", "18802", "s1ren"),
            _Target("player", "21809", "910"),
            _Target("player", "8183", "rain"),
            _Target("player", "9960", "frozen"),
            _Target("player", "7592", "device"),
            _Target("player", "21763", "ultimate"),
            _Target("player", "13578", "Grim"),
            _Target("player", "17803", "fear"),
            _Target("player", "7429", "Happy"),
            _Target("player", "7805", "RUSH"),
            _Target("player", "14494", "junior"),
            _Target("player", "8605", "somebody"),
            _Target("player", "8552", "Attacker"),
            _Target("player", "3972", "huNter-"),
            _Target("player", "11154", "exit"),
            _Target("player", "19750", "drop"),
            _Target("player", "19869", "try"),
            _Target("player", "20462", "story"),
            _Target("player", "20939", "history"),
            _Target("player", "20101", "fame"),
            _Target("player", "2023", "FalleN"),
            _Target("player", "7322", "apEX"),
            _Target("player", "8918", "electroNic"),
            _Target("player", "14759", "iM"),
            _Target("player", "19509", "jL"),
            _Target("player", "11630", "JT"),
        ]
    )


def test_entities_suppresses_ambiguous_english_official_words() -> None:
    matcher = _full_news_matcher()
    prose_samples = [
        "A big win as fans saw an og comeback in pain",
        "Big news: Saw a heroic effort and great team spirit",
        "Spirit of Counter-Strike lives on with legacy of CS:GO and wildcard invites",
        "Heroic comeback after imperial march through complexity of the meta",
        "The roster exit the Major after they drop Nuke and try a new strat",
        "The story of Cologne will make history in the Hall of Fame",
        "Rain delays outdoor fan zone while frozen out with a mobile device",
        "The ultimate showdown brings a grim outlook with no fear",
        "I am happy to rush B when somebody becomes the main attacker and trophy hunter",
        "A fallen giant at the apex of electronic sports; im jl jt not sure",
    ]
    for text in prose_samples:
        teams, players = matcher.match(text)
        assert teams == set() and players == set(), f"False positive on {text!r}: {teams}, {players}"

    # Possessive nouns must not trigger lowercase English player nicks
    teams, players = matcher.match("Vitality's exit from the Major and Astralis' story at Cologne")
    assert teams == {"vitality", "astralis"}
    assert players == set()


def test_entities_matches_ambiguous_official_words_with_case_or_cs_context() -> None:
    matcher = _full_news_matcher()
    cases = [
        ("BIG defeat SAW and OG in lower bracket", {"big", "saw", "og"}, set()),
        ("paiN upset HEROIC on Nuke", {"pain", "heroic"}, set()),
        ("Vitality beat Spirit and Heroic in Cologne", {"vitality", "spirit", "heroic"}, set()),
        ("Spirit win Shanghai Major", {"spirit"}, set()),
        ("Spirit's roster welcomes new AWPer", {"spirit"}, set()),
        ("Team Spirit defeat Team Liquid", {"spirit", "liquid"}, set()),
        (
            "Wildcard qualify for Major alongside Legacy and Imperial",
            {"wildcard", "legacy", "imperial"},
            set(),
        ),
        ('Håvard "rain" Nygaard and David "frozen" Čerňanský shine', set(), {"8183", "9960"}),
        ("Håvard “rain” Nygaard and Nicolai ‘device’ Reedtz return", set(), {"8183", "7592"}),
        ("Håvard 'rain' Nygaard wins MVP", set(), {"8183"}),
        ('rain: "We played great today"', set(), {"8183"}),
        ('Interview | device: "This is our year"', set(), {"7592"}),
        ("rain (1.34) leads server", set(), {"8183"}),
        ("Astralis bench device as Liquid sign ultimate", {"astralis", "liquid"}, {"7592", "21763"}),
        ("frozen joins FaZe while fame re-signs with VP", {"virtus.pro"}, {"9960", "20101"}),
        ("huNter- clutches while FalleN and apEX call timeouts", set(), {"3972", "2023", "7322"}),
        (
            "electroNic, iM, jL, JT, RUSH and Grim feature",
            set(),
            {"8918", "14759", "19509", "11630", "7805", "13578"},
        ),
    ]
    for text, exp_teams, exp_players in cases:
        teams, players = matcher.match(text)
        assert teams == exp_teams and players == exp_players, (
            f"Mismatch on {text!r}: got ({teams}, {players}), expected ({exp_teams}, {exp_players})"
        )


def test_entities_short_team_aliases_blocked_or_uppercase_only() -> None:
    matcher = _full_news_matcher()

    # Noisy aliases gl, ts, ra, bb are blocked even in ALL-UPPERCASE
    assert matcher.match("GL HF on TS, RA and BB teams") == (set(), set())

    # Cleaner 2-3 char team aliases are ignored in lowercase
    assert matcher.match("vp of esports, tl dr, ef, pv, 3d model, col, ast") == (set(), set())

    # Standalone ALL-UPPERCASE matches cleanly
    teams, players = matcher.match("VP defeat TL and EF while PV, 3D, COL and AST advance")
    assert teams == {
        "virtus.pro",
        "liquid",
        "eternal fire",
        "parivision",
        "3dmax",
        "complexity",
        "astralis",
    }
    assert players == set()


def test_entities_no_blind_deleet_injection() -> None:
    matcher = _full_news_matcher()

    # Common English deleeted words must NEVER match leet-speak player nicks
    assert matcher.match("A simple change brings a bit of luck in a bot lobby") == (set(), set())
    assert matcher.match("Lost in the forest, sound the siren, it is a sin to lose") == (
        set(),
        set(),
    )
    assert matcher.match("Prize pool rose by $910 and gio joined") == (set(), set())

    # Official leet spellings still match cleanly
    teams, players = matcher.match("s1mple, b1t, s1n, f0rest, s1ren and 910 all feature")
    assert teams == set()
    assert players == {"7998", "18987", "1001", "29", "18802", "21809"}


def test_entities_blocks_academy_and_subteam_false_positives() -> None:
    matcher = _full_news_matcher()
    subteam_headlines = [
        "Spirit Academy win WePlay Academy League",
        "NAVI Junior beat G2 Ares in overtime",
        "MOUZ NXT defeat Vitality Bee 2-0",
        "BIG Academy and BIG EQUIPA qualify alongside Fnatic Rising",
        "Astralis Talent face NIP Impact and FURIA fe",
        "Team Spirit Academy vs NAVI Jr.",
        "Natus Vincere Junior advance",
        "Spirit's Academy roster revealed",
        "navi junior win academy event",
    ]
    for headline in subteam_headlines:
        teams, players = matcher.match(headline)
        assert teams == set() and players == set(), (
            f"Sub-team false positive on {headline!r}: teams={teams}, players={players}"
        )

    # Players mentioned alongside an academy team still match while parent team stays excluded
    teams, players = matcher.match("s1mple praises Spirit Academy after win")
    assert teams == set()
    assert players == {"7998"}


def test_entities_explicit_subteam_subscription_matches_via_longest_phrase() -> None:
    matcher = NewsEntityMatcher.from_targets(
        [
            PersonalTarget(
                group_id=1,
                qq_user_id=1,
                kind="team",
                target_key="spirit",
                display="Spirit",
            ),
            PersonalTarget(
                group_id=1,
                qq_user_id=1,
                kind="team",
                target_key="spirit academy",
                display="Spirit Academy",
            ),
            {"kind": "team", "target_key": "natus vincere", "display": "Natus Vincere"},
            {"kind": "team", "target_key": "navi junior", "display": "NAVI Junior"},
            {"kind": "team", "target_key": "mouz", "display": "MOUZ"},
            {"kind": "team", "target_key": "mouz nxt", "display": "MOUZ NXT"},
            {"kind": "team", "target_key": "vitality", "display": "Vitality"},
            {"kind": "team", "target_key": "vitality bee", "display": "Vitality Bee"},
        ]
    )

    teams, players = matcher.match("Spirit Academy defeat NAVI Junior while MOUZ NXT beat Vitality Bee")
    assert teams == {"spirit academy", "navi junior", "mouz nxt", "vitality bee"}
    assert players == set()
