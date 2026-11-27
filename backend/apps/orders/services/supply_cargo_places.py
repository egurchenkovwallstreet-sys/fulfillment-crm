"""Грузоместа (trbx) FBS — отгрузка поставки в ПВЗ WB."""
from __future__ import annotations

import logging

from django.db import transaction

from apps.integrations.wb_client import WBApiError
from apps.orders.models import Supply, SupplyCargoPlace
from apps.orders.services.assembly import _get_client
from apps.orders.services.supply_flow import SupplyFlowError, assembly_supply_orders
from apps.sellers.models import Seller

logger = logging.getLogger(__name__)

PVZ_OFFICE_TYPES = frozenset({"pp", "pvz", "ppl"})


def shipping_point_requires_cargo_boxes(office_type: str | None) -> bool:
  token = str(office_type or "").strip().lower()
  return token in PVZ_OFFICE_TYPES


def max_cargo_boxes_for_supply(supply: Supply, seller: Seller) -> int:
  """Лимит WB: не больше половины числа заказов (минимум 1 при наличии заказов)."""
  count = len(assembly_supply_orders(supply, seller))
  if count <= 0:
    return 0
  return max(1, count // 2)


def _sync_cargo_places_from_wb(supply: Supply, trbx_ids: list[str]) -> None:
  existing = {
    str(row.wb_trbx_id): row
    for row in SupplyCargoPlace.objects.filter(supply=supply)
  }
  seen: set[str] = set()
  for index, raw_id in enumerate(trbx_ids, start=1):
    wb_id = str(raw_id or "").strip()
    if not wb_id:
      continue
    seen.add(wb_id)
    row = existing.get(wb_id)
    if row:
      if row.sort_order != index:
        row.sort_order = index
        row.save(update_fields=["sort_order", "updated_at"])
    else:
      SupplyCargoPlace.objects.create(
        supply=supply,
        wb_trbx_id=wb_id,
        sort_order=index,
      )
  stale_ids = [row.id for wb_id, row in existing.items() if wb_id not in seen]
  if stale_ids:
    SupplyCargoPlace.objects.filter(pk__in=stale_ids).delete()


def _sticker_files_ordered(payload: object) -> list[str]:
  """Base64 PNG/SVG из ответа WB POST .../trbx/stickers (только поле file)."""
  files: list[str] = []
  stickers = None
  if isinstance(payload, dict):
    raw = payload.get("stickers")
    if isinstance(raw, list):
      stickers = raw
  elif isinstance(payload, list):
    stickers = payload
  if stickers:
    for item in stickers:
      if not isinstance(item, dict):
        continue
      file_val = str(item.get("file") or "").strip()
      if file_val:
        files.append(file_val)
    if files:
      return files

  def walk(node: object) -> None:
    if isinstance(node, dict):
      file_val = str(node.get("file") or "").strip()
      trbx_id = (
        node.get("trbxId")
        or node.get("trbx_id")
        or node.get("id")
        or ""
      )
      if file_val and trbx_id:
        files.append(file_val)
      for key in ("stickers", "trbxes", "data", "result"):
        if key in node:
          walk(node.get(key))
    elif isinstance(node, list):
      for item in node:
        walk(item)

  walk(payload)
  return files


def _map_trbx_sticker_files(payload: object, trbx_ids: list[str]) -> dict[str, str]:
  """
  Сопоставить грузоместа со стикерами.
  WB в stickers[] часто отдаёт только file+barcode без trbxId — тогда порядок = trbxIds.
  """
  by_id: dict[str, str] = {}

  def walk_id_pairs(node: object) -> None:
    if isinstance(node, dict):
      file_val = str(node.get("file") or "").strip()
      trbx_id = (
        node.get("trbxId")
        or node.get("trbx_id")
        or node.get("id")
        or ""
      )
      if file_val and trbx_id:
        by_id[str(trbx_id)] = file_val
      for key in ("stickers", "trbxes", "data", "result", "trbxIds"):
        if key in node:
          walk_id_pairs(node.get(key))
    elif isinstance(node, list):
      for item in node:
        walk_id_pairs(item)

  walk_id_pairs(payload)
  if by_id:
    return by_id

  ordered = _sticker_files_ordered(payload)
  for index, wb_id in enumerate(trbx_ids):
    if index < len(ordered):
      by_id[str(wb_id)] = ordered[index]
  return by_id


@transaction.atomic
def ensure_supply_cargo_boxes(
  seller: Seller,
  supply: Supply,
  *,
  box_count: int,
  user=None,
) -> list[dict]:
  """
  Создать в WB нужное число грузомест и вернуть стикеры для печати.
  Вызывать до deliver для пунктов ПВЗ.
  """
  if not supply.wb_supply_id:
    raise SupplyFlowError("У поставки нет ID WB", code="no_supply")
  if box_count < 1:
    raise SupplyFlowError(
      "Укажите число транспортировочных коробов (грузомест) — от 1.",
      code="cargo_boxes_required",
    )
  max_allowed = max_cargo_boxes_for_supply(supply, seller)
  if max_allowed < 1:
    raise SupplyFlowError(
      "В поставке нет заказов для грузомест.",
      code="cargo_boxes_required",
    )
  if box_count > max_allowed:
    raise SupplyFlowError(
      f"WB разрешает не больше {max_allowed} грузомест для этой поставки "
      f"({max_allowed * 2} заказов максимум на {max_allowed} коробов).",
      code="cargo_boxes_limit",
    )

  client = _get_client(seller)
  try:
    current_ids = client.list_supply_trbx(supply.wb_supply_id)
  except WBApiError as exc:
    logger.warning("WB list trbx failed supply=%s: %s", supply.wb_supply_id, exc)
    current_ids = []

  _sync_cargo_places_from_wb(supply, current_ids)
  current_count = len(current_ids)

  if current_count < box_count:
    try:
      created = client.create_supply_trbx(supply.wb_supply_id, box_count - current_count)
    except WBApiError as exc:
      raise SupplyFlowError(
        f"WB не создал грузоместа: {exc}",
        code="wb_trbx_failed",
      ) from exc
    if created:
      for raw_id in created:
        token = str(raw_id).strip()
        if token and token not in current_ids:
          current_ids.append(token)
    else:
      try:
        current_ids = client.list_supply_trbx(supply.wb_supply_id)
      except WBApiError:
        pass
    _sync_cargo_places_from_wb(supply, current_ids)

  if len(current_ids) < box_count:
    raise SupplyFlowError(
      f"В WB создано {len(current_ids)} грузомест из {box_count}. "
      "Повторите через несколько секунд.",
      code="wb_trbx_incomplete",
    )

  if len(current_ids) > box_count:
    excess = current_ids[box_count:]
    try:
      client.delete_supply_trbx(supply.wb_supply_id, excess)
      current_ids = current_ids[:box_count]
      _sync_cargo_places_from_wb(supply, current_ids)
    except WBApiError as exc:
      logger.warning(
        "WB delete excess trbx failed supply=%s: %s",
        supply.wb_supply_id,
        exc,
      )

  places = list(
    SupplyCargoPlace.objects.filter(supply=supply).order_by("sort_order", "id")[:box_count]
  )
  trbx_ids = [place.wb_trbx_id for place in places if place.wb_trbx_id]
  if len(trbx_ids) < box_count:
    raise SupplyFlowError(
      "Не удалось синхронизировать грузоместа с WB.",
      code="wb_trbx_incomplete",
    )

  try:
    raw_stickers = client.fetch_trbx_stickers(supply.wb_supply_id, trbx_ids)
    by_id = _map_trbx_sticker_files(raw_stickers, trbx_ids)
  except WBApiError as exc:
    raise SupplyFlowError(
      f"WB не вернул QR грузомест: {exc}",
      code="wb_trbx_stickers_failed",
    ) from exc

  if len(by_id) < box_count:
    raise SupplyFlowError(
      "WB вернул стикеры не для всех грузомест — повторите печать коробов.",
      code="wb_trbx_stickers_failed",
    )
  result: list[dict] = []
  for place in places:
    file_val = (place.sticker_file or "").strip() or by_id.get(place.wb_trbx_id, "")
    if file_val and file_val != (place.sticker_file or "").strip():
      place.sticker_file = file_val
      place.save(update_fields=["sticker_file", "updated_at"])
    result.append({
      "trbx_id": place.wb_trbx_id,
      "sort_order": place.sort_order,
      "sticker_file": file_val,
    })

  from apps.integrations.models import AuditLog

  AuditLog.objects.create(
    user=user,
    seller=seller,
    action_type=AuditLog.ActionType.SUPPLY,
    message=f"Грузоместа ПВЗ: {box_count} шт. для поставки {supply.wb_supply_id}",
    details={
      "supply_id": supply.id,
      "wb_supply_id": supply.wb_supply_id,
      "box_count": box_count,
      "trbx_ids": trbx_ids,
    },
  )
  return result