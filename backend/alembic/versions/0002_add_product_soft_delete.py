"""Add soft delete flag to products.

Revision ID: 0002_add_product_soft_delete
Revises: 0001_initial
"""

from alembic import op
import sqlalchemy as sa


revision = "0002_add_product_soft_delete"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("is_deleted", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("products", "is_deleted")
