"""Product transport, using existing identity/reference services only."""
from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.catalog_api import ActiveInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_PRODUCT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC
from .models import Product
from .serializers import ProductInput, ProductPatch, ProductQuery, ProductMinimum, ProductSummary, ProductDetail
from .services import ProductValidationError, create_product, update_product, set_product_active


def spec(action, permission, *, object_bound=False):
    target = dict(target_kind=BINDING_TARGET_PRODUCT, target_source=TARGET_URL_KWARG,
                  target_kwarg="pk") if object_bound else {}
    return OperationSpec(operation_id=f"products.product.{action}",
                         permission_key=f"products.product.{permission}",
                         binding_kind="OBJECT" if object_bound else "COLLECTION", **target)


def row_for(pk, *, lock=False, reference_labels=()):
    qs = Product.objects.select_for_update() if lock else Product.objects.all()
    if reference_labels:
        qs = qs.select_related(*reference_labels)
    row = qs.filter(pk=pk).first()
    if row is None:
        raise PermissionDenied("You do not have permission to perform this operation.")
    return row


def domain_error(exc):
    return Response({"error": {"code": "http_400", "message": str(exc)}}, status=400)


def conflict():
    return Response({"error": {"code": "http_409", "message": "Product update conflicted with a stored constraint."}}, status=409)


def permitted_reference_labels(request):
    labels = []
    if HasErpOperation.allows_projection_for_operation(request, "catalog.category.collection.list"):
        labels.append("category")
    if HasErpOperation.allows_projection_for_operation(request, "catalog.uom.collection.list"):
        labels.extend(("primary_uom", "secondary_uom"))
    return labels


@erp_operations(GET=spec("collection.list", "view"), POST=spec("collection.create", "create"))
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def product_collection(request):
    limited = keeper_limited(request.user)
    if request.method in {"GET", "HEAD"}:
        query = ProductQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        if limited and "active" in params:
            raise ValidationError({"active": ["Filter unavailable for this view."]})
        rows = Product.objects.all().order_by("code", "id")
        if params["q"]:
            rows = rows.filter(Q(code__icontains=params["q"]) | Q(name__icontains=params["q"]) |
                               Q(name_fa__icontains=params["q"]))
        if "active" in params:
            rows = rows.filter(is_active=params["active"] == "true")
        size = params["page_size"]
        offset = (params["page"] - 1) * size
        count = rows.count()
        fields = ("id", "code", "name", "name_fa", "primary_uom_id", "secondary_uom_id")
        serializer = ProductMinimum if limited else ProductSummary
        labels = []
        if not limited:
            fields += ("category_id", "is_active")
            labels = permitted_reference_labels(request)
            if labels:
                rows = rows.select_related(*labels)
                fields += tuple(f"{label}__{name}" for label in labels for name in ("name", "name_fa"))
        data = serializer(
            rows.only(*fields)[offset:offset + size], many=True, context={"reference_labels": labels},
        )
        return Response({
            "count": count, "page": params["page"], "page_size": size,
            "can_filter_active": not limited,
            "can_create": not limited and HasErpOperation.allows_projection_for_operation(
                request, "products.product.collection.create",
            ),
            "results": data.data,
        })
    if limited:
        deny_scope(request, "KEEPER_PRODUCT_MUTATION_RESTRICTED")
    serializer = ProductInput(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            row = create_product(user=request.user, **serializer.validated_data)
    except ProductValidationError as exc:
        return domain_error(exc)
    except IntegrityError:
        return conflict()
    return Response({"id": row.pk}, status=status.HTTP_201_CREATED)


@erp_operations(GET=spec("object.retrieve", "view", object_bound=True),
                PATCH=spec("object.edit", "edit", object_bound=True))
@api_view(["GET", "HEAD", "PATCH"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def product_detail(request, pk):
    limited = keeper_limited(request.user)
    if request.method in {"GET", "HEAD"}:
        if limited:
            return Response(ProductMinimum(row_for(pk)).data)
        labels = permitted_reference_labels(request)
        serializer = ProductDetail if HasErpOperation.allows_additional_method(request, "PATCH") else ProductSummary
        row = row_for(pk, reference_labels=labels)
        data = serializer(row, context={"reference_labels": labels}).data
        data["can_set_active"] = HasErpOperation.allows_projection_for_operation(request, "products.product.object.set_active")
        return Response(data)
    if limited:
        deny_scope(request, "KEEPER_PRODUCT_MUTATION_RESTRICTED")
    serializer = ProductPatch(data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            row = update_product(row_for(pk, lock=True), user=request.user, **serializer.validated_data)
    except ProductValidationError as exc:
        return domain_error(exc)
    except IntegrityError:
        return conflict()
    return Response({"id": row.pk})


@erp_operations(POST=spec("object.set_active", "deactivate", object_bound=True))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def product_active(request, pk):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_PRODUCT_MUTATION_RESTRICTED")
    serializer = ActiveInput(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            row = set_product_active(row_for(pk, lock=True), user=request.user, **serializer.validated_data)
    except ProductValidationError as exc:
        return domain_error(exc)
    return Response({"id": row.pk})
