"""Two `SET ... EX <n> NX` rate limiters: the submission throttle and the admin cooldown.

Both are one Redis command on the hot path, and both lean on the same property of `SET NX`:
**it never touches an existing key**, not its value and not its TTL. That single fact is what
fixes the two legacy defects this module exists to close.

*Scope.* `Throttle` keys on `user_id` **alone** (spec §1.3.5). Legacy scoped the throttle per
`(chat_id, user_id)`, so a spammer only had to switch chats to get a fresh window; the limit
now follows the person, not the conversation. This is a deliberate behaviour change.

*A denied attempt must not extend the window.* Legacy stored `called_at` and rewrote it on
**every** attempt, including the rejected ones, so a user who kept hammering the bot pushed
the deadline forward forever and could never get through -- the throttle was, in effect,
permanent under load. `SET NX` cannot do that: the write is refused outright when the key
exists, so the window always drains. `tests/test_ratelimit.py` pins it with a live `PTTL`.

Neither class reads a setting: `window_sec` and `cooldown_sec` are passed in by the caller,
which reads them off the zero-round-trip `SettingsStore` snapshot. That keeps this module free
of aiogram, of the settings store and of every slice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from valejnik_bot.common import keys

if TYPE_CHECKING:
    from redis.asyncio import Redis

#: The value written under a limiter key. Only the key's *existence* carries meaning -- the
#: payload is never read back -- so it is a constant, matching the §4 key map ("1").
_MARK: Final[str] = "1"

#: `remaining_minutes` renders `TTL // 60`, exactly as legacy's `round(3600 - elapsed) // 60` did.
SECONDS_PER_MINUTE: Final[int] = 60


class Throttle:
    """Per-user submission throttle over `vb:th:<user_id>`."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def allow(self, user_id: int, window_sec: int) -> bool:
        """`SET vb:th:<uid> 1 EX <window> NX` -> `True` when the window was acquired.

        Returns `True` and issues **no Redis command at all** when `window_sec` is zero, which
        is how an admin disables throttling with `/set_throttle 0`. The guard is `<= 0` rather
        than `== 0` because redis-py forwards the value verbatim and `SET ... EX 0` is a
        server-side `ResponseError: invalid expire time in set` (verified) -- a misconfigured
        window must not turn every submission into an exception.

        A refused `SET NX` leaves the existing TTL untouched, so a denied attempt does not
        extend the window.
        """
        if window_sec <= 0:
            return True
        acquired = await self._redis.set(
            keys.throttle(user_id),
            _MARK,
            ex=window_sec,
            nx=True,
        )
        # redis-py returns `True` on success and `None` when NX refused the write.
        return acquired is not None


class AdminCooldown:
    """The `/admin` brute-force lockout over `vb:cd:<user_id>`."""

    def __init__(self, redis: Redis, cooldown_sec: int) -> None:
        self._redis = redis
        self._cooldown_sec = cooldown_sec

    async def remaining_minutes(self, user_id: int) -> int | None:
        """Minutes left on the lockout, or `None` when the user is not locked out.

        One `TTL`. Redis answers `-2` for a missing key and `-1` for a key with no expiry;
        both are reported as "no cooldown". `-1` cannot arise from `arm`, which always sets
        `EX`, and treating it as a live cooldown would make a hand-created key permanent.

        `TTL // 60` renders `60` in the first second after arming and counts down to `0`,
        which is the legacy shape `TXT_ADMIN_BANNED_REMAINING` was written against.
        """
        ttl = int(await self._redis.ttl(keys.admin_cooldown(user_id)))
        if ttl < 0:
            return None
        return ttl // SECONDS_PER_MINUTE

    async def arm(self, user_id: int) -> None:
        """`SET vb:cd:<uid> 1 EX <cooldown> NX` -- start the lockout.

        `NX` is not decoration: re-arming an already-armed cooldown must not restart it, or a
        user who keeps poking `/admin` would extend their own lockout indefinitely, which is
        the same defect as the legacy throttle refresh.
        """
        await self._redis.set(
            keys.admin_cooldown(user_id),
            _MARK,
            ex=self._cooldown_sec,
            nx=True,
        )
