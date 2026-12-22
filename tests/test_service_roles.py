import pytest
from fastapi.testclient import TestClient

from services.api.viapol.app import app


@pytest.mark.parametrize(("route", "role", "method"), [
    ("/internal/transport/staff", "public", "get"),
    ("/internal/telegram/public/next", "staff", "post"),
    ("/internal/jobs/health-check", "staff", "post"),
    ("/internal/telegram/staff/next", "airflow", "post"),
])
def test_transport_credentials_are_bound_to_a_role(monkeypatch, route, role, method):
    for name in ("public", "staff", "airflow"):
        monkeypatch.setenv(f"VIAPOL_{name.upper()}_SERVICE_TOKEN", f"test-{name}")
    monkeypatch.setenv("VIAPOL_SERVICE_TOKEN", "shared-legacy")
    client = TestClient(app, raise_server_exceptions=False)
    for wrong in (f"test-{role}", "shared-legacy"):
        response = client.request(method, route, headers={
            "Authorization": f"Bearer {wrong}",
            "Idempotency-Key": "test-operation",
        })
        assert response.status_code == 403
