"""Revisiones de adopción antes del abastecimiento y distribución.

Nunca se modifica una adopción confirmada en su sitio. El registro vigente
permanece disponible hasta confirmar una nueva versión.
"""

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from crm.models import (
    Adoption,
    CommercialProjection,
    CommercialQuotation,
    Opportunity,
)
from crm.services.history import record_history_event
from purchasing.models import PurchaseOrder
from warehouse.models import DistributionOperation


class AdoptionRevisionError(ValidationError):
    pass


def ensure_adoption_revision_uncommitted(opportunity, *, adoption=None):
    """No revisar compromisos que ya llegaron a Compras o Almacén.

    Incluso un pedido en borrador puede representar una preparación activa;
    se bloquea toda revisión en cuanto exista cualquier pedido/distribución.
    Una ampliación posterior requiere una adenda logística independiente.
    """
    if adoption is None:
        adoption = Adoption.objects.select_for_update().filter(
            opportunity=opportunity,
            is_current=True,
        ).first()

    if adoption is None:
        raise AdoptionRevisionError(
            "No existe una adopción vigente para revisar."
        )

    # Incluye versiones históricas para impedir que una revisión posterior
    # borre indirectamente unidades ya solicitadas o distribuidas.
    if PurchaseOrder.objects.filter(
        adoption__opportunity_id=opportunity.pk,
    ).exists():
        raise AdoptionRevisionError(
            "La adopción ya generó un pedido al proveedor. "
            "Los cambios deben tramitarse mediante una ampliación de pedido."
        )

    if DistributionOperation.objects.filter(
        adoption__opportunity_id=opportunity.pk,
    ).exists():
        raise AdoptionRevisionError(
            "La adopción ya tiene operaciones de Almacén. "
            "No se puede reemplazar su versión; requiere una adenda logística."
        )

    return adoption


@transaction.atomic
def begin_adoption_revision(*, opportunity, actor, reason):
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise AdoptionRevisionError(
            "Indica el motivo de la ampliación o modificación."
        )

    locked_opportunity = (
        Opportunity.objects.select_for_update()
        .select_related("stage", "school")
        .get(pk=opportunity.pk)
    )

    if not locked_opportunity.is_closed or (
        locked_opportunity.stage.category != "won"
    ):
        raise AdoptionRevisionError(
            "Solo se puede revisar una oportunidad cerrada con adopción ganada."
        )

    adoption = ensure_adoption_revision_uncommitted(locked_opportunity)

    if locked_opportunity.adoption_revision_open:
        return locked_opportunity

    locked_opportunity.adoption_revision_open = True
    locked_opportunity.adoption_revision_reason = reason
    locked_opportunity.adoption_revision_started_at = timezone.now()
    locked_opportunity.save(update_fields=[
        "adoption_revision_open",
        "adoption_revision_reason",
        "adoption_revision_started_at",
        "updated_at",
    ])
    record_history_event(
        school=locked_opportunity.school,
        opportunity=locked_opportunity,
        actor=actor,
        category="adoption",
        event_type="adoption_revision_started",
        title="Revisión de adopción iniciada",
        description=reason,
        source_type="adoption",
        source_id=adoption.id,
        metadata={"previous_adoption_version": adoption.version},
    )
    return locked_opportunity


@transaction.atomic
def cancel_adoption_revision(*, opportunity, actor):
    """Descarta una revisión incompleta sin tocar la adopción original."""
    locked_opportunity = (
        Opportunity.objects.select_for_update()
        .select_related("school")
        .get(pk=opportunity.pk)
    )
    if not locked_opportunity.adoption_revision_open:
        raise AdoptionRevisionError(
            "No existe una ampliación pendiente para cancelar."
        )

    original = ensure_adoption_revision_uncommitted(locked_opportunity)
    started_at = locked_opportunity.adoption_revision_started_at
    if started_at is None:
        raise AdoptionRevisionError(
            "La revisión no tiene una fecha de inicio válida."
        )

    CommercialQuotation.objects.filter(
        opportunity=locked_opportunity,
        created_at__gte=started_at,
    ).filter(
        status__in=[
            CommercialQuotation.Status.DRAFT,
            CommercialQuotation.Status.SENT,
            CommercialQuotation.Status.ACCEPTED,
        ],
    ).update(
        status=CommercialQuotation.Status.SUPERSEDED,
        updated_at=timezone.now(),
    )

    CommercialProjection.objects.filter(
        opportunity=locked_opportunity,
        created_at__gte=started_at,
        is_current=True,
    ).update(is_current=False, updated_at=timezone.now())
    previous = (
        CommercialProjection.objects.filter(
            opportunity=locked_opportunity,
            created_at__lt=started_at,
        ).order_by("-version").first()
    )
    if previous is not None and not previous.is_current:
        previous.is_current = True
        previous.save(update_fields=["is_current", "updated_at"])

    locked_opportunity.adoption_revision_open = False
    locked_opportunity.save(
        update_fields=["adoption_revision_open", "updated_at"]
    )
    record_history_event(
        school=locked_opportunity.school,
        opportunity=locked_opportunity,
        actor=actor,
        category="adoption",
        event_type="adoption_revision_cancelled",
        title="Ampliación de adopción cancelada",
        description="La adopción anterior permanece vigente.",
        source_type="adoption",
        source_id=original.id,
        metadata={"adoption_version": original.version},
    )
    return locked_opportunity
