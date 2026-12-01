"""Roles and ownership (docs/data-model.md#roles-bootstrap-and-grants)."""

from sqlalchemy import Engine, text

# The role an engine signs in as, read through that engine. Any role can read
# pg_roles, so the runtime roles can see their own attributes.
SIGNED_IN_ROLE = text(
    "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
)


def signed_in_role(engine: Engine) -> tuple[object, ...]:
    """The row as the database returned it. The test asserts the exact values,
    including that each flag is ``False`` and not ``NULL``."""
    with engine.connect() as connection:
        return tuple(connection.execute(SIGNED_IN_ROLE).one())


def test_runtime_roles_are_not_privileged(
    api_engine: Engine, worker_engine: Engine
) -> None:
    roles = [signed_in_role(api_engine), signed_in_role(worker_engine)]

    assert roles == [
        ("portled_api", False, False),
        ("portled_worker", False, False),
    ]


def test_the_migrator_owns_schema_portled(api_engine: Engine) -> None:
    with api_engine.connect() as connection:
        owner = connection.scalar(
            text(
                "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'portled'"
            )
        )

    assert owner == "portled_migrator"
