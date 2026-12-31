"""Core utility services: atomic numbering, audit logging, and role checks."""
from datetime import date
from typing import Any

from django.db import transaction

from .exceptions import PermissionDeniedRuleError
from .models import AuditLog, CompanySettings, DocumentSequence, Role, User


def get_company_settings() -> CompanySettings:
    return CompanySettings.objects.get(id=1)


def require_role(user: User, *role_codes: str, action_label: str = "perform this action") -> None:
    if user.is_superuser:
        return
    if not any(user.has_role(code) for code in role_codes):
        allowed = ", ".join(role_codes)
        raise PermissionDeniedRuleError(
            f"User '{user.username}' does not have permission to {action_label} (requires: {allowed})."
        )


def require_admin(user: User, action_label: str = "perform this action") -> None:
    require_role(user, Role.Code.ADMIN, action_label=action_label)


def log_audit(
    *,
    actor: User | None,
    action: str,
    entity_type: str,
    entity_id: int | None = None,
    entity_ref: str = "",
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
    reason: str = "",
    ip_address: str | None = None,
) -> AuditLog:
    return AuditLog.objects.create(
        actor=actor,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_ref=entity_ref,
        old_values=old_values,
        new_values=new_values,
        reason=reason,
        ip_address=ip_address,
    )


def next_document_number(
    doc_type: str,
    *,
    doc_date: date | None = None,
    fiscal_year=None,
) -> str:
    """Atomically allocate the next unique document number using row-level locking."""
    from apps.accounting.models import FiscalYear

    is_global = doc_type == DocumentSequence.DocType.MC
    target_fy = None
    if not is_global:
        if fiscal_year is not None:
            target_fy = fiscal_year
        else:
            ref_date = doc_date or date.today()
            target_fy = FiscalYear.objects.filter(
                start_date__lte=ref_date, end_date__gte=ref_date
            ).first()
            if target_fy is None:
                raise ValueError(f"No fiscal year configured covering {ref_date}.")

    with transaction.atomic():
        seq, _ = (
            DocumentSequence.objects.select_for_update()
            .get_or_create(
                doc_type=doc_type,
                fiscal_year=target_fy,
                defaults={
                    "prefix": doc_type,
                    "padding": 6,
                    "pattern": "{prefix}-{seq}" if is_global else "{prefix}-{fy}-{seq}",
                },
            )
        )
        current = seq.next_number
        seq.next_number = current + 1
        seq.save(update_fields=["next_number"])

    fy_tag = ""
    if target_fy is not None:
        fy_tag = f"{str(target_fy.start_date.year)[-2:]}{str(target_fy.end_date.year)[-2:]}"

    return seq.pattern.format(
        prefix=seq.prefix,
        fy=fy_tag,
        seq=str(current).zfill(seq.padding),
    )
