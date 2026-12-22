"""Comprehensive unit and integration tests for the NHL IRC Hockey Bot."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from bot import run_dry_run
from commands import CommandHandler
from config import Config, IRCConfig, MonitorConfig, load_config
from formatting import (
    IRCFormatter,
    format_local_time,
    ordinal_period,
    split_irc_message,
    strip_mirc,
)
from irc_client import AsyncIRCClient, TokenBucket, parse_irc_line
from monitor import GameMonitor
from nhl_api import (
    NHLAPIClient,
    decode_goal_strength,
    extract_goalie_decisions,
    extract_goals_from_pbp,
    extract_starting_goalies,
)
from state import StateStore
from teams import NHL_TEAMS, resolve_team

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


# ---------------------------------------------------------------------------
# Config & Teams
# ---------------------------------------------------------------------------
def test_config_toml_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        """
[irc]
server = "irc.example.org"
port = 6697
tls = true
nick = "tomlbot"
channels = ["#hockey", "nhl"]

[monitor]
tracked_teams = ["tor", "edm"]
live_poll_interval = 25

[bot]
command_prefix = "?"
timezone = "America/Toronto"
use_colors = false
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("IRC_NICK", "envbot")
    monkeypatch.setenv("NHL_TRACKED_TEAMS", "WSH,CGY")
    monkeypatch.delenv("BOT_TIMEZONE", raising=False)
    monkeypatch.delenv("IRC_SERVER", raising=False)
    monkeypatch.delenv("BOT_USE_COLORS", raising=False)

    cfg = load_config(config_path=toml_file, env_path=tmp_path / "missing.env")
    assert cfg.irc.server == "irc.example.org"
    assert cfg.irc.nick == "envbot"
    assert cfg.irc.channels == ["#hockey", "#nhl"]
    assert cfg.monitor.tracked_teams == ["WSH", "CGY"]
    assert cfg.monitor.live_poll_interval == 25
    assert cfg.bot.command_prefix == "?"
    assert cfg.bot.timezone == "America/Toronto"
    assert cfg.bot.use_colors is False


def test_team_resolution_all_32_and_nicknames() -> None:
    assert len(NHL_TEAMS) == 32
    assert resolve_team("TOR").abbrev == "TOR"  # type: ignore[union-attr]
    assert resolve_team("leafs").abbrev == "TOR"  # type: ignore[union-attr]
    assert resolve_team("caps").abbrev == "WSH"  # type: ignore[union-attr]
    assert resolve_team("habs").abbrev == "MTL"  # type: ignore[union-attr]
    assert resolve_team("Oilers").abbrev == "EDM"  # type: ignore[union-attr]
    assert resolve_team("utah").abbrev == "UTA"  # type: ignore[union-attr]
    assert resolve_team("mammoth").abbrev == "UTA"  # type: ignore[union-attr]
    assert resolve_team("New York") is None  # Ambiguous NYI vs NYR
    assert resolve_team("nonexistent") is None


# ---------------------------------------------------------------------------
# Formatting & 512-byte IRC line splitting
# ---------------------------------------------------------------------------
def test_irc_512_byte_splitting_and_utf8_safety() -> None:
    long_msg = " | ".join(
        [f"Team{i} Montréal 3-2 Québec (2nd 14:2{i})" for i in range(25)]
    )
    chunks = split_irc_message(long_msg, target="#nhl-hockey")
    assert len(chunks) >= 2
    for chunk in chunks:
        wire = f":nhlbot!nhlbot@very.long.hostmask.example.net PRIVMSG #nhl-hockey :{chunk}\r\n"
        assert len(wire.encode("utf-8")) <= 512
        assert "\r" not in chunk and "\n" not in chunk


def test_timezone_and_period_formatting() -> None:
    tz = ZoneInfo("America/Regina")  # Permanent CST (UTC-6)
    assert format_local_time("2026-12-22T02:00:00Z", tz) == "8:00 PM CST"
    assert ordinal_period(1, "REG") == "1st"
    assert ordinal_period(2, "REG") == "2nd"
    assert ordinal_period(3, "REG") == "3rd"
    assert ordinal_period(4, "OT") == "OT"
    assert ordinal_period(5, "OT") == "2OT"
    assert ordinal_period(5, "SO") == "SO"


# ---------------------------------------------------------------------------
# NHL situationCode strength decoder & PBP/Boxscore parsers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("code", "scorer_team", "expected"),
    [
        ("1551", 10, "EV"),      # 5v5 both goalies
        ("1451", 22, "PP"),      # Home 5v4 PP
        ("1451", 10, "SH"),      # Away 4v5 SH
        ("1541", 10, "PP"),      # Away 5v4 PP
        ("1560", 22, "EV"),      # Home 6v5 pulled goalie (extra attacker, EV!)
        ("1560", 10, "EN"),      # Away scores on Home's empty net (5v6, EV+EN -> EN)
        ("1460", 10, "SH EN"),   # Away shorthanded empty-net goal vs Home 6v4 pulled goalie
        ("1540", 10, "PP EN"),   # Away PP empty-net goal
        ("0101", 10, "PS"),      # Away penalty shot
        ("1010", 22, "PS"),      # Home penalty shot
    ],
)
def test_decode_goal_strength(code: str, scorer_team: int, expected: str) -> None:
    assert decode_goal_strength(code, scorer_team, away_team_id=10, home_team_id=22) == expected


def test_extract_goals_and_boxscore_from_fixtures() -> None:
    pbp = json.loads((FIXTURES_DIR / "sample_game_pbp.json").read_text(encoding="utf-8"))
    box = json.loads((FIXTURES_DIR / "sample_game_boxscore.json").read_text(encoding="utf-8"))

    goals = extract_goals_from_pbp(pbp)
    assert len(goals) == 7
    assert goals[0].scorer_name == "Auston Matthews"
    assert goals[0].strength == "EV"
    assert goals[1].scorer_name == "Leon Draisaitl"
    assert goals[1].strength == "PP"
    assert goals[2].scorer_name == "William Nylander"
    assert goals[2].strength == "SH"
    assert goals[5].scorer_name == "Connor McDavid"
    assert goals[5].strength == "EV"  # 6v5 extra attacker!
    assert goals[6].period_type == "OT"

    away_g, home_g = extract_starting_goalies(box)
    assert away_g == "J. Woll"
    assert home_g == "S. Skinner"

    win_g, loss_g = extract_goalie_decisions(box)
    assert "S. Skinner" in win_g and "28/31" in win_g
    assert "J. Woll" in loss_g and "30/34" in loss_g


# ---------------------------------------------------------------------------
# GameMonitor: Deduplication, Stat Corrections, Disallowed Goals, Adaptive Sleep
# ---------------------------------------------------------------------------
def test_monitor_lifecycle_stat_correction_disallowed_and_restart_dedup(tmp_path: Path) -> None:
    pbp = json.loads((FIXTURES_DIR / "sample_game_pbp.json").read_text(encoding="utf-8"))
    box = json.loads((FIXTURES_DIR / "sample_game_boxscore.json").read_text(encoding="utf-8"))
    db_file = tmp_path / "state.db"

    formatter = IRCFormatter(use_colors=False, tz=ZoneInfo("America/Regina"))
    api = NHLAPIClient()

    async def noop(_: str) -> None:
        return None

    with StateStore(db_file) as store:
        mon = GameMonitor(api, store, formatter, MonitorConfig(), noop)

        # 1. Start game with 1st goal
        snap1 = copy.deepcopy(pbp)
        snap1["gameState"] = "LIVE"
        snap1["awayTeam"]["score"] = 1
        snap1["homeTeam"]["score"] = 0
        snap1["periodDescriptor"] = {"number": 1, "periodType": "REG"}
        snap1["clock"] = {"inIntermission": False}
        snap1["plays"] = [p for p in pbp["plays"] if p["sortOrder"] <= 42]

        msgs1 = mon.process_game_snapshot(snap1, boxscore_data=box)
        assert any("[PUCK DROP]" in m and "TOR @ EDM" in m for m in msgs1)
        assert any("[GOAL!]" in m and "Auston Matthews" in m for m in msgs1)

        # 2. Same snapshot again -> 0 messages
        assert mon.process_game_snapshot(snap1, boxscore_data=box) == []

        # 3. Official stat correction: add secondary assist (Morgan Rielly) to goal #66
        snap2 = copy.deepcopy(snap1)
        snap2["plays"][-1]["details"]["assist2PlayerId"] = 8476853
        msgs2 = mon.process_game_snapshot(snap2, boxscore_data=box)
        assert len(msgs2) == 1
        assert "[SCORING CHANGE]" in msgs2[0] and "Morgan Rielly" in msgs2[0]

        # 4. Disallowed goal: remove goal #66 from plays (keep period-start so plays non-empty)
        snap3 = copy.deepcopy(snap2)
        snap3["plays"] = [p for p in snap2["plays"] if p["eventId"] != 66]
        snap3["awayTeam"]["score"] = 0
        msgs3 = mon.process_game_snapshot(snap3, boxscore_data=box)
        assert len(msgs3) == 1
        assert "[NO GOAL]" in msgs3[0] and "Auston Matthews" in msgs3[0]

        # 5. Re-polling snap3 must not re-announce disallowed goal
        assert mon.process_game_snapshot(snap3, boxscore_data=box) == []

        # 6. Jump to game final
        msgs_final = mon.process_game_snapshot(pbp, boxscore_data=box)
        assert any("[FINAL/OT]" in m and "S. Skinner" in m for m in msgs_final)

    # Simulate full bot restart by reopening SQLite DB from disk
    with StateStore(db_file) as reopened:
        mon2 = GameMonitor(api, reopened, formatter, MonitorConfig(), noop)
        assert mon2.process_game_snapshot(pbp, boxscore_data=box) == []


def test_monitor_adaptive_polling_sleep() -> None:
    store = StateStore(":memory:")
    formatter = IRCFormatter(use_colors=False)
    api = NHLAPIClient()

    async def noop(_: str) -> None:
        return None

    cfg = MonitorConfig(
        live_poll_interval=20,
        pregame_window_seconds=600,
        schedule_poll_interval=3600,
        idle_max_sleep_seconds=1800,
    )
    mon = GameMonitor(api, store, formatter, cfg, noop)
    now = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)
    mon._last_schedule_fetch = 1e12  # recently fetched

    # Case 1: Live game -> 20s sleep
    mon._schedule_games = {
        1: {"id": 1, "gameState": "LIVE", "startTimeUTC": now.isoformat()}
    }
    assert mon.compute_next_sleep(now) == 20.0

    # Case 2: Upcoming game in 20 minutes -> sleeps ~10 minutes until pregame window
    future_start = now + timedelta(minutes=20)
    mon._schedule_games = {
        2: {"id": 2, "gameState": "FUT", "startTimeUTC": future_start.isoformat()}
    }
    sleep_s = mon.compute_next_sleep(now)
    assert 590.0 <= sleep_s <= 610.0

    # Case 3: No games -> sleeps politely up to idle_max_sleep_seconds
    mon._schedule_games = {}
    assert mon.compute_next_sleep(now) == 1800.0
    store.close()


# ---------------------------------------------------------------------------
# Commands: !nhl, !today, !team, !player (skater/goalie/ambiguous), !standings, !help, cooldown
# ---------------------------------------------------------------------------
class FakeNHLAPIClient(NHLAPIClient):
    """Offline mock NHL API client for testing all IRC commands deterministically."""

    async def get_score_day(self, date_str: str = "now", *, cache_ttl: float = 15.0) -> dict[str, Any]:
        return {
            "currentDate": "2026-12-22",
            "games": [
                {
                    "id": 2026020501,
                    "gameState": "LIVE",
                    "awayTeam": {"abbrev": "TOR", "score": 2, "sog": 18},
                    "homeTeam": {"abbrev": "MTL", "score": 1, "sog": 15},
                    "periodDescriptor": {"number": 2, "periodType": "REG"},
                    "clock": {"timeRemaining": "11:04", "inIntermission": False},
                    "venue": {"default": "Bell Centre"},
                },
                {
                    "id": 2026020502,
                    "gameState": "FUT",
                    "startTimeUTC": "2026-12-23T02:00:00Z",
                    "awayTeam": {"abbrev": "EDM"},
                    "homeTeam": {"abbrev": "CGY"},
                    "venue": {"default": "Scotiabank Saddledome"},
                },
            ],
        }

    async def get_standings(self, date_str: str = "now", *, cache_ttl: float = 60.0) -> dict[str, Any]:
        return {
            "standings": [
                {
                    "seasonId": 20262027,
                    "teamAbbrev": {"default": "TOR"},
                    "teamName": {"default": "Toronto Maple Leafs"},
                    "conferenceName": "Eastern",
                    "divisionName": "Atlantic",
                    "divisionSequence": 1,
                    "conferenceSequence": 2,
                    "wildcardSequence": 0,
                    "gamesPlayed": 34,
                    "wins": 22,
                    "losses": 9,
                    "otLosses": 3,
                    "points": 47,
                    "goalFor": 115,
                    "goalAgainst": 88,
                    "goalDifferential": 27,
                    "streakCode": "W",
                    "streakCount": 4,
                    "l10Wins": 7,
                    "l10Losses": 2,
                    "l10OtLosses": 1,
                },
                {
                    "seasonId": 20262027,
                    "teamAbbrev": {"default": "WSH"},
                    "teamName": {"default": "Washington Capitals"},
                    "conferenceName": "Eastern",
                    "divisionName": "Metropolitan",
                    "divisionSequence": 1,
                    "conferenceSequence": 1,
                    "wildcardSequence": 0,
                    "gamesPlayed": 34,
                    "wins": 24,
                    "losses": 8,
                    "otLosses": 2,
                    "points": 50,
                    "goalFor": 122,
                    "goalAgainst": 85,
                    "goalDifferential": 37,
                    "streakCode": "W",
                    "streakCount": 2,
                    "l10Wins": 8,
                    "l10Losses": 2,
                    "l10OtLosses": 0,
                },
                {
                    "seasonId": 20262027,
                    "teamAbbrev": {"default": "OTT"},
                    "teamName": {"default": "Ottawa Senators"},
                    "conferenceName": "Eastern",
                    "divisionName": "Atlantic",
                    "divisionSequence": 4,
                    "conferenceSequence": 7,
                    "wildcardSequence": 1,
                    "gamesPlayed": 34,
                    "wins": 19,
                    "losses": 13,
                    "otLosses": 2,
                    "points": 40,
                    "goalFor": 102,
                    "goalAgainst": 99,
                    "goalDifferential": 3,
                    "streakCode": "L",
                    "streakCount": 1,
                    "l10Wins": 5,
                    "l10Losses": 4,
                    "l10OtLosses": 1,
                },
            ]
        }

    async def get_team_special_teams(
        self, season_id: int | None = None, *, cache_ttl: float = 300.0
    ) -> dict[str, dict[str, float]]:
        return {"toronto maple leafs": {"pp_pct": 25.4, "pk_pct": 82.1}}

    async def search_players(
        self, query: str, *, active_only: bool = True, limit: int = 12, cache_ttl: float = 120.0
    ) -> list[dict[str, Any]]:
        q = query.lower()
        if "hughes" in q:
            return [
                {"playerId": 8481559, "name": "Jack Hughes", "teamAbbrev": "NJD", "positionCode": "C", "active": True},
                {"playerId": 8480800, "name": "Quinn Hughes", "teamAbbrev": "VAN", "positionCode": "D", "active": True},
                {"playerId": 8482684, "name": "Luke Hughes", "teamAbbrev": "NJD", "positionCode": "D", "active": True},
            ]
        if "mcdavid" in q:
            return [
                {"playerId": 8478402, "name": "Connor McDavid", "teamAbbrev": "EDM", "positionCode": "C", "active": True}
            ]
        if "hellebuyck" in q:
            return [
                {"playerId": 8476945, "name": "Connor Hellebuyck", "teamAbbrev": "WPG", "positionCode": "G", "active": True}
            ]
        return []

    async def get_player_landing(self, player_id: int, *, cache_ttl: float = 60.0) -> dict[str, Any]:
        if player_id == 8478402:
            return {
                "firstName": {"default": "Connor"},
                "lastName": {"default": "McDavid"},
                "position": "C",
                "currentTeamAbbrev": "EDM",
                "sweaterNumber": 97,
                "featuredStats": {
                    "season": 20262027,
                    "regularSeason": {
                        "subSeason": {
                            "gamesPlayed": 33,
                            "goals": 19,
                            "assists": 38,
                            "points": 57,
                            "plusMinus": 16,
                            "powerPlayGoals": 6,
                            "powerPlayPoints": 22,
                            "shots": 112,
                            "shootingPctg": 0.1696,
                        }
                    },
                },
            }
        return {
            "firstName": {"default": "Connor"},
            "lastName": {"default": "Hellebuyck"},
            "position": "G",
            "currentTeamAbbrev": "WPG",
            "sweaterNumber": 37,
            "featuredStats": {
                "season": 20262027,
                "regularSeason": {
                    "subSeason": {
                        "gamesPlayed": 26,
                        "wins": 20,
                        "losses": 4,
                        "otLosses": 2,
                        "goalsAgainstAvg": 2.04,
                        "savePctg": 0.928,
                        "shutouts": 4,
                    }
                },
            },
        }


@pytest.mark.asyncio
async def test_commands_end_to_end_and_cooldowns() -> None:
    cfg = Config()
    cfg.bot.use_colors = False
    cfg.bot.command_cooldown_seconds = 60.0
    cfg.bot.user_cooldown_seconds = 0.0
    formatter = IRCFormatter(use_colors=False, tz=ZoneInfo("America/Regina"))
    handler = CommandHandler(api=FakeNHLAPIClient(), formatter=formatter, config=cfg)

    # !help
    help_out = await handler.handle_message("#hockey", "alice", "!help")
    assert len(help_out) == 2
    assert "!nhl" in help_out[0] and "!standings" in help_out[1]

    # Cooldown suppresses immediate repeat of !help in same channel
    assert await handler.handle_message("#hockey", "bob", "!help") == []

    # !score leafs (nickname resolution + live game)
    score_out = await handler.handle_message("#hockey", "alice", "!score leafs")
    assert len(score_out) == 1
    assert "TOR 2 - 1 MTL" in score_out[0] and "2nd 11:04" in score_out[0]

    # !today (timezone conversion to America/Regina)
    today_out = await handler.handle_message("#hockey", "alice", "!today")
    assert len(today_out) == 1
    assert "TOR 2-1 MTL" in today_out[0] and "8:00 PM CST" in today_out[0]

    # !team leafs (standings + PP%/PK%)
    team_out = await handler.handle_message("#hockey", "alice", "!team leafs")
    assert len(team_out) == 1
    assert "22-9-3" in team_out[0] and "47 pts" in team_out[0]
    assert "PP: 25.4% / PK: 82.1%" in team_out[0] and "Streak: W4" in team_out[0]
    assert "L10: 7-2-1" in team_out[0]

    # !player ambiguous ("hughes") -> lists matches
    cfg.bot.command_cooldown_seconds = 0.0
    amb_out = await handler.handle_message("#hockey", "alice", "!player hughes")
    assert "Multiple matches" in amb_out[0] and "Jack Hughes" in amb_out[0] and "Quinn Hughes" in amb_out[0]

    # !player skater ("mcdavid")
    skater_out = await handler.handle_message("#hockey", "alice", "!player mcdavid")
    assert "Connor McDavid #97 (EDM, C)" in skater_out[0]
    assert "19G 38A 57P" in skater_out[0] and "+/-: +16" in skater_out[0]
    assert "PPG/PPP: 6/22" in skater_out[0] and "17.0%" in skater_out[0]

    # !player goalie ("hellebuyck")
    goalie_out = await handler.handle_message("#hockey", "alice", "!player hellebuyck")
    assert "Connor Hellebuyck #37 (WPG, G)" in goalie_out[0]
    assert "20-4-2" in goalie_out[0] and "GAA: 2.04" in goalie_out[0]
    assert "SV%: .928" in goalie_out[0] and "SO: 4" in goalie_out[0]

    # !standings wildcard & div
    wc_out = await handler.handle_message("#hockey", "alice", "!standings wildcard")
    assert any("EAST PLAYOFFS" in line and "WC1:OTT(40)" in line for line in wc_out)
    div_out = await handler.handle_message("#hockey", "alice", "!standings atl")
    assert any("ATLANTIC" in line and "TOR 47(22-9-3)" in line for line in div_out)


# ---------------------------------------------------------------------------
# IRC protocol parsing, SASL handshake, and rate limiter
# ---------------------------------------------------------------------------
def test_irc_line_parser() -> None:
    msg = parse_irc_line("@time=2026-12-22T01:00:00Z :alice!~a@host.net PRIVMSG #hockey :!score TOR")
    assert msg.tags["time"] == "2026-12-22T01:00:00Z"
    assert msg.nick == "alice"
    assert msg.command == "PRIVMSG"
    assert msg.params == ["#hockey", "!score TOR"]


@pytest.mark.asyncio
async def test_irc_sasl_plain_and_ping_pong() -> None:
    cfg = IRCConfig(
        nick="nhlbot",
        auth_method="sasl",
        sasl_username="myuser",
        sasl_password="secretpassword",
        channels=["#hockey"],
    )
    client = AsyncIRCClient(cfg)

    await client._handle_irc_message(parse_irc_line(":srv PING :token123"))
    _, _, line = client._send_queue.get_nowait()
    assert line == "PONG :token123"

    # Simulate SASL CAP negotiation
    await client._handle_irc_message(parse_irc_line(":srv CAP * LS :multi-prefix sasl=PLAIN"))
    _, _, line = client._send_queue.get_nowait()
    assert line == "CAP REQ :sasl"

    await client._handle_irc_message(parse_irc_line(":srv CAP * ACK :sasl"))
    _, _, line = client._send_queue.get_nowait()
    assert line == "AUTHENTICATE PLAIN"

    await client._handle_irc_message(parse_irc_line("AUTHENTICATE +"))
    _, _, line = client._send_queue.get_nowait()
    assert line.startswith("AUTHENTICATE ")

    await client._handle_irc_message(parse_irc_line(":srv 903 nhlbot :SASL authentication successful"))
    _, _, line = client._send_queue.get_nowait()
    assert line == "CAP END"


@pytest.mark.asyncio
async def test_token_bucket_allows_burst_and_paces() -> None:
    bucket = TokenBucket(rate=20.0, capacity=2)
    await bucket.acquire()
    await bucket.acquire()
    start = asyncio.get_running_loop().time()
    await bucket.acquire()
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed >= 0.04


# ---------------------------------------------------------------------------
# Offline dry-run CLI verification
# ---------------------------------------------------------------------------
def test_dry_run_mode_passes(tmp_path: Path) -> None:
    cfg = Config()
    cfg.bot.use_colors = True
    rc = run_dry_run(
        config=cfg,
        pbp_path=FIXTURES_DIR / "sample_game_pbp.json",
        boxscore_path=FIXTURES_DIR / "sample_game_boxscore.json",
        db_path=tmp_path / "dryrun.db",
        ansi_preview=False,
    )
    assert rc == 0
