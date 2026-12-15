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
