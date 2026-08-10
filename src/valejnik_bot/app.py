"""The composition root: the one module allowed to import more than one slice.

Everything the process needs is constructed here, once, in dependency order, and handed to the
things that need it. No slice reaches for a global, no module builds a `Redis` of its own and no
service imports a sibling slice -- the two cross-slice edges travel as the `common.ports`
Protocols, injected below (`moderation` satisfies `ModerationPort`, `queue` satisfies
`QueuePort`). `tests/test_architecture.py` fails the build if that ever stops being true, and it
also fails the build if anything except `__main__.py` and `tests/conftest.py` imports this module.

### Router order is load-bearing (spec 0/B4)

`moderation, admin, submission, fallback`, and **`admin` MUST precede `submission`**. The
`Admin.password` state ends in a catch-all "non-text message" branch, while the submission photo
handler deliberately carries no `StateFilter` so an authenticated admin can still send memes
(legacy defect N4). With `submission` first, a photo sent while the bot is waiting for the admin
password would be swallowed as a submission and `TXT_PASSWORD_WRONG_TYPE` would be unreachable --
legacy defect N2, reopened by the very rewrite that claims to close it. With `admin` first the
behaviour is right in every state: in `Admin.password` the admin router claims every message; in
`Admin.authed` it holds only `Command` filters, so a photo falls through to `submission` and an
unmatched private message falls through to `fallback`.

### One event loop, deliberately

`Dispatcher.run_polling` is a **synchronous** method that creates its own loop
(`asyncio.run`, or `asyncio.Runner(loop_factory=uvloop.new_event_loop)` when uvloop is
installed). The startup sequence, however, has to `await redis.ping()` and `await
settings.load()` *before* polling begins, and a `redis.asyncio` connection opened on one loop
cannot be used from another -- its `StreamReader` captures the loop that created it. So this
module owns the loop instead: `run()` selects the same loop factory `run_polling` would have
selected and awaits `dp.start_polling(...)` inside it. `start_polling` is what installs the
SIGTERM/SIGINT handlers and what closes the bot session on the way out, so nothing about the
shutdown contract of spec 10.5 changes. See the note in `run()`.

### Lifecycle

`@dp.startup()` reclaims orphans and starts the publisher task; `@dp.shutdown()` cancels it,
flushes the redraw coalescer and closes Redis. `start_polling` builds its `workflow_data` dict
once, *before* `emit_startup`, and passes that same snapshot to `emit_shutdown`, so a key written
during startup is not a shutdown handler parameter -- the shutdown handler takes `dispatcher` and
reads the task off it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from typing import TYPE_CHECKING, Final

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramConflictError
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from pydantic import ValidationError

from valejnik_bot.admin.auth import AdminAuth
from valejnik_bot.admin.router import router as admin_router
from valejnik_bot.common.config import BootSettings
from valejnik_bot.common.logging import setup_logging
from valejnik_bot.common.middlewares import setup_middlewares
from valejnik_bot.common.ratelimit import AdminCooldown, Throttle
from valejnik_bot.common.redis_client import close_redis, make_redis
from valejnik_bot.common.settings_store import SettingsStore
from valejnik_bot.moderation.redraw import RedrawService
from valejnik_bot.moderation.repo import CardRepo
from valejnik_bot.moderation.router import router as moderation_router
from valejnik_bot.moderation.service import ModerationService
from valejnik_bot.publishing.queue import PublishQueue
from valejnik_bot.publishing.worker import run_worker
from valejnik_bot.submission.fallback import fallback_router
from valejnik_bot.submission.router import router as submission_router

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from aiogram.types import ErrorEvent
    from redis.asyncio import Redis

log: Final[logging.Logger] = logging.getLogger(__name__)

#: Prefix of every aiogram FSM key (spec 4). `with_destiny=True` is mandatory: with the default
#: `False` any future non-default destiny raises `ValueError`.
FSM_PREFIX: Final[str] = "vb:fsm"

#: `state_ttl`/`data_ttl` for `RedisStorage`, one week. Also mandatory: `set_state(key, None)`
#: deletes only the `state` key and the `data` key survives, so without a TTL every user who ever
#: typed `/admin` leaves a permanent key behind -- legacy defect N9 in a new keyspace.
FSM_TTL_SEC: Final[int] = 604800

#: Name of the publisher task, both in `dispatcher[...]` and in `asyncio` introspection.
WORKER_TASK_KEY: Final[str] = "worker_task"

#: Exit status for an unusable `BootSettings`. The only `sys.exit` in the program.
EXIT_BAD_CONFIG: Final[int] = 1

#: Connections held by things that are not update handlers: the publisher parked in `BLMOVE`,
#: the redraw pump and the FSM storage's own traffic. `_update_concurrency` keeps this many
#: connections out of the update handlers' reach.
POOL_HEADROOM: Final[int] = 8

#: Floor for `tasks_concurrency_limit`, so a deliberately tiny pool still handles updates
#: concurrently rather than serialising the whole bot.
MIN_UPDATE_CONCURRENCY: Final[int] = 4


def _update_concurrency(max_connections: int) -> int:
    """How many updates aiogram may handle at once, given the size of the Redis pool."""
    return max(MIN_UPDATE_CONCURRENCY, max_connections - POOL_HEADROOM)


async def build_dispatcher(
    *,
    bot: Bot,
    redis: Redis,
    boot: BootSettings,
) -> tuple[Bot, Dispatcher]:
    """Assemble the whole application over `bot` and `redis`; steps 4-12 of spec 10.4.

    Returns `(bot, dp)` -- the bot unchanged, so a caller has a single expression for the pair.
    Every fallible piece of construction happens here rather than in `@dp.startup()`, because
    `emit_startup` is awaited *before* `start_polling`'s `try:` and an exception there skips
    `emit_shutdown` entirely.

    Note on repeated calls: `Router.parent_router` is write-once, so including the four
    module-level router singletons a second time raises `RuntimeError: Router is already
    attached`. In production this function runs exactly once. `tests/conftest.py`'s
    `make_dispatcher` detaches them around each build; that is a test concern and is not
    smuggled into the production path.
    """
    # Step 4. Fail fast, with the connection error rather than aiogram's first mysterious hang.
    await redis.ping()

    storage = RedisStorage(
        redis=redis,
        key_builder=DefaultKeyBuilder(
            prefix=FSM_PREFIX,
            with_bot_id=True,
            with_destiny=True,
        ),
        state_ttl=FSM_TTL_SEC,
        data_ttl=FSM_TTL_SEC,
    )

    settings = SettingsStore(redis, boot.defaults)
    await settings.load()

    repo = CardRepo(redis, boot.ticket_ttl_open_sec, boot.ticket_ttl_closed_sec)
    queue = PublishQueue(redis)
    redraw = RedrawService(bot, boot.redraw_min_interval_sec)
    moderation = ModerationService(bot, repo, redraw, settings)
    throttle = Throttle(redis)
    cooldown = AdminCooldown(redis, boot.admin_cooldown_sec)
    auth = AdminAuth(redis, boot.admin_password, cooldown, boot.admin_max_attempts)

    # The keyword names here ARE the dependency-injection contract: aiogram resolves handler
    # parameters by name, so renaming one is a `TypeError` on the first matching update rather
    # than an import error at startup. `settings` is declared by `common/filters.py`,
    # `moderation` by `moderation/router.py` and `submission/router.py` (one object, two
    # annotations -- that is what the port is for), `throttle` by `submission/router.py`, and
    # `auth`/`queue` by `admin/router.py`. `redis`, `redraw` and `boot` are seeded for the
    # lifecycle hooks and for tests; no handler declares them.
    dp = Dispatcher(
        storage=storage,
        settings=settings,
        moderation=moderation,
        throttle=throttle,
        auth=auth,
        queue=queue,
        redraw=redraw,
        redis=redis,
        boot=boot,
    )

    setup_middlewares(dp)
    dp.include_routers(moderation_router, admin_router, submission_router, fallback_router)
    _register_error_handler(dp)
    _register_lifecycle(
        dp,
        bot=bot,
        boot=boot,
        redis=redis,
        settings=settings,
        queue=queue,
        redraw=redraw,
    )
    return bot, dp


def _register_error_handler(dp: Dispatcher) -> None:
    """Install the global `dp.errors` handler (spec 10.3).

    Legacy had none at all and every unhandled exception vanished into aiogram's default
    logging. Returning `True` marks the update handled, which stops aiogram from re-raising it
    out of the update task.
    """

    @dp.errors()
    async def on_error(event: ErrorEvent) -> bool:
        # `exc_info=event.exception` rather than `log.exception(...)`: the traceback is
        # identical and the level is the same ERROR, but ruff `LOG004` (selected) rejects an
        # `.exception()` call outside an `except` block, and naming the exception explicitly
        # does not depend on aiogram still calling us from inside its own handler.
        update_id = event.update.update_id
        if isinstance(event.exception, TelegramConflictError):
            # A second poller is running against the same token. Nothing here can fix it and
            # the two processes will fight forever, so it gets the loudest level we have.
            log.critical(
                "conflicting poller detected while handling update %s",
                update_id,
                exc_info=event.exception,
            )
        else:
            log.error(
                "unhandled error while handling update %s",
                update_id,
                exc_info=event.exception,
            )
        return True


def _register_lifecycle(
    dp: Dispatcher,
    *,
    bot: Bot,
    boot: BootSettings,
    redis: Redis,
    settings: SettingsStore,
    queue: PublishQueue,
    redraw: RedrawService,
) -> None:
    """Install `@dp.startup()` and `@dp.shutdown()` (spec 10.4 step 12, spec 10.5 step 3)."""

    @dp.startup()
    async def on_startup(dispatcher: Dispatcher) -> None:
        # Crash recovery. There is exactly one worker in exactly one process, so anything left
        # in `vb:q:processing` is by definition abandoned. `run_worker` reclaims again on its
        # first pass; doing it here as well is idempotent (the second call finds nothing) and
        # buys a count in the log *before* polling starts, which is when an operator looks.
        orphaned = await queue.reclaim()
        if orphaned:
            log.warning("reclaimed %d abandoned payload(s) from processing", orphaned)

        # The handle is stored, never dropped: a dangling task is legacy bug #12 and ruff
        # `RUF006` fails CI on it. `@dp.shutdown()` reads it back off the dispatcher.
        dispatcher[WORKER_TASK_KEY] = asyncio.create_task(
            run_worker(bot, queue, settings, boot),
            name=WORKER_TASK_KEY,
        )

    @dp.shutdown()
    async def on_shutdown(dispatcher: Dispatcher) -> None:
        # `start_polling` snapshots `workflow_data` before `emit_startup`, so `worker_task` is
        # NOT available as a parameter here however it was written -- it has to be read off the
        # dispatcher (verified from the 3.30.0 source and by execution).
        task = dispatcher.get(WORKER_TASK_KEY)
        try:
            if isinstance(task, asyncio.Task):
                task.cancel()
                try:
                    # The worker's own `except asyncio.CancelledError` requeues whatever it had
                    # claimed before letting the cancellation through, so no meme is lost here.
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    # The task may have *stored* an exception (it died before this handler ran)
                    # or raised one on its way out. Either way it is already dead and there is
                    # nothing left to stop, so it is logged and shutdown carries on: letting it
                    # out of `emit_shutdown` would skip both releases below and end the process
                    # on a traceback instead of a clean stop.
                    log.exception("publisher task ended badly")
        finally:
            # Order is spec 10.5 step 3: the worker first (it may still be requeuing), then the
            # redraw coalescer's own tasks, and only then the client both of them talk to. The
            # `finally` pair is what makes steps b and c unconditional.
            try:
                await redraw.close()
            finally:
                await close_redis(redis)

    # `Dispatcher.__init__` registers `self.fsm.close` as a shutdown handler before anything
    # else can be registered, and `RedisStorage.close()` is `redis.aclose(...)` on the *shared*
    # client (spec 4: one client for the whole process). Left in registration order it would
    # therefore disconnect the pool out from under the worker's cancellation requeue -- the
    # requeue would still succeed, because redis-py reconnects on next use, but it would tear
    # down whatever `BLMOVE` was in flight and cost a spurious ERROR from the worker's
    # supervisor on every clean stop. `EventObserver.handlers` is a public list triggered in
    # order, so rotating the one just appended to the front restores spec 10.5's a-b-c.
    dp.shutdown.handlers.insert(0, dp.shutdown.handlers.pop())


def _load_boot() -> BootSettings:
    """Read `BootSettings` from the environment, or exit 1 naming the offending fields.

    The only `sys.exit` in the program (spec 3.4). Without it an unset `VALEJNIK_BOT_TOKEN`
    surfaces as aiogram's `TokenValidationError` from deep inside `Bot.__init__`, and an unset
    `VALEJNIK_ADMIN_PASSWORD` would make the admin ladder satisfiable by an empty candidate.
    """
    try:
        return BootSettings()
    except ValidationError as error:
        fields = ", ".join(
            ".".join(str(part) for part in item["loc"]) or "<root>" for item in error.errors()
        )
        sys.stderr.write(f"valejnik-bot: invalid configuration; check VALEJNIK_* for: {fields}\n")
        sys.exit(EXIT_BAD_CONFIG)


async def _amain(boot: BootSettings) -> None:
    """Build everything on the running loop and poll until a signal stops us."""
    redis = make_redis(boot.redis_url, boot.redis_max_connections)
    # parse_mode=None on purpose (spec 8.3): the attribution caption interpolates a display name
    # controlled by a third party, and with markup off an injection through it is impossible
    # without escaping at every join.
    bot = Bot(
        token=boot.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=None),
    )
    try:
        _, dp = await build_dispatcher(bot=bot, redis=redis, boot=boot)
    except Exception:
        # `@dp.shutdown()` cannot have run, so release what was built by hand and let the
        # traceback out. Nothing else in the process owns these two.
        await close_redis(redis)
        await bot.session.close()
        raise

    # `handle_signals=True` and `close_bot_session=True` are the defaults and are left alone:
    # `start_polling` installs `loop.add_signal_handler` for SIGTERM/SIGINT and closes the bot
    # session in its `finally`, which is exactly steps 0 and 4 of spec 10.5.
    #
    # `tasks_concurrency_limit` is NOT left at its default. aiogram creates one task per update
    # and `getUpdates` returns up to 100 per batch, so an unbounded default lets a post-restart
    # backlog demand more Redis connections at once than the pool holds. The pool now waits
    # rather than raising (`common/redis_client.py`), and this cap keeps the queue in front of
    # it short: every in-flight handler can hold a connection and still leave headroom for the
    # publisher (parked in `BLMOVE`), the redraw pump and the FSM storage.
    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types(),
        tasks_concurrency_limit=_update_concurrency(boot.redis_max_connections),
    )


def run() -> None:
    """`python -m valejnik_bot` / the `valejnik-bot` console script. No arguments, ever.

    The loop-factory dance mirrors `Dispatcher.run_polling` exactly -- uvloop when it is
    installed (it is not, on Windows), stdlib otherwise -- because this module has to own the
    loop rather than let `run_polling` create one. See the module docstring for why.
    `run_polling` also suppresses `KeyboardInterrupt`; so does this.
    """
    boot = _load_boot()
    setup_logging(boot.log_level)
    with contextlib.suppress(KeyboardInterrupt):
        _run_on_best_loop(_amain(boot))


def _run_on_best_loop(main: Coroutine[None, None, None]) -> None:
    """Run `main` to completion under uvloop when available, stdlib asyncio otherwise."""
    try:
        import uvloop  # noqa: PLC0415
    except ImportError:
        asyncio.run(main)
    else:
        # Never `uvloop.install()`: it is deprecated as of Python 3.12 and raises a
        # DeprecationWarning, which CI turns into an error.
        with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
            runner.run(main)
