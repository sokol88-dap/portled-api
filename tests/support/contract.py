"""The internal job API's contract, docs/contracts/document-extraction-v1.yaml, as
the tests check requests and responses against it (docs/testing.md#contract-tests).

Errors name a location and a keyword, never a value: a value can be a lease token
or a presigned URL.
"""

import re
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx2
import yaml
from jsonschema import Draft202012Validator, FormatChecker

CONTRACT_FILE = (
    Path(__file__).parents[2] / "docs" / "contracts" / "document-extraction-v1.yaml"
)
VERSION_HEADER = "Portled-Contract-Version"
# Sent only with a stored response, as the contract's IdempotentReplayed says.
REPLAYED_HEADER = "Idempotent-Replayed"
# jsonschema checks uri and date-time only with extras this project doesn't install,
# and would pass any string for them. These two are what the contract needs.
FORMATS = FormatChecker()
_RFC_3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})",
    re.IGNORECASE,
)
_URI_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")


@FORMATS.checks("date-time", raises=ValueError)
def _is_date_time(instance: object) -> bool:
    """RFC 3339: a date, a time and an offset, all of them valid."""
    if not isinstance(instance, str):
        return True
    if _RFC_3339.fullmatch(instance) is None:
        return False
    datetime.fromisoformat(instance)
    return True


@FORMATS.checks("uri", raises=ValueError)
def _is_uri(instance: object) -> bool:
    """An absolute URI (RFC 3986): a scheme, then no spaces."""
    if not isinstance(instance, str):
        return True
    parts = urlsplit(instance)
    return (
        _URI_SCHEME.fullmatch(parts.scheme) is not None
        and instance.startswith(f"{parts.scheme}:")
        and not any(character.isspace() for character in instance)
    )


@cache
def contract() -> dict[str, Any]:
    loaded = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return cast(dict[str, Any], loaded)


def operation(path: str, method: str) -> dict[str, Any]:
    found: dict[str, Any] = contract()["paths"][path][method]
    return found


def schema(reference: str) -> dict[str, Any]:
    """A schema whose ``$ref`` resolves in a document that holds the components."""
    return {"$ref": reference, "components": contract()["components"]}


def violations(reference: str, instance: Any) -> list[str]:
    """``instance`` is decoded JSON."""
    validator = Draft202012Validator(schema(reference), format_checker=FORMATS)
    # The stubs leave the deprecated overload's parameter untyped.
    errors = validator.iter_errors(instance)  # pyright: ignore[reportUnknownMemberType]
    return sorted(f"{error.json_path}: {error.validator}" for error in errors)


def response_violations(path: str, method: str, response: httpx2.Response) -> list[str]:
    """What in ``response`` the contract doesn't allow for this operation, headers
    included."""
    responses: dict[str, Any] = operation(path, method)["responses"]
    declared = responses.get(str(response.status_code))
    if declared is None:
        return [f"status {response.status_code} is not declared"]
    if "$ref" in declared:
        name = str(declared["$ref"]).rpartition("/")[2]
        declared = contract()["components"]["responses"][name]
    problems: list[str] = []
    for name, header in declared.get("headers", {}).items():
        if name not in response.headers:
            if name != REPLAYED_HEADER:
                problems.append(f"header {name} is missing")
        elif "$ref" in header:
            schema_of_header = f"{header['$ref']}/schema"
            problems += [
                f"header {name} {problem}"
                for problem in violations(schema_of_header, response.headers[name])
            ]
    content = declared.get("content")
    if content is None:
        if response.content:
            problems.append("a body where none is declared")
        return problems
    reference = content["application/json"]["schema"]["$ref"]
    return problems + violations(reference, response.json())


def api_version() -> str:
    """``info.version`` as major.minor, as ``Portled-Contract-Version`` names it."""
    major, minor, _patch = str(contract()["info"]["version"]).split(".")
    return f"{major}.{minor}"
