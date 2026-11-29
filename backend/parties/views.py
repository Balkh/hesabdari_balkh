"""First bounded Party API: create only; no exposure of restricted reads."""
from django.conf import settings
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import (
    api_view, authentication_classes, parser_classes, permission_classes,
)
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from security.operation_registry import OperationSpec, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP

from .serializers import PartyCreateSerializer
from .services import PartyValidationError, create_party


class RequirePartyApiRBAC(BasePermission):
    """New master-data writes never inherit the legacy dev-only bypass."""

    def has_permission(self, request, view):
        return getattr(settings, "ERP_RBAC_ENFORCEMENT", None) is True


@erp_operations(
    POST=OperationSpec(
        operation_id="parties.party.collection.create",
        permission_key="parties.party.create",
        binding_kind="COLLECTION",
    ),
)
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequirePartyApiRBAC, HasErpOperation])
def party_collection(request):
    serializer = PartyCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        party = create_party(user=request.user, **serializer.validated_data)
    except PartyValidationError as exc:
        return Response(
            {"error": {"code": "http_400", "message": str(exc)}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # A create grant does not imply a full Party read grant.
    return Response({"id": party.pk}, status=status.HTTP_201_CREATED)
