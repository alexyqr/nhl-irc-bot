"""Async NHL Web API client and structured event/boxscore parsers.

Uses the modern public NHL endpoints:
  - https://api-web.nhle.com/v1/   (schedules, scores, gamecenter, standings, players)
  - https://api.nhle.com/stats/rest/en/ (supplemental team PP%/PK% stats)
  - https://search.d3.nhle.com/api/v1/search/player (active player search)
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import aiohttp

from formatting import localized_text

logger = logging.getLogger(__name__)

WEB_API_BASE = "https://api-web.nhle.com/v1"
STATS_API_BASE = "https://api.nhle.com/stats/rest/en"
SEARCH_API_BASE = "https://search.d3.nhle.com/api/v1"

LIVE_STATES = frozenset({"LIVE", "CRIT"})
PREGAME_STATES = frozenset({"PRE"})
FUTURE_STATES = frozenset({"FUT"})
FINAL_STATES = frozenset({"FINAL", "OFF"})


class NHLAPIError(Exception):
    """Base error for NHL API failures."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class NHLNotFoundError(NHLAPIError):
    """Raised when an NHL API resource returns 404."""


class NHLRateLimitError(NHLAPIError):
    """Raised when retries are exhausted after HTTP 429."""


@dataclass(slots=True)
class ParsedGoal:
    event_id: int
    sort_order: int
    scoring_team_id: int | None
    scoring_team_abbrev: str
    scorer_id: int | None
    scorer_name: str
    scorer_season_total: int | None
    assist1_id: int | None
    assist1_name: str
    assist1_total: int | None
    assist2_id: int | None
    assist2_name: str
    assist2_total: int | None
    strength: str
    shot_type: str
    period_num: int
    period_type: str
    time_in_period: str
    away_score: int
    home_score: int
    is_shootout: bool = False


def decode_goal_strength(
    situation_code: str | None,
    scoring_team_id: int | None,
    away_team_id: int | None,
    home_team_id: int | None,
    period_type: str = "REG",
    details: dict[str, Any] | None = None,
) -> str:
    """Decode NHL 4-digit situationCode (awayG, awayS, homeS, homeG) into EV/PP/SH/EN/PS/SO.

    Uses total players on ice (goalie + skaters) to distinguish a true power play
    from a 6-on-5 pulled-goalie extra-attacker situation (which is even strength).
    """
    if (period_type or "").upper() == "SO":
        return "SO"

    code = (situation_code or "").strip()
    if len(code) == 4 and code.isdigit():
        away_g, away_s, home_s, home_g = (int(ch) for ch in code)

        # Penalty shot codes: 0101 (away shooter vs home goalie) or 1010 (home shooter vs away goalie)
        if code in ("0101", "1010"):
            return "PS"

        is_away: bool | None = None
        if scoring_team_id is not None and away_team_id is not None and scoring_team_id == away_team_id:
            is_away = True
        elif scoring_team_id is not None and home_team_id is not None and scoring_team_id == home_team_id:
            is_away = False

        if is_away is not None:
            my_g, my_s = (away_g, away_s) if is_away else (home_g, home_s)
            opp_g, opp_s = (home_g, home_s) if is_away else (away_g, away_s)

            my_total = my_g + my_s
            opp_total = opp_g + opp_s
            empty_net = opp_g == 0

            if my_total > opp_total:
                base = "PP"
            elif my_total < opp_total:
                base = "SH"
            else:
                base = "EV"

            if empty_net:
                return "EN" if base == "EV" else f"{base} EN"
            return base

    # Fallback if situationCode is absent or unrecognized
    if details:
        strength = str(details.get("strength", "")).upper()
        if strength in ("PP", "PPG"):
            return "PP"
        if strength in ("SH", "SHG"):
            return "SH"
        if details.get("emptyNet"):
            return "EN"
    return "EV"


def build_roster_map(pbp_data: dict[str, Any]) -> dict[int, str]:
    """Build a {playerId: 'First Last'} lookup from play-by-play rosterSpots."""
    roster: dict[int, str] = {}
    for spot in pbp_data.get("rosterSpots") or []:
        pid = spot.get("playerId")
        if pid is None:
            continue
        first = localized_text(spot.get("firstName")).strip()
        last = localized_text(spot.get("lastName")).strip()
        full = f"{first} {last}".strip()
        if not full:
            num = spot.get("sweaterNumber")
            full = f"#{num}" if num is not None else f"Player {pid}"
        roster[int(pid)] = full
    return roster


def extract_goals_from_pbp(
    pbp_data: dict[str, Any],
    include_shootout: bool = False,
) -> list[ParsedGoal]:
    """Parse all goal plays from an NHL play-by-play payload, ordered by sortOrder."""
    roster = build_roster_map(pbp_data)
    away_team = pbp_data.get("awayTeam") or {}
    home_team = pbp_data.get("homeTeam") or {}
    away_id = away_team.get("id")
    home_id = home_team.get("id")
    away_abbrev = str(away_team.get("abbrev", "AWY")).upper()
    home_abbrev = str(home_team.get("abbrev", "HME")).upper()

    plays = sorted(
        pbp_data.get("plays") or [],
        key=lambda p: (p.get("sortOrder", 0), p.get("eventId", 0)),
    )

    goals: list[ParsedGoal] = []
    for play in plays:
        if play.get("typeDescKey") != "goal":
            continue
        period_desc = play.get("periodDescriptor") or {}
        period_num = int(period_desc.get("number") or 1)
        period_type = str(period_desc.get("periodType") or "REG").upper()
        is_so = period_type == "SO"
        if is_so and not include_shootout:
            continue

        event_id = play.get("eventId")
        if event_id is None:
            continue

        details = play.get("details") or {}
        owner_team_id = details.get("eventOwnerTeamId")
        if owner_team_id == away_id:
            scoring_abbrev = away_abbrev
        elif owner_team_id == home_id:
            scoring_abbrev = home_abbrev
        else:
            scoring_abbrev = str(details.get("eventOwnerTeamAbbrev") or "NHL").upper()

        scorer_id = details.get("scoringPlayerId")
        scorer_name = (
            roster.get(int(scorer_id))
            if scorer_id is not None
            else None
        ) or localized_text(details.get("scoringPlayerName"), "Unknown")

        assist1_id = details.get("assist1PlayerId")
        assist1_name = (
            roster.get(int(assist1_id), "")
            if assist1_id is not None
            else localized_text(details.get("assist1PlayerName"), "")
        )

        assist2_id = details.get("assist2PlayerId")
        assist2_name = (
            roster.get(int(assist2_id), "")
            if assist2_id is not None
            else localized_text(details.get("assist2PlayerName"), "")
        )

        strength = decode_goal_strength(
            situation_code=play.get("situationCode"),
            scoring_team_id=owner_team_id,
            away_team_id=away_id,
            home_team_id=home_id,
            period_type=period_type,
            details=details,
        )

        shot_type = str(details.get("shotType") or "").replace("-", " ").strip()
        away_score = int(details.get("awayScore") or away_team.get("score") or 0)
        home_score = int(details.get("homeScore") or home_team.get("score") or 0)

        goals.append(
            ParsedGoal(
                event_id=int(event_id),
                sort_order=int(play.get("sortOrder") or 0),
                scoring_team_id=int(owner_team_id) if owner_team_id is not None else None,
                scoring_team_abbrev=scoring_abbrev,
                scorer_id=int(scorer_id) if scorer_id is not None else None,
                scorer_name=scorer_name,
                scorer_season_total=(
                    int(details["scoringPlayerTotal"])
                    if details.get("scoringPlayerTotal") is not None
                    else None
                ),
                assist1_id=int(assist1_id) if assist1_id is not None else None,
                assist1_name=assist1_name,
                assist1_total=(
                    int(details["assist1PlayerTotal"])
                    if details.get("assist1PlayerTotal") is not None
                    else None
                ),
                assist2_id=int(assist2_id) if assist2_id is not None else None,
                assist2_name=assist2_name,
                assist2_total=(
                    int(details["assist2PlayerTotal"])
                    if details.get("assist2PlayerTotal") is not None
                    else None
                ),
                strength=strength,
                shot_type=shot_type,
                period_num=period_num,
                period_type=period_type,
                time_in_period=str(play.get("timeInPeriod") or ""),
                away_score=away_score,
                home_score=home_score,
                is_shootout=is_so,
            )
        )
    return goals


def extract_team_sog(payload: dict[str, Any]) -> tuple[int | None, int | None]:
    """Return (away_sog, home_sog) from a play-by-play or boxscore payload."""
    away = payload.get("awayTeam") or {}
    home = payload.get("homeTeam") or {}
    a_sog = away.get("sog")
    h_sog = home.get("sog")
    return (
        int(a_sog) if a_sog is not None else None,
        int(h_sog) if h_sog is not None else None,
    )


def _format_goalie_line(goalie: dict[str, Any]) -> str:
    name = localized_text(goalie.get("name"), "Unknown")
    save_shots = goalie.get("saveShotsAgainst")
    if save_shots:
        return f"{name} ({save_shots} SV)"
    saves = goalie.get("saves")
    sa = goalie.get("shotsAgainst")
    if saves is not None and sa is not None:
        return f"{name} ({saves}/{sa} SV)"
    return name


def extract_starting_goalies(boxscore: dict[str, Any] | None) -> tuple[str, str]:
    """Return (away_starter_name, home_starter_name) if available in boxscore."""
    if not boxscore:
        return ("", "")
    pbgs = boxscore.get("playerByGameStats") or {}

    def pick_starter(team_key: str) -> str:
        goalies = (pbgs.get(team_key) or {}).get("goalies") or []
        for g in goalies:
            if g.get("starter") is True:
                return localized_text(g.get("name"), "")
        for g in goalies:
            toi = str(g.get("toi") or "00:00")
            if toi not in ("", "00:00", "0:00"):
                return localized_text(g.get("name"), "")
        if goalies:
            return localized_text(goalies[0].get("name"), "")
        return ""

    return pick_starter("awayTeam"), pick_starter("homeTeam")


def extract_goalie_decisions(boxscore: dict[str, Any] | None) -> tuple[str, str]:
    """Return (winning_goalie_summary, losing_goalie_summary) from boxscore."""
    if not boxscore:
        return ("", "")
    pbgs = boxscore.get("playerByGameStats") or {}
    winner = ""
    loser = ""
    for team_key in ("awayTeam", "homeTeam"):
        for g in (pbgs.get(team_key) or {}).get("goalies") or []:
            dec = str(g.get("decision") or "").upper()
            if dec == "W":
                winner = _format_goalie_line(g)
            elif dec in ("L", "O"):
                loser = _format_goalie_line(g)
    return winner, loser


def extract_three_stars(landing: dict[str, Any] | None) -> list[str]:
    """Return compact three stars list like ['1. C. McDavid (EDM)', ...] if available."""
    if not landing:
        return []
    summary = landing.get("summary") or {}
    stars = summary.get("threeStars") or []
    result: list[str] = []
    for idx, star in enumerate(stars[:3], start=1):
        name = localized_text(star.get("name"), "")
        if not name:
            first = localized_text(star.get("firstName"), "")
            last = localized_text(star.get("lastName"), "")
            name = f"{first} {last}".strip()
        abbrev = str(star.get("teamAbbrev") or "").upper()
        if name:
            entry = f"{idx}. {name} ({abbrev})" if abbrev else f"{idx}. {name}"
            result.append(entry)
    return result


def current_nhl_season_id(now: datetime | None = None) -> int:
    """Compute the likely active NHL 8-digit seasonId (e.g., 20262027) from date."""
    dt = now or datetime.now(timezone.utc)
    start_year = dt.year if dt.month >= 8 else dt.year - 1
    return int(f"{start_year}{start_year + 1}")


class NHLAPIClient:
    """Async HTTP client for the NHL Web API with retries, backoff, and caching."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        max_retries: int = 4,
        base_backoff: float = 1.0,
        max_backoff: float = 30.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self._external_session = session is not None
        self._session = session
        self._cache: dict[str, tuple[float, Any]] = {}

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            headers = {
                "User-Agent": "nhl-irc-bot/1.0 (+https://api-web.nhle.com/v1/)",
                "Accept": "application/json",
            }
            self._session = aiohttp.ClientSession(timeout=timeout, headers=headers)
            self._external_session = False

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> NHLAPIClient:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def clear_cache(self) -> None:
        self._cache.clear()

    async def _get_json(self, url: str, *, cache_ttl: float = 0.0) -> Any:
        now = time.monotonic()
        if cache_ttl > 0:
            cached = self._cache.get(url)
            if cached is not None and cached[0] > now:
                return cached[1]

        if self._session is None or self._session.closed:
            await self.start()
        assert self._session is not None

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with self._session.get(url, allow_redirects=True) as resp:
                    status = resp.status
                    if status == 200:
                        text = await resp.text()
                        try:
                            data = json.loads(text)
                        except json.JSONDecodeError as exc:
                            raise NHLAPIError(
                                f"Invalid JSON from {url}: {exc}", status=status
                            ) from exc
                        if cache_ttl > 0:
                            self._cache[url] = (time.monotonic() + cache_ttl, data)
                        return data

                    if status == 404:
                        raise NHLNotFoundError(f"NHL API 404 Not Found: {url}", status=404)

                    if status == 429 or 500 <= status <= 599:
                        retry_after = resp.headers.get("Retry-After")
                        delay = self._compute_backoff(attempt, retry_after)
                        logger.warning(
                            "NHL API HTTP %s for %s (attempt %d/%d); retrying in %.1fs",
                            status,
                            url,
                            attempt + 1,
                            self.max_retries + 1,
                            delay,
                        )
                        last_error = (
                            NHLRateLimitError(f"HTTP 429 from {url}", status=429)
                            if status == 429
                            else NHLAPIError(f"HTTP {status} from {url}", status=status)
                        )
                        if attempt < self.max_retries:
                            await asyncio.sleep(delay)
                            continue
                        raise last_error

                    body_preview = (await resp.text())[:200]
                    raise NHLAPIError(
                        f"Unexpected HTTP {status} from {url}: {body_preview}",
                        status=status,
                    )

            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "NHL API network error for %s (%s) (attempt %d/%d); retrying in %.1fs",
                        url,
                        exc,
                        attempt + 1,
                        self.max_retries + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise NHLAPIError(f"NHL API request failed for {url}: {exc}") from exc

        raise NHLAPIError(f"NHL API request exhausted retries for {url}: {last_error}")

    def _compute_backoff(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                val = float(retry_after)
                if val > 0:
                    return min(val, self.max_backoff)
            except ValueError:
                pass
        exp = min(self.max_backoff, self.base_backoff * (2**attempt))
        jitter = random.uniform(0.0, exp * 0.25)
        return min(self.max_backoff, exp + jitter)

    # ------------------------------------------------------------------
    # Public NHL Web API methods
    # ------------------------------------------------------------------
    async def get_schedule(self, date_str: str = "now", *, cache_ttl: float = 30.0) -> dict[str, Any]:
        """Fetch league schedule (7-day window starting at date_str or 'now')."""
        return await self._get_json(f"{WEB_API_BASE}/schedule/{date_str}", cache_ttl=cache_ttl)

    async def get_score_day(self, date_str: str = "now", *, cache_ttl: float = 15.0) -> dict[str, Any]:
        """Fetch scoreboard for a single day (default 'now')."""
        return await self._get_json(f"{WEB_API_BASE}/score/{date_str}", cache_ttl=cache_ttl)

    async def get_play_by_play(self, game_id: int, *, cache_ttl: float = 0.0) -> dict[str, Any]:
        """Fetch live or finished play-by-play feed for a game."""
        return await self._get_json(
            f"{WEB_API_BASE}/gamecenter/{game_id}/play-by-play", cache_ttl=cache_ttl
        )

    async def get_boxscore(self, game_id: int, *, cache_ttl: float = 0.0) -> dict[str, Any]:
        """Fetch gamecenter boxscore for a game."""
        return await self._get_json(
            f"{WEB_API_BASE}/gamecenter/{game_id}/boxscore", cache_ttl=cache_ttl
        )

    async def get_game_landing(self, game_id: int, *, cache_ttl: float = 0.0) -> dict[str, Any]:
        """Fetch gamecenter landing summary (three stars, scoring summary, etc.)."""
        return await self._get_json(
            f"{WEB_API_BASE}/gamecenter/{game_id}/landing", cache_ttl=cache_ttl
        )

    async def get_standings(self, date_str: str = "now", *, cache_ttl: float = 60.0) -> dict[str, Any]:
        """Fetch NHL standings."""
        return await self._get_json(f"{WEB_API_BASE}/standings/{date_str}", cache_ttl=cache_ttl)

    async def get_team_season_schedule(
        self, team_abbrev: str, *, cache_ttl: float = 120.0
    ) -> dict[str, Any]:
        """Fetch a club's full current-season schedule."""
        code = team_abbrev.strip().upper()
        return await self._get_json(
            f"{WEB_API_BASE}/club-schedule-season/{code}/now", cache_ttl=cache_ttl
        )

    async def get_team_special_teams(
        self, season_id: int | None = None, *, cache_ttl: float = 300.0
    ) -> dict[str, dict[str, float]]:
        """Fetch PP% and PK% per team from NHL Stats REST API.

        Returns mapping like {'TOR': {'pp_pct': 24.5, 'pk_pct': 81.2}, ...}.
        Returns an empty dict gracefully if the stats host is unavailable.
        """
        sid = season_id or current_nhl_season_id()
        cayenne = quote(f"seasonId={sid} and gameTypeId=2")
        url = f"{STATS_API_BASE}/team/summary?limit=50&cayenneExp={cayenne}"
        try:
            payload = await self._get_json(url, cache_ttl=cache_ttl)
        except NHLAPIError as exc:
            logger.debug("Special teams stats unavailable: %s", exc)
            return {}

        result: dict[str, dict[str, float]] = {}
        for row in payload.get("data") or []:
            team_name = str(row.get("teamFullName") or "")
            pp = row.get("powerPlayPct")
            pk = row.get("penaltyKillPct")
            entry: dict[str, float] = {}
            if pp is not None:
                # Stats API returns ratios like 0.2451 (or occasionally 24.51)
                pp_val = float(pp)
                entry["pp_pct"] = pp_val * 100.0 if pp_val <= 1.0 else pp_val
            if pk is not None:
                pk_val = float(pk)
                entry["pk_pct"] = pk_val * 100.0 if pk_val <= 1.0 else pk_val
            if team_name and entry:
                result[team_name.lower()] = entry
                # Also key by teamId if present
            if row.get("teamId") is not None and entry:
                result[str(row["teamId"])] = entry
        return result

    async def search_players(
        self,
        query: str,
        *,
        active_only: bool = True,
        limit: int = 12,
        cache_ttl: float = 120.0,
    ) -> list[dict[str, Any]]:
        """Search NHL players via the official NHL D3 search endpoint."""
        q_encoded = quote(query.strip())
        active_param = "&active=true" if active_only else ""
        url = (
            f"{SEARCH_API_BASE}/search/player"
            f"?culture=en-us&limit={limit}&q={q_encoded}{active_param}"
        )
        data = await self._get_json(url, cache_ttl=cache_ttl)
        return data if isinstance(data, list) else []

    async def get_player_landing(
        self, player_id: int, *, cache_ttl: float = 60.0
    ) -> dict[str, Any]:
        """Fetch a player's bio and current-season / career stats."""
        return await self._get_json(
            f"{WEB_API_BASE}/player/{player_id}/landing", cache_ttl=cache_ttl
        )
