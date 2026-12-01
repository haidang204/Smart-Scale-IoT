"""Add nullable, nonunique AI model label to products.

Revision ID: 0003_add_product_ai_label
Revises: 0002_add_product_soft_delete
"""

from alembic import op
import sqlalchemy as sa


revision = "0003_add_product_ai_label"
down_revision = "0002_add_product_soft_delete"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("ai_label", sa.String(100), nullable=True))
    op.create_index("ix_products_ai_label", "products", ["ai_label"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_products_ai_label", table_name="products")
    op.drop_column("products", "ai_label")
