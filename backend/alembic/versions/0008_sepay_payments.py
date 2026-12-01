"""Payment history and bank ledger; preserve orders, snapshots and legacy sales."""
from alembic import op
import sqlalchemy as sa

revision = "0008_sepay_payments"
down_revision = "0007_catalog_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("payment_method", sa.String(10), nullable=True))
        batch.drop_constraint("ck_orders_payment", type_="check")
        batch.create_check_constraint("ck_orders_payment", "payment_status IN ('unpaid', 'pending', 'paid', 'expired', 'cancelled', 'needs_review')")
        batch.create_check_constraint("ck_orders_method", "payment_method IS NULL OR payment_method IN ('cash', 'qr')")
    # Historical paid orders have no proof of method: NULL, never fabricate cash/QR evidence.
    op.create_table(
        "payment_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("payment_method", sa.String(10), nullable=False),
        sa.Column("payment_status", sa.String(20), nullable=False),
        sa.Column("payment_code", sa.String(40), nullable=True),
        sa.Column("payment_amount", sa.BigInteger(), nullable=False),
        sa.Column("bank", sa.String(50), nullable=True),
        sa.Column("account_number", sa.String(100), nullable=True),
        sa.Column("sepay_transaction_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("request_id", name="uq_payment_request"),
        sa.UniqueConstraint("payment_code", name="uq_payment_code"),
        sa.UniqueConstraint("sepay_transaction_id", name="uq_payment_sepay"),
        sa.CheckConstraint("payment_method IN ('cash', 'qr')", name="ck_attempt_method"),
        sa.CheckConstraint("payment_status IN ('pending', 'paid', 'expired', 'cancelled', 'needs_review')", name="ck_attempt_status"),
        sa.CheckConstraint("payment_amount >= 0", name="ck_attempt_amount"),
    )
    op.create_index("ix_payment_attempts_order_id", "payment_attempts", ["order_id"])
    op.create_table(
        "sepay_bank_transactions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sepay_transaction_id", sa.BigInteger(), unique=True, nullable=False),
        sa.Column("payment_attempt_id", sa.Integer(), sa.ForeignKey("payment_attempts.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("account_number", sa.String(100), nullable=False),
        sa.Column("transfer_type", sa.String(10), nullable=False),
        sa.Column("transfer_amount", sa.BigInteger(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("code", sa.String(200), nullable=True),
        sa.Column("reference_code", sa.String(200), nullable=False),
        sa.Column("transaction_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("outcome", sa.String(40), nullable=False),
        sa.Column("raw_payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_sepay_bank_transactions_payment_attempt_id", "sepay_bank_transactions", ["payment_attempt_id"])
    op.create_index("ix_sepay_bank_transactions_outcome", "sepay_bank_transactions", ["outcome"])


def downgrade() -> None:
    # Preserve payment evidence even when rolling back application code.
    raise RuntimeError("Payment evidence must be preserved; restore a verified backup for a schema rollback")
