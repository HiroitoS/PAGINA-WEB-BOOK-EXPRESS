"""Auditoría y normalización no destructiva de grados en productos.

Uso:
    python manage.py normalize_catalog_grades
    python manage.py normalize_catalog_grades --apply --backup-confirmed

No borra Grade, no altera proyecciones/adopciones, no toca precios ni stock.
Requiere respaldo externo validado antes de aplicar en PostgreSQL.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog.models import Grade, Product
from catalog.services.grade_normalization import GRADE_ALIASES
from django.utils.text import slugify


class Command(BaseCommand):
    help = "Diagnostica y unifica equivalencias inequívocas de grados de Inicial en productos."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Aplicar cambios auditados")
        parser.add_argument(
            "--backup-confirmed",
            action="store_true",
            help="Confirma que se realizó y verificó un respaldo externo de PostgreSQL",
        )

    def handle(self, *args, **options):
        if options["apply"] and not options["backup_confirmed"]:
            raise CommandError(
                "Antes de aplicar, realiza y verifica un respaldo de PostgreSQL. "
                "Después usa --apply --backup-confirmed."
            )

        mappings = []
        warnings = []
        for alias, target_name in GRADE_ALIASES.items():
            candidates = list(Grade.objects.all().order_by("id"))
            source_grades = [
                item for item in candidates
                if slugify(item.name) == alias and item.name != target_name
            ]
            target_grades = [
                item for item in candidates if item.name == target_name
            ]
            if not source_grades:
                continue
            if len(target_grades) != 1:
                warnings.append(
                    f"Falta o es ambiguo el grado canónico {target_name}; "
                    "no se crea automáticamente."
                )
                continue
            target = target_grades[0]
            for source in source_grades:
                count = Product.objects.filter(grade_id=source.id).count()
                # Solo se corrigen productos inequívocos del nivel Inicial;
                # otro nivel es una inconsistencia que requiere revisión manual.
                compatible = Product.objects.filter(
                    grade_id=source.id,
                    level__name__iexact="Inicial",
                ).count()
                missing_level = Product.objects.filter(
                    grade_id=source.id, level__isnull=True,
                ).count()
                if count != compatible + missing_level:
                    warnings.append(
                        f"{source.name} (ID {source.id}): "
                        f"{count - compatible - missing_level} libro(s) "
                        "tienen otro nivel educativo; revisión manual."
                    )
                mappings.append((source, target, compatible, missing_level))

        for source, target, compatible, missing_level in mappings:
            self.stdout.write(
                f"{source.name} (ID {source.id}) -> "
                f"{target.name} (ID {target.id}): "
                f"{compatible} Inicial, {missing_level} sin nivel (no automático)"
            )
        for warning in warnings:
            self.stdout.write(self.style.WARNING(warning))

        if not mappings:
            self.stdout.write("Sin grados duplicados compatibles para normalizar.")
            return

        affected = sum(compatible for _, _, compatible, _ in mappings)
        self.stdout.write(f"Total de productos de Inicial candidatos: {affected}")

        if not options["apply"]:
            self.stdout.write(
                self.style.WARNING(
                    "Solo diagnóstico: NO se modificaron registros. "
                    "Realiza respaldo y usa --apply --backup-confirmed."
                )
            )
            return

        # Una única transacción: o se actualizan todos los registros
        # seleccionados, o no se actualiza ninguno.
        with transaction.atomic():
            updated = 0
            for source, target, _, _ in mappings:
                updated += Product.objects.filter(
                    grade_id=source.id,
                    level__name__iexact="Inicial",
                ).update(grade_id=target.id)
        self.stdout.write(
            self.style.SUCCESS(
                f"Normalización aplicada: {updated} productos. "
                "No se eliminaron grados ni se modificaron históricos CRM."
            )
        )
