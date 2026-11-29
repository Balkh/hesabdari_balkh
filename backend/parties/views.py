"""Bounded Party transport; domain services remain the mutation authority."""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import (
    api_view, authentication_classes, parser_classes, permission_classes,
)
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from security.authorization import AuthContext, TargetReference, resolve_operation
from security.mfa_policy import is_active_gm_holder
from security.models import AuditAction, UserRoleAssignment
from security.services import record_audit_event
from security.operation_registry import (
    BINDING_TARGET_PARTY, OperationSpec, TARGET_URL_KWARG, erp_operations,
)
from security.permissions import HasErpOperation, IsAuthenticatedForERP

from .models import Party
from .serializers import (
    PartyActiveSerializer, PartyCreateSerializer, PartyDetailSerializer,
    PartyListQuerySerializer, PartySummarySerializer, PartyUpdateSerializer,
)
from .services import PartyValidationError, create_party, set_party_active, update_party


class RequirePartyApiRBAC(BasePermission):
    """New master-data operations never inherit the legacy dev-only bypass."""

    def has_permission(self, request, view):
        return getattr(settings, "ERP_RBAC_ENFORCEMENT", None) is True


def _object_operation(action, permission):
    return OperationSpec(
        operation_id=f"parties.party.object.{action}",
        permission_key=f"parties.party.{permission}",
        binding_kind="OBJECT", target_kind=BINDING_TARGET_PARTY,
        target_source=TARGET_URL_KWARG, target_kwarg="pk",
    )


_EDIT = _object_operation("edit", "edit")


def _require_unrestricted_party_read(request):
    # The catalog grants Keeper only limited Party visibility. Until a
    # transaction/warehouse-bound selector is defined, do not expose an
    # unrestricted global directory or object lookup to an active Keeper.
    # Non-GM mixed-role users with an active Keeper assignment are also
    # denied on these routes pending scope reconciliation. The singleton
    # GM remains authoritative. No canonical grant precedence is changed.
    at = timezone.now()
    if is_active_gm_holder(request.user, at=at):
        return
    if UserRoleAssignment.objects.filter(
        user=request.user, role__code="WAREHOUSE_KEEPER", role__is_active=True,
        revoked_at__isnull=True, start_at__lte=at,
    ).filter(Q(end_at__isnull=True) | Q(end_at__gt=at)).exists():
        raw_request = getattr(request, "_request", request)
        context = dict(getattr(raw_request, "_erp_authorization_audit_context", {}))
        reason = "PARTY_SCOPE_UNRESOLVED"
        context.update(decision="DENY", decision_reason=reason, decision_source=None)
        raw_request._erp_authorization_audit_context = context
        try:
            with transaction.atomic():
                record_audit_event(
                    user=request.user, action=AuditAction.PERMISSION_DENIED,
                    entity="AUTHORIZATION", entity_id=context.get("operation_id", ""),
                    new_state={"operation_id": context.get("operation_id"),
                               "permission_key": context.get("permission_key"),
                               "reason": reason},
                    reason=reason, authorization_context=context,
                )
        except Exception:
            logging.getLogger(__name__).exception("Party scope denial audit failed closed")
        raise PermissionDenied("You do not have permission to perform this operation.")


def _domain_error(exc):
    return Response(
        {"error": {"code": "http_400", "message": str(exc)}},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _party(pk, *, lock=False):
    # Uniform denial if the object disappears after the registry's check.
    qs = Party.objects.select_for_update() if lock else Party.objects
    party = qs.filter(pk=pk).first()
    if party is None:
        raise PermissionDenied("You do not have permission to perform this operation.")
    return party


@erp_operations(
    GET=OperationSpec(
        operation_id="parties.party.collection.list",
        permission_key="parties.party.view",
        binding_kind="COLLECTION",
    ),
    POST=OperationSpec(
        operation_id="parties.party.collection.create",
        permission_key="parties.party.create",
        binding_kind="COLLECTION",
    ),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequirePartyApiRBAC, HasErpOperation])
def party_collection(request):
    if request.method in {"GET", "HEAD"}:
        _require_unrestricted_party_read(request)
        query = PartyListQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        parties = Party.objects.all().order_by("name", "id")
        if params["q"]:
            parties = parties.filter(Q(name__icontains=params["q"]) |
                                     Q(name_fa__icontains=params["q"]))
        if params.get("role") in {"customer", "both"}:
            parties = parties.filter(is_customer=True)
        if params.get("role") in {"supplier", "both"}:
            parties = parties.filter(is_supplier=True)
        if "active" in params:
            parties = parties.filter(is_active=params["active"] == "true")
        size = params["page_size"]
        offset = (params["page"] - 1) * size
        count = parties.count()
        rows = parties.values("id", "name", "name_fa", "is_customer",
                              "is_supplier", "is_active")[offset:offset + size]
        return Response({"count": count, "page": params["page"], "page_size": size,
                         "results": PartySummarySerializer(rows, many=True).data})

    serializer = PartyCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        party = create_party(user=request.user, **serializer.validated_data)
    except PartyValidationError as exc:
        return _domain_error(exc)
    # A create grant does not imply a full Party read grant.
    return Response({"id": party.pk}, status=status.HTTP_201_CREATED)


@erp_operations(GET=_object_operation("retrieve", "view"), PATCH=_EDIT)
@api_view(["GET", "HEAD", "PATCH"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequirePartyApiRBAC, HasErpOperation])
def party_detail(request, pk):
    if request.method in {"GET", "HEAD"}:
        _require_unrestricted_party_read(request)
        party = _party(pk)
        # Contact and free-text fields require a separate effective edit
        # grant; view-only grants receive only the summary allowlist.
        decision = resolve_operation(
            request.user, _EDIT, auth_context=AuthContext.from_request(request),
            target_reference=TargetReference(target_kind=BINDING_TARGET_PARTY, pk=pk),
        )
        serializer = PartyDetailSerializer if decision.allowed else PartySummarySerializer
        return Response(serializer(party).data)
    serializer = PartyUpdateSerializer(data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            party = update_party(_party(pk, lock=True), user=request.user,
                                 **serializer.validated_data)
    except PartyValidationError as exc:
        return _domain_error(exc)
    return Response({"id": party.pk})


@erp_operations(POST=_object_operation("set_active", "deactivate"))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequirePartyApiRBAC, HasErpOperation])
def party_active(request, pk):
    serializer = PartyActiveSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            party = set_party_active(_party(pk, lock=True), user=request.user,
                                     **serializer.validated_data)
    except PartyValidationError as exc:
        return _domain_error(exc)
    return Response({"id": party.pk})
