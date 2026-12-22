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
        "/api/v1/auth/login",
        "/api/v1/auth/callback",
        "/api/v1/auth/session",
        "/api/v1/auth/logout",
        "/api/v1/data-sources",
        "/api/v1/data-sources/{source_id}",
        "/api/v1/data-sources/{source_id}/status",
        "/api/v1/data-sources/{source_id}/verify",
        "/api/v1/data-sources/{source_id}/credential",
        "/api/v1/data-sources/{source_id}/authorized-schemas",
        "/api/v1/data-sources/{source_id}/authorized-schemas/{schema_name}",
        "/api/v1/data-sources/{source_id}/schemas",
        "/api/v1/data-sources/{source_id}/resources",
        "/api/v1/data-sources/{source_id}/resources/{schema_name}/{object_name}",
        "/api/v1/data-resources",
        "/api/v1/data-resources/queryable",
        "/api/v1/data-resources/queryable/{resource_id}",
        "/api/v1/data-resources/{resource_id}",
        "/api/v1/data-resources/{resource_id}/columns",
        "/api/v1/data-resources/{resource_id}/columns/{column_name}/config",
        "/api/v1/data-resources/{resource_id}/display-srid",
        "/api/v1/data-resources/{resource_id}/records",
        "/api/v1/data-resources/{resource_id}/status",
        "/api/v1/data-resources/{resource_id}/verify",
        "/api/v1/datasets",
        "/api/v1/datasets/resources",
        "/api/v1/datasets/{dataset_id}",
        "/api/v1/datasets/{dataset_id}/resources",
        "/api/v1/datasets/{dataset_id}/status",
        "/api/v1/users",
        "/api/v1/users/{user_id}",
        "/api/v1/users/{user_id}/status",
        "/api/v1/users/{user_id}/profiles/{profile_id}",
        "/api/v1/profiles",
        "/api/v1/profiles/{profile_id}",
        "/api/v1/profiles/{profile_id}/permissions/{permission_code}",
        "/api/v1/permissions",
        "/api/v1/geoserver/instances",
        "/api/v1/geoserver/instances/{instance_id}",
        "/api/v1/geoserver/instances/{instance_id}/status",
        "/api/v1/geoserver/instances/{instance_id}/verify",
        "/api/v1/geoserver/instances/{instance_id}/credential",
        "/api/v1/geoserver/instances/{instance_id}/access",
        "/api/v1/geoserver/instances/{instance_id}/workspaces",
        "/api/v1/publications",
        "/api/v1/publications/targets",
        "/api/v1/publications/targets/{instance_id}/workspaces",
        "/api/v1/publications/targets/{instance_id}/layers",
        "/api/v1/publications/targets/{instance_id}/layers/{workspace}/{datastore}/{layer}",
        "/api/v1/publications/link",
        "/api/v1/publications/{publication_id}",
        "/api/v1/publications/{publication_id}/verify",
        "/api/v1/publications/{publication_id}/services",
        "/api/v1/publications/{publication_id}/unpublish",
        "/api/v1/viewer/layers",
    }
    health = document["paths"]["/health"]["get"]
    identity = document["paths"]["/api/v1/auth/me"]["get"]
    registration = document["paths"]["/api/v1/data-sources"]["post"]
    assert "security" not in health
    assert identity["security"]
    for public_path in (
        "/api/v1/auth/login",
        "/api/v1/auth/callback",
        "/api/v1/auth/session",
        "/api/v1/auth/logout",
        "/api/v1/viewer/layers",
    ):
        for operation in document["paths"][public_path].values():
            if isinstance(operation, dict) and "operationId" in operation:
                assert "security" not in operation
    assert registration["security"]
    for method in ("get", "patch", "delete"):
        assert document["paths"]["/api/v1/data-sources/{source_id}"][method]["security"]
    assert document["paths"]["/api/v1/data-sources"]["get"]["security"]
    assert document["paths"]["/api/v1/data-sources/{source_id}/verify"]["post"]["security"]
    assert document["paths"]["/api/v1/data-sources/{source_id}/status"]["patch"]["security"]
    assert document["paths"]["/api/v1/data-sources/{source_id}/credential"]["post"]["security"]
    assert document["paths"]["/api/v1/data-sources/{source_id}/authorized-schemas"]["get"][
        "security"
    ]
    schema_path = "/api/v1/data-sources/{source_id}/authorized-schemas/{schema_name}"
    assert document["paths"][schema_path]["put"]["security"]
    assert document["paths"][schema_path]["delete"]["security"]
    discovery_paths = (
        "/api/v1/data-sources/{source_id}/schemas",
        "/api/v1/data-sources/{source_id}/resources",
        "/api/v1/data-sources/{source_id}/resources/{schema_name}/{object_name}",
    )
    for path in discovery_paths:
        assert document["paths"][path]["get"]["security"]
    assert document["paths"]["/api/v1/data-resources"]["get"]["security"]
    assert document["paths"]["/api/v1/data-resources/queryable"]["get"]["security"]
    assert document["paths"]["/api/v1/data-resources/queryable/{resource_id}"]["get"]["security"]
    assert document["paths"]["/api/v1/data-resources"]["post"]["security"]
    assert document["paths"]["/api/v1/data-resources/{resource_id}"]["get"]["security"]
    assert document["paths"]["/api/v1/data-resources/{resource_id}/verify"]["post"]["security"]
    assert document["paths"]["/api/v1/data-resources/{resource_id}/columns"]["get"]["security"]
    column_config = "/api/v1/data-resources/{resource_id}/columns/{column_name}/config"
    assert document["paths"][column_config]["put"]["security"]
    assert document["paths"][column_config]["patch"]["security"]
    assert document["paths"]["/api/v1/data-resources/{resource_id}/status"]["patch"]["security"]
    assert document["paths"]["/api/v1/data-resources/{resource_id}/records"]["get"]["security"]
    assert document["paths"]["/api/v1/data-resources/{resource_id}/display-srid"]["patch"][
        "security"
    ]
    create_schema = document["components"]["schemas"]["DataSourceCreate"]["properties"]
    assert "password" in create_schema
    assert "credential_reference" not in create_schema
    assert "password" in document["components"]["schemas"]["DataSourceCreate"]["required"]
    update_schema = document["components"]["schemas"]["DataSourceUpdate"]["properties"]
    assert "credential_reference" not in update_schema
    assert "password" not in update_schema
    response_schema = document["components"]["schemas"]["DataSourceResponse"]["properties"]
    assert "password" not in response_schema
    geoserver_create = document["components"]["schemas"]["GeoserverCreate"]["properties"]
    assert "password" in geoserver_create
    geoserver_response = document["components"]["schemas"]["GeoserverResponse"]["properties"]
    assert "password" not in geoserver_response
    assert "credential_reference" not in geoserver_response
    assert document["paths"]["/api/v1/geoserver/instances"]["get"]["security"]
    assert document["paths"]["/api/v1/geoserver/instances/{instance_id}/access"]["get"]["security"]
    assert document["paths"]["/api/v1/geoserver/instances/{instance_id}/workspaces"]["get"][
        "security"
    ]
    publication_create = document["components"]["schemas"]["PublicationCreate"]["properties"]
    assert "datastore_password" in publication_create
    publication_response = document["components"]["schemas"]["PublicationResponse"]["properties"]
    assert "datastore_password" not in publication_response
    assert "datastore_credential_reference" not in publication_response
    assert document["paths"]["/api/v1/publications"]["post"]["security"]
    publication_link = document["components"]["schemas"]["PublicationLink"]["properties"]
    assert "datastore_password" not in publication_link
    assert document["paths"]["/api/v1/publications/link"]["post"]["security"]
    resource_schema = document["components"]["schemas"]["DataResourceCreate"]["properties"]
    assert set(resource_schema) == {"source_id", "schema_name", "object_name"}
    assert "password" not in resource_schema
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
