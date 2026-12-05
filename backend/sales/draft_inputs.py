from rest_framework import serializers

from core.draft_inputs import MAX_DRAFT_LINES, DraftDocumentInput, DraftInput, DraftLineInput
from .models import PaymentMode, SalesChannel
from .services import can_edit_ordinary_sale_draft

class SaleDraftLine(DraftLineInput):
    unit = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    discount = serializers.DecimalField(max_digits=20, decimal_places=2, required=False)


class SaleDraftInput(DraftDocumentInput):
    customer = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    sale_date = serializers.DateField()
    channel = serializers.ChoiceField(choices=SalesChannel.values)
    payment_mode = serializers.ChoiceField(choices=PaymentMode.values)
    lines = SaleDraftLine(many=True, allow_empty=False, max_length=MAX_DRAFT_LINES)


class RetainedSaleDraftLine(SaleDraftLine):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)


class RemovedSaleDraftLine(DraftInput):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class SaleDraftPatch(SaleDraftInput):
    lines = RetainedSaleDraftLine(many=True, allow_empty=False, max_length=MAX_DRAFT_LINES)
    removed_lines = RemovedSaleDraftLine(many=True, required=False, max_length=MAX_DRAFT_LINES)
    correction_version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False,
                                                max_length=64, required=False)

    def validate(self, attrs):
        if not attrs.keys() - {"correction_version"}:
            raise serializers.ValidationError("At least one editable field is required.")
        required = {"product", "unit", "quantity", "unit_price"}
        if any(required.difference(line) for line in attrs.get("lines", ())):
            raise serializers.ValidationError({"lines": ["Every line requires product, unit, quantity and price."]})
        if any("id" not in line for line in attrs.get("removed_lines", ())):
            raise serializers.ValidationError({"removed_lines": ["Every removed line requires an ID."]})
        return attrs


def sale_draft_edit_fields(sale):
    if not can_edit_ordinary_sale_draft(sale):
        return None
    return sale_commercial_fields(sale)


def sale_commercial_fields(sale):
    lines = list(sale.lines.values(
        "id", "product_id", "unit_id", "quantity", "unit_price", "discount",
    )[:MAX_DRAFT_LINES + 1])
    if len(lines) > MAX_DRAFT_LINES:
        return None
    return {
        "customer": sale.customer_id,
        "sale_date": sale.sale_date.isoformat(),
        "currency": sale.currency.code,
        "rate": str(sale.exchange_rate) if sale.exchange_rate is not None else None,
        "rate_date": sale.rate_date.isoformat() if sale.rate_date is not None else None,
        "channel": sale.channel,
        "payment_mode": sale.payment_mode,
        "lines": [{
            "id": line["id"], "product": line["product_id"], "unit": line["unit_id"],
            "quantity": line["quantity"], "unit_price": str(line["unit_price"]),
            "discount": str(line["discount"]),
        } for line in lines],
    }
