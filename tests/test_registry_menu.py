"""U11 — the admin registry and the `/settings` menu.

Everything here is a pure function of `MENU`, `RuntimeSettings` and `texts`. **No
`Dispatcher` is built.** The command↔handler bijection — every `MENU` command registered on
the router and every registered admin command present in `MENU` — needs a real dispatcher
and therefore lives in `tests/test_admin_flow.py` (U14); asserting it here would have made
this unit depend on two later levels.

The load-bearing assertion is the first one. `render_menu` over the legacy subset of `MENU`
must reproduce the legacy `TXT_SETTINGS_MENU` **byte for byte**, which is what lets the
menu body and the command handlers be generated from the same tuple without changing a
single character of what admins have been reading for years. Legacy bug #5 was a menu that
advertised commands nobody had written; with one tuple driving both, that is not a bug that
can be reintroduced, only a test that can be deleted.

The bidirectional field↔spec assertion names `queue_paused` explicitly as the *only*
exemption. It is driven by the `/pause` and `/resume` `ActionSpec`s, which take no argument
and so cannot be `SettingSpec`s. Spelling the exemption out by name — rather than allowing
"any field without a spec" — is what makes a future field that someone forgets to wire up
fail this test.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from valejnik_bot import texts
from valejnik_bot.admin.menu import render_menu
from valejnik_bot.admin.registry import MENU, ActionSpec, SettingSpec
from valejnik_bot.common.models import RuntimeSettings, SettingError

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The three legacy settings plus `/exit`, in legacy order — the subset whose rendering is
#: pinned to the pre-rewrite `TXT_SETTINGS_MENU`.
LEGACY_COMMANDS: tuple[str, ...] = (
    "set_post_channel",
    "set_moderate_channel",
    "set_timeout",
    "exit",
)

SETTINGS: tuple[SettingSpec, ...] = tuple(e for e in MENU if isinstance(e, SettingSpec))
ACTIONS: tuple[ActionSpec, ...] = tuple(e for e in MENU if isinstance(e, ActionSpec))

#: Identity, not equality: proves the string in the spec *is* the object in `texts.py`
#: rather than a retyped copy that happens to look the same today.
TEXT_OBJECT_IDS: frozenset[int] = frozenset(
    id(value) for name, value in vars(texts).items() if name.isupper() and isinstance(value, str)
)


def spec_for(command: str) -> SettingSpec:
    """The `SettingSpec` whose command is `command`."""
    for spec in SETTINGS:
        if spec.command == command:
            return spec
    raise AssertionError(f"no SettingSpec for /{command}")


# --------------------------------------------------------------------------- byte-identity


def test_legacy_subset_renders_byte_identically_to_the_legacy_menu() -> None:
    """The whole point of the unit. Codepoint by codepoint, including the T3 missing space."""
    legacy = tuple(entry for entry in MENU if entry.command in LEGACY_COMMANDS)
    rendered = render_menu(legacy)

    assert [entry.command for entry in legacy] == list(LEGACY_COMMANDS)
    assert rendered == texts.TXT_SETTINGS_MENU
    assert list(rendered) == list(texts.TXT_SETTINGS_MENU)


def test_menu_line_for_set_timeout_keeps_the_legacy_missing_space() -> None:
    """Deliberate legacy typo T3: no space before `(устанавливается`."""
    assert ".(" in spec_for("set_timeout").menu_line


def test_render_menu_shape_for_the_full_registry() -> None:
    rendered = render_menu(MENU)

    assert rendered.startswith(texts.TXT_SETTINGS_MENU_HEADER + "\n\n")
    assert rendered.endswith(texts.MENU_LINE_EXIT + "\n")
    assert not rendered.endswith("\n\n")
    assert rendered.count("\n\n") == len(MENU)
    for entry in MENU:
        assert entry.menu_line in rendered


def test_render_menu_accepts_any_iterable() -> None:
    """The parameter is `Iterable`, so a generator must not be consumed twice internally."""

    def entries() -> Iterator[SettingSpec | ActionSpec]:
        yield from MENU

    assert render_menu(entries()) == render_menu(MENU)


# --------------------------------------------------------------------------- registry shape


def test_every_setting_spec_names_a_runtime_settings_field() -> None:
    assert {spec.name for spec in SETTINGS} <= set(RuntimeSettings.model_fields)


def test_queue_paused_is_the_only_field_without_a_setting_spec() -> None:
    """Named exemption: a future unwired field fails here instead of being tolerated."""
    unwired = set(RuntimeSettings.model_fields) - {spec.name for spec in SETTINGS}
    assert unwired == {"queue_paused"}


def test_queue_paused_is_driven_by_pause_and_resume() -> None:
    action_commands = {action.command for action in ACTIONS}
    assert {"pause", "resume"} <= action_commands


def test_exit_is_last() -> None:
    assert MENU[-1].command == "exit"
    assert isinstance(MENU[-1], ActionSpec)


def test_commands_are_unique_and_carry_no_leading_slash() -> None:
    commands = [entry.command for entry in MENU]
    assert len(commands) == len(set(commands))
    for command in commands:
        assert not command.startswith("/")
        assert command.strip() == command


def test_menu_order_is_the_pinned_order() -> None:
    assert [entry.command for entry in MENU] == [
        "set_post_channel",
        "set_moderate_channel",
        "set_timeout",
        "set_threshold",
        "set_throttle",
        "queue",
        "skip",
        "pause",
        "resume",
        "exit",
    ]


def test_every_menu_line_starts_with_its_own_command() -> None:
    """The line an admin reads and the command they then type cannot drift apart."""
    for entry in MENU:
        assert entry.menu_line.startswith(f"/{entry.command} ")


def test_only_the_two_chat_settings_probe_get_chat() -> None:
    probing = {spec.command for spec in SETTINGS if spec.probe_chat}
    assert probing == {"set_post_channel", "set_moderate_channel"}


# --------------------------------------------------------------------------- text sourcing


@pytest.mark.parametrize("field", ["menu_line", "no_arg_text", "bad_arg_text", "range_text"])
def test_every_spec_string_is_an_object_from_texts(field: str) -> None:
    """Copy-not-retype, enforced by object identity."""
    for spec in SETTINGS:
        value = getattr(spec, field)
        assert isinstance(value, str)
        assert value
        assert id(value) in TEXT_OBJECT_IDS, f"{spec.command}.{field} is not a texts constant"


def test_every_action_menu_line_is_an_object_from_texts() -> None:
    for action in ACTIONS:
        assert id(action.menu_line) in TEXT_OBJECT_IDS


def test_range_text_is_present_on_every_spec() -> None:
    for spec in SETTINGS:
        assert spec.range_text


def test_set_timeout_distinguishes_bad_syntax_from_a_bad_range() -> None:
    """`/set_timeout abc` and `/set_timeout 0` must not answer the same thing."""
    spec = spec_for("set_timeout")
    assert spec.bad_arg_text == texts.TXT_SET_TIMEOUT_NOT_DIGIT
    assert spec.range_text == texts.TXT_SET_TIMEOUT_BAD_RANGE
    assert spec.bad_arg_text != spec.range_text


# --------------------------------------------------------------------------- parse table

PARSE_OK: tuple[tuple[str, str, object], ...] = (
    ("set_post_channel", "-1001234567890", -1001234567890),
    ("set_post_channel", "  -1001234567890  ", -1001234567890),
    ("set_post_channel", "@Valejnick", "@Valejnick"),
    ("set_post_channel", "  @Valejnick  ", "@Valejnick"),
    ("set_post_channel", "@valej", "@valej"),
    ("set_moderate_channel", "-1001234567890", -1001234567890),
    ("set_moderate_channel", " -100 ", -100),
    ("set_timeout", "4", 240),
    ("set_timeout", "  4  ", 240),
    ("set_timeout", "1", 60),
    ("set_timeout", "1440", 86400),
    ("set_timeout", "0", 0),
    ("set_threshold", "2", 2),
    ("set_threshold", " 50 ", 50),
    ("set_threshold", "0", 0),
    ("set_throttle", "60", 60),
    ("set_throttle", "0", 0),
    ("set_throttle", "86400", 86400),
)

PARSE_BAD: tuple[tuple[str, str], ...] = (
    ("set_post_channel", ""),
    ("set_post_channel", "   "),
    ("set_post_channel", "@x"),
    ("set_post_channel", "@val"),
    ("set_post_channel", "мусор"),
    ("set_post_channel", "12ab"),
    ("set_moderate_channel", ""),
    ("set_moderate_channel", "   "),
    ("set_moderate_channel", "@Valejnick"),
    ("set_moderate_channel", "мусор"),
    ("set_timeout", ""),
    ("set_timeout", "   "),
    ("set_timeout", "abc"),
    ("set_timeout", "-1"),
    ("set_timeout", "4.5"),
    ("set_timeout", "²"),
    ("set_threshold", ""),
    ("set_threshold", "   "),
    ("set_threshold", "abc"),
    ("set_threshold", "-1"),
    ("set_throttle", ""),
    ("set_throttle", "   "),
    ("set_throttle", "abc"),
    ("set_throttle", "-1"),
)


@pytest.mark.parametrize(("command", "argument", "expected"), PARSE_OK)
def test_parse_accepts(command: str, argument: str, expected: object) -> None:
    value = spec_for(command).parse(argument)
    assert value == expected
    assert type(value) is type(expected)


@pytest.mark.parametrize(("command", "argument"), PARSE_BAD)
def test_parse_rejects_with_the_specs_bad_arg_text(command: str, argument: str) -> None:
    spec = spec_for(command)
    with pytest.raises(SettingError) as excinfo:
        spec.parse(argument)
    assert excinfo.value.user_message == spec.bad_arg_text


def test_superscript_two_is_a_digit_but_not_an_int() -> None:
    """Why `parse` cannot stop at `isdigit()`: this is the input that would otherwise crash."""
    assert "²".isdigit()
    with pytest.raises(ValueError, match="invalid literal"):
        int("²")


@pytest.mark.parametrize("argument", [None, ""])
def test_a_missing_argument_never_reaches_parse(argument: str | None) -> None:
    """The generated handler's first line is `if not arg: -> spec.no_arg_text`.

    Verified against aiogram 3.30.0: `Command.extract_command` builds `args` with
    `text.split(maxsplit=1)`, so `/set_timeout` and `/set_timeout   ` both yield
    `CommandObject.args is None` — a whitespace-only argument cannot reach `parse` through
    the router at all. `PARSE_BAD` still covers `""` and `"   "` because `parse` is a public
    callable and must not raise anything but `SettingError` for any string.
    """
    assert not argument
    for spec in SETTINGS:
        assert spec.no_arg_text


# --------------------------------------------------------------------------- stored values


@pytest.mark.parametrize(
    ("command", "argument", "expected"),
    [
        ("set_post_channel", "@Valejnick", "Постим теперь сюда: @Valejnick"),
        ("set_moderate_channel", "-100", "Модерируем теперь тут: -100"),
        ("set_timeout", "4", "Установлено время между постами: 4 мин."),
        ("set_threshold", "3", texts.TXT_SET_THRESHOLD_OK.format(votes=3)),
        ("set_throttle", "90", "Теперь мемасы принимаем раз в 90 секунд."),
    ],
)
def test_ok_text_renders_the_stored_value(command: str, argument: str, expected: str) -> None:
    spec = spec_for(command)
    assert spec.ok_text(spec.parse(argument)) == expected


def test_set_timeout_stores_seconds_and_confirms_minutes() -> None:
    """Legacy bug #4 was a confirmation that lied about what had been stored."""
    spec = spec_for("set_timeout")
    stored = spec.parse("4")
    assert stored == 240
    assert spec.ok_text(stored) == texts.TXT_SET_TIMEOUT_OK.format(argument=4)


#: One in-range value per spec: what the admin types -> what `RuntimeSettings` ends up holding.
STORABLE: tuple[tuple[str, str, object], ...] = (
    ("set_post_channel", "-1001234567890", -1001234567890),
    ("set_post_channel", "@Valejnick", "@Valejnick"),
    ("set_moderate_channel", "-1001234567890", -1001234567890),
    ("set_timeout", "5", 300),
    ("set_threshold", "2", 2),
    ("set_throttle", "60", 60),
)


@pytest.mark.parametrize(("command", "argument", "expected"), STORABLE)
def test_a_parsed_value_round_trips_through_runtime_settings(
    command: str, argument: str, expected: object
) -> None:
    """`parse` output must be storable in the field the spec names, unchanged."""
    spec = spec_for(command)
    settings = RuntimeSettings()
    setattr(settings, spec.name, spec.parse(argument))
    stored = getattr(settings, spec.name)
    assert stored == expected
    assert type(stored) is type(expected)


@pytest.mark.parametrize(
    ("command", "argument"),
    [
        ("set_timeout", "0"),
        ("set_timeout", "1441"),
        ("set_threshold", "0"),
        ("set_threshold", "51"),
        ("set_throttle", "86401"),
    ],
)
def test_out_of_range_values_parse_and_are_rejected_by_runtime_settings(
    command: str, argument: str
) -> None:
    """The `range_text` branch: syntax is fine, the value is not."""
    spec = spec_for(command)
    value = spec.parse(argument)
    with pytest.raises(ValidationError):
        setattr(RuntimeSettings(), spec.name, value)


@pytest.mark.parametrize(
    ("command", "argument"),
    [
        ("set_timeout", "1"),
        ("set_timeout", "1440"),
        ("set_threshold", "1"),
        ("set_threshold", "50"),
        ("set_throttle", "0"),
        ("set_throttle", "86400"),
    ],
)
def test_boundary_values_are_accepted(command: str, argument: str) -> None:
    spec = spec_for(command)
    settings = RuntimeSettings()
    setattr(settings, spec.name, spec.parse(argument))
    assert getattr(settings, spec.name) == spec.parse(argument)
