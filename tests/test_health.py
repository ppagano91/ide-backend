"""Liveness endpoint tests."""


def test_health_returns_ok(client) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-request-id"]


def test_health_echoes_a_safe_request_id(client) -> None:
    response = client.get("/health", headers={"X-Request-ID": "abc-123"})
    assert response.headers["x-request-id"] == "abc-123"


def test_health_replaces_an_unsafe_request_id(client) -> None:
    response = client.get("/health", headers={"X-Request-ID": "bad id"})
    request_id = response.headers["x-request-id"]
    assert request_id != "bad id"
    assert " " not in request_id
