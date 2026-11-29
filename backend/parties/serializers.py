"""Strict transport validation; Party business invariants stay in services."""
from collections.abc import Mapping

from rest_framework import serializers


class PartyCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    name_fa = serializers.CharField(max_length=200, required=False, allow_blank=True)
    is_customer = serializers.BooleanField(default=False)
    is_supplier = serializers.BooleanField(default=False)
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True)
    address = serializers.CharField(max_length=500, required=False, allow_blank=True)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def to_internal_value(self, data):
        if not isinstance(data, Mapping):
            raise serializers.ValidationError("Expected a JSON object.")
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
