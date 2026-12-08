"""Identifiers (docs/decisions/0003-uuidv7-ids.md)."""

from typing import NewType
from uuid import UUID, uuid7

OwnerId = NewType("OwnerId", UUID)


def new_id() -> UUID:
    return uuid7()
