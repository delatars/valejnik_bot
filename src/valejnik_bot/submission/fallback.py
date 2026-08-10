"""The last router `app.py` includes: anything private that nothing else claimed.

One handler, one filter, one reply. The filter is `IsPrivate()` **alone** -- no `F.text`, no
content-type list -- and that is the whole of **legacy defect N7**: legacy registered the
catch-all with `content_types` defaulting to `TEXT`, so a sticker, a voice note, a document or
a video sent to the bot in private got silence. Silence from a bot reads as "broken", and the
one thing this handler exists to do is never be silent.

Included **last and globally** (§2.1), after `moderation`, `admin` and `submission`, so it can
only ever see an update the three real slices declined:

* a photo has already been taken by `submission.router` (or, in `Admin.password`, by
  `admin.router`);
* `/start` and every admin command have already matched their own handlers;
* what is left is genuinely unrecognised, which is exactly what `TXT_ANY_MESSAGE` says.

Private only: a bot that answered every unmatched message in a group would be unusable there,
and legacy scoped its catch-all the same way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from aiogram import Router

from valejnik_bot import texts
from valejnik_bot.common.filters import IsPrivate

if TYPE_CHECKING:
    from aiogram.types import Message

fallback_router: Final[Router] = Router(name="submission.fallback")


@fallback_router.message(IsPrivate())
async def any_message(message: Message) -> None:
    """Reply `TXT_ANY_MESSAGE` to a private message of **any** content type."""
    await message.answer(texts.TXT_ANY_MESSAGE)
