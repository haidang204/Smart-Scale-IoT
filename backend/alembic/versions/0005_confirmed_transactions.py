"""Add durable checkout identity without reclassifying historical transactions."""

from alembic import op
import sqlalchemy as sa

revision = "0005_confirmed_transactions"
down_revision = "0004_add_product_image_url"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transactions", sa.Column("client_transaction_id", sa.String(36), nullable=True))
    op.add_column("transactions", sa.Column("sale_confirmed", sa.Boolean(), nullable=True))
    op.create_index("ix_transactions_client_transaction_id", "transactions", ["client_transaction_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_transactions_client_transaction_id", table_name="transactions")
    op.drop_column("transactions", "sale_confirmed")
    op.drop_column("transactions", "client_transaction_id")
