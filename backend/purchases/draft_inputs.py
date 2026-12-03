from rest_framework import serializers

from core.draft_inputs import DraftDocumentInput, DraftLineInput
from .models import PurchaseDeliveryMode
from .services import update_purchase


class PurchaseDraftLine(DraftLineInput):
    measured_weight_kg = serializers.DecimalField(
        max_digits=20, decimal_places=4, required=False, allow_null=True,
    )


class PurchaseDraftInput(DraftDocumentInput):
    supplier = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    purchase_date = serializers.DateField()
    warehouse = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    delivery_mode = serializers.ChoiceField(choices=PurchaseDeliveryMode.values, required=False)
    description = serializers.CharField(max_length=500, allow_blank=True, required=False)
    discount = serializers.DecimalField(max_digits=20, decimal_places=2, required=False)
    freight = serializers.DecimalField(max_digits=20, decimal_places=2, required=False)
    lines = PurchaseDraftLine(many=True, allow_empty=False, max_length=100)


class PurchaseDraftPatch(PurchaseDraftInput):
    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("At least one editable field is required.")
        return attrs


def edit_purchase_draft(purchase, **changes):
    if "currency" in changes and changes["currency"] != purchase.currency.code:
        # A changed currency needs its own rate snapshot. Base-currency defaults
        # and foreign-currency validation remain in the Purchase service.
        changes.setdefault("rate", None)
        changes.setdefault("rate_date", None)
    return update_purchase(purchase, **changes)
