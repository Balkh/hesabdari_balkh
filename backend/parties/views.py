"""Bounded Party transport; domain services remain the mutation authority."""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import (
    api_view, authentication_classes, parser_classes, permission_classes,
)
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from core.catalog_api import BoundedPageQuery
from party_ledger.ledger import party_ledger_dimensions, party_statement
from party_ledger.models import BalanceType
from party_ledger.services import PartyLedgerValidationError
from party_ledger.source_documents import ledger_source_documents
from security.master_visibility import deny_scope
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


_PARTY_TARGET = dict(binding_kind="OBJECT", target_kind=BINDING_TARGET_PARTY,
                     target_source=TARGET_URL_KWARG, target_kwarg="pk")


def _object_operation(action, permission):
    return OperationSpec(
        operation_id=f"parties.party.object.{action}",
        permission_key=f"parties.party.{permission}",
        **_PARTY_TARGET,
    )


_EDIT = _object_operation("edit", "edit")
_PARTY_VIEW = _object_operation("retrieve", "view")
_LEDGER = OperationSpec(
    operation_id="parties.party.object.ledger", permission_key="accounting.report.view", **_PARTY_TARGET,
)
_LEDGER_JOURNAL = OperationSpec(
    operation_id="parties.party.ledger.journal_reference", permission_key="accounting.journal.view", **_PARTY_TARGET,
)


class PartyLedgerQuery(BoundedPageQuery):
    currency = serializers.CharField(min_length=1, max_length=3, trim_whitespace=False)
    balance_type = serializers.ChoiceField(choices=BalanceType.values)
    date_from = serializers.DateField(input_formats=["%Y-%m-%d"], required=False)
    date_to = serializers.DateField(input_formats=["%Y-%m-%d"], required=False)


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


@erp_operations(GET=_PARTY_VIEW, PATCH=_EDIT)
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
        can_edit = HasErpOperation.allows_additional_method(request, "PATCH")
        serializer = PartyDetailSerializer if can_edit else PartySummarySerializer
        data = serializer(party).data
        if HasErpOperation.allows_projection_for_operation(request, _LEDGER.operation_id):
            data["can_view_ledger"] = True
        return Response(data)
    serializer = PartyUpdateSerializer(data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            party = update_party(_party(pk, lock=True), user=request.user,
                                 **serializer.validated_data)
    except PartyValidationError as exc:
        return _domain_error(exc)
    return Response({"id": party.pk})


@erp_operations(GET=_LEDGER)
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequirePartyApiRBAC, HasErpOperation])
def party_ledger(request, pk):
    _require_unrestricted_party_read(request)
    if not HasErpOperation.allows_projection_for_operation(request, _PARTY_VIEW.operation_id):
        deny_scope(request, "PARTY_LEDGER_SCOPE_REQUIRED")
    party = _party(pk)
    if not request.query_params:
        return Response({"dimensions": party_ledger_dimensions(party)})
    query = PartyLedgerQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    try:
        result = party_statement(party, **params)
    except PartyLedgerValidationError as exc:
        return _domain_error(exc)
    may_view_journal = HasErpOperation.allows_object_projection(request, _LEDGER_JOURNAL)
    documents = ledger_source_documents(party, result["lines"], actor=request.user) if may_view_journal else {}
    rows = []
    for line in result["lines"]:
        row = {
            "id": line["journal_line_id"], "posting_date": line["posting_date"],
            "debit": format(line["debit"], ".2f"), "credit": format(line["credit"], ".2f"),
            "running_balance": format(line["running_balance"], ".2f"),
        }
        if may_view_journal:
            row["journal"] = {
                "number": line["journal_number"], "source_type": line["source_type"],
                "source_id": line["source_id"], "reference": line["reference"],
            }
            if line["journal_entry_id"] in documents:
                row["journal"]["document"] = documents[line["journal_entry_id"]]
        rows.append(row)
    return Response({
        "currency": result["currency"], "balance_type": result["balance_type"],
        "opening_balance": format(result["opening_balance"], ".2f"),
        "closing_balance": format(result["closing_balance"], ".2f"),
        "can_view_journals": may_view_journal, "page": params["page"], "page_size": params["page_size"],
        "count": result["lines_count"], "results": rows,
    })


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
