from rest_framework import serializers

from core.draft_inputs import DraftDocumentInput, DraftLineInput
from .models import PaymentMode, SalesChannel


class SaleDraftLine(DraftLineInput):
    unit = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    discount = serializers.DecimalField(max_digits=20, decimal_places=2, required=False)


class SaleDraftInput(DraftDocumentInput):
    customer = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    sale_date = serializers.DateField()
    channel = serializers.ChoiceField(choices=SalesChannel.values)
    payment_mode = serializers.ChoiceField(choices=PaymentMode.values)
    lines = SaleDraftLine(many=True, allow_empty=False, max_length=100)
