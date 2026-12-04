"""Shared bounded searches for the commercial document registers."""
import re

from django.db.models import F, Q
from rest_framework import serializers
from rest_framework.response import Response

from core.catalog_api import BoundedSearchQuery
from core.dates import jalali_to_gregorian
from security.master_visibility import deny_scope
from security.permissions import HasErpOperation

REGISTER_FIELDS = ("id", "document_number", "document_date", "status", "currency_code")
DATE_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class JalaliDateField(serializers.Field):
    def to_internal_value(self, data):
        value = data.strip().translate(DATE_DIGITS)
        if not re.fullmatch(r"[0-9]{4}([/-])[0-9]{2}\1[0-9]{2}", value):
            raise serializers.ValidationError("Enter a Jalali date in YYYY/MM/DD format.")
        try:
            return jalali_to_gregorian(value)
        except (ValueError, OverflowError):
            raise serializers.ValidationError("Enter a valid Jalali date.") from None


class DocumentRegisterQuery(BoundedSearchQuery):
    jalali_from = JalaliDateField(required=False)
    jalali_to = JalaliDateField(required=False)
    counterparty = serializers.CharField(max_length=200, required=False)

    def validate(self, attrs):
        if "jalali_from" in attrs and "jalali_to" in attrs and attrs["jalali_from"] > attrs["jalali_to"]:
            raise serializers.ValidationError({"jalali_to": "End date must be on or after the start date."})
        return attrs


def document_register_page(request, rows, *, date_field, party_field, order, extra_fields=()):
    query = DocumentRegisterQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    can_search_party = HasErpOperation.allows_projection_for_operation(request, "parties.party.collection.list")
    if params.get("counterparty"):
        if not can_search_party:
            deny_scope(request, "DOCUMENT_COUNTERPARTY_SEARCH_DENIED")
        term = params["counterparty"]
        rows = rows.filter(Q(**{f"{party_field}__name__icontains": term}) | Q(**{f"{party_field}__name_fa__icontains": term}))
    if params["q"]:
        rows = rows.filter(document_number__icontains=params["q"])
    if "jalali_from" in params:
        rows = rows.filter(**{f"{date_field}__gte": params["jalali_from"]})
    if "jalali_to" in params:
        rows = rows.filter(**{f"{date_field}__lte": params["jalali_to"]})

    page, size = params["page"], params["page_size"]
    offset = (page - 1) * size
    results = rows.order_by(*order).annotate(document_date=F(date_field), currency_code=F("currency__code")).values(
        *REGISTER_FIELDS, *extra_fields,
    )[offset:offset + size]
    return Response({"count": rows.count(), "page": page, "page_size": size, "results": list(results),
                     "can_search_counterparty": can_search_party})
