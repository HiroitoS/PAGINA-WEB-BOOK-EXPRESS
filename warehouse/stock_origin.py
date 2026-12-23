"""Acceso uniforme al origen documental de cada lote físico.

StockEntry puede nacer de una recepción con pedido ERP o de una guía real
registrada directamente por Almacén, sin crear oportunidades ficticias.
"""


def numero_guia_lote(entry):
    if entry.receipt_line_id:
        return entry.receipt_line.receipt.document_number
    return entry.direct_line.receipt.guide_number


def id_recepcion_erp(entry):
    return entry.receipt_line.receipt_id if entry.receipt_line_id else None


def colegios_referencia_lote(entry):
    """Relaciones de destino informativo, NO reservas ni stock por colegio."""
    if entry.receipt_line_id:
        order = entry.receipt_line.order_item.order
        if order.school_id:
            return [(order.school_id, order.school_name_snapshot or order.school.name)]
        return []
    return list(entry.direct_line.school_allocations.select_related("school").values_list(
        "school_id", "school__name",
    ))


def nombre_colegio_lote(entry):
    schools = colegios_referencia_lote(entry)
    if not schools:
        return "Sin colegio asignado"
    return schools[0][1] if len(schools) == 1 else "Varios colegios"
