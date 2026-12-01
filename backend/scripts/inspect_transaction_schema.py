"""Inspect configured PostgreSQL schema inside a read-only transaction.

Never prints connection credentials or customer transaction payloads.
"""

import json

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.core.config import get_settings


def main() -> None:
    url = make_url(get_settings().database_url)
    if url.get_backend_name() != "postgresql":
        raise RuntimeError("This read-only inspection requires PostgreSQL")
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            connection.execute(text("SET LOCAL statement_timeout = '5s'"))
            inspector = inspect(connection)
            columns = {column["name"]: column for column in inspector.get_columns("transactions")}
            result = {
                "revision": connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all(),
                "transaction_count": connection.execute(text("SELECT count(*) FROM transactions")).scalar_one(),
                "checkout_columns": {
                    name: {"type": str(columns[name]["type"]), "nullable": columns[name]["nullable"]}
                    if name in columns else None
                    for name in ("client_transaction_id", "sale_confirmed")
                },
                "unique_checkout_index": any(
                    index["unique"] and index["column_names"] == ["client_transaction_id"]
                    for index in inspector.get_indexes("transactions")
                ),
                "read_only": connection.execute(text("SHOW transaction_read_only")).scalar_one(),
            }
            print(json.dumps(result, ensure_ascii=False))
            connection.rollback()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
