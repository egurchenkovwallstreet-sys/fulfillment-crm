"""Клиент API Wildberries FBS (marketplace-api)."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone

import httpx
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

PAGE_LIMIT = 1000
REQUEST_INTERVAL_SEC = 0.1
RATE_LIMIT_MAX_RETRIES = 5
RATE_LIMIT_BASE_DELAY_SEC = 2.0
# После POST /supplies WB не сразу принимает PATCH заказов — иначе 409.
SUPPLY_CREATE_SETTLE_SEC = 0.8
# PATCH .../supplies/{id}/orders — не более 100 заказов за запрос (WB API)
SUPPLY_ORDERS_BATCH_SIZE = 100


def _extract_trbx_id_list(payload: object) -> list[str]:
  ids: list[str] = []
  if isinstance(payload, dict):
    for key in ("trbxIds", "trbxids", "trbxes", "data", "result"):
      nested = payload.get(key)
      if not isinstance(nested, list):
        continue
      for item in nested:
        if isinstance(item, dict):
          raw = item.get("id") or item.get("trbxId") or item.get("trbx_id")
          if raw is not None:
            ids.append(str(raw))
        elif item is not None:
          ids.append(str(item))
      if ids:
        return ids
  if isinstance(payload, list):
    for item in payload:
      if isinstance(item, dict):
        raw = item.get("id") or item.get("trbxId") or item.get("trbx_id")
        if raw is not None:
          ids.append(str(raw))
      elif item is not None:
        ids.append(str(item))
  return ids


class WBApiError(Exception):
  def __init__(
    self,
    message: str,
    status_code: int | None = None,
    code: str = "",
    *,
    payload: dict | list | None = None,
  ):
    super().__init__(message)
    self.status_code = status_code
    self.code = code or ""
    if isinstance(payload, (dict, list)):
      self.payload = payload
    else:
      self.payload = {}


def _looks_like_order_meta_item(item: dict) -> bool:
  if any(key in item for key in ("metaDetails", "meta_details", "meta")):
    return True
  has_id = any(key in item for key in ("id", "orderId", "order_id", "orderID"))
  nested = any(
    key in item and isinstance(item.get(key), (list, dict))
    for key in ("orders", "data", "result")
  )
  return has_id and not nested


def parse_orders_meta_payload(payload: dict | list | None) -> list[dict]:
  """Достать заказы из ответа POST /orders/meta — WB отдаёт разные обёртки."""
  found: list[dict] = []

  def walk(node: object, depth: int = 0) -> None:
    if found or node is None or depth > 6:
      return
    if isinstance(node, list):
      dicts = [item for item in node if isinstance(item, dict)]
      if dicts and all(_looks_like_order_meta_item(item) for item in dicts):
        found.extend(dicts)
        return
      for item in dicts:
        walk(item, depth + 1)
        if found:
          return
      return
    if not isinstance(node, dict):
      return
    if _looks_like_order_meta_item(node):
      found.append(node)
      return
    for key in ("orders", "data", "result", "items", "metas", "ordersMeta", "content"):
      if key in node:
        walk(node.get(key), depth + 1)
        if found:
          return
    values = list(node.values())
    if values and all(isinstance(value, dict) for value in values):
      items: list[dict] = []
      for key, value in node.items():
        if not _looks_like_order_meta_item(value):
          continue
        item = dict(value)
        if item.get("id") is None:
          try:
            item["id"] = int(key)
          except (TypeError, ValueError):
            pass
        items.append(item)
      if items:
        found.extend(items)

  walk(payload)
  return found


@dataclass
class WBOrderData:
  wb_order_id: int
  barcode: str
  warehouse_id: int | None = None
  office_id: int | None = None
  delivery_type: str = ""
  created_at: datetime | None = None


@dataclass
class WBWarehouseData:
  wb_warehouse_id: int
  name: str = ""
  address: str = ""
  office_id: int | None = None


@dataclass
class WBFetchResult:
  orders: list[WBOrderData] = field(default_factory=list)
  pages: int = 0
  raw_total: int = 0
  skipped_no_barcode: int = 0


class WBClient:
  def __init__(self, token: str, base_url: str | None = None):
    if not token:
      raise WBApiError("Токен WB не задан")
    self._token = token
    self._base_url = (base_url or settings.WB_API_BASE_URL).rstrip("/")

  def _headers(self) -> dict[str, str]:
    return {"Authorization": self._token}

  def _request(self, method: str, path: str, **kwargs) -> dict | list:
    url = f"{self._base_url}{path}"
    response: httpx.Response | None = None
    for attempt in range(RATE_LIMIT_MAX_RETRIES):
      try:
        with httpx.Client(timeout=30.0) as client:
          response = client.request(method, url, headers=self._headers(), **kwargs)
      except httpx.RequestError as exc:
        raise WBApiError(f"Ошибка сети WB API: {exc}") from exc

      if response.status_code == 429 and attempt < RATE_LIMIT_MAX_RETRIES - 1:
        delay = min(RATE_LIMIT_BASE_DELAY_SEC * (2 ** attempt), 15.0)
        logger.warning(
          "WB rate limit %s %s, retry in %.1fs (attempt %s/%s)",
          method,
          path,
          delay,
          attempt + 1,
          RATE_LIMIT_MAX_RETRIES,
        )
        time.sleep(delay)
        continue
      break

    if response is None:
      raise WBApiError("WB API: пустой ответ")

    if response.status_code == 401:
      raise WBApiError("Токен WB недействителен", status_code=401, code="unauthorized")
    if response.status_code == 429:
      raise WBApiError("Превышен лимит запросов WB API", status_code=429, code="rate_limit")
    if response.status_code >= 400:
      payload: dict | list = {}
      try:
        raw = response.json()
        if isinstance(raw, (dict, list)):
          payload = raw
      except ValueError:
        payload = {}
      wb_code = ""
      wb_message = ""
      if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        first = payload[0]
        wb_code = str(first.get("code") or "")
        wb_message = str(
          first.get("message")
          or first.get("errorText")
          or first.get("detail")
          or ""
        )
      elif isinstance(payload, dict):
        wb_code = str(payload.get("code") or payload.get("title") or payload.get("error") or "")
        wb_message = str(
          payload.get("message")
          or payload.get("detail")
          or payload.get("error")
          or ""
        )
      if not wb_message:
        wb_message = str(response.text[:500] or f"WB API ошибка {response.status_code}")
      raise WBApiError(
        f"WB API ошибка {response.status_code}: {wb_message}",
        status_code=response.status_code,
        code=wb_code,
        payload=payload,
      )

    if not response.content:
      return {}
    return response.json()

  def fetch_new_orders(self) -> WBFetchResult:
    """GET /api/v3/orders/new — все новые сборочные задания FBS (с пагинацией)."""
    result = WBFetchResult()
    next_cursor = 0
    seen_ids: set[int] = set()

    while True:
      payload = self._request(
        "GET",
        "/api/v3/orders/new",
        params={"limit": PAGE_LIMIT, "next": next_cursor},
      )
      if not isinstance(payload, dict):
        break

      orders = payload.get("orders") or []
      result.pages += 1
      result.raw_total += len(orders)

      for item in orders:
        wb_id = item.get("id")
        if wb_id is None:
          continue
        wb_id = int(wb_id)
        if wb_id in seen_ids:
          continue
        seen_ids.add(wb_id)

        parsed = _parse_order_item(item, result)
        if parsed is None:
          if not _extract_barcode(item):
            logger.warning("WB order %s without barcode, skipped", wb_id)
          continue
        result.orders.append(parsed)

      next_val = payload.get("next", 0) or 0
      try:
        next_cursor = int(next_val)
      except (TypeError, ValueError):
        next_cursor = 0

      if not orders or next_cursor == 0:
        break

      time.sleep(REQUEST_INTERVAL_SEC)

    return result

  def fetch_fbs_orders_for_period(self, days: int = 30) -> WBFetchResult:
    """Новые + архив FBS за период (без дублей по ID)."""
    merged: dict[int, WBOrderData] = {}
    for source in (self.fetch_new_orders(), self.fetch_recent_orders(days=days)):
      for order in source.orders:
        existing = merged.get(order.wb_order_id)
        if existing is None:
          merged[order.wb_order_id] = order
          continue
        if existing.warehouse_id is None and order.warehouse_id is not None:
          existing.warehouse_id = order.warehouse_id
        if existing.office_id is None and order.office_id is not None:
          existing.office_id = order.office_id
        if not existing.delivery_type and order.delivery_type:
          existing.delivery_type = order.delivery_type
        if existing.created_at is None and order.created_at is not None:
          existing.created_at = order.created_at
        if not existing.barcode and order.barcode:
          existing.barcode = order.barcode

    result = WBFetchResult()
    result.orders = list(merged.values())
    result.raw_total = len(result.orders)
    return result

  def fetch_order_stickers(
    self,
    order_ids: list[int],
    *,
    sticker_type: str = "png",
    width: int = 58,
    height: int = 40,
  ) -> list[dict]:
    """POST /api/v3/orders/stickers — стикеры сборочных заданий."""
    if not order_ids:
      return []

    stickers: list[dict] = []
    batch_size = 100

    for i in range(0, len(order_ids), batch_size):
      batch = order_ids[i : i + batch_size]
      payload = self._request(
        "POST",
        "/api/v3/orders/stickers",
        params={"type": sticker_type, "width": width, "height": height},
        json={"orders": batch},
      )
      if isinstance(payload, dict):
        stickers.extend(payload.get("stickers") or [])
      time.sleep(REQUEST_INTERVAL_SEC)

    return stickers

  def fetch_order_statuses(self, order_ids: list[int]) -> list[dict]:
    """POST /api/v3/orders/status — статусы сборочных заданий."""
    if not order_ids:
      return []

    statuses: list[dict] = []
    batch_size = 100

    for i in range(0, len(order_ids), batch_size):
      batch = order_ids[i : i + batch_size]
      payload = self._request(
        "POST",
        "/api/v3/orders/status",
        json={"orders": batch},
      )
      if isinstance(payload, dict):
        statuses.extend(payload.get("orders") or [])
      time.sleep(REQUEST_INTERVAL_SEC)

    return statuses

  def fetch_recent_order_ids(self, days: int = 30) -> set[int]:
    """GET /api/v3/orders — ID заказов за последние N дней (как в ЛК WB)."""
    return {order.wb_order_id for order in self.fetch_recent_orders(days=days).orders}

  def fetch_recent_orders(self, days: int = 30) -> WBFetchResult:
    """GET /api/v3/orders — архив заказов (макс. 30 дней за запрос по документации WB)."""
    result = WBFetchResult()
    date_from = int(time.time()) - days * 24 * 3600
    next_cursor = 0
    seen_ids: set[int] = set()

    while True:
      payload = self._request(
        "GET",
        "/api/v3/orders",
        params={"limit": PAGE_LIMIT, "next": next_cursor, "dateFrom": date_from},
      )
      if not isinstance(payload, dict):
        break

      orders = payload.get("orders") or []
      result.pages += 1
      result.raw_total += len(orders)

      for item in orders:
        wb_id = item.get("id")
        if wb_id is None:
          continue
        wb_id = int(wb_id)
        if wb_id in seen_ids:
          continue
        seen_ids.add(wb_id)

        parsed = _parse_order_item(item, result)
        if parsed is None:
          continue
        result.orders.append(parsed)

      next_val = payload.get("next", 0) or 0
      try:
        next_cursor = int(next_val)
      except (TypeError, ValueError):
        next_cursor = 0

      if not orders or next_cursor == 0:
        break

      time.sleep(REQUEST_INTERVAL_SEC)

    return result

  def fetch_supplies(self) -> list[dict]:
    """GET /api/v3/supplies — список поставок FBS."""
    supplies: list[dict] = []
    next_cursor = 0

    while True:
      payload = self._request(
        "GET",
        "/api/v3/supplies",
        params={"limit": PAGE_LIMIT, "next": next_cursor},
      )
      if not isinstance(payload, dict):
        break

      batch = payload.get("supplies") or []
      supplies.extend(batch)

      next_val = payload.get("next", 0) or 0
      try:
        next_cursor = int(next_val)
      except (TypeError, ValueError):
        next_cursor = 0

      if not batch or next_cursor == 0:
        break

      time.sleep(REQUEST_INTERVAL_SEC)

    return supplies

  def fetch_supply_order_ids(self, supply_id: str) -> list[int]:
    """GET /api/marketplace/v3/supplies/{id}/order-ids — ID заказов в поставке."""
    payload = self._request(
      "GET",
      f"/api/marketplace/v3/supplies/{supply_id}/order-ids",
    )
    if not isinstance(payload, dict):
      return []
    ids: list[int] = []
    for raw_id in payload.get("orderIds") or []:
      try:
        ids.append(int(raw_id))
      except (TypeError, ValueError):
        continue
    return ids

  def fetch_delivery_order_ids(self) -> set[int]:
    """ID заказов из поставок, переданных в доставку (done=true)."""
    order_ids: set[int] = set()
    for supply in self.fetch_supplies():
      if not supply.get("done"):
        continue
      supply_id = supply.get("id")
      if not supply_id:
        continue
      order_ids.update(self.fetch_supply_order_ids(str(supply_id)))
      time.sleep(REQUEST_INTERVAL_SEC)
    return order_ids

  def fetch_seller_warehouses(self) -> list[dict]:
    """GET /api/v3/warehouses — склады продавца FBS."""
    payload = self._request("GET", "/api/v3/warehouses")
    if isinstance(payload, list):
      return payload
    if isinstance(payload, dict):
      return payload.get("warehouses") or payload.get("data") or []
    return []

  def bind_order_sgtin(self, order_id: int, sgtins: list[str]) -> None:
    """PUT /api/v3/orders/{orderId}/meta/sgtin — привязка кода ЧЗ к сборочному заданию."""
    if not sgtins:
      raise WBApiError("Не передан код ЧЗ")
    self._request(
      "PUT",
      f"/api/v3/orders/{order_id}/meta/sgtin",
      json={"sgtins": sgtins},
    )

  def delete_order_meta(self, order_id: int, *, key: str = "sgtin") -> None:
    """DELETE /api/v3/orders/{orderId}/meta — удаление метаданных заказа."""
    self._request(
      "DELETE",
      f"/api/v3/orders/{order_id}/meta",
      params={"key": key},
    )

  def fetch_orders_meta(self, order_ids: list[int]) -> list[dict]:
    """POST /api/marketplace/v3/orders/meta — метаданные и статусы проверки ЧЗ."""
    if not order_ids:
      return []
    body = {"orders": [int(item) for item in order_ids[:100]]}
    last_payload: dict | list | None = None
    for path in ("/api/marketplace/v3/orders/meta", "/api/v3/orders/meta"):
      try:
        payload = self._request("POST", path, json=body)
      except WBApiError as exc:
        if exc.status_code in (400, 404, 405):
          continue
        raise
      last_payload = payload
      items = parse_orders_meta_payload(payload)
      if items:
        return items
    keys = ",".join(sorted(last_payload.keys())) if isinstance(last_payload, dict) else type(last_payload).__name__
    logger.warning("WB orders/meta empty payload keys=%s ids=%s", keys, body["orders"][:8])
    return []

  def create_supply(self, name: str) -> str:
    """POST /api/v3/supplies — создать поставку FBS."""
    payload = self._request("POST", "/api/v3/supplies", json={"name": name})
    if isinstance(payload, dict):
      supply_id = payload.get("id")
      if supply_id is not None:
        return str(supply_id)
    raise WBApiError("Не удалось создать поставку WB")

  def fetch_reshipment_order_ids(self) -> set[int]:
    """GET /api/v3/supplies/orders/reshipment — заказы на повторную отгрузку."""
    payload = self._request("GET", "/api/v3/supplies/orders/reshipment")
    if isinstance(payload, dict):
      items = payload.get("orders") or []
    elif isinstance(payload, list):
      items = payload
    else:
      items = []
    ids: set[int] = set()
    for item in items:
      if isinstance(item, dict):
        raw = item.get("orderID") or item.get("orderId") or item.get("id")
      else:
        raw = item
      try:
        ids.add(int(raw))
      except (TypeError, ValueError):
        continue
    return ids

  def add_orders_to_supply(self, supply_id: str, order_ids: list[int]) -> None:
    """PATCH .../supplies/{supplyId}/orders — добавить или перенести заказы в поставку."""
    if not order_ids:
      raise WBApiError("Не переданы ID заказов")
    supply_id = str(supply_id).strip()
    for offset in range(0, len(order_ids), SUPPLY_ORDERS_BATCH_SIZE):
      batch = {"orders": [int(item) for item in order_ids[offset:offset + SUPPLY_ORDERS_BATCH_SIZE]]}
      last_error: WBApiError | None = None
      added = False
      for path in (
        f"/api/marketplace/v3/supplies/{supply_id}/orders",
        f"/api/v3/supplies/{supply_id}/orders",
      ):
        try:
          self._request("PATCH", path, json=batch)
          added = True
          break
        except WBApiError as exc:
          last_error = exc
          # 409 — конфликт правил WB, второй путь его не исправит и сожжёт лимит (409 = 10 запросов).
          if exc.status_code in (400, 404, 405):
            continue
          raise
      if not added:
        logger.warning(
          "WB add_orders_to_supply failed supply=%s ids=%s status=%s code=%s msg=%s",
          supply_id,
          batch["orders"][:8],
          getattr(last_error, "status_code", None),
          getattr(last_error, "code", ""),
          last_error,
        )
        raise last_error or WBApiError("WB не принял заказы в поставку")
      if offset + SUPPLY_ORDERS_BATCH_SIZE < len(order_ids):
        time.sleep(REQUEST_INTERVAL_SEC)

  def fetch_supply(self, supply_id: str) -> dict:
    """GET /api/v3/supplies/{supplyId} — детали поставки."""
    payload = self._request("GET", f"/api/v3/supplies/{supply_id}")
    return payload if isinstance(payload, dict) else {}

  def fetch_shipping_points(self, city: str, cargo_type: int) -> list[dict]:
    """Устаревший метод WB (отключён с 20.11.2026). Используйте fetch_supply_shipping_points."""
    payload = self._request(
      "GET",
      "/api/marketplace/v3/fbs/shipping-points",
      params={"city": city, "cargoType": cargo_type},
    )
    if isinstance(payload, dict):
      return payload.get("shippingPoints") or []
    return []

  def fetch_supply_shipping_points(
    self,
    supply_id: str,
    *,
    city: str,
    office_type: str,
    shipping_dt: str | None = None,
  ) -> list[dict]:
    """GET /api/marketplace/v3/fbs/supplies/{supplyId}/shipping-points (с 10.2025)."""
    supply_id = str(supply_id or "").strip()
    if not supply_id:
      raise WBApiError("Не указан ID поставки WB", status_code=400, code="no_supply")
    params: dict[str, str] = {
      "city": city,
      "officeType": office_type,
    }
    if shipping_dt:
      params["shippingDt"] = shipping_dt
    payload = self._request(
      "GET",
      f"/api/marketplace/v3/fbs/supplies/{supply_id}/shipping-points",
      params=params,
    )
    if isinstance(payload, dict):
      return payload.get("shippingPoints") or []
    return []

  def set_supplies_shipping_method(self, items: list[dict]) -> None:
    """PATCH /api/marketplace/v3/fbs/supplies/shipping-method — дата и пункт отгрузки."""
    if not items:
      return
    payload = self._request(
      "PATCH",
      "/api/marketplace/v3/fbs/supplies/shipping-method",
      json={"data": items},
    )
    if not isinstance(payload, dict):
      raise WBApiError(
        "WB не вернул результат установки параметров отгрузки",
        status_code=502,
      )
    results = payload.get("results")
    if not isinstance(results, list):
      raise WBApiError(
        "WB не вернул results для параметров отгрузки",
        status_code=502,
        payload=payload,
      )
    by_supply_id = {
      str(result.get("supplyId") or ""): result
      for result in results
      if isinstance(result, dict) and result.get("supplyId")
    }
    for item in items:
      supply_id = str(item.get("supplyId") or "")
      if not supply_id:
        continue
      result = by_supply_id.get(supply_id)
      if not result:
        raise WBApiError(
          f"WB не подтвердил параметры отгрузки для поставки {supply_id}",
          status_code=409,
          payload=payload,
        )
      if result.get("error"):
        err = result["error"]
        detail = str(err.get("detail") or err.get("code") or "unknown")
        raise WBApiError(
          f"Не удалось установить параметры отгрузки {supply_id}: {detail}",
          status_code=409,
          code=detail,
          payload={"result": result, "response": payload},
        )
      if result.get("success") is not True:
        raise WBApiError(
          f"WB отклонил параметры отгрузки для поставки {supply_id}",
          status_code=409,
          payload={"result": result, "response": payload},
        )

  def deliver_supply(self, supply_id: str) -> None:
    """PATCH /api/v3/supplies/{supplyId}/deliver — передать поставку в доставку."""
    self._request("PATCH", f"/api/v3/supplies/{supply_id}/deliver")

  def create_supply_trbx(self, supply_id: str, amount: int) -> list[str]:
    """POST /api/v3/supplies/{supplyId}/trbx — добавить грузоместа (ПВЗ)."""
    if amount < 1:
      return []
    payload = self._request(
      "POST",
      f"/api/v3/supplies/{supply_id}/trbx",
      json={"amount": int(amount)},
    )
    if isinstance(payload, dict):
      raw = payload.get("trbxIds") or payload.get("trbxids") or []
      return [str(item) for item in raw if str(item).strip()]
    return []

  def list_supply_trbx(self, supply_id: str) -> list[str]:
    """GET /api/v3/supplies/{supplyId}/trbx — список ID грузомест."""
    payload = self._request("GET", f"/api/v3/supplies/{supply_id}/trbx")
    return _extract_trbx_id_list(payload)

  def delete_supply_trbx(self, supply_id: str, trbx_ids: list[str]) -> None:
    """DELETE /api/v3/supplies/{supplyId}/trbx — удалить грузоместа."""
    normalized = [str(item).strip() for item in trbx_ids if str(item).strip()]
    if not normalized:
      return
    self._request(
      "DELETE",
      f"/api/v3/supplies/{supply_id}/trbx",
      json={"trbxIds": normalized},
    )

  def fetch_trbx_stickers(
    self,
    supply_id: str,
    trbx_ids: list[str],
    *,
    barcode_type: str = "png",
  ) -> dict | list:
    """POST /api/v3/supplies/{supplyId}/trbx/stickers — QR коробов."""
    normalized = [str(item).strip() for item in trbx_ids if str(item).strip()]
    body: dict = {}
    if normalized:
      body["trbxIds"] = normalized
    payload = self._request(
      "POST",
      f"/api/v3/supplies/{supply_id}/trbx/stickers",
      params={"type": barcode_type},
      json=body,
    )
    return payload if isinstance(payload, (dict, list)) else {}

  def fetch_supply_barcode(self, supply_id: str, *, barcode_type: str = "png") -> dict:
    """GET /api/v3/supplies/{supplyId}/barcode — QR-код поставки."""
    payload = self._request(
      "GET",
      f"/api/v3/supplies/{supply_id}/barcode",
      params={"type": barcode_type},
    )
    return payload if isinstance(payload, dict) else {}

  def fetch_warehouse_stocks_by_chrt_ids(
    self,
    warehouse_id: int,
    chrt_ids: list[int],
  ) -> list[dict]:
    """POST /api/v3/stocks/{warehouseId} — остатки по chrtId (ID размера WB)."""
    normalized = sorted({int(item) for item in chrt_ids if int(item) > 0})
    if not normalized:
      return []

    stocks: list[dict] = []
    batch_size = 1000
    for i in range(0, len(normalized), batch_size):
      batch = normalized[i : i + batch_size]
      payload = self._request(
        "POST",
        f"/api/v3/stocks/{warehouse_id}",
        json={"chrtIds": batch},
      )
      if isinstance(payload, dict):
        stocks.extend(payload.get("stocks") or [])
      elif isinstance(payload, list):
        stocks.extend(payload)
      time.sleep(REQUEST_INTERVAL_SEC)
    return stocks

  def fetch_warehouse_stocks_by_skus(
    self,
    warehouse_id: int,
    skus: list[str],
  ) -> list[dict]:
    """Обратная совместимость — не используйте, WB отключил sku в API остатков."""
    return self.fetch_warehouse_stocks_by_chrt_ids(
      warehouse_id,
      [int(sku) for sku in skus if str(sku).isdigit()],
    )

  def update_warehouse_stocks(
    self,
    warehouse_id: int,
    stocks: list[dict],
  ) -> None:
    """PUT /api/v3/stocks/{warehouseId} — установить остатки по chrtId."""
    if not stocks:
      return

    payload_stocks: list[dict] = []
    for item in stocks:
      if not isinstance(item, dict):
        continue
      chrt_id = item.get("chrtId")
      if chrt_id is None:
        chrt_id = item.get("chrtID")
      try:
        chrt_id = int(chrt_id)
      except (TypeError, ValueError):
        continue
      if chrt_id <= 0:
        continue
      payload_stocks.append({
        "chrtId": chrt_id,
        "amount": max(0, int(item.get("amount") or 0)),
      })
    if not payload_stocks:
      return

    batch_size = 1000
    for i in range(0, len(payload_stocks), batch_size):
      batch = payload_stocks[i : i + batch_size]
      self._request(
        "PUT",
        f"/api/v3/stocks/{warehouse_id}",
        json={"stocks": batch},
      )
      time.sleep(REQUEST_INTERVAL_SEC)


def _parse_order_item(item: dict, result: WBFetchResult) -> WBOrderData | None:
  wb_id = item.get("id")
  if wb_id is None:
    return None
  wb_id = int(wb_id)
  barcode = _extract_barcode(item)
  if not barcode:
    result.skipped_no_barcode += 1
    return None
  return WBOrderData(
    wb_order_id=wb_id,
    barcode=barcode,
    warehouse_id=_extract_warehouse_id(item),
    office_id=_extract_office_id(item),
    delivery_type=_extract_delivery_type(item),
    created_at=_extract_created_at(item),
  )


def _extract_barcode(order_item: dict) -> str:
  skus = order_item.get("skus") or []
  if skus:
    return str(skus[0]).strip()
  article = order_item.get("article")
  if article:
    return str(article).strip()
  return ""


def _extract_warehouse_id(order_item: dict) -> int | None:
  for key in ("warehouseId", "warehouse_id"):
    wh_id = order_item.get(key)
    if wh_id is not None:
      try:
        return int(wh_id)
      except (TypeError, ValueError):
        pass
  return None


def _extract_office_id(order_item: dict) -> int | None:
  for key in ("officeId", "office_id"):
    office_id = order_item.get(key)
    if office_id is not None:
      try:
        return int(office_id)
      except (TypeError, ValueError):
        pass
  return None


def _extract_delivery_type(order_item: dict) -> str:
  value = order_item.get("deliveryType") or order_item.get("delivery_type") or ""
  return str(value).strip().lower()


def _parse_wb_datetime(value) -> datetime | None:
  if not value:
    return None
  if isinstance(value, datetime):
    if timezone.is_naive(value):
      return timezone.make_aware(value, dt_timezone.utc)
    return value
  if isinstance(value, (int, float)):
    try:
      ts = float(value)
      if ts > 1e12:
        ts /= 1000
      return timezone.make_aware(datetime.utcfromtimestamp(ts), dt_timezone.utc)
    except (ValueError, OSError):
      return None
  text = str(value).strip()
  if not text:
    return None
  text = text.replace("Z", "+00:00")
  try:
    parsed = datetime.fromisoformat(text)
  except ValueError:
    return None
  if timezone.is_naive(parsed):
    return timezone.make_aware(parsed, dt_timezone.utc)
  return parsed


def _extract_created_at(order_item: dict) -> datetime | None:
  for key in ("createdAt", "created_at", "dateCreated"):
    parsed = _parse_wb_datetime(order_item.get(key))
    if parsed:
      return parsed
  return None
