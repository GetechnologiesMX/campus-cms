from django.test import TestCase
from django.urls import reverse

from catalog.models import Product
from catalog.tests.fake_openedx import FakeOpenEdx
from core.tests.utils import auth_header, use_test_jwt_keys

KEY = "course-v1:Campus+CONT101+2026_T1"
OTHER = "course-v1:Campus+FISC201+2026_T1"


def certificate(course_id, status="downloadable", created="2026-03-01T10:00:00Z", **fields):
    return {"username": "alumna", "course_id": course_id, "certificate_type": "verified", "status": status,
            "created_date": created, "grade": "0.95", "is_passing": True,
            "download_url": f"/certificates/{course_id[-4:]}", **fields}


@use_test_jwt_keys
class MyCertificatesTests(TestCase):
    def setUp(self):
        self.fake = FakeOpenEdx().install(self)
        self.auth = auth_header(user_id=11, username="alumna", email="alumna@example.com")
        Product.objects.create(title="Contabilidad básica", number="CONT101", run="2026_T1", course_key=KEY,
                               status=Product.Status.ON_SALE, price=1499)

    def get(self, **kwargs):
        return self.client.get(reverse("my-certificates"), **(kwargs or self.auth))

    def test_requires_login(self):
        assert self.get(HTTP_X_NONE="1").status_code in (401, 403)

    def test_lists_downloadable_certificates_newest_first_with_the_course_title(self):
        self.fake.certificates["alumna"] = [
            certificate(KEY, created="2026-03-01T10:00:00Z"),
            certificate(OTHER, created="2026-04-01T10:00:00Z", course_display_name="Fiscal avanzado"),
            certificate("course-v1:Campus+X+1", status="unavailable"),
        ]

        response = self.get()

        assert response.status_code == 200
        assert [item["course_key"] for item in response.json()] == [OTHER, KEY]
        assert [item["course_title"] for item in response.json()] == ["Fiscal avanzado", "Contabilidad básica"]
        assert response.json()[1]["download_url"] == "/certificates/6_T1"

    def test_user_without_certificates_gets_an_empty_list(self):
        response = self.get()

        assert response.status_code == 200
        assert response.json() == []

    def test_only_asks_for_the_logged_in_users_certificates(self):
        self.fake.certificates["otra"] = [certificate(KEY)]

        assert self.get().json() == []

    def test_openedx_failure_is_a_502(self):
        self.fake.certificates["alumna"] = []
        self.fake.fail.add("certificates")

        assert self.get().status_code == 502
