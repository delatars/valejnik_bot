"""Frozen domain values shared by every slice.

Imports `dataclasses`, `enum`, `typing`, `pydantic` and nothing else: never `redis`,
never `aiogram`, never a slice.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Annotated, Final, Literal

from pydantic import BaseModel, Field, field_validator

ADMIN_AUTHED_STATE: Final[str] = "Admin:authed"
ADMIN_PASSWORD_STATE: Final[str] = "Admin:password"  # noqa: S105 -- an FSM state name, not a secret

#: Field separator of the queue payload built inside `moderation/lua/vote.lua` (U+001F).
QUEUE_FIELD_SEP: Final[str] = "\x1f"
#: `file_id`, `origin_chat`, `origin_msg`, `mod_chat`, `mod_msg` -- exactly five fields.
QUEUE_FIELD_COUNT: Final[int] = 5

#: `@name` channel handles shorter than this are rejected (`@` + at least five characters).
MIN_CHANNEL_HANDLE_LEN: Final[int] = 6


class MemeKind(enum.StrEnum):
    GROUP = "g"
    USER = "u"


@dataclass(frozen=True, slots=True)
class CardRef:
    chat_id: int
    message_id: int


@dataclass(frozen=True, slots=True)
class SubmitterInfo:
    user_id: int
    is_bot: bool
    first_name: str
    last_name: str | None
    username: str | None


@dataclass(frozen=True, slots=True)
class Submission:
    file_id: str
    origin_chat_id: int
    origin_msg_id: int
    submitter: SubmitterInfo


@dataclass(frozen=True, slots=True)
class TicketMeta:
    card: CardRef
    kind: MemeKind
    nopts: int
    threshold: int
    state: Literal["open", "closed"]
    winner: int
    file_id: str
    origin_chat_id: int
    origin_msg_id: int
    submitter_id: int


@dataclass(frozen=True, slots=True)
class VoteResult:
    status: Literal["ok", "closed", "gone", "badopt"]
    action: Literal["vote", "revote", "unvote", ""]
    winner: int
    queued: bool
    counts: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class QueueItem:
    raw: str
    file_id: str
    origin_chat_id: int
    origin_msg_id: int
    card: CardRef

    @staticmethod
    def decode(raw: str) -> QueueItem:
        """Parse a `vote.lua` payload; raise `ValueError` on anything malformed."""
        parts = raw.split(QUEUE_FIELD_SEP)
        if len(parts) != QUEUE_FIELD_COUNT:
            raise ValueError(
                f"malformed queue payload: expected {QUEUE_FIELD_COUNT} fields, got {len(parts)}"
            )
        file_id, origin_chat, origin_msg, mod_chat, mod_msg = parts
        return QueueItem(
            raw=raw,
            file_id=file_id,
            origin_chat_id=int(origin_chat),
            origin_msg_id=int(origin_msg),
            card=CardRef(chat_id=int(mod_chat), message_id=int(mod_msg)),
        )


@dataclass(frozen=True, slots=True)
class QueueStats:
    pending: int
    processing: int
    dead: int
    paused: bool
    interval_sec: int
    seconds_to_next: int
    channel: int | str


class SettingError(Exception):
    """A rejected admin setting change, carrying the text to show the admin."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self._user_message = user_message

    @property
    def user_message(self) -> str:
        return self._user_message


class RuntimeSettings(BaseModel):
    model_config = {"validate_assignment": True, "extra": "ignore"}

    post_channel_id: int | str = 0
    moderate_chat_id: int = 0
    post_interval_sec: Annotated[int, Field(ge=60, le=86400)] = 300
    vote_threshold: Annotated[int, Field(ge=1, le=50)] = 2
    throttle_sec: Annotated[int, Field(ge=0, le=86400)] = 60
    queue_paused: bool = False

    @field_validator("post_channel_id", mode="before")
    @classmethod
    def _coerce_channel(cls, value: object) -> int | str:
        """Keep `@handle` a `str`, force everything else to `int`.

        Mandatory: pydantic's smart union leaves `"-1001234567890"` a `str`, and legacy's
        `isdigit()` gate could never accept a real channel id (`"-100...".isdigit()` is `False`).
        """
        if isinstance(value, int):
            return value
        text = value.strip() if isinstance(value, str) else str(value)
        if text.startswith("@"):
            if len(text) < MIN_CHANNEL_HANDLE_LEN:
                raise ValueError("channel handle must be @ plus at least five characters")
            return text
        return int(text)
