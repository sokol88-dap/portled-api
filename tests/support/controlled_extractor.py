"""The controlled extractor: what portled-doc-extractor does, driven by a test
against the real internal API (ADR-0023, docs/testing.md#controlled-extractor).

It knows only the contract. It never reads the API's code or its database.
"""

import copy
import hashlib
import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Literal

import httpx2

JOBS = "/internal/v1/jobs"
CLAIM = f"{JOBS}/claim"
# The version of its snapshot of the contract.
CONTRACT_VERSION = "1.1"
DOCUMENT_EXTRACTION = "document_extraction"
FIXTURES = Path(__file__).parent.parent / "fixtures"
RECORDINGS = FIXTURES / "extraction_results"
CSV_BANK_A = "csv_bank_a"

type InferenceLocation = Literal["local", "external"]
type Phase = Literal["reading", "extracting", "checking"]
type Json = dict[str, Any]


def recorded(fixture: str, name: str) -> Json:
    """A recorded request body, such as ``chunk-1`` or ``complete``. Its
    ``attempt_id`` is a placeholder, which the sender replaces with its own."""
    return copy.deepcopy(_recording(fixture, name))


@cache
def _recording(fixture: str, name: str) -> Json:
    body: Json = json.loads((RECORDINGS / fixture / f"{name}.json").read_text())
    return body


def recorded_chunks(fixture: str) -> list[Json]:
    """Every recorded chunk of the fixture, in order."""
    count = len(list((RECORDINGS / fixture).glob("chunk-*.json")))
    return [recorded(fixture, f"chunk-{n}") for n in range(1, count + 1)]


def statement_file(name: str) -> Path:
    """A synthetic statement of tests/fixtures/statements, whatever its format."""
    [found] = (FIXTURES / "statements").glob(f"{name}.*")
    return found


def statement(name: str) -> bytes:
    return statement_file(name).read_bytes()


class OriginalRefused(Exception):
    """The store refused the presigned URL. Only the status: the URL is a secret."""

    def __init__(self, status_code: int) -> None:
        super().__init__(status_code)
        self.status_code = status_code


class OriginalDiffers(Exception):
    """The bytes aren't the document's size or SHA-256."""


def extractor_info(
    instance_id: str,
    inference_location: InferenceLocation,
    model_identifier: str = "controlled",
) -> dict[str, str]:
    return {
        "instance_id": instance_id,
        "extractor_version": "1.0.0",
        "reader_version": "1",
        "chunking_version": "1",
        "schema_version": "1",
        "instruction_version": "1",
        "model_identifier": model_identifier,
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
    its last successful claim. It sends the recorded results of ``fixture``."""

    http: httpx2.Client
    token: str = field(repr=False)
    inference_location: InferenceLocation = "local"
    instance_id: str = "controlled-1"
    model_identifier: str = "controlled"
    fixture: str = CSV_BANK_A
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
                "extractor": extractor_info(
                    self.instance_id, self.inference_location, self.model_identifier
                ),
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

    def put_chunk(self, chunk_no: int, body: Json | None = None) -> httpx2.Response:
        """Chunk ``chunk_no`` of the fixture, or ``body``, as this attempt's."""
        sent = recorded(self.fixture, f"chunk-{chunk_no}") if body is None else body
        return self.http.put(
            self._job_path(f"chunks/{chunk_no}"),
            json={**sent, **self._attempt()},
            headers=self.lease_headers(),
        )

    def put_chunk_as_text(self, chunk_no: int, text: str) -> httpx2.Response:
        """A body exactly as written, key order and whitespace included."""
        return self.http.put(
            self._job_path(f"chunks/{chunk_no}"),
            content=text.encode(),
            headers={**self.lease_headers(), "Content-Type": "application/json"},
        )

    def complete(self, body: Json | None = None) -> httpx2.Response:
        """The fixture's completion, or ``body``, as this attempt's."""
        sent = recorded(self.fixture, "complete") if body is None else body
        return self.http.post(
            self._job_path("complete"),
            json={**sent, **self._attempt()},
            headers=self.lease_headers(),
        )

    def run(self) -> httpx2.Response:
        """Claim unless it holds a job, read the original, save each chunk the
        checkpoint lacks, and complete, or report the failure recorded for a file it
        can't read: the whole loop of the extractor."""
        if self.claimed is None:
            claimed = self.claim()
            assert claimed.status_code == 200, claimed.status_code
        self.heartbeat("reading")
        self.download()
        if (RECORDINGS / self.fixture / "fail.json").exists():
            failure = recorded(self.fixture, "fail")
            return self.fail(failure["reason"], failure["detail_code"])
        chunks = recorded_chunks(self.fixture)
        self.heartbeat("extracting", chunks_total=len(chunks))
        for chunk_no in range(self.checkpoint()["next_chunk_no"], len(chunks) + 1):
            saved = self.put_chunk(chunk_no)
            assert saved.status_code == 201, saved.text
        self.heartbeat("checking")
        return self.complete()

    def checkpoint(self) -> Json:
        checkpoint: Json = self._claimed()["checkpoint"]
        return checkpoint

    def attempt_id(self) -> str:
        return self._attempt()["attempt_id"]

    def job_id(self) -> str:
        job_id: str = self._claimed()["job_id"]
        return job_id

    def _claimed(self) -> dict[str, Any]:
        assert self.claimed is not None, "nothing claimed"
        return self.claimed

    def _job_path(self, action: str) -> str:
        return f"{JOBS}/{self._claimed()['job_id']}/{action}"

    def _attempt(self) -> dict[str, str]:
        return {"attempt_id": self._claimed()["attempt"]["attempt_id"]}
