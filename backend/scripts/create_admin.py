import argparse
import asyncio
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.security import hash_password
from app.db.session import AsyncSessionLocal
from app.models.enums import UserRole
from app.models.user import User
from sqlalchemy import select


async def main(email: str, password: str, first_name: str, last_name: str) -> None:
    async with AsyncSessionLocal() as db:
        existing = await db.execute(select(User).where(User.email == email.lower()))
        user = existing.scalar_one_or_none()
        if user is not None:
            user.role = UserRole.admin
            user.hashed_password = hash_password(password)
            user.first_name = first_name
            user.last_name = last_name
            user.is_active = True
            print(f"Updated existing user to admin: {email}")
        else:
            user = User(
                email=email.lower(),
                first_name=first_name,
                last_name=last_name,
                hashed_password=hash_password(password),
                role=UserRole.admin,
            )
            db.add(user)
            print(f"Created admin: {email}")
        await db.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", required=True)
    parser.add_argument("--password")
    parser.add_argument("--first-name", default="Admin")
    parser.add_argument("--last-name", default="Admin")
    args = parser.parse_args()
    if args.password is not None:
        if len(args.password.encode("utf-8")) < 8:
            parser.error("--password must be at least 8 UTF-8 bytes")
        password = args.password
    else:
        while True:
            password = getpass.getpass("Password: ")
            if len(password.encode("utf-8")) >= 8:
                break
            print("Password must be at least 8 UTF-8 bytes.", file=sys.stderr)
    asyncio.run(main(args.email, password, args.first_name, args.last_name))
