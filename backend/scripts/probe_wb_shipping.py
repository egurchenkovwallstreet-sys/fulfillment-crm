import os
from datetime import date

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from apps.integrations.wb_client import WBApiError
from apps.orders.models import Supply
from apps.orders.services.assembly import _get_client
from apps.sellers.models import Seller

seller = (
  Seller.objects.filter(is_active=True, wb_enabled=True)
  .exclude(wb_api_token_encrypted="")
  .order_by("id")
  .first()
)
supply_id = (
  Supply.objects.filter(seller=seller)
  .exclude(wb_supply_id="")
  .order_by("-updated_at")
  .values_list("wb_supply_id", flat=True)
  .first()
)
print("seller", seller.id, seller.company_name)
print("supply", supply_id)
client = _get_client(seller)
dt = date.today().isoformat()
for city in ("Москва", "Химки"):
  try:
    pts = client.fetch_supply_shipping_points(
      supply_id,
      city=city,
      office_type="sc,pp",
      shipping_dt=dt,
    )
    sc = [p for p in pts if str(p.get("officeType", "")).lower() == "sc"]
    print(f"OK city={city!r} total={len(pts)} sc={len(sc)}")
    if sc:
      print("  sample sc:", sc[0].get("id"), sc[0].get("name"))
  except WBApiError as exc:
    print(f"ERR city={city!r} status={exc.status_code} msg={str(exc)[:240]}")