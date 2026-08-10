"""The seven structural rules of spec 11, plus the composition root they protect.

Every rule here is an **AST walk, never a text grep**, and that is not fastidiousness: a grep
for `keys` matches `RuntimeSettings.model_fields.keys()` and `dict.keys()` and would have made
this file useless on its first run. Each rule is therefore a small pure function over an
`ast.Module`, applied twice -- once to every real module under `src/`, and once to a synthetic
snippet that violates it. The second application is what keeps the suite honest: a rule that
silently stopped matching anything would still pass every "no violations found" assertion.

| rule | what it forbids |
|---|---|
| (a) | a slice importing another slice -- the only edges are the two `common.ports` Protocols |
| (b) | anything but `__main__.py` and `tests/conftest.py` importing the composition root |
| (c) | a Cyrillic string constant outside `texts.py` (spec 8.1, copy-not-retype) |
| (d) | `subprocess`, `shell=True`, and `KEYS`/`SCAN` against a Redis-ish receiver (bugs 9, 11) |
| (e) | a `.photo` subscript outside the two sanctioned modules, or an index other than `-1` |
| (f) | an `@`-handle literal outside `texts.py` (bug 6: the hardcoded `SEND_POSTS_TO`) |
| (g) | `cq.answer(...)` -- the middleware owns the single `answerCallbackQuery` (spec 0 B6) |
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.conftest import DispatcherFactory
    from tests.mocked_bot import MockedBot

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
SRC_ROOT: Final[Path] = REPO_ROOT / "src" / "valejnik_bot"
TESTS_ROOT: Final[Path] = REPO_ROOT / "tests"
PACKAGE: Final[str] = "valejnik_bot"

#: The vertical feature slices. `common` is the shared kernel every slice may import.
SLICES: Final[frozenset[str]] = frozenset({"submission", "moderation", "publishing", "admin"})
#: What any module inside a package may always import, on top of its own package.
KERNEL: Final[frozenset[str]] = frozenset({"common", "texts"})

#: The two modules allowed to import `valejnik_bot.app`, as repo-relative posix paths.
APP_IMPORTERS: Final[frozenset[str]] = frozenset(
    {"src/valejnik_bot/__main__.py", "tests/conftest.py"}
)

#: The only module allowed to author Russian text, and the only one allowed an `@`-handle.
TEXTS_MODULE: Final[str] = "texts.py"

#: Spec 13 bug 7: `.photo` is subscripted here and nowhere else, with index `-1` in both.
PHOTO_SUBSCRIPT_MODULES: Final[frozenset[str]] = frozenset(
    {"submission/router.py", "moderation/service.py"}
)

#: Cyrillic + Cyrillic Supplement. `ё` (U+0451) lives in the first block.
CYRILLIC: Final[re.Pattern[str]] = re.compile(r"[\u0400-\u04ff\u0500-\u052f]")

#: Spec 11.1 (f), verbatim: a literal that *starts* with an `@` followed by a Latin letter.
AT_HANDLE: Final[re.Pattern[str]] = re.compile(r"^@[A-Za-z]")

#: Redis keyspace walks. `KEYS` is O(N) and blocks the server (legacy bug 11).
KEYSPACE_METHODS: Final[frozenset[str]] = frozenset({"keys", "scan", "scan_iter"})

#: The routers `app.build_dispatcher` includes, in the order spec 0/B4 makes load-bearing.
ROUTER_ORDER: Final[tuple[str, ...]] = ("moderation", "admin", "submission", "submission.fallback")

#: Every service `Dispatcher(**services)` seeds. Renaming one is a `TypeError` on the first
#: matching update rather than an import error, so the names are pinned here.
DI_KEYS: Final[frozenset[str]] = frozenset(
    {"settings", "moderation", "throttle", "auth", "queue", "redraw", "redis", "boot"}
)

#: Spec 4's FSM row, transcribed from the key map rather than imported from `app.py` -- rule (b)
#: forbids this module importing the composition root, and pinning the *spec's* numbers is the
#: stronger assertion anyway.
FSM_PREFIX: Final[str] = "vb:fsm"
FSM_TTL_SEC: Final[int] = 604800

#: Where `@dp.startup()` parks the publisher task handle (spec 10.4 step 12).
WORKER_TASK_KEY: Final[str] = "worker_task"


# --------------------------------------------------------------------------- module collection


def _python_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


SRC_FILES: Final[list[Path]] = _python_files(SRC_ROOT)
SRC_IDS: Final[list[str]] = [_rel(path, SRC_ROOT) for path in SRC_FILES]


def _owning_package(path: Path) -> str | None:
    """The slice (or `common`) a module belongs to; `None` for a root module."""
    parts = path.relative_to(SRC_ROOT).parts
    return parts[0] if len(parts) > 1 else None


PACKAGED_FILES: Final[list[Path]] = [
    path for path in SRC_FILES if _owning_package(path) in SLICES | {"common"}
]
PACKAGED_IDS: Final[list[str]] = [_rel(path, SRC_ROOT) for path in PACKAGED_FILES]


def _docstring_constants(tree: ast.AST) -> set[int]:
    """`id()` of every `ast.Constant` that is a module/class/function docstring.

    Rule (c) exempts these deliberately -- see `test_no_cyrillic_string_outside_texts`.
    """
    found: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            found.add(id(first.value))
    return found


# --------------------------------------------------------------------------- the seven rules


def first_party_imports(tree: ast.Module) -> Iterator[tuple[str, int]]:
    """Yield `(top-level valejnik_bot submodule, lineno)` for every first-party import."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == PACKAGE and len(parts) > 1:
                    yield parts[1], node.lineno
        elif isinstance(node, ast.ImportFrom) and not node.level:
            parts = (node.module or "").split(".")
            if parts[0] != PACKAGE:
                continue
            if len(parts) > 1:
                yield parts[1], node.lineno
            else:
                # `from valejnik_bot import texts` -- the submodule is the imported name.
                for alias in node.names:
                    yield alias.name, node.lineno


def find_cross_slice_imports(tree: ast.Module, package: str) -> list[str]:
    """Rule (a): imports of a `valejnik_bot.X` where `X` is neither `package` nor the kernel."""
    allowed = KERNEL | {package}
    return [
        f"line {lineno}: imports {PACKAGE}.{name}"
        for name, lineno in first_party_imports(tree)
        if name not in allowed
    ]


def find_app_imports(tree: ast.Module) -> list[int]:
    """Rule (b): lines importing the composition root."""
    return [lineno for name, lineno in first_party_imports(tree) if name == "app"]


def find_cyrillic_constants(tree: ast.Module) -> list[str]:
    """Rule (c): non-docstring string constants containing a Cyrillic codepoint."""
    docstrings = _docstring_constants(tree)
    return [
        f"line {node.lineno}: {node.value[:40]!r}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and CYRILLIC.search(node.value)
    ]


def _mentions_redis_or_queue(node: ast.expr) -> bool:
    """Whether any identifier inside `node` reads as a Redis client or a queue."""
    for sub in ast.walk(node):
        name = None
        if isinstance(sub, ast.Name):
            name = sub.id
        elif isinstance(sub, ast.Attribute):
            name = sub.attr
        if name is not None and ("redis" in name.lower() or "queue" in name.lower()):
            return True
    return False


def _is_whitelisted_keys_receiver(value: ast.expr) -> bool:
    """`model_fields.keys()` and `{...}.keys()` are ordinary Python, not a keyspace walk."""
    return (isinstance(value, ast.Attribute) and value.attr == "model_fields") or isinstance(
        value, ast.Dict
    )


def find_unsafe_calls(tree: ast.Module) -> list[str]:
    """Rule (d): `subprocess`, `shell=True`, and `KEYS`/`SCAN` on a Redis-ish receiver."""
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] == "subprocess" for alias in node.names
        ):
            problems.append(f"line {node.lineno}: import subprocess")
        elif (
            isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "subprocess"
        ):
            problems.append(f"line {node.lineno}: from subprocess import ...")
        elif isinstance(node, ast.Call):
            problems.extend(_unsafe_call_problems(node))
    return problems


def _unsafe_call_problems(node: ast.Call) -> list[str]:
    problems = [
        f"line {node.lineno}: shell=True"
        for keyword in node.keywords
        if keyword.arg == "shell"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True
    ]
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr in KEYSPACE_METHODS
        and not _is_whitelisted_keys_receiver(func.value)
        and _mentions_redis_or_queue(func.value)
    ):
        problems.append(f"line {node.lineno}: {ast.unparse(func)}()")
    return problems


def find_photo_subscripts(tree: ast.Module) -> list[ast.Subscript]:
    """Rule (e): every `<something>.photo[...]`."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "photo"
    ]


def _is_minus_one(index: ast.expr) -> bool:
    return (
        isinstance(index, ast.UnaryOp)
        and isinstance(index.op, ast.USub)
        and isinstance(index.operand, ast.Constant)
        and index.operand.value == 1
    )


def find_at_handles(tree: ast.Module) -> list[str]:
    """Rule (f): string constants that start with `@` followed by a Latin letter."""
    return [
        f"line {node.lineno}: {node.value[:40]!r}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and AT_HANDLE.match(node.value)
    ]


def _callback_query_parameters(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = func.args
    return {
        arg.arg
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        if arg.annotation is not None and "CallbackQuery" in ast.unparse(arg.annotation)
    }


def find_callback_query_answers(tree: ast.Module) -> list[str]:
    """Rule (g): `.answer(...)` called on a parameter annotated `CallbackQuery`."""
    problems: list[str] = []
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        receivers = _callback_query_parameters(func)
        if not receivers:
            continue
        problems.extend(
            f"line {node.lineno}: {ast.unparse(node)[:60]}"
            for node in ast.walk(func)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "answer"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in receivers
        )
    return problems


# --------------------------------------------------------------------------- (a) slice isolation


@pytest.mark.parametrize("path", PACKAGED_FILES, ids=PACKAGED_IDS)
def test_no_slice_imports_another_slice(path: Path) -> None:
    """Rule (a). The only cross-slice edges are the two `common.ports` Protocols.

    `submission` reaches `moderation` as a `ModerationPort` and `admin` reaches `publishing`
    as a `QueuePort`; both objects are injected by `app.py` and neither slice names the other's
    module. `common` is the shared kernel and may be imported by anyone, including itself.
    """
    package = _owning_package(path)
    assert package is not None
    violations = find_cross_slice_imports(_parse(path), package)
    assert violations == [], f"{_rel(path, SRC_ROOT)} reaches outside its slice: {violations}"


def test_the_slice_isolation_rule_catches_a_real_violation() -> None:
    """The rule is not vacuous: a genuine cross-slice import is reported."""
    tree = ast.parse("from valejnik_bot.publishing.queue import PublishQueue\n")
    assert find_cross_slice_imports(tree, "admin") != []
    assert find_cross_slice_imports(tree, "publishing") == []


def test_the_kernel_and_texts_are_importable_from_every_slice() -> None:
    """`common` and `texts` are the shared kernel and never count as a foreign slice."""
    tree = ast.parse("from valejnik_bot import texts\nfrom valejnik_bot.common import keys\n")
    for package in sorted(SLICES):
        assert find_cross_slice_imports(tree, package) == []


# ------------------------------------------------------------------- (b) the composition root


@pytest.mark.parametrize("path", SRC_FILES, ids=SRC_IDS)
def test_only_main_imports_app_in_src(path: Path) -> None:
    """Rule (b), `src/` half. `app.py` is imported by `__main__.py` and by nothing else.

    A module that imports the composition root has a cycle waiting for it and defeats the
    point of rule (a): `app` imports every slice, so importing `app` imports every slice.
    """
    if _rel(path, REPO_ROOT) in APP_IMPORTERS:
        return
    assert find_app_imports(_parse(path)) == [], f"{_rel(path, SRC_ROOT)} imports the app module"


@pytest.mark.parametrize(
    "path",
    _python_files(TESTS_ROOT),
    ids=[_rel(path, TESTS_ROOT) for path in _python_files(TESTS_ROOT)],
)
def test_only_conftest_imports_app_in_tests(path: Path) -> None:
    """Rule (b), `tests/` half (spec 2.1 names `tests/conftest.py` as the other importer).

    Test modules reach the composition root through the `make_dispatcher` fixture, which
    imports it lazily inside its body so that merely *collecting* the suite never pulls the
    slices in.
    """
    if _rel(path, REPO_ROOT) in APP_IMPORTERS:
        return
    assert find_app_imports(_parse(path)) == [], f"{_rel(path, TESTS_ROOT)} imports the app module"


def test_conftest_really_does_import_the_app_module() -> None:
    """The carve-out is load-bearing, not leftover: `conftest` is the one test-side importer."""
    assert find_app_imports(_parse(TESTS_ROOT / "conftest.py")) != []


def test_the_package_root_imports_no_submodule() -> None:
    """Spec 2.1: `valejnik_bot/__init__.py` holds `__version__` and nothing else.

    A package `__init__` that pulls in slices creates import cycles and makes rule (a)
    meaningless -- `import valejnik_bot.common.keys` would then drag in every slice, and no
    amount of AST checking on the import statements would describe what actually loads.
    The per-package `__init__.py` files are covered by rule (a) itself.
    """
    imports = list(first_party_imports(_parse(SRC_ROOT / "__init__.py")))
    assert imports == []


# ----------------------------------------------------------------------------- (c) Russian text


@pytest.mark.parametrize("path", SRC_FILES, ids=SRC_IDS)
def test_no_cyrillic_string_outside_texts(path: Path) -> None:
    """Rule (c). Every user-facing byte is a `texts.TXT_*` constant (spec 8.1).

    **Docstrings are exempt, deliberately.** The rule exists to stop Russian *product copy*
    being authored anywhere but `texts.py`, where the golden test compares it codepoint by
    codepoint against the legacy inventory. A docstring cannot be sent to anybody: it is never
    `.format()`-ed and never reaches a Telegram method. Excluding it also makes the rule
    self-consistent -- a `# comment` carrying the same prose is not an AST node at all and has
    always been permitted, so failing the triple-quoted form and passing the hash form would
    police punctuation rather than behaviour. `moderation/router.py` relies on this: its module
    docstring quotes the two legacy poll questions to explain why bug 13 was possible.
    """
    if _rel(path, SRC_ROOT) == TEXTS_MODULE:
        return
    violations = find_cyrillic_constants(_parse(path))
    assert violations == [], f"{_rel(path, SRC_ROOT)} inlines Russian text: {violations}"


def test_the_cyrillic_rule_catches_an_inlined_string() -> None:
    """The rule is not vacuous, and it still sees a Cyrillic literal inside a documented body."""
    tree = ast.parse('"""Docstring."""\nGREETING = "Шалом"\n')
    assert find_cyrillic_constants(tree) != []


def test_the_cyrillic_rule_exempts_docstrings_at_every_level() -> None:
    """Module, class, function and method docstrings are all exempt; nothing else is."""
    tree = ast.parse(
        '"""Модуль."""\n\n\nclass A:\n    """Класс."""\n\n    def m(self) -> None:\n'
        '        """Метод."""\n\n\ndef f() -> None:\n    """Функция."""\n'
    )
    assert find_cyrillic_constants(tree) == []


def test_texts_is_the_module_the_cyrillic_rule_exempts() -> None:
    """Sanity: `texts.py` is full of Cyrillic, so the exemption above is doing real work."""
    assert find_cyrillic_constants(_parse(SRC_ROOT / TEXTS_MODULE)) != []


# ------------------------------------------------------------------- (d) shells and keyspace walks


@pytest.mark.parametrize("path", SRC_FILES, ids=SRC_IDS)
def test_no_subprocess_and_no_keyspace_walk(path: Path) -> None:
    """Rule (d). Legacy bug 9 (`Popen(f"cat {path}", shell=True)`) and bug 11 (`KEYS <pat>`).

    The receiver test is what makes this usable at all: `model_fields.keys()` and
    `dict.keys()` are everywhere in a pydantic codebase, so only a `.keys()`/`.scan()` whose
    receiver expression *names* something Redis- or queue-shaped counts.
    """
    violations = find_unsafe_calls(_parse(path))
    assert violations == [], f"{_rel(path, SRC_ROOT)}: {violations}"


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\n",
        "from subprocess import Popen\n",
        "run(cmd, shell=True)\n",
        "await redis.keys('vb:*')\n",
        "await self._redis.scan_iter('vb:*')\n",
        "await queue_client.scan(0)\n",
    ],
    ids=["import", "from-import", "shell", "keys", "scan_iter", "scan"],
)
def test_the_unsafe_call_rule_catches_each_shape(source: str) -> None:
    """Every branch of rule (d) fires on the shape it is meant to catch."""
    assert find_unsafe_calls(ast.parse(source)) != []


@pytest.mark.parametrize(
    "source",
    [
        "RuntimeSettings.model_fields.keys()\n",
        "{'a': 1}.keys()\n",
        "overrides.keys()\n",
        "run(cmd, shell=False)\n",
    ],
    ids=["model-fields", "dict-display", "plain-mapping", "shell-false"],
)
def test_the_unsafe_call_rule_leaves_ordinary_python_alone(source: str) -> None:
    """A text grep for `keys` would fail every one of these, which is why this is an AST walk."""
    assert find_unsafe_calls(ast.parse(source)) == []


# ------------------------------------------------------------------------- (e) the photo index


def test_photo_is_subscripted_in_exactly_two_modules_with_index_minus_one() -> None:
    """Rule (e). Legacy bug 7 in both of its halves.

    `message.photo[1]` raised `IndexError` on a single-size photo *and* published the
    second-smallest thumbnail for the bot's entire life. `-1` is total on any non-empty list
    and is the largest size, and `F.photo` already gates emptiness. The module set is pinned
    as well as the index, because the `file_id` is lifted exactly twice -- once per card entry
    point -- and carried in the ticket hash and the queue payload from then on, never
    re-derived.

    Note the trap this pins: it must be written literally as `message.photo[-1]`. Binding
    `photo = message.photo` first would make the subscript's value an `ast.Name`, this rule
    would stop seeing the module, and the assertion below would fail while the code was fine.
    """
    owners: dict[str, list[ast.Subscript]] = {}
    for path in SRC_FILES:
        found = find_photo_subscripts(_parse(path))
        if found:
            owners[_rel(path, SRC_ROOT)] = found

    assert set(owners) == PHOTO_SUBSCRIPT_MODULES
    for module, subscripts in owners.items():
        for subscript in subscripts:
            assert _is_minus_one(subscript.slice), (
                f"{module}:{subscript.lineno} subscripts .photo with "
                f"{ast.unparse(subscript.slice)}, not -1"
            )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("message.photo[-1].file_id\n", True),
        ("message.photo[1].file_id\n", False),
        ("message.photo[0].file_id\n", False),
    ],
    ids=["minus-one", "legacy-one", "zero"],
)
def test_the_photo_index_rule_accepts_only_minus_one(*, source: str, expected: bool) -> None:
    """The index check is not vacuous: the exact legacy expression is rejected."""
    (subscript,) = find_photo_subscripts(ast.parse(source))
    assert _is_minus_one(subscript.slice) is expected


# ------------------------------------------------------------------------------ (f) @-handles


@pytest.mark.parametrize("path", SRC_FILES, ids=SRC_IDS)
def test_no_at_handle_literal_outside_texts(path: Path) -> None:
    """Rule (f). Legacy bug 6: `SEND_POSTS_TO = "@Valejnick"`, a channel nobody could change.

    `texts.py` is excluded because `@Valejnick` legitimately appears inside
    `TXT_SET_POST_CHANNEL_NO_ARG` and `TXT_SET_POST_CHANNEL_BAD` as the example in a help
    string. Today those constants do not *begin* with the handle, so the exclusion is not
    currently load-bearing -- but the spec pins it, and reflowing one of those sentences must
    not turn a documentation edit into a build failure.
    """
    if _rel(path, SRC_ROOT) == TEXTS_MODULE:
        return
    violations = find_at_handles(_parse(path))
    assert violations == [], f"{_rel(path, SRC_ROOT)} hardcodes a channel handle: {violations}"


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ('CHANNEL = "@Valejnick"\n', True),
        ('CHANNEL = "@v"\n', True),
        ('PREFIX = "@"\n', False),
        ('MENTION = "@1234"\n', False),
        ('HELP = "for example: @Valejnick"\n', False),
    ],
    ids=["handle", "one-letter", "bare-at", "digits", "mid-string"],
)
def test_the_at_handle_rule_matches_the_pinned_pattern(*, source: str, flagged: bool) -> None:
    """`^@[A-Za-z]` exactly, as spec 11.1 pins it.

    `admin/registry.py` contains the single-character literal `"@"` (it tests
    `text.startswith("@")` when validating a channel argument); the pattern deliberately does
    not match it.
    """
    assert bool(find_at_handles(ast.parse(source))) is flagged


# -------------------------------------------------------------------- (g) the callback answer


@pytest.mark.parametrize("path", SRC_FILES, ids=SRC_IDS)
def test_no_handler_answers_a_callback_query_directly(path: Path) -> None:
    """Rule (g). Spec 0 B6: `CallbackAnswerMiddleware` owns the one `answerCallbackQuery`.

    The middleware answers from a `finally` and can only observe its own `CallbackAnswer`
    flag, so a handler that answers as well emits **two** requests -- a wasted API call in
    production and an `IndexError: pop from an empty deque` under `MockedBot`. Handlers assign
    `callback_answer.text` instead.
    """
    violations = find_callback_query_answers(_parse(path))
    assert violations == [], f"{_rel(path, SRC_ROOT)} answers a callback query: {violations}"


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("async def h(cq: CallbackQuery) -> None:\n    await cq.answer('x')\n", True),
        (
            (
                "async def h(query: CallbackQuery, callback_answer: CallbackAnswer) -> None:\n"
                "    callback_answer.text = 'x'\n"
            ),
            False,
        ),
        ("async def h(message: Message) -> None:\n    await message.answer('x')\n", False),
    ],
    ids=["direct-answer", "middleware-contract", "message-answer"],
)
def test_the_callback_answer_rule_only_flags_callback_receivers(
    *, source: str, flagged: bool
) -> None:
    """`message.answer(...)` is the normal way to reply and must never be flagged."""
    assert bool(find_callback_query_answers(ast.parse(source))) is flagged


# ---------------------------------------------------------------------- the composition root


async def test_the_routers_are_included_in_the_order_that_makes_n2_unreachable(
    make_dispatcher: DispatcherFactory,
) -> None:
    """Spec 0/B4: `moderation, admin, submission, fallback`, and `admin` before `submission`.

    The submission photo handler carries no `StateFilter` on purpose, so that an authenticated
    admin can still send memes (legacy defect N4). That is exactly what makes the order
    load-bearing: with `submission` first it would also swallow the photo a user sends while
    the bot is waiting for the admin password, and `TXT_PASSWORD_WRONG_TYPE` would be
    unreachable all over again (legacy defect N2).
    """
    _, dp = await make_dispatcher()
    assert tuple(router.name for router in dp.sub_routers) == ROUTER_ORDER


async def test_the_dispatcher_asks_telegram_for_two_update_types(
    make_dispatcher: DispatcherFactory,
) -> None:
    """Spec 10.4: `resolve_used_update_types()` is `{callback_query, message}`.

    Legacy bug 13 routed *poll* updates by substring-matching the Russian poll question. There
    are no Poll updates any more -- not because a handler was deleted, but because Telegram is
    never asked for them. `allowed_updates` is this list, and registering the `dp.errors`
    handler adds nothing to it.
    """
    _, dp = await make_dispatcher()
    assert set(dp.resolve_used_update_types()) == {"callback_query", "message"}


async def test_every_injected_service_is_seeded_under_the_name_handlers_declare(
    make_dispatcher: DispatcherFactory,
) -> None:
    """aiogram resolves handler dependencies by parameter **name**, so the names are a contract.

    A rename shows up as a `TypeError` on the first matching update -- in production, not at
    startup -- which is why it is pinned here rather than left to the flow tests.
    """
    _, dp = await make_dispatcher()
    assert set(dp.workflow_data) == DI_KEYS


async def test_the_two_cross_slice_ports_are_satisfied_by_the_injected_objects(
    make_dispatcher: DispatcherFactory,
) -> None:
    """The `ModerationPort` and `QueuePort` edges, checked on the real instances.

    Rule (a) proves no slice *imports* another; this proves the objects `app.py` puts in their
    place actually answer the Protocols the slices were written against. Neither Protocol is
    `@runtime_checkable` -- they exist to be checked by mypy -- so the members are read off the
    Protocol class itself rather than asserted by hand, and a method added to a port is
    automatically demanded of whatever `app.py` injects.
    """
    from valejnik_bot.common.ports import ModerationPort, QueuePort  # noqa: PLC0415

    _, dp = await make_dispatcher()
    for name, port in (("moderation", ModerationPort), ("queue", QueuePort)):
        injected = dp.workflow_data[name]
        members = {member for member in vars(port) if not member.startswith("_")}
        assert members, f"{port.__name__} declares no members"
        for member in sorted(members):
            assert callable(getattr(injected, member, None)), (
                f"{type(injected).__name__} injected as {name!r} has no callable {member!r}"
            )


async def test_the_fsm_storage_carries_the_prefix_and_the_ttls_that_close_n9(
    make_dispatcher: DispatcherFactory,
) -> None:
    """Spec 4: `vb:fsm` + `with_destiny=True` + a one-week `state_ttl`/`data_ttl`.

    Without the TTLs, `state.clear()` deletes the `state` key and leaves `...:data` behind
    forever, so every user who ever typed `/admin` would leak a key -- legacy defect N9
    reproduced in a new keyspace, by the design that claims to have closed it.
    """
    from aiogram.fsm.storage.base import DefaultKeyBuilder  # noqa: PLC0415
    from aiogram.fsm.storage.redis import RedisStorage  # noqa: PLC0415

    _, dp = await make_dispatcher()
    storage = dp.fsm.storage
    assert isinstance(storage, RedisStorage)
    assert storage.state_ttl == FSM_TTL_SEC
    assert storage.data_ttl == FSM_TTL_SEC
    builder = storage.key_builder
    assert isinstance(builder, DefaultKeyBuilder)
    assert builder.prefix == FSM_PREFIX
    assert builder.with_bot_id is True
    assert builder.with_destiny is True


async def test_exactly_one_callback_answer_middleware_is_installed(
    make_dispatcher: DispatcherFactory,
) -> None:
    """One inner middleware on `callback_query`, so an unclaimed update is not answered.

    Two of them, or one registered as an *outer* middleware, would produce the double
    `answerCallbackQuery` that rule (g) exists to prevent.
    """
    from aiogram.utils.callback_answer import CallbackAnswerMiddleware  # noqa: PLC0415

    _, dp = await make_dispatcher()
    inner = [m for m in dp.callback_query.middleware if isinstance(m, CallbackAnswerMiddleware)]
    outer = [
        m for m in dp.callback_query.outer_middleware if isinstance(m, CallbackAnswerMiddleware)
    ]
    assert len(inner) == 1
    assert outer == []


async def test_an_error_handler_is_registered_and_consumes_the_update(
    make_dispatcher: DispatcherFactory,
) -> None:
    """Spec 10.3. Legacy had no `dp.errors` handler at all.

    Returning `True` marks the update handled so aiogram does not re-raise it out of the
    update task, which is what made unhandled exceptions vanish into the default logging.
    """
    from aiogram.types import ErrorEvent, Update  # noqa: PLC0415

    _, dp = await make_dispatcher()
    (handler,) = dp.observers["error"].handlers
    event = ErrorEvent(update=Update(update_id=7), exception=RuntimeError("boom"))
    assert await handler.call(event) is True


async def test_startup_starts_the_publisher_and_shutdown_cancels_it(
    make_dispatcher: DispatcherFactory,
) -> None:
    """Spec 10.4 step 12 and spec 10.5 step 3: the task handle is held, then awaited on cancel.

    Legacy bug 12 was an `on_shutdown` that never cancelled the posting task. The handle lives
    on the dispatcher because `start_polling` snapshots `workflow_data` *before* `emit_startup`
    and hands that same snapshot to `emit_shutdown` -- a key written during startup is not a
    shutdown-handler parameter, so the shutdown hook takes `dispatcher` and reads it back.
    """
    bot, dp = await make_dispatcher()
    workflow = {"dispatcher": dp, "bots": (bot,), **dp.workflow_data}

    await dp.emit_startup(bot=bot, **workflow)
    task = dp.get(WORKER_TASK_KEY)
    assert isinstance(task, asyncio.Task)
    assert not task.done()

    await dp.emit_shutdown(bot=bot, **workflow)
    assert task.done()
    assert task.cancelled()


async def test_the_shutdown_hooks_run_worker_first_and_redis_last(
    make_dispatcher: DispatcherFactory,
) -> None:
    """Spec 10.5 step 3 is a-b-c: worker, redraw, Redis -- in that order.

    `Dispatcher.__init__` registers `FSMContextMiddleware.close` as a shutdown handler before
    anything else can be, and `RedisStorage.close()` is `aclose()` on the **shared** client.
    Left in registration order it would disconnect the pool out from under the worker's
    cancellation requeue, so `app.py` rotates its own hook to the front. This pins that.
    """
    _, dp = await make_dispatcher()
    names = [handler.callback.__name__ for handler in dp.shutdown.handlers]
    assert names[0] == "on_shutdown"


async def test_building_a_second_dispatcher_in_one_process_works(
    make_dispatcher: DispatcherFactory,
) -> None:
    """`Router.parent_router` is write-once, and every router in `src/` is a singleton.

    `include_router` raises `RuntimeError: Router is already attached` on the second attempt,
    so `build_dispatcher` may be called once per process unless the routers are released
    between builds. Production calls it once; `conftest.make_dispatcher` releases them, and
    this test is what fails if that release is ever removed.
    """
    _, first = await make_dispatcher()
    _, second = await make_dispatcher()
    assert first is not second
    assert tuple(router.name for router in second.sub_routers) == ROUTER_ORDER


async def test_shutdown_releases_everything_even_when_the_publisher_task_failed(
    make_dispatcher: DispatcherFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spec 10.5 steps b and c are unconditional; only step a may go wrong.

    Regression: `@dp.shutdown()` suppressed `CancelledError` and nothing else, so a worker task
    that had *stored* an exception -- a Redis blip on its boot-time `reclaim()`, say -- re-raised
    it out of `await task`. `redraw.close()` and `close_redis()` were then skipped and the
    process exited on a traceback instead of stopping, leaving the redraw backlog unpainted and
    the pool open. Here the failed task is planted directly, so the assertion is about the
    handler's exception safety and nothing else.

    `fsm.close` is dropped from the handler list first: it is `aclose()` on the **same** shared
    client, so leaving it in would close the pool whether or not step c ran and the last
    assertion would prove nothing.
    """
    from aiogram.methods import EditMessageReplyMarkup  # noqa: PLC0415

    from valejnik_bot.common.models import CardRef, MemeKind  # noqa: PLC0415

    real_bot, dp = await make_dispatcher()
    bot = cast("MockedBot", real_bot)
    workflow = {"dispatcher": dp, "bots": (bot,), **dp.workflow_data}
    await dp.emit_startup(bot=bot, **workflow)

    healthy = dp[WORKER_TASK_KEY]
    healthy.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await healthy

    async def _die() -> None:
        raise RuntimeError("redis went away while the publisher was booting")

    broken = asyncio.create_task(_die())
    with contextlib.suppress(RuntimeError):
        await broken
    dp[WORKER_TASK_KEY] = broken

    # A card waiting to be repainted, so step b has something observable to do.
    card = CardRef(chat_id=-1009999999999, message_id=77)
    dp["redraw"].mark(card, MemeKind.GROUP, (2, 0, 0, 0, 0), closed=True, winner=0)
    bot.add_result_for(EditMessageReplyMarkup, ok=True, result=True)

    dp.shutdown.handlers[:] = [
        handler for handler in dp.shutdown.handlers if handler.callback.__name__ == "on_shutdown"
    ]
    with caplog.at_level(logging.ERROR, logger="valejnik_bot.app"):
        await dp.emit_shutdown(bot=bot, **workflow)  # must not raise

    assert "publisher task ended badly" in caplog.text
    request: object = bot.get_request()
    assert isinstance(request, EditMessageReplyMarkup)  # step b ran
    assert request.message_id == card.message_id
    redis = dp.workflow_data["redis"]
    connections = list(redis.connection_pool._available_connections)
    assert connections, "nothing was ever pooled, so this assertion would be vacuous"
    assert not any(connection.is_connected for connection in connections)  # step c ran
