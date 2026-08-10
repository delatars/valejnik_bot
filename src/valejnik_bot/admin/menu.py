"""Rendering of the ``/settings`` body from ``admin/registry.MENU``.

The whole module is one ``join``. It exists as a separate function only so that
``tests/test_registry_menu.py`` can assert -- with no ``Dispatcher``, no bot and no Redis --
that rendering the legacy subset of ``MENU`` reproduces the legacy ``TXT_SETTINGS_MENU``
byte for byte.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from valejnik_bot import texts

if TYPE_CHECKING:
    from collections.abc import Iterable

    from valejnik_bot.admin.registry import ActionSpec, SettingSpec


def render_menu(entries: Iterable[SettingSpec | ActionSpec]) -> str:
    """Header, a blank line, the entries separated by blank lines, one trailing newline.

    Verified byte-identical to ``texts.TXT_SETTINGS_MENU`` when ``entries`` is the four
    legacy menu lines in legacy order.
    """
    body = "\n\n".join(entry.menu_line for entry in entries)
    return texts.TXT_SETTINGS_MENU_HEADER + "\n\n" + body + "\n"
