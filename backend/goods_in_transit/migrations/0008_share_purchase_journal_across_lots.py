from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("goods_in_transit", "0007_transit_loss_valuation_reversal")]

    operations = [
        migrations.AlterField(
            model_name="goodsintransitlot",
            name="journal_entry",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="goods_in_transit_lots",
                to="accounting.journalentry",
            ),
        ),
    ]
