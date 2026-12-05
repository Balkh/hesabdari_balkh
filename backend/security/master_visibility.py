"""Additional master-data projection restrictions; never grant permissions."""
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from security.mfa_policy import is_active_gm_holder
from security.models import AuditAction, UserRoleAssignment, UserWarehouseScope
from security.services import record_audit_event


def keeper_limited(user, *, at=None):
    """Conservative mixed-role restriction, except authoritative singleton GM."""
    at = at or timezone.now()
    if is_active_gm_holder(user, at=at):
        return False
    return UserRoleAssignment.objects.filter(
        user=user, role__code="WAREHOUSE_KEEPER", role__is_active=True,
        revoked_at__isnull=True, start_at__lte=at,
    ).filter(Q(end_at__isnull=True) | Q(end_at__gt=at)).exists()


def assigned_warehouse_rows(rows, user, *, at=None):
    at = at or timezone.now()
    assigned = UserWarehouseScope.objects.filter(
        user=user, revoked_at__isnull=True, start_at__lte=at,
    ).filter(Q(end_at__isnull=True) | Q(end_at__gt=at)).values("warehouse_id")
    return rows.filter(pk__in=assigned)


def deny_scope(request, reason):
    """Record restrictive route decision without changing grant precedence."""
    raw = getattr(request, "_request", request)
    context = dict(getattr(raw, "_erp_authorization_audit_context", {}))
    context.update(decision="DENY", decision_reason=reason, decision_source=None)
    raw._erp_authorization_audit_context = context
    try:
        with transaction.atomic():
            record_audit_event(
                user=request.user, action=AuditAction.PERMISSION_DENIED,
                entity="AUTHORIZATION", entity_id=context.get("operation_id", ""),
                new_state={"operation_id": context.get("operation_id"),
                           "permission_key": context.get("permission_key"), "reason": reason},
                reason=reason, authorization_context=context,
            )
    except Exception:
        logging.getLogger(__name__).exception("Master visibility denial audit failed closed")
    raise PermissionDenied("You do not have permission to perform this operation.")
