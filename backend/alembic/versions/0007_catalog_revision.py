"""Transactional catalog revision shared by every writer and API worker."""
from alembic import op
import sqlalchemy as sa

revision = "0007_catalog_revision"
down_revision = "0006_multi_product_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "catalog_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_catalog_state_singleton"),
        sa.CheckConstraint("revision > 0", name="ck_catalog_state_revision"),
    )
    op.execute("INSERT INTO catalog_state (id, revision) VALUES (1, 1)")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION smart_scale_bump_catalog_revision() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                UPDATE catalog_state SET revision = revision + 1 WHERE id = 1;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Catalog revision singleton is missing';
                END IF;
                RETURN NULL;
            END;
            $$
        """)
        op.execute("""
            CREATE TRIGGER products_catalog_changed
            AFTER INSERT OR UPDATE OR DELETE ON products
            FOR EACH ROW EXECUTE FUNCTION smart_scale_bump_catalog_revision()
        """)
    elif op.get_bind().dialect.name == "sqlite":
        for operation in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER products_catalog_{operation.lower()} AFTER {operation} ON products "
                       "BEGIN UPDATE catalog_state SET revision = revision + 1 WHERE id = 1; END")
    else:
        raise RuntimeError("Catalog revision supports PostgreSQL and SQLite test databases only")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER products_catalog_changed ON products")
        op.execute("DROP FUNCTION smart_scale_bump_catalog_revision()")
    elif op.get_bind().dialect.name == "sqlite":
        for operation in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER products_catalog_{operation}")
    op.drop_table("catalog_state")
