"""Rendering of the vote keyboard. Pure: no I/O, no clock, no globals, no state.

Byte-identity is the point of `label`: at zero counts the button text **is** the legacy option
string, so a card that nobody has voted on yet looks exactly like the legacy poll option list.
The counter is appended only once there is something to count.

One button per row (`adjust(1)`): the longest group label is `TXT_GROUP_POLL_OPTIONS[4]` --
20 codepoints, 42 UTF-8 bytes, Cyrillic ending in two emoji -- and Telegram's two-per-row
squeeze would truncate it. No Cyrillic literal appears in this module (`test_architecture.py`
rule (c)), so the label is named rather than quoted.

On finalisation the keyboard is edited, never removed (§5.6) -- the winner gets a `"✅ "`
prefix and the final tally stays visible as the audit record of the decision.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from aiogram.utils.keyboard import InlineKeyboardBuilder

from valejnik_bot.moderation.callbacks import Vote
from valejnik_bot.moderation.kinds import OPTIONS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aiogram.types import InlineKeyboardMarkup

    from valejnik_bot.common.models import MemeKind

#: U+0020 U+00B7 U+0020 -- the separator between an option and its vote count.
COUNTER_SEP: Final[str] = " · "
#: U+2705 U+0020 -- prepended to the winning option once the card is closed.
WINNER_PREFIX: Final[str] = "✅ "


def label(option: str, count: int) -> str:
    """The button text for `option` with `count` votes.

    Returns `option` byte-identically while `count` is 0.
    """
    if count == 0:
        return option
    return f"{option}{COUNTER_SEP}{count}"


def render(
    kind: MemeKind,
    counts: Sequence[int],
    *,
    closed: bool = False,
    winner: int = -1,
) -> InlineKeyboardMarkup:
    """The vote keyboard for a card of `kind` showing `counts`.

    `counts` must have exactly one entry per option of `kind`. `closed`/`winner` are
    keyword-only so a positional mix-up is impossible; their defaults make the
    ticket-creation call sites (`render(MemeKind.GROUP, [0] * 5)`) legal.
    """
    builder = InlineKeyboardBuilder()
    for index, (option, count) in enumerate(zip(OPTIONS[kind], counts, strict=True)):
        text = label(option, count)
        if closed and index == winner:
            text = f"{WINNER_PREFIX}{text}"
        builder.button(text=text, callback_data=Vote(o=index))
    builder.adjust(1)
    return builder.as_markup()
