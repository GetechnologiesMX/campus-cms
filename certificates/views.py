"""
/api/v1/certificates/* — the Certificados page of the Campus admin.

Certificates live in Open edX; the plugin openedx-campus-certificates exposes
their administration under /api/campus-certificates/v1/ for staff only. The CMS
checks the user is a contador and calls it as its service account, naming the
user (``on_behalf_of``) so the LMS records who changed a design.

Open edX's 400/404/405 answers (e.g. "Error en la línea 3: ...") pass through
as they are; anything else becomes a 502.
"""
import json

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import APIException
from rest_framework.response import Response

from core import openedx
from core.permissions import IsContador

PREFIX = "/api/campus-certificates/v1"
PASS_THROUGH = {400, 404, 405, 409}


class CertificatesUnavailable(APIException):
    status_code = 502
    default_detail = "El LMS no respondió. Revisa que la plataforma y los certificados estén encendidos."


def _forward(request, method, path, *, created=False, params=None):
    kwargs = {}
    if method in ("POST", "PUT"):
        body = dict(request.data) if hasattr(request.data, "keys") else {}
        body["on_behalf_of"] = request.user.username
        kwargs["json"] = body
    if params:
        kwargs["params"] = params
    try:
        data = openedx.lms(method, f"{PREFIX}/{path}", **kwargs)
    except openedx.OpenEdxError as exc:
        if exc.status_code in PASS_THROUGH:
            try:
                detail = json.loads(exc.body or "{}")
            except ValueError:
                detail = {"detail": "Open edX rechazó la solicitud."}
            return Response(detail, status=exc.status_code)
        raise CertificatesUnavailable() from exc
    return Response(data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(["GET", "PUT"])
@permission_classes([IsContador])
def emission(request):
    """GET whether certificates are on and issued automatically; PUT {auto_generation}."""
    return _forward(request, request.method, "emission/")


@api_view(["GET", "POST"])
@permission_classes([IsContador])
def designs(request):
    """GET every design (Campus and uploaded, inactive too) and the variables; POST a new one."""
    return _forward(request, request.method, "designs/manage/", created=request.method == "POST")


@api_view(["GET", "PUT"])
@permission_classes([IsContador])
def design_detail(request, key):
    return _forward(request, request.method, f"designs/manage/{key}/")


@api_view(["POST"])
@permission_classes([IsContador])
def design_duplicate(request, key):
    return _forward(request, "POST", f"designs/manage/{key}/duplicate/", created=True)


@api_view(["POST"])
@permission_classes([IsContador])
def preview(request):
    """POST {design | html, values, signatories, course_title} -> {html} with example data."""
    return _forward(request, "POST", "preview/")


@api_view(["GET", "PUT"])
@permission_classes([IsContador])
def general_settings(request):
    """Platform name, default logo and the links Open edX puts on every certificate."""
    return _forward(request, request.method, "settings/")


@api_view(["GET"])
@permission_classes([IsContador])
def issued(request):
    """Issued certificates: ?course=&q=&status=&page=."""
    params = {name: request.query_params[name] for name in ("course", "q", "status", "page") if name in request.query_params}
    return _forward(request, "GET", "issued/", params=params)
