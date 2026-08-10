"""Structural guarantees for `common/keys.py`.

Two rules are load-bearing and neither is a nicety:

1. **No key function accepts a `str`.** Legacy bug #1 was a Redis key passed into a key
   builder, producing `vb:t:vb:t:-100:55`. Key builders take typed domain values only
   (`CardRef`, `int`), so the mistake cannot be typed. This file walks `inspect.signature`
   over every public function in the module and fails on any `str`-shaped parameter.
2. **Every produced key matches exactly one `KEY_TYPES` shape**, and every declared shape is
   produced by some function. Paired with the live `TYPE` assertions in `test_queue.py` /
   `test_vote_script.py`, that is what makes legacy bug #2 (a `hset` key later written with
   `set` -> `WRONGTYPE`) fail CI instead of production.
"""

from __future__ import annotations

import inspect
import re
from typing import TYPE_CHECKING, Final

import pytest

from valejnik_bot.common import keys
from valejnik_bot.common.models import CardRef

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

SAMPLE_CARD: Final[CardRef] = CardRef(chat_id=-1001234567890, message_id=4242)
SAMPLE_USER_ID: Final[int] = 777000123

#: Every public key builder, invoked with typed sample values. The coverage test below
#: asserts this table is total, so a new key builder without a sample fails the suite.
PRODUCED: Final[Mapping[str, str]] = {
    "ticket": keys.ticket(SAMPLE_CARD),
    "ticket_votes": keys.ticket_votes(SAMPLE_CARD),
    "queue_pending": keys.queue_pending(),
    "queue_processing": keys.queue_processing(),
    "queue_dead": keys.queue_dead(),
    "queue_wake": keys.queue_wake(),
    "queue_last_post_at": keys.queue_last_post_at(),
    "queue_attempts": keys.queue_attempts(SAMPLE_CARD),
    "throttle": keys.throttle(SAMPLE_USER_ID),
    "admin_cooldown": keys.admin_cooldown(SAMPLE_USER_ID),
    "admin_attempts": keys.admin_attempts(SAMPLE_USER_ID),
    "settings_hash": keys.settings_hash(),
    "heartbeat": keys.heartbeat(),
}

#: Matches a bare `str` anywhere in a rendered annotation: `str`, `str | None`,
#: `Sequence[str]`, `dict[str, int]`. Deliberately does not match `SomeStruct`.
_STR_IN_ANNOTATION: Final[re.Pattern[str]] = re.compile(r"\bstr\b")

_REDIS_TYPES: Final[frozenset[str]] = frozenset({"hash", "list", "string"})


def _key_functions() -> Mapping[str, Callable[..., str]]:
    """Public functions defined *in* `common.keys` (re-exports and dunders excluded)."""
    return {
        name: fn
        for name, fn in inspect.getmembers(keys, inspect.isfunction)
        if fn.__module__ == keys.__name__ and not name.startswith("_")
    }


def _render(annotation: object) -> str:
    if isinstance(annotation, str):  # `from __future__ import annotations` -> already a string
        return annotation
    return getattr(annotation, "__name__", None) or repr(annotation)


def test_no_key_function_accepts_a_str() -> None:
    """Legacy bug #1 must be unrepresentable, not merely untested."""
    offenders: list[str] = []
    for name, fn in _key_functions().items():
        for param in inspect.signature(fn).parameters.values():
            assert param.annotation is not inspect.Parameter.empty, (
                f"keys.{name}({param.name}) is unannotated; every parameter must be typed"
            )
            if _STR_IN_ANNOTATION.search(_render(param.annotation)):
                offenders.append(f"keys.{name}({param.name}: {_render(param.annotation)})")
    assert offenders == [], (
        "key builders must take typed domain values, never a str "
        f"(a key is a str, and that is legacy bug #1): {offenders}"
    )


def test_every_key_function_returns_str() -> None:
    for name, fn in _key_functions().items():
        rendered = _render(inspect.signature(fn).return_annotation)
        assert rendered == "str", f"keys.{name} must be annotated `-> str`, got {rendered!r}"


def test_sample_table_covers_every_key_function() -> None:
    assert set(_key_functions()) == set(PRODUCED)


@pytest.mark.parametrize(("name", "key"), sorted(PRODUCED.items()))
def test_key_matches_exactly_one_shape(name: str, key: str) -> None:
    matches = [pattern for pattern in keys.KEY_TYPES if re.search(pattern, key)]
    assert len(matches) == 1, f"keys.{name}() -> {key!r} matched {len(matches)} shapes: {matches}"


def test_every_declared_shape_is_produced() -> None:
    produced = tuple(PRODUCED.values())
    unmatched = [
        pattern
        for pattern in keys.KEY_TYPES
        if not any(re.search(pattern, key) for key in produced)
    ]
    assert unmatched == [], f"KEY_TYPES declares shapes no key builder produces: {unmatched}"


def test_key_types_are_anchored_regexes_of_known_redis_types() -> None:
    for pattern, redis_type in keys.KEY_TYPES.items():
        re.compile(pattern)  # a malformed source string fails here
        assert pattern.startswith("^"), f"{pattern!r} is not anchored at the start"
        assert pattern.endswith("$"), f"{pattern!r} is not anchored at the end"
        assert redis_type in _REDIS_TYPES, f"{pattern!r} declares unknown TYPE {redis_type!r}"


def test_ticket_key_is_exactly_the_documented_string() -> None:
    assert keys.ticket(CardRef(-100, 55)) == "vb:t:-100:55"
    assert keys.ticket_votes(CardRef(-100, 55)) == "vb:t:-100:55:v"


def test_negative_chat_ids_and_positive_ids_match_their_shapes() -> None:
    """`chat_id` is `-?\\d+`; `user_id` and `message_id` are always positive."""
    assert re.search(r"^vb:t:-?\d+:\d+$", keys.ticket(CardRef(-1001234567890, 1)))
    assert re.search(r"^vb:t:-?\d+:\d+$", keys.ticket(CardRef(1234, 1)))
    assert re.search(r"^vb:q:att:-?\d+:\d+$", keys.queue_attempts(CardRef(-100, 55)))
    assert re.search(r"^vb:th:\d+$", keys.throttle(1))


def test_prefix_is_vb() -> None:
    assert keys.PREFIX == "vb"
    for key in PRODUCED.values():
        assert key.startswith("vb:")
