"""On-demand IRC command handlers with per-command and per-user cooldowns."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from config import Config
from formatting import (
    C_CYAN,
    C_GREEN,
    C_LIGHT_BLUE,
    C_ORANGE,
    C_RED,
    C_YELLOW,
    IRCFormatter,
    format_local_time,
    localized_text,
    ordinal_period,
)
from nhl_api import (
    FINAL_STATES,
    LIVE_STATES,
    NHLAPIClient,
    NHLAPIError,
    current_nhl_season_id,
)
from teams import TeamInfo, resolve_team

logger = logging.getLogger(__name__)


def _ordinal(n: int) -> str:
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _format_plus_minus(val: int | None) -> str:
    if val is None:
        return "0"
    if val > 0:
        return f"+{val}"
    return str(val)


def _format_pct(val: float | None, decimals: int = 1) -> str:
    if val is None:
        return "N/A"
    pct = val * 100.0 if val <= 1.0 else val
    return f"{pct:.{decimals}f}%"


def _format_save_pct(val: float | None) -> str:
    if val is None:
        return "N/A"
    if val > 1.0:
        val = val / 100.0
    if val >= 1.0:
        return "1.000"
    return f"{val:.3f}".lstrip("0")


class CommandHandler:
    """Parses and executes IRC commands (!nhl, !score, !today, !team, !player, !standings, !help)."""

    def __init__(
        self,
        api: NHLAPIClient,
        formatter: IRCFormatter,
        config: Config,
    ) -> None:
        self.api = api
        self.formatter = formatter
        self.config = config
        self.prefix = config.bot.command_prefix
        self._cmd_cooldowns: dict[tuple[str, str], float] = {}
        self._user_cooldowns: dict[tuple[str, str], float] = {}

    def _check_cooldown(self, channel: str, nick: str, command: str) -> bool:
        """Return True if the command is allowed, False if currently rate-limited."""
        now = time.monotonic()
        cmd_cd = self.config.bot.command_cooldown_seconds
        user_cd = self.config.bot.user_cooldown_seconds

        cmd_key = (channel.lower(), command.lower())
        user_key = (channel.lower(), nick.lower())

        if cmd_cd > 0:
            last_cmd = self._cmd_cooldowns.get(cmd_key, 0.0)
            if (now - last_cmd) < cmd_cd:
                return False

        if user_cd > 0:
            last_user = self._user_cooldowns.get(user_key, 0.0)
            if (now - last_user) < user_cd:
                return False

        self._cmd_cooldowns[cmd_key] = now
        self._user_cooldowns[user_key] = now
        return True

    async def handle_message(self, channel: str, nick: str, text: str) -> list[str]:
        """Parse an incoming IRC message and return 0+ response lines."""
        stripped = text.strip()
        if not stripped.startswith(self.prefix):
            return []

        body = stripped[len(self.prefix) :].strip()
        if not body:
            return []

        parts = body.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        dispatch = {
            "nhl": self.cmd_score,
            "score": self.cmd_score,
            "scores": self.cmd_score,
            "today": self.cmd_today,
            "slate": self.cmd_today,
            "team": self.cmd_team,
            "player": self.cmd_player,
            "standings": self.cmd_standings,
            "help": self.cmd_help,
        }
        handler = dispatch.get(cmd)
        if handler is None:
            return []

        if not self._check_cooldown(channel, nick, cmd):
            logger.debug("Cooldown suppressed '%s' from %s in %s", cmd, nick, channel)
            return []

        try:
            return await handler(arg)
        except NHLAPIError as exc:
            logger.warning("NHL API error during command '%s %s': %s", cmd, arg, exc)
            return [f"{self.formatter.tag('NHL', C_RED)} NHL API is temporarily unavailable; please try again shortly."]
        except Exception:
            logger.exception("Unexpected error handling command '%s %s'", cmd, arg)
            return [f"{self.formatter.tag('NHL', C_RED)} Sorry, something went wrong handling that command."]

    # ------------------------------------------------------------------
    # !help
    # ------------------------------------------------------------------
    async def cmd_help(self, _arg: str) -> list[str]:
        p = self.prefix
        return [
            f"{self.formatter.tag('NHL HELP', C_LIGHT_BLUE)} "
            f"{p}nhl [team] / {p}score [team] (live/next/last game) | "
            f"{p}today (today's slate) | {p}team <team> (record & stats)",
            f"{self.formatter.tag('NHL HELP', C_LIGHT_BLUE)} "
            f"{p}player <name> (season stats) | "
            f"{p}standings [div|conf|wildcard|atl|metro|cen|pac] | "
            f"{p}help",
        ]

    # ------------------------------------------------------------------
    # !nhl [team] / !score [team]
    # ------------------------------------------------------------------
    async def cmd_score(self, arg: str) -> list[str]:
        if not arg:
            # Show tracked teams if configured, else today's slate
            if self.config.monitor.tracked_teams:
                score_data = await self.api.get_score_day("now", cache_ttl=15.0)
                tracked = set(self.config.monitor.tracked_teams)
                games = [
                    g
                    for g in (score_data.get("games") or [])
                    if str((g.get("awayTeam") or {}).get("abbrev", "")).upper() in tracked
                    or str((g.get("homeTeam") or {}).get("abbrev", "")).upper() in tracked
                ]
                if games:
                    return [self._format_game_detail(g) for g in games[:4]]
                return [
                    f"{self.formatter.tag('NHL', C_LIGHT_BLUE)} No tracked teams ({', '.join(sorted(tracked))}) play today. Try {self.prefix}today for the full slate."
                ]
            return await self.cmd_today("")

        team = resolve_team(arg)
        if team is None:
            return [
                f"{self.formatter.tag('NHL', C_ORANGE)} Unknown team '{arg}'. Use abbreviations (TOR, EDM, WSH) or nicknames (leafs, caps, habs)."
            ]

        # 1. Check today's scoreboard first
        score_data = await self.api.get_score_day("now", cache_ttl=15.0)
        for game in score_data.get("games") or []:
            away = str((game.get("awayTeam") or {}).get("abbrev", "")).upper()
            home = str((game.get("homeTeam") or {}).get("abbrev", "")).upper()
            if team.abbrev in (away, home):
                return [self._format_game_detail(game)]

        # 2. Not playing today -> fetch club season schedule for last & next game
        sched = await self.api.get_team_season_schedule(team.abbrev, cache_ttl=120.0)
        games = sched.get("games") or []
        last_game: dict[str, Any] | None = None
        next_game: dict[str, Any] | None = None

        for g in games:
            state = str(g.get("gameState") or "").upper()
            if state in FINAL_STATES:
                last_game = g
            elif state not in FINAL_STATES and next_game is None:
                next_game = g

        parts: list[str] = [f"{self.formatter.tag(team.abbrev, C_LIGHT_BLUE)} No game today"]
        if last_game:
            parts.append(f"Last: {self._format_compact_game(last_game, include_date=True)}")
        if next_game:
            parts.append(f"Next: {self._format_compact_game(next_game, include_date=True)}")
        return [" | ".join(parts)]

    def _format_game_detail(self, game: dict[str, Any]) -> str:
        away_t = game.get("awayTeam") or {}
        home_t = game.get("homeTeam") or {}
        away = str(away_t.get("abbrev", "AWY")).upper()
        home = str(home_t.get("abbrev", "HME")).upper()
        a_score = int(away_t.get("score") or 0)
        h_score = int(home_t.get("score") or 0)
        state = str(game.get("gameState") or "FUT").upper()
        venue = localized_text(game.get("venue"), "")

        if state in LIVE_STATES:
            pdesc = game.get("periodDescriptor") or {}
            pnum = int(pdesc.get("number") or 1)
            ptype = str(pdesc.get("periodType") or "REG").upper()
            clock = game.get("clock") or {}
            if clock.get("inIntermission"):
                status = f"{ordinal_period(pnum, ptype)} INT"
            else:
                rem = clock.get("timeRemaining") or ""
                status = f"{ordinal_period(pnum, ptype)} {rem}".strip()
            parts = [
                f"{self.formatter.tag('LIVE', C_RED)} {self.formatter.team(away)} {self.formatter.bold(str(a_score))} - {self.formatter.bold(str(h_score))} {self.formatter.team(home)}",
                status,
            ]
            if away_t.get("sog") is not None and home_t.get("sog") is not None:
                parts.append(f"SOG: {away_t['sog']}-{home_t['sog']}")
            return " | ".join(parts)

        if state in FINAL_STATES:
            outcome = game.get("gameOutcome") or {}
            lpt = str(outcome.get("lastPeriodType") or "REG").upper()
            lbl = "FINAL" if lpt == "REG" else f"FINAL/{lpt}"
            parts = [
                f"{self.formatter.tag(lbl, C_GREEN)} {self.formatter.team(away)} {self.formatter.bold(str(a_score))} - {self.formatter.bold(str(h_score))} {self.formatter.team(home)}"
            ]
            if away_t.get("sog") is not None and home_t.get("sog") is not None:
                parts.append(f"SOG: {away_t['sog']}-{home_t['sog']}")
            return " | ".join(parts)

        start_local = format_local_time(str(game.get("startTimeUTC") or ""), self.formatter.tz)
        parts = [
            f"{self.formatter.tag('UPCOMING', C_CYAN)} {self.formatter.team(away)} @ {self.formatter.team(home)}",
            start_local,
        ]
        if venue:
            parts.append(venue)
        return " | ".join(parts)

    def _format_compact_game(self, game: dict[str, Any], include_date: bool = False) -> str:
        away_t = game.get("awayTeam") or {}
        home_t = game.get("homeTeam") or {}
        away = str(away_t.get("abbrev", "AWY")).upper()
        home = str(home_t.get("abbrev", "HME")).upper()
        state = str(game.get("gameState") or "FUT").upper()

        if state in LIVE_STATES:
            a_sc = int(away_t.get("score") or 0)
            h_sc = int(home_t.get("score") or 0)
            pdesc = game.get("periodDescriptor") or {}
            pnum = int(pdesc.get("number") or 1)
            ptype = str(pdesc.get("periodType") or "REG").upper()
            clock = game.get("clock") or {}
            if clock.get("inIntermission"):
                clk = f"{ordinal_period(pnum, ptype)} INT"
            else:
                clk = f"{ordinal_period(pnum, ptype)} {clock.get('timeRemaining') or ''}".strip()
            return f"{self.formatter.team(away)} {a_sc}-{h_sc} {self.formatter.team(home)} ({clk})"

        if state in FINAL_STATES:
            a_sc = int(away_t.get("score") or 0)
            h_sc = int(home_t.get("score") or 0)
            lpt = str((game.get("gameOutcome") or {}).get("lastPeriodType") or "REG").upper()
            tag = "F" if lpt == "REG" else f"F/{lpt}"
            date_prefix = ""
            if include_date and game.get("gameDate"):
                date_prefix = f"{game['gameDate']} "
            return f"{date_prefix}{self.formatter.team(away)} {a_sc}-{h_sc} {self.formatter.team(home)} ({tag})"

        t_str = format_local_time(
            str(game.get("startTimeUTC") or ""),
            self.formatter.tz,
            include_date=include_date,
        )
        return f"{self.formatter.team(away)} @ {self.formatter.team(home)} ({t_str})"

    # ------------------------------------------------------------------
    # !today
    # ------------------------------------------------------------------
    async def cmd_today(self, _arg: str) -> list[str]:
        data = await self.api.get_score_day("now", cache_ttl=15.0)
        games = data.get("games") or []
        date_label = data.get("currentDate") or datetime.now(self.formatter.tz).strftime("%Y-%m-%d")

        if not games:
            return [f"{self.formatter.tag(f'NHL {date_label}', C_LIGHT_BLUE)} No NHL games scheduled today."]

        def sort_key(g: dict[str, Any]) -> tuple[int, str]:
            st = str(g.get("gameState") or "FUT").upper()
            rank = 0 if st in LIVE_STATES else (1 if st not in FINAL_STATES else 2)
            return (rank, str(g.get("startTimeUTC") or ""))

        ordered = sorted(games, key=sort_key)
        entries = [self._format_compact_game(g) for g in ordered]

        # Pack into concise IRC lines (~5 games per line)
        lines: list[str] = []
        chunk_size = 5
        header = self.formatter.tag(f"NHL {date_label} ({len(games)})", C_LIGHT_BLUE)
        for i in range(0, len(entries), chunk_size):
            chunk = " | ".join(entries[i : i + chunk_size])
            lines.append(f"{header} {chunk}" if i == 0 else chunk)
        return lines

    # ------------------------------------------------------------------
    # !team <team>
    # ------------------------------------------------------------------
    async def cmd_team(self, arg: str) -> list[str]:
        if not arg:
            return [f"{self.formatter.tag('NHL', C_ORANGE)} Usage: {self.prefix}team <team> (e.g. {self.prefix}team TOR or {self.prefix}team leafs)"]

        team = resolve_team(arg)
        if team is None:
            return [f"{self.formatter.tag('NHL', C_ORANGE)} Unknown team '{arg}'."]

        standings_data = await self.api.get_standings("now", cache_ttl=60.0)
        rows = standings_data.get("standings") or []
        row = self._find_standings_team(rows, team)
        if row is None:
            return [f"{self.formatter.tag('NHL', C_ORANGE)} Standings data not found for {team.name}."]

        season_id = int(row.get("seasonId") or current_nhl_season_id())
        special_teams = await self.api.get_team_special_teams(season_id, cache_ttl=300.0)
        team_full_name = localized_text(row.get("teamName"), team.name)
        st_info = special_teams.get(team_full_name.lower()) or special_teams.get(team.name.lower()) or {}

        wins = int(row.get("wins") or 0)
        losses = int(row.get("losses") or 0)
        otl = int(row.get("otLosses") or 0)
        pts = int(row.get("points") or 0)
        gp = int(row.get("gamesPlayed") or 0)

        div_name = str(row.get("divisionName") or team.division)
        div_seq = int(row.get("divisionSequence") or 0)
        conf_name = str(row.get("conferenceName") or team.conference)
        conf_seq = int(row.get("conferenceSequence") or 0)

        gf = int(row.get("goalFor") or 0)
        ga = int(row.get("goalAgainst") or 0)
        gdiff = int(row.get("goalDifferential") if row.get("goalDifferential") is not None else (gf - ga))
        gdiff_str = f"+{gdiff}" if gdiff > 0 else str(gdiff)

        streak_code = str(row.get("streakCode") or "")
        streak_cnt = row.get("streakCount")
        streak_str = f"{streak_code}{streak_cnt}" if streak_code and streak_cnt is not None else "N/A"

        l10_w = int(row.get("l10Wins") or 0)
        l10_l = int(row.get("l10Losses") or 0)
        l10_ot = int(row.get("l10OtLosses") or 0)

        pp_str = f"{st_info['pp_pct']:.1f}%" if "pp_pct" in st_info else "N/A"
        pk_str = f"{st_info['pk_pct']:.1f}%" if "pk_pct" in st_info else "N/A"

        rank_parts = []
        if div_seq:
            rank_parts.append(f"{_ordinal(div_seq)} {div_name}")
        if conf_seq:
            rank_parts.append(f"{_ordinal(conf_seq)} {conf_name}")
        rank_str = " / ".join(rank_parts) if rank_parts else div_name

        return [
            f"{self.formatter.tag(team.abbrev, C_LIGHT_BLUE)} {self.formatter.bold(team_full_name)}: "
            f"{wins}-{losses}-{otl} ({self.formatter.bold(f'{pts} pts')}, {gp} GP) | "
            f"{rank_str} | GF/GA: {gf}/{ga} ({gdiff_str}) | "
            f"PP: {pp_str} / PK: {pk_str} | Streak: {streak_str} | L10: {l10_w}-{l10_l}-{l10_ot}"
        ]

    @staticmethod
    def _find_standings_team(rows: list[dict[str, Any]], team: TeamInfo) -> dict[str, Any] | None:
        for r in rows:
            abbrev = localized_text(r.get("teamAbbrev"), "").upper()
            if abbrev == team.abbrev:
                return r
        return None

    # ------------------------------------------------------------------
    # !player <name>
    # ------------------------------------------------------------------
    async def cmd_player(self, arg: str) -> list[str]:
        if not arg:
            return [f"{self.formatter.tag('NHL', C_ORANGE)} Usage: {self.prefix}player <name> (e.g. {self.prefix}player McDavid)"]

        results = await self.api.search_players(arg, active_only=True, limit=12)
        if not results:
            results = await self.api.search_players(arg, active_only=False, limit=8)
            if not results:
                return [f"{self.formatter.tag('PLAYER', C_ORANGE)} No NHL player found matching '{arg}'."]

        chosen, candidates = self._select_player(arg, results)
        if chosen is None:
            top_list = []
            for p in candidates[:6]:
                name = str(p.get("name") or "Unknown")
                team = str(p.get("teamAbbrev") or "FA")
                pos = str(p.get("positionCode") or "?")
                top_list.append(f"{name} ({team}, {pos})")
            return [
                f"{self.formatter.tag('PLAYER', C_YELLOW)} Multiple matches for '{arg}': "
                f"{', '.join(top_list)} — please refine your search."
            ]

        player_id = int(chosen["playerId"])
        landing = await self.api.get_player_landing(player_id, cache_ttl=60.0)
        return [self._format_player_stats(landing)]

    @staticmethod
    def _select_player(
        query: str, results: list[dict[str, Any]]
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Pick an unambiguous player match or return candidates if ambiguous."""
        norm_q = " ".join(query.lower().strip().split())

        # Prefer active NHL players if mixed with inactive
        active_results = [r for r in results if r.get("active") is True]
        pool = active_results if active_results else results

        # Exact full-name match
        exact = [r for r in pool if " ".join(str(r.get("name") or "").lower().split()) == norm_q]
        if len(exact) == 1:
            return exact[0], exact
        if len(exact) > 1:
            # e.g., two active players with the exact same name (Sebastian Aho)
            return None, exact

        if len(pool) == 1:
            return pool[0], pool

        # Check unique exact last-name match only if there's literally 1 player with that last name
        last_matches = [
            r
            for r in pool
            if str(r.get("name") or "").strip().lower().split()[-1:] == [norm_q]
        ]
        if len(last_matches) == 1 and len(pool) <= 3:
            return last_matches[0], last_matches

        return None, pool

    def _format_player_stats(self, landing: dict[str, Any]) -> str:
        first = localized_text(landing.get("firstName"), "")
        last = localized_text(landing.get("lastName"), "")
        full_name = f"{first} {last}".strip() or "Unknown Player"
        pos = str(landing.get("position") or "").upper()
        team = str(landing.get("currentTeamAbbrev") or "FA").upper()
        sweater = landing.get("sweaterNumber")
        num_str = f" #{sweater}" if sweater is not None else ""

        featured = landing.get("featuredStats") or {}
        season_id = featured.get("season")
        sub = (featured.get("regularSeason") or {}).get("subSeason") or {}

        # Fallback to most recent NHL regular-season entry in seasonTotals
        if not sub:
            totals = landing.get("seasonTotals") or []
            nhl_reg = [
                s
                for s in totals
                if str(s.get("leagueAbbrev") or "").upper() == "NHL"
                and int(s.get("gameTypeId") or 0) == 2
            ]
            if nhl_reg:
                sub = nhl_reg[-1]
                season_id = sub.get("season")

        season_lbl = ""
        if season_id and len(str(season_id)) == 8:
            s = str(season_id)
            season_lbl = f" ({s[:4]}-{s[6:]})"

        header = (
            f"{self.formatter.tag('PLAYER', C_LIGHT_BLUE)} "
            f"{self.formatter.bold(full_name)}{num_str} ({self.formatter.team(team, bold=False)}, {pos}){season_lbl}"
        )

        if not sub:
            return f"{header} | No current NHL regular-season stats available."

        gp = int(sub.get("gamesPlayed") or 0)

        if pos == "G":
            w = int(sub.get("wins") or 0)
            l = int(sub.get("losses") or 0)
            otl = int(sub.get("otLosses") or 0)
            gaa = sub.get("goalsAgainstAvg")
            gaa_str = f"{float(gaa):.2f}" if gaa is not None else "N/A"
            sv_str = _format_save_pct(sub.get("savePctg"))
            so = int(sub.get("shutouts") or 0)
            return (
                f"{header} | GP: {gp} | {w}-{l}-{otl} | "
                f"GAA: {gaa_str} | SV%: {sv_str} | SO: {so}"
            )

        g = int(sub.get("goals") or 0)
        a = int(sub.get("assists") or 0)
        pts = int(sub.get("points") or (g + a))
        pm = _format_plus_minus(sub.get("plusMinus"))
        ppg = int(sub.get("powerPlayGoals") or 0)
        ppp = int(sub.get("powerPlayPoints") or 0)
        shots = int(sub.get("shots") or 0)
        sh_pct = _format_pct(sub.get("shootingPctg"), decimals=1)
        return (
            f"{header} | GP: {gp} | {g}G {a}A {self.formatter.bold(f'{pts}P')} | "
            f"+/-: {pm} | PPG/PPP: {ppg}/{ppp} | SOG: {shots} ({sh_pct})"
        )

    # ------------------------------------------------------------------
    # !standings [div|conf|wildcard]
    # ------------------------------------------------------------------
    async def cmd_standings(self, arg: str) -> list[str]:
        data = await self.api.get_standings("now", cache_ttl=60.0)
        rows = data.get("standings") or []
        if not rows:
            return [f"{self.formatter.tag('STANDINGS', C_ORANGE)} Standings data unavailable."]

        mode = arg.lower().strip()
        if not mode or mode in ("wildcard", "wc", "wild"):
            return self._format_wildcard_standings(rows)

        if mode in ("conf", "conference", "east", "eastern", "west", "western"):
            confs = ["Eastern", "Western"]
            if mode in ("east", "eastern"):
                confs = ["Eastern"]
            elif mode in ("west", "western"):
                confs = ["Western"]
            return self._format_conference_standings(rows, confs)

        div_aliases = {
            "atl": "Atlantic",
            "atlantic": "Atlantic",
            "met": "Metropolitan",
            "metro": "Metropolitan",
            "metropolitan": "Metropolitan",
            "cen": "Central",
            "central": "Central",
            "pac": "Pacific",
            "pacific": "Pacific",
        }
        if mode in div_aliases:
            return self._format_division_standings(rows, [div_aliases[mode]])

        if mode in ("div", "division", "divisions"):
            return self._format_division_standings(
                rows, ["Atlantic", "Metropolitan", "Central", "Pacific"]
            )

        return [
            f"{self.formatter.tag('STANDINGS', C_ORANGE)} Usage: {self.prefix}standings [wildcard|div|conf|atl|metro|cen|pac|east|west]"
        ]

    def _compact_standing_entry(self, row: dict[str, Any], rank: int | None = None) -> str:
        abbrev = localized_text(row.get("teamAbbrev"), "???").upper()
        pts = int(row.get("points") or 0)
        w = int(row.get("wins") or 0)
        l = int(row.get("losses") or 0)
        otl = int(row.get("otLosses") or 0)
        prefix = f"{rank}." if rank is not None else ""
        return f"{prefix}{self.formatter.team(abbrev, bold=False)} {pts}({w}-{l}-{otl})"

    def _format_division_standings(
        self, rows: list[dict[str, Any]], divisions: list[str]
    ) -> list[str]:
        lines: list[str] = []
        limit = 8 if len(divisions) == 1 else 4
        for div in divisions:
            div_rows = sorted(
                [r for r in rows if str(r.get("divisionName") or "").lower() == div.lower()],
                key=lambda r: int(r.get("divisionSequence") or 99),
            )
            entries = [
                self._compact_standing_entry(r, rank=idx)
                for idx, r in enumerate(div_rows[:limit], start=1)
            ]
            if entries:
                lines.append(f"{self.formatter.tag(div.upper(), C_CYAN)} {' | '.join(entries)}")
        return lines

    def _format_conference_standings(
        self, rows: list[dict[str, Any]], conferences: list[str]
    ) -> list[str]:
        lines: list[str] = []
        for conf in conferences:
            conf_rows = sorted(
                [r for r in rows if str(r.get("conferenceName") or "").lower() == conf.lower()],
                key=lambda r: int(r.get("conferenceSequence") or 99),
            )
            entries = [
                self._compact_standing_entry(r, rank=idx)
                for idx, r in enumerate(conf_rows[:8], start=1)
            ]
            if entries:
                lines.append(f"{self.formatter.tag(f'{conf.upper()} TOP 8', C_CYAN)} {' | '.join(entries)}")
        return lines

    def _format_wildcard_standings(self, rows: list[dict[str, Any]]) -> list[str]:
        lines: list[str] = []
        conf_divs = [
            ("EAST", "Eastern", ("Atlantic", "Metropolitan")),
            ("WEST", "Western", ("Central", "Pacific")),
        ]
        for label, conf, (div1, div2) in conf_divs:
            d1 = sorted(
                [r for r in rows if str(r.get("divisionName") or "") == div1],
                key=lambda r: int(r.get("divisionSequence") or 99),
            )[:3]
            d2 = sorted(
                [r for r in rows if str(r.get("divisionName") or "") == div2],
                key=lambda r: int(r.get("divisionSequence") or 99),
            )[:3]
            wc = sorted(
                [
                    r
                    for r in rows
                    if str(r.get("conferenceName") or "") == conf
                    and int(r.get("wildcardSequence") or 0) > 0
                ],
                key=lambda r: int(r.get("wildcardSequence") or 99),
            )

            d1_str = " ".join(f"{localized_text(r.get('teamAbbrev'))}:{r.get('points')}" for r in d1)
            d2_str = " ".join(f"{localized_text(r.get('teamAbbrev'))}:{r.get('points')}" for r in d2)
            wc_in = " ".join(
                f"WC{i}:{localized_text(r.get('teamAbbrev'))}({r.get('points')})"
                for i, r in enumerate(wc[:2], start=1)
            )
            bubble = " ".join(
                f"{localized_text(r.get('teamAbbrev'))}({r.get('points')})"
                for r in wc[2:4]
            )

            parts = [
                f"{self.formatter.tag(f'{label} PLAYOFFS', C_GREEN)}",
                f"{div1[:3]}: {d1_str}",
                f"{div2[:3]}: {d2_str}",
            ]
            if wc_in:
                parts.append(wc_in)
            if bubble:
                parts.append(f"Next: {bubble}")
            lines.append(" | ".join(parts))
        return lines
