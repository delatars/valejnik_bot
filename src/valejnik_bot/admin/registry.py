"""The single source of truth for the admin panel.

``MENU`` is *one* tuple. ``admin/menu.py`` renders the ``/settings`` body by looping over
it and ``admin/router.py`` registers one handler per entry by looping over the same tuple,
so a menu line without a handler -- legacy bug #5, where ``/settings`` advertised commands
that did not exist -- is structurally unrepresentable. **There is no second list.**

Adding a setting is the three-step recipe of §7.3: a field on ``RuntimeSettings``, its
texts in ``texts.py``, one ``SettingSpec`` here above the ``/exit`` entry. The handler, the
menu line, the env override, the Redis persistence and the range validation all follow.

Division of labour inside a spec:

* ``parse`` owns **syntax** and raises ``SettingError`` carrying ``bad_arg_text``;
* ``RuntimeSettings`` owns **range** and raises ``pydantic.ValidationError``, which the
  generated handler translates to ``range_text``.

That split is why ``/set_timeout abc`` and ``/set_timeout 0`` can answer differently while
sharing one code path -- ``"0".isdigit()`` is ``True``, so a single message would have to
lie about one of the two.

This module imports ``texts`` and ``common.models`` and nothing else: never aiogram, never
redis. The ``bot.get_chat()`` probe that ``probe_chat`` asks for lives in
``admin/router.py``; the registry only carries the flag.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from valejnik_bot import texts
from valejnik_bot.common.models import MIN_CHANNEL_HANDLE_LEN, SettingError

if TYPE_CHECKING:
    from collections.abc import Callable

#: ``/set_timeout`` takes minutes and stores seconds, so ``TXT_SET_TIMEOUT_OK``
#: ("...{argument} мин.") stays truthful. Getting this conversion backwards is legacy bug #4.
SECONDS_PER_MINUTE: Final[int] = 60


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """One runtime setting: its command, its menu line and every answer it can give."""

    name: str
    """Must be a field of ``RuntimeSettings``; ``tests/test_registry_menu.py`` proves it."""

    command: str
    """Without the leading slash."""

    menu_line: str
    parse: Callable[[str], object]
    """Stripped argument -> the value to store. Raises ``SettingError`` on bad syntax."""

    ok_text: Callable[[object], str]
    """Receives the **stored** value, not the raw argument (see ``SECONDS_PER_MINUTE``)."""

    no_arg_text: str
    bad_arg_text: str
    """Unparseable argument, and the answer when the ``get_chat`` probe fails."""

    range_text: str
    """Parsed fine, rejected by ``RuntimeSettings``' range. Equals ``bad_arg_text`` where
    the setting has no meaningful distinction between the two."""

    probe_chat: bool = False
    """Verify the value with ``bot.get_chat()`` before committing it."""


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """A command that takes no argument and stores nothing of its own."""

    command: str
    menu_line: str


def _parse_digits(raw: str, message: str) -> int:
    """``isdigit()`` guard per §7.2, then ``int()``.

    The second guard is not redundant: ``"²".isdigit()`` is ``True`` while ``int("²")``
    raises ``ValueError`` (verified), and an escaping ``ValueError`` would crash the
    handler instead of answering the admin.
    """
    text = raw.strip()
    if not text.isdigit():
        raise SettingError(message)
    try:
        return int(text)
    except ValueError as exc:
        raise SettingError(message) from exc


def _parse_post_channel(raw: str) -> int | str:
    """``-100...`` stays an ``int``; ``@name`` (at least five characters) stays a ``str``.

    The post channel is only ever written to, so a handle needs no ``get_chat`` per update
    and is therefore allowed -- unlike ``moderate_chat_id``, which is compared against
    ``message.chat.id`` on every message.
    """
    text = raw.strip()
    if text.startswith("@"):
        if len(text) < MIN_CHANNEL_HANDLE_LEN:
            raise SettingError(texts.TXT_SET_POST_CHANNEL_BAD)
        return text
    try:
        return int(text)
    except ValueError as exc:
        raise SettingError(texts.TXT_SET_POST_CHANNEL_BAD) from exc


def _parse_moderate_chat(raw: str) -> int:
    """Strictly an ``int``: this value is compared, not sent to."""
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise SettingError(texts.TXT_SET_MODERATE_CHANNEL_BAD) from exc


def _parse_timeout(raw: str) -> int:
    """Minutes in, seconds out. ``0`` parses and is then rejected by the ``ge=60`` range."""
    return _parse_digits(raw, texts.TXT_SET_TIMEOUT_NOT_DIGIT) * SECONDS_PER_MINUTE


def _parse_threshold(raw: str) -> int:
    return _parse_digits(raw, texts.TXT_SET_THRESHOLD_BAD)


def _parse_throttle(raw: str) -> int:
    return _parse_digits(raw, texts.TXT_SET_THROTTLE_BAD)


def _ok_post_channel(value: object) -> str:
    return texts.TXT_SET_POST_CHANNEL_OK.format(channel=value)


def _ok_moderate_chat(value: object) -> str:
    return texts.TXT_SET_MODERATE_CHANNEL_OK.format(channel=value)


def _ok_timeout(value: object) -> str:
    """``value`` is the stored interval in **seconds**; the legacy text renders minutes."""
    seconds = value if isinstance(value, int) else int(str(value))
    return texts.TXT_SET_TIMEOUT_OK.format(argument=seconds // SECONDS_PER_MINUTE)


def _ok_threshold(value: object) -> str:
    return texts.TXT_SET_THRESHOLD_OK.format(votes=value)


def _ok_throttle(value: object) -> str:
    return texts.TXT_SET_THROTTLE_OK.format(seconds=value)


#: Order is law (§7.4): the three legacy settings verbatim and first, the v1 additions next,
#: ``/exit`` always last. ``render_menu`` over the legacy subset is byte-identical to the
#: legacy ``TXT_SETTINGS_MENU``, so byte-identity and extensibility do not fight.
MENU: Final[tuple[SettingSpec | ActionSpec, ...]] = (
    SettingSpec(
        name="post_channel_id",
        command="set_post_channel",
        menu_line=texts.MENU_LINE_SET_POST_CHANNEL,
        parse=_parse_post_channel,
        ok_text=_ok_post_channel,
        no_arg_text=texts.TXT_SET_POST_CHANNEL_NO_ARG,
        bad_arg_text=texts.TXT_SET_POST_CHANNEL_BAD,
        range_text=texts.TXT_SET_POST_CHANNEL_BAD,
        probe_chat=True,
    ),
    SettingSpec(
        name="moderate_chat_id",
        command="set_moderate_channel",
        menu_line=texts.MENU_LINE_SET_MODERATE_CHANNEL,
        parse=_parse_moderate_chat,
        ok_text=_ok_moderate_chat,
        no_arg_text=texts.TXT_SET_MODERATE_CHANNEL_NO_ARG,
        bad_arg_text=texts.TXT_SET_MODERATE_CHANNEL_BAD,
        range_text=texts.TXT_SET_MODERATE_CHANNEL_BAD,
        probe_chat=True,
    ),
    SettingSpec(
        name="post_interval_sec",
        command="set_timeout",
        menu_line=texts.MENU_LINE_SET_TIMEOUT,
        parse=_parse_timeout,
        ok_text=_ok_timeout,
        no_arg_text=texts.TXT_SET_TIMEOUT_NO_ARG,
        bad_arg_text=texts.TXT_SET_TIMEOUT_NOT_DIGIT,
        range_text=texts.TXT_SET_TIMEOUT_BAD_RANGE,
    ),
    SettingSpec(
        name="vote_threshold",
        command="set_threshold",
        menu_line=texts.MENU_LINE_SET_THRESHOLD,
        parse=_parse_threshold,
        ok_text=_ok_threshold,
        no_arg_text=texts.TXT_SET_THRESHOLD_NO_ARG,
        bad_arg_text=texts.TXT_SET_THRESHOLD_BAD,
        range_text=texts.TXT_SET_THRESHOLD_BAD,
    ),
    SettingSpec(
        name="throttle_sec",
        command="set_throttle",
        menu_line=texts.MENU_LINE_SET_THROTTLE,
        parse=_parse_throttle,
        ok_text=_ok_throttle,
        no_arg_text=texts.TXT_SET_THROTTLE_NO_ARG,
        bad_arg_text=texts.TXT_SET_THROTTLE_BAD,
        range_text=texts.TXT_SET_THROTTLE_BAD,
    ),
    ActionSpec(command="queue", menu_line=texts.MENU_LINE_QUEUE),
    ActionSpec(command="skip", menu_line=texts.MENU_LINE_SKIP),
    ActionSpec(command="pause", menu_line=texts.MENU_LINE_PAUSE),
    ActionSpec(command="resume", menu_line=texts.MENU_LINE_RESUME),
    ActionSpec(command="exit", menu_line=texts.MENU_LINE_EXIT),
)
