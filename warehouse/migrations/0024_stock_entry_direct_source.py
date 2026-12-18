from django.db import migrations, models
import django.db.models.deletion
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0023_direct_goods_receipts"),
    ]

    operations = [
        migrations.AlterField(
            model_name="stockentry",
            name="receipt_line",
            field=models.OneToOneField(
                to="warehouse.goodsreceiptline", on_delete=django.db.models.deletion.PROTECT,
                related_name="stock_entry", null=True, blank=True,
            ),
        ),
        migrations.AddField(
            model_name="stockentry",
            name="direct_line",
            field=models.OneToOneField(
                to="warehouse.directgoodsreceiptline",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="stock_entry", null=True, blank=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="stockentry",
            constraint=models.CheckConstraint(
                condition=(Q(receipt_line__isnull=False, direct_line__isnull=True)
                           | Q(receipt_line__isnull=True, direct_line__isnull=False)),
                name="wh_stock_exactly_one_receipt_origin",
            ),
        ),
    ]
