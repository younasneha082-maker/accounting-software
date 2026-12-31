"""Template context processors for MotoBooks."""
from apps.accounting.models import Account


def sidebar_ledgers(request):
    """Expose user-pinned custom ledgers to the sidebar on every page."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {"sidebar_custom_ledgers": []}
    return {
        "sidebar_custom_ledgers": list(
            Account.objects.filter(show_in_sidebar=True, is_active=True).order_by("code")
        )
    }
