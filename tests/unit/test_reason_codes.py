"""The reason codes live in one place, ``src/common/errors.py``, and each one is
documented in docs/api.md#reason-codes."""

import ast
import re
from pathlib import Path

import src
from src.common import errors

PACKAGE_ROOT = Path(src.__file__).parent
CATALOGUE = PACKAGE_ROOT / "common" / "errors.py"
API_DOC = PACKAGE_ROOT.parent / "docs" / "api.md"


def documented_reasons() -> set[str]:
    """The codes in the table of docs/api.md#reason-codes: each response's
    ``reason``, and the field-level reasons that ``validation_error`` wraps."""
    section = API_DOC.read_text(encoding="utf-8").split("### Reason codes\n")[1]
    table = section.split("\n#")[0]
    reasons: set[str] = set()
    for row in table.splitlines():
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
        # A row of codes starts with its status. The header and a row with no
        # code, such as the 503 of /health/ready, don't count.
        if len(cells) != 3 or not cells[0].isdigit() or not cells[1].startswith("`"):
            continue
        reason = cells[1].strip("`")
        reasons.add(reason)
        if reason == "validation_error":
            reasons.update(re.findall(r"`([a-z_]+)`", cells[2]))
    return reasons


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
