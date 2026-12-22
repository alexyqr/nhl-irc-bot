#!/usr/bin/env python3
"""Main entrypoint for the NHL IRC Hockey Bot.

Supports:
  - Normal live IRC + real-time NHL game monitoring mode
  - Offline dry-run replay mode (`--dry-run`) to verify formatting, stat
    corrections, disallowed goals, IRC 512-byte limits, and SQLite deduplication
    without connecting to IRC or waiting for a live game.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import re
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any

from commands import CommandHandler
from config import Config, load_config
from formatting import IRCFormatter, split_irc_message, strip_mirc
from irc_client import AsyncIRCClient
from monitor import GameMonitor
from nhl_api import NHLAPIClient
from state import StateStore

logger = logging.getLogger("nhl_irc_bot")

_MIRC_TO_ANSI = {
    "00": "97",  # white
    "01": "30",  # black
    "02": "34",  # blue
    "03": "32",  # green
    "04": "91",  # red
    "05": "31",  # brown/dark red
    "06": "35",  # purple
    "07": "33",  # orange/yellow
    "08": "93",  # bright yellow
    "09": "92",  # light green
    "10": "36",  # teal/cyan
    "11": "96",  # light cyan
    "12": "94",  # light blue
    "13": "95",  # pink
    "14": "90",  # grey
    "15": "37",  # light grey
}


def render_mirc_to_ansi(text: str) -> str:
    """Convert mIRC bold/color codes to ANSI terminal escape sequences for previewing."""
    bold_on = False

    def repl_color(match: re.Match[str]) -> str:
        fg = match.group(1)
        if not fg:
            return "\x1b[39m"
        code = _MIRC_TO_ANSI.get(fg.zfill(2), "39")
        return f"\x1b[{code}m"

    out = re.sub(r"\x03(\d{1,2})?(?:,\d{1,2})?", repl_color, text)
    parts: list[str] = []
    for ch in out:
        if ch == "\x02":
            bold_on = not bold_on
            parts.append("\x1b[1m" if bold_on else "\x1b[22m")
        elif ch == "\x0f":
            bold_on = False
            parts.append("\x1b[0m")
        else:
            parts.append(ch)
    parts.append("\x1b[0m")
    return "".join(parts)


def setup_logging(level: str) -> None:
    numeric = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _build_replay_frames(pbp: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Slice a finished game play-by-play JSON into progressive live snapshots.

    Includes an optional simulated stat correction and disallowed goal mid-game
    when using the bundled sample fixture (or progressive play replay for any file).
    """
    all_plays = sorted(pbp.get("plays") or [], key=lambda p: p.get("sortOrder", 0))
    frames: list[tuple[str, dict[str, Any]]] = []

    def make_frame(
        *,
        game_state: str,
        plays_subset: list[dict[str, Any]],
        period_num: int,
        period_type: str,
        in_intermission: bool,
        away_score: int,
        home_score: int,
    ) -> dict[str, Any]:
        snap = copy.deepcopy(pbp)
        snap["gameState"] = game_state
        snap["plays"] = plays_subset
        snap["periodDescriptor"] = {"number": period_num, "periodType": period_type}
        snap["clock"] = {
            "timeRemaining": "00:00" if in_intermission else "10:00",
            "inIntermission": in_intermission,
            "running": not in_intermission and game_state == "LIVE",
        }
        snap.setdefault("awayTeam", {})["score"] = away_score
        snap.setdefault("homeTeam", {})["score"] = home_score
        return snap

    # Frame 1: Game starts (0-0, 1st period, before goals)
    frames.append(
        (
            "Game Start (Puck Drop)",
            make_frame(
                game_state="LIVE",
                plays_subset=[],
                period_num=1,
                period_type="REG",
                in_intermission=False,
                away_score=0,
                home_score=0,
            ),
        )
    )

    # Walk through milestones (goals, period-end, period-start OT/SO)
    running_away = 0
    running_home = 0
    accumulated: list[dict[str, Any]] = []
    first_goal_idx: int | None = None

    for play in all_plays:
        accumulated.append(copy.deepcopy(play))
        kind = play.get("typeDescKey")
        pdesc = play.get("periodDescriptor") or {}
        pnum = int(pdesc.get("number") or 1)
        ptype = str(pdesc.get("periodType") or "REG").upper()

        if kind == "goal" and ptype != "SO":
            details = play.get("details") or {}
            running_away = int(details.get("awayScore", running_away))
            running_home = int(details.get("homeScore", running_home))
            if first_goal_idx is None:
                first_goal_idx = len(accumulated) - 1
            frames.append(
                (
                    f"Goal Event #{play.get('eventId')} (P{pnum} {play.get('timeInPeriod', '')})",
                    make_frame(
                        game_state="LIVE",
                        plays_subset=copy.deepcopy(accumulated),
                        period_num=pnum,
                        period_type=ptype,
                        in_intermission=False,
                        away_score=running_away,
                        home_score=running_home,
                    ),
                )
            )

            # Demonstrate stat correction on the very first goal if it has an assist
            if len(accumulated) - 1 == first_goal_idx:
                d = accumulated[first_goal_idx].get("details") or {}
                if d.get("assist1PlayerId") and not d.get("assist2PlayerId"):
                    roster = pbp.get("rosterSpots") or []
                    same_team = [
                        r["playerId"]
                        for r in roster
                        if r.get("teamId") == d.get("eventOwnerTeamId")
                        and r.get("playerId") not in (d.get("scoringPlayerId"), d.get("assist1PlayerId"))
                        and r.get("positionCode") != "G"
                    ]
                    if same_team:
                        d["assist2PlayerId"] = same_team[0]
                        frames.append(
                            (
                                f"Simulated Stat Correction on Goal #{play.get('eventId')}",
                                make_frame(
                                    game_state="LIVE",
                                    plays_subset=copy.deepcopy(accumulated),
                                    period_num=pnum,
                                    period_type=ptype,
                                    in_intermission=False,
                                    away_score=running_away,
                                    home_score=running_home,
                                ),
                            )
                        )

        elif kind == "period-end" and ptype != "SO":
            # Before Period 3 ends, demonstrate a goal review -> disallowed/overturned goal
            if pnum == 3:
                away_id = (pbp.get("awayTeam") or {}).get("id")
                roster = pbp.get("rosterSpots") or []
                skater = next(
                    (r for r in roster if r.get("teamId") == away_id and r.get("positionCode") != "G"),
                    None,
                )
                if skater:
                    fake_goal = {
                        "eventId": 999901,
                        "sortOrder": int(play.get("sortOrder", 400)) - 1,
                        "periodDescriptor": {"number": 3, "periodType": "REG"},
                        "timeInPeriod": "19:22",
                        "timeRemaining": "00:38",
                        "situationCode": "1551",
                        "typeCode": 505,
                        "typeDescKey": "goal",
                        "details": {
                            "eventOwnerTeamId": away_id,
                            "scoringPlayerId": skater["playerId"],
                            "shotType": "tip-in",
                            "awayScore": running_away + 1,
                            "homeScore": running_home,
                        },
                    }
                    pre_p3_end = copy.deepcopy(accumulated[:-1])
                    frames.append(
                        (
                            "Simulated Under-Review Goal (overturned next frame)",
                            make_frame(
                                game_state="LIVE",
                                plays_subset=pre_p3_end + [fake_goal],
                                period_num=3,
                                period_type="REG",
                                in_intermission=False,
                                away_score=running_away + 1,
                                home_score=running_home,
                            ),
                        )
                    )
                    frames.append(
                        (
                            "Simulated Disallowed/Overturned Goal",
                            make_frame(
                                game_state="LIVE",
                                plays_subset=pre_p3_end,
                                period_num=3,
                                period_type="REG",
                                in_intermission=False,
                                away_score=running_away,
                                home_score=running_home,
                            ),
                        )
                    )

            frames.append(
                (
                    f"End of Period {pnum} ({ptype})",
                    make_frame(
                        game_state="LIVE",
                        plays_subset=copy.deepcopy(accumulated),
                        period_num=pnum,
                        period_type=ptype,
                        in_intermission=True,
                        away_score=running_away,
                        home_score=running_home,
                    ),
                )
            )
        elif kind == "period-start" and (ptype in ("OT", "SO") or pnum >= 4):
            frames.append(
                (
                    f"Transition to {ptype} (Period {pnum})",
                    make_frame(
                        game_state="LIVE",
                        plays_subset=copy.deepcopy(accumulated),
                        period_num=pnum,
                        period_type=ptype,
                        in_intermission=False,
                        away_score=running_away,
                        home_score=running_home,
                    ),
                )
            )

    # Final frame: Complete finished game as stored in JSON
    final_snap = copy.deepcopy(pbp)
    final_snap["plays"] = copy.deepcopy(accumulated)
    final_snap["gameState"] = "OFF"
    frames.append(("Game Final (OFF)", final_snap))
    return frames


def run_dry_run(
    config: Config,
    pbp_path: Path,
    boxscore_path: Path | None = None,
    db_path: Path | None = None,
    ansi_preview: bool = False,
) -> int:
    """Offline dry-run replay verifying formatting, byte lengths, and deduplication."""
    if not pbp_path.is_file():
        print(f"Error: play-by-play fixture not found: {pbp_path}", file=sys.stderr)
        return 1

    pbp_data = json.loads(pbp_path.read_text(encoding="utf-8"))
    boxscore_data: dict[str, Any] | None = None
    if boxscore_path and boxscore_path.is_file():
        boxscore_data = json.loads(boxscore_path.read_text(encoding="utf-8"))
    else:
        sibling_box = pbp_path.with_name(pbp_path.name.replace("pbp", "boxscore"))
        if sibling_box != pbp_path and sibling_box.is_file():
            boxscore_data = json.loads(sibling_box.read_text(encoding="utf-8"))

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="nhl_bot_dryrun_")
        resolved_db = Path(temp_dir.name) / "dryrun_state.db"
    else:
        resolved_db = db_path

    try:
        formatter = IRCFormatter(use_colors=config.bot.use_colors, tz=config.bot.tzinfo)
        api = NHLAPIClient()  # Not used for network in dry-run

        async def _noop_broadcast(_: str) -> None:
            return None

        print(f"=== NHL IRC Bot Offline Dry-Run Replay ===")
        print(f"Fixture : {pbp_path}")
        print(f"Boxscore: {boxscore_path or (sibling_box if 'sibling_box' in locals() and sibling_box.is_file() else 'None')}")
        print(f"State DB: {resolved_db}")
        print(f"Colors  : {'mIRC' if config.bot.use_colors else 'plain'} | TZ: {config.bot.timezone}")
        print("-" * 72)

        frames = _build_replay_frames(pbp_data)
        total_emitted = 0
        max_wire_bytes = 0

        with StateStore(resolved_db) as state:
            monitor = GameMonitor(api, state, formatter, config.monitor, _noop_broadcast)

            for step_idx, (label, snap) in enumerate(frames, start=1):
                msgs = monitor.process_game_snapshot(snap, boxscore_data=boxscore_data)
                if msgs:
                    print(f"\n[Frame {step_idx:02d}] {label}")
                    for msg in msgs:
                        chunks = split_irc_message(msg, target="#hockey")
                        for chunk in chunks:
                            wire_len = len(f":nhlbot!nhlbot@example.host PRIVMSG #hockey :{chunk}\r\n".encode("utf-8"))
                            max_wire_bytes = max(max_wire_bytes, wire_len)
                            display = render_mirc_to_ansi(chunk) if ansi_preview else strip_mirc(chunk)
                            print(f"  ({wire_len:3d}B) {display}")
                            total_emitted += 1

            print("\n" + "-" * 72)
            print("Simulating bot restart & replaying final snapshot against persisted SQLite state...")

        # Re-open SQLite DB from disk to simulate a full process restart
        with StateStore(resolved_db) as reopened_state:
            monitor2 = GameMonitor(api, reopened_state, formatter, config.monitor, _noop_broadcast)
            final_snap = frames[-1][1]
            dup_messages = monitor2.process_game_snapshot(
                final_snap, boxscore_data=boxscore_data
            )
            # Poll a second time to verify idempotency across consecutive polls
            dup_messages.extend(
                monitor2.process_game_snapshot(final_snap, boxscore_data=boxscore_data)
            )

        print(f"Pass 1 emitted messages : {total_emitted}")
        print(f"Max IRC wire line size  : {max_wire_bytes} bytes (limit: 512 bytes)")
        print(f"Pass 2 (after restart)  : {len(dup_messages)} duplicate messages (expected: 0)")
        if dup_messages or max_wire_bytes > 512:
            print("DRY-RUN CHECK FAILED!", file=sys.stderr)
            return 1
        print("DRY-RUN PASSED: Formatting, 512-byte safety, and SQLite deduplication verified.")
        return 0
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


async def run_bot(config: Config) -> None:
    """Run the live NHL IRC bot with concurrent IRC client and adaptive game monitor."""
    formatter = IRCFormatter(use_colors=config.bot.use_colors, tz=config.bot.tzinfo)
    state = StateStore(config.bot.state_db_path)
    api = NHLAPIClient(
        timeout_seconds=config.bot.http_timeout_seconds,
        max_retries=config.bot.http_max_retries,
    )
    await api.start()

    cmd_handler = CommandHandler(api=api, formatter=formatter, config=config)
    irc = AsyncIRCClient(config=config.irc, on_privmsg=cmd_handler.handle_message)

    async def broadcast_event(message: str) -> None:
        targets = config.monitor.announce_channels or sorted(irc.joined_channels)
        await irc.broadcast(message, channels=targets)

    monitor = GameMonitor(
        api=api,
        state=state,
        formatter=formatter,
        config=config.monitor,
        broadcast=broadcast_event,
    )

    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        logger.info("Received %s; shutting down gracefully...", sig_name)
        monitor.stop()
        irc.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            pass

    irc_task = asyncio.create_task(irc.run(), name="irc-client")
    monitor_task = asyncio.create_task(monitor.run(), name="nhl-monitor")

    try:
        done, pending = await asyncio.wait(
            {irc_task, monitor_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            exc = task.exception()
            if exc is not None:
                logger.error("Task %s crashed: %s", task.get_name(), exc, exc_info=exc)
        monitor.stop()
        irc.stop()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await api.close()
        state.close()
        logger.info("Shutdown complete.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Production-ready async IRC NHL Hockey Bot (api-web.nhle.com/v1)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to TOML config file (default: config.toml if present).",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=None,
        help="Path to .env file (default: .env if present).",
    )
    parser.add_argument(
        "--dry-run",
        nargs="?",
        const="__DEFAULT_FIXTURE__",
        default=None,
        metavar="PBP_JSON",
        help="Offline replay mode using bundled sample game or a provided play-by-play JSON file.",
    )
    parser.add_argument(
        "--dry-run-boxscore",
        type=Path,
        default=None,
        help="Optional boxscore JSON file paired with --dry-run.",
    )
    parser.add_argument(
        "--dry-run-db",
        type=Path,
        default=None,
        help="Optional SQLite DB path for --dry-run (default: ephemeral temp file).",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable mIRC color codes.",
    )
    parser.add_argument(
        "--ansi",
        action="store_true",
        help="Render mIRC color codes as ANSI colors in --dry-run output.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config(config_path=args.config, env_path=args.env)
    if args.no_color:
        config.bot.use_colors = False

    setup_logging(config.bot.log_level)

    if args.dry_run is not None:
        if args.dry_run == "__DEFAULT_FIXTURE__":
            pbp_path = Path(__file__).resolve().parent / "fixtures" / "sample_game_pbp.json"
        else:
            pbp_path = Path(args.dry_run)
        return run_dry_run(
            config=config,
            pbp_path=pbp_path,
            boxscore_path=args.dry_run_boxscore,
            db_path=args.dry_run_db,
            ansi_preview=args.ansi,
        )

    try:
        asyncio.run(run_bot(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
