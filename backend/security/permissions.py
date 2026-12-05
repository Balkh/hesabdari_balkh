from rest_framework.permissions import BasePermission


class IsAuthenticatedForERP(BasePermission):
    message = "Authentication is required to access ERP resources."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)


class RequireStrictRBAC(BasePermission):
    def has_permission(self, request, view):
        from django.conf import settings

        return getattr(settings, "ERP_RBAC_ENFORCEMENT", None) is True


class HasErpOperation(BasePermission):
    """Constructor-free RBAC permission for a server-declared view+method operation."""

    message = "You do not have permission to perform this operation."

    def has_permission(self, request, view):
        import logging

        from django.conf import settings

        logger = logging.getLogger("security.operation_permissions")
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            # IsAuthenticatedForERP is intentionally first; this is defense in depth.
            return False

        enforcement = getattr(settings, "ERP_RBAC_ENFORCEMENT", None)
        if enforcement is False:
            # Authentication-only compatibility is an explicit development/test
            # opt-in. Production settings must keep this disabled so an
            # unfinished/misconfigured RBAC deployment fails closed.
            auth_only_bypass = getattr(
                settings, "ERP_RBAC_ALLOW_AUTHENTICATED_ONLY", False
            )
            if auth_only_bypass is True:
                operation_map = getattr(view.__class__, "erp_operation_specs", {})
                method = request.method.upper()
                if method == "HEAD":
                    method = "GET"
                operation = operation_map.get(method)
                raw_request = getattr(request, "_request", request)
                raw_request._erp_authorization_audit_context = {
                    "mode": "AUTHENTICATED_COMPATIBILITY",
                    "operation_id": getattr(operation, "operation_id", None),
                    "permission_key": getattr(operation, "permission_key", None),
                    "method": method,
                    "decision": "ALLOW_AUTHENTICATED_COMPATIBILITY",
                }
                return True
            logger.error(
                "ERP_RBAC_ENFORCEMENT is disabled and authenticated-only bypass is not enabled"
            )
            return False
        if enforcement is not True:
            logger.error("ERP_RBAC_ENFORCEMENT must be a strict Boolean")
            return False

        if request.method.upper() == "OPTIONS":
            # Authenticated capability discovery only; never runs a business operation.
            return True

        method = request.method.upper()
        if method == "HEAD":
            method = "GET"

        operation_map = getattr(view.__class__, "erp_operation_specs", {})
        operation = operation_map.get(method)
        if operation is None:
            logger.warning(
                "protected DRF method has no operation declaration",
                extra={"view": view.__class__.__name__, "method": method},
            )
            return False

        try:
            from security.authorization import AuthContext, resolve_operation

            target_reference = operation.build_target_reference(request, view)
            decision = resolve_operation(
                user,
                operation,
                auth_context=AuthContext.from_request(request),
                target_reference=target_reference,
            )
        except Exception:
            logger.exception(
                "operation authorization failed closed",
                extra={
                    "operation_id": getattr(operation, "operation_id", None),
                    "user_id": getattr(user, "pk", None),
                },
            )
            return False

        if not decision.allowed:
            denial = {
                "operation_id": operation.operation_id,
                "permission_key": operation.permission_key,
                "reason": decision.reason,
            }
            request._erp_authorization_denial = denial
            raw_request = getattr(request, "_request", request)
            audit_context = {
                "mode": "RBAC",
                "operation_id": operation.operation_id,
                "permission_key": operation.permission_key,
                "method": method,
                "decision": "DENY",
                "decision_reason": decision.reason,
                "decision_source": decision.source,
                "target_kind": getattr(target_reference, "target_kind", None),
                "target_id": str(getattr(target_reference, "pk", "")) if target_reference else None,
            }
            raw_request._erp_authorization_audit_context = audit_context
            try:
                from django.db import transaction
                from security.models import AuditAction
                from security.services import record_audit_event

                with transaction.atomic():
                    record_audit_event(
                        user=user,
                        action=AuditAction.PERMISSION_DENIED,
                        entity="AUTHORIZATION",
                        entity_id=operation.operation_id,
                        new_state=denial,
                        reason=decision.reason,
                        authorization_context=audit_context,
                    )
            except Exception:
                logger.exception(
                    "permission denial could not be written to the audit chain",
                    extra={"operation_id": operation.operation_id},
                )
            return False

        raw_request = getattr(request, "_request", request)
        raw_request._erp_authorization_audit_context = {
            "mode": "RBAC",
            "operation_id": operation.operation_id,
            "permission_key": operation.permission_key,
            "method": method,
            "decision": "ALLOW",
            "decision_reason": decision.reason,
            "decision_source": decision.source,
            "target_kind": getattr(target_reference, "target_kind", None),
            "target_id": str(getattr(target_reference, "pk", "")) if target_reference else None,
        }
        return True


    @staticmethod
    def allows_additional_method(request, method):
        """Read-only projection check for another declared method on the same object."""
        return HasErpOperation._allows_projection(request, method=method)

    @staticmethod
    def allows_projection_for_operation(request, operation_id):
        """Check a server-selected registered operation for read-only response metadata."""
        return HasErpOperation._allows_projection(request, operation_id=operation_id)

    @staticmethod
    def allows_object_projection(request, projection):
        """Check a server-declared field projection bound to the authorized GET object."""
        from security.operation_registry import OBJECT, OperationSpec

        if not isinstance(projection, OperationSpec) or projection.binding_kind != OBJECT:
            return False
        return HasErpOperation._allows_projection(request, object_projection=projection)

    @staticmethod
    def _allows_projection(request, *, method=None, operation_id=None, object_projection=None):
        import logging

        from django.conf import settings
        from security.authorization import AuthContext, resolve_operation
        from security.operation_registry import COLLECTION, OBJECT, OPERATION_SPECS

        try:
            if getattr(settings, "ERP_RBAC_ENFORCEMENT", None) is not True:
                return False
            raw_request = getattr(request, "_request", request)
            context = getattr(raw_request, "_erp_authorization_audit_context", {})
            if context.get("mode") != "RBAC" or context.get("decision") != "ALLOW":
                return False
            view = (getattr(request, "parser_context", None) or {}).get("view")
            operations = getattr(type(view), "erp_operation_specs", {})
            primary_method = "GET" if request.method == "HEAD" else request.method
            primary = operations.get(primary_method)
            if (primary_method != "GET" or primary is None
                    or primary.operation_id != context.get("operation_id")):
                return False
            additional = object_projection
            if additional is None:
                additional = OPERATION_SPECS.get(operation_id) if operation_id is not None else operations.get(method)
            if additional is None:
                return False

            target = None
            if additional.binding_kind == OBJECT:
                if (primary.binding_kind != OBJECT
                        or primary.target_kind != additional.target_kind
                        or primary.target_source != additional.target_source
                        or primary.target_kwarg != additional.target_kwarg):
                    return False
                target = additional.build_target_reference(request, view)
                if (target is None or target.target_kind != context.get("target_kind")
                        or str(target.pk) != context.get("target_id")):
                    return False
            elif operation_id is None or additional.binding_kind != COLLECTION:
                return False

            auth_context = AuthContext.from_request(request)
            if auth_context.session_user_id != request.user.pk:
                return False
            return resolve_operation(
                request.user, additional, auth_context=auth_context,
                target_reference=target,
            ).allowed
        except Exception:
            logging.getLogger("security.operation_permissions").exception(
                "Additional field-visibility authorization failed closed"
            )
            return False


class IsGMWithVerifiedMFA(BasePermission):
    """Require active singleton GM identity and a registry-backed MFA session."""

    message = "An active GM session with verified MFA is required."

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        try:
            from django.utils import timezone
            from security.authorization import AuthContext
            from security.mfa_policy import is_active_gm_holder

            context = AuthContext.from_request(request)
            return bool(
                is_active_gm_holder(user)
                and context.requires_mfa
                and context.mfa_verified
                and context.session_user_id == user.pk
                and context.is_valid_for(user, timezone.now())
            )
        except Exception:
            return False


class IsEmployeeMFAAccount(BasePermission):
    """Self-service enrollment and disable controls are not available to GM."""

    message = "GM MFA setup is reserved for the local emergency workflow."

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        try:
            from security.mfa_policy import is_active_gm_holder
            return not is_active_gm_holder(user)
        except Exception:
            return False
