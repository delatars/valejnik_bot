"""The admin password ladder, with no aiogram anywhere in it.

Three deliberate properties, each closing a legacy defect:

* **The attempt counter is `INCR`, not FSM data.** aiogram's `update_data` is a non-atomic
  read-modify-write over two Redis round trips; two messages racing through it lose a count
  and the ladder skips a rung. `INCR` is one command and cannot.
* **`INCR` is always paired with `EXPIRE`.** `INCR` alone creates a key with no TTL, and §4
  declares one, so an unpaired `INCR` leaks a key per failed attempt forever -- legacy
  defect N9 (`polls:*` growing without bound) reproduced in a new keyspace.
* **The comparison is `hmac.compare_digest`, never `==`.** The password lives in a
  `SecretStr`, so it also stays out of every `repr()` and every traceback.

The cooldown is a plain Redis TTL owned by `common.ratelimit.AdminCooldown`, not an FSM
state: `state.clear()` therefore cannot escape it and a restart cannot forget it. It is an
auth rate-limit, not a user ban -- nothing else in the product consults it.
"""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Final

from valejnik_bot.common import keys

if TYPE_CHECKING:
    from pydantic import SecretStr
    from redis.asyncio import Redis

    from valejnik_bot.common.ratelimit import AdminCooldown

#: TTL of `vb:pw:<uid>`, declared by the §4 key map and by §7.5. Ten minutes of quiet resets
#: the ladder on its own, so a mistyped password does not follow an admin around all day.
ATTEMPT_WINDOW_SEC: Final[int] = 600


class AdminAuth:
    """Password comparison, the attempt counter and the cooldown, and nothing else.

    Deciding *which* text a given attempt count deserves belongs to `admin/router.py`; this
    class only supplies the count.
    """

    def __init__(
        self,
        redis: Redis,
        password: SecretStr,
        cooldown: AdminCooldown,
        max_attempts: int,
    ) -> None:
        self._redis = redis
        self._password = password
        self._cooldown = cooldown
        self._max_attempts = max_attempts

    @property
    def max_attempts(self) -> int:
        """Failures that arm the cooldown; `BootSettings.admin_max_attempts`, default 4."""
        return self._max_attempts

    async def check_password(self, user_id: int, candidate: str) -> bool:  # noqa: ARG002
        """Constant-time comparison against the configured password.

        Both sides are encoded to UTF-8 first: `hmac.compare_digest` raises
        `TypeError: comparing strings with non-ASCII characters is not supported` on a `str`
        containing a non-ASCII codepoint (verified), which a Cyrillic password -- or a
        Cyrillic *guess* at an ASCII password -- would trigger on every attempt.

        `user_id` is part of the pinned signature (§3.18) and is not consulted: the password
        is global, and per-user state is the caller's business.
        """
        secret = self._password.get_secret_value()
        return hmac.compare_digest(candidate.encode("utf-8"), secret.encode("utf-8"))

    async def register_failure(self, user_id: int) -> int:
        """One pipeline: `INCR vb:pw:<uid>` then `EXPIRE vb:pw:<uid> 600`. Returns the count.

        The `EXPIRE` is unconditional, so every failure restarts the ten-minute memory. That
        is the *opposite* of `common.ratelimit.Throttle`, which must never let a denied
        attempt extend its window -- and deliberately so. There the key is a punishment and
        refreshing it made the throttle permanent under load; here the key is a memory of
        recent failures, and someone still guessing thirty seconds later has not earned a
        clean slate.
        """
        key = keys.admin_attempts(user_id)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, ATTEMPT_WINDOW_SEC)
            result = await pipe.execute()
        return int(result[0])

    async def reset_attempts(self, user_id: int) -> None:
        """Drop the counter -- on a correct password, and on arming the cooldown.

        Deliberately **not** on re-entering the ladder with `/admin`: that command is reachable
        from inside `Admin.password`, so resetting there would let a guesser refresh the counter
        forever and the cooldown would never arm. Ten minutes of quiet
        (`ATTEMPT_WINDOW_SEC`) is what clears a stale ladder; see `admin/router.py:cmd_admin`.
        """
        await self._redis.delete(keys.admin_attempts(user_id))

    async def cooldown_minutes(self, user_id: int) -> int | None:
        """Whole minutes left on the cooldown, or `None` when there is none.

        `TTL // 60`, so it renders `60` immediately after arming and counts down to `0`.
        """
        return await self._cooldown.remaining_minutes(user_id)

    async def arm_cooldown(self, user_id: int) -> None:
        """Start the cooldown. The caller also clears the FSM state and the counter."""
        await self._cooldown.arm(user_id)
