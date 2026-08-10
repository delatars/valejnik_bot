"""U8 -- the two rate limiters, the four live filters and the callback-answer middleware.

Four separate contracts are pinned here, and three of them are behaviour changes made on
purpose, each closing a named legacy defect.

1. **`Throttle` scopes on `user_id` alone.** Legacy keyed on `(chat_id, user_id)`, so a
   throttled user only had to move to another chat to get a fresh window. `allow` has no
   `chat_id` parameter at all -- asserted structurally below, so the scope cannot be widened
   back by accident.
2. **A denied attempt does not extend the window.** Legacy rewrote `called_at` on *every*
   attempt including the rejected ones, so a user who kept hammering the bot pushed their own
   deadline forward forever. `SET NX` refuses the write outright, so the TTL only ever counts
   down; the test measures it with `PTTL` across a real pause.
3. **`InModerationChat` reads the live snapshot on every call.** The filter is registered on a
   `Dispatcher` **once**; then `moderate_chat_id` changes through `SettingsStore.set` and the
   *same* handler, with no re-registration, starts matching a different chat. A magic filter
   (`F.chat.id == settings.current.moderate_chat_id`) would capture the integer at import and
   silently ignore the change -- that is why it is banned by §2.2.
4. **The middleware answers, and the handler never does** (§0 B6). A handler that calls
   `cq.answer()` in addition to the middleware sends **two** `answerCallbackQuery` requests;
   under `MockedBot` the second pops an empty deque. That failure mode is reproduced here on
   purpose so the contract has a test, not just a comment.

`AdminCooldown` is the `/admin` lockout half of §7.5: `TTL // 60`, `None` when absent.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import re
from typing import TYPE_CHECKING, Any, Final

import pytest
from aiogram import Dispatcher, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from aiogram.utils.callback_answer import CallbackAnswer, CallbackAnswerMiddleware

from valejnik_bot.common import keys
from valejnik_bot.common.filters import (
    InModerationChat,
    IsAuthedAdmin,
    IsPrivate,
    NotModerationChat,
)
from valejnik_bot.common.middlewares import setup_middlewares
from valejnik_bot.common.models import ADMIN_AUTHED_STATE, ADMIN_PASSWORD_STATE
from valejnik_bot.common.ratelimit import AdminCooldown, Throttle
from valejnik_bot.common.settings_store import SettingsStore

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import BootFactory
    from tests.mocked_bot import MockedBot

USER_ID: Final[int] = 777000123
OTHER_USER_ID: Final[int] = 777000999
MOD_CHAT_ID: Final[int] = -1001234567890
OTHER_CHAT_ID: Final[int] = -1009876543210
DATE: Final[dt.datetime] = dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=dt.UTC)

#: Long enough that `PTTL` is unambiguous, short enough to stay a plain integer of seconds.
WINDOW_SEC: Final[int] = 60
#: A pause the event loop is guaranteed to outlast, so `PTTL` provably moved.
PAUSE_SEC: Final[float] = 0.05


def make_message(chat_id: int, chat_type: str = "supergroup") -> Message:
    """A minimal `Message` -- only `chat` and `from_user` are ever read by these filters."""
    return Message(
        message_id=4242,
        date=DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=USER_ID, is_bot=False, first_name="Vasya"),
    )


def make_callback_query() -> CallbackQuery:
    """A callback query on a card message, used only to exercise the middleware."""
    return CallbackQuery(
        id="cb-1",
        from_user=User(id=USER_ID, is_bot=False, first_name="Vasya"),
        chat_instance="chat-instance",
        data="v:0",
        message=make_message(MOD_CHAT_ID),
    )


def pop_answer(bot: MockedBot) -> AnswerCallbackQuery:
    """Pop the newest request off `MockedBot`'s LIFO stack and narrow it to the answer.

    `get_request` is annotated `TelegramMethod[TelegramType]` with the type variable in the
    return position only, so mypy cannot solve it at the call site; the `object` binding plus
    the `isinstance` narrowing is what keeps `--strict` happy without a `cast`.
    """
    request: object = bot.get_request()
    assert isinstance(request, AnswerCallbackQuery)
    return request


@pytest.fixture
def counted(fake_redis: Redis, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the name of every Redis command issued through `fake_redis`.

    `execute_command` is the single funnel every redis-py command goes through, so a command
    absent from this list was never sent. Same shape as `tests/test_settings_store.py`.
    """
    calls: list[str] = []
    original = fake_redis.execute_command

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(str(args[0]))
        return original(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "execute_command", spy)
    return calls


# --------------------------------------------------------------------------------------------
# Throttle
# --------------------------------------------------------------------------------------------


async def test_first_call_is_allowed_and_the_second_is_not(fake_redis: Redis) -> None:
    throttle = Throttle(fake_redis)

    assert await throttle.allow(USER_ID, WINDOW_SEC) is True
    assert await throttle.allow(USER_ID, WINDOW_SEC) is False


async def test_the_acquired_window_carries_the_requested_ttl(fake_redis: Redis) -> None:
    throttle = Throttle(fake_redis)

    await throttle.allow(USER_ID, WINDOW_SEC)

    assert await fake_redis.ttl(keys.throttle(USER_ID)) == WINDOW_SEC
    assert await fake_redis.get(keys.throttle(USER_ID)) == "1"


async def test_a_denied_attempt_leaves_the_ttl_intact(fake_redis: Redis) -> None:
    """The whole point of `SET NX`: the window drains no matter how hard it is hammered."""
    throttle = Throttle(fake_redis)
    assert await throttle.allow(USER_ID, WINDOW_SEC) is True

    assert await fake_redis.ttl(keys.throttle(USER_ID)) == WINDOW_SEC
    for _ in range(10):
        assert await throttle.allow(USER_ID, WINDOW_SEC) is False
    assert await fake_redis.ttl(keys.throttle(USER_ID)) == WINDOW_SEC


async def test_a_denied_attempt_never_extends_the_window(fake_redis: Redis) -> None:
    """Legacy refreshed `called_at` on every attempt; a spammer could never get through.

    Measured with `PTTL` rather than `TTL`: the second reading must be *strictly smaller*, so
    a refresh -- which would put it back at the full window -- fails the assertion.
    """
    throttle = Throttle(fake_redis)
    assert await throttle.allow(USER_ID, WINDOW_SEC) is True
    before = await fake_redis.pttl(keys.throttle(USER_ID))

    await asyncio.sleep(PAUSE_SEC)
    assert await throttle.allow(USER_ID, WINDOW_SEC) is False
    after = await fake_redis.pttl(keys.throttle(USER_ID))

    assert after < before
    assert after <= WINDOW_SEC * 1000


async def test_the_window_drains_and_the_user_is_allowed_again(fake_redis: Redis) -> None:
    """Shortening the TTL out of band stands in for waiting out a real 60 s window."""
    throttle = Throttle(fake_redis)
    assert await throttle.allow(USER_ID, WINDOW_SEC) is True

    await fake_redis.pexpire(keys.throttle(USER_ID), 10)
    await asyncio.sleep(PAUSE_SEC)

    assert await fake_redis.exists(keys.throttle(USER_ID)) == 0
    assert await throttle.allow(USER_ID, WINDOW_SEC) is True


async def test_a_zero_window_always_allows_and_issues_no_command(
    fake_redis: Redis,
    counted: list[str],
) -> None:
    """`/set_throttle 0` disables throttling; it must not cost a round trip per photo."""
    throttle = Throttle(fake_redis)
    counted.clear()

    for _ in range(50):
        assert await throttle.allow(USER_ID, 0) is True

    assert counted == []
    assert await fake_redis.exists(keys.throttle(USER_ID)) == 0


async def test_a_negative_window_is_treated_as_disabled(
    fake_redis: Redis,
    counted: list[str],
) -> None:
    """`SET ... EX 0` is a server-side `ResponseError`; a bad window must not raise per photo."""
    throttle = Throttle(fake_redis)
    counted.clear()

    assert await throttle.allow(USER_ID, -1) is True

    assert counted == []


async def test_one_allowed_call_issues_exactly_one_command(
    fake_redis: Redis,
    counted: list[str],
) -> None:
    """§4.1 budgets the throttle check at one round trip."""
    throttle = Throttle(fake_redis)
    counted.clear()

    await throttle.allow(USER_ID, WINDOW_SEC)

    assert counted == ["SET"]


async def test_throttling_one_user_does_not_throttle_another(fake_redis: Redis) -> None:
    throttle = Throttle(fake_redis)

    assert await throttle.allow(USER_ID, WINDOW_SEC) is True
    assert await throttle.allow(OTHER_USER_ID, WINDOW_SEC) is True
    assert await throttle.allow(USER_ID, WINDOW_SEC) is False
    assert await throttle.allow(OTHER_USER_ID, WINDOW_SEC) is False


def test_allow_cannot_be_scoped_to_a_chat() -> None:
    """Structural proof of §1.3.5: there is no chat in the signature to key on."""
    parameters = list(inspect.signature(Throttle.allow).parameters)

    assert parameters == ["self", "user_id", "window_sec"]


async def test_the_throttle_key_is_the_one_keys_builds(fake_redis: Redis) -> None:
    """No module outside `common/keys.py` may build a key; this pins that the limiter obeys."""
    throttle = Throttle(fake_redis)

    await throttle.allow(USER_ID, WINDOW_SEC)

    assert [str(key) for key in await fake_redis.keys("*")] == [keys.throttle(USER_ID)]


# --------------------------------------------------------------------------------------------
# AdminCooldown
# --------------------------------------------------------------------------------------------


async def test_remaining_minutes_is_none_when_the_key_is_absent(fake_redis: Redis) -> None:
    cooldown = AdminCooldown(fake_redis, 3600)

    assert await cooldown.remaining_minutes(USER_ID) is None


async def test_arming_renders_the_full_hour(fake_redis: Redis) -> None:
    """§7.5: `remaining` shows `60` right after arming and counts down to `0`."""
    cooldown = AdminCooldown(fake_redis, 3600)

    await cooldown.arm(USER_ID)

    assert await cooldown.remaining_minutes(USER_ID) == 60
    assert await fake_redis.ttl(keys.admin_cooldown(USER_ID)) == 3600
    assert await fake_redis.get(keys.admin_cooldown(USER_ID)) == "1"


@pytest.mark.parametrize(
    ("ttl_sec", "expected"),
    [(3600, 60), (3599, 59), (125, 2), (119, 1), (60, 1), (59, 0), (1, 0)],
)
async def test_remaining_minutes_is_ttl_floor_divided_by_sixty(
    fake_redis: Redis,
    ttl_sec: int,
    expected: int,
) -> None:
    cooldown = AdminCooldown(fake_redis, ttl_sec)

    await cooldown.arm(USER_ID)

    assert await cooldown.remaining_minutes(USER_ID) == expected


async def test_remaining_minutes_issues_exactly_one_ttl(
    fake_redis: Redis,
    counted: list[str],
) -> None:
    cooldown = AdminCooldown(fake_redis, 3600)
    await cooldown.arm(USER_ID)
    counted.clear()

    await cooldown.remaining_minutes(USER_ID)

    assert counted == ["TTL"]


async def test_a_key_without_an_expiry_reports_no_cooldown(fake_redis: Redis) -> None:
    """`TTL` answers `-1` for an eternal key; treating that as live would lock a user out."""
    cooldown = AdminCooldown(fake_redis, 3600)
    await fake_redis.set(keys.admin_cooldown(USER_ID), "1")

    assert await fake_redis.ttl(keys.admin_cooldown(USER_ID)) == -1
    assert await cooldown.remaining_minutes(USER_ID) is None


async def test_re_arming_does_not_restart_the_cooldown(fake_redis: Redis) -> None:
    """`NX` again: poking `/admin` during a lockout must not extend it."""
    cooldown = AdminCooldown(fake_redis, 3600)
    await cooldown.arm(USER_ID)
    before = await fake_redis.pttl(keys.admin_cooldown(USER_ID))

    await asyncio.sleep(PAUSE_SEC)
    await cooldown.arm(USER_ID)
    after = await fake_redis.pttl(keys.admin_cooldown(USER_ID))

    assert after < before


async def test_arming_one_user_does_not_lock_out_another(fake_redis: Redis) -> None:
    cooldown = AdminCooldown(fake_redis, 3600)

    await cooldown.arm(USER_ID)

    assert await cooldown.remaining_minutes(USER_ID) == 60
    assert await cooldown.remaining_minutes(OTHER_USER_ID) is None


async def test_the_cooldown_lives_under_the_declared_key_shape(fake_redis: Redis) -> None:
    """Legacy bug #2 was two Redis types on one key; every key here matches exactly one shape."""
    throttle = Throttle(fake_redis)
    cooldown = AdminCooldown(fake_redis, 3600)
    await throttle.allow(USER_ID, WINDOW_SEC)
    await cooldown.arm(USER_ID)

    live = sorted(str(key) for key in await fake_redis.keys("*"))
    assert live == [keys.admin_cooldown(USER_ID), keys.throttle(USER_ID)]
    for key in live:
        declared = [
            redis_type for pattern, redis_type in keys.KEY_TYPES.items() if re.search(pattern, key)
        ]
        assert len(declared) == 1, f"{key!r} matched {len(declared)} declared shapes"
        assert str(await fake_redis.type(key)) == declared[0]


# --------------------------------------------------------------------------------------------
# filters -- called directly
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chat_type", "expected"),
    [("private", True), ("group", False), ("supergroup", False), ("channel", False)],
)
async def test_is_private_matches_only_a_private_chat(chat_type: str, expected: bool) -> None:
    assert await IsPrivate()(make_message(USER_ID, chat_type)) is expected


async def test_in_moderation_chat_compares_ids_only(settings: SettingsStore) -> None:
    await settings.set("moderate_chat_id", MOD_CHAT_ID)

    assert await InModerationChat()(make_message(MOD_CHAT_ID), settings) is True
    assert await InModerationChat()(make_message(OTHER_CHAT_ID), settings) is False


@pytest.mark.parametrize("chat_type", ["group", "supergroup", "private", "channel"])
async def test_in_moderation_chat_ignores_the_chat_type(
    settings: SettingsStore,
    chat_type: str,
) -> None:
    """Legacy defect N1: the group path filtered on `ChatType.GROUP` and died on the upgrade."""
    await settings.set("moderate_chat_id", MOD_CHAT_ID)

    assert await InModerationChat()(make_message(MOD_CHAT_ID, chat_type), settings) is True


async def test_the_unconfigured_moderation_chat_matches_nothing(
    settings: SettingsStore,
) -> None:
    """The default `moderate_chat_id` is `0`, which is not a real chat id (§14)."""
    assert settings.current.moderate_chat_id == 0

    assert await InModerationChat()(make_message(MOD_CHAT_ID), settings) is False
    assert await NotModerationChat()(make_message(MOD_CHAT_ID), settings) is True


@pytest.mark.parametrize("chat_id", [MOD_CHAT_ID, OTHER_CHAT_ID, USER_ID, 0])
async def test_the_two_chat_filters_partition_every_chat(
    settings: SettingsStore,
    chat_id: int,
) -> None:
    await settings.set("moderate_chat_id", MOD_CHAT_ID)
    message = make_message(chat_id)

    inside = await InModerationChat()(message, settings)
    outside = await NotModerationChat()(message, settings)

    assert inside is not outside


async def test_the_chat_filters_read_the_snapshot_without_touching_redis(
    settings: SettingsStore,
    counted: list[str],
) -> None:
    """The live read is free: `SettingsStore.current` is an attribute, not a round trip."""
    await settings.set("moderate_chat_id", MOD_CHAT_ID)
    counted.clear()

    for _ in range(50):
        await InModerationChat()(make_message(MOD_CHAT_ID), settings)
        await NotModerationChat()(make_message(OTHER_CHAT_ID), settings)

    assert counted == []


@pytest.mark.parametrize(
    ("raw_state", "expected"),
    [
        (ADMIN_AUTHED_STATE, True),
        (ADMIN_PASSWORD_STATE, False),
        (None, False),
        ("Admin:something-else", False),
        ("", False),
    ],
)
async def test_is_authed_admin_compares_the_raw_state(
    raw_state: str | None,
    expected: bool,
) -> None:
    assert await IsAuthedAdmin()(make_message(USER_ID, "private"), raw_state) is expected


async def test_is_authed_admin_defaults_to_not_authed_without_an_fsm_context() -> None:
    """`raw_state` is only published when the FSM middleware resolved a context."""
    assert await IsAuthedAdmin()(make_message(USER_ID, "private")) is False


def test_no_filter_freezes_a_setting_at_import_time() -> None:
    """A settings-aware filter must take `settings` per call, never capture it at build time."""
    for filter_type in (InModerationChat, NotModerationChat):
        assert "settings" in inspect.signature(filter_type.__call__).parameters
        # no constructor of its own, and no instance state: there is nowhere to cache a value
        assert filter_type.__init__ is object.__init__
        assert vars(filter_type()) == {}


# --------------------------------------------------------------------------------------------
# filters -- through a real Dispatcher, with the settings changing underneath
# --------------------------------------------------------------------------------------------


@pytest.fixture
def moderation_dispatcher(settings: SettingsStore) -> tuple[Dispatcher, list[int]]:
    """One `Dispatcher`, one handler, registered exactly once and never touched again."""
    seen: list[int] = []
    router = Router()

    @router.message(InModerationChat())
    async def _in_moderation(message: Message) -> str:
        seen.append(message.chat.id)
        return "moderation"

    dispatcher = Dispatcher(settings=settings)
    dispatcher.include_router(router)
    return dispatcher, seen


async def test_a_runtime_moderate_chat_change_takes_effect_with_no_re_registration(
    bot: MockedBot,
    settings: SettingsStore,
    moderation_dispatcher: tuple[Dispatcher, list[int]],
) -> None:
    """U8's acceptance criterion, and the reason `F.chat.id == ...` is banned by §2.2."""
    dispatcher, seen = moderation_dispatcher
    update = Update(update_id=1, message=make_message(MOD_CHAT_ID))

    assert await dispatcher.feed_update(bot, update) is UNHANDLED
    assert seen == []

    await settings.set("moderate_chat_id", MOD_CHAT_ID)

    assert await dispatcher.feed_update(bot, update) == "moderation"
    assert seen == [MOD_CHAT_ID]

    await settings.set("moderate_chat_id", OTHER_CHAT_ID)

    assert await dispatcher.feed_update(bot, update) is UNHANDLED
    assert seen == [MOD_CHAT_ID]


async def test_the_change_survives_a_reload_from_redis(
    bot: MockedBot,
    fake_redis: Redis,
    boot: BootFactory,
    moderation_dispatcher: tuple[Dispatcher, list[int]],
    settings: SettingsStore,
) -> None:
    """A second process writing `vb:cfg` is picked up by `load()`, with the same handler."""
    dispatcher, seen = moderation_dispatcher
    other = SettingsStore(fake_redis, boot().defaults)
    await other.load()
    await other.set("moderate_chat_id", MOD_CHAT_ID)

    await settings.load()

    update = Update(update_id=1, message=make_message(MOD_CHAT_ID))
    assert await dispatcher.feed_update(bot, update) == "moderation"
    assert seen == [MOD_CHAT_ID]


# --------------------------------------------------------------------------------------------
# middlewares
# --------------------------------------------------------------------------------------------


def test_setup_middlewares_attaches_one_inner_callback_answer_middleware() -> None:
    dispatcher = Dispatcher()

    setup_middlewares(dispatcher)

    inner = list(dispatcher.callback_query.middleware)
    assert len(inner) == 1
    assert isinstance(inner[0], CallbackAnswerMiddleware)
    # outer would answer updates that no handler ever claimed
    assert list(dispatcher.callback_query.outer_middleware) == []
    assert list(dispatcher.message.middleware) == []


async def test_the_middleware_sends_the_text_the_handler_assigned(bot: MockedBot) -> None:
    """The §0 B6 contract: the handler assigns `.text`, the middleware makes the single call."""
    dispatcher = Dispatcher()
    setup_middlewares(dispatcher)
    router = Router()

    @router.callback_query()
    async def _vote(query: CallbackQuery, callback_answer: CallbackAnswer) -> str:
        callback_answer.text = "counted"
        return "voted"

    dispatcher.include_router(router)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    result = await dispatcher.feed_update(
        bot,
        Update(update_id=1, callback_query=make_callback_query()),
    )

    assert result == "voted"
    assert pop_answer(bot).text == "counted"
    assert len(bot.session.requests) == 0


async def test_a_silent_handler_is_still_answered(bot: MockedBot) -> None:
    """Without the answer the client keeps spinning on the button forever."""
    dispatcher = Dispatcher()
    setup_middlewares(dispatcher)
    router = Router()

    @router.callback_query()
    async def _quiet(query: CallbackQuery) -> str:
        return "done"

    dispatcher.include_router(router)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, Update(update_id=1, callback_query=make_callback_query()))

    assert pop_answer(bot).text is None


async def test_a_raising_handler_is_still_answered(bot: MockedBot) -> None:
    """The answer lives in a `finally`, so a crash does not leave the spinner turning."""
    dispatcher = Dispatcher()
    setup_middlewares(dispatcher)
    router = Router()

    @router.callback_query()
    async def _boom(query: CallbackQuery) -> str:
        raise RuntimeError("handler exploded")

    dispatcher.include_router(router)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    update = Update(update_id=1, callback_query=make_callback_query())
    with pytest.raises(RuntimeError, match="handler exploded"):
        await dispatcher.feed_update(bot, update)

    assert pop_answer(bot).text is None


async def test_an_unmatched_callback_query_is_not_answered(bot: MockedBot) -> None:
    """An inner middleware never runs for an update no handler claimed -- no wasted API call."""
    dispatcher = Dispatcher()
    setup_middlewares(dispatcher)
    dispatcher.include_router(Router())

    result = await dispatcher.feed_update(
        bot,
        Update(update_id=1, callback_query=make_callback_query()),
    )

    assert result is UNHANDLED
    assert len(bot.session.requests) == 0


async def test_a_handler_that_answers_directly_sends_two_requests(bot: MockedBot) -> None:
    """§0 B6, reproduced. This is why no handler in `src/` may call `cq.answer()`.

    The middleware cannot observe a direct answer, so its `finally` fires a second, empty
    `answerCallbackQuery`. `MockedBot`'s response deque is exact, so the second request pops an
    empty deque -- which is precisely how a stray `cq.answer()` announces itself in CI.
    """
    dispatcher = Dispatcher()
    setup_middlewares(dispatcher)
    router = Router()

    @router.callback_query()
    async def _double(query: CallbackQuery) -> str:
        await query.answer("direct")
        return "voted"

    dispatcher.include_router(router)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    update = Update(update_id=1, callback_query=make_callback_query())
    with pytest.raises(IndexError, match="pop from an empty deque"):
        await dispatcher.feed_update(bot, update)

    assert len(bot.session.requests) == 2


async def test_the_middleware_leaves_message_updates_alone(bot: MockedBot) -> None:
    """`CallbackAnswerMiddleware` short-circuits on anything that is not a `CallbackQuery`."""
    dispatcher = Dispatcher()
    setup_middlewares(dispatcher)
    router = Router()

    @router.message()
    async def _echo(message: Message) -> str:
        return "echoed"

    dispatcher.include_router(router)

    result = await dispatcher.feed_update(
        bot,
        Update(update_id=1, message=make_message(USER_ID, "private")),
    )

    assert result == "echoed"
    assert len(bot.session.requests) == 0
