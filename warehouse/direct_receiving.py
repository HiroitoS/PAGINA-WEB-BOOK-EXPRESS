"""Captura segura de guías físicas reales sin un pedido o adopción ERP.

Importante: los borradores directos NO generan existencias. La validación
contable y logística requerirá integrar StockEntry sin romper sus lectores.
"""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.db.models.functions import Trim, Upper

from accounts.permissions import usuario_tiene_permiso
from catalog.models import Product, Provider
from crm.models import School
from warehouse.models import (
    DirectGoodsReceipt, DirectGoodsReceiptLine, DirectReceiptSchoolAllocation,
    GoodsReceipt, StockEntry, StockEntryLocation, WarehouseLocation,
)


def _autorizar(actor):
    if not actor or not actor.is_authenticated or not usuario_tiene_permiso(actor, "warehouse.manage_receiving"):
        raise ValidationError("No tienes permiso para registrar recepciones.")


def _normalizar_guia(guide):
    number = str(guide or "").strip().upper()
    if not number or len(number) > 100:
        raise ValidationError("Indica la serie y el número real de la guía (máximo 100 caracteres).")
    return number


def _verificar_guia_disponible(provider_id, number, exclude_id=None):
    duplicates = DirectGoodsReceipt.objects.filter(
        provider_id=provider_id,
    ).exclude(status=DirectGoodsReceipt.Status.CANCELLED).annotate(
        normalized=Upper(Trim("guide_number")),
    ).filter(normalized=number)
    if exclude_id is not None:
        duplicates = duplicates.exclude(pk=exclude_id)
    if duplicates.exists():
        raise ValidationError("Ya existe un ingreso directo activo con esta guía y editorial.")

    if GoodsReceipt.objects.filter(
        provider_id=provider_id, document_type=GoodsReceipt.DocumentType.GUIDE,
    ).exclude(status=GoodsReceipt.Status.CANCELLED).annotate(
        normalized=Upper(Trim("document_number")),
    ).filter(normalized=number).exists():
        raise ValidationError("Esta guía ya está registrada en la recepción de pedidos del ERP.")


def _validar_lineas(provider_id, lines):
    if not lines or len(lines) > 500:
        raise ValidationError("La guía debe incluir entre 1 y 500 líneas.")
    product_ids = [row["product_id"] for row in lines]
    location_ids = [row["location_id"] for row in lines]
    products = Product.objects.in_bulk(product_ids)
    locations = WarehouseLocation.objects.in_bulk(location_ids)
    keys = set()
    school_ids = set()
    for row in lines:
        product = products.get(row["product_id"])
        if not product or product.provider_id != provider_id:
            raise ValidationError("Los productos de la guía deben pertenecer a la editorial seleccionada.")
        if not str(product.code or "").strip():
            raise ValidationError(f"Registra primero el código del producto {product.name}.")
        location = locations.get(row["location_id"])
        if not location or not location.is_active:
            raise ValidationError("Selecciona una ubicación activa para cada producto.")
        key = (product.pk, location.pk)
        if key in keys:
            raise ValidationError("No repitas el mismo producto en una ubicación de la guía.")
        keys.add(key)
        documented = row["quantity_documented"]
        physical = row["quantity_physical"]
        accepted = row["quantity_accepted"]
        observed = row["quantity_observed"]
        if any(not isinstance(value, int) or isinstance(value, bool) or value < 0
               for value in (documented, physical, accepted, observed)):
            raise ValidationError("Las cantidades deben ser números enteros no negativos.")
        if physical < 1 or accepted + observed != physical:
            raise ValidationError("Lo contado debe coincidir con lo conforme más lo observado.")
        allocated = 0
        seen = set()
        for item in row.get("schools", []):
            school_id = item["school_id"]
            quantity = item["quantity"]
            if school_id in seen or not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1:
                raise ValidationError("No repitas colegios ni indiques cantidades asignadas inválidas.")
            seen.add(school_id)
            school_ids.add(school_id)
            allocated += quantity
        if allocated > accepted:
            raise ValidationError("No puedes asignar a colegios más unidades que las conformes.")
        cost = row.get("unit_cost_reference")
        if cost is not None and cost < 0:
            raise ValidationError("El costo referencial no puede ser negativo.")
    if school_ids and School.objects.filter(pk__in=school_ids).count() != len(school_ids):
        raise ValidationError("Uno o más colegios seleccionados no existen.")


@transaction.atomic
def crear_ingreso_directo(*, actor, provider_id, guide_number, guide_date,
                          received_on, lines, notes=""):
    _autorizar(actor)
    number = _normalizar_guia(guide_number)
    provider = Provider.objects.select_for_update().get(pk=provider_id)
    _verificar_guia_disponible(provider.pk, number)
    _validar_lineas(provider.pk, lines)
    receipt = DirectGoodsReceipt.objects.create(
        provider=provider, guide_number=number, guide_date=guide_date,
        received_on=received_on, notes=notes, created_by=actor,
    )
    for row in lines:
        detail = DirectGoodsReceiptLine.objects.create(
            receipt=receipt, product_id=row["product_id"],
            location_id=row["location_id"],
            quantity_documented=row["quantity_documented"],
            quantity_physical=row["quantity_physical"],
            quantity_accepted=row["quantity_accepted"],
            quantity_observed=row["quantity_observed"],
            unit_cost_reference=row.get("unit_cost_reference"),
            notes=row.get("notes", ""),
        )
        DirectReceiptSchoolAllocation.objects.bulk_create([
            DirectReceiptSchoolAllocation(
                line=detail, school_id=item["school_id"], quantity=item["quantity"],
                unit_cost_reference=item.get("unit_cost_reference"),
            ) for item in row.get("schools", [])
        ])
    return receipt


@transaction.atomic
def actualizar_ingreso_directo(*, actor, receipt_id, provider_id,
                               guide_number, guide_date, received_on, lines, notes=""):
    _autorizar(actor)
    receipt = DirectGoodsReceipt.objects.select_for_update().get(pk=receipt_id)
    if receipt.status != DirectGoodsReceipt.Status.DRAFT:
        raise ValidationError("Solo se puede corregir una guía en borrador.")
    if receipt.provider_id != provider_id:
        raise ValidationError("La editorial no puede cambiarse en esta guía.")
    Provider.objects.select_for_update().get(pk=provider_id)
    number = _normalizar_guia(guide_number)
    _verificar_guia_disponible(provider_id, number, exclude_id=receipt_id)
    _validar_lineas(provider_id, lines)
    # Las líneas directas no originan stock en etapa borrador.
    DirectReceiptSchoolAllocation.objects.filter(line__receipt=receipt).delete()
    receipt.lines.all().delete()
    receipt.guide_number = number
    receipt.guide_date = guide_date
    receipt.received_on = received_on
    receipt.notes = notes
    receipt.save(update_fields=["guide_number", "guide_date", "received_on", "notes", "updated_at"])
    for row in lines:
        detail = DirectGoodsReceiptLine.objects.create(
            receipt=receipt, product_id=row["product_id"],
            location_id=row["location_id"],
            quantity_documented=row["quantity_documented"],
            quantity_physical=row["quantity_physical"],
            quantity_accepted=row["quantity_accepted"],
            quantity_observed=row["quantity_observed"],
            unit_cost_reference=row.get("unit_cost_reference"),
            notes=row.get("notes", ""),
        )
        DirectReceiptSchoolAllocation.objects.bulk_create([
            DirectReceiptSchoolAllocation(line=detail, school_id=item["school_id"],
                                          quantity=item["quantity"],
                                          unit_cost_reference=item.get("unit_cost_reference"))
            for item in row.get("schools", [])
        ])
    return receipt


@transaction.atomic
def solicitar_aprobacion_directa(*, actor, receipt_id):
    _autorizar(actor)
    receipt = DirectGoodsReceipt.objects.select_for_update().get(pk=receipt_id)
    if receipt.status != DirectGoodsReceipt.Status.DRAFT:
        raise ValidationError("Solo se puede enviar un borrador a revisión.")
    if not receipt.lines.exists():
        raise ValidationError("La guía debe contener productos.")
    receipt.status = DirectGoodsReceipt.Status.SUBMITTED
    receipt.save(update_fields=["status", "updated_at"])
    return receipt


@transaction.atomic
def devolver_guia_directa(*, actor, receipt_id):
    if not actor or not actor.is_authenticated or not usuario_tiene_permiso(
        actor, "warehouse.validate_receiving",
    ):
        raise ValidationError("No tienes permiso para devolver recepciones.")
    receipt = DirectGoodsReceipt.objects.select_for_update().get(pk=receipt_id)
    if receipt.status != DirectGoodsReceipt.Status.SUBMITTED:
        raise ValidationError("Solo una guía en revisión puede volver a borrador.")
    receipt.status = DirectGoodsReceipt.Status.DRAFT
    receipt.save(update_fields=["status", "updated_at"])
    return receipt


@transaction.atomic
def validar_ingreso_directo(*, actor, receipt_id):
    """Contabiliza exactamente una vez los libros conformes de una guía real.

    El colegio es referencia logística del lote, no una reserva ni despacho.
    La operación completa es atómica, incluso bajo solicitudes repetidas.
    """
    if not actor or not actor.is_authenticated or not usuario_tiene_permiso(
        actor, "warehouse.validate_receiving",
    ):
        raise ValidationError("No tienes permiso para validar recepciones.")
    receipt = DirectGoodsReceipt.objects.select_for_update().get(pk=receipt_id)
    if receipt.status == DirectGoodsReceipt.Status.VALIDATED:
        return receipt, False
    if receipt.status != DirectGoodsReceipt.Status.SUBMITTED:
        raise ValidationError("Envía primero la guía a revisión.")
    if receipt.created_by_id == actor.pk and not actor.is_superuser:
        raise ValidationError("La misma persona no puede registrar y validar su guía.")
    # Protección contra alta por ambos circuitos, tras abrir el borrador.
    Provider.objects.select_for_update().get(pk=receipt.provider_id)
    _verificar_guia_disponible(
        receipt.provider_id, _normalizar_guia(receipt.guide_number),
        exclude_id=receipt.pk,
    )
    lines = list(receipt.lines.select_related("product", "location").prefetch_related(
        "school_allocations",
    ).select_for_update().order_by("pk"))
    if not lines:
        raise ValidationError("No hay productos para registrar.")
    for line in lines:
        if line.product.provider_id != receipt.provider_id:
            raise ValidationError("Un producto ya no pertenece a la editorial indicada.")
        if not line.location.is_active:
            raise ValidationError("La ubicación seleccionada ya no está activa.")
        if sum(item.quantity for item in line.school_allocations.all()) > line.quantity_accepted:
            raise ValidationError("Las cantidades por colegio exceden el total conforme.")
        if line.quantity_physical != line.quantity_accepted + line.quantity_observed:
            raise ValidationError("Las cantidades físicas no cuadran.")
        entry = StockEntry.objects.create(
            direct_line=line, product=line.product,
            quantity_available=line.quantity_accepted,
            quantity_quarantined=line.quantity_observed,
            quantity_extra=max(0, line.quantity_physical - line.quantity_documented
                               - line.quantity_observed),
            unit_cost_snapshot=line.unit_cost_reference,
            posted_by=actor,
        )
        StockEntryLocation.objects.create(
            stock_entry=entry, location=line.location,
            origin=StockEntryLocation.Origin.RECEIPT,
            available_at_assignment=entry.quantity_available,
            observed_at_assignment=entry.quantity_quarantined,
            assigned_by=actor,
            notes=f"Guía directa {receipt.guide_number}",
        )
    receipt.status = DirectGoodsReceipt.Status.VALIDATED
    receipt.validated_by = actor
    receipt.validated_at = timezone.now()
    receipt.save(update_fields=["status", "validated_by", "validated_at", "updated_at"])
    return receipt, True
