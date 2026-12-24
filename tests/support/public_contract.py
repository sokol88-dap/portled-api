"""The public API's contract, docs/contracts/portled-api-v1.json, as the command
``uv run --locked python tests/support/public_contract.py`` writes it from the code
(docs/api.md#openapi)."""

import copy
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from src.api.app import create_app
from src.config import (
    ApiSettings,
    DatabaseSettings,
    ObjectStoreSettings,
    OidcSettings,
)

CONTRACT_FILE = Path(__file__).parents[2] / "docs" / "contracts" / "portled-api-v1.json"
COMMAND = "uv run --locked python tests/support/public_contract.py"
_PROVIDER = "oidc"


def offline_settings() -> ApiSettings:
    """Enough to build the app: it never connects to what these name.

    ``model_construct`` leaves the environment unread, so no variable is needed and
    none can get in the way.
    """
    return ApiSettings.model_construct(
        database=DatabaseSettings.model_validate(
            {"user": "portled_api", "password": "not-a-real-secret"}
        ),
        oidc=OidcSettings(issuer="https://identity.example/realms/portled"),
        object_store=ObjectStoreSettings.model_validate(
            {
                "endpoint_url": "https://store.example",
                "region": "garage",
                "bucket": "portled-originals",
                "access_key_id": "portled-api",
                "secret_access_key": "not-a-real-secret",
            }
        ),
    )


def public_contract(app: FastAPI) -> dict[str, Any]:
    """The app's OpenAPI document without what depends on the deployment: the path
    prefix in ``servers``, and the scheme that holds the issuer's URL."""
    # A copy, because /openapi.json serves the cached document, which keeps both.
    document = copy.deepcopy(app.openapi())
    document.pop("servers", None)
    del document["components"]["securitySchemes"][_PROVIDER]
    for path in document["paths"].values():
        for operation in path.values():
            if "security" in operation:
                operation["security"].remove({_PROVIDER: []})
    return document


def contract_bytes(app: FastAPI) -> bytes:
    text = json.dumps(
        public_contract(app), ensure_ascii=False, indent=2, sort_keys=True
    )
    return f"{text}\n".encode()


if __name__ == "__main__":
    CONTRACT_FILE.write_bytes(contract_bytes(create_app(offline_settings())))
