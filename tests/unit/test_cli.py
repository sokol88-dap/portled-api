"""The ``portfolio-ledger`` command line and the console scripts."""

from importlib.metadata import distribution

from typer.testing import CliRunner

from portfolio_ledger.cli.main import app


def test_version_prints_the_installed_version() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert (
        result.output
        == f"portfolio-ledger {distribution('portfolio-ledger').version}\n"
    )


def test_console_scripts_load() -> None:
    scripts = {
        entry_point.name: entry_point
        for entry_point in distribution("portfolio-ledger").entry_points
        if entry_point.group == "console_scripts"
    }

    assert sorted(scripts) == ["document-import-worker", "portfolio-ledger"]
    for script in scripts.values():
        assert callable(script.load())
