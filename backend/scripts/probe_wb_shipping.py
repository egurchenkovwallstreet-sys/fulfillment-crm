import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from apps.integrations.wb_client import WBApiError
from apps.orders.services.assembly import _get_client
from apps.sellers.models import Seller

seller = (
  Seller.objects.filter(is_active=True, wb_enabled=True)
  .exclude(wb_api_token_encrypted="")
  .order_by("id")
  .first()
)
print("seller", seller.id, seller.company_name)
client = _get_client(seller)
for city in ("Москва", "Химки"):
  for cargo in (1, 3):
    try:
      pts = client.fetch_shipping_points(city, cargo)
      print(f"OK city={city!r} cargo={cargo} count={len(pts)}")
      if pts:
        print("  sample:", pts[0].get("id"), pts[0].get("name"), pts[0].get("officeType"))
    except WBApiError as exc:
      print(f"ERR city={city!r} cargo={cargo} status={exc.status_code} msg={str(exc)[:200]}")