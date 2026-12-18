import shutil
import tempfile
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from openpyxl import Workbook

from catalog.services.importar_productos_excel import (
    crear_vista_previa_productos,
)


class CatalogImportYearValidationTests(TestCase):
    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.settings_override = override_settings(
            MEDIA_ROOT=self.media_root,
        )
        self.settings_override.enable()

    def tearDown(self):
        self.settings_override.disable()
        shutil.rmtree(self.media_root, ignore_errors=True)

    def _build_catalog_file(self, row_year):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = f"Catalogo_Maestro_{row_year}"

        sheet.append(
            [
                "proveedor_editorial",
                "codigo_producto",
                "sku",
                "nombre",
                "tipo_producto",
                "anio_catalogo",
                "precio_costo",
                "precio_referencial",
                "consultar_precio",
                "disponibilidad",
                "activo",
            ]
        )
        sheet.append(
            [
                "Editorial Prueba",
                "COD-001",
                "",
                "Producto de prueba",
                "Texto escolar",
                row_year,
                50,
                80,
                "NO",
                "DISPONIBLE",
                "SI",
            ]
        )

        buffer = BytesIO()
        workbook.save(buffer)
        buffer.seek(0)

        return SimpleUploadedFile(
            f"catalogo_{row_year}.xlsx",
            buffer.read(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
        )

    def test_preview_rejects_row_year_different_from_selected_year(self):
        carga = crear_vista_previa_productos(
            archivo=self._build_catalog_file(2026),
            anio_catalogo=2027,
        )

        self.assertEqual(carga.estado, "ERROR")
        self.assertEqual(carga.total_errores, 1)

        detalle = carga.detalles.get()
        self.assertIn(
            "no coincide con el año seleccionado (2027)",
            " ".join(detalle.errores),
        )

    def test_preview_accepts_row_year_matching_selected_year(self):
        carga = crear_vista_previa_productos(
            archivo=self._build_catalog_file(2027),
            anio_catalogo=2027,
        )

        self.assertEqual(carga.estado, "VALIDADO")
        self.assertEqual(carga.total_errores, 0)


from django.core.management import call_command
from django.core.management.base import CommandError
from catalog.models import Grade, Level, Product, Provider
from catalog.services.grade_normalization import canonical_grade_name


class CatalogGradeNormalizationTests(TestCase):
    def setUp(self):
        self.initial = Level.objects.create(name="Inicial")
        self.secondary = Level.objects.create(name="Secundaria")
        self.provider = Provider.objects.create(name="Editorial de prueba")
        self.canonical = Grade.objects.create(name="3 AÑOS")
        self.alias = Grade.objects.create(name="TRES AÑOS")
        self.product = Product.objects.create(
            provider=self.provider,
            name="Texto escolar de inicial",
            level=self.initial,
            grade=self.alias,
        )
        self.inconsistent = Product.objects.create(
            provider=self.provider,
            name="Clasificación contradictoria",
            level=self.secondary,
            grade=self.alias,
        )

    def test_aliases_are_normalized_without_guessing_other_grades(self):
        self.assertEqual(canonical_grade_name("TRES AÑOS"), "3 AÑOS")
        self.assertEqual(canonical_grade_name("cuatro años"), "4 AÑOS")
        self.assertEqual(canonical_grade_name("Cinco Años"), "5 AÑOS")
        self.assertEqual(canonical_grade_name("MULTIGRADO"), "MULTIGRADO")

    def test_dry_run_does_not_modify_products(self):
        call_command("normalize_catalog_grades")
        self.product.refresh_from_db()
        self.assertEqual(self.product.grade_id, self.alias.id)

    def test_apply_requires_explicit_backup_confirmation(self):
        with self.assertRaises(CommandError):
            call_command("normalize_catalog_grades", apply=True)
        self.product.refresh_from_db()
        self.assertEqual(self.product.grade_id, self.alias.id)

    def test_apply_updates_initial_and_preserves_unrelated_data(self):
        call_command(
            "normalize_catalog_grades",
            apply=True,
            backup_confirmed=True,
        )
        self.product.refresh_from_db()
        self.inconsistent.refresh_from_db()
        self.assertEqual(self.product.grade_id, self.canonical.id)
        self.assertEqual(self.inconsistent.grade_id, self.alias.id)
        self.assertEqual(self.product.provider_id, self.provider.id)
        self.assertTrue(Grade.objects.filter(pk=self.alias.pk).exists())

    def test_apply_is_idempotent(self):
        for _ in range(2):
            call_command(
                "normalize_catalog_grades",
                apply=True,
                backup_confirmed=True,
            )
        self.product.refresh_from_db()
        self.assertEqual(self.product.grade_id, self.canonical.id)


class CatalogImportGradeMappingTests(TestCase):
    def test_excel_import_reuses_canonical_grade_for_santillana_alias(self):
        from catalog.services.importar_productos_excel import (
            confirmar_importacion_productos,
        )

        Grade.objects.create(name="3 AÑOS")
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Catalogo_Maestro_2027"
        sheet.append([
            "proveedor_editorial", "codigo_producto", "nombre",
            "tipo_producto", "nivel", "grado", "anio_catalogo",
            "precio_referencial", "consultar_precio", "activo",
        ])
        sheet.append([
            "Santillana", "TEST-SANT-3", "Libro de prueba inicial",
            "Texto escolar", "Inicial", "TRES AÑOS", 2027,
            55, "NO", "SI",
        ])
        buffer = BytesIO()
        workbook.save(buffer)
        archivo = SimpleUploadedFile(
            "catalogo_prueba_2027.xlsx",
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        carga = crear_vista_previa_productos(archivo=archivo, anio_catalogo=2027)
        self.assertEqual(carga.estado, "VALIDADO")
        confirmar_importacion_productos(carga.id)

        product = Product.objects.get(code="TEST-SANT-3")
        self.assertEqual(product.grade.name, "3 AÑOS")
        self.assertEqual(product.provider.name, "Santillana")
        self.assertFalse(Grade.objects.filter(name="TRES AÑOS").exists())
