#!/usr/bin/env python3
"""
Generate a bcrypt hash for use as HASHED_PASSWORD in .env.

Usage:
    python scripts/hash_password.py

The script will prompt for your password (input is hidden) and print the
bcrypt hash to stdout.  Copy-paste it into your .env file.
"""
import getpass
import sys

try:
    import bcrypt
except ImportError:
    sys.exit(
        "bcrypt is not installed. Run:  pip install bcrypt\n"
        "Or run this script inside the project virtualenv."
    )


def main() -> None:
    password = getpass.getpass("Enter password: ")
    if not password:
        sys.exit("Password cannot be empty.")
    confirm = getpass.getpass("Confirm password: ")
    if password != confirm:
        sys.exit("Passwords do not match.")

    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    print("\nAdd this line to your .env file:\n")
    print(f"HASHED_PASSWORD={hashed}")
    print()


if __name__ == "__main__":
    main()
