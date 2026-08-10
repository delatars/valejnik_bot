"""The single funnel for both card entry points, and the vote -> verdict path (§5.1).

Two ways a card is born, one way it dies:

* **entry A** -- a human posts a photo directly *in* the moderation chat. The card is a separate
  **text** message replying to that photo, so the `file_id` has to be lifted off the human's photo
  before the card exists. `message.photo[-1]` below is the second and last sanctioned `.photo`
  subscript in the tree (§13 bug 7; the other is `submission/router.py`), and the index is `-1`
  in both -- legacy's `photo[1]` published the second-smallest thumbnail for the bot's whole life
  and raised `IndexError` on a single-size photo.
* **entry B** -- a photo sent anywhere else, re-sent here as a `sendPhoto` whose caption carries
  the attribution and whose `reply_markup` carries the vote keyboard. Legacy needed two messages
  (a bare photo, then a poll replying to it); the emitted attribution bytes are unchanged.
* **the verdict** -- `handle_vote` runs one `EVALSHA`, repaints, and on the single winning call
  sends `ANSWERS[kind][winner]` back to the chat the meme came from.

Finalisation order is deliberate and is *not* an optimisation to reorder: the enqueue already
happened inside `vote.lua`, atomically with the `state: open -> closed` flip, so a crash anywhere
in this module's finalisation path loses at most a keyboard repaint or a verdict message -- never
an approved meme. That is the correct direction of failure.

Imports aiogram, `texts`, `moderation.{kinds,keyboards,repo,redraw}`, `common.*`. **Never imports
`publishing`** (the enqueue is inside the Lua script), `submission` or `admin`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from aiogram.exceptions import TelegramAPIError

from valejnik_bot import texts
from valejnik_bot.common.models import CardRef, MemeKind, TicketMeta
from valejnik_bot.moderation import keyboards
from valejnik_bot.moderation.kinds import ANSWERS, OPTIONS

if TYPE_CHECKING:
    from aiogram import Bot
    from aiogram.types import Message

    from valejnik_bot.common.models import Submission, SubmitterInfo, VoteResult
    from valejnik_bot.common.ports import ModerationPort
    from valejnik_bot.common.settings_store import SettingsStore
    from valejnik_bot.moderation.redraw import RedrawService
    from valejnik_bot.moderation.repo import CardRepo

log: Final[logging.Logger] = logging.getLogger(__name__)

#: Statuses for which `vote.lua` returns no counts and there is nothing left to draw.
NO_CARD_STATUSES: Final[frozenset[str]] = frozenset({"gone", "badopt"})

#: `submitter` of a card whose sender Telegram did not disclose (channel posts, anonymous admins).
UNKNOWN_SUBMITTER_ID: Final[int] = 0


def _zero_counts(kind: MemeKind) -> tuple[int, ...]:
    """The tally a brand-new card shows: one zero per option of `kind`.

    Derived from `OPTIONS`, never written out as `[0] * 5`, so adding an option to `texts` cannot
    desynchronise the keyboard from the `nopts` stored in the ticket hash.
    """
    return (0,) * len(OPTIONS[kind])


def _attribution(submitter: SubmitterInfo) -> str:
    """The caption of a user card.

    Contains no literal of its own -- every fragment is a constant from `texts`. Three legacy
    warts are preserved on purpose because they are emitted bytes, not internal detail (§8.1):
    the double colon (the prefix already ends in `": "` and the template appends another `":"`),
    `@None` for a user without a username, and `LastName: None` for one without a last name.
    """
    return texts.TXT_USERS_POLL_QUESTION.format(
        prefix=texts.TXT_USERS_POLL_QUESTION_PREFIX,
        username=submitter.username,
        is_bot=texts.TXT_YES if submitter.is_bot else texts.TXT_NO,
        last_name=submitter.last_name,
        first_name=submitter.first_name,
    )


class ModerationService:
    """Cards in, verdicts out. Structurally satisfies `ModerationPort` (see the check below)."""

    def __init__(
        self,
        bot: Bot,
        repo: CardRepo,
        redraw: RedrawService,
        settings: SettingsStore,
    ) -> None:
        self._bot = bot
        self._repo = repo
        self._redraw = redraw
        self._settings = settings

    async def open_group_ticket(self, message: Message) -> CardRef | None:
        """Entry A: a photo posted directly in the moderation chat.

        The card is a text message replying to `message`, so it is addressed to `message.chat.id`
        rather than to the configured `moderate_chat_id`: `reply_to_message_id` is only meaningful
        inside the chat that holds the target, and `InModerationChat` has already established that
        the two are the same value.

        Returns the new card's `CardRef`, or `None` when the photo could not be posted -- the
        caller must not claim success it did not get.
        """
        if not message.photo:
            # `F.photo` already gates this in the router; belt and braces for a direct call.
            log.warning("group entry called on a message with no photo: %s", message.message_id)
            return None
        file_id = message.photo[-1].file_id
        try:
            card_message = await self._bot.send_message(
                chat_id=message.chat.id,
                text=texts.TXT_GROUP_POLL_QUESTION,
                reply_to_message_id=message.message_id,
                reply_markup=keyboards.render(MemeKind.GROUP, _zero_counts(MemeKind.GROUP)),
                disable_notification=True,
            )
        except TelegramAPIError:
            log.warning("could not post a group card in chat %s", message.chat.id, exc_info=True)
            return None
        return await self._register(
            card_message=card_message,
            kind=MemeKind.GROUP,
            file_id=file_id,
            origin_chat_id=message.chat.id,
            origin_msg_id=message.message_id,
            submitter_id=message.from_user.id if message.from_user else UNKNOWN_SUBMITTER_ID,
        )

    async def open_user_ticket(self, submission: Submission) -> CardRef | None:
        """Entry B: a submission from outside the moderation chat.

        This is the whole of `ModerationPort`: `submission/` hands over a `Submission` and never
        learns that `moderation/` exists. Returns `None` when the card could not be posted, which
        is what stops the submitter being told their meme is under moderation when it is not.
        """
        mod_chat_id = self._settings.current.moderate_chat_id
        if not mod_chat_id:
            log.warning(
                "moderate_chat_id is unset; dropping a submission from user %s",
                submission.submitter.user_id,
            )
            return None
        try:
            card_message = await self._bot.send_photo(
                chat_id=mod_chat_id,
                photo=submission.file_id,
                caption=_attribution(submission.submitter),
                reply_markup=keyboards.render(MemeKind.USER, _zero_counts(MemeKind.USER)),
                disable_notification=True,
            )
        except TelegramAPIError:
            log.warning("could not post a user card in chat %s", mod_chat_id, exc_info=True)
            return None
        return await self._register(
            card_message=card_message,
            kind=MemeKind.USER,
            file_id=submission.file_id,
            origin_chat_id=submission.origin_chat_id,
            origin_msg_id=submission.origin_msg_id,
            submitter_id=submission.submitter.user_id,
        )

    async def handle_vote(self, card: CardRef, user_id: int, option: int) -> VoteResult:
        """One click. One `EVALSHA`, then at most a repaint and a verdict.

        The caller (`moderation/router.py`) turns the returned status into the text it assigns to
        `callback_answer.text`; this method never answers a callback query itself.
        """
        result = await self._repo.vote(card, user_id, option)
        if result.status in NO_CARD_STATUSES:
            log.debug("vote on %s by %s rejected: %s", card, user_id, result.status)
            return result
        meta = await self._repo.get(card)
        if meta is None:
            # The ticket expired between the script and this read. Nothing to render against.
            log.info("ticket %s vanished between the vote and the redraw", card)
            return result
        decided = result.status == "closed" or result.winner >= 0
        # Step 1 of finalisation: repaint with the final tally and a check mark on the winner.
        # The keyboard is edited, never removed (§5.6) -- the tally is the audit record, and a
        # closed card is inert because `vote.lua` says so, not because the buttons are gone.
        self._redraw.mark(
            card,
            meta.kind,
            result.counts,
            closed=decided,
            winner=result.winner,
        )
        if result.status == "ok" and result.winner >= 0:
            # Exactly one voter in the whole system ever reaches this line for a given card.
            log.info("verdict on %s: option %s (queued=%s)", card, result.winner, result.queued)
            await self._announce(meta, result.winner)
        else:
            # `action` is empty for a late click on a closed card, which `status` already says.
            log.debug("vote on %s by %s: %s %s", card, user_id, result.status, result.action)
        return result

    async def _register(
        self,
        *,
        card_message: Message,
        kind: MemeKind,
        file_id: str,
        origin_chat_id: int,
        origin_msg_id: int,
        submitter_id: int,
    ) -> CardRef:
        """Write the ticket hash for a card that has just been posted.

        The ticket identity is `(chat_id, message_id)` of the card message and nothing else, so a
        vote's `callback_data` needs to carry only an option index -- a user cannot forge a vote
        onto another ticket. The threshold is *snapshotted* here: `/set_threshold` therefore
        affects new cards only and can never retroactively finalise an open one.
        """
        card = CardRef(chat_id=card_message.chat.id, message_id=card_message.message_id)
        threshold = self._settings.current.vote_threshold
        await self._repo.create(
            TicketMeta(
                card=card,
                kind=kind,
                nopts=len(OPTIONS[kind]),
                threshold=threshold,
                state="open",
                winner=-1,
                file_id=file_id,
                origin_chat_id=origin_chat_id,
                origin_msg_id=origin_msg_id,
                submitter_id=submitter_id,
            )
        )
        log.info("ticket opened on %s: kind=%s threshold=%s", card, kind.value, threshold)
        return card

    async def _announce(self, meta: TicketMeta, winner: int) -> None:
        """Step 2 of finalisation: the verdict, replying to the message the meme came from.

        One expression covers both kinds because the ticket already stores the right target: a
        group card's origin is the human's photo in the moderation chat, a user card's origin is
        the submitter's own message in their own chat.

        Best-effort by design. The enqueue happened inside the same `EVALSHA` that claimed the
        win, so failing here costs a message, never a meme.
        """
        answers = ANSWERS[meta.kind]
        if not 0 <= winner < len(answers):
            log.error("winner %s out of range for a %s card on %s", winner, meta.kind, meta.card)
            return
        try:
            await self._bot.send_message(
                chat_id=meta.origin_chat_id,
                text=answers[winner],
                reply_to_message_id=meta.origin_msg_id,
                disable_notification=True,
            )
        except TelegramAPIError:
            log.warning("could not deliver the verdict for %s", meta.card, exc_info=True)


def _implements_moderation_port(service: ModerationService) -> ModerationPort:
    """Structural conformance of `ModerationService` to `ModerationPort`, checked by mypy.

    A plain annotated return, never a `cast`: a `cast` would *assert* the relationship instead of
    checking it, and the whole point of the port is that `app.py` can inject this service into
    `submission/` without either slice importing the other. If `open_user_ticket`'s signature
    drifts, this line fails `uv run mypy` rather than failing at wiring time.
    """
    return service
