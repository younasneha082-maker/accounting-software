"""Initialize a production PostgreSQL database (e.g. Neon):
  1. Run Django migrations
  2. Apply idempotent db/postgresql_triggers.sql
  3. Run seed_defaults
  4. Optionally create an initial superuser from DJANGO_SUPERUSER_* env vars

Usage (PowerShell):
  $env:DATABASE_URL="postgresql://..."
  $env:DJANGO_SUPERUSER_USERNAME="admin"
  $env:DJANGO_SUPERUSER_EMAIL="admin@example.com"
  $env:DJANGO_SUPERUSER_PASSWORD="strong-password"
  .\\.venv\\Scripts\\python.exe scripts\\init_prod_db.py
"""
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402

from apps.core.models import Role, UserRole  # noqa: E402


def main() -> None:
    print(f"Target DB engine: {connection.vendor}")
    print("1/4 Running migrations...")
    call_command("migrate", interactive=False)

    if connection.vendor == "postgresql":
        print("2/4 Applying db/postgresql_triggers.sql...")
        sql_path = BASE_DIR / "db" / "postgresql_triggers.sql"
        with connection.cursor() as cur:
            cur.execute(sql_path.read_text(encoding="utf-8"))
        print("    PostgreSQL triggers applied.")
    else:
        print("2/4 Skipping PostgreSQL triggers (non-PostgreSQL DB).")

    print("3/4 Seeding defaults...")
    call_command("seed_defaults")

    username = os.environ.get("DJANGO_SUPERUSER_USERNAME", "").strip()
    email = os.environ.get("DJANGO_SUPERUSER_EMAIL", "").strip()
    password = os.environ.get("DJANGO_SUPERUSER_PASSWORD", "")
    if username and password:
        print(f"4/4 Ensuring initial admin user '{username}'...")
        User = get_user_model()
        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email or f"{username}@example.com",
                "is_staff": True,
                "is_superuser": True,
            },
        )
        if created:
            user.set_password(password)
            user.save(update_fields=["password"])
            role = Role.objects.filter(code=Role.Code.ADMIN).first()
            if role:
                UserRole.objects.get_or_create(user=user, role=role)
            print(f"    Created admin user '{username}'.")
        else:
            print(f"    User '{username}' already exists; skipping.")
    else:
        print("4/4 DJANGO_SUPERUSER_* not set; skipping admin creation.")

    print("Done! Database is ready.")


if __name__ == "__main__":
    main()
