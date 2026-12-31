from decimal import Decimal

from django import template

register = template.Library()


@register.filter
def pkr(value) -> str:
    """Format a Decimal/numeric value as PKR currency (e.g. 'PKR 150,000.00')."""
    if value is None or value == "":
        return "PKR 0.00"
    try:
        num = Decimal(value)
    except Exception:
        return str(value)
    sign = "-" if num < 0 else ""
    return f"{sign}PKR {abs(num):,.2f}"


@register.filter
def qty(value) -> str:
    """Format a quantity without trailing decimal zeros (e.g. '10.000' -> '10', '2.500' -> '2.5')."""
    if value is None or value == "":
        return "0"
    try:
        num = Decimal(value).normalize()
    except Exception:
        return str(value)
    text = format(num, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


@register.filter
def status_badge(value: str) -> str:
    mapping = {
        "IN_STOCK": "bg-success-subtle text-success border border-success-subtle",
        "RESERVED": "bg-warning-subtle text-warning-emphasis border border-warning-subtle",
        "SOLD": "bg-primary-subtle text-primary border border-primary-subtle",
        "DAMAGED": "bg-danger-subtle text-danger border border-danger-subtle",
        "RETURNED": "bg-secondary-subtle text-secondary border border-secondary-subtle",
        "POSTED": "bg-success-subtle text-success border border-success-subtle",
        "PAID": "bg-success-subtle text-success border border-success-subtle",
        "PARTIAL": "bg-warning-subtle text-warning-emphasis border border-warning-subtle",
        "UNPAID": "bg-danger-subtle text-danger border border-danger-subtle",
        "DRAFT": "bg-secondary-subtle text-secondary border border-secondary-subtle",
        "REVERSED": "bg-dark-subtle text-dark border border-dark-subtle",
        "ACTIVE": "bg-warning-subtle text-warning-emphasis border border-warning-subtle",
        "CONVERTED": "bg-success-subtle text-success border border-success-subtle",
        "CANCELLED": "bg-danger-subtle text-danger border border-danger-subtle",
        "OPEN": "bg-success-subtle text-success border border-success-subtle",
        "CLOSED": "bg-secondary-subtle text-secondary border border-secondary-subtle",
    }
    return mapping.get(str(value).upper(), "bg-light text-dark border")
