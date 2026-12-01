"""The declarative base, its naming convention and shared column types."""

from sqlalchemy import MetaData, Numeric
from sqlalchemy.orm import DeclarativeBase

SCHEMA = "portled"

# Named constraints let a later migration drop or change one by a name it can
# predict. The ``column_0_N`` tokens spell out every column of a composite key,
# such as UNIQUE (owner_id, id) (docs/data-model.md#conventions).
NAMING_CONVENTION = {
    "pk": "pk_%(table_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA, naming_convention=NAMING_CONVENTION)


# Every quantity, amount and price: 20 integer digits and 18 decimals.
Quantity = Numeric(38, 18)
