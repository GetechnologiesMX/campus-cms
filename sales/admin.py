from django.contrib import admin

from .models import Order, PaymentEvent


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "course_key", "amount", "discount", "promotion_code", "origin", "gateway", "status",
                    "access", "created", "paid_at")
    list_filter = ("origin", "gateway", "status", "access", "promotion")
    search_fields = ("user__username", "user__email", "course_key", "gateway_checkout_id",
                     "gateway_payment_id")
    raw_id_fields = ("user", "product", "promotion")
    readonly_fields = ("created", "modified", "access_error")


@admin.register(PaymentEvent)
class PaymentEventAdmin(admin.ModelAdmin):
    list_display = ("external_id", "gateway", "event_type", "order", "created", "processed_at")
    list_filter = ("gateway", "event_type")
    search_fields = ("external_id",)
    raw_id_fields = ("order",)
    readonly_fields = ("created",)
