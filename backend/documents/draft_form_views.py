"""Typed, session-authorized transport for purchase and sale preparation forms."""
import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.catalog_api import BoundedPageQuery, BoundedSearchQuery
from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput
from core.draft_reference_labels import draft_reference_labels
from currencies.models import Currency
from security.master_visibility import deny_scope, keeper_limited
from security.mfa_policy import is_active_gm_holder
from security.operation_registry import BINDING_TARGET_DRAFT_FORM, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC
from .draft_forms import DraftFormConflict, complete_draft_form, create_draft_form, save_draft_form
from .models import DraftForm


class FormRevision(DraftInput):
    revision = serializers.IntegerField(min_value=1, max_value=2**31 - 1)


def _form_summary(draft_form):
    return {
        "id": draft_form.pk,
        "revision": draft_form.revision,
        "updated_at": draft_form.updated_at,
        "completed_at": draft_form.completed_at,
        "draft_id": draft_form.draft_id,
    }


def _revision_result(draft_form):
    return {"revision": draft_form.revision}


def draft_form_views(*, domain, kind, document_input, create_document):
    class FormInput(DraftInput):
        form = serializers.DictField()

        def validate_form(self, form):
            serializer = document_input(data=form, partial=True)
            serializer.fields["lines"].allow_empty = True
            serializer.is_valid(raise_exception=True)
            return json.loads(json.dumps(serializer.validated_data, cls=DjangoJSONEncoder))

    class FormReplacement(FormInput, FormRevision):
        pass

    def operation(action, permission, *, object_bound=False):
        object_target = dict(target_kind=BINDING_TARGET_DRAFT_FORM, target_source=TARGET_URL_KWARG,
                             target_kwarg="pk") if object_bound else {}
        return OperationSpec(
            operation_id=f"{domain}.document.draft_forms.{action}",
            permission_key=f"{domain}.document.{permission}",
            binding_kind="OBJECT" if object_bound else "COLLECTION", **object_target,
        )

    def require_non_keeper(request):
        if keeper_limited(request.user):
            deny_scope(request, "KEEPER_DRAFT_FORM_RESTRICTED")

    def rows(request):
        require_non_keeper(request)
        eligible = DraftForm.objects.filter(kind=kind)
        if not is_active_gm_holder(request.user):
            eligible = eligible.filter(created_by=request.user)
        return eligible

    def get_form(request, pk):
        draft_form = rows(request).filter(pk=pk).first()
        if draft_form is None:
            deny_scope(request, "DRAFT_FORM_SCOPE_DENIED")
        return draft_form

    def write(request, input_class, service, **options):
        try:
            return save_draft_once(request, input_class, service, **options)
        except DraftFormConflict as exc:
            return Response({"error": {"code": "draft_form_conflict", "message": str(exc)}},
                            status=status.HTTP_409_CONFLICT)

    @erp_operations(GET=operation("list", "view"), POST=operation("create", "create"))
    @api_view(["GET", "HEAD", "POST"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def collection(request):
        eligible = rows(request)
        if request.method == "POST":
            return write(
                request, FormInput, lambda values: create_draft_form(kind=kind, user=request.user, **values),
                operation=f"{domain}.document.draft_forms.create", success_status=status.HTTP_201_CREATED,
                response_fields=_revision_result,
            )
        page_query = BoundedPageQuery(data=request.query_params)
        page_query.is_valid(raise_exception=True)
        page, size = page_query.validated_data["page"], page_query.validated_data["page_size"]
        offset = (page - 1) * size
        selected = eligible.order_by("-updated_at", "-pk").defer("form")[offset:offset + size]
        return Response({
            "count": eligible.count(), "page": page, "page_size": size,
            "can_create": HasErpOperation.allows_projection_for_operation(
                request, f"{domain}.document.draft_forms.create",
            ),
            "results": [_form_summary(form) for form in selected],
        })

    @erp_operations(GET=operation("retrieve", "view", object_bound=True),
                    PUT=operation("replace", "edit_draft", object_bound=True))
    @api_view(["GET", "HEAD", "PUT"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def detail(request, pk):
        draft_form = get_form(request, pk)
        if request.method == "PUT":
            return write(
                request, FormReplacement, lambda values: save_draft_form(draft_form, user=request.user, **values),
                pk=pk, operation=f"{domain}.document.draft_forms.replace", success_status=status.HTTP_200_OK,
                response_fields=_revision_result,
            )
        open_form = draft_form.completed_at is None
        return Response({
            **_form_summary(draft_form),
            "form": draft_form.form,
            "reference_labels": draft_reference_labels(request, draft_form.form),
            "can_edit": open_form and HasErpOperation.allows_additional_method(request, "PUT"),
            "can_complete": open_form and HasErpOperation.allows_projection_for_operation(
                request, f"{domain}.document.draft_forms.complete",
            ),
        })

    @erp_operations(POST=operation("complete", "create", object_bound=True))
    @api_view(["POST"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def complete(request, pk):
        draft_form = get_form(request, pk)

        def validate(form):
            serializer = document_input(data=form)
            serializer.is_valid(raise_exception=True)
            return serializer.validated_data

        def finish(values):
            return complete_draft_form(
                draft_form, validate=validate, create=create_document, user=request.user, **values,
            )

        return write(
            request, FormRevision, finish,
            pk=pk, operation=f"{domain}.document.draft_forms.complete", success_status=status.HTTP_200_OK,
        )

    @erp_operations(GET=operation("currencies", "create"))
    @api_view(["GET", "HEAD"])
    @authentication_classes([SessionAuthentication])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def currencies(request):
        require_non_keeper(request)
        query = BoundedSearchQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        eligible = Currency.objects.filter(is_active=True).order_by("code")
        if params["q"]:
            eligible = eligible.filter(Q(code__icontains=params["q"]) | Q(name__icontains=params["q"]))
        page, size = params["page"], params["page_size"]
        offset = (page - 1) * size
        return Response({
            "count": eligible.count(), "page": page, "page_size": size,
            "results": list(eligible.values("code", "name")[offset:offset + size]),
        })

    return collection, detail, complete, currencies
