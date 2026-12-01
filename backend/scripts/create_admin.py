import argparse
import getpass

from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.security import hash_password
from app.models.admin import Admin


def main() -> None:
    parser = argparse.ArgumentParser(description="Create an admin account")
    parser.add_argument("username")
    args = parser.parse_args()
    password = getpass.getpass("Password: ")
    if not password:
        parser.error("Password cannot be empty")
    with SessionLocal.begin() as db:
        if db.scalar(select(Admin).where(Admin.username == args.username)):
            parser.error("Username already exists")
        db.add(Admin(username=args.username, password_hash=hash_password(password)))
    print(f"Created admin: {args.username}")


if __name__ == "__main__":
    main()
