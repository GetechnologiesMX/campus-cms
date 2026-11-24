from django.urls import path, re_path

from . import views

KEY = r"(?P<key>[a-z0-9][a-z0-9-]{1,48})"

urlpatterns = [
    path("certificates/emission/", views.emission, name="certificates-emission"),
    path("certificates/designs/", views.designs, name="certificates-designs"),
    re_path(rf"^certificates/designs/{KEY}/$", views.design_detail, name="certificates-design"),
    re_path(rf"^certificates/designs/{KEY}/duplicate/$", views.design_duplicate, name="certificates-design-duplicate"),
    path("certificates/preview/", views.preview, name="certificates-preview"),
    path("certificates/settings/", views.general_settings, name="certificates-settings"),
    path("certificates/issued/", views.issued, name="certificates-issued"),
]
