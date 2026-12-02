"""Identifiers (docs/decisions/0003-uuidv7-ids.md)."""

from uuid import UUID, uuid7


def new_id() -> UUID:
    """Return a new UUIDv7, which sorts roughly by creation time."""
    return uuid7()
