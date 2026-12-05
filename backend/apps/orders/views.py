import logging

from django.db.models import Count, Prefetch
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsManager
from apps.accounts.tenant import get_seller_for_user, get_supply_for_user, sellers_for_user
from apps.integrations.marketplace import OZON, WB, filter_sellers_qs, parse_marketplace
from apps.sellers.models import Seller, SellerWarehouse
from apps.sellers.serializers import SellerWarehouseSerializer

from apps.orders.services.assembly import AssemblyError
from apps.orders.services.supply_flow import (
  delivery_stage_orders_queryset,
  delivery_stage_supplies_queryset,
  new_stage_orders_queryset,
  picking_stage_orders_queryset,
)
from apps.orders.services.wb_status import WB_STAGE_QUERIES, wb_active_q
from .services.supply_sync import sync_supplies_from_wb
from apps.sellers.services.warehouse_filter import (
  filter_orders_for_assembly,
  filter_orders_queryset,
  filter_supplies_for_assembly,
)

from .models import Order, PickList, Supply
from .serializers import (
  AssemblyBindMarkingOrderSerializer,
  AssemblyWorkflowModeSerializer,
  BatchBindScanSerializer,
  BindMarkingSerializer,
  DeliverySupplySerializer,
  MoveOrdersToNewSupplySerializer,
  OrderActionSerializer,
  OrderAssemblySerializer,
  OrderPrintSerializer,
  OrderSerializer,
  OrderSyncSerializer,
  PickListBriefSerializer,
  PickListGenerateSerializer,
  PickListSerializer,
  ReplaceOrderSerializer,
  ResetAssemblyMarkingSerializer,
  ReprintStickerSerializer,
  ScanPrintSerializer,
  SellerAssemblyCountersSerializer,
  SendToDeliverySerializer,
  SupplyBulkDeliverSerializer,
  SupplyDeliverSerializer,
  SupplySerializer,
  VerifyMarkingSerializer,
  PushMarkingWbSerializer,
)
from .services.assembly import (
  AssemblyError,
  bind_marking_and_print,
  fetch_stickers_for_orders,
  fetch_missing_assembly_stickers,
  get_seller_stage_counts,
  get_seller_wb_tab_counts,
  remove_order_from_assembly,
  restore_order_to_assembly,
  hidden_restorable_orders_queryset,
  replace_order_item,
  reset_assembly_marking_for_pick_list,
  scan_order_barcode,
  start_assembly,
)
from .services.assembly_queue import (
  get_assembly_queue_status,
  order_in_assembly,
)
from .services.marking_verification import push_marking_to_wb_orders, verify_marking_orders
from .services.supply_flow import (
  SupplyFlowError,
  _serialize_shipping_point_for_api,
  fetch_all_russia_sc_shipping_points,
  fetch_seller_shipping_points,
  fetch_supply_barcode,
  move_orders_to_new_supply,
  list_move_target_supplies,
  refresh_supply_readiness,
  schedule_shipping_points_prefetch,
  send_order_to_assembly,
  send_order_to_delivery,
  send_orders_to_assembly_bulk,
  send_supplies_to_delivery_bulk,
  send_supply_to_delivery,
)
from .services.pick_list import (
  PickListError,
  active_wb_pick_lists,
  archived_wb_pick_lists,
  delete_active_pick_list,
  generate_pick_lists,
  preview_pick_list,
  preview_pick_lists,
)
from .services.supply_flow import cancelled_orders_in_active_supplies
from .services.batch_assembly import (
  bind_ozon_batch_scan,
  bind_wb_batch_scan,
  generate_ozon_pick_list,
  get_ozon_batch_ribbon,
  get_wb_batch_ribbon,
)
from .services.ozon_assembly import OzonAssemblyError
from .services.sync_orders import SyncError, sync_all_active_sellers, sync_orders_for_seller

logger = logging.getLogger(__name__)


def _serialize_wb_pick_lists_for_api(seller, user) -> list:
  lists = active_wb_pick_lists(seller)
  if not lists:
    return []
  try:
    qs = _pick_lists_queryset_for_user(user).filter(pk__in=[item.pk for item in lists])
    return PickListSerializer(qs, many=True).data
  except Exception:
    logger.exception("Pick list serialization failed seller_id=%s", seller.id)
    return []


def _assembly_error_response(exc: Exception, *, status_code=status.HTTP_400_BAD_REQUEST):
  payload = {"detail": str(exc), "code": getattr(exc, "code", "error")}
  order = getattr(exc, "order", None)
  if order is not None:
    payload["order"] = OrderPrintSerializer(order).data
  return Response(payload, status=status_code)


def _dashboard_stats_from_counts(counts: dict) -> dict:
  return {
    "new_orders": int(counts.get("new", 0) or 0),
    "in_assembly": int(counts.get("in_picking", 0) or 0),
    "in_delivery": int(counts.get("in_delivery", 0) or 0),
  }


def _aggregate_sync_dashboard_stats(results: list[dict]) -> dict:
  totals = {"new": 0, "in_picking": 0, "in_delivery": 0}
  for item in results:
    src = item.get("wb_counts") or item.get("live_counts") or {}
    totals["new"] += int(src.get("new", 0) or 0)
    totals["in_picking"] += int(src.get("in_picking", 0) or 0)
    totals["in_delivery"] += int(src.get("in_delivery", 0) or 0)
  return _dashboard_stats_from_counts(totals)


def _stage_totals_for_sellers(sellers) -> tuple[dict[str, int], object | None]:
  totals = {"new": 0, "in_picking": 0, "in_delivery": 0}
  latest_sync = None
  for seller in sellers:
    counts = get_seller_wb_tab_counts(seller, assembly_only=True)
    totals["new"] += counts["new"]
    totals["in_picking"] += counts["in_picking"]
    totals["in_delivery"] += counts["in_delivery"]
    if seller.wb_counts_synced_at and (
      latest_sync is None or seller.wb_counts_synced_at > latest_sync
    ):
      latest_sync = seller.wb_counts_synced_at
  return totals, latest_sync


def _orders_queryset_for_user(user):
  qs = Order.objects.select_related("seller", "product", "product__cell")
  if user.role == "seller":
    if not user.seller_id:
      return qs.none()
    qs = qs.filter(seller_id=user.seller_id)
    return filter_orders_queryset(qs, seller=get_seller_for_user(user, user.seller_id))
  fulfillment = sellers_for_user(user)
  return filter_orders_queryset(qs.filter(seller__in=fulfillment))


def _pick_lists_queryset_for_user(user):
  qs = PickList.objects.select_related("seller").prefetch_related("items__cell", "items__product")
  if user.role == "seller":
    if not user.seller_id:
      return qs.none()
    return qs.filter(seller_id=user.seller_id)
  return qs.filter(seller__in=sellers_for_user(user))


class OrderListView(APIView):
  permission_classes = [IsAuthenticated]

  def get(self, request):
    qs = _orders_queryset_for_user(request.user)

    seller_id = request.query_params.get("seller_id")
    order_status = request.query_params.get("status")

    if seller_id and request.user.role != "seller":
      qs = qs.filter(seller_id=seller_id)
    if order_status:
      qs = qs.filter(status=order_status)

    qs = qs.order_by("-created_at")[:200]
    return Response(OrderSerializer(qs, many=True).data)


class OrderStatsView(APIView):
  permission_classes = [IsAuthenticated]

  def get(self, request):
    user = request.user
    today = timezone.localdate()
    orders_qs = _orders_queryset_for_user(user)

    orders_today = orders_qs.filter(created_at__date=today).count()
    in_picking = orders_qs.filter(
      status__in=[Order.Status.IN_PICKING, Order.Status.ASSEMBLED]
    ).count()

    from apps.warehouse.models import Product
    from apps.orders.services.ozon_counts import _stage_totals_ozon

    marketplace = parse_marketplace(request)
    counts_synced_at = None
    stats_source = "ozon_api_cache" if marketplace == OZON else "wb_api_cache"

    if user.role == "seller" and user.seller_id:
      seller = get_seller_for_user(user, user.seller_id)
      if seller:
        if marketplace == OZON:
          counts, latest_sync = _stage_totals_ozon([seller] if seller.ozon_enabled else [])
        else:
          counts, latest_sync = _stage_totals_for_sellers([seller] if seller.wb_enabled else [])
        new_orders = counts["new"]
        in_assembly = counts["in_picking"]
        in_delivery = counts["in_delivery"]
        counts_synced_at = latest_sync
      else:
        new_orders = in_assembly = in_delivery = 0
    else:
      sellers_qs = filter_sellers_qs(sellers_for_user(user).filter(is_active=True), marketplace)
      if marketplace == OZON:
        counts, latest_sync = _stage_totals_ozon(sellers_qs)
      else:
        counts, latest_sync = _stage_totals_for_sellers(sellers_qs)
      new_orders = counts["new"]
      in_assembly = counts["in_picking"]
      in_delivery = counts["in_delivery"]
      counts_synced_at = latest_sync

    data = {
      "orders_today": orders_today,
      "in_picking": in_picking,
      "new_orders": new_orders,
      "in_assembly": in_assembly,
      "in_delivery": in_delivery,
      "stats_source": stats_source,
      "counts_synced_at": (
        counts_synced_at.isoformat() if counts_synced_at else None
      ),
    }

    if user.role in ("admin", "manager"):
      data["sellers_count"] = filter_sellers_qs(
        sellers_for_user(user).filter(is_active=True),
        marketplace,
      ).count()
      if marketplace == WB:
        from apps.orders.services.off_crm_shipments import pending_off_crm_count

        seller_ids = list(sellers_for_user(user).values_list("id", flat=True))
        data["off_crm_pending_count"] = pending_off_crm_count(seller_ids=seller_ids)

    products_qs = Product.objects.filter(
      marketplace=marketplace,
      seller__in=sellers_for_user(user),
    )
    if user.role == "seller" and user.seller_id:
      products_qs = products_qs.filter(seller_id=user.seller_id)
    data["sku_count"] = products_qs.count()

    return Response(data)


def _background_task_response(task) -> Response:
  return Response(
    {
      "success": True,
      "background": True,
      "task_id": task.id,
      "message": "Синхронизация запущена в фоне",
    },
    status=status.HTTP_202_ACCEPTED,
  )


class OrderSyncView(APIView):
  permission_classes = [IsAuthenticated]

  def post(self, request):
    user = request.user
    marketplace = parse_marketplace(request)
    serializer = OrderSyncSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    seller_id = serializer.validated_data.get("seller_id")
    sync_mode = serializer.validated_data.get("mode", "full")
    background = serializer.validated_data.get("background", True)

    if marketplace == OZON:
      if background:
        from apps.integrations.tasks import sync_ozon_orders

        return _background_task_response(sync_ozon_orders.delay())
      from apps.orders.services.ozon_counts import OzonCountsError, _stage_totals_ozon
      from apps.orders.services.ozon_postings import OzonPostingSyncError, sync_ozon_postings
      from apps.sellers.services.sync_ozon_warehouses import OzonWarehouseSyncError, sync_seller_ozon_warehouses

      if user.role == "seller":
        sellers = sellers_for_user(user).filter(ozon_enabled=True)
      elif seller_id:
        sellers = sellers_for_user(user).filter(pk=seller_id, is_active=True, ozon_enabled=True)
      else:
        sellers = sellers_for_user(user).filter(is_active=True, ozon_enabled=True)

      errors = []
      refreshed = 0
      fetched = 0
      for seller in sellers:
        if not seller.ozon_client_id or not seller.ozon_api_key_encrypted:
          continue
        try:
          try:
            sync_seller_ozon_warehouses(seller, user=user)
          except OzonWarehouseSyncError:
            pass
          stats = sync_ozon_postings(seller, user=user)
          fetched += int(stats.get("created", 0)) + int(stats.get("updated", 0))
          refreshed += 1
        except (OzonPostingSyncError, OzonCountsError) as exc:
          errors.append({"seller_id": seller.id, "error": str(exc)})

      counts, _latest = _stage_totals_ozon(sellers)
      return Response({
        "success": True,
        "marketplace": OZON,
        "refreshed": refreshed,
        "fetched": fetched,
        "statuses_updated": fetched,
        "errors": errors,
        "dashboard_stats": {
          "new_orders": counts["new"],
          "in_assembly": counts["in_picking"],
          "in_delivery": counts["in_delivery"],
        },
        "message": (
          "Склады и отправления Ozon обновлены."
          if refreshed
          else "Нет селлеров с ключами Ozon. Добавьте Client-Id и Api-Key в «Селлеры»."
        ),
      })

    if user.role == "seller":
      if not user.seller_id:
        return Response(
          {"detail": "У пользователя не привязан селлер"},
          status=status.HTTP_400_BAD_REQUEST,
        )
      if background:
        from apps.integrations.tasks import sync_orders_for_seller_task

        return _background_task_response(
          sync_orders_for_seller_task.delay(
            user.seller_id,
            user_id=user.id,
            mode=sync_mode,
          ),
        )
      try:
        result = sync_orders_for_seller(user.seller, user=user, mode=sync_mode)
      except SyncError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
      dashboard_stats = _dashboard_stats_from_counts(
        result.get("wb_counts") or result.get("live_counts") or {},
      )
      return Response({"success": True, "dashboard_stats": dashboard_stats, **result})

    if user.role not in ("admin", "manager"):
      return Response(status=status.HTTP_403_FORBIDDEN)

    if seller_id:
      seller = get_seller_for_user(user, seller_id, active_only=True)
      if not seller:
        return Response(status=status.HTTP_404_NOT_FOUND)
      if background:
        from apps.integrations.tasks import sync_orders_for_seller_task

        return _background_task_response(
          sync_orders_for_seller_task.delay(
            seller_id,
            user_id=user.id,
            mode=sync_mode,
          ),
        )
      try:
        result = sync_orders_for_seller(seller, user=user, mode=sync_mode)
      except SyncError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
      dashboard_stats = _dashboard_stats_from_counts(
        get_seller_wb_tab_counts(seller, assembly_only=True),
      )
      return Response({"success": True, "dashboard_stats": dashboard_stats, **result})

    if background:
      from apps.integrations.tasks import sync_wb_orders

      return _background_task_response(
        sync_wb_orders.delay(quick=(sync_mode == "quick")),
      )

    from apps.accounts.tenant import get_user_fulfillment

    payload = sync_all_active_sellers(
      user=user,
      mode=sync_mode,
      fulfillment=get_user_fulfillment(user),
    )
    results = payload.get("results") or []
    if results:
      counts, _latest = _stage_totals_for_sellers(
        filter_sellers_qs(sellers_for_user(user).filter(is_active=True), WB),
      )
      payload["dashboard_stats"] = _dashboard_stats_from_counts(counts)
      totals = {
        "statuses_updated": sum(r.get("statuses_updated", 0) for r in results),
        "statuses_fetched": sum(r.get("statuses_fetched", 0) for r in results),
        "reconciled": sum(r.get("reconciled", 0) for r in results),
        "raw_total": sum(r.get("raw_total", 0) for r in results),
        "fetched": sum(r.get("fetched", 0) for r in results),
        "created": sum(r.get("created", 0) for r in results),
      }
      payload.update(totals)
      if results[0].get("sync_version"):
        payload["sync_version"] = results[0]["sync_version"]
    return Response({"success": True, **payload})


class PickListListView(APIView):
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request):
    qs = _pick_lists_queryset_for_user(request.user)
    seller_id = request.query_params.get("seller_id")
    if seller_id:
      qs = qs.filter(seller_id=seller_id)
    qs = qs.order_by("-created_at")[:50]
    return Response(PickListBriefSerializer(qs, many=True).data)


class PickListDetailView(APIView):
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, pk):
    qs = _pick_lists_queryset_for_user(request.user)
    pick_list = qs.filter(pk=pk).first()
    if not pick_list:
      return Response(status=status.HTTP_404_NOT_FOUND)
    return Response(PickListSerializer(pick_list).data)


class PickListGenerateView(APIView):
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request):
    serializer = PickListGenerateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    seller = get_seller_for_user(request.user, serializer.validated_data["seller_id"], active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    try:
      pick_lists = generate_pick_lists(
        seller,
        user=request.user,
        force=bool(serializer.validated_data.get("force")),
        stage=serializer.validated_data.get("stage") or "new",
      )
    except PickListError as exc:
      return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    serialized = PickListSerializer(
      _pick_lists_queryset_for_user(request.user).filter(
        pk__in=[item.pk for item in pick_lists],
      ),
      many=True,
    ).data
    return Response(
      {
        "success": True,
        "pick_lists": serialized,
        "pick_list": serialized[0] if serialized else None,
      },
      status=status.HTTP_201_CREATED,
    )


class AssemblySellerListView(APIView):
  """Список селлеров со счётчиками заказов по стадиям."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request):
    from apps.orders.services.assembly_seller_list import get_assembly_seller_list

    marketplace = parse_marketplace(request)
    refresh = request.query_params.get("refresh") == "1"
    payload = get_assembly_seller_list(request.user, marketplace, refresh=refresh)
    return Response(SellerAssemblyCountersSerializer(payload, many=True).data)


def _assembly_order_select_related(qs):
  return qs.select_related("product", "product__cell", "seller")


def _assembly_serializer_context(seller) -> dict:
  from apps.warehouse.services.catalog_fetch import CatalogError, build_seller_catalog_index
  from apps.warehouse.services.product_lookup import build_wb_chrt_product_map

  try:
    catalog_index = build_seller_catalog_index(seller)
    return {
      "wb_catalog_index": catalog_index,
      "chrt_product_map": build_wb_chrt_product_map(seller, catalog_index=catalog_index),
    }
  except CatalogError:
    return {}


def _build_order_assembly_map(orders, *, seller=None) -> dict[int, dict]:
  unique = list({order.id: order for order in orders}.values())
  if not unique:
    return {}
  context = _assembly_serializer_context(seller) if seller is not None else {}
  serialized = OrderAssemblySerializer(unique, many=True, context=context).data
  return {item["id"]: item for item in serialized}


class AssemblySellerDetailView(APIView):
  """Кабинет сборки конкретного селлера."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    marketplace = parse_marketplace(request)
    if marketplace == OZON:
      from apps.orders.views_ozon import OzonAssemblySellerDetailView

      stage = request.query_params.get("stage", "new")
      return Response(OzonAssemblySellerDetailView.payload(seller, stage))

    counts = get_seller_stage_counts(seller, assembly_only=True)
    tab_counts = get_seller_wb_tab_counts(seller, assembly_only=True)
    stage = request.query_params.get("stage", "")
    visible_orders = Order.objects.filter(seller=seller, assembly_hidden=False)
    if stage == "new":
      orders_qs = _assembly_order_select_related(new_stage_orders_queryset(seller))
    elif stage == "complete":
      orders_qs = _assembly_order_select_related(delivery_stage_orders_queryset(seller))
    elif stage == "confirm":
      orders_qs = _assembly_order_select_related(picking_stage_orders_queryset(seller))
    else:
      orders_qs = filter_orders_for_assembly(
        _assembly_order_select_related(visible_orders),
        seller,
      )
      if stage in WB_STAGE_QUERIES:
        orders_qs = orders_qs.filter(WB_STAGE_QUERIES[stage]())
      elif stage:
        orders_qs = orders_qs.filter(status=stage)
      else:
        orders_qs = orders_qs.filter(wb_active_q()).exclude(status=Order.Status.CANCELLED)

    if stage == "confirm":
      order_ids = list(
        orders_qs.order_by("-created_at").values_list("id", flat=True).distinct()[:500]
      )
      orders_qs = _assembly_order_select_related(
        Order.objects.filter(id__in=order_ids),
      )
    orders = list(orders_qs.order_by("-created_at")[:500])

    enabled_orders_qs = filter_orders_for_assembly(
      Order.objects.filter(seller=seller, assembly_hidden=False),
      seller,
    )
    enabled_orders_qs = _assembly_order_select_related(enabled_orders_qs)

    active_pick_lists = active_wb_pick_lists(seller)
    active_pick_list = active_pick_lists[0] if active_pick_lists else None

    supplies_forming = filter_supplies_for_assembly(
      Supply.objects.filter(seller=seller, status=Supply.Status.FORMING),
      seller,
    ).count()

    warehouses = SellerWarehouse.objects.filter(seller=seller).order_by("name", "wb_warehouse_id")

    delivery_supplies = []
    active_supplies = []
    supplies_qs = []
    if stage == "complete":
      supplies_qs = list(
        delivery_stage_supplies_queryset(seller)
        .prefetch_related(Prefetch("orders", queryset=enabled_orders_qs))
        .order_by("-created_at")[:200]
      )
    elif stage == "confirm":
      supplies_qs = list(
        filter_supplies_for_assembly(
          Supply.objects.filter(
            seller=seller,
            status__in=(Supply.Status.FORMING, Supply.Status.READY),
          ),
          seller,
        )
        .prefetch_related(Prefetch("orders", queryset=enabled_orders_qs))
        .order_by("wb_warehouse_id", "-created_at")[:100]
      )
      for supply in supplies_qs:
        refresh_supply_readiness(supply, seller=seller)

    all_orders = list(orders)
    if supplies_qs:
      for supply in supplies_qs:
        all_orders.extend(supply.orders.all())
    order_data_map = _build_order_assembly_map(all_orders, seller=seller)
    assembly_context = _assembly_serializer_context(seller)

    supply_context = {
      "seller": seller,
      "order_data_map": order_data_map,
      **assembly_context,
    }
    if stage == "complete":
      delivery_supplies = SupplySerializer(
        supplies_qs,
        many=True,
        context=supply_context,
      ).data
    elif stage == "confirm":
      active_supplies = SupplySerializer(
        supplies_qs,
        many=True,
        context=supply_context,
      ).data

    hidden_restorable = []
    if stage == "confirm":
      hidden_orders = list(
        _assembly_order_select_related(
          hidden_restorable_orders_queryset(seller),
        ).order_by("-updated_at")[:50]
      )
      hidden_map = _build_order_assembly_map(hidden_orders, seller=seller)
      hidden_restorable = [hidden_map[o.id] for o in hidden_orders if o.id in hidden_map]

    cancelled_in_supplies = []
    if stage == "confirm":
      from apps.orders.services.wb_status import CANCEL_SUPPLIER_STATUSES, CANCEL_WB_STATUSES
      from django.db.models import Q

      active_supply_qs = filter_supplies_for_assembly(
        Supply.objects.filter(
          seller=seller,
          status__in=(Supply.Status.FORMING, Supply.Status.READY),
        ),
        seller,
      )
      cancelled_order_ids = list(
        Order.objects.filter(
          supplies__in=active_supply_qs,
          assembly_hidden=False,
          status=Order.Status.CANCELLED,
        )
        .filter(
          Q(wb_supplier_status__in=CANCEL_SUPPLIER_STATUSES)
          | Q(wb_status__in=CANCEL_WB_STATUSES)
        )
        .values_list("id", flat=True)
      )
      cancelled_in_supplies = cancelled_orders_in_active_supplies(
        seller,
        cancelled_order_ids,
      )

    from apps.orders.services.supply_flow import get_assembly_transfer_readiness

    transfer_readiness = get_assembly_transfer_readiness(seller)

    return Response({
      "seller": {"id": seller.id, "company_name": seller.company_name},
      "assembly_workflow_mode": seller.assembly_workflow_mode,
      "counts": {**counts, "new": tab_counts["new"]},
      "assembly_eligible": transfer_readiness["assembly_ready"],
      "assembly_ready": transfer_readiness["assembly_ready"],
      "assembly_pending": transfer_readiness["assembly_pending"],
      "wb_counts_synced_at": (
        seller.wb_counts_synced_at.isoformat()
        if seller.wb_counts_synced_at
        else None
      ),
      "supplies_forming": supplies_forming,
      "warehouses": SellerWarehouseSerializer(warehouses, many=True).data,
      "orders": [order_data_map[o.id] for o in orders if o.id in order_data_map],
      "hidden_restorable_orders": hidden_restorable,
      "delivery_supplies": delivery_supplies,
      "active_supplies": active_supplies,
      "active_pick_list": (
        PickListSerializer(active_pick_list).data if active_pick_list else None
      ),
      "active_pick_lists": PickListSerializer(active_pick_lists, many=True).data,
      "cancelled_in_supplies": cancelled_in_supplies,
    })


class AssemblyStartView(APIView):
  """Передать заказы на сборку в WB + стикеры."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    try:
      result = start_assembly(seller, user=request.user)
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    serialized = _serialize_wb_pick_lists_for_api(seller, request.user)
    return Response({
      "success": True,
      **result,
      "pick_lists": serialized,
      "active_pick_lists": serialized,
      "pick_list": serialized[0] if serialized else None,
    }, status=status.HTTP_201_CREATED)


class AssemblyGeneratePickListView(APIView):
  """Пересобрать активные листы подбора из заказов на вкладке «На сборке»."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    try:
      pick_lists = generate_pick_lists(
        seller,
        user=request.user,
        force=True,
        stage="confirm",
      )
    except PickListError as exc:
      return Response({"success": False, "detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as exc:
      logger.exception("Generate confirm pick list failed seller_id=%s", seller.id)
      return Response(
        {"success": False, "detail": str(exc)},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
      )

    serialized = _serialize_wb_pick_lists_for_api(seller, request.user)
    if not serialized and pick_lists:
      serialized = PickListBriefSerializer(pick_lists, many=True).data

    return Response(
      {
        "success": True,
        "pick_lists_count": len(pick_lists),
        "pick_lists": serialized,
        "active_pick_lists": serialized,
        "pick_list": serialized[0] if serialized else None,
      },
      status=status.HTTP_201_CREATED,
    )


class AssemblyPickListPreviewView(APIView):
  """Сформировать лист подбора PDF по включённым складам (без отправки в WB)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    stage = "new"
    if isinstance(request.data, dict):
      stage = (request.data.get("stage") or "new").strip() or "new"
    if stage not in ("new", "confirm"):
      return Response({"detail": "stage должен быть new или confirm"}, status=400)

    try:
      previews = preview_pick_lists(seller, stage=stage, user=request.user)
    except PickListError as exc:
      return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response({
      "success": True,
      "pick_lists": previews,
      "pick_list": previews[0] if len(previews) == 1 else preview_pick_list(seller, stage=stage, user=request.user),
    })


class AssemblyPickListArchiveView(APIView):
  """Архив листов подбора за последние 30 дней."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    pick_lists = archived_wb_pick_lists(seller)
    return Response({
      "pick_lists": PickListSerializer(pick_lists, many=True).data,
    })


class AssemblyDeletePickListView(APIView):
  """Удалить активный лист подбора и вернуть заказы в «Новые»."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    pick_list_id = request.data.get("pick_list_id") if isinstance(request.data, dict) else None
    try:
      result = delete_active_pick_list(
        seller,
        pick_list_id=int(pick_list_id) if pick_list_id else None,
        user=request.user,
      )
    except PickListError as exc:
      return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response({"success": True, **result})


class AssemblyDeleteOrderView(APIView):
  """Удалить заказ из сборки FBS (скрыть с вкладок, с подтверждением на фронте)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = OrderActionSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
      result = remove_order_from_assembly(
        seller,
        serializer.validated_data["order_id"],
        user=request.user,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    order = result["order"]
    return Response({
      "success": True,
      "order": OrderAssemblySerializer(order).data,
      "counts": result["counts"],
      "assembly_eligible": result["assembly_eligible"],
    })


class AssemblyRestoreOrderView(APIView):
  """Вернуть ошибочно скрытый заказ в сборку FBS (если он ещё в ЛК WB)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = OrderActionSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
      result = restore_order_to_assembly(
        seller,
        serializer.validated_data["order_id"],
        user=request.user,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    order = result["order"]
    return Response({
      "success": True,
      "message": result["message"],
      "order": OrderAssemblySerializer(order).data,
      "counts": result["counts"],
      "assembly_eligible": result["assembly_eligible"],
      "pick_list_linked": result["pick_list_linked"],
      "sticker_fetched": result["sticker_fetched"],
    })


class AssemblyScanPrintView(APIView):
  """Скан баркода заказа: без ЧЗ — сразу печать; с ЧЗ — ожидание DataMatrix."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = ScanPrintSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
      result = scan_order_barcode(
        seller,
        serializer.validated_data["barcode"],
        user=request.user,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    if result["action"] == "await_marking":
      order_data = AssemblyBindMarkingOrderSerializer(result["order"]).data
    else:
      order_data = OrderPrintSerializer(result["order"]).data
    payload = {
      "success": True,
      "action": result["action"],
      "requires_marking": result["requires_marking"],
      "order": order_data,
    }
    if result.get("message"):
      payload["message"] = result["message"]
    if result.get("stock"):
      payload["stock"] = result["stock"]
    return Response(payload)


class AssemblyBindMarkingView(APIView):
  """Скан DataMatrix → CRM + сразу печать; PUT в WB — Celery после ответа; verify — Beat 5 с."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = BindMarkingSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
      result = bind_marking_and_print(
        seller,
        serializer.validated_data["order_id"],
        serializer.validated_data["marking_code"],
        user=request.user,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    order_data = AssemblyBindMarkingOrderSerializer(result["order"]).data
    payload = {
      "success": True,
      "action": result["action"],
      "order": order_data,
    }
    if result.get("message"):
      payload["message"] = result["message"]
    if result.get("stock"):
      payload["stock"] = result["stock"]
    payload["immediate_verify"] = bool(result.get("immediate_verify"))
    return Response(payload)


class AssemblyMarkingStatusView(APIView):
  """Счётчики очереди сборки: на сборке / готовые / ошибки ЧЗ."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    status_data = get_assembly_queue_status(seller)
    return Response({
      "success": True,
      "in_assembly_count": status_data["in_assembly_count"],
      "ready_count": status_data["ready_count"],
      "errors_count": status_data["errors_count"],
      "in_assembly": OrderAssemblySerializer(status_data["in_assembly"], many=True).data,
      "ready": OrderAssemblySerializer(status_data["ready"], many=True).data,
      "errors": OrderAssemblySerializer(status_data["errors"], many=True).data,
    })


class AssemblyVerifyMarkingView(APIView):
  """Опрос статуса проверки ЧЗ в WB."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = VerifyMarkingSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    order_ids = serializer.validated_data.get("order_ids") or []
    force_recheck = serializer.validated_data.get("force_recheck", True)

    try:
      results = verify_marking_orders(
        seller,
        order_ids or None,
        user=request.user,
        force_recheck=force_recheck,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    orders_by_id = {
      order.id: OrderPrintSerializer(order).data
      for order in Order.objects.filter(seller=seller, pk__in=[r["order_id"] for r in results])
    }
    for item in results:
      item["order"] = orders_by_id.get(item["order_id"])

    verified_count = sum(1 for item in results if item["status"] == "verified")
    error_count = sum(1 for item in results if item["status"] == "error")
    pending_count = sum(1 for item in results if item["status"] == "pending")
    return Response({
      "success": True,
      "results": results,
      "verified_count": verified_count,
      "error_count": error_count,
      "pending_count": pending_count,
    })


class AssemblyPushMarkingWbView(APIView):
  """PUT sgtin в WB для pending-заказов — строго свой ЧЗ к своему wb_order_id."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = PushMarkingWbSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    order_ids = serializer.validated_data.get("order_ids") or None
    force = serializer.validated_data.get("force", False)
    repair = serializer.validated_data.get("repair", False)
    if not order_ids and not force and not repair:
      repair = True
      force = True

    try:
      result = push_marking_to_wb_orders(
        seller,
        order_ids,
        user=request.user,
        force=force,
        repair=repair,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    message_parts = [f"Отправлено в WB: {result['sent_count']}"]
    if result["error_count"]:
      message_parts.append(f"ошибок: {result['error_count']}")
    return Response({
      "success": True,
      **result,
      "message": ". ".join(message_parts),
    })


class AssemblyWorkflowModeView(APIView):
  """Режим сборки FBS: scan (пошагово) или batch (лента стикеров)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = AssemblyWorkflowModeSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    seller.assembly_workflow_mode = serializer.validated_data["mode"]
    seller.save(update_fields=["assembly_workflow_mode", "updated_at"])
    return Response({
      "success": True,
      "assembly_workflow_mode": seller.assembly_workflow_mode,
    })


class AssemblyBatchRibbonView(APIView):
  """Данные для печати ленты: инфо-стикер 58×40 + стикеры заказов по группам баркода."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    marketplace = parse_marketplace(request)
    try:
      if marketplace == OZON:
        ribbon = get_ozon_batch_ribbon(seller)
      else:
        ribbon = get_wb_batch_ribbon(seller)
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    return Response({"success": True, **ribbon})


class AssemblyBatchBindView(APIView):
  """Связка баркод + стикер (+ ЧЗ) в режиме ленты; автоопределение типа скана."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = BatchBindScanSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    marketplace = parse_marketplace(request)

    try:
      if marketplace == OZON:
        result = bind_ozon_batch_scan(
          seller,
          scan=data.get("scan") or "",
          barcode=data.get("barcode") or "",
          sticker_scan=data.get("sticker_scan") or "",
          marking_code=data.get("marking_code") or "",
          user=request.user,
        )
      else:
        result = bind_wb_batch_scan(
          seller,
          scan=data.get("scan") or "",
          barcode=data.get("barcode") or "",
          sticker_scan=data.get("sticker_scan") or "",
          marking_code=data.get("marking_code") or "",
          user=request.user,
        )
    except AssemblyError as exc:
      return _assembly_error_response(exc)
    except OzonAssemblyError as exc:
      return _error_response_ozon(exc)

    payload = {"success": True, **result}
    if result.get("complete") and result.get("order_id"):
      order = Order.objects.filter(pk=result["order_id"], seller=seller).first()
      if order:
        payload["order"] = OrderPrintSerializer(order).data
    return Response(payload)


def _error_response_ozon(exc):
  payload = {"detail": str(exc)}
  code = getattr(exc, "code", "") or ""
  if code:
    payload["code"] = code
  return Response(payload, status=status.HTTP_400_BAD_REQUEST)


class AssemblyOzonPickListView(APIView):
  """Сформировать лист подбора Ozon из отправлений на сборке."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    try:
      pick_list = generate_ozon_pick_list(seller, user=request.user)
    except PickListError as exc:
      return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    pick_list = (
      PickList.objects.filter(pk=pick_list.pk)
      .prefetch_related("items__cell", "items__product")
      .first()
    )
    return Response({
      "success": True,
      "pick_list": PickListSerializer(pick_list).data,
    }, status=status.HTTP_201_CREATED)


class AssemblyReplaceOrderView(APIView):
  """Сброс заказа для замены товара."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = ReplaceOrderSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
      order = replace_order_item(
        seller,
        serializer.validated_data["order_id"],
        user=request.user,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    return Response({
      "success": True,
      "order": OrderAssemblySerializer(order).data,
      "message": f"Заказ WB #{order.wb_order_id} сброшен — возьмите другой экземпляр товара",
    })


class AssemblyResetMarkingView(APIView):
  """Сброс ЧЗ у заказов «На сборке» из активного листа подбора."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = ResetAssemblyMarkingSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    order_ids = serializer.validated_data.get("order_ids") or None

    try:
      result = reset_assembly_marking_for_pick_list(
        seller,
        order_ids=order_ids,
        user=request.user,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    status_data = get_assembly_queue_status(seller)
    return Response({
      "success": True,
      **result,
      "in_assembly_count": status_data["in_assembly_count"],
      "ready_count": status_data["ready_count"],
      "errors_count": status_data["errors_count"],
    })


class AssemblyReprintStickerView(APIView):
  """Повторная печать стикера FBS (если повреждён)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = ReprintStickerSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    if not serializer.validated_data["confirmed"]:
      return Response(
        {
          "detail": "Повторная печать стикера требует подтверждения менеджера.",
          "code": "confirm_required",
        },
        status=status.HTTP_400_BAD_REQUEST,
      )

    order = Order.objects.filter(
      pk=serializer.validated_data["order_id"],
      seller=seller,
    ).first()
    if not order:
      return Response({"detail": "Заказ не найден"}, status=status.HTTP_404_NOT_FOUND)

    if not order.sticker_file:
      try:
        fetch_stickers_for_orders(seller, [order], user=request.user)
      except AssemblyError as exc:
        return _assembly_error_response(exc)
      order.refresh_from_db()

    if not order.sticker_file:
      return Response(
        {
          "detail": "Стикер не загружен. Нажмите «Лист подбора» или обновите заказы из WB.",
          "code": "no_sticker",
        },
        status=status.HTTP_400_BAD_REQUEST,
      )

    return Response({
      "success": True,
      "action": "print",
      "order": OrderPrintSerializer(order).data,
    })


class AssemblyFetchStickersView(APIView):
  """Подтянуть стикеры WB для заказов на сборке без sticker_file (переданы через ЛК WB)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    order_ids = None
    force = False
    if isinstance(request.data, dict):
      raw_ids = request.data.get("order_ids")
      if isinstance(raw_ids, list) and raw_ids:
        try:
          order_ids = [int(item) for item in raw_ids]
        except (TypeError, ValueError):
          return Response({"detail": "order_ids должны быть числами"}, status=400)
      force = bool(request.data.get("force"))

    try:
      result = fetch_missing_assembly_stickers(
        seller,
        order_ids=order_ids,
        user=request.user,
        force=force,
      )
    except AssemblyError as exc:
      return _assembly_error_response(exc)

    return Response({"success": True, **result})


class AssemblySendToAssemblyView(APIView):
  """Отправить один заказ на сборку в WB (new → confirm)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = OrderActionSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
      result = send_order_to_assembly(
        seller,
        serializer.validated_data["order_id"],
        user=request.user,
      )
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    payload = {
      "success": True,
      "order": OrderAssemblySerializer(result["order"]).data,
      "wb_supply_id": result["wb_supply_id"],
      "stickers_fetched": result["stickers_fetched"],
      "stickers_deferred": bool(result.get("stickers_deferred")),
    }
    if result.get("sticker_error"):
      payload["sticker_error"] = result["sticker_error"]
    return Response(payload)


class AssemblyShippingPointsView(APIView):
  """Пункты отгрузки WB (СЦ и склады) для модалки передачи в доставку."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    city = (request.query_params.get("city") or "").strip()
    scope = (request.query_params.get("scope") or "city").strip().lower()
    cargo_type_raw = request.query_params.get("cargo_type")
    wb_supply_id = (request.query_params.get("wb_supply_id") or "").strip() or None
    cargo_type = int(cargo_type_raw) if cargo_type_raw else None
    force_refresh = request.query_params.get("refresh") in ("1", "true", "yes")
    from datetime import date as date_cls

    shipping_date = date_cls.today()
    shipping_date_raw = (request.query_params.get("shipping_date") or "").strip()
    if shipping_date_raw:
      try:
        shipping_date = date_cls.fromisoformat(shipping_date_raw[:10])
      except ValueError:
        pass

    if scope == "all_sc" and not wb_supply_id:
      return _assembly_error_response(
        SupplyFlowError(
          "Для пунктов отгрузки укажите поставку WB (откройте «В доставку» из карточки поставки).",
          code="wb_supply_required",
        ),
      )

    try:
      if scope == "all_sc":
        # Только Redis-кэш: полный обход городов WB в HTTP-запросе давал 120s+ и 504.
        sc_points, pp_points, resolved_cargo = fetch_all_russia_sc_shipping_points(
          seller,
          cargo_type=cargo_type,
          wb_supply_id=wb_supply_id,
          cache_only=True,
          force_refresh=False,
          shipping_date=shipping_date,
        )
        city = "МКАД + 50 км"
        from_cache = bool(sc_points or pp_points)
        if not sc_points and not pp_points:
          sc_points, pp_points, resolved_cargo = fetch_all_russia_sc_shipping_points(
            seller,
            cargo_type=cargo_type,
            wb_supply_id=wb_supply_id,
            cache_only=False,
            bootstrap_only=True,
            force_refresh=False,
            shipping_date=shipping_date,
          )
        if force_refresh or (not sc_points and not pp_points):
          schedule_shipping_points_prefetch(
            seller,
            wb_supply_id=wb_supply_id,
            force_refresh=force_refresh,
          )
      else:
        sc_points, pp_points, resolved_cargo = fetch_seller_shipping_points(
          seller,
          city=city,
          cargo_type=cargo_type,
          wb_supply_id=wb_supply_id,
        )
        from_cache = False
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    if not sc_points and not pp_points:
      schedule_shipping_points_prefetch(
        seller,
        wb_supply_id=wb_supply_id,
        force_refresh=force_refresh,
      )
      return _assembly_error_response(
        SupplyFlowError(
          "Список пунктов отгрузки ещё загружается в фоне (обычно 1–2 мин после «На сборку»). "
          "Подождите — CRM обновит список автоматически.",
          code="shipping_points_loading",
        ),
      )

    sc_payload = [_serialize_shipping_point_for_api(item) for item in sc_points]
    pp_payload = [_serialize_shipping_point_for_api(item) for item in pp_points]
    return Response({
      "success": True,
      "city": city,
      "scope": scope,
      "seller_id": seller.id,
      "cargo_type": resolved_cargo,
      "from_cache": from_cache,
      "shipping_points": sc_payload,
      "shipping_points_sc": sc_payload,
      "shipping_points_pp": pp_payload,
    })


class AssemblyMoveOrdersToNewSupplyView(APIView):
  """Перенести неотсканированные заказы в другую поставку WB (существующую или новую)."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    raw = request.query_params.get("order_ids") or ""
    order_ids: list[int] = []
    for part in str(raw).replace(";", ",").split(","):
      part = part.strip()
      if not part:
        continue
      try:
        order_ids.append(int(part))
      except ValueError:
        continue
    if not order_ids:
      return Response(
        {"success": False, "error": "Укажите заказы для переноса", "code": "empty"},
        status=status.HTTP_400_BAD_REQUEST,
      )

    try:
      targets = list_move_target_supplies(seller, order_ids)
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    return Response({"success": True, "targets": targets})

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = MoveOrdersToNewSupplySerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    order_ids = serializer.validated_data["order_ids"]
    wb_supply_id = (serializer.validated_data.get("wb_supply_id") or "").strip() or None

    try:
      result = move_orders_to_new_supply(
        seller,
        order_ids,
        user=request.user,
        wb_supply_id=wb_supply_id,
      )
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    created = any(item.get("created") for item in result["supplies"])
    supply_ids = ", ".join(item["wb_supply_id"] for item in result["supplies"])
    message = (
      f"Перенесено заказов: {result['moved_count']} в новую поставку WB {supply_ids}"
      if created
      else f"Перенесено заказов: {result['moved_count']} в поставку WB {supply_ids}"
    )
    return Response({
      "success": True,
      "message": message,
      **result,
    })


class AssemblySendToDeliveryView(APIView):
  """Отправить один заказ в доставку в WB (confirm → complete+waiting)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    serializer = SendToDeliverySerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data

    try:
      result = send_order_to_delivery(
        seller,
        data["order_id"],
        user=request.user,
        shipping_point_id=data["shipping_point_id"],
        shipping_date=data["shipping_date"],
        shipping_type=data.get("shipping_type") or "selfShipping",
        cargo_box_count=data.get("cargo_box_count"),
        shipping_point_office_type=(data.get("shipping_point_office_type") or "").strip() or None,
      )
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    payload = {
      "success": True,
      "order": OrderAssemblySerializer(result["order"]).data,
      "wb_supply_id": result["wb_supply_id"],
    }
    if result.get("shipping_point_id") is not None:
      payload["shipping_point_id"] = result["shipping_point_id"]
    if result.get("shipping_date"):
      payload["shipping_date"] = result["shipping_date"]
    if result.get("supply_barcode_file"):
      payload["supply_barcode_file"] = result["supply_barcode_file"]
    if result.get("supply_barcode"):
      payload["supply_barcode"] = result["supply_barcode"]
    if result.get("supply_id"):
      payload["supply_id"] = result["supply_id"]
    if result.get("supply_barcode_error"):
      payload["supply_barcode_error"] = result["supply_barcode_error"]
    if result.get("stock"):
      payload["stock"] = result["stock"]
    if result.get("cargo_stickers"):
      payload["cargo_stickers"] = result["cargo_stickers"]
    if result.get("shipping_point_name"):
      payload["shipping_point_name"] = result["shipping_point_name"]
    return Response(payload)


class AssemblySendAllToAssemblyView(APIView):
  """Отправить на сборку все новые заказы селлера (по одному supply на заказ)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, seller_id):
    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    order_ids = request.data.get("order_ids") if isinstance(request.data, dict) else None
    if order_ids is not None and not isinstance(order_ids, list):
      return Response(
        {"detail": "order_ids должен быть списком"},
        status=status.HTTP_400_BAD_REQUEST,
      )

    try:
      result = send_orders_to_assembly_bulk(
        seller,
        order_ids=order_ids,
        user=request.user,
      )
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    return Response({"success": True, **result})


class SupplyListView(APIView):
  """Список поставок селлера."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request):
    seller_id = request.query_params.get("seller_id")
    if not seller_id:
      return Response(
        {"detail": "Укажите seller_id"},
        status=status.HTTP_400_BAD_REQUEST,
      )

    seller = get_seller_for_user(request.user, seller_id, active_only=True)
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    status_filter = request.query_params.get("status", "").strip()
    sync_wb = request.query_params.get("sync", "1") != "0"
    include_closed = (
      status_filter == Supply.Status.CONFIRMED
      or not status_filter
    )

    sync_stats = None
    if sync_wb:
      try:
        sync_stats = sync_supplies_from_wb(
          seller,
          include_closed=include_closed,
        )
      except AssemblyError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    qs = (
      Supply.objects.filter(seller=seller)
      .select_related("seller")
      .prefetch_related("orders__product", "orders__seller")
      .order_by("-created_at")
    )
    if status_filter:
      qs = qs.filter(status=status_filter)
    else:
      qs = qs.filter(
        status__in=(
          Supply.Status.FORMING,
          Supply.Status.READY,
          Supply.Status.CONFIRMED,
        ),
      )

    supplies = list(qs[:500])
    for supply in supplies:
      refresh_supply_readiness(supply)

    payload = SupplySerializer(supplies, many=True).data
    if sync_stats is not None:
      return Response({
        "supplies": payload,
        "sync": sync_stats,
      })
    return Response(payload)


class SupplyDetailView(APIView):
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, supply_id):
    supply = get_supply_for_user(request.user, supply_id)
    refresh_supply_readiness(supply)
    return Response(SupplySerializer(supply).data)


class SupplyDeliverView(APIView):
  """Передать поставку в доставку WB (все заказы должны быть готовы, включая ЧЗ)."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request, supply_id):
    supply = get_supply_for_user(request.user, supply_id)
    serializer = SupplyDeliverSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data

    try:
      result = send_supply_to_delivery(
        supply.seller,
        supply.id,
        user=request.user,
        shipping_point_id=data["shipping_point_id"],
        shipping_date=data["shipping_date"],
        shipping_type=data.get("shipping_type") or "selfShipping",
        force=bool(data.get("force")),
        cargo_box_count=data.get("cargo_box_count"),
        shipping_point_office_type=(data.get("shipping_point_office_type") or "").strip() or None,
      )
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    payload = {
      "success": True,
      "message": "Поставка передана в доставку",
      "wb_supply_id": result.get("wb_supply_id", ""),
      "supply_id": supply.id,
    }
    if result.get("supply_barcode_file"):
      payload["supply_barcode_file"] = result["supply_barcode_file"]
    if result.get("supply_barcode"):
      payload["supply_barcode"] = result["supply_barcode"]
    if result.get("cargo_stickers"):
      payload["cargo_stickers"] = result["cargo_stickers"]
    if result.get("shipping_point_id") is not None:
      payload["shipping_point_id"] = result["shipping_point_id"]
    if result.get("shipping_point_name"):
      payload["shipping_point_name"] = result["shipping_point_name"]
    return Response(payload)


class SupplyBulkDeliverView(APIView):
  """Массовая передача готовых поставок в доставку."""
  permission_classes = [IsAuthenticated, IsManager]

  def post(self, request):
    serializer = SupplyBulkDeliverSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    seller = get_seller_for_user(request.user, data["seller_id"])
    if not seller:
      return Response(status=status.HTTP_404_NOT_FOUND)

    supply_ids = data.get("supply_ids") or None
    try:
      result = send_supplies_to_delivery_bulk(
        seller,
        supply_ids=supply_ids,
        user=request.user,
        shipping_point_id=data["shipping_point_id"],
        shipping_date=data["shipping_date"],
        shipping_type=data.get("shipping_type") or "selfShipping",
      )
    except SupplyFlowError as exc:
      return _assembly_error_response(exc)

    return Response({
      "success": True,
      "message": f"Передано в доставку: {result['delivered']} поставок",
      **result,
    })


class SupplyBarcodeView(APIView):
  """Повторная печать QR/ШК поставки."""
  permission_classes = [IsAuthenticated, IsManager]

  def get(self, request, supply_id):
    supply = get_supply_for_user(request.user, supply_id)

    try:
      result = fetch_supply_barcode(supply.seller, supply.id)
    except (SupplyFlowError, AssemblyError) as exc:
      return _assembly_error_response(exc)

    return Response({"success": True, **result})
