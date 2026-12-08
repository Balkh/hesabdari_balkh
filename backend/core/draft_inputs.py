"""Exact JSON inputs shared by commercial draft endpoints."""
import re

from rest_framework import serializers

MAX_DRAFT_LINES = 100
INVOICE_MATCHED = "MATCHED"


class DraftInput(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data, dict):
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
            elif isinstance(field, serializers.BooleanField):
                if type(value) is not bool:
                    errors[key] = ["Expected a JSON boolean."]
            elif isinstance(field, serializers.ListSerializer):
                if not isinstance(value, list):
                    errors[key] = ["Expected a JSON array."]
            elif isinstance(field, serializers.DictField):
                if not isinstance(value, dict):
                    errors[key] = ["Expected a JSON object."]
            elif not isinstance(value, str):
                errors[key] = ["Expected a JSON string."]
            elif isinstance(field, serializers.DecimalField) and (
                len(value) > 32 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value)
            ):
                errors[key] = ["Expected a bounded decimal string."]
            elif isinstance(field, serializers.DateField) and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                errors[key] = ["Expected an ISO Gregorian date."]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class SubmissionInput(DraftInput):
    version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False, max_length=64)


class ReviewAssignmentInput(SubmissionInput):
    reviewer_username = serializers.CharField(max_length=150)
    previous_assignment_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, allow_null=True)
    reason = serializers.CharField(max_length=500)


class ReviewReturnInput(SubmissionInput):
    assignment_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    reason = serializers.CharField(max_length=500)


class CommercialApprovalInput(SubmissionInput):
    invoice_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    invoice_check = serializers.ChoiceField(choices=[INVOICE_MATCHED])


class ApprovalRevocationInput(SubmissionInput):
    approval_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    reason = serializers.CharField(max_length=500)


class DraftDocumentInput(DraftInput):
    currency = serializers.CharField(min_length=3, max_length=3)
    rate = serializers.DecimalField(max_digits=20, decimal_places=4, required=False, allow_null=True)
    rate_date = serializers.DateField(required=False, allow_null=True)


class DraftLineInput(DraftInput):
    product = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    unit_price = serializers.DecimalField(max_digits=20, decimal_places=4)
