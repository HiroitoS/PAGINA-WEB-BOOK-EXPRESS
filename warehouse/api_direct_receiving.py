"""Guías recibidas sin pedido ERP: captura, revisión y consulta.

Deliberadamente NO permite aprobar ni contabilizar stock hasta completar
el origen directo en el libro de existencias y sus reportes.
"""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from accounts.permissions import usuario_tiene_permiso
from catalog.models import Provider
from warehouse.direct_receiving import (
    crear_ingreso_directo, actualizar_ingreso_directo, solicitar_aprobacion_directa,
    devolver_guia_directa, validar_ingreso_directo,
)
from warehouse.models import DirectGoodsReceipt


class SchoolSplitInput(serializers.Serializer):
    school_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1)
    unit_cost_reference = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=0,
        required=False, allow_null=True,
    )


class DirectLineInput(serializers.Serializer):
    product_id = serializers.IntegerField(min_value=1)
    location_id = serializers.IntegerField(min_value=1)
    quantity_documented = serializers.IntegerField(min_value=0)
    quantity_physical = serializers.IntegerField(min_value=1)
    quantity_accepted = serializers.IntegerField(min_value=0)
    quantity_observed = serializers.IntegerField(min_value=0)
    unit_cost_reference = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=0,
        required=False, allow_null=True,
    )
    notes = serializers.CharField(max_length=500, allow_blank=True, required=False)
    schools = SchoolSplitInput(many=True, required=False)

    def validate(self, values):
        if values["quantity_physical"] != values["quantity_accepted"] + values["quantity_observed"]:
            raise serializers.ValidationError(
                "La cantidad física debe coincidir con las conformes más las observadas."
            )
        if sum(row["quantity"] for row in values.get("schools", [])) > values["quantity_accepted"]:
            raise serializers.ValidationError(
                "La distribución por colegio no puede superar las unidades conformes."
            )
        return values


class DirectReceiptInput(serializers.Serializer):
    provider_id = serializers.IntegerField(min_value=1)
    guide_number = serializers.CharField(max_length=100, trim_whitespace=True)
    guide_date = serializers.DateField()
    received_on = serializers.DateField()
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    lines = DirectLineInput(many=True, allow_empty=False, max_length=500)


class SchoolSplitOutput(serializers.Serializer):
    school_id = serializers.IntegerField()
    school = serializers.CharField(source="school.name")
    quantity = serializers.IntegerField()
    unit_cost_reference = serializers.DecimalField(max_digits=12, decimal_places=2)


class DirectLineOutput(serializers.Serializer):
    id = serializers.IntegerField()
    product_id = serializers.IntegerField()
    product = serializers.CharField(source="product.name")
    code = serializers.CharField(source="product.code")
    location_id = serializers.IntegerField()
    location = serializers.CharField(source="location.name")
    quantity_documented = serializers.IntegerField()
    quantity_physical = serializers.IntegerField()
    quantity_accepted = serializers.IntegerField()
    quantity_observed = serializers.IntegerField()
    unit_cost_reference = serializers.DecimalField(max_digits=12, decimal_places=2)
    notes = serializers.CharField()
    schools = SchoolSplitOutput(source="school_allocations", many=True)


class DirectReceiptOutput(serializers.ModelSerializer):
    editorial = serializers.CharField(source="provider.name")
    lines = DirectLineOutput(many=True)
    quantity_documented = serializers.SerializerMethodField()
    quantity_physical = serializers.SerializerMethodField()
    quantity_conforming = serializers.SerializerMethodField()
    quantity_observed = serializers.SerializerMethodField()

    class Meta:
        model = DirectGoodsReceipt
        fields = (
            "id", "provider", "editorial", "guide_number", "guide_date",
            "received_on", "notes", "status", "created_by", "created_at",
            "quantity_documented", "quantity_physical", "quantity_conforming",
            "quantity_observed", "validated_at", "lines",
        )

    def get_quantity_documented(self, obj):
        return sum(row.quantity_documented for row in obj.lines.all())

    def get_quantity_physical(self, obj):
        return sum(row.quantity_physical for row in obj.lines.all())

    def get_quantity_conforming(self, obj):
        return sum(row.quantity_accepted for row in obj.lines.all())

    def get_quantity_observed(self, obj):
        return sum(row.quantity_observed for row in obj.lines.all())


class DirectGoodsReceiptViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = DirectReceiptOutput

    def get_queryset(self):
        if not usuario_tiene_permiso(self.request.user, "warehouse.view_receiving"):
            raise PermissionDenied("No tienes permiso para consultar guías.")
        return DirectGoodsReceipt.objects.select_related("provider", "created_by").prefetch_related(
            "lines__product", "lines__location", "lines__school_allocations__school",
        ).order_by("-created_at", "-pk")

    @action(detail=False, methods=["post"], url_path="crear-borrador")
    def create_draft(self, request):
        if not usuario_tiene_permiso(request.user, "warehouse.manage_receiving"):
            raise PermissionDenied("No tienes permiso para registrar guías.")
        form = DirectReceiptInput(data=request.data)
        form.is_valid(raise_exception=True)
        try:
            receipt = crear_ingreso_directo(actor=request.user, **form.validated_data)
        except Provider.DoesNotExist as exc:
            raise ValidationError({"provider_id": "Editorial no encontrada."}) from exc
        except DjangoValidationError as exc:
            raise ValidationError({"detail": exc.messages}) from exc
        except IntegrityError as exc:
            raise ValidationError({"detail": "La guía o una línea ya está registrada."}) from exc
        receipt = self.get_queryset().get(pk=receipt.pk)
        return Response(self.get_serializer(receipt).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="actualizar-borrador")
    def update_draft(self, request, pk=None):
        receipt = self.get_object()
        if not usuario_tiene_permiso(request.user, "warehouse.manage_receiving"):
            raise PermissionDenied("No tienes permiso para corregir guías.")
        form = DirectReceiptInput(data=request.data)
        form.is_valid(raise_exception=True)
        try:
            actualizar_ingreso_directo(
                actor=request.user, receipt_id=receipt.pk, **form.validated_data,
            )
        except DjangoValidationError as exc:
            raise ValidationError({"detail": exc.messages}) from exc
        except IntegrityError as exc:
            raise ValidationError({"detail": "Los datos de la guía están duplicados."}) from exc
        receipt = self.get_queryset().get(pk=receipt.pk)
        return Response(self.get_serializer(receipt).data)

    @action(detail=True, methods=["post"], url_path="solicitar-aprobacion")
    def submit(self, request, pk=None):
        receipt = self.get_object()
        try:
            solicitar_aprobacion_directa(actor=request.user, receipt_id=receipt.pk)
        except DjangoValidationError as exc:
            raise ValidationError({"detail": exc.messages}) from exc
        return Response(self.get_serializer(self.get_queryset().get(pk=receipt.pk)).data)

    @action(detail=True, methods=["post"], url_path="devolver")
    def return_to_draft(self, request, pk=None):
        receipt = self.get_object()
        try:
            devolver_guia_directa(actor=request.user, receipt_id=receipt.pk)
        except DjangoValidationError as exc:
            raise ValidationError({"detail": exc.messages}) from exc
        return Response(self.get_serializer(self.get_queryset().get(pk=receipt.pk)).data)

    @action(detail=True, methods=["post"], url_path="validar")
    def validate_stock(self, request, pk=None):
        receipt = self.get_object()
        try:
            record, created = validar_ingreso_directo(actor=request.user, receipt_id=receipt.pk)
        except DjangoValidationError as exc:
            raise ValidationError({"detail": exc.messages}) from exc
        return Response({
            **self.get_serializer(self.get_queryset().get(pk=record.pk)).data,
            "stock_added": created,
            "message": "Existencias registradas." if created
                       else "La guía ya estaba validada; no se duplicó el inventario.",
        })

    @action(detail=False, methods=["get"], url_path="resumen-colegios")
    def school_summary(self, request):
        """Atribuciones a la fecha de recepción; NO disponibilidad actual."""
        from collections import defaultdict
        from decimal import Decimal

        records = DirectGoodsReceipt.objects.filter(
            status=DirectGoodsReceipt.Status.VALIDATED,
        ).select_related("provider").prefetch_related(
            "lines__school_allocations__school",
        )
        result = defaultdict(lambda: {
            "products": set(), "units": 0, "valued_units": 0,
            "unvalued_units": 0, "partial_value": Decimal("0"),
        })
        for receipt in records:
            for line in receipt.lines.all():
                units_assigned = 0
                for allocation in line.school_allocations.all():
                    units_assigned += allocation.quantity
                    key = (receipt.provider_id, receipt.provider.name,
                           allocation.school_id, allocation.school.name)
                    info = result[key]
                    info["products"].add(line.product_id)
                    info["units"] += allocation.quantity
                    cost = (allocation.unit_cost_reference
                            if allocation.unit_cost_reference is not None
                            else line.unit_cost_reference)
                    if cost is None:
                        info["unvalued_units"] += allocation.quantity
                    else:
                        info["valued_units"] += allocation.quantity
                        info["partial_value"] += cost * allocation.quantity
                general = line.quantity_accepted - units_assigned
                if general:
                    key = (receipt.provider_id, receipt.provider.name,
                           None, "Stock general")
                    info = result[key]
                    info["products"].add(line.product_id)
                    info["units"] += general
                    if line.unit_cost_reference is None:
                        info["unvalued_units"] += general
                    else:
                        info["valued_units"] += general
                        info["partial_value"] += line.unit_cost_reference * general
        rows = [{
            "editorial_id": provider_id, "editorial": provider_name,
            "school_id": school_id, "school": school_name,
            "products": len(summary["products"]), "units": summary["units"],
            "value_reference": (
                str(summary["partial_value"]) if not summary["unvalued_units"] else None
            ),
            "partial_value": str(summary["partial_value"]),
            "unvalued_units": summary["unvalued_units"],
            "valuation_complete": summary["unvalued_units"] == 0,
        } for (provider_id, provider_name, school_id, school_name),
            summary in result.items()]
        rows.sort(key=lambda x: (x["editorial"].casefold(), x["school"].casefold()))
        return Response({
            "results": rows,
            "note": (
                "Atribución histórica de unidades conformes por guía y colegio. "
                "No representa stock vigente, reserva, liquidación ni factura."
            ),
        })

    @action(detail=False, methods=["get"], url_path="opciones")
    def options(self, request):
        """Selectores mínimos para Almacén; no requiere permisos comerciales."""
        from catalog.models import Product
        from crm.models import School
        from warehouse.models import WarehouseLocation

        self.get_queryset()  # Comprueba permiso de lectura de Almacén.
        provider_id = request.query_params.get("editorial_id", "")
        query = request.query_params.get("buscar", "").strip()
        if len(query) > 100:
            raise ValidationError({"buscar": "Búsqueda demasiado larga."})
        if provider_id and (not provider_id.isdecimal() or int(provider_id) < 1):
            raise ValidationError({"editorial_id": "Editorial no válida."})
        products = Product.objects.select_related("provider").exclude(code="").order_by(
            "name", "pk",
        )
        if provider_id:
            from django.db.models import Q
            products = products.filter(provider_id=int(provider_id))
            if query:
                products = products.filter(
                    Q(name__icontains=query) | Q(code__icontains=query),
                )
        else:
            products = products.none()
        return Response({
            "editoriales": list(Provider.objects.order_by("name").values("id", "name")),
            "colegios": list(School.objects.filter(is_active=True).order_by("name").values(
                "id", "name",
            )),
            "ubicaciones": list(WarehouseLocation.objects.filter(
                is_active=True,
            ).order_by("name").values("id", "name", "kind")),
            "productos": list(products.values("id", "name", "code")[:100]),
        })
