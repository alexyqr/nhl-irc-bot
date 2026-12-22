"""Configuration loading for the NHL IRC bot.

Supports loading settings from a TOML configuration file (default: config.toml)
and/or environment variables (including an optional .env file). Environment
variables always take precedence over TOML values.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _load_dotenv(path: Path) -> None:
    """Load key=value pairs from a .env file into os.environ (without overwriting)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, value)


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    return default


def _parse_int(value: Any, default: int, minimum: int | None = None) -> int:
    if value is None or value == "":
        result = default
    else:
        try:
            result = int(value)
        except (TypeError, ValueError):
            result = default
    if minimum is not None and result < minimum:
        return minimum
    return result


def _parse_float(value: Any, default: float, minimum: float | None = None) -> float:
    if value is None or value == "":
        result = default
    else:
        try:
            result = float(value)
        except (TypeError, ValueError):
            result = default
    if minimum is not None and result < minimum:
        return minimum
    return result


def _parse_list(value: Any, default: list[str] | None = None) -> list[str]:
    if value is None:
        return list(default or [])
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


@dataclass(slots=True)
class IRCConfig:
    server: str = "irc.libera.chat"
    port: int = 6697
    tls: bool = True
    tls_verify: bool = True
    nick: str = "nhlbot"
    username: str = "nhlbot"
    realname: str = "NHL Hockey Live Bot"
    server_password: str = ""
    auth_method: str = "none"  # "none", "sasl", "nickserv"
    sasl_username: str = ""
    sasl_password: str = ""
    nickserv_password: str = ""
    channels: list[str] = field(default_factory=lambda: ["#hockey"])
    channel_keys: dict[str, str] = field(default_factory=dict)
    auto_rejoin_on_kick: bool = True
    reconnect_min_delay: float = 5.0
    reconnect_max_delay: float = 120.0
    ping_interval: float = 90.0
    ping_timeout: float = 45.0
    rate_limit_messages_per_sec: float = 0.8
    rate_limit_burst: int = 4
    quit_message: str = "NHL Bot shutting down"


@dataclass(slots=True)
class MonitorConfig:
    tracked_teams: list[str] = field(default_factory=list)  # Empty = all NHL teams
    schedule_poll_interval: int = 3600  # 1 hour
    live_poll_interval: int = 20  # 15-30s recommended
    pregame_window_seconds: int = 600  # Wake up 10m before puck drop
    idle_max_sleep_seconds: int = 1800  # Max sleep chunk when idle
    announce_missed_on_startup: bool = False
    announce_channels: list[str] = field(default_factory=list)  # Empty = all joined channels


@dataclass(slots=True)
class BotBehaviorConfig:
    command_prefix: str = "!"
    timezone: str = "America/Regina"
    use_colors: bool = True
    command_cooldown_seconds: float = 5.0
    user_cooldown_seconds: float = 3.0
    state_db_path: str = "data/nhl_bot_state.db"
    http_timeout_seconds: float = 15.0
    http_max_retries: int = 4
    log_level: str = "INFO"

    @property
    def tzinfo(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            return ZoneInfo("UTC")


@dataclass(slots=True)
class Config:
    irc: IRCConfig = field(default_factory=IRCConfig)
    monitor: MonitorConfig = field(default_factory=MonitorConfig)
    bot: BotBehaviorConfig = field(default_factory=BotBehaviorConfig)

    def validate(self) -> None:
        """Validate configuration values and normalize team codes / channels."""
        if not self.irc.server:
            raise ValueError("IRC server must be configured.")
        if not (1 <= self.irc.port <= 65535):
            raise ValueError(f"Invalid IRC port: {self.irc.port}")
        if not self.irc.nick:
            raise ValueError("IRC nick must be configured.")

        self.irc.auth_method = self.irc.auth_method.lower().strip()
        if self.irc.auth_method not in ("none", "sasl", "nickserv"):
            raise ValueError(
                f"Invalid auth_method '{self.irc.auth_method}'; expected none, sasl, or nickserv."
            )

        normalized_channels: list[str] = []
        for ch in self.irc.channels:
            ch = ch.strip()
            if not ch:
                continue
            if not ch.startswith(("#", "&")):
                ch = f"#{ch}"
            normalized_channels.append(ch)
        self.irc.channels = normalized_channels

        normalized_announce: list[str] = []
        for ch in self.monitor.announce_channels:
            ch = ch.strip()
            if not ch:
                continue
            if not ch.startswith(("#", "&")):
                ch = f"#{ch}"
            normalized_announce.append(ch)
        self.monitor.announce_channels = normalized_announce

        self.monitor.tracked_teams = [
            t.strip().upper() for t in self.monitor.tracked_teams if t.strip()
        ]
        if self.monitor.tracked_teams == ["ALL"] or self.monitor.tracked_teams == ["*"]:
            self.monitor.tracked_teams = []

        if not self.bot.command_prefix:
            self.bot.command_prefix = "!"

        # Validate timezone eagerly
        try:
            ZoneInfo(self.bot.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {self.bot.timezone!r}") from exc


def _parse_channel_keys(raw: Any) -> dict[str, str]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        result: dict[str, str] = {}
        for k, v in raw.items():
            ch = str(k).strip()
            if ch and not ch.startswith(("#", "&")):
                ch = f"#{ch}"
            if ch and str(v).strip():
                result[ch] = str(v).strip()
        return result
    # Env format: "#chan1:key1,#chan2:key2"
    result = {}
    for pair in str(raw).split(","):
        pair = pair.strip()
        if ":" not in pair:
            continue
        ch, key = pair.split(":", 1)
        ch = ch.strip()
        key = key.strip()
        if ch and not ch.startswith(("#", "&")):
            ch = f"#{ch}"
        if ch and key:
            result[ch] = key
    return result


def load_config(
    config_path: str | Path | None = None,
    env_path: str | Path | None = None,
) -> Config:
    """Load configuration from TOML file and environment variables.

    Precedence:
      1. Environment variables (including loaded .env)
      2. config.toml (if present or explicitly passed)
      3. Built-in defaults
    """
    dotenv_file = Path(env_path) if env_path else Path(".env")
    _load_dotenv(dotenv_file)

    toml_data: dict[str, Any] = {}
    resolved_toml: Path | None = None
    if config_path:
        resolved_toml = Path(config_path)
        if not resolved_toml.is_file():
            raise FileNotFoundError(f"Configuration file not found: {resolved_toml}")
    else:
        env_toml = os.environ.get("NHL_BOT_CONFIG")
        if env_toml:
            resolved_toml = Path(env_toml)
            if not resolved_toml.is_file():
                raise FileNotFoundError(f"Configuration file not found: {resolved_toml}")
        elif Path("config.toml").is_file():
            resolved_toml = Path("config.toml")

    if resolved_toml is not None:
        with resolved_toml.open("rb") as fh:
            toml_data = tomllib.load(fh)

    irc_sec = toml_data.get("irc", {}) if isinstance(toml_data.get("irc"), dict) else {}
    mon_sec = toml_data.get("monitor", {}) if isinstance(toml_data.get("monitor"), dict) else {}
    bot_sec = toml_data.get("bot", {}) if isinstance(toml_data.get("bot"), dict) else {}

    def pick(env_key: str, section: dict[str, Any], key: str, default: Any) -> Any:
        if env_key in os.environ and os.environ[env_key] != "":
            return os.environ[env_key]
        if key in section:
            return section[key]
        return default

    sasl_user = str(pick("IRC_SASL_USERNAME", irc_sec, "sasl_username", ""))
    sasl_pass = str(pick("IRC_SASL_PASSWORD", irc_sec, "sasl_password", ""))
    nickserv_pass = str(pick("IRC_NICKSERV_PASSWORD", irc_sec, "nickserv_password", ""))

    default_auth = "none"
    if sasl_user and sasl_pass:
        default_auth = "sasl"
    elif nickserv_pass:
        default_auth = "nickserv"

    irc_cfg = IRCConfig(
        server=str(pick("IRC_SERVER", irc_sec, "server", "irc.libera.chat")),
        port=_parse_int(pick("IRC_PORT", irc_sec, "port", 6697), 6697, minimum=1),
        tls=_parse_bool(pick("IRC_TLS", irc_sec, "tls", True), True),
        tls_verify=_parse_bool(pick("IRC_TLS_VERIFY", irc_sec, "tls_verify", True), True),
        nick=str(pick("IRC_NICK", irc_sec, "nick", "nhlbot")),
        username=str(pick("IRC_USERNAME", irc_sec, "username", "nhlbot")),
        realname=str(pick("IRC_REALNAME", irc_sec, "realname", "NHL Hockey Live Bot")),
        server_password=str(pick("IRC_SERVER_PASSWORD", irc_sec, "server_password", "")),
        auth_method=str(pick("IRC_AUTH_METHOD", irc_sec, "auth_method", default_auth)),
        sasl_username=sasl_user,
        sasl_password=sasl_pass,
        nickserv_password=nickserv_pass,
        channels=_parse_list(pick("IRC_CHANNELS", irc_sec, "channels", ["#hockey"]), ["#hockey"]),
        channel_keys=_parse_channel_keys(
            pick("IRC_CHANNEL_KEYS", irc_sec, "channel_keys", {})
        ),
        auto_rejoin_on_kick=_parse_bool(
            pick("IRC_AUTO_REJOIN", irc_sec, "auto_rejoin_on_kick", True), True
        ),
        reconnect_min_delay=_parse_float(
            pick("IRC_RECONNECT_MIN_DELAY", irc_sec, "reconnect_min_delay", 5.0),
            5.0,
            minimum=1.0,
        ),
        reconnect_max_delay=_parse_float(
            pick("IRC_RECONNECT_MAX_DELAY", irc_sec, "reconnect_max_delay", 120.0),
            120.0,
            minimum=5.0,
        ),
        ping_interval=_parse_float(
            pick("IRC_PING_INTERVAL", irc_sec, "ping_interval", 90.0), 90.0, minimum=15.0
        ),
        ping_timeout=_parse_float(
            pick("IRC_PING_TIMEOUT", irc_sec, "ping_timeout", 45.0), 45.0, minimum=10.0
        ),
        rate_limit_messages_per_sec=_parse_float(
            pick("IRC_RATE_LIMIT_MPS", irc_sec, "rate_limit_messages_per_sec", 0.8),
            0.8,
            minimum=0.1,
        ),
        rate_limit_burst=_parse_int(
            pick("IRC_RATE_LIMIT_BURST", irc_sec, "rate_limit_burst", 4), 4, minimum=1
        ),
        quit_message=str(
            pick("IRC_QUIT_MESSAGE", irc_sec, "quit_message", "NHL Bot shutting down")
        ),
    )

    monitor_cfg = MonitorConfig(
        tracked_teams=_parse_list(
            pick("NHL_TRACKED_TEAMS", mon_sec, "tracked_teams", []), []
        ),
        schedule_poll_interval=_parse_int(
            pick("NHL_SCHEDULE_POLL_INTERVAL", mon_sec, "schedule_poll_interval", 3600),
            3600,
            minimum=300,
        ),
        live_poll_interval=_parse_int(
            pick("NHL_LIVE_POLL_INTERVAL", mon_sec, "live_poll_interval", 20),
            20,
            minimum=10,
        ),
        pregame_window_seconds=_parse_int(
            pick("NHL_PREGAME_WINDOW_SECONDS", mon_sec, "pregame_window_seconds", 600),
            600,
            minimum=60,
        ),
        idle_max_sleep_seconds=_parse_int(
            pick("NHL_IDLE_MAX_SLEEP_SECONDS", mon_sec, "idle_max_sleep_seconds", 1800),
            1800,
            minimum=60,
        ),
        announce_missed_on_startup=_parse_bool(
            pick("NHL_ANNOUNCE_MISSED_ON_STARTUP", mon_sec, "announce_missed_on_startup", False),
            False,
        ),
        announce_channels=_parse_list(
            pick("NHL_ANNOUNCE_CHANNELS", mon_sec, "announce_channels", []), []
        ),
    )

    bot_cfg = BotBehaviorConfig(
        command_prefix=str(pick("BOT_COMMAND_PREFIX", bot_sec, "command_prefix", "!")),
        timezone=str(pick("BOT_TIMEZONE", bot_sec, "timezone", "America/Regina")),
        use_colors=_parse_bool(pick("BOT_USE_COLORS", bot_sec, "use_colors", True), True),
        command_cooldown_seconds=_parse_float(
            pick("BOT_COMMAND_COOLDOWN", bot_sec, "command_cooldown_seconds", 5.0),
            5.0,
            minimum=0.0,
        ),
        user_cooldown_seconds=_parse_float(
            pick("BOT_USER_COOLDOWN", bot_sec, "user_cooldown_seconds", 3.0),
            3.0,
            minimum=0.0,
        ),
        state_db_path=str(
            pick("BOT_STATE_DB_PATH", bot_sec, "state_db_path", "data/nhl_bot_state.db")
        ),
        http_timeout_seconds=_parse_float(
            pick("BOT_HTTP_TIMEOUT", bot_sec, "http_timeout_seconds", 15.0),
            15.0,
            minimum=3.0,
        ),
        http_max_retries=_parse_int(
            pick("BOT_HTTP_MAX_RETRIES", bot_sec, "http_max_retries", 4), 4, minimum=0
        ),
        log_level=str(pick("BOT_LOG_LEVEL", bot_sec, "log_level", "INFO")).upper(),
    )

    cfg = Config(irc=irc_cfg, monitor=monitor_cfg, bot=bot_cfg)
    cfg.validate()
    return cfg
