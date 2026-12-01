"""The Stripe adapter on its own: event translation, signatures and errors."""
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import stripe
from django.test import SimpleTestCase, override_settings

from sales.gateways import GATEWAYS, GatewayError, InvalidSignature, StripeGateway, get_gateway

WEBHOOK_SECRET = "whsec_test"


def signed(event, secret=WEBHOOK_SECRET):
    body = json.dumps(event).encode()
    timestamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"Stripe-Signature": f"t={timestamp},v1={signature}"}


def session_event(event_type, payment_status="paid", order_id="7", payment_intent="pi_123"):
    return {"id": "evt_1", "type": event_type, "data": {"object": {
        "id": "cs_test_1", "object": "checkout.session", "client_reference_id": order_id,
        "metadata": {"order_id": order_id}, "payment_status": payment_status, "payment_intent": payment_intent,
    }}}


def charge_event(refunded=True):
    return {"id": "evt_2", "type": "charge.refunded", "data": {"object": {
        "id": "ch_1", "object": "charge", "payment_intent": "pi_123", "refunded": refunded,
    }}}


@override_settings(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET, PAYMENT_GATEWAY="stripe")
class StripeWebhookTests(SimpleTestCase):
    def parse(self, event):
        return StripeGateway().parse_webhook(*signed(event))

    def test_registered_as_stripe(self):
        assert GATEWAYS["stripe"] is StripeGateway
        assert isinstance(get_gateway(), StripeGateway)
        assert isinstance(get_gateway("stripe"), StripeGateway)

    def test_unknown_gateway(self):
        with self.assertRaises(KeyError):
            get_gateway("noexiste")

    def test_completed_and_paid(self):
        event = self.parse(session_event("checkout.session.completed"))
        assert (event.kind, event.type, event.external_id) == ("paid", "checkout.session.completed", "evt_1")
        assert (event.order_id, event.checkout_id, event.payment_id) == (7, "cs_test_1", "pi_123")
        assert event.gateway == "stripe"
        assert event.payload["data"]["object"]["id"] == "cs_test_1"

    def test_completed_unpaid_is_oxxo_voucher(self):
        event = self.parse(session_event("checkout.session.completed", payment_status="unpaid", payment_intent=None))
        assert event.kind == "awaiting_payment"
        assert event.payment_id == ""

    def test_async_payment_succeeded(self):
        assert self.parse(session_event("checkout.session.async_payment_succeeded")).kind == "paid"

    def test_async_payment_failed_and_expired(self):
        for event_type in ("checkout.session.async_payment_failed", "checkout.session.expired"):
            with self.subTest(event_type):
                assert self.parse(session_event(event_type, payment_status="unpaid")).kind == "failed"

    def test_full_refund(self):
        event = self.parse(charge_event())
        assert (event.kind, event.payment_id, event.order_id, event.checkout_id) == ("refunded", "pi_123", None, "")

    def test_partial_refund_is_ignored(self):
        assert self.parse(charge_event(refunded=False)).kind == "ignored"

    def test_other_types_are_ignored(self):
        event = {"id": "evt_3", "type": "payment_intent.created", "data": {"object": {"object": "payment_intent"}}}
        assert self.parse(event).kind == "ignored"

    def test_order_id_from_client_reference_id(self):
        event = session_event("checkout.session.completed")
        event["data"]["object"]["metadata"] = {}
        assert self.parse(event).order_id == 7

    def test_without_order_id(self):
        assert self.parse(session_event("checkout.session.completed", order_id=None)).order_id is None

    def test_invalid_signature(self):
        with self.assertRaises(InvalidSignature):
            StripeGateway().parse_webhook(*signed(session_event("checkout.session.completed"), secret="whsec_other"))
        with self.assertRaises(InvalidSignature):
            StripeGateway().parse_webhook(b"{}", {"Stripe-Signature": "t=1,v1=bad"})
        with self.assertRaises(InvalidSignature):
            StripeGateway().parse_webhook(b"{}", {})

    def test_invalid_signature_is_a_gateway_error(self):
        assert issubclass(InvalidSignature, GatewayError)


@override_settings(STRIPE_SECRET_KEY="sk_test_x")
class StripeApiTests(SimpleTestCase):
    order = SimpleNamespace(pk=7, amount=Decimal("1499.50"), currency="mxn")

    def create(self, **kwargs):
        args = dict(title="Contabilidad básica", description="", customer_email="alumna@example.com",
                    success_url="https://campus.example.com/ok", cancel_url="https://campus.example.com/no",
                    expires_at=None, metadata={"order_id": "7"})
        return StripeGateway().create_checkout(self.order, **{**args, **kwargs})

    @mock.patch("stripe.checkout.Session.create",
                return_value=SimpleNamespace(id="cs_test_1", url="https://checkout.stripe.test/1", status="open"))
    def test_create_checkout(self, create):
        checkout = self.create()
        assert (checkout.id, checkout.url, checkout.state) == ("cs_test_1", "https://checkout.stripe.test/1", "open")
        kwargs = create.call_args.kwargs
        assert kwargs["line_items"][0]["price_data"] == {
            "currency": "mxn", "unit_amount": 149950, "product_data": {"name": "Contabilidad básica"}}
        assert kwargs["client_reference_id"] == "7"
        assert kwargs["metadata"] == kwargs["payment_intent_data"]["metadata"] == {"order_id": "7"}
        assert kwargs["idempotency_key"] == "campus-cms-order-7"
        assert "expires_at" not in kwargs

    @mock.patch("stripe.checkout.Session.create", return_value=SimpleNamespace(id="cs_test_1", url="u", status="open"))
    def test_create_checkout_with_description_and_expiration(self, create):
        expires = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        self.create(description="Descuento", expires_at=expires, customer_email="")
        kwargs = create.call_args.kwargs
        assert kwargs["line_items"][0]["price_data"]["product_data"]["description"] == "Descuento"
        assert kwargs["expires_at"] == int(expires.timestamp())
        assert kwargs["customer_email"] is None

    @mock.patch("stripe.checkout.Session.create", side_effect=stripe.APIConnectionError("down"))
    def test_create_checkout_error(self, create):
        with self.assertRaises(GatewayError):
            self.create()

    def test_get_checkout_states(self):
        cases = [
            (dict(status="open", payment_status="unpaid", payment_intent=None), "open", ""),
            (dict(status="complete", payment_status="paid", payment_intent="pi_1"), "paid", "pi_1"),
            (dict(status="complete", payment_status="unpaid", payment_intent=None), "awaiting_payment", ""),
            (dict(status="expired", payment_status="unpaid", payment_intent=None), "expired", ""),
        ]
        for fields, state, payment_id in cases:
            with self.subTest(state), mock.patch("stripe.checkout.Session.retrieve",
                                                 return_value=SimpleNamespace(id="cs_1", url="u", **fields)):
                checkout = StripeGateway().get_checkout("cs_1")
                assert (checkout.state, checkout.payment_id) == (state, payment_id)

    @mock.patch("stripe.checkout.Session.retrieve", side_effect=stripe.APIConnectionError("down"))
    def test_get_checkout_error(self, retrieve):
        with self.assertRaises(GatewayError):
            StripeGateway().get_checkout("cs_1")

    @mock.patch("stripe.Refund.create")
    def test_refund(self, refund_create):
        StripeGateway().refund("pi_456", idempotency_key="campus-cms-duplicate-7")
        assert refund_create.call_args.kwargs == {
            "api_key": "sk_test_x", "payment_intent": "pi_456", "idempotency_key": "campus-cms-duplicate-7"}

    @mock.patch("stripe.Refund.create", side_effect=stripe.InvalidRequestError("nope", param=None))
    def test_refund_error(self, refund_create):
        with self.assertRaises(GatewayError):
            StripeGateway().refund("pi_456", idempotency_key="k")
