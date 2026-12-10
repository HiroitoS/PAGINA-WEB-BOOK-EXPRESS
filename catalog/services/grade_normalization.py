"""Equivalencias conservadoras de grados para el catálogo comercial.

No se fusionan ni eliminan registros de Grade: las relaciones de CRM/ERP y los
snapshots históricos deben permanecer intactos. Solo el catálogo y sus nuevas
importaciones usan el grado canónico.
"""

from django.utils.text import slugify

from catalog.models import Grade


# Los nombres canónicos coinciden con los que presenta el CRM escolar.
GRADE_ALIASES = {
    "tres-anos": "3 AÑOS",
    "cuatro-anos": "4 AÑOS",
    "cinco-anos": "5 AÑOS",
}


def canonical_grade_name(name):
    """Devuelve el nombre canónico solo para equivalencias inequívocas."""
    if not name:
        return name
    return GRADE_ALIASES.get(slugify(str(name).strip()), str(name).strip())


def resolve_catalog_grade(name):
    """Resuelve el grado de una nueva importación sin crear duplicados.

    Los grados no reconocidos conservan el comportamiento histórico del
    importador; nunca se adivina un grado a partir de la editorial o del título.
    """
    from catalog.services.importar_productos_excel import obtener_o_crear_por_slug

    return obtener_o_crear_por_slug(Grade, canonical_grade_name(name))
