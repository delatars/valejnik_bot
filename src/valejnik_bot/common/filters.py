"""The four `BaseFilter`s every router registers, all reading **live** state.

The rule that makes this module worth having: a filter must never freeze a configuration value
at import time. `F.chat.id == settings.current.moderate_chat_id` looks equivalent to
`InModerationChat()` and is not -- the magic filter captures the integer when the router module
is imported, so an admin who later runs `/set_moderate_chat` changes a value nobody reads until
the process restarts. Every filter below dereferences `SettingsStore.current` **inside**
`__call__`, on every update, at the cost of an attribute read (the snapshot is in-process; §3.5
guarantees zero Redis round trips). `tests/test_ratelimit.py` proves a mid-flight
`moderate_chat_id` change takes effect with no handler re-registration.

`InModerationChat` compares chat **ids** and nothing else -- no `chat.type` test whatsoever.
That is legacy defect N1: the group path filtered on `types.ChatType.GROUP`, so the day the
moderation group was upgraded to a supergroup every photo in it stopped matching and group
moderation died silently. An id survives the upgrade.

`IsAuthedAdmin` compares `raw_state` against `ADMIN_AUTHED_STATE` re-exported from
`common.models`, never against `admin.states.Admin.authed`: `common` may not import a slice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram.enums import ChatType
from aiogram.filters import BaseFilter

from valejnik_bot.common.models import ADMIN_AUTHED_STATE

if TYPE_CHECKING:
    from aiogram.types import Message

    from valejnik_bot.common.settings_store import SettingsStore


class IsPrivate(BaseFilter):
    """The message arrived in a one-to-one chat with the bot."""

    async def __call__(self, message: Message) -> bool:
        # `Chat.type` is a plain `str`; `ChatType` is a `StrEnum`, so `==` compares the values.
        return message.chat.type == ChatType.PRIVATE


class InModerationChat(BaseFilter):
    """The message arrived in the chat currently configured as the moderation chat.

    Ids only. The default `moderate_chat_id` of `0` matches no real chat, so an unconfigured
    bot simply never takes the group path (§14) -- it does not crash and does not misroute.
    """

    async def __call__(self, message: Message, settings: SettingsStore) -> bool:
        return message.chat.id == settings.current.moderate_chat_id


class NotModerationChat(BaseFilter):
    """The exact complement of `InModerationChat`, so the two partition every chat.

    Written as its own class rather than `~InModerationChat()` because the negation has to stay
    exact even when one side changes, and because a named filter is what the §5.1 diagram says.
    """

    async def __call__(self, message: Message, settings: SettingsStore) -> bool:
        return message.chat.id != settings.current.moderate_chat_id


class IsAuthedAdmin(BaseFilter):
    """The sender has completed the `/admin` password ladder in this chat.

    `raw_state` is injected by aiogram's `FSMContextMiddleware` alongside `state`. It is
    declared with a default of `None` -- aiogram's own `StateFilter` does the same -- because
    the middleware only publishes it when it could resolve an FSM context; without the default
    such an update would raise `TypeError` inside the filter instead of simply not matching.
    """

    async def __call__(
        self,
        message: Message,  # noqa: ARG002 -- part of the filter signature; the state is the test
        raw_state: str | None = None,
    ) -> bool:
        return raw_state == ADMIN_AUTHED_STATE
