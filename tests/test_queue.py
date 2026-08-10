"""The reliable-list publish queue, pinned command by command.

Two things are being protected here.

**Ordering.** Section 4.2 of the spec is a transcript of a session against a live `redis:8-alpine`,
and it is the entire ordering contract of the product:

```
LPUSH p A; LPUSH p B; LPUSH p C          -> p == ['C','B','A']
BLMOVE p proc RIGHT LEFT                 -> 'A'   (oldest first = FIFO)  p == ['C','B']
LMOVE proc p LEFT RIGHT                  -> p == ['C','B','A'] ; next claim == 'A'   (retried NEXT)
LMOVE proc p LEFT LEFT                   -> p == ['A','C','B'] ; next claim == 'B'   (retried LAST)
LREM p 1 'B'                             -> 1   (exact value match)
```

Every line of it is asserted below in exactly that form, reproduced on `fakeredis`. The two
`LMOVE` direction pairs are one keyword apart and swapping them is invisible in review: with them
swapped, a meme that Telegram keeps rejecting is retried forever at the head of the queue and
nothing behind it is ever published. So the tests name which pair is which, not merely that a
requeue happened.

**At-least-once.** `claim` is a *move*: the payload lives in `vb:q:processing` from the moment it
leaves `vb:q:pending`, and only `ack`/`dead_letter` may destroy it. Legacy deleted the Redis key
before attempting the send, so any API error silently ate an approved meme (bug #3).

The live `TYPE` of every key the queue creates is checked against `common.keys.KEY_TYPES`. Paired
with `tests/test_keys.py`, that is what makes legacy bug #2 (a key written as a hash and later
written as a string -> `WRONGTYPE`) a CI failure rather than a production one.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Final

import pytest

from valejnik_bot.common import keys
from valejnik_bot.common.models import (
    QUEUE_FIELD_SEP,
    CardRef,
    QueueItem,
    RuntimeSettings,
)
from valejnik_bot.publishing.queue import (
    ATTEMPTS_TTL_SEC,
    WAKE_TOKEN,
    PublishQueue,
    _as_text,
)

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import FrozenClock
    from valejnik_bot.common.ports import QueuePort

#: A `wait_wake` that must be interrupted by a token long before it expires.
LONG_BLOCK_SEC: Final[float] = 5.0
#: A `wait_wake` that is allowed to expire, kept short so the suite stays fast.
SHORT_BLOCK_SEC: Final[float] = 0.25


def payload(
    tag: str,
    *,
    origin_chat: int = -1001,
    origin_msg: int = 500,
    mod_chat: int = -2002,
    mod_msg: int = 900,
) -> str:
    """A `vote.lua` payload: five `\\x1f`-separated fields, `file_id` first (§5.3)."""
    return QUEUE_FIELD_SEP.join(
        [tag, str(origin_chat), str(origin_msg), str(mod_chat), str(mod_msg)]
    )


#: Three distinct payloads whose `file_id` is `A` / `B` / `C`, so the assertions below can be read
#: side by side with the §4.2 transcript.
PAYLOAD_A: Final[str] = payload("A", origin_msg=501, mod_msg=901)
PAYLOAD_B: Final[str] = payload("B", origin_msg=502, mod_msg=902)
PAYLOAD_C: Final[str] = payload("C", origin_msg=503, mod_msg=903)


def tags(raws: list[str]) -> list[str]:
    """`['A\\x1f...', 'B\\x1f...'] -> ['A', 'B']` -- the file_id field of each payload."""
    return [raw.split(QUEUE_FIELD_SEP)[0] for raw in raws]


async def contents(redis: Redis, key: str) -> list[str]:
    return [str(raw) for raw in await redis.lrange(key, 0, -1)]


async def seed_abc(redis: Redis) -> None:
    """`LPUSH p A; LPUSH p B; LPUSH p C` -- exactly the §4.2 setup."""
    for raw in (PAYLOAD_A, PAYLOAD_B, PAYLOAD_C):
        await redis.lpush(keys.queue_pending(), raw)


# --------------------------------------------------------------------------------------------
# §4.2, line by line
# --------------------------------------------------------------------------------------------


async def test_lpush_writes_at_the_head_so_the_tail_is_the_oldest(fake_redis: Redis) -> None:
    await seed_abc(fake_redis)
    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "B", "A"]


async def test_claim_takes_the_oldest_and_parks_it_in_processing(fake_redis: Redis) -> None:
    """`BLMOVE p proc RIGHT LEFT -> 'A'`; FIFO is a property of the list, not of a sort."""
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)

    item = await queue.claim(1)

    assert item is not None
    assert item.file_id == "A"
    assert item.raw == PAYLOAD_A
    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "B"]
    assert await contents(fake_redis, keys.queue_processing()) == [PAYLOAD_A]


async def test_requeue_next_returns_the_item_to_the_tail_and_it_is_claimed_next(
    fake_redis: Redis,
) -> None:
    """`LMOVE proc p LEFT RIGHT` -> `p == ['C','B','A']`, next claim is `'A'`."""
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)
    item = await queue.claim(1)
    assert item is not None

    await queue.requeue_next(item)

    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "B", "A"]
    assert await contents(fake_redis, keys.queue_processing()) == []
    again = await queue.claim(1)
    assert again is not None
    assert again.file_id == "A"


async def test_requeue_last_sends_the_item_to_the_head_and_another_is_claimed_next(
    fake_redis: Redis,
) -> None:
    """`LMOVE proc p LEFT LEFT` -> `p == ['A','C','B']`, next claim is `'B'`.

    This is the direction pair that keeps one poisoned meme from blocking the channel: a generic
    failure puts the item where `claim` will reach it *last*.
    """
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)
    item = await queue.claim(1)
    assert item is not None

    await queue.requeue_last(item)

    assert tags(await contents(fake_redis, keys.queue_pending())) == ["A", "C", "B"]
    assert await contents(fake_redis, keys.queue_processing()) == []
    other = await queue.claim(1)
    assert other is not None
    assert other.file_id == "B"


async def test_the_two_requeues_are_not_the_same_direction_pair(fake_redis: Redis) -> None:
    """A guard against the one-keyword edit that silently swaps them."""
    queue = PublishQueue(fake_redis)

    await seed_abc(fake_redis)
    first = await queue.claim(1)
    assert first is not None
    await queue.requeue_next(first)
    after_next = tags(await contents(fake_redis, keys.queue_pending()))

    await fake_redis.delete(keys.queue_pending(), keys.queue_processing())
    await seed_abc(fake_redis)
    second = await queue.claim(1)
    assert second is not None
    await queue.requeue_last(second)
    after_last = tags(await contents(fake_redis, keys.queue_pending()))

    assert after_next == ["C", "B", "A"]
    assert after_last == ["A", "C", "B"]
    assert after_next != after_last


async def test_lrem_matches_the_exact_payload_and_removes_one(fake_redis: Redis) -> None:
    """`LREM p 1 'B' -> 1` -- `ack` identifies its item by value, which is why `QueueItem.raw`
    preserves the payload byte for byte."""
    await seed_abc(fake_redis)

    removed = await fake_redis.lrem(keys.queue_pending(), 1, PAYLOAD_B)

    assert removed == 1
    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "A"]


# --------------------------------------------------------------------------------------------
# claim / ack
# --------------------------------------------------------------------------------------------


async def test_claim_returns_none_on_an_empty_queue(fake_redis: Redis) -> None:
    """No elapsed-time assertion here, deliberately.

    Against real Redis `BLMOVE` blocks for the full `block_sec` before returning `None`
    (verified in the spec's §0 B1 transcript). Against **fakeredis 2.37.0 it returns
    immediately**: the `@command((Key(list, None), ...))` signature short-circuits a missing
    source key inside `_run_command` before `blmove` -- and therefore before `_blocking` -- is
    ever entered, and a concurrent `LPUSH` does not wake it either. Anything that needs the
    worker not to spin (U10) must pace itself on `wait_wake`, which *does* block correctly,
    or on its own timing, never on `claim` blocking under test.
    """
    assert await PublishQueue(fake_redis).claim(1) is None


async def test_ack_removes_the_payload_and_records_the_post_time(fake_redis: Redis) -> None:
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)
    item = await queue.claim(1)
    assert item is not None
    await queue.bump_attempts(item)

    await queue.ack(item, 1_700_000_123.5)

    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await queue.last_post_at() == 1_700_000_123.5
    assert await fake_redis.exists(keys.queue_attempts(item.card)) == 0


async def test_ack_removes_only_the_acked_payload(fake_redis: Redis) -> None:
    """`LREM ... 1 <raw>` is an exact value match, not "clear the list"."""
    queue = PublishQueue(fake_redis)
    await fake_redis.lpush(keys.queue_processing(), PAYLOAD_B, PAYLOAD_A)

    await queue.ack(QueueItem.decode(PAYLOAD_A), 1_700_000_000.0)

    assert await contents(fake_redis, keys.queue_processing()) == [PAYLOAD_B]


async def test_last_post_at_is_zero_before_anything_was_published(fake_redis: Redis) -> None:
    assert await PublishQueue(fake_redis).last_post_at() == 0.0


async def test_last_post_at_survives_a_corrupt_value(fake_redis: Redis) -> None:
    """A hand-edited key must not wedge the worker in a permanent backoff loop."""
    await fake_redis.set(keys.queue_last_post_at(), "not-a-float")

    assert await PublishQueue(fake_redis).last_post_at() == 0.0


# --------------------------------------------------------------------------------------------
# retries, dead-lettering, crash recovery
# --------------------------------------------------------------------------------------------


async def test_bump_attempts_counts_up_and_always_sets_the_ttl(fake_redis: Redis) -> None:
    """`INCR` alone never sets a TTL; without the paired `EXPIRE` the key leaks (defect N9)."""
    queue = PublishQueue(fake_redis)
    item = QueueItem.decode(PAYLOAD_A)

    assert await queue.bump_attempts(item) == 1
    assert await queue.bump_attempts(item) == 2
    assert await queue.bump_attempts(item) == 3
    assert await fake_redis.ttl(keys.queue_attempts(item.card)) == ATTEMPTS_TTL_SEC


async def test_bump_attempts_is_scoped_to_the_card(fake_redis: Redis) -> None:
    queue = PublishQueue(fake_redis)

    assert await queue.bump_attempts(QueueItem.decode(PAYLOAD_A)) == 1
    assert await queue.bump_attempts(QueueItem.decode(PAYLOAD_B)) == 1
    assert keys.queue_attempts(CardRef(-2002, 901)) != keys.queue_attempts(CardRef(-2002, 902))


async def test_dead_letter_moves_the_payload_out_of_processing(fake_redis: Redis) -> None:
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)
    item = await queue.claim(1)
    assert item is not None
    await queue.bump_attempts(item)

    await queue.dead_letter(item)

    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await contents(fake_redis, keys.queue_dead()) == [PAYLOAD_A]
    assert await fake_redis.exists(keys.queue_attempts(item.card)) == 0
    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "B"]


async def test_reclaim_drains_orphans_back_to_the_front_of_the_line(fake_redis: Redis) -> None:
    """Crash recovery: one worker, one process, so everything in `processing` is abandoned."""
    queue = PublishQueue(fake_redis)
    await fake_redis.lpush(keys.queue_pending(), PAYLOAD_C)
    await fake_redis.lpush(keys.queue_processing(), PAYLOAD_B, PAYLOAD_A)

    assert await queue.reclaim() == 2

    assert await contents(fake_redis, keys.queue_processing()) == []
    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "A", "B"]
    first = await queue.claim(1)
    assert first is not None
    assert first.file_id == "B"


async def test_reclaim_on_a_clean_boot_returns_zero(fake_redis: Redis) -> None:
    assert await PublishQueue(fake_redis).reclaim() == 0


# --------------------------------------------------------------------------------------------
# /skip, wake, heartbeat, /queue
# --------------------------------------------------------------------------------------------


async def test_skip_next_drops_the_item_that_would_be_published_next(fake_redis: Redis) -> None:
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)

    skipped = await queue.skip_next()

    assert skipped is not None
    assert skipped.file_id == "A"
    assert tags(await contents(fake_redis, keys.queue_pending())) == ["C", "B"]
    assert await contents(fake_redis, keys.queue_processing()) == []


async def test_skip_next_returns_none_on_an_empty_queue(fake_redis: Redis) -> None:
    assert await PublishQueue(fake_redis).skip_next() is None


async def test_wake_pushes_a_token(fake_redis: Redis) -> None:
    await PublishQueue(fake_redis).wake()

    assert await contents(fake_redis, keys.queue_wake()) == [WAKE_TOKEN]


async def test_wait_wake_returns_early_when_a_token_arrives(fake_redis: Redis) -> None:
    """`/pause`, `/resume`, `/skip` and `/set_timeout` must take effect now, not after a sleep."""
    queue = PublishQueue(fake_redis)

    async def waker() -> None:
        await asyncio.sleep(0.1)
        await queue.wake()

    task = asyncio.create_task(waker())
    started = time.monotonic()
    await queue.wait_wake(LONG_BLOCK_SEC)
    elapsed = time.monotonic() - started
    await task

    assert elapsed < LONG_BLOCK_SEC / 2
    assert await fake_redis.llen(keys.queue_wake()) == 0


async def test_wait_wake_consumes_a_token_that_is_already_waiting(fake_redis: Redis) -> None:
    queue = PublishQueue(fake_redis)
    await queue.wake()

    started = time.monotonic()
    await queue.wait_wake(LONG_BLOCK_SEC)

    assert time.monotonic() - started < LONG_BLOCK_SEC / 2
    assert await fake_redis.llen(keys.queue_wake()) == 0


async def test_wait_wake_gives_up_after_the_timeout(fake_redis: Redis) -> None:
    started = time.monotonic()

    await PublishQueue(fake_redis).wait_wake(SHORT_BLOCK_SEC)

    assert time.monotonic() - started >= SHORT_BLOCK_SEC * 0.8


async def test_heartbeat_writes_a_parseable_float_with_a_ttl(
    fake_redis: Redis, frozen_clock: FrozenClock
) -> None:
    """The container healthcheck runs `float(hb)` and compares it against `time.time()`."""
    await PublishQueue(fake_redis).heartbeat(30)

    stored = await fake_redis.get(keys.heartbeat())
    assert stored is not None
    assert float(stored) == frozen_clock.now
    assert await fake_redis.ttl(keys.heartbeat()) == 30


async def test_stats_reports_the_lists_and_the_in_process_settings(
    fake_redis: Redis, frozen_clock: FrozenClock
) -> None:
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)
    claimed = await queue.claim(1)
    assert claimed is not None
    await fake_redis.lpush(keys.queue_dead(), payload("D"))
    await queue.ack(claimed, frozen_clock.now)
    frozen_clock.advance(120.0)
    settings = RuntimeSettings(
        post_interval_sec=300, queue_paused=True, post_channel_id="@valejnick"
    )

    stats = await queue.stats(settings)

    assert stats.pending == 2
    assert stats.processing == 0
    assert stats.dead == 1
    assert stats.paused is True
    assert stats.interval_sec == 300
    assert stats.seconds_to_next == 180
    assert stats.channel == "@valejnick"


async def test_stats_never_reports_a_negative_eta(
    fake_redis: Redis, frozen_clock: FrozenClock
) -> None:
    queue = PublishQueue(fake_redis)
    await fake_redis.set(keys.queue_last_post_at(), frozen_clock.now)
    frozen_clock.advance(10_000.0)

    stats = await queue.stats(RuntimeSettings())

    assert stats.seconds_to_next == 0


# --------------------------------------------------------------------------------------------
# payload contract
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [(None, None), ("A\x1fB", "A\x1fB"), (b"A\x1fB", "A\x1fB")],
)
def test_replies_are_narrowed_to_text(reply: object, expected: str | None) -> None:
    """The client sets `decode_responses=True`, but redis-py's annotations cannot know that.

    `_as_text` narrows without an `assert` (banned in `src/` by ruff `S101`) and still decodes,
    so a client built without the flag degrades to slow-but-correct rather than to a payload of
    `b"AgAC..."` being `LREM`ed by its `repr`.
    """
    assert _as_text(reply) == expected


def test_an_unexpected_reply_type_is_loud() -> None:
    """`rpop` can return a *list*; silently `str()`-ing one would corrupt a payload."""
    with pytest.raises(TypeError, match="unexpected redis reply type: list"):
        _as_text(["A", "B"])


async def test_claim_round_trips_every_field_of_the_payload(fake_redis: Redis) -> None:
    raw = payload("AgACfileid", origin_chat=-100777, origin_msg=42, mod_chat=-100888, mod_msg=77)
    await fake_redis.lpush(keys.queue_pending(), raw)

    item = await PublishQueue(fake_redis).claim(1)

    assert item == QueueItem(
        raw=raw,
        file_id="AgACfileid",
        origin_chat_id=-100777,
        origin_msg_id=42,
        card=CardRef(chat_id=-100888, message_id=77),
    )


@pytest.mark.parametrize(
    "fields",
    [
        ["A"],
        ["A", "-1"],
        ["A", "-1", "2", "-3"],
        ["A", "-1", "2", "-3", "4", "5"],
    ],
)
def test_decode_rejects_a_wrong_field_count(fields: list[str]) -> None:
    with pytest.raises(ValueError, match="expected 5 fields"):
        QueueItem.decode(QUEUE_FIELD_SEP.join(fields))


def test_decode_rejects_a_non_numeric_field() -> None:
    with pytest.raises(ValueError, match="invalid literal for int"):
        QueueItem.decode(QUEUE_FIELD_SEP.join(["A", "-1", "2", "-3", "not-a-message-id"]))


async def test_claim_lets_a_malformed_payload_propagate_from_processing(
    fake_redis: Redis,
) -> None:
    """The worker's supervisor dead-letters it (§6.3); `claim` must not swallow it, and the
    payload must already be in `processing` so nothing is lost."""
    await fake_redis.lpush(keys.queue_pending(), "garbage")
    queue = PublishQueue(fake_redis)

    with pytest.raises(ValueError, match="expected 5 fields"):
        await queue.claim(1)

    assert await contents(fake_redis, keys.queue_processing()) == ["garbage"]


# --------------------------------------------------------------------------------------------
# key hygiene
# --------------------------------------------------------------------------------------------


async def test_every_key_the_queue_creates_has_the_type_keys_declares(
    fake_redis: Redis,
) -> None:
    """Legacy bug #2 was a key written with `hset` and later written with `set` -> `WRONGTYPE`."""
    queue = PublishQueue(fake_redis)
    await seed_abc(fake_redis)
    item = await queue.claim(1)
    assert item is not None
    await queue.bump_attempts(item)
    await queue.dead_letter(item)
    await queue.ack(QueueItem.decode(PAYLOAD_B), 1_700_000_000.0)
    await queue.heartbeat(30)
    await queue.wake()

    live = sorted(str(key) for key in await fake_redis.keys("*"))
    assert live == [
        "vb:hb",
        "vb:q:dead",
        "vb:q:last_post_at",
        "vb:q:pending",
        "vb:q:wake",
    ]
    for key in live:
        declared = [
            redis_type for pattern, redis_type in keys.KEY_TYPES.items() if re.search(pattern, key)
        ]
        assert len(declared) == 1, f"{key!r} matched {len(declared)} declared shapes"
        assert str(await fake_redis.type(key)) == declared[0]


async def test_publish_queue_satisfies_the_queue_port(fake_redis: Redis) -> None:
    """The `admin` -> `publishing` edge. `mypy --strict` checks the annotation below."""
    port: QueuePort = PublishQueue(fake_redis)

    assert await port.skip_next() is None
    await port.wake()
    assert (await port.stats(RuntimeSettings())).pending == 0
