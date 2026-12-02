# ADR-0014: The modules sit directly in `src/`, which is the package

- **Status:** Accepted, 2026-12-02
- **Spec:** none. The [spec's environment rules](../../portfolio-ledger-spec-en.md#environment-and-checks) leave the source layout open.

## Context
- The repository is named `portled`. The usual src layout, `src/portfolio_ledger/`, adds a folder that only repeats the project's name.
- In Python the folder name is the import name. uv_build can't install a folder under a different name, so modules that sit directly in `src/` are imported as `src`.

## Decision
- The modules sit directly in `src/`, and the import package is `src`: `from src.config import ApiSettings`.
- `pyproject.toml` tells uv_build so, in `[tool.uv.build-backend]`: `module-root = ""` and `module-name = "src"`.
- The distribution name `portfolio-ledger` and the console scripts `portfolio-ledger` and `document-import-worker` stay as they are.
- Nothing may put the `src/` folder itself on the import path: not `mypy_path`, not `PYTHONPATH`. The package has modules named `logging` and `config`, and `src/logging.py` would then shadow the stdlib's `logging`.

## Consequences
- Paths are one level shorter, for example `src/api/app.py`.
- The wheel installs a top-level package named `src`. The image holds only this project, and none of the locked dependencies ships a top-level `src`, so nothing clashes.
- The editable install puts the repository root on `sys.path`, so local tests import the working tree, not the built package. A file missing from the wheel, such as a migration CSV, passes locally and fails only in the image. The A15 smoke test, which runs against the built image, catches that.
- Logger names follow the modules, so they start with `src.`, for example `src.api.errors`.

## Alternatives considered
- **`src/portfolio_ledger/`**, the src layout that PyPA recommends and uv creates by default. Local tests then import the installed package, but the folder repeats the project's name. It was the layout until this ADR.
- **A flat `portfolio_ledger/` at the repository root.** It is one level shorter too, but it still repeats the name, and local tests import the working tree as they do now.
- **Mapping `src/` to another import name** with setuptools' `package-dir`. It needs a different build backend, and mypy can't follow the import hook that such an editable install relies on.
