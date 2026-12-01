import logging
from datetime import date, timedelta

from django.db import IntegrityError
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import serializers, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from core.http import client_ip
from core.permissions import IsContador

from . import services
from . import stats as sales_stats
from .gateways import GatewayError, InvalidSignature, get_gateway
from .models import Order, PaymentEvent

log = logging.getLogger(__name__)


@api_view(["POST"])
def checkout(request):
    """
    POST /api/v1/checkout/  {"course_id": "course-v1:...", "code": "BUENFIN25" (optional)}

    Starts a purchase as the logged-in user, at the price with the running
    offer or the discount code, and returns the payment gateway's checkout URL.
    Access is granted later, by the webhook, once the gateway confirms the payment.
    A 100% code enrolls right away: {"order_id", "checkout_url": null, "enrolled": true}.
    Errors: {"code": "course_not_found" | "not_purchasable" | "already_owned" | "price_changed"
    | "enrollment_failed" | a discount code error (see promotions.pricing), "detail"}.
    """
    course_id = str(request.data.get("course_id", ""))
    code = str(request.data.get("code") or "")[:64]
    try:
        order, checkout_url = services.create_checkout(request.user, course_id, code=code, ip=client_ip(request))
    except services.PurchaseError as exc:
        return Response({"code": exc.code, "detail": str(exc)}, status=exc.status)
    except GatewayError:
        log.exception("The payment gateway rejected a checkout for %s", course_id)
        return Response({"code": "payment_unavailable", "detail": "No se pudo iniciar el pago. Intenta de nuevo."},
                        status=502)
    return Response({"order_id": order.pk, "checkout_url": checkout_url, "enrolled": checkout_url is None},
                    status=201)


class OrderSerializer(serializers.ModelSerializer):
    course_title = serializers.CharField(source="product.title")

    class Meta:
        model = Order
        fields = ("id", "course_key", "course_title", "amount", "currency", "status", "access", "created", "paid_at")


class MyOrdersView(ListAPIView):
    """GET /api/v1/me/orders/ — the logged-in user's orders, newest first."""

    serializer_class = OrderSerializer

    def get_queryset(self):
        return Order.objects.filter(user=self.request.user).select_related("product")


# GatewayEvent.kind → handler. "ignored" has none: it's only recorded.
HANDLERS = {
    "paid": services.record_paid,
    "awaiting_payment": services.record_paid,
    "failed": services.record_failed,
    "refunded": services.record_refund,
}


@csrf_exempt
@require_POST
def payment_webhook(request, gateway):
    """
    POST /api/v1/webhooks/<gateway>/ — a payment gateway's events (Stripe:
    /api/v1/webhooks/stripe/), verified by its adapter. 404 for an unknown
    gateway, 400 for an invalid signature. Each event is processed once.
    """
    try:
        adapter = get_gateway(gateway)
    except KeyError:
        return HttpResponse(status=404)
    try:
        event = adapter.parse_webhook(request.body, request.headers)
    except InvalidSignature:
        log.warning("Rejected %s webhook with an invalid signature", adapter.name)
        return HttpResponse(status=400)

    try:
        record, _ = PaymentEvent.objects.get_or_create(
            gateway=event.gateway, external_id=event.external_id,
            defaults={"event_type": event.type, "payload": event.payload},
        )
    except IntegrityError:
        # The same event arriving twice at the same time: the other delivery handles it.
        return HttpResponse(status=200)
    if record.processed_at is not None:
        return HttpResponse(status=200)  # duplicate delivery

    handler = HANDLERS.get(event.kind)
    if handler is not None:
        # An exception here returns 500, so the gateway retries the event later.
        record.order = handler(event)
    record.processed_at = timezone.now()
    record.save(update_fields=["order", "processed_at"])
    return HttpResponse(status=200)


# --- for the accountant ------------------------------------------------------


MAX_RANGE_DAYS = 366


@api_view(["GET"])
@permission_classes([IsContador])
def stats(request):
    """
    GET /api/v1/stats/?from=YYYY-MM-DD&to=YYYY-MM-DD — sales figures for the
    dashboard (see sales/stats.py for what each number means). Defaults to the
    last 30 days, today included, in the CMS time zone.
    """
    today = timezone.localdate()
    try:
        end = date.fromisoformat(request.query_params.get("to") or today.isoformat())
        start = date.fromisoformat(request.query_params.get("from") or (end - timedelta(days=29)).isoformat())
    except ValueError:
        return Response({"detail": "Usa fechas AAAA-MM-DD."}, status=400)
    if start > end:
        return Response({"detail": "La fecha inicial va antes de la final."}, status=400)
    if (end - start).days >= MAX_RANGE_DAYS:
        return Response({"detail": "El periodo puede ser de hasta un año."}, status=400)
    return Response(sales_stats.dashboard(start, end))


class AdminOrderSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username")
    email = serializers.CharField(source="user.email")
    course_title = serializers.CharField(source="product.title")

    class Meta:
        model = Order
        fields = ("id", "username", "email", "course_key", "course_title", "amount", "list_price", "discount",
                  "promotion", "promotion_code", "currency", "origin", "status", "access", "access_error", "created",
                  "paid_at", "refunded_at")


class OrderPagination(PageNumberPagination):
    page_size = 50


class OrderViewSet(viewsets.ReadOnlyModelViewSet):
    """
    /api/v1/orders/ — every order, newest first, 50 per page.
    Filters: ?status=, ?access=, ?course_key=, ?origin=, ?promotion= (id), ?q= (username or email).
    POST /api/v1/orders/{id}/retry-access/ — try again to give (or remove) the
    Open edX access that failed, without waiting for reconcile_orders.
    """

    serializer_class = AdminOrderSerializer
    permission_classes = [IsContador]
    pagination_class = OrderPagination

    def get_queryset(self):
        queryset = Order.objects.select_related("user", "product")
        params = self.request.query_params
        for field in ("status", "access", "course_key", "origin"):
            if params.get(field):
                queryset = queryset.filter(**{field: params[field]})
        if params.get("promotion"):
            queryset = queryset.filter(promotion_id=params["promotion"] if params["promotion"].isdigit() else None)
        if params.get("q"):
            queryset = queryset.filter(Q(user__username__icontains=params["q"]) | Q(user__email__icontains=params["q"]))
        return queryset

    @action(detail=True, methods=["post"], url_path="retry-access")
    def retry_access(self, request, pk=None):
        order = services.sync_access(self.get_object())
        return Response(self.get_serializer(order).data)
