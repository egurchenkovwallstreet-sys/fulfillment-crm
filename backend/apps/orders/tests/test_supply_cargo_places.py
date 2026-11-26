from unittest.mock import patch

from django.test import SimpleTestCase

from apps.orders.models import Supply
from apps.orders.services.supply_cargo_places import (
  max_cargo_boxes_for_supply,
  shipping_point_requires_cargo_boxes,
)
from apps.sellers.models import Seller


class SupplyCargoPlacesRulesTests(SimpleTestCase):
  def test_pvz_office_types(self):
    self.assertTrue(shipping_point_requires_cargo_boxes("pp"))
    self.assertTrue(shipping_point_requires_cargo_boxes("PVZ"))
    self.assertFalse(shipping_point_requires_cargo_boxes("sc"))

  @patch(
    "apps.orders.services.supply_cargo_places.assembly_supply_orders",
    return_value=[object()] * 10,
  )
  def test_max_boxes_half_orders(self, _mock_orders):
    seller = Seller(id=1)
    supply = Supply(id=1, wb_supply_id="WB-GI-1")
    self.assertEqual(max_cargo_boxes_for_supply(supply, seller), 5)