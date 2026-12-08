"""Conventions read from the catalog, so a new table fails until it follows them."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# A key that leaves out owner_id would let one owner's row point at another's.
FOREIGN_KEYS_BETWEEN_OWNED_TABLES = text(
    """
    SELECT conname,
           EXISTS (SELECT FROM unnest(conkey, confkey) AS pair (column_no, parent_no)
                    WHERE column_no = child_owner.attnum
                      AND parent_no = parent_owner.attnum)
      FROM pg_constraint
      JOIN pg_attribute AS child_owner
        ON child_owner.attrelid = conrelid AND child_owner.attname = 'owner_id'
      JOIN pg_attribute AS parent_owner
        ON parent_owner.attrelid = confrelid AND parent_owner.attname = 'owner_id'
     WHERE contype = 'f'
    """
)

# users.id is the owner itself: a private table names it only as its owner_id.
REFERENCES_TO_USERS = text(
    """
    SELECT conname,
           ARRAY(SELECT attname FROM pg_attribute
                  WHERE attrelid = conrelid AND attnum = ANY (conkey))
      FROM pg_constraint
     WHERE contype = 'f' AND confrelid = 'portled.users'::regclass
    """
)

NUMERIC_COLUMNS = text(
    """
    SELECT relname || '.' || attname, format_type(atttypid, atttypmod)
      FROM pg_attribute JOIN pg_class ON pg_class.oid = attrelid
     WHERE relnamespace = 'portled'::regnamespace AND relkind IN ('r', 'p')
       AND atttypid = 'numeric'::regtype AND attnum > 0 AND NOT attisdropped
    """
)

QUANTITY = "numeric(38,18)"


async def test_every_foreign_key_between_owned_tables_includes_owner_id(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        includes_owner = {
            name: composite
            for name, composite in await connection.execute(
                FOREIGN_KEYS_BETWEEN_OWNED_TABLES
            )
        }

    assert "fk_lot_allocations_owner_id_lot_id_asset_id_lots" in includes_owner
    assert includes_owner == dict.fromkeys(includes_owner, True)


async def test_a_private_table_references_users_only_through_owner_id(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        local_columns = {
            name: tuple(columns)
            for name, columns in await connection.execute(REFERENCES_TO_USERS)
        }

    assert "fk_movements_owner_id_users" in local_columns
    assert local_columns == dict.fromkeys(local_columns, ("owner_id",))


async def test_quantities_amounts_and_prices_are_numeric_38_18(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        numeric_columns = {
            column: column_type
            for column, column_type in await connection.execute(NUMERIC_COLUMNS)
        }

    assert numeric_columns == {
        "deposit_terms.rate": "numeric(12,8)",
        "deposit_expected_payments.amount": QUANTITY,
        "movements.quantity": QUANTITY,
        "operation_components.amount": QUANTITY,
        "lots.original_quantity": QUANTITY,
        "lots.cost_amount": QUANTITY,
        "lots.fee_amount": QUANTITY,
        "lot_allocations.quantity": QUANTITY,
        "balance_snapshots.quantity": QUANTITY,
        "balance_snapshots.available": QUANTITY,
        "balance_snapshots.blocked": QUANTITY,
        "balance_snapshots.restricted": QUANTITY,
        "balance_snapshots.in_transit": QUANTITY,
        "quotes.price": QUANTITY,
    }
