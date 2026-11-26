from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

  dependencies = [
    ("orders", "0024_picklistitem_sort_order"),
  ]

  operations = [
    migrations.CreateModel(
      name="SupplyCargoPlace",
      fields=[
        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
        ("wb_trbx_id", models.CharField(max_length=120, verbose_name="ID грузоместа WB")),
        ("sort_order", models.PositiveIntegerField(default=1, verbose_name="Номер короба")),
        ("sticker_file", models.TextField(blank=True, verbose_name="QR короба (base64)")),
        ("created_at", models.DateTimeField(auto_now_add=True)),
        ("updated_at", models.DateTimeField(auto_now=True)),
        (
          "supply",
          models.ForeignKey(
            on_delete=django.db.models.deletion.CASCADE,
            related_name="cargo_places",
            to="orders.supply",
          ),
        ),
      ],
      options={
        "verbose_name": "Грузоместо FBS",
        "verbose_name_plural": "Грузоместа FBS",
        "ordering": ["sort_order", "id"],
      },
    ),
    migrations.AddConstraint(
      model_name="supplycargoplace",
      constraint=models.UniqueConstraint(
        fields=("supply", "wb_trbx_id"),
        name="uniq_supply_cargo_wb_trbx",
      ),
    ),
  ]