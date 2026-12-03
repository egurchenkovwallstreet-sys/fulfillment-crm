"""Прод-диагностика пунктов отгрузки: WB сырьё vs фильтр МКАД."""
import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from apps.orders.services.assembly import _get_client
from apps.orders.services.moscow_region_cities import point_within_mkad_50km
from apps.orders.services.shipping_points_catalog import (
  _fetch_city_shipping_points,
  _filter_pp_points,
  _filter_sc_sw_points,
  fetch_moscow_region_sc_shipping_points,
)
from apps.orders.services.supply_flow import prefetch_seller_shipping_points_sync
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

  for city in ("Москва", "Химки", "Подольск"):
    raw = _fetch_city_shipping_points(client, city, (1, 3), sc_only=False)
    kept = [p for p in raw if point_within_mkad_50km(p)]
    print(f"\n=== {city} raw={len(raw)} kept={len(kept)} ===")
    for point in raw[:5]:
      pid = point.get("id")
      name = (point.get("name") or "")[:50]
      c = point.get("city")
      addr = (point.get("address") or "")[:60]
      ot = point.get("officeType")
      ok = point_within_mkad_50km(point)
      print(f"  id={pid} ok={ok} type={ot} city={c!r} name={name!r} addr={addr!r}")

  sc, pp, cargo = fetch_moscow_region_sc_shipping_points(
    seller, force_refresh=True,
  )
  print(f"\nfull fetch cargo={cargo} sc={len(sc)} pp={len(pp)}")
  if sc:
    print(" first sc:", sc[0].get("name"), sc[0].get("city"))
  if pp:
    print(" first pp:", pp[0].get("name"), pp[0].get("city"))

  sync = prefetch_seller_shipping_points_sync(seller.id, force_refresh=False)
  print("prefetch sync meta:", sync)


if __name__ == "__main__":
  main()