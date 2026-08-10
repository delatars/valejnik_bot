"""The two admin FSM states.

There is deliberately **no** ``banned`` state: the auth cooldown is a Redis TTL
(``vb:cd:<uid>``) that ``/admin`` consults from *any* state, so it survives a restart and
cannot be escaped by ``state.clear()``.

The wire values are ``"Admin:password"`` and ``"Admin:authed"``; they are mirrored as
``ADMIN_PASSWORD_STATE`` / ``ADMIN_AUTHED_STATE`` in ``common/models.py`` so that
``common/filters.py`` can compare against them without importing this slice.
"""

from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class Admin(StatesGroup):
    password = State()
    authed = State()
