"""Real-time NHL game monitoring with adaptive polling and persistent deduplication."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from config import MonitorConfig
from formatting import IRCFormatter, localized_text
from nhl_api import (
    FINAL_STATES,
    FUTURE_STATES,
    LIVE_STATES,
    PREGAME_STATES,
    NHLAPIClient,
    NHLAPIError,
    extract_goalie_decisions,
    extract_goals_from_pbp,
    extract_starting_goalies,
    extract_team_sog,
    extract_three_stars,
)
from state import GoalRecord, StateStore

logger = logging.getLogger(__name__)

BroadcastFunc = Callable[[str], Awaitable[None]]


def _parse_utc(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


class GameMonitor:
    """Polls the NHL schedule and live game feeds adaptively and emits deduplicated events."""

    def __init__(
        self,
        api: NHLAPIClient,
        state: StateStore,
        formatter: IRCFormatter,
        config: MonitorConfig,
        broadcast: BroadcastFunc,
    ) -> None:
        self.api = api
        self.state = state
        self.formatter = formatter
        self.config = config
        self.broadcast = broadcast

        self._tracked_set: frozenset[str] = frozenset(
            t.upper() for t in config.tracked_teams
        )
        self._stop_event = asyncio.Event()
        self._schedule_games: dict[int, dict[str, Any]] = {}
        self._last_schedule_fetch: float = 0.0
        self._initial_sync_done: bool = False

    def matches_filter(self, away_abbrev: str, home_abbrev: str) -> bool:
        """Return True if this matchup should be monitored."""
        if not self._tracked_set:
            return True
        return away_abbrev.upper() in self._tracked_set or home_abbrev.upper() in self._tracked_set

    def stop(self) -> None:
        """Signal the monitor loop to stop gracefully."""
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Schedule discovery & adaptive polling sleep calculation
    # ------------------------------------------------------------------
    async def refresh_schedule(self) -> dict[int, dict[str, Any]]:
        """Fetch today's scoreboard and 7-day schedule, updating tracked games."""
        games_by_id: dict[int, dict[str, Any]] = {}

        # 1. Fetch today's scoreboard (most accurate live state for current NHL day)
        try:
            score_data = await self.api.get_score_day("now", cache_ttl=0.0)
            for game in score_data.get("games") or []:
                gid = game.get("id")
                if gid is None:
                    continue
                away = str((game.get("awayTeam") or {}).get("abbrev", "")).upper()
                home = str((game.get("homeTeam") or {}).get("abbrev", "")).upper()
                if self.matches_filter(away, home):
                    games_by_id[int(gid)] = game
        except NHLAPIError as exc:
            logger.warning("Failed to fetch daily scoreboard: %s", exc)

        # 2. Fetch schedule to know upcoming puck drops (next 24-48h for adaptive sleep)
        try:
            sched_data = await self.api.get_schedule("now", cache_ttl=0.0)
            for day in (sched_data.get("gameWeek") or [])[:2]:
                for game in day.get("games") or []:
                    gid = game.get("id")
                    if gid is None:
                        continue
                    away = str((game.get("awayTeam") or {}).get("abbrev", "")).upper()
                    home = str((game.get("homeTeam") or {}).get("abbrev", "")).upper()
                    if self.matches_filter(away, home) and int(gid) not in games_by_id:
                        games_by_id[int(gid)] = game
        except NHLAPIError as exc:
            logger.warning("Failed to fetch league schedule: %s", exc)

        # On first startup, optionally seed already-finished games silently so we
        # don't spam IRC with old finals from earlier in the day.
        if not self._initial_sync_done:
            if not self.config.announce_missed_on_startup:
                for gid, game in games_by_id.items():
                    gstate = str(game.get("gameState") or "").upper()
                    if gstate in FINAL_STATES and self.state.get_game(gid) is None:
                        away = str((game.get("awayTeam") or {}).get("abbrev", "AWY")).upper()
                        home = str((game.get("homeTeam") or {}).get("abbrev", "HME")).upper()
                        self.state.upsert_game(
                            gid,
                            away,
                            home,
                            gstate,
                            game_start_announced=True,
                            final_announced=True,
                            away_score=int((game.get("awayTeam") or {}).get("score") or 0),
                            home_score=int((game.get("homeTeam") or {}).get("score") or 0),
                        )
                        logger.info(
                            "Seeded already-finished game %d (%s @ %s) silently on startup.",
                            gid,
                            away,
                            home,
                        )
            self._initial_sync_done = True

        self._schedule_games = games_by_id
        self._last_schedule_fetch = time.monotonic()
        logger.info(
            "Schedule refreshed: %d tracked game(s) in current window.",
            len(self._schedule_games),
        )
        return self._schedule_games

    def get_active_game_ids(self, now_utc: datetime | None = None) -> list[int]:
        """Return tracked game IDs that need active polling right now."""
        now = now_utc or datetime.now(timezone.utc)
        active: list[int] = []

        for gid, game in self._schedule_games.items():
            rec = self.state.get_game(gid)
            if rec and rec.final_announced:
                continue

            gstate = str(game.get("gameState") or "").upper()
            if gstate in LIVE_STATES or gstate in PREGAME_STATES:
                active.append(gid)
                continue

            if gstate in FINAL_STATES:
                # Poll once to emit final summary if not yet announced
                active.append(gid)
                continue

            if gstate in FUTURE_STATES:
                start_dt = _parse_utc(game.get("startTimeUTC"))
                if start_dt is not None:
                    secs_until = (start_dt - now).total_seconds()
                    if secs_until <= self.config.pregame_window_seconds:
                        active.append(gid)

        return sorted(active)

    def compute_next_sleep(self, now_utc: datetime | None = None) -> float:
        """Compute adaptive sleep interval based on live games and next puck drop."""
        now = now_utc or datetime.now(timezone.utc)
        active = self.get_active_game_ids(now)
        if active:
            return float(self.config.live_poll_interval)

        # Find earliest upcoming unannounced game
        next_wake_seconds: float | None = None
        for gid, game in self._schedule_games.items():
            rec = self.state.get_game(gid)
            if rec and rec.final_announced:
                continue
            start_dt = _parse_utc(game.get("startTimeUTC"))
            if start_dt is None:
                continue
            secs_until_wake = (start_dt - now).total_seconds() - self.config.pregame_window_seconds
            if secs_until_wake > 0:
                if next_wake_seconds is None or secs_until_wake < next_wake_seconds:
                    next_wake_seconds = secs_until_wake

        elapsed_since_sched = time.monotonic() - self._last_schedule_fetch
        secs_until_sched = max(30.0, self.config.schedule_poll_interval - elapsed_since_sched)

        candidates = [float(self.config.idle_max_sleep_seconds), secs_until_sched]
        if next_wake_seconds is not None:
            candidates.append(max(float(self.config.live_poll_interval), next_wake_seconds))

        return max(float(self.config.live_poll_interval), min(candidates))

    # ------------------------------------------------------------------
    # Core event processing (pure + persistent state, used in live & dry-run)
    # ------------------------------------------------------------------
    def process_game_snapshot(
        self,
        pbp_data: dict[str, Any],
        *,
        boxscore_data: dict[str, Any] | None = None,
        landing_data: dict[str, Any] | None = None,
    ) -> list[str]:
        """Process a play-by-play snapshot (+ optional boxscore/landing) and return new messages.

        All deduplication state is atomically persisted in SQLite so re-running
        this method with the same snapshot produces zero messages.
        """
        game_id_raw = pbp_data.get("id")
        if game_id_raw is None:
            return []
        game_id = int(game_id_raw)

        away_team = pbp_data.get("awayTeam") or {}
        home_team = pbp_data.get("homeTeam") or {}
        away_abbrev = str(away_team.get("abbrev", "AWY")).upper()
        home_abbrev = str(home_team.get("abbrev", "HME")).upper()
        away_score = int(away_team.get("score") or 0)
        home_score = int(home_team.get("score") or 0)

        game_state = str(pbp_data.get("gameState") or "FUT").upper()
        period_desc = pbp_data.get("periodDescriptor") or {}
        period_num = int(period_desc.get("number") or 0)
        period_type = str(period_desc.get("periodType") or "REG").upper()
        clock = pbp_data.get("clock") or {}
        in_intermission = bool(clock.get("inIntermission", False))

        away_sog, home_sog = extract_team_sog(boxscore_data or pbp_data)
        if away_sog is None or home_sog is None:
            away_sog, home_sog = extract_team_sog(pbp_data)

        prev_game = self.state.get_game(game_id)
        game_start_announced = prev_game.game_start_announced if prev_game else False
        final_announced = prev_game.final_announced if prev_game else False

        messages: list[str] = []

        # 1. Game Start
        if game_state in (LIVE_STATES | FINAL_STATES) and not game_start_announced:
            venue = localized_text(pbp_data.get("venue"), "")
            start_utc = str(pbp_data.get("startTimeUTC") or "")
            away_goalie, home_goalie = extract_starting_goalies(boxscore_data)
            messages.append(
                self.formatter.format_game_start(
                    away_abbrev=away_abbrev,
                    home_abbrev=home_abbrev,
                    venue=venue,
                    start_time_utc=start_utc,
                    away_goalie=away_goalie,
                    home_goalie=home_goalie,
                )
            )
            game_start_announced = True

        # 2. Goals, Stat Corrections, and Disallowed/Reversed Goals
        plays = pbp_data.get("plays")
        if isinstance(plays, list):
            current_goals = extract_goals_from_pbp(pbp_data, include_shootout=False)
            stored_goals = self.state.get_goals(game_id)
            current_ids = {g.event_id for g in current_goals}

            # 2a. Detect disallowed/reversed goals (previously announced, now gone)
            if len(plays) > 0:
                for ev_id, prev_goal in sorted(stored_goals.items()):
                    if not prev_goal.disallowed and ev_id not in current_ids:
                        self.state.mark_goal_disallowed(game_id, ev_id)
                        messages.append(
                            self.formatter.format_disallowed_goal(
                                scoring_team=prev_goal.scoring_team,
                                scorer_name=prev_goal.scorer_name,
                                period_num=prev_goal.period_num,
                                period_type=prev_goal.period_type,
                                time_in_period=prev_goal.time_in_period,
                                away_abbrev=away_abbrev,
                                away_score=away_score,
                                home_abbrev=home_abbrev,
                                home_score=home_score,
                            )
                        )

            # 2b. Detect new goals and official stat corrections
            for g in current_goals:
                prev_goal = stored_goals.get(g.event_id)
                assists_with_totals: list[tuple[str, int | None]] = []
                if g.assist1_name:
                    assists_with_totals.append((g.assist1_name, g.assist1_total))
                if g.assist2_name:
                    assists_with_totals.append((g.assist2_name, g.assist2_total))

                record = GoalRecord(
                    game_id=game_id,
                    event_id=g.event_id,
                    scoring_team=g.scoring_team_abbrev,
                    scorer_id=g.scorer_id,
                    scorer_name=g.scorer_name,
                    assist1_id=g.assist1_id,
                    assist1_name=g.assist1_name,
                    assist2_id=g.assist2_id,
                    assist2_name=g.assist2_name,
                    strength=g.strength,
                    period_num=g.period_num,
                    period_type=g.period_type,
                    time_in_period=g.time_in_period,
                    away_score=g.away_score,
                    home_score=g.home_score,
                    disallowed=False,
                )

                if prev_goal is None or prev_goal.disallowed:
                    self.state.upsert_goal(record)
                    messages.append(
                        self.formatter.format_goal(
                            scoring_team=g.scoring_team_abbrev,
                            scorer_name=g.scorer_name,
                            scorer_season_total=g.scorer_season_total,
                            assists=assists_with_totals,
                            strength=g.strength,
                            period_num=g.period_num,
                            period_type=g.period_type,
                            time_in_period=g.time_in_period,
                            away_abbrev=away_abbrev,
                            away_score=g.away_score,
                            home_abbrev=home_abbrev,
                            home_score=g.home_score,
                            shot_type=g.shot_type,
                        )
                    )
                else:
                    scorer_changed = (
                        (g.scorer_id is not None and g.scorer_id != prev_goal.scorer_id)
                        or (g.scorer_id is None and g.scorer_name != prev_goal.scorer_name)
                    )
                    assists_changed = (
                        (g.assist1_id != prev_goal.assist1_id)
                        or (g.assist2_id != prev_goal.assist2_id)
                        or (
                            g.assist1_id is None
                            and g.assist1_name != prev_goal.assist1_name
                        )
                        or (
                            g.assist2_id is None
                            and g.assist2_name != prev_goal.assist2_name
                        )
                    )
                    if scorer_changed or assists_changed:
                        self.state.upsert_goal(record)
                        assist_names = [n for n in (g.assist1_name, g.assist2_name) if n]
                        messages.append(
                            self.formatter.format_stat_correction(
                                scoring_team=g.scoring_team_abbrev,
                                scorer_name=g.scorer_name,
                                assists=assist_names,
                                period_num=g.period_num,
                                period_type=g.period_type,
                                time_in_period=g.time_in_period,
                            )
                        )

        # 3. Period Ends / Intermissions
        ended_periods: list[tuple[int, str]] = []
        if isinstance(plays, list):
            for play in sorted(plays, key=lambda p: p.get("sortOrder", 0)):
                if play.get("typeDescKey") == "period-end":
                    pdesc = play.get("periodDescriptor") or {}
                    pnum = int(pdesc.get("number") or 0)
                    ptype = str(pdesc.get("periodType") or "REG").upper()
                    if pnum > 0 and ptype != "SO":
                        ended_periods.append((pnum, ptype))
        if in_intermission and period_num > 0 and period_type != "SO":
            if (period_num, period_type) not in ended_periods:
                ended_periods.append((period_num, period_type))

        for pnum, ptype in ended_periods:
            # Skip redundant END 3rd / END OT when the game has already been decided
            is_final_period = (
                pnum == period_num
                and away_score != home_score
                and (game_state in FINAL_STATES or ptype == "OT")
            )
            if is_final_period:
                self.state.mark_event(game_id, f"period_end:{pnum}")
                continue

            if self.state.mark_event(game_id, f"period_end:{pnum}"):
                messages.append(
                    self.formatter.format_period_end(
                        period_num=pnum,
                        period_type=ptype,
                        away_abbrev=away_abbrev,
                        away_score=away_score,
                        home_abbrev=home_abbrev,
                        home_score=home_score,
                        away_sog=away_sog,
                        home_sog=home_sog,
                    )
                )

        # 4. Overtime / Shootout Transitions
        ot_periods_started: set[int] = set()
        so_started = False
        if isinstance(plays, list):
            for play in plays:
                if play.get("typeDescKey") == "period-start":
                    pdesc = play.get("periodDescriptor") or {}
                    pnum = int(pdesc.get("number") or 0)
                    ptype = str(pdesc.get("periodType") or "REG").upper()
                    if ptype == "OT" or (pnum >= 4 and ptype != "SO"):
                        ot_periods_started.add(pnum)
                    elif ptype == "SO":
                        so_started = True

        if game_state in LIVE_STATES and not in_intermission:
            if period_type == "OT" or (period_num >= 4 and period_type != "SO"):
                ot_periods_started.add(period_num)
            elif period_type == "SO":
                so_started = True

        for ot_num in sorted(ot_periods_started):
            if self.state.mark_event(game_id, f"ot_start:{ot_num}"):
                messages.append(
                    self.formatter.format_ot_start(
                        period_num=ot_num,
                        away_abbrev=away_abbrev,
                        away_score=away_score,
                        home_abbrev=home_abbrev,
                        home_score=home_score,
                    )
                )

        if so_started and self.state.mark_event(game_id, "so_start"):
            messages.append(
                self.formatter.format_shootout_start(
                    away_abbrev=away_abbrev,
                    away_score=away_score,
                    home_abbrev=home_abbrev,
                    home_score=home_score,
                )
            )

        # 5. Game End (Final)
        if game_state in FINAL_STATES and not final_announced:
            outcome = pbp_data.get("gameOutcome") or {}
            last_ptype = str(
                outcome.get("lastPeriodType")
                or (boxscore_data or {}).get("gameOutcome", {}).get("lastPeriodType")
                or period_type
                or "REG"
            ).upper()
            win_g, loss_g = extract_goalie_decisions(boxscore_data)
            stars = extract_three_stars(landing_data)
            messages.append(
                self.formatter.format_game_final(
                    away_abbrev=away_abbrev,
                    away_score=away_score,
                    home_abbrev=home_abbrev,
                    home_score=home_score,
                    last_period_type=last_ptype,
                    away_sog=away_sog,
                    home_sog=home_sog,
                    winning_goalie=win_g,
                    losing_goalie=loss_g,
                    stars=stars,
                )
            )
            final_announced = True

        # Persist updated game record
        self.state.upsert_game(
            game_id,
            away_abbrev,
            home_abbrev,
            game_state,
            game_start_announced=game_start_announced,
            final_announced=final_announced,
            last_period=period_num,
            last_period_type=period_type,
            in_intermission=in_intermission,
            away_score=away_score,
            home_score=home_score,
        )

        return messages

    async def poll_game(self, game_id: int) -> list[str]:
        """Fetch live gamecenter feeds for one game, process updates, and broadcast."""
        try:
            pbp = await self.api.get_play_by_play(game_id, cache_ttl=0.0)
        except NHLAPIError as exc:
            logger.warning("Play-by-play fetch failed for game %d: %s", game_id, exc)
            return []

        gstate = str(pbp.get("gameState") or "").upper()
        prev_game = self.state.get_game(game_id)
        need_boxscore = (
            (gstate in (LIVE_STATES | FINAL_STATES) and (prev_game is None or not prev_game.game_start_announced))
            or (gstate in FINAL_STATES and (prev_game is None or not prev_game.final_announced))
        )
        need_landing = gstate in FINAL_STATES and (prev_game is None or not prev_game.final_announced)

        boxscore: dict[str, Any] | None = None
        landing: dict[str, Any] | None = None

        if need_boxscore:
            try:
                boxscore = await self.api.get_boxscore(game_id, cache_ttl=0.0)
            except NHLAPIError as exc:
                logger.debug("Boxscore unavailable for game %d: %s", game_id, exc)

        if need_landing:
            try:
                landing = await self.api.get_game_landing(game_id, cache_ttl=0.0)
            except NHLAPIError as exc:
                logger.debug("Landing unavailable for game %d: %s", game_id, exc)

        # Update cached gameState in schedule map so active checks stay fresh
        if game_id in self._schedule_games:
            self._schedule_games[game_id]["gameState"] = gstate

        messages = self.process_game_snapshot(pbp, boxscore_data=boxscore, landing_data=landing)
        for msg in messages:
            await self.broadcast(msg)
        return messages

    async def run(self) -> None:
        """Main adaptive monitoring loop."""
        logger.info(
            "Starting NHL GameMonitor (tracked_teams=%s, live_poll=%ds, schedule_poll=%ds)",
            sorted(self._tracked_set) if self._tracked_set else "ALL",
            self.config.live_poll_interval,
            self.config.schedule_poll_interval,
        )

        while not self._stop_event.is_set():
            now_mono = time.monotonic()
            if (
                self._last_schedule_fetch == 0.0
                or (now_mono - self._last_schedule_fetch) >= self.config.schedule_poll_interval
            ):
                await self.refresh_schedule()

            active_ids = self.get_active_game_ids()
            if active_ids:
                logger.debug("Polling %d active game(s): %s", len(active_ids), active_ids)
                for gid in active_ids:
                    if self._stop_event.is_set():
                        break
                    await self.poll_game(gid)

            sleep_sec = self.compute_next_sleep()
            logger.debug(
                "Monitor sleeping %.1fs (active_games=%d)",
                sleep_sec,
                len(active_ids),
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_sec)
            except asyncio.TimeoutError:
                continue

        logger.info("NHL GameMonitor stopped.")
