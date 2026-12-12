"""Guard the declared Python 3.9 floor against runtime-evaluated PEP 604 unions.

``pyproject.toml`` declares ``requires-python = ">=3.9"``. A module that does
not import ``from __future__ import annotations`` evaluates its annotations when
the function (or the annotated assignment) is defined, and ``str | None`` raises
``TypeError: unsupported operand type(s) for |: 'type' and 'NoneType'`` on 3.9.
CI only runs 3.12, so nothing else catches it before a 3.9 user imports the
package.

Annotations inside ``if TYPE_CHECKING:`` blocks are never evaluated at runtime
and are therefore allowed.
"""

import ast
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "hy_memory"


def _is_type_checking_guard(node: ast.AST) -> bool:
    """Report whether an ``if`` test selects a ``TYPE_CHECKING`` block."""
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def _runtime_annotations(tree: ast.AST):
    """Yield every annotation node that Python evaluates at import time."""
    stack = [tree]
    while stack:
        node = stack.pop()
        if _is_type_checking_guard(node):
            # The body is never executed; the orelse still is.
            stack.extend(node.orelse)
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            annotated = [a.annotation for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
            for extra in (args.vararg, args.kwarg):
                if extra is not None:
                    annotated.append(extra.annotation)
            if node.returns is not None:
                annotated.append(node.returns)
            yield from (a for a in annotated if a is not None)
        elif isinstance(node, ast.AnnAssign):
            yield node.annotation
        stack.extend(ast.iter_child_nodes(node))


def _pep604_offenders(source: str):
    """Return ``(lineno, annotation)`` for runtime PEP 604 unions in ``source``."""
    tree = ast.parse(source)
    if any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in ast.walk(tree)
    ):
        return []
    offenders = []
    for annotation in _runtime_annotations(tree):
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                offenders.append((sub.lineno, ast.unparse(annotation)))
                break
    return offenders


def test_no_runtime_pep604_annotations_in_the_package():
    offenders = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for lineno, annotation in _pep604_offenders(source):
            offenders.append(f"{path.relative_to(PACKAGE_ROOT.parent)}:{lineno}: {annotation}")

    assert offenders == [], (
        "PEP 604 unions are evaluated at import time on Python 3.9 (the declared "
        "floor). Use Optional[...] or add 'from __future__ import annotations':\n"
        + "\n".join(offenders)
    )


def test_the_guard_flags_a_module_without_the_future_import():
    source = "def f(v: str | None):\n    return v\n"

    assert _pep604_offenders(source) == [(1, "str | None")]


def test_the_guard_accepts_optional_and_future_annotations():
    assert _pep604_offenders("from typing import Optional\n\n\ndef f(v: Optional[str]):\n    return v\n") == []
    assert _pep604_offenders("from __future__ import annotations\n\n\ndef f(v: str | None):\n    return v\n") == []
    assert _pep604_offenders("from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    x: str | None\n") == []
