"""The one Redis client for the whole process.

`decode_responses=True` everywhere (verified safe with `RedisStorage`, which branches on
`isinstance(v, bytes)`), `max_connections` explicit, `socket_timeout=None`, and a pool that
**waits** for a free connection instead of raising.
"""

from __future__ import annotations

from typing import Final

from redis import exceptions as redis_exc
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff

#: How long an operation waits for a free connection before giving up. redis-py's own
#: `BlockingConnectionPool` default; long enough to absorb a `getUpdates` batch of 100 updates
#: against a pool of 32, short enough that a genuinely wedged pool still surfaces as an error
#: rather than as a hang.
POOL_WAIT_TIMEOUT_SEC: Final[float] = 20.0


def make_redis(url: str, max_connections: int) -> Redis:
    """Build the process-wide client.

    `socket_timeout=None` is MANDATORY and ship-blocking. `redis.connection.
    DEFAULT_SOCKET_TIMEOUT == 5` in redis-py 8.1.0 and is applied even though `from_url()`
    reports `socket_timeout: None` in `connection_pool.connection_kwargs`, so any blocking
    command whose server-side timeout reaches 5 s dies on the *client* socket first.
    Verified against live `redis:8-alpine`: with the defaults, `blpop(["vb:q:wake"], 5)` and
    `blmove(..., 5, ...)` both raise `redis.exceptions.TimeoutError` after 5.01 s -- i.e.
    every idle worker iteration would raise -- while with `socket_timeout=None` they return
    `None` after 5.08 s / 5.01 s and are still woken by a concurrent `LPUSH` at 0.30 s.

    **`BlockingConnectionPool`, not the plain `ConnectionPool`, is equally ship-blocking.**
    redis-py acquires the connection *before* it enters the per-command retry wrapper
    (`Redis.execute_command` does `conn = self.connection or await pool.get_connection()` and
    only then `conn.retry.call_with_retry(...)`), so with the raising pool the 33rd concurrent
    operation gets `MaxConnectionsError` immediately -- it neither waits nor retries, and no
    `retry_on_error` entry can cover it. aiogram dispatches every update as its own task and
    `getUpdates` returns up to 100 of them per batch, so any backlog after a restart silently
    dropped votes: verified against live `redis:8-alpine`, 100 simultaneous voters through a
    real `CardRepo.vote` recorded 32 votes and raised `MaxConnectionsError` 68 times. The
    blocking pool queues the excess instead (`timeout=POOL_WAIT_TIMEOUT_SEC`), and
    `app.py` additionally caps aiogram's update concurrency below `max_connections`.

    `Redis.from_url(...).get_retry()` returns `None` by default: redis-py retries nothing
    unless told to. Reconnection is otherwise transparent (the pool reconnects on next use);
    the retry below only covers the in-flight command. It is passed through the pool's
    `connection_kwargs`, exactly as `Redis.from_url` would have done (verified: every
    connection handed out carries `retry` with three retries and `socket_timeout=None`).
    """
    pool = BlockingConnectionPool.from_url(
        url,
        decode_responses=True,
        max_connections=max_connections,
        timeout=POOL_WAIT_TIMEOUT_SEC,  # wait for a free connection, never raise on exhaustion
        socket_timeout=None,  # MANDATORY: BLPOP/BLMOVE outlive the 5 s default
        socket_connect_timeout=5,
        socket_keepalive=True,
        health_check_interval=30,  # reconnect stale idle connections
        retry=Retry(ExponentialBackoff(base=0.1, cap=2.0), retries=3),
        retry_on_error=[redis_exc.ConnectionError, redis_exc.TimeoutError],
    )
    return Redis(connection_pool=pool)


async def close_redis(redis: Redis) -> None:
    """Close the client and its pool. Never `redis.close()`, never `await None`.

    `close_connection_pool=True` is explicit because `Redis(connection_pool=...)` leaves
    `auto_close_connection_pool` at `False` -- unlike `Redis.from_url`, which sets it -- so a
    bare `aclose()` would return the client's own connection and leave the pool's sockets open.
    The constructor flag that would do the same has been deprecated since redis-py 5.0.1 and
    raises a `DeprecationWarning`, which this suite turns into an error.
    """
    await redis.aclose(close_connection_pool=True)
