#!/usr/bin/env bash
set -o errexit

pip install --upgrade pip
pip install -r requirements.txt

python manage.py collectstatic --no-input
python manage.py migrate --no-input

# Apply idempotent PostgreSQL integrity triggers & constraints
python - <<'PY'
import os
from pathlib import Path

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.db import connection

if connection.vendor == "postgresql":
    sql_path = Path("db/postgresql_triggers.sql")
    with connection.cursor() as cur:
        cur.execute(sql_path.read_text(encoding="utf-8"))
    print("Applied db/postgresql_triggers.sql successfully.")
PY

python manage.py seed_defaults

# Optional: auto-create initial superuser from environment variables on free tier
python - <<'PY'
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.contrib.auth import get_user_model
from apps.core.models import Role, UserRole

username = os.environ.get("DJANGO_SUPERUSER_USERNAME", "").strip()
email = os.environ.get("DJANGO_SUPERUSER_EMAIL", "").strip()
password = os.environ.get("DJANGO_SUPERUSER_PASSWORD", "")

if username and password:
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
        print(f"Created initial admin superuser '{username}'.")
    else:
        print(f"Superuser '{username}' already exists; skipping.")
PY
