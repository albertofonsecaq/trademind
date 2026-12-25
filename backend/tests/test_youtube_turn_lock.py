"""
Tests for #168 — YouTube's turn is held among every process on the database.

Each `AdvisoryLock` here takes its turn on a connection of its own, which is
what two processes do: Postgres cannot tell them apart. What is asserted is
Postgres's side of it — that one holder keeps the other out, for as long as it
was asked to, and that a holder whose connection dies lets go — which no fake
can show. The pace's side is offline, in `test_youtube_pace.py`.

Nothing is written: an advisory lock is not a row. Each test takes a key of its
own, so a run never waits on, or holds up, a server on the same database.
"""
import asyncio
import os
import random

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.services.youtube_pace import AdvisoryLock

pytestmark = pytest.mark.db

GAP = 0.5


@pytest.fixture
async def processes():
    """
    `processes(n)`: n advisory locks on one key, as n processes would hold it,
    each on connections of its own, as the application's role.
    """
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to run database-backed tests")
    engine = create_async_engine(url, poolclass=NullPool)
    key = random.randrange(1, 2**62)
    made: list[AdvisoryLock] = []

    def _processes(n):
        made.extend(AdvisoryLock(key=key, connect=engine.connect) for _ in range(n))
        return made[-n:]

    try:
        yield _processes
    finally:
        for lock in made:
            lock.give_back(after=0.0)
            await asyncio.gather(*lock._giving_back, return_exceptions=True)
        await engine.dispose()


async def _still_waiting(task) -> bool:
    await asyncio.sleep(0.3)
    return not task.done()


async def test_a_free_turn_is_taken_at_once(processes):
    (one,) = processes(1)

    assert await asyncio.wait_for(one.take(), timeout=5) is False


async def test_one_process_holding_it_keeps_another_waiting(processes):
    one, other = processes(2)
    await one.take()

    waiting = asyncio.create_task(other.take())

    assert await _still_waiting(waiting)
    one.give_back(after=0.0)
    assert await asyncio.wait_for(waiting, timeout=5) is True


async def test_it_is_held_for_the_gap_after_the_request(processes):
    one, other = processes(2)
    await one.take()
    loop = asyncio.get_running_loop()
    given_back_at = loop.time()

    one.give_back(after=GAP)
    await asyncio.wait_for(other.take(), timeout=5)

    assert loop.time() - given_back_at >= GAP


async def test_a_process_that_dies_holding_it_lets_go(processes):
    one, other = processes(2)
    await one.take()

    # What a killed process leaves: its connection gone, nothing given back.
    await one._held.invalidate()
    one._held = None

    await asyncio.wait_for(other.take(), timeout=5)


async def test_a_wait_given_up_does_not_take_it_later(processes):
    one, other, third = processes(3)
    await one.take()
    gave_up = asyncio.create_task(other.take())
    assert await _still_waiting(gave_up)
    gave_up.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gave_up

    one.give_back(after=0.0)

    # The one that gave up is not left holding it, out of anyone's reach.
    await asyncio.wait_for(third.take(), timeout=5)
