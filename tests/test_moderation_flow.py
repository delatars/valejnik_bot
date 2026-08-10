"""U12 -- the moderation router driven through a real `Dispatcher.feed_update`.

Everything here goes through the genuine wiring: a real `Dispatcher`, the real
`CallbackAnswerMiddleware`, the real `moderation.router`, the real `ModerationService`,
the real `CardRepo` over `fakeredis[lua]` running the real `vote.lua`. The only stand-in is
`MockedBot`, and even that runs aiogram's own `check_response`. Nothing is patched.

Four contracts are pinned, and each of them is a legacy bug that used to be reachable:

1. **Both entry points emit byte-exact requests.** Entry A is a `sendMessage` whose text *is*
   `TXT_GROUP_POLL_QUESTION`, replying to the human's photo, with five one-per-row buttons whose
   labels are `TXT_GROUP_POLL_OPTIONS` verbatim. Entry B is a single `sendPhoto` carrying the
   attribution caption -- including the double colon of typo T2 and the literal `@None` for a
   user with no username -- and six buttons. Legacy sent entry B as *two* messages; the emitted
   attribution bytes are unchanged, only the message count is.
2. **The verdict reaches the chat the meme came from**, per kind: a group card answers into the
   moderation chat replying to the original photo, a user card answers into the *submitter's*
   chat replying to their own message. The target is read from the ticket hash, never from the
   callback payload.
3. **A late click is inert and says so.** `vote.lua` returns `closed` and the router answers
   `TXT_VOTE_CLOSED`; the keyboard is edited rather than removed (§5.6), so the tally survives
   as the audit record and re-clicking converges.
4. **A single-size photo does not raise** (legacy bug #7: `message.photo[1]` published the
   second-smallest thumbnail for the bot's entire life and blew up on a one-size photo).

Two mechanical notes that will bite anyone editing this file:

* **`MockedBot` is a LIFO stack** (§11.1). `add_result_for` appends and `make_request` pops from
  the right, so results are registered in *reverse* call order and `get_request()` returns the
  newest request first. The finalising vote makes two calls -- `sendMessage` (the verdict) then
  `answerCallbackQuery` (the middleware's `finally`) -- so its results go in as answer-then-
  message. A stray `cq.answer()` in a handler announces itself here as
  `IndexError: pop from an empty deque`.
* **The redraw is asynchronous.** `RedrawService.mark()` only writes a dict and spawns a per-chat
  pacing task. This module builds it with an interval no test can outlive, so an edit is *never*
  emitted behind an assertion's back; the tests that care about the repaint call `flush_all()`
  themselves, and the fixture drains whatever is left on teardown.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import TYPE_CHECKING, Any, Final

import pytest
from aiogram import Dispatcher
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage, SendPhoto
from aiogram.types import (
    CallbackQuery,
    Chat,
    InaccessibleMessage,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    Update,
    User,
)

from valejnik_bot import texts
from valejnik_bot.common import keys
from valejnik_bot.common.middlewares import setup_middlewares
from valejnik_bot.common.models import (
    QUEUE_FIELD_SEP,
    CardRef,
    MemeKind,
    QueueItem,
    Submission,
    SubmitterInfo,
)
from valejnik_bot.moderation import keyboards
from valejnik_bot.moderation.kinds import ANSWERS, OPTIONS
from valejnik_bot.moderation.redraw import RedrawService
from valejnik_bot.moderation.repo import CardRepo
from valejnik_bot.moderation.router import router
from valejnik_bot.moderation.service import ModerationService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from redis.asyncio import Redis

    from tests.conftest import BootFactory
    from tests.mocked_bot import MockedBot
    from valejnik_bot.common.settings_store import SettingsStore

#: The configured moderation chat. Negative, like every real supergroup.
MOD_CHAT_ID: Final[int] = -1001234567890
#: A chat that is emphatically not the moderation chat.
OTHER_CHAT_ID: Final[int] = -1009876543210
#: A submitter's private chat: for a one-to-one chat Telegram uses the user's own id.
SUBMITTER_CHAT_ID: Final[int] = 777000123

#: The human's photo in the moderation chat (entry A) -- the card replies to it.
PHOTO_MSG_ID: Final[int] = 4242
#: The submitter's own message (entry B) -- the verdict replies to it.
SUBMITTER_MSG_ID: Final[int] = 99
#: The card message the bot posts. Together with its chat it *is* the ticket identity.
CARD_MSG_ID: Final[int] = 5150
#: A message id for verdicts and other bot replies, so they never collide with the card.
REPLY_MSG_ID: Final[int] = 6000

VOTER_ONE: Final[int] = 111000111
VOTER_TWO: Final[int] = 222000222
VOTER_THREE: Final[int] = 333000333

DATE: Final[dt.datetime] = dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=dt.UTC)

#: `vote_threshold` defaults to 2, so two distinct voters close a card. Pinned, not assumed.
THRESHOLD: Final[int] = 2

#: A redraw interval no test can outlive: the pacing task parks and never edits unnoticed.
REDRAW_NEVER_SEC: Final[float] = 3600.0

#: How long a slowed `MockedSession` takes to answer, for the one test that needs an edit to be
#: provably in flight while `close()` runs. Short enough to keep the suite instant.
EDIT_LATENCY_SEC: Final[float] = 0.2

#: The approve slot. Winning it is what makes `vote.lua` `LPUSH` onto `vb:q:pending`.
APPROVE: Final[int] = 0
#: The last group option ("на редактирование") -- a non-approving winner.
GROUP_REJECT: Final[int] = 4
#: The last user option -- a non-approving winner unique to the six-option table.
USER_REJECT: Final[int] = 5

# --------------------------------------------------------------------------------------------
# Builders
# --------------------------------------------------------------------------------------------


def photo_message(
    *,
    chat_id: int = MOD_CHAT_ID,
    message_id: int = PHOTO_MSG_ID,
    sizes: int = 3,
    user_id: int = SUBMITTER_CHAT_ID,
) -> Message:
    """A photo message with `sizes` thumbnails, smallest first, as Telegram sends them.

    The file ids are distinct and ordered so `photo[-1]` is provably the largest and
    `photo[1]` -- legacy's index -- is provably not.
    """
    return Message(
        message_id=message_id,
        date=DATE,
        chat=Chat(id=chat_id, type="supergroup"),
        from_user=User(id=user_id, is_bot=False, first_name="Vasya"),
        photo=[
            PhotoSize(
                file_id=f"FILE-{index}",
                file_unique_id=f"uniq-{index}",
                width=100 * (index + 1),
                height=100 * (index + 1),
            )
            for index in range(sizes)
        ],
    )


def text_message(*, chat_id: int = MOD_CHAT_ID) -> Message:
    """A message with no photo at all -- the moderation router must not claim it."""
    return Message(
        message_id=PHOTO_MSG_ID,
        date=DATE,
        chat=Chat(id=chat_id, type="supergroup"),
        from_user=User(id=SUBMITTER_CHAT_ID, is_bot=False, first_name="Vasya"),
        text="just talking",
    )


def sent_message(*, chat_id: int, message_id: int) -> Message:
    """What `MockedBot` hands back from a successful `sendMessage` / `sendPhoto`."""
    return Message(
        message_id=message_id,
        date=DATE,
        chat=Chat(id=chat_id, type="supergroup"),
    )


def vote_update(
    update_id: int,
    *,
    option: int,
    voter: int,
    chat_id: int = MOD_CHAT_ID,
    message_id: int = CARD_MSG_ID,
) -> Update:
    """A click on button `option` of the card at `(chat_id, message_id)`."""
    return Update(
        update_id=update_id,
        callback_query=CallbackQuery(
            id=f"cb-{update_id}",
            from_user=User(id=voter, is_bot=False, first_name="Voter"),
            chat_instance="chat-instance",
            data=f"v:{option}",
            message=sent_message(chat_id=chat_id, message_id=message_id),
        ),
    )


def submitted_photo() -> Message:
    """The photo a user sent from their own chat -- the source of entry B's `file_id`."""
    return photo_message(chat_id=SUBMITTER_CHAT_ID, message_id=SUBMITTER_MSG_ID)


def submission(*, username: str | None = None, last_name: str | None = None) -> Submission:
    """A `Submission` as `submission/router.py` will hand it to the port.

    Built from a real photo message so the `file_id` that ends up on the wire is literally
    `message.photo[-1].file_id` and not a hand-written string -- the largest size, never
    legacy's `photo[1]`.

    The defaults are the interesting case: a user with neither a username nor a last name, whose
    attribution renders the literal `@None` / `LastName: None` that §8.1 keeps on purpose.
    """
    source = submitted_photo()
    assert source.photo
    return Submission(
        file_id=source.photo[-1].file_id,
        origin_chat_id=SUBMITTER_CHAT_ID,
        origin_msg_id=SUBMITTER_MSG_ID,
        submitter=SubmitterInfo(
            user_id=SUBMITTER_CHAT_ID,
            is_bot=False,
            first_name="Vasya",
            last_name=last_name,
            username=username,
        ),
    )


# --------------------------------------------------------------------------------------------
# Assertion helpers
# --------------------------------------------------------------------------------------------


def pop_request[Method](bot: MockedBot, method: type[Method]) -> Method:
    """Pop the newest request off `MockedBot`'s LIFO stack and narrow it to `method`.

    `get_request` is annotated `TelegramMethod[TelegramType]` with the type variable in the
    return position only, so mypy cannot solve it at the call site; binding through `object`
    and narrowing with `isinstance` is what keeps `--strict` happy without a `cast`.
    """
    request: object = bot.get_request()
    assert isinstance(request, method)
    return request


def markup_of(reply_markup: object) -> InlineKeyboardMarkup:
    """Narrow a request's `reply_markup` to an inline keyboard."""
    assert isinstance(reply_markup, InlineKeyboardMarkup)
    return reply_markup


def labels_of(reply_markup: object) -> list[str]:
    """The button texts, asserting one button per row on the way (`adjust(1)`)."""
    markup = markup_of(reply_markup)
    assert all(len(row) == 1 for row in markup.inline_keyboard)
    return [row[0].text for row in markup.inline_keyboard]


def payloads_of(reply_markup: object) -> list[str | None]:
    """The `callback_data` of every button, in order."""
    markup = markup_of(reply_markup)
    return [button.callback_data for row in markup.inline_keyboard for button in row]


async def count_of(redis: Redis, card: CardRef, option: int) -> int:
    """The stored tally for one option, read straight out of the ticket hash."""
    raw = await redis.hget(keys.ticket(card), f"c{option}")
    return int(raw) if raw is not None else 0


# --------------------------------------------------------------------------------------------
# Fixtures -- the real service graph over fakeredis
# --------------------------------------------------------------------------------------------


@pytest.fixture
def repo(fake_redis: Redis, boot: BootFactory) -> CardRepo:
    """A real `CardRepo`, which registers the real `vote.lua` on construction."""
    settings = boot()
    return CardRepo(
        fake_redis,
        settings.ticket_ttl_open_sec,
        settings.ticket_ttl_closed_sec,
    )


@pytest.fixture
async def redraw(bot: MockedBot) -> AsyncIterator[RedrawService]:
    """A real `RedrawService` whose pacing interval no test can outlive.

    The point is determinism: `mark()` still spawns its per-chat task, but that task parks on a
    one-hour sleep, so an `editMessageReplyMarkup` can never land in the middle of another
    test's assertions and pop an unqueued response. Teardown queues exactly as many results as
    there are dirty cards and then drains them through the real `close()`.
    """
    service = RedrawService(bot, min_interval_sec=REDRAW_NEVER_SEC)
    try:
        yield service
    finally:
        for _ in range(len(service._dirty)):
            bot.add_result_for(EditMessageReplyMarkup, ok=True, result=True)
        await service.close()


@pytest.fixture
async def moderation_chat(settings: SettingsStore) -> SettingsStore:
    """The shared `SettingsStore`, with `moderate_chat_id` actually pointing somewhere."""
    await settings.set("moderate_chat_id", MOD_CHAT_ID)
    return settings


@pytest.fixture
def service(
    bot: MockedBot,
    repo: CardRepo,
    redraw: RedrawService,
    moderation_chat: SettingsStore,
) -> ModerationService:
    return ModerationService(bot, repo, redraw, moderation_chat)


@pytest.fixture
def dispatcher(
    moderation_chat: SettingsStore,
    service: ModerationService,
) -> Iterator[Dispatcher]:
    """A `Dispatcher` seeded exactly as `app.build_dispatcher` will seed it.

    Two DI keys are the whole contract with the composition root: `settings` (which
    `InModerationChat` declares) and `moderation` (which both handlers declare).

    `moderation.router` is a **module-level singleton**, and aiogram refuses to attach one
    router to two parents -- `Router.parent_router`'s setter raises `RuntimeError: Router is
    already attached to ...`. So the fixture detaches it again on teardown; without that, the
    second test in this file would fail on wiring rather than on behaviour.
    """
    dispatcher = Dispatcher(settings=moderation_chat, moderation=service)
    setup_middlewares(dispatcher)
    dispatcher.include_router(router)
    try:
        yield dispatcher
    finally:
        router._parent_router = None
        dispatcher.sub_routers.remove(router)


@pytest.fixture
async def group_card(
    bot: MockedBot,
    dispatcher: Dispatcher,
    fake_redis: Redis,
) -> CardRef:
    """Entry A, already run: the card exists and its ticket is open. Returns the `CardRef`."""
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )
    await dispatcher.feed_update(bot, Update(update_id=1, message=photo_message()))
    pop_request(bot, SendMessage)
    card = CardRef(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID)
    assert await fake_redis.exists(keys.ticket(card)) == 1
    return card


@pytest.fixture
async def user_card(
    bot: MockedBot,
    service: ModerationService,
    fake_redis: Redis,
) -> CardRef:
    """Entry B, already run.

    Driven through `ModerationService.open_user_ticket` -- the whole of `ModerationPort` --
    rather than through a `Dispatcher`, because the handler that calls it lives in
    `submission/router.py`, which is a *sibling* unit (U13) this one must not depend on. The
    card-creation half asserted below is entirely owned by the code under test here.
    """
    bot.add_result_for(
        SendPhoto,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )
    card = await service.open_user_ticket(submission())
    assert card is not None
    pop_request(bot, SendPhoto)
    assert await fake_redis.exists(keys.ticket(card)) == 1
    return card


# --------------------------------------------------------------------------------------------
# Entry A -- a photo posted directly in the moderation chat
# --------------------------------------------------------------------------------------------


async def test_a_photo_in_the_moderation_chat_posts_the_group_card(
    bot: MockedBot,
    dispatcher: Dispatcher,
) -> None:
    """The card is a text message replying to the human's photo, in that same chat."""
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    result = await dispatcher.feed_update(bot, Update(update_id=1, message=photo_message()))

    assert result is not UNHANDLED
    assert len(bot.session.requests) == 1
    request = pop_request(bot, SendMessage)
    assert request.text == texts.TXT_GROUP_POLL_QUESTION
    assert request.chat_id == MOD_CHAT_ID
    assert request.reply_to_message_id == PHOTO_MSG_ID
    assert request.disable_notification is True


async def test_the_group_card_carries_the_five_legacy_options_verbatim(
    bot: MockedBot,
    dispatcher: Dispatcher,
) -> None:
    """At zero counts the button labels *are* the legacy option strings, byte for byte."""
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    await dispatcher.feed_update(bot, Update(update_id=1, message=photo_message()))

    markup = pop_request(bot, SendMessage).reply_markup
    assert labels_of(markup) == list(texts.TXT_GROUP_POLL_OPTIONS)
    assert payloads_of(markup) == [f"v:{index}" for index in range(5)]


async def test_a_single_size_photo_does_not_raise(
    bot: MockedBot,
    dispatcher: Dispatcher,
    fake_redis: Redis,
) -> None:
    """Legacy bug #7: `message.photo[1]` raised `IndexError` on a one-size photo."""
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    await dispatcher.feed_update(
        bot,
        Update(update_id=1, message=photo_message(sizes=1)),
    )

    card = CardRef(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID)
    assert await fake_redis.hget(keys.ticket(card), "file_id") == "FILE-0"


async def test_the_ticket_stores_the_largest_photo_never_the_second_smallest(
    bot: MockedBot,
    dispatcher: Dispatcher,
    fake_redis: Redis,
) -> None:
    """The other half of legacy bug #7: `[1]` silently published the wrong thumbnail forever."""
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    await dispatcher.feed_update(
        bot,
        Update(update_id=1, message=photo_message(sizes=4)),
    )

    card = CardRef(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID)
    assert await fake_redis.hget(keys.ticket(card), "file_id") == "FILE-3"


async def test_the_group_ticket_snapshots_its_own_shape(
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    """Kind, option count, threshold and both origins are frozen into the hash at creation."""
    stored = await fake_redis.hgetall(keys.ticket(group_card))

    assert stored["kind"] == "g"
    assert int(stored["nopts"]) == len(texts.TXT_GROUP_POLL_OPTIONS)
    assert int(stored["thr"]) == THRESHOLD
    assert stored["state"] == "open"
    assert int(stored["origin_chat"]) == MOD_CHAT_ID
    assert int(stored["origin_msg"]) == PHOTO_MSG_ID
    assert int(stored["mod_chat"]) == MOD_CHAT_ID
    assert int(stored["mod_msg"]) == CARD_MSG_ID


async def test_a_photo_outside_the_moderation_chat_is_not_this_router_s_business(
    bot: MockedBot,
    dispatcher: Dispatcher,
) -> None:
    """It belongs to `submission/`; this router must let it fall through untouched."""
    result = await dispatcher.feed_update(
        bot,
        Update(update_id=1, message=photo_message(chat_id=OTHER_CHAT_ID)),
    )

    assert result is UNHANDLED
    assert len(bot.session.requests) == 0


async def test_a_text_message_in_the_moderation_chat_is_unhandled(
    bot: MockedBot,
    dispatcher: Dispatcher,
) -> None:
    """`F.photo` is what gates emptiness, so `photo[-1]` in the service is total."""
    result = await dispatcher.feed_update(bot, Update(update_id=1, message=text_message()))

    assert result is UNHANDLED
    assert len(bot.session.requests) == 0


async def test_moving_the_moderation_chat_moves_the_group_entry(
    bot: MockedBot,
    dispatcher: Dispatcher,
    moderation_chat: SettingsStore,
) -> None:
    """The filter reads the live snapshot, so `/set_moderate_channel` needs no re-registration."""
    await moderation_chat.set("moderate_chat_id", OTHER_CHAT_ID)
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=OTHER_CHAT_ID, message_id=CARD_MSG_ID),
    )

    assert (
        await dispatcher.feed_update(bot, Update(update_id=1, message=photo_message()))
    ) is UNHANDLED
    assert (
        await dispatcher.feed_update(
            bot,
            Update(update_id=2, message=photo_message(chat_id=OTHER_CHAT_ID)),
        )
    ) is not UNHANDLED
    assert pop_request(bot, SendMessage).chat_id == OTHER_CHAT_ID


# --------------------------------------------------------------------------------------------
# Entry B -- a submission from outside, via ModerationPort
# --------------------------------------------------------------------------------------------


async def test_a_user_submission_posts_one_photo_card(
    bot: MockedBot,
    service: ModerationService,
) -> None:
    """Legacy sent a bare photo and then a poll replying to it; this is one request."""
    bot.add_result_for(
        SendPhoto,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    card = await service.open_user_ticket(submission())

    assert card == CardRef(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID)
    assert len(bot.session.requests) == 1
    request = pop_request(bot, SendPhoto)
    source = submitted_photo()
    assert source.photo
    assert request.photo == source.photo[-1].file_id
    assert request.photo != source.photo[1].file_id  # legacy's index, on a 3-size photo
    assert request.chat_id == MOD_CHAT_ID
    assert request.disable_notification is True


async def test_the_user_card_carries_the_six_legacy_options_verbatim(
    bot: MockedBot,
    service: ModerationService,
) -> None:
    bot.add_result_for(
        SendPhoto,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    await service.open_user_ticket(submission())

    markup = pop_request(bot, SendPhoto).reply_markup
    assert labels_of(markup) == list(texts.TXT_USERS_POLL_OPTIONS)
    assert payloads_of(markup) == [f"v:{index}" for index in range(6)]


async def test_the_attribution_caption_is_the_legacy_bytes(
    bot: MockedBot,
    service: ModerationService,
) -> None:
    """Composed from `texts` only -- and the composition itself is what is pinned here.

    The two structural assertions below are the regressions the golden bytes exist to prevent:
    the prefix already ends in `": "` and the template appends another `":"` (typo T2), and a
    user with neither a username nor a last name renders the literal `None` in three places.
    Both are emitted output, not internal detail (§8.1).
    """
    bot.add_result_for(
        SendPhoto,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    await service.open_user_ticket(submission())

    caption = pop_request(bot, SendPhoto).caption
    assert caption == texts.TXT_USERS_POLL_QUESTION.format(
        prefix=texts.TXT_USERS_POLL_QUESTION_PREFIX,
        username=None,
        is_bot=texts.TXT_NO,
        last_name=None,
        first_name="Vasya",
    )
    assert caption is not None
    assert ": : @None" in caption
    assert "UserName: None" in caption
    assert "LastName: None" in caption
    assert caption.startswith(texts.TXT_USERS_POLL_QUESTION_PREFIX)


async def test_a_named_submitter_renders_their_handle(
    bot: MockedBot,
    service: ModerationService,
) -> None:
    bot.add_result_for(
        SendPhoto,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
    )

    await service.open_user_ticket(submission(username="vasya", last_name="Pupkin"))

    caption = pop_request(bot, SendPhoto).caption
    assert caption is not None
    assert ": : @vasya" in caption
    assert "UserName: vasya" in caption
    assert "LastName: Pupkin" in caption


async def test_the_user_ticket_remembers_the_submitter_s_own_chat(
    user_card: CardRef,
    fake_redis: Redis,
) -> None:
    """This is what lets the verdict find its way back out of the moderation chat."""
    stored = await fake_redis.hgetall(keys.ticket(user_card))

    assert stored["kind"] == "u"
    assert int(stored["nopts"]) == len(texts.TXT_USERS_POLL_OPTIONS)
    assert int(stored["origin_chat"]) == SUBMITTER_CHAT_ID
    assert int(stored["origin_msg"]) == SUBMITTER_MSG_ID
    assert int(stored["submitter"]) == SUBMITTER_CHAT_ID


# --------------------------------------------------------------------------------------------
# Voting -- the three tallying answers
# --------------------------------------------------------------------------------------------


async def test_a_first_vote_is_accepted_and_counted(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(
        bot,
        vote_update(2, option=GROUP_REJECT, voter=VOTER_ONE),
    )

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED
    assert await count_of(fake_redis, group_card, GROUP_REJECT) == 1


async def test_clicking_the_same_option_again_withdraws_the_vote(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, vote_update(2, option=1, voter=VOTER_ONE))
    await dispatcher.feed_update(bot, vote_update(3, option=1, voter=VOTER_ONE))

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_WITHDRAWN
    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED
    assert await count_of(fake_redis, group_card, 1) == 0


async def test_clicking_another_option_moves_the_vote(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, vote_update(2, option=1, voter=VOTER_ONE))
    await dispatcher.feed_update(bot, vote_update(3, option=2, voter=VOTER_ONE))

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_REVOTED
    assert await count_of(fake_redis, group_card, 1) == 0
    assert await count_of(fake_redis, group_card, 2) == 1


async def test_a_non_final_vote_costs_no_synchronous_api_call_but_the_answer(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
) -> None:
    """The repaint is coalesced and paced; only the toast is emitted inline."""
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, vote_update(2, option=1, voter=VOTER_ONE))

    assert len(bot.session.requests) == 1
    assert isinstance(bot.get_request(), AnswerCallbackQuery)


# --------------------------------------------------------------------------------------------
# Voting -- the rejections
# --------------------------------------------------------------------------------------------


async def test_a_vote_on_a_card_with_no_ticket_says_the_meme_is_gone(
    bot: MockedBot,
    dispatcher: Dispatcher,
) -> None:
    """Tickets expire (7 days open, 1 day closed); a click on an expired card is not an error."""
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, vote_update(2, option=0, voter=VOTER_ONE))

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_GONE
    assert len(bot.session.requests) == 0


async def test_a_forged_option_index_answers_exactly_like_a_missing_card(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    """`Vote(o=9999)` packs fine; the range check is server-side against the ticket's `nopts`.

    Answering `badopt` the same as `gone` is deliberate: a stranger poking crafted payloads
    learns nothing about whether the ticket exists.
    """
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, vote_update(2, option=9999, voter=VOTER_ONE))

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_GONE
    assert await fake_redis.hget(keys.ticket(group_card), "state") == "open"
    assert await fake_redis.exists(keys.ticket_votes(group_card)) == 0


async def test_a_callback_with_no_message_is_answered_and_touches_nothing(
    bot: MockedBot,
    dispatcher: Dispatcher,
) -> None:
    """Inline mode only, and this bot has none -- but the spinner must still stop (§5.7)."""
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb-2",
            from_user=User(id=VOTER_ONE, is_bot=False, first_name="Voter"),
            chat_instance="chat-instance",
            data="v:0",
        ),
    )

    await dispatcher.feed_update(bot, update)

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_GONE


async def test_a_vote_on_an_inaccessible_card_still_counts(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    """Cards older than ~48 h arrive as `InaccessibleMessage`, which has `chat` and `message_id`.

    That is the whole reason the ticket metadata lives in Redis instead of being re-read off
    the card: voting on an old card needs no `isinstance` narrowing and keeps working (§5.7).
    """
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb-2",
            from_user=User(id=VOTER_ONE, is_bot=False, first_name="Voter"),
            chat_instance="chat-instance",
            data="v:1",
            message=InaccessibleMessage(
                chat=Chat(id=MOD_CHAT_ID, type="supergroup"),
                message_id=CARD_MSG_ID,
                date=0,
            ),
        ),
    )

    await dispatcher.feed_update(bot, update)

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED
    assert await count_of(fake_redis, group_card, 1) == 1


@pytest.mark.parametrize("payload", ["x:0", "v", "v:a", "v:0:0", ""])
async def test_a_malformed_payload_never_reaches_this_router(
    bot: MockedBot,
    dispatcher: Dispatcher,
    payload: str,
) -> None:
    """A crafted `callback_data` is a clean non-match, not an exception and not an answer."""
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb-2",
            from_user=User(id=VOTER_ONE, is_bot=False, first_name="Voter"),
            chat_instance="chat-instance",
            data=payload,
            message=sent_message(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID),
        ),
    )

    assert await dispatcher.feed_update(bot, update) is UNHANDLED
    assert len(bot.session.requests) == 0


# --------------------------------------------------------------------------------------------
# The verdict -- to the right chat, for each kind
# --------------------------------------------------------------------------------------------


async def close_group_card(bot: MockedBot, dispatcher: Dispatcher, option: int) -> SendMessage:
    """Drive a group card to its verdict and return the verdict request.

    The finalising vote makes two calls -- `sendMessage` then `answerCallbackQuery` -- so the
    results go in reverse (§11.1), and the requests come back newest-first.
    """
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    await dispatcher.feed_update(bot, vote_update(2, option=option, voter=VOTER_ONE))
    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED

    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=MOD_CHAT_ID, message_id=REPLY_MSG_ID),
    )
    await dispatcher.feed_update(bot, vote_update(3, option=option, voter=VOTER_TWO))
    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED
    return pop_request(bot, SendMessage)


async def close_user_card(
    bot: MockedBot,
    dispatcher: Dispatcher,
    option: int,
) -> SendMessage:
    """The same, for a user card. The verdict leaves the moderation chat entirely."""
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    await dispatcher.feed_update(bot, vote_update(2, option=option, voter=VOTER_ONE))
    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED

    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
    bot.add_result_for(
        SendMessage,
        ok=True,
        result=sent_message(chat_id=SUBMITTER_CHAT_ID, message_id=REPLY_MSG_ID),
    )
    await dispatcher.feed_update(bot, vote_update(3, option=option, voter=VOTER_TWO))
    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_ACCEPTED
    return pop_request(bot, SendMessage)


@pytest.mark.parametrize("option", [APPROVE, GROUP_REJECT])
async def test_a_group_verdict_goes_back_into_the_moderation_chat(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    option: int,
) -> None:
    """Replying to the human's own photo, with the group `ANSWERS` entry for the winner."""
    verdict = await close_group_card(bot, dispatcher, option)

    assert verdict.chat_id == MOD_CHAT_ID
    assert verdict.reply_to_message_id == PHOTO_MSG_ID
    assert verdict.text == texts.TXT_GROUP_POLL_ANSWERS[option]
    assert verdict.disable_notification is True


@pytest.mark.parametrize("option", [APPROVE, USER_REJECT])
async def test_a_user_verdict_goes_to_the_submitter_not_the_moderators(
    bot: MockedBot,
    dispatcher: Dispatcher,
    user_card: CardRef,
    option: int,
) -> None:
    """The chat and the reply target both come from the ticket hash, never from the click."""
    verdict = await close_user_card(bot, dispatcher, option)

    assert verdict.chat_id == SUBMITTER_CHAT_ID
    assert verdict.reply_to_message_id == SUBMITTER_MSG_ID
    assert verdict.text == texts.TXT_USERS_POLL_ANSWERS[option]
    assert verdict.disable_notification is True


async def test_the_two_kinds_have_their_own_answers_table(
    bot: MockedBot,
    dispatcher: Dispatcher,
    user_card: CardRef,
) -> None:
    """Option 5 exists only on a user card, so picking the wrong table would `IndexError`."""
    verdict = await close_user_card(bot, dispatcher, USER_REJECT)

    assert len(texts.TXT_GROUP_POLL_ANSWERS) <= USER_REJECT
    assert verdict.text == texts.TXT_USERS_POLL_ANSWERS[USER_REJECT]


async def test_approving_a_meme_enqueues_it_exactly_once(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    """The `LPUSH` happens inside the same `EVALSHA` that flipped the state (§5.1 step 3)."""
    await close_group_card(bot, dispatcher, APPROVE)

    assert await fake_redis.llen(keys.queue_pending()) == 1
    payload: object = await fake_redis.lindex(keys.queue_pending(), 0)
    assert isinstance(payload, str)
    assert payload.split(QUEUE_FIELD_SEP) == [
        "FILE-2",
        str(MOD_CHAT_ID),
        str(PHOTO_MSG_ID),
        str(MOD_CHAT_ID),
        str(CARD_MSG_ID),
    ]
    # The worker's own decoder must accept what the script wrote -- five fields, no more.
    assert QueueItem.decode(payload).card == group_card


async def test_rejecting_a_meme_enqueues_nothing(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    await close_group_card(bot, dispatcher, GROUP_REJECT)

    assert await fake_redis.llen(keys.queue_pending()) == 0
    assert await fake_redis.hget(keys.ticket(group_card), "state") == "closed"


# --------------------------------------------------------------------------------------------
# After the verdict
# --------------------------------------------------------------------------------------------


async def test_a_late_click_says_it_is_already_decided(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
) -> None:
    """The card stays clickable on purpose; inertness is a property of the data (§5.6)."""
    await close_group_card(bot, dispatcher, GROUP_REJECT)
    bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)

    await dispatcher.feed_update(bot, vote_update(4, option=1, voter=VOTER_THREE))

    assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_CLOSED
    assert len(bot.session.requests) == 0


async def test_repeated_late_clicks_converge(
    bot: MockedBot,
    dispatcher: Dispatcher,
    group_card: CardRef,
    fake_redis: Redis,
) -> None:
    """Idempotent by construction: `closed` returns the stored winner and the final counts."""
    await close_group_card(bot, dispatcher, GROUP_REJECT)

    for update_id in range(4, 8):
        bot.add_result_for(AnswerCallbackQuery, ok=True, result=True)
        await dispatcher.feed_update(
            bot,
            vote_update(update_id, option=APPROVE, voter=VOTER_THREE),
        )
        assert pop_request(bot, AnswerCallbackQuery).text == texts.TXT_VOTE_CLOSED

    assert await count_of(fake_redis, group_card, APPROVE) == 0
    assert await count_of(fake_redis, group_card, GROUP_REJECT) == THRESHOLD
    assert await fake_redis.llen(keys.queue_pending()) == 0


async def test_the_final_repaint_ticks_the_winner_and_keeps_the_tally(
    bot: MockedBot,
    dispatcher: Dispatcher,
    redraw: RedrawService,
    group_card: CardRef,
) -> None:
    """The keyboard is edited, never removed: the tally is the audit record of the decision."""
    await close_group_card(bot, dispatcher, GROUP_REJECT)
    bot.add_result_for(EditMessageReplyMarkup, ok=True, result=True)

    await redraw.flush_all()

    request = pop_request(bot, EditMessageReplyMarkup)
    assert request.chat_id == group_card.chat_id
    assert request.message_id == group_card.message_id
    labels = labels_of(request.reply_markup)
    expected = [
        keyboards.label(option, THRESHOLD if index == GROUP_REJECT else 0)
        for index, option in enumerate(texts.TXT_GROUP_POLL_OPTIONS)
    ]
    expected[GROUP_REJECT] = f"{keyboards.WINNER_PREFIX}{expected[GROUP_REJECT]}"
    assert labels == expected
    assert sum(label.startswith(keyboards.WINNER_PREFIX) for label in labels) == 1


# --------------------------------------------------------------------------------------------
# Table sanity -- the router's answer map must stay total
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(OPTIONS))
def test_every_option_has_an_answer(kind: MemeKind) -> None:
    """Picking the winner indexes `ANSWERS[kind]`; a shorter table would be an `IndexError`."""
    assert len(ANSWERS[kind]) == len(OPTIONS[kind])


async def test_close_delivers_a_final_tally_whose_edit_was_already_in_flight(
    bot: MockedBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`close()` must not abandon the card a pump is halfway through painting.

    Regression: `_pump` popped the card out of `_dirty` *before* awaiting the edit, so for the
    whole duration of the API call the only copy of that render lived in a local variable.
    `close()`'s `flush_all()` then saw an empty backlog, the cancellation that follows aborted
    the request mid-flight, and a card whose FINAL tally was being painted when SIGTERM arrived
    kept a stale keyboard forever -- exactly what `close()`'s own docstring promises not to
    happen. The window is (edit latency / `min_interval_sec`), i.e. ~20% at a 200 ms round trip.

    Here the session is slowed so the pump is provably still inside `editMessageReplyMarkup`
    when `close()` runs. `MockedSession` delays before recording anything, so an aborted attempt
    leaves no trace at all: **zero** requests is what the broken implementation produced, and at
    least one -- carrying the final, winner-marked keyboard -- is what a correct one must.
    Repainting the same card twice at shutdown is harmless (Telegram answers a no-op edit with a
    `TelegramBadRequest`, which `_edit` classifies as benign), so the count is not pinned.
    """
    original = bot.session.make_request

    async def slow_request(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(EDIT_LATENCY_SEC)
        return await original(*args, **kwargs)

    monkeypatch.setattr(bot.session, "make_request", slow_request)
    service = RedrawService(bot, min_interval_sec=EDIT_LATENCY_SEC / 10)
    card = CardRef(chat_id=MOD_CHAT_ID, message_id=CARD_MSG_ID)
    for _ in range(2):  # the pump's edit and `flush_all`'s may both land
        bot.add_result_for(EditMessageReplyMarkup, ok=True, result=True)

    service.mark(card, MemeKind.GROUP, (THRESHOLD, 0, 0, 0, 0), closed=True, winner=0)
    await asyncio.sleep(EDIT_LATENCY_SEC / 2)  # the pump is now inside the edit
    await service.close()

    delivered = list(bot.session.requests)
    bot.session.requests.clear()
    assert delivered, "the final tally never reached Telegram"
    for request in delivered:
        assert isinstance(request, EditMessageReplyMarkup)
        assert request.chat_id == card.chat_id
        assert request.message_id == card.message_id
        labels = labels_of(request.reply_markup)
        assert sum(label.startswith(keyboards.WINNER_PREFIX) for label in labels) == 1
    assert service._dirty == {}
    assert service._tasks == {}
