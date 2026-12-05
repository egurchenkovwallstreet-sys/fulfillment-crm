"""Пункты отгрузки WB: только ответ API, СЦ и склады (без ПВЗ/ППТ и без подмены ID)."""
from __future__ import annotations

import logging
import time
from datetime import date

from django.core.cache import cache
from django.utils import timezone

from apps.integrations.wb_client import WBApiError
from apps.orders.services.moscow_region_cities import (
  MKAD_50KM_QUERY_CITIES,
  MKAD_BOOTSTRAP_QUERY_CITIES,
  point_within_mkad_50km,
)
from apps.sellers.models import Seller

logger = logging.getLogger(__name__)

SC_LIST_CARGO_TYPES: tuple[int, ...] = (1, 3)
SHIPPING_POINTS_CACHE_VERSION = "v18"
SHIPPING_PREFETCH_NEAR_DONE_THRESHOLD = 10
SHIPPING_PREFETCH_DEBOUNCE_SEC = 300
SHIPPING_SUPPLY_PREFETCH_FLAG_TTL = 900
ALL_SC_SHIPPING_CACHE_TTL = 3600
SUPPLY_CARGO_CACHE_TTL = 86400


def _normalize_text(value: object) -> str:
  return str(value or "").strip().lower().replace("ё", "е")


def _point_haystack(point: dict) -> str:
  return " ".join(
    _normalize_text(point.get(key))
    for key in ("name", "address", "city")
  )


def _is_sc_office_type(point: dict) -> bool:
  """Пункт приёма на СЦ WB — без sw (склад продавца FBS, это не адрес отгрузки)."""
  return _normalize_text(point.get("officeType")) == "sc"


def _is_pp_office_type(point: dict) -> bool:
  return _normalize_text(point.get("officeType")) in ("pp", "pvz", "ppl")


def _filter_sc_sw_points(points: list[dict]) -> list[dict]:
  """Только СЦ (officeType=sc) — без складов продавца sw и без ПВЗ."""
  return [
    point for point in points
    if isinstance(point, dict) and point.get("id") is not None and _is_sc_office_type(point)
  ]


def _filter_pp_points(points: list[dict]) -> list[dict]:
  """ПВЗ / пункты приёма — грузоместа trbx обязательны перед deliver."""
  return [
    point for point in points
    if isinstance(point, dict) and point.get("id") is not None and _is_pp_office_type(point)
  ]


def _point_supports_any_cargo(point: dict, cargo_types: tuple[int, ...]) -> bool:
  supported = point.get("cargoTypes") or []
  if not supported:
    return True
  allowed = {int(item) for item in supported}
  return any(int(cargo_type) in allowed for cargo_type in cargo_types)


def _filter_points_for_cargo(points: list[dict], cargo_type: int) -> list[dict]:
  return [
    point for point in points
    if _point_supports_any_cargo(point, (int(cargo_type),))
  ]


def _filter_sc_points_for_catalog(points: list[dict]) -> list[dict]:
  """СЦ в модалке: и МГТ, и КГТ — иначе пропадают хабы только с cargoTypes [3]."""
  sc = _sort_sc_points(_filter_sc_sw_points(points))
  return [point for point in sc if _point_supports_any_cargo(point, SC_LIST_CARGO_TYPES)]


def _union_shipping_point(left: dict, right: dict) -> dict:
  merged = dict(left)
  cargo_types: set[int] = set()
  for source in (left, right):
    for item in source.get("cargoTypes") or []:
      cargo_types.add(int(item))
  if cargo_types:
    merged["cargoTypes"] = sorted(cargo_types)
  for key in ("name", "address", "city", "officeType"):
    if not merged.get(key) and right.get(key):
      merged[key] = right[key]
  return merged


def _fetch_city_shipping_points(
  client,
  city: str,
  *,
  wb_supply_id: str,
  shipping_date: date,
  include_pp: bool = True,
) -> list[dict]:
  office_type = "sc,pp" if include_pp else "sc"
  try:
    batch = client.fetch_supply_shipping_points(
      wb_supply_id,
      city=city,
      office_type=office_type,
      shipping_dt=shipping_date.isoformat(),
    )
  except WBApiError as exc:
    if exc.status_code in (404, 409):
      logger.info(
        "WB shipping-points skip city=%s supply=%s: %s",
        city,
        wb_supply_id,
        exc,
      )
      return []
    logger.warning(
      "WB shipping-points failed city=%s supply=%s: %s",
      city,
      wb_supply_id,
      exc,
    )
    raise
  merged: dict[int, dict] = {}
  for point in batch:
    if not isinstance(point, dict) or point.get("id") is None:
      continue
    point_id = int(point["id"])
    if point_id in merged:
      merged[point_id] = _union_shipping_point(merged[point_id], point)
    else:
      merged[point_id] = dict(point)
  return list(merged.values())


def _sort_sc_points(points: list[dict]) -> list[dict]:
  return sorted(
    points,
    key=lambda point: (
      _normalize_text(point.get("city")),
      _normalize_text(point.get("name")),
      _normalize_text(point.get("address")),
    ),
  )


def _shipping_point_zone_label(point: dict) -> str:
  haystack = _point_haystack(point)
  if any(token in haystack for token in ("коледино", "софьино", "домодедово", "видное")):
    return "Юг"
  if any(token in haystack for token in ("электросталь", "ногинск", "балаших", "жуковск")):
    return "Восток"
  if any(token in haystack for token in ("химки", "красногорск", "одинц", "внуков", "рассказов")):
    return "Запад"
  if any(token in haystack for token in ("мытищ", "пушкино", "щелков", "королев", "вешк", "вёшк", "липкин")):
    return "Север"
  return ""


def _is_priority_sc_point(point: dict) -> bool:
  haystack = _point_haystack(point)
  return any(
    token in haystack
    for token in (
      "кавказ",
      "белая дача",
      "вешк",
      "липкин",
    )
  )


def serialize_shipping_point_for_api(point: dict) -> dict:
  cargo_types = point.get("cargoTypes") or []
  return {
    "id": int(point["id"]),
    "name": str(point.get("name") or ""),
    "address": str(point.get("address") or ""),
    "city": str(point.get("city") or ""),
    "officeType": str(point.get("officeType") or ""),
    "cargoTypes": [int(item) for item in cargo_types],
    "zone_label": _shipping_point_zone_label(point),
    "is_pinned": _is_priority_sc_point(point),
  }


def _seller_shipping_cache_key(
  seller_id: int,
  cargo_type: int,
  *,
  wb_supply_id: str | None = None,
) -> str:
  base = (
    f"wb_sc_points:{SHIPPING_POINTS_CACHE_VERSION}:moscow:"
    f"seller:{seller_id}:cargo:{int(cargo_type)}"
  )
  if wb_supply_id:
    return f"{base}:supply:{wb_supply_id}"
  return base


def shipping_prefetch_lock_key(seller_id: int, wb_supply_id: str | None = None) -> str:
  suffix = wb_supply_id or "general"
  return f"wb_shipping_prefetch_lock:seller:{seller_id}:{suffix}"


def _supply_cargo_cache_key(seller_id: int, wb_supply_id: str) -> str:
  return f"wb_supply_cargo:{SHIPPING_POINTS_CACHE_VERSION}:seller:{seller_id}:supply:{wb_supply_id}"


def cache_supply_cargo_type(seller_id: int, wb_supply_id: str, cargo_type: int) -> None:
  if not wb_supply_id or not cargo_type:
    return
  cache.set(
    _supply_cargo_cache_key(seller_id, wb_supply_id),
    int(cargo_type),
    SUPPLY_CARGO_CACHE_TTL,
  )


def _unwrap_supply_payload(payload: dict) -> dict:
  if not payload:
    return {}
  for key in ("supply", "data", "result"):
    nested = payload.get(key)
    if isinstance(nested, dict) and (
      nested.get("id")
      or nested.get("cargoType") is not None
      or nested.get("scanDt") is not None
      or nested.get("scan_dt") is not None
    ):
      return nested
  return payload


def resolve_shipping_cargo_type(
  client,
  *,
  cargo_type: int | None,
  wb_supply_id: str | None,
  seller_id: int | None = None,
) -> int:
  resolved_cargo = cargo_type
  if resolved_cargo is None and wb_supply_id and seller_id:
    cached_cargo = cache.get(_supply_cargo_cache_key(seller_id, wb_supply_id))
    if cached_cargo is not None:
      resolved_cargo = int(cached_cargo)
  if resolved_cargo is None and wb_supply_id:
    try:
      details = _unwrap_supply_payload(client.fetch_supply(wb_supply_id))
      resolved_cargo = int(details.get("cargoType") or 1)
      if seller_id:
        cache_supply_cargo_type(seller_id, wb_supply_id, resolved_cargo)
    except WBApiError:
      resolved_cargo = 1
  if not resolved_cargo or resolved_cargo == 0:
    resolved_cargo = 1
  return int(resolved_cargo)


def read_cached_sc_shipping_points(
  seller_id: int,
  *,
  cargo_type: int,
  wb_supply_id: str | None = None,
) -> list[dict] | None:
  """Список СЦ из Redis — сначала по поставке, затем общий кэш селлера."""
  bundle = read_cached_shipping_points_bundle(
    seller_id,
    cargo_type=cargo_type,
    wb_supply_id=wb_supply_id,
  )
  if not bundle:
    return None
  sc_cached, _pp_cached = bundle
  return sc_cached or None


def read_cached_shipping_points_bundle(
  seller_id: int,
  *,
  cargo_type: int,
  wb_supply_id: str | None = None,
) -> tuple[list[dict], list[dict]] | None:
  cargo_candidates = [int(cargo_type)]
  for fallback in SC_LIST_CARGO_TYPES:
    if fallback not in cargo_candidates:
      cargo_candidates.append(fallback)
  key_variants: list[str | None] = []
  if wb_supply_id:
    key_variants.append(wb_supply_id)
  key_variants.append(None)
  for cargo in cargo_candidates:
    for supply_suffix in key_variants:
      cache_key = _seller_shipping_cache_key(
        seller_id,
        cargo,
        wb_supply_id=supply_suffix,
      )
      cached = cache.get(cache_key)
      if not isinstance(cached, dict):
        continue
      sc_cached = cached.get("sc")
      pp_cached = cached.get("pp")
      if isinstance(sc_cached, list) and isinstance(pp_cached, list):
        if sc_cached or pp_cached:
          return sc_cached, pp_cached
  return None


def fetch_moscow_region_sc_shipping_points(
  seller: Seller,
  *,
  cargo_type: int | None = None,
  wb_supply_id: str | None = None,
  force_refresh: bool = False,
  cache_only: bool = False,
  bootstrap_only: bool = False,
  shipping_date: date | None = None,
) -> tuple[list[dict], list[dict], int]:
  """СЦ и ПВЗ WB: радиус ~50 км от МКАД (не вся Россия)."""
  from apps.orders.services.assembly import _get_client

  if not seller.fulfillment_id:
    raise ValueError("no_fulfillment")

  wb_supply_id = str(wb_supply_id or "").strip()
  if not wb_supply_id:
    raise ValueError("wb_supply_id_required")

  ship_date = shipping_date or date.today()
  client = _get_client(seller)
  resolved_cargo = resolve_shipping_cargo_type(
    client,
    cargo_type=cargo_type,
    wb_supply_id=wb_supply_id,
    seller_id=seller.id,
  )
  if not force_refresh:
    bundle = read_cached_shipping_points_bundle(
      seller.id,
      cargo_type=resolved_cargo,
      wb_supply_id=wb_supply_id,
    )
    if bundle:
      sc_cached, pp_cached = bundle
      filtered_sc = _filter_sc_points_for_catalog(sc_cached)
      filtered_pp = _filter_points_for_cargo(pp_cached, resolved_cargo)
      if filtered_sc or filtered_pp:
        return filtered_sc, filtered_pp, resolved_cargo

  if cache_only:
    return [], [], resolved_cargo

  cache_key = _seller_shipping_cache_key(
    seller.id,
    resolved_cargo,
    wb_supply_id=wb_supply_id,
  )

  merged: dict[int, dict] = {}
  city_list = MKAD_BOOTSTRAP_QUERY_CITIES if bootstrap_only else MKAD_50KM_QUERY_CITIES
  # СЦ вроде «Белая Дача», «Кавказский …», Вёшки WB чаще отдаёт по отдельным city.
  ensure_cities = ("Москва", "Вёшки", "Котельники")
  for fetch_city in dict.fromkeys((*ensure_cities, *city_list)):
    for point in _fetch_city_shipping_points(
      client,
      fetch_city,
      wb_supply_id=wb_supply_id,
      shipping_date=ship_date,
      include_pp=True,
    ):
      point_id = int(point["id"])
      if point_id in merged:
        merged[point_id] = _union_shipping_point(merged[point_id], point)
      else:
        merged[point_id] = point
    time.sleep(0.06)

  all_merged = [
    point for point in merged.values()
    if point_within_mkad_50km(point)
  ]
  sc_points = _filter_sc_points_for_catalog(all_merged)
  pp_points = _filter_points_for_cargo(
    _sort_sc_points(_filter_pp_points(all_merged)),
    resolved_cargo,
  )
  if sc_points or pp_points:
    cache.set(
      cache_key,
      {
        "sc": sc_points,
        "pp": pp_points,
        "cached_at": timezone.now().isoformat(),
        "seller_id": seller.id,
      },
      ALL_SC_SHIPPING_CACHE_TTL,
    )
    if wb_supply_id:
      cache_supply_cargo_type(seller.id, wb_supply_id, resolved_cargo)
  return sc_points, pp_points, resolved_cargo


def fetch_seller_shipping_points(
  seller: Seller,
  *,
  city: str,
  cargo_type: int | None = None,
  wb_supply_id: str | None = None,
) -> tuple[list[dict], list[dict], int]:
  """Пункты отгрузки для модалки «В доставку»."""
  city = (city or "").strip()
  if not city or city.lower().startswith("москва"):
    return fetch_moscow_region_sc_shipping_points(
      seller,
      cargo_type=cargo_type,
      wb_supply_id=wb_supply_id,
    )

  from apps.orders.services.assembly import _get_client

  client = _get_client(seller)
  resolved_cargo = resolve_shipping_cargo_type(
    client,
    cargo_type=cargo_type,
    wb_supply_id=wb_supply_id,
  )
  wb_supply_id = str(wb_supply_id or "").strip()
  if not wb_supply_id:
    raise ValueError("wb_supply_id_required")
  points = _fetch_city_shipping_points(
    client,
    city,
    wb_supply_id=wb_supply_id,
    shipping_date=date.today(),
    include_pp=False,
  )
  points = [point for point in points if point_within_mkad_50km(point)]
  sc_points = _sort_sc_points(_filter_sc_sw_points(points))
  return sc_points, [], resolved_cargo


def fetch_mkad_50km_sc_shipping_points(
  seller: Seller,
  *,
  cargo_type: int | None = None,
  wb_supply_id: str | None = None,
  force_refresh: bool = False,
  cache_only: bool = False,
  bootstrap_only: bool = False,
  shipping_date: date | None = None,
) -> tuple[list[dict], list[dict], int]:
  """Пункты СЦ/ПВЗ в радиусе ~50 км от МКАД (scope all_sc в API)."""
  return fetch_moscow_region_sc_shipping_points(
    seller,
    cargo_type=cargo_type,
    wb_supply_id=wb_supply_id,
    force_refresh=force_refresh,
    cache_only=cache_only,
    bootstrap_only=bootstrap_only,
    shipping_date=shipping_date,
  )


def fetch_all_russia_sc_shipping_points(
  seller: Seller,
  *,
  cargo_type: int | None = None,
  wb_supply_id: str | None = None,
  force_refresh: bool = False,
  cache_only: bool = False,
  bootstrap_only: bool = False,
  shipping_date: date | None = None,
) -> tuple[list[dict], list[dict], int]:
  """Устаревшее имя — только МКАД + 50 км, не Россия."""
  return fetch_mkad_50km_sc_shipping_points(
    seller,
    cargo_type=cargo_type,
    wb_supply_id=wb_supply_id,
    force_refresh=force_refresh,
    cache_only=cache_only,
    bootstrap_only=bootstrap_only,
    shipping_date=shipping_date,
  )
