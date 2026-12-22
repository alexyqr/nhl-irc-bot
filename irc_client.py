"""Lightweight, production-grade async IRC client built on asyncio.

Features:
  - TLS (default port 6697) with optional certificate verification toggle
  - SASL PLAIN (IRCv3 CAP negotiation) and NickServ authentication
  - Auto-reconnect with exponential backoff
  - Server PING/PONG + client-side keepalive dead-socket detection
  - Channel auto-join (with optional keys) and auto-rejoin on KICK
  - Token-bucket flood protection with priority control queue
  - Strict 512-byte UTF-8 IRC line splitting
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import logging
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from config import IRCConfig
from formatting import sanitize_irc_text, split_irc_message

logger = logging.getLogger(__name__)

MessageCallback = Callable[[str, str, str], Awaitable[list[str]]]


@dataclass(slots=True)
class IRCMessage:
    raw: str
    tags: dict[str, str] = field(default_factory=dict)
    prefix: str = ""
    command: str = ""
    params: list[str] = field(default_factory=list)

    @property
    def nick(self) -> str:
        if "!" in self.prefix:
            return self.prefix.split("!", 1)[0]
        return self.prefix


def parse_irc_line(line: str) -> IRCMessage:
    """Parse a raw RFC 1459 / IRCv3 protocol line into an IRCMessage."""
    raw = line.rstrip("\r\n")
    s = raw
    tags: dict[str, str] = {}

    if s.startswith("@"):
        tag_part, _, s = s[1:].partition(" ")
        for item in tag_part.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                tags[k] = v
            elif item:
                tags[item] = ""
        s = s.lstrip(" ")

    prefix = ""
    if s.startswith(":"):
        prefix, _, s = s[1:].partition(" ")
        s = s.lstrip(" ")

    if not s:
        return IRCMessage(raw=raw, tags=tags, prefix=prefix)

    trailing: str | None = None
    if " :" in s:
        head, trailing = s.split(" :", 1)
    else:
        head = s

    tokens = head.split()
    if not tokens:
        return IRCMessage(raw=raw, tags=tags, prefix=prefix)

    command = tokens[0].upper()
    params = tokens[1:]
    if trailing is not None:
        params.append(trailing)

    return IRCMessage(raw=raw, tags=tags, prefix=prefix, command=command, params=params)


class TokenBucket:
    """Async token-bucket rate limiter to prevent IRC flood kicks."""

    def __init__(self, rate: float, capacity: int) -> None:
        self.rate = max(0.1, float(rate))
        self.capacity = max(1, int(capacity))
        self._tokens = float(self.capacity)
        self._last = time.monotonic()

    async def acquire(self) -> None:
        while True:
            now = time.monotonic()
            elapsed = now - self._last
            self._last = now
            self._tokens = min(float(self.capacity), self._tokens + elapsed * self.rate)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            wait = (1.0 - self._tokens) / self.rate
            await asyncio.sleep(wait)


class AsyncIRCClient:
    """Robust raw asyncio IRC client supporting TLS, SASL, NickServ, and flood control."""

    def __init__(
        self,
        config: IRCConfig,
        on_privmsg: MessageCallback | None = None,
    ) -> None:
        self.config = config
        self.on_privmsg = on_privmsg

        self.current_nick: str = config.nick
        self.joined_channels: set[str] = set()
        self.registered = asyncio.Event()

        self._stop_event = asyncio.Event()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connected = False
        self._last_rx: float = 0.0
        self._awaiting_pong: bool = False
        self._sasl_caps_buffer: list[str] = []
        self._nick_retries: int = 0

        self._send_seq = itertools.count()
        self._send_queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._rate_limiter = TokenBucket(
            rate=config.rate_limit_messages_per_sec,
            capacity=config.rate_limit_burst,
        )
        self._bg_tasks: set[asyncio.Task[object]] = set()

    @property
    def is_connected(self) -> bool:
        return self._connected and self.registered.is_set()

    def stop(self) -> None:
        """Signal the IRC client to quit gracefully and stop reconnecting."""
        self._stop_event.set()
        if self._connected:
            self.enqueue_raw(f"QUIT :{sanitize_irc_text(self.config.quit_message)}", priority=0)

    def enqueue_raw(self, line: str, *, priority: int = 1) -> None:
        """Queue a raw IRC protocol line (0 = immediate control, 1 = rate-limited chat)."""
        clean = line.replace("\r", "").replace("\n", "")
        if not clean:
            return
        self._send_queue.put_nowait((priority, next(self._send_seq), clean))

    async def send_privmsg(self, target: str, text: str) -> None:
        """Split a message to fit IRC's 512-byte limit and queue it with flood protection."""
        clean_target = sanitize_irc_text(target).split()[0]
        chunks = split_irc_message(text, target=clean_target)
        for chunk in chunks:
            self.enqueue_raw(f"PRIVMSG {clean_target} :{chunk}", priority=1)

    async def broadcast(self, text: str, channels: list[str] | None = None) -> None:
        """Send a message to specified channels, or all currently joined channels."""
        if not self.is_connected:
            logger.debug("Skipping broadcast while disconnected: %s", text)
            return
        targets = list(channels) if channels else sorted(self.joined_channels)
        for ch in targets:
            await self.send_privmsg(ch, text)

    def _spawn_task(self, coro: Awaitable[object]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # ------------------------------------------------------------------
    # Connection lifecycle & reconnect loop
    # ------------------------------------------------------------------
    async def run(self) -> None:
        """Connect to IRC and automatically reconnect with exponential backoff until stopped."""
        backoff = self.config.reconnect_min_delay

        while not self._stop_event.is_set():
            try:
                await self._connect_and_serve()
                if self.registered.is_set():
                    backoff = self.config.reconnect_min_delay
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("IRC connection error (%s:%d): %s", self.config.server, self.config.port, exc)
            finally:
                await self._cleanup_connection()

            if self._stop_event.is_set():
                break

            logger.info("Reconnecting to %s:%d in %.1fs...", self.config.server, self.config.port, backoff)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                backoff = min(self.config.reconnect_max_delay, backoff * 2.0)

        logger.info("AsyncIRCClient stopped.")

    async def _connect_and_serve(self) -> None:
        self.registered.clear()
        self.joined_channels.clear()
        self._sasl_caps_buffer.clear()
        self._nick_retries = 0
        self.current_nick = self.config.nick

        # Drain any stale queued messages from a prior connection
        while not self._send_queue.empty():
            try:
                self._send_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        ssl_ctx: ssl.SSLContext | None = None
        if self.config.tls:
            ssl_ctx = ssl.create_default_context()
            if not self.config.tls_verify:
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE

        logger.info(
            "Connecting to IRC %s:%d (tls=%s, nick=%s)...",
            self.config.server,
            self.config.port,
            self.config.tls,
            self.config.nick,
        )
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(
                host=self.config.server,
                port=self.config.port,
                ssl=ssl_ctx,
            ),
            timeout=30.0,
        )
        self._connected = True
        self._last_rx = time.monotonic()
        self._awaiting_pong = False

        # Start registration handshake
        await self._send_registration()

        writer_task = asyncio.create_task(self._writer_loop(), name="irc-writer")
        keepalive_task = asyncio.create_task(self._keepalive_loop(), name="irc-keepalive")
        try:
            await self._reader_loop()
        finally:
            writer_task.cancel()
            keepalive_task.cancel()
            await asyncio.gather(writer_task, keepalive_task, return_exceptions=True)

    async def _cleanup_connection(self) -> None:
        self._connected = False
        self.registered.clear()
        self.joined_channels.clear()
        if self._writer is not None:
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=3.0)
            except Exception:
                pass
        self._writer = None
        self._reader = None

    async def _send_registration(self) -> None:
        use_sasl = (
            self.config.auth_method == "sasl"
            and bool(self.config.sasl_username)
            and bool(self.config.sasl_password)
        )
        if use_sasl:
            self.enqueue_raw("CAP LS 302", priority=0)
        if self.config.server_password:
            self.enqueue_raw(f"PASS {self.config.server_password}", priority=0)
        self.enqueue_raw(f"NICK {self.current_nick}", priority=0)
        self.enqueue_raw(
            f"USER {self.config.username} 0 * :{sanitize_irc_text(self.config.realname)}",
            priority=0,
        )

    async def _writer_loop(self) -> None:
        assert self._writer is not None
        while self._connected and not self._stop_event.is_set():
            priority, _, line = await self._send_queue.get()
            if priority > 0:
                await self._rate_limiter.acquire()
            raw_bytes = (line + "\r\n").encode("utf-8", errors="replace")
            if len(raw_bytes) > 512:
                # Hard safety guard: never transmit > 512 bytes on the wire
                raw_bytes = raw_bytes[:510] + b"\r\n"
            self._writer.write(raw_bytes)
            await self._writer.drain()
            if not line.startswith(("AUTHENTICATE ", "PASS ", "PRIVMSG NickServ")):
                logger.debug("IRC >> %s", line)
            else:
                logger.debug("IRC >> %s <redacted>", line.split()[0])

    async def _keepalive_loop(self) -> None:
        while self._connected and not self._stop_event.is_set():
            await asyncio.sleep(10.0)
            now = time.monotonic()
            idle = now - self._last_rx
            if self._awaiting_pong and idle >= (self.config.ping_interval + self.config.ping_timeout):
                logger.warning("IRC ping timeout (%.0fs idle); forcing reconnect.", idle)
                if self._writer:
                    self._writer.close()
                return
            if not self._awaiting_pong and idle >= self.config.ping_interval:
                self._awaiting_pong = True
                self.enqueue_raw(f"PING :keepalive-{int(now)}", priority=0)

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        while self._connected and not self._stop_event.is_set():
            raw_bytes = await self._reader.readline()
            if not raw_bytes:
                logger.warning("IRC server closed the connection (EOF).")
                return
            self._last_rx = time.monotonic()
            self._awaiting_pong = False
            line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            logger.debug("IRC << %s", line)
            msg = parse_irc_line(line)
            await self._handle_irc_message(msg)

    # ------------------------------------------------------------------
    # IRC protocol handlers
    # ------------------------------------------------------------------
    async def _handle_irc_message(self, msg: IRCMessage) -> None:
        cmd = msg.command

        if cmd == "PING":
            token = msg.params[-1] if msg.params else ""
            self.enqueue_raw(f"PONG :{token}", priority=0)
            return

        if cmd == "PONG":
            self._awaiting_pong = False
            return

        if cmd == "CAP":
            await self._handle_cap(msg)
            return

        if cmd == "AUTHENTICATE":
            await self._handle_authenticate(msg)
            return

        if cmd in ("903", "904", "905", "906", "907"):
            if cmd == "903":
                logger.info("SASL authentication succeeded.")
            else:
                logger.warning("SASL authentication failed (numeric %s): %s", cmd, " ".join(msg.params))
            self.enqueue_raw("CAP END", priority=0)
            return

        if cmd == "433":  # ERR_NICKNAMEINUSE
            self._nick_retries += 1
            if self._nick_retries <= 4:
                self.current_nick = f"{self.config.nick}{'_' * self._nick_retries}"
            else:
                self.current_nick = f"{self.config.nick[:10]}{self._nick_retries}"
            logger.warning("Nick in use; retrying as %s", self.current_nick)
            self.enqueue_raw(f"NICK {self.current_nick}", priority=0)
            return

        if cmd == "001":  # RPL_WELCOME
            if msg.params:
                self.current_nick = msg.params[0]
            logger.info("Registered on IRC as %s.", self.current_nick)
            self.registered.set()
            self._spawn_task(self._post_register_join())
            return

        if cmd == "JOIN":
            if msg.nick.lower() == self.current_nick.lower() and msg.params:
                chan = msg.params[0]
                self.joined_channels.add(chan)
                logger.info("Joined channel %s", chan)
            return

        if cmd == "PART":
            if msg.nick.lower() == self.current_nick.lower() and msg.params:
                self.joined_channels.discard(msg.params[0])
            return

        if cmd == "KICK":
            if len(msg.params) >= 2:
                chan, kicked_nick = msg.params[0], msg.params[1]
                if kicked_nick.lower() == self.current_nick.lower():
                    self.joined_channels.discard(chan)
                    reason = msg.params[2] if len(msg.params) >= 3 else ""
                    logger.warning("Kicked from %s by %s (%s)", chan, msg.nick, reason)
                    if self.config.auto_rejoin_on_kick:
                        self._spawn_task(self._delayed_rejoin(chan))
            return

        if cmd == "NICK":
            if msg.nick.lower() == self.current_nick.lower() and msg.params:
                self.current_nick = msg.params[0]
            return

        if cmd == "ERROR":
            logger.warning("IRC server ERROR: %s", " ".join(msg.params))
            return

        if cmd == "PRIVMSG" and len(msg.params) >= 2:
            target = msg.params[0]
            text = msg.params[1]
            sender = msg.nick
            if sender.lower() == self.current_nick.lower():
                return
            # Reply to channel if channel message, or to sender if DM
            reply_target = sender if target.lower() == self.current_nick.lower() else target
            if self.on_privmsg is not None:
                self._spawn_task(self._dispatch_privmsg(reply_target, sender, text))

    async def _handle_cap(self, msg: IRCMessage) -> None:
        # Format: CAP <nick|*> <subcmd> [*] :<caps>
        if len(msg.params) < 2:
            return
        subcmd = msg.params[1].upper()
        if subcmd == "LS":
            is_multiline = len(msg.params) >= 4 and msg.params[2] == "*"
            caps_str = msg.params[-1]
            self._sasl_caps_buffer.extend(caps_str.split())
            if is_multiline:
                return
            has_sasl = any(
                c == "sasl" or c.startswith("sasl=") for c in self._sasl_caps_buffer
            )
            if has_sasl:
                self.enqueue_raw("CAP REQ :sasl", priority=0)
            else:
                logger.warning("IRC server does not advertise SASL; ending CAP negotiation.")
                self.enqueue_raw("CAP END", priority=0)
        elif subcmd == "ACK":
            acked = msg.params[-1].split()
            if any(c == "sasl" or c.startswith("sasl=") for c in acked):
                self.enqueue_raw("AUTHENTICATE PLAIN", priority=0)
            else:
                self.enqueue_raw("CAP END", priority=0)
        elif subcmd == "NAK":
            logger.warning("SASL CAP request rejected (NAK); continuing without SASL.")
            self.enqueue_raw("CAP END", priority=0)

    async def _handle_authenticate(self, msg: IRCMessage) -> None:
        if not msg.params or msg.params[0] != "+":
            return
        payload = f"\0{self.config.sasl_username}\0{self.config.sasl_password}".encode("utf-8")
        encoded = base64.b64encode(payload).decode("ascii")
        # IRCv3 SASL requires 400-byte chunks
        for i in range(0, len(encoded), 400):
            self.enqueue_raw(f"AUTHENTICATE {encoded[i : i + 400]}", priority=0)
        if len(encoded) % 400 == 0:
            self.enqueue_raw("AUTHENTICATE +", priority=0)

    async def _post_register_join(self) -> None:
        if self.config.auth_method == "nickserv" and self.config.nickserv_password:
            logger.info("Identifying with NickServ...")
            self.enqueue_raw(
                f"PRIVMSG NickServ :IDENTIFY {self.config.nickserv_password}",
                priority=0,
            )
            await asyncio.sleep(1.5)

        for chan in self.config.channels:
            key = self.config.channel_keys.get(chan, "")
            if key:
                self.enqueue_raw(f"JOIN {chan} {key}", priority=0)
            else:
                self.enqueue_raw(f"JOIN {chan}", priority=0)

    async def _delayed_rejoin(self, channel: str) -> None:
        await asyncio.sleep(3.0)
        if self.is_connected and not self._stop_event.is_set():
            key = self.config.channel_keys.get(channel, "")
            cmd = f"JOIN {channel} {key}" if key else f"JOIN {channel}"
            logger.info("Auto-rejoining %s...", channel)
            self.enqueue_raw(cmd, priority=0)

    async def _dispatch_privmsg(self, reply_target: str, sender: str, text: str) -> None:
        assert self.on_privmsg is not None
        try:
            responses = await self.on_privmsg(reply_target, sender, text)
            for line in responses:
                await self.send_privmsg(reply_target, line)
        except Exception:
            logger.exception("Error dispatching message from %s in %s", sender, reply_target)
