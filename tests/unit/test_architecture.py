"""The purity rule, and the only modules that set owner context, call the definer
functions or import the S3 library."""

import ast
import re
import sys
import textwrap
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

import src

PACKAGE = "src"
PACKAGE_ROOT = Path(src.__file__).parent

ADAPTER_LIBRARIES = [
    "fastapi",
    "starlette",
    "sqlalchemy",
    "asyncpg",
    "psycopg",
    "alembic",
    "boto3",
    "botocore",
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
    """``from X import Y`` yields ``X.Y``, judged by what it brings in."""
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


def test_the_package_follows_the_purity_rule() -> None:
    assert check_package(PACKAGE_ROOT) == []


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
        f"src/ledger/core/posting.py:1: imports {library}"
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
        ("from src.db import engine\n", "src.db.engine"),
        ("from src import ledger\n", "src.ledger"),
        ("from .. import repository\n", "src.ledger.repository"),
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
        f"src/ledger/core/posting.py:1: imports {imported}"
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
    assert check_package(package) == [f"src/ledger/core/posting.py:{problem}"]


def test_common_modules_are_checked_too(package: Path) -> None:
    write(package, "common/decimals.py", "import sqlalchemy\nHALF = 0.5\n")
    assert check_package(package) == [
        "src/common/decimals.py:1: imports sqlalchemy",
        "src/common/decimals.py:2: float literal 0.5",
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

        from src import common
        from src.catalog.core import maturity
        from src.common.decimals import LEDGER_CONTEXT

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


UNIT_OF_WORK = "src/db/uow.py"
BASELINE_MIGRATION = "src/migrations/versions/0001_baseline.py"
OWNER_CONTEXT = "app.owner_id"
SESSION_FACTORIES = {
    "sessionmaker",
    "scoped_session",
    "async_sessionmaker",
    "async_scoped_session",
}
SESSION_CLASSES = {"Session", "AsyncSession"}


def opens_a_session(node: ast.expr | ast.alias) -> bool:
    """An annotation is allowed: a repository receives an open session."""
    match node:
        case ast.alias(name=name) | ast.Name(id=name) | ast.Attribute(attr=name):
            return name in SESSION_FACTORIES
        case ast.Call(func=ast.Name(id=name) | ast.Attribute(attr=name)):
            return name in SESSION_CLASSES
        case _:
            return False


def sets_the_owner_context(node: ast.expr | ast.alias) -> bool:
    match node:
        case ast.Name(id="set_config") | ast.Attribute(attr="set_config"):
            return True
        case ast.Constant(value=str(value)):
            return OWNER_CONTEXT in value or "set_config" in value
        case _:
            return False


def unit_of_work_problems(package_root: Path, path: Path) -> list[str]:
    where = path.relative_to(package_root.parent).as_posix()
    if where == UNIT_OF_WORK:
        return []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.expr | ast.alias):
            continue
        if opens_a_session(node):
            problems.append(f"{where}:{node.lineno}: opens a session")
        elif sets_the_owner_context(node) and where != BASELINE_MIGRATION:
            problems.append(f"{where}:{node.lineno}: sets the owner context")
    return problems


def check_unit_of_work(package_root: Path) -> list[str]:
    return [
        problem
        for path in sorted(package_root.rglob("*.py"))
        for problem in unit_of_work_problems(package_root, path)
    ]


def test_only_the_unit_of_work_opens_sessions_and_sets_the_owner_context() -> None:
    assert check_unit_of_work(PACKAGE_ROOT) == []


@pytest.mark.parametrize(
    "source, problem",
    [
        ("from sqlalchemy.orm import sessionmaker\n", "1: opens a session"),
        (
            "from sqlalchemy import orm\n\nFACTORY = orm.scoped_session\n",
            "3: opens a session",
        ),
        (
            (
                "from sqlalchemy.orm import Session\n\n\ndef open_session(engine):\n"
                "    return Session(engine)\n"
            ),
            "5: opens a session",
        ),
        (
            "from sqlalchemy.ext.asyncio import async_sessionmaker\n",
            "1: opens a session",
        ),
        (
            "from sqlalchemy.ext import asyncio\n\nFACTORY = asyncio.async_scoped_session\n",
            "3: opens a session",
        ),
        (
            (
                "from sqlalchemy.ext.asyncio import AsyncSession\n\n\n"
                "def open_session(engine):\n    return AsyncSession(engine)\n"
            ),
            "5: opens a session",
        ),
        (
            "from sqlalchemy import func, select\n\nSET_OWNER = select(func.set_config)\n",
            "3: sets the owner context",
        ),
        (
            "SET_OWNER = \"SET SESSION app.owner_id = 'x'\"\n",
            "1: sets the owner context",
        ),
    ],
    ids=[
        "sessionmaker",
        "scoped-session",
        "session-call",
        "async-sessionmaker",
        "async-scoped-session",
        "async-session-call",
        "set-config",
        "set-statement",
    ],
)
def test_a_module_that_opens_a_session_or_sets_the_owner_context_fails(
    package: Path, source: str, problem: str
) -> None:
    write(package, "ledger/repository.py", source)
    assert check_unit_of_work(package) == [f"src/ledger/repository.py:{problem}"]


@pytest.mark.parametrize(
    "relative, source",
    [
        (
            "db/uow.py",
            (
                "from sqlalchemy import func\nfrom sqlalchemy.orm import Session, sessionmaker\n\n"
                "FACTORY = sessionmaker()\nSESSION = Session()\n"
                "SET_OWNER = func.set_config('app.owner_id', '', True)\n"
            ),
        ),
        (
            "ledger/repository.py",
            (
                "from sqlalchemy.orm import Session\n\n\n"
                "def find_accounts(session: Session) -> None:\n    pass\n"
            ),
        ),
        (
            "ledger/repository.py",
            (
                "from sqlalchemy.ext.asyncio import AsyncSession\n\n\n"
                "async def find_accounts(session: AsyncSession) -> None:\n    pass\n"
            ),
        ),
        (
            "migrations/versions/0001_baseline.py",
            "READ_OWNER = \"current_setting('app.owner_id', true)\"\n",
        ),
    ],
    ids=[
        "unit-of-work",
        "session-annotation",
        "async-session-annotation",
        "baseline-reads-the-owner",
    ],
)
def test_allowed_uses_of_sessions_and_the_owner_context_pass(
    package: Path, relative: str, source: str
) -> None:
    write(package, relative, source)
    assert check_unit_of_work(package) == []


MIGRATION_VERSIONS = "src/migrations/versions/"


@dataclass(frozen=True)
class DefinerFunctions:
    """SECURITY DEFINER functions that only one module may call
    (docs/data-model.md#security-definer-functions)."""

    caller: str
    kind: str
    in_sql: re.Pattern[str]
    names: Callable[[str], bool]

    def named_by(self, node: ast.expr) -> bool:
        match node:
            case ast.Constant(value=str(value)):
                return self.in_sql.search(value) is not None
            case ast.Attribute(attr=name, value=ast.Attribute(attr="portled")):
                return self.names(name)
            case _:
                return False


AUTH_FUNCTIONS = DefinerFunctions(
    caller="src/auth/repository.py",
    kind="an auth function",
    in_sql=re.compile(r"\bportled\.auth_\w+"),
    names=lambda name: name.startswith("auth_"),
)
JOB_FUNCTION_NAMES = frozenset({"claim_extraction_job", "job_lease_for_token"})
JOB_FUNCTIONS = DefinerFunctions(
    caller="src/imports/jobs.py",
    kind="a job function",
    in_sql=re.compile(rf"\bportled\.(?:{'|'.join(JOB_FUNCTION_NAMES)})\b"),
    names=lambda name: name in JOB_FUNCTION_NAMES,
)


def definer_call_problems(
    package_root: Path, path: Path, functions: DefinerFunctions
) -> list[str]:
    where = path.relative_to(package_root.parent).as_posix()
    if where == functions.caller or where.startswith(MIGRATION_VERSIONS):
        return []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        f"{where}:{node.lineno}: calls {functions.kind}"
        for node in ast.walk(tree)
        if isinstance(node, ast.expr) and functions.named_by(node)
    ]


def check_definer_calls(package_root: Path, functions: DefinerFunctions) -> list[str]:
    return [
        problem
        for path in sorted(package_root.rglob("*.py"))
        for problem in definer_call_problems(package_root, path, functions)
    ]


def check_auth_functions(package_root: Path) -> list[str]:
    return check_definer_calls(package_root, AUTH_FUNCTIONS)


def test_only_the_auth_repository_calls_the_auth_functions() -> None:
    assert check_auth_functions(PACKAGE_ROOT) == []


@pytest.mark.parametrize(
    "source, problem",
    [
        (
            'FIND = "SELECT user_id FROM portled.auth_find_identity(:iss, :sub)"\n',
            "1: calls an auth function",
        ),
        (
            "from sqlalchemy import func\n\nFIND = func.portled.auth_find_identity\n",
            "3: calls an auth function",
        ),
    ],
    ids=["sql-text", "sqlalchemy-func"],
)
def test_a_module_that_calls_an_auth_function_fails(
    package: Path, source: str, problem: str
) -> None:
    write(package, "auth/service.py", source)
    assert check_auth_functions(package) == [f"src/auth/service.py:{problem}"]


@pytest.mark.parametrize(
    "relative",
    ["auth/repository.py", "migrations/versions/0003_users.py"],
    ids=["auth-repository", "migration"],
)
def test_the_auth_repository_and_the_migrations_may_name_auth_functions(
    package: Path, relative: str
) -> None:
    write(package, relative, 'SQL = "SELECT * FROM portled.auth_list_users()"\n')
    assert check_auth_functions(package) == []


def test_other_names_that_start_with_auth_pass(package: Path) -> None:
    write(
        package,
        "migrations/helpers/grants.py",
        'ROLE = "portled_auth_lookup"\nPOLICY = "auth_lookup"\n',
    )
    assert check_auth_functions(package) == []


def test_only_the_job_queue_calls_the_job_functions() -> None:
    assert check_definer_calls(PACKAGE_ROOT, JOB_FUNCTIONS) == []


@pytest.mark.parametrize(
    "source, problem",
    [
        (
            'CLAIM = "SELECT * FROM portled.claim_extraction_job(:types)"\n',
            "1: calls a job function",
        ),
        (
            "from sqlalchemy import func\n\nCLAIM = func.portled.claim_extraction_job\n",
            "3: calls a job function",
        ),
    ],
    ids=["sql-text", "sqlalchemy-func"],
)
def test_a_module_that_calls_a_job_function_fails(
    package: Path, source: str, problem: str
) -> None:
    write(package, "imports/service.py", source)
    assert check_definer_calls(package, JOB_FUNCTIONS) == [
        f"src/imports/service.py:{problem}"
    ]


@pytest.mark.parametrize(
    "relative",
    ["imports/jobs.py", "migrations/versions/0018_job_leases.py"],
    ids=["job-queue", "migration"],
)
def test_the_job_queue_and_the_migrations_may_name_job_functions(
    package: Path, relative: str
) -> None:
    write(package, relative, 'SQL = "SELECT * FROM portled.claim_extraction_job()"\n')
    assert check_definer_calls(package, JOB_FUNCTIONS) == []


OBJECT_STORE = "src/imports/object_store.py"
S3_LIBRARIES = frozenset({"boto3", "botocore"})


def s3_library_problems(package_root: Path, path: Path) -> list[str]:
    where = path.relative_to(package_root.parent).as_posix()
    if where == OBJECT_STORE:
        return []
    name = module_name(package_root, path)
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        f"{where}:{line}: imports {imported}"
        for line, imported in imported_names(tree, package)
        if imported.partition(".")[0] in S3_LIBRARIES
    ]


def check_s3_libraries(package_root: Path) -> list[str]:
    return [
        problem
        for path in sorted(package_root.rglob("*.py"))
        for problem in s3_library_problems(package_root, path)
    ]


def test_only_the_object_store_imports_the_s3_library() -> None:
    assert check_s3_libraries(PACKAGE_ROOT) == []


@pytest.mark.parametrize(
    "source, imported",
    [
        ("import boto3\n", "boto3"),
        (
            "from botocore.exceptions import ClientError\n",
            "botocore.exceptions.ClientError",
        ),
        (
            "def client():\n    from boto3 import session\n",
            "boto3.session",
        ),
    ],
    ids=["boto3", "botocore", "inside-function"],
)
def test_a_module_that_imports_the_s3_library_fails(
    package: Path, source: str, imported: str
) -> None:
    write(package, "imports/service.py", source)
    line = 2 if source.startswith("def") else 1
    assert check_s3_libraries(package) == [
        f"src/imports/service.py:{line}: imports {imported}"
    ]


def test_the_object_store_may_import_the_s3_library(package: Path) -> None:
    write(package, "imports/object_store.py", "import boto3\nimport botocore\n")
    assert check_s3_libraries(package) == []
