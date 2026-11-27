from unittest.mock import patch

from django.test import SimpleTestCase

from apps.orders.models import Supply
from apps.orders.services.supply_cargo_places import (
  _map_trbx_sticker_files,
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

  def test_map_trbx_stickers_without_trbx_id_in_response(self):
    payload = {
      "stickers": [
        {"barcode": "$WBMP:1:1:1", "file": "AAA="},
        {"barcode": "$WBMP:1:2:2", "file": "BBB="},
      ],
    }
    trbx_ids = ["WB-TRBX-1", "WB-TRBX-2"]
    mapped = _map_trbx_sticker_files(payload, trbx_ids)
    self.assertEqual(mapped["WB-TRBX-1"], "AAA=")
    self.assertEqual(mapped["WB-TRBX-2"], "BBB=")