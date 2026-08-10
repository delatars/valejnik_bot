"""Shared fixtures for the whole valejnik-bot suite.

Nothing in here touches the network, a real bot token or a real Redis server.
`fake_redis` is an in-process `fakeredis` server, `bot` is aiogram's own
`MockedBot` (vendored byte-for-byte from the 3.30.0 sdist in `tests/mocked_bot.py`)
and `boot` builds `BootSettings` with both the developer's environment and `.env`
explicitly neutralised.

Two import rules are deliberate and load-bearing:

* `valejnik_bot.app` is imported *inside* `make_dispatcher`, never at module level,
  so collecting the suite never pulls in the composition root (§12 U0).
* `valejnik_bot.common.*` is imported inside the fixture bodies too, so this file
  collects cleanly while the slices it depends on are still being written.

`MockedBot` is a **LIFO stack, not a queue** (§11.1): `add_result_for` appends and
`make_request` pops from the right, and so does `get_request`. A handler that makes
two API calls needs its results registered in reverse order, and its requests read
newest-first.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any, Final, Protocol

import fakeredis
import pytest
from aiogram.client.default import DefaultBotProperties

from tests.mocked_bot import MockedBot

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from aiogram import Bot, Dispatcher, Router
    from redis.asyncio import Redis

    from valejnik_bot.common.config import BootSettings
    from valejnik_bot.common.settings_store import SettingsStore

#: The token `MockedBot` gives itself; reused so `bot.id == 42` stays consistent.
TEST_BOT_TOKEN: Final[str] = "42:TEST"  # noqa: S105
#: The admin password every `boot()` carries unless a test overrides it.
TEST_ADMIN_PASSWORD: Final[str] = "test-password"  # noqa: S105
#: Fixed wall clock for `frozen_clock` (2023-11-14T22:13:20Z).
CLOCK_START: Final[float] = 1_700_000_000.0


class FrozenClock:
    """A stand-in for `time.time` that never ticks unless `advance` is called."""

    def __init__(self, start: float = CLOCK_START) -> None:
        self.start = start
        self.offset = 0.0

    def __call__(self) -> float:
        return self.start + self.offset

    @property
    def now(self) -> float:
        """The value `time.time()` currently returns."""
        return self.start + self.offset

    def advance(self, seconds: float) -> None:
        """Move the clock forward by `seconds` (may be fractional)."""
        self.offset += seconds


class BootFactory(Protocol):
    """`boot` — build a `BootSettings` with test defaults plus `overrides`."""

    def __call__(self, **overrides: Any) -> BootSettings: ...


class DispatcherFactory(Protocol):
    """`make_dispatcher` — assemble the real routers and services over the fixtures."""

    async def __call__(
        self,
        boot_settings: BootSettings | None = None,
        **overrides: Any,
    ) -> tuple[Bot, Dispatcher]: ...


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop every `VALEJNIK_*` variable so a developer's shell can never reach a test."""
    for name in list(os.environ):
        if name.startswith("VALEJNIK_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
async def fake_redis() -> AsyncIterator[Redis]:
    """A private in-process Redis. Two `FakeAsyncRedis()` never share a server (verified)."""
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


@pytest.fixture
def bot() -> MockedBot:
    """aiogram's `MockedBot` with no default parse mode, so texts are compared raw."""
    return MockedBot(default=DefaultBotProperties(parse_mode=None))


@pytest.fixture
def boot() -> BootFactory:
    """Factory for `BootSettings`; reads neither the real environment nor `.env`."""

    def _build(**overrides: Any) -> BootSettings:
        from valejnik_bot.common.config import BootSettings  # noqa: PLC0415

        values: dict[str, Any] = {
            "bot_token": TEST_BOT_TOKEN,
            "admin_password": TEST_ADMIN_PASSWORD,
        }
        values.update(overrides)
        return BootSettings(_env_file=None, **values)

    return _build


@pytest.fixture
async def settings(fake_redis: Redis, boot: BootFactory) -> SettingsStore:
    """A `SettingsStore` over `fake_redis` with `load()` already awaited."""
    from valejnik_bot.common.settings_store import SettingsStore  # noqa: PLC0415

    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    return store


def _slice_routers() -> tuple[Router, ...]:
    """The four module-level router singletons `app.build_dispatcher` includes, in its order.

    Imported lazily for the same reason everything else here is: `conftest` must not drag
    the slices in at collection time.
    """
    from valejnik_bot.admin.router import router as admin_router  # noqa: PLC0415
    from valejnik_bot.moderation.router import router as moderation_router  # noqa: PLC0415
    from valejnik_bot.submission.fallback import fallback_router  # noqa: PLC0415
    from valejnik_bot.submission.router import router as submission_router  # noqa: PLC0415

    return (moderation_router, admin_router, submission_router, fallback_router)


def _release_routers() -> None:
    """Detach the slice routers so the next `build_dispatcher` can attach them again.

    `Router.parent_router` is a **write-once** property: its setter raises
    `RuntimeError: Router is already attached to <Dispatcher ...>` on the second attempt
    (aiogram 3.30.0). Every router in `src/` is a module-level singleton and
    `make_dispatcher` is function-scoped, so without this the *first* test that builds a
    dispatcher passes and every later one dies in its fixture.

    This lives here rather than in `app.py` on purpose. In production `build_dispatcher`
    runs exactly once, so reaching into a private attribute is a test concern; `SLF001` is
    in `tests/**`'s per-file-ignores precisely for cases like this one.
    """
    for router in _slice_routers():
        router._parent_router = None


@pytest.fixture
def make_dispatcher(
    bot: MockedBot,
    fake_redis: Redis,
    boot: BootFactory,
) -> Iterator[DispatcherFactory]:
    """Factory returning `(bot, dp)` from the real composition root.

    `build_dispatcher` is imported lazily, inside the body, so `conftest` does not
    import `valejnik_bot.app` at collection time.

    The routers are released **before** each build (clearing whatever a previous test may
    have left attached) and **after** the test (so this fixture is a good citizen towards
    the flow-test modules, which detach their own routers the same way).
    """

    async def _build(
        boot_settings: BootSettings | None = None,
        **overrides: Any,
    ) -> tuple[Bot, Dispatcher]:
        from valejnik_bot.app import build_dispatcher  # noqa: PLC0415

        _release_routers()
        resolved = boot_settings if boot_settings is not None else boot(**overrides)
        return await build_dispatcher(bot=bot, redis=fake_redis, boot=resolved)

    yield _build
    _release_routers()


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> FrozenClock:
    """Freeze `time.time()`; call `.advance(seconds)` to move it."""
    clock = FrozenClock()
    monkeypatch.setattr(time, "time", clock)
    return clock
