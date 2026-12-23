"""Salidas auditables de inventario; la recepción original permanece inmutable."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Sum

from accounts.permissions import usuario_tiene_permiso
from warehouse.models import DistributionStockReservation, StockEntry, StockMovement



def cantidad_disponible_por_colegio(asignado, empleado):
    return max(0, asignado - empleado)

def saldo_entrada(entry):
    """Conformes disponibles de una entrada, incluidas las cortesías descontadas."""
    variacion = StockMovement.objects.filter(source_entry=entry).aggregate(
        total=Sum("quantity_delta")
    )["total"] or 0
    return entry.quantity_available + variacion


@transaction.atomic
def registrar_cortesia(
    *, actor, stock_entry_id, school_id, quantity, recipient_name,
    recipient_role, idempotency_key, notes="",
):
    if not actor or not actor.is_authenticated or not usuario_tiene_permiso(
        actor, "warehouse.manage_stock_courtesies"
    ):
        raise PermissionDenied("No tienes permiso para registrar cortesías.")

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise ValidationError("La cantidad debe ser un entero mayor que cero.")

    recipient_name = str(recipient_name or "").strip()
    recipient_role = str(recipient_role or "").strip()
    notes = str(notes or "").strip()
    if not recipient_name or not recipient_role:
        raise ValidationError("Identifica a la persona que recibe la cortesía.")
    if len(recipient_name) > 200 or len(recipient_role) > 80 or len(notes) > 500:
        raise ValidationError("Los datos de la cortesía superan la longitud permitida.")

    try:
        entry = StockEntry.objects.select_for_update(of=("self",)).select_related(
            "receipt_line__order_item__order", "product",
        ).get(pk=stock_entry_id)
    except StockEntry.DoesNotExist:
        raise ValidationError("No existe la entrada de mercadería seleccionada.")

    if entry.receipt_line_id:
        origen = entry.receipt_line.order_item.order
        colegio_coincide = origen.school_id == school_id
    else:
        colegio_coincide = entry.direct_line.school_allocations.filter(
            school_id=school_id,
        ).exists()
    if not colegio_coincide:
        raise ValidationError(
            "La cortesía debe salir de mercadería vinculada al mismo colegio."
        )

    anterior = StockMovement.objects.filter(idempotency_key=idempotency_key).first()
    if anterior is not None:
        if (
            anterior.source_entry_id != entry.pk
            or anterior.school_id != school_id
            or anterior.quantity_delta != -quantity
            or anterior.recipient_name != recipient_name
            or anterior.recipient_role != recipient_role
            or anterior.notes != notes
            or anterior.kind != StockMovement.Kind.COURTESY
        ):
            raise ValidationError("La clave de operación ya corresponde a otra salida.")
        return anterior, False

    if entry.direct_line_id:
        asignacion = entry.direct_line.school_allocations.filter(school_id=school_id).first()
        empleado = -(StockMovement.objects.filter(
            source_entry=entry, school_id=school_id,
            kind=StockMovement.Kind.COURTESY,
        ).aggregate(total=Sum("quantity_delta"))["total"] or 0)
        if not asignacion or cantidad_disponible_por_colegio(asignacion.quantity, empleado) < quantity:
            raise ValidationError(
                "Esta cortesía supera las unidades vinculadas al colegio en la guía directa."
            )

    # La cortesía sale solo del lugar inicial del lote; nunca de stock ya trasladado.
    # Los movimientos históricos anteriores a la conciliación están en la foto inicial.
    from warehouse.models import StockEntryLocation
    from warehouse.transfers import saldo_en_ubicacion
    assignment = StockEntryLocation.objects.filter(stock_entry=entry).first()
    if assignment:
        reservado = DistributionStockReservation.objects.filter(
            stock_entry=entry, source_id=assignment.location_id,
            status=DistributionStockReservation.Status.ACTIVE,
        ).aggregate(total=Sum("quantity"))["total"] or 0
        libre = saldo_en_ubicacion(entry, assignment.location_id) - reservado
        if libre < quantity:
            raise ValidationError(
                "No hay unidades libres suficientes: algunas están reservadas "
                "para entregas en preparación."
            )

    if saldo_entrada(entry) < quantity:
        raise ValidationError("No existe stock conforme suficiente para esta cortesía.")

    movimiento = StockMovement.objects.create(
        source_entry=entry,
        kind=StockMovement.Kind.COURTESY,
        quantity_delta=-quantity,
        school_id=school_id,
        recipient_name=recipient_name,
        recipient_role=recipient_role,
        notes=notes,
        unit_cost_snapshot=entry.unit_cost_snapshot,
        idempotency_key=idempotency_key,
        created_by=actor,
    )
    return movimiento, True
