"""
Stripe adapter: Checkout Sessions, refunds and signed webhooks.

Everything Stripe-specific lives here. Settings: STRIPE_SECRET_KEY and
STRIPE_WEBHOOK_SECRET (CAMPUS_CMS_STRIPE_*). Payment methods (card, OXXO...)
are chosen in the Stripe Dashboard.
"""
import json
import logging

import stripe
from django.conf import settings

from .base import Checkout, GatewayError, GatewayEvent, InvalidSignature, PaymentGateway

log = logging.getLogger(__name__)

# Seconds a webhook signature stays valid (Stripe's recommended default).
SIGNATURE_TOLERANCE = 300

# Event types that don't depend on the payload; checkout.session.completed and
# charge.refunded are decided in _kind.
EVENT_KINDS = {
    "checkout.session.async_payment_succeeded": "paid",
    "checkout.session.async_payment_failed": "failed",
    "checkout.session.expired": "failed",
}


def _kind(event_type, obj):
    if event_type == "checkout.session.completed":
        # Unpaid means an OXXO voucher: async_payment_succeeded comes when it's paid.
        return "paid" if obj.get("payment_status") == "paid" else "awaiting_payment"
    if event_type == "charge.refunded":
        # Partial refunds keep the access.
        return "refunded" if obj.get("refunded") else "ignored"
    return EVENT_KINDS.get(event_type, "ignored")


def _order_id(obj):
    value = (obj.get("metadata") or {}).get("order_id") or obj.get("client_reference_id")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _state(session):
    status = getattr(session, "status", None)
    if status == "complete":
        return "paid" if getattr(session, "payment_status", None) == "paid" else "awaiting_payment"
    if status == "expired":
        return "expired"
    return "open"


def _checkout(session):
    return Checkout(id=session.id, url=getattr(session, "url", None), state=_state(session),
                    payment_id=getattr(session, "payment_intent", None) or "")


class StripeGateway(PaymentGateway):
    name = "stripe"

    def create_checkout(self, order, *, title, description, customer_email,
                        success_url, cancel_url, expires_at, metadata) -> Checkout:
        product_data = {"name": title}
        if description:
            product_data["description"] = description
        extra = {}
        if expires_at is not None:
            extra["expires_at"] = int(expires_at.timestamp())
        try:
            session = stripe.checkout.Session.create(
                api_key=settings.STRIPE_SECRET_KEY,
                mode="payment",
                line_items=[{
                    "quantity": 1,
                    "price_data": {
                        "currency": order.currency,
                        # Stripe expects the smallest currency unit (centavos).
                        "unit_amount": int(order.amount * 100),
                        "product_data": product_data,
                    },
                }],
                customer_email=customer_email or None,
                client_reference_id=str(order.pk),
                metadata=metadata,
                payment_intent_data={"metadata": metadata},
                success_url=success_url,
                cancel_url=cancel_url,
                idempotency_key=f"campus-cms-order-{order.pk}",
                **extra,
            )
        except stripe.StripeError as exc:
            raise GatewayError(str(exc)) from exc
        return _checkout(session)

    def get_checkout(self, checkout_id) -> Checkout:
        try:
            session = stripe.checkout.Session.retrieve(checkout_id, api_key=settings.STRIPE_SECRET_KEY)
        except stripe.StripeError as exc:
            raise GatewayError(str(exc)) from exc
        return _checkout(session)

    def refund(self, payment_id, *, idempotency_key) -> None:
        try:
            stripe.Refund.create(api_key=settings.STRIPE_SECRET_KEY, payment_intent=payment_id,
                                 idempotency_key=idempotency_key)
        except stripe.StripeError as exc:
            raise GatewayError(str(exc)) from exc

    def parse_webhook(self, body: bytes, headers) -> GatewayEvent:
        payload = body.decode("utf-8") if isinstance(body, bytes) else body
        try:
            stripe.WebhookSignature.verify_header(
                payload, headers.get("Stripe-Signature", ""), settings.STRIPE_WEBHOOK_SECRET,
                tolerance=SIGNATURE_TOLERANCE,
            )
        except stripe.SignatureVerificationError as exc:
            raise InvalidSignature(str(exc)) from exc

        event = json.loads(payload)
        obj = event.get("data", {}).get("object", {})
        is_session = obj.get("object") == "checkout.session"
        return GatewayEvent(
            external_id=event["id"],
            type=event["type"],
            kind=_kind(event["type"], obj),
            order_id=_order_id(obj),
            gateway=self.name,
            checkout_id=obj.get("id", "") if is_session else "",
            payment_id=obj.get("payment_intent") or "",
            payload=event,
        )
