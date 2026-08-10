"""The reliable-list publish queue -- the only module in the tree that touches `vb:q:*`.

The guarantee is **at-least-once** (spec §6.1). `BLMOVE` is an atomic *move*, not a pop: a payload
sits in `vb:q:processing` from the instant it leaves `vb:q:pending`, and the only command that ever
destroys it is the `LREM` that runs *after* `send_photo` has returned. Every failure branch
requeues or dead-letters explicitly. Legacy was at-most-once and silently lost an approved meme on
any API error (bug #3); this inverts that trade, accepting a millisecond-wide duplicate window.

**The four `LMOVE` direction pairs are law, not taste** (spec §4.2, verified against live
`redis:8-alpine` and reproduced on fakeredis 2.37.0; `tests/test_queue.py` pins each one):

| operation | command | effect |
|---|---|---|
| claim | `BLMOVE pending processing RIGHT LEFT` | takes the *oldest* -- FIFO |
| requeue-next | `LMOVE processing pending LEFT RIGHT` | back onto the tail: retried **next** |
| requeue-last | `LMOVE processing pending LEFT LEFT` | onto the head: retried **last**, so one
  poisoned meme cannot block the channel |
| reclaim | `LMOVE processing pending LEFT RIGHT` until `None` | crash recovery |

`LPUSH` writes at the head and `BLMOVE ... RIGHT` reads from the tail, so FIFO is a property of the
data structure: nothing is sorted, nothing is scanned, no timestamp is compared. That deletes both
halves of legacy bug #11. There is no `KEYS` and no `SCAN` here, and there never may be.

Every blocking call (`claim`, `wait_wake`) is only safe because `common.redis_client.make_redis`
passes `socket_timeout=None`: redis-py 8.1.0's `DEFAULT_SOCKET_TIMEOUT` is 5 s and would abort the
client socket before the server-side timeout ever elapsed (spec §0 B1).
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Final

from valejnik_bot.common import keys
from valejnik_bot.common.models import QueueItem, QueueStats

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from valejnik_bot.common.models import RuntimeSettings

log: Final[logging.Logger] = logging.getLogger(__name__)

#: TTL of `vb:q:att:<chat>:<msg>`, declared by the §4 key map. `INCR` never sets a TTL on its own,
#: and without this `EXPIRE` the attempts keys leak forever -- legacy defect N9, reopened.
ATTEMPTS_TTL_SEC: Final[int] = 86400

#: The body of a wake token. Nothing ever reads it; only its arrival matters, because
#: `wait_wake` is a `BLPOP` rather than an `asyncio.sleep` (spec §6.3).
WAKE_TOKEN: Final[str] = "1"  # noqa: S105 -- a one-byte list element, not a credential


def _as_text(value: object) -> str | None:
    """Narrow a redis-py reply to `str`.

    The client is built with `decode_responses=True`, but redis-py's own annotations still say
    `bytes | str | None` because that flag is a runtime argument. Rather than an `assert`
    (banned in `src/` by ruff `S101`) this decodes defensively and stays `mypy --strict` clean.
    """
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode()
    if isinstance(value, str):
        return value
    raise TypeError(f"unexpected redis reply type: {type(value).__name__}")


def _as_float(value: object) -> float:
    """`GET vb:q:last_post_at` -> float; a missing or unparseable value means "post now"."""
    text = _as_text(value)
    if text is None:
        return 0.0
    try:
        return float(text)
    except ValueError:
        log.warning("vb:q:last_post_at holds %r, which is not a float; treating it as 0", text)
        return 0.0


class PublishQueue:
    """Reliable-list queue over one Redis client.

    Structurally satisfies `common.ports.QueuePort` (`stats` / `skip_next` / `wake`), which is the
    `admin` -> `publishing` edge; `admin` never imports this module.
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def reclaim(self) -> int:
        """Drain `processing` back into `pending` at boot; returns how many were abandoned.

        There is exactly one worker in exactly one process, so anything still in `processing`
        at startup is by definition orphaned -- no visibility timeout or lease is needed (§6.6).
        `LEFT RIGHT` puts each item back on the tail, i.e. at the front of the FIFO.
        """
        moved = 0
        while (
            await self._redis.lmove(keys.queue_processing(), keys.queue_pending(), "LEFT", "RIGHT")
        ) is not None:
            moved += 1
        return moved

    async def claim(self, block_sec: int) -> QueueItem | None:
        """`BLMOVE pending processing RIGHT LEFT` -- the oldest payload, atomically parked.

        redis-py's argument order is **not** the wire order: the timeout sits between the keys and
        the directions, so writing this in wire order would silently pass `"RIGHT"` as the timeout.

        `QueueItem.decode` raises `ValueError` on a malformed payload and that is deliberately
        allowed to propagate. §6.3.1 names "one corrupt payload" as a thing the worker's
        supervisor must **survive**, and that is all it does: it logs `worker iteration failed`
        and backs off. It does **not** dead-letter -- there is no dead-letter path outside the
        generic publish-failure branch, which this never reaches. The payload therefore stays in
        `vb:q:processing`, and `reclaim()` returns it to `pending` on every boot, so a corrupt
        payload costs one `queue_error_backoff_sec` stall per pass, indefinitely.

        That is documented rather than fixed because it is **unreachable in v1**: `lua/vote.lua`
        is the only writer of `vb:q:pending` and it always emits exactly five integer-parseable
        fields (`tests/test_vote_script.py` pins the payload shape). Anything that ever adds a
        second writer has to revisit this; `tests/test_worker.py` pins the stranding so the
        behaviour cannot drift away from this paragraph unnoticed.
        """
        raw = _as_text(
            await self._redis.blmove(
                keys.queue_pending(),
                keys.queue_processing(),
                block_sec,
                "RIGHT",
                "LEFT",
            )
        )
        if raw is None:
            return None
        return QueueItem.decode(raw)

    async def ack(self, item: QueueItem, posted_at: float) -> None:
        """The one command that destroys a payload, run only after `send_photo` returned."""
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.lrem(keys.queue_processing(), 1, item.raw)
            pipe.delete(keys.queue_attempts(item.card))
            pipe.set(keys.queue_last_post_at(), posted_at)
            await pipe.execute()

    async def requeue_next(self, item: QueueItem) -> None:  # noqa: ARG002
        """`LMOVE processing pending LEFT RIGHT` -- this item is claimed again **next**.

        `item` is unused on purpose and is part of the §3.14 signature: `processing` holds exactly
        this payload (single worker, §6.6), and the §4.1 budget for a requeue is one round trip,
        which `LREM` + `LPUSH` would double. The parameter documents the caller's intent and keeps
        the two requeue methods interchangeable at the call site.
        """
        await self._redis.lmove(keys.queue_processing(), keys.queue_pending(), "LEFT", "RIGHT")

    async def requeue_last(self, item: QueueItem) -> None:  # noqa: ARG002
        """`LMOVE processing pending LEFT LEFT` -- to the back of the line.

        The direction pair is the whole point: a meme that keeps failing must not block every meme
        behind it, so a generic failure sends it to the head of the list (which `claim` reads
        last). See `requeue_next` for why `item` is unused.
        """
        await self._redis.lmove(keys.queue_processing(), keys.queue_pending(), "LEFT", "LEFT")

    async def bump_attempts(self, item: QueueItem) -> int:
        """`INCR` + `EXPIRE` in one pipeline; returns the new attempt count."""
        key = keys.queue_attempts(item.card)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, ATTEMPTS_TTL_SEC)
            result = await pipe.execute()
        return int(result[0])

    async def dead_letter(self, item: QueueItem) -> None:
        """Retries exhausted: out of `processing`, into `vb:q:dead`, attempts counter dropped."""
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.lrem(keys.queue_processing(), 1, item.raw)
            pipe.lpush(keys.queue_dead(), item.raw)
            pipe.delete(keys.queue_attempts(item.card))
            await pipe.execute()

    async def skip_next(self) -> QueueItem | None:
        """`/skip` -- `RPOP pending` drops the item that would be published next.

        One command, atomic, `None` on an empty queue (which the caller renders as
        `TXT_SKIP_EMPTY`). There is no deferred skip budget; see §1.2.
        """
        raw = _as_text(await self._redis.rpop(keys.queue_pending()))
        if raw is None:
            return None
        return QueueItem.decode(raw)

    async def wake(self) -> None:
        """Push a wake token so a worker parked in `wait_wake` re-evaluates immediately."""
        await self._redis.lpush(keys.queue_wake(), WAKE_TOKEN)

    async def wait_wake(self, timeout: float) -> None:  # noqa: ASYNC109
        """Park on `BLPOP vb:q:wake` for at most `timeout` seconds.

        `timeout` is a *server-side* Redis timeout, not a client-side cancel scope, so ruff's
        ASYNC109 ("use `asyncio.timeout` instead") does not apply -- replacing it with
        `asyncio.timeout` would leave the blocked connection behind. Fractional values are
        accepted. Requires `socket_timeout=None` on the client (§0 B1).
        """
        await self._redis.blpop([keys.queue_wake()], timeout)

    async def last_post_at(self) -> float:
        """Unix time of the last successful post; `0.0` when nothing has been posted yet.

        Pacing stores the *last* post time rather than a precomputed deadline so that lowering
        `/set_timeout` shortens the wait already in progress (§6.3).
        """
        return _as_float(await self._redis.get(keys.queue_last_post_at()))

    async def heartbeat(self, ttl_sec: int) -> None:
        """`SET vb:hb <now> EX <ttl>` -- the container healthcheck's liveness probe (§9.2)."""
        await self._redis.set(keys.heartbeat(), time.time(), ex=ttl_sec)

    async def stats(self, settings: RuntimeSettings) -> QueueStats:
        """`/queue` -- three `LLEN`s and a `GET` in one pipeline, plus the in-process snapshot."""
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.llen(keys.queue_pending())
            pipe.llen(keys.queue_processing())
            pipe.llen(keys.queue_dead())
            pipe.get(keys.queue_last_post_at())
            pending, processing, dead, last_raw = await pipe.execute()
        eta = _as_float(last_raw) + settings.post_interval_sec - time.time()
        return QueueStats(
            pending=int(pending),
            processing=int(processing),
            dead=int(dead),
            paused=settings.queue_paused,
            interval_sec=settings.post_interval_sec,
            seconds_to_next=max(0, int(eta)),
            channel=settings.post_channel_id,
        )
