from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import CatalogViewSet, ProductViewSet, my_certificates

router = DefaultRouter()
router.register("products", ProductViewSet, basename="product")
router.register("catalog", CatalogViewSet, basename="catalog")
urlpatterns = router.urls + [
    path("me/certificates/", my_certificates, name="my-certificates"),
]
