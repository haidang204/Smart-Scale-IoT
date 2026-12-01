"""Durable retired UUID ledger; no existing rows are retired or changed."""
from alembic import op
import sqlalchemy as sa

revision = "0009_retired_orders"
down_revision = "0008_sepay_payments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "retired_orders",
        sa.Column("client_order_uuid", sa.String(36), primary_key=True),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("request_fingerprint_version", sa.String(40), nullable=False),
        sa.Column("common_item_fingerprint", sa.String(64), nullable=False),
        sa.Column("common_item_fingerprint_version", sa.String(40), nullable=False),
        sa.Column("original_order_id", sa.Integer(), nullable=False),
        sa.Column("original_order_code", sa.String(100), nullable=False),
        sa.Column("manifest_identity", sa.String(64), nullable=False),
        sa.Column("original_record_hash", sa.String(64), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("reason", sa.String(100), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError("Retired UUID evidence must be preserved; do not drop the replay guard ledger")
