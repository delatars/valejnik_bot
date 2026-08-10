"""The two cross-slice edges, as `typing.Protocol`s.

`submission` -> `moderation` is `ModerationPort`; `admin` -> `publishing` is `QueuePort`.
No slice imports another slice; `app.py` injects the concrete implementations.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from valejnik_bot.common.models import (
        CardRef,
        QueueItem,
        QueueStats,
        RuntimeSettings,
        Submission,
    )


class ModerationPort(Protocol):
    async def open_user_ticket(self, submission: Submission) -> CardRef | None: ...


class QueuePort(Protocol):
    async def stats(self, settings: RuntimeSettings) -> QueueStats: ...
    async def skip_next(self) -> QueueItem | None: ...
    async def wake(self) -> None: ...
