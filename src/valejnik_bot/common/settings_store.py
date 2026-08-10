"""The in-process `RuntimeSettings` snapshot and its `vb:cfg` backing hash.

Layering (§7.1):

    effective value  =  vb:cfg override  >  VALEJNIK_DEFAULTS__* env  >  field default

Merged once at startup by `load()`. Reads are attribute reads -- **0 Redis round trips** --
so every filter and handler can consult the live configuration for free. Writes validate
first and only then `HSET`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, cast

from pydantic import ValidationError

from valejnik_bot.common import keys
from valejnik_bot.common.models import RuntimeSettings

if TYPE_CHECKING:
    from collections.abc import Mapping

    from redis.asyncio import Redis

log = logging.getLogger(__name__)


def _encode(value: object) -> str:
    """Render a setting for `HSET`.

    redis-py refuses a `bool` outright (`DataError: Invalid input of type: 'bool'`,
    verified), and `"1"` / `"0"` are both parsed back to the right `bool` by pydantic.
    """
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


class SettingsStore:
    """Owns the snapshot. Constructed once, in `app.run()`, and shared through DI."""

    def __init__(self, redis: Redis, defaults: RuntimeSettings) -> None:
        self._redis = redis
        self._defaults = defaults.model_copy(deep=True)
        self._current = defaults.model_copy(deep=True)
        #: Serialises `set()`. Constructed eagerly, which is safe from 3.10 on: `asyncio.Lock`
        #: no longer binds a loop at construction time, and this object is built inside
        #: `build_dispatcher` anyway, on the loop that will use it.
        self._write_lock = asyncio.Lock()

    @property
    def current(self) -> RuntimeSettings:
        """The live snapshot. A plain attribute read: zero Redis round trips."""
        return self._current

    async def load(self) -> None:
        """Merge `vb:cfg` over the boot defaults. One `HGETALL`, one validation."""
        # `hgetall` is typed `dict[bytes | str, bytes | str]`; `make_redis` pins
        # `decode_responses=True` for the single process-wide client, so it is always `str`.
        stored = cast("Mapping[str, str]", await self._redis.hgetall(keys.settings_hash()))
        overrides: dict[str, str] = {}
        for name, value in stored.items():
            if name in RuntimeSettings.model_fields:
                overrides[name] = value
            else:
                log.warning("ignoring unknown stored setting %s", name)
        self._current = self._merge(overrides)

    async def set(self, name: str, value: object) -> RuntimeSettings:
        """Validate, persist, then swap the snapshot.

        Validation happens on a *copy* (`RuntimeSettings` has `validate_assignment=True`), so
        a rejected value leaves both the snapshot and `vb:cfg` untouched. The
        `pydantic.ValidationError` propagates; `admin/router.py` translates it to a
        `SettingError` carrying the spec's range text.

        **The whole copy -> validate -> `HSET` -> swap runs under a lock**, because it is a
        read-modify-write across an `await`. Without it two concurrent `set()`s both copy the
        *old* snapshot and the later assignment silently reverts the earlier field in the live
        process while Redis keeps both values -- the admin gets a confirmation for a change the
        running bot then ignores until the next restart, which is legacy bug #4's exact shape.
        This is reachable without two admins: `publishing/worker.py` calls
        `set("post_channel_id", ...)` from the publisher task on the `TelegramMigrateToChat`
        self-heal, and aiogram dispatches every update of one `getUpdates` batch as its own task
        in the same event-loop tick. Verified against live `redis:8-alpine`: an
        `asyncio.gather` of two `set()`s lost one of them from the snapshot while persisting
        both. The lock is uncontended in the normal case and never held across anything but one
        `HSET`.
        """
        async with self._write_lock:
            candidate = self._current.model_copy(deep=True)
            setattr(candidate, name, value)
            coerced = getattr(candidate, name)
            await self._redis.hset(keys.settings_hash(), name, _encode(coerced))
            self._current = candidate
        log.info("setting %s changed to %r", name, coerced)
        return candidate

    async def reset(self) -> None:
        """Drop every override and fall back to the boot defaults.

        Under the same lock as `set()`: it is the same delete-then-swap across an `await`, and a
        `set()` that interleaved with it would resurrect one override into the live snapshot
        while `vb:cfg` says there are none.
        """
        async with self._write_lock:
            await self._redis.delete(keys.settings_hash())
            self._current = self._defaults.model_copy(deep=True)

    def _merge(self, overrides: Mapping[str, str]) -> RuntimeSettings:
        """`model_validate(defaults | overrides)`, dropping any override that will not parse.

        A hand-edited or since-narrowed stored value is logged and replaced by the boot
        default rather than crashing startup.
        """
        base: dict[str, object] = self._defaults.model_dump()
        merged: dict[str, object] = {**base, **overrides}
        try:
            candidate = RuntimeSettings.model_validate(merged)
        except ValidationError as exc:
            bad = sorted({str(e["loc"][0]) for e in exc.errors() if e["loc"]} & set(overrides))
            if not bad:
                raise
            for name in bad:
                log.warning(
                    "dropping invalid stored setting %s=%r, using the default %r",
                    name,
                    merged[name],
                    base[name],
                )
                merged[name] = base[name]
            return RuntimeSettings.model_validate(merged)
        return candidate
