"""A15: the Compose stack, built from the real image, used as its operator would.

The last test takes the stack down and up again. Run it on a throwaway project, as
docs/testing.md#smoke-tests-of-the-compose-stack says.
"""

import json
import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
import pytest

from support.controlled_extractor import statement_file
from support.keycloak import (
    FIRST_ANSWER_TIMEOUT,
    KeycloakAdmin,
    Person,
    Stack,
    me,
    required,
    sign_in,
    stack_under_test,
)

pytestmark = pytest.mark.smoke

ACCOUNTS = "/api/v1/accounts"
IMPORTS = "/api/v1/imports"
STATEMENTS = ("csv_bank_a", "bank_c_card_eur")
ROOT_ENV_FILE = Path(__file__).parents[2] / ".env"
# The project of the stack whose data its owner keeps: `name` in compose.yaml.
USUAL_PROJECT = "portled"

type Json = dict[str, Any]

# Prints the user, and every directory outside the kernel's own mounts it may write
# to. access(2) says no on a read-only filesystem, whatever the directory's mode.
WRITABLE_PATHS = """
import json, os

kernel = ("/proc", "/sys", "/dev")
print(json.dumps({
    "uid": os.getuid(),
    "writable": [
        path for path, _, _ in os.walk("/")
        if not path.startswith(kernel) and os.access(path, os.W_OK)
    ],
}))
"""


def docker(*arguments: str, timeout: int = 60) -> str:
    ran = subprocess.run(
        ["docker", *arguments],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    return ran.stdout


@pytest.fixture
def base_url() -> str:
    url = os.environ.get("PORTLED_SMOKE_BASE_URL")
    if not url:
        pytest.fail("PORTLED_SMOKE_BASE_URL must point at a running stack")
    return url


def test_api_is_ready_once_migrations_have_run(base_url: str) -> None:
    response = httpx2.get(f"{base_url}/health/ready")

    assert (response.status_code, response.json()) == (200, {"status": "ready"})


@pytest.fixture
def api_container(base_url: str) -> str:
    """The container that publishes the port of ``base_url``."""
    port = urlsplit(base_url).port
    [container] = docker("ps", "--quiet", "--filter", f"publish={port}").split()
    return container


def test_the_api_runs_as_its_own_user_and_can_write_only_to_the_upload_spool(
    api_container: str,
) -> None:
    found = json.loads(docker("exec", api_container, "python", "-c", WRITABLE_PATHS))

    assert found == {"uid": 10001, "writable": ["/tmp"]}


def test_the_api_containers_healthcheck_passes_once_it_is_ready(
    api_container: str,
) -> None:
    healthcheck = json.loads(
        docker("inspect", "--format", "{{json .Config.Healthcheck}}", api_container)
    )
    assert healthcheck is not None, "the api container has no healthcheck"
    kind, *command = healthcheck["Test"]

    assert kind == "CMD"
    docker("exec", api_container, *command)


@pytest.fixture(scope="module")
def stack() -> Stack:
    return stack_under_test()


@pytest.fixture(scope="module")
def alice(stack: Stack) -> Iterator[Person]:
    admin = KeycloakAdmin(stack, required("PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD"))
    yield admin.add_person("alice")
    admin.clean_up()


@dataclass(frozen=True)
class Kept:
    """The IDs of what Alice keeps in Portled."""

    account_id: str
    import_ids: tuple[str, ...]


@pytest.fixture(scope="module")
def kept(stack: Stack, alice: Person) -> Kept:
    """An account, and an upload of each statement for it. No extractor runs."""
    bearer = {"Authorization": f"Bearer {sign_in(stack, alice).access_token}"}
    account = httpx2.post(
        f"{stack.api_url}{ACCOUNTS}",
        json={"kind": "wallet", "label": "Wallet A", "tracking_mode": "ledger"},
        headers=bearer,
    )
    assert account.status_code == 201, account.text
    account_id = account.json()["id"]
    import_ids: list[str] = []
    for name in STATEMENTS:
        original = statement_file(name)
        upload = httpx2.post(
            f"{stack.api_url}{IMPORTS}",
            files={"file": (original.name, original.read_bytes())},
            data={"account_id": account_id},
            headers=bearer,
        )
        assert upload.status_code == 202, upload.text
        import_ids.append(upload.json()["import_id"])
    return Kept(account_id, tuple(import_ids))


@dataclass(frozen=True)
class Found:
    """What the API answers Alice about it."""

    user: Json
    account: Json
    imports: list[Json]
    originals: list[bytes]


def look_up(stack: Stack, alice: Person, kept: Kept) -> Found:
    """Sign in, then read everything back."""
    token = sign_in(stack, alice).access_token
    user = me(stack, token)
    assert user.status_code == 200, user.text

    def get(path: str) -> httpx2.Response:
        response = httpx2.get(
            f"{stack.api_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=FIRST_ANSWER_TIMEOUT,
        )
        assert response.status_code == 200, response.text
        return response

    return Found(
        user=user.json(),
        account=get(f"{ACCOUNTS}/{kept.account_id}").json(),
        imports=[get(f"{IMPORTS}/{each}").json() for each in kept.import_ids],
        originals=[get(f"{IMPORTS}/{each}/file").content for each in kept.import_ids],
    )


def test_uploads_stay_queued_and_download_while_no_extractor_runs(
    stack: Stack, alice: Person, kept: Kept
) -> None:
    found = look_up(stack, alice, kept)

    assert [each["stage"] for each in found.imports] == ["queued", "queued"]
    assert found.originals == [statement_file(name).read_bytes() for name in STATEMENTS]


@dataclass(frozen=True)
class ComposeProject:
    """One Compose project, with the files it was started from."""

    name: str
    files: tuple[str, ...]

    def run(self, *arguments: str) -> str:
        return docker(
            "compose", "--project-name", self.name, *self.files, *arguments, timeout=300
        )


@pytest.fixture
def project(api_container: str) -> ComposeProject:
    """The project under test, which a test may take down.

    It is the one the API's container belongs to, and only if
    ``PORTLED_SMOKE_COMPOSE_PROJECT`` names it too. It is never the usual stack's."""
    name = required("PORTLED_SMOKE_COMPOSE_PROJECT")
    if name == USUAL_PROJECT:
        pytest.fail(f"{USUAL_PROJECT} is the usual stack: test a throwaway project")
    labels: dict[str, str] = json.loads(
        docker("inspect", "--format", "{{json .Config.Labels}}", api_container)
    )
    running = labels.get("com.docker.compose.project")
    if running != name:
        pytest.fail(f"PORTLED_SMOKE_BASE_URL is served by {running}, not {name}")
    # Compose records no env file when it found .env by itself, in the root.
    env_files = labels.get(
        "com.docker.compose.project.environment_file", str(ROOT_ENV_FILE)
    )
    config_files = labels["com.docker.compose.project.config_files"]
    return ComposeProject(
        name,
        (
            *(f"--env-file={path}" for path in env_files.split(",")),
            *(f"--file={path}" for path in config_files.split(",")),
        ),
    )


def test_the_api_started_only_after_the_migrations_had_succeeded(
    project: ComposeProject, api_container: str
) -> None:
    """Readiness alone can't show it: an API that starts first waits for them too."""
    [migrate] = project.run("ps", "--all", "--quiet", "migrate").split()
    migrated = json.loads(docker("inspect", "--format", "{{json .State}}", migrate))
    api = json.loads(docker("inspect", "--format", "{{json .State}}", api_container))

    assert (migrated["Status"], migrated["ExitCode"]) == ("exited", 0)
    assert datetime.fromisoformat(migrated["FinishedAt"]) <= datetime.fromisoformat(
        api["StartedAt"]
    )


def test_the_account_the_originals_and_the_imports_survive_down_and_up(
    project: ComposeProject, stack: Stack, alice: Person, kept: Kept
) -> None:
    """The containers go, so what is there afterwards comes from the volumes."""
    before = look_up(stack, alice, kept)

    project.run("down")
    left = project.run("ps", "--all", "--quiet")
    project.run("up", "--detach", "--wait", "--no-build")

    assert left == ""
    after = look_up(stack, alice, kept)
    assert after == before
