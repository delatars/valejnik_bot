"""U11 — the admin password ladder, the attempt counter and the auth cooldown.

Scope, stated up front. `AdminAuth` is the whole of the auth *mechanism*; the *policy* that
turns an attempt count into one of `TXT_PASSWORD_FAILS`, and the aiogram handlers that read
`raw_state` and reply, live in `admin/router.py` (U14, Level 3). This file therefore pins:

* every observable effect `AdminAuth` has on Redis, against a real `AdminCooldown`;
* the ladder as **data** — `TXT_PASSWORD_FAILS[n - 1]` for the `n` that `register_failure`
  returns, which is the "four escalating texts in order 1→2→3→4" contract reduced to what
  exists at this level;
* the state constants and their round trip through a real aiogram `RedisStorage`, which is
  what makes the `raw_state == ADMIN_AUTHED_STATE` comparison in the router correct;
* that the cooldown is **not** an FSM state and so cannot be escaped by `state.clear()`.

The remaining bullets of §7.5 — `/admin` replying `TXT_ADMIN_BANNED_REMAINING`, `/admin`
replying `TXT_ADMIN_ALREADY_AUTHED`, and a photo in `Admin.password` replying
`TXT_PASSWORD_WRONG_TYPE` (legacy defect N2) — are assertions about *handler registration
order*, which needs a built `Dispatcher`. They belong to `tests/test_admin_flow.py` (U14)
for the same reason the command↔handler bijection was moved there: re-implementing the
handler here would test the copy, not the router. What this file *can* do for them, and
does, is pin the exact rendered string the cooldown branch has to produce for a live TTL.

Bans, as a concept, are gone: legacy kept an in-process `Banned.USERS` dict that a restart
emptied and that was keyed on `message.from_user.username` (`None` for a user without one,
so every anonymous user shared one ban slot). This is a Redis TTL keyed on `user_id`.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import DefaultKeyBuilder, StorageKey
from aiogram.fsm.storage.redis import RedisStorage
from pydantic import SecretStr

import valejnik_bot.admin.auth as auth_module
from tests.conftest import TEST_ADMIN_PASSWORD
from valejnik_bot import texts
from valejnik_bot.admin.auth import ATTEMPT_WINDOW_SEC, AdminAuth
from valejnik_bot.admin.states import Admin
from valejnik_bot.common import keys
from valejnik_bot.common.models import ADMIN_AUTHED_STATE, ADMIN_PASSWORD_STATE
from valejnik_bot.common.ratelimit import AdminCooldown

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import BootFactory

UID: Final[int] = 777
OTHER_UID: Final[int] = 778

#: Same length as `TEST_ADMIN_PASSWORD`, one codepoint different. `hmac.compare_digest` is
#: only interesting for inputs a naive `==` would also reject, so the length must match.
SAME_LENGTH_WRONG: Final[str] = "test-passworD"

#: One hour, `BootSettings.admin_cooldown_sec`.
COOLDOWN_SEC: Final[int] = 3600


@pytest.fixture
def cooldown(fake_redis: Redis, boot: BootFactory) -> AdminCooldown:
    return AdminCooldown(fake_redis, boot().admin_cooldown_sec)


@pytest.fixture
def auth(fake_redis: Redis, boot: BootFactory, cooldown: AdminCooldown) -> AdminAuth:
    settings = boot()
    return AdminAuth(
        fake_redis,
        settings.admin_password,
        cooldown,
        settings.admin_max_attempts,
    )


# --------------------------------------------------------------------------- comparison


async def test_the_configured_password_is_accepted(auth: AdminAuth) -> None:
    assert await auth.check_password(UID, TEST_ADMIN_PASSWORD) is True


@pytest.mark.parametrize(
    "candidate",
    [
        SAME_LENGTH_WRONG,
        "",
        " test-password",
        "test-password ",
        "TEST-PASSWORD",
        "test-password-and-then-some",
    ],
)
async def test_every_other_candidate_is_rejected(auth: AdminAuth, candidate: str) -> None:
    """Including one of exactly the right length — the case `compare_digest` exists for."""
    assert len(SAME_LENGTH_WRONG) == len(TEST_ADMIN_PASSWORD)
    assert await auth.check_password(UID, candidate) is False


async def test_a_non_ascii_candidate_does_not_raise(auth: AdminAuth) -> None:
    """`hmac.compare_digest` on a `str` with a non-ASCII codepoint raises `TypeError`.

    Verified against CPython 3.12: "comparing strings with non-ASCII characters is not
    supported". A Cyrillic guess at an ASCII password is an entirely ordinary thing for a
    Russian-speaking admin to type, so both sides are encoded to UTF-8 before comparing.
    """
    assert await auth.check_password(UID, "пароль") is False


async def test_a_non_ascii_password_still_compares(
    fake_redis: Redis, cooldown: AdminCooldown
) -> None:
    cyrillic = "пароль-валежник"
    auth = AdminAuth(fake_redis, SecretStr(cyrillic), cooldown, 4)
    assert await auth.check_password(UID, cyrillic) is True
    assert await auth.check_password(UID, cyrillic[:-1] + "К") is False


def test_the_password_never_reaches_a_repr(boot: BootFactory) -> None:
    settings = boot()
    assert TEST_ADMIN_PASSWORD not in repr(settings)
    assert TEST_ADMIN_PASSWORD not in repr(settings.admin_password)
    assert settings.admin_password.get_secret_value() == TEST_ADMIN_PASSWORD


def test_the_module_compares_with_compare_digest_and_never_with_eq() -> None:
    """Structural: a future `==` on the secret is a security regression, not a style one."""
    source = Path(auth_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    compare_digest_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "compare_digest"
    ]
    assert compare_digest_calls, "admin/auth.py must compare the password with hmac.compare_digest"

    def mentions_the_secret(node: ast.AST) -> bool:
        return any(
            isinstance(child, ast.Attribute) and child.attr in {"get_secret_value", "_password"}
            for child in ast.walk(node)
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(
            isinstance(op, ast.Eq | ast.NotEq) for op in node.ops
        ):
            operands = [node.left, *node.comparators]
            assert not any(mentions_the_secret(operand) for operand in operands)


# --------------------------------------------------------------------------- attempts


async def test_failures_count_up_one_at_a_time(auth: AdminAuth) -> None:
    assert [await auth.register_failure(UID) for _ in range(4)] == [1, 2, 3, 4]


async def test_the_four_escalating_texts_arrive_in_order(auth: AdminAuth) -> None:
    """`register_failure` returns `n`; the router answers `TXT_PASSWORD_FAILS[n - 1]`."""
    spoken = [texts.TXT_PASSWORD_FAILS[await auth.register_failure(UID) - 1] for _ in range(4)]
    assert spoken == [
        texts.TXT_PASSWORD_FAIL_1,
        texts.TXT_PASSWORD_FAIL_2,
        texts.TXT_PASSWORD_FAIL_3,
        texts.TXT_PASSWORD_FAIL_4,
    ]


def test_the_ladder_is_exactly_as_long_as_max_attempts(auth: AdminAuth, boot: BootFactory) -> None:
    assert auth.max_attempts == boot().admin_max_attempts == 4
    assert len(texts.TXT_PASSWORD_FAILS) == auth.max_attempts
    for index, text in enumerate(texts.TXT_PASSWORD_FAILS):
        assert text is getattr(texts, f"TXT_PASSWORD_FAIL_{index + 1}")


async def test_the_attempt_counter_carries_a_ttl(auth: AdminAuth, fake_redis: Redis) -> None:
    """`INCR` alone creates a key with no expiry — legacy defect N9, reopened in `vb:pw:*`."""
    key = keys.admin_attempts(UID)
    await auth.register_failure(UID)

    assert await fake_redis.type(key) == "string"
    assert await fake_redis.get(key) == "1"
    assert 0 < int(await fake_redis.ttl(key)) <= ATTEMPT_WINDOW_SEC
    assert ATTEMPT_WINDOW_SEC == 600


async def test_the_ttl_is_refreshed_by_a_later_failure(auth: AdminAuth, fake_redis: Redis) -> None:
    key = keys.admin_attempts(UID)
    await auth.register_failure(UID)
    await fake_redis.expire(key, 5)
    assert await auth.register_failure(UID) == 2
    assert int(await fake_redis.ttl(key)) > 5


async def test_counters_are_per_user(auth: AdminAuth) -> None:
    assert await auth.register_failure(UID) == 1
    assert await auth.register_failure(OTHER_UID) == 1
    assert await auth.register_failure(UID) == 2


async def test_reset_restarts_the_ladder(auth: AdminAuth, fake_redis: Redis) -> None:
    await auth.register_failure(UID)
    await auth.register_failure(UID)
    await auth.reset_attempts(UID)

    assert await fake_redis.exists(keys.admin_attempts(UID)) == 0
    assert await auth.register_failure(UID) == 1


async def test_reset_is_safe_when_there_is_nothing_to_reset(auth: AdminAuth) -> None:
    await auth.reset_attempts(UID)


# --------------------------------------------------------------------------- cooldown


async def test_there_is_no_cooldown_by_default(auth: AdminAuth) -> None:
    assert await auth.cooldown_minutes(UID) is None


async def test_arming_reports_a_full_hour(auth: AdminAuth, fake_redis: Redis) -> None:
    await auth.arm_cooldown(UID)

    assert int(await fake_redis.ttl(keys.admin_cooldown(UID))) == COOLDOWN_SEC
    assert await auth.cooldown_minutes(UID) == 60


async def test_the_rendered_cooldown_text_is_the_legacy_string(
    auth: AdminAuth, fake_redis: Redis
) -> None:
    """The exact bytes the `/admin` cooldown branch has to send, for a live TTL."""
    await auth.arm_cooldown(UID)
    remaining = await auth.cooldown_minutes(UID)
    assert texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=remaining) == (
        "Ты был забанен на 1 час. Осталось: 60 минут."
    )

    await fake_redis.expire(keys.admin_cooldown(UID), 90)
    remaining = await auth.cooldown_minutes(UID)
    assert texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=remaining) == (
        "Ты был забанен на 1 час. Осталось: 1 минут."
    )


@pytest.mark.parametrize(("ttl", "expected"), [(3600, 60), (90, 1), (60, 1), (59, 0), (1, 0)])
async def test_remaining_minutes_is_ttl_floor_divided_by_sixty(
    auth: AdminAuth, fake_redis: Redis, ttl: int, expected: int
) -> None:
    await auth.arm_cooldown(UID)
    await fake_redis.expire(keys.admin_cooldown(UID), ttl)
    assert await auth.cooldown_minutes(UID) == expected


async def test_re_arming_does_not_extend_a_live_cooldown(
    auth: AdminAuth, fake_redis: Redis
) -> None:
    """Otherwise poking `/admin` during the lockout would renew it forever."""
    await auth.arm_cooldown(UID)
    await fake_redis.expire(keys.admin_cooldown(UID), 90)
    await auth.arm_cooldown(UID)
    assert int(await fake_redis.ttl(keys.admin_cooldown(UID))) <= 90


async def test_the_cooldown_is_per_user(auth: AdminAuth) -> None:
    await auth.arm_cooldown(UID)
    assert await auth.cooldown_minutes(UID) == 60
    assert await auth.cooldown_minutes(OTHER_UID) is None


async def test_the_cooldown_key_matches_the_key_map(auth: AdminAuth, fake_redis: Redis) -> None:
    await auth.arm_cooldown(UID)
    assert keys.admin_cooldown(UID) == f"vb:cd:{UID}"
    assert await fake_redis.type(keys.admin_cooldown(UID)) == "string"


async def test_the_fourth_failure_leaves_exactly_the_expected_redis_state(
    auth: AdminAuth, fake_redis: Redis
) -> None:
    """The §7.5 `n >= max_attempts` branch, in terms of what `AdminAuth` is asked to do."""
    for _ in range(auth.max_attempts - 1):
        await auth.register_failure(UID)
    assert await auth.register_failure(UID) == auth.max_attempts

    await auth.arm_cooldown(UID)
    await auth.reset_attempts(UID)

    assert await auth.cooldown_minutes(UID) == 60
    assert await fake_redis.exists(keys.admin_attempts(UID)) == 0


# --------------------------------------------------------------------------- states


def test_the_state_group_has_no_banned_state() -> None:
    """The cooldown is a Redis TTL, so there is nothing for an FSM state to represent."""
    assert Admin.__state_names__ == (ADMIN_PASSWORD_STATE, ADMIN_AUTHED_STATE)


def test_the_mirrored_constants_match_the_wire_values() -> None:
    assert Admin.password.state == ADMIN_PASSWORD_STATE == "Admin:password"
    assert Admin.authed.state == ADMIN_AUTHED_STATE == "Admin:authed"


def test_comparing_a_raw_state_against_the_str_constant_needs_no_aiogram_behaviour() -> None:
    """Legacy defect N3 was `current_state == Auth.settings`, a `str` against a `State`.

    In aiogram 3.30.0 that particular comparison would in fact work: `State.__eq__` special
    cases `str` (verified — `"Admin:authed" == Admin.authed` is `True`). The router still
    compares two `str`s, because that is correct without depending on a dunder in a library
    that has already changed its mind about it once.
    """
    raw_state: str | None = ADMIN_AUTHED_STATE
    assert raw_state == ADMIN_AUTHED_STATE
    assert raw_state != ADMIN_PASSWORD_STATE
    assert isinstance(ADMIN_AUTHED_STATE, str)
    assert isinstance(Admin.authed, State)


async def test_the_state_round_trips_through_a_real_redis_storage(fake_redis: Redis) -> None:
    """What aiogram actually stores is what `raw_state` will later be compared against."""
    storage = RedisStorage(
        redis=fake_redis,
        key_builder=DefaultKeyBuilder(prefix="vb:fsm", with_bot_id=True, with_destiny=True),
        state_ttl=604800,
        data_ttl=604800,
    )
    key = StorageKey(bot_id=42, chat_id=UID, user_id=UID)

    await storage.set_state(key, Admin.authed)
    assert await storage.get_state(key) == ADMIN_AUTHED_STATE

    await storage.set_state(key, Admin.password)
    assert await storage.get_state(key) == ADMIN_PASSWORD_STATE


async def test_clearing_the_fsm_state_does_not_lift_the_cooldown(
    auth: AdminAuth, fake_redis: Redis
) -> None:
    """Why the cooldown is a TTL and not a state: `state.clear()` must not be an escape."""
    storage = RedisStorage(
        redis=fake_redis,
        key_builder=DefaultKeyBuilder(prefix="vb:fsm", with_bot_id=True, with_destiny=True),
        state_ttl=604800,
        data_ttl=604800,
    )
    key = StorageKey(bot_id=42, chat_id=UID, user_id=UID)
    await storage.set_state(key, Admin.password)
    await auth.arm_cooldown(UID)

    await storage.set_state(key, None)

    assert await storage.get_state(key) is None
    assert await auth.cooldown_minutes(UID) == 60
