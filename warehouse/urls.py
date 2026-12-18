from django.urls import include, path
from rest_framework.routers import DefaultRouter

from warehouse.api_views import GoodsReceiptViewSet, ReceivingIncidentViewSet
from warehouse.api_direct_receiving import DirectGoodsReceiptViewSet
from warehouse.api_inventory import InventoryEntryViewSet
from warehouse.api_locations import WarehouseLocationViewSet
from warehouse.api_fairs import WarehouseFairEventViewSet
from warehouse.api_transfers import StockTransferViewSet
from warehouse.api_internal_requests import InternalRequestViewSet
from warehouse.api_distribution import DistributionOperationViewSet

router = DefaultRouter()
router.register("recepciones", GoodsReceiptViewSet, basename="recepcion-mercaderia")
router.register("guias-directas", DirectGoodsReceiptViewSet, basename="guia-directa")

router.register("incidencias", ReceivingIncidentViewSet, basename="incidencia-recepcion")
router.register("inventario", InventoryEntryViewSet, basename="inventario")
router.register("ubicaciones", WarehouseLocationViewSet, basename="ubicaciones-almacen")
router.register("ferias", WarehouseFairEventViewSet, basename="ferias-almacen")
router.register("traslados", StockTransferViewSet, basename="traslados-almacen")
router.register("solicitudes-internas", InternalRequestViewSet, basename="solicitudes-internas-almacen")
router.register("operaciones-distribucion", DistributionOperationViewSet, basename="operaciones-distribucion")

urlpatterns = [path("", include(router.urls))]
