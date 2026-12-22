"""IRC message formatting, mIRC color helpers, and strict 512-byte line splitting."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from teams import get_team

# mIRC control codes
BOLD = "\x02"
COLOR = "\x03"
RESET = "\x0f"
ITALIC = "\x1d"
UNDERLINE = "\x1f"

# Standard mIRC color palette constants
C_WHITE = "00"
C_BLACK = "01"
C_BLUE = "02"
C_GREEN = "03"
C_RED = "04"
C_BROWN = "05"
C_PURPLE = "06"
C_ORANGE = "07"
C_YELLOW = "08"
C_LIGHT_GREEN = "09"
C_TEAL = "10"
C_CYAN = "11"
C_LIGHT_BLUE = "12"
C_PINK = "13"
C_GREY = "14"
C_LIGHT_GREY = "15"

# IRC RFC 1459 hard limit is 512 bytes including trailing \r\n.
# Reserve headroom for server-prepended ":nick!user@host " + "PRIVMSG <target> :" + "\r\n".
IRC_MAX_BYTES = 512
DEFAULT_HOST_OVERHEAD = 110

_CTRL_CHARS_RE = re.compile(r"[\r\n\x00]")
_MIRC_CODES_RE = re.compile(r"\x03(?:\d{1,2}(?:,\d{1,2})?)?|[\x02\x0f\x1d\x1f\x16]")


def strip_mirc(text: str) -> str:
    """Remove all mIRC formatting control codes from text."""
    return _MIRC_CODES_RE.sub("", text)


def sanitize_irc_text(text: str) -> str:
    """Remove CR, LF, and NUL characters to prevent IRC command injection."""
    return _CTRL_CHARS_RE.sub(" ", text).strip()


def split_irc_message(
    text: str,
    target: str = "#channel",
    max_payload_bytes: int | None = None,
) -> list[str]:
    """Split a message into UTF-8 chunks guaranteed to fit within IRC's 512-byte line limit.

    Prefers splitting cleanly on ' | ', then spaces, and finally UTF-8 character
    boundaries if a single token exceeds the limit.
    """
    clean = sanitize_irc_text(text)
    if not clean:
        return []

    if max_payload_bytes is None:
        # :nick!user@host PRIVMSG <target> :<payload>\r\n
        prefix_bytes = DEFAULT_HOST_OVERHEAD + len(f"PRIVMSG {target} :\r\n".encode("utf-8"))
        max_payload_bytes = max(120, IRC_MAX_BYTES - prefix_bytes)

    if len(clean.encode("utf-8")) <= max_payload_bytes:
        return [clean]

    lines: list[str] = []
    remaining = clean

    while remaining:
        raw_bytes = remaining.encode("utf-8")
        if len(raw_bytes) <= max_payload_bytes:
            lines.append(remaining.strip())
            break

        # Find the largest valid UTF-8 prefix <= max_payload_bytes
        cut_bytes = raw_bytes[:max_payload_bytes]
        while True:
            try:
                candidate = cut_bytes.decode("utf-8")
                break
            except UnicodeDecodeError:
                cut_bytes = cut_bytes[:-1]

        # Prefer splitting on " | " or space for readability
        split_idx = candidate.rfind(" | ")
        if split_idx > len(candidate) // 3:
            chunk = candidate[:split_idx].rstrip()
            remaining = remaining[split_idx + 3 :].lstrip()
        else:
            space_idx = candidate.rfind(" ")
            if space_idx > len(candidate) // 3:
                chunk = candidate[:space_idx].rstrip()
                remaining = remaining[space_idx + 1 :].lstrip()
            else:
                chunk = candidate.rstrip()
                remaining = remaining[len(candidate) :].lstrip()

        if chunk:
            lines.append(chunk)

    return lines


def ordinal_period(period_num: int, period_type: str = "REG") -> str:
    """Format an NHL period descriptor cleanly (1st, 2nd, 3rd, OT, 2OT, SO)."""
    ptype = (period_type or "REG").upper()
    if ptype == "SO":
        return "SO"
    if ptype == "OT" or period_num >= 4:
        ot_num = max(1, period_num - 3)
        return "OT" if ot_num == 1 else f"{ot_num}OT"
    if period_num == 1:
        return "1st"
    if period_num == 2:
        return "2nd"
    if period_num == 3:
        return "3rd"
    return f"P{period_num}"


def format_local_time(iso_utc: str, tz: ZoneInfo, include_date: bool = False) -> str:
    """Convert an NHL ISO-8601 UTC timestamp to a compact local time string."""
    if not iso_utc:
        return "TBD"
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(tz)
        time_str = local_dt.strftime("%I:%M %p %Z").lstrip("0")
        if include_date:
            date_str = local_dt.strftime("%b %d").replace(" 0", " ")
            return f"{date_str} {time_str}"
        return time_str
    except ValueError:
        return iso_utc


def localized_text(value: Any, default: str = "") -> str:
    """Extract string from NHL API localized objects like {'default': 'Toronto'}."""
    if isinstance(value, dict):
        return str(value.get("default") or value.get("en") or default)
    if value is None:
        return default
    return str(value)


class IRCFormatter:
    """Formats NHL events and command outputs with optional mIRC colors."""

    def __init__(self, use_colors: bool = True, tz: ZoneInfo | None = None) -> None:
        self.use_colors = use_colors
        self.tz = tz or ZoneInfo("America/Regina")

    def bold(self, text: str) -> str:
        if not self.use_colors:
            return text
        return f"{BOLD}{text}{BOLD}"

    def color(self, text: str, fg: str, bold: bool = False) -> str:
        if not self.use_colors:
            return text
        body = f"{COLOR}{fg}{text}{RESET}"
        return f"{BOLD}{body}{BOLD}" if bold else body

    def team(self, abbrev: str, bold: bool = True) -> str:
        code = abbrev.upper()
        if not self.use_colors:
            return code
        info = get_team(code)
        fg = info.color_code if info else C_LIGHT_BLUE
        return self.color(code, fg, bold=bold)

    def tag(self, label: str, fg: str = C_LIGHT_BLUE) -> str:
        if not self.use_colors:
            return f"[{label}]"
        return f"{BOLD}{COLOR}{fg}[{label}]{RESET}{BOLD}"

    def format_game_start(
        self,
        away_abbrev: str,
        home_abbrev: str,
        venue: str = "",
        start_time_utc: str = "",
        away_goalie: str = "",
        home_goalie: str = "",
    ) -> str:
        parts = [
            f"{self.tag('PUCK DROP', C_GREEN)} {self.team(away_abbrev)} @ {self.team(home_abbrev)}"
        ]
        if venue:
            parts.append(venue)
        if start_time_utc:
            parts.append(format_local_time(start_time_utc, self.tz))
        if away_goalie or home_goalie:
            ag = away_goalie or "TBD"
            hg = home_goalie or "TBD"
            parts.append(f"Goalies: {away_abbrev} {ag} vs {home_abbrev} {hg}")
        return " | ".join(parts)

    def format_goal(
        self,
        scoring_team: str,
        scorer_name: str,
        scorer_season_total: int | None,
        assists: list[tuple[str, int | None]],
        strength: str,
        period_num: int,
        period_type: str,
        time_in_period: str,
        away_abbrev: str,
        away_score: int,
        home_abbrev: str,
        home_score: int,
        shot_type: str = "",
    ) -> str:
        period_lbl = ordinal_period(period_num, period_type)
        strength_tag = f" ({strength})" if strength else ""
        scorer_str = self.bold(scorer_name)
        if scorer_season_total is not None:
            scorer_str += f" ({scorer_season_total})"

        if assists:
            assist_parts = []
            for name, total in assists:
                assist_parts.append(f"{name} ({total})" if total is not None else name)
            assist_str = f"Assists: {', '.join(assist_parts)}"
        else:
            assist_str = "Unassisted"

        score_str = f"{self.team(away_abbrev)} {self.bold(str(away_score))} - {self.bold(str(home_score))} {self.team(home_abbrev)}"
        clock_str = f"{period_lbl} {time_in_period}".strip()

        shot_suffix = f" [{shot_type}]" if shot_type else ""
        return (
            f"{self.tag('GOAL!', C_RED)} {self.team(scoring_team)} "
            f"{scorer_str}{strength_tag}{shot_suffix} | {assist_str} | "
            f"{clock_str} | {score_str}"
        )

    def format_disallowed_goal(
        self,
        scoring_team: str,
        scorer_name: str,
        period_num: int,
        period_type: str,
        time_in_period: str,
        away_abbrev: str,
        away_score: int,
        home_abbrev: str,
        home_score: int,
    ) -> str:
        period_lbl = ordinal_period(period_num, period_type)
        score_str = f"{self.team(away_abbrev)} {self.bold(str(away_score))} - {self.bold(str(home_score))} {self.team(home_abbrev)}"
        return (
            f"{self.tag('NO GOAL', C_ORANGE)} {self.team(scoring_team)} goal by {scorer_name} "
            f"({period_lbl} {time_in_period}) overturned/removed | Score: {score_str}"
        )

    def format_stat_correction(
        self,
        scoring_team: str,
        scorer_name: str,
        assists: list[str],
        period_num: int,
        period_type: str,
        time_in_period: str,
    ) -> str:
        period_lbl = ordinal_period(period_num, period_type)
        assist_str = ", ".join(assists) if assists else "Unassisted"
        return (
            f"{self.tag('SCORING CHANGE', C_YELLOW)} {self.team(scoring_team)} "
            f"({period_lbl} {time_in_period}): Goal now credited to {self.bold(scorer_name)} "
            f"| Assists: {assist_str}"
        )

    def format_period_end(
        self,
        period_num: int,
        period_type: str,
        away_abbrev: str,
        away_score: int,
        home_abbrev: str,
        home_score: int,
        away_sog: int | None = None,
        home_sog: int | None = None,
    ) -> str:
        period_lbl = ordinal_period(period_num, period_type)
        score_str = f"{self.team(away_abbrev)} {self.bold(str(away_score))} - {self.bold(str(home_score))} {self.team(home_abbrev)}"
        parts = [f"{self.tag(f'END {period_lbl}', C_CYAN)} {score_str}"]
        if away_sog is not None and home_sog is not None:
            parts.append(f"SOG: {away_abbrev} {away_sog} - {home_sog} {home_abbrev}")
        return " | ".join(parts)

    def format_ot_start(
        self,
        period_num: int,
        away_abbrev: str,
        away_score: int,
        home_abbrev: str,
        home_score: int,
    ) -> str:
        ot_lbl = ordinal_period(period_num, "OT")
        score_str = f"{self.team(away_abbrev)} {away_score} - {home_score} {self.team(home_abbrev)}"
        return f"{self.tag(f'{ot_lbl} START', C_PURPLE)} {score_str} | Overtime underway!"

    def format_shootout_start(
        self,
        away_abbrev: str,
        away_score: int,
        home_abbrev: str,
        home_score: int,
    ) -> str:
        score_str = f"{self.team(away_abbrev)} {away_score} - {home_score} {self.team(home_abbrev)}"
        return f"{self.tag('SHOOTOUT', C_PURPLE)} {score_str} | Headed to a shootout!"

    def format_game_final(
        self,
        away_abbrev: str,
        away_score: int,
        home_abbrev: str,
        home_score: int,
        last_period_type: str = "REG",
        away_sog: int | None = None,
        home_sog: int | None = None,
        winning_goalie: str = "",
        losing_goalie: str = "",
        stars: list[str] | None = None,
    ) -> str:
        ptype = (last_period_type or "REG").upper()
        label = "FINAL" if ptype == "REG" else f"FINAL/{ptype}"
        score_str = f"{self.team(away_abbrev)} {self.bold(str(away_score))} - {self.bold(str(home_score))} {self.team(home_abbrev)}"
        parts = [f"{self.tag(label, C_GREEN)} {score_str}"]
        if away_sog is not None and home_sog is not None:
            parts.append(f"SOG: {away_abbrev} {away_sog}-{home_sog} {home_abbrev}")
        goalie_parts = []
        if winning_goalie:
            goalie_parts.append(f"W: {winning_goalie}")
        if losing_goalie:
            goalie_parts.append(f"L: {losing_goalie}")
        if goalie_parts:
            parts.append(" / ".join(goalie_parts))
        if stars:
            parts.append(f"Stars: {', '.join(stars[:3])}")
        return " | ".join(parts)
