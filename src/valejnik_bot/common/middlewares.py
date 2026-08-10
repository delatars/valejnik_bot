"""Dispatcher-level middleware wiring. Exactly one middleware, for exactly one reason.

`CallbackAnswerMiddleware` runs every callback handler inside `try/finally` and, in the
`finally`, sends `answerCallbackQuery` unless one was already sent by the middleware itself.
A Telegram client shows a spinner on the button until that call arrives, so without this a
handler that raises leaves the spinner turning for the user.

> ### The contract this buys, and the trap it sets (§0 B6)
>
> The middleware writes a `CallbackAnswer` into the handler data under the key
> `callback_answer` (verified in the 3.30.0 source: `data["callback_answer"] = ...`). A handler
> declares a `callback_answer: CallbackAnswer` parameter and assigns `callback_answer.text`;
> the middleware performs the one and only answer.
>
> **No handler may call `cq.answer(...)` itself.** The middleware has no way to observe a
> direct answer -- it only checks its own `CallbackAnswer.answered` flag -- so a handler that
> answers directly produces **two** `answerCallbackQuery` requests: the real one and an empty
> one from the `finally`. In production that is a wasted API call; under `MockedBot` it is an
> `IndexError: pop from an empty deque`, because the mock's response deque is exact.
> Assigning `.text` after the answer has gone out raises `CallbackAnswerException`, so the
> sanctioned direction cannot double-answer either. `tests/test_architecture.py` rule (g)
> fails the build on any `.answer(` call against a `CallbackQuery`-typed parameter in `src/`.

Registered on `dp.callback_query.middleware` -- the **inner** manager, which runs after the
filters have matched -- so an update that no handler claims is not answered at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram.utils.callback_answer import CallbackAnswerMiddleware

if TYPE_CHECKING:
    from aiogram import Dispatcher


def setup_middlewares(dp: Dispatcher) -> None:
    """Attach every process-wide middleware to `dp`. Called once, from `app.build_dispatcher`."""
    dp.callback_query.middleware(CallbackAnswerMiddleware())
