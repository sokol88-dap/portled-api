"""The ``portfolio-ledger`` admin command line."""

from typing import Annotated

import typer

from portfolio_ledger import __version__

app = typer.Typer(no_args_is_help=True)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"portfolio-ledger {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
) -> None:
    """Administer the Portfolio Ledger service."""
