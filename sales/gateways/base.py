"""
The common interface every payment gateway adapter implements.

services.py and views.py only talk to a PaymentGateway and only see the types
below, so adding a gateway is a new adapter in this package plus its entry in
GATEWAYS (see __init__.py), without touching the order logic.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class GatewayError(Exception):
    """The gateway failed or rejected the operation."""


class InvalidSignature(GatewayError):
    """A webhook whose signature doesn't verify."""


@dataclass(frozen=True)
class Checkout:
    id: str                 # gateway_checkout_id
    url: str | None         # where the buyer is sent to pay
    state: str              # "open" | "paid" | "awaiting_payment" | "expired"
    payment_id: str = ""    # gateway_payment_id, once it's paid


@dataclass(frozen=True)
class GatewayEvent:
    external_id: str        # the event's id in the gateway (deduplication)
    type: str               # raw gateway type ("checkout.session.completed")
    kind: str               # "paid" | "awaiting_payment" | "failed" | "refunded" | "ignored"
    order_id: int | None
    gateway: str = ""       # the adapter's name ("stripe"), to find orders by gateway_payment_id
    checkout_id: str = ""
    payment_id: str = ""
    payload: dict = field(default_factory=dict)


class PaymentGateway(ABC):
    name: str               # "stripe": the value stored in Order.gateway and PaymentEvent.gateway

    @abstractmethod
    def create_checkout(self, order, *, title, description, customer_email,
                        success_url, cancel_url, expires_at, metadata) -> Checkout:
        """Start a hosted checkout for ``order`` and return where to send the buyer."""

    @abstractmethod
    def get_checkout(self, checkout_id) -> Checkout:
        """Current state of a checkout created by ``create_checkout``."""

    @abstractmethod
    def refund(self, payment_id, *, idempotency_key) -> None:
        """Refund a payment in full."""

    @abstractmethod
    def parse_webhook(self, body: bytes, headers) -> GatewayEvent:
        """Verify the webhook's signature (InvalidSignature if it fails) and normalize it."""
