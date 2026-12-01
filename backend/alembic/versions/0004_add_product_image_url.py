"""Add optional product image URL.

Revision ID: 0004_add_product_image_url
Revises: 0003_add_product_ai_label
"""

from alembic import op
import sqlalchemy as sa


revision = "0004_add_product_image_url"
down_revision = "0003_add_product_ai_label"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("image_url", sa.String(500), nullable=True))


def downgrade() -> None:
    op.drop_column("products", "image_url")
