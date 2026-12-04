"""Session-protected transport over the canonical commercial draft services."""
import hashlib
import json
import re
from contextlib import nullcontext
from decimal import DecimalException

from django.core.serializers.json import DjangoJSONEncoder
from django.db import DataError, transaction
from django.db.models import F
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.catalog_api import BoundedSearchQuery
from core.draft_reference_labels import draft_reference_labels
from core.idempotency import DuplicateOperationError, idempotent_operation
from core.models import IdempotencyRecord
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC


def save_draft_once(request, input_class, service, *, operation, success_status, pk=None,
                    partial=False, response_fields=None):
    token = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", token):
        raise ValidationError({"idempotency_key": ["A valid Idempotency-Key header is required."]})
    serializer = input_class(data=request.data, partial=partial)
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data
    payload = json.dumps(values, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    key = "draft:" + hashlib.sha256(f"{operation}:{request.user.pk}:{pk}:{token}".encode()).hexdigest()
    try:
        with idempotent_operation(key=key, operation=operation) as record:
            draft = service(values)
            body = {"id": draft.pk}
            if response_fields is not None:
                body.update(response_fields(draft))
            record.response_status = success_status
            record.response_body = {**body, "fingerprint": fingerprint}
            record.save(update_fields=["response_status", "response_body"])
    except DuplicateOperationError:
        saved = IdempotencyRecord.objects.filter(key=key, operation=operation).first()
        if saved and saved.response_body and saved.response_body.get("fingerprint") == fingerprint:
            body = {field: value for field, value in saved.response_body.items() if field != "fingerprint"}
            return Response(body, status=saved.response_status)
        return Response(
            {"error": {"code": "draft_conflict", "message": "The draft request conflicts with a stored record."}},
            status=status.HTTP_409_CONFLICT,
        )
    except (DataError, DecimalException):
        raise ValidationError({"non_field_errors": ["A draft amount or value exceeds its supported range."]})
    except ValueError as exc:
        raise ValidationError({"non_field_errors": [str(exc)]})
    return Response(body, status=success_status)


def draft_document_views(*, domain, model, draft_status, target_kind, date_field, detail_fields,
                         create, create_input, update=None, update_input=None, edit_fields=None,
                         submitted_status=None, review_version=None, review_fields=None, submitted_details=None):
    permission_key = f"{domain}.document.view"
    identity_fields = ("id", "document_number", "document_date", "status", "currency_code")

    def require_non_keeper(request, reason):
        if keeper_limited(request.user):
            deny_scope(request, reason)

    def drafts():
        return model.objects.filter(status=draft_status)

    def draft_projection(rows):
        return rows.annotate(
            document_date=F(date_field), currency_code=F("currency__code"),
        )

    create_operation = f"{domain}.document.drafts.create"
    edit_operation = f"{domain}.document.drafts.edit"

    @erp_operations(
        GET=OperationSpec(
            operation_id=f"{domain}.document.drafts.list",
            permission_key=permission_key,
            binding_kind="COLLECTION",
        ),
        POST=OperationSpec(
            operation_id=create_operation,
            permission_key=f"{domain}.document.create",
            binding_kind="COLLECTION",
        ),
    )
    @api_view(["GET", "HEAD", "POST"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def collection(request):
        if request.method == "POST":
            require_non_keeper(request, "KEEPER_DRAFT_DOCUMENT_MUTATION_RESTRICTED")
            return save_draft_once(
                request, create_input, lambda values: create(user=request.user, **values),
                operation=create_operation, success_status=status.HTTP_201_CREATED,
            )
        require_non_keeper(request, "KEEPER_DRAFT_DOCUMENT_VIEW_RESTRICTED")
        rows = draft_projection(drafts()).order_by("-document_date", "-pk")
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

    target = {"binding_kind": "OBJECT", "target_kind": target_kind,
              "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
    detail_operations = {"GET": OperationSpec(
        operation_id=f"{domain}.document.drafts.retrieve", permission_key=permission_key, **target,
    )}
    if update is not None:
        detail_operations["PATCH"] = OperationSpec(
            operation_id=edit_operation, permission_key=f"{domain}.document.edit_draft", **target,
        )

    @erp_operations(**detail_operations)
    @api_view(["HEAD", *detail_operations])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def detail(request, pk):
        if request.method == "PATCH":
            require_non_keeper(request, "KEEPER_DRAFT_DOCUMENT_MUTATION_RESTRICTED")

            def edit(values):
                draft = drafts().select_for_update().filter(pk=pk).first()
                if draft is None:
                    raise PermissionDenied("You do not have permission to perform this operation.")
                return update(draft, user=request.user, **values)

            return save_draft_once(
                request, update_input, edit, pk=pk, partial=True,
                operation=edit_operation, success_status=status.HTTP_200_OK,
            )
        require_non_keeper(request, "KEEPER_DRAFT_DOCUMENT_VIEW_RESTRICTED")
        readable = drafts() if submitted_status is None else model.objects.filter(status__in=(draft_status, submitted_status))
        may_edit = edit_fields is not None and HasErpOperation.allows_additional_method(request, "PATCH")
        may_submit = review_version is not None and HasErpOperation.allows_projection_for_operation(
            request, f"{domain}.document.review.submit",
        )
        # The token and commercial fields must describe the same version.
        with transaction.atomic() if may_submit else nullcontext():
            available = draft_projection(readable).select_related("currency")
            if may_submit:
                available = available.select_for_update(of=("self",))
            draft = available.filter(pk=pk).first()
            if draft is None:
                raise PermissionDenied("You do not have permission to perform this operation.")
            row = {field: getattr(draft, field) for field in (*identity_fields, *detail_fields)}
            editable = edit_fields(draft) if may_edit and draft.status == draft_status else None
            version = review_version(draft) if may_submit and draft.status == draft_status else None
            may_inspect_submission = draft.status == submitted_status and (may_edit or may_submit)
            if editable is not None:
                row["edit_fields"] = editable
                row["reference_labels"] = draft_reference_labels(request, editable)
            elif review_fields is not None and (version or may_inspect_submission):
                snapshot = review_fields(draft)
                if snapshot is not None:
                    row["review_fields"] = snapshot
                    row["reference_labels"] = draft_reference_labels(request, snapshot)
                    if may_inspect_submission and submitted_details is not None:
                        row["submission"] = submitted_details(request, draft)
            if version and ("edit_fields" in row or "review_fields" in row):
                row["review_version"] = version
        return Response(row)

    return collection, detail
