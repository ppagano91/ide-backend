"""OpenAPI documentation tests."""


def test_openapi_document_is_generated(client) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    document = response.json()
    assert document["openapi"].startswith("3.")
    assert document["info"]["title"] == "IDE API"
    assert document["info"]["version"] == "0.1.0"
    assert list(document["paths"]) == ["/health"]
    assert "database_url" not in response.text
    assert "PASSWORD" not in response.text


def test_swagger_ui_is_available(client) -> None:
    response = client.get("/docs")
    assert response.status_code == 200
    assert "swagger" in response.text.lower()


def test_redoc_is_available(client) -> None:
    response = client.get("/redoc")
    assert response.status_code == 200
