"""
The order logic with a gateway that isn't Stripe.

FakeGateway is registered in GATEWAYS during each test and is the configured
PAYMENT_GATEWAY. The stripe module is never patched and the Stripe keys are
empty: if services.py or views.py still called Stripe, these tests would fail.
"""
import io
import json
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from sales.gateways import GATEWAYS, Checkout, GatewayError, GatewayEvent, InvalidSignature, PaymentGateway
from sales.models import Order, PaymentEvent
from sales.tests.test_sales import KEY, SalesTestCase

SIGNATURE = "fake-ok"


class FakeGateway(PaymentGateway):
    """
    An in-memory gateway. State is per class (get_gateway makes a new instance
    every time) and reset in setUp. Webhooks are JSON already shaped like a
    GatewayEvent, signed with the X-Fake-Signature header.
    """

    name = "fake"
    checkouts = {}      # id → Checkout
    created = []        # create_checkout kwargs
    refunds = []        # (payment_id, idempotency_key)
    fail = False        # make every call raise GatewayError

    @classmethod
    def reset(cls):
        cls.checkouts, cls.created, cls.refunds, cls.fail = {}, [], [], False

    @classmethod
    def set_state(cls, checkout_id, state, payment_id=""):
        old = cls.checkouts[checkout_id]
        cls.checkouts[checkout_id] = Checkout(id=old.id, url=old.url, state=state, payment_id=payment_id)

    def _check(self):
        if self.fail:
            raise GatewayError("fake gateway down")

    def create_checkout(self, order, **kwargs):
        self._check()
        self.created.append({"order": order.pk, **kwargs})
        checkout = Checkout(id=f"fake_co_{order.pk}", url=f"https://pay.fake.test/{order.pk}", state="open")
        self.checkouts[checkout.id] = checkout
        return checkout

    def get_checkout(self, checkout_id):
        self._check()
        return self.checkouts[checkout_id]

    def refund(self, payment_id, *, idempotency_key):
        self._check()
        self.refunds.append((payment_id, idempotency_key))

    def parse_webhook(self, body, headers):
        if headers.get("X-Fake-Signature") != SIGNATURE:
            raise InvalidSignature("bad fake signature")
        data = json.loads(body)
        return GatewayEvent(
            external_id=data["id"], type=data["type"], kind=data["kind"], order_id=data.get("order_id"),
            gateway=self.name, checkout_id=data.get("checkout_id", ""), payment_id=data.get("payment_id", ""),
            payload=data,
        )


@override_settings(PAYMENT_GATEWAY="fake", STRIPE_SECRET_KEY="", STRIPE_WEBHOOK_SECRET="")
class GatewayContractTests(SalesTestCase):
    def setUp(self):
        super().setUp()
        FakeGateway.reset()
        patcher = mock.patch.dict(GATEWAYS, {"fake": FakeGateway})
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- helpers

    def buy(self):
        """Start a checkout through the API; returns the pending order."""
        response = self.checkout()
        assert response.status_code == 201, response.content
        return Order.objects.get(pk=response.json()["order_id"])

    def webhook(self, event_id, kind, order=None, payment_id="pay_1", signature=SIGNATURE, gateway="fake"):
        body = {"id": event_id, "type": f"fake.{kind}", "kind": kind, "payment_id": payment_id}
        if order is not None:
            body.update(order_id=order.pk, checkout_id=order.gateway_checkout_id or "")
        return self.client.post(reverse("payment-webhook", args=[gateway]), data=json.dumps(body),
                                content_type="application/json", HTTP_X_FAKE_SIGNATURE=signature)

    # --- checkout

    def test_checkout_uses_the_configured_gateway(self):
        response = self.checkout()

        assert response.status_code == 201
        order = Order.objects.get()
        assert response.json() == {"order_id": order.pk, "checkout_url": f"https://pay.fake.test/{order.pk}",
                                   "enrolled": False}
        assert (order.origin, order.gateway, order.gateway_checkout_id, order.status) == (
            "purchase", "fake", f"fake_co_{order.pk}", "pending")
        [created] = FakeGateway.created
        page = "https://campus.example.com/cursos/course-v1%3ACampus%2BCONT101%2B2026_T1"
        assert created == {
            "order": order.pk, "title": "Contabilidad básica", "description": "", "customer_email": "alumna@example.com",
            "success_url": f"{page}?payment=success", "cancel_url": f"{page}?payment=cancelled", "expires_at": None,
            "metadata": {"order_id": str(order.pk), "course_id": KEY},
        }

    def test_open_checkout_is_reused(self):
        first = self.checkout().json()
        assert self.checkout().json() == first
        assert len(FakeGateway.created) == 1

    def test_expired_checkout_makes_a_new_one(self):
        order = self.buy()
        FakeGateway.set_state(order.gateway_checkout_id, "expired")
        assert self.checkout().json()["order_id"] != order.pk
        assert len(FakeGateway.created) == 2

    def test_gateway_down_is_502_and_the_order_fails(self):
        FakeGateway.fail = True
        response = self.checkout()
        assert response.status_code == 502
        assert response.json()["code"] == "payment_unavailable"
        assert Order.objects.get().status == "failed"

    def test_paid_checkout_without_webhook_grants_access(self):
        order = self.buy()
        FakeGateway.set_state(order.gateway_checkout_id, "paid", payment_id="pay_1")

        response = self.checkout()

        assert response.status_code == 409
        assert response.json()["code"] == "already_owned"
        order.refresh_from_db()
        assert (order.status, order.access, order.gateway_payment_id) == ("paid", "granted", "pay_1")
        assert len(FakeGateway.created) == 1

    # --- webhooks

    def test_payment_grants_access(self):
        order = self.buy()
        assert self.webhook("ev_1", "paid", order).status_code == 200

        order.refresh_from_db()
        assert (order.status, order.access, order.gateway_payment_id) == ("paid", "granted", "pay_1")
        assert self.enrollment() == {"mode": "verified", "is_active": True}
        record = PaymentEvent.objects.get()
        assert (record.gateway, record.external_id, record.event_type, record.order) == (
            "fake", "ev_1", "fake.paid", order)

    def test_awaiting_payment_then_paid(self):
        order = self.buy()
        self.webhook("ev_1", "awaiting_payment", order, payment_id="")
        order.refresh_from_db()
        assert order.status == "pending"
        assert PaymentEvent.objects.get().order == order

        self.webhook("ev_2", "paid", order)
        order.refresh_from_db()
        assert (order.status, order.access) == ("paid", "granted")

    def test_failure_fails_the_order(self):
        order = self.buy()
        self.webhook("ev_1", "failed", order, payment_id="")
        order.refresh_from_db()
        assert (order.status, order.access) == ("failed", "none")

    def test_full_refund_removes_access(self):
        order = self.buy()
        self.webhook("ev_1", "paid", order)
        self.webhook("ev_2", "refunded", payment_id="pay_1")  # refunds don't carry the order id

        order.refresh_from_db()
        assert (order.status, order.access) == ("refunded", "revoked")
        assert self.enrollment() == {"mode": "verified", "is_active": False}

    def test_refund_only_matches_the_same_gateway(self):
        stripe_order = self.make_order(status=Order.Status.PAID, access=Order.Access.GRANTED,
                                       gateway_payment_id="pay_1")
        self.webhook("ev_1", "refunded", payment_id="pay_1")
        stripe_order.refresh_from_db()
        assert stripe_order.status == "paid"

    def test_ignored_event_is_only_recorded(self):
        order = self.buy()
        self.webhook("ev_1", "ignored", order)
        order.refresh_from_db()
        assert order.status == "pending"
        record = PaymentEvent.objects.get()
        assert (record.order, record.processed_at is not None) == (None, True)

    def test_duplicate_payment_is_refunded_through_the_gateway(self):
        first = self.buy()
        self.webhook("ev_1", "paid", first)
        second = self.make_order(gateway="fake", gateway_checkout_id="fake_co_other")

        self.webhook("ev_2", "paid", second, payment_id="pay_2")

        assert FakeGateway.refunds == [("pay_2", f"campus-cms-duplicate-{second.pk}")]
        second.refresh_from_db()
        first.refresh_from_db()
        assert (second.status, second.gateway_payment_id) == ("refunded", "pay_2")
        assert (first.status, first.access) == ("paid", "granted")

    def test_duplicate_event_is_processed_once(self):
        order = self.buy()
        self.webhook("ev_1", "paid", order)
        self.fake.calls.clear()

        assert self.webhook("ev_1", "paid", order).status_code == 200
        assert self.fake.calls == []
        assert PaymentEvent.objects.count() == 1

    def test_same_event_id_in_two_gateways(self):
        PaymentEvent.objects.create(gateway="stripe", external_id="ev_1", event_type="x", payload={},
                                    processed_at=timezone.now())
        order = self.buy()
        self.webhook("ev_1", "paid", order)
        order.refresh_from_db()
        assert order.status == "paid"
        assert PaymentEvent.objects.filter(external_id="ev_1").count() == 2

    def test_invalid_signature_is_400(self):
        order = self.buy()
        assert self.webhook("ev_1", "paid", order, signature="nope").status_code == 400
        assert not PaymentEvent.objects.exists()
        order.refresh_from_db()
        assert order.status == "pending"

    def test_unknown_gateway_is_404(self):
        assert self.webhook("ev_1", "paid", gateway="noexiste").status_code == 404

    # --- reconcile_orders

    def test_reconcile_settles_with_the_order_gateway(self):
        paid = self.buy()
        expired, still_open = (self.make_order(gateway="fake", gateway_checkout_id=None) for _ in range(2))
        for order, state in ((expired, "expired"), (still_open, "open")):
            order.gateway_checkout_id = f"fake_co_{order.pk}"
            order.save(update_fields=["gateway_checkout_id"])
            FakeGateway.checkouts[order.gateway_checkout_id] = Checkout(id=order.gateway_checkout_id, url=None,
                                                                         state=state)
        FakeGateway.set_state(paid.gateway_checkout_id, "paid", payment_id="pay_1")
        Order.objects.update(created=timezone.now() - timedelta(hours=30))

        out = io.StringIO()
        with mock.patch("core.openedx.request", return_value={"next": None, "results": []}):
            call_command("reconcile_orders", stdout=out, stderr=io.StringIO())

        assert "2 resueltas" in out.getvalue()
        statuses = dict(Order.objects.values_list("pk", "status"))
        assert statuses == {paid.pk: "paid", expired.pk: "failed", still_open.pk: "pending"}
        assert self.enrollment()["is_active"] is True
