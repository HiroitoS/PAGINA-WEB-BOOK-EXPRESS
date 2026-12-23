from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0026_dispatch_simulation_evidence"),
    ]
    operations = [
        migrations.AlterField(
            model_name="distributiondispatch",
            name="evidence_kind",
            field=models.CharField(
                max_length=20, blank=True,
                choices=[
                    ("external_guide", "GRE emitida y verificada externamente"),
                    ("exception", "Excepción legal documentada"),
                    ("simulation", "Simulación de desarrollo (sin transporte real)"),
                    ("internal_control", "Control interno (documentación externa pendiente)"),
                ],
            ),
        ),
    ]
