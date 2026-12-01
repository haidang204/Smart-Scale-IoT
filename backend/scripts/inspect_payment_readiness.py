"""Read-only operating schema audit; never print connection credentials or row data."""
from sqlalchemy import create_engine, inspect, text
from app.core.config import get_settings


def main():
    engine = create_engine(get_settings().database_url, connect_args={"connect_timeout": 5})
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        print("Operating migration:", connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one())
        inspector = inspect(connection)
        for table in ("admins", "products", "transactions", "orders", "order_items", "catalog_state", "payment_attempts", "sepay_bank_transactions"):
            if not inspector.has_table(table):
                print(table, "not present")
                continue
            print(table, ", ".join(f"{column['name']}:{column['type']}" for column in inspector.get_columns(table)))
        connection.rollback()
    engine.dispose()


if __name__ == "__main__":
    main()
