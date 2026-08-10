"""Every user-facing string in the product, and nothing else.

This module is data. It contains no logic, no f-strings, no imports from ``valejnik_bot``
and no aiogram. Templates are ``.format()``-shaped literals; the caller does the formatting.

READ THIS BEFORE YOU "FIX" ANYTHING HERE
========================================
The legacy strings below were **copied**, byte for byte, out of the pre-rewrite tree
(commit ``73acb50``) and re-verified codepoint by codepoint against it. Several of them are
wrong in ways a spellchecker, an IDE quick-fix or a well-meaning contributor will want to
correct. Do not correct them. They are the product's voice and they are pinned by
``tests/test_texts_golden.py``:

* ``TXT_GROUP_POLL_ANSWERS[0]`` starts with a **LATIN** capital ``M`` (U+004D) in the middle
  of an otherwise Cyrillic sentence.
* ``TXT_USERS_POLL_QUESTION_PREFIX`` ends with ``": "`` and ``TXT_USERS_POLL_QUESTION`` adds
  another ``":"`` -- the rendered caption really does contain a double colon.
* ``MENU_LINE_SET_TIMEOUT`` has **no space** before ``"(устанавливается"``.
* The throttle and cooldown fragments always say ``"минут."`` / ``"секунд."`` with no plural
  agreement, and the minutes branch floor-divides the remainder away.
* Every ellipsis is three ASCII full stops (U+002E), never ``…`` (U+2026).
* ``ё`` is U+0451, not ``е``.
* Users without a username or last name render literally as ``@None`` / ``LastName: None``.

New v1 strings (vote feedback, the new settings validators, queue control, the new menu
lines) were authored in the same register and are normative here.
"""

# ruff: noqa: S105
# S105 ("possible hardcoded password") fires on every constant whose *name* contains PASSWORD.
# This module is, by construction, nothing but user-facing prose: the admin password lives in
# BootSettings as a SecretStr and can never appear here. The suppression is file-wide because
# the false positive follows the naming convention, not any particular line.

from __future__ import annotations

from typing import Final

# ---------------------------------------------------------------------------
# 1. /start
# ---------------------------------------------------------------------------

TXT_START: Final[str] = (
    "Шалом паря! Сейчас мы начнём валежничать по полной😎\n"
    "Скидывай мне мемасики, а уж я разберусь что с ними делать😉"
)

# ---------------------------------------------------------------------------
# 2. Admin authentication ladder
# ---------------------------------------------------------------------------

TXT_ADMIN_ASK_PASSWORD: Final[str] = "А ну-ка дядя, напиши мне то что я хочу увидеть."

TXT_ADMIN_ALREADY_AUTHED: Final[str] = "Ты уже избранный, и можешь все (/settings)."

TXT_PASSWORD_OK: Final[str] = "О боги, ты избранный!\nНааа... валяй, что вздумается /settings"

TXT_PASSWORD_FAIL_1: Final[str] = (
    "Херня какая-то, наверное ты что-то не то ввел\nДавай-ка еще разок попробуй."
)
TXT_PASSWORD_FAIL_2: Final[str] = "Ну ты криворукий канеш)\nДавай-ка еще разок попробуй."
TXT_PASSWORD_FAIL_3: Final[str] = "Ты чё это взломать меня удумал?\nЛадно дам тебе еще шанс."
TXT_PASSWORD_FAIL_4: Final[str] = "Ну все дядя, ты доигрался, увидимся через час."

#: Escalation ladder, indexed by ``attempt - 1``. Same objects as the four constants above.
TXT_PASSWORD_FAILS: Final[tuple[str, ...]] = (
    TXT_PASSWORD_FAIL_1,
    TXT_PASSWORD_FAIL_2,
    TXT_PASSWORD_FAIL_3,
    TXT_PASSWORD_FAIL_4,
)

#: Hole: ``remaining`` -- whole minutes left on the cooldown (``TTL // 60``), an ``int``.
TXT_ADMIN_BANNED_REMAINING: Final[str] = "Ты был забанен на 1 час. Осталось: {remaining} минут."

TXT_PASSWORD_WRONG_TYPE: Final[str] = (
    "Дядя ты нормальный?! Даже ребенок знает что пароль это набор символов.\n"
    "Давай-ка еще разок попробуй."
)

# ---------------------------------------------------------------------------
# 3. Settings menu
# ---------------------------------------------------------------------------

#: The legacy menu body, verbatim. Never sent to a user: it is the golden value that
#: ``tests/test_registry_menu.py`` compares ``render_menu(<the four legacy entries>)`` against.
TXT_SETTINGS_MENU: Final[str] = (
    "Ты находишься в меню настроек:\n\n"
    "/set_post_channel <channel_id> - Установить канал в который постить после модерации.\n\n"
    "/set_moderate_channel <channel_id> - Установить канал в который отправлять на модерацию.\n\n"
    "/set_timeout <timeout> - Установить таймаут между постами в канал.(устанавливается в минутах)\n\n"
    "/exit - Выйти из настроек.\n"
)

TXT_SETTINGS_MENU_HEADER: Final[str] = "Ты находишься в меню настроек:"

MENU_LINE_SET_POST_CHANNEL: Final[str] = (
    "/set_post_channel <channel_id> - Установить канал в который постить после модерации."
)
MENU_LINE_SET_MODERATE_CHANNEL: Final[str] = (
    "/set_moderate_channel <channel_id> - Установить канал в который отправлять на модерацию."
)
MENU_LINE_SET_TIMEOUT: Final[str] = (
    "/set_timeout <timeout> - Установить таймаут между постами в канал.(устанавливается в минутах)"
)
MENU_LINE_SET_THRESHOLD: Final[str] = (
    "/set_threshold <votes> - Установить сколько голосов нужно для решения."
)
MENU_LINE_SET_THROTTLE: Final[str] = (
    "/set_throttle <seconds> - Установить как часто один человек может слать мемасы.(в секундах)"
)
MENU_LINE_QUEUE: Final[str] = "/queue - Посмотреть что там с очередью."
MENU_LINE_SKIP: Final[str] = "/skip - Выкинуть из очереди следующий мемас."
MENU_LINE_PAUSE: Final[str] = "/pause - Приостановить постинг."
MENU_LINE_RESUME: Final[str] = "/resume - Продолжить постинг."
MENU_LINE_EXIT: Final[str] = "/exit - Выйти из настроек."

TXT_EXIT: Final[str] = "Если что ты знаешь, как вернуться😉"

# ---------------------------------------------------------------------------
# 4. /set_timeout
# ---------------------------------------------------------------------------

TXT_SET_TIMEOUT_NO_ARG: Final[str] = "Необходим аргумент <timeout>: Например: /set_timeout 4"
TXT_SET_TIMEOUT_NOT_DIGIT: Final[str] = (
    "Аргумент <timeout> должен быть числом: Например: /set_timeout 4"
)
#: Both bounds are named. A one-sided "не меньше 1" answered `/set_timeout 5000` with a
#: complaint about the value being too *small*, which is the opposite of the truth. Matches
#: the shape of ``TXT_SET_THRESHOLD_BAD`` / ``TXT_SET_THROTTLE_BAD``, but omits "числом" so it
#: stays distinct from the legacy ``TXT_SET_TIMEOUT_NOT_DIGIT`` next to it.
TXT_SET_TIMEOUT_BAD_RANGE: Final[str] = (
    "Аргумент <timeout> должен быть от 1 до 1440: Например: /set_timeout 4"
)
#: Hole: ``argument`` -- the stored interval rendered back in **minutes**, an ``int``.
TXT_SET_TIMEOUT_OK: Final[str] = "Установлено время между постами: {argument} мин."

# ---------------------------------------------------------------------------
# 5. Throttle
# ---------------------------------------------------------------------------

#: Hole: ``n`` -- ``throttle_sec`` itself. Used when ``throttle_sec // 60 == 0``.
TXT_THROTTLE_UNIT_SECONDS: Final[str] = "{n} секунд."
#: Hole: ``n`` -- ``throttle_sec // 60``. Used otherwise. The remainder is dropped on purpose.
TXT_THROTTLE_UNIT_MINUTES: Final[str] = "{n} минут."
#: Hole: ``val`` -- one of the two fragments above, already rendered (it carries its own ``.``).
TXT_THROTTLED: Final[str] = (
    "Извините, но мемасы можно отправлять раз в {val}\nПожалуйста подождите..."
)

# ---------------------------------------------------------------------------
# 6. Catch-all
# ---------------------------------------------------------------------------

TXT_ANY_MESSAGE: Final[str] = "Моя вас не понимать, я уважаю только мемасы."

# ---------------------------------------------------------------------------
# 7. Meme submission acknowledgement
# ---------------------------------------------------------------------------

TXT_MEME_SENT_TO_MODERATION: Final[str] = (
    "Мемас отправлен на модерацию. Благодарим вас за помощь в сборе валежника."
)

# ---------------------------------------------------------------------------
# 8. Group card -- a photo posted directly in the moderation chat
# ---------------------------------------------------------------------------

TXT_GROUP_POLL_QUESTION: Final[str] = "Опана... Новый мемасик подъехал! Аппрувим?"

#: Inline button labels. Index 0 is the approve slot. Order is load-bearing.
TXT_GROUP_POLL_OPTIONS: Final[tuple[str, ...]] = (
    "Канеш.👍",
    "Баян.🙈",
    "Не смешной.🤮",
    "Сложнаааа...🤯",
    "На редактирование!🤢👎",
)

#: Verdicts, indexed by the winning option. Index 0 begins with a LATIN ``M`` (U+004D).
TXT_GROUP_POLL_ANSWERS: Final[tuple[str, ...]] = (
    "Mемас добавлен в очередь! Спасибо за сбор валежника.",
    "Годно, но уже баян.",
    "Мы очень пытались, но никто не заорал.",
    "Сори, но чёт сложнааааа...",
    "Слышь пёс! Отредактируй пикчу!",
)

# ---------------------------------------------------------------------------
# 9. User card -- a photo sent anywhere else
# ---------------------------------------------------------------------------

#: Ends with ``": "``. The trailing space is real; ``TXT_USERS_POLL_QUESTION`` adds another
#: colon after it, which is where the rendered double colon comes from.
TXT_USERS_POLL_QUESTION_PREFIX: Final[str] = "Ахтунг! мемас от пользователя: "

#: Holes: ``prefix`` (``TXT_USERS_POLL_QUESTION_PREFIX``), ``username`` (used twice, renders
#: ``None`` when absent), ``is_bot`` (``TXT_YES`` / ``TXT_NO``), ``last_name`` (renders ``None``
#: when absent), ``first_name``.
TXT_USERS_POLL_QUESTION: Final[str] = (
    "{prefix}: @{username}\n"
    "Доп. инфа:\n"
    "Bot: {is_bot} | UserName: {username} | - LastName: {last_name} | - FirstName: {first_name}"
)

TXT_YES: Final[str] = "Да"
TXT_NO: Final[str] = "Нет"

#: Inline button labels. Six of them -- one more than the group card. No emoji here.
TXT_USERS_POLL_OPTIONS: Final[tuple[str, ...]] = (
    "Аппрувим.",
    "Баян.",
    "Не смешной.",
    "Сложнаааа...",
    "На редактирование!",
    "Фото члена",
)

#: Verdicts, indexed by the winning option. Indices 1-3 match the group table exactly.
TXT_USERS_POLL_ANSWERS: Final[tuple[str, ...]] = (
    "Годно, отправили в печать!",
    "Годно, но уже баян.",
    "Мы очень пытались, но никто не заорал.",
    "Сори, но чёт сложнааааа...",
    "Это че за колхоз?! Отредактируй пикчу!",
    "На пикче нехватает твоей мамки.",
)

# ---------------------------------------------------------------------------
# 10. Queue worker
# ---------------------------------------------------------------------------

#: Hole: ``channel`` -- the live ``post_channel_id``.
TXT_NEED_ADMIN_RIGHTS: Final[str] = (
    "Мне нужны права администратора на отправку сообщений, чтобы отправить пост в канал: {channel}"
)

# ---------------------------------------------------------------------------
# 11. Vote feedback (answerCallbackQuery) -- new in v1
# ---------------------------------------------------------------------------

TXT_VOTE_ACCEPTED: Final[str] = "Голос засчитан."
TXT_VOTE_REVOTED: Final[str] = "Передумал? Ладно, перезаписал."
TXT_VOTE_WITHDRAWN: Final[str] = "Голос забрал обратно."
TXT_VOTE_CLOSED: Final[str] = "Поздняк метаться, уже решили."
TXT_VOTE_GONE: Final[str] = "А мемаса-то уже и нет."

# ---------------------------------------------------------------------------
# 12. Settings: new validation branches -- new in v1
# ---------------------------------------------------------------------------

TXT_SET_POST_CHANNEL_NO_ARG: Final[str] = (
    "Необходим аргумент <channel_id>: Например: /set_post_channel @Valejnick"
)
TXT_SET_POST_CHANNEL_BAD: Final[str] = (
    "Аргумент <channel_id> должен быть числом или @именем: Например: /set_post_channel @Valejnick"
)
#: Hole: ``channel``.
TXT_SET_POST_CHANNEL_OK: Final[str] = "Постим теперь сюда: {channel}"

TXT_SET_MODERATE_CHANNEL_NO_ARG: Final[str] = (
    "Необходим аргумент <channel_id>: Например: /set_moderate_channel -1001234567890"
)
TXT_SET_MODERATE_CHANNEL_BAD: Final[str] = (
    "Аргумент <channel_id> должен быть числом: Например: /set_moderate_channel -1001234567890"
)
#: Hole: ``channel``.
TXT_SET_MODERATE_CHANNEL_OK: Final[str] = "Модерируем теперь тут: {channel}"

TXT_SET_THRESHOLD_NO_ARG: Final[str] = "Необходим аргумент <votes>: Например: /set_threshold 2"
TXT_SET_THRESHOLD_BAD: Final[str] = (
    "Аргумент <votes> должен быть числом от 1 до 50: Например: /set_threshold 2"
)
#: Hole: ``votes``.
TXT_SET_THRESHOLD_OK: Final[str] = (
    "Теперь для решения хватит голосов: {votes}. Новых мемасов, старые доголосуют по-старому."
)

TXT_SET_THROTTLE_NO_ARG: Final[str] = "Необходим аргумент <seconds>: Например: /set_throttle 60"
TXT_SET_THROTTLE_BAD: Final[str] = (
    "Аргумент <seconds> должен быть числом от 0 до 86400: Например: /set_throttle 60"
)
#: Hole: ``seconds``.
TXT_SET_THROTTLE_OK: Final[str] = "Теперь мемасы принимаем раз в {seconds} секунд."

# ---------------------------------------------------------------------------
# 13. Queue control -- new in v1
# ---------------------------------------------------------------------------

#: Holes: ``pending``, ``processing``, ``dead``, ``minutes``, ``eta``, ``channel``, ``paused``.
TXT_QUEUE_STATUS: Final[str] = (
    "В очереди: {pending}\n"
    "В работе: {processing}\n"
    "Потеряшки: {dead}\n"
    "Постим раз в {minutes} мин.\n"
    "Следующий через: {eta} сек.\n"
    "Канал: {channel}\n"
    "Пауза: {paused}"
)
TXT_QUEUE_PAUSED_YES: Final[str] = "Да"
TXT_QUEUE_PAUSED_NO: Final[str] = "Нет"

TXT_SKIP_OK: Final[str] = "Выкинул из очереди, не судьба."
TXT_SKIP_EMPTY: Final[str] = "А выкидывать-то нечего, очередь пустая."
TXT_PAUSED: Final[str] = "Встали, покурили. Постить не буду."
TXT_RESUMED: Final[str] = "Ну погнали обратно, валежник сам себя не соберёт."
