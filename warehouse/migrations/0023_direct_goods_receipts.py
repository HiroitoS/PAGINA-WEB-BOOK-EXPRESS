from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
from django.db.models.functions import Trim, Upper
from django.db.models import F, Q
import django.core.validators


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0022_distribution_arrival_incidents"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="DirectGoodsReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Fecha de creación")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Fecha de actualización")),
                ("guide_number", models.CharField(max_length=100)),
                ("guide_date", models.DateField()),
                ("received_on", models.DateField()),
                ("status", models.CharField(
                    choices=[("draft", "Borrador"), ("submitted", "En revisión"), ("cancelled", "Anulada")],
                    default="draft", max_length=12)),
                ("notes", models.TextField(blank=True)),
                ("created_by", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="warehouse_direct_receipts_created", to=settings.AUTH_USER_MODEL)),
                ("provider", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="warehouse_direct_receipts", to="catalog.provider")),
            ],
            options={"ordering": ["-created_at", "-pk"]},
        ),
        migrations.CreateModel(
            name="DirectGoodsReceiptLine",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Fecha de creación")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Fecha de actualización")),
                ("quantity_documented", models.PositiveIntegerField()),
                ("quantity_physical", models.PositiveIntegerField()),
                ("quantity_accepted", models.PositiveIntegerField()),
                ("quantity_observed", models.PositiveIntegerField(default=0)),
                ("unit_cost_reference", models.DecimalField(
                    blank=True, decimal_places=2, max_digits=12, null=True)),
                ("notes", models.CharField(blank=True, max_length=500)),
                ("location", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="direct_receipt_lines", to="warehouse.warehouselocation")),
                ("product", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="direct_receipt_lines", to="catalog.product")),
                ("receipt", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="lines", to="warehouse.directgoodsreceipt")),
            ],
        ),
        migrations.CreateModel(
            name="DirectReceiptSchoolAllocation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Fecha de creación")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Fecha de actualización")),
                ("quantity", models.PositiveIntegerField(validators=[
                    django.core.validators.MinValueValidator(1)])),
                ("unit_cost_reference", models.DecimalField(
                    max_digits=12, decimal_places=2, null=True, blank=True)),
                ("line", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="school_allocations", to="warehouse.directgoodsreceiptline")),
                ("school", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="direct_warehouse_allocations", to="crm.school")),
            ],
        ),
        migrations.AddConstraint(
            model_name="directgoodsreceipt",
            constraint=models.UniqueConstraint(
                Upper(Trim("guide_number")), "provider",
                condition=~Q(status="cancelled"),
                name="wh_direct_guide_provider_unique")),
        migrations.AddConstraint(
            model_name="directgoodsreceiptline",
            constraint=models.UniqueConstraint(
                fields=("receipt", "product", "location"),
                name="wh_direct_line_product_location_unique")),
        migrations.AddConstraint(
            model_name="directgoodsreceiptline",
            constraint=models.CheckConstraint(
                condition=Q(quantity_physical=F("quantity_accepted") + F("quantity_observed")),
                name="wh_direct_line_physical_balance")),
        migrations.AddConstraint(
            model_name="directreceiptschoolallocation",
            constraint=models.UniqueConstraint(
                fields=("line", "school"),
                name="wh_direct_school_line_unique")),
    ]
