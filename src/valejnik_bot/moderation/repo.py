"""The sole writer of the ticket hash and the votes hash.

Every mutation of a card's state goes through `lua/vote.lua`, which Redis runs atomically:
membership, revote/unvote, counter update, option range check, threshold scan, the
single-winner claim and the `LPUSH` onto `vb:q:pending` are one `EVALSHA`. There is therefore
no second writer that could disagree with the first about a counter, a winner or a Redis type
(legacy bugs #2 and #3).

Imports `redis.asyncio`, `common.keys`, `common.models`. Must never import aiogram.
"""

from __future__ import annotations

import time
from importlib import resources
from typing import TYPE_CHECKING, Final, Literal, cast

from valejnik_bot.common import keys
from valejnik_bot.common.models import CardRef, MemeKind, TicketMeta, VoteResult

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from redis.commands.core import AsyncScript
    from redis.typing import EncodableT, FieldT

#: Package anchor of the Lua script. `uv_build` ships everything under `src/valejnik_bot/`,
#: so this resolves both in the editable venv and inside the runtime image, where no source
#: tree exists and a repo-relative path would not.
LUA_ANCHOR: Final[str] = "valejnik_bot.moderation"
LUA_RESOURCE: Final[str] = "vote.lua"

#: `{status, action, winner, queued}` precede the counts in the script's flat return array.
_RESULT_HEAD_LEN: Final[int] = 4

_TICKET_STATES: Final[tuple[str, ...]] = ("open", "closed")


def load_vote_script() -> str:
    """Read `lua/vote.lua` out of the installed package."""
    resource = resources.files(LUA_ANCHOR) / "lua" / LUA_RESOURCE
    return resource.read_text(encoding="utf-8")


def _as_state(value: str) -> Literal["open", "closed"]:
    if value not in _TICKET_STATES:
        raise ValueError(f"unknown ticket state: {value!r}")
    return cast("Literal['open', 'closed']", value)


def _decode_vote_result(raw: object) -> VoteResult:
    """Turn the script's flat array into a `VoteResult`.

    `decode_responses=True` hands back Lua strings as `str` and Lua numbers as `int`, so this
    is a positional read with no reparsing.
    """
    if not isinstance(raw, list) or len(raw) < _RESULT_HEAD_LEN:
        raise ValueError(f"malformed vote.lua reply: {raw!r}")
    status, action, winner, queued = raw[:_RESULT_HEAD_LEN]
    return VoteResult(
        status=cast("Literal['ok', 'closed', 'gone', 'badopt']", str(status)),
        action=cast("Literal['vote', 'revote', 'unvote', '']", str(action)),
        winner=int(winner),
        queued=bool(int(queued)),
        counts=tuple(int(count) for count in raw[_RESULT_HEAD_LEN:]),
    )


class CardRepo:
    """Ticket storage. Takes `CardRef`, never a Redis key (legacy bug #1)."""

    def __init__(self, redis: Redis, ttl_open_sec: int, ttl_closed_sec: int) -> None:
        self._redis = redis
        self._ttl_open_sec = ttl_open_sec
        self._ttl_closed_sec = ttl_closed_sec
        self._vote: AsyncScript = redis.register_script(load_vote_script())

    async def create(self, meta: TicketMeta) -> None:
        """Write the ticket hash and its TTL in one pipeline (`12 + nopts` fields)."""
        key = keys.ticket(meta.card)
        # `redis.typing.FieldT`/`EncodableT` exactly: `Mapping`'s key parameter is invariant,
        # so a plain `dict[str, str | int]` does not satisfy `hset`'s annotation.
        mapping: dict[FieldT, EncodableT] = {
            "kind": meta.kind.value,
            "nopts": meta.nopts,
            "thr": meta.threshold,
            "state": meta.state,
            "winner": meta.winner,
            "file_id": meta.file_id,
            "origin_chat": meta.origin_chat_id,
            "origin_msg": meta.origin_msg_id,
            "mod_chat": meta.card.chat_id,
            "mod_msg": meta.card.message_id,
            "submitter": meta.submitter_id,
            "created_at": int(time.time()),
        }
        for option in range(meta.nopts):
            mapping[f"c{option}"] = 0
        ttl = self._ttl_open_sec if meta.state == "open" else self._ttl_closed_sec
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(key, mapping=mapping)
            pipe.expire(key, ttl)
            await pipe.execute()

    async def get(self, card: CardRef) -> TicketMeta | None:
        """Read the ticket back, or `None` once it has expired."""
        # `hgetall` is typed `dict[bytes | str, bytes | str]`; the one client this repo is ever
        # handed is built with `decode_responses=True` (§4), so the halves are always `str`.
        raw = cast("dict[str, str]", await self._redis.hgetall(keys.ticket(card)))
        if not raw:
            return None
        return TicketMeta(
            card=card,
            kind=MemeKind(raw["kind"]),
            nopts=int(raw["nopts"]),
            threshold=int(raw["thr"]),
            state=_as_state(raw["state"]),
            winner=int(raw["winner"]),
            file_id=raw["file_id"],
            origin_chat_id=int(raw["origin_chat"]),
            origin_msg_id=int(raw["origin_msg"]),
            submitter_id=int(raw["submitter"]),
        )

    async def vote(self, card: CardRef, user_id: int, option: int) -> VoteResult:
        """One `EVALSHA`. The whole vote transaction; see §5.3."""
        raw = await self._vote(
            keys=[keys.ticket(card), keys.ticket_votes(card), keys.queue_pending()],
            args=[user_id, option, self._ttl_open_sec, self._ttl_closed_sec],
        )
        return _decode_vote_result(raw)
