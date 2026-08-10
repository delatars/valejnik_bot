"""A human sends a photo; the bot forwards it into moderation and says so -- entry B of §5.1.

Two handlers, and the interesting part of each one is what it deliberately does *not* do.

**`/start`** is the only greeting in the product. Private only, exactly as legacy.

**The photo handler** carries three filters -- `F.photo`, `NotModerationChat()` and
`F.chat.type.in_({private, group, supergroup})` -- and no `StateFilter` at all:

* No `StateFilter` is **legacy defect N4**. Legacy registered the submission handler with
  aiogram 2's implicit `state=None`, so the moment an admin authenticated (`Auth.settings`)
  every meme they sent stopped being a meme. aiogram 3 has no default state filter, so the
  absence here is the whole fix -- but it is only safe because `app.py` includes
  `admin.router` **before** this one (§0 B4): while the bot is waiting for the admin password
  the admin router claims every private message, so a password-typo photo still reaches
  `TXT_PASSWORD_WRONG_TYPE` (legacy defect N2) instead of being eaten as a submission.
* `NotModerationChat()` compares chat **ids**, and the chat-type set names `supergroup`
  explicitly. That is **legacy defect N1**: legacy split the two paths on `ChatTypeFilter`
  (`"group"` for moderation, `["private", "group"]` for submissions), so upgrading the
  moderation group to a supergroup made both filters miss and every photo in it vanished.
* `message.photo[-1]` is the **first** of exactly two sanctioned `.photo` subscripts in the
  tree (the other is `moderation/service.py`), and the index is `-1`, not legacy's `[1]`
  (**bug 7**: an `IndexError` on a single-size photo, and the second-smallest thumbnail
  published for the bot's entire life).

The slice talks to moderation only through `ModerationPort`; it never imports `moderation`.
When `open_user_ticket` returns `None` -- an unset or wrong `moderate_chat_id`, the bot not in
the chat -- the submitter is told **nothing** and the service logs at `WARNING` (§14.10).
Acknowledging a submission that did not happen is exactly what made legacy bug #4 a lie.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandStart

from valejnik_bot import texts
from valejnik_bot.common.filters import IsPrivate, NotModerationChat
from valejnik_bot.common.models import Submission, SubmitterInfo
from valejnik_bot.common.ratelimit import SECONDS_PER_MINUTE

if TYPE_CHECKING:
    from aiogram.types import Message

    from valejnik_bot.common.ports import ModerationPort
    from valejnik_bot.common.ratelimit import Throttle
    from valejnik_bot.common.settings_store import SettingsStore

log: Final[logging.Logger] = logging.getLogger(__name__)

#: Where a photo counts as a submission. `channel` is absent on purpose -- a channel post has
#: no submitter to throttle, attribute or reply to. Membership works because `ChatType` is a
#: `StrEnum`, so it hashes and compares as its own value (verified).
SUBMISSION_CHAT_TYPES: Final[frozenset[str]] = frozenset(
    {ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP}
)

router: Final[Router] = Router(name="submission")


def _throttle_text(throttle_sec: int) -> str:
    """Render `TXT_THROTTLED`, transcribed from legacy `handlers/messages.py:18-20` (§8.2.1).

    Contains no literal of its own: it only picks one of the two unit fragments out of `texts`.
    `tests/test_architecture.py` rule (c) walks every **non-docstring** `ast.Constant` in `src/`
    and fails on any Cyrillic codepoint in one -- docstrings are exempt there by design, which
    is why `moderation/router.py` may quote the two legacy poll questions in its own.

    Both legacy warts are preserved because they are emitted bytes (§8.1, T4): the unit
    fragment is always the same plural-less form whatever `n` is, and the minutes branch
    floor-divides the remainder away, so a 90-second window renders as one minute rather
    than as one minute and thirty seconds. `tests/test_submission_flow.py` pins the five
    renderings the spec names, byte for byte.
    """
    minutes = throttle_sec // SECONDS_PER_MINUTE
    fragment = texts.TXT_THROTTLE_UNIT_SECONDS if minutes == 0 else texts.TXT_THROTTLE_UNIT_MINUTES
    return texts.TXT_THROTTLED.format(
        val=fragment.format(n=throttle_sec if minutes == 0 else minutes)
    )


@router.message(CommandStart(), IsPrivate())
async def start(message: Message) -> None:
    """`/start` in a private chat. The only handler in the slice that reads no state at all."""
    await message.answer(texts.TXT_START)


@router.message(
    F.photo,
    NotModerationChat(),
    F.chat.type.in_(SUBMISSION_CHAT_TYPES),
)
async def submit_meme(
    message: Message,
    settings: SettingsStore,
    throttle: Throttle,
    moderation: ModerationPort,
) -> None:
    """A photo from outside the moderation chat: throttle, hand to moderation, acknowledge.

    The throttle window is read off the zero-round-trip settings snapshot on **every** photo,
    so `/set_throttle` lands on the next submission rather than on the next restart. The
    limiter itself takes the window as an argument and never reads a setting (§3.6), which is
    why the decision lives here.
    """
    user = message.from_user
    if not message.photo or user is None:
        # `F.photo` already gates the photo; `from_user` is absent for an anonymous
        # supergroup admin, and there is then nobody to throttle, attribute or reply to.
        log.debug("unattributable photo in chat %s, ignoring", message.chat.id)
        return

    # Read once, not twice: `allow` is an await, so re-reading the snapshot afterwards would
    # let a concurrent `/set_throttle` make the notice quote a window nobody was held to.
    window_sec = settings.current.throttle_sec
    if not await throttle.allow(user.id, window_sec):
        log.warning("throttled a submission from user %s", user.id)
        await message.answer(_throttle_text(window_sec))
        return

    submission = Submission(
        file_id=message.photo[-1].file_id,
        origin_chat_id=message.chat.id,
        origin_msg_id=message.message_id,
        submitter=SubmitterInfo(
            user_id=user.id,
            is_bot=user.is_bot,
            first_name=user.first_name,
            last_name=user.last_name,
            username=user.username,
        ),
    )
    if await moderation.open_user_ticket(submission) is None:
        # The service already logged why. Saying nothing is the point (§14.10).
        return
    await message.answer(texts.TXT_MEME_SENT_TO_MODERATION)
