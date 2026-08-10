"""The `v:<option>` callback payload, and what a real Dispatcher does with a bad one.

Two separate claims are tested here, and the second is the one that matters operationally:

1. **The payload is `"v:0"` -- three bytes.** The ticket is identified by the card message,
   so nothing else needs to travel in `callback_data`. That leaves 61 of Telegram's 64 bytes
   unused, which is the margin that makes the design safe against a future field.
2. **A malformed payload produces a clean non-match, not an exception.** `CallbackQueryFilter`
   catches `TypeError` and `ValueError` (pydantic's `ValidationError` is a `ValueError`) and
   returns `False`. Every rejection mode of §3.8 is therefore driven through a real
   `Dispatcher.feed_update` and asserted to come back as `UNHANDLED` with nothing raised --
   an anonymous stranger typing a crafted `callback_data` must not be able to spam the error
   handler, let alone kill an update.

The dispatcher here is deliberately hand-built rather than taken from `make_dispatcher`:
this unit is the *pure* moderation layer and its tests must not depend on the composition
root, on Redis or on any service.

Note that `Vote(o=9999)` is a perfectly valid payload. The option **range** is not a routing
concern -- it is checked server-side in `lua/vote.lua` against the ticket's own `nopts`.
"""

from __future__ import annotations

import ast
import datetime as dt
import inspect
from typing import TYPE_CHECKING, Any, Final

import pytest
from aiogram import Dispatcher, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.filters.callback_data import MAX_CALLBACK_LENGTH
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from valejnik_bot.moderation import callbacks
from valejnik_bot.moderation.callbacks import Vote

if TYPE_CHECKING:
    from tests.mocked_bot import MockedBot

#: Payloads the filter must reject, with the exception `CallbackData.unpack` raises for each.
BAD_PAYLOADS: Final[tuple[tuple[str, str], ...]] = (
    ("x:0", "ValueError"),  # Bad prefix ('x' != 'v')
    ("v", "TypeError"),  # takes 1 arguments but 0 were given
    ("v:a", "ValidationError"),  # o: input should be a valid integer
    ("v:0:0", "TypeError"),  # takes 1 arguments but 2 were given
)

_CHAT: Final[Chat] = Chat(id=-1001234567890, type="supergroup")
_USER: Final[User] = User(id=777000123, is_bot=False, first_name="Vasya")
_DATE: Final[dt.datetime] = dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=dt.UTC)


def _update(data: str) -> Update:
    """A callback query on a card message, carrying `data` verbatim."""
    return Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb-1",
            from_user=_USER,
            chat_instance="chat-instance",
            data=data,
            message=Message(message_id=4242, date=_DATE, chat=_CHAT),
        ),
    )


@pytest.fixture
def voting_dispatcher() -> tuple[Dispatcher, list[int]]:
    """A minimal real Dispatcher whose only handler is `Vote.filter()`."""
    seen: list[int] = []
    router = Router()

    @router.callback_query(Vote.filter())
    async def _on_vote(query: CallbackQuery, callback_data: Vote) -> str:
        seen.append(callback_data.o)
        return "handled"

    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher, seen


# ---------------------------------------------------------------------------
# The payload itself
# ---------------------------------------------------------------------------


def test_pack_is_exactly_three_bytes() -> None:
    packed = Vote(o=0).pack()
    assert packed == "v:0"
    assert len(packed.encode()) == 3


@pytest.mark.parametrize("option", [0, 1, 5, 9, 42, 9999])
def test_round_trip(option: int) -> None:
    assert Vote.unpack(Vote(o=option).pack()) == Vote(o=option)
    assert Vote.unpack(f"v:{option}").o == option


def test_prefix_is_v() -> None:
    assert Vote.__prefix__ == "v"
    assert Vote(o=7).pack().startswith("v:")


def test_even_an_absurd_option_fits_the_callback_budget() -> None:
    """Nothing in this payload can ever approach 64 bytes; the range check is server-side."""
    assert len(Vote(o=2**62).pack().encode()) < MAX_CALLBACK_LENGTH


def test_out_of_range_options_are_not_a_routing_concern() -> None:
    assert Vote.unpack("v:9999").o == 9999
    assert Vote.unpack("v:-1").o == -1


# ---------------------------------------------------------------------------
# Through a real Dispatcher
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("option", [0, 3, 5])
async def test_a_valid_payload_reaches_the_handler(
    bot: MockedBot,
    voting_dispatcher: tuple[Dispatcher, list[int]],
    option: int,
) -> None:
    dispatcher, seen = voting_dispatcher
    result = await dispatcher.feed_update(bot, _update(f"v:{option}"))
    assert result == "handled"
    assert seen == [option]


@pytest.mark.parametrize(("payload", "_exception"), BAD_PAYLOADS)
async def test_a_malformed_payload_is_unhandled_and_raises_nothing(
    bot: MockedBot,
    voting_dispatcher: tuple[Dispatcher, list[int]],
    payload: str,
    _exception: str,
) -> None:
    dispatcher, seen = voting_dispatcher
    result = await dispatcher.feed_update(bot, _update(payload))
    assert result is UNHANDLED
    assert seen == []


@pytest.mark.parametrize(("payload", "exception"), BAD_PAYLOADS)
def test_the_rejection_modes_are_the_ones_the_filter_catches(payload: str, exception: str) -> None:
    """`CallbackQueryFilter` catches `TypeError` and `ValueError` -- and nothing else."""
    with pytest.raises((TypeError, ValueError)) as raised:
        Vote.unpack(payload)
    assert type(raised.value).__name__ == exception


async def test_an_empty_payload_is_unhandled(
    bot: MockedBot,
    voting_dispatcher: tuple[Dispatcher, list[int]],
) -> None:
    dispatcher, _seen = voting_dispatcher
    assert await dispatcher.feed_update(bot, _update("")) is UNHANDLED


async def test_a_foreign_prefix_never_reaches_the_handler(
    bot: MockedBot,
    voting_dispatcher: tuple[Dispatcher, list[int]],
) -> None:
    """Another slice's callback data must fall through this router untouched."""
    dispatcher, seen = voting_dispatcher
    assert await dispatcher.feed_update(bot, _update("admin:queue")) is UNHANDLED
    assert seen == []


# ---------------------------------------------------------------------------
# The module's own contract (§2.4): routing must not touch a Russian string
# ---------------------------------------------------------------------------


def test_callbacks_module_imports_only_aiogram() -> None:
    tree = ast.parse(inspect.getsource(callbacks))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {"__future__", "aiogram.filters.callback_data"}


def test_callbacks_module_holds_no_cyrillic() -> None:
    source = inspect.getsource(callbacks)
    assert not any("Ѐ" <= char <= "ӿ" for char in source)


def test_vote_is_the_only_public_name() -> None:
    public: dict[str, Any] = {
        name: value for name, value in vars(callbacks).items() if not name.startswith("_")
    }
    assert set(public) == {"annotations", "CallbackData", "Vote"}
