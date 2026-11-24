import json
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from core.openedx import OpenEdxError
from core.tests.utils import auth_header, use_test_jwt_keys


class FakePlugin:
    """The plugin's API under /api/campus-certificates/v1/, as core.openedx.lms sees it."""

    def __init__(self):
        self.calls = []
        self.answers = {}  # (method, path) -> data or OpenEdxError

    def lms(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        answer = self.answers.get((method, path), {"ok": True})
        if isinstance(answer, Exception):
            raise answer
        return answer


@use_test_jwt_keys
class CertificatesAdminTests(TestCase):
    def setUp(self):
        self.fake = FakePlugin()
        patcher = mock.patch("core.openedx.lms", side_effect=self.fake.lms)
        patcher.start()
        self.addCleanup(patcher.stop)
        call_command("contador", "ana")
        self.contador = auth_header(user_id=7, username="ana", email="ana@example.com")
        self.learner = auth_header(user_id=8, username="beto", email="beto@example.com")

    def test_only_contadores(self):
        for name in ("certificates-emission", "certificates-designs", "certificates-settings", "certificates-issued"):
            assert self.client.get(reverse(name), **self.learner).status_code == 403, name
        assert self.client.post(reverse("certificates-preview"), {}, content_type="application/json", **self.learner).status_code == 403
        assert not self.fake.calls

    def test_forwards_reads(self):
        self.fake.answers[("GET", "/api/campus-certificates/v1/emission/")] = {"enabled": True}
        response = self.client.get(reverse("certificates-emission"), **self.contador)
        assert response.status_code == 200
        assert response.json() == {"enabled": True}

    def test_writes_name_the_user(self):
        response = self.client.post(reverse("certificates-designs"), {"key": "propio", "label": "Propio", "html": "<p>x</p>"},
                                    content_type="application/json", **self.contador)
        assert response.status_code == 201
        method, path, kwargs = self.fake.calls[-1]
        assert (method, path) == ("POST", "/api/campus-certificates/v1/designs/manage/")
        assert kwargs["json"]["on_behalf_of"] == "ana"
        assert kwargs["json"]["key"] == "propio"

    def test_design_routes(self):
        self.client.put(reverse("certificates-design", args=["propio"]), {"is_active": False},
                        content_type="application/json", **self.contador)
        self.client.post(reverse("certificates-design-duplicate", args=["clasico"]), {"key": "copia"},
                         content_type="application/json", **self.contador)
        paths = [(m, p) for m, p, _ in self.fake.calls]
        assert ("PUT", "/api/campus-certificates/v1/designs/manage/propio/") in paths
        assert ("POST", "/api/campus-certificates/v1/designs/manage/clasico/duplicate/") in paths

    def test_issued_passes_the_filters(self):
        self.client.get(reverse("certificates-issued"), {"course": "course-v1:A+B+C", "q": "ana", "page": "2", "other": "x"},
                        **self.contador)
        _, _, kwargs = self.fake.calls[-1]
        assert kwargs["params"] == {"course": "course-v1:A+B+C", "q": "ana", "page": "2"}

    def test_open_edx_validation_errors_pass_through(self):
        self.fake.answers[("POST", "/api/campus-certificates/v1/preview/")] = OpenEdxError(
            "400", 400, json.dumps({"detail": "Error en la línea 1: ..."}))
        response = self.client.post(reverse("certificates-preview"), {"html": "{% for %}"},
                                    content_type="application/json", **self.contador)
        assert response.status_code == 400
        assert response.json() == {"detail": "Error en la línea 1: ..."}

    def test_open_edx_down_is_a_502(self):
        self.fake.answers[("GET", "/api/campus-certificates/v1/settings/")] = OpenEdxError("boom", 500, "")
        assert self.client.get(reverse("certificates-settings"), **self.contador).status_code == 502
