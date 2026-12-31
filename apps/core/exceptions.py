"""Domain exceptions shared across all transactional posting services."""


class BusinessRuleError(Exception):
    """Raised when an operation violates a domain or accounting rule."""


class PermissionDeniedRuleError(BusinessRuleError):
    """Raised when a user lacks the required role/permission for an action."""


class InsufficientStockError(BusinessRuleError):
    """Raised when an outbound stock operation would create negative stock."""


class ClosedPeriodError(BusinessRuleError):
    """Raised when attempting to post into a closed accounting period."""


class DuplicatePostingError(BusinessRuleError):
    """Raised when attempting to post an already-posted document."""


class UnbalancedVoucherError(BusinessRuleError):
    """Raised when voucher total debits do not equal total credits."""
