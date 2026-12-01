"""Durable invalidation cursor; PostgreSQL trigger is installed by migration 0007."""
from sqlalchemy import BigInteger, CheckConstraint, DDL, Integer, event
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.product import Product


class CatalogState(Base):
    __tablename__ = "catalog_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_catalog_state_singleton"),
        CheckConstraint("revision > 0", name="ck_catalog_state_revision"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)


# Keep create_all-based SQLite test fixtures equivalent to migrated databases.
# Production PostgreSQL uses transactional DDL in 0007, never create_all.
Product.__table__.add_is_dependent_on(CatalogState.__table__)
event.listen(CatalogState.__table__, "after_create", DDL(
    "INSERT INTO catalog_state (id, revision) VALUES (1, 1)"
).execute_if(dialect="sqlite"))
for operation in ("INSERT", "UPDATE", "DELETE"):
    event.listen(Product.__table__, "after_create", DDL(
        f"CREATE TRIGGER products_catalog_{operation.lower()} AFTER {operation} ON products "
        "BEGIN UPDATE catalog_state SET revision = revision + 1 WHERE id = 1; END"
    ).execute_if(dialect="sqlite"))
