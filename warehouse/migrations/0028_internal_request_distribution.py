from django.db import migrations, models
import django.db.models.deletion
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0027_internal_movement_control"),
    ]

    operations = [
        migrations.AddField(
            model_name="internalstockrequest",
            name="school",
            field=models.ForeignKey(
                to="crm.school", on_delete=django.db.models.deletion.PROTECT,
                null=True, blank=True, related_name="warehouse_internal_requests",
            ),
        ),
        migrations.AlterField(
            model_name="distributionoperation",
            name="adoption",
            field=models.ForeignKey(
                to="crm.adoption", on_delete=django.db.models.deletion.PROTECT,
                null=True, blank=True, related_name="warehouse_distribution_operations",
            ),
        ),
        migrations.AlterField(
            model_name="distributionoperation",
            name="school",
            field=models.ForeignKey(
                to="crm.school", on_delete=django.db.models.deletion.PROTECT,
                null=True, blank=True, related_name="warehouse_distribution_operations",
            ),
        ),
        migrations.AddField(
            model_name="distributionoperation",
            name="internal_request",
            field=models.OneToOneField(
                to="warehouse.internalstockrequest",
                on_delete=django.db.models.deletion.PROTECT,
                null=True, blank=True, related_name="distribution_operation",
            ),
        ),
        migrations.AddConstraint(
            model_name="distributionoperation",
            constraint=models.CheckConstraint(
                condition=(
                    Q(adoption__isnull=False, internal_request__isnull=True)
                    | Q(adoption__isnull=True, internal_request__isnull=False)
                ),
                name="wh_distribution_exactly_one_origin",
            ),
        ),
    ]
