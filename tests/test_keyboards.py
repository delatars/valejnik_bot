"""Byte-identity and structure of the vote keyboard.

`moderation/keyboards.py` is the only module that decides what a moderator *sees* on a card.
Three of its properties are contractual, not cosmetic:

1. **At zero counts a button label is the legacy option string, byte for byte.** Not "looks
   the same", not "renders the same" -- the same codepoints. A fresh card must be
   indistinguishable from the legacy Telegram poll it replaces, so the comparison here is
   `==` against `texts.TXT_*_POLL_OPTIONS` and, for the failure message to be useful, a
   codepoint-by-codepoint check on top.
2. **`callback_data` is `v:<index>` and nothing else.** The ticket is identified by the card
   message, so the payload carries no chat id, no message id and no kind; a forged payload
   can only name an option, and the range of that option is checked in `vote.lua`.
3. **One button per row.** `adjust(1)`. Cyrillic labels with trailing emoji get truncated by
   Telegram when two share a row.

`closed` and `winner` are keyword-only *with defaults*: the defaults make the ticket-creation
call sites of §5.1 legal, and the keyword-only-ness makes `render(kind, counts, True, 0)` a
`TypeError` instead of a silently mis-ticked keyboard. Both are asserted below.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from valejnik_bot import texts
from valejnik_bot.common.models import MemeKind
from valejnik_bot.moderation.callbacks import Vote
from valejnik_bot.moderation.keyboards import COUNTER_SEP, WINNER_PREFIX, label, render
from valejnik_bot.moderation.kinds import OPTIONS

if TYPE_CHECKING:
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

#: The legacy option tuples, addressed the way production addresses them.
LEGACY_OPTIONS: Final[dict[MemeKind, tuple[str, ...]]] = {
    MemeKind.GROUP: texts.TXT_GROUP_POLL_OPTIONS,
    MemeKind.USER: texts.TXT_USERS_POLL_OPTIONS,
}


def _buttons(markup: InlineKeyboardMarkup) -> list[InlineKeyboardButton]:
    """Every button of `markup`, flattened in display order."""
    return [button for row in markup.inline_keyboard for button in row]


def _codepoints(text: str) -> list[int]:
    return [ord(char) for char in text]


# ---------------------------------------------------------------------------
# The separators themselves
# ---------------------------------------------------------------------------


def test_counter_sep_is_exactly_space_middot_space() -> None:
    assert _codepoints(COUNTER_SEP) == [0x20, 0xB7, 0x20]


def test_winner_prefix_is_exactly_check_mark_space() -> None:
    assert _codepoints(WINNER_PREFIX) == [0x2705, 0x20]


# ---------------------------------------------------------------------------
# label()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(MemeKind))
def test_label_at_zero_is_the_option_byte_for_byte(kind: MemeKind) -> None:
    for option in LEGACY_OPTIONS[kind]:
        assert label(option, 0) == option
        assert _codepoints(label(option, 0)) == _codepoints(option)


@pytest.mark.parametrize("count", [1, 2, 7, 42, 1000])
def test_label_with_a_count_appends_exactly_the_separator_and_the_number(count: int) -> None:
    option = texts.TXT_GROUP_POLL_OPTIONS[0]
    assert label(option, count) == f"{option} · {count}"
    assert _codepoints(label(option, count)) == _codepoints(option) + _codepoints(f" · {count}")


def test_label_negative_count_is_still_suffixed() -> None:
    """Only zero is the byte-identical case; anything else shows a counter."""
    assert label("x", -1) == "x · -1"


# ---------------------------------------------------------------------------
# render(): byte identity at zero counts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(MemeKind))
def test_fresh_card_labels_equal_the_legacy_option_tuple(kind: MemeKind) -> None:
    options = LEGACY_OPTIONS[kind]
    markup = render(kind, [0] * len(options))
    rendered = tuple(button.text for button in _buttons(markup))
    assert rendered == options
    for produced, expected in zip(rendered, options, strict=True):
        assert _codepoints(produced) == _codepoints(expected)


def test_the_two_creation_call_sites_of_the_spec_are_legal() -> None:
    """`render(MemeKind.GROUP, [0] * 5)` / `render(MemeKind.USER, [0] * 6)` -- §5.1, verbatim."""
    assert len(_buttons(render(MemeKind.GROUP, [0] * 5))) == 5
    assert len(_buttons(render(MemeKind.USER, [0] * 6))) == 6


@pytest.mark.parametrize("kind", list(MemeKind))
def test_render_uses_the_kinds_table_not_a_copy(kind: MemeKind) -> None:
    assert OPTIONS[kind] is LEGACY_OPTIONS[kind]


# ---------------------------------------------------------------------------
# render(): counts
# ---------------------------------------------------------------------------


def test_counts_are_appended_only_where_non_zero() -> None:
    options = texts.TXT_USERS_POLL_OPTIONS
    markup = render(MemeKind.USER, [3, 0, 1, 0, 0, 12])
    texts_out = [button.text for button in _buttons(markup)]
    assert texts_out == [
        f"{options[0]} · 3",
        options[1],
        f"{options[2]} · 1",
        options[3],
        options[4],
        f"{options[5]} · 12",
    ]


def test_a_wrong_length_counts_sequence_is_loud() -> None:
    """A tally that does not match the card's option count is a bug, not a partial render."""
    with pytest.raises(ValueError, match="zip"):
        render(MemeKind.GROUP, [0, 0, 0])
    with pytest.raises(ValueError, match="zip"):
        render(MemeKind.GROUP, [0] * 6)


# ---------------------------------------------------------------------------
# render(): closed / winner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("winner", [0, 1, 4])
def test_closed_marks_the_winner_and_only_the_winner(winner: int) -> None:
    options = texts.TXT_GROUP_POLL_OPTIONS
    counts = [1, 2, 0, 0, 0]
    markup = render(MemeKind.GROUP, counts, closed=True, winner=winner)
    for index, button in enumerate(_buttons(markup)):
        expected = label(options[index], counts[index])
        if index == winner:
            assert button.text == f"✅ {expected}"
        else:
            assert button.text == expected
            assert not button.text.startswith(WINNER_PREFIX)


def test_closed_is_not_implied_by_a_winner_argument() -> None:
    """`winner` alone paints nothing: the tick is what `closed` means visually."""
    markup = render(MemeKind.GROUP, [0] * 5, winner=0)
    assert [button.text for button in _buttons(markup)] == list(texts.TXT_GROUP_POLL_OPTIONS)


def test_closed_without_a_winner_marks_nothing() -> None:
    markup = render(MemeKind.GROUP, [0] * 5, closed=True)
    assert [button.text for button in _buttons(markup)] == list(texts.TXT_GROUP_POLL_OPTIONS)


def test_the_keyboard_is_never_removed_on_close() -> None:
    """§5.6: the final tally stays as the audit record; the markup is edited, not dropped."""
    markup = render(MemeKind.USER, [2, 0, 0, 0, 0, 0], closed=True, winner=0)
    assert len(_buttons(markup)) == len(texts.TXT_USERS_POLL_OPTIONS)


def test_closed_and_winner_are_keyword_only() -> None:
    with pytest.raises(TypeError):
        render(MemeKind.GROUP, [0] * 5, True, 0)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# render(): structure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(MemeKind))
def test_callback_data_is_v0_through_vn(kind: MemeKind) -> None:
    options = LEGACY_OPTIONS[kind]
    markup = render(kind, [0] * len(options))
    produced = [button.callback_data for button in _buttons(markup)]
    assert produced == [f"v:{index}" for index in range(len(options))]
    for index, raw in enumerate(produced):
        assert raw is not None
        assert Vote.unpack(raw) == Vote(o=index)


@pytest.mark.parametrize("kind", list(MemeKind))
def test_adjust_one_puts_exactly_one_button_per_row(kind: MemeKind) -> None:
    options = LEGACY_OPTIONS[kind]
    markup = render(kind, [0] * len(options))
    assert len(markup.inline_keyboard) == len(options)
    assert all(len(row) == 1 for row in markup.inline_keyboard)


@pytest.mark.parametrize("kind", list(MemeKind))
def test_buttons_carry_no_url_and_no_web_app(kind: MemeKind) -> None:
    """A vote button is a callback button and nothing else."""
    for button in _buttons(render(kind, [0] * len(LEGACY_OPTIONS[kind]))):
        assert button.url is None
        assert button.web_app is None
        assert button.callback_data is not None


@pytest.mark.parametrize("kind", list(MemeKind))
def test_every_label_fits_telegram_button_text(kind: MemeKind) -> None:
    """Sanity: even a five-digit tally leaves the label far inside any sane limit."""
    for button in _buttons(render(kind, [99999] * len(LEGACY_OPTIONS[kind]))):
        assert 0 < len(button.text) <= 64
