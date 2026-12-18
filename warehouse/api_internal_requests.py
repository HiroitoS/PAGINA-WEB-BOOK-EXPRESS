"""Solicitudes internas de mercadería: autorización sin reservas ni salida de stock."""
import hashlib
import json
from uuid import NAMESPACE_URL, uuid5
from django.core.paginator import EmptyPage, Paginator
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from accounts.permissions import usuario_tiene_permiso
from catalog.models import Product
from crm.models import School
from django.core.exceptions import ValidationError as DjangoValidationError
from warehouse.destination_policy import validar_destino_logistico
from warehouse.models import (
    InternalStockRequest, InternalStockRequestEvent, InternalStockRequestItem,
    DistributionOperation, DistributionOperationLine, DistributionOperationEvent,
    WarehouseLocation,
)


class RequestLineInput(serializers.Serializer):
    product_id = serializers.PrimaryKeyRelatedField(
        source="product", queryset=Product.objects.filter(is_active=True),
    )
    quantity = serializers.IntegerField(min_value=1, max_value=100000)


class RequestInput(serializers.Serializer):
    idempotency_key = serializers.UUIDField()
    source_id = serializers.PrimaryKeyRelatedField(
        source="source", queryset=WarehouseLocation.objects.filter(is_active=True),
    )
    destination_id = serializers.PrimaryKeyRelatedField(
        source="destination", queryset=WarehouseLocation.objects.filter(is_active=True),
    )
    school_id = serializers.PrimaryKeyRelatedField(
        source="school", queryset=School.objects.all(),
        required=False, allow_null=True,
    )
    responsible_name = serializers.CharField(max_length=180, trim_whitespace=True)
    operation_name = serializers.CharField(
        max_length=180, allow_blank=True, required=False, trim_whitespace=True,
    )
    needed_on = serializers.DateField(required=False, allow_null=True)
    notes = serializers.CharField(max_length=500, allow_blank=True, required=False)
    items = RequestLineInput(many=True, allow_empty=False)

    def validate_items(self, value):
        if len(value) > 100:
            raise serializers.ValidationError("Selecciona como máximo 100 libros por solicitud.")
        ids = [line["product"].pk for line in value]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("No repitas el mismo libro. Ajusta su cantidad.")
        return value

    def validate(self, attrs):
        if attrs["source"] == attrs["destination"]:
            raise serializers.ValidationError({
                "destination_id": "Selecciona un destino diferente del almacén de origen.",
            })
        if (
            attrs["destination"].kind in (
                WarehouseLocation.Kind.FAIR,
                WarehouseLocation.Kind.CONSIGNMENT,
            )
            and not attrs.get("operation_name", "").strip()
        ):
            raise serializers.ValidationError({
                "operation_name": "Indica la feria o el colegio que recibirá la mercadería.",
            })
        if not attrs["responsible_name"].strip():
            raise serializers.ValidationError({
                "responsible_name": "Indica quién recibirá o gestionará el pedido.",
            })
        if attrs.get("school") and attrs["destination"].kind in (
            WarehouseLocation.Kind.FAIR, WarehouseLocation.Kind.CONSIGNMENT,
        ):
            try:
                validar_destino_logistico(
                    destination=attrs["destination"],
                    mode=(
                        DistributionOperation.Mode.FAIR
                        if attrs["destination"].kind == WarehouseLocation.Kind.FAIR
                        else DistributionOperation.Mode.CONSIGNMENT
                    ),
                    school_id=attrs["school"].pk,
                )
            except DjangoValidationError as exc:
                raise serializers.ValidationError({"destination_id": exc.messages}) from exc
        return attrs


class RequestLineOutput(serializers.ModelSerializer):
    product_id = serializers.IntegerField(read_only=True)
    class Meta:
        model = InternalStockRequestItem
        fields = ("id", "product_id", "product_name_snapshot",
                  "product_code_snapshot", "quantity_requested")


class RequestEventOutput(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = InternalStockRequestEvent
        fields = ("id", "action", "from_status", "to_status",
                  "note", "actor_name", "created_at")

    def get_actor_name(self, obj):
        return obj.actor.get_full_name().strip() or obj.actor.get_username()


class RequestOutput(serializers.ModelSerializer):
    items = RequestLineOutput(many=True, read_only=True)
    events = RequestEventOutput(many=True, read_only=True)
    source_name = serializers.CharField(source="source.name", read_only=True)
    destination_name = serializers.CharField(source="destination.name", read_only=True)
    school_id = serializers.IntegerField(read_only=True)
    school_name = serializers.SerializerMethodField()
    distribution_operation_id = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()
    reference = serializers.UUIDField(read_only=True)

    class Meta:
        model = InternalStockRequest
        fields = (
            "id", "reference", "idempotency_key", "source", "source_name", "destination",
            "destination_name", "school_id", "school_name",
            "distribution_operation_id", "operation_name", "responsible_name",
            "needed_on", "notes", "status", "created_at", "updated_at",
            "approved_at", "created_by", "approved_by", "created_by_name", "approved_by_name", "items", "events",
        )

    def get_school_name(self, obj):
        return obj.school.name if obj.school_id else ""

    def get_distribution_operation_id(self, obj):
        operation = getattr(obj, "distribution_operation", None)
        return operation.pk if operation is not None else None

    def get_created_by_name(self, obj):
        return obj.created_by.get_full_name().strip() or obj.created_by.get_username()

    def get_approved_by_name(self, obj):
        if not obj.approved_by_id:
            return ""
        return obj.approved_by.get_full_name().strip() or obj.approved_by.get_username()


class InternalRequestViewSet(viewsets.ViewSet):
    """La aprobación NO modifica existencias; solo autoriza la preparación."""

    def _require(self, user, codename):
        if not usuario_tiene_permiso(user, f"warehouse.{codename}"):
            raise PermissionDenied("No tienes autorización para realizar esta operación.")

    def _queryset(self):
        return InternalStockRequest.objects.select_related(
            "source", "destination", "school", "created_by", "approved_by",
        ).prefetch_related("items", "events__actor")

    def _get(self, pk):
        from django.shortcuts import get_object_or_404
        return get_object_or_404(self._queryset(), pk=pk)

    def list(self, request):
        self._require(request.user, "view_internal_stock_requests")
        qs = self._queryset()
        state = request.query_params.get("status", "").strip()
        if state:
            if state not in InternalStockRequest.Status.values:
                raise ValidationError({"status": "Selecciona un estado válido."})
            qs = qs.filter(status=state)
        page = request.query_params.get("page", "1")
        if not page.isdecimal() or int(page) < 1:
            raise ValidationError({"page": "Página no válida."})
        pages = Paginator(qs, 20)
        try:
            current = pages.page(int(page))
        except EmptyPage:
            current = []
        return Response({
            "count": pages.count, "pages": max(1, pages.num_pages),
            "results": RequestOutput(current, many=True).data,
        })

    def retrieve(self, request, pk=None):
        self._require(request.user, "view_internal_stock_requests")
        return Response(RequestOutput(self._get(pk)).data)

    @action(detail=False, methods=["get"], url_path="ubicaciones")
    def locations(self, request):
        self._require(request.user, "view_internal_stock_requests")
        locations = list(
            WarehouseLocation.objects.filter(is_active=True)
            .select_related("fair_event").order_by("name", "pk")
        )
        restricted = [
            loc.pk for loc in locations
            if loc.kind in (
                WarehouseLocation.Kind.FAIR, WarehouseLocation.Kind.CONSIGNMENT,
            )
        ]
        school_by_location = {loc_id: set() for loc_id in restricted}
        for location_id, school_id in DistributionOperation.objects.filter(
            destination_id__in=restricted,
        ).exclude(status=DistributionOperation.Status.CANCELLED).exclude(
            school_id__isnull=True,
        ).values_list("destination_id", "school_id").distinct():
            school_by_location[location_id].add(school_id)
        return Response([
            {
                "id": item.pk, "name": item.name, "kind": item.kind,
                "fair_event_id": (
                    item.fair_event.pk if getattr(item, "fair_event", None) else None
                ),
                "assigned_school_ids": sorted(school_by_location.get(item.pk, [])),
            }
            for item in locations
            if item.kind != WarehouseLocation.Kind.FAIR
            or getattr(item, "fair_event", None) is not None
        ])

    @action(detail=False, methods=["get"], url_path="colegios")
    def schools(self, request):
        self._require(request.user, "view_internal_stock_requests")
        query = request.query_params.get("q", "").strip()
        if len(query) < 2 or len(query) > 100:
            raise ValidationError({"q": "Escribe entre 2 y 100 caracteres para buscar colegios."})
        qs = School.objects.filter(name__icontains=query).order_by("name", "pk")[:25]
        return Response([{"id": school.pk, "name": school.name} for school in qs])

    @action(detail=False, methods=["get"], url_path="productos")
    def products(self, request):
        self._require(request.user, "view_internal_stock_requests")
        q = request.query_params.get("q", "").strip()
        if len(q) < 2 or len(q) > 100:
            raise ValidationError({"q": "Escribe entre 2 y 100 caracteres para buscar libros."})
        results = Product.objects.filter(is_active=True).filter(
            Q(name__icontains=q) | Q(code__icontains=q)
            | Q(provider__name__icontains=q)
        ).select_related("provider").order_by("name", "pk")[:20]
        return Response([
            {
                "id": product.pk,
                "name": product.name,
                "code": product.code,
                "editorial": product.provider.name,
            }
            for product in results
        ])

    def create(self, request):
        self._require(request.user, "manage_internal_stock_requests")
        serializer = RequestInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        items = values.pop("items")
        request_key = values.pop("idempotency_key")
        canonical_data = {
            "source_id": values["source"].pk,
            "destination_id": values["destination"].pk,
            "operation_name": values.get("operation_name", ""),
            "responsible_name": values["responsible_name"],
            "needed_on": values.get("needed_on").isoformat() if values.get("needed_on") else "",
            "notes": values.get("notes", ""),
            "items": sorted(
                [(row["product"].pk, row["quantity"]) for row in items],
            ),
        }
        # Compatibilidad con claves de idempotencia anteriores a la vinculación
        # opcional del colegio: el JSON antiguo no incluía "school_id".
        if values.get("school"):
            canonical_data["school_id"] = values["school"].pk
        canonical = json.dumps(canonical_data, sort_keys=True, ensure_ascii=False)
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with transaction.atomic():
            record, created = InternalStockRequest.objects.get_or_create(
                idempotency_key=request_key,
                defaults={
                    **values, "request_hash": fingerprint, "created_by": request.user,
                },
            )
            if record.created_by_id != request.user.pk or record.request_hash != fingerprint:
                raise ValidationError({
                    "detail": "Los datos de esta solicitud cambiaron. Inicia una nueva solicitud para continuar.",
                })
            if created:
                InternalStockRequestItem.objects.bulk_create([
                    InternalStockRequestItem(
                        request=record, product=row["product"],
                        product_name_snapshot=row["product"].name,
                        product_code_snapshot=row["product"].code,
                        quantity_requested=row["quantity"],
                    )
                    for row in items
                ])
                InternalStockRequestEvent.objects.create(
                    request=record, actor=request.user,
                    action="created", to_status=record.status,
                    note="Solicitud registrada para revisión.",
                )
        return Response(
            RequestOutput(self._get(record.pk)).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def _transition(self, request, pk, action_name):
        permission = (
            "approve_internal_stock_requests"
            if action_name in ("approved", "rejected")
            else "manage_internal_stock_requests"
        )
        self._require(request.user, permission)
        note = str(request.data.get("note", "")).strip()
        if len(note) > 500:
            raise ValidationError({"note": "La observación no puede superar 500 caracteres."})
        if action_name == "rejected" and len(note) < 5:
            raise ValidationError({"note": "Indica el motivo de rechazo."})
        with transaction.atomic():
            from django.shortcuts import get_object_or_404
            record = get_object_or_404(
                InternalStockRequest.objects.select_for_update(), pk=pk,
            )
            if record.status != InternalStockRequest.Status.SUBMITTED:
                raise ValidationError({
                    "detail": "Esta solicitud ya fue atendida y no puede modificarse.",
                })
            if action_name == "cancelled" and (
                record.created_by_id != request.user.pk
                and not usuario_tiene_permiso(
                    request.user, "warehouse.approve_internal_stock_requests",
                )
            ):
                raise PermissionDenied("Solo quien registró la solicitud o un responsable autorizado puede anularla.")
            previous = record.status
            record.status = action_name
            if action_name == "approved":
                record.approved_by = request.user
                record.approved_at = timezone.now()
            record.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
            InternalStockRequestEvent.objects.create(
                request=record, actor=request.user,
                action=action_name, from_status=previous,
                to_status=record.status, note=note,
            )
        return Response(RequestOutput(self._get(record.pk)).data)

    @action(detail=True, methods=["post"], url_path="crear-entrega")
    def create_distribution(self, request, pk=None):
        """Convierte una solicitud aprobada en una entrega logística sin CRM."""
        self._require(request.user, "manage_distribution_operations")
        from django.shortcuts import get_object_or_404

        with transaction.atomic():
            source_request = get_object_or_404(
                InternalStockRequest.objects.select_for_update(of=("self",)).select_related(
                    "source", "destination", "school",
                ), pk=pk,
            )
            if source_request.status != InternalStockRequest.Status.APPROVED:
                raise ValidationError({"detail": "Primero aprueba la solicitud interna."})
            existing = DistributionOperation.objects.filter(
                internal_request=source_request,
            ).first()
            if existing:
                return Response({
                    "operation_id": existing.pk, "status": existing.status,
                    "created": False,
                })
            mode_for_kind = {
                WarehouseLocation.Kind.FAIR: DistributionOperation.Mode.FAIR,
                WarehouseLocation.Kind.CONSIGNMENT: DistributionOperation.Mode.CONSIGNMENT,
                WarehouseLocation.Kind.STORE: DistributionOperation.Mode.POINT_OF_SALE,
            }
            mode = mode_for_kind.get(source_request.destination.kind)
            if not mode:
                raise ValidationError({
                    "destination_id": "Para esta entrega el destino debe ser Feria, Consignación o Punto de venta.",
                })
            if mode in (DistributionOperation.Mode.FAIR,
                        DistributionOperation.Mode.CONSIGNMENT) and not source_request.school_id:
                raise ValidationError({
                    "school_id": "Selecciona un colegio antes de preparar mercadería para feria o consignación.",
                })
            if mode == DistributionOperation.Mode.FAIR and not hasattr(
                source_request.destination, "fair_event",
            ):
                raise ValidationError({
                    "destination_id": "Selecciona una feria específica, no una ubicación genérica.",
                })
            if not source_request.source.is_active or not source_request.destination.is_active:
                raise ValidationError({"detail": "El almacén de origen y destino deben estar activos."})
            try:
                validar_destino_logistico(
                    destination=source_request.destination,
                    mode=mode,
                    school_id=source_request.school_id,
                )
            except DjangoValidationError as exc:
                raise ValidationError({"destination_id": exc.messages}) from exc

            items = list(source_request.items.select_related("product").order_by("pk"))
            if not items:
                raise ValidationError({"detail": "La solicitud no contiene productos."})
            record = DistributionOperation.objects.create(
                idempotency_key=uuid5(NAMESPACE_URL, f"warehouse-internal-request:{source_request.reference}"),
                internal_request=source_request,
                adoption=None,
                school=source_request.school,
                mode=mode, original_mode="",
                source=source_request.source, destination=source_request.destination,
                operation_name=source_request.operation_name or (
                    f"Reposición · {source_request.destination.name}"
                )[:180],
                responsible_name=source_request.responsible_name,
                scheduled_on=source_request.needed_on,
                notes=source_request.notes,
                created_by=request.user,
            )
            DistributionOperationLine.objects.bulk_create([
                DistributionOperationLine(
                    operation=record, product=item.product,
                    product_name_snapshot=item.product_name_snapshot,
                    quantity_planned=item.quantity_requested,
                ) for item in items
            ])
            DistributionOperationEvent.objects.create(
                operation=record, actor=request.user, action="created",
                current={"internal_request_id": source_request.pk,
                         "status": record.status,
                         "source_id": record.source_id,
                         "destination_id": record.destination_id},
            )
            InternalStockRequestEvent.objects.create(
                request=source_request, actor=request.user,
                action="delivery_created",
                from_status=source_request.status,
                to_status=source_request.status,
                note=f"Preparación logística N.º {record.pk} vinculada.",
            )
        return Response({
            "operation_id": record.pk, "status": record.status,
            "created": True,
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="aprobar")
    def approve(self, request, pk=None):
        return self._transition(request, pk, InternalStockRequest.Status.APPROVED)

    @action(detail=True, methods=["post"], url_path="rechazar")
    def reject(self, request, pk=None):
        return self._transition(request, pk, InternalStockRequest.Status.REJECTED)

    @action(detail=True, methods=["post"], url_path="anular")
    def cancel(self, request, pk=None):
        return self._transition(request, pk, InternalStockRequest.Status.CANCELLED)
