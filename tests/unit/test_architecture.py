"""The purity rule (docs/architecture.md#layering-and-the-purity-rule).

The pure modules are ``portfolio_ledger.common.*`` and ``portfolio_ledger.*.core.*``.
They hold the domain rules that spec §7 wants free of FastAPI, SQLAlchemy, file
storage and model calls. The checker parses each one and reports:

- an import of anything other than the stdlib, ``common`` or a ``core`` package.
  ``pydantic`` is allowed too, but only in ``imports.core``;
- a float literal;
- a call to ``float(...)``.

It is an allow-list, not a deny-list, so it also catches indirect routes such as
``from portfolio_ledger.db import engine``, which would pull in SQLAlchemy.
"""

import ast
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

import portfolio_ledger

PACKAGE = "portfolio_ledger"
PACKAGE_ROOT = Path(portfolio_ledger.__file__).parent

# Named in docs/architecture.md. The allow-list rejects them; the tests prove it.
ADAPTER_LIBRARIES = [
    "fastapi",
    "starlette",
    "sqlalchemy",
    "psycopg",
    "alembic",
    "pydantic_ai",
    "anthropic",
    "docling",
    "openpyxl",
    "xlrd",
]


def module_name(package_root: Path, path: Path) -> str:
    parts = path.relative_to(package_root.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def is_pure(name: str) -> bool:
    """Whether ``name`` is in ``portfolio_ledger.common`` or a ``<feature>.core``."""
    parts = name.split(".")
    return parts[0] == PACKAGE and (parts[1:2] == ["common"] or parts[2:3] == ["core"])


def is_allowed_import(importer: str, imported: str) -> bool:
    top = imported.partition(".")[0]
    if top in sys.stdlib_module_names:
        return True
    if top == "pydantic":
        return importer.split(".")[1:3] == ["imports", "core"]
    return is_pure(imported)


def imported_names(tree: ast.Module, package: str) -> Iterator[tuple[int, str]]:
    """Yield ``(line, dotted name)`` for every import, wherever it appears.

    ``from X import Y`` yields ``X.Y``, so ``from portfolio_ledger import common``
    is judged by what it actually brings in. Relative imports are resolved
    against ``package``.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                keep = len(parts) - node.level + 1
                base_parts = parts[:keep] if keep > 0 else []
                base = ".".join(base_parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}"


def check_module(package_root: Path, path: Path) -> list[str]:
    name = module_name(package_root, path)
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    where = path.relative_to(package_root.parent).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    problems = [
        f"{where}:{line}: imports {imported}"
        for line, imported in imported_names(tree, package)
        if not is_allowed_import(name, imported)
    ]
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, float):
            problems.append(f"{where}:{node.lineno}: float literal {node.value!r}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "float"
        ):
            problems.append(f"{where}:{node.lineno}: calls float()")
    return problems


def pure_modules(package_root: Path) -> list[Path]:
    return sorted(
        path
        for path in package_root.rglob("*.py")
        if is_pure(module_name(package_root, path))
    )


def check_package(package_root: Path) -> list[str]:
    return [
        problem
        for path in pure_modules(package_root)
        for problem in check_module(package_root, path)
    ]


# The real package


def test_the_package_follows_the_purity_rule() -> None:
    assert check_package(PACKAGE_ROOT) == []


# The checker, run on modules written to tmp_path


@pytest.fixture
def package(tmp_path: Path) -> Path:
    return tmp_path / PACKAGE


def write(package_root: Path, relative: str, source: str) -> None:
    path = package_root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


@pytest.mark.parametrize("library", ADAPTER_LIBRARIES)
def test_a_core_module_that_imports_an_adapter_library_fails(
    package: Path, library: str
) -> None:
    write(package, "ledger/core/posting.py", f"import {library}\n")
    assert check_package(package) == [
        f"portfolio_ledger/ledger/core/posting.py:1: imports {library}"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "from sqlalchemy.orm import Session\n",
        "import sqlalchemy.orm as orm\n",
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from sqlalchemy import Row\n",
        "def load():\n    import sqlalchemy\n",
    ],
    ids=["from-import", "submodule", "type-checking-block", "inside-function"],
)
def test_a_core_module_that_imports_sqlalchemy_in_any_form_fails(
    package: Path, source: str
) -> None:
    write(package, "ledger/core/posting.py", source)
    problems = check_package(package)
    assert len(problems) == 1
    assert "imports sqlalchemy" in problems[0]


@pytest.mark.parametrize(
    "source, imported",
    [
        ("from portfolio_ledger.db import engine\n", "portfolio_ledger.db.engine"),
        ("from portfolio_ledger import ledger\n", "portfolio_ledger.ledger"),
        ("from .. import repository\n", "portfolio_ledger.ledger.repository"),
        ("from pydantic import BaseModel\n", "pydantic.BaseModel"),
        ("import requests\n", "requests"),
    ],
    ids=[
        "adapter-package",
        "feature-package",
        "relative-adapter",
        "pydantic",
        "third-party",
    ],
)
def test_a_core_module_that_imports_outside_the_pure_layer_fails(
    package: Path, source: str, imported: str
) -> None:
    write(package, "ledger/core/posting.py", source)
    assert check_package(package) == [
        f"portfolio_ledger/ledger/core/posting.py:1: imports {imported}"
    ]


@pytest.mark.parametrize(
    "source, problem",
    [
        ("FEE_RATE = 0.001\n", "1: float literal 0.001"),
        ("LIMIT = -1e6\n", "1: float literal 1000000.0"),
        ("def parse(text):\n    return float(text)\n", "2: calls float()"),
    ],
    ids=["literal", "exponent-literal", "float-call"],
)
def test_a_core_module_that_uses_float_fails(
    package: Path, source: str, problem: str
) -> None:
    write(package, "ledger/core/posting.py", source)
    assert check_package(package) == [
        f"portfolio_ledger/ledger/core/posting.py:{problem}"
    ]


def test_common_modules_are_checked_too(package: Path) -> None:
    write(package, "common/decimals.py", "import sqlalchemy\nHALF = 0.5\n")
    assert check_package(package) == [
        "portfolio_ledger/common/decimals.py:1: imports sqlalchemy",
        "portfolio_ledger/common/decimals.py:2: float literal 0.5",
    ]


def test_pydantic_is_allowed_in_imports_core(package: Path) -> None:
    write(package, "imports/core/draft.py", "from pydantic import BaseModel\n")
    assert check_package(package) == []


def test_a_core_module_within_the_rules_passes(package: Path) -> None:
    write(
        package,
        "ledger/core/posting.py",
        """
        from __future__ import annotations

        from dataclasses import dataclass
        from decimal import Decimal

        from portfolio_ledger import common
        from portfolio_ledger.catalog.core import maturity
        from portfolio_ledger.common.decimals import LEDGER_CONTEXT

        from . import commands
        from .lots import Lot

        FEE_RATE = Decimal("0.001")


        def reject_float(value: object) -> None:
            if isinstance(value, float):
                raise TypeError("float is not allowed")
        """,
    )
    assert check_package(package) == []


def test_modules_outside_the_pure_layer_are_not_checked(package: Path) -> None:
    write(package, "ledger/service.py", "import sqlalchemy\nRATE = 0.5\n")
    write(package, "ledger/posting_handler.py", "rate = float('0.5')\n")
    write(package, "api/app.py", "import fastapi\n")
    assert check_package(package) == []
