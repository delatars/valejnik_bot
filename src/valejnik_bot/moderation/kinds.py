"""Pure lookup tables: what the buttons say, and what the verdict says.

Both tables are the tuples from `texts` verbatim -- never copies, never re-wrapped -- so
`tests/test_texts_golden.py` pins the emitted bytes for the keyboard and the verdict alike.

`APPROVE_INDEX` is `0` here **and** hardcoded as `if winner == 0` in `lua/vote.lua`. That
duplication is deliberate and permanent (Lua cannot import Python); `tests/test_vote_script.py`
asserts both sides so the two can never drift silently.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from valejnik_bot import texts
from valejnik_bot.common.models import MemeKind

if TYPE_CHECKING:
    # `collections.abc`, never `typing.Mapping` -- ruff UP035 fails CI on the latter.
    from collections.abc import Mapping

#: Index of the approve slot in every OPTIONS/ANSWERS pair. Winning it enqueues the meme.
APPROVE_INDEX: Final[int] = 0

#: Inline button labels per card kind: 5 for a group card, 6 for a user card.
OPTIONS: Final[Mapping[MemeKind, tuple[str, ...]]] = {
    MemeKind.GROUP: texts.TXT_GROUP_POLL_OPTIONS,
    MemeKind.USER: texts.TXT_USERS_POLL_OPTIONS,
}

#: Verdict messages, indexed by the winning option. Same length as OPTIONS, per kind.
ANSWERS: Final[Mapping[MemeKind, tuple[str, ...]]] = {
    MemeKind.GROUP: texts.TXT_GROUP_POLL_ANSWERS,
    MemeKind.USER: texts.TXT_USERS_POLL_ANSWERS,
}
