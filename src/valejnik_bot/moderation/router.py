"""The two updates the moderation slice claims: a photo in the mod chat, and a vote click.

Thin by construction. Everything this module does is (a) decide which update belongs to it,
(b) turn the update into the two or three domain values `ModerationService` needs, and (c) turn
the service's answer into one of the five vote texts. There is no tally arithmetic here, no
Redis, no keyboard rendering and no knowledge of what a `MemeKind` means.

Three properties of the routing are load-bearing and are the direct closure of legacy bug #13:

* **Votes route on `Vote.filter()`**, a typed `CallbackData` whose only field is an `int`.
  Legacy routed poll updates by substring-matching the Russian poll *question* (`"Ахтунг"` was
  tested first and shadowed `"Опана"`), which is why editing a text constant could silently
  redirect a verdict. `moderation/callbacks.py` does not even import `texts`.
* **There are no Poll updates at all.** `dp.resolve_used_update_types()` over this router shape
  yields `message` and `callback_query` only, so Telegram never sends the update type legacy
  mis-routed.
* **Ticket identity is `(cq.message.chat.id, cq.message.message_id)`** -- the coordinates of the
  card the button is attached to, never anything the client supplied. A crafted `callback_data`
  can therefore address no ticket but its own card, cannot flip which `ANSWERS` table is used
  and cannot redirect a verdict. Kind, threshold, origin and `file_id` all come from the ticket
  hash (§5.7), which is also why a vote on a card old enough to arrive as an
  `InaccessibleMessage` keeps working: this module reads `chat` and `message_id` and nothing
  else, so no `isinstance` narrowing is needed.

**No handler here calls `cq.answer()`** (§0 B6). `CallbackAnswerMiddleware` owns the single
`answerCallbackQuery` and sends it from a `finally`; a handler that answered as well would emit
two requests, and `tests/test_architecture.py` rule (g) fails the build on the attempt.

Imports aiogram, `texts`, `moderation.{callbacks,service}`, `common.*`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from aiogram import F, Router

from valejnik_bot import texts
from valejnik_bot.common.filters import InModerationChat
from valejnik_bot.common.models import CardRef
from valejnik_bot.moderation.callbacks import Vote

if TYPE_CHECKING:
    # `collections.abc`, never `typing.Mapping` -- ruff UP035 fails CI on the latter.
    from collections.abc import Mapping

    from aiogram.types import CallbackQuery, Message
    from aiogram.utils.callback_answer import CallbackAnswer

    from valejnik_bot.common.models import VoteResult
    from valejnik_bot.moderation.service import ModerationService

log: Final[logging.Logger] = logging.getLogger(__name__)

#: Included by `app.py` **first**, before `admin`, `submission` and `fallback` (§2.1).
router: Final[Router] = Router(name="moderation")

#: Vote outcomes that recorded nothing, keyed by `VoteResult.status`. `badopt` -- a forged option
#: index -- deliberately answers the same as `gone`: the clicker learns nothing about the ticket.
_STATUS_TEXTS: Final[Mapping[str, str]] = {
    "gone": texts.TXT_VOTE_GONE,
    "badopt": texts.TXT_VOTE_GONE,
    "closed": texts.TXT_VOTE_CLOSED,
}

#: Vote outcomes that changed the tally, keyed by `VoteResult.action`.
_ACTION_TEXTS: Final[Mapping[str, str]] = {
    "vote": texts.TXT_VOTE_ACCEPTED,
    "revote": texts.TXT_VOTE_REVOTED,
    "unvote": texts.TXT_VOTE_WITHDRAWN,
}


def _answer_text(result: VoteResult) -> str:
    """The toast for one click. Total over every `VoteResult` the script can produce (§5.3).

    Both lookups carry a fallback rather than indexing, so a future status or action added to
    `vote.lua` degrades to an honest generic toast instead of raising `KeyError` inside a
    handler -- where the exception would reach `dp.errors` and leave the spinner turning.
    """
    if result.status != "ok":
        return _STATUS_TEXTS.get(result.status, texts.TXT_VOTE_GONE)
    return _ACTION_TEXTS.get(result.action, texts.TXT_VOTE_ACCEPTED)


@router.message(F.photo, InModerationChat())
async def on_moderation_photo(message: Message, moderation: ModerationService) -> None:
    """Entry A: a human posted a photo directly in the moderation chat (§5.1).

    `F.photo` gates emptiness, so the `message.photo[-1]` inside the service is total.
    `InModerationChat` compares chat **ids** with no `chat.type` test, which is what makes a
    group -> supergroup upgrade a non-event (legacy defect N1).

    Nothing is replied to the human: the card *is* the acknowledgement, and it is posted as a
    reply to their photo. A failure to post is logged by the service and left silent here --
    there is no success to claim.
    """
    await moderation.open_group_ticket(message)


@router.callback_query(Vote.filter())
async def on_vote(
    query: CallbackQuery,
    callback_data: Vote,
    callback_answer: CallbackAnswer,
    moderation: ModerationService,
) -> None:
    """One click on a vote button.

    The option index is the *only* thing the client contributes, and even it is range-checked
    server-side in `vote.lua` against the ticket's own `nopts` -- so `Vote(o=9999)` is a clean
    `badopt`, not an `IndexError`.

    `callback_answer.text` is assigned; `query.answer()` is never called (§0 B6).
    """
    if query.message is None:
        # Inline mode only, and this bot has none. Answer rather than fall through silently.
        log.info("vote callback %s arrived with no message attached", query.id)
        callback_answer.text = texts.TXT_VOTE_GONE
        return
    # `InaccessibleMessage` exposes `chat` and `message_id` too, so no narrowing is needed (§5.7).
    card = CardRef(chat_id=query.message.chat.id, message_id=query.message.message_id)
    result = await moderation.handle_vote(card, query.from_user.id, callback_data.o)
    callback_answer.text = _answer_text(result)
