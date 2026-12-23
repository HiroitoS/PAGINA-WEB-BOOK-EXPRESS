from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0024_stock_entry_direct_source"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.AlterField(
            model_name="directgoodsreceipt", name="status",
            field=models.CharField(
                max_length=12, default="draft",
                choices=[
                    ("draft", "Borrador"), ("submitted", "En revisión"),
                    ("validated", "Validada"), ("cancelled", "Anulada"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="directgoodsreceipt", name="validated_by",
            field=models.ForeignKey(
                to=settings.AUTH_USER_MODEL, null=True, blank=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="warehouse_direct_receipts_validated",
            ),
        ),
        migrations.AddField(
            model_name="directgoodsreceipt", name="validated_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
    ]
