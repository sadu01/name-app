import argparse
import sys
from getpass import getpass

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from auth import hash_password
from hotel_database import SessionLocal
from models import HotelUser


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provision an owner or read-only hotel API account."
    )
    parser.add_argument("--name", required=True, help="Account holder's name")
    parser.add_argument("--email", required=True, help="Account email")
    parser.add_argument("--role", required=True, choices=("owner", "user"))
    args = parser.parse_args()

    if SessionLocal is None:
        parser.error("Set HOTEL_DATABASE_URL before provisioning accounts.")

    try:
        email = str(TypeAdapter(EmailStr).validate_python(args.email)).lower()
    except ValidationError:
        parser.error("Provide a valid email address.")

    name = args.name.strip()
    if not name or len(name) > 120:
        parser.error("Name must contain 1 to 120 characters.")
    if not sys.stdin.isatty():
        parser.error(
            "Password entry requires an interactive terminal; run this command locally."
        )

    password = getpass("Password (minimum 12 characters): ")
    confirmation = getpass("Confirm password: ")
    if len(password) < 12:
        parser.error("Password must contain at least 12 characters.")
    if password != confirmation:
        parser.error("Passwords do not match.")

    with SessionLocal() as db:
        if args.role == "owner" and db.query(HotelUser).filter_by(role="owner").first():
            parser.error("An owner account already exists; refusing to replace it.")
        if db.query(HotelUser).filter_by(email=email).first():
            parser.error("An account with that email already exists.")

        db.add(
            HotelUser(
                name=name,
                email=email,
                password_hash=hash_password(password),
                role=args.role,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            parser.error("Account conflicts with an existing user or owner.")

    print(f"Created {args.role} account for {email}.")


if __name__ == "__main__":
    main()
