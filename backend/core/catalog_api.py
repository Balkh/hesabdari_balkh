"""Shared, bounded identity-only API transport for Category and UOM.

The calling URL modules supply fixed, server-owned model and service bindings.
Never derive permission keys, resource models or target kinds from input.
"""
from collections.abc import Mapping

from django.db import transaction
from django.db.models import Q
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import (
    api_view, authentication_classes, parser_classes, permission_classes,
)
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from security.master_visibility import assigned_warehouse_rows, deny_scope, keeper_limited
from security.operation_registry import OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC


class StrictInput(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data, Mapping):
            raise serializers.ValidationError({"non_field_errors": ["Expected a JSON object."]})
        errors = {}
        for key, value in data.items():
            field = self.fields.get(key)
            if field is None:
                errors[key] = ["Unknown or read-only field."]
            elif isinstance(field, serializers.BooleanField):
                if type(value) is not bool:
                    errors[key] = ["Expected a JSON boolean."]
            elif not isinstance(value, str):
                errors[key] = ["Expected a JSON string."]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class IdentityInput(StrictInput):
    name = serializers.CharField(max_length=200)
    name_fa = serializers.CharField(max_length=200, required=False, allow_blank=True)


class IdentityPatch(IdentityInput):
    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("At least one editable field is required.")
        return attrs


class ActiveInput(StrictInput):
    is_active = serializers.BooleanField()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class BoundedPageQuery(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, max_value=100000, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=100, default=50)

    def to_internal_value(self, data):
        if set(data) - set(self.fields) or any(len(data.getlist(key)) != 1 for key in data):
            raise serializers.ValidationError({"non_field_errors": ["Unknown or repeated query parameter."]})
        return super().to_internal_value(data)


class BoundedSearchQuery(BoundedPageQuery):
    q = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")


def bounded_page(rows, params):
    page, size = params["page"], params["page_size"]
    start = (page - 1) * size
    return {"page": page, "page_size": size, "count": rows.count(), "results": list(rows[start:start + size])}


class CatalogQuery(BoundedSearchQuery):
    active = serializers.ChoiceField(choices=("true", "false"), required=False)


class IdentityOutput(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    name_fa = serializers.CharField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)


def identity_views(*, resource, target_kind, model, create, update, set_active, validation_error,
                   domain="catalog", warehouse_scoped=False, detail_projection=None):
    """Build distinct fixed registry operations over canonical identity services."""
    def spec(action, permission, *, object_bound=False):
        target = dict(target_kind=target_kind, target_source=TARGET_URL_KWARG,
                      target_kwarg="pk") if object_bound else {}
        return OperationSpec(
            operation_id=f"{domain}.{resource}.{action}",
            permission_key=f"{domain}.{resource}.{permission}",
            binding_kind="OBJECT" if object_bound else "COLLECTION", **target,
        )

    def get_row(request, pk, *, lock=False):
        qs = model.objects.select_for_update() if lock else model.objects.all()
        if warehouse_scoped and keeper_limited(request.user):
            if lock:
                deny_scope(request, "KEEPER_WAREHOUSE_MUTATION_RESTRICTED")
            qs = assigned_warehouse_rows(qs, request.user)
        row = qs.filter(pk=pk).first()
        if row is None:
            if warehouse_scoped:
                deny_scope(request, "WAREHOUSE_SCOPE_DENIED")
            raise PermissionDenied("You do not have permission to perform this operation.")
        return row

    def domain_error(exc):
        return Response({"error": {"code": "http_400", "message": str(exc)}},
                        status=status.HTTP_400_BAD_REQUEST)

    @erp_operations(GET=spec("collection.list", "view"), POST=spec("collection.create", "create"))
    @api_view(["GET", "HEAD", "POST"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def collection(request):
        if request.method in {"GET", "HEAD"}:
            query = CatalogQuery(data=request.query_params)
            query.is_valid(raise_exception=True)
            params = query.validated_data
            rows = model.objects.all().order_by("name", "id")
            limited = warehouse_scoped and keeper_limited(request.user)
            if limited:
                rows = assigned_warehouse_rows(rows, request.user)
            if params["q"]:
                rows = rows.filter(Q(name__icontains=params["q"]) | Q(name_fa__icontains=params["q"]))
            if "active" in params:
                rows = rows.filter(is_active=params["active"] == "true")
            size = params["page_size"]
            offset = (params["page"] - 1) * size
            count = rows.count()
            page = rows.values("id", "name", "name_fa", "is_active")[offset:offset + size]
            return Response({
                "count": count, "page": params["page"], "page_size": size,
                "can_create": not limited and HasErpOperation.allows_projection_for_operation(
                    request, f"{domain}.{resource}.collection.create",
                ),
                "results": IdentityOutput(page, many=True).data,
            })
        if warehouse_scoped and keeper_limited(request.user):
            deny_scope(request, "KEEPER_WAREHOUSE_MUTATION_RESTRICTED")
        serializer = IdentityInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            row = create(user=request.user, **serializer.validated_data)
        except validation_error as exc:
            return domain_error(exc)
        return Response({"id": row.pk}, status=status.HTTP_201_CREATED)

    @erp_operations(GET=spec("object.retrieve", "view", object_bound=True),
                    PATCH=spec("object.edit", "edit", object_bound=True))
    @api_view(["GET", "HEAD", "PATCH"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def detail(request, pk):
        if request.method in {"GET", "HEAD"}:
            row = get_row(request, pk)
            limited = warehouse_scoped and keeper_limited(request.user)
            data = IdentityOutput(row).data
            data["can_edit"] = not limited and HasErpOperation.allows_additional_method(request, "PATCH")
            data["can_set_active"] = not limited and HasErpOperation.allows_projection_for_operation(
                request, f"{domain}.{resource}.object.set_active",
            )
            if detail_projection is not None:
                data.update(detail_projection(request, row))
            return Response(data)
        if warehouse_scoped and keeper_limited(request.user):
            deny_scope(request, "KEEPER_WAREHOUSE_MUTATION_RESTRICTED")
        serializer = IdentityPatch(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                row = update(get_row(request, pk, lock=True), user=request.user, **serializer.validated_data)
        except validation_error as exc:
            return domain_error(exc)
        return Response({"id": row.pk})

    @erp_operations(POST=spec("object.set_active", "deactivate", object_bound=True))
    @api_view(["POST"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([JSONParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def active(request, pk):
        if warehouse_scoped and keeper_limited(request.user):
            deny_scope(request, "KEEPER_WAREHOUSE_MUTATION_RESTRICTED")
        serializer = ActiveInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                row = set_active(get_row(request, pk, lock=True), user=request.user, **serializer.validated_data)
        except validation_error as exc:
            return domain_error(exc)
        return Response({"id": row.pk})

    return collection, detail, active
