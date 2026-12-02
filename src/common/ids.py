"""Identifiers (docs/decisions/0003-uuidv7-ids.md)."""

from typing import NewType
from uuid import UUID, uuid7

# A user's ID, used as the owner of every private row.
OwnerId = NewType("OwnerId", UUID)


def new_id() -> UUID:
    """Return a new UUIDv7, which sorts roughly by creation time."""
    return uuid7()
