"""The controlled extractor: what portled-doc-extractor does, driven by a test
against the real internal API (ADR-0023, docs/testing.md#controlled-extractor).

It knows only the contract. It never reads the API's code or its database.
"""

import hashlib
import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx2

JOBS = "/internal/v1/jobs"
CLAIM = f"{JOBS}/claim"
# The version of its snapshot of the contract.
CONTRACT_VERSION = "1.0"
DOCUMENT_EXTRACTION = "document_extraction"

type InferenceLocation = Literal["local", "external"]
type Phase = Literal["reading", "extracting", "checking"]


class OriginalRefused(Exception):
    """The store refused the presigned URL. Only the status: the URL is a secret."""

    def __init__(self, status_code: int) -> None:
        super().__init__(status_code)
        self.status_code = status_code


class OriginalDiffers(Exception):
    """The bytes aren't the document's size or SHA-256."""


def extractor_info(
    instance_id: str, inference_location: InferenceLocation
) -> dict[str, str]:
    return {
        "instance_id": instance_id,
        "extractor_version": "1.0.0",
        "reader_version": "1",
        "chunking_version": "1",
        "schema_version": "1",
        "instruction_version": "1",
        "model_identifier": "controlled",
        "inference_location": inference_location,
    }


@contextmanager
def quiet_http_client() -> Generator[None]:
    """httpx2 logs every request's URL at INFO, and a presigned one is a secret."""
    logger = logging.getLogger("httpx2")
    level = logger.level
    logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.setLevel(level)


@dataclass
class ControlledExtractor:
    """One extractor instance, signed in with ``token``. ``claimed`` is the body of
    its last successful claim."""

    http: httpx2.Client
    token: str = field(repr=False)
    inference_location: InferenceLocation = "local"
    instance_id: str = "controlled-1"
    claimed: dict[str, Any] | None = field(default=None, repr=False)

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Portled-Contract-Version": CONTRACT_VERSION,
        }

    def claim(self) -> httpx2.Response:
        response = self.http.post(
            CLAIM,
            json={
                "job_types": [DOCUMENT_EXTRACTION],
                "extractor": extractor_info(self.instance_id, self.inference_location),
            },
            headers=self.headers(),
        )
        self.claimed = response.json() if response.status_code == 200 else None
        return response

    def download(self) -> bytes:
        """The claimed original, from the store, with no ``Authorization`` header,
        checked against the document's size and SHA-256 as the contract says."""
        document = self._claimed()["document"]
        with quiet_http_client():
            response = httpx2.get(document["download"]["url"])
        if response.status_code != 200:
            raise OriginalRefused(response.status_code)
        content = response.content
        if (
            len(content) != document["size_bytes"]
            or hashlib.sha256(content).hexdigest() != document["sha256"]
        ):
            raise OriginalDiffers()
        return content

    def lease_headers(self) -> dict[str, str]:
        return {**self.headers(), "Lease-Token": self._claimed()["lease"]["token"]}

    def heartbeat(
        self, phase: Phase = "reading", chunks_total: int | None = None
    ) -> httpx2.Response:
        return self.http.post(
            self._job_path("heartbeat"),
            json={**self._attempt(), "phase": phase, "chunks_total": chunks_total},
            headers=self.lease_headers(),
        )

    def renew_url(self) -> httpx2.Response:
        """A new URL, which ``download`` then uses."""
        response = self.http.post(
            self._job_path("download-url"),
            json=self._attempt(),
            headers=self.lease_headers(),
        )
        if response.status_code == 200:
            self._claimed()["document"]["download"] = response.json()
        return response

    def context(self) -> httpx2.Response:
        return self.http.get(self._job_path("context"), headers=self.lease_headers())

    def fail(self, reason: str, detail_code: str | None = None) -> httpx2.Response:
        return self.http.post(
            self._job_path("fail"),
            json={**self._attempt(), "reason": reason, "detail_code": detail_code},
            headers=self.lease_headers(),
        )

    def release(self) -> httpx2.Response:
        return self.http.post(
            self._job_path("release"),
            json=self._attempt(),
            headers=self.lease_headers(),
        )

    def _claimed(self) -> dict[str, Any]:
        assert self.claimed is not None, "nothing claimed"
        return self.claimed

    def _job_path(self, action: str) -> str:
        return f"{JOBS}/{self._claimed()['job_id']}/{action}"

    def _attempt(self) -> dict[str, str]:
        return {"attempt_id": self._claimed()["attempt"]["attempt_id"]}
