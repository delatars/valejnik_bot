"""Coalesced, paced repainting of the vote keyboard (§5.5).

Two layers, and both are load-bearing:

* **per-card coalescing** -- `_dirty` maps a card to the *newest* render state, overwriting the
  previous one. A burst of N votes on one card therefore costs ~1 `editMessageReplyMarkup`, and an
  intermediate tally is never transmitted.
* **per-chat pacing** -- one `asyncio.Task` per moderation chat, sleeping `min_interval_sec`
  between edits. Telegram's rate limit is *per chat*, so debouncing per card alone would still
  allow N edits/second whenever N cards are hot in the same chat, which is precisely the situation
  a busy moderation chat produces.

Task handles live in `_tasks` for the whole life of the task. Dropping one would be a dangling
task (ruff `RUF006` fails CI on it) and would make `close()` unable to stop the coalescer at
shutdown -- the legacy defect #12 shape.

Failure classification is by exception **class** only, never by matching Telegram's `description`
string (§10.1): the literal text of "message is not modified" is unverified, and a design that
greps error prose breaks on a server-side wording change.

Imports `asyncio`, aiogram, `moderation.keyboards`, `common.models`. **Never imports `repo`** --
this service renders what it is handed and owns no storage.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)

from valejnik_bot.moderation import keyboards

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aiogram import Bot

    from valejnik_bot.common.models import CardRef, MemeKind

log: Final[logging.Logger] = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Render:
    """The newest known appearance of one card. Overwritten in place, never queued."""

    kind: MemeKind
    counts: tuple[int, ...]
    closed: bool
    winner: int


class RedrawService:
    """The only writer of `editMessageReplyMarkup` for moderation cards."""

    def __init__(self, bot: Bot, min_interval_sec: float) -> None:
        self._bot = bot
        self._min_interval_sec = min_interval_sec
        #: card -> its newest render state. At most one entry per card, by construction.
        self._dirty: dict[CardRef, _Render] = {}
        #: chat id -> the task pacing that chat. The handle is held, never dropped (`RUF006`).
        self._tasks: dict[int, asyncio.Task[None]] = {}

    def mark(
        self,
        card: CardRef,
        kind: MemeKind,
        counts: Sequence[int],
        *,
        closed: bool,
        winner: int,
    ) -> None:
        """Record that `card` should end up showing `counts`, eventually.

        Synchronous and cheap: it never touches the network, so a vote handler pays a dict write
        and returns. `closed`/`winner` are keyword-only so a positional mix-up between the two
        cannot happen at a call site.
        """
        self._dirty[card] = _Render(
            kind=kind,
            counts=tuple(counts),
            closed=closed,
            winner=winner,
        )
        if card.chat_id not in self._tasks:
            self._tasks[card.chat_id] = asyncio.create_task(
                self._pump(card.chat_id),
                name=f"redraw-{card.chat_id}",
            )

    async def flush_all(self) -> None:
        """Draw every dirty card once, ignoring pacing.

        Used by `close()` at shutdown, where a paced drain would cost `min_interval_sec` per card
        and a flood-control back-off would block SIGTERM outright. `_edit`'s retry hint is
        deliberately discarded here: shutdown never sleeps.
        """
        while self._dirty:
            card, render = self._dirty.popitem()
            await self._edit(card, render)

    async def close(self) -> None:
        """Flush the backlog, then cancel every per-chat task. Idempotent.

        Order matters: flushing first means a card whose tally changed in the final milliseconds
        before SIGTERM still ends up correct on screen. That guarantee depends on `_pump`
        keeping the card it is drawing *in* `_dirty` until the edit returns: a pump that had
        already removed it would hold the only copy in a local variable, `flush_all` would see
        an empty backlog and the cancellation below would abort the edit in flight, leaving a
        card whose FINAL tally was mid-paint showing a stale keyboard forever.
        """
        await self.flush_all()
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _pump(self, chat_id: int) -> None:
        """Drain the dirty cards of one chat, one edit per `min_interval_sec`.

        The sleep comes *before* the read, which is what turns a burst into a single edit: every
        vote that lands during the sleep overwrites `_dirty[card]` and is absorbed for free.

        **The card stays in `_dirty` for the whole duration of its edit** and is dropped only
        once the edit has returned *and* nothing newer has replaced it. Popping it up front
        instead would put the only copy of a render in a local variable for as long as the API
        call takes, and `close()`'s `flush_all()` -- or a concurrent `flush_all()` at any other
        time -- would see a chat that looks clean and cancel the pump mid-edit. The identity
        check (`is render`) is what keeps the coalescing honest in the other direction: a
        `mark()` that landed while the edit was in flight is strictly newer, so it survives and
        the loop draws it on the next pass.

        The task removes itself from `_tasks` on the way out. There is no `await` between the
        loop's final condition check and that removal, so a `mark()` can never observe a task
        that is about to disappear and skip creating its replacement.
        """
        try:
            while self._has_dirty(chat_id):
                await asyncio.sleep(self._min_interval_sec)
                item = self._peek(chat_id)
                if item is None:
                    # `flush_all()` drained the chat while this task was sleeping.
                    continue
                card, render = item
                retry_after = await self._edit(card, render)
                if self._dirty.get(card) is render:
                    del self._dirty[card]
                if retry_after is None:
                    continue
                # Flood control: honour the server's own delay. The card is back in `_dirty`
                # unless something fresher took its place, which is exactly what we want.
                self._dirty.setdefault(card, render)
                await asyncio.sleep(retry_after)
        finally:
            if self._tasks.get(chat_id) is asyncio.current_task():
                del self._tasks[chat_id]

    def _has_dirty(self, chat_id: int) -> bool:
        return any(card.chat_id == chat_id for card in self._dirty)

    def _peek(self, chat_id: int) -> tuple[CardRef, _Render] | None:
        """One dirty card of `chat_id`, in arbitrary order (§5.5), left **in** `_dirty`.

        Deliberately not a pop: see `_pump`. The caller removes the entry after its edit, and
        only if the entry is still the one it drew.
        """
        card = next((known for known in self._dirty if known.chat_id == chat_id), None)
        if card is None:
            return None
        return card, self._dirty[card]

    async def _edit(self, card: CardRef, render: _Render) -> float | None:
        """Send one `editMessageReplyMarkup`. Returns seconds to back off, or `None` if settled.

        Addressed by `chat_id`/`message_id` rather than through a `Message` shortcut, because the
        vote that triggered this redraw may have arrived on an `InaccessibleMessage` (§5.7) that
        carries no shortcut at all.
        """
        try:
            await self._bot.edit_message_reply_markup(
                chat_id=card.chat_id,
                message_id=card.message_id,
                reply_markup=keyboards.render(
                    render.kind,
                    render.counts,
                    closed=render.closed,
                    winner=render.winner,
                ),
            )
        except TelegramRetryAfter as exc:
            log.info("redraw of %s is flood-limited for %s s", card, exc.retry_after)
            return float(exc.retry_after)
        except (TelegramNotFound, TelegramForbiddenError):
            # The card was deleted or the bot lost the chat. Nothing to repaint, ever again.
            log.info("dropping the redraw of %s: the card is unreachable", card)
        except TelegramBadRequest:
            # Benign and expected -- most often an edit that changes nothing. Never matched on
            # its description text (§10.1); the class is the whole classification.
            log.debug("benign redraw failure on %s", card, exc_info=True)
        except TelegramAPIError:
            # Anything else Telegram can raise. Swallowed so one bad card cannot kill the pacing
            # task and silently freeze every other card in the same chat.
            log.warning("redraw of %s failed", card, exc_info=True)
        return None
