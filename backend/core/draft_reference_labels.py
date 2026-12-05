"""Resolve only the reference identities visible to the current editor."""
from parties.models import Party
from products.models import Product
from security.permissions import HasErpOperation
from uom.models import UnitOfMeasure
from warehouses.models import Warehouse


def draft_reference_labels(request, fields):
    labels = {}
    lines = fields.get("lines", ())
    references = (
        ("supplier", Party.objects.filter(is_supplier=True), [fields.get("supplier")], "parties.party.collection.list"),
        ("customer", Party.objects.filter(is_customer=True), [fields.get("customer")], "parties.party.collection.list"),
        ("warehouse", Warehouse.objects.all(), [fields.get("warehouse")], "warehouses.warehouse.collection.list"),
        ("product", Product.objects.all(), [line.get("product") for line in lines], "products.product.collection.list"),
        ("unit", UnitOfMeasure.objects.all(), [line.get("unit") for line in lines], "catalog.uom.collection.list"),
    )
    for kind, rows, ids, operation in references:
        ids = {value for value in ids if type(value) is int and 0 < value <= 2**63 - 1}
        if not ids or not HasErpOperation.allows_projection_for_operation(request, operation):
            continue
        identity = ("id", "name", "name_fa", "code") if kind == "product" else ("id", "name", "name_fa")
        for row in rows.filter(pk__in=ids).values(*identity):
            value = str(row.pop("id"))
            labels[f"{kind}:{value}"] = {"value": value, **row}
    return labels
