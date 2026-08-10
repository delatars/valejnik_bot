"""Frozen golden table for ``src/valejnik_bot/texts.py``.

THIS FILE ENSHRINES DELIBERATE LEGACY TYPOS. DO NOT "FIX" THEM.
===============================================================
Everything below was copied, byte for byte, out of the pre-rewrite tree (commit ``73acb50``)
via ``texts_inventory.md`` and re-verified codepoint by codepoint against the legacy AST.
The bot's voice is the product. Several of these strings are wrong -- misspelled, ungrammatical,
mis-punctuated -- and every one of those defects is intentional and load-bearing:

* ``TXT_GROUP_POLL_ANSWERS[0]`` opens with a **LATIN** capital ``M`` (U+004D) in the middle of a
  Cyrillic sentence. It is not a Cyrillic ``М`` (U+041C). (T1)
* ``TXT_USERS_POLL_QUESTION_PREFIX`` ends with ``": "`` -- the only intra-literal trailing space in
  the codebase -- and ``TXT_USERS_POLL_QUESTION`` appends another ``":"``, so the rendered caption
  really does say ``"пользователя: : @vasya"``. (T2)
* ``MENU_LINE_SET_TIMEOUT`` has no space before ``"(устанавливается"``. (T3)
* The throttle and cooldown fragments always read ``"минут."`` / ``"секунд."`` with no plural
  agreement, and the minutes branch floor-divides the remainder into oblivion. (T4)
* Every ellipsis is three ASCII full stops (U+002E U+002E U+002E), never ``…`` (U+2026).
* ``ё`` is U+0451, never normalised to ``е``.
* A submitter with no ``@username`` or no last name renders literally as ``@None`` and
  ``LastName: None``. That is observable output, not an internal detail.

Comparison is performed on **codepoint sequences** (``tuple(ord(ch) for ch in s)``), never on a
rendered, normalised or case-folded form, because the whole class of regressions this file exists
to catch is invisible when you look at rendered text: an editor silently rewriting ``ё``, an IDE
"smart quotes / smart ellipsis" pass, or a copy-paste through a tool that transliterates Latin
``M`` into Cyrillic ``М``. If this test fails, the texts changed. That is almost never what you
wanted.
"""

from __future__ import annotations

import unicodedata
from string import Formatter
from typing import Final

import pytest

from valejnik_bot import texts

# ---------------------------------------------------------------------------
# The golden table -- transcribed from texts_inventory.md (legacy) and DESIGN.md §8.2 (v1).
# Long values are split with implicit string concatenation only to respect the 99-column limit;
# the concatenation is byte-neutral.
# ---------------------------------------------------------------------------

GOLDEN_STR: Final[dict[str, str]] = {
    # --- 1. /start ---
    "TXT_START": (
        "Шалом паря! Сейчас мы начнём валежничать по полной😎\n"
        "Скидывай мне мемасики, а уж я разберусь что с ними делать😉"
    ),
    # --- 2. Admin authentication ladder ---
    "TXT_ADMIN_ASK_PASSWORD": "А ну-ка дядя, напиши мне то что я хочу увидеть.",
    "TXT_ADMIN_ALREADY_AUTHED": "Ты уже избранный, и можешь все (/settings).",
    "TXT_PASSWORD_OK": "О боги, ты избранный!\nНааа... валяй, что вздумается /settings",
    "TXT_PASSWORD_FAIL_1": (
        "Херня какая-то, наверное ты что-то не то ввел\nДавай-ка еще разок попробуй."
    ),
    "TXT_PASSWORD_FAIL_2": "Ну ты криворукий канеш)\nДавай-ка еще разок попробуй.",
    "TXT_PASSWORD_FAIL_3": "Ты чё это взломать меня удумал?\nЛадно дам тебе еще шанс.",
    "TXT_PASSWORD_FAIL_4": "Ну все дядя, ты доигрался, увидимся через час.",
    "TXT_ADMIN_BANNED_REMAINING": "Ты был забанен на 1 час. Осталось: {remaining} минут.",
    "TXT_PASSWORD_WRONG_TYPE": (
        "Дядя ты нормальный?! Даже ребенок знает что пароль это набор символов.\n"
        "Давай-ка еще разок попробуй."
    ),
    # --- 3. Settings menu ---
    "TXT_SETTINGS_MENU": (
        "Ты находишься в меню настроек:\n\n"
        "/set_post_channel <channel_id> - Установить канал в который постить после модерации.\n\n"
        "/set_moderate_channel <channel_id> - Установить канал в который отправлять "
        "на модерацию.\n\n"
        "/set_timeout <timeout> - Установить таймаут между постами в "
        "канал.(устанавливается в минутах)\n\n"
        "/exit - Выйти из настроек.\n"
    ),
    "TXT_SETTINGS_MENU_HEADER": "Ты находишься в меню настроек:",
    "MENU_LINE_SET_POST_CHANNEL": (
        "/set_post_channel <channel_id> - Установить канал в который постить после модерации."
    ),
    "MENU_LINE_SET_MODERATE_CHANNEL": (
        "/set_moderate_channel <channel_id> - Установить канал в который отправлять на модерацию."
    ),
    "MENU_LINE_SET_TIMEOUT": (
        "/set_timeout <timeout> - Установить таймаут между постами в "
        "канал.(устанавливается в минутах)"
    ),
    "MENU_LINE_SET_THRESHOLD": (
        "/set_threshold <votes> - Установить сколько голосов нужно для решения."
    ),
    "MENU_LINE_SET_THROTTLE": (
        "/set_throttle <seconds> - Установить как часто один человек может слать "
        "мемасы.(в секундах)"
    ),
    "MENU_LINE_QUEUE": "/queue - Посмотреть что там с очередью.",
    "MENU_LINE_SKIP": "/skip - Выкинуть из очереди следующий мемас.",
    "MENU_LINE_PAUSE": "/pause - Приостановить постинг.",
    "MENU_LINE_RESUME": "/resume - Продолжить постинг.",
    "MENU_LINE_EXIT": "/exit - Выйти из настроек.",
    "TXT_EXIT": "Если что ты знаешь, как вернуться😉",
    # --- 4. /set_timeout ---
    "TXT_SET_TIMEOUT_NO_ARG": "Необходим аргумент <timeout>: Например: /set_timeout 4",
    "TXT_SET_TIMEOUT_NOT_DIGIT": "Аргумент <timeout> должен быть числом: Например: /set_timeout 4",
    "TXT_SET_TIMEOUT_BAD_RANGE": (
        "Аргумент <timeout> должен быть от 1 до 1440: Например: /set_timeout 4"
    ),
    "TXT_SET_TIMEOUT_OK": "Установлено время между постами: {argument} мин.",
    # --- 5. Throttle ---
    "TXT_THROTTLE_UNIT_SECONDS": "{n} секунд.",
    "TXT_THROTTLE_UNIT_MINUTES": "{n} минут.",
    "TXT_THROTTLED": "Извините, но мемасы можно отправлять раз в {val}\nПожалуйста подождите...",
    # --- 6. Catch-all ---
    "TXT_ANY_MESSAGE": "Моя вас не понимать, я уважаю только мемасы.",
    # --- 7. Meme submission acknowledgement ---
    "TXT_MEME_SENT_TO_MODERATION": (
        "Мемас отправлен на модерацию. Благодарим вас за помощь в сборе валежника."
    ),
    # --- 8. Group card ---
    "TXT_GROUP_POLL_QUESTION": "Опана... Новый мемасик подъехал! Аппрувим?",
    # --- 9. User card ---
    "TXT_USERS_POLL_QUESTION_PREFIX": "Ахтунг! мемас от пользователя: ",
    "TXT_USERS_POLL_QUESTION": (
        "{prefix}: @{username}\n"
        "Доп. инфа:\n"
        "Bot: {is_bot} | UserName: {username} | - LastName: {last_name} | "
        "- FirstName: {first_name}"
    ),
    "TXT_YES": "Да",
    "TXT_NO": "Нет",
    # --- 10. Queue worker ---
    "TXT_NEED_ADMIN_RIGHTS": (
        "Мне нужны права администратора на отправку сообщений, чтобы отправить пост в канал: "
        "{channel}"
    ),
    # --- 11. Vote feedback (v1) ---
    "TXT_VOTE_ACCEPTED": "Голос засчитан.",
    "TXT_VOTE_REVOTED": "Передумал? Ладно, перезаписал.",
    "TXT_VOTE_WITHDRAWN": "Голос забрал обратно.",
    "TXT_VOTE_CLOSED": "Поздняк метаться, уже решили.",
    "TXT_VOTE_GONE": "А мемаса-то уже и нет.",
    # --- 12. Settings validation (v1) ---
    "TXT_SET_POST_CHANNEL_NO_ARG": (
        "Необходим аргумент <channel_id>: Например: /set_post_channel @Valejnick"
    ),
    "TXT_SET_POST_CHANNEL_BAD": (
        "Аргумент <channel_id> должен быть числом или @именем: Например: /set_post_channel "
        "@Valejnick"
    ),
    "TXT_SET_POST_CHANNEL_OK": "Постим теперь сюда: {channel}",
    "TXT_SET_MODERATE_CHANNEL_NO_ARG": (
        "Необходим аргумент <channel_id>: Например: /set_moderate_channel -1001234567890"
    ),
    "TXT_SET_MODERATE_CHANNEL_BAD": (
        "Аргумент <channel_id> должен быть числом: Например: /set_moderate_channel -1001234567890"
    ),
    "TXT_SET_MODERATE_CHANNEL_OK": "Модерируем теперь тут: {channel}",
    "TXT_SET_THRESHOLD_NO_ARG": "Необходим аргумент <votes>: Например: /set_threshold 2",
    "TXT_SET_THRESHOLD_BAD": (
        "Аргумент <votes> должен быть числом от 1 до 50: Например: /set_threshold 2"
    ),
    "TXT_SET_THRESHOLD_OK": (
        "Теперь для решения хватит голосов: {votes}. Новых мемасов, старые доголосуют по-старому."
    ),
    "TXT_SET_THROTTLE_NO_ARG": "Необходим аргумент <seconds>: Например: /set_throttle 60",
    "TXT_SET_THROTTLE_BAD": (
        "Аргумент <seconds> должен быть числом от 0 до 86400: Например: /set_throttle 60"
    ),
    "TXT_SET_THROTTLE_OK": "Теперь мемасы принимаем раз в {seconds} секунд.",
    # --- 13. Queue control (v1) ---
    "TXT_QUEUE_STATUS": (
        "В очереди: {pending}\n"
        "В работе: {processing}\n"
        "Потеряшки: {dead}\n"
        "Постим раз в {minutes} мин.\n"
        "Следующий через: {eta} сек.\n"
        "Канал: {channel}\n"
        "Пауза: {paused}"
    ),
    "TXT_QUEUE_PAUSED_YES": "Да",
    "TXT_QUEUE_PAUSED_NO": "Нет",
    "TXT_SKIP_OK": "Выкинул из очереди, не судьба.",
    "TXT_SKIP_EMPTY": "А выкидывать-то нечего, очередь пустая.",
    "TXT_PAUSED": "Встали, покурили. Постить не буду.",
    "TXT_RESUMED": "Ну погнали обратно, валежник сам себя не соберёт.",
}

GOLDEN_SEQ: Final[dict[str, tuple[str, ...]]] = {
    "TXT_PASSWORD_FAILS": (
        "Херня какая-то, наверное ты что-то не то ввел\nДавай-ка еще разок попробуй.",
        "Ну ты криворукий канеш)\nДавай-ка еще разок попробуй.",
        "Ты чё это взломать меня удумал?\nЛадно дам тебе еще шанс.",
        "Ну все дядя, ты доигрался, увидимся через час.",
    ),
    "TXT_GROUP_POLL_OPTIONS": (
        "Канеш.👍",
        "Баян.🙈",
        "Не смешной.🤮",
        "Сложнаааа...🤯",
        "На редактирование!🤢👎",
    ),
    "TXT_GROUP_POLL_ANSWERS": (
        "Mемас добавлен в очередь! Спасибо за сбор валежника.",
        "Годно, но уже баян.",
        "Мы очень пытались, но никто не заорал.",
        "Сори, но чёт сложнааааа...",
        "Слышь пёс! Отредактируй пикчу!",
    ),
    "TXT_USERS_POLL_OPTIONS": (
        "Аппрувим.",
        "Баян.",
        "Не смешной.",
        "Сложнаааа...",
        "На редактирование!",
        "Фото члена",
    ),
    "TXT_USERS_POLL_ANSWERS": (
        "Годно, отправили в печать!",
        "Годно, но уже баян.",
        "Мы очень пытались, но никто не заорал.",
        "Сори, но чёт сложнааааа...",
        "Это че за колхоз?! Отредактируй пикчу!",
        "На пикче нехватает твоей мамки.",
    ),
}

# ---------------------------------------------------------------------------
# Codepoint machinery
# ---------------------------------------------------------------------------

ELLIPSIS = 0x2026
FULL_STOP = 0x002E
COLON = 0x003A
SPACE = 0x0020
LEFT_PAREN = 0x0028
YO = 0x0451  # CYRILLIC SMALL LETTER IO
LATIN_M = 0x004D
VARIATION_SELECTOR_16 = 0xFE0F
ZERO_WIDTH_JOINER = 0x200D


def codepoints(value: str) -> tuple[int, ...]:
    return tuple(ord(ch) for ch in value)


def describe(index: int, got: int, want: int) -> str:
    def one(cp: int) -> str:
        try:
            name = unicodedata.name(chr(cp))
        except ValueError:
            name = "<unnamed>"
        return f"U+{cp:04X} ({name!s})"

    return f"first difference at index {index}: got {one(got)}, golden has {one(want)}"


def assert_same_codepoints(label: str, actual: str, golden: str) -> None:
    got, want = codepoints(actual), codepoints(golden)
    if got == want:
        return
    for i, (a, b) in enumerate(zip(got, want, strict=False)):
        if a != b:
            pytest.fail(f"{label}: {describe(i, a, b)}")
    pytest.fail(f"{label}: length differs -- got {len(got)} codepoints, golden has {len(want)}")


def all_constants() -> list[tuple[str, str]]:
    """Every user-facing string in texts.py, flattened, as (label, value)."""
    out: list[tuple[str, str]] = []
    for name in sorted(public_names()):
        value = getattr(texts, name)
        if isinstance(value, str):
            out.append((name, value))
        else:
            out.extend((f"{name}[{i}]", item) for i, item in enumerate(value))
    return out


def public_names() -> list[str]:
    return [n for n in dir(texts) if n.isupper() and not n.startswith("_")]


# ---------------------------------------------------------------------------
# The golden comparison itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(GOLDEN_STR))
def test_scalar_constant_is_codepoint_identical(name: str) -> None:
    value = getattr(texts, name)
    assert isinstance(value, str), f"{name} must be a str"
    assert_same_codepoints(name, value, GOLDEN_STR[name])


@pytest.mark.parametrize("name", sorted(GOLDEN_SEQ))
def test_sequence_constant_is_codepoint_identical(name: str) -> None:
    value = getattr(texts, name)
    assert isinstance(value, tuple), f"{name} must be a tuple, not a list"
    golden = GOLDEN_SEQ[name]
    assert len(value) == len(golden), f"{name}: got {len(value)} entries, golden has {len(golden)}"
    for i, (actual, want) in enumerate(zip(value, golden, strict=True)):
        assert_same_codepoints(f"{name}[{i}]", actual, want)


def test_every_public_constant_is_covered_by_the_golden_table() -> None:
    """A new constant added to texts.py without a golden entry fails here, by design."""
    covered = set(GOLDEN_STR) | set(GOLDEN_SEQ)
    assert set(public_names()) == covered


def test_golden_table_has_no_entry_for_a_missing_constant() -> None:
    missing = sorted(n for n in (set(GOLDEN_STR) | set(GOLDEN_SEQ)) if not hasattr(texts, n))
    assert missing == []


# ---------------------------------------------------------------------------
# T1 -- the Latin M
# ---------------------------------------------------------------------------


def test_group_answer_zero_starts_with_a_latin_m_not_a_cyrillic_one() -> None:
    """'Mемас добавлен в очередь!' -- the M is U+004D. This is the joke. Leave it alone."""
    first = texts.TXT_GROUP_POLL_ANSWERS[0][0]
    assert ord(first) == LATIN_M
    assert unicodedata.name(first) == "LATIN CAPITAL LETTER M"
    # the rest of the word is Cyrillic, which is exactly what makes it a typo
    assert unicodedata.name(texts.TXT_GROUP_POLL_ANSWERS[0][1]) == "CYRILLIC SMALL LETTER IE"


# ---------------------------------------------------------------------------
# T2 -- the trailing space and the double colon
# ---------------------------------------------------------------------------


def test_users_poll_prefix_ends_with_colon_space() -> None:
    assert codepoints(texts.TXT_USERS_POLL_QUESTION_PREFIX)[-2:] == (COLON, SPACE)


def test_it_is_the_only_constant_that_ends_with_a_space() -> None:
    offenders = [label for label, value in all_constants() if value.endswith(" ")]
    assert offenders == ["TXT_USERS_POLL_QUESTION_PREFIX"]


def test_rendered_attribution_carries_the_double_colon() -> None:
    rendered = texts.TXT_USERS_POLL_QUESTION.format(
        prefix=texts.TXT_USERS_POLL_QUESTION_PREFIX,
        username="vasya",
        is_bot=texts.TXT_NO,
        last_name=None,
        first_name="Вася",
    )
    golden = (
        "Ахтунг! мемас от пользователя: : @vasya\n"
        "Доп. инфа:\n"
        "Bot: Нет | UserName: vasya | - LastName: None | - FirstName: Вася"
    )
    assert_same_codepoints("rendered attribution", rendered, golden)
    assert ": : @" in rendered


def test_rendered_attribution_leaks_none_for_a_username_less_user() -> None:
    rendered = texts.TXT_USERS_POLL_QUESTION.format(
        prefix=texts.TXT_USERS_POLL_QUESTION_PREFIX,
        username=None,
        is_bot=texts.TXT_YES,
        last_name=None,
        first_name="Вася",
    )
    golden = (
        "Ахтунг! мемас от пользователя: : @None\n"
        "Доп. инфа:\n"
        "Bot: Да | UserName: None | - LastName: None | - FirstName: Вася"
    )
    assert_same_codepoints("rendered attribution (@None)", rendered, golden)


# ---------------------------------------------------------------------------
# T3 -- no space before the parenthesis
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["MENU_LINE_SET_TIMEOUT", "TXT_SETTINGS_MENU"])
def test_set_timeout_line_has_no_space_before_the_parenthesis(name: str) -> None:
    value: str = getattr(texts, name)
    i = value.index("(")
    assert codepoints(value)[i - 1 : i + 1] == (FULL_STOP, LEFT_PAREN)
    assert "канал. (" not in value


# ---------------------------------------------------------------------------
# T4 -- always "минут." / "секунд.", floor-divided, no plural agreement
# ---------------------------------------------------------------------------


def throttle_text(throttle_sec: int) -> str:
    """The §8.2.1 composition formula, transcribed from legacy handlers/messages.py:18-20."""
    template = (
        texts.TXT_THROTTLE_UNIT_SECONDS
        if throttle_sec // 60 == 0
        else texts.TXT_THROTTLE_UNIT_MINUTES
    )
    val = template.format(n=throttle_sec if throttle_sec // 60 == 0 else throttle_sec // 60)
    return texts.TXT_THROTTLED.format(val=val)


@pytest.mark.parametrize(
    ("throttle_sec", "golden"),
    [
        (0, "Извините, но мемасы можно отправлять раз в 0 секунд.\nПожалуйста подождите..."),
        (30, "Извините, но мемасы можно отправлять раз в 30 секунд.\nПожалуйста подождите..."),
        (59, "Извините, но мемасы можно отправлять раз в 59 секунд.\nПожалуйста подождите..."),
        (60, "Извините, но мемасы можно отправлять раз в 1 минут.\nПожалуйста подождите..."),
        (90, "Извините, но мемасы можно отправлять раз в 1 минут.\nПожалуйста подождите..."),
        (120, "Извините, но мемасы можно отправлять раз в 2 минут.\nПожалуйста подождите..."),
    ],
)
def test_throttle_branch_renders_the_legacy_bytes(throttle_sec: int, golden: str) -> None:
    """90 -> '1 минут.' loses the remaining 30 s, and it is never 'минуту'. Both on purpose."""
    assert_same_codepoints(f"throttle({throttle_sec})", throttle_text(throttle_sec), golden)


@pytest.mark.parametrize("remaining", [59, 1, 0])
def test_cooldown_remaining_is_always_minut(remaining: int) -> None:
    rendered = texts.TXT_ADMIN_BANNED_REMAINING.format(remaining=remaining)
    assert rendered.endswith(f"{remaining} минут.")


# ---------------------------------------------------------------------------
# Ellipsis, ё, emoji -- the silent-normalisation class
# ---------------------------------------------------------------------------

ELLIPSIS_CARRIERS: Final[tuple[str, ...]] = (
    "TXT_PASSWORD_OK",
    "TXT_THROTTLED",
    "TXT_GROUP_POLL_QUESTION",
    "TXT_GROUP_POLL_OPTIONS[3]",
    "TXT_GROUP_POLL_ANSWERS[3]",
    "TXT_USERS_POLL_OPTIONS[3]",
    "TXT_USERS_POLL_ANSWERS[3]",
)

YO_CARRIERS: Final[tuple[str, ...]] = (
    "TXT_START",
    "TXT_PASSWORD_FAIL_3",
    "TXT_PASSWORD_FAILS[2]",
    "TXT_GROUP_POLL_ANSWERS[3]",
    "TXT_GROUP_POLL_ANSWERS[4]",
    "TXT_USERS_POLL_ANSWERS[3]",
    "TXT_RESUMED",
)

#: label -> the exact non-BMP codepoints it must contain, in order.
EMOJI: Final[dict[str, tuple[int, ...]]] = {
    "TXT_START": (0x1F60E, 0x1F609),
    "TXT_EXIT": (0x1F609,),
    "TXT_GROUP_POLL_OPTIONS[0]": (0x1F44D,),
    "TXT_GROUP_POLL_OPTIONS[1]": (0x1F648,),
    "TXT_GROUP_POLL_OPTIONS[2]": (0x1F92E,),
    "TXT_GROUP_POLL_OPTIONS[3]": (0x1F92F,),
    "TXT_GROUP_POLL_OPTIONS[4]": (0x1F922, 0x1F44E),
}


def test_no_unicode_ellipsis_anywhere() -> None:
    """`…` (U+2026) is what a 'smart' editor turns `...` into. It must never appear."""
    offenders = [label for label, value in all_constants() if ELLIPSIS in codepoints(value)]
    assert offenders == []


def test_ellipsis_carriers_use_three_ascii_full_stops() -> None:
    found = dict(all_constants())
    for label in ELLIPSIS_CARRIERS:
        cps = codepoints(found[label])
        runs = [i for i in range(len(cps) - 2) if cps[i : i + 3] == (FULL_STOP,) * 3]
        assert runs, f"{label} lost its three ASCII full stops"


def test_the_set_of_ellipsis_carriers_has_not_changed() -> None:
    actual = tuple(label for label, value in all_constants() if "..." in value)
    assert sorted(actual) == sorted(ELLIPSIS_CARRIERS)


def test_yo_is_never_normalised_to_ye() -> None:
    found = dict(all_constants())
    for label in YO_CARRIERS:
        assert YO in codepoints(found[label]), f"{label} lost its ё (U+0451)"


def test_the_set_of_yo_carriers_has_not_changed() -> None:
    actual = tuple(label for label, value in all_constants() if "ё" in value)
    assert sorted(actual) == sorted(YO_CARRIERS)


@pytest.mark.parametrize("label", sorted(EMOJI))
def test_emoji_are_the_exact_legacy_codepoints(label: str) -> None:
    value = dict(all_constants())[label]
    non_bmp = tuple(cp for cp in codepoints(value) if cp > 0xFFFF)
    assert non_bmp == EMOJI[label]


def test_no_variation_selectors_or_zero_width_joiners() -> None:
    """Legacy emoji are bare single codepoints. A VS-16 or a ZWJ means someone re-typed one."""
    offenders = [
        label
        for label, value in all_constants()
        if VARIATION_SELECTOR_16 in codepoints(value) or ZERO_WIDTH_JOINER in codepoints(value)
    ]
    assert offenders == []


def test_the_set_of_emoji_carriers_has_not_changed() -> None:
    actual = [label for label, value in all_constants() if any(ord(c) > 0xFFFF for c in value)]
    assert sorted(actual) == sorted(EMOJI)


# ---------------------------------------------------------------------------
# Structural invariants
# ---------------------------------------------------------------------------


def test_group_card_has_five_options() -> None:
    assert len(texts.TXT_GROUP_POLL_OPTIONS) == 5


def test_user_card_has_six_options() -> None:
    assert len(texts.TXT_USERS_POLL_OPTIONS) == 6


@pytest.mark.parametrize(
    ("options", "answers"),
    [
        ("TXT_GROUP_POLL_OPTIONS", "TXT_GROUP_POLL_ANSWERS"),
        ("TXT_USERS_POLL_OPTIONS", "TXT_USERS_POLL_ANSWERS"),
    ],
)
def test_options_and_answers_have_the_same_length(options: str, answers: str) -> None:
    """A verdict is looked up by the winning option index; a mismatch is an IndexError in prod."""
    assert len(getattr(texts, options)) == len(getattr(texts, answers))


def test_shared_verdicts_between_the_two_tables_are_identical() -> None:
    """Indices 1-3 are byte-identical between the two answer tables; 0, 4 and 5 are not."""
    for i in (1, 2, 3):
        assert_same_codepoints(
            f"ANSWERS[{i}]",
            texts.TXT_USERS_POLL_ANSWERS[i],
            texts.TXT_GROUP_POLL_ANSWERS[i],
        )
    assert texts.TXT_USERS_POLL_ANSWERS[0] != texts.TXT_GROUP_POLL_ANSWERS[0]
    assert texts.TXT_USERS_POLL_ANSWERS[4] != texts.TXT_GROUP_POLL_ANSWERS[4]


def test_password_fail_ladder_is_the_four_constants_in_order() -> None:
    assert texts.TXT_PASSWORD_FAILS == (
        texts.TXT_PASSWORD_FAIL_1,
        texts.TXT_PASSWORD_FAIL_2,
        texts.TXT_PASSWORD_FAIL_3,
        texts.TXT_PASSWORD_FAIL_4,
    )


def test_legacy_menu_recomposes_byte_for_byte_from_its_parts() -> None:
    """`admin/menu.py` renders exactly this. If it drifts, `/settings` stops being legacy."""
    legacy_four = (
        texts.MENU_LINE_SET_POST_CHANNEL,
        texts.MENU_LINE_SET_MODERATE_CHANNEL,
        texts.MENU_LINE_SET_TIMEOUT,
        texts.MENU_LINE_EXIT,
    )
    composed = texts.TXT_SETTINGS_MENU_HEADER + "\n\n" + "\n\n".join(legacy_four) + "\n"
    assert_same_codepoints("recomposed menu", composed, texts.TXT_SETTINGS_MENU)


def test_menu_body_keeps_its_trailing_newline() -> None:
    assert texts.TXT_SETTINGS_MENU.endswith("\n")
    assert not texts.TXT_SETTINGS_MENU.endswith("\n\n")


def test_no_menu_line_carries_its_own_separator() -> None:
    for name in sorted(n for n in public_names() if n.startswith("MENU_LINE_")):
        assert "\n" not in getattr(texts, name), name


# ---------------------------------------------------------------------------
# Template holes -- renaming one silently breaks every caller's .format()
# ---------------------------------------------------------------------------

HOLES: Final[dict[str, frozenset[str]]] = {
    "TXT_ADMIN_BANNED_REMAINING": frozenset({"remaining"}),
    "TXT_NEED_ADMIN_RIGHTS": frozenset({"channel"}),
    "TXT_QUEUE_STATUS": frozenset(
        {"pending", "processing", "dead", "minutes", "eta", "channel", "paused"}
    ),
    "TXT_SET_MODERATE_CHANNEL_OK": frozenset({"channel"}),
    "TXT_SET_POST_CHANNEL_OK": frozenset({"channel"}),
    "TXT_SET_THRESHOLD_OK": frozenset({"votes"}),
    "TXT_SET_THROTTLE_OK": frozenset({"seconds"}),
    "TXT_SET_TIMEOUT_OK": frozenset({"argument"}),
    "TXT_THROTTLED": frozenset({"val"}),
    "TXT_THROTTLE_UNIT_MINUTES": frozenset({"n"}),
    "TXT_THROTTLE_UNIT_SECONDS": frozenset({"n"}),
    "TXT_USERS_POLL_QUESTION": frozenset(
        {"prefix", "username", "is_bot", "last_name", "first_name"}
    ),
}


def holes_of(value: str) -> frozenset[str]:
    return frozenset(field for _, field, _, _ in Formatter().parse(value) if field)


def test_template_holes_are_exactly_as_declared() -> None:
    actual = {label: holes_of(value) for label, value in all_constants() if holes_of(value)}
    assert actual == HOLES


def test_no_constant_uses_a_positional_or_implicit_hole() -> None:
    """`{}` / `{0}` would make every call site positional and order-sensitive."""
    for label, value in all_constants():
        for _, field, _, _ in Formatter().parse(value):
            assert field is None or (field != "" and not field.isdigit()), label


# ---------------------------------------------------------------------------
# Cross-check against moderation/kinds.py once that module exists
# ---------------------------------------------------------------------------


def test_kinds_lookup_tables_are_these_tuples() -> None:
    kinds = pytest.importorskip("valejnik_bot.moderation.kinds")
    models = pytest.importorskip("valejnik_bot.common.models")
    meme_kind = models.MemeKind
    assert kinds.OPTIONS[meme_kind.GROUP] == texts.TXT_GROUP_POLL_OPTIONS
    assert kinds.ANSWERS[meme_kind.GROUP] == texts.TXT_GROUP_POLL_ANSWERS
    assert kinds.OPTIONS[meme_kind.USER] == texts.TXT_USERS_POLL_OPTIONS
    assert kinds.ANSWERS[meme_kind.USER] == texts.TXT_USERS_POLL_ANSWERS
    for kind in meme_kind:
        assert len(kinds.OPTIONS[kind]) == len(kinds.ANSWERS[kind])
    assert kinds.APPROVE_INDEX == 0
