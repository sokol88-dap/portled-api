"""The interactive API documentation at ``/docs`` (docs/api.md#openapi)."""

import re
from typing import TYPE_CHECKING
from urllib.parse import urljoin

if TYPE_CHECKING:
    from conftest import Browser

# How Swagger UI's inline script names the schema it loads.
SCHEMA_URL = re.compile(r"url: '([^']+)'")


def test_the_documentation_loads_the_schema_from_beside_itself(
    browser: Browser,
) -> None:
    # A relative address, so under a path prefix such as /ledger/docs the schema
    # is /ledger/openapi.json, as FastAPI's own page made it.
    page = browser.client.get("/docs")
    schema_url = SCHEMA_URL.search(page.text)
    assert schema_url is not None

    schema = browser.client.get(urljoin(str(page.url), schema_url[1]))

    assert schema.json()["info"]["title"] == "Portfolio Ledger"
    assert urljoin("https://ledger.example/ledger/docs", schema_url[1]) == (
        "https://ledger.example/ledger/openapi.json"
    )
