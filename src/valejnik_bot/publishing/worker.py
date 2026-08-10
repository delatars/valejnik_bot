"""The single long-lived task that moves approved memes from `vb:q:pending` into the channel.

This module is the second half of the fix for legacy bug #3 (an approved meme popped from an
in-process `asyncio.Queue` and deleted from Redis *before* the send, so any API error destroyed
it silently) and the whole of the fix for bug #4 (`/set_timeout` mutated a dict the worker had
already captured as a bound coroutine argument, so it was a no-op).

Three structural properties carry those fixes, and none of them is a matter of taste.

**No interval parameter exists.** `run_worker` takes exactly the four arguments of §3.15. The
interval is re-read from `settings.current` -- a plain attribute read, zero round trips -- at the
top of *every* iteration, and pacing is `last_post_at + interval`, never a precomputed
`next_post_at`. Storing the last post time rather than a deadline is what makes lowering
`/set_timeout` shorten the wait that is *already in progress*. The wait itself is
`wait_wake` (`BLPOP vb:q:wake`), not `asyncio.sleep`, so `/set_timeout`, `/pause`, `/resume` and
`/skip` land within milliseconds instead of after the current sleep drains. `boot.queue_block_sec`
caps every wait, so even a lost wake token costs at most five seconds of staleness.

**The loop body is a separate coroutine under a blanket supervisor** (§6.3.1, blocker B5). An
earlier draft ran `last_post_at()`, `wait_wake()` and `claim()` outside the `try`. All three are
Redis round trips, and `QueueItem.decode` can raise on a corrupt payload, so a Redis restart, a
failover or one bad string raised straight out of `run_worker`. Nothing awaits that task until
`@dp.shutdown()`, so the exception would sit inside the task object and **publishing would stop
silently and permanently while the bot went on answering messages** -- a failure indistinguishable
from an empty queue, and strictly worse than the bug this module exists to close. `run_worker` is
therefore a supervisor whose only exit is `CancelledError`; the `except Exception` below is the
one place in `src/` where a blind catch is correct. **`reclaim()` is inside that guard too**: it
is one more Redis round trip, and running it ahead of the `while` (as an earlier draft did) meant
a single connection blip at boot killed the publisher for the life of the process -- exactly the
failure the supervisor exists to prevent. The `heartbeat` at the top of each iteration makes the
guarantee observable: the container healthcheck reads `vb:hb`, so a worker stuck in a crash-loop
turns the container unhealthy instead of looking healthy forever.

**Every wait keeps the heartbeat alive.** The healthcheck of §9.2 fails a container whose `vb:hb`
*timestamp* is more than 60 s old, while `queue_error_backoff_sec` is 600 s, so a bare
`asyncio.sleep(backoff)` made a worker that was backing off exactly as designed -- an unset
posting right, say -- look wedged for 95% of every cycle. `_sleep_alive` therefore slices every
wait into `HEARTBEAT_REFRESH_SEC` pieces and re-beats between them; only a worker that is *not*
running its loop at all goes stale, which is what the probe is for.

**Every failure branch requeues** (§6.4). Nothing but `ack` and `dead_letter` destroys a payload:

| condition | action | attempts |
|---|---|---|
| success | `ack` | reset |
| `TelegramRetryAfter` | `requeue_next`, sleep `retry_after` | untouched -- not an item defect |
| `TelegramMigrateToChat` | `requeue_next`, **then** `set("post_channel_id", ...)` | untouched |
| `TelegramForbiddenError` / `TelegramBadRequest` | `requeue_next`, notify, back off | untouched |
| anything else | `requeue_last`, or `dead_letter` at `queue_max_attempts` | incremented |
| `asyncio.CancelledError` | `requeue_next`, then **re-raise** | untouched |

`requeue_last` for the generic branch is deliberate: a poisoned meme goes to the back of the line
so it cannot block every meme behind it. The migrate branch requeues *before* calling
`settings.set`, because `set` validates and writes to Redis and can itself raise; ordering it
second means the item is already safe when it does.

Finally, the worker refuses to claim anything at all while `post_channel_id` is falsy (§14.10). The
default is `0`; without that guard an unconfigured deployment would claim a meme, fail to post it,
spam the moderation chat and back off ten minutes, forever. With it, approved memes simply
accumulate in `pending` and publish as soon as an admin runs `/set_post_channel`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Final

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)

from valejnik_bot import texts

if TYPE_CHECKING:
    from aiogram import Bot

    from valejnik_bot.common.config import BootSettings
    from valejnik_bot.common.settings_store import SettingsStore
    from valejnik_bot.publishing.queue import PublishQueue

log: Final[logging.Logger] = logging.getLogger(__name__)

#: TTL of `vb:hb`, the liveness key the container healthcheck reads (§4, §9.2). Six times the
#: default `queue_block_sec`, so an idle worker refreshes it long before it can go stale.
HEARTBEAT_TTL_SEC: Final[int] = 30

#: How often `_sleep_alive` re-beats while the worker is deliberately waiting. Half the TTL, and
#: well inside the 60 s staleness window the §9.2 healthcheck applies to the stored timestamp.
HEARTBEAT_REFRESH_SEC: Final[float] = HEARTBEAT_TTL_SEC / 2


async def _sleep_alive(queue: PublishQueue, delay: float) -> None:
    """`asyncio.sleep(delay)`, re-beating `vb:hb` every `HEARTBEAT_REFRESH_SEC` on the way.

    Used for every wait longer than one round trip. Without it a 600 s backoff outlives the
    30 s heartbeat by 20x and the container reports `unhealthy` while the worker is doing
    precisely what §6.4 tells it to do.

    A failed beat is swallowed rather than escalated: the beat is *observability*, and turning a
    deliberate wait into an exception would restart the very backoff it is reporting on. If Redis
    is what is broken, the key goes stale on its own and the healthcheck says so -- which is the
    correct answer. `CancelledError` is a `BaseException` and is therefore not suppressed here,
    so shutdown still cuts straight through the wait.
    """
    remaining = delay
    while remaining > 0:
        chunk = min(remaining, HEARTBEAT_REFRESH_SEC)
        await asyncio.sleep(chunk)
        remaining -= chunk
        with contextlib.suppress(Exception):
            await queue.heartbeat(HEARTBEAT_TTL_SEC)


async def run_worker(
    bot: Bot,
    queue: PublishQueue,
    settings: SettingsStore,
    boot: BootSettings,
) -> None:
    """Supervise `_iteration` forever; return only by being cancelled.

    Created in `@dp.startup()` and cancelled in `@dp.shutdown()`. The one-shot `reclaim()` on the
    first pass is crash recovery: there is exactly one worker in exactly one process, so anything
    still sitting in `vb:q:processing` at boot is by definition abandoned (§6.6). It runs *inside*
    the supervised `try` -- it is a Redis round trip like any other, and a boot-time blip must
    cost a backoff rather than the publisher.
    """
    reclaimed = False
    while True:
        try:
            if not reclaimed:
                orphaned = await queue.reclaim()
                reclaimed = True
                if orphaned:
                    log.warning("reclaimed %d abandoned payload(s) from processing", orphaned)
            await _iteration(bot, queue, settings, boot)
        except asyncio.CancelledError:
            raise  # the ONLY way out of this loop
        except Exception:
            # Supervisor, deliberate (§6.3.1): a Redis blip, a failover or one corrupt payload
            # must cost a backoff, never the publisher.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                # Belt and braces. We are being shut down and something below converted the
                # cancellation into an ordinary exception; swallowing it here would leave
                # `@dp.shutdown()` waiting out a full backoff on a task that is neither done
                # nor cancelled, and the container would be SIGKILLed instead of stopping.
                raise
            log.exception("worker iteration failed")
            await _sleep_alive(queue, boot.queue_error_backoff_sec)


async def _iteration(
    bot: Bot,
    queue: PublishQueue,
    settings: SettingsStore,
    boot: BootSettings,
) -> None:
    """One pass: re-read the settings, pace, claim, publish, classify the outcome.

    Split out of `run_worker` so that *every* Redis call it makes -- including the pacing reads
    and the claim -- sits under the supervisor's guard. See the module docstring.
    """
    cfg = settings.current  # 0 round trips
    await queue.heartbeat(HEARTBEAT_TTL_SEC)

    if cfg.queue_paused or not cfg.post_channel_id:
        await queue.wait_wake(boot.queue_block_sec)
        return

    wait = await queue.last_post_at() + cfg.post_interval_sec - time.time()
    if wait > 0:
        await queue.wait_wake(min(wait, boot.queue_block_sec))
        return

    item = await queue.claim(boot.queue_block_sec)
    if item is None:
        return

    try:
        await bot.send_photo(cfg.post_channel_id, item.file_id, disable_notification=True)
    except TelegramRetryAfter as exc:
        # Flood control. Honour the server's own number and put the item back at the front of
        # the line; never a fixed sleep, and never a drop.
        log.warning("flood control: retrying %s in %d s", item.card, exc.retry_after)
        await queue.requeue_next(item)
        await _sleep_alive(queue, exc.retry_after)
    except TelegramMigrateToChat as exc:
        # The channel became a supergroup. Requeue FIRST: `set` validates and writes and may
        # raise, and the item must already be safe if it does.
        log.warning("channel migrated to %d, self-healing", exc.migrate_to_chat_id)
        await queue.requeue_next(item)
        await settings.set("post_channel_id", exc.migrate_to_chat_id)
    except (TelegramForbiddenError, TelegramBadRequest):
        # Removed from the channel, or the channel id is wrong. Not the item's fault, so the
        # attempt counter is untouched and it is retried next -- after a long backoff, because
        # this needs a human.
        log.warning("cannot post to %s, asking for rights", cfg.post_channel_id)
        await queue.requeue_next(item)
        with contextlib.suppress(TelegramAPIError):  # the notice must not kill the worker
            await bot.send_message(
                item.card.chat_id,
                texts.TXT_NEED_ADMIN_RIGHTS.format(channel=cfg.post_channel_id),
            )
        await _sleep_alive(queue, boot.queue_error_backoff_sec)
    except asyncio.CancelledError:
        # Shutdown mid-send. The item goes back before the exception continues on its way, so
        # even a `SIGKILL` a moment later leaves it in `processing` for the next `reclaim()`.
        #
        # The requeue is a Redis round trip and Redis may be exactly what is going away: if it
        # raised here it would *replace* the `CancelledError` -- the supervisor above would then
        # log it, back off, and `@dp.shutdown()` would block on a task that is neither done nor
        # cancelled until the container is killed. Losing the requeue costs one payload that
        # `reclaim()` picks up on the next boot; losing the cancellation costs the shutdown.
        with contextlib.suppress(Exception):
            await queue.requeue_next(item)
        raise
    except Exception:
        # Unclassified: the item itself is the suspect, so it is the only branch that counts
        # attempts, and it goes to the *back* of the line rather than the front.
        attempts = await queue.bump_attempts(item)
        if attempts >= boot.queue_max_attempts:
            log.exception("publish failed %d times, dead-lettering %s", attempts, item.card)
            await queue.dead_letter(item)
        else:
            log.exception("publish failed (attempt %d), requeueing %s last", attempts, item.card)
            await queue.requeue_last(item)
        await _sleep_alive(queue, boot.queue_error_backoff_sec)
    else:
        await queue.ack(item, time.time())
        log.info("published %s to %s", item.card, cfg.post_channel_id)
