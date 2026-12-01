from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.product import Product


# Demo prices for development only; admins should set real prices later.
PRODUCTS = [
    ("apple", "Apple", 60000), ("banana", "Banana", 30000),
    ("orange", "Orange", 45000), ("tomato", "Tomato", 35000),
    ("cucumber", "Cucumber", 25000), ("carrot", "Carrot", 30000),
    ("potato", "Potato", 28000), ("onion", "Onion", 32000),
    ("capsicum", "Capsicum", 70000), ("cabbage", "Cabbage", 22000),
]


def main() -> None:
    with SessionLocal.begin() as db:
        existing = set(db.scalars(select(Product.code).where(Product.code.in_([item[0] for item in PRODUCTS]))))
        for code, name, price in PRODUCTS:
            if code not in existing:
                db.add(Product(code=code, name=name, price_per_kg=price))
    print("Seed complete. Existing products and prices were left unchanged.")


if __name__ == "__main__":
    main()
