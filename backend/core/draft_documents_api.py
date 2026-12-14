"""Session-protected transport over the canonical commercial draft services."""
import hashlib
import json
import re
from contextlib import nullcontext
from decimal import DecimalException

from django.core.serializers.json import DjangoJSONEncoder
from django.db import DataError, transaction
from django.db.models import F, Q
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.document_register import REGISTER_FIELDS, document_register_page
from core.draft_reference_labels import draft_reference_labels
from core.idempotency import DuplicateOperationError, idempotent_operation
from core.models import IdempotencyRecord
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC


def save_draft_once(request, input_class, service, *, operation, success_status, pk=None,
                    partial=False, response_fields=None, authorize=None):
    token = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", token):
        raise ValidationError({"idempotency_key": ["A valid Idempotency-Key header is required."]})
    serializer = input_class(data=request.data, partial=partial)
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data
    if authorize is not None:
        authorize(values)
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


def draft_document_views(*, domain, model, draft_status, target_kind, date_field, party_field, detail_fields,
                         create, create_input, update=None, update_input=None, edit_fields=None,
                         submitted_statuses=(), review_version=None, review_fields=None, submitted_details=None,
                         correction_status=None, return_details=None, submitted_filter=None, inspect_submission_operations=()):
    permission_key = f"{domain}.document.view"
    editable_statuses = (draft_status, correction_status) if correction_status else (draft_status,)
    submitted_clause = Q(status__in=submitted_statuses)
    if submitted_filter is not None:
        submitted_clause &= submitted_filter
    readable = Q(status__in=editable_statuses) | submitted_clause

    def require_non_keeper(request, reason):
        if keeper_limited(request.user):
            deny_scope(request, reason)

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
        return document_register_page(request, model.objects.filter(status__in=editable_statuses),
                                      date_field=date_field, party_field=party_field,
                                      order=(f"-{date_field}", "-pk"))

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
                draft = model.objects.select_for_update().filter(pk=pk, status__in=editable_statuses).first()
                if draft is None:
                    raise PermissionDenied("You do not have permission to perform this operation.")
                return update(draft, user=request.user, **values)

            return save_draft_once(
                request, update_input, edit, pk=pk, partial=True,
                operation=edit_operation, success_status=status.HTTP_200_OK,
            )
        require_non_keeper(request, "KEEPER_DRAFT_DOCUMENT_VIEW_RESTRICTED")
        may_edit = edit_fields is not None and HasErpOperation.allows_additional_method(request, "PATCH")
        may_submit = review_version is not None and HasErpOperation.allows_projection_for_operation(
            request, f"{domain}.document.review.submit",
        )
        may_inspect = any(
            HasErpOperation.allows_projection_for_operation(request, operation) for operation in inspect_submission_operations
        )
        # The editable fields and correction or submission token must describe the same version.
        lock_document = may_submit or may_inspect or (return_details is not None and may_edit)
        with transaction.atomic() if lock_document else nullcontext():
            available = draft_projection(model.objects.filter(readable)).select_related("currency")
            if lock_document:
                available = available.select_for_update(of=("self",))
            draft = available.filter(pk=pk).first()
            if draft is None:
                raise PermissionDenied("You do not have permission to perform this operation.")
            row = {field: getattr(draft, field) for field in (*REGISTER_FIELDS, *detail_fields)}
            editable = edit_fields(draft) if may_edit and draft.status in editable_statuses else None
            version = review_version(draft) if may_submit and draft.status in editable_statuses else None
            may_inspect_submission = draft.status in submitted_statuses and (may_edit or may_submit or may_inspect)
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
            if return_details is not None and (editable is not None or version or (
                may_inspect_submission and (may_edit or may_submit)
            )):
                returned = return_details(request, draft)
                if returned is not None:
                    row["returned_review"] = returned
        return Response(row)

    return collection, detail
