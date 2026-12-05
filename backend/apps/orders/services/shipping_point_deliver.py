"""Пункт отгрузки FBS: валидация выбора в CRM и чтение ответа WB."""
from __future__ import annotations

from datetime import date

from apps.orders.services.moscow_region_cities import MKAD_BOOTSTRAP_QUERY_CITIES
from apps.orders.services.shipping_points_catalog import (
  _normalize_text,
  read_cached_shipping_points_bundle,
  resolve_shipping_cargo_type,
)
from apps.orders.services.supply_cargo_places import PVZ_OFFICE_TYPES
from apps.sellers.models import Seller, SellerWarehouse


def seller_serviced_location_ids(seller: Seller) -> set[int]:
  """ID складов FBS селлера — не пункты приёма груза фулфилмента."""
  ids: set[int] = set()
  for wh in SellerWarehouse.objects.filter(seller=seller, is_enabled=True):
    ids.add(int(wh.wb_warehouse_id))
    if wh.office_id is not None:
      ids.add(int(wh.office_id))
  return ids


def extract_wb_shipping_point_id(details: dict) -> int | None:
  if not details:
    return None
  for key in (
    "shippingPointId",
    "shipping_point_id",
    "shippingPointID",
  ):
    raw = details.get(key)
    if raw is None:
      continue
    try:
      return int(raw)
    except (TypeError, ValueError):
      continue
  return None


def extract_wb_shipping_date(details: dict) -> str:
  if not details:
    return ""
  for key in ("shippingDt", "shipping_dt", "shippingDate"):
    raw = details.get(key)
    if raw:
      return str(raw).strip()[:10]
  return ""


def _point_label(point: dict) -> str:
  city = str(point.get("city") or "").strip()
  name = str(point.get("name") or "").strip()
  if city and name:
    return f"{city}, {name}"
  return name or city or f"#{point.get('id')}"


def lookup_shipping_point_live(
  client,
  wb_supply_id: str,
  shipping_point_id: int,
  *,
  shipping_date: date | None = None,
) -> dict | None:
  """Проверка в WB: пункт доступен именно для этой поставки (не кэш)."""
  if not wb_supply_id:
    return None
  target = int(shipping_point_id)
  ship_dt = (shipping_date or date.today()).isoformat()
  for city in MKAD_BOOTSTRAP_QUERY_CITIES:
    try:
      batch = client.fetch_supply_shipping_points(
        wb_supply_id,
        city=city,
        office_type="sc,pp",
        shipping_dt=ship_dt,
      )
    except Exception:
      continue
    for point in batch:
      if not isinstance(point, dict):
        continue
      if int(point.get("id") or 0) != target:
        continue
      if point.get("available") is False:
        continue
      office = _normalize_text(point.get("officeType"))
      if office == "sw":
        continue
      return point
  return None


def lookup_shipping_point_in_cache(
  seller: Seller,
  shipping_point_id: int,
  *,
  wb_supply_id: str | None = None,
  cargo_type: int | None = None,
  client=None,
) -> dict | None:
  from apps.orders.services.assembly import _get_client

  resolved_cargo = cargo_type
  if resolved_cargo is None and client is not None:
    resolved_cargo = resolve_shipping_cargo_type(
      client,
      cargo_type=None,
      wb_supply_id=wb_supply_id,
      seller_id=seller.id,
    )
  if resolved_cargo is None:
    resolved_cargo = 1
  bundle = read_cached_shipping_points_bundle(
    seller.id,
    cargo_type=int(resolved_cargo),
    wb_supply_id=wb_supply_id,
  )
  if not bundle:
    return None
  sc_points, pp_points = bundle
  target = int(shipping_point_id)
  for point in sc_points + pp_points:
    if int(point.get("id") or 0) == target:
      return point
  return None


def validate_shipping_point_for_deliver(
  seller: Seller,
  shipping_point_id: int,
  *,
  shipping_point_office_type: str | None = None,
  wb_supply_id: str | None = None,
  shipping_date: date | None = None,
  client=None,
) -> dict:
  """
  Выбранный в модалке пункт должен быть в кэше shipping-points WB,
  а не ID обслуживаемого склада FBS.
  """
  from apps.orders.services.supply_flow import SupplyFlowError

  target = int(shipping_point_id)
  serviced = seller_serviced_location_ids(seller)
  if target in serviced:
    raise SupplyFlowError(
      f"#{target} — это обслуживаемый склад FBS, а не пункт отгрузки. "
      "Выберите СЦ или ПВЗ из списка в окне «В доставку».",
      code="shipping_point_is_warehouse",
    )

  if client is None:
    from apps.orders.services.assembly import _get_client

    client = _get_client(seller)

  point = lookup_shipping_point_in_cache(
    seller,
    target,
    wb_supply_id=wb_supply_id,
    client=client,
  )
  if point is None and wb_supply_id:
    point = lookup_shipping_point_live(
      client,
      wb_supply_id,
      target,
      shipping_date=shipping_date,
    )
  if point is None:
    raise SupplyFlowError(
      f"Пункт отгрузки #{target} не найден в актуальном списке WB. "
      "Подождите загрузку списка (1–2 мин) или нажмите «Обновить список», затем выберите пункт снова.",
      code="shipping_point_unknown",
    )

  office = _normalize_text(point.get("officeType"))
  if office == "sw":
    raise SupplyFlowError(
      f"#{target} — склад продавца (sw), а не СЦ/ПВЗ отгрузки.",
      code="shipping_point_is_warehouse",
    )

  hint = _normalize_text(shipping_point_office_type)
  if hint in PVZ_OFFICE_TYPES or hint == "pp":
    if office not in PVZ_OFFICE_TYPES:
      raise SupplyFlowError(
        f"Пункт #{target} не является ПВЗ. Переключитесь на вкладку «ПВЗ» или выберите другой пункт.",
        code="shipping_point_type_mismatch",
      )
  elif hint in ("sc", "sw") or not hint:
    if office != "sc":
      raise SupplyFlowError(
        f"Пункт #{target} не является сортировочным центром. "
        "Для отгрузки на СЦ выберите вкладку «СЦ / склад WB».",
        code="shipping_point_type_mismatch",
      )

  return point