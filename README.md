# NHL IRC Hockey Bot

A production-ready, async Python 3.11+ IRC bot powered by the modern public NHL Web API (`https://api-web.nhle.com/v1/`). Built with `asyncio`, `aiohttp`, `sqlite3` (WAL mode), and a lightweight zero-dependency async IRC client supporting TLS, SASL PLAIN, NickServ, flood protection, and strict 512-byte IRC line splitting.

## Features

- **Real-Time Game Monitoring** (all NHL games or filtered to specific teams):
  - **Game Start**: teams, venue, local puck drop time, starting goalies (when available).
  - **Live Goals**: scorer + season goal total, assists + season totals, accurate strength decoding (`EV`, `PP`, `SH`, `EN`, `PP EN`, `SH EN`, `PS` — handles 6-on-5 pulled-goalie extra-attacker goals correctly as `EV`), shot type, period + game clock, and updated score.
  - **Stat Corrections & Disallowed Goals**: detects official scorer/assist changes and overturned/removed goals cleanly without crashing or spamming.
  - **Period Ends / Intermissions, OT & Shootout Transitions, and Finals**: end-of-period score + SOG, OT/SO alerts, and compact game finals with winning/losing goalies, shots on goal, and three stars (when available).
  - **Crash/Restart Deduplication**: every game milestone and goal `eventId` is persisted in SQLite (`data/nhl_bot_state.db`) so restarts never re-post old goals or finals.
- **Adaptive Polling**:
  - Refreshes the NHL schedule on startup and once per hour.
  - Sleeps politely until just before the next tracked puck drop when no tracked games are live.
  - Polls active games every 15–30 seconds (default `20s`) with exponential backoff + jitter on timeouts, HTTP `429` (`Retry-After`), and `5xx` errors.
- **On-Demand IRC Commands** (configurable prefix, default `!`, with per-command & per-user cooldowns):
  - `!nhl [team]` / `!score [team]` — Live score, today's game, or last/next game (supports abbreviations like `TOR`, `EDM`, `WSH`, `UTA` and nicknames like `leafs`, `caps`, `habs`, `oilers`).
  - `!today` — Compact summary of today's NHL slate converted to your configured timezone (default `America/Regina`).
  - `!team <team>` — Record (`W-L-OTL`), points, GP, division/conference rank, `GF/GA` & goal diff, `PP%`/`PK%`, streak, and Last 10.
  - `!player <name>` — Active NHL player search with ambiguity disambiguation; skater stats (`GP, G, A, PTS, +/-, PPG/PPP, SOG/S%`) and goalie stats (`GP, W-L-OTL, GAA, SV%, SO`).
  - `!standings [wildcard|div|conf|atl|metro|cen|pac|east|west]` — Compact IRC-friendly standings.
  - `!help` — Concise two-line command reference.
- **IRC Robustness & Etiquette**:
  - TLS on port `6697` by default, SASL PLAIN (`CAP LS 302`) and NickServ auth, nick collision fallback (`433`), auto-reconnect with exponential backoff, server `PING`/`PONG` + client-side dead-socket keepalive, auto-rejoin on `KICK`, token-bucket flood protection, optional mIRC colors, and UTF-8-safe 512-byte line splitting.

## Project Layout

```text
nhl-irc-bot/
├── bot.py                        # Main entrypoint, signal handling, and --dry-run replay CLI
├── config.py                     # TOML + .env / environment variable configuration loader
├── nhl_api.py                    # Async NHL Web API client, retry/backoff, and PBP/boxscore parsers
├── monitor.py                    # Adaptive game monitor, goal/correction/disallowed/final detection
├── commands.py                   # On-demand IRC commands and spam cooldowns
├── state.py                      # SQLite persistent event deduplication store
├── irc_client.py                 # Lightweight async IRC client (TLS, SASL, NickServ, flood control)
├── formatting.py                 # mIRC color helpers, timezone conversion, 512-byte line splitter
├── teams.py                      # All 32 NHL teams, aliases, nicknames, and team color accents
├── fixtures/
│   ├── sample_game_pbp.json      # Sample finished game play-by-play for offline dry-run
│   └── sample_game_boxscore.json # Paired boxscore fixture
├── tests/
│   └── test_bot.py               # Automated pytest suite
├── deploy/
│   └── nhl-irc-bot.service       # Linux systemd unit file
├── config.example.toml
├── .env.example
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

---

## 1. Quick Offline Dry-Run Test (No IRC or Live Game Needed)

Verify formatting, 512-byte IRC line limits, stat corrections, disallowed goals, and SQLite restart deduplication offline right away:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Replay the bundled TOR @ EDM overtime sample game:
python bot.py --dry-run

# Optional: preview mIRC colors rendered as ANSI in your terminal:
python bot.py --dry-run --ansi

# Or replay any downloaded NHL play-by-play JSON file:
curl -sL https://api-web.nhle.com/v1/gamecenter/2026020224/play-by-play -o my_game_pbp.json
python bot.py --dry-run my_game_pbp.json
```

Run the automated test suite:

```bash
pip install pytest pytest-asyncio
pytest -v
```

---

## 2. Running Locally

1. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. Configure via `config.toml` or `.env` (environment variables override `config.toml`):
   ```bash
   cp config.example.toml config.toml
   # or:
   cp .env.example .env
   ```
   Edit `config.toml` or `.env` with your IRC server, nick, channels, optional SASL/NickServ credentials, timezone, and optional `tracked_teams` filter.
3. Start the bot:
   ```bash
   python bot.py
   # Or specify explicit config / env paths:
   python bot.py --config /path/to/config.toml --env /path/to/.env
   ```

---

## 3. Running as a `systemd` Service on Linux

1. Create a dedicated system user and install the bot under `/opt/nhl-irc-bot`:
   ```bash
   sudo useradd --system --home-dir /opt/nhl-irc-bot --shell /usr/sbin/nologin nhlbot
   sudo mkdir -p /opt/nhl-irc-bot/data
   sudo cp -r . /opt/nhl-irc-bot/
   sudo python3 -m venv /opt/nhl-irc-bot/.venv
   sudo /opt/nhl-irc-bot/.venv/bin/pip install -r /opt/nhl-irc-bot/requirements.txt
   ```
2. Create your configuration file (either `.env` or `config.toml`) and lock down permissions (especially if storing SASL/NickServ passwords):
   ```bash
   sudo cp /opt/nhl-irc-bot/.env.example /opt/nhl-irc-bot/.env
   sudo nano /opt/nhl-irc-bot/.env
   sudo chown -R nhlbot:nhlbot /opt/nhl-irc-bot
   sudo chmod 600 /opt/nhl-irc-bot/.env
   ```
3. Install and start the `systemd` unit:
   ```bash
   sudo cp /opt/nhl-irc-bot/deploy/nhl-irc-bot.service /etc/systemd/system/nhl-irc-bot.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now nhl-irc-bot
   ```
4. Check status and live logs:
   ```bash
   sudo systemctl status nhl-irc-bot
   journalctl -u nhl-irc-bot -f
   ```

---

## 4. Running with Docker Compose

1. Create `.env` from the template and customize it:
   ```bash
   cp .env.example .env
   nano .env
   ```
   *(If you prefer `config.toml`, copy `config.example.toml` to `config.toml` and uncomment the volume mount in `docker-compose.yml`.)*
2. Build and launch in detached mode:
   ```bash
   docker compose up -d --build
   ```
3. View logs or run an offline dry-run inside the container:
   ```bash
   docker compose logs -f
   docker compose run --rm nhl-irc-bot --dry-run
   ```
4. Stop or update:
   ```bash
   docker compose down
   docker compose up -d --build
   ```

SQLite state is persisted in `./data/nhl_bot_state.db` across container restarts and rebuilds.
