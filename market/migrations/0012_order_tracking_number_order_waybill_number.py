from django.db import migrations, models
from django.utils.crypto import get_random_string


def backfill_tracking(apps, schema_editor):
    Order = apps.get_model("market", "Order")
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    used = set(Order.objects.filter(tracking_number__isnull=False)
               .values_list("tracking_number", flat=True))
    for order in Order.objects.filter(tracking_number__isnull=True).iterator():
        date_part = order.created_at.strftime("%y%m%d")
        while True:
            candidate = f"KSK-{date_part}-{get_random_string(6, alphabet)}"
            if candidate not in used:
                used.add(candidate)
                break
        order.tracking_number = candidate
        order.save(update_fields=["tracking_number"])


class Migration(migrations.Migration):

    dependencies = [
        ("market", "0011_supportticket"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="tracking_number",
            field=models.CharField(
                max_length=20, unique=True, null=True, blank=True, db_index=True,
                help_text="Auto-generated tracking code shown to both buyer and seller.",
            ),
        ),
        migrations.AddField(
            model_name="order",
            name="waybill_number",
            field=models.CharField(
                max_length=50, blank=True,
                help_text="Courier waybill (G4S, Wells Fargo, Fargo, etc.) — entered by seller when shipping.",
            ),
        ),
        migrations.RunPython(backfill_tracking, migrations.RunPython.noop),
    ]