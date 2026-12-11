from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("crm", "0046_protect_crm_work_item_task"),
    ]

    operations = [
        migrations.AddField(
            model_name="opportunity",
            name="adoption_revision_open",
            field=models.BooleanField(
                default=False,
                db_index=True,
                verbose_name="Revisión de adopción en curso",
            ),
        ),
        migrations.AddField(
            model_name="opportunity",
            name="adoption_revision_started_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="Inicio de revisión de adopción",
            ),
        ),
        migrations.AddField(
            model_name="opportunity",
            name="adoption_revision_reason",
            field=models.TextField(
                blank=True,
                verbose_name="Motivo de revisión de adopción",
            ),
        ),
    ]
