"""Revisiones de adopción antes del abastecimiento y distribución.

Nunca se modifica una adopción confirmada en su sitio. El registro vigente
permanece disponible hasta confirmar una nueva versión.
"""

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from crm.models import Adoption, Opportunity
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
        adoption = Adoption.objects.filter(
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
