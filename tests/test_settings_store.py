"""U4 — boot config, the Redis client, and the runtime settings store.

Three separate contracts are pinned here.

1. `BootSettings` refuses a blank bot token and a blank admin password. This is not
   cosmetic: `hmac.compare_digest("", "")` is `True`, so an unset `VALEJNIK_ADMIN_PASSWORD`
   would make the admin ladder satisfiable by an empty candidate.
2. `make_redis` builds the client with `socket_timeout=None` (blocker B1). redis-py 8.1.0's
   `redis.connection.DEFAULT_SOCKET_TIMEOUT` is **5 s**, so with the defaults every idle
   `BLPOP`/`BLMOVE` in the publisher worker raises `redis.exceptions.TimeoutError` after
   5.01 s. Verified against a live `redis:8-alpine` container while writing this unit; here
   it is pinned offline, on the connection kwargs the pool hands to every `Connection`.
3. `SettingsStore` layers `vb:cfg` over the env defaults over the field defaults, reads the
   snapshot with **zero** Redis round trips, and never writes a value it could not validate.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from redis import exceptions as redis_exc

from valejnik_bot.common import keys
from valejnik_bot.common.config import BootSettings
from valejnik_bot.common.logging import setup_logging
from valejnik_bot.common.models import RuntimeSettings
from valejnik_bot.common.redis_client import close_redis, make_redis
from valejnik_bot.common.settings_store import SettingsStore

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import BootFactory

STORE_LOGGER = "valejnik_bot.common.settings_store"


@pytest.fixture
def counted(fake_redis: Redis, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the name of every Redis command issued through `fake_redis`.

    `execute_command` is the single funnel every redis-py command goes through, so a
    command that does not appear in this list was never sent.
    """
    calls: list[str] = []
    original = fake_redis.execute_command

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(str(args[0]))
        return original(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "execute_command", spy)
    return calls


# --------------------------------------------------------------------------- BootSettings


def test_blank_token_and_password_are_both_rejected() -> None:
    with pytest.raises(ValidationError) as excinfo:
        BootSettings(_env_file=None)
    failed = {str(error["loc"][0]) for error in excinfo.value.errors()}
    assert failed == {"bot_token", "admin_password"}


def test_whitespace_only_secret_is_rejected() -> None:
    with pytest.raises(ValidationError) as excinfo:
        BootSettings(_env_file=None, bot_token="42:TEST", admin_password="   ")  # noqa: S106
    errors = excinfo.value.errors()
    assert [str(error["loc"][0]) for error in errors] == ["admin_password"]
    assert "must be set and non-empty" in errors[0]["msg"]


def test_boot_defaults_are_the_field_defaults(boot: BootFactory) -> None:
    settings = boot()
    assert settings.redis_url == "redis://localhost:6379/0"
    assert settings.redis_max_connections == 32
    assert settings.log_level == "INFO"
    assert settings.queue_block_sec == 5
    assert settings.queue_max_attempts == 5
    assert settings.admin_cooldown_sec == 3600
    assert settings.admin_max_attempts == 4
    assert settings.defaults == RuntimeSettings()


def test_nested_env_populates_the_runtime_defaults(
    monkeypatch: pytest.MonkeyPatch,
    boot: BootFactory,
) -> None:
    monkeypatch.setenv("VALEJNIK_DEFAULTS__POST_INTERVAL_SEC", "600")
    monkeypatch.setenv("VALEJNIK_DEFAULTS__POST_CHANNEL_ID", "@Valejnick")
    monkeypatch.setenv("VALEJNIK_DEFAULTS__QUEUE_PAUSED", "1")
    defaults = boot().defaults
    assert defaults.post_interval_sec == 600
    assert defaults.post_channel_id == "@Valejnick"
    assert defaults.queue_paused is True


def test_secrets_never_reach_repr(boot: BootFactory) -> None:
    settings = boot(bot_token="123:super-secret", admin_password="hunter2")  # noqa: S106
    assert "super-secret" not in repr(settings)
    assert "hunter2" not in repr(settings)
    assert settings.admin_password.get_secret_value() == "hunter2"


# ----------------------------------------------------------------------------- make_redis


def test_make_redis_disables_the_socket_timeout() -> None:
    """Blocker B1: a 5 s client socket timeout kills every idle BLPOP/BLMOVE."""
    client = make_redis("redis://localhost:6379/0", 32)
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] is None
    assert kwargs["socket_connect_timeout"] == 5
    assert kwargs["socket_keepalive"] is True
    assert kwargs["decode_responses"] is True
    assert client.connection_pool.max_connections == 32


def test_make_redis_configures_retry_and_health_checks() -> None:
    """`Redis.from_url(...).get_retry()` is `None` by default -- redis-py retries nothing."""
    client = make_redis("redis://localhost:6379/0", 8)
    retry = client.get_retry()
    assert retry is not None
    assert retry.get_retries() == 3
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["health_check_interval"] == 30
    # `redis.exceptions.*`, never the builtins -- §2.2 says to import the module, not the names.
    assert kwargs["retry_on_error"] == [redis_exc.ConnectionError, redis_exc.TimeoutError]
    assert kwargs["retry_on_error"][0] is not ConnectionError
    assert client.connection_pool.max_connections == 8


async def test_close_redis_closes_a_client_that_never_connected() -> None:
    client = make_redis("redis://localhost:6379/0", 4)
    await close_redis(client)


# -------------------------------------------------------------------------- setup_logging


def test_setup_logging_configures_one_stdout_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Captured rather than applied: a real `dictConfig` would evict pytest's own handlers."""
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr("logging.config.dictConfig", captured.append)

    setup_logging("debug")

    assert len(captured) == 1
    config = captured[0]
    assert config["version"] == 1
    assert config["disable_existing_loggers"] is False
    assert (
        config["formatters"]["std"]["format"] == "%(asctime)s %(levelname)-8s %(name)s %(message)s"
    )
    assert config["handlers"] == {
        "stdout": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "std",
        },
    }
    assert config["root"] == {"level": "DEBUG", "handlers": ["stdout"]}
    assert config["loggers"] == {
        "aiogram.event": {"level": "WARNING"},
        "aiogram.middlewares": {"level": "WARNING"},
    }


# --------------------------------------------------------------------------- SettingsStore


async def test_current_is_the_boot_defaults_before_load(
    fake_redis: Redis,
    boot: BootFactory,
) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    assert store.current == RuntimeSettings()


async def test_current_issues_zero_redis_commands(
    fake_redis: Redis,
    boot: BootFactory,
    counted: list[str],
) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    counted.clear()
    for _ in range(100):
        assert store.current.post_interval_sec == 300
        assert store.current.moderate_chat_id == 0
        assert store.current.queue_paused is False
    assert counted == []


async def test_load_issues_exactly_one_hgetall(
    fake_redis: Redis,
    boot: BootFactory,
    counted: list[str],
) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    assert counted == ["HGETALL"]


async def test_layering_field_default_then_env_then_redis(
    monkeypatch: pytest.MonkeyPatch,
    fake_redis: Redis,
    boot: BootFactory,
) -> None:
    assert boot().defaults.post_interval_sec == 300

    monkeypatch.setenv("VALEJNIK_DEFAULTS__POST_INTERVAL_SEC", "600")
    defaults = boot().defaults
    assert defaults.post_interval_sec == 600

    store = SettingsStore(fake_redis, defaults)
    await store.load()
    assert store.current.post_interval_sec == 600

    await fake_redis.hset(keys.settings_hash(), "post_interval_sec", "900")
    await store.load()
    assert store.current.post_interval_sec == 900


@pytest.mark.parametrize(
    ("name", "stored", "expected"),
    [
        ("post_interval_sec", "180", 180),
        ("vote_threshold", "3", 3),
        ("throttle_sec", "0", 0),
        ("queue_paused", "1", True),
        ("queue_paused", "0", False),
        ("post_channel_id", "-1001234567890", -1001234567890),
        ("post_channel_id", "@valejnick", "@valejnick"),
        ("moderate_chat_id", "-100987", -100987),
    ],
)
async def test_stored_strings_are_coerced_to_their_field_types(
    fake_redis: Redis,
    boot: BootFactory,
    name: str,
    stored: str,
    expected: object,
) -> None:
    await fake_redis.hset(keys.settings_hash(), name, stored)
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    value = getattr(store.current, name)
    assert value == expected
    assert type(value) is type(expected)


async def test_set_validates_persists_and_swaps_the_snapshot(
    fake_redis: Redis,
    boot: BootFactory,
) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()

    returned = await store.set("post_interval_sec", 240)

    assert returned.post_interval_sec == 240
    assert store.current is returned
    assert await fake_redis.hget(keys.settings_hash(), "post_interval_sec") == "240"

    fresh = SettingsStore(fake_redis, boot().defaults)
    await fresh.load()
    assert fresh.current.post_interval_sec == 240


async def test_set_coerces_before_it_writes(fake_redis: Redis, boot: BootFactory) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()

    await store.set("post_channel_id", " -1001234567890 ")
    assert store.current.post_channel_id == -1001234567890
    assert await fake_redis.hget(keys.settings_hash(), "post_channel_id") == "-1001234567890"

    await store.set("queue_paused", True)
    assert store.current.queue_paused is True
    # redis-py refuses a bare `bool`; the store stores "1"/"0", which pydantic parses back.
    assert await fake_redis.hget(keys.settings_hash(), "queue_paused") == "1"

    await store.set("queue_paused", False)
    assert await fake_redis.hget(keys.settings_hash(), "queue_paused") == "0"

    fresh = SettingsStore(fake_redis, boot().defaults)
    await fresh.load()
    assert fresh.current.queue_paused is False


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("post_interval_sec", 59),
        ("post_interval_sec", 86401),
        ("post_interval_sec", 0),
        ("vote_threshold", 0),
        ("vote_threshold", 51),
        ("throttle_sec", -1),
        ("post_channel_id", "@x"),
        ("post_channel_id", "мусор"),
        ("post_channel_id", ""),
        ("moderate_chat_id", "not-an-int"),
        ("no_such_setting", 1),
    ],
)
async def test_a_rejected_set_raises_and_writes_nothing(
    fake_redis: Redis,
    boot: BootFactory,
    counted: list[str],
    name: str,
    value: object,
) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    before = store.current
    counted.clear()

    with pytest.raises(ValidationError):
        await store.set(name, value)

    assert store.current is before
    assert counted == []
    assert await fake_redis.exists(keys.settings_hash()) == 0


async def test_a_rejected_set_leaves_an_existing_override_intact(
    fake_redis: Redis,
    boot: BootFactory,
) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    await store.set("post_interval_sec", 240)

    with pytest.raises(ValidationError):
        await store.set("post_interval_sec", 59)

    assert store.current.post_interval_sec == 240
    assert await fake_redis.hgetall(keys.settings_hash()) == {"post_interval_sec": "240"}


async def test_an_unknown_stored_field_is_ignored(
    fake_redis: Redis,
    boot: BootFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await fake_redis.hset(
        keys.settings_hash(),
        mapping={"vote_threshold": "7", "retired_knob": "x"},
    )
    store = SettingsStore(fake_redis, boot().defaults)
    with caplog.at_level(logging.WARNING, logger=STORE_LOGGER):
        await store.load()

    assert store.current.vote_threshold == 7
    assert not hasattr(store.current, "retired_knob")
    assert "retired_knob" in caplog.text


async def test_an_invalid_stored_field_is_logged_and_defaulted(
    monkeypatch: pytest.MonkeyPatch,
    fake_redis: Redis,
    boot: BootFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("VALEJNIK_DEFAULTS__POST_INTERVAL_SEC", "600")
    await fake_redis.hset(
        keys.settings_hash(),
        mapping={"post_interval_sec": "5", "vote_threshold": "9"},
    )
    store = SettingsStore(fake_redis, boot().defaults)
    with caplog.at_level(logging.WARNING, logger=STORE_LOGGER):
        await store.load()

    # the bad override falls back to the *boot* default, not to the field default
    assert store.current.post_interval_sec == 600
    # and the healthy override next to it still lands
    assert store.current.vote_threshold == 9
    assert "post_interval_sec" in caplog.text


async def test_several_invalid_stored_fields_are_all_dropped(
    fake_redis: Redis,
    boot: BootFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await fake_redis.hset(
        keys.settings_hash(),
        mapping={"post_interval_sec": "5", "vote_threshold": "999", "post_channel_id": "@x"},
    )
    store = SettingsStore(fake_redis, boot().defaults)
    with caplog.at_level(logging.WARNING, logger=STORE_LOGGER):
        await store.load()

    assert store.current == RuntimeSettings()


async def test_reset_drops_every_override(fake_redis: Redis, boot: BootFactory) -> None:
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    await store.set("vote_threshold", 5)
    await store.set("queue_paused", True)

    await store.reset()

    assert store.current == RuntimeSettings()
    assert await fake_redis.exists(keys.settings_hash()) == 0


async def test_the_store_never_mutates_the_boot_defaults(
    fake_redis: Redis,
    boot: BootFactory,
) -> None:
    defaults = boot().defaults
    store = SettingsStore(fake_redis, defaults)
    await store.load()
    await store.set("vote_threshold", 11)

    assert defaults.vote_threshold == 2
    await store.reset()
    assert store.current.vote_threshold == 2


@pytest.fixture
def suspending_hset(fake_redis: Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `HSET` yield to the event loop, the way a real socket round trip does.

    **fakeredis never suspends**: its async socket answers out of an `asyncio.Queue` that
    already holds the reply, so `await hset(...)` returns without ever reaching the scheduler
    and two `set()` calls in one `gather` run to completion one after the other. That hides
    every read-modify-write race in this module -- the race below was found against live
    `redis:8-alpine` and reproduces on fakeredis only once the `await` is a real suspension
    point. `tests/test_worker.py` documents the same fakeredis property for the same reason.
    """
    original = fake_redis.hset

    async def _yielding_hset(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return await original(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "hset", _yielding_hset)


async def test_two_concurrent_writes_both_survive_in_the_snapshot(
    fake_redis: Redis,
    boot: BootFactory,
    suspending_hset: None,
) -> None:
    """`set()` is a read-modify-write across an `await` and must be serialised.

    Regression: both calls copied the *old* snapshot before either `HSET` returned, so the later
    assignment reverted the earlier field in the live process while Redis kept both values. The
    admin got a confirmation for a change the running bot ignored until the next restart --
    legacy bug #4's exact shape, reintroduced. Verified against live `redis:8-alpine`:
    `post_interval_sec` came back as 300 in the snapshot and 900 in `vb:cfg`.

    This is reachable without two admins: `publishing/worker.py` calls
    `set("post_channel_id", ...)` from the publisher task on the `TelegramMigrateToChat`
    self-heal, and aiogram dispatches every update of one `getUpdates` batch as its own task in
    the same event-loop tick.
    """
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()

    await asyncio.gather(
        store.set("post_interval_sec", 900),
        store.set("post_channel_id", -1001999),
        store.set("vote_threshold", 7),
    )

    assert store.current.post_interval_sec == 900
    assert store.current.post_channel_id == -1001999
    assert store.current.vote_threshold == 7
    # ...and the snapshot agrees with what a restart would read back.
    reloaded = SettingsStore(fake_redis, boot().defaults)
    await reloaded.load()
    assert reloaded.current == store.current


async def test_a_concurrent_reset_and_set_do_not_interleave(
    fake_redis: Redis,
    boot: BootFactory,
    suspending_hset: None,
) -> None:
    """`reset()` shares the lock: the snapshot never disagrees with `vb:cfg` afterwards."""
    store = SettingsStore(fake_redis, boot().defaults)
    await store.load()
    await store.set("vote_threshold", 9)

    await asyncio.gather(store.reset(), store.set("vote_threshold", 3))

    reloaded = SettingsStore(fake_redis, boot().defaults)
    await reloaded.load()
    assert reloaded.current == store.current
