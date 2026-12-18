"""Recepción física de mercadería independiente de pedidos y liquidaciones.

Una orden documenta lo solicitado. Las líneas validadas de recepción
documentan lo efectivamente aceptado; NO representan por sí solas stock
disponible ni pagos a proveedores.
"""
import uuid

from django.conf import settings
from pathlib import Path
from django.core.files.storage import FileSystemStorage

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Trim, Upper
from django.utils import timezone

from core.models import TimeStampedModel


class WarehouseLocation(TimeStampedModel):
    """Ubicación física o custodio externo: NO representa entradas ni cortesías.

    El catálogo no asigna implícitamente las existencias anteriores a un almacén.
    Esa vinculación requerirá conciliación de saldos en P-08.
    """

    class Kind(models.TextChoices):
        MAIN = "main", "Almacén principal"
        STORE = "store", "Tienda"
        FAIR = "fair", "Feria temporal"
        CONSIGNMENT = "consignment", "Consignación"
        OTHER = "other", "Otro depósito"

    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    address = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name", "pk"]
        permissions = [
            ("view_warehouse_locations", "Puede consultar ubicaciones de almacén"),
            ("manage_warehouse_locations", "Puede gestionar ubicaciones de almacén"),
        ]

    def __str__(self):
        return self.name


class WarehouseFairEvent(TimeStampedModel):
    """Feria individual con custodia propia; no implica traslado ni apertura SUNAT.

    Cada feria se asocia a UNA ubicación interna única de tipo FAIR. El saldo
    no se crea aquí: solo podrá llegar mediante despacho/recepción registrados.
    """

    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    idempotency_key = models.UUIDField(unique=True, editable=False)
    location = models.OneToOneField(
        WarehouseLocation, on_delete=models.PROTECT, related_name="fair_event",
    )
    name = models.CharField(max_length=150)
    venue_name = models.CharField(max_length=180)
    venue_address = models.CharField(max_length=255)
    starts_on = models.DateField()
    ends_on = models.DateField()
    responsible_name = models.CharField(max_length=180)
    notes = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_fair_events_created",
    )

    class Meta:
        ordering = ["-starts_on", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(ends_on__gte=F("starts_on")),
                name="wh_fair_dates_valid",
            ),
        ]

    def __str__(self):
        return self.name



class DirectGoodsReceipt(TimeStampedModel):
    """Guía física real, sin adopción ni orden ERP: captura controlada.

    No genera StockEntry hasta que el origen directo se integre y se apruebe
    transaccionalmente. Evita fabricar pedidos históricos.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Borrador"
        SUBMITTED = "submitted", "En revisión"
        VALIDATED = "validated", "Validada"
        CANCELLED = "cancelled", "Anulada"

    provider = models.ForeignKey(
        "catalog.Provider", on_delete=models.PROTECT,
        related_name="warehouse_direct_receipts",
    )
    guide_number = models.CharField(max_length=100)
    guide_date = models.DateField()
    received_on = models.DateField()
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DRAFT,
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_direct_receipts_created",
    )
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, related_name="warehouse_direct_receipts_validated",
    )
    validated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                Upper(Trim("guide_number")), "provider",
                condition=~Q(status="cancelled"),
                name="wh_direct_guide_provider_unique",
            ),
        ]


class DirectGoodsReceiptLine(TimeStampedModel):
    receipt = models.ForeignKey(
        DirectGoodsReceipt, on_delete=models.PROTECT, related_name="lines",
    )
    product = models.ForeignKey(
        "catalog.Product", on_delete=models.PROTECT,
        related_name="direct_receipt_lines",
    )
    location = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="direct_receipt_lines",
    )
    quantity_documented = models.PositiveIntegerField()
    quantity_physical = models.PositiveIntegerField()
    quantity_accepted = models.PositiveIntegerField()
    quantity_observed = models.PositiveIntegerField(default=0)
    unit_cost_reference = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )
    notes = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["receipt", "product", "location"],
                name="wh_direct_line_product_location_unique",
            ),
            models.CheckConstraint(
                condition=Q(quantity_physical=F("quantity_accepted") + F("quantity_observed")),
                name="wh_direct_line_physical_balance",
            ),
        ]


class DirectReceiptSchoolAllocation(TimeStampedModel):
    """Referencia del colegio destinatario; no reserva ni mueve unidades."""

    line = models.ForeignKey(
        DirectGoodsReceiptLine, on_delete=models.PROTECT,
        related_name="school_allocations",
    )
    school = models.ForeignKey(
        "crm.School", on_delete=models.PROTECT,
        related_name="direct_warehouse_allocations",
    )
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    # Referencia optativa por colegio; el personal de Almacén NO calcula
    # descuentos ni liquidaciones de las editoriales.
    unit_cost_reference = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["line", "school"], name="wh_direct_school_line_unique",
            ),
        ]


class GoodsReceipt(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Borrador"
        SUBMITTED = "submitted", "Pendiente de aprobación"
        VALIDATED = "validated", "Validada"
        CANCELLED = "cancelled", "Anulada"

    class DocumentType(models.TextChoices):
        GUIDE = "guide", "Guía de remisión"
        INVOICE = "invoice", "Factura"
        OTHER = "other", "Otro documento"

    reference = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    provider = models.ForeignKey(
        "catalog.Provider", on_delete=models.PROTECT,
        related_name="goods_receipts",
    )
    document_type = models.CharField(max_length=12, choices=DocumentType.choices)
    document_number = models.CharField(max_length=100, blank=True)
    received_on = models.DateField(default=timezone.localdate)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DRAFT,
        db_index=True,
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="goods_receipts_created",
    )
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="goods_receipts_validated", null=True, blank=True,
    )
    validated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-received_on", "-pk"]
        permissions = [
            ("view_receiving", "Puede consultar recepciones de mercadería"),
            ("manage_receiving", "Puede registrar borradores de recepción"),
            ("validate_receiving", "Puede validar recepciones de mercadería"),
        ]
        indexes = [
            models.Index(fields=["provider", "received_on"], name="wh_recept_provider_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "document_type", "document_number"],
                condition=Q(document_type="guide") & ~Q(document_number="") & ~Q(status="cancelled"),
                name="wh_unique_supplier_guide",
            ),
            # Refuerza el índice anterior: la serie/número no distingue mayúsculas
            # y minúsculas ni espacios sobrantes al principio o al final.
            models.UniqueConstraint(
                Upper(Trim("document_number")), "provider", "document_type",
                condition=Q(document_type="guide") & ~Q(document_number="") & ~Q(status="cancelled"),
                name="wh_unique_supplier_guide_ci",
            ),
        ]

    def __str__(self):
        return f"Recepción {self.pk or 'nueva'} - {self.provider_id}"


class GoodsReceiptLine(TimeStampedModel):
    receipt = models.ForeignKey(
        GoodsReceipt, on_delete=models.PROTECT, related_name="lines",
    )
    order_item = models.ForeignKey(
        "purchasing.PurchaseOrderItem", on_delete=models.PROTECT,
        related_name="receipt_lines",
    )
    quantity_arrived = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
    )
    quantity_accepted = models.PositiveIntegerField(default=0)
    quantity_observed = models.PositiveIntegerField(default=0)
    quantity_documented = models.PositiveIntegerField(null=True, blank=True)
    quantity_extra = models.PositiveIntegerField(default=0)
    notes = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["receipt", "order_item"], name="wh_line_unique_order_item",
            ),
            models.CheckConstraint(
                condition=Q(quantity_arrived__gte=1),
                name="wh_line_arrived_positive",
            ),
            models.CheckConstraint(
                condition=Q(quantity_accepted__lte=F("quantity_arrived")),
                name="wh_line_accepted_lte_arrived",
            ),
            models.CheckConstraint(
                condition=Q(quantity_observed__lte=F("quantity_arrived")),
                name="wh_line_observed_lte_arrived",
            ),
            models.CheckConstraint(
                condition=Q(quantity_arrived=F("quantity_accepted") + F("quantity_observed") + F("quantity_extra")),
                name="wh_line_quantities_balance",
            ),
        ]

    def clean(self):
        super().clean()
        if self.quantity_arrived != self.quantity_accepted + self.quantity_observed + self.quantity_extra:
            raise ValidationError(
                "Lo recibido debe ser igual a aceptado para el pedido, excedente conforme y observado."
            )
        if (self.receipt_id and self.order_item_id
                and self.receipt.provider_id != self.order_item.order.provider_id):
            raise ValidationError(
                "La editorial de la recepción no coincide con la del pedido."
            )


class GoodsReceiptEvent(TimeStampedModel):
    receipt = models.ForeignKey(
        GoodsReceipt, on_delete=models.PROTECT, related_name="events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="goods_receipt_events",
    )
    action = models.CharField(max_length=40)
    notes = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]


class ReceivingIncident(TimeStampedModel):
    """Incidencia física trazable; no mueve existencias ni modifica pedidos."""

    class Kind(models.TextChoices):
        SHORTAGE = "shortage", "Faltante frente a guía"
        NONCONFORMING = "nonconforming", "No conforme"

    class Status(models.TextChoices):
        OPEN = "open", "Pendiente"
        RESOLVED = "resolved", "Resuelta"

    receipt_line = models.ForeignKey(
        GoodsReceiptLine, on_delete=models.PROTECT, related_name="incidents",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    detected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="receiving_incidents_detected",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["receipt_line", "kind"], name="wh_incident_line_kind_unique"),
            models.CheckConstraint(condition=Q(quantity__gte=1), name="wh_incident_positive"),
        ]


def private_receiving_storage():
    """Los archivos de reclamación nunca se publican por MEDIA_URL."""
    return FileSystemStorage(location=Path(settings.BASE_DIR) / "private_receiving")


def receiving_evidence_path(instance, filename):
    suffix = Path(filename).suffix.lower()
    if suffix not in (".jpg", ".jpeg", ".png", ".webp", ".pdf"):
        suffix = ".bin"
    return f"receipt_{instance.receipt_line.receipt_id}/{uuid.uuid4().hex}{suffix}"


class ReceivingEvidence(TimeStampedModel):
    """Foto o PDF de una diferencia física, custodiado fuera del MEDIA_ROOT público."""

    class Kind(models.TextChoices):
        DAMAGED = "damaged", "Dañado o deteriorado"
        INCORRECT = "incorrect", "Libro incorrecto"
        SHORTAGE = "shortage", "Faltante frente a la guía"
        OTHER = "other", "Otra observación"

    receipt_line = models.ForeignKey(
        GoodsReceiptLine, on_delete=models.PROTECT, related_name="evidences",
    )
    kind = models.CharField(max_length=15, choices=Kind.choices)
    description = models.CharField(max_length=500)
    file = models.FileField(
        upload_to=receiving_evidence_path, storage=private_receiving_storage,
    )
    original_name = models.CharField(max_length=220)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="receiving_evidences_created",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]


class StockEntry(TimeStampedModel):
    """Ingreso físico inmutable originado en una línea de recepción validada.

    El registro por línea es único. El destino de las unidades se distingue
    por condición; no se duplica el producto ni la guía.
    """
    receipt_line = models.OneToOneField(
        GoodsReceiptLine, on_delete=models.PROTECT, related_name="stock_entry",
        null=True, blank=True,
    )
    direct_line = models.OneToOneField(
        DirectGoodsReceiptLine, on_delete=models.PROTECT,
        related_name="stock_entry", null=True, blank=True,
    )
    product = models.ForeignKey(
        "catalog.Product", on_delete=models.PROTECT, related_name="warehouse_entries",
    )
    quantity_available = models.PositiveIntegerField()
    quantity_quarantined = models.PositiveIntegerField(default=0)
    quantity_extra = models.PositiveIntegerField(default=0)
    unit_cost_snapshot = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_entries_posted",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_extra__lte=F("quantity_available")),
                name="wh_stock_extra_within_available",
            ),
            models.CheckConstraint(
                condition=(Q(receipt_line__isnull=False, direct_line__isnull=True)
                           | Q(receipt_line__isnull=True, direct_line__isnull=False)),
                name="wh_stock_exactly_one_receipt_origin",
            ),
        ]



class StockEntryLocation(TimeStampedModel):
    """Primera ubicación física comprobada de un lote de recepción.

    Un lote conserva su cantidad histórica; esta relación no suma stock.
    Los traslados parciales futuros usarán su propio libro de movimientos.
    Las existencias anteriores quedan sin asignar hasta una conciliación.
    """

    class Origin(models.TextChoices):
        RECEIPT = "receipt", "Recepción con ubicación principal"
        RECONCILIATION = "reconciliation", "Conciliación física inicial"

    stock_entry = models.OneToOneField(
        StockEntry, on_delete=models.PROTECT, related_name="initial_location",
    )
    location = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="initial_stock_entries",
    )
    origin = models.CharField(max_length=20, choices=Origin.choices)
    available_at_assignment = models.PositiveIntegerField(default=0)
    observed_at_assignment = models.PositiveIntegerField(default=0)
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="stock_locations_assigned",
    )
    notes = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class StockMovement(TimeStampedModel):
    """Salida inmutable desde una entrada documental de stock.

    quantity_delta es negativo para cortesías. El saldo no modifica la entrada
    histórica: ingreso conforme más movimientos de la misma entrada.
    """
    class Kind(models.TextChoices):
        COURTESY = "courtesy", "Cortesía a colegio"

    source_entry = models.ForeignKey(
        StockEntry, on_delete=models.PROTECT, related_name="movements",
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    quantity_delta = models.IntegerField()
    school = models.ForeignKey(
        "crm.School", on_delete=models.PROTECT, related_name="stock_movements",
    )
    recipient_name = models.CharField(max_length=200)
    recipient_role = models.CharField(max_length=80)
    notes = models.CharField(max_length=500, blank=True)
    unit_cost_snapshot = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )
    idempotency_key = models.UUIDField(unique=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="stock_movements_created",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        permissions = [
            ("view_stock_movements", "Puede consultar movimientos de stock"),
            ("manage_stock_courtesies", "Puede registrar cortesías desde almacén"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_delta__lt=0), name="wh_stock_movement_negative",
            ),
        ]
        indexes = [
            models.Index(fields=["source_entry", "created_at"], name="wh_move_entry_date_idx"),
        ]


class StockTransferBatch(TimeStampedModel):
    """Operación atómica de traslado de una guía, con idempotencia de grupo."""

    idempotency_key = models.UUIDField(unique=True)
    receipt = models.ForeignKey(
        GoodsReceipt, on_delete=models.PROTECT, related_name="transfer_batches",
    )
    source = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="transfer_batches_dispatched",
    )
    destination = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="transfer_batches_received",
    )
    request_hash = models.CharField(max_length=64)
    notes = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_transfer_batches_created",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]


class StockTransfer(TimeStampedModel):
    """Movimiento confirmado de un lote entre ubicaciones. No altera el stock global."""

    stock_entry = models.ForeignKey(
        StockEntry, on_delete=models.PROTECT, related_name="transfers",
    )
    batch = models.ForeignKey(
        StockTransferBatch, on_delete=models.PROTECT,
        related_name="transfers", null=True, blank=True,
    )
    source = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="transfers_dispatched",
    )
    destination = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="transfers_received",
    )
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    idempotency_key = models.UUIDField(unique=True)
    notes = models.CharField(max_length=500, blank=True)
    unit_cost_snapshot = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_transfers_created",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        permissions = [
            ("view_stock_transfers", "Puede consultar traslados de mercadería"),
            ("manage_stock_transfers", "Puede registrar traslados de mercadería"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gte=1), name="wh_transfer_quantity_positive",
            ),
            models.CheckConstraint(
                condition=~Q(source=F("destination")), name="wh_transfer_distinct_locations",
            ),
        ]



class InternalStockRequest(TimeStampedModel):
    """Solicitud para preparar mercadería, NO reserva ni movimiento de inventario."""

    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Pendiente de aprobación"
        APPROVED = "approved", "Aprobada para preparación"
        REJECTED = "rejected", "Rechazada"
        CANCELLED = "cancelled", "Anulada"

    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    idempotency_key = models.UUIDField(unique=True)
    request_hash = models.CharField(max_length=64)
    source = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="stock_requests_origin",
    )
    destination = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="stock_requests_destination",
    )
    operation_name = models.CharField(max_length=180, blank=True)
    school = models.ForeignKey(
        "crm.School", on_delete=models.PROTECT, null=True, blank=True,
        related_name="warehouse_internal_requests",
    )
    responsible_name = models.CharField(max_length=180)
    needed_on = models.DateField(null=True, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices,
        default=Status.SUBMITTED, db_index=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="stock_requests_created",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, related_name="stock_requests_approved",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        permissions = [
            ("view_internal_stock_requests", "Puede consultar solicitudes internas"),
            ("manage_internal_stock_requests", "Puede registrar solicitudes internas"),
            ("approve_internal_stock_requests", "Puede aprobar solicitudes internas"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(source=F("destination")),
                name="wh_req_distinct_locations",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "created_at"],
                name="wh_req_status_date_idx",
            ),
        ]


class InternalStockRequestItem(TimeStampedModel):
    request = models.ForeignKey(
        InternalStockRequest, on_delete=models.PROTECT, related_name="items",
    )
    product = models.ForeignKey(
        "catalog.Product", on_delete=models.PROTECT,
        related_name="internal_stock_request_items",
    )
    product_name_snapshot = models.CharField(max_length=250)
    product_code_snapshot = models.CharField(max_length=100, blank=True)
    quantity_requested = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
    )

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["request", "product"], name="wh_req_item_unique_product",
            ),
            models.CheckConstraint(
                condition=Q(quantity_requested__gte=1),
                name="wh_req_item_positive",
            ),
        ]


class InternalStockRequestEvent(TimeStampedModel):
    """Registro de cambios, solamente agregado por el servicio de negocio."""

    request = models.ForeignKey(
        InternalStockRequest, on_delete=models.PROTECT,
        related_name="events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="stock_request_events",
    )
    action = models.CharField(max_length=30)
    from_status = models.CharField(max_length=20, blank=True)
    to_status = models.CharField(max_length=20)
    note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]


class DistributionOperation(TimeStampedModel):
    """Plan logístico independiente de la modalidad original de adopción.

    Planificar o cambiar la modalidad no reserva, traslada ni vende unidades.
    """

    class Mode(models.TextChoices):
        POINT_OF_SALE = "point_of_sale", "Punto de venta"
        FAIR = "fair", "Feria"
        CONSIGNMENT = "consignment", "Consignación"

    class Status(models.TextChoices):
        PLANNED = "planned", "Por preparar"
        RESERVED = "reserved", "Existencias reservadas"
        PREPARED = "prepared", "Preparada"
        IN_TRANSIT = "in_transit", "En tránsito"
        DELIVERED = "delivered", "Recibida en destino"
        CANCELLED = "cancelled", "Anulada"

    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    idempotency_key = models.UUIDField(unique=True)
    adoption = models.ForeignKey(
        "crm.Adoption", on_delete=models.PROTECT, null=True, blank=True,
        related_name="warehouse_distribution_operations",
    )
    internal_request = models.OneToOneField(
        InternalStockRequest, on_delete=models.PROTECT, null=True, blank=True,
        related_name="distribution_operation",
    )
    school = models.ForeignKey(
        "crm.School", on_delete=models.PROTECT, null=True, blank=True,
        related_name="warehouse_distribution_operations",
    )
    source = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="distribution_operations_origin",
    )
    destination = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT,
        related_name="distribution_operations_destination",
    )
    original_mode = models.CharField(max_length=20, choices=Mode.choices, blank=True)
    mode = models.CharField(max_length=20, choices=Mode.choices)
    operation_name = models.CharField(max_length=180)
    responsible_name = models.CharField(max_length=180)
    scheduled_on = models.DateField(null=True, blank=True)
    scheduled_until = models.DateField(null=True, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PLANNED)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="distribution_operations_created",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        permissions = [
            ("view_distribution_operations", "Puede consultar distribución de mercadería"),
            ("manage_distribution_operations", "Puede planificar y modificar distribución"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(source=F("destination")),
                name="wh_distribution_locations_differ",
            ),
            models.CheckConstraint(
                condition=(
                    Q(adoption__isnull=False, internal_request__isnull=True)
                    | Q(adoption__isnull=True, internal_request__isnull=False)
                ),
                name="wh_distribution_exactly_one_origin",
            ),
        ]


class DistributionOperationLine(TimeStampedModel):
    """Cantidad solicitada por adopción; no equivale a cantidad preparada."""

    operation = models.ForeignKey(
        DistributionOperation, on_delete=models.PROTECT, related_name="items",
    )
    product = models.ForeignKey(
        "catalog.Product", on_delete=models.PROTECT,
        related_name="distribution_operation_lines",
    )
    product_name_snapshot = models.CharField(max_length=250)
    quantity_planned = models.PositiveIntegerField(validators=[MinValueValidator(1)])

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "product"], name="wh_distribution_item_unique",
            ),
            models.CheckConstraint(
                condition=Q(quantity_planned__gte=1),
                name="wh_distribution_quantity_positive",
            ),
        ]


class DistributionOperationEvent(TimeStampedModel):
    """Auditoría inmutable de planificación, cambio o anulación."""

    operation = models.ForeignKey(
        DistributionOperation, on_delete=models.PROTECT, related_name="events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="distribution_operation_events",
    )
    action = models.CharField(max_length=24)
    reason = models.CharField(max_length=500, blank=True)
    previous = models.JSONField(default=dict, blank=True)
    current = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]


class DistributionStockReservation(TimeStampedModel):
    """Separación de unidades físicas por lote y operación; NO es despacho."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Reservada"
        RELEASED = "released", "Liberada"

    operation = models.ForeignKey(
        DistributionOperation, on_delete=models.PROTECT,
        related_name="stock_reservations",
    )
    stock_entry = models.ForeignKey(
        StockEntry, on_delete=models.PROTECT, related_name="distribution_reservations",
    )
    source = models.ForeignKey(
        WarehouseLocation, on_delete=models.PROTECT, related_name="distribution_reservations",
    )
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.ACTIVE, db_index=True,
    )
    reserved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_reservations_created",
    )
    counted_quantity = models.PositiveIntegerField(null=True, blank=True)
    counted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, related_name="warehouse_reservations_counted",
    )
    counted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["stock_entry_id", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "stock_entry"], name="wh_prep_unique_entry",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gte=1), name="wh_prep_positive_quantity",
            ),
        ]


class DistributionTransportDraft(TimeStampedModel):
    """Datos PRELIMINARES para sustento del traslado; no es una GRE emitida.

    La emisión, CDR y consulta SUNAT deben ocurrir en un servicio oficial
    separado, antes del despacho efectivo. Nunca marcar como aceptada aquí.
    """

    class Mode(models.TextChoices):
        PRIVATE = "private", "Transporte privado"
        PUBLIC = "public", "Transporte público"

    class Reason(models.TextChoices):
        CONSIGNMENT = "consignment", "Consignación"
        COMPANY_TRANSFER = "company_transfer", "Entre establecimientos"
        ITINERANT = "itinerant", "Traslado por emisor itinerante"
        SALE = "sale", "Venta"
        OTHER = "other", "Otro motivo (verificar)"

    operation = models.OneToOneField(
        DistributionOperation, on_delete=models.PROTECT,
        related_name="transport_draft",
    )
    issuer_ruc = models.CharField(max_length=11, blank=True)
    departure_address = models.CharField(max_length=300, blank=True)
    destination_address = models.CharField(max_length=300, blank=True)
    destination_id_number = models.CharField(max_length=20, blank=True)
    destination_name = models.CharField(max_length=180, blank=True)
    transport_mode = models.CharField(max_length=10, choices=Mode.choices, blank=True)
    transfer_reason = models.CharField(max_length=30, choices=Reason.choices, blank=True)
    departure_on = models.DateField(null=True, blank=True)
    license_plate = models.CharField(max_length=15, blank=True)
    driver_document = models.CharField(max_length=20, blank=True)
    driver_license = models.CharField(max_length=30, blank=True)
    carrier_ruc = models.CharField(max_length=11, blank=True)
    gross_weight_kg = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
        validators=[MinValueValidator(0.001)],
    )
    notes = models.CharField(max_length=500, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_transport_drafts_updated",
    )

    class Meta:
        ordering = ["-updated_at"]



class DistributionDispatch(TimeStampedModel):
    """Salida interna de una entrega preparada, con recepción física separada.

    El comprobante interno NO es GRE, ni certifica aceptación SUNAT.
    """

    class Status(models.TextChoices):
        DOCUMENTED = "documented", "Orden interna preparada"
        IN_TRANSIT = "in_transit", "Despachada, en tránsito"
        RECEIVED = "received", "Recepción confirmada"

    class Evidence(models.TextChoices):
        EXTERNAL_GUIDE = "external_guide", "GRE emitida y verificada externamente"
        EXCEPTION = "exception", "Excepción legal documentada"
        SIMULATION = "simulation", "Simulación de desarrollo (sin transporte real)"
        INTERNAL_CONTROL = "internal_control", "Control interno (documentación externa pendiente)"

    operation = models.OneToOneField(
        DistributionOperation, on_delete=models.PROTECT, related_name="dispatch",
    )
    idempotency_key = models.UUIDField(unique=True)
    document_number = models.CharField(max_length=40, unique=True, blank=True)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DOCUMENTED,
    )
    document_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_dispatch_docs_created",
    )
    evidence_kind = models.CharField(max_length=20, choices=Evidence.choices, blank=True)
    external_guide_reference = models.CharField(max_length=120, blank=True)
    exception_justification = models.CharField(max_length=500, blank=True)
    dispatched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_dispatches_confirmed", null=True, blank=True,
    )
    dispatched_at = models.DateTimeField(null=True, blank=True)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_dispatch_receipts_confirmed", null=True, blank=True,
    )
    recipient_name = models.CharField(max_length=180, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    notes = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class DistributionDispatchLine(TimeStampedModel):
    """Lote y cantidad congelados para la salida interna; no duplica StockEntry."""

    dispatch = models.ForeignKey(
        DistributionDispatch, on_delete=models.PROTECT, related_name="lines",
    )
    reservation = models.OneToOneField(
        DistributionStockReservation, on_delete=models.PROTECT,
        related_name="dispatch_line",
    )
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gte=1), name="wh_dispatch_line_positive",
            ),
        ]


class DistributionArrivalIncident(TimeStampedModel):
    """Diferencia física detectada al recibir una entrega en destino.

    Documentar una diferencia NO cambia stock ni completa la recepción.
    Solo se cierra tras un recuento conforme supervisado; la resolución de
    faltantes/daños reales con ingreso parcial requiere un flujo separado.
    """

    class Status(models.TextChoices):
        OPEN = "open", "Pendiente de revisión"
        RESOLVED = "resolved", "Recuento conforme supervisado"

    dispatch = models.ForeignKey(
        DistributionDispatch, on_delete=models.PROTECT,
        related_name="arrival_incidents",
    )
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.OPEN,
        db_index=True,
    )
    receiver_name = models.CharField(max_length=180)
    observations = models.CharField(max_length=1000)
    counts_snapshot = models.JSONField(default=list)
    reported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_arrival_incidents_reported",
    )
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="warehouse_arrival_incidents_resolved",
        blank=True, null=True,
    )
    resolution_note = models.CharField(max_length=1000, blank=True)
    recount_snapshot = models.JSONField(default=list)
    resolved_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["dispatch"],
                condition=Q(status="open"),
                name="wh_one_open_arrival_incident",
            ),
        ]
