"""The lists of reason codes in docs/contracts/portled-api-v1.json hold what the code
can give at ``/api/v1``, and nothing else (docs/testing.md#contract-tests)."""

import ast
import json
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, get_args

import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import RouteContext, iter_route_contexts
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pydantic import TypeAdapter, ValidationError
from pydantic_core import SchemaValidator

import src
from src.api.app import create_app
from src.catalog.schemas import Symbol
from src.common import errors
from src.imports.core.checks import InvalidValueReason, IssueCode
from src.imports.core.reconciliation import StatedBalances, UncountedReason
from src.imports.core.results import BalanceRole, ExtractorIssue
from src.imports.core.retries import (
    FailureClass,
    FailureReason,
    ImportFailureReason,
    classify,
)
from src.imports.schemas import UploadForm
from support.public_contract import CONTRACT_FILE, offline_settings

if TYPE_CHECKING:
    from conftest import CheckReasons

type Json = dict[str, Any]

LISTS: dict[str, Iterable[str]] = {
    "ErrorReason": errors.ERROR_REASONS,
    "FieldReason": errors.FIELD_REASONS,
    "ImportFailureReason": ImportFailureReason,
    "IssueCode": IssueCode,
    "InvalidValueReason": InvalidValueReason,
    "UncountedReason": UncountedReason,
    "StatedBalances": StatedBalances,
}
# Where each list stands: the schema, its field, and whether the field can be null.
FIELDS = [
    ("ErrorDetail", "reason", "ErrorReason", False),
    ("FieldError", "reason", "FieldReason", False),
    ("Import", "failure_reason", "ImportFailureReason", True),
    ("ItemIssue", "code", "IssueCode", False),
]
DETAILS = {
    "reason": "InvalidValueReason",
    "uncounted": "UncountedReason",
    "unstated": "StatedBalances",
    "conflicting": "StatedBalances",
}
UNLISTED = "added_in_a_later_version"


# The lists in the file


@pytest.fixture(scope="module")
def schemas() -> dict[str, Json]:
    contract = json.loads(CONTRACT_FILE.read_bytes())
    return cast(dict[str, Json], contract["components"]["schemas"])


def is_valid(schemas: dict[str, Json], name: str, instance: Json) -> bool:
    document = {
        "$ref": f"#/components/schemas/{name}",
        "components": {"schemas": schemas},
    }
    # The stubs leave the deprecated overload's parameter untyped.
    return Draft202012Validator(document).is_valid(instance)  # pyright: ignore[reportUnknownMemberType]


def open_list(name: str, *, nullable: bool = False) -> list[Json]:
    branches: list[Json] = [
        {"$ref": f"#/components/schemas/{name}"},
        {"type": "string"},
    ]
    return [*branches, {"type": "null"}] if nullable else branches


@pytest.mark.parametrize(("name", "codes"), LISTS.items(), ids=LISTS.keys())
def test_the_file_has_each_list(
    schemas: dict[str, Json], name: str, codes: Iterable[str]
) -> None:
    listed = schemas[name]

    assert (listed["type"], listed["enum"]) == ("string", list(codes))
    assert len(set(listed["enum"])) == len(listed["enum"])


@pytest.mark.parametrize(("schema", "name", "codes", "nullable"), FIELDS)
def test_a_field_takes_its_list_and_any_other_code(
    schemas: dict[str, Json], schema: str, name: str, codes: str, nullable: bool
) -> None:
    published = schemas[schema]["properties"][name]

    assert published["anyOf"] == open_list(codes, nullable=nullable)
    assert "must accept" in published["description"]


def test_an_issues_detail_names_its_codes_and_stays_an_object_of_strings(
    schemas: dict[str, Json],
) -> None:
    detail, null = schemas["ItemIssue"]["properties"]["detail"]["anyOf"]

    assert null == {"type": "null"}
    assert (detail["type"], detail["additionalProperties"]) == (
        "object",
        {"type": "string"},
    )
    assert "required" not in detail
    assert {
        name: published["anyOf"] for name, published in detail["properties"].items()
    } == {name: open_list(codes) for name, codes in DETAILS.items()}


def test_the_extractors_detail_code_says_that_it_has_no_list(
    schemas: dict[str, Json],
) -> None:
    published = schemas["ItemIssue"]["properties"]["detail_code"]

    assert published["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert "no list" in published["description"]


def an_error(reason: str, field_reason: str) -> Json:
    fields = [{"path": "label", "reason": field_reason}]
    return {"error": {"reason": reason, "message": "Refused.", "fields": fields}}


def an_import(failure_reason: str | None) -> Json:
    return {
        "id": "0199b0a2-0000-7000-8000-000000000001",
        "stage": "queued" if failure_reason is None else "failed",
        "revision": 1,
        "account_id": None,
        "language": None,
        "original_filename": "statement.csv",
        "size_bytes": 1,
        "duplicate_of_id": None,
        "failure_reason": failure_reason,
        "failure_detail": None,
        "committed_at": None,
        "commit_result": None,
        "queued_at": "2026-12-01T09:00:00Z",
        "file_url": "/api/v1/imports/0199b0a2-0000-7000-8000-000000000001/file",
        "progress": {"chunks_saved": 0},
    }


def an_item(code: str, detail: Json | None) -> Json:
    issue: Json = {
        "code": code,
        "severity": "blocking",
        "source": "api",
        "fields": [],
        "detail_code": None,
        "detail": detail,
    }
    return {
        "id": "0199b0a2-0000-7000-8000-000000000002",
        "seq": 1,
        "status": "pending",
        "fields": {"kind": "operation", "type": None, "account_ref": None},
        "edits": {},
        "account": None,
        "counter_account": None,
        "evidence": [],
        "issues": [issue],
        "candidates": [],
        "proposal": None,
        "decision": None,
        "changed_since_revision": None,
    }


@pytest.mark.parametrize(
    ("schema", "body"),
    [
        ("ErrorEnvelope", an_error("not_found", "string_type")),
        ("ErrorEnvelope", an_error(UNLISTED, UNLISTED)),
        ("Import", an_import(None)),
        ("Import", an_import("corrupt_file")),
        ("Import", an_import(UNLISTED)),
        ("Item", an_item("invalid_value", {"reason": "invalid_date"})),
        ("Item", an_item(UNLISTED, None)),
        ("Item", an_item("invalid_value", {"reason": UNLISTED, "section_ref": "s1"})),
        ("Item", an_item("invalid_value", dict.fromkeys(DETAILS, UNLISTED))),
    ],
)
def test_a_body_is_valid_with_a_listed_and_with_an_unknown_code(
    schemas: dict[str, Json], schema: str, body: Json
) -> None:
    # Outside the assert, whose message would hold every schema.
    valid = is_valid(schemas, schema, body)

    assert valid


@pytest.mark.parametrize("detail", [{"reason": None}, {"uncounted": 1}, {"on": 1}])
def test_an_issues_detail_holds_strings_only(
    schemas: dict[str, Json], detail: Json
) -> None:
    valid = is_valid(schemas, "Item", an_item("invalid_value", detail))

    assert not valid


# What the public routes reach


PACKAGE_ROOT = Path(src.__file__).parent
CATALOGUE = "src.common.errors"
HANDLERS = "src.api.errors"
# Code that names codes without giving them. The descriptions of the OpenAPI document
# name every 409. An import's failure reason and an issue's detail are no errors.
NAMED_ONLY = {
    ("src.api.openapi", "_CONFLICT_DESCRIPTIONS"),
    ("src.imports.core.retries", "ImportFailureReason"),
    ("src.imports.core.checks", "InvalidValueReason"),
}
CONSTANTS = {
    name: value
    for name, value in vars(errors).items()
    if name.isupper() and isinstance(value, str)
}

# A module, and a name at its top level.
type Name = tuple[str, str]


def module_name(path: Path) -> str:
    parts = path.relative_to(PACKAGE_ROOT.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


MODULES = {
    module_name(path): ast.parse(path.read_text(encoding="utf-8"))
    for path in PACKAGE_ROOT.rglob("*.py")
}


def imported_names(tree: ast.Module) -> dict[str, Name]:
    return {
        alias.asname or alias.name: (node.module, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }


def is_declaration(node: ast.AST) -> bool:
    """``conflict_responses(...)`` says what a route can answer, and answers
    nothing."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "conflict_responses"
    )


def nodes_but_declarations(node: ast.AST) -> Iterator[ast.AST]:
    if is_declaration(node):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from nodes_but_declarations(child)


def names_in(
    nodes: Iterable[ast.AST], module: str, imported: Mapping[str, Name]
) -> Iterator[Name]:
    """What the nodes name, by the module that defines it: ``errors.MISSING`` is that
    module's, as an imported ``MISSING`` is."""
    for node in nodes:
        match node:
            case ast.Attribute(value=ast.Name(id=owner), attr=attribute):
                yield ".".join(imported.get(owner, (module, owner))), attribute
            case ast.Name(id=name):
                yield imported.get(name, (module, name))
            case _:
                pass


def defined_names(statement: ast.stmt) -> list[str]:
    match statement:
        case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
            return [statement.name]
        case ast.Assign(targets=targets):
            return [target.id for target in targets if isinstance(target, ast.Name)]
        case (
            ast.AnnAssign(target=ast.Name(id=name))
            | ast.TypeAlias(name=ast.Name(id=name))
        ):
            return [name]
        case _:
            return []


# What each definition of the package names, by its own name.
DEFINITIONS: dict[Name, set[Name]] = {
    (module, name): set(
        names_in(nodes_but_declarations(statement), module, imported_names(tree))
    )
    for module, tree in MODULES.items()
    for statement in tree.body
    for name in defined_names(statement)
}


def codes_among(names: Iterable[Name]) -> set[str]:
    return {
        CONSTANTS[name]
        for module, name in names
        if module == CATALOGUE and name in CONSTANTS
    }


@pytest.fixture(scope="module")
def app() -> FastAPI:
    """In local HTTP mode, whose check of the host has a reason of its own."""
    return create_app(
        offline_settings().model_copy(update={"public_url": "http://localhost:8000"})
    )


def public_routes(app: FastAPI) -> list[RouteContext]:
    return [
        route
        for route in iter_route_contexts(app.routes)
        if route.path is not None
        and (route.path.startswith("/api/v1/") or route.path == "/health/ready")
    ]


def with_dependencies(dependant: Dependant) -> Iterator[Dependant]:
    yield dependant
    for dependency in dependant.dependencies:
        yield from with_dependencies(dependency)


def definition_of(function: Any) -> Name:
    """The definition at the top level of its module: a route's is its router."""
    return function.__module__, function.__qualname__.partition(".")[0]


def reached_by_the_public_routes(app: FastAPI) -> set[Name]:
    """Every definition that the public routes name, or that one of those names: their
    routers, their dependencies, and the middleware and the store ``create_app``
    gives them. ``create_app`` itself names the internal routes too."""
    left = [
        definition_of(dependant.call)
        for route in public_routes(app)
        for dependant in with_dependencies(route.dependant)
    ]
    left += [
        name
        for name in (definition_of(each.cls) for each in app.user_middleware)
        if name[0] != "src.imports.internal_routes"
    ]
    left.append(("src.imports.object_store", "S3OriginalStore"))
    reached: set[Name] = set()
    while left:
        name = left.pop()
        if name in reached or name in NAMED_ONLY:
            continue
        reached.add(name)
        left += DEFINITIONS.get(name, ())
    return reached


def test_the_public_lists_hold_the_codes_that_a_public_route_reaches(
    app: FastAPI,
) -> None:
    listed = {*errors.ERROR_REASONS, *errors.FIELD_REASONS} & {*CONSTANTS.values()}

    assert listed == codes_among(reached_by_the_public_routes(app))


def test_a_public_route_declares_the_409s_it_can_answer_with(app: FastAPI) -> None:
    """A 409 comes from an exception's handler, or from the code itself."""
    handlers = {name for name in DEFINITIONS if name[0] == HANDLERS}
    answered = {
        code
        for name in handlers | reached_by_the_public_routes(app)
        if ("http.HTTPStatus", "CONFLICT") in DEFINITIONS.get(name, ())
        for code in codes_among(DEFINITIONS[name])
    }
    declared = {
        code
        for module, tree in MODULES.items()
        for call in ast.walk(tree)
        if is_declaration(call)
        for code in codes_among(
            names_in(ast.walk(call), module, imported_names(tree)),
        )
    }

    assert declared == answered - {*errors.INTERNAL_REASONS}
    assert declared <= {*errors.ERROR_REASONS}


def test_the_other_errors_are_those_named_after_a_status(app: FastAPI) -> None:
    def answer(method: str, path: str, content: bytes = b"") -> str:
        headers = {"Content-Type": "application/json"}
        response = client.request(method, path, content=content, headers=headers)
        reason: str = response.json()["error"]["reason"]
        return reason

    with TestClient(app, base_url="http://localhost:8000") as client:
        reasons = {
            answer("GET", "/api/v1/no-such-route"),
            answer("DELETE", "/api/v1/settings"),
            # Not UTF-8, so no JSON parser gets to read it.
            answer("POST", "/api/v1/institutions", b'{"name": "\xff"}'),
        }

    assert reasons == {*errors.ERROR_REASONS} - {*CONSTANTS.values()}


# What an import and an issue give


def members_named(enum: type[StrEnum], modules: Collection[str]) -> set[str]:
    """The members of ``enum`` that the modules name, by their values. A table with
    an entry for every member names them all, and gives none."""
    owner = f"{enum.__module__}.{enum.__name__}"
    return {
        enum[member].value
        for (module, name), named in DEFINITIONS.items()
        if module in modules and name != "SEVERITIES"
        for of, member in named
        if of == owner
    }


CHECKS = ("src.imports.core.checks", "src.imports.core.reconciliation")


def test_an_import_fails_for_a_permanent_reason_or_one_of_the_apis_own() -> None:
    permanent = {
        reason.value
        for reason in FailureReason
        if classify(reason) is FailureClass.PERMANENT
    }
    own = members_named(ImportFailureReason, MODULES.keys())

    assert own == {
        "cloud_processing_disabled",
        "original_unavailable",
        "extraction_retries_exhausted",
    }
    assert {*ImportFailureReason} == permanent | own


def test_an_issue_has_a_code_of_the_checks_or_of_the_extractor() -> None:
    extractors = get_args(ExtractorIssue.model_fields["code"].annotation)

    assert {*IssueCode} == members_named(IssueCode, CHECKS) | {*extractors}


@pytest.mark.parametrize("codes", [InvalidValueReason, UncountedReason])
def test_an_issues_detail_can_have_each_of_its_values(codes: type[StrEnum]) -> None:
    assert {*codes} == members_named(codes, CHECKS)


def test_the_stated_balances_are_each_role_and_both() -> None:
    opening, closing = get_args(BalanceRole)

    assert {
        StatedBalances.OPENING: opening,
        StatedBalances.CLOSING: closing,
        StatedBalances.OPENING_AND_CLOSING: f"{opening}_and_{closing}",
    } == {balances: balances.value for balances in StatedBalances}


# Pydantic's own error types


# A lone surrogate is a Python string that isn't valid Unicode.
NOT_UNICODE = "\ud800"
TOO_LONG = "x" * 1_000
MORE_DIGITS_THAN_PYTHON_READS = "9" * 5_000
TEXTS = [
    "",
    "x",
    "\x00",
    "0",
    "1000",
    "1.5",
    TOO_LONG,
    MORE_DIGITS_THAN_PYTHON_READS,
]


@dataclass(frozen=True, slots=True)
class Source:
    """Where a value comes from. A JSON body is parsed first, then validated in
    Python mode. A path, a query string, a header or a form gives text, decoded so
    that it is valid Unicode."""

    never: frozenset[str]
    values: list[Any]


JSON_BODY = Source(
    never=frozenset(),
    values=[
        *TEXTS,
        NOT_UNICODE,
        None,
        True,
        2,
        -1,
        1_000,
        1.5,
        1e30,
        float("nan"),
        [],
        [None] * 1_000,
        {},
        {"unknown": 1},
        {NOT_UNICODE: 1},
    ],
)
TEXT = Source(
    never=frozenset(
        {
            "string_type",
            "string_unicode",
            "int_type",
            "int_from_float",
            "finite_number",
            "bool_type",
            "uuid_type",
            # FastAPI, or the route, builds the mapping itself.
            "model_attributes_type",
        }
    ),
    values=TEXTS,
)


@dataclass(frozen=True, slots=True)
class Kind:
    """The error types a kind of schema node can give: always, and with each of its
    constraints."""

    always: frozenset[str] = frozenset()
    constraints: Mapping[str, frozenset[str]] = field(
        default_factory=dict[str, frozenset[str]]
    )


def kind(*always: str, **constraints: str) -> Kind:
    return Kind(
        frozenset(always),
        {name: frozenset(types.split()) for name, types in constraints.items()},
    )


KINDS = {
    # Only a constraint makes pydantic-core read a string's characters.
    "str": kind(
        "string_type",
        min_length="string_too_short string_unicode",
        max_length="string_too_long string_unicode",
        pattern="string_pattern_mismatch string_unicode",
        strip_whitespace="string_unicode",
    ),
    "int": kind(
        "int_type",
        "int_parsing",
        "int_parsing_size",
        "int_from_float",
        "finite_number",
        "string_unicode",
        ge="greater_than_equal",
        le="less_than_equal",
    ),
    "bool": kind("bool_type", "bool_parsing", "string_unicode"),
    "strict bool": kind("bool_type"),
    "uuid": kind("uuid_type", "uuid_parsing", "string_unicode"),
    "enum": kind("enum", "string_unicode"),
    "literal": kind("literal_error", "string_unicode"),
    "literal of no text": kind("literal_error"),
    "list": kind("list_type", max_length="too_long"),
    # FastAPI validates from attributes, so what is no object gets this type and not
    # model_type. string_unicode is an unknown field's name.
    "model": kind("model_attributes_type", "extra_forbidden", "string_unicode"),
    "model-fields": kind(),
    "model-field": kind(),
    "tagged-union": kind(
        "model_attributes_type", "union_tag_invalid", "union_tag_not_found"
    ),
    "any": kind(),
    "default": kind(),
    "nullable": kind(),
    "missing-sentinel": kind(),
}
# Keys of a node that change no error type. The rest are constraints.
STRUCTURE = {
    "type",
    "ref",
    "metadata",
    "serialization",
    "schema",
    "items_schema",
    "fields",
    "choices",
    "discriminator",
    "from_attributes",
    # A strict node is a kind of its own.
    "strict",
    "cls",
    "config",
    "custom_init",
    "root_model",
    "model_name",
    "computed_fields",
    "members",
    "sub_type",
    "expected",
    "default",
    "default_factory",
    "default_factory_takes_data",
    "validate_default",
    "validation_alias",
    "serialization_alias",
    "serialization_exclude_if",
}
MODEL_CONFIG = {"title", "from_attributes", "extra_fields_behavior"}
# What each function that a model calls can refuse a value with.
FUNCTIONS = {
    "_business_date": {errors.INVALID_DATE},
    "_decimal_within.<locals>.decimal": {
        errors.INVALID_DECIMAL,
        errors.SCALE_EXCEEDED,
    },
    "_isin": {errors.INVALID_ISIN},
    "_known": {errors.UNKNOWN_CURRENCY},
    "_owner_override": {errors.OWNER_OVERRIDE_FORBIDDEN},
    "NewAccount._named_where_the_kind_needs_one": {errors.MISSING},
    "canonical_symbol": set[str](),
    "canonical_network": set[str](),
    "canonical_contract_address": set[str](),
    # Pydantic's, for a length limit after a function.
    "max_length_validator": {"too_long"},
}


def function_name(node: Json) -> str:
    function = node["function"]["function"]
    # Pydantic binds the limit of its own with functools.partial.
    name: str = getattr(function, "func", function).__qualname__
    return name


def kind_of(node: Json) -> str:
    name: str = node["type"]
    if node.get("strict"):
        return f"strict {name}"
    if name == "literal" and not any(isinstance(v, str) for v in node["expected"]):
        return "literal of no text"
    return name


def own_types(node: Json) -> set[str]:
    """What the node itself refuses a value with, its inner nodes aside. A node that
    the tables don't know fails the test: add what pydantic-core gives for it."""
    name = kind_of(node)
    if name.startswith("function-"):
        assert function_name(node) in FUNCTIONS, f"unknown: {function_name(node)}"
        return FUNCTIONS[function_name(node)]
    assert name in KINDS, f"unknown kind of node: {name}"
    constraints = node.keys() - STRUCTURE
    unknown = constraints - KINDS[name].constraints.keys()
    assert not unknown, f"unknown constraints of {name}: {unknown}"
    found = {*KINDS[name].always}
    for constraint in constraints:
        found |= KINDS[name].constraints[constraint]
    if name == "model":
        assert node["config"].keys() <= MODEL_CONFIG, node["config"]
        assert node["config"]["extra_fields_behavior"] == "forbid"
    if name == "model-field" and node["schema"]["type"] != "default":
        found.add(errors.MISSING)
    return found


def inner_nodes(node: Json) -> list[Json]:
    if node["type"] == "function-before" and function_name(node) == "_business_date":
        # It hands on a date or refuses the value, so the date node refuses nothing.
        return []
    single = [node[key] for key in ("schema", "items_schema") if key in node]
    return [
        *single,
        *node.get("fields", {}).values(),
        *node.get("choices", {}).values(),
    ]


def nodes_of(schema: Json, definitions: Mapping[str, Json]) -> Iterator[Json]:
    """Every node a value can meet. A model that holds itself never ends here: it
    also has an error type of its own, for a value nested too deep."""
    if schema["type"] == "definitions":
        named = {each["ref"]: each for each in schema["definitions"]}
        yield from nodes_of(schema["schema"], {**definitions, **named})
        return
    if schema["type"] == "definition-ref":
        yield from nodes_of(definitions[schema["schema_ref"]], definitions)
        return
    yield schema
    # A function-plain node has no inner node: json_schema_input_schema is a hint.
    for inner in inner_nodes(schema):
        yield from nodes_of(inner, definitions)


def core_schema(field: Any) -> Json:
    """Of the adapter FastAPI validates a parameter or a body with."""
    adapter: TypeAdapter[object] = field._type_adapter
    return cast(Json, adapter.core_schema)


def request_schemas(app: FastAPI) -> Iterator[tuple[Source, Json]]:
    for route in public_routes(app):
        for dependant in with_dependencies(route.dependant):
            for body in dependant.body_params:
                yield JSON_BODY, core_schema(body)
            for parameter in (
                *dependant.path_params,
                *dependant.query_params,
                *dependant.header_params,
                *dependant.cookie_params,
            ):
                yield TEXT, core_schema(parameter)
    # The upload reads its form itself.
    yield TEXT, cast(Json, UploadForm.__pydantic_core_schema__)


@pytest.fixture(scope="module")
def request_nodes(app: FastAPI) -> list[tuple[Source, Json]]:
    return [
        (source, node)
        for source, schema in request_schemas(app)
        for node in nodes_of(schema, {})
    ]


def test_the_upload_is_the_only_route_that_reads_its_body_itself(app: FastAPI) -> None:
    by_hand = [
        route.path
        for route in public_routes(app)
        if "requestBody" in (route.openapi_extra or {})
    ]

    assert by_hand == ["/api/v1/imports"]


def test_the_field_reasons_are_the_types_a_public_request_can_get(
    request_nodes: list[tuple[Source, Json]],
) -> None:
    given = {
        error_type
        for source, node in request_nodes
        for error_type in own_types(node) - source.never
    }
    # FastAPI's own, for a body it can't parse.
    given.add("json_invalid")
    own = {*CONSTANTS.values()}

    assert {*errors.FIELD_REASONS} - own == given - own
    assert given <= {*errors.FIELD_REASONS}


def alone(node: Json) -> Json:
    """The node with nothing inside it that refuses a value."""
    anything = {"type": "any"}
    match node["type"]:
        case "model":
            fields = {
                name: {
                    "type": "model-field",
                    "schema": {"type": "default", "schema": anything, "default": None}
                    if each["schema"]["type"] == "default"
                    else anything,
                }
                for name, each in node["schema"]["fields"].items()
            }
            return {**node, "schema": {"type": "model-fields", "fields": fields}}
        case "list":
            return {**node, "items_schema": anything}
        case "tagged-union":
            return {**node, "choices": dict.fromkeys(node["choices"], anything)}
        case _:
            return node


def types_given(node: Json, values: Iterable[object]) -> set[str]:
    # The dict is a core schema that Pydantic built, but for the nodes left out.
    validator = SchemaValidator(cast(Any, alone(node)))
    found: set[str] = set()
    for value in values:
        try:
            validator.validate_python(value, from_attributes=True)
        except ValidationError as invalid:
            found |= {error["type"] for error in invalid.errors()}
    return found


def test_the_table_says_what_pydantic_gives(
    request_nodes: list[tuple[Source, Json]],
) -> None:
    """For every node that refuses a value itself, apart from the functions."""
    wrong: list[object] = []
    for source, node in request_nodes:
        expected = own_types(node)
        if node["type"] == "model":
            for each in node["schema"]["fields"].values():
                expected |= own_types(each)
        elif node["type"].startswith("function-") or node["type"] == "model-field":
            continue
        if not expected:
            continue
        values = source.values
        if node["type"] == "tagged-union":
            values = [*values, {node["discriminator"]: "unknown"}]
        if node["type"] == "model" and source is TEXT:
            values = [{}, {"unknown": "x"}]
        given = types_given(node, values)
        if given != expected - source.never:
            wrong.append((node, sorted(given), sorted(expected - source.never)))

    assert wrong == []


def test_a_length_limit_after_a_function_has_a_type_of_its_own() -> None:
    with pytest.raises(ValidationError) as refusal:
        TypeAdapter(Symbol).validate_python(TOO_LONG)

    assert [error["type"] for error in refusal.value.errors()] == ["too_long"]


@pytest.mark.parametrize(
    ("annotation", "unknown"),
    [(float, "kind of node: float"), (bytes, "kind of node: bytes")],
)
def test_a_kind_of_node_that_the_table_doesnt_know_fails(
    annotation: type, unknown: str
) -> None:
    schema = cast(Json, TypeAdapter(annotation).core_schema)

    with pytest.raises(AssertionError, match=unknown):
        own_types(schema)


def test_a_constraint_that_the_table_doesnt_know_fails() -> None:
    with pytest.raises(AssertionError, match="multiple_of"):
        own_types({"type": "int", "multiple_of": 5})


# The check of every error body (tests/conftest.py)


def answering(respond: Callable[[], object]) -> FastAPI:
    app = FastAPI()
    for path in ("/api/v1/probe", "/internal/v1/probe"):
        app.add_api_route(path, respond, response_model=None)
    return app


@pytest.mark.parametrize(
    "body", [an_error(UNLISTED, "missing"), an_error("validation_error", UNLISTED)]
)
def test_a_reason_outside_the_lists_fails_the_test_that_gets_it(
    check_reasons: CheckReasons, body: Json
) -> None:
    app = answering(lambda: JSONResponse(body, status_code=409))

    with (
        pytest.raises(AssertionError, match=UNLISTED),
        check_reasons(app) as checked,
        TestClient(checked, root_path="/ledger") as client,
    ):
        client.get("/ledger/api/v1/probe")


def test_the_internal_api_isnt_held_to_the_public_lists(
    check_reasons: CheckReasons,
) -> None:
    app = answering(lambda: JSONResponse(an_error(UNLISTED, UNLISTED), 409))

    with (
        check_reasons(app) as checked,
        TestClient(checked, root_path="/ledger") as client,
    ):
        response = client.get("/ledger/internal/v1/probe")

    assert response.status_code == 409


def test_the_check_leaves_a_download_as_it_is(check_reasons: CheckReasons) -> None:
    app = answering(lambda: StreamingResponse(iter([b"not ", b"JSON"])))

    with (
        check_reasons(app) as checked,
        TestClient(checked) as client,
        client.stream("GET", "/api/v1/probe") as response,
    ):
        pieces = list(response.iter_raw())

    assert b"".join(pieces) == b"not JSON"
