"""
How often YouTube is asked for a transcript, in one place (#151, #168).

A backfill over months of a channel's videos asked for one transcript after
another as fast as YouTube answered: the burst a platform refuses. Every
request for a transcript — captions, or the audio Whisper needs — now waits
its turn here first, a minimum gap plus a little jitter after the one before
it. The pace is not a source's or a run's, so every poll, backfill and
failed-message retry shares it.

Nor is it only the process's (#168, ADR 0015). A second process on the same
database — a script run beside the server, a second worker — had a pace of its
own, and the two asked YouTube side by side. The turn is also a Postgres
advisory lock, held from the moment a request is made until the gap after it
has passed, so a request in any process waits for it. A process that dies
holding it lets go with its connection: nothing is left to clean up.

A request a refusal's cool-down holds up is never made, so it never waits the
gap either, and does not count as a request the next one is spaced from. The
turn asks the cool-down (ADR 0009) before waiting, again once the gap has
passed, and again once another process has given the turn back, since a
refusal may have been recorded meanwhile — by the request just ahead of it,
most often. Asking is the turn's, not each caller's, so no request to YouTube
can be made without it.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import AsyncIterator, Awaitable, Callable, Protocol, TypeVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import settings
from app.core.platform_refusal import Cooldown
from app.services import youtube_cooldown

log = logging.getLogger(__name__)

T = TypeVar("T")

# Which advisory lock is YouTube's turn: any fixed number every process agrees
# on. These are the bytes of "ytpace", so it says what it is in pg_locks.
YOUTUBE_TURN_LOCK = int.from_bytes(b"ytpace", "big")


class Baton(Protocol):
    """The turn as other processes see it: one holder at a time, among them all."""

    async def take(self) -> bool:
        """Hold the turn, waiting while another process does; whether it had to wait."""

    def give_back(self, after: float) -> None:
        """Let the turn go `after` seconds from now, without waiting for that here."""


class _NoOtherProcess:
    """A pace no other process shares: the turn is always free."""

    async def take(self) -> bool:
        return False

    def give_back(self, after: float) -> None:
        pass


class Pace:
    """
    Turns at least the gap apart, one at a time, on the clock it is given — in
    this process, and among every process holding the same baton.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
        baton: Baton | None = None,
    ):
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self._baton = baton or _NoOtherProcess()
        self._lock = asyncio.Lock()
        self._next: float | None = None

    @asynccontextmanager
    async def turn(self, ready: Callable[[], Awaitable[T]]) -> AsyncIterator[T]:
        """
        A request's turn: entered once the gap since the last request has
        passed, and held while the request is made, so the next one is spaced
        from its end and sees how it went — a refusal it met included.

        `ready` says whether the request may be made, raising when it may not;
        what it returns is what the turn gives. It is asked before the gap is
        waited, again after when there was one to wait, and again when another
        process held the turn; a turn it raises in waits for nothing more, and
        is given back at once rather than a gap later, since no request was
        made in it.
        """
        async with self._lock:
            given = await ready()
            if self._next is not None:
                wait = self._next - self._clock()
                if wait > 0:
                    await self._sleep(wait)
                    given = await ready()
            if await self._baton.take():
                try:
                    given = await ready()
                except BaseException:
                    self._baton.give_back(after=0.0)
                    raise
            try:
                yield given
            finally:
                # Drawn now rather than when the next turn comes: the baton is
                # held this long for every other process, so it has to be known
                # as the request ends.
                gap = settings.YOUTUBE_REQUEST_GAP_SECONDS + self._jitter(
                    0.0, settings.YOUTUBE_REQUEST_JITTER_SECONDS
                )
                self._next = self._clock() + gap
                self._baton.give_back(after=gap)


class AdvisoryLock:
    """
    The turn as a Postgres advisory lock, shared by every process on the
    database (#168).

    Held on a connection of its own for the request and the gap after it, and
    committed as soon as it is taken, so nothing sits idle in a transaction
    while a download runs. Waiting for it is Postgres's queue, so a process
    that asks first is let through first, and one making request after request
    cannot keep another out. A connection whose state is in doubt — the
    unlock failed, or the wait was cancelled midway — is closed rather than put
    back in the pool, and closing it is what lets the lock go.
    """

    def __init__(
        self,
        *,
        key: int = YOUTUBE_TURN_LOCK,
        connect: Callable[[], Awaitable[AsyncConnection]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._key = key
        self._connect = connect or _app_connection
        self._sleep = sleep
        self._held: AsyncConnection | None = None
        # Kept so a give-back under way is not collected before it has run.
        self._giving_back: set[asyncio.Task] = set()

    async def take(self) -> bool:
        conn = await self._connect()
        try:
            got = (await conn.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": self._key}
            )).scalar()
            if not got:
                await conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": self._key})
            await conn.commit()
        except BaseException:
            await _discard(conn)
            raise
        self._held = conn
        return not got

    def give_back(self, after: float) -> None:
        conn, self._held = self._held, None
        if conn is None:
            return
        task = asyncio.get_running_loop().create_task(self._let_go(conn, after))
        self._giving_back.add(task)
        task.add_done_callback(self._giving_back.discard)

    async def _let_go(self, conn: AsyncConnection, after: float) -> None:
        try:
            if after > 0:
                await self._sleep(after)
            await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": self._key})
            await conn.close()
        except BaseException as e:
            # Cancelled as the process shuts down, or the database went away:
            # closing the connection lets the lock go all the same.
            await _discard(conn)
            if not isinstance(e, Exception):
                raise
            log.warning("Could not give back YouTube's turn cleanly; its connection was closed: %s", e)


async def _app_connection() -> AsyncConnection:
    from app.core.database import engine

    return await engine.connect()


async def _discard(conn: AsyncConnection) -> None:
    """Close the connection for good, not back into the pool, and whatever it held with it."""
    try:
        await conn.invalidate()
        await conn.close()
    except Exception as e:
        log.warning("Closing a connection holding YouTube's turn failed: %s", e)


def _shared() -> Pace:
    """The pace every request in this process takes its turn from, and every other process too."""
    return Pace(baton=AdvisoryLock())


_pace = _shared()


def turn() -> AbstractAsyncContextManager[Cooldown | None]:
    """
    `async with` it around a transcript request to YouTube: YouTubeRefused,
    without waiting, while a refusal's cool-down is in force; otherwise the
    recorded cool-down, which has passed, or None.
    """
    return _pace.turn(youtube_cooldown.not_refused)
