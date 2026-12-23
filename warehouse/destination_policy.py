"""Reglas mínimas de custodia por modalidad para nuevas distribuciones.

Una ubicación de feria identifica un evento; la de consignación identifica
a un colegio custodio. El punto de venta comparte su propio depósito.
La planificación no transfiere unidades ni constituye venta.
"""
from django.core.exceptions import ValidationError

from warehouse.fair_destination_policy import validar_feria_por_colegio
from warehouse.models import DistributionOperation, WarehouseLocation

EXPECTED_LOCATION_KINDS = {
    DistributionOperation.Mode.FAIR: WarehouseLocation.Kind.FAIR,
    DistributionOperation.Mode.CONSIGNMENT: WarehouseLocation.Kind.CONSIGNMENT,
    DistributionOperation.Mode.POINT_OF_SALE: WarehouseLocation.Kind.STORE,
}


def validar_destino_logistico(*, destination, mode, school_id, operation_id=None):
    expected = EXPECTED_LOCATION_KINDS.get(mode)
    if expected is None:
        raise ValidationError("Selecciona una modalidad de entrega válida.")
    # Las modalidades comerciales y la custodia física pueden diferir:
    # p. ej., una adopción de punto de venta atendida mediante feria.
    # El frontend sugiere el tipo habitual, pero el backend no bloquea
    # una excepción operativa por el nombre de la modalidad.
    if destination.kind == WarehouseLocation.Kind.FAIR:
        validar_feria_por_colegio(
            destination, school_id, operation_id=operation_id,
        )
    if destination.kind == WarehouseLocation.Kind.CONSIGNMENT:
        # Nunca mezclar saldos consignados a colegios distintos en un depósito.
        others = DistributionOperation.objects.filter(
            destination_id=destination.pk,
        ).exclude(
            status=DistributionOperation.Status.CANCELLED,
        ).exclude(
            school_id=school_id,
        )
        if operation_id is not None:
            others = others.exclude(pk=operation_id)
        if others.exists():
            raise ValidationError(
                "Esta ubicación de consignación está vinculada a otro colegio. "
                "Selecciona o crea un depósito de consignación propio para este colegio."
            )
