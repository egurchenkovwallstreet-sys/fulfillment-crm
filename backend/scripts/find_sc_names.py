import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from apps.orders.services.assembly import _get_client
from apps.orders.services.moscow_region_cities import (
  MKAD_50KM_QUERY_CITIES,
  point_within_mkad_50km,
)
from apps.orders.services.shipping_points_catalog import (
  _fetch_city_shipping_points,
  _filter_sc_sw_points,
  read_cached_shipping_points_bundle,
)
from apps.sellers.models import Seller

NEEDLES = ("кавказ", "белая дача", "белая", "вешк", "вёшк")

seller = (
  Seller.objects.filter(is_active=True, wb_enabled=True)
  .exclude(wb_api_token_encrypted="")
  .first()
)
client = _get_client(seller)
bundle = read_cached_shipping_points_bundle(seller.id, cargo_type=1)
if bundle:
  sc, _ = bundle
  print("CACHE sc count", len(sc))
  for p in sc:
    h = " ".join(str(p.get(k) or "") for k in ("name", "city", "address")).lower()
    if any(n in h for n in NEEDLES):
      print("CACHE HIT", p.get("id"), p.get("name"), p.get("city"), p.get("officeType"))

print("\n--- scan WB by cities ---")
found: list[dict] = []
for city in MKAD_50KM_QUERY_CITIES:
  raw = _fetch_city_shipping_points(client, city, (1, 3), sc_only=False)
  for p in raw:
    h = " ".join(str(p.get(k) or "") for k in ("name", "city", "address")).lower().replace("ё", "е")
    if any(n.replace("ё", "е") in h for n in NEEDLES):
      ok = point_within_mkad_50km(p)
      is_sc = p.get("officeType") == "sc"
      found.append(p)
      print(
        f"city_query={city!r} id={p.get('id')} type={p.get('officeType')} "
        f"mkad_ok={ok} sc={is_sc} name={p.get('name')!r} city={p.get('city')!r}",
      )

print(f"\nfound raw matches: {len(found)}")

print("\n--- dump SC list after full refresh ---")
from apps.orders.services.shipping_points_catalog import fetch_moscow_region_sc_shipping_points

sc_all, pp_all, cargo = fetch_moscow_region_sc_shipping_points(seller, force_refresh=True)
print("full sc", len(sc_all), "pp", len(pp_all), "cargo", cargo)
for p in sc_all:
  name = (p.get("name") or "").lower().replace("ё", "е")
  if any(k in name for k in ("кавказ", "бел", "веш", "дач", "хаб", "лыткар", "сц")):
    print(" ", p.get("id"), p.get("name"), p.get("city"))
EXTRA_CITIES = (
  "Вёшки",
  "Вешки",
  "Лыткарино",
  "Котельники",
  "Реутов",
  "Электроугли",
  "Люберцы",
)
for city in EXTRA_CITIES:
  raw = _fetch_city_shipping_points(client, city, (1, 3), sc_only=False)
  sc = _filter_sc_sw_points(raw)
  print(f"extra {city}: raw={len(raw)} sc={len(sc)}")
  for p in sc:
    name = (p.get("name") or "").lower()
    if any(n.replace("ё", "е") in name for n in NEEDLES) or "хаб" in name:
      print(
        "  SC",
        p.get("id"),
        p.get("name"),
        p.get("city"),
        "mkad",
        point_within_mkad_50km(p),
      )

print("\n--- all SC names containing hub/dacha/vesh/kavkaz (any city) ---")
for city in (*MKAD_50KM_QUERY_CITIES, *EXTRA_CITIES):
  raw = _fetch_city_shipping_points(client, city, (1, 3), sc_only=False)
  for p in _filter_sc_sw_points(raw):
    h = " ".join(str(p.get(k) or "") for k in ("name", "city", "address")).lower().replace("ё", "е")
    if any(k in h for k in ("кавказ", "белая", "вешк", "хаб", "дача")):
      print(city, p.get("id"), p.get("name"), "|", p.get("city"))