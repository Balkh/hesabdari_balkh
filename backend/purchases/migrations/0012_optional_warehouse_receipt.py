import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def protect_receipts_on_reverse(apps, schema_editor):
    evidence = apps.get_model("purchases", "PurchaseEvidence")
    if evidence.objects.using(schema_editor.connection.alias).exclude(kind="INVOICE").exists():
        raise IrreversibleError("The earlier purchase evidence schema cannot preserve warehouse receipts.")


class Migration(migrations.Migration):

    dependencies = [
        ("purchases", "0011_submitted_purchase_invoice"),
    ]

    operations = [
        migrations.RenameModel("PurchaseInvoice", "PurchaseEvidence"),
        migrations.AlterField(
            model_name="purchaseevidence", name="purchase",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                    related_name="evidence_files", to="purchases.purchase"),
        ),
        migrations.AddField(
            model_name="purchaseevidence", name="kind",
            field=models.CharField(choices=[("INVOICE", "Supplier invoice"), ("WAREHOUSE_RECEIPT", "Warehouse receipt")],
                                   default="INVOICE", max_length=17),
            preserve_default=False,
        ),
        migrations.RemoveConstraint("purchaseevidence", "purchase_invoice_unique_file"),
        migrations.RemoveConstraint("purchaseevidence", "purchase_invoice_bounded_file"),
        migrations.AddConstraint(
            model_name="purchaseevidence",
            constraint=models.UniqueConstraint(fields=("purchase", "version", "kind", "sha256"),
                                               name="purchase_evidence_unique_file"),
        ),
        migrations.AddConstraint(
            model_name="purchaseevidence",
            constraint=models.CheckConstraint(condition=models.Q(kind__in=["INVOICE", "WAREHOUSE_RECEIPT"]),
                                              name="purchase_evidence_known_kind"),
        ),
        migrations.AddConstraint(
            model_name="purchaseevidence",
            constraint=models.CheckConstraint(condition=models.Q(size_bytes__range=(1, 5242880)),
                                              name="purchase_evidence_bounded_file"),
        ),
        migrations.RunPython(migrations.RunPython.noop, protect_receipts_on_reverse),
    ]
