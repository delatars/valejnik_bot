"""The only module in the tree that builds a Redis key string.

Every function takes typed domain values and returns `str`. **No function here accepts a key**
-- that is what makes legacy bug #1 (a key fed to a key builder) fail `mypy --strict` at the
call site instead of at runtime, and `tests/test_keys.py` proves it structurally.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    # collections.abc, NOT typing.Mapping -- ruff UP035 fails CI on the typing alias.
    from collections.abc import Mapping

    from valejnik_bot.common.models import CardRef

PREFIX: Final[str] = "vb"


def ticket(card: CardRef) -> str:
    return f"{PREFIX}:t:{card.chat_id}:{card.message_id}"


def ticket_votes(card: CardRef) -> str:
    return f"{PREFIX}:t:{card.chat_id}:{card.message_id}:v"


def queue_pending() -> str:
    return f"{PREFIX}:q:pending"


def queue_processing() -> str:
    return f"{PREFIX}:q:processing"


def queue_dead() -> str:
    return f"{PREFIX}:q:dead"


def queue_wake() -> str:
    return f"{PREFIX}:q:wake"


def queue_last_post_at() -> str:
    return f"{PREFIX}:q:last_post_at"


def queue_attempts(card: CardRef) -> str:
    return f"{PREFIX}:q:att:{card.chat_id}:{card.message_id}"


def throttle(user_id: int) -> str:
    return f"{PREFIX}:th:{user_id}"


def admin_cooldown(user_id: int) -> str:
    return f"{PREFIX}:cd:{user_id}"


def admin_attempts(user_id: int) -> str:
    return f"{PREFIX}:pw:{user_id}"


def settings_hash() -> str:
    return f"{PREFIX}:cfg"


def heartbeat() -> str:
    return f"{PREFIX}:hb"


#: Anchored regex *source string* -> Redis `TYPE` name. A glob would be ambiguous:
#: `fnmatch("vb:t:-100:55:v", "vb:t:*:*")` is `True` because `*` matches `:`, so the ticket
#: and the votes hash could not be told apart. `chat_id` is `-?\d+` (channels and supergroups
#: are negative); `user_id` and `message_id` are always positive. FSM keys (`vb:fsm:*`) are
#: built by aiogram, not by this module, and are therefore absent.
KEY_TYPES: Final[Mapping[str, str]] = {
    r"^vb:t:-?\d+:\d+$": "hash",
    r"^vb:t:-?\d+:\d+:v$": "hash",
    r"^vb:q:pending$": "list",
    r"^vb:q:processing$": "list",
    r"^vb:q:dead$": "list",
    r"^vb:q:wake$": "list",
    r"^vb:q:last_post_at$": "string",
    r"^vb:q:att:-?\d+:\d+$": "string",
    r"^vb:cfg$": "hash",
    r"^vb:th:\d+$": "string",
    r"^vb:cd:\d+$": "string",
    r"^vb:pw:\d+$": "string",
    r"^vb:hb$": "string",
}
