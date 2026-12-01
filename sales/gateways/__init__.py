"""
Payment gateway adapters and their registry.

A new gateway is one module in this package with a PaymentGateway subclass,
plus its line in GATEWAYS.
"""
from django.conf import settings

from .base import Checkout, GatewayError, GatewayEvent, InvalidSignature, PaymentGateway
from .stripe import StripeGateway

__all__ = [
    "GATEWAYS", "Checkout", "GatewayError", "GatewayEvent", "InvalidSignature", "PaymentGateway", "StripeGateway", "get_gateway",
]

# name → PaymentGateway subclass. The name is what Order.gateway and the
# webhook URL (/api/v1/webhooks/<name>/) use.
GATEWAYS = {"stripe": StripeGateway}


def get_gateway(name=None) -> PaymentGateway:
    """
    The adapter for ``name``, or for settings.PAYMENT_GATEWAY when it's None.
    An unknown name raises KeyError.
    """
    if name is None:
        name = settings.PAYMENT_GATEWAY
    return GATEWAYS[name]()
