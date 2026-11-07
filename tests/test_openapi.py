"""OpenAPI documentation tests."""


def test_openapi_document_is_generated(client) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    document = response.json()
    assert document["openapi"].startswith("3.")
    assert document["info"]["title"] == "IDE API"
    assert document["info"]["version"] == "0.1.0"
    assert set(document["paths"]) == {
        "/health",
        "/api/v1/auth/me",
        "/api/v1/data-sources",
        "/api/v1/data-sources/{source_id}",
        "/api/v1/data-sources/{source_id}/status",
        "/api/v1/data-sources/{source_id}/verify",
    }
    health = document["paths"]["/health"]["get"]
    identity = document["paths"]["/api/v1/auth/me"]["get"]
    registration = document["paths"]["/api/v1/data-sources"]["post"]
    assert "security" not in health
    assert identity["security"]
    assert registration["security"]
    for method in ("get", "patch", "delete"):
        assert document["paths"]["/api/v1/data-sources/{source_id}"][method]["security"]
    assert document["paths"]["/api/v1/data-sources"]["get"]["security"]
    assert document["paths"]["/api/v1/data-sources/{source_id}/verify"]["post"]["security"]
    assert document["paths"]["/api/v1/data-sources/{source_id}/status"]["patch"]["security"]
    create_schema = document["components"]["schemas"]["DataSourceCreate"]["properties"]
    assert "password" not in create_schema
    assert "credential_reference" in create_schema
    schemes = document["components"]["securitySchemes"].values()
    assert any(scheme.get("scheme") == "bearer" for scheme in schemes)
    assert "database_url" not in response.text
    assert "PASSWORD" not in response.text


def test_swagger_ui_is_available(client) -> None:
    response = client.get("/docs")
    assert response.status_code == 200
    assert "swagger" in response.text.lower()


def test_redoc_is_available(client) -> None:
    response = client.get("/redoc")
    assert response.status_code == 200
