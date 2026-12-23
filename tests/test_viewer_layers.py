"""Public viewer catalog tests. They do not call a real GeoServer."""

import pytest

from ide.modules.geoserver.models import DatasetPublication
from ide.modules.publications.ogc import clear_wms_catalog_cache
from test_publications import GEO_SECRET, STORE_SECRET, _dataset

pytest_plugins = ["test_publications"]


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    clear_wms_catalog_cache()


def _publication(
    repository,
    *,
    publication_id: int = 1,
    dataset_id: int = 4,
    layer_name: str = "manzanas_caba",
    layer_managed: bool = True,
    **overrides: object,
) -> DatasetPublication:
    publication = DatasetPublication(
        dataset_id=dataset_id,
        geoserver_id=2,
        workspace_name="ide",
        layer_name=layer_name,
        datastore_name="catastro",
        feature_type_name=layer_name,
        native_name="ct_manzanas",
        geometry_column="geom",
        geometry_type="MULTIPOLYGON",
        native_srid=97433,
        datastore_host="203.0.113.10",
        datastore_port=5432,
        datastore_database="geo",
        datastore_schema="catastro",
        datastore_username="geoserver_reader",
        datastore_credential_reference="local:datastore",
        datastore_managed=layer_managed,
        layer_managed=layer_managed,
        is_active=True,
        validation_status="VALID",
    )
    publication.id = publication_id
    for key, value in overrides.items():
        setattr(publication, key, value)
    repository.publications[publication_id] = publication
    repository._next = max(repository._next, publication_id + 1)
    return publication


def _announce(publisher, layer_name: str = "manzanas_caba") -> None:
    publisher.layers[("ide", "catastro", layer_name)] = {
        "name": layer_name,
        "nativeName": "ct_manzanas",
        "srs": "EPSG:97433",
    }


def test_anonymous_catalog_returns_public_wms_layer(api) -> None:
    client, repository, publisher, _geometry = api
    repository.datasets[4].description = "Manzanas publicadas"
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    payload = response.json()
    assert payload == {
        "items": [
            {
                "id": 1,
                "dataset_id": 4,
                "dataset_title": "Manzanas de CABA",
                "description": "Manzanas publicadas",
                "workspace": "ide",
                "layer_name": "manzanas_caba",
                "qualified_name": "ide:manzanas_caba",
                "wms_url": "http://203.0.113.20:8080/geoserver/ide/wms",
                "crs": "EPSG:3857",
                "crs_supported": True,
                "queryable": True,
                "info_formats": ["application/json"],
                "legend_url": (
                    "http://203.0.113.20:8080/geoserver/ide/wms?request=GetLegendGraphic"
                    "&version=1.1.1&format=image%2Fpng&layer=manzanas_caba"
                ),
                "extent": [-58.53, -34.71, -58.33, -34.52],
                "extent_crs": "EPSG:4326",
            }
        ]
    }
    body = response.text
    assert GEO_SECRET not in body
    assert STORE_SECRET not in body
    assert "203.0.113.10" not in body
    assert "geoserver_reader" not in body
    assert "credential" not in body
    assert "password" not in body
    assert client.get("/api/v1/publications").status_code == 401


def test_private_inactive_and_invalid_rows_are_omitted(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher)
    private = _dataset(id=5, name="Privado", visibility="PRIVATE")
    inactive = _dataset(id=6, name="Inactivo", status="INACTIVE")
    repository.datasets[5] = private
    repository.datasets[6] = inactive
    _publication(repository, publication_id=1)
    _publication(repository, publication_id=2, dataset_id=5, layer_name="privada")
    _publication(repository, publication_id=3, dataset_id=6, layer_name="inactiva")
    _publication(repository, publication_id=4, layer_name="pendiente", validation_status="PENDING")
    _publication(repository, publication_id=5, layer_name="apagada", is_active=False)
    publisher.layers[("ide", "catastro", "privada")] = {"name": "privada"}
    publisher.layers[("ide", "catastro", "inactiva")] = {"name": "inactiva"}
    publisher.layers[("ide", "catastro", "pendiente")] = {"name": "pendiente"}
    publisher.layers[("ide", "catastro", "apagada")] = {"name": "apagada"}
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [1]


def test_disabled_source_resource_and_geoserver_are_omitted(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher)
    _publication(repository)
    repository.datasets[4].resource.source.is_active = False
    assert client.get("/api/v1/viewer/layers").json() == {"items": []}
    repository.datasets[4].resource.source.is_active = True
    repository.datasets[4].resource.is_active = False
    assert client.get("/api/v1/viewer/layers").json() == {"items": []}
    repository.datasets[4].resource.is_active = True
    repository.instances[2].is_active = False
    assert client.get("/api/v1/viewer/layers").json() == {"items": []}


def test_valid_publication_without_public_wms_is_omitted(api) -> None:
    client, repository, publisher, _geometry = api
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    assert response.json() == {"items": []}
    _announce(publisher)
    publisher.public_status["/wms?"] = 403
    clear_wms_catalog_cache()
    denied = client.get("/api/v1/viewer/layers")
    assert denied.status_code == 200
    assert denied.json() == {"items": []}


def test_linked_and_managed_publications_are_both_listed(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher, "manzanas_caba")
    _announce(publisher, "vc_subte_red")
    repository.datasets[4].description = None
    linked_dataset = _dataset(id=8, name="Subte", code="subte")
    linked_dataset.description = None
    repository.datasets[8] = linked_dataset
    _publication(repository, publication_id=1, layer_managed=True)
    _publication(
        repository,
        publication_id=2,
        dataset_id=8,
        layer_name="vc_subte_red",
        layer_managed=False,
    )
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    titles = [item["dataset_title"] for item in response.json()["items"]]
    assert titles == ["Manzanas de CABA", "Subte"]
    assert response.json()["items"][1]["qualified_name"] == "ide:vc_subte_red"


def test_unreachable_geoserver_is_reported_when_candidates_exist(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher)
    _publication(repository)
    publisher.down = True
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "viewer_wms_unavailable"


def test_catalog_reuses_cached_capabilities(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher)
    _publication(repository)
    assert client.get("/api/v1/viewer/layers").status_code == 200
    first = publisher.public_calls
    assert client.get("/api/v1/viewer/layers").status_code == 200
    assert publisher.public_calls == first


def test_layer_without_viewer_crs_is_listed_as_unsupported(api) -> None:
    client, repository, publisher, _geometry = api
    publisher.wms_srs = {"EPSG:4326"}
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    assert response.json()["items"][0]["crs_supported"] is False
    assert response.json()["items"][0]["crs"] == "EPSG:3857"


def test_queryable_flag_and_info_formats_come_from_capabilities(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher)
    _publication(repository)
    publisher.wms_queryable = False
    clear_wms_catalog_cache()
    blocked = client.get("/api/v1/viewer/layers")
    assert blocked.status_code == 200
    assert blocked.json()["items"][0]["queryable"] is False
    publisher.wms_queryable = True
    publisher.wms_info_formats = ["text/plain"]
    clear_wms_catalog_cache()
    plain = client.get("/api/v1/viewer/layers")
    assert plain.status_code == 200
    assert plain.json()["items"][0]["queryable"] is False
    assert plain.json()["items"][0]["info_formats"] == ["text/plain"]
    assert GEO_SECRET not in plain.text
    assert STORE_SECRET not in plain.text


def test_legend_and_extent_come_from_capabilities(api) -> None:
    client, repository, publisher, _geometry = api
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["legend_url"].startswith("http://203.0.113.20:8080/geoserver/ide/wms?")
    assert "GetLegendGraphic" in item["legend_url"]
    assert item["extent"] == [-58.53, -34.71, -58.33, -34.52]
    assert item["extent_crs"] == "EPSG:4326"
    assert GEO_SECRET not in response.text
    assert STORE_SECRET not in response.text


def test_layer_without_legend_or_extent_is_listed(api) -> None:
    client, repository, publisher, _geometry = api
    publisher.wms_legend = False
    publisher.wms_legend_graphic = False
    publisher.wms_extent = False
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["legend_url"] is None
    assert item["extent"] is None
    assert item["extent_crs"] is None


def test_foreign_legend_url_is_rejected(api) -> None:
    client, repository, publisher, _geometry = api
    publisher.wms_legend_href = "http://evil.example/legend.png"
    publisher.wms_legend_graphic = False
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    assert response.json()["items"][0]["legend_url"] is None


def test_legend_graphic_is_built_when_capabilities_advertise_it(api) -> None:
    client, repository, publisher, _geometry = api
    publisher.wms_legend = False
    publisher.wms_legend_graphic = True
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    legend = response.json()["items"][0]["legend_url"]
    assert legend is not None
    assert "REQUEST=GetLegendGraphic" in legend
    assert "LAYER=manzanas_caba" in legend
    assert legend.startswith("http://203.0.113.20:8080/geoserver/ide/wms?")


def test_mercator_extent_keeps_its_crs(api) -> None:
    client, repository, publisher, _geometry = api
    publisher.wms_latlon = False
    publisher.wms_extent_crs = "EPSG:3857"
    _announce(publisher)
    _publication(repository)
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["extent"] == [-6515000.0, -4118000.0, -6493000.0, -4092000.0]
    assert item["extent_crs"] == "EPSG:3857"


def test_empty_catalog_does_not_require_geoserver(api) -> None:
    client, _repository, publisher, _geometry = api
    publisher.down = True
    response = client.get("/api/v1/viewer/layers")
    assert response.status_code == 200
    assert response.json() == {"items": []}
