"""`moderation/lua/vote.lua` and `CardRepo`, exercised against `fakeredis[lua]`.

The script is the only writer of the ticket hash, the votes hash and (on approval) of
`vb:q:pending`, so everything the moderation state machine can do to Redis is observable
here. The assertions mirror §5.2/§5.3 one for one, including the transcript §5.4 recorded
against a live `redis:8-alpine`.

Two properties are worth naming because they are the reason the script exists at all:

* **`queued` is claimed exactly once.** Thirty concurrent voters at threshold 2 produce
  `ok=2, closed=28`, one `queued` and `LLEN vb:q:pending == 1`. The `state: open -> closed`
  flip and the `LPUSH` are in the same atomic unit, so "approved but not queued" and
  "queued twice" are both unreachable (legacy bug #3).
* **Every key the script creates has the type `keys.KEY_TYPES` declares**, asserted live with
  `TYPE`. Together with the same check in `tests/test_queue.py` that is what makes legacy
  bug #2 (an `hset` writer and a `set` writer on one key) fail CI instead of production.

`APPROVE_INDEX` is `0` in `moderation/kinds.py` **and** hardcoded as `if winner == 0` in the
Lua. Lua cannot import Python, so the duplication is permanent; the test below pins them
together (§3.9).
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Final

import pytest

from valejnik_bot.common import keys
from valejnik_bot.common.models import (
    QUEUE_FIELD_COUNT,
    QUEUE_FIELD_SEP,
    CardRef,
    MemeKind,
    QueueItem,
    TicketMeta,
)
from valejnik_bot.moderation.repo import CardRepo, _decode_vote_result, load_vote_script

if TYPE_CHECKING:
    from redis.asyncio import Redis

#: The spec's own TTLs (§4). They differ, so "which TTL was applied" is never ambiguous.
TTL_OPEN: Final[int] = 604_800
TTL_CLOSED: Final[int] = 86_400

#: The card of the §5.4 transcript: `vb:t:-100:55`, origin message 54 in the same chat.
CARD: Final[CardRef] = CardRef(chat_id=-100, message_id=55)
ORIGIN_CHAT: Final[int] = -100
ORIGIN_MSG: Final[int] = 54
FILE_ID: Final[str] = "FID"
SUBMITTER: Final[int] = 7

GROUP_OPTS: Final[int] = 5
USER_OPTS: Final[int] = 6


@pytest.fixture
def repo(fake_redis: Redis) -> CardRepo:
    return CardRepo(fake_redis, ttl_open_sec=TTL_OPEN, ttl_closed_sec=TTL_CLOSED)


def make_meta(
    *,
    kind: MemeKind = MemeKind.GROUP,
    nopts: int = GROUP_OPTS,
    threshold: int = 2,
    card: CardRef = CARD,
) -> TicketMeta:
    return TicketMeta(
        card=card,
        kind=kind,
        nopts=nopts,
        threshold=threshold,
        state="open",
        winner=-1,
        file_id=FILE_ID,
        origin_chat_id=ORIGIN_CHAT,
        origin_msg_id=ORIGIN_MSG,
        submitter_id=SUBMITTER,
    )


def declared_type(key: str) -> str:
    """The single `KEY_TYPES` shape that `key` matches, or fail loudly."""
    matched = [redis_type for shape, redis_type in keys.KEY_TYPES.items() if re.match(shape, key)]
    assert len(matched) == 1, f"{key!r} matched {len(matched)} declared shapes, expected 1"
    return matched[0]


async def assert_only_these_keys(redis: Redis, expected: set[str]) -> None:
    """Every live key is expected, and carries the type `KEY_TYPES` declares for its shape.

    Uses `DBSIZE` plus an explicit expected set rather than `KEYS *`: an unexpected key
    changes the count and fails here, and no test teaches the codebase a command §4.1 bans.
    """
    assert await redis.dbsize() == len(expected)
    for key in sorted(expected):
        assert await redis.type(key) == declared_type(key), key


# --------------------------------------------------------------------------- rejections


async def test_gone_when_the_ticket_key_does_not_exist(repo: CardRepo) -> None:
    result = await repo.vote(CARD, user_id=1, option=0)
    assert result.status == "gone"
    assert result.action == ""
    assert result.winner == -1
    assert result.queued is False
    assert result.counts == ()


async def test_gone_creates_nothing(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.vote(CARD, user_id=1, option=0)
    await assert_only_these_keys(fake_redis, set())


@pytest.mark.parametrize("option", [99, -1, GROUP_OPTS, 5000])
async def test_badopt_for_an_out_of_range_option(repo: CardRepo, option: int) -> None:
    await repo.create(make_meta())
    result = await repo.vote(CARD, user_id=1, option=option)
    assert result.status == "badopt"
    assert result.action == ""
    assert result.winner == -1
    assert result.queued is False
    assert result.counts == ()


async def test_badopt_writes_no_vote(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.create(make_meta())
    await repo.vote(CARD, user_id=1, option=99)
    assert await fake_redis.exists(keys.ticket_votes(CARD)) == 0
    ticket = await repo.get(CARD)
    assert ticket is not None
    assert ticket.state == "open"


async def test_the_range_check_uses_the_tickets_own_nopts(repo: CardRepo) -> None:
    """Option 5 is legal on a USER card (6 options) and illegal on a GROUP card (5)."""
    await repo.create(make_meta(kind=MemeKind.USER, nopts=USER_OPTS))
    assert (await repo.vote(CARD, user_id=1, option=USER_OPTS - 1)).status == "ok"


# ------------------------------------------------------------------- vote / revote / unvote


async def test_the_verified_transcript_of_section_5_4(repo: CardRepo, fake_redis: Redis) -> None:
    """Replay the exact sequence §5.4 recorded against live `redis:8-alpine`."""
    await repo.create(make_meta())

    first = await repo.vote(CARD, user_id=1, option=0)
    assert (first.status, first.action, first.winner, first.queued) == ("ok", "vote", -1, False)
    assert first.counts == (1, 0, 0, 0, 0)

    again = await repo.vote(CARD, user_id=1, option=0)
    assert (again.status, again.action, again.winner, again.queued) == ("ok", "unvote", -1, False)
    assert again.counts == (0, 0, 0, 0, 0)

    third = await repo.vote(CARD, user_id=1, option=2)
    assert (third.status, third.action, third.winner, third.queued) == ("ok", "vote", -1, False)
    assert third.counts == (0, 0, 1, 0, 0)

    moved = await repo.vote(CARD, user_id=1, option=4)
    assert (moved.status, moved.action, moved.winner, moved.queued) == ("ok", "revote", -1, False)
    assert moved.counts == (0, 0, 0, 0, 1)

    win = await repo.vote(CARD, user_id=2, option=4)
    assert (win.status, win.action, win.winner, win.queued) == ("ok", "vote", 4, False)
    assert win.counts == (0, 0, 0, 0, 2)

    late = await repo.vote(CARD, user_id=3, option=4)
    assert (late.status, late.action, late.winner, late.queued) == ("closed", "", 4, False)
    assert late.counts == (0, 0, 0, 0, 2)

    # Rejecting the verdict enqueues nothing at all.
    await assert_only_these_keys(fake_redis, {keys.ticket(CARD)})


async def test_one_user_is_one_vote(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.create(make_meta(threshold=50))
    for _ in range(5):
        await repo.vote(CARD, user_id=1, option=3)
        await repo.vote(CARD, user_id=1, option=3)
    result = await repo.vote(CARD, user_id=1, option=3)
    assert result.counts == (0, 0, 0, 1, 0)
    assert await fake_redis.hlen(keys.ticket_votes(CARD)) == 1


async def test_a_revote_moves_exactly_one_count(repo: CardRepo) -> None:
    await repo.create(make_meta(threshold=50))
    await repo.vote(CARD, user_id=1, option=1)
    await repo.vote(CARD, user_id=2, option=1)
    result = await repo.vote(CARD, user_id=2, option=3)
    assert result.action == "revote"
    assert result.counts == (0, 1, 0, 1, 0)


async def test_counts_are_always_nopts_long(repo: CardRepo) -> None:
    """The reply is built with `res[#res + 1]`, never `unpack` in a non-final position."""
    await repo.create(make_meta(kind=MemeKind.USER, nopts=USER_OPTS, threshold=1))
    open_result = await repo.vote(CARD, user_id=1, option=5)
    assert len(open_result.counts) == USER_OPTS
    closed_result = await repo.vote(CARD, user_id=2, option=5)
    assert closed_result.status == "closed"
    assert len(closed_result.counts) == USER_OPTS


# --------------------------------------------------------------------------- finalisation


async def test_threshold_crossing_closes_the_ticket(repo: CardRepo) -> None:
    await repo.create(make_meta(threshold=3))
    assert (await repo.vote(CARD, user_id=1, option=2)).winner == -1
    assert (await repo.vote(CARD, user_id=2, option=2)).winner == -1
    crossing = await repo.vote(CARD, user_id=3, option=2)
    assert crossing.status == "ok"
    assert crossing.winner == 2
    ticket = await repo.get(CARD)
    assert ticket is not None
    assert ticket.state == "closed"
    assert ticket.winner == 2


async def test_the_threshold_is_the_tickets_own_snapshot(repo: CardRepo) -> None:
    """A repo built with one TTL pair still honours whatever `thr` the ticket stored."""
    await repo.create(make_meta(threshold=1))
    assert (await repo.vote(CARD, user_id=1, option=1)).winner == 1


async def test_a_tie_resolves_to_the_lowest_index(repo: CardRepo, fake_redis: Redis) -> None:
    """The scan breaks on the first option at threshold, so index 0 beats index 3.

    The two counters are seeded directly because no single script call can push two
    options over the threshold at once -- this constructs the state, it does not model a
    second writer.
    """
    await repo.create(make_meta(threshold=2))
    await fake_redis.hset(keys.ticket(CARD), mapping={"c0": 2, "c3": 2})
    result = await repo.vote(CARD, user_id=1, option=1)
    assert result.winner == 0
    assert result.counts == (2, 1, 0, 2, 0)


async def test_the_option_that_crosses_first_wins(repo: CardRepo) -> None:
    """§5.2, verbatim: with `c0=1, c3=1` a vote for option 3 yields `winner=3`."""
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=0)
    await repo.vote(CARD, user_id=2, option=3)
    assert (await repo.vote(CARD, user_id=3, option=3)).winner == 3


async def test_the_same_state_with_a_vote_for_zero_yields_winner_zero(repo: CardRepo) -> None:
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=0)
    await repo.vote(CARD, user_id=2, option=3)
    assert (await repo.vote(CARD, user_id=3, option=0)).winner == 0


async def test_the_votes_hash_is_deleted_on_close(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=4)
    assert await fake_redis.exists(keys.ticket_votes(CARD)) == 1
    await repo.vote(CARD, user_id=2, option=4)
    assert await fake_redis.exists(keys.ticket_votes(CARD)) == 0


async def test_a_late_click_is_idempotent(repo: CardRepo) -> None:
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=4)
    await repo.vote(CARD, user_id=2, option=4)
    first_late = await repo.vote(CARD, user_id=3, option=4)
    second_late = await repo.vote(CARD, user_id=3, option=0)
    assert first_late == second_late
    assert first_late.status == "closed"
    assert first_late.winner == 4
    assert first_late.counts == (0, 0, 0, 0, 2)


# --------------------------------------------------------------------------------- TTLs


async def test_ttl_open_while_the_ticket_is_open(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.create(make_meta(threshold=2))
    assert await fake_redis.ttl(keys.ticket(CARD)) == TTL_OPEN
    await repo.vote(CARD, user_id=1, option=1)
    assert await fake_redis.ttl(keys.ticket(CARD)) == TTL_OPEN
    assert await fake_redis.ttl(keys.ticket_votes(CARD)) == TTL_OPEN


async def test_ttl_closed_once_the_verdict_lands(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=1)
    await repo.vote(CARD, user_id=2, option=1)
    assert await fake_redis.ttl(keys.ticket(CARD)) == TTL_CLOSED


async def test_a_late_click_does_not_extend_a_closed_ticket(
    repo: CardRepo,
    fake_redis: Redis,
) -> None:
    await repo.create(make_meta(threshold=1))
    await repo.vote(CARD, user_id=1, option=1)
    await fake_redis.expire(keys.ticket(CARD), 11)
    await repo.vote(CARD, user_id=2, option=1)
    assert await fake_redis.ttl(keys.ticket(CARD)) == 11


# ------------------------------------------------------------------------------ the queue


@pytest.mark.parametrize("winning_option", list(range(GROUP_OPTS)))
async def test_only_the_approve_slot_enqueues(
    repo: CardRepo,
    fake_redis: Redis,
    winning_option: int,
) -> None:
    kinds = pytest.importorskip(
        "valejnik_bot.moderation.kinds",
        reason="moderation/kinds.py belongs to U5 and pins APPROVE_INDEX next to this assertion",
    )
    assert kinds.APPROVE_INDEX == 0, "vote.lua hardcodes `if winner == 0`; §3.9"

    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=winning_option)
    final = await repo.vote(CARD, user_id=2, option=winning_option)
    assert final.winner == winning_option
    assert final.queued is (winning_option == kinds.APPROVE_INDEX)
    expected_pending = 1 if winning_option == kinds.APPROVE_INDEX else 0
    assert await fake_redis.llen(keys.queue_pending()) == expected_pending


@pytest.mark.parametrize("winning_option", list(range(GROUP_OPTS)))
async def test_only_option_zero_enqueues_without_the_kinds_module(
    repo: CardRepo,
    fake_redis: Redis,
    winning_option: int,
) -> None:
    """The same rule stated against the literal `0` the Lua uses, so it holds before U5."""
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=winning_option)
    final = await repo.vote(CARD, user_id=2, option=winning_option)
    assert final.queued is (winning_option == 0)
    assert await fake_redis.llen(keys.queue_pending()) == (1 if winning_option == 0 else 0)


async def test_the_payload_is_five_unit_separated_fields(
    repo: CardRepo,
    fake_redis: Redis,
) -> None:
    await repo.create(make_meta(threshold=2))
    await repo.vote(CARD, user_id=1, option=0)
    await repo.vote(CARD, user_id=2, option=0)

    payloads = await fake_redis.lrange(keys.queue_pending(), 0, -1)
    assert len(payloads) == 1
    raw = payloads[0]
    expected = QUEUE_FIELD_SEP.join(["FID", "-100", "54", "-100", "55"])
    assert raw == expected
    assert len(raw.split(QUEUE_FIELD_SEP)) == QUEUE_FIELD_COUNT

    item = QueueItem.decode(raw)
    assert item.raw == raw
    assert item.file_id == FILE_ID
    assert item.origin_chat_id == ORIGIN_CHAT
    assert item.origin_msg_id == ORIGIN_MSG
    assert item.card == CARD


async def test_the_payload_carries_no_redis_key(repo: CardRepo, fake_redis: Redis) -> None:
    """`mod_chat`/`mod_msg`, never `vb:t:...` -- a key never crosses a boundary (bug #1)."""
    await repo.create(make_meta(threshold=1))
    await repo.vote(CARD, user_id=1, option=0)
    raw = (await fake_redis.lrange(keys.queue_pending(), 0, -1))[0]
    assert keys.PREFIX not in raw


# ------------------------------------------------------------------------- concurrency


async def test_thirty_concurrent_voters_produce_exactly_one_queued(
    repo: CardRepo,
    fake_redis: Redis,
) -> None:
    """§1.3 graft 2, reproduced: `ok=2, closed=28, queued_total=1, LLEN pending == 1`."""
    await repo.create(make_meta(threshold=2))

    results = await asyncio.gather(
        *(repo.vote(CARD, user_id=uid, option=0) for uid in range(1, 31))
    )

    assert len(results) == 30
    assert sum(r.status == "ok" for r in results) == 2
    assert sum(r.status == "closed" for r in results) == 28
    assert sum(r.queued for r in results) == 1
    assert await fake_redis.llen(keys.queue_pending()) == 1

    ticket = await repo.get(CARD)
    assert ticket is not None
    assert ticket.state == "closed"
    assert ticket.winner == 0
    assert await fake_redis.exists(keys.ticket_votes(CARD)) == 0


async def test_thirty_concurrent_voters_never_corrupt_the_tally(repo: CardRepo) -> None:
    """Threshold above the crowd size: every count is exactly one per distinct voter."""
    await repo.create(make_meta(threshold=50))
    await asyncio.gather(
        *(repo.vote(CARD, user_id=uid, option=uid % GROUP_OPTS) for uid in range(1, 31))
    )
    final = await repo.vote(CARD, user_id=999, option=0)
    assert sum(final.counts) == 31
    assert final.counts == (7, 6, 6, 6, 6)


# ------------------------------------------------------------------------------ key types


async def test_every_key_the_script_creates_matches_key_types(
    repo: CardRepo,
    fake_redis: Redis,
) -> None:
    await repo.create(make_meta(threshold=2))
    await assert_only_these_keys(fake_redis, {keys.ticket(CARD)})

    await repo.vote(CARD, user_id=1, option=0)
    await assert_only_these_keys(fake_redis, {keys.ticket(CARD), keys.ticket_votes(CARD)})

    await repo.vote(CARD, user_id=2, option=0)
    await assert_only_these_keys(fake_redis, {keys.ticket(CARD), keys.queue_pending()})


async def test_the_ticket_and_votes_shapes_are_told_apart(fake_redis: Redis) -> None:
    """A glob could not: `fnmatch("vb:t:-100:55:v", "vb:t:*:*")` is `True` (§4 comment)."""
    assert declared_type(keys.ticket(CARD)) == "hash"
    assert declared_type(keys.ticket_votes(CARD)) == "hash"
    assert keys.ticket(CARD) != keys.ticket_votes(CARD)


# ------------------------------------------------------------------------------ CardRepo


async def test_create_writes_twelve_plus_nopts_fields(repo: CardRepo, fake_redis: Redis) -> None:
    await repo.create(make_meta(kind=MemeKind.USER, nopts=USER_OPTS))
    stored = await fake_redis.hgetall(keys.ticket(CARD))
    assert len(stored) == 12 + USER_OPTS
    assert stored["kind"] == MemeKind.USER.value
    assert stored["nopts"] == str(USER_OPTS)
    assert stored["state"] == "open"
    assert stored["winner"] == "-1"
    assert stored["mod_chat"] == str(CARD.chat_id)
    assert stored["mod_msg"] == str(CARD.message_id)
    assert stored["submitter"] == str(SUBMITTER)
    assert all(stored[f"c{i}"] == "0" for i in range(USER_OPTS))


async def test_get_round_trips_the_ticket(repo: CardRepo) -> None:
    meta = make_meta(kind=MemeKind.USER, nopts=USER_OPTS, threshold=4)
    await repo.create(meta)
    assert await repo.get(CARD) == meta


async def test_get_returns_none_for_a_missing_ticket(repo: CardRepo) -> None:
    assert await repo.get(CARD) is None


async def test_get_reflects_the_verdict(repo: CardRepo) -> None:
    await repo.create(make_meta(threshold=1))
    await repo.vote(CARD, user_id=1, option=3)
    ticket = await repo.get(CARD)
    assert ticket is not None
    assert ticket.state == "closed"
    assert ticket.winner == 3
    assert ticket.file_id == FILE_ID
    assert ticket.kind is MemeKind.GROUP


async def test_get_rejects_an_unknown_stored_state(repo: CardRepo, fake_redis: Redis) -> None:
    """A hash nobody in this codebase could have written fails loudly, never silently."""
    await repo.create(make_meta())
    await fake_redis.hset(keys.ticket(CARD), "state", "half-open")
    with pytest.raises(ValueError, match="unknown ticket state"):
        await repo.get(CARD)


async def test_create_uses_the_closed_ttl_for_a_closed_ticket(
    repo: CardRepo,
    fake_redis: Redis,
) -> None:
    await repo.create(
        TicketMeta(
            card=CARD,
            kind=MemeKind.GROUP,
            nopts=GROUP_OPTS,
            threshold=2,
            state="closed",
            winner=0,
            file_id=FILE_ID,
            origin_chat_id=ORIGIN_CHAT,
            origin_msg_id=ORIGIN_MSG,
            submitter_id=SUBMITTER,
        )
    )
    assert await fake_redis.ttl(keys.ticket(CARD)) == TTL_CLOSED


@pytest.mark.parametrize("reply", [None, "ok", [], ["ok", "vote", -1]])
def test_a_truncated_reply_is_rejected(reply: object) -> None:
    """The `unpack`-in-a-non-final-position hazard of §5.3, guarded on the Python side."""
    with pytest.raises(ValueError, match=r"malformed vote\.lua reply"):
        _decode_vote_result(reply)


async def test_two_cards_do_not_share_a_tally(repo: CardRepo) -> None:
    other = CardRef(chat_id=-100, message_id=56)
    await repo.create(make_meta(threshold=50))
    await repo.create(make_meta(threshold=50, card=other))
    await repo.vote(CARD, user_id=1, option=0)
    result = await repo.vote(other, user_id=1, option=0)
    assert result.counts == (1, 0, 0, 0, 0)


def test_the_script_is_registered_once_at_construction(fake_redis: Redis) -> None:
    """`register_script` precomputes the SHA, so every vote is a single `EVALSHA`."""
    first = CardRepo(fake_redis, ttl_open_sec=TTL_OPEN, ttl_closed_sec=TTL_CLOSED)
    second = CardRepo(fake_redis, ttl_open_sec=TTL_OPEN, ttl_closed_sec=TTL_CLOSED)
    assert first._vote.script == load_vote_script()
    assert re.fullmatch(r"[0-9a-f]{40}", first._vote.sha)
    assert first._vote.sha == second._vote.sha


def test_the_lua_ships_as_package_data() -> None:
    source = load_vote_script()
    assert "redis.call('LPUSH', qk, payload)" in source
    assert "\\31" in source, "the payload separator must stay the Lua decimal escape for U+001F"
