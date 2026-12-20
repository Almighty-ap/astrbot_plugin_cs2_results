"""v2.0 基础层契约测试：Config <-> _conf_schema.json 对齐、安全校验、Major 名录与领域模型。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal, get_args, get_origin

import pydantic
import pytest

from core import Config
from core.domain import (
    MAJORS,
    CommandResult,
    ConfigError,
    Cs2Error,
    EventSchedule,
    FetchBlockedError,
    FetchError,
    FetchNetworkError,
    FetchTimeoutError,
    FinishedMatch,
    MapResult,
    MatchDetail,
    ParseError,
    PlayerProfile,
    PlayerStat,
    RankingEntry,
    RenderError,
    StorageError,
    SwissColumn,
    SwissGroup,
    SwissRecord,
    TeamRef,
    UnsupportedSchemaVersionError,
    VrsCell,
    VrsMatchForecast,
    VrsRow,
    majors,
    player_titles,
    team_titles,
)
from core.security import HLTV_BASE, hltv_match_url, redact_proxy_url, validate_hhmm

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "_conf_schema.json"

DEAD_REMOVED_FIELDS = (
    "cs2_tpm_limit",
    "cs2_sub_start_window_min",
    "cs2_sub_lineup_resolve_cap",
    "cs2_sub_player_team_refresh_hours",
    "cs2_manual_verify",
    "cs2_manual_verify_timeout",
    "cs2_vnc_ssh_host",
)


def _load_schema() -> dict[str, dict]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


# ————————————————————————— Config <-> _conf_schema.json 100% 契约 —————————————————————————


def test_config_and_schema_100_percent_parity() -> None:
    schema = _load_schema()
    default_cfg = Config()

    cfg_keys = set(Config.model_fields.keys())
    schema_keys = set(schema.keys())
    assert cfg_keys == schema_keys, (
        f"Config/Schema 键集合不一致: only_cfg={cfg_keys - schema_keys}, "
        f"only_schema={schema_keys - cfg_keys}"
    )

    for key, meta in schema.items():
        assert isinstance(meta.get("description"), str) and meta["description"].strip()
        assert meta.get("type") in {"bool", "int", "float", "string", "list"}
        assert "default" in meta

        cfg_default = getattr(default_cfg, key)
        assert cfg_default == meta["default"], (
            f"默认值不一致 {key}: Config={cfg_default!r} vs schema={meta['default']!r}"
        )

        annotation = Config.model_fields[key].annotation
        origin = get_origin(annotation)
        if origin is Literal:
            assert meta["type"] == "string"
            assert list(get_args(annotation)) == meta.get("options"), (
                f"Literal options 不一致 {key}: {get_args(annotation)!r} vs {meta.get('options')!r}"
            )
        elif annotation is bool:
            assert meta["type"] == "bool"
        elif annotation is int:
            assert meta["type"] == "int"
        elif annotation is float:
            assert meta["type"] == "float"
        elif annotation is str:
            assert meta["type"] == "string"
        elif origin is list:
            assert meta["type"] == "list"


def test_dead_fields_removed_and_required_parity_fields_present() -> None:
    schema = _load_schema()
    cfg_keys = set(Config.model_fields.keys())

    for dead in DEAD_REMOVED_FIELDS:
        assert dead not in cfg_keys
        assert dead not in schema

    assert "nodriver" not in schema["cs2_browser_backend"]["options"]
    assert schema["cs2_browser_backend"]["options"] == ["camoufox", "playwright"]
    assert schema["cs2_browser_recycle_hours"]["default"] == 1.0
    assert schema["cs2_render_idle_timeout"]["default"] == 60
    assert schema["cs2_morning_report_enabled"]["default"] is True
    assert schema["cs2_morning_report_time"]["default"] == "08:30"

    raw_text = SCHEMA_PATH.read_text(encoding="utf-8").lower()
    assert "novnc" not in raw_text
    assert "nodriver" not in raw_text


def test_legacy_v18_config_loads_cleanly_and_coerces_nodriver(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="cs2_results.config"):
        cfg = Config(
            cs2_browser_backend=" NoDriver ",  # type: ignore[arg-type]
            cs2_tpm_limit=150000,
            cs2_manual_verify=True,
            cs2_manual_verify_timeout=180,
            cs2_vnc_ssh_host="legacy.example",
            cs2_sub_start_window_min=30,
            cs2_sub_lineup_resolve_cap=2,
            cs2_sub_player_team_refresh_hours=24.0,
            unknown_future_flag="ignored",
        )

    assert cfg.cs2_browser_backend == "camoufox"
    assert any("nodriver" in rec.message.lower() for rec in caplog.records)
    assert not hasattr(cfg, "cs2_tpm_limit")
    assert not hasattr(cfg, "unknown_future_flag")


def test_browser_backend_rejects_unknown_value() -> None:
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_browser_backend="chromium")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("00:00", "00:00"),
        ("08:30", "08:30"),
        ("23:59", "23:59"),
        (" 07:05 ", "07:05"),
    ],
)
def test_morning_report_time_valid(raw: str, expected: str) -> None:
    cfg = Config(cs2_morning_report_time=raw)
    assert cfg.cs2_morning_report_time == expected


@pytest.mark.parametrize(
    "bad_time",
    ["25:99", "24:00", "8:30", "08:60", "-1:00", "08:30:00", "abc", "", "０８:３０"],
)
def test_morning_report_time_rejects_invalid(bad_time: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_morning_report_time=bad_time)


def test_force_event_id_normalization_and_validation() -> None:
    cfg = Config(
        cs2_force_include_events=[6862, " 7148, 7902 ", "6862", "8001；8002"],
        cs2_force_exclude_events="1001, 1002; 1001",
    )
    assert cfg.cs2_force_include_events == ["6862", "7148", "7902", "8001", "8002"]
    assert cfg.cs2_force_exclude_events == ["1001", "1002"]

    assert Config(cs2_force_include_events=None).cs2_force_include_events == []  # type: ignore[arg-type]
    assert Config(cs2_force_include_events=6862).cs2_force_include_events == ["6862"]  # type: ignore[arg-type]

    for bad in (["abc"], [-1], [True], ["123a"]):
        with pytest.raises(pydantic.ValidationError):
            Config(cs2_force_include_events=bad)  # type: ignore[arg-type]


def test_group_id_and_proxy_and_cross_field_validators() -> None:
    cfg = Config(
        cs2_subscribed_groups="10001, 10002; 10001",  # type: ignore[arg-type]
        cs2_debug_groups=[20001, " 20002 "],  # type: ignore[arg-type]
        cs2_proxy_url="  socks5h://user:pass@127.0.0.1:7890  ",
    )
    assert cfg.cs2_subscribed_groups == [10001, 10002]
    assert cfg.cs2_debug_groups == [20001, 20002]
    assert cfg.cs2_proxy_url == "socks5h://user:pass@127.0.0.1:7890"

    with pytest.raises(pydantic.ValidationError):
        Config(cs2_subscribed_groups=[0])
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_proxy_url="ftp://127.0.0.1:21")
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_proxy_url="http://127.0.0.1")
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_cache_matches_ttl=300, cs2_stale_matches=100)
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_backstop_window_min=200, cs2_startup_backstop_window_min=100)
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_vrs_max_age_hours=10.0, cs2_vrs_min_gap_hours=12.0)
    with pytest.raises(pydantic.ValidationError):
        Config(cs2_challenge_backoff_base_min=30, cs2_challenge_backoff_max_min=10)


# ————————————————————————— core.security 校验 —————————————————————————


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2378456", f"{HLTV_BASE}/matches/2378456/x"),
        ("1", f"{HLTV_BASE}/matches/1/x"),
        ("999999999999999", f"{HLTV_BASE}/matches/999999999999999/x"),
        (
            "https://www.hltv.org/matches/2378456/vitality-vs-spirit",
            f"{HLTV_BASE}/matches/2378456/vitality-vs-spirit",
        ),
        (
            "https://hltv.org/matches/2378456/virtus.pro-vs-g2",
            f"{HLTV_BASE}/matches/2378456/virtus.pro-vs-g2",
        ),
        (
            "https://hltv.org:443/matches/2378456/blast.tv-austin?utm=1#top",
            f"{HLTV_BASE}/matches/2378456/blast.tv-austin",
        ),
        (
            "https://www.hltv.org/matches/2378456",
            f"{HLTV_BASE}/matches/2378456",
        ),
    ],
)
def test_hltv_match_url_accepts_valid(raw: str, expected: str) -> None:
    assert hltv_match_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "0",
        "00",
        "0000",
        "01234",
        "1234567890123456",  # 16 digits
        "https://www.hltv.org/matches/0/x",
        "https://www.hltv.org/matches/000/x",
        "https://www.hltv.org/matches/0123/x",
        "https://www.hltv.org/matches/1234567890123456/x",
        "https://www.hltv.org/matches/123/.",
        "https://www.hltv.org/matches/123/..",
        "https://www.hltv.org/matches/123/%2e",
        "https://www.hltv.org/matches/123/%2E%2E",
        "https://www.hltv.org/matches/123/%252e%252e",
        "https://www.hltv.org/matches/123/a%2fb",
        "https://www.hltv.org/matches/123/a%5cb",
        "https://www.hltv.org/matches/123/a\\b",
        "https://www.hltv.org/matches/123/foo/../bar",
        "https://user:pass@www.hltv.org/matches/123/x",
        "https://user@www.hltv.org/matches/123/x",
        "https://:@www.hltv.org/matches/123/x",
        "https://@www.hltv.org/matches/123/x",
        "http://www.hltv.org/matches/123/x",
        "https://www.hltv.org:8443/matches/123/x",
        "https://evil.org/matches/123/x",
        "https://www.hltv.org.evil.org/matches/123/x",
        "https://www.hltv.org/events/123/x",
        "https://www.hltv.org/matches/123/a b",
        "https://www.hltv.org/matches/123/中文",
    ],
)
def test_hltv_match_url_rejects_invalid_and_malicious(bad_url: str) -> None:
    assert hltv_match_url(bad_url) is None


def test_validate_hhmm() -> None:
    assert validate_hhmm("00:00") == (0, 0)
    assert validate_hhmm("08:30") == (8, 30)
    assert validate_hhmm("23:59") == (23, 59)
    assert validate_hhmm(" 19:05 ") == (19, 5)

    for bad in ("25:99", "24:00", "8:30", "08:60", "08:30:00", "-01:00", "abc", "", "０８:３０"):
        assert validate_hhmm(bad) is None
    assert validate_hhmm(None) is None  # type: ignore[arg-type]


def test_redact_proxy_url() -> None:
    assert redact_proxy_url("") == ""
    assert redact_proxy_url("http://user:secret@127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert redact_proxy_url("http://tokenonly@proxy.local:3128") == "http://proxy.local:3128"
    assert (
        redact_proxy_url("socks5h://alice:p@ssw0rd@proxy.example.com:1080/path")
        == "socks5h://proxy.example.com:1080/path"
    )
    assert redact_proxy_url("http://u:p@[::1]:7890") == "http://[::1]:7890"
    msg = (
        "ProxyError via http://u1:s1@10.0.0.1:8080 and "
        "'https://u2:s2@proxy.internal:8443/x' (contact admin@example.com)"
    )
    redacted = redact_proxy_url(msg)
    assert "u1" not in redacted and "s1" not in redacted
    assert "u2" not in redacted and "s2" not in redacted
    assert "http://10.0.0.1:8080" in redacted
    assert "'https://proxy.internal:8443/x'" in redacted
    assert "admin@example.com" in redacted


# ————————————————————————— core.domain.majors —————————————————————————


def test_majors_catalog_and_aliases() -> None:
    assert len(MAJORS) == 24
    assert "24 届" in (majors.__doc__ or "")

    assert team_titles("Astralis") == 4
    assert team_titles("Vitality") == 3
    assert team_titles("Fnatic") == 3
    assert team_titles("Virtus.pro") == 2
    assert team_titles("Outsiders") == 2
    assert team_titles("VP") == 2
    assert team_titles("Natus Vincere") == 2
    assert team_titles("NaVi") == 2
    assert team_titles("EnVyUs") == 1
    assert team_titles("Envy") == 1
    assert team_titles("LDLC") == 1
    assert team_titles("LDLC OL") == 1
    assert team_titles("Falcons") == 1
    assert team_titles("Nonexistent Team") == 0

    assert player_titles("dupreeh") == 5
    assert player_titles("dev1ce") == 4
    assert player_titles("ZywOo") == 3
    assert player_titles("znajder") == 1
    assert player_titles("NBK") == 2
    assert player_titles("getright") == 1
    assert player_titles("olofm") == 2


def test_player_titles_collision_guard() -> None:
    # 无 profile 信息时按静态表命中哈萨克斯坦 AdreN
    assert player_titles("AdreN") == 1
    # 已知 HLTV profile 且显式报告 0 冠时，绝不因同名冲突误标星
    assert player_titles("adreN", hltv_major_wins=0) == 0
    assert player_titles("AdreN", hltv_major_wins=0) == 0
    # 已知非冠军 player_id (北美 Eric 'adreN' Hoag = 7433) 直接返回 0
    assert player_titles("adreN", player_id="7433") == 0
    assert player_titles("AdreN", player_id="334") == 1
    # 显式正数时取 HLTV 与静态表较大值
    assert player_titles("ZywOo", hltv_major_wins=3) == 3
    assert player_titles("ZywOo", hltv_major_wins=4) == 4
    assert player_titles("ZywOo", hltv_major_wins=2) == 3


# ————————————————————————— core.domain.errors & models —————————————————————————


def test_domain_errors_and_command_result() -> None:
    assert issubclass(FetchBlockedError, FetchError)
    assert issubclass(FetchTimeoutError, FetchError)
    assert issubclass(FetchNetworkError, FetchError)
    for exc_cls in (
        FetchError,
        ParseError,
        RenderError,
        ConfigError,
        StorageError,
        UnsupportedSchemaVersionError,
    ):
        assert issubclass(exc_cls, Cs2Error)

    res = CommandResult.image(b"\x89PNG", caption="战报", mentions=["12345"])
    assert res.ok is True
    assert res.images == [b"\x89PNG"]
    assert res.messages == ["战报"]
    assert res.mentions == ["12345"]

    err = CommandResult.error("抓取受限", error_code="fetch_blocked")
    assert err.ok is False
    assert err.error_code == "fetch_blocked"
    assert err.images == []


def test_domain_models_helpers_and_fixtures_wiring(
    fixtures_dir: Path, tmp_data_dir: Path
) -> None:
    assert fixtures_dir.is_dir()
    assert tmp_data_dir.is_dir()

    ps = PlayerStat(nick="donk", rating=1.42, kills=28, deaths=14)
    assert ps.kd == "28-14"
    assert PlayerStat(nick="x", rating=1.0).kd is None

    m1 = MapResult(
        name="Mirage", mapstatsid="101", team1_score=13, team2_score=7, winner="team1", finished=True
    )
    m2 = MapResult(
        name="Nuke", mapstatsid=None, team1_score=13, team2_score=10, winner="team1", finished=True
    )
    assert m1.key() == "101"
    assert m2.key() == "Nuke:13-10"

    vrs = VrsMatchForecast(
        settled=False,
        rows=[
            VrsRow(name="Spirit", current=VrsCell(points="1900pt", rank=2)),
            VrsRow(name="Vitality", current=VrsCell(points="1950pt", rank=1)),
        ],
    )
    paired = vrs.pair("Vitality", "Spirit")
    assert paired is not None and paired[0].name == "Vitality" and paired[1].name == "Spirit"
    assert VrsCell(points="+24pt").signed is True
    assert VrsCell(points="1900pt").signed is False

    md = MatchDetail(
        match_id="2378456",
        url=f"{HLTV_BASE}/matches/2378456/x",
        event_name="Major",
        best_of=3,
        maps=[m1, m2],
        team1_logo="https://img-cdn.hltv.org/teamlogo/1.png",
        team2_logo="https://img-cdn.hltv.org/teamlogo/2.png",
    )
    assert md.series1 == 2 and md.series2 == 0 and md.series_over is True
    assert len(md.logo_urls()) == 2

    fm = FinishedMatch(
        match_id="1", team1="A", team2="B", score1=2, score2=0, winner="team1", finished_unix=12345
    )
    sched = fm.to_scheduled()
    assert sched.status == "finished" and sched.start_unix == 12345 and sched.score1 == 2

    ev_sched = EventSchedule(
        event_id="8000",
        name="Test Major",
        logo_url="https://img-cdn.hltv.org/eventlogo/8000.png",
        swiss=SwissGroup(
            columns=[
                SwissColumn(
                    status="finished",
                    records=[
                        SwissRecord(
                            record="3-0",
                            kind="advanced",
                            teams=[TeamRef(name="Vitality", logo_url="https://img-cdn.hltv.org/t1.png")],
                        )
                    ],
                )
            ]
        ),
    )
    assert ev_sched.has_structure() is True
    assert ev_sched.logo_urls() == [
        "https://img-cdn.hltv.org/eventlogo/8000.png",
        "https://img-cdn.hltv.org/t1.png",
    ]

    profile = PlayerProfile(
        player_id="21167",
        nick="donk",
        rating=1.38,
        round_swing=3.15,
        rating_version="3.0",
    )
    stats = profile.to_stats()
    assert stats.rating == 1.38
    assert stats.round_swing == 3.15
    assert stats.rating_version == "3.0"

    rk = RankingEntry(rank=1, name="Vitality", players=[("11893", "ZywOo"), ("7322", "apEX")])
    assert rk.resolved_player_ids == ["11893", "7322"]
