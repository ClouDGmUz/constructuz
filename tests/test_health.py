import pytest
from django.urls import reverse


@pytest.mark.django_db
def test_health_is_public(api_client):
    response = api_client.get(reverse("core:health"))
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.django_db
def test_readiness_reports_database(api_client):
    response = api_client.get(reverse("core:ready"))
    assert response.status_code == 200
    assert response.json()["checks"]["database"] is True
