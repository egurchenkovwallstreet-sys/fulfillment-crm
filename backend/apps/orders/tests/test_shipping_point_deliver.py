from django.core.cache import cache
from django.test import TestCase

from apps.accounts.models import Fulfillment
from apps.orders.services.shipping_points_catalog import (
  ALL_SC_SHIPPING_CACHE_TTL,
  _seller_shipping_cache_key,
)
from apps.orders.services.shipping_point_deliver import (
  extract_wb_shipping_point_id,
  validate_shipping_point_for_deliver,
)
from apps.orders.services.supply_flow import SupplyFlowError
from apps.sellers.models import Seller, SellerWarehouse


class ShippingPointDeliverTests(TestCase):
  def setUp(self):
    cache.clear()
    self.ff = Fulfillment.objects.create(slug="ship-ff", name="FF")
    self.seller = Seller.objects.create(
      company_name="Ship Seller",
      fulfillment=self.ff,
      wb_api_token_encrypted="tok",
    )
    SellerWarehouse.objects.create(
      seller=self.seller,
      wb_warehouse_id=50001,
      office_id=50001,
      name="FBS склад",
      is_enabled=True,
    )
    cache.set(
      _seller_shipping_cache_key(self.seller.id, 1),
      {
        "sc": [{"id": 9001, "officeType": "sc", "name": "СЦ Тест", "city": "Москва"}],
        "pp": [{"id": 8001, "officeType": "pp", "name": "ПВЗ Тест", "city": "Москва"}],
      },
      ALL_SC_SHIPPING_CACHE_TTL,
    )

  def test_extract_wb_shipping_point_id(self):
    self.assertEqual(extract_wb_shipping_point_id({"shippingPointId": 42}), 42)

  def test_extract_ignores_destination_office(self):
    """destinationOfficeId — склад FBS сборки, не пункт отгрузки."""
    self.assertIsNone(
      extract_wb_shipping_point_id({"destinationOfficeId": 50001}),
    )
    self.assertEqual(
      extract_wb_shipping_point_id({
        "destinationOfficeId": 50001,
        "shippingPointId": 205228,
      }),
      205228,
    )

  def test_rejects_serviced_warehouse_id(self):
    with self.assertRaises(SupplyFlowError) as ctx:
      validate_shipping_point_for_deliver(self.seller, 50001)
    self.assertEqual(ctx.exception.code, "shipping_point_is_warehouse")

  def test_accepts_sc_from_cache(self):
    point = validate_shipping_point_for_deliver(
      self.seller,
      9001,
      shipping_point_office_type="sc",
    )
    self.assertEqual(int(point["id"]), 9001)