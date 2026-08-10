"""U13 -- the submission slice, driven through a real `Dispatcher` with `MockedBot`.

Everything here is a flow test: a hand-built `Update` goes into `Dispatcher.feed_update` and the
assertions are made against the `TelegramMethod` objects `MockedBot` captured. Nothing calls a
handler directly, because three of the four legacy defects this slice closes are defects of
**routing**, and a directly-called handler cannot fail a routing test.

Four legacy defects are pinned:

* **N1 -- `supergroup` matched nothing.** Legacy split the two photo paths on `ChatTypeFilter`:
  `"group"` for the moderation chat, `["private", "group"]` for submissions. The day the
  moderation group was upgraded to a supergroup, both filters stopped matching and every photo
  in it disappeared. Here the split is `NotModerationChat()` (chat **ids**, no type test at all)
  and an explicit `{private, group, supergroup}` set, and the two are asserted to partition.
* **N4 -- an authenticated admin could not submit.** aiogram 2 defaulted the handler to
  `state=None`, so authenticating silently disabled meme submission for that user. The photo
  handler now carries no `StateFilter`; asserted both behaviourally (with `Admin:authed` really
  in storage and observed on the very update that reaches the handler) and structurally.
* **N7 -- the catch-all was text-only.** Legacy's `any_message` was registered with
  `content_types` defaulting to `TEXT`, so a sticker or a voice note got silence. Parametrised
  over eleven content types here.
* **bug 7 -- `message.photo[1]`.** `IndexError` on a single-size photo, and the
  second-smallest thumbnail published for the bot's whole life. The index is `-1` and the
  largest size is asserted against a three-size photo.

Plus §14.10: when `open_user_ticket` returns `None` the submitter gets **no** acknowledgement.
Confirming a submission that did not happen is what made legacy bug #4 a lie, so the test
asserts zero API requests, not merely "a different text".

`MockedBot` is a LIFO stack (§11.1). No flow in this module makes more than one API call, so
the ordering trap never bites here -- but `pop_request` still reads newest-first.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any, Final

import pytest
from aiogram import Dispatcher, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ContentType
from aiogram.filters import BaseFilter, StateFilter
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import (
    Animation,
    Audio,
    Chat,
    Contact,
    Dice,
    Document,
    Location,
    Message,
    PhotoSize,
    Sticker,
    Update,
    User,
    Video,
    VideoNote,
    Voice,
)

from valejnik_bot import texts
from valejnik_bot.common.models import ADMIN_AUTHED_STATE, CardRef, Submission
from valejnik_bot.common.ratelimit import Throttle
from valejnik_bot.submission.fallback import any_message, fallback_router
from valejnik_bot.submission.router import router, submit_meme

if TYPE_CHECKING:
    from collections.abc import Iterator

    from redis.asyncio import Redis

    from tests.mocked_bot import MockedBot
    from valejnik_bot.common.ports import ModerationPort
    from valejnik_bot.common.settings_store import SettingsStore

USER_ID: Final[int] = 777000123
OTHER_USER_ID: Final[int] = 777000999
GROUP_CHAT_ID: Final[int] = -1009876543210
MOD_CHAT_ID: Final[int] = -1001234567890
DATE: Final[dt.datetime] = dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=dt.UTC)

#: What the fake `ModerationPort` hands back for a card it "posted".
CARD: Final[CardRef] = CardRef(chat_id=MOD_CHAT_ID, message_id=4242)

#: The three sizes Telegram sends for a normal photo, smallest first.
PHOTO_SIZES: Final[tuple[PhotoSize, ...]] = (
    PhotoSize(file_id="thumb", file_unique_id="u-thumb", width=90, height=90),
    PhotoSize(file_id="middle", file_unique_id="u-middle", width=320, height=320),
    PhotoSize(file_id="largest", file_unique_id="u-largest", width=1280, height=1280),
)

#: A window long enough that nothing in a test can outlive it.
WINDOW_SEC: Final[int] = 60

#: Rendered `TXT_THROTTLED` for each window, byte-for-byte (§8.2.1). `60` and `90` collapsing
#: onto the same string is the point: the minutes branch floor-divides and never agrees plural.
THROTTLE_RENDERINGS: Final[tuple[tuple[int, str], ...]] = (
    (30, "Извините, но мемасы можно отправлять раз в 30 секунд.\nПожалуйста подождите..."),
    (59, "Извините, но мемасы можно отправлять раз в 59 секунд.\nПожалуйста подождите..."),
    (60, "Извините, но мемасы можно отправлять раз в 1 минут.\nПожалуйста подождите..."),
    (90, "Извините, но мемасы можно отправлять раз в 1 минут.\nПожалуйста подождите..."),
    (120, "Извините, но мемасы можно отправлять раз в 2 минут.\nПожалуйста подождите..."),
)

#: Readable parametrise ids -- the rendered texts themselves would be escaped to codepoints.
THROTTLE_IDS: Final[tuple[str, ...]] = tuple(f"{sec}s" for sec, _ in THROTTLE_RENDERINGS)


# --------------------------------------------------------------------------------------------
# doubles and helpers
# --------------------------------------------------------------------------------------------


class RecordingModeration:
    """The whole of what `submission/` knows about `moderation/`: one coroutine.

    `_is_a_moderation_port` below makes mypy check that this double really satisfies
    `ModerationPort`, so the tests cannot drift away from the shape `app.py` will inject.
    """

    def __init__(self) -> None:
        self.card: CardRef | None = CARD
        self.submissions: list[Submission] = []

    async def open_user_ticket(self, submission: Submission) -> CardRef | None:
        self.submissions.append(submission)
        return self.card


def _is_a_moderation_port(double: RecordingModeration) -> ModerationPort:
    """Structural conformance, checked by mypy rather than asserted at runtime."""
    return double


def _observers_with_handlers(target: Router) -> set[str]:
    """Names of the update types a router actually registered something on."""
    return {name for name, observer in target.observers.items() if observer.handlers}


class RawStateSpy(BaseFilter):
    """Records the `raw_state` aiogram resolved for an update, then declines it.

    Registered on a router included *before* `submission.router`, so every message passes
    through it and none is consumed. This is what keeps the N4 test from being vacuous: it
    proves the FSM state really was `Admin:authed` on the same update that reached the photo
    handler, rather than merely proving something was written to storage.
    """

    def __init__(self, seen: list[str | None]) -> None:
        self.seen = seen

    async def __call__(self, message: Message, raw_state: str | None = None) -> bool:
        self.seen.append(raw_state)
        return False


async def _never(message: Message) -> None:  # pragma: no cover -- its filter always declines
    raise AssertionError("the spy router must never claim an update")


class Harness:
    """One dispatcher, one bot, and the two doubles the slice is wired to."""

    def __init__(
        self,
        *,
        bot: MockedBot,
        dispatcher: Dispatcher,
        moderation: RecordingModeration,
        storage: MemoryStorage,
        raw_states: list[str | None],
    ) -> None:
        self.bot = bot
        self.dispatcher = dispatcher
        self.moderation = moderation
        self.storage = storage
        self.raw_states = raw_states
        self._update_id = 0

    async def feed(self, message: Message) -> Any:
        """Push one `Message` update through the real dispatcher."""
        self._update_id += 1
        return await self.dispatcher.feed_update(
            self.bot,
            Update(update_id=self._update_id, message=message),
        )

    async def authenticate(self, user_id: int = USER_ID, chat_id: int = USER_ID) -> None:
        """Put the user in `Admin:authed`, the state legacy used to disable submissions in."""
        await self.storage.set_state(
            StorageKey(bot_id=self.bot.id, chat_id=chat_id, user_id=user_id),
            ADMIN_AUTHED_STATE,
        )

    def pop_request(self) -> SendMessage:
        """Newest request off the LIFO stack, narrowed to `SendMessage`.

        `get_request` is annotated with its type variable in the return position only, so the
        `object` binding plus `isinstance` is what keeps `mypy --strict` happy without a cast.
        """
        request: object = self.bot.get_request()
        assert isinstance(request, SendMessage)
        return request

    def sent_texts(self) -> list[str]:
        """Every text the bot sent, oldest first."""
        return [
            request.text
            for request in self.bot.session.requests
            if isinstance(request, SendMessage)
        ]


@pytest.fixture(autouse=True)
def _detached_routers() -> Iterator[None]:
    """A module-level `Router` can be attached to exactly one parent, ever.

    `include_router` writes `router.parent_router` and `Router.parent_router`'s setter raises
    `RuntimeError: Router is already attached to ...` on the second attempt (aiogram
    3.30.0/router.py). Since `submission.router` and `fallback_router` are module singletons,
    the *second* test to build a dispatcher would die in its fixture. Detaching around every
    test is the only way to keep one dispatcher per test.

    **This bites `app.build_dispatcher` too** (U15): two calls in one pytest process raise the
    same error unless `conftest.make_dispatcher` does the same detaching.
    """
    _detach()
    yield
    _detach()


def _detach() -> None:
    for module_router in (router, fallback_router):
        module_router._parent_router = None


@pytest.fixture
def harness(bot: MockedBot, settings: SettingsStore, fake_redis: Redis) -> Harness:
    """The real routers over the real filters, with only `moderation` faked out.

    `submission.router` then `submission.fallback_router`, in the order `app.py` includes
    them. `moderation.router` and `admin.router` are *not* here: they belong to other units,
    and every assertion below is about an update those two decline anyway. The one place that
    matters is called out in `test_the_photo_handler_carries_no_state_filter`.
    """
    moderation = RecordingModeration()
    storage = MemoryStorage()
    raw_states: list[str | None] = []

    spy = Router(name="raw-state-spy")
    spy.message.register(_never, RawStateSpy(raw_states))

    dispatcher = Dispatcher(
        storage=storage,
        settings=settings,
        throttle=Throttle(fake_redis),
        moderation=moderation,
    )
    dispatcher.include_router(spy)
    dispatcher.include_router(router)
    dispatcher.include_router(fallback_router)
    return Harness(
        bot=bot,
        dispatcher=dispatcher,
        moderation=moderation,
        storage=storage,
        raw_states=raw_states,
    )


def make_photo_message(
    *,
    chat_id: int = USER_ID,
    chat_type: str = "private",
    user_id: int | None = USER_ID,
    message_id: int = 100,
    sizes: tuple[PhotoSize, ...] = PHOTO_SIZES,
) -> Message:
    """A photo message. `user_id=None` is an anonymous supergroup admin -- no `from_user`."""
    return Message(
        message_id=message_id,
        date=DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=None
        if user_id is None
        else User(
            id=user_id,
            is_bot=False,
            first_name="Вася",
            last_name="Пупкин",
            username="vasya",
        ),
        photo=list(sizes),
    )


def make_text_message(text: str, *, chat_id: int = USER_ID, chat_type: str = "private") -> Message:
    return Message(
        message_id=101,
        date=DATE,
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=USER_ID, is_bot=False, first_name="Вася"),
        text=text,
    )


def make_message_of(content: dict[str, Any], *, chat_type: str = "private") -> Message:
    """A private message carrying exactly one non-photo attachment."""
    return Message(
        message_id=102,
        date=DATE,
        chat=Chat(id=USER_ID, type=chat_type),
        from_user=User(id=USER_ID, is_bot=False, first_name="Вася"),
        **content,
    )


#: One message per content type legacy's text-only catch-all used to ignore (defect N7).
NON_PHOTO_CONTENT: Final[tuple[dict[str, Any], ...]] = (
    {"text": "здарова"},
    {
        "sticker": Sticker(
            file_id="s",
            file_unique_id="su",
            type="regular",
            width=512,
            height=512,
            is_animated=False,
            is_video=False,
        )
    },
    {"voice": Voice(file_id="v", file_unique_id="vu", duration=3)},
    {"document": Document(file_id="d", file_unique_id="du")},
    {"video": Video(file_id="vi", file_unique_id="viu", width=10, height=10, duration=2)},
    {"audio": Audio(file_id="a", file_unique_id="au", duration=5)},
    {"animation": Animation(file_id="an", file_unique_id="anu", width=10, height=10, duration=1)},
    {"contact": Contact(phone_number="+70000000000", first_name="Вася")},
    {"location": Location(latitude=59.9, longitude=30.3)},
    {"video_note": VideoNote(file_id="vn", file_unique_id="vnu", length=10, duration=2)},
    {"dice": Dice(emoji="🎲", value=3)},
)


# --------------------------------------------------------------------------------------------
# the happy path
# --------------------------------------------------------------------------------------------


async def test_a_private_photo_is_handed_to_moderation_and_acknowledged(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """The whole of entry B as `submission/` sees it: one port call, one acknowledgement."""
    await settings.set("moderate_chat_id", MOD_CHAT_ID)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    assert len(harness.moderation.submissions) == 1
    submitted = harness.moderation.submissions[0]
    assert submitted == Submission(
        file_id="largest",
        origin_chat_id=USER_ID,
        origin_msg_id=100,
        submitter=submitted.submitter,
    )
    request = harness.pop_request()
    assert request.chat_id == USER_ID
    assert request.text == texts.TXT_MEME_SENT_TO_MODERATION


async def test_the_submitter_is_copied_off_the_message_verbatim(harness: Harness) -> None:
    """`SubmitterInfo` is what `moderation/` renders the attribution from -- all five fields."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    submitter = harness.moderation.submissions[0].submitter
    assert submitter.user_id == USER_ID
    assert submitter.is_bot is False
    assert submitter.first_name == "Вася"
    assert submitter.last_name == "Пупкин"
    assert submitter.username == "vasya"


async def test_a_user_without_a_username_keeps_its_none(harness: Harness) -> None:
    """`@None` is observable output (§8.1); the router must not paper over the missing value."""
    harness.bot.add_result_for(SendMessage, ok=True)
    message = Message(
        message_id=100,
        date=DATE,
        chat=Chat(id=USER_ID, type="private"),
        from_user=User(id=USER_ID, is_bot=False, first_name="Вася"),
        photo=list(PHOTO_SIZES),
    )

    await harness.feed(message)

    submitter = harness.moderation.submissions[0].submitter
    assert submitter.username is None
    assert submitter.last_name is None


async def test_the_largest_photo_size_is_the_one_submitted(harness: Harness) -> None:
    """Legacy bug 7, half one: `photo[1]` published the second-smallest thumbnail forever."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    assert harness.moderation.submissions[0].file_id == PHOTO_SIZES[-1].file_id


async def test_a_single_size_photo_does_not_raise(harness: Harness) -> None:
    """Legacy bug 7, half two: `photo[1]` was an `IndexError` on a one-size photo."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message(sizes=PHOTO_SIZES[-1:]))

    assert harness.moderation.submissions[0].file_id == "largest"
    assert harness.pop_request().text == texts.TXT_MEME_SENT_TO_MODERATION


async def test_the_origin_coordinates_are_the_submitters_own_message(harness: Harness) -> None:
    """The verdict later replies to these coordinates, so they must be the human's message."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="group", message_id=77))

    submission = harness.moderation.submissions[0]
    assert (submission.origin_chat_id, submission.origin_msg_id) == (GROUP_CHAT_ID, 77)


async def test_the_acknowledgement_goes_back_into_the_chat_the_photo_came_from(
    harness: Harness,
) -> None:
    """§14.7: a photo in a non-moderation group is acknowledged **in that group**, as legacy."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="group"))

    assert harness.pop_request().chat_id == GROUP_CHAT_ID


async def test_the_happy_path_sends_exactly_one_message(harness: Harness) -> None:
    """The fallback must not also fire: one photo, one reply."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    assert len(harness.bot.session.requests) == 1


# --------------------------------------------------------------------------------------------
# a ticket that could not be opened -- §14.10
# --------------------------------------------------------------------------------------------


async def test_a_failed_ticket_is_not_acknowledged(harness: Harness) -> None:
    """No card, no confirmation. Legacy bug #4 was a confirmation for something that failed."""
    harness.moderation.card = None

    result = await harness.feed(make_photo_message())

    assert len(harness.moderation.submissions) == 1
    assert list(harness.bot.session.requests) == []
    assert result is not UNHANDLED


async def test_a_failed_ticket_still_consumed_the_throttle_window(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """The throttle is claimed before the send, so a broken moderation chat is not a bypass.

    Deliberate: the alternative -- refunding the window on failure -- would let a user with a
    misconfigured moderation chat hammer `sendPhoto` at Telegram once per photo.
    """
    await settings.set("throttle_sec", WINDOW_SEC)
    harness.moderation.card = None
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message())

    assert len(harness.moderation.submissions) == 1
    assert harness.sent_texts() == [THROTTLE_RENDERINGS[2][1]]


# --------------------------------------------------------------------------------------------
# throttling -- §8.2.1
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("window_sec", "expected"),
    THROTTLE_RENDERINGS,
    ids=THROTTLE_IDS,
)
async def test_a_throttled_submission_renders_the_exact_unit(
    *,
    harness: Harness,
    settings: SettingsStore,
    window_sec: int,
    expected: str,
) -> None:
    """The `секунд.`/`минут.` branch, byte-for-byte, including the missing plural agreement."""
    await settings.set("throttle_sec", window_sec)
    harness.bot.add_result_for(SendMessage, ok=True)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message())

    assert harness.pop_request().text == expected


@pytest.mark.parametrize(
    ("window_sec", "expected"),
    THROTTLE_RENDERINGS,
    ids=THROTTLE_IDS,
)
def test_the_expected_rendering_is_built_from_the_texts_module(
    *,
    window_sec: int,
    expected: str,
) -> None:
    """The literals above are golden; this proves they are also what `texts` composes.

    Without it the table could drift into agreeing with a router bug rather than with `texts`.
    """
    minutes = window_sec // 60
    fragment = (
        texts.TXT_THROTTLE_UNIT_SECONDS if minutes == 0 else texts.TXT_THROTTLE_UNIT_MINUTES
    ).format(n=window_sec if minutes == 0 else minutes)
    assert texts.TXT_THROTTLED.format(val=fragment) == expected


async def test_a_throttled_photo_never_reaches_moderation(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    await settings.set("throttle_sec", WINDOW_SEC)
    harness.bot.add_result_for(SendMessage, ok=True)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message())

    assert len(harness.moderation.submissions) == 1
    assert harness.sent_texts() == [
        texts.TXT_MEME_SENT_TO_MODERATION,
        THROTTLE_RENDERINGS[2][1],
    ]


async def test_the_throttle_notice_goes_to_the_chat_the_photo_came_from(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    await settings.set("throttle_sec", WINDOW_SEC)
    harness.bot.add_result_for(SendMessage, ok=True)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="group"))
    await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="group"))

    assert harness.pop_request().chat_id == GROUP_CHAT_ID


async def test_the_throttle_follows_the_person_not_the_conversation(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """§1.3.5, a deliberate behaviour change: legacy keyed on `(chat_id, user_id)`.

    Switching chats used to buy a fresh window. It no longer does.
    """
    await settings.set("throttle_sec", WINDOW_SEC)
    harness.bot.add_result_for(SendMessage, ok=True)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="supergroup"))

    assert len(harness.moderation.submissions) == 1
    assert harness.pop_request().text == THROTTLE_RENDERINGS[2][1]


async def test_throttling_one_user_does_not_throttle_another(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    await settings.set("throttle_sec", WINDOW_SEC)
    harness.bot.add_result_for(SendMessage, ok=True)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message(user_id=OTHER_USER_ID))

    assert [s.submitter.user_id for s in harness.moderation.submissions] == [
        USER_ID,
        OTHER_USER_ID,
    ]


async def test_a_zero_window_accepts_every_photo(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """`/set_throttle 0` disables throttling entirely; the limiter issues no command at all."""
    await settings.set("throttle_sec", 0)
    for _ in range(5):
        harness.bot.add_result_for(SendMessage, ok=True)

    for _ in range(5):
        await harness.feed(make_photo_message())

    assert len(harness.moderation.submissions) == 5


async def test_a_throttle_change_lands_on_the_next_photo(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """The window is read off the live snapshot per photo, never captured at registration."""
    await settings.set("throttle_sec", 0)
    for _ in range(3):
        harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await settings.set("throttle_sec", 120)
    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message())

    assert len(harness.moderation.submissions) == 2
    assert harness.pop_request().text == THROTTLE_RENDERINGS[4][1]


# --------------------------------------------------------------------------------------------
# routing: which chats are submissions -- legacy defect N1
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("chat_type", ["private", "group", "supergroup"])
async def test_a_photo_outside_the_moderation_chat_takes_the_user_path(
    *,
    harness: Harness,
    settings: SettingsStore,
    chat_type: str,
) -> None:
    """Legacy defect N1: `supergroup` matched **no** photo handler at all."""
    await settings.set("moderate_chat_id", MOD_CHAT_ID)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type=chat_type))

    assert len(harness.moderation.submissions) == 1
    assert harness.pop_request().text == texts.TXT_MEME_SENT_TO_MODERATION


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_a_photo_in_the_moderation_chat_is_not_a_submission(
    *,
    harness: Harness,
    settings: SettingsStore,
    chat_type: str,
) -> None:
    """The moderation chat belongs to `moderation.router` -- ids only, either chat type."""
    await settings.set("moderate_chat_id", MOD_CHAT_ID)

    result = await harness.feed(make_photo_message(chat_id=MOD_CHAT_ID, chat_type=chat_type))

    assert result is UNHANDLED
    assert harness.moderation.submissions == []
    assert list(harness.bot.session.requests) == []


async def test_a_moderation_chat_change_reroutes_with_no_re_registration(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """The same registered handler must follow `/set_moderate_channel` on the next photo."""
    harness.bot.add_result_for(SendMessage, ok=True)
    photo = make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="supergroup")

    await harness.feed(photo)
    assert len(harness.moderation.submissions) == 1

    await settings.set("moderate_chat_id", GROUP_CHAT_ID)

    assert await harness.feed(photo) is UNHANDLED
    assert len(harness.moderation.submissions) == 1


async def test_a_photo_in_a_channel_is_not_a_submission(harness: Harness) -> None:
    """`channel` is deliberately absent from the chat-type set: no submitter to attribute."""
    result = await harness.feed(make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="channel"))

    assert result is UNHANDLED
    assert harness.moderation.submissions == []


async def test_an_unattributable_photo_is_ignored_without_a_reply(harness: Harness) -> None:
    """An anonymous supergroup admin has no `from_user`: nobody to throttle or attribute."""
    result = await harness.feed(
        make_photo_message(chat_id=GROUP_CHAT_ID, chat_type="supergroup", user_id=None)
    )

    assert result is not UNHANDLED
    assert harness.moderation.submissions == []
    assert list(harness.bot.session.requests) == []


# --------------------------------------------------------------------------------------------
# legacy defect N4 -- an authenticated admin may still submit
# --------------------------------------------------------------------------------------------


async def test_an_authenticated_admin_can_still_submit(harness: Harness) -> None:
    """Legacy defect N4: aiogram 2's implicit `state=None` disabled submission once authed."""
    await harness.authenticate()
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    # the spy saw the very state legacy used to break on, on this exact update
    assert harness.raw_states == [ADMIN_AUTHED_STATE]
    assert len(harness.moderation.submissions) == 1
    assert harness.pop_request().text == texts.TXT_MEME_SENT_TO_MODERATION


def test_the_photo_handler_carries_no_state_filter() -> None:
    """Structural half of N4: there is no state filter to get wrong in the first place.

    The behavioural half above runs without `admin.router` present, which is a real gap:
    the ordering guarantee that lets a photo fall through `admin.router` in `Admin.authed`
    (and *not* fall through in `Admin.password`, §0 B4) can only be asserted where both
    routers exist, i.e. in `tests/test_admin_flow.py` and on the built dispatcher.
    """
    handler = next(h for h in router.message.handlers if h.callback is submit_meme)

    assert not any(isinstance(f.callback, StateFilter) for f in handler.filters or ())


def test_no_handler_in_the_slice_carries_a_state_filter() -> None:
    """`/start` and the fallback are stateless for the same reason the photo handler is."""
    for observed in (router.message, fallback_router.message):
        for handler in observed.handlers:
            assert not any(isinstance(f.callback, StateFilter) for f in handler.filters or ())


# --------------------------------------------------------------------------------------------
# /start
# --------------------------------------------------------------------------------------------


async def test_start_greets_in_private(harness: Harness) -> None:
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_text_message("/start"))

    request = harness.pop_request()
    assert request.chat_id == USER_ID
    assert request.text == texts.TXT_START


async def test_start_outside_private_is_not_greeted(harness: Harness) -> None:
    """Legacy scoped `/start` to private chats; nothing else in the slice claims it."""
    result = await harness.feed(
        make_text_message("/start", chat_id=GROUP_CHAT_ID, chat_type="supergroup")
    )

    assert result is UNHANDLED
    assert list(harness.bot.session.requests) == []


async def test_start_never_reaches_the_fallback(harness: Harness) -> None:
    """One reply, not two: `submission.router` is included before `fallback_router`."""
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_text_message("/start"))

    assert harness.sent_texts() == [texts.TXT_START]


# --------------------------------------------------------------------------------------------
# the fallback -- legacy defect N7
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("content", NON_PHOTO_CONTENT, ids=lambda c: next(iter(c)))
async def test_any_private_content_type_reaches_the_fallback(
    *,
    harness: Harness,
    content: dict[str, Any],
) -> None:
    """Legacy defect N7: the catch-all was `content_types=TEXT`, so stickers got silence."""
    harness.bot.add_result_for(SendMessage, ok=True)
    message = make_message_of(content)
    assert message.content_type != ContentType.PHOTO

    await harness.feed(message)

    request = harness.pop_request()
    assert request.chat_id == USER_ID
    assert request.text == texts.TXT_ANY_MESSAGE


async def test_the_fallback_ignores_a_group_message(harness: Harness) -> None:
    """A bot that answered every unmatched group message would be unusable in a group."""
    result = await harness.feed(
        make_text_message("здарова", chat_id=GROUP_CHAT_ID, chat_type="supergroup")
    )

    assert result is UNHANDLED
    assert list(harness.bot.session.requests) == []


async def test_the_fallback_does_not_see_a_photo_the_submission_handler_claimed(
    harness: Harness,
) -> None:
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    assert harness.sent_texts() == [texts.TXT_MEME_SENT_TO_MODERATION]


async def test_the_fallback_does_not_see_a_throttled_photo(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """A throttle notice is a reply; the catch-all must not add a second one behind it."""
    await settings.set("throttle_sec", WINDOW_SEC)
    harness.bot.add_result_for(SendMessage, ok=True)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())
    await harness.feed(make_photo_message())

    assert len(harness.bot.session.requests) == 2


async def test_the_fallback_answers_a_photo_the_submission_handler_declined(
    harness: Harness,
    settings: SettingsStore,
) -> None:
    """A photo in the moderation chat is `moderation`'s; in private it can never be declined.

    This pins the seam rather than a behaviour: with `moderate_chat_id` pointed at the
    submitter's own private chat, the photo handler declines and the private catch-all --
    the last router in the chain -- is what keeps the user from getting silence.
    """
    await settings.set("moderate_chat_id", USER_ID)
    harness.bot.add_result_for(SendMessage, ok=True)

    await harness.feed(make_photo_message())

    assert harness.moderation.submissions == []
    assert harness.pop_request().text == texts.TXT_ANY_MESSAGE


def test_the_fallback_has_exactly_one_handler() -> None:
    """It is the last router in the process; a second handler here would shadow nothing."""
    assert [h.callback for h in fallback_router.message.handlers] == [any_message]
    assert _observers_with_handlers(fallback_router) == {"message"}


def test_the_slice_registers_only_message_handlers() -> None:
    """`resolve_used_update_types()` must stay `{message, callback_query}` (§10.4)."""
    assert router.resolve_used_update_types() == ["message"]
    assert fallback_router.resolve_used_update_types() == ["message"]
