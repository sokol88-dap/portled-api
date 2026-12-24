"""Reason codes live in ``src/common/errors.py``, each in a list of its own kind, and
are all documented."""

import ast
import re
from pathlib import Path

import src
from src.common import errors

PACKAGE_ROOT = Path(src.__file__).parent
CATALOGUE = PACKAGE_ROOT / "common" / "errors.py"
API_DOC = PACKAGE_ROOT.parent / "docs" / "api.md"


def documented_rows() -> dict[str, str]:
    """What the table of docs/api.md says of each code of an error."""
    section = API_DOC.read_text(encoding="utf-8").split("### Reason codes\n")[1]
    table = section.split("\n#")[0]
    rows: dict[str, str] = {}
    for row in table.splitlines():
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
        if len(cells) != 3 or not cells[0].isdigit() or not cells[1].startswith("`"):
            continue
        rows[cells[1].strip("`")] = cells[2]
    return rows


def documented_field_reasons() -> set[str]:
    return set(re.findall(r"`([a-z_]+)`", documented_rows()["validation_error"]))


def documented_reasons() -> set[str]:
    return {*documented_rows()} | documented_field_reasons()


def catalogued_reasons() -> dict[str, str]:
    return {
        name: value
        for name, value in vars(errors).items()
        if name.isupper() and isinstance(value, str)
    }


def test_every_catalogued_reason_is_documented() -> None:
    undocumented = {
        name: reason
        for name, reason in catalogued_reasons().items()
        if reason not in documented_reasons()
    }

    assert undocumented == {}


def test_every_catalogued_reason_is_public_or_internal() -> None:
    public = {*errors.ERROR_REASONS, *errors.FIELD_REASONS}
    internal = {*errors.INTERNAL_REASONS}

    assert {*catalogued_reasons().values()} - public == internal


def test_the_lists_hold_what_the_document_says_an_error_and_a_field_can_have() -> None:
    """Pydantic's own types aren't in the document's table. That no list lacks one,
    or has one too many, tests/contract/test_reason_lists.py checks."""
    internal = {*errors.INTERNAL_REASONS}
    own_field_reasons = {*errors.FIELD_REASONS} & {*catalogued_reasons().values()}

    assert {*errors.ERROR_REASONS} == {*documented_rows()} - internal
    assert own_field_reasons == documented_field_reasons() - internal
    assert internal <= documented_reasons()


def test_each_constant_is_named_after_its_reason() -> None:
    misnamed = {
        name: reason
        for name, reason in catalogued_reasons().items()
        if name != reason.upper()
    }

    assert misnamed == {}


def test_no_other_module_spells_out_a_reason_code() -> None:
    reasons = documented_reasons()

    spelled_out = [
        f"{path.relative_to(PACKAGE_ROOT.parent)}:{node.lineno}: {node.value}"
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        if path != CATALOGUE
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value in reasons
    ]

    assert spelled_out == []
