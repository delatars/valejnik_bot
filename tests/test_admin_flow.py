"""U14 -- the admin router, driven through a real `Dispatcher` over `fakeredis`.

This is the first file in the plan where a `Dispatcher` exists, so it carries the assertions
that need one and that earlier units had to hand over:

* **the command<->handler bijection** (§12 U14) -- every `MENU` command is registered, and
  every registered command except `/admin` and `/settings` is in `MENU`. That is the machine
  check behind legacy bug #5, where `/settings` advertised two commands that existed nowhere;
* **the §7.5 registration order**, which is law because several handlers can match the same
  update and aiogram takes the first;
* the four rows `tests/test_auth.py` (U11) could not assert without a dispatcher: `/admin`
  during the cooldown, `/admin` while already authed, a photo in `Admin.password` (legacy
  defect N2), and the fourth failure clearing the FSM state.

The dispatcher here includes **only** `admin.router`, not `app.build_dispatcher` (U15, a level
later). Everything asserted below is a property of this router, its filters and its DI keys, so
nothing needs the composition root; U15's own gate re-checks the assembled application.

The queue is a **real** `PublishQueue` over `fakeredis`, subclassed only to count `wake()`
calls, so `/queue` and `/skip` are asserted against genuine Redis list state rather than a
hand-written double that could agree with a wrong implementation.

`MockedBot` is a LIFO stack (§11.1): the only handler here that makes two API calls is a
`probe_chat` setter (`get_chat` then `send_message`), so its results are registered in reverse.
"""

from __future__ import annotations

import datetime
import itertools
from typing import TYPE_CHECKING, Any, Final

import pytest
from aiogram import Dispatcher
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.filters import Command, StateFilter
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import DefaultKeyBuilder, StorageKey
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import GetChat, SendMessage
from aiogram.types import Chat, Message, PhotoSize, Update, User

from tests.conftest import TEST_ADMIN_PASSWORD
from valejnik_bot import texts
from valejnik_bot.admin import router as router_module
from valejnik_bot.admin.auth import AdminAuth
from valejnik_bot.admin.menu import render_menu
from valejnik_bot.admin.registry import MENU, ActionSpec, SettingSpec
from valejnik_bot.admin.router import (
    ADMIN_COMMAND,
    EXIT_COMMAND,
    QUEUE_PAUSED_SETTING,
    SETTINGS_COMMAND,
    build_router,
    router,
)
from valejnik_bot.common import keys
from valejnik_bot.common.models import (
    ADMIN_AUTHED_STATE,
    ADMIN_PASSWORD_STATE,
    QUEUE_FIELD_SEP,
    RuntimeSettings,
)
from valejnik_bot.common.ratelimit import AdminCooldown
from valejnik_bot.publishing.queue import PublishQueue

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import BootFactory, FrozenClock
    from tests.mocked_bot import MockedBot
    from valejnik_bot.common.settings_store import SettingsStore

#: A private chat has `chat.id == from_user.id`.
CHAT_ID: Final[int] = 555
USER_ID: Final[int] = 555
#: `MockedBot`'s token is `42:TEST`.
BOT_ID: Final[int] = 42
GROUP_CHAT_ID: Final[int] = -1002222222222
POST_CHANNEL: Final[int] = -1001234567890

STORAGE_KEY: Final[StorageKey] = StorageKey(bot_id=BOT_ID, chat_id=CHAT_ID, user_id=USER_ID)

_UPDATE_IDS = itertools.count(1)
_MESSAGE_IDS = itertools.count(1000)

#: The §7.5 table, as the callback names `_build_router` is expected to register, in order.
EXPECTED_REGISTRATION_ORDER: Final[tuple[str, ...]] = (
    "cmd_admin",
    "cmd_exit",
    "cmd_settings",
    "cmd_set_post_channel",
    "cmd_set_moderate_channel",
    "cmd_set_timeout",
    "cmd_set_threshold",
    "cmd_set_throttle",
    "cmd_queue",
    "cmd_skip",
    "cmd_pause",
    "cmd_resume",
    "password_text",
    "password_wrong_type",
)


class SpyQueue(PublishQueue):
    """A real `PublishQueue` that also counts `wake()` -- §6.5's "every admin write wakes"."""

    def __init__(self, redis: Redis) -> None:
        super().__init__(redis)
        self.wakes = 0

    async def wake(self) -> None:
        self.wakes += 1
        await super().wake()


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def queue(fake_redis: Redis) -> SpyQueue:
    return SpyQueue(fake_redis)


@pytest.fixture
def auth(fake_redis: Redis, boot: BootFactory) -> AdminAuth:
    settings = boot()
    return AdminAuth(
        fake_redis,
        settings.admin_password,
        AdminCooldown(fake_redis, settings.admin_cooldown_sec),
        settings.admin_max_attempts,
    )


@pytest.fixture
def storage(fake_redis: Redis) -> RedisStorage:
    """The §4 storage, key builder and TTLs, so FSM keys look exactly like production's."""
    return RedisStorage(
        redis=fake_redis,
        key_builder=DefaultKeyBuilder(prefix="vb:fsm", with_bot_id=True, with_destiny=True),
        state_ttl=604800,
        data_ttl=604800,
    )


@pytest.fixture
def dp(
    *,
    storage: RedisStorage,
    settings: SettingsStore,
    auth: AdminAuth,
    queue: SpyQueue,
) -> Dispatcher:
    """The DI keys `app.build_dispatcher` must seed for this router: settings, auth, queue.

    A **fresh** router: `Router.parent_router` is write-once, so including the exported
    singleton in a second `Dispatcher` raises `RuntimeError: Router is already attached`.
    `test_the_exported_router_is_what_the_factory_builds` ties the two together.
    """
    dispatcher = Dispatcher(storage=storage, settings=settings, auth=auth, queue=queue)
    dispatcher.include_router(build_router())
    return dispatcher


# --------------------------------------------------------------------------- helpers


def private_message(text: str | None = None, *, photo: bool = False) -> Message:
    return Message(
        message_id=next(_MESSAGE_IDS),
        date=datetime.datetime.now(tz=datetime.UTC),
        chat=Chat(id=CHAT_ID, type="private"),
        from_user=User(id=USER_ID, is_bot=False, first_name="Vasya"),
        text=text,
        photo=[PhotoSize(file_id="AgAC", file_unique_id="uniq", width=90, height=90)]
        if photo
        else None,
    )


def group_message(text: str) -> Message:
    return Message(
        message_id=next(_MESSAGE_IDS),
        date=datetime.datetime.now(tz=datetime.UTC),
        chat=Chat(id=GROUP_CHAT_ID, type="supergroup"),
        from_user=User(id=USER_ID, is_bot=False, first_name="Vasya"),
        text=text,
    )


async def talk(dp: Dispatcher, bot: MockedBot, message: Message) -> SendMessage:
    """Feed one update that is expected to answer with exactly one message."""
    bot.add_result_for(SendMessage, ok=True, result=message)
    await dp.feed_update(bot, Update(update_id=next(_UPDATE_IDS), message=message))
    request: object = bot.get_request()
    assert isinstance(request, SendMessage)
    assert not bot.session.requests, "handler made more API calls than expected"
    return request


async def say(dp: Dispatcher, bot: MockedBot, message: Message) -> str:
    """`talk`, reduced to the text that reached Telegram."""
    return (await talk(dp, bot, message)).text


async def ignored(dp: Dispatcher, bot: MockedBot, message: Message) -> None:
    """Feed one update that no handler in this router may claim."""
    result = await dp.feed_update(bot, Update(update_id=next(_UPDATE_IDS), message=message))
    assert result is UNHANDLED
    assert not bot.session.requests


async def authenticate(dp: Dispatcher, bot: MockedBot, storage: RedisStorage) -> None:
    """Walk the real ladder: `/admin`, then the password. Leaves the FSM in `Admin.authed`."""
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    assert await storage.get_state(STORAGE_KEY) == ADMIN_PASSWORD_STATE
    assert await say(dp, bot, private_message(TEST_ADMIN_PASSWORD)) == texts.TXT_PASSWORD_OK
    assert await storage.get_state(STORAGE_KEY) == ADMIN_AUTHED_STATE


def registered_commands(dispatcher: Dispatcher) -> set[str]:
    """Walk `chain_tail` -> handlers -> `FilterObject.callback` -> `Command.commands`."""
    found: set[str] = set()
    for chained in dispatcher.chain_tail:
        for handler in chained.message.handlers:
            for filter_object in handler.filters or ():
                callback = filter_object.callback
                if isinstance(callback, Command):
                    found.update(str(command) for command in callback.commands)
    return found


def menu_commands() -> set[str]:
    return {entry.command for entry in MENU}


def _state_name(state: object) -> str:
    """`StateFilter.states` holds `State` objects and the bare `"*"` wildcard."""
    if isinstance(state, State):
        return state.state or ""
    return str(state)


# --------------------------------------------------------------------------- bijection


def test_every_menu_command_is_registered_on_the_dispatcher(*, dp: Dispatcher) -> None:
    """Legacy bug #5: `/settings` advertised `/set_post_channel` and `/set_moderate_channel`,
    and neither was registered anywhere. A menu line without a handler must be a test failure.
    """
    assert menu_commands() <= registered_commands(dp)


def test_every_registered_command_appears_in_the_menu(*, dp: Dispatcher) -> None:
    """The other direction: a command an admin can type but the menu never mentions.

    `/admin` and `/settings` are the two deliberate exemptions -- the way in and the menu
    itself -- and they are exempted by name, so a third undocumented command still fails.
    """
    assert registered_commands(dp) - {ADMIN_COMMAND, SETTINGS_COMMAND} == menu_commands()


def test_the_menu_and_the_handlers_come_from_the_same_tuple() -> None:
    """The rendered `/settings` body mentions exactly the commands that were registered."""
    body = render_menu(MENU)
    for entry in MENU:
        assert f"/{entry.command}" in body
    assert len(menu_commands()) == len(MENU), "two MENU entries share a command"


def test_handlers_are_generated_not_hand_written() -> None:
    """Every `SettingSpec` handler is a closure produced by one factory (§12 U14).

    Five distinct function objects, all with the same code object: hand-writing one would give
    it a code object of its own and fail here.
    """
    specs = [entry for entry in MENU if isinstance(entry, SettingSpec)]
    handlers = [router_module.make_setting_handler(spec) for spec in specs]
    assert len({id(handler) for handler in handlers}) == len(specs)
    assert len({handler.__code__ for handler in handlers}) == 1


def test_every_action_spec_has_a_handler() -> None:
    """A missing entry would be an import-time `KeyError`; assert it explicitly instead."""
    actions = {entry.command for entry in MENU if isinstance(entry, ActionSpec)}
    assert actions == set(router_module.ACTION_HANDLERS)


def test_queue_paused_is_a_real_settings_field() -> None:
    """The one `RuntimeSettings` field driven by `ActionSpec`s rather than a `SettingSpec`."""
    assert QUEUE_PAUSED_SETTING in RuntimeSettings.model_fields
    assert QUEUE_PAUSED_SETTING not in {
        entry.name for entry in MENU if isinstance(entry, SettingSpec)
    }


# --------------------------------------------------------------------------- §7.5 order


def test_the_registration_order_is_the_one_the_spec_pins() -> None:
    """§7.5 is law: `/admin` before the password handlers, text before non-text.

    If `/admin` moved below handler 6, typing it inside `Admin.password` would be consumed as a
    password guess; if handler 7 moved above 6, every password would answer
    `TXT_PASSWORD_WRONG_TYPE`.
    """
    order = tuple(handler.callback.__name__ for handler in router.message.handlers)
    assert order == EXPECTED_REGISTRATION_ORDER


def test_the_exported_router_is_what_the_factory_builds() -> None:
    """Everything asserted through a freshly built router therefore holds for the real one."""
    exported = [handler.callback.__name__ for handler in router.message.handlers]
    fresh = [handler.callback.__name__ for handler in build_router().message.handlers]
    assert exported == fresh == list(EXPECTED_REGISTRATION_ORDER)


def test_admin_is_reachable_from_every_state_and_the_rest_are_gated() -> None:
    """Handler 1 is `StateFilter("*")`; 2-5 are `Admin.authed`; 6-7 are `Admin.password`."""
    states = {
        handler.callback.__name__: [
            _state_name(state)
            for filter_object in handler.filters or ()
            if isinstance(filter_object.callback, StateFilter)
            for state in filter_object.callback.states
        ]
        for handler in router.message.handlers
    }

    assert states["cmd_admin"] == ["*"]
    assert [name for name, value in states.items() if value == ["*"]] == ["cmd_admin"]
    for name in EXPECTED_REGISTRATION_ORDER[1:12]:
        assert states[name] == [ADMIN_AUTHED_STATE]
    for name in ("password_text", "password_wrong_type"):
        assert states[name] == [ADMIN_PASSWORD_STATE]


# --------------------------------------------------------------------------- the ladder


async def test_admin_asks_for_the_password_and_sets_the_state(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    assert await storage.get_state(STORAGE_KEY) == ADMIN_PASSWORD_STATE


async def test_admin_outside_a_private_chat_is_not_handled(
    *, dp: Dispatcher, bot: MockedBot
) -> None:
    await ignored(dp, bot, group_message("/admin"))


async def test_the_correct_password_authenticates(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    await authenticate(dp, bot, storage)


async def test_admin_while_already_authed_says_so(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """Legacy defect N3: `str == State` was always `False`, so this text was unreachable."""
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ALREADY_AUTHED
    assert await storage.get_state(STORAGE_KEY) == ADMIN_AUTHED_STATE


async def test_the_four_failures_escalate_in_order(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, fake_redis: Redis
) -> None:
    """1 -> 2 -> 3 -> 4, then the cooldown is armed, the counter dropped and the state cleared."""
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD

    spoken = [await say(dp, bot, private_message("nope")) for _ in range(4)]
    assert spoken == [
        texts.TXT_PASSWORD_FAIL_1,
        texts.TXT_PASSWORD_FAIL_2,
        texts.TXT_PASSWORD_FAIL_3,
        texts.TXT_PASSWORD_FAIL_4,
    ]

    assert await storage.get_state(STORAGE_KEY) is None
    assert await fake_redis.exists(keys.admin_attempts(USER_ID)) == 0
    assert int(await fake_redis.ttl(keys.admin_cooldown(USER_ID))) == 3600


async def test_a_wrong_password_does_not_leave_the_password_state(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    assert await say(dp, bot, private_message("nope")) == texts.TXT_PASSWORD_FAIL_1
    assert await storage.get_state(STORAGE_KEY) == ADMIN_PASSWORD_STATE


async def test_admin_during_the_cooldown_reports_the_remaining_minutes(
    *, dp: Dispatcher, bot: MockedBot, auth: AdminAuth, fake_redis: Redis
) -> None:
    await auth.arm_cooldown(USER_ID)

    assert await say(dp, bot, private_message("/admin")) == (
        texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=60)
    )

    await fake_redis.expire(keys.admin_cooldown(USER_ID), 90)
    assert await say(dp, bot, private_message("/admin")) == (
        texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=1)
    )


async def test_the_cooldown_survives_a_cleared_fsm_state(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """A Redis TTL, precisely so the fourth failure's own `state.clear()` is not an escape."""
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    for _ in range(4):
        await say(dp, bot, private_message("nope"))
    assert await storage.get_state(STORAGE_KEY) is None

    assert await say(dp, bot, private_message("/admin")) == (
        texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=60)
    )


async def test_a_photo_while_waiting_for_the_password_is_answered(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """Legacy defect N2: the submission photo handler swallowed this update and the branch died.

    It is answered with a `reply` (§7.5), so the outgoing request quotes the offending message.
    """
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD

    photo = private_message(photo=True)
    request = await talk(dp, bot, photo)

    assert request.text == texts.TXT_PASSWORD_WRONG_TYPE
    assert request.reply_parameters is not None
    assert request.reply_parameters.message_id == photo.message_id
    assert await storage.get_state(STORAGE_KEY) == ADMIN_PASSWORD_STATE


async def test_a_photo_outside_the_password_state_is_not_handled(
    *, dp: Dispatcher, bot: MockedBot
) -> None:
    """Legacy defect N4: an authed admin may still submit memes, so this must fall through."""
    await ignored(dp, bot, private_message(photo=True))


async def test_admin_inside_the_password_state_re_enters_the_ladder(
    *, dp: Dispatcher, bot: MockedBot, fake_redis: Redis
) -> None:
    """The whole reason handler 1 is registered first (§7.5).

    Below handler 6, `/admin` would be scored as a password guess: the admin would be told
    `TXT_PASSWORD_FAIL_1` and would burn a rung of a ladder that ends in an hour's lockout.
    """
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    assert await fake_redis.exists(keys.admin_attempts(USER_ID)) == 0


async def test_admin_does_not_reset_the_counter_on_the_way_in(
    *, dp: Dispatcher, bot: MockedBot, auth: AdminAuth, fake_redis: Redis
) -> None:
    """Re-entering the ladder resumes it; it does not start over.

    `/admin` carries `StateFilter("*")` so it is reachable from inside `Admin.password`. Reset
    the counter here -- as §7.5 and legacy `handlers/commands.py:45` both do -- and the lockout
    becomes unreachable: see `test_re_entering_the_ladder_cannot_outrun_the_lockout`.
    """
    await auth.register_failure(USER_ID)
    await auth.register_failure(USER_ID)

    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD

    assert await fake_redis.get(keys.admin_attempts(USER_ID)) == "2"
    assert await say(dp, bot, private_message("nope")) == texts.TXT_PASSWORD_FAIL_3


async def test_re_entering_the_ladder_cannot_outrun_the_lockout(
    *, dp: Dispatcher, bot: MockedBot, fake_redis: Redis
) -> None:
    """The brute-force lockout must arm however often the guesser re-enters with `/admin`.

    Regression: with `reset_attempts` on every `/admin`, 120 guesses in 40 rounds of
    "`/admin` + three tries" left `vb:cd:<uid>` absent and `vb:pw:<uid>` pinned at 3 -- an
    unlimited password oracle behind a lockout that never armed.
    """
    spoken: list[str] = []
    for _ in range(3):
        await say(dp, bot, private_message("/admin"))
        for _ in range(3):
            spoken.append(await say(dp, bot, private_message("nope")))
            if await fake_redis.exists(keys.admin_cooldown(USER_ID)):
                break
        if await fake_redis.exists(keys.admin_cooldown(USER_ID)):
            break

    assert spoken[-1] == texts.TXT_PASSWORD_FAIL_4
    assert await fake_redis.exists(keys.admin_cooldown(USER_ID)) == 1
    assert await say(dp, bot, private_message("/admin")) == (
        texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=60)
    )


async def test_any_other_command_inside_the_password_state_is_a_guess(
    *, dp: Dispatcher, bot: MockedBot
) -> None:
    """`/admin` is the only exemption: everything else typed here is text, so it is a password."""
    assert await say(dp, bot, private_message("/admin")) == texts.TXT_ADMIN_ASK_PASSWORD
    assert await say(dp, bot, private_message("/settings")) == texts.TXT_PASSWORD_FAIL_1


def test_a_failure_that_locks_nothing_never_speaks_the_terminal_rung() -> None:
    """`admin_max_attempts` is configurable; `TXT_PASSWORD_FAILS` has exactly four entries.

    Rungs 1..3 all end by offering another try, so they are what an unarmed failure gets, and
    the index saturates on rung 3 rather than running into rung 4.
    """
    spoken = [router_module._fail_text(n, locked=False) for n in range(1, 8)]
    assert spoken[:3] == list(texts.TXT_PASSWORD_FAILS[:3])
    assert spoken[3:] == [texts.TXT_PASSWORD_FAIL_3] * 4
    assert texts.TXT_PASSWORD_FAIL_4 not in spoken


def test_the_lockout_always_speaks_the_last_rung() -> None:
    """Whatever the count, the failure that arms the cooldown announces the cooldown.

    Regression: `_fail_text` used to clamp by index alone, so with
    `VALEJNIK_ADMIN_MAX_ATTEMPTS=2` an admin who had just been locked out for an hour was told
    "давай-ка еще разок попробуй".
    """
    assert [router_module._fail_text(n, locked=True) for n in range(1, 8)] == (
        [texts.TXT_PASSWORD_FAIL_4] * 7
    )


@pytest.mark.parametrize("max_attempts", [2, 4, 6])
async def test_the_ladder_and_the_lockout_stay_in_step_at_any_max_attempts(
    *,
    bot: MockedBot,
    fake_redis: Redis,
    storage: RedisStorage,
    settings: SettingsStore,
    queue: SpyQueue,
    boot: BootFactory,
    max_attempts: int,
) -> None:
    """`TXT_PASSWORD_FAIL_4` is sent exactly on the attempt that arms the cooldown."""
    cfg = boot(admin_max_attempts=max_attempts)
    auth = AdminAuth(
        fake_redis,
        cfg.admin_password,
        AdminCooldown(fake_redis, cfg.admin_cooldown_sec),
        cfg.admin_max_attempts,
    )
    dispatcher = Dispatcher(storage=storage, settings=settings, auth=auth, queue=queue)
    dispatcher.include_router(build_router())

    await say(dispatcher, bot, private_message("/admin"))
    spoken: list[str] = [
        await say(dispatcher, bot, private_message("nope")) for _ in range(max_attempts)
    ]

    assert spoken[-1] == texts.TXT_PASSWORD_FAIL_4
    assert texts.TXT_PASSWORD_FAIL_4 not in spoken[:-1]
    assert await fake_redis.ttl(keys.admin_cooldown(USER_ID)) == cfg.admin_cooldown_sec


# --------------------------------------------------------------------------- gating


@pytest.mark.parametrize(
    "text",
    ["/settings", "/exit", "/set_timeout 4", "/queue", "/skip", "/pause", "/resume"],
)
async def test_the_panel_is_closed_until_authenticated(
    *, dp: Dispatcher, bot: MockedBot, text: str
) -> None:
    await ignored(dp, bot, private_message(text))


async def test_plain_text_from_an_authed_admin_falls_through(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """In `Admin.authed` this router holds only `Command` filters (§2.1).

    That is what lets an unmatched private message reach `submission.fallback_router` and get
    `TXT_ANY_MESSAGE` (legacy defect N7) while `admin` still precedes `submission` (§0 B4).
    """
    await authenticate(dp, bot, storage)
    await ignored(dp, bot, private_message("just chatting"))
    await ignored(dp, bot, private_message(photo=True))


# --------------------------------------------------------------------------- /settings


async def test_settings_renders_the_menu(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message("/settings")) == render_menu(MENU)


# --------------------------------------------------------------------------- /set_timeout


async def test_the_full_path_from_admin_to_a_stored_setting(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    settings: SettingsStore,
    queue: SpyQueue,
    fake_redis: Redis,
) -> None:
    """`/admin` -> password -> `/settings` -> `/set_timeout 4`.

    The confirmation says **4 minutes** and the store holds **240 seconds**. Legacy bug #4 was
    exactly this pair disagreeing: the text echoed the raw argument while the worker kept the
    old value, so the confirmation lied twice over.
    """
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message("/settings")) == render_menu(MENU)

    wakes_before = queue.wakes
    answer = await say(dp, bot, private_message("/set_timeout 4"))

    assert answer == texts.TXT_SET_TIMEOUT_OK.format(argument=4)
    assert settings.current.post_interval_sec == 240
    assert await fake_redis.hget(keys.settings_hash(), "post_interval_sec") == "240"
    assert queue.wakes == wakes_before + 1


async def test_the_stored_setting_survives_a_reload(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, settings: SettingsStore
) -> None:
    """`vb:cfg` wins over the boot defaults, so "runtime-settable" survives a redeploy."""
    await authenticate(dp, bot, storage)
    await say(dp, bot, private_message("/set_timeout 7"))

    await settings.load()
    assert settings.current.post_interval_sec == 420


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/set_timeout", texts.TXT_SET_TIMEOUT_NO_ARG),
        ("/set_timeout   ", texts.TXT_SET_TIMEOUT_NO_ARG),
        ("/set_timeout abc", texts.TXT_SET_TIMEOUT_NOT_DIGIT),
        ("/set_timeout -3", texts.TXT_SET_TIMEOUT_NOT_DIGIT),
        ("/set_timeout ²", texts.TXT_SET_TIMEOUT_NOT_DIGIT),
        ("/set_timeout 0", texts.TXT_SET_TIMEOUT_BAD_RANGE),
        ("/set_timeout 1441", texts.TXT_SET_TIMEOUT_BAD_RANGE),
    ],
)
async def test_set_timeout_rejections(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    settings: SettingsStore,
    queue: SpyQueue,
    fake_redis: Redis,
    text: str,
    expected: str,
) -> None:
    """Syntax answers `NOT_DIGIT`, range answers `BAD_RANGE`, and neither writes anything.

    `"0".isdigit()` is `True`, which is why `parse` and `RuntimeSettings` need separate texts;
    `"²".isdigit()` is also `True` while `int("²")` raises, which is why `parse` guards twice.
    """
    await authenticate(dp, bot, storage)
    before = settings.current.post_interval_sec
    wakes_before = queue.wakes

    assert await say(dp, bot, private_message(text)) == expected

    assert settings.current.post_interval_sec == before
    assert await fake_redis.hexists(keys.settings_hash(), "post_interval_sec") == 0
    assert queue.wakes == wakes_before


@pytest.mark.parametrize("text", ["/set_timeout", "/set_timeout abc"])
async def test_an_argument_rejection_quotes_the_offending_command(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    text: str,
) -> None:
    """The two **argument** errors are replies, as legacy sent them.

    Legacy `handlers/commands.py:68-70` used `message.reply(...)` for both the missing-argument
    and the not-a-number branch and `bot.send_message(...)` for the confirmation;
    `texts_inventory.md` §4 records the split. The bytes were already right, but the reply-quote
    had been dropped -- and `password_wrong_type` keeps it for the identical reason, so the two
    had also drifted apart from each other.
    """
    await authenticate(dp, bot, storage)
    message = private_message(text)

    request = await talk(dp, bot, message)

    assert request.reply_parameters is not None
    assert request.reply_parameters.message_id == message.message_id


async def test_a_range_rejection_and_a_confirmation_are_plain_answers(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """The other side of the same split: legacy's third `/set_timeout` reply was a bare send."""
    await authenticate(dp, bot, storage)

    assert (await talk(dp, bot, private_message("/set_timeout 0"))).reply_parameters is None
    assert (await talk(dp, bot, private_message("/set_timeout 4"))).reply_parameters is None


# --------------------------------------------------------------------------- probe_chat


async def test_set_post_channel_probes_the_chat_before_committing(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, settings: SettingsStore
) -> None:
    """Two API calls, so the results go in reverse: `send_message` first, `get_chat` last."""
    await authenticate(dp, bot, storage)

    bot.add_result_for(SendMessage, ok=True)
    bot.add_result_for(GetChat, ok=True)
    message = private_message(f"/set_post_channel {POST_CHANNEL}")
    await dp.feed_update(bot, Update(update_id=next(_UPDATE_IDS), message=message))

    answer: object = bot.get_request()
    probe: object = bot.get_request()
    assert isinstance(answer, SendMessage)
    assert isinstance(probe, GetChat)
    assert probe.chat_id == POST_CHANNEL
    assert answer.text == texts.TXT_SET_POST_CHANNEL_OK.format(channel=POST_CHANNEL)
    assert settings.current.post_channel_id == POST_CHANNEL


async def test_a_failing_probe_leaves_the_setting_alone(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    settings: SettingsStore,
    queue: SpyQueue,
) -> None:
    """Legacy shipped an empty `moderate_channel_id`; the first real meme found out."""
    await authenticate(dp, bot, storage)
    before = settings.current.moderate_chat_id
    wakes_before = queue.wakes

    bot.add_result_for(SendMessage, ok=True)
    bot.add_result_for(GetChat, ok=False, error_code=400, description="Bad Request: not found")
    message = private_message("/set_moderate_channel -1009999999999")
    await dp.feed_update(bot, Update(update_id=next(_UPDATE_IDS), message=message))

    answer: object = bot.get_request()
    assert isinstance(answer, SendMessage)
    assert answer.text == texts.TXT_SET_MODERATE_CHANNEL_BAD
    assert settings.current.moderate_chat_id == before
    assert queue.wakes == wakes_before


async def test_an_unparseable_channel_never_reaches_the_probe(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """`parse` runs before `probe_chat`, so a syntax error costs zero API calls."""
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message("/set_post_channel @x")) == (
        texts.TXT_SET_POST_CHANNEL_BAD
    )
    assert await say(dp, bot, private_message("/set_moderate_channel nope")) == (
        texts.TXT_SET_MODERATE_CHANNEL_BAD
    )


async def test_a_channel_handle_is_stored_as_a_string(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, settings: SettingsStore
) -> None:
    await authenticate(dp, bot, storage)

    bot.add_result_for(SendMessage, ok=True)
    bot.add_result_for(GetChat, ok=True)
    message = private_message("/set_post_channel @Valejnick")
    await dp.feed_update(bot, Update(update_id=next(_UPDATE_IDS), message=message))
    bot.get_request()
    bot.get_request()

    assert settings.current.post_channel_id == "@Valejnick"


# --------------------------------------------------------------------------- other setters


@pytest.mark.parametrize(
    ("text", "field", "stored", "expected"),
    [
        ("/set_threshold 5", "vote_threshold", 5, texts.TXT_SET_THRESHOLD_OK.format(votes=5)),
        ("/set_throttle 30", "throttle_sec", 30, texts.TXT_SET_THROTTLE_OK.format(seconds=30)),
        ("/set_throttle 0", "throttle_sec", 0, texts.TXT_SET_THROTTLE_OK.format(seconds=0)),
    ],
)
async def test_the_remaining_setters_store_and_confirm(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    settings: SettingsStore,
    text: str,
    field: str,
    stored: int,
    expected: str,
) -> None:
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message(text)) == expected
    assert getattr(settings.current, field) == stored


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/set_threshold", texts.TXT_SET_THRESHOLD_NO_ARG),
        ("/set_threshold abc", texts.TXT_SET_THRESHOLD_BAD),
        ("/set_threshold 0", texts.TXT_SET_THRESHOLD_BAD),
        ("/set_threshold 51", texts.TXT_SET_THRESHOLD_BAD),
        ("/set_throttle", texts.TXT_SET_THROTTLE_NO_ARG),
        ("/set_throttle abc", texts.TXT_SET_THROTTLE_BAD),
        ("/set_throttle 86401", texts.TXT_SET_THROTTLE_BAD),
        ("/set_post_channel", texts.TXT_SET_POST_CHANNEL_NO_ARG),
        ("/set_moderate_channel", texts.TXT_SET_MODERATE_CHANNEL_NO_ARG),
    ],
)
async def test_the_remaining_setters_reject_bad_input(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, text: str, expected: str
) -> None:
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message(text)) == expected


# --------------------------------------------------------------------------- queue control


async def test_queue_reports_the_live_state(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    settings: SettingsStore,
    fake_redis: Redis,
    frozen_clock: FrozenClock,
) -> None:
    """Every hole of `TXT_QUEUE_STATUS`, against real list lengths and a frozen clock."""
    await authenticate(dp, bot, storage)
    await settings.set("post_channel_id", POST_CHANNEL)

    payload = QUEUE_FIELD_SEP.join(["file", "1", "2", "3", "4"])
    await fake_redis.lpush(keys.queue_pending(), payload, payload)
    await fake_redis.lpush(keys.queue_dead(), payload)
    await fake_redis.set(keys.queue_last_post_at(), frozen_clock.now - 100)

    assert await say(dp, bot, private_message("/queue")) == texts.TXT_QUEUE_STATUS.format(
        pending=2,
        processing=0,
        dead=1,
        minutes=5,
        eta=200,
        channel=POST_CHANNEL,
        paused=texts.TXT_QUEUE_PAUSED_NO,
    )


async def test_queue_reports_the_pause_flag(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, settings: SettingsStore
) -> None:
    await authenticate(dp, bot, storage)
    await settings.set(QUEUE_PAUSED_SETTING, True)

    status = await say(dp, bot, private_message("/queue"))
    assert status.endswith(texts.TXT_QUEUE_PAUSED_YES)


async def test_queue_is_read_only(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, queue: SpyQueue
) -> None:
    """`/queue` writes nothing, so §6.5's "every admin *write* wakes the worker" excludes it."""
    await authenticate(dp, bot, storage)
    wakes_before = queue.wakes

    await say(dp, bot, private_message("/queue"))

    assert queue.wakes == wakes_before


async def test_skip_drops_the_oldest_pending_item(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    queue: SpyQueue,
    fake_redis: Redis,
) -> None:
    """`RPOP` takes the tail, which is the item the worker would have claimed next."""
    await authenticate(dp, bot, storage)
    oldest = QUEUE_FIELD_SEP.join(["old", "1", "2", "3", "4"])
    newest = QUEUE_FIELD_SEP.join(["new", "1", "2", "3", "4"])
    await fake_redis.lpush(keys.queue_pending(), oldest)
    await fake_redis.lpush(keys.queue_pending(), newest)
    wakes_before = queue.wakes

    assert await say(dp, bot, private_message("/skip")) == texts.TXT_SKIP_OK

    assert await fake_redis.lrange(keys.queue_pending(), 0, -1) == [newest]
    assert queue.wakes == wakes_before + 1


async def test_skip_on_an_empty_queue_says_so(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage, queue: SpyQueue
) -> None:
    await authenticate(dp, bot, storage)
    wakes_before = queue.wakes

    assert await say(dp, bot, private_message("/skip")) == texts.TXT_SKIP_EMPTY
    assert queue.wakes == wakes_before


async def test_pause_and_resume_write_the_flag_and_wake_the_worker(
    *,
    dp: Dispatcher,
    bot: MockedBot,
    storage: RedisStorage,
    settings: SettingsStore,
    queue: SpyQueue,
    fake_redis: Redis,
) -> None:
    """The worker parks on a `BLPOP`: without the wake the change lands up to 5 s late (§6.5)."""
    await authenticate(dp, bot, storage)
    wakes_before = queue.wakes

    assert await say(dp, bot, private_message("/pause")) == texts.TXT_PAUSED
    # Bound to a local first: narrowing the property with `is True` would make the `is False`
    # below unreachable to `mypy --strict` and the rest of the test dead code.
    paused = settings.current.queue_paused
    assert paused is True
    assert await fake_redis.hget(keys.settings_hash(), QUEUE_PAUSED_SETTING) == "1"
    assert queue.wakes == wakes_before + 1

    assert await say(dp, bot, private_message("/resume")) == texts.TXT_RESUMED
    resumed = settings.current.queue_paused
    assert resumed is False
    assert await fake_redis.hget(keys.settings_hash(), QUEUE_PAUSED_SETTING) == "0"
    assert queue.wakes == wakes_before + 2


# --------------------------------------------------------------------------- /exit


async def test_exit_clears_the_state_and_the_data(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    """`FSMContext.clear()` is `set_state(None)` **and** `set_data({})`.

    aiogram writes the two under separate Redis keys and `set_state(None)` deletes only one of
    them, so a `set_state`-only exit would leave the data key behind for a week (legacy N9).
    """
    await authenticate(dp, bot, storage)
    await storage.set_data(STORAGE_KEY, {"leftover": "yes"})

    assert await say(dp, bot, private_message("/exit")) == texts.TXT_EXIT

    assert await storage.get_state(STORAGE_KEY) is None
    assert await storage.get_data(STORAGE_KEY) == {}


async def test_the_panel_closes_behind_exit(
    *, dp: Dispatcher, bot: MockedBot, storage: RedisStorage
) -> None:
    await authenticate(dp, bot, storage)
    assert await say(dp, bot, private_message("/exit")) == texts.TXT_EXIT
    await ignored(dp, bot, private_message("/settings"))


async def test_exit_uses_the_menu_entry_it_advertises() -> None:
    """`/exit` is an `ActionSpec` of `MENU` registered out of loop order, not a fourth constant."""
    exits = [entry for entry in MENU if entry.command == EXIT_COMMAND]
    assert len(exits) == 1
    assert exits[0] is MENU[-1]
    assert isinstance(exits[0], ActionSpec)


# --------------------------------------------------------------------------- DI contract


def test_the_router_declares_exactly_three_injected_services() -> None:
    """What `app.build_dispatcher` must seed. A rename here is a `TypeError` on first update."""
    injected: set[str] = set()
    known: set[str] = {"message", "command", "bot", "state", "raw_state"}
    for handler in router.message.handlers:
        callback: Any = handler.callback
        injected.update(callback.__code__.co_varnames[: callback.__code__.co_argcount])
    assert injected - known == {"settings", "auth", "queue"}
