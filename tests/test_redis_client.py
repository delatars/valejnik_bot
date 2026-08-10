"""The one Redis client: pool policy under load, and closing it properly.

Two regressions are on trial here, and both are about the *pool* rather than about any command.

**The pool must wait, not raise.** redis-py acquires a connection **before** it enters the
per-command retry wrapper -- `Redis.execute_command` does
`conn = self.connection or await pool.get_connection()` and only then
`conn.retry.call_with_retry(...)` -- so with a plain `ConnectionPool` the `max_connections + 1`-th
concurrent operation gets `MaxConnectionsError` immediately. It neither waits nor retries, and no
`retry_on_error` entry can cover it, because `MaxConnectionsError` is raised outside the retry.
aiogram dispatches every update as its own task and `getUpdates` returns up to 100 per batch, so a
backlog after a restart silently dropped votes: verified against live `redis:8-alpine`, 100
simultaneous voters through a real `CardRepo.vote` recorded 32 votes and raised
`MaxConnectionsError` 68 times, with `LLEN vb:q:pending` stuck at 1.

**`aclose()` must be told to close the pool.** `Redis(connection_pool=...)` leaves
`auto_close_connection_pool` at `False` -- unlike `Redis.from_url`, which sets it -- so a bare
`aclose()` returns one connection and leaves the pool's sockets open. The constructor flag that
would have done it has been deprecated since redis-py 5.0.1 and raises a `DeprecationWarning`,
which this suite turns into an error.

**No network.** `make_redis` never connects eagerly, and the two behavioural tests below neutralise
`Connection.connect`/`can_read`/`disconnect` so the pool's *policy* is exercised with no socket
anywhere. The control test proves the policy assertion is not vacuous by running the identical
sequence against the plain pool and watching it raise.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Final, cast

import pytest
from redis.asyncio import BlockingConnectionPool, ConnectionPool
from redis.asyncio.connection import Connection
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import MaxConnectionsError

from valejnik_bot.common.redis_client import POOL_WAIT_TIMEOUT_SEC, close_redis, make_redis

if TYPE_CHECKING:
    from redis.asyncio import Redis

#: Never dialled: every test here either inspects the pool or runs it with `connect` neutralised.
URL: Final[str] = "redis://localhost:6379/0"

#: Small enough that exhausting the pool is two `await`s.
POOL_SIZE: Final[int] = 2

#: Long enough for the waiter to be observably still waiting, short enough to stay instant.
SETTLE_SEC: Final[float] = 0.05


@pytest.fixture
def offline_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `Connection` a no-op so pool *policy* can be tested without a server.

    `ConnectionPool.ensure_connection` calls `connect()` and `can_read()` on whatever it hands
    out; both are neutralised here. Nothing else about the pool is touched -- the queueing, the
    `max_connections` accounting and the timeout are the real implementation.
    """

    async def _connect(self: Connection) -> None:
        return None

    async def _can_read(self: Connection, timeout: float = 0) -> bool:  # noqa: ASYNC109
        return False

    async def _disconnect(self: Connection, nowait: bool = False) -> None:
        return None

    monkeypatch.setattr(Connection, "connect", _connect)
    monkeypatch.setattr(Connection, "can_read", _can_read)
    monkeypatch.setattr(Connection, "disconnect", _disconnect)


# --------------------------------------------------------------------------- pool construction


def test_the_client_is_built_over_a_blocking_pool() -> None:
    """The pool class *is* the fix: `ConnectionPool` raises where this one queues."""
    pool = make_redis(URL, 32).connection_pool
    assert isinstance(pool, BlockingConnectionPool)
    assert pool.max_connections == 32
    assert pool.timeout == POOL_WAIT_TIMEOUT_SEC


def test_the_pool_carries_the_connection_kwargs_the_queue_depends_on() -> None:
    """`socket_timeout=None` (spec 0 B1) and `decode_responses=True` survive the pool swap.

    `BlockingConnectionPool.from_url` puts them in `connection_kwargs`, exactly as
    `Redis.from_url` did, so `BLPOP`/`BLMOVE` still outlive redis-py's 5 s socket default and
    every reply is still `str`.
    """
    kwargs = make_redis(URL, 32).connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] is None
    assert kwargs["decode_responses"] is True
    assert kwargs["retry"].get_retries() == 3


# --------------------------------------------------------------------------- pool behaviour


async def test_an_exhausted_pool_queues_the_next_caller(offline_connections: None) -> None:
    """The regression: the 33rd concurrent Redis operation must wait, not lose its update."""
    pool = make_redis(URL, POOL_SIZE).connection_pool
    held = [await pool.get_connection() for _ in range(POOL_SIZE)]

    waiter = asyncio.create_task(pool.get_connection())
    await asyncio.sleep(SETTLE_SEC)
    assert not waiter.done(), "the pool raised or served instead of queueing"

    await pool.release(held.pop())
    served = await asyncio.wait_for(waiter, timeout=1)
    assert served is not None

    await pool.release(served)
    for connection in held:
        await pool.release(connection)
    await pool.disconnect()


async def test_the_plain_pool_would_have_raised(offline_connections: None) -> None:
    """Control: the same sequence against `ConnectionPool` -- non-vacuity of the test above.

    `MaxConnectionsError` subclasses `redis.exceptions.ConnectionError`, so it *looks* like
    something `retry_on_error` covers; it is raised before the retry wrapper is ever entered,
    which is why the pool class had to change rather than the retry policy.
    """
    assert issubclass(MaxConnectionsError, RedisConnectionError)
    pool = ConnectionPool.from_url(URL, max_connections=POOL_SIZE)
    held = [await pool.get_connection() for _ in range(POOL_SIZE)]

    with pytest.raises(MaxConnectionsError):
        await pool.get_connection()

    for connection in held:
        await pool.release(connection)
    await pool.disconnect()


# --------------------------------------------------------------------------- shutdown


async def test_close_redis_closes_the_pool_too() -> None:
    """Spec 10.5 step c.

    Without the explicit flag the pool's sockets outlive the process's stop, because
    `Redis(connection_pool=...)` leaves `auto_close_connection_pool` at `False`.
    """

    class _Spy:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def aclose(self, close_connection_pool: bool | None = None) -> None:
            self.calls.append(close_connection_pool)

    spy = _Spy()
    await close_redis(cast("Redis", spy))
    assert spy.calls == [True]
