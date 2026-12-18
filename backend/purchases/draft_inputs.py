from django.db.models import Q
from rest_framework import serializers

from core.draft_inputs import MAX_DRAFT_LINES, DraftDocumentInput, DraftLineInput
from .models import PurchaseDeliveryMode, PurchaseStatus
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
    lines = PurchaseDraftLine(many=True, allow_empty=False, max_length=MAX_DRAFT_LINES)


class PurchaseDraftPatch(PurchaseDraftInput):
    correction_version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False,
                                                max_length=64, required=False)

    def validate(self, attrs):
        if not attrs.keys() - {"correction_version"}:
            raise serializers.ValidationError("At least one editable field is required.")
        return attrs


def edit_purchase_draft(purchase, **changes):
    if "currency" in changes and changes["currency"] != purchase.currency.code:
        # A changed currency needs its own rate snapshot. Base-currency defaults
        # and foreign-currency validation remain in the Purchase service.
        changes.setdefault("rate", None)
        changes.setdefault("rate_date", None)
    return update_purchase(purchase, **changes)


def purchase_draft_edit_fields(purchase, *, include_posted_transit=False):
    is_posted_transit = purchase.status == PurchaseStatus.POSTED and purchase.delivery_mode == PurchaseDeliveryMode.IN_TRANSIT
    if not (include_posted_transit and is_posted_transit) and purchase.lines.filter(
        Q(transit_lot__isnull=False) | Q(landed_cost_allocations__isnull=False),
    ).exists():
        return None
    lines = list(purchase.lines.values(
        "product_id", "quantity", "unit_price", "measured_weight_kg",
    )[:MAX_DRAFT_LINES + 1])
    if len(lines) > MAX_DRAFT_LINES:
        return None
    return {
        "supplier": purchase.supplier_id,
        "purchase_date": purchase.purchase_date.isoformat(),
        "warehouse": purchase.warehouse_id,
        "currency": purchase.currency.code,
        "rate": str(purchase.exchange_rate),
        "rate_date": purchase.rate_date.isoformat(),
        "delivery_mode": purchase.delivery_mode,
        "description": purchase.description,
        "discount": str(purchase.discount),
        "freight": str(purchase.freight),
        "lines": [{
            "product": line["product_id"], "quantity": line["quantity"],
            "unit_price": str(line["unit_price"]),
            "measured_weight_kg": str(line["measured_weight_kg"]) if line["measured_weight_kg"] is not None else None,
        } for line in lines],
    }


def purchase_review_fields(purchase):
    return purchase_draft_edit_fields(purchase, include_posted_transit=True)
