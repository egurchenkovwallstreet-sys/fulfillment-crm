"""Прод-диагностика пунктов отгрузки: WB сырьё vs фильтр МКАД."""
import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from apps.orders.services.assembly import _get_client
from apps.orders.services.moscow_region_cities import point_within_mkad_50km
from apps.orders.services.shipping_points_catalog import (
  _fetch_city_shipping_points,
  fetch_moscow_region_sc_shipping_points,
)
from apps.sellers.models import Seller


def main():
  seller = (
    Seller.objects.filter(is_active=True, wb_enabled=True)
    .exclude(wb_api_token_encrypted="")
    .order_by("id")
    .first()
  )
  if not seller:
    print("no seller")
    return

  print("seller", seller.id, seller.company_name)
  client = _get_client(seller)

  for city in ("Москва", "Химки"):
    raw = _fetch_city_shipping_points(client, city, (1, 3), sc_only=False)
    kept = [p for p in raw if point_within_mkad_50km(p)]
    print(f"{city}: raw={len(raw)} kept={len(kept)}")

  sc, pp, cargo = fetch_moscow_region_sc_shipping_points(
    seller, force_refresh=True, bootstrap_only=True,
  )
  print(f"bootstrap cargo={cargo} sc={len(sc)} pp={len(pp)}")

  sc2, pp2, _ = fetch_moscow_region_sc_shipping_points(
    seller, force_refresh=False,
  )
  print(f"from_cache sc={len(sc2)} pp={len(pp2)}")


if __name__ == "__main__":
  main()