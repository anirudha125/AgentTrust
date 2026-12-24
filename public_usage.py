"""Durable limits at the public Groq HTTP dispatch boundary."""

import hashlib
import hmac
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import UTC
from email.utils import parsedate_to_datetime
from ipaddress import IPv6Address, ip_address, ip_network
from pathlib import Path
from secrets import token_bytes
from time import time

import httpx


DAY = 86400
MODEL = "openai/gpt-oss-20b"
INPUT_MARGIN = 512


@dataclass(frozen=True)
class Limits:
    session_requests: int = 8
    peer_requests: int = 8
    requests_minute: int = 3
    requests_day: int = 40
    tokens_minute: int = 6500
    tokens_day: int = 100_000
    input_bytes: int = 5300
    output_tokens: int = 512
    concurrency: int = 1

    @classmethod
    def from_environment(cls):
        defaults = cls()
        values = {f.name: int(os.getenv(f"AGENTTRUST_PUBLIC_{f.name.upper()}", getattr(defaults, f.name)))
                  for f in fields(cls)}
        if min(values.values()) < 1 or values["concurrency"] > 4:
            raise ValueError("Invalid public inference limits.")
        if INPUT_MARGIN + values["input_bytes"] + values["output_tokens"] > min(values["tokens_minute"], values["tokens_day"]):
            raise ValueError("The public token pool must fit one maximum-sized request.")
        return cls(**values)


class PublicBlocked(RuntimeError):
    """Safe message that may be returned to a visitor."""


def inference_error(error: Exception) -> str | None:
    # The SDK wraps transport exceptions in APIConnectionError.
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, PublicBlocked):
            return str(error)
        seen.add(id(error))
        error = error.__cause__
    return None


class UsageLedger:
    def __init__(self, path: Path, limits: Limits, *, clock=time):
        self.path, self.limits, self.clock = path, limits, clock
        self.active = 0  # One worker and one event loop. Reservations survive worker restarts.
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL, cooldown REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS usage (
                    at REAL NOT NULL, session TEXT NOT NULL, peer TEXT NOT NULL, tokens INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS usage_at ON usage(at);
            """)
            db.execute("INSERT OR IGNORE INTO settings(id, salt) VALUES (1, ?)", (token_bytes(32),))
            self.salt = db.execute("SELECT salt FROM settings WHERE id=1").fetchone()[0]

    def connect(self):
        return sqlite3.connect(self.path, timeout=0.25)

    def peer_key(self, address: str) -> str:
        peer = ip_address(address)
        if isinstance(peer, IPv6Address):
            peer = peer.ipv4_mapped or ip_network(f"{peer}/64", strict=False).network_address
        return hmac.new(self.salt, str(peer).encode(), hashlib.sha256).hexdigest()

    def remaining(self, session: str, peer: str) -> int:
        with closing(self.connect()) as db:
            session_count, peer_count = db.execute("""
                SELECT COUNT(CASE WHEN session=? THEN 1 END), COUNT(CASE WHEN peer=? THEN 1 END)
                FROM usage WHERE at > ?
            """, (session, peer, self.clock() - DAY)).fetchone()
        return max(0, min(self.limits.session_requests - session_count, self.limits.peer_requests - peer_count))

    def available_input_bytes(self) -> int:
        """Offer context only the space currently available for a conservative reservation."""
        now = self.clock()
        limits = self.limits
        with closing(self.connect()) as db:
            minute, day, cooldown = db.execute("""
                SELECT COALESCE(SUM(CASE WHEN at>? THEN tokens END), 0), COALESCE(SUM(tokens), 0),
                       (SELECT cooldown FROM settings WHERE id=1)
                FROM usage WHERE at>?
            """, (now - 60, now - DAY)).fetchone()
        if cooldown > now:
            return limits.input_bytes  # Let dispatch return the authoritative Retry-After guidance.
        token_room = min(limits.tokens_minute - minute, limits.tokens_day - day)
        return min(limits.input_bytes, token_room - INPUT_MARGIN - limits.output_tokens)

    def reserve(self, session: str, peer: str, tokens: int) -> int:
        now = self.clock()
        limits = self.limits
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cooldown = db.execute("SELECT cooldown FROM settings WHERE id=1").fetchone()[0]
            if cooldown > now:
                raise PublicBlocked(f"Groq is rate limited. Try again in {int(cooldown - now) + 1} seconds or switch to Guided Demo Mode.")
            db.execute("DELETE FROM usage WHERE at <= ?", (now - DAY,))
            minute, day, minute_tokens, day_tokens, session_count, peer_count = db.execute("""
                SELECT COUNT(CASE WHEN at>? THEN 1 END), COUNT(*),
                       COALESCE(SUM(CASE WHEN at>? THEN tokens END), 0), COALESCE(SUM(tokens), 0),
                       COUNT(CASE WHEN session=? THEN 1 END), COUNT(CASE WHEN peer=? THEN 1 END)
                FROM usage
            """, (now - 60, now - 60, session, peer)).fetchone()
            if session_count >= limits.session_requests or peer_count >= limits.peer_requests:
                raise PublicBlocked("Your live allowance is exhausted. Switch to Guided Demo Mode or wait for the 24-hour window.")
            if day >= limits.requests_day or day_tokens + tokens > limits.tokens_day:
                raise PublicBlocked("The demo's daily live capacity is exhausted. Switch to Guided Demo Mode or try later.")
            if minute >= limits.requests_minute or minute_tokens + tokens > limits.tokens_minute:
                raise PublicBlocked("The demo's live minute limit was reached. Try again in a minute or switch to Guided Demo Mode.")
            return db.execute("INSERT INTO usage VALUES (?, ?, ?, ?)", (now, session, peer, tokens)).lastrowid

    def settle(self, reservation: int, actual: int) -> None:
        with closing(self.connect()) as db, db:
            db.execute("UPDATE usage SET tokens=? WHERE rowid=?", (actual, reservation))

    def rate_limited(self, retry_after: str) -> None:
        now = self.clock()
        try:
            if retry_after.isascii() and retry_after.isdigit():
                until = now + int(retry_after)
            else:
                until = parsedate_to_datetime(retry_after).astimezone(UTC).timestamp()
        except (ValueError, OverflowError, TypeError):
            until = now + 60
        with closing(self.connect()) as db, db:
            db.execute("UPDATE settings SET cooldown=MAX(cooldown, ?) WHERE id=1", (max(now + 1, until),))


class MeteredTransport(httpx.AsyncBaseTransport):
    def __init__(self, upstream, usage: UsageLedger, session: str, peer: str, enabled):
        self.upstream, self.usage, self.session, self.peer, self.enabled = upstream, usage, session, peer, enabled

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        limits = self.usage.limits
        if not self.enabled():
            raise PublicBlocked("Live AI Mode was disabled. Guided Demo Mode is available.")
        if (request.method != "POST" or request.url != "https://api.groq.com/openai/v1/chat/completions"):
            raise PublicBlocked("The public inference endpoint is unavailable.")
        body = request.content
        if len(body) > limits.input_bytes:
            raise PublicBlocked("The live input budget was reached. Try a shorter request or a narrower lookup.")
        payload = json.loads(body)
        if (payload.get("model") != MODEL or payload.get("max_completion_tokens") != limits.output_tokens
                or payload.get("stream") is not False or payload.get("n", 1) != 1):
            raise PublicBlocked("The public inference configuration is invalid.")
        if self.usage.active >= limits.concurrency:
            raise PublicBlocked("Live AI Mode is busy. Try again shortly or switch to Guided Demo Mode.")
        reservation = self.usage.reserve(self.session, self.peer, len(body) + INPUT_MARGIN + limits.output_tokens)
        self.usage.active += 1
        try:
            response = await self.upstream.handle_async_request(request)
            try:
                if response.status_code == 429:
                    self.usage.rate_limited(response.headers.get("retry-after", "60"))
                    raise PublicBlocked("Groq is rate limited. Try again later or switch to Guided Demo Mode.")
                await response.aread()
                if response.is_success:
                    try:
                        actual = response.json()["usage"]["total_tokens"]
                    except (ValueError, KeyError, TypeError):
                        actual = None
                    if type(actual) is int and 0 < actual <= 10_000_000:
                        self.usage.settle(reservation, actual)
                return response
            finally:
                await response.aclose()
        finally:
            self.usage.active -= 1

    async def aclose(self):
        await self.upstream.aclose()
