"""Strict JSON transport; Decimal arithmetic remains in product services."""
from collections.abc import Mapping
import re
from rest_framework import serializers
from core.catalog_api import CatalogQuery


class ProductInput(serializers.Serializer):
    code = serializers.CharField(max_length=30)
    name = serializers.CharField(max_length=200)
    name_fa = serializers.CharField(max_length=200)
    category = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    primary_uom = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    secondary_uom = serializers.IntegerField(min_value=1, max_value=9223372036854775807, allow_null=True, required=False)
    conversion_factor = serializers.DecimalField(max_digits=20, decimal_places=4, required=False)
    barcode = serializers.CharField(max_length=100, required=False, allow_blank=True)
    brand = serializers.CharField(max_length=200, required=False, allow_blank=True)
    ref_purchase_price = serializers.DecimalField(max_digits=20, decimal_places=4, required=False, allow_null=True)
    ref_sales_price = serializers.DecimalField(max_digits=20, decimal_places=4, required=False, allow_null=True)
    min_stock = serializers.DecimalField(max_digits=20, decimal_places=3, required=False)
    max_stock = serializers.DecimalField(max_digits=20, decimal_places=3, required=False, allow_null=True)
    reorder_point = serializers.DecimalField(max_digits=20, decimal_places=3, required=False, allow_null=True)
    description = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def to_internal_value(self, data):
        if not isinstance(data, Mapping):
            raise serializers.ValidationError({"non_field_errors": ["Expected a JSON object."]})
        errors = {}
        for key, value in data.items():
            field = self.fields.get(key)
            if field is None:
                errors[key] = ["Unknown or read-only field."]
            elif value is None and field.allow_null:
                continue
            elif isinstance(field, serializers.IntegerField):
                if type(value) is not int:
                    errors[key] = ["Expected a JSON integer."]
            elif isinstance(field, serializers.DecimalField):
                if not isinstance(value, str) or len(value) > 32 or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
                    errors[key] = ["Expected a bounded decimal string."]
            elif not isinstance(value, str):
                errors[key] = ["Expected a JSON string."]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class ProductPatch(ProductInput):
    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("At least one editable field is required.")
        return attrs


class ProductQuery(CatalogQuery):
    pass


class ProductMinimum(serializers.Serializer):
    id = serializers.IntegerField()
    code = serializers.CharField()
    name = serializers.CharField()
    name_fa = serializers.CharField()
    primary_uom_id = serializers.IntegerField()
    secondary_uom_id = serializers.IntegerField(allow_null=True)


class ProductReferenceLabel(serializers.Serializer):
    name = serializers.CharField()
    name_fa = serializers.CharField()


class ProductSummary(ProductMinimum):
    is_active = serializers.BooleanField()
    category_id = serializers.IntegerField()

    def get_fields(self):
        fields = super().get_fields()
        for reference in self.context.get("reference_labels", ()):
            fields[f"{reference}_label"] = ProductReferenceLabel(source=reference, allow_null=True)
        return fields


class ProductDetail(ProductSummary):
    barcode = serializers.CharField()
    brand = serializers.CharField()
    description = serializers.CharField()
    conversion_factor = serializers.DecimalField(max_digits=20, decimal_places=4, coerce_to_string=True)
    ref_purchase_price = serializers.DecimalField(max_digits=20, decimal_places=4, allow_null=True, coerce_to_string=True)
    ref_sales_price = serializers.DecimalField(max_digits=20, decimal_places=4, allow_null=True, coerce_to_string=True)
    min_stock = serializers.DecimalField(max_digits=20, decimal_places=3, coerce_to_string=True)
    max_stock = serializers.DecimalField(max_digits=20, decimal_places=3, allow_null=True, coerce_to_string=True)
    reorder_point = serializers.DecimalField(max_digits=20, decimal_places=3, allow_null=True, coerce_to_string=True)
