"""NHL team directory, nickname/abbreviation resolver, and mIRC color accents."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TeamInfo:
    abbrev: str
    name: str
    short_name: str
    city: str
    division: str
    conference: str
    color_code: str  # mIRC color code (e.g. "02" blue, "04" red)
    aliases: tuple[str, ...] = ()


NHL_TEAMS: dict[str, TeamInfo] = {
    "ANA": TeamInfo("ANA", "Anaheim Ducks", "Ducks", "Anaheim", "Pacific", "Western", "07", ("anaheim", "ducks")),
    "BOS": TeamInfo("BOS", "Boston Bruins", "Bruins", "Boston", "Atlantic", "Eastern", "08", ("boston", "bruins", "bs")),
    "BUF": TeamInfo("BUF", "Buffalo Sabres", "Sabres", "Buffalo", "Atlantic", "Eastern", "02", ("buffalo", "sabres")),
    "CAR": TeamInfo("CAR", "Carolina Hurricanes", "Hurricanes", "Carolina", "Metropolitan", "Eastern", "04", ("carolina", "hurricanes", "canes")),
    "CBJ": TeamInfo("CBJ", "Columbus Blue Jackets", "Blue Jackets", "Columbus", "Metropolitan", "Eastern", "02", ("columbus", "blue jackets", "jackets", "bj")),
    "CGY": TeamInfo("CGY", "Calgary Flames", "Flames", "Calgary", "Pacific", "Western", "04", ("calgary", "flames")),
    "CHI": TeamInfo("CHI", "Chicago Blackhawks", "Blackhawks", "Chicago", "Central", "Western", "04", ("chicago", "blackhawks", "hawks")),
    "COL": TeamInfo("COL", "Colorado Avalanche", "Avalanche", "Colorado", "Central", "Western", "05", ("colorado", "avalanche", "avs")),
    "DAL": TeamInfo("DAL", "Dallas Stars", "Stars", "Dallas", "Central", "Western", "03", ("dallas", "stars")),
    "DET": TeamInfo("DET", "Detroit Red Wings", "Red Wings", "Detroit", "Atlantic", "Eastern", "04", ("detroit", "red wings", "wings", "redwings")),
    "EDM": TeamInfo("EDM", "Edmonton Oilers", "Oilers", "Edmonton", "Pacific", "Western", "07", ("edmonton", "oilers", "oil")),
    "FLA": TeamInfo("FLA", "Florida Panthers", "Panthers", "Florida", "Atlantic", "Eastern", "04", ("florida", "panthers", "cats")),
    "LAK": TeamInfo("LAK", "Los Angeles Kings", "Kings", "Los Angeles", "Pacific", "Western", "14", ("los angeles", "la", "la kings", "kings")),
    "MIN": TeamInfo("MIN", "Minnesota Wild", "Wild", "Minnesota", "Central", "Western", "03", ("minnesota", "wild", "minny")),
    "MTL": TeamInfo("MTL", "Montréal Canadiens", "Canadiens", "Montreal", "Atlantic", "Eastern", "04", ("montreal", "montréal", "canadiens", "habs")),
    "NJD": TeamInfo("NJD", "New Jersey Devils", "Devils", "New Jersey", "Metropolitan", "Eastern", "04", ("new jersey", "jersey", "devils", "devs", "nj")),
    "NSH": TeamInfo("NSH", "Nashville Predators", "Predators", "Nashville", "Central", "Western", "08", ("nashville", "predators", "preds")),
    "NYI": TeamInfo("NYI", "New York Islanders", "Islanders", "New York", "Metropolitan", "Eastern", "12", ("islanders", "isles", "ny islanders")),
    "NYR": TeamInfo("NYR", "New York Rangers", "Rangers", "New York", "Metropolitan", "Eastern", "12", ("rangers", "rags", "ny rangers", "broadway")),
    "OTT": TeamInfo("OTT", "Ottawa Senators", "Senators", "Ottawa", "Atlantic", "Eastern", "04", ("ottawa", "senators", "sens")),
    "PHI": TeamInfo("PHI", "Philadelphia Flyers", "Flyers", "Philadelphia", "Metropolitan", "Eastern", "07", ("philadelphia", "philly", "flyers")),
    "PIT": TeamInfo("PIT", "Pittsburgh Penguins", "Penguins", "Pittsburgh", "Metropolitan", "Eastern", "08", ("pittsburgh", "pitt", "penguins", "pens")),
    "SEA": TeamInfo("SEA", "Seattle Kraken", "Kraken", "Seattle", "Pacific", "Western", "10", ("seattle", "kraken")),
    "SJS": TeamInfo("SJS", "San Jose Sharks", "Sharks", "San Jose", "Pacific", "Western", "10", ("san jose", "sanjose", "sharks", "sj")),
    "STL": TeamInfo("STL", "St. Louis Blues", "Blues", "St. Louis", "Central", "Western", "02", ("st louis", "st. louis", "saint louis", "blues")),
    "TBL": TeamInfo("TBL", "Tampa Bay Lightning", "Lightning", "Tampa Bay", "Atlantic", "Eastern", "12", ("tampa", "tampa bay", "lightning", "bolts", "tb")),
    "TOR": TeamInfo("TOR", "Toronto Maple Leafs", "Maple Leafs", "Toronto", "Atlantic", "Eastern", "12", ("toronto", "maple leafs", "leafs", "buds")),
    "UTA": TeamInfo("UTA", "Utah Mammoth", "Mammoth", "Utah", "Central", "Western", "11", ("utah", "mammoth", "utah mammoth", "utah hc", "utah hockey club", "yotes", "coyotes")),
    "VAN": TeamInfo("VAN", "Vancouver Canucks", "Canucks", "Vancouver", "Pacific", "Western", "02", ("vancouver", "canucks", "nucks")),
    "VGK": TeamInfo("VGK", "Vegas Golden Knights", "Golden Knights", "Vegas", "Pacific", "Western", "08", ("vegas", "las vegas", "golden knights", "knights")),
    "WPG": TeamInfo("WPG", "Winnipeg Jets", "Jets", "Winnipeg", "Central", "Western", "02", ("winnipeg", "jets", "peg")),
    "WSH": TeamInfo("WSH", "Washington Capitals", "Capitals", "Washington", "Metropolitan", "Eastern", "04", ("washington", "capitals", "caps", "dc")),
}

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")


def _norm(text: str) -> str:
    cleaned = _NON_ALNUM_RE.sub(" ", text.lower().strip())
    return " ".join(cleaned.split())


def _build_lookup() -> dict[str, str]:
    table: dict[str, str] = {}
    for abbrev, info in NHL_TEAMS.items():
        table[abbrev.lower()] = abbrev
        table[_norm(info.name)] = abbrev
        table[_norm(info.short_name)] = abbrev
        table[_norm(info.city)] = abbrev
        for alias in info.aliases:
            table[_norm(alias)] = abbrev
    # Remove ambiguous city name "new york" so it doesn't guess NYI vs NYR arbitrarily
    table.pop("new york", None)
    return table


_TEAM_LOOKUP: dict[str, str] = _build_lookup()


def resolve_team(query: str) -> TeamInfo | None:
    """Resolve an NHL team from a 3-letter code, city, full name, or nickname.

    Examples:
        resolve_team("TOR") -> TeamInfo(abbrev="TOR", ...)
        resolve_team("leafs") -> TeamInfo(abbrev="TOR", ...)
        resolve_team("caps") -> TeamInfo(abbrev="WSH", ...)
    """
    if not query or not query.strip():
        return None
    raw = query.strip()
    upper = raw.upper()
    if upper in NHL_TEAMS:
        return NHL_TEAMS[upper]

    key = _norm(raw)
    if not key:
        return None
    if key in _TEAM_LOOKUP:
        return NHL_TEAMS[_TEAM_LOOKUP[key]]

    # Fallback: unique substring match on full team name or aliases
    matches: set[str] = set()
    for abbrev, info in NHL_TEAMS.items():
        haystacks = [_norm(info.name), _norm(info.short_name), *(_norm(a) for a in info.aliases)]
        if any(key in h for h in haystacks):
            matches.add(abbrev)
    if len(matches) == 1:
        return NHL_TEAMS[next(iter(matches))]
    return None


def get_team(abbrev: str) -> TeamInfo | None:
    """Direct lookup by 3-letter team abbreviation."""
    return NHL_TEAMS.get(abbrev.strip().upper())
