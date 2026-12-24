# Engineering practices

This document says how code is written and reviewed in this repo. It applies [spec §7](../portfolio-ledger-spec-en.md#code-readability) (Clean Code, SOLID, DRY and KISS) and the [checks table](../portfolio-ledger-spec-en.md#environment-and-checks) to the [architecture](architecture.md). People and AI agents follow the same standard. The [agent skills](../AGENTS.md#skills) apply it step by step.

When this document and the spec or another design document disagree, the spec and the design document win. Fix this one.

## Principles

### Clean Code

- **Names come from the domain.** A reader can tell from a name whether a function calculates a balance (`balance_as_of`), validates a draft item (`check_item`) or posts a transaction (`post_operation`). Use the terms in the [glossary](README.md#glossary). Avoid `data`, `info`, `manager`, `helper`, `util` and `process`.
- **A function does one thing at one level of abstraction.**
  - A long rule becomes a few named steps, not one function with section comments.
  - As a guide, keep a function under about 40 lines and at most four parameters. Past that, split it, or group the parameters into a frozen dataclass.
  - A boolean parameter that switches behaviour is two functions.
- **Guard clauses first.** Reject bad input early and return. The main path reads top to bottom without nesting.
- **Comments explain why, never what.** A complex rule, such as how the opening anchor is chosen, gets a comment with the reason and a link to the matching section of [accounting.md](accounting.md). If a comment would only restate the code, rename something instead.
- **No dead code.** No commented-out code, no unused parameters, no "kept for later" branches, no placeholder modules. Git keeps the history.
- **Errors are explicit.**
  - Core and service code raise the project's own error types, each with a reason code from the [catalogue](api.md#reason-codes). Only `api/` turns them into HTTP responses.
  - Never swallow an exception. Never write a bare `except:` or `except Exception: pass`.
  - Catch the narrowest exception, where you can do something useful about it.

### SOLID

How each principle maps onto the [layers](architecture.md#layering-and-the-purity-rule):

| Principle | Here it means |
|---|---|
| **Single responsibility** | `routes.py` parses, calls one service and responds. `service.py` owns the transaction. `repository.py` owns the SQL. `core/` owns the rules. A module that needs "and" to describe it is two modules. |
| **Open/closed** | Each operation variant is one frozen dataclass and one plan function. A new variant adds a pair and changes no existing variant. Readers are chosen through a small registry. |
| **Liskov substitution** | Every implementation of an interface honours its full contract. `FixedClock` behaves like `SystemClock` with time frozen, and tests rely on that. |
| **Interface segregation** | A `Protocol` lists only what its callers use. `OriginalStore` and `Clock` are the only interfaces, because only they vary. The extraction service is behind a contract, not a `Protocol` ([extension points](architecture.md#extension-points)). |
| **Dependency inversion** | The core depends on nothing outside itself. Services depend on the core and on protocols. Adapters (FastAPI, SQLAlchemy, Docling, the model) sit at the edges. `tests/unit/test_architecture.py` enforces the core's side. |

### KISS

- Write the simplest code that meets the step's **Done when**. Clever code is code nobody can review.
- Prefer a plain function over a class, and a class over a framework. Prefer the standard library over a dependency.
- Make the data shape obvious: frozen dataclasses, `Enum` or `Literal` for closed sets, `NewType` for IDs.

### DRY

- DRY is about knowledge, not text. Each rule, constant and fact has one home. Manual entries and confirmed imports share [one posting handler](architecture.md#the-shared-posting-path).
- Wait for the third copy before extracting a helper. Two similar blocks that change for different reasons stay separate.
- Docs follow the same rule. Link to the section that owns a fact instead of restating it.

### YAGNI

- Build only what the current step lists. No placeholder files or directories, and no library before the step that uses it ([AGENTS.md](../AGENTS.md#code-rules)).
- No unused code. A class, function, constant, field or setting exists only when application code or a test uses it by name. A generic loop or `getattr` over a list of names is not a use. Never delete a test, or code a test uses, without asking first ([AGENTS.md](../AGENTS.md#code-rules)).
- An abstraction is allowed only when it removes duplication that already exists, or enables a substitution the design needs ([spec §7](../portfolio-ledger-spec-en.md#code-readability)).
- No configuration option, flag or extension point without a current caller.

## Python style

### Layout and naming (PEP 8)

`ruff format` owns the layout, with a line length of 88. Never format by hand, and never argue with it in review.

| Kind | Style | Example |
|---|---|---|
| Module, package, function, variable | `snake_case` | `posting_handler`, `balance_as_of` |
| Class, `Protocol`, `Enum`, type alias | `CapWords` | `PostingPlan`, `OriginalStore` |
| Constant | `UPPER_SNAKE_CASE` | `LEDGER_CONTEXT` |
| Private to a module | leading underscore | `_print_version` |

- Use absolute imports (`from src.ledger.core import posting`), as PEP 8 recommends. Ruff `I` sorts them.
- Each module has one clear purpose, stated in its first-line docstring.

### Docstrings (PEP 257)

- Every module has a one-line docstring that says what it holds.
- Public functions and classes have a docstring when the name and the types don't already say everything. Write the summary in the imperative ("Return the balance…"). Don't repeat the types.
- Explain units, rounding and edge cases in the docstring, for example "quantity in asset units, never rounded".

### Type annotations (PEP 484 and later)

mypy runs with `strict = true` on `src`, the check the [spec](../portfolio-ledger-spec-en.md#environment-and-checks) names, and on `tests`, which the editor's Mypy extension checks too. Pyright runs in strict mode on `src` and `tests`. Pylance, the VS Code Python extension, is built on Pyright and reads the same `[tool.pyright]` table in `pyproject.toml`, so `uv run --locked pyright` reports what the editor shows.
- Annotate every function, parameter and return, including `-> None`.
- Use precise types. IDs are `NewType`s, closed sets are `Literal` or `Enum`, records are frozen dataclasses, and interfaces are `Protocol`s.
- Parameters take abstract collection types from `collections.abc`, such as `Sequence` and `Mapping`. Return values use concrete types.
- Write `X | None`, not `Optional[X]`. Use built-in generics such as `list[int]`.
- Avoid `Any`. It is acceptable only at an untyped boundary, with a comment.
- `cast()` and `# type: ignore[code]` each need a comment with the reason. A bare `# type: ignore` is never accepted.
- Tests are annotated too, and both mypy and Pyright check them. mypy strict also rejects some patterns that Pyright accepts, such as returning a value typed `Any`, or reaching a name through a module that only imports it. Annotate an empty collection that a test fills (`seen: list[str] = []`), and end a `match` that isn't exhaustive with `case _:`.

### Python 3.14

- Annotations are evaluated lazily (PEP 649), so `from __future__ import annotations` isn't needed.
- Generate IDs with `uuid.uuid7()` through `common.ids.new_id` ([ADR-0003](decisions/0003-uuidv7-ids.md)).
- Write type aliases with the `type` statement (PEP 695).
- Use `match` for dispatching on a closed set of variants. Posting plans are the exception: `ledger/core/posting.py::PLANS` maps each command class to its plan function, and a unit test checks that every command type has one.
- Use `pathlib` for paths and f-strings for formatting, except in log calls and SQL.

### Data, numbers and side effects

- Money, quantities, prices and rates are `Decimal`, computed in `common.decimals.LEDGER_CONTEXT`. A valuation keeps its values exact, as `fractions.Fraction`, until its total is rounded to a `Decimal` for the response ([accounting.md](accounting.md#valuation-and-report-currency)). `float` is never used ([architecture.md](architecture.md#coding-conventions)).
- Prefer immutable values: `@dataclass(frozen=True, slots=True)`, tuples and `frozenset`.
- Keep I/O at the edges. Core functions take values and return values. They never read the clock, the environment, files or the database. Pass in a `Clock` instead.
- Dates are calendar dates. Timestamps are UTC-aware `datetime` objects. Never create a naive `datetime`.

### Security and privacy

- Use SQLAlchemy constructs or bound parameters. Never build SQL with f-strings or `%`.
- Compare secrets with `hmac.compare_digest`.
- Never log secrets, lease tokens, presigned URLs, document text or model output ([security.md](security.md#logging-and-secrets)).
- Never take an owner ID from the client, including the extraction service ([security.md](security.md#owner-override)).

## Tests

Tests are written first and run against real PostgreSQL wherever the database matters. [testing.md](testing.md) defines the layers, fixtures and markers. The `writing-tests` skill turns them into a procedure.
- A test name states a behaviour: `test_transfer_keeps_lot_cost`, not `test_transfer_2`.
- A test checks one behaviour, arranged, acted on and then asserted.
- Repeat a case with `pytest.mark.parametrize` and stable `ids`. Use Hypothesis for properties over `Decimal` values.
- Never sleep to wait for something. Use barriers and assert the end state ([concurrency tests](testing.md#concurrency-tests)).

## What enforces what

| Practice | Enforced by |
|---|---|
| PEP 8 layout | `ruff format` |
| Undefined names, unused imports, syntax and statement errors | `ruff check`: the default groups `E4`, `E7`, `E9` and `F` |
| Import order | `ruff check`: `I` |
| Common bug patterns, such as mutable defaults and `except` misuse | `ruff check`: `B` |
| Modern syntax for Python 3.14 | `ruff check`: `UP` |
| Complete and consistent annotations | `mypy` and `pyright` (strict, on `src` and `tests`) |
| Pure core, no `float` in core | `tests/unit/test_architecture.py` |
| The internal API matches its contract | `tests/contract/` (from step 3.3) |
| The public contract file matches the code | `tests/contract/` (from step 5.1) |
| Settings of one concern form a group ([ADR-0016](decisions/0016-settings-groups.md)) | `tests/unit/test_config.py` |
| Behaviour | `pytest` |
| Domain names, SOLID, KISS, DRY, YAGNI, comments, docstrings | Review, with the `reviewing-code` skill |

The spec fixes the Ruff selection at the default groups plus `I`, `B` and `UP`. Changing it would need a change to the spec.

## Sources

- [PEP 8](https://peps.python.org/pep-0008/) (style), [PEP 257](https://peps.python.org/pep-0257/) (docstrings), [PEP 484](https://peps.python.org/pep-0484/) (type hints), [PEP 649](https://peps.python.org/pep-0649/) (deferred annotations) and [PEP 695](https://peps.python.org/pep-0695/) (type parameter syntax)
- Robert C. Martin, *Clean Code*, and his SOLID principles
- Andrew Hunt and David Thomas, *The Pragmatic Programmer* (DRY)
- The [Ruff rules](https://docs.astral.sh/ruff/rules/), the [mypy configuration](https://mypy.readthedocs.io/en/stable/config_file.html) and the [Pyright configuration](https://microsoft.github.io/pyright/#/configuration) reference
- The agent skills adapt ideas from [obra/superpowers](https://github.com/obra/superpowers) (MIT) and Anthropic's [skill-authoring guidance](https://github.com/anthropics/skills). Their text is written for this repo.
