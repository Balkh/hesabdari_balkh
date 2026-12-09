import re

from django.db import migrations, models


NUMBER_SOURCES = (
    ("JE", "accounting", "JournalEntry", "number"),
    ("PI", "purchases", "Purchase", "document_number"),
    ("PRTN", "purchases", "PurchaseReturn", "document_number"),
    ("SRF", "purchases", "SupplierRefund", "document_number"),
    ("SI", "sales", "Sale", "document_number"),
    ("SR", "sales", "SalesReturn", "document_number"),
    ("RF", "sales", "Refund", "document_number"),
    ("SRV", "sales", "SalesReturnReversal", "document_number"),
    ("PMT", "payments", "Payment", "document_number"),
    ("SADV", "supplier_advances", "SupplierAdvance", "document_number"),
)


def seed_historical_series(apps, schema_editor):
    alias = schema_editor.connection.alias
    sequences = apps.get_model("documents", "NumberSequence").objects.using(alias)
    for kind, app_label, model_name, field in NUMBER_SOURCES:
        pattern = re.compile(rf"{kind}-([0-9]{{1,4}})-([0-9]{{5,10}})")
        numbers = apps.get_model(app_label, model_name).objects.using(alias).filter(
            **{f"{field}__startswith": f"{kind}-"},
        ).order_by().values_list(field, flat=True)
        high_watermarks = {}
        for number in numbers.iterator():
            parsed = pattern.fullmatch(number)
            if parsed is None:
                continue
            year, value = map(int, parsed.groups())
            if 0 < year and 0 < value < 2**31 - 1:
                high_watermarks[year] = max(value + 1, high_watermarks.get(year, 1))
        for year, next_value in high_watermarks.items():
            sequence, created = sequences.get_or_create(
                document_type=kind, jalali_year=year, defaults={"next_value": next_value},
            )
            if not created and sequence.next_value < next_value:
                sequences.filter(pk=sequence.pk).update(next_value=next_value)


def restore_single_series(apps, schema_editor):
    sequences = apps.get_model("documents", "NumberSequence").objects.using(schema_editor.connection.alias)
    # The previous schema can represent only one year per type.
    for kind in set(sequences.values_list("document_type", flat=True)):
        rows = sequences.filter(document_type=kind)
        retain = rows.order_by("-jalali_year").values_list("pk", flat=True).first()
        rows.exclude(pk=retain).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0001_initial"),
        ("accounting", "0001_initial"),
        ("payments", "0001_initial"),
        ("purchases", "0003_supplier_refund_settlement"),
        ("sales", "0004_phase11_sales_return_reversal"),
        ("supplier_advances", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="numbersequence",
            name="document_type",
            field=models.CharField(max_length=12),
        ),
        migrations.AddConstraint(
            model_name="numbersequence",
            constraint=models.UniqueConstraint(
                fields=("document_type", "jalali_year"), name="document_sequence_type_year",
            ),
        ),
        migrations.RunPython(seed_historical_series, restore_single_series),
    ]
