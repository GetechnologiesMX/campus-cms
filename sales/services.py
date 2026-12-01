"""
Business logic: checkouts in the payment gateway, and turning its events into course access.

The money (Order.status) is decided in a DB transaction from what the gateway
says (sales.gateways: services.py never sees a gateway's own payloads).
The access (Order.access) is granted afterwards through the Open edX API, so a
slow or down Open edX never loses a payment: the order stays paid with
access "error", and reconcile_orders retries it.

Every function that reacts to the gateway is idempotent: gateways retry webhooks
and can deliver the same event more than once.
"""
import logging
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from catalog import openedx_sync
from catalog.models import Product
from core import openedx
from promotions import pricing

from .gateways import GatewayError, GatewayEvent, get_gateway
from .models import Order

log = logging.getLogger(__name__)


class PurchaseError(Exception):
    """A checkout can't be started; ``code`` is safe to show to API clients."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


def user_owns(user, product):
    return Order.objects.filter(user=user, product=product, status=Order.Status.PAID).exists()


def course_page_url(course_key):
    return f"{settings.PUBLIC_SITE_URL}/cursos/{quote(course_key, safe='')}"


def _open_checkout(user, product, price_quote):
    """
    Return ``(order, url)`` for the user's latest checkout for this product if it
    can still be paid, so two tabs/clicks don't create two payable checkouts.
    A different price or promotion makes a new checkout.

    If that checkout was already paid but its webhook hasn't arrived (delayed, or
    no ``make stripe`` running locally), settle it now and report the course as owned.
    """
    order = Order.objects.filter(
        user=user, product=product, status=Order.Status.PENDING, gateway_checkout_id__isnull=False,
    ).first()  # newest first (Meta.ordering)
    if order is None:
        return None
    checkout = get_gateway(order.gateway).get_checkout(order.gateway_checkout_id)
    if checkout.state == "paid":
        order = settle_checkout(order, checkout)
        if order is not None and order.status == Order.Status.PAID:
            raise PurchaseError("already_owned", "Ya tienes este curso.", status=409)
        return None
    if (checkout.state != "open" or order.amount != price_quote.price
            or order.promotion_id != getattr(price_quote.promotion, "pk", None)):
        return None
    return order, checkout.url


def _promo_error(exc):
    return PurchaseError(exc.code, str(exc), status=exc.status)


def _new_order(user, product, code, **fields):
    """
    Price it again with the promotions locked and create the order: the
    unpaid order is what reserves the use (pricing.RESERVATION).
    """
    try:
        price_quote = pricing.quote(product, user, code, lock=True)
    except pricing.PromoError as exc:
        raise _promo_error(exc) from None
    return Order.objects.create(
        user=user, product=product, course_key=product.course_key, amount=price_quote.price,
        list_price=price_quote.list_price, discount=price_quote.discount, promotion=price_quote.promotion,
        promotion_code=price_quote.code, **fields,
    )


# Open edX calls made while a promotion row is locked (free enrollments).
FREE_ENROLLMENT_TIMEOUT = 8


def _enroll_free(user, product, code):
    """
    A 100% discount code: no gateway. The order (amount 0, paid) and the
    enrollment happen in one transaction; if Open edX doesn't enroll the user
    everything rolls back and the code isn't used.
    """
    now = timezone.now()
    try:
        with transaction.atomic():
            order = _new_order(user, product, code, origin=Order.Origin.PROMOTION, status=Order.Status.PAID,
                               paid_at=now)
            if order.amount != 0:
                raise PurchaseError("price_changed", "El precio cambió; vuelve a intentarlo.", status=409)
            with openedx.timeout_cap(FREE_ENROLLMENT_TIMEOUT):
                sync_access(order)
            if order.access != Order.Access.GRANTED:
                raise PurchaseError("enrollment_failed", "No pudimos activar tu acceso en este momento. Intenta de "
                                    "nuevo en unos minutos; tu código no se usó.", status=503)
    except IntegrityError:
        raise PurchaseError("already_owned", "Ya tienes este curso.", status=409) from None
    log.info("Order %s: %s got %s free with code %s", order.pk, user.username, order.course_key,
             order.promotion_code)
    return order


def create_checkout(user, course_key, code="", ip=None):
    """
    Create a pending Order and its checkout in the payment gateway, at the price
    promotions.pricing gives (offer or discount ``code``). Returns
    ``(order, checkout_url)``; ``checkout_url`` is None when a 100% code
    enrolled the user right away.
    """
    product = Product.objects.filter(course_key=course_key).first()
    if product is None:
        raise PurchaseError("course_not_found", "Curso no encontrado.", status=404)
    if product.status != Product.Status.ON_SALE or not product.price:
        raise PurchaseError("not_purchasable", "Este curso no está a la venta.")
    if user_owns(user, product):
        raise PurchaseError("already_owned", "Ya tienes este curso.", status=409)
    try:
        price_quote = pricing.quote_with_limits(product, user, code, ip)
    except pricing.PromoError as exc:
        raise _promo_error(exc) from None

    reusable = _open_checkout(user, product, price_quote)
    if reusable is not None:
        return reusable
    if price_quote.free:
        return _enroll_free(user, product, code), None

    gateway = get_gateway()
    with transaction.atomic():
        order = _new_order(user, product, code, gateway=gateway.name)
    if order.amount != price_quote.price:
        # The offer ended or the last use went in the meantime: don't charge
        # a price the buyer didn't see.
        order.status = Order.Status.FAILED
        order.save(update_fields=["status", "modified"])
        raise PurchaseError("price_changed", "El precio cambió; revisa el curso y vuelve a intentarlo.", status=409)

    page = course_page_url(course_key)
    metadata = {"order_id": str(order.pk), "course_id": course_key}
    if order.promotion_code:
        metadata["promotion_code"] = order.promotion_code
    description = ""
    if order.discount:
        description = f"Precio de lista ${order.list_price:,.2f} MXN, descuento ${order.discount:,.2f}"
    expires_at = None
    if order.promotion_id:
        # The use is reserved while the checkout is open: close it when the reservation ends.
        expires_at = timezone.now() + pricing.RESERVATION + timedelta(minutes=1)
    try:
        checkout = gateway.create_checkout(
            order, title=product.title, description=description, customer_email=user.email,
            success_url=f"{page}?payment=success", cancel_url=f"{page}?payment=cancelled",
            expires_at=expires_at, metadata=metadata,
        )
    except GatewayError:
        # Free the reserved use right away.
        order.status = Order.Status.FAILED
        order.save(update_fields=["status", "modified"])
        raise
    order.gateway_checkout_id = checkout.id
    order.save(update_fields=["gateway_checkout_id", "modified"])
    return order, checkout.url


# --- access in Open edX ----------------------------------------------------------


def _set_enrollment(order, is_active):
    """Enroll (or unenroll) the buyer as verified, as the CMS service account."""
    # The enrollment API rejects both if the mode is missing or expired.
    openedx_sync.ensure_access_mode(order.course_key)
    openedx.lms("POST", "/api/enrollment/v1/enrollment", json={
        "user": order.user.username,
        "mode": "verified",
        "is_active": is_active,
        "course_details": {"course_id": order.course_key},
    })


def sync_access(order):
    """
    Make the Open edX enrollment match the order: access while paid, none after
    a refund or a cancellation. Never raises: failures are recorded on the order for reconcile_orders.
    """
    want = order.status == Order.Status.PAID
    target = Order.Access.GRANTED if want else Order.Access.REVOKED
    if order.access == target or (not want and order.access == Order.Access.NONE):
        return order
    try:
        _set_enrollment(order, is_active=want)
    except (openedx.OpenEdxError, openedx_sync.SyncError, OSError) as exc:
        log.warning("Order %s: could not %s access in Open edX: %s", order.pk, "grant" if want else "revoke", exc)
        order.access, order.access_error = Order.Access.ERROR, str(exc)[:2000]
    else:
        order.access, order.access_error = target, ""
        log.info("Order %s: access %s for %s in %s", order.pk, target, order.user.username, order.course_key)
    order.save(update_fields=["access", "access_error", "modified"])
    return order


# --- payment gateway events ------------------------------------------------------
#
# The handlers take a GatewayEvent (sales.gateways): what the webhook said,
# already normalized by the gateway's adapter.


def _locked_order(event):
    if event.order_id is None:
        return None
    return Order.objects.select_for_update().select_related("user").filter(pk=event.order_id).first()


@transaction.atomic
def _record_payment(event):
    order = _locked_order(event)
    if order is None:
        log.warning("%s checkout %s has no matching order", event.gateway, event.checkout_id)
        return None
    if event.kind != "paid":
        # e.g. OXXO voucher created but not paid yet: wait for the payment event.
        log.info("Order %s: checkout %s not paid yet (%s)", order.pk, event.checkout_id, event.kind)
        return order
    if order.status != Order.Status.PENDING:
        return order  # already handled (or refunded)

    already_paid = Order.objects.filter(
        user=order.user, product=order.product, status=Order.Status.PAID,
    ).exclude(pk=order.pk).exists()
    if already_paid:
        # Paid twice for the same course (two checkouts in two tabs, or an OXXO
        # voucher paid after a card). Give the money back automatically.
        get_gateway(order.gateway).refund(event.payment_id, idempotency_key=f"campus-cms-duplicate-{order.pk}")
        # The money did come in, and went straight back.
        order.status = Order.Status.REFUNDED
        order.paid_at = order.refunded_at = timezone.now()
        order.gateway_payment_id = event.payment_id
        order.save(update_fields=["status", "paid_at", "refunded_at", "gateway_payment_id", "modified"])
        log.warning("Order %s: duplicate payment for %s by %s refunded", order.pk, order.course_key, order.user.username)
        return order

    order.status = Order.Status.PAID
    order.paid_at = timezone.now()
    order.gateway_payment_id = event.payment_id
    order.save(update_fields=["status", "paid_at", "gateway_payment_id", "modified"])
    log.info("Order %s paid: %s bought %s", order.pk, order.user.username, order.course_key)
    return order


def record_paid(event):
    """
    ``paid`` (cards right away, OXXO days later): mark the order paid, then
    give access. ``awaiting_payment`` (OXXO voucher created) only links the
    event to its order.
    """
    order = _record_payment(event)
    if order is not None and order.status == Order.Status.PAID:
        sync_access(order)
    return order


@transaction.atomic
def record_failed(event):
    """The checkout expired or the async payment (OXXO) failed."""
    order = _locked_order(event)
    if order is None or order.status != Order.Status.PENDING:
        return order
    order.status = Order.Status.FAILED
    order.save(update_fields=["status", "modified"])
    return order


def record_refund(event):
    """A full refund removes the access. Adapters report partial refunds as ``ignored``: they keep it."""
    if event.kind != "refunded" or not event.payment_id:
        return None
    with transaction.atomic():
        order = Order.objects.select_for_update().select_related("user").filter(
            gateway=event.gateway, gateway_payment_id=event.payment_id, status=Order.Status.PAID,
        ).first()
        if order is None:
            return None
        order.status = Order.Status.REFUNDED
        order.refunded_at = timezone.now()
        order.save(update_fields=["status", "refunded_at", "modified"])
    log.info("Order %s refunded", order.pk)
    return sync_access(order)


def settle_checkout(order, checkout):
    """
    Settle a pending order from its checkout as read from the gateway, for when
    the webhook didn't arrive: paid or expired, like the webhook would have.
    Returns the order, or None if the checkout is still open or awaiting payment.
    """
    kind = {"paid": "paid", "expired": "failed"}.get(checkout.state)
    if kind is None:
        return None
    event = GatewayEvent(external_id="", type=f"checkout.{checkout.state}", kind=kind, order_id=order.pk,
                         gateway=order.gateway, checkout_id=checkout.id, payment_id=checkout.payment_id)
    return record_paid(event) if kind == "paid" else record_failed(event)
