"""The publisher worker: pacing, failure classification, and a loop that will not die.

Three legacy bugs are on trial in this file.

**Bug #4 -- `/set_timeout` was a no-op.** Legacy passed the interval into the posting coroutine as
a bound argument and then mutated a dict, so the running worker never saw the change. There is no
interval parameter here to bind: `run_worker` re-reads `settings.current` at the top of every
iteration and paces on `last_post_at + interval`, so the tests below change the interval *between*
iterations and assert the very next wait moved. `test_lowering_the_interval_shortens_the_wait...`
is the one that would still fail against a design that stored a precomputed `next_post_at`.

**Bug #3 -- an approved meme could be lost.** Every `except` branch in §6.4 gets its own test, and
each one asserts the payload is back in `vb:q:pending` (or in `vb:q:dead`), never merely that no
exception escaped. The `CancelledError` test covers shutdown mid-send.

**Bug #6 -- the channel was a module constant.** `test_a_channel_change_between_publishes...`
changes `post_channel_id` at runtime and asserts the *next* `sendPhoto` went somewhere else, and
the rights notice is asserted to interpolate the live value rather than a boot-time one.

Plus blocker B5: `run_worker` is a supervisor. A Redis blip and a corrupt payload are both injected
while the loop runs, and the assertion is that the loop is still turning afterwards -- because a
worker that dies quietly is indistinguishable from an empty queue and is *worse* than bug #3.

Three mechanics worth knowing before reading on.

* `MockedBot` is a **LIFO stack** (§11.1): `add_result_for` appends and `make_request` pops from
  the right, so the forbidden-branch tests queue the `sendMessage` result *before* the `sendPhoto`
  one, and `get_request()` hands back the newest request first. `add_result_for(...,
  retry_after=..., migrate_to_chat_id=...)` fills `ResponseParameters` and the real
  `BaseSession.check_response` runs, so `TelegramRetryAfter` and `TelegramMigrateToChat` are
  produced by aiogram itself -- nothing here patches an aiogram internal.
* `RecordingQueue` is a real `PublishQueue` with three methods instrumented; see its docstring for
  why `wait_wake` and `claim` do not re-enter fakeredis's blocking machinery.
* Every test declares its fixtures **keyword-only**. pytest injects them by name, so nothing is
  lost, and it keeps ruff's `PLR0917` (max five positional parameters) quiet on the tests that
  legitimately need six fixtures.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Final

import pytest
from aiogram.methods import SendMessage, SendPhoto, TelegramMethod
from redis.exceptions import ConnectionError as RedisConnectionError

from valejnik_bot import texts
from valejnik_bot.common import keys
from valejnik_bot.common.models import QUEUE_FIELD_SEP, CardRef, QueueItem, RuntimeSettings
from valejnik_bot.common.settings_store import SettingsStore
from valejnik_bot.publishing.queue import PublishQueue
from valejnik_bot.publishing.worker import (
    HEARTBEAT_REFRESH_SEC,
    HEARTBEAT_TTL_SEC,
    _iteration,
    run_worker,
)

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import BootFactory, FrozenClock
    from tests.mocked_bot import MockedBot

#: Captured before any test can monkeypatch `asyncio.sleep`, so the helpers below can still yield
#: to the event loop while the worker's own sleeps are being recorded instead of served.
_REAL_SLEEP: Final = asyncio.sleep

CHANNEL: Final[int] = -1001111111111
NEW_CHANNEL: Final[int] = -1002222222222
MOD_CHAT: Final[int] = -1003333333333

#: The default `queue_error_backoff_sec`, as the `asyncio.sleep` calls it actually produces.
#: The worker slices every wait into `HEARTBEAT_REFRESH_SEC` pieces and re-beats `vb:hb` between
#: them, because the §9.2 healthcheck fails a container whose heartbeat *timestamp* is more than
#: 60 s old and a bare 600 s sleep is twenty times the 30 s TTL. Asserting the whole list -- not
#: just its sum -- is what keeps legacy's `ON_ERROR_TIMEOUT` of 600 s visible in these tests.
BACKOFF_SLEEPS: Final[list[float]] = [HEARTBEAT_REFRESH_SEC] * int(600 / HEARTBEAT_REFRESH_SEC)

#: How long `run_worker` gets to reach an expected iteration count before a test gives up.
SPIN_TIMEOUT_SEC: Final[float] = 2.0
#: A `queue_block_sec` far above every interval used here, so `min(wait, block)` never hides the
#: number under test. The production default is 5.
UNCAPPED_BLOCK_SEC: Final[int] = 3600


def payload(
    file_id: str,
    *,
    origin_chat: int = -1004444444444,
    origin_msg: int = 500,
    mod_chat: int = MOD_CHAT,
    mod_msg: int = 900,
) -> str:
    """A `vote.lua` payload: five `\\x1f`-separated fields, `file_id` first (§5.3)."""
    return QUEUE_FIELD_SEP.join(
        [file_id, str(origin_chat), str(origin_msg), str(mod_chat), str(mod_msg)]
    )


PAYLOAD_A: Final[str] = payload("A", origin_msg=501, mod_msg=901)
PAYLOAD_B: Final[str] = payload("B", origin_msg=502, mod_msg=902)

CARD_A: Final[CardRef] = CardRef(MOD_CHAT, 901)
CARD_B: Final[CardRef] = CardRef(MOD_CHAT, 902)


class RecordingQueue(PublishQueue):
    """A real `PublishQueue` with `heartbeat`, `wait_wake` and `claim` instrumented.

    `wait_wake` records the timeout the worker asked for -- the only externally visible evidence of
    the pacing arithmetic -- and then yields instead of re-entering `BLPOP`. `heartbeat` counts
    iterations, can be made to fail on demand (the Redis blip of §6.3.1), and lets a test wait for
    the loop to have turned a given number of times. `claim` only yields.

    The yields are not decoration. **fakeredis never suspends**: its async socket answers out of an
    `asyncio.Queue` that already holds the reply, and awaiting a non-empty `Queue.get()` returns
    without ever reaching the scheduler. A `run_worker` whose iterations all hit ready replies
    would therefore spin without the test coroutine, the `wait_for` timer or even a
    `task.cancel()` being seen -- the suite would hang rather than fail. Against real Redis every
    one of these calls is a socket round trip and an idle `BLMOVE`/`BLPOP` blocks for
    `queue_block_sec`; those genuine semantics (woken early by a token, expiring on time) are
    pinned in `tests/test_queue.py`. What matters *here* is the number the worker computed.
    """

    def __init__(self, redis: Redis) -> None:
        super().__init__(redis)
        self.waits: list[float] = []
        self.heartbeats = 0
        self.failing_heartbeats = 0
        self._target = 0
        self._reached = asyncio.Event()

    async def heartbeat(self, ttl_sec: int) -> None:
        self.heartbeats += 1
        if 0 < self._target <= self.heartbeats:
            self._reached.set()
        if self.failing_heartbeats > 0:
            self.failing_heartbeats -= 1
            raise RedisConnectionError("connection reset by peer")
        await super().heartbeat(ttl_sec)

    async def wait_wake(self, timeout: float) -> None:  # noqa: ASYNC109 -- overrides the port
        self.waits.append(timeout)
        await _REAL_SLEEP(0)

    async def claim(self, block_sec: int) -> QueueItem | None:
        await _REAL_SLEEP(0)
        return await super().claim(block_sec)

    async def turned(self, iterations: int, patience_sec: float = SPIN_TIMEOUT_SEC) -> None:
        """Block until `heartbeat` has been called `iterations` times.

        One call per loop pass **plus** one per `HEARTBEAT_REFRESH_SEC` slice of a backoff, so
        this counts passes only on paths that never back off. The two supervisor tests, which do,
        synchronise on `backed_off()` instead.
        """
        if self.heartbeats >= iterations:
            return
        self._target = iterations
        self._reached.clear()
        await asyncio.wait_for(self._reached.wait(), patience_sec)


@pytest.fixture
def queue(fake_redis: Redis) -> RecordingQueue:
    return RecordingQueue(fake_redis)


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record every `asyncio.sleep` the worker performs, and serve none of them.

    The production backoffs are 600 s and "whatever Telegram said", so a test that actually slept
    one would not finish. The recorded list *is* the assertion: `[600]` proves legacy's
    `ON_ERROR_TIMEOUT` survived, `[7]` proves the server's own `retry_after` was honoured rather
    than a fixed sleep.

    **Autouse on purpose.** A regression that reaches a backoff the test did not expect -- delete
    the unset-channel guard and watch every parked iteration turn into a failed publish -- would
    otherwise hang the suite for ten minutes instead of failing it. With the patch always in
    place, `assert sleeps == []` is a fast, legible failure.
    """
    recorded: list[float] = []

    async def _record(delay: float) -> None:
        recorded.append(delay)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", _record)
    return recorded


async def backed_off(
    recorded: list[float],
    total: float,
    patience_sec: float = SPIN_TIMEOUT_SEC,
) -> None:
    """Block until the recorded sleeps add up to `total` -- i.e. one whole backoff has elapsed.

    The backoff is sliced so `vb:hb` cannot go stale while the worker waits, so "the supervisor
    backed off" is no longer a single recorded sleep to wait on. `sleeps` is served instantly by
    the autouse fixture, so this is a handful of event-loop turns rather than ten minutes.
    """
    deadline = asyncio.get_running_loop().time() + patience_sec
    while sum(recorded) < total:
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(f"only {sum(recorded)} s of backoff after {patience_sec} s")
        await _REAL_SLEEP(0)


async def make_settings(redis: Redis, **overrides: object) -> SettingsStore:
    """A loaded `SettingsStore` whose boot defaults are `overrides`."""
    store = SettingsStore(redis, RuntimeSettings(**overrides))
    await store.load()
    return store


async def seed(redis: Redis, *raws: str) -> None:
    """`LPUSH` each payload in turn, so the first argument ends up oldest (claimed first)."""
    for raw in raws:
        await redis.lpush(keys.queue_pending(), raw)


async def contents(redis: Redis, key: str) -> list[str]:
    return [str(raw) for raw in await redis.lrange(key, 0, -1)]


async def stop(task: asyncio.Task[None]) -> None:
    """Cancel `run_worker` and confirm it actually went down, rather than hanging the suite."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, SPIN_TIMEOUT_SEC)


def sent_photo(bot: MockedBot) -> SendPhoto:
    """Pop the newest request and narrow it to `SendPhoto` (`MockedBot` is a LIFO stack)."""
    request: TelegramMethod[Any] = bot.get_request()
    assert isinstance(request, SendPhoto)
    return request


def sent_message(bot: MockedBot) -> SendMessage:
    """Pop the newest request and narrow it to `SendMessage`."""
    request: TelegramMethod[Any] = bot.get_request()
    assert isinstance(request, SendMessage)
    return request


# ------------------------------------------------------------------------------------------
# Pacing: the interval is re-read every iteration (legacy bug #4)
# ------------------------------------------------------------------------------------------


async def test_the_interval_is_re_read_at_the_top_of_every_iteration(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
) -> None:
    """Legacy captured the interval as a bound coroutine argument; `/set_timeout` never landed."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, post_interval_sec=600)
    cfg = boot(queue_block_sec=UNCAPPED_BLOCK_SEC)
    await fake_redis.set(keys.queue_last_post_at(), frozen_clock.now)
    await seed(fake_redis, PAYLOAD_A)

    await _iteration(bot, queue, settings, cfg)
    await settings.set("post_interval_sec", 300)
    await _iteration(bot, queue, settings, cfg)

    assert queue.waits == [600.0, 300.0]
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]


async def test_lowering_the_interval_shortens_the_wait_already_in_progress(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
) -> None:
    """Pacing is `last_post_at + interval`, never a stored deadline (§6.3).

    A precomputed `next_post_at` would still be 600 s away after the change; this design turns the
    remaining 480 s into "publish now", which is the behaviour an admin lowering the interval
    expects.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, post_interval_sec=600)
    cfg = boot(queue_block_sec=UNCAPPED_BLOCK_SEC)
    await fake_redis.set(keys.queue_last_post_at(), frozen_clock.now)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(SendPhoto, ok=True)

    await _iteration(bot, queue, settings, cfg)  # waits the full 600
    frozen_clock.advance(120.0)
    await settings.set("post_interval_sec", 60)
    await _iteration(bot, queue, settings, cfg)  # 60 s elapsed 120 s ago -> publish now

    assert queue.waits == [600.0]
    assert sent_photo(bot).photo == "A"
    assert await contents(fake_redis, keys.queue_pending()) == []


async def test_the_wait_is_capped_by_queue_block_sec(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
) -> None:
    """`min(wait, block)` bounds staleness even if a wake token is ever missed."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, post_interval_sec=3600)
    await fake_redis.set(keys.queue_last_post_at(), frozen_clock.now)

    await _iteration(bot, queue, settings, boot(queue_block_sec=5))

    assert queue.waits == [5]


async def test_nothing_is_claimed_before_the_interval_has_elapsed(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
) -> None:
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, post_interval_sec=300)
    await fake_redis.set(keys.queue_last_post_at(), frozen_clock.now)
    await seed(fake_redis, PAYLOAD_A)

    await _iteration(bot, queue, settings, boot())

    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_processing()) == []


# ------------------------------------------------------------------------------------------
# The two guards: an unconfigured channel and /pause
# ------------------------------------------------------------------------------------------


async def test_an_unset_channel_parks_the_worker_and_keeps_the_memes(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """§14.10: an unconfigured deployment is quiet, not broken.

    Without this guard the worker would claim a meme, fail to post it to channel `0`, spam
    `TXT_NEED_ADMIN_RIGHTS` into the moderation chat and back off 600 s -- forever. Hence the
    `sleeps` assertion: parking must be free, not a backoff.
    """
    settings = await make_settings(fake_redis)
    await seed(fake_redis, PAYLOAD_A, PAYLOAD_B)

    await _iteration(bot, queue, settings, boot(queue_block_sec=5))

    assert settings.current.post_channel_id == 0
    assert queue.waits == [5]
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_B, PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert not bot.session.requests
    assert sleeps == []


async def test_a_configured_channel_releases_the_accumulated_memes(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
) -> None:
    """The other half of §14.10: `/set_post_channel` publishes what accumulated, oldest first."""
    settings = await make_settings(fake_redis)
    await seed(fake_redis, PAYLOAD_A, PAYLOAD_B)
    await _iteration(bot, queue, settings, boot())

    await settings.set("post_channel_id", CHANNEL)
    bot.add_result_for(SendPhoto, ok=True)
    await _iteration(bot, queue, settings, boot())

    request = sent_photo(bot)
    assert request.chat_id == CHANNEL
    assert request.photo == "A"
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_B]


async def test_pause_stops_claiming_and_leaves_the_queue_intact(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
) -> None:
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, queue_paused=True)
    await seed(fake_redis, PAYLOAD_A)

    await _iteration(bot, queue, settings, boot(queue_block_sec=5))

    assert queue.waits == [5]
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert not bot.session.requests


async def test_pause_does_not_lose_an_item_that_was_already_claimed(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """A pause arriving while a payload sits in `processing` must not strand it.

    `reclaim()` runs before the loop, so the orphan is back in `pending` before the first paused
    iteration parks -- and it is still there when the worker is cancelled.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, queue_paused=True)
    await fake_redis.lpush(keys.queue_processing(), PAYLOAD_A)

    task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
    try:
        await queue.turned(2)
    finally:
        await stop(task)

    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert not bot.session.requests
    assert sleeps == []


async def test_every_iteration_refreshes_the_heartbeat(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
) -> None:
    """`vb:hb` is what makes "the worker is alive" observable to the container healthcheck."""
    settings = await make_settings(fake_redis, queue_paused=True)

    await _iteration(bot, queue, settings, boot())

    stored = await fake_redis.get(keys.heartbeat())
    assert stored is not None
    assert float(stored) == frozen_clock.now
    assert await fake_redis.ttl(keys.heartbeat()) == HEARTBEAT_TTL_SEC


# ------------------------------------------------------------------------------------------
# The happy path, and the live channel (legacy bug #6)
# ------------------------------------------------------------------------------------------


async def test_a_published_meme_is_sent_to_the_live_channel_and_acked(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
    sleeps: list[float],
) -> None:
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    await queue.bump_attempts(QueueItem.decode(PAYLOAD_A))
    bot.add_result_for(SendPhoto, ok=True)

    await _iteration(bot, queue, settings, boot())

    request = sent_photo(bot)
    assert request.chat_id == CHANNEL
    assert request.photo == "A"
    assert request.disable_notification is True
    assert await contents(fake_redis, keys.queue_pending()) == []
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await queue.last_post_at() == frozen_clock.now
    assert await fake_redis.exists(keys.queue_attempts(CARD_A)) == 0
    assert queue.waits == []
    assert sleeps == []


async def test_a_channel_change_between_publishes_is_honoured(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    frozen_clock: FrozenClock,
) -> None:
    """Legacy hardcoded `SEND_POSTS_TO = "@Valejnick"` and never read the setting at all."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL, post_interval_sec=300)
    await seed(fake_redis, PAYLOAD_A, PAYLOAD_B)
    bot.add_result_for(SendPhoto, ok=True)
    bot.add_result_for(SendPhoto, ok=True)

    await _iteration(bot, queue, settings, boot())
    frozen_clock.advance(300.0)
    await settings.set("post_channel_id", NEW_CHANNEL)
    await _iteration(bot, queue, settings, boot())

    second = sent_photo(bot)
    first = sent_photo(bot)
    assert (first.chat_id, first.photo) == (CHANNEL, "A")
    assert (second.chat_id, second.photo) == (NEW_CHANNEL, "B")


# ------------------------------------------------------------------------------------------
# §6.4, branch by branch
# ------------------------------------------------------------------------------------------


async def test_retry_after_requeues_next_and_honours_the_servers_own_delay(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """Flood control is not the item's fault: no attempt is counted and it is retried *next*."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A, PAYLOAD_B)
    bot.add_result_for(SendPhoto, ok=False, error_code=429, description="Too Many", retry_after=7)

    await _iteration(bot, queue, settings, boot())

    assert sleeps == [7]
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_B, PAYLOAD_A]
    assert await fake_redis.exists(keys.queue_attempts(CARD_A)) == 0


@pytest.mark.parametrize("error_code", [403, 400])
async def test_a_rights_failure_requeues_next_and_asks_the_moderation_chat_for_rights(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
    error_code: int,
) -> None:
    """`TelegramForbiddenError` / `TelegramBadRequest`: a human is needed, the meme is innocent.

    The notice must carry the **live** channel, so the store is changed at runtime first and the
    assertion is against the new value -- a boot-time capture would still read `CHANNEL`.
    `MockedBot` is LIFO, hence the `SendMessage` result is queued first.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await settings.set("post_channel_id", NEW_CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(SendMessage, ok=True)
    bot.add_result_for(SendPhoto, ok=False, error_code=error_code, description="no rights")

    await _iteration(bot, queue, settings, boot())

    notice = sent_message(bot)
    assert notice.chat_id == MOD_CHAT
    assert notice.text == texts.TXT_NEED_ADMIN_RIGHTS.format(channel=NEW_CHANNEL)
    assert str(NEW_CHANNEL) in notice.text
    assert sleeps == BACKOFF_SLEEPS
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert await fake_redis.exists(keys.queue_attempts(CARD_A)) == 0


async def test_a_failing_rights_notice_does_not_kill_the_worker(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """The bot may not be in the moderation chat either. The requeue already happened."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(SendMessage, ok=False, error_code=403, description="kicked")
    bot.add_result_for(SendPhoto, ok=False, error_code=403, description="no rights")

    await _iteration(bot, queue, settings, boot())

    assert sleeps == BACKOFF_SLEEPS
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]


async def test_migrate_to_chat_requeues_first_then_self_heals_the_channel(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """The group became a supergroup. `settings.set` validates and writes, so it goes second."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(
        SendPhoto, ok=False, error_code=400, description="migrated", migrate_to_chat_id=NEW_CHANNEL
    )

    await _iteration(bot, queue, settings, boot())

    assert settings.current.post_channel_id == NEW_CHANNEL
    assert await fake_redis.hget(keys.settings_hash(), "post_channel_id") == str(NEW_CHANNEL)
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await fake_redis.exists(keys.queue_attempts(CARD_A)) == 0
    assert sleeps == []


async def test_the_self_healed_channel_is_used_by_the_next_publish(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
) -> None:
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(SendPhoto, ok=True)
    bot.add_result_for(
        SendPhoto, ok=False, error_code=400, description="migrated", migrate_to_chat_id=NEW_CHANNEL
    )

    await _iteration(bot, queue, settings, boot())
    await _iteration(bot, queue, settings, boot())

    republished = sent_photo(bot)
    assert republished.chat_id == NEW_CHANNEL
    assert republished.photo == "A"
    assert await contents(fake_redis, keys.queue_pending()) == []


async def test_a_generic_failure_goes_to_the_back_of_the_line(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """One poisoned meme must not block the channel: the *next* claim is the other item."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A, PAYLOAD_B)
    bot.add_result_for(SendPhoto, ok=True)
    bot.add_result_for(SendPhoto, ok=False, error_code=500, description="internal")

    await _iteration(bot, queue, settings, boot())
    await _iteration(bot, queue, settings, boot())

    assert sent_photo(bot).photo == "B"
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await fake_redis.get(keys.queue_attempts(CARD_A)) == "1"
    assert await fake_redis.exists(keys.queue_attempts(CARD_B)) == 0
    assert sleeps == BACKOFF_SLEEPS


async def test_five_generic_failures_dead_letter_the_item(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`queue_max_attempts` is the only counter in the worker, and only this branch feeds it."""
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    cfg = boot(queue_max_attempts=5)
    await seed(fake_redis, PAYLOAD_A)

    with caplog.at_level(logging.ERROR, logger="valejnik_bot.publishing.worker"):
        for attempt in range(1, 6):
            bot.add_result_for(SendPhoto, ok=False, error_code=500, description="internal")
            await _iteration(bot, queue, settings, cfg)
            assert await fake_redis.get(keys.queue_attempts(CARD_A)) == (
                str(attempt) if attempt < 5 else None
            )

    assert await contents(fake_redis, keys.queue_dead()) == [PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_pending()) == []
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert sleeps == BACKOFF_SLEEPS * 5
    assert "dead-lettering" in caplog.text
    # The traceback must survive the `await bump_attempts` that precedes the log call.
    assert all(record.exc_info is not None for record in caplog.records)


async def test_cancellation_mid_send_returns_the_item_and_re_raises(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown while `sendPhoto` is in flight: requeue in the handler, then let it through.

    `MockedSession` never suspends, so the cancellation is injected at the one place a real
    session would be waiting on the socket. `run_worker` re-raises it in turn -- that is the
    loop's only exit -- so the item is safe whichever side the cancellation lands on.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)

    async def cancelled(*args: object, **kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(bot.session, "make_request", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await _iteration(bot, queue, settings, boot())

    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await fake_redis.exists(keys.queue_attempts(CARD_A)) == 0


# ------------------------------------------------------------------------------------------
# The supervisor (§6.3.1, blocker B5)
# ------------------------------------------------------------------------------------------


async def test_run_worker_reclaims_orphans_at_boot(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One worker, one process: anything in `processing` at boot is abandoned (§6.6)."""
    settings = await make_settings(fake_redis, queue_paused=True)
    await fake_redis.lpush(keys.queue_processing(), PAYLOAD_B, PAYLOAD_A)

    with caplog.at_level(logging.WARNING, logger="valejnik_bot.publishing.worker"):
        task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
        try:
            await queue.turned(1)
        finally:
            await stop(task)

    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A, PAYLOAD_B]
    assert "reclaimed 2" in caplog.text


async def test_a_redis_blip_does_not_kill_the_publisher(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Blocker B5. The draft that let this escape stopped publishing silently and forever."""
    settings = await make_settings(fake_redis, queue_paused=True)
    queue.failing_heartbeats = 1

    with caplog.at_level(logging.ERROR, logger="valejnik_bot.publishing.worker"):
        task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
        try:
            await backed_off(sleeps, 600)
            await queue.turned(len(BACKOFF_SLEEPS) + 3)
            still_running = not task.done()
        finally:
            await stop(task)

    assert still_running
    assert queue.waits  # the iterations after the blip did real work
    assert sleeps == BACKOFF_SLEEPS
    assert "worker iteration failed" in caplog.text


async def test_a_corrupt_payload_does_not_kill_the_publisher(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`QueueItem.decode` raises inside `claim`, i.e. outside the per-item `try`.

    The payload is already parked in `processing` when it blows up, so nothing is lost; what is
    on trial is that the loop keeps turning afterwards.

    The last two assertions pin what `PublishQueue.claim`'s docstring now says out loud: the
    supervisor **logs and backs off, it does not dead-letter**, so the undecodable payload stays
    in `processing` and `reclaim()` feeds it back to `pending` on the next boot. That trap is
    unreachable in v1 -- `lua/vote.lua` is the only writer of `vb:q:pending` -- and this test is
    what stops the code and the docstring drifting apart again.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, "garbage")

    with caplog.at_level(logging.ERROR, logger="valejnik_bot.publishing.worker"):
        task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
        try:
            await backed_off(sleeps, 600)
            still_running = not task.done()
        finally:
            await stop(task)

    assert still_running
    assert sleeps == BACKOFF_SLEEPS
    assert "worker iteration failed" in caplog.text
    assert await contents(fake_redis, keys.queue_dead()) == []
    assert await contents(fake_redis, keys.queue_processing()) == ["garbage"]
    assert await PublishQueue(fake_redis).reclaim() == 1
    assert await contents(fake_redis, keys.queue_pending()) == ["garbage"]


async def test_run_worker_exits_only_by_cancellation(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
) -> None:
    settings = await make_settings(fake_redis, queue_paused=True)

    task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
    await queue.turned(2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()


async def test_a_failing_reclaim_at_boot_costs_a_backoff_not_the_publisher(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Blocker B5 again, one round trip earlier: `reclaim()` is inside the supervised `try`.

    Regression: with the reclaim ahead of the `while`, a Redis blip on that single call killed
    the publisher task permanently and silently -- `run_worker` returned an exception nobody
    awaits until `@dp.shutdown()`, and nothing ever recreates the task. That is exactly the
    failure the supervisor exists to prevent, arriving through the one call it did not cover.
    """
    settings = await make_settings(fake_redis, queue_paused=True)
    failures = {"left": 1}
    real_reclaim = queue.reclaim

    async def flaky_reclaim() -> int:
        if failures["left"]:
            failures["left"] -= 1
            raise RedisConnectionError("connection reset by peer")
        return await real_reclaim()

    queue.reclaim = flaky_reclaim  # type: ignore[method-assign]
    await fake_redis.lpush(keys.queue_processing(), PAYLOAD_A)

    with caplog.at_level(logging.ERROR, logger="valejnik_bot.publishing.worker"):
        task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
        try:
            await backed_off(sleeps, 600)
            await queue.turned(len(BACKOFF_SLEEPS) + 1)
            still_running = not task.done()
        finally:
            await stop(task)

    assert still_running
    assert "worker iteration failed" in caplog.text
    # The retry succeeded, so crash recovery still happened -- it was only postponed.
    assert await contents(fake_redis, keys.queue_processing()) == []
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]


async def test_a_failing_requeue_during_shutdown_still_lets_the_cancellation_out(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown mid-send while Redis is *also* going away.

    Regression: the cancel branch's `requeue_next` raised, that exception replaced the
    `CancelledError`, and `run_worker`'s blanket `except Exception` swallowed it -- logging
    "worker iteration failed" and sleeping ten minutes on a task that was neither done nor
    cancelled. `@dp.shutdown()` then blocked on `await task` until the container was SIGKILLed.
    The item is expendable here (`reclaim()` picks it up next boot); the cancellation is not.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)

    async def cancelled(*args: object, **kwargs: object) -> None:
        raise asyncio.CancelledError

    async def broken_requeue(item: QueueItem) -> None:
        raise RedisConnectionError("connection reset by peer")

    monkeypatch.setattr(bot.session, "make_request", cancelled)
    monkeypatch.setattr(queue, "requeue_next", broken_requeue)

    with pytest.raises(asyncio.CancelledError):
        await _iteration(bot, queue, settings, boot())

    # The requeue never happened, which is the deliberate trade: the payload is still parked in
    # `processing` and the next `reclaim()` returns it. Nothing is lost, and shutdown proceeds.
    assert await contents(fake_redis, keys.queue_processing()) == [PAYLOAD_A]


async def test_the_supervisor_re_raises_rather_than_backing_off_while_being_cancelled(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Belt and braces for the same shutdown hazard, one level up.

    Whatever converts a cancellation into an ordinary exception, `run_worker` must not turn it
    into a ten-minute nap: `@dp.shutdown()` is waiting on this task.
    """
    settings = await make_settings(fake_redis, queue_paused=True)

    async def swallow_and_raise(timeout: float) -> None:  # noqa: ASYNC109 -- overrides the port
        try:
            await _REAL_SLEEP(3600)
        except asyncio.CancelledError:
            raise RedisConnectionError("connection reset by peer") from None

    monkeypatch.setattr(queue, "wait_wake", swallow_and_raise)

    task = asyncio.create_task(run_worker(bot, queue, settings, boot()))
    await queue.turned(1)
    await _REAL_SLEEP(0)
    task.cancel()

    with pytest.raises(RedisConnectionError):
        await asyncio.wait_for(task, timeout=SPIN_TIMEOUT_SEC)


async def test_the_heartbeat_is_refreshed_while_the_worker_backs_off(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
) -> None:
    """`vb:hb` must stay fresh across a 600 s backoff, or the healthcheck lies about a healthy bot.

    Regression: `HEARTBEAT_TTL_SEC` is 30 and `queue_error_backoff_sec` is 600, and the beat was
    only issued at the top of an iteration. A bot that merely lacked posting rights on the
    channel therefore reported `unhealthy` for ~95% of every cycle, forever -- verified against
    live `redis:8-alpine`: TTL 29 at t+1 s, key gone at t+30 s, worker still alive throughout.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(SendMessage, ok=True)
    bot.add_result_for(SendPhoto, ok=False, error_code=403, description="no rights")
    beats_before = queue.heartbeats

    await _iteration(bot, queue, settings, boot())

    assert sleeps == BACKOFF_SLEEPS
    # One beat opening the iteration, then one per slice of the backoff.
    assert queue.heartbeats - beats_before == 1 + len(BACKOFF_SLEEPS)
    assert await fake_redis.ttl(keys.heartbeat()) == HEARTBEAT_TTL_SEC
    assert HEARTBEAT_REFRESH_SEC * 2 <= HEARTBEAT_TTL_SEC


async def test_a_failing_beat_does_not_escalate_a_backoff(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    queue: RecordingQueue,
    boot: BootFactory,
    sleeps: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keepalive beat is observability: if Redis is gone, the key goes stale and that is right.

    Letting it raise would restart the very backoff it reports on, and inside the supervisor's
    own backoff it would escape `run_worker` altogether.
    """
    settings = await make_settings(fake_redis, post_channel_id=CHANNEL)
    await seed(fake_redis, PAYLOAD_A)
    bot.add_result_for(SendMessage, ok=True)
    bot.add_result_for(SendPhoto, ok=False, error_code=403, description="no rights")

    beats = {"n": 0}
    real_heartbeat = queue.heartbeat

    async def flaky_heartbeat(ttl_sec: int) -> None:
        """Opens the iteration normally, then fails every keepalive beat of the backoff."""
        beats["n"] += 1
        if beats["n"] == 1:
            await real_heartbeat(ttl_sec)
            return
        raise RedisConnectionError("connection reset by peer")

    monkeypatch.setattr(queue, "heartbeat", flaky_heartbeat)

    await _iteration(bot, queue, settings, boot())

    assert beats["n"] == 1 + len(BACKOFF_SLEEPS)
    assert sleeps == BACKOFF_SLEEPS
    assert await contents(fake_redis, keys.queue_pending()) == [PAYLOAD_A]
