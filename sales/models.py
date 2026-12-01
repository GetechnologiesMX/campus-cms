from django.conf import settings
from django.db import models


class Order(models.Model):
    """
    One attempt by a user to buy one course.

    A product can have several failed/pending orders for the same user, but at
    most one ``paid`` order (enforced by a DB constraint).

    ``status`` is the money (what the payment gateway says); ``access`` is the
    course access in Open edX, granted through its API after the payment. They
    are separate because Open edX can be down when the gateway confirms a
    payment: ``reconcile_orders`` retries until both agree.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pendiente"
        PAID = "paid", "Pagada"
        FAILED = "failed", "Fallida"
        REFUNDED = "refunded", "Reembolsada"
        # An agreement order whose access a contador removed (agreements app):
        # no money involved, so it isn't a refund.
        CANCELLED = "cancelled", "Cancelada"

    class Access(models.TextChoices):
        NONE = "none", "Sin acceso"
        GRANTED = "granted", "Con acceso"
        REVOKED = "revoked", "Acceso retirado"
        ERROR = "error", "Error en Open edX"

    class Origin(models.TextChoices):
        # Paid online through a payment gateway (see ``gateway``).
        PURCHASE = "purchase", "Compra en línea"
        # Redeemed with a company agreement code (agreements app): amount 0,
        # the company is billed outside the platform.
        AGREEMENT = "agreement", "Código de convenio"
        # A 100% discount code (promotions app): amount 0, no gateway involved.
        PROMOTION = "promotion", "Código de descuento del 100%"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="orders")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="orders")
    # Copied at purchase time, like the price, so history doesn't depend on the product.
    course_key = models.CharField(max_length=255, db_index=True)
    # What was charged: the list price minus the discount.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    # The product's price at purchase time, the discount and the promotion
    # behind it (promotions app). The code is copied too: history doesn't
    # depend on the promotion being edited later.
    list_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    promotion = models.ForeignKey("promotions.Promocion", on_delete=models.PROTECT, null=True, blank=True,
                                  related_name="orders")
    promotion_code = models.CharField(max_length=32, blank=True)
    currency = models.CharField(max_length=3, default="mxn")
    origin = models.CharField(max_length=16, choices=Origin.choices, default=Origin.PURCHASE, db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    access = models.CharField(max_length=16, choices=Access.choices, default=Access.NONE, db_index=True)
    access_error = models.TextField(blank=True)
    # Gateway that charged the order ("stripe", see sales/gateways). Empty for
    # agreements and 100% promotions.
    gateway = models.CharField(max_length=32, blank=True, db_index=True)
    # The gateway's checkout (Stripe: cs_...). Unique per gateway, see Meta.
    gateway_checkout_id = models.CharField(max_length=255, null=True, blank=True)
    # The gateway's payment (Stripe: pi_...), what refunds point to.
    gateway_payment_id = models.CharField(max_length=255, blank=True, db_index=True)
    # When the money came in and when it went back: what the stats count by.
    paid_at = models.DateTimeField(null=True, blank=True, db_index=True)
    refunded_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # True only while status is PAID, NULL otherwise. MySQL ignores conditional
    # unique constraints but allows repeated NULLs in a unique index, so this
    # enforces "at most one paid order per user and product".
    paid_lock = models.BooleanField(null=True, editable=False)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(fields=["user", "product", "paid_lock"], name="sales_one_paid_order_per_product"),
            # NULL checkout ids (orders without a checkout) repeat freely, like paid_lock.
            models.UniqueConstraint(fields=["gateway", "gateway_checkout_id"], name="sales_one_order_per_checkout"),
        ]

    def save(self, *args, **kwargs):
        self.paid_lock = True if self.status == self.Status.PAID else None
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "status" in update_fields:
            kwargs["update_fields"] = {*update_fields, "paid_lock"}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Order {self.pk} {self.user} {self.course_key} [{self.status}/{self.access}]"


class PaymentEvent(models.Model):
    """
    Raw payment gateway webhook event. The unique ``(gateway, external_id)``
    lets us ignore duplicate deliveries, and the payload is kept for auditing.
    """

    gateway = models.CharField(max_length=32)
    # The event's id in the gateway (Stripe: evt_...).
    external_id = models.CharField(max_length=255)
    # The gateway's raw event type ("checkout.session.completed").
    event_type = models.CharField(max_length=100, db_index=True)
    payload = models.JSONField()
    order = models.ForeignKey(Order, on_delete=models.SET_NULL, null=True, blank=True, related_name="events")
    processed_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(fields=["gateway", "external_id"], name="sales_one_event_per_gateway_id"),
        ]

    def __str__(self):
        return f"{self.gateway} {self.event_type} {self.external_id}"
