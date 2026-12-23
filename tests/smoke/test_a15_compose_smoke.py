"""A15: the Compose stack, built from the real image. Start it, then run::

docker compose up --build -d
PORTLED_SMOKE_BASE_URL=http://127.0.0.1:8000 uv run --locked pytest -m smoke tests/smoke
"""

import json
import os
import subprocess
from urllib.parse import urlsplit

import httpx2
import pytest

pytestmark = pytest.mark.smoke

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


def docker(*arguments: str) -> str:
    ran = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, timeout=60, check=False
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
