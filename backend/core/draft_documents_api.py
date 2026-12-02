"""Read only the identity and routing fields of persisted domain drafts."""
from django.db.models import F
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from core.catalog_api import BoundedSearchQuery
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC


def draft_document_views(*, domain, model, draft_status, target_kind, date_field, detail_fields):
    permission_key = f"{domain}.document.view"
    identity_fields = ("id", "document_number", "document_date", "status", "currency_code")

    def drafts(request):
        if keeper_limited(request.user):
            deny_scope(request, "KEEPER_DRAFT_DOCUMENT_VIEW_RESTRICTED")
        return model.objects.filter(status=draft_status).annotate(
            document_date=F(date_field), currency_code=F("currency__code"),
        )

    @erp_operations(GET=OperationSpec(
        operation_id=f"{domain}.document.drafts.list",
        permission_key=permission_key,
        binding_kind="COLLECTION",
    ))
    @api_view(["GET", "HEAD"])
    @authentication_classes([SessionAuthentication])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def collection(request):
        rows = drafts(request).order_by("-document_date", "-pk")
        query = BoundedSearchQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        if params["q"]:
            rows = rows.filter(document_number__icontains=params["q"])
        page, size = params["page"], params["page_size"]
        offset = (page - 1) * size
        return Response({
            "count": rows.count(),
            "page": page,
            "page_size": size,
            "results": list(rows.values(*identity_fields)[offset:offset + size]),
        })

    @erp_operations(GET=OperationSpec(
        operation_id=f"{domain}.document.drafts.retrieve",
        permission_key=permission_key,
        binding_kind="OBJECT",
        target_kind=target_kind,
        target_source=TARGET_URL_KWARG,
        target_kwarg="pk",
    ))
    @api_view(["GET", "HEAD"])
    @authentication_classes([SessionAuthentication])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def detail(request, pk):
        row = drafts(request).filter(pk=pk).values(*identity_fields, *detail_fields).first()
        if row is None:
            raise PermissionDenied("You do not have permission to perform this operation.")
        return Response(row)

    return collection, detail
