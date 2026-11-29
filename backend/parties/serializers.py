"""Strict transport validation; Party business invariants stay in services."""
from collections.abc import Mapping

from rest_framework import serializers


class StrictPartyInputSerializer(serializers.Serializer):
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


class PartyCreateSerializer(StrictPartyInputSerializer):
    name = serializers.CharField(max_length=200)
    name_fa = serializers.CharField(max_length=200, required=False, allow_blank=True)
    is_customer = serializers.BooleanField(default=False)
    is_supplier = serializers.BooleanField(default=False)
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True)
    address = serializers.CharField(max_length=500, required=False, allow_blank=True)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True)


class PartyUpdateSerializer(PartyCreateSerializer):
    """PATCH only: absence is not a default, and active status is separate."""
    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("At least one editable field is required.")
        return attrs


class PartyActiveSerializer(StrictPartyInputSerializer):
    is_active = serializers.BooleanField()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class PartyListQuerySerializer(serializers.Serializer):
    q = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    role = serializers.ChoiceField(choices=("customer", "supplier", "both"), required=False)
    active = serializers.ChoiceField(choices=("true", "false"), required=False)
    page = serializers.IntegerField(min_value=1, max_value=100000, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=100, default=50)

    def to_internal_value(self, data):
        if set(data) - set(self.fields) or any(len(data.getlist(key)) != 1 for key in data):
            raise serializers.ValidationError({"non_field_errors": ["Unknown or repeated query parameter."]})
        return super().to_internal_value(data)


class PartySummarySerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    name_fa = serializers.CharField(read_only=True)
    is_customer = serializers.BooleanField(read_only=True)
    is_supplier = serializers.BooleanField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)


class PartyDetailSerializer(PartySummarySerializer):
    phone = serializers.CharField(read_only=True)
    address = serializers.CharField(read_only=True)
    note = serializers.CharField(read_only=True)
