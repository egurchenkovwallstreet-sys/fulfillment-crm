from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0025_supply_cargo_place"),
    ]

    operations = [
        migrations.AddField(
            model_name="supply",
            name="wb_shipping_point_id",
            field=models.BigIntegerField(
                blank=True,
                db_index=True,
                null=True,
                verbose_name="Пункт отгрузки WB (shippingPointId)",
            ),
        ),
        migrations.AddField(
            model_name="supply",
            name="wb_shipping_point_name",
            field=models.CharField(
                blank=True,
                default="",
                max_length=255,
                verbose_name="Пункт отгрузки (название)",
            ),
        ),
        migrations.AddField(
            model_name="supply",
            name="wb_shipping_date",
            field=models.DateField(
                blank=True,
                null=True,
                verbose_name="Дата отгрузки в WB",
            ),
        ),
    ]