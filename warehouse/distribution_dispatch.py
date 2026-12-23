"""B4: documento interno, salida física y recepción por lote de adopción.

Esta capa NO emite comprobantes tributarios, GRE ni reconoce ventas. La
documentación tributaria real debe verificarse fuera del sistema cuando aplique.
"""
from collections import defaultdict
from uuid import UUID, uuid5
import re

from django.conf import settings
from django.core.exceptions import ValidationError as BusinessError
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404

from accounts.permissions import usuario_tiene_permiso
from django.utils import timezone

from warehouse.stock_origin import numero_guia_lote
from warehouse.models import (
    DistributionArrivalIncident, DistributionDispatch, DistributionDispatchLine,
    DistributionOperation, DistributionOperationEvent, DistributionStockReservation,
    StockEntry,
)
from warehouse.transfers import posiciones_lotes, registrar_traslado
from warehouse.fair_destination_policy import (
    feria_compartida_entre_colegios, validar_feria_por_colegio,
)


GRE_REFERENCE_PATTERN = re.compile(r"EG[A-Z0-9]{2}-[0-9]{1,8}\Z")
RECEIVER_PATTERN = re.compile(
    r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+(?:[ '-][A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+)+\Z"
)


def validate_receiver_name(value):
    name = " ".join(value.strip().split())
    if len(name) < 6 or len(name) > 180 or not RECEIVER_PATTERN.fullmatch(name):
        raise BusinessError(
            "Indica nombres y apellidos reales de quien recibe (mínimo dos palabras, "
            "sin números ni símbolos). El registro queda auditado."
        )
    return name


def _operation_locked(operation_id):
    return get_object_or_404(
        # Adoption y School son opcionales en distribuciones internas.
        # En PostgreSQL un FOR UPDATE sin OF sobre LEFT JOIN nullable falla.
        DistributionOperation.objects.select_for_update(of=("self",)).select_related(
            "source", "destination", "school", "adoption",
        ),
        pk=operation_id,
    )


def output_dispatch(operation):
    dispatch = DistributionDispatch.objects.select_related(
        "operation", "operation__source", "operation__destination",
        "document_by", "dispatched_by", "received_by",
    ).filter(operation_id=operation.pk).first()
    if dispatch is None:
        return {
            "exists": False, "operation_id": operation.pk,
            "operation_status": operation.status,
            "can_create": operation.status == DistributionOperation.Status.PREPARED,
            "message": "El documento interno se crea cuando la entrega está preparada.",
        }
    lines = list(dispatch.lines.select_related(
        "reservation__stock_entry__product",
        "reservation__stock_entry__receipt_line__receipt",
    ))
    prepared_returns = DistributionOperationEvent.objects.filter(
        operation=operation, action="return_prepared",
    ).select_related("actor").order_by("created_at", "pk")
    internal_return_plans = [{
        "id": event.pk, "reference": f"BE-RI-{event.pk:07d}",
        "source_document": event.current.get("document_number"),
        "lines": event.current.get("request", {}).get("lines", []),
        "reason": event.reason, "created_by": event.actor.get_username(),
        "created_at": event.created_at,
        "notice": "Preparación interna. No acredita salida, llegada ni GRE.",
    } for event in prepared_returns]
    returns = DistributionOperationEvent.objects.filter(
        operation=operation, action__in=["fair_return_recorded", "consign_return_recorded", "pos_return_recorded"],
    ).select_related("actor").order_by("created_at", "pk")
    return_history = [{
        "id": event.pk, "details": event.current.get("lines", []),
        # BE-RI is a *preparation* document. The physically received
        # quantities are certified by a distinct immutable internal receipt.
        "receipt_number": f"BE-RC-{event.pk:07d}",
        "source_document": dispatch.document_number,
        "reason": event.reason,
        "reference": event.current.get("transport_reference"),
        "documentation_status": event.current.get("documentation_status", "gre"),
        "documentation_note": event.current.get("documentation_note", ""),
        "documentation_followup_required": event.current.get(
            "documentation_followup_required", False,
        ),
        "received_by": event.current.get("receiver_name"),
        "recorded_by": event.actor.get_username(),
        "recorded_at": event.created_at,
    } for event in returns]
    dispatched_total = sum(line.quantity for line in lines)
    returned_total = sum(
        item.get("quantity", 0)
        for event in return_history for item in event["details"]
    )
    # Traslados Feria → Tienda vinculados por entrega y lote, sin ventas.
    fair_store_transfers = [{
        "id": event.pk, "line_id": event.current["line_id"],
        "stock_entry_id": event.current["stock_entry_id"],
        "transfer_id": event.current["transfer_id"],
        "reference": f'BE-TI-{event.current["transfer_id"]:06d}',
        "quantity": event.current["quantity"],
        "destination_id": event.current["destination_id"],
        "destination": event.current["destination_name"],
        "receiver_name": event.current["receiver_name"],
        "recorded_by": event.actor.get_username(),
        "recorded_at": event.created_at,
    } for event in DistributionOperationEvent.objects.filter(
        operation=operation, action="fair_store_transfer",
    ).select_related("actor").order_by("created_at", "pk")]
    transferred_by_event = {item["id"]: item for item in fair_store_transfers}
    fair_store_batches = []
    for event in DistributionOperationEvent.objects.filter(
        operation=operation, action="fair_store_batch",
    ).select_related("actor").order_by("created_at", "pk"):
        batch_lines = [
            transferred_by_event[event_id]
            for event_id in event.current.get("event_ids", [])
            if event_id in transferred_by_event
        ]
        fair_store_batches.append({
            "id": event.pk,
            "reference": f"BE-TB-{event.pk:07d}",
            "destination_id": event.current.get("destination_id"),
            "destination": batch_lines[0]["destination"] if batch_lines else "",
            "receiver_name": batch_lines[0]["receiver_name"] if batch_lines else "",
            "recorded_by": event.actor.get_username(),
            "recorded_at": event.created_at,
            "total": sum(line["quantity"] for line in batch_lines),
            "lines": batch_lines,
        })
    transferred_to_store = sum(item["quantity"] for item in fair_store_transfers)
    returned_by_line = defaultdict(int)
    for event in return_history:
        for item in event["details"]:
            returned_by_line[item["line_id"]] += item["quantity"]
    transferred_by_line = defaultdict(int)
    for item in fair_store_transfers:
        transferred_by_line[item["line_id"]] += item["quantity"]
    # Sin ventas confirmadas vinculadas a esta operación no existe
    # conciliación comercial. No confundir "sin retorno" con "vendido".
    reconciliation = {
        "delivered": dispatched_total if dispatch.status == DistributionDispatch.Status.RECEIVED else None,
        "returned": returned_total,
        "transferred_to_store": transferred_to_store,
        "not_returned": (
            dispatched_total - returned_total - transferred_to_store
            if dispatch.status == DistributionDispatch.Status.RECEIVED else None
        ),
        "sold": None,
        "difference": None,
        "status": "sales_not_integrated" if dispatch.status == DistributionDispatch.Status.RECEIVED else "awaiting_receipt",
        "can_close": False,
    }
    closure_reports = list(DistributionOperationEvent.objects.filter(
        operation=operation, action="close_diff_reported",
    ).select_related("actor").order_by("created_at", "pk"))
    closure_finds = list(DistributionOperationEvent.objects.filter(
        operation=operation, action="close_diff_found",
    ).select_related("actor").order_by("created_at", "pk"))
    close_incidents = [{
        "id": event.pk, "line_id": event.current["line_id"],
        "quantity": event.current["quantity"], "category": event.current["category"],
        "note": event.current["note"], "reported_at": event.created_at,
        "reported_by": event.actor.get_username(),
        "found_quantity": sum(
            found.current["quantity"] for found in closure_finds
            if found.current.get("report_id") == event.pk
        ),
        "findings": [{
            "id": found.pk, "quantity": found.current["quantity"],
            "location_note": found.current["location_note"],
            "recorded_at": found.created_at,
            "recorded_by": found.actor.get_username(),
        } for found in closure_finds if found.current.get("report_id") == event.pk],
        "status": "under_review",
    } for event in closure_reports]
    diagnosis_events = DistributionOperationEvent.objects.filter(
        operation=operation, action="arrival_diagnosed",
    ).select_related("actor").order_by("created_at", "pk")
    diagnoses = [{
        "incident_id": event.current.get("incident_id"),
        "details": event.current.get("details", []),
        "note": event.reason, "recorded_at": event.created_at,
        "recorded_by": event.actor.get_username(),
    } for event in diagnosis_events]
    incident_rows = list(dispatch.arrival_incidents.select_related(
        "reported_by", "resolved_by",
    ).order_by("-created_at", "-pk"))
    return {
        "exists": True, "id": dispatch.pk, "operation_id": operation.pk,
        "document_number": dispatch.document_number,
        "status": dispatch.status, "operation_status": operation.status,
        "mode": operation.mode,
        "school": operation.school.name if operation.school_id else "Punto de venta / movimiento interno",
        "operation_name": operation.operation_name,
        "source": operation.source.name, "source_id": operation.source_id,
        "destination": operation.destination.name, "destination_id": operation.destination_id,
        "planned_on": operation.scheduled_on, "created_at": dispatch.created_at,
        "dispatched_at": dispatch.dispatched_at, "received_at": dispatch.received_at,
        "recipient_name": dispatch.recipient_name,
        "responsible_name": operation.responsible_name,
        "document_by": dispatch.document_by.get_full_name().strip()
        or dispatch.document_by.get_username(),
        "dispatched_by": (
            dispatch.dispatched_by.get_full_name().strip()
            or dispatch.dispatched_by.get_username()
        ) if dispatch.dispatched_by_id else None,
        "received_by": (
            dispatch.received_by.get_full_name().strip()
            or dispatch.received_by.get_username()
        ) if dispatch.received_by_id else None,
        "simulation_allowed": settings.DEBUG,
        "documentation_followup_required": (
            dispatch.evidence_kind == DistributionDispatch.Evidence.INTERNAL_CONTROL
        ),
        "evidence_kind": dispatch.evidence_kind,
        "external_guide_reference": dispatch.external_guide_reference,
        "exception_justification": dispatch.exception_justification,
        "notes": dispatch.notes,
        "lines": [{
            "id": row.pk,
            "reservation_id": row.reservation_id,
            "product": row.reservation.stock_entry.product.name,
            "product_code": row.reservation.stock_entry.product.code or "",
            "receipt_number": numero_guia_lote(row.reservation.stock_entry),
            "quantity": row.quantity,
            "stock_entry_id": row.reservation.stock_entry_id,
            "returned_quantity": returned_by_line[row.pk],
            "transferred_to_store": transferred_by_line[row.pk],
            "remaining_at_destination": (
                row.quantity - returned_by_line[row.pk] - transferred_by_line[row.pk]
                if dispatch.status == DistributionDispatch.Status.RECEIVED else None
            ),
        } for row in lines],
        "total": dispatched_total,
        "reconciliation": reconciliation,
        "close_incidents": close_incidents,
        "fair_returns": return_history,
        "destination_returns": return_history,
        "fair_store_transfers": fair_store_transfers,
        "fair_store_batches": fair_store_batches,
        "internal_return_plans": internal_return_plans,
        "arrival_diagnoses": diagnoses,
        "arrival_incidents": [
            {
                "id": item.pk, "status": item.status,
                "receiver_name": item.receiver_name,
                "observations": item.observations,
                "counts": item.counts_snapshot,
                "reported_at": item.created_at,
                "reported_by": item.reported_by.get_username(),
                "resolved_at": item.resolved_at,
                "resolved_by": item.resolved_by.get_username()
                if item.resolved_by_id else None,
                "resolution_note": item.resolution_note,
            }
            for item in incident_rows
        ],
        "open_incident": any(item.status == DistributionArrivalIncident.Status.OPEN
                             for item in incident_rows),
        "notice": (
            "Documento INTERNO de control de mercadería, no es una GRE ni prueba "
            "de emisión/aceptación SUNAT. La salida y la recepción son acciones separadas."
        ),
    }


@transaction.atomic
def crear_documento_interno(operation_id, actor, key):
    operation = _operation_locked(operation_id)
    existing = DistributionDispatch.objects.filter(operation_id=operation.pk).first()
    if existing:
        return operation, False
    if operation.status != DistributionOperation.Status.PREPARED:
        raise BusinessError("Primero reserva y confirma el conteo físico de esta entrega.")
    if not operation.source.is_active or not operation.destination.is_active:
        raise BusinessError("Origen y destino deben permanecer activos.")
    if (
        operation.mode == DistributionOperation.Mode.FAIR
        and not hasattr(operation.destination, "fair_event")
    ):
        raise BusinessError(
            "Esta entrega utiliza un almacén genérico de feria. "
            "Selecciona una feria específica mediante una revisión supervisada antes del despacho."
        )
    validar_feria_por_colegio(
        operation.destination, operation.school_id, operation_id=operation.pk,
    )
    reservations = list(operation.stock_reservations.filter(
        status=DistributionStockReservation.Status.ACTIVE,
    ).order_by("pk"))
    planned = defaultdict(int)
    for line in operation.items.all():
        planned[line.product_id] += line.quantity_planned
    counted = defaultdict(int)
    for row in reservations:
        if row.counted_quantity != row.quantity or row.counted_at is None:
            raise BusinessError("Debe constar el conteo conforme de todos los lotes.")
        counted[row.stock_entry.product_id] += row.quantity
    if not reservations or dict(planned) != dict(counted):
        raise BusinessError("Los lotes preparados no coinciden con la planificación.")

    dispatch = DistributionDispatch.objects.create(
        operation=operation, document_by=actor, idempotency_key=key,
        document_number=f"BE-SI-{key.hex.upper()}",
    )
    dispatch.document_number = f"BE-SI-{dispatch.pk:07d}"
    dispatch.save(update_fields=["document_number", "updated_at"])
    DistributionDispatchLine.objects.bulk_create([
        DistributionDispatchLine(
            dispatch=dispatch, reservation=row, quantity=row.quantity,
        )
        for row in reservations
    ])
    DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="dispatch_document",
        current={"document_number": dispatch.document_number, "status": "documented"},
    )
    return operation, True


@transaction.atomic
def confirmar_salida(operation_id, actor, *, document_basis, guide_ref="", exemption="", note=""):
    operation = _operation_locked(operation_id)
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
    )
    if dispatch.status == DistributionDispatch.Status.IN_TRANSIT:
        return operation, False
    if dispatch.status != DistributionDispatch.Status.DOCUMENTED:
        raise BusinessError("La salida no puede confirmarse desde el estado actual.")
    if operation.status != DistributionOperation.Status.PREPARED:
        raise BusinessError("La entrega debe continuar preparada antes de su despacho.")
    if not operation.source.is_active or not operation.destination.is_active:
        raise BusinessError("El origen y el destino deben estar activos.")
    validar_feria_por_colegio(
        operation.destination, operation.school_id, operation_id=operation.pk,
    )

    # Declaración responsable: NO se consulta ni se confirma aceptación de SUNAT.
    if document_basis == DistributionDispatch.Evidence.EXTERNAL_GUIDE:
        guide_ref = guide_ref.strip().upper()
        if not GRE_REFERENCE_PATTERN.fullmatch(guide_ref) or int(guide_ref.split("-")[1]) == 0:
            raise BusinessError(
                "Indica una referencia de GRE con formato EG01-00000001. "
                "El formato no comprueba su existencia ni aceptación ante SUNAT."
            )
        exemption = ""
    elif document_basis == DistributionDispatch.Evidence.INTERNAL_CONTROL:
        # Registro físico de custodia sin emitir ni declarar la existencia
        # de documentación tributaria. Queda marcado para revisión externa.
        if guide_ref.strip() or exemption.strip():
            raise BusinessError(
                "El control interno no acredita una GRE ni una excepción legal. "
                "Registra documentación real por separado."
            )
        guide_ref = ""
        exemption = ""
    elif document_basis == DistributionDispatch.Evidence.SIMULATION:
        # Nunca constituye justificación legal: disponible exclusivamente
        # para el superusuario en una base de desarrollo con DEBUG habilitado.
        if not settings.DEBUG or not actor.is_superuser:
            raise BusinessError("La simulación solamente está disponible en desarrollo para superusuarios.")
        if guide_ref.strip() or exemption.strip():
            raise BusinessError("Una prueba no debe registrar GRE ficticias ni supuestas excepciones.")
        guide_ref = ""
        exemption = ""
    elif document_basis == DistributionDispatch.Evidence.EXCEPTION:
        if not usuario_tiene_permiso(actor, "warehouse.validate_receiving"):
            raise BusinessError(
                "Solo Jefatura autorizada puede registrar una excepción legal revisada."
            )
        if len(exemption.strip()) < 60 or len(exemption.strip().split()) < 9:
            raise BusinessError(
                "Describe el supuesto legal aplicable y las evidencias revisadas "
                "(mínimo 60 caracteres y 9 palabras). No se admite texto de relleno."
            )
        guide_ref = ""
    else:
        raise BusinessError("Indica el sustento documental válido del traslado.")

    lines = list(dispatch.lines.select_related("reservation").order_by("reservation_id"))
    if not lines:
        raise BusinessError("No existe detalle físico del documento interno.")
    reservations = [line.reservation for line in lines]
    if any(
        row.status != DistributionStockReservation.Status.ACTIVE
        or row.quantity != line.quantity
        or row.counted_quantity != line.quantity
        or row.source_id != operation.source_id
        or row.operation_id != operation.pk
        for row, line in zip(reservations, lines)
    ):
        raise BusinessError("La preparación cambió. Revisa el estado de los lotes.")

    ids = sorted({row.stock_entry_id for row in reservations})
    entries = list(StockEntry.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if len(entries) != len(ids):
        raise BusinessError("Uno de los lotes ya no existe.")
    position = posiciones_lotes(entries)
    reserved_total = {
        row["stock_entry_id"]: row["total"] for row in
        DistributionStockReservation.objects.filter(
            stock_entry_id__in=ids, source_id=operation.source_id,
            status=DistributionStockReservation.Status.ACTIVE,
        ).values("stock_entry_id").annotate(total=Sum("quantity"))
    }
    for row in reservations:
        physical = position.get((row.stock_entry_id, operation.source_id), 0)
        if physical < reserved_total.get(row.stock_entry_id, 0):
            raise BusinessError(
                f"El lote {row.stock_entry_id} no cubre todas sus reservas. "
                "No se puede despachar hasta conciliar el stock real."
            )

    dispatch.evidence_kind = document_basis
    dispatch.external_guide_reference = guide_ref.strip()
    dispatch.exception_justification = exemption.strip()
    dispatch.notes = note.strip()
    dispatch.status = DistributionDispatch.Status.IN_TRANSIT
    dispatch.dispatched_by = actor
    dispatch.dispatched_at = timezone.now()
    dispatch.save(update_fields=[
        "evidence_kind", "external_guide_reference", "exception_justification",
        "notes", "status", "dispatched_by", "dispatched_at", "updated_at",
    ])
    DistributionStockReservation.objects.filter(
        pk__in=[row.pk for row in reservations],
        status=DistributionStockReservation.Status.ACTIVE,
    ).update(status=DistributionStockReservation.Status.RELEASED, updated_at=timezone.now())
    operation.status = DistributionOperation.Status.IN_TRANSIT
    operation.save(update_fields=["status", "updated_at"])
    DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="dispatched",
        current={"document_number": dispatch.document_number, "status": operation.status,
                 "simulated": document_basis == DistributionDispatch.Evidence.SIMULATION,
                 "documentation_followup_required": (
                     document_basis == DistributionDispatch.Evidence.INTERNAL_CONTROL
                 )},
    )
    return operation, True


@transaction.atomic
def confirmar_recepcion_destino(operation_id, actor, *, receiver, counts):
    receiver = validate_receiver_name(receiver)
    operation = _operation_locked(operation_id)
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
    )
    if dispatch.status != DistributionDispatch.Status.IN_TRANSIT:
        raise BusinessError("La entrega debe estar despachada y en tránsito.")
    if operation.status != DistributionOperation.Status.IN_TRANSIT:
        raise BusinessError("El estado de la entrega no coincide con el despacho.")
    if not operation.destination.is_active:
        raise BusinessError("El destino debe estar activo para confirmar la recepción.")
    expected, given = _validar_conteo_lineas(dispatch, counts)
    if any(given[key] != value for key, value in expected.items()):
        raise BusinessError(
            "Existe una diferencia en la recepción. No se registrará ingreso conforme "
            "hasta documentar y resolver la incidencia con Jefatura."
        )
    if dispatch.arrival_incidents.filter(
        status=DistributionArrivalIncident.Status.OPEN,
    ).exists():
        raise BusinessError(
            "Existe una incidencia de recepción abierta. Debe revisarse y "
            "cerrarse mediante recuento conforme supervisado antes de confirmar la llegada."
        )
    # Bloqueo compartido con movimientos directos y cortesías.
    lines = list(dispatch.lines.select_related("reservation__stock_entry").order_by("pk"))
    stock_ids = sorted(set(
        row.reservation.stock_entry_id for row in lines
    ))
    list(StockEntry.objects.select_for_update().filter(pk__in=stock_ids).order_by("pk"))
    dispatch.status = DistributionDispatch.Status.RECEIVED
    dispatch.received_by = actor
    dispatch.recipient_name = receiver
    dispatch.received_at = timezone.now()
    dispatch.save(update_fields=[
        "status", "received_by", "recipient_name", "received_at", "updated_at",
    ])
    operation.status = DistributionOperation.Status.DELIVERED
    operation.save(update_fields=["status", "updated_at"])
    DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="received_destination",
        current={"document_number": dispatch.document_number, "status": operation.status,
                 "quantity": sum(expected.values()), "recipient": receiver},
    )
    return operation


def _validar_conteo_lineas(dispatch, counts):
    """Valida identidad y unicidad de líneas contra despacho (nunca otra entrega)."""
    lines = list(dispatch.lines.order_by("pk"))
    expected = {line.pk: line.quantity for line in lines}
    given = {item["line_id"]: item["counted"] for item in counts}
    if not expected or len(given) != len(counts) or set(given) != set(expected):
        raise BusinessError("Registra exactamente un conteo por lote de esta entrega.")
    # Defensa en profundidad: no depender únicamente del serializer HTTP.
    # El servicio también es invocable desde tareas y procesos internos.
    if any(type(value) is not int or value < 0 for value in given.values()):
        raise BusinessError("Las cantidades recibidas deben ser enteros no negativos.")
    return expected, given


@transaction.atomic
def reportar_diferencia_llegada(operation_id, actor, *, receiver, counts, observations):
    """Registra el desacuerdo físico sin mover stock ni alterar el estado en tránsito."""
    receiver = validate_receiver_name(receiver)
    operation = _operation_locked(operation_id)
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
    )
    if dispatch.status != DistributionDispatch.Status.IN_TRANSIT:
        raise BusinessError("Solo puedes registrar diferencias de una entrega en tránsito.")
    if operation.status != DistributionOperation.Status.IN_TRANSIT:
        raise BusinessError("El estado de la entrega no corresponde a un despacho en tránsito.")
    if dispatch.arrival_incidents.filter(status=DistributionArrivalIncident.Status.OPEN).exists():
        raise BusinessError("Ya existe una incidencia pendiente de revisión para esta entrega.")
    expected, given = _validar_conteo_lineas(dispatch, counts)
    if all(given[key] == value for key, value in expected.items()):
        raise BusinessError("El conteo coincide. Puedes confirmar la recepción normalmente.")
    if len(observations.strip()) < 10 or not receiver.strip():
        raise BusinessError("Identifica al receptor y explica la diferencia (mínimo 10 caracteres).")
    snapshot = [
        {
            "line_id": key,
            "expected": expected[key],
            "counted": given[key],
            "difference": given[key] - expected[key],
        }
        for key in sorted(expected)
    ]
    incident = DistributionArrivalIncident.objects.create(
        dispatch=dispatch, receiver_name=receiver,
        observations=observations.strip(), counts_snapshot=snapshot,
        reported_by=actor,
    )
    DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="arrival_incident_opened",
        current={"incident_id": incident.pk, "document_number": dispatch.document_number,
                 "status": "open", "lines_with_difference": sum(
                     row["difference"] != 0 for row in snapshot)},
    )
    return operation, incident


@transaction.atomic
def documentar_diferencia_persistente(operation_id, actor, *, incident_id, breakdown, note):
    """Clasificación auditada B5.2, sin liquidar faltantes ni ingresar stock.

    Es una constatación de lo recibido físicamente. La regularización y
    recepción parcial requieren un movimiento específico posterior.
    """
    operation = _operation_locked(operation_id)
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
    )
    if (
        dispatch.status != DistributionDispatch.Status.IN_TRANSIT
        or operation.status != DistributionOperation.Status.IN_TRANSIT
    ):
        raise BusinessError("Solo se documentan diferencias de entregas en tránsito.")
    incident = get_object_or_404(
        DistributionArrivalIncident.objects.select_for_update(),
        pk=incident_id, dispatch=dispatch,
        status=DistributionArrivalIncident.Status.OPEN,
    )
    note = str(note or "").strip()
    if len(note) < 20:
        raise BusinessError("Explica la verificación física realizada (mínimo 20 caracteres).")
    if DistributionOperationEvent.objects.filter(
        operation=operation, action="arrival_diagnosed",
        current__incident_id=incident.pk,
    ).exists():
        raise BusinessError("La clasificación de esta incidencia ya fue documentada.")
    if any(
        type(row[key]) is not int or row[key] < 0
        for row in breakdown for key in ("conforming", "damaged", "extra")
    ):
        raise BusinessError("Solo se admiten cantidades enteras no negativas.")
    expected, observed = _validar_conteo_lineas(
        dispatch, [
            {"line_id": row["line_id"], "counted": row["conforming"] + row["damaged"] + row["extra"]}
            for row in breakdown
        ],
    )
    # Comprobar contra el conteo inicial, para no sustituir silenciosamente
    # las evidencias existentes por nuevas cantidades.
    snapshot = {row["line_id"]: row["counted"] for row in incident.counts_snapshot}
    if snapshot != observed:
        raise BusinessError(
            "El desglose no coincide con la incidencia registrada. "
            "Si hubo un nuevo conteo, debe conservarse una nueva evidencia auditada."
        )
    detail = []
    for row in sorted(breakdown, key=lambda item: item["line_id"]):
        line_id = row["line_id"]
        good, damaged, extra = row["conforming"], row["damaged"], row["extra"]
        if any(type(qty) is not int or qty < 0 for qty in (good, damaged, extra)):
            raise BusinessError("Solo se admiten cantidades enteras no negativas.")
        if good + damaged > expected[line_id]:
            raise BusinessError(
                "Las unidades conformes y dañadas no pueden superar lo despachado; "
                "registra los sobrantes por separado."
            )
        detail.append({
            "line_id": line_id, "dispatched": expected[line_id],
            "conforming": good, "damaged": damaged,
            "missing": expected[line_id] - good - damaged,
            "extra": extra,
        })
    event = DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="arrival_diagnosed",
        reason=note[:500],
        current={"incident_id": incident.pk, "details": detail,
                 "document_number": dispatch.document_number},
    )
    return operation, event


@transaction.atomic
def preparar_retorno_destino(
    operation_id, actor, *, idempotency_key, lines, reason,
):
    """B5.3: documento INTERNO de retorno sin registrar transporte ni mover stock.

    Permite contar/preparar sobrantes antes de verificar el sustento de
    transporte aplicable. No certifica la GRE, salida ni llegada física.
    """
    reason = str(reason or "").strip()
    if len(reason) < 15:
        raise BusinessError("Explica el motivo del retorno (mínimo 15 caracteres).")
    if not lines or any(
        type(row.get("line_id")) is not int
        or type(row.get("quantity")) is not int
        or row["quantity"] < 1 for row in lines
    ):
        raise BusinessError("Indica lotes y cantidades enteras positivas.")
    quantities = {row["line_id"]: row["quantity"] for row in lines}
    if len(quantities) != len(lines):
        raise BusinessError("No repitas un mismo lote.")

    operation = _operation_locked(operation_id)
    if (
        operation.mode not in (
            DistributionOperation.Mode.FAIR,
            DistributionOperation.Mode.CONSIGNMENT,
            DistributionOperation.Mode.POINT_OF_SALE,
        )
        or operation.status != DistributionOperation.Status.DELIVERED
    ):
        raise BusinessError("Solo se puede preparar el retorno de una entrega recibida.")
    if (
        operation.mode == DistributionOperation.Mode.FAIR
        and feria_compartida_entre_colegios(
            operation.destination, operation.school_id, operation_id=operation.pk,
        )
    ):
        raise BusinessError("Esta feria requiere conciliación de custodia antes del retorno.")
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
        status=DistributionDispatch.Status.RECEIVED,
    )
    if dispatch.arrival_incidents.filter(
        status=DistributionArrivalIncident.Status.OPEN,
    ).exists():
        raise BusinessError("Primero resuelve las incidencias de recepción pendientes.")
    request = {
        "key": str(idempotency_key),
        "lines": [{"line_id": key, "quantity": quantities[key]} for key in sorted(quantities)],
        "reason": reason,
    }
    existing = DistributionOperationEvent.objects.filter(
        operation=operation, action="return_prepared",
        current__key=str(idempotency_key),
    ).first()
    if existing:
        if existing.current.get("request") != request:
            raise BusinessError("Esta clave ya corresponde a otra preparación.")
        return operation, existing, False
    # Si se pulsa nuevamente «Generar», devolver la constancia vigente:
    # una nueva clave no debe producir otro documento idéntico pendiente.
    # Luego de un retorno físico real sí podría prepararse una remesa nueva.
    last_prepared = DistributionOperationEvent.objects.filter(
        operation=operation, action="return_prepared",
    ).order_by("-pk").first()
    if last_prepared and all(
        last_prepared.current.get("request", {}).get(field) == request[field]
        for field in ("lines", "reason")
    ):
        returned_after = DistributionOperationEvent.objects.filter(
            operation=operation,
            action__in=["fair_return_recorded", "consign_return_recorded", "pos_return_recorded"],
            pk__gt=last_prepared.pk,
        ).exists()
        if not returned_after:
            return operation, last_prepared, False
    dispatched = {
        line.pk: line for line in dispatch.lines.select_related("reservation").order_by("pk")
    }
    if set(quantities) - set(dispatched):
        raise BusinessError("El lote indicado no pertenece a esta entrega.")
    returned = defaultdict(int)
    for event in DistributionOperationEvent.objects.filter(
        operation=operation,
        action__in=["fair_return_recorded", "consign_return_recorded", "pos_return_recorded"],
    ):
        for row in event.current.get("lines", []):
            returned[row["line_id"]] += row["quantity"]
    entry_ids = sorted({
        dispatched[line_id].reservation.stock_entry_id for line_id in quantities
    })
    entries = list(StockEntry.objects.select_for_update().filter(pk__in=entry_ids).order_by("pk"))
    positions = posiciones_lotes(entries)
    requested_per_entry = defaultdict(int)
    for line_id, quantity in quantities.items():
        if quantity + returned[line_id] > dispatched[line_id].quantity:
            raise BusinessError("Las cantidades exceden el saldo de esta entrega.")
        requested_per_entry[dispatched[line_id].reservation.stock_entry_id] += quantity
    for entry_id, quantity in requested_per_entry.items():
        reserved = DistributionStockReservation.objects.filter(
            stock_entry_id=entry_id, source_id=operation.destination_id,
            status=DistributionStockReservation.Status.ACTIVE,
        ).aggregate(total=Sum("quantity"))["total"] or 0
        if positions.get((entry_id, operation.destination_id), 0) - reserved < quantity:
            raise BusinessError("No hay suficientes existencias libres en el destino.")
    event = DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="return_prepared",
        reason=reason[:500],
        current={
            "key": str(idempotency_key), "request": request,
            "document_number": dispatch.document_number,
            "mode": operation.mode,
            "notice": "Control interno sin traslado físico ni GRE emitida.",
        },
    )
    return operation, event, True



@transaction.atomic
def trasladar_feria_a_tienda(
    operation_id, actor, *, idempotency_key, line_id,
    destination_id, quantity, receiver_name, confirmed,
):
    """Traslado físico comprobado; liga movimiento de stock con feria y lote."""
    if confirmed is not True:
        raise BusinessError("Confirma que la tienda recibió físicamente los libros.")
    receiver_name = validate_receiver_name(receiver_name)
    operation = _operation_locked(operation_id)
    if (operation.mode != DistributionOperation.Mode.FAIR
            or operation.status != DistributionOperation.Status.DELIVERED):
        raise BusinessError("Solo puedes trasladar libros de una feria recibida.")
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(),
        operation=operation, status=DistributionDispatch.Status.RECEIVED,
    )
    request = {
        "key": str(idempotency_key), "line_id": line_id, "quantity": quantity,
        "destination_id": destination_id, "receiver_name": receiver_name,
    }
    existing = DistributionOperationEvent.objects.filter(
        operation=operation, action="fair_store_transfer",
        current__key=str(idempotency_key),
    ).first()
    if existing:
        if existing.current.get("request") != request:
            raise BusinessError("Esta clave ya corresponde a otro traslado.")
        return operation, existing, False

    from warehouse.models import WarehouseLocation
    store = WarehouseLocation.objects.filter(
        pk=destination_id, kind=WarehouseLocation.Kind.STORE, is_active=True,
    ).first()
    if store is None:
        raise BusinessError("Selecciona una tienda activa.")
    if operation.destination.kind != WarehouseLocation.Kind.FAIR:
        raise BusinessError("La entrega no pertenece a una feria física.")
    line = dispatch.lines.select_related("reservation__stock_entry").filter(
        pk=line_id,
    ).first()
    if line is None:
        raise BusinessError("El lote no pertenece a esta entrega.")
    if type(quantity) is not int or quantity < 1:
        raise BusinessError("La cantidad debe ser positiva.")
    returned = 0
    moved = 0
    for event in DistributionOperationEvent.objects.filter(
        operation=operation,
        action__in=["fair_return_recorded", "fair_store_transfer"],
    ):
        if event.action == "fair_store_transfer":
            if event.current["line_id"] == line_id:
                moved += event.current["quantity"]
        else:
            returned += sum(
                item["quantity"] for item in event.current.get("lines", [])
                if item["line_id"] == line_id
            )
    if quantity + returned + moved > line.quantity:
        raise BusinessError("No quedan suficientes libros de esta entrega en feria.")
    movement, _ = registrar_traslado(
        actor=actor, stock_entry_id=line.reservation.stock_entry_id,
        source_id=operation.destination_id, destination_id=store.pk,
        quantity=quantity, idempotency_key=idempotency_key,
        entrega_confirmada=True,
        notes=(
            f"Feria {operation.pk} / guía {dispatch.document_number} / "
            f"lote {line.pk} / recibe {receiver_name}"
        )[:500],
        linked_fair_dispatch_line_id=line.pk,
    )
    event = DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="fair_store_transfer",
        current={
            "key": str(idempotency_key), "request": request,
            "line_id": line.pk, "quantity": quantity,
            "stock_entry_id": line.reservation.stock_entry_id,
            "transfer_id": movement.pk, "destination_id": store.pk,
            "destination_name": store.name, "receiver_name": receiver_name,
            "source_document": dispatch.document_number,
            "documentation_followup_required": True,
        },
    )
    return operation, event, True


@transaction.atomic
def trasladar_lotes_feria_a_tienda(
    operation_id, actor, *, idempotency_key, destination_id,
    lines, receiver_name, confirmed,
):
    """Traslado de varios lotes en un solo acto, todo o nada.

    Reutiliza los controles por lote; si falla uno no se mueve ninguno.
    La clave de lote se deriva de la clave del grupo para poder reintentar.
    """
    if confirmed is not True:
        raise BusinessError("Confirma la recepción física de todos los libros en Tienda.")
    receiver_name = validate_receiver_name(receiver_name)
    if not lines or len(lines) > 100:
        raise BusinessError("Indica entre uno y cien lotes para este traslado.")
    ids = [line["line_id"] for line in lines]
    if len(ids) != len(set(ids)):
        raise BusinessError("Un mismo lote no puede repetirse dentro del traslado.")

    batch_lines = sorted(
        [{"line_id": line["line_id"], "quantity": line["quantity"]} for line in lines],
        key=lambda item: item["line_id"],
    )
    request = {
        "destination_id": destination_id,
        "receiver_name": receiver_name,
        "lines": batch_lines,
    }
    operation = _operation_locked(operation_id)
    existing = DistributionOperationEvent.objects.filter(
        operation=operation, action="fair_store_batch",
        current__key=str(idempotency_key),
    ).first()
    if existing:
        if existing.current.get("request") != request:
            raise BusinessError("Esta clave ya corresponde a otro traslado agrupado.")
        return operation, existing, False

    events = []
    namespace = UUID(str(idempotency_key))
    for line in batch_lines:
        operation, transfer_event, _ = trasladar_feria_a_tienda(
            operation_id, actor,
            idempotency_key=uuid5(namespace, f'fair-store-line-{line["line_id"]}'),
            line_id=line["line_id"], destination_id=destination_id,
            quantity=line["quantity"], receiver_name=receiver_name,
            confirmed=True,
        )
        events.append(transfer_event.pk)

    # Se graba únicamente si todos los movimientos fueron válidos.
    batch = DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="fair_store_batch",
        current={
            "key": str(idempotency_key), "request": request,
            "event_ids": events,
            "total": sum(item["quantity"] for item in batch_lines),
            "destination_id": destination_id,
        },
    )
    return operation, batch, True


@transaction.atomic
def registrar_retorno_fisico_feria(
    operation_id, actor, *, idempotency_key, receiver_name,
    transport_reference, lines, reason, received_confirmed,
    documentation_status="gre", documentation_note="",
):
    """B5.3: retorno físico de feria o consignación, atómico por lotes.

    Distingue registro logístico interno de sustento tributario externo.
    El registro interno nunca acredita GRE ni exoneración. No registra ventas.
    """
    if received_confirmed is not True:
        raise BusinessError("Confirma la recepción física real de los libros devueltos.")
    receiver_name = validate_receiver_name(receiver_name)
    reason = str(reason or "").strip()
    transport_reference = str(transport_reference or "").strip()
    if len(reason) < 15:
        raise BusinessError("Describe el motivo del retorno (mínimo 15 caracteres).")
    transport_reference = transport_reference.upper()
    documentation_note = str(documentation_note or "").strip()
    if documentation_status not in ("gre", "pending_review", "internal_control"):
        raise BusinessError("Estado de documentación del retorno no válido.")
    if documentation_status == "internal_control":
        if transport_reference:
            raise BusinessError("No mezcles referencia GRE con control interno.")
        documentation_note = (
            "Retorno físico registrado mediante control interno Book Express; "
            "no se ha acreditado la documentación tributaria del transporte. "
            "Jefatura debe revisar el sustento aplicable."
        )
    elif documentation_status == "gre":
        if (
            not GRE_REFERENCE_PATTERN.fullmatch(transport_reference)
            or int(transport_reference.split("-")[1]) == 0
        ):
            raise BusinessError(
                "Registra la GRE real del traslado. El ERP todavía no verifica SUNAT."
            )
        if documentation_note:
            raise BusinessError("No agregues observación pendiente a una GRE registrada.")
    else:
        if transport_reference:
            raise BusinessError("No ingreses una referencia GRE para documentación pendiente.")
        if len(documentation_note) < 40:
            raise BusinessError(
                "Para documentar libros ya recibidos sin GRE, Jefatura debe registrar "
                "una observación de al menos 40 caracteres para seguimiento tributario."
            )
    if any(
        type(item.get("quantity")) is not int or item["quantity"] < 1
        for item in lines
    ):
        raise BusinessError("Las cantidades a devolver deben ser enteros positivos.")
    quantities = {item["line_id"]: item["quantity"] for item in lines}
    if not quantities or len(quantities) != len(lines):
        raise BusinessError("Selecciona lotes distintos y cantidades positivas.")

    operation = _operation_locked(operation_id)
    if (documentation_status == "internal_control"
            and operation.mode not in (
            DistributionOperation.Mode.FAIR,
            DistributionOperation.Mode.POINT_OF_SALE,
        )):
        raise BusinessError(
            "El control interno simplificado corresponde a ferias y puntos de venta; "
            "en consignaciones revisa la documentación del traslado."
        )
    if (
        operation.mode not in (
            DistributionOperation.Mode.FAIR,
            DistributionOperation.Mode.CONSIGNMENT,
            DistributionOperation.Mode.POINT_OF_SALE,
        )
        or operation.status != DistributionOperation.Status.DELIVERED
    ):
        raise BusinessError(
            "El retorno físico requiere una distribución de feria, consignación o punto de venta recibida."
        )
    if (
        operation.mode == DistributionOperation.Mode.FAIR
        and feria_compartida_entre_colegios(
            operation.destination, operation.school_id, operation_id=operation.pk,
        )
    ):
        raise BusinessError(
            "Esta feria tiene distribuciones de colegios diferentes. "
            "Conciliación supervisada obligatoria antes de retornar existencias; "
            "no uses una devolución para corregir la ubicación histórica."
        )
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
        status=DistributionDispatch.Status.RECEIVED,
    )
    return_action = {
        DistributionOperation.Mode.FAIR: "fair_return_recorded",
        DistributionOperation.Mode.CONSIGNMENT: "consign_return_recorded",
        DistributionOperation.Mode.POINT_OF_SALE: "pos_return_recorded",
    }[operation.mode]
    if dispatch.arrival_incidents.filter(status=DistributionArrivalIncident.Status.OPEN).exists():
        raise BusinessError("Resuelve primero las incidencias pendientes de la entrega.")
    request = {
        "key": str(idempotency_key), "lines": [
            {"line_id": key, "quantity": quantities[key]} for key in sorted(quantities)
        ],
        "receiver_name": receiver_name, "transport_reference": transport_reference,
        "reason": reason,
        "documentation_status": documentation_status,
        "documentation_note": documentation_note,
    }
    existing = DistributionOperationEvent.objects.filter(
        operation=operation, action__in=["fair_return_recorded", "consign_return_recorded", "pos_return_recorded"],
        current__key=str(idempotency_key),
    ).first()
    if existing is not None:
        if existing.current.get("request") != request:
            raise BusinessError("Esta clave ya corresponde a otro retorno de mercadería.")
        return operation, existing, False

    dispatched = {
        line.pk: line
        for line in dispatch.lines.select_related("reservation__stock_entry").order_by("pk")
    }
    if set(quantities) - set(dispatched):
        raise BusinessError("Uno de los lotes no pertenece a esta entrega.")
    previous = defaultdict(int)
    for event in DistributionOperationEvent.objects.filter(
        operation=operation, action__in=["fair_return_recorded", "consign_return_recorded", "pos_return_recorded"],
    ):
        for item in event.current.get("lines", []):
            previous[item["line_id"]] += item["quantity"]
    moved_to_store = defaultdict(int)
    for event in DistributionOperationEvent.objects.filter(
        operation=operation, action="fair_store_transfer",
    ):
        moved_to_store[event.current["line_id"]] += event.current["quantity"]
    for line_id, quantity in quantities.items():
        if quantity + previous[line_id] + moved_to_store[line_id] > dispatched[line_id].quantity:
            raise BusinessError(
                "El retorno supera el saldo del lote después de los traslados a tienda."
            )

    # Bloqueo ordenado compartido con movimientos directos y cortesías.
    entry_ids = sorted({dispatched[line_id].reservation.stock_entry_id for line_id in quantities})
    entries = list(StockEntry.objects.select_for_update().filter(pk__in=entry_ids).order_by("pk"))
    positions = posiciones_lotes(entries)
    requested_by_entry = defaultdict(int)
    for line_id, quantity in quantities.items():
        requested_by_entry[dispatched[line_id].reservation.stock_entry_id] += quantity
    for entry_id, requested in requested_by_entry.items():
        if positions.get((entry_id, operation.destination_id), 0) < requested:
            raise BusinessError(
                "No hay suficientes unidades físicas en el destino para devolver. "
                "Revisa ventas, reservas y movimientos antes de confirmar."
            )
        active = DistributionStockReservation.objects.filter(
            stock_entry_id=entry_id, source_id=operation.destination_id,
            status=DistributionStockReservation.Status.ACTIVE,
        ).aggregate(total=Sum("quantity"))["total"] or 0
        if positions.get((entry_id, operation.destination_id), 0) - active < requested:
            raise BusinessError("Parte de las unidades está reservada para otra operación.")

    recorded = []
    for line_id in sorted(quantities):
        line = dispatched[line_id]
        quantity = quantities[line_id]
        movement, _ = registrar_traslado(
            actor=actor, stock_entry_id=line.reservation.stock_entry_id,
            source_id=operation.destination_id, destination_id=operation.source_id,
            quantity=quantity,
            idempotency_key=uuid5(UUID(str(idempotency_key)), str(line_id)),
            entrega_confirmada=True,
            notes=(
                f"Recepción física de retorno {dispatch.document_number}; "
                f"documentación {documentation_status}; "
                f"{transport_reference or 'PENDIENTE DE REGULARIZACIÓN DOCUMENTAL'}"
            )[:500],
        )
        recorded.append({
            "line_id": line_id, "quantity": quantity,
            "stock_entry_id": line.reservation.stock_entry_id,
            "transfer_id": movement.pk,
        })
    event = DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action=return_action,
        reason=reason[:500],
        current={
            "key": str(idempotency_key), "request": request,
            "lines": recorded, "receiver_name": receiver_name,
            "transport_reference": transport_reference,
            "documentation_status": documentation_status,
            "documentation_note": documentation_note,
            "documentation_followup_required": documentation_status != "gre",
            "mode": operation.mode,
        },
    )
    return operation, event, True


@transaction.atomic
def resolver_diferencia_por_reconteo(
    operation_id, actor, *, incident_id, counts, resolution_note,
):
    """Solo jefatura: cierra incidencia si un recuento real es totalmente conforme.

    No confirma recepción ni altera los saldos. Incidencias con diferencias
    persistentes requieren el futuro flujo de resolución y recepción parcial.
    """
    operation = _operation_locked(operation_id)
    dispatch = get_object_or_404(
        DistributionDispatch.objects.select_for_update(), operation=operation,
    )
    if dispatch.status != DistributionDispatch.Status.IN_TRANSIT:
        raise BusinessError("La entrega debe continuar en tránsito.")
    incident = get_object_or_404(
        DistributionArrivalIncident.objects.select_for_update(),
        pk=incident_id, dispatch=dispatch,
    )
    if incident.status != DistributionArrivalIncident.Status.OPEN:
        raise BusinessError("La incidencia ya está resuelta; no puede cerrarse nuevamente.")
    expected, given = _validar_conteo_lineas(dispatch, counts)
    if any(given[key] != expected[key] for key in expected):
        raise BusinessError(
            "El recuento todavía tiene diferencias. No puede cerrarse como conforme; "
            "se necesita una resolución de faltantes o daños supervisada."
        )
    if len(resolution_note.strip()) < 15:
        raise BusinessError("Explica la verificación realizada (mínimo 15 caracteres).")
    incident.status = DistributionArrivalIncident.Status.RESOLVED
    incident.resolved_by = actor
    incident.resolution_note = resolution_note.strip()
    incident.recount_snapshot = [
        {"line_id": key, "expected": expected[key], "counted": given[key]}
        for key in sorted(expected)
    ]
    incident.resolved_at = timezone.now()
    incident.save(update_fields=[
        "status", "resolved_by", "resolution_note", "recount_snapshot",
        "resolved_at", "updated_at",
    ])
    DistributionOperationEvent.objects.create(
        operation=operation, actor=actor, action="arrival_incident_closed",
        current={"incident_id": incident.pk, "document_number": dispatch.document_number,
                 "status": "resolved", "resolution": "supervised_matching_recount"},
    )
    return operation, incident
