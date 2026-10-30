"""Error response tests."""

import logging

from fastapi.testclient import TestClient
from pydantic import BaseModel

from ide.core.exceptions import IdeError
from ide.main import create_app


def test_http_errors_use_the_error_envelope(client) -> None:
    response = client.get("/missing")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "http_error"
    assert body["error"]["request_id"] not in {"", "-"}
    assert body["error"]["request_id"] == response.headers["x-request-id"]
    assert "Traceback" not in response.text


def test_validation_errors_omit_sensitive_input() -> None:
    application = create_app()

    class Payload(BaseModel):
        count: int

    @application.post("/_test/items")
    def create_item(payload: Payload) -> dict[str, int]:
        return {"count": payload.count}

    with TestClient(application) as test_client:
        response = test_client.post(
            "/_test/items",
            json={"count": "password=super-secret-value"},
        )

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["message"] == "The request is invalid."
    assert set(body["error"]["details"][0]) == {"loc", "msg", "type"}
    assert "super-secret-value" not in response.text
    assert "Traceback" not in response.text


def test_internal_errors_hide_sensitive_details(caplog) -> None:
    application = create_app()

    @application.get("/_test/fail")
    def fail() -> None:
        raise RuntimeError("password=super-secret-value token=abc123")

    with (
        caplog.at_level(logging.ERROR),
        TestClient(application, raise_server_exceptions=False) as test_client,
    ):
        response = test_client.get("/_test/fail")

    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_error"
    assert body["error"]["message"] == "An unexpected error occurred."
    assert body["error"]["request_id"] not in {"", "-"}
    assert body["error"]["request_id"] == response.headers["x-request-id"]
    assert "super-secret-value" not in response.text
    assert "abc123" not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text
    assert "super-secret-value" not in caplog.text
    assert "abc123" not in caplog.text


def test_controlled_errors_redact_secret_patterns() -> None:
    application = create_app()

    @application.get("/_test/controlled")
    def controlled() -> None:
        raise IdeError(
            "Rejected password=super-secret-value",
            code="operation_rejected",
            status_code=400,
        )

    with TestClient(application) as test_client:
        response = test_client.get("/_test/controlled")

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "operation_rejected"
    assert "super-secret-value" not in response.text
    assert "password=***" in body["error"]["message"]
