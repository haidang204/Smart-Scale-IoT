"""Add multi-product orders without modifying legacy products or transactions."""
from alembic import op
import sqlalchemy as sa

revision = "0006_multi_product_orders"
down_revision = "0005_confirmed_transactions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_code", sa.String(40), nullable=False),
        sa.Column("client_order_uuid", sa.String(36), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("device_id", sa.String(100), nullable=True),
        sa.Column("session_id", sa.String(100), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("payment_status", sa.String(20), nullable=False),
        sa.Column("total_weight_g", sa.Numeric(15, 3), nullable=False),
        sa.Column("total_amount_vnd", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('recorded', 'confirmed', 'cancelled')", name="ck_orders_status"),
        sa.CheckConstraint("payment_status IN ('unpaid', 'paid')", name="ck_orders_payment"),
        sa.CheckConstraint("payment_status != 'paid' OR status = 'confirmed'", name="ck_orders_paid_confirmed"),
        sa.CheckConstraint("total_weight_g > 0 AND total_amount_vnd >= 0", name="ck_orders_totals"),
    )
    for name in ("order_code", "client_order_uuid", "session_id", "created_at"):
        op.create_index("ix_orders_" + name, "orders", [name], unique=name in ("order_code", "client_order_uuid"))
    op.create_table(
        "order_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("product_code", sa.String(100), nullable=False),
        sa.Column("product_name_snapshot", sa.String(200), nullable=False),
        sa.Column("ai_label_snapshot", sa.String(100), nullable=True),
        sa.Column("weight_g", sa.Numeric(15, 3), nullable=False),
        sa.Column("price_per_kg_snapshot", sa.Integer(), nullable=False),
        sa.Column("line_total_vnd", sa.BigInteger(), nullable=False),
        sa.Column("additions_count", sa.Integer(), nullable=False),
        sa.UniqueConstraint("order_id", "product_id", name="uq_order_items_product"),
        sa.CheckConstraint("weight_g > 0", name="ck_order_items_weight"),
        sa.CheckConstraint("price_per_kg_snapshot >= 0 AND line_total_vnd >= 0", name="ck_order_items_amounts"),
        sa.CheckConstraint("additions_count > 0", name="ck_order_items_additions"),
    )
    for name in ("order_id", "product_id", "product_code"):
        op.create_index("ix_order_items_" + name, "order_items", [name])


def downgrade() -> None:
    # Never silently destroy newly accepted orders during rollback.
    if op.get_bind().execute(sa.text("SELECT count(*) FROM orders")).scalar_one():
        raise RuntimeError("Orders exist: keep revision 0006, roll back application only, or archive orders before downgrade")
    op.drop_table("order_items")
    op.drop_table("orders")
