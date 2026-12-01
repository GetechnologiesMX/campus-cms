"""
Payment gateways (spec 01): the Stripe-named fields become generic and record
which gateway they belong to. Every existing order bought online and every
existing webhook event came from Stripe.
"""
from django.db import migrations, models


def forwards(apps, schema_editor):
    Order = apps.get_model("sales", "Order")
    PaymentEvent = apps.get_model("sales", "PaymentEvent")
    Order.objects.filter(origin="stripe").update(origin="purchase", gateway="stripe")
    PaymentEvent.objects.update(gateway="stripe")


def backwards(apps, schema_editor):
    Order = apps.get_model("sales", "Order")
    Order.objects.filter(origin="purchase").update(origin="stripe")
    # The gateway columns are dropped right after this.


class Migration(migrations.Migration):

    dependencies = [
        ("sales", "0005_order_discounts"),
    ]

    operations = [
        # 1. Rename.
        migrations.RenameField(model_name="order", old_name="stripe_checkout_session_id",
                               new_name="gateway_checkout_id"),
        migrations.RenameField(model_name="order", old_name="stripe_payment_intent_id",
                               new_name="gateway_payment_id"),
        migrations.RenameField(model_name="paymentevent", old_name="stripe_event_id", new_name="external_id"),
        # 2. Which gateway.
        migrations.AddField(
            model_name="order",
            name="gateway",
            field=models.CharField(blank=True, db_index=True, default="", max_length=32),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="paymentevent",
            name="gateway",
            field=models.CharField(default="", max_length=32),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="order",
            name="origin",
            field=models.CharField(
                choices=[("purchase", "Compra en línea"), ("agreement", "Código de convenio"),
                         ("promotion", "Código de descuento del 100%")],
                db_index=True, default="purchase", max_length=16,
            ),
        ),
        # 3. Data.
        migrations.RunPython(forwards, backwards),
        # 4. Uniqueness per gateway instead of per field.
        migrations.AlterField(
            model_name="order",
            name="gateway_checkout_id",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name="paymentevent",
            name="external_id",
            field=models.CharField(max_length=255),
        ),
        migrations.AddConstraint(
            model_name="order",
            constraint=models.UniqueConstraint(fields=("gateway", "gateway_checkout_id"),
                                               name="sales_one_order_per_checkout"),
        ),
        migrations.AddConstraint(
            model_name="paymentevent",
            constraint=models.UniqueConstraint(fields=("gateway", "external_id"),
                                               name="sales_one_event_per_gateway_id"),
        ),
    ]
