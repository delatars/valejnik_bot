"""The one `callback_data` payload of the product.

The ticket is identified by `(chat_id, message_id)` of the card message, so the payload
carries the option index and nothing else: `Vote(o=0).pack()` is `"v:0"`, three bytes out of
the 64 Telegram allows. A user therefore cannot forge a vote onto another ticket, cannot flip
which ANSWERS table is used and cannot redirect a verdict.

The option **range is not checked here**. `Vote(o=9999)` packs and unpacks happily; the range
check is server-side, in `lua/vote.lua`, against the ticket's own `nopts`.

This module must never import `texts`: routing must not touch a Russian string.
"""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData


class Vote(CallbackData, prefix="v"):
    o: int
