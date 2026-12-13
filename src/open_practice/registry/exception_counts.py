"""The only permitted projection of EB-15 integration exceptions."""

from datetime import date

from .context import RegistryAccessDenied


OPERATE = "billing.integration.operate"


def period_count(period, total):
    """Validate the existing ledger representation without bucketing or identifying rows."""
    try:
        if type(total) is int and total > 0 and date.fromisoformat(period).isoformat() == period:
            return {"period": period, "total": total}
    except (ValueError, TypeError):
        pass
    raise RegistryAccessDenied()
