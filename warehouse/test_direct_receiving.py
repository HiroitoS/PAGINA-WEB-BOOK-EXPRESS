"""Recepción directa con guías reales: captura sin crear stock ficticio."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from catalog.models import Product, Provider
from crm.models import School
from warehouse.models import (
    DirectGoodsReceipt, DirectReceiptSchoolAllocation, GoodsReceipt,
    StockEntry, WarehouseLocation,
)


class DirectReceivingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="direct-receipt-admin", email="direct@example.test", password="test",
        )
        cls.outsider = get_user_model().objects.create_user(
            username="direct-no-permission", password="test",
        )
        cls.provider = Provider.objects.create(name="Editorial captura directa")
        cls.product = Product.objects.create(
            code="GUIA-001", name="Texto de prueba", provider=cls.provider,
        )
        cls.location = WarehouseLocation.objects.create(
            code="GUIA-PRINCIPAL", name="Almacén de pruebas",
            kind=WarehouseLocation.Kind.MAIN,
        )
        cls.school_one = School.objects.create(name="Colegio uno")
        cls.school_two = School.objects.create(name="Colegio dos")

    def client_for(self, user):
        api = APIClient()
        api.force_authenticate(user=user)
        return api

    def data(self, number="GR-001", product=None):
        return {
            "provider_id": self.provider.pk,
            "guide_number": number,
            "guide_date": str(timezone.localdate()),
            "received_on": str(timezone.localdate()),
            "notes": "Guía real para colegios diferentes",
            "lines": [{
                "product_id": product or self.product.pk,
                "location_id": self.location.pk,
                "quantity_documented": 20,
                "quantity_physical": 22,
                "quantity_accepted": 21,
                "quantity_observed": 1,
                "unit_cost_reference": None,
                "schools": [
                    {"school_id": self.school_one.pk, "quantity": 12},
                    {"school_id": self.school_two.pk, "quantity": 8},
                ],
            }],
        }

    def test_guia_con_varios_colegios_es_borrador_y_no_aumenta_stock(self):
        url = "/api/admin/erp/almacen/guias-directas/crear-borrador/"
        response = self.client_for(self.admin).post(url, self.data(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "draft")
        self.assertEqual(response.data["quantity_documented"], 20)
        self.assertEqual(response.data["quantity_physical"], 22)
        self.assertEqual(len(response.data["lines"][0]["schools"]), 2)
        self.assertEqual(DirectReceiptSchoolAllocation.objects.count(), 2)
        self.assertFalse(StockEntry.objects.exists())

    def test_no_repite_guia_ni_en_origines_directo_y_pedido(self):
        url = "/api/admin/erp/almacen/guias-directas/crear-borrador/"
        self.assertEqual(self.client_for(self.admin).post(
            url, self.data("G-ABC"), format="json",
        ).status_code, 201)
        self.assertEqual(self.client_for(self.admin).post(
            url, self.data(" g-abc "), format="json",
        ).status_code, 400)
        GoodsReceipt.objects.create(
            provider=self.provider, document_type=GoodsReceipt.DocumentType.GUIDE,
            document_number="G-FORMAL", received_on=timezone.localdate(),
            created_by=self.admin,
        )
        self.assertEqual(self.client_for(self.admin).post(
            url, self.data("g-formal"), format="json",
        ).status_code, 400)
        self.assertEqual(DirectGoodsReceipt.objects.count(), 1)

    def test_no_excede_asignacion_por_colegio(self):
        payload = self.data()
        payload["lines"][0]["schools"][0]["quantity"] = 20
        payload["lines"][0]["schools"][1]["quantity"] = 10
        response = self.client_for(self.admin).post(
            "/api/admin/erp/almacen/guias-directas/crear-borrador/",
            payload, format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(DirectGoodsReceipt.objects.count(), 0)

    def test_no_permite_cantidades_que_no_cuadran(self):
        payload = self.data()
        payload["lines"][0]["quantity_physical"] = 40
        response = self.client_for(self.admin).post(
            "/api/admin/erp/almacen/guias-directas/crear-borrador/",
            payload, format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(StockEntry.objects.count(), 0)

    def test_usuario_sin_permiso_no_puede_registrar(self):
        self.assertEqual(self.client_for(self.outsider).post(
            "/api/admin/erp/almacen/guias-directas/crear-borrador/",
            self.data(), format="json",
        ).status_code, 403)
