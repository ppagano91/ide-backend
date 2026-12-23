"""Publish one public dataset as a GeoServer layer."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime

from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy
from ide.modules.data_sources.secrets import (
    CredentialUnavailable,
    MasterKeyInvalid,
    MasterKeyUnavailable,
    SecretStore,
)
from ide.modules.geoserver.client import (
    GeoserverAuthFailed,
    GeoserverClient,
    GeoserverRedirect,
    GeoserverTimeout,
    GeoserverUnavailable,
    GeoserverUnexpected,
)
from ide.modules.geoserver.destinations import normalize_base_url
from ide.modules.geoserver.models import DatasetPublication
from ide.modules.publications.geometry import GeometryInspector, GeometryRejected
from ide.modules.publications.names import (
    PublicationNameRejected,
    derived_name,
    existing_name,
    remote_name,
)
from ide.modules.publications.ogc import (
    AVAILABLE,
    INFO_FORMAT_JSON,
    TEMPORARY_ERROR,
    UNAVAILABLE,
    VIEWER_CRS,
    WmsCatalog,
    discover_services,
    read_wms_offers,
    wms_capabilities_url,
    wms_service_url,
)
from ide.modules.publications.repository import PublicationRepository
from ide.modules.publications.schemas import (
    LayerInspection,
    LayerSummary,
    OgcServiceResponse,
    PublicationCreate,
    PublicationLink,
    PublicationResponse,
    PublicationServices,
    ViewerLayerResponse,
)
from ide.modules.states import (
    AvailabilityStatus,
    DatasetStatus,
    DatasetVisibility,
    ValidationStatus,
)


class PublicationRejected(Exception):
    """A publication rule failed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


_COMMUNICATION_ERRORS = {
    "authentication_failed",
    "credential_unavailable",
    "destination_not_allowed",
    "geoserver_timeout",
    "geoserver_unavailable",
    "geoserver_unexpected",
    "master_key_invalid",
    "master_key_unavailable",
    "redirect_not_allowed",
}
_MISSING_ERRORS = {"datastore_missing", "layer_missing", "workspace_not_found"}
_UNPUBLISH_PENDING = "unpublish_pending"


class PublicationService:
    """Validate, publish, verify, unlink, and unpublish dataset layers."""

    def __init__(
        self,
        repository: PublicationRepository,
        geoserver_policy: DestinationPolicy,
        source_policy: DestinationPolicy,
        secrets: SecretStore,
        client: GeoserverClient,
        geometry: GeometryInspector,
        catalog_role: str | None,
    ) -> None:
        self._repository = repository
        self._geoserver_policy = geoserver_policy
        self._source_policy = source_policy
        self._secrets = secrets
        self._client = client
        self._geometry = geometry
        self._catalog_role = catalog_role

    def list_targets(self) -> list[object]:
        return list(self._repository.list_targets())

    def list_layers(self, instance_id: int, workspace_name: str) -> list[LayerSummary]:
        instance = self._active_instance(instance_id)
        workspace = self._existing_name(workspace_name)
        base_url, username, password = self._geoserver_auth(instance)
        self._require_workspace(base_url, username, password, workspace)
        try:
            stores = self._client.list_datastores(base_url, username, password, workspace)
            layers: list[LayerSummary] = []
            for datastore in stores:
                safe_store = self._listed_name(datastore)
                if safe_store is None:
                    continue
                for layer in self._client.list_feature_types(
                    base_url,
                    username,
                    password,
                    workspace,
                    safe_store,
                ):
                    safe_layer = self._listed_name(layer)
                    if safe_layer is None:
                        continue
                    layers.append(
                        LayerSummary(
                            workspace_name=workspace,
                            datastore_name=safe_store,
                            layer_name=safe_layer,
                        )
                    )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        return layers

    def inspect_layer(
        self,
        dataset_id: int,
        instance_id: int,
        workspace_name: str,
        datastore_name: str,
        layer_name: str,
    ) -> LayerInspection:
        dataset = self._repository.get_dataset(dataset_id)
        if dataset is None:
            raise PublicationRejected("not_found")
        self._eligible(dataset)
        return self._validated_layer(
            dataset,
            instance_id,
            workspace_name,
            datastore_name,
            layer_name,
        )

    def link(self, payload: PublicationLink) -> DatasetPublication:
        dataset = self._repository.get_dataset(payload.dataset_id)
        if dataset is None:
            raise PublicationRejected("not_found")
        self._eligible(dataset)
        existing = self._repository.list_for_dataset(dataset.id)
        current = existing[0] if existing else None
        workspace = self._existing_name(payload.workspace_name)
        datastore = self._existing_name(payload.datastore_name)
        layer = self._existing_name(payload.layer_name)
        if current is not None and current.validation_status == ValidationStatus.VALID.value:
            if (
                current.geoserver_id == payload.geoserver_id
                and current.workspace_name == workspace
                and current.datastore_name == datastore
                and current.layer_name == layer
            ):
                return current
            raise PublicationRejected("publication_exists")
        inspection = self._validated_layer(
            dataset,
            payload.geoserver_id,
            payload.workspace_name,
            payload.datastore_name,
            payload.layer_name,
        )
        owner = self._repository.find_layer(
            payload.geoserver_id,
            inspection.workspace_name,
            inspection.layer_name,
        )
        if owner is not None and owner.dataset_id != dataset.id:
            raise PublicationRejected("layer_conflict")
        geometry = self._inspect(dataset)
        publication = current or DatasetPublication(
            dataset_id=dataset.id,
            geoserver_id=payload.geoserver_id,
            workspace_name=inspection.workspace_name,
            layer_name=inspection.layer_name,
            is_active=False,
            validation_status=ValidationStatus.PENDING.value,
        )
        publication.geoserver_id = payload.geoserver_id
        publication.workspace_name = inspection.workspace_name
        publication.layer_name = inspection.layer_name
        publication.datastore_name = inspection.datastore_name
        publication.feature_type_name = inspection.layer_name
        publication.native_name = inspection.native_name
        publication.geometry_column = geometry.column_name
        publication.geometry_type = geometry.geometry_type
        publication.native_srid = geometry.srid
        publication.datastore_database = inspection.database_name
        publication.datastore_schema = inspection.schema_name
        publication.datastore_host = inspection.host
        publication.datastore_port = inspection.port
        publication.datastore_username = inspection.username
        publication.datastore_managed = False
        publication.layer_managed = False
        publication.datastore_credential_reference = None
        now = datetime.now(UTC)
        publication.validation_status = ValidationStatus.VALID.value
        publication.is_active = True
        publication.last_checked_at = now
        publication.last_verified_at = now
        publication.last_error_code = None
        if publication.id is None:
            return self._repository.add(publication)
        return self._repository.save(publication)

    def list_workspaces(self, instance_id: int) -> list[str]:
        instance = self._active_instance(instance_id)
        base_url, username, password = self._geoserver_auth(instance)
        try:
            return self._client.list_workspaces(base_url, username, password)
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc

    def list_for_dataset(self, dataset_id: int) -> list[DatasetPublication]:
        if self._repository.get_dataset(dataset_id) is None:
            raise PublicationRejected("not_found")
        return self._repository.list_for_dataset(dataset_id)

    def list_viewer_layers(self) -> list[ViewerLayerResponse]:
        """Return public WMS layers for the anonymous viewer.

        Catalog rules come from PostgreSQL. WMS availability is confirmed with
        unauthenticated GetCapabilities, grouped by workspace and cached briefly.
        VALID alone does not include a layer.
        """
        candidates = self._repository.list_viewer_candidates()
        offers: dict[tuple[str, str], WmsCatalog | str] = {}
        items: list[ViewerLayerResponse] = []
        temporary_failures = 0
        checked_workspaces = 0
        for publication in candidates:
            dataset = self._repository.get_dataset(publication.dataset_id)
            instance = self._repository.get_instance(publication.geoserver_id)
            if dataset is None or instance is None:
                continue
            try:
                base_url = self._authorized_geoserver(instance.base_url)
            except PublicationRejected:
                continue
            key = (base_url, publication.workspace_name)
            if key not in offers:
                checked_workspaces += 1
                found, status = read_wms_offers(
                    self._client,
                    wms_capabilities_url(base_url, publication.workspace_name),
                    base_url,
                )
                if found is None:
                    offers[key] = status or TEMPORARY_ERROR
                    if offers[key] in {TEMPORARY_ERROR, UNAVAILABLE}:
                        temporary_failures += 1
                else:
                    offers[key] = found
            workspace_offers = offers[key]
            if isinstance(workspace_offers, str):
                continue
            qualified = f"{publication.workspace_name}:{publication.layer_name}"
            offer = workspace_offers.layers.get(qualified)
            if offer is None:
                offer = workspace_offers.layers.get(publication.layer_name)
            if offer is None:
                continue
            description = dataset.description.strip() if dataset.description else None
            info_formats = list(workspace_offers.info_formats)
            items.append(
                ViewerLayerResponse(
                    id=publication.id,
                    dataset_id=dataset.id,
                    dataset_title=dataset.name,
                    description=description or None,
                    workspace=publication.workspace_name,
                    layer_name=publication.layer_name,
                    qualified_name=qualified,
                    wms_url=wms_service_url(base_url, publication.workspace_name),
                    crs=VIEWER_CRS,
                    crs_supported=offer.crs_supported,
                    queryable=offer.queryable and INFO_FORMAT_JSON in workspace_offers.info_formats,
                    info_formats=info_formats,
                    legend_url=offer.legend_url,
                    extent=list(offer.extent) if offer.extent is not None else None,
                    extent_crs=offer.extent_crs,
                )
            )
        if (
            candidates
            and not items
            and temporary_failures
            and temporary_failures == checked_workspaces
        ):
            raise PublicationRejected("viewer_wms_unavailable")
        return items

    def list_publications(
        self,
        *,
        query: str | None,
        validation_status: str | None,
        geoserver_id: int | None,
        dataset_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DatasetPublication], int]:
        if dataset_id is not None and self._repository.get_dataset(dataset_id) is None:
            raise PublicationRejected("not_found")
        if validation_status is not None and validation_status not in {
            item.value for item in ValidationStatus
        }:
            raise PublicationRejected("publication_status_invalid")
        cleaned = query.strip() if query else None
        return self._repository.list_publications(
            query=cleaned or None,
            validation_status=validation_status,
            geoserver_id=geoserver_id,
            dataset_id=dataset_id,
            limit=limit,
            offset=offset,
        )

    def get(self, publication_id: int) -> DatasetPublication:
        publication = self._repository.get(publication_id)
        if publication is None:
            raise PublicationRejected("publication_not_found")
        return publication

    def present(self, publication: DatasetPublication) -> PublicationResponse:
        dataset = self._repository.get_dataset(publication.dataset_id)
        instance = self._repository.get_instance(publication.geoserver_id)
        payload = PublicationResponse.model_validate(publication)
        return payload.model_copy(
            update={
                "dataset_code": None if dataset is None else dataset.code,
                "dataset_name": None if dataset is None else getattr(dataset, "name", None),
                "geoserver_name": None if instance is None else instance.name,
            }
        )

    def publish(self, payload: PublicationCreate) -> DatasetPublication:
        dataset = self._repository.get_dataset(payload.dataset_id)
        if dataset is None:
            raise PublicationRejected("not_found")
        self._eligible(dataset)
        instance = self._active_instance(payload.geoserver_id)
        workspace = self._name(payload.workspace_name)
        layer = self._name(payload.layer_name or derived_name(dataset.code))
        datastore = self._name(
            payload.datastore_name or derived_name(f"ds_{dataset.resource.source_id}")
        )
        host = self._datastore_host(payload.datastore_host, payload.datastore_port)
        existing = self._repository.list_for_dataset(dataset.id)
        current = existing[0] if existing else None
        if current is not None and current.validation_status == ValidationStatus.VALID.value:
            if (
                current.geoserver_id == instance.id
                and current.workspace_name == workspace
                and current.layer_name == layer
            ):
                return current
            raise PublicationRejected("publication_exists")
        geometry = self._inspect(dataset)
        base_url, geo_user, geo_password = self._geoserver_auth(instance)
        self._require_workspace(base_url, geo_user, geo_password, workspace)
        publication = current or DatasetPublication(
            dataset_id=dataset.id,
            geoserver_id=instance.id,
            workspace_name=workspace,
            layer_name=layer,
            is_active=False,
            validation_status=ValidationStatus.PENDING.value,
        )
        publication.geoserver_id = instance.id
        publication.workspace_name = workspace
        publication.layer_name = layer
        publication.datastore_name = datastore
        publication.feature_type_name = layer
        publication.native_name = dataset.resource.object_name
        publication.geometry_column = geometry.column_name
        publication.geometry_type = geometry.geometry_type
        publication.native_srid = geometry.srid
        publication.datastore_host = host
        publication.datastore_port = payload.datastore_port
        publication.datastore_database = payload.datastore_database
        publication.datastore_schema = payload.datastore_schema
        publication.datastore_username = payload.datastore_username
        publication.datastore_credential_reference = self._store_password(
            payload.datastore_password.get_secret_value(),
            publication.datastore_credential_reference,
        )
        publication.validation_status = ValidationStatus.PENDING.value
        publication.last_error_code = None
        publication.is_active = False
        if publication.id is None:
            publication = self._repository.add(publication)
        else:
            publication = self._repository.save(publication)
        created_store = False
        created_layer = False
        retry = current is not None
        try:
            created_store = self._ensure_datastore(
                publication,
                base_url,
                geo_user,
                geo_password,
                payload.datastore_password.get_secret_value(),
            )
            created_layer = self._ensure_layer(
                publication,
                base_url,
                geo_user,
                geo_password,
                retry=retry,
            )
            self._confirm_layer(publication, base_url, geo_user, geo_password)
        except PublicationRejected as exc:
            compensated = self._compensate(
                publication,
                base_url,
                geo_user,
                geo_password,
                created_store=created_store,
                created_layer=created_layer,
            )
            publication.validation_status = ValidationStatus.ERROR.value
            publication.last_error_code = "compensation_failed" if not compensated else exc.code
            publication.last_checked_at = datetime.now(UTC)
            publication.is_active = False
            self._repository.save(publication)
            raise
        except Exception:
            compensated = self._compensate(
                publication,
                base_url,
                geo_user,
                geo_password,
                created_store=created_store,
                created_layer=created_layer,
            )
            publication.validation_status = ValidationStatus.ERROR.value
            publication.last_error_code = (
                "compensation_failed" if not compensated else "publication_failed"
            )
            publication.last_checked_at = datetime.now(UTC)
            publication.is_active = False
            self._repository.save(publication)
            raise PublicationRejected("publication_failed") from None
        now = datetime.now(UTC)
        publication.datastore_managed = publication.datastore_managed or created_store
        publication.layer_managed = True
        publication.validation_status = ValidationStatus.VALID.value
        publication.is_active = True
        publication.last_checked_at = now
        publication.last_verified_at = now
        publication.last_error_code = None
        try:
            return self._repository.save(publication)
        except Exception:
            compensated = self._compensate(
                publication,
                base_url,
                geo_user,
                geo_password,
                created_store=created_store,
                created_layer=created_layer,
            )
            publication.validation_status = ValidationStatus.ERROR.value
            publication.is_active = False
            publication.last_error_code = (
                "compensation_failed" if not compensated else "publication_failed"
            )
            with contextlib.suppress(Exception):
                self._repository.save(publication)
            raise PublicationRejected("publication_failed") from None

    def verify(self, publication_id: int) -> DatasetPublication:
        publication = self.get(publication_id)
        instance = self._repository.get_instance(publication.geoserver_id)
        if instance is None:
            raise PublicationRejected("geoserver_not_found")
        base_url, username, password = self._geoserver_auth(instance)
        try:
            self._inspect_publication(publication, base_url, username, password)
        except PublicationRejected as exc:
            publication.last_checked_at = datetime.now(UTC)
            publication.last_error_code = exc.code
            if exc.code not in _COMMUNICATION_ERRORS:
                publication.validation_status = (
                    ValidationStatus.NOT_FOUND.value
                    if exc.code in _MISSING_ERRORS
                    else ValidationStatus.ERROR.value
                )
                publication.is_active = False
            self._repository.save(publication)
            raise
        now = datetime.now(UTC)
        publication.validation_status = ValidationStatus.VALID.value
        publication.is_active = True
        publication.last_checked_at = now
        publication.last_verified_at = now
        publication.last_error_code = None
        return self._repository.save(publication)

    def unlink(self, publication_id: int) -> None:
        publication = self.get(publication_id)
        if publication.layer_managed:
            raise PublicationRejected("publication_managed")
        self._repository.delete(publication)

    def unpublish(self, publication_id: int) -> None:
        publication = self.get(publication_id)
        if not publication.layer_managed:
            raise PublicationRejected("publication_not_managed")
        if not publication.datastore_name or not publication.feature_type_name:
            raise PublicationRejected("publication_not_ready")
        instance = self._repository.get_instance(publication.geoserver_id)
        if instance is None:
            raise PublicationRejected("geoserver_not_found")
        base_url, username, password = self._geoserver_auth(instance)
        pending = publication.last_error_code == _UNPUBLISH_PENDING
        remote = self._read_remote(publication, base_url, username, password)
        if remote.feature is None and remote.layer is None:
            self._finish_unpublish(publication, base_url, username, password, remote)
            return
        self._assert_owned_identity(publication, remote)
        if not pending:
            publication.last_error_code = _UNPUBLISH_PENDING
            publication.is_active = False
            publication.last_checked_at = datetime.now(UTC)
            self._repository.save(publication)
        try:
            self._client.delete_feature_type(
                base_url,
                username,
                password,
                publication.workspace_name,
                publication.datastore_name,
                publication.feature_type_name,
            )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        confirmed = self._read_remote(publication, base_url, username, password)
        if confirmed.feature is not None or confirmed.layer is not None:
            raise PublicationRejected("unpublish_incomplete")
        self._finish_unpublish(publication, base_url, username, password, confirmed)

    def services(self, publication_id: int) -> PublicationServices:
        publication = self.get(publication_id)
        if publication.validation_status != ValidationStatus.VALID.value:
            raise PublicationRejected("publication_not_ready")
        instance = self._repository.get_instance(publication.geoserver_id)
        if instance is None:
            raise PublicationRejected("geoserver_not_found")
        base_url = self._authorized_geoserver(instance.base_url)
        qualified = f"{publication.workspace_name}:{publication.layer_name}"
        items = discover_services(
            self._client,
            base_url,
            publication.workspace_name,
            publication.layer_name,
        )
        wms = _service_item(items, "WMS")
        wfs = _service_item(items, "WFS")
        return PublicationServices(
            qualified_name=qualified,
            wms_url=wms.capabilities_url
            or f"{base_url}/{publication.workspace_name}/wms?service=WMS&request=GetCapabilities",
            wfs_url=wfs.capabilities_url
            or f"{base_url}/{publication.workspace_name}/wfs?service=WFS&request=GetCapabilities",
            wms_available=wms.status == AVAILABLE,
            wfs_available=wfs.status == AVAILABLE,
            items=items,
        )

    def _eligible(self, dataset: object) -> None:
        if dataset.status != DatasetStatus.ACTIVE.value:
            raise PublicationRejected("dataset_inactive")
        if dataset.visibility != DatasetVisibility.PUBLIC.value:
            raise PublicationRejected("dataset_private")
        resource = dataset.resource
        if not resource.is_active or resource.validation_status != ValidationStatus.VALID.value:
            raise PublicationRejected("resource_not_valid")
        source = resource.source
        if not source.is_active:
            raise PublicationRejected("source_inactive")
        if not self._repository.schema_enabled(source.id, resource.schema_name):
            raise PublicationRejected("schema_not_allowed")

    def _inspect(self, dataset: object):
        source = dataset.resource.source
        password = self._resolve(source.credential_reference)
        try:
            return self._geometry.inspect(
                source,
                dataset.resource,
                password,
                self._catalog_role,
            )
        except GeometryRejected as exc:
            raise PublicationRejected(exc.code) from exc

    def _ensure_datastore(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
        datastore_password: str,
    ) -> bool:
        assert publication.datastore_name is not None
        try:
            current = self._client.get_datastore(
                base_url,
                username,
                password,
                publication.workspace_name,
                publication.datastore_name,
            )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        expected = {
            "host": publication.datastore_host or "",
            "port": str(publication.datastore_port or ""),
            "database": publication.datastore_database or "",
            "schema": publication.datastore_schema or "",
            "user": publication.datastore_username or "",
            "dbtype": "postgis",
        }
        if current is not None:
            if not _datastore_matches(current, expected):
                raise PublicationRejected("datastore_conflict")
            known = self._repository.find_datastore(
                publication.geoserver_id,
                publication.workspace_name,
                publication.datastore_name,
            )
            if known is None or not known.datastore_managed:
                publication.datastore_managed = False
            else:
                publication.datastore_managed = True
            return False
        connection = {
            **expected,
            "passwd": datastore_password,
        }
        try:
            self._client.create_datastore(
                base_url,
                username,
                password,
                publication.workspace_name,
                publication.datastore_name,
                connection,
            )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        publication.datastore_managed = True
        return True

    def _ensure_layer(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
        *,
        retry: bool,
    ) -> bool:
        assert publication.datastore_name is not None
        assert publication.feature_type_name is not None
        try:
            current = self._client.get_feature_type(
                base_url,
                username,
                password,
                publication.workspace_name,
                publication.datastore_name,
                publication.feature_type_name,
            )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        if current is not None:
            owner = self._repository.find_layer(
                publication.geoserver_id,
                publication.workspace_name,
                publication.layer_name,
            )
            same_layer = current.get("nativeName") in {"", publication.native_name} and current.get(
                "srs"
            ) in {"", f"EPSG:{publication.native_srid}"}
            if not retry or not same_layer:
                raise PublicationRejected("layer_conflict")
            if owner is not None and owner.dataset_id != publication.dataset_id:
                raise PublicationRejected("layer_conflict")
            return False
        try:
            self._client.create_feature_type(
                base_url,
                username,
                password,
                publication.workspace_name,
                publication.datastore_name,
                publication.feature_type_name,
                publication.native_name or publication.layer_name,
                f"EPSG:{publication.native_srid}",
            )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        return True

    def _confirm_layer(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
    ) -> None:
        self._inspect_publication(publication, base_url, username, password)

    def _inspect_publication(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
    ) -> None:
        remote = self._read_remote(publication, base_url, username, password)
        if not remote.workspace:
            raise PublicationRejected("workspace_not_found")
        if remote.datastore is None:
            raise PublicationRejected("datastore_missing")
        if remote.feature is None or remote.layer is None:
            raise PublicationRejected("layer_missing")
        self._assert_recorded_identity(publication, remote)

    def _read_remote(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
    ) -> _RemotePublication:
        if not publication.datastore_name or not publication.feature_type_name:
            raise PublicationRejected("publication_not_ready")
        try:
            workspace = self._client.workspace_exists(
                base_url,
                username,
                password,
                publication.workspace_name,
            )
            datastore = None
            feature = None
            layer = None
            if workspace:
                datastore = self._client.get_datastore(
                    base_url,
                    username,
                    password,
                    publication.workspace_name,
                    publication.datastore_name,
                )
                if datastore is not None:
                    feature = self._client.get_feature_type(
                        base_url,
                        username,
                        password,
                        publication.workspace_name,
                        publication.datastore_name,
                        publication.feature_type_name,
                    )
                layer = self._client.get_layer(
                    base_url,
                    username,
                    password,
                    publication.workspace_name,
                    publication.layer_name,
                )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        return _RemotePublication(workspace, datastore, feature, layer)

    def _assert_recorded_identity(
        self,
        publication: DatasetPublication,
        remote: _RemotePublication,
    ) -> None:
        feature = remote.feature or {}
        layer = remote.layer or {}
        feature_name = feature.get("name") or ""
        if feature_name and feature_name != publication.feature_type_name:
            raise PublicationRejected("publication_inconsistent")
        native = feature.get("nativeName") or ""
        if publication.native_name and native != publication.native_name:
            raise PublicationRejected("publication_inconsistent")
        if publication.native_srid is not None:
            code = _srs_code(feature.get("srs") or "")
            if code != publication.native_srid:
                raise PublicationRejected("srid_mismatch")
        layer_name = layer.get("name") or ""
        qualified = f"{publication.workspace_name}:{publication.layer_name}"
        if layer_name and layer_name not in {publication.layer_name, qualified}:
            raise PublicationRejected("publication_inconsistent")
        resource = layer.get("resource") or ""
        accepted = {
            publication.layer_name,
            qualified,
            publication.feature_type_name or "",
            f"{publication.workspace_name}:{publication.feature_type_name}",
        }
        suffix = f":{publication.layer_name}"
        if resource and resource not in accepted and not resource.endswith(suffix):
            raise PublicationRejected("publication_inconsistent")

    def _assert_owned_identity(
        self,
        publication: DatasetPublication,
        remote: _RemotePublication,
    ) -> None:
        if not remote.workspace or remote.datastore is None:
            raise PublicationRejected("publication_identity_unconfirmed")
        if remote.feature is None or remote.layer is None:
            raise PublicationRejected("publication_identity_unconfirmed")
        try:
            self._assert_recorded_identity(publication, remote)
        except PublicationRejected as exc:
            raise PublicationRejected("publication_identity_unconfirmed") from exc

    def _finish_unpublish(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
        remote: _RemotePublication,
    ) -> None:
        if publication.datastore_managed and publication.datastore_name and remote.datastore:
            shared = self._repository.count_datastore(
                publication.geoserver_id,
                publication.workspace_name,
                publication.datastore_name,
            )
            if shared <= 1:
                try:
                    remaining = self._client.list_feature_types(
                        base_url,
                        username,
                        password,
                        publication.workspace_name,
                        publication.datastore_name,
                    )
                except (
                    GeoserverAuthFailed,
                    GeoserverRedirect,
                    GeoserverTimeout,
                    GeoserverUnavailable,
                    GeoserverUnexpected,
                ) as exc:
                    publication.last_error_code = _UNPUBLISH_PENDING
                    publication.is_active = False
                    publication.last_checked_at = datetime.now(UTC)
                    self._repository.save(publication)
                    raise self._remote_error(exc) from exc
                if not remaining:
                    try:
                        self._client.delete_datastore(
                            base_url,
                            username,
                            password,
                            publication.workspace_name,
                            publication.datastore_name,
                        )
                    except (
                        GeoserverAuthFailed,
                        GeoserverRedirect,
                        GeoserverTimeout,
                        GeoserverUnavailable,
                        GeoserverUnexpected,
                    ) as exc:
                        publication.last_error_code = _UNPUBLISH_PENDING
                        publication.is_active = False
                        publication.last_checked_at = datetime.now(UTC)
                        self._repository.save(publication)
                        raise self._remote_error(exc) from exc
        try:
            self._repository.delete(publication)
        except Exception:
            publication.last_error_code = _UNPUBLISH_PENDING
            publication.is_active = False
            publication.last_checked_at = datetime.now(UTC)
            with contextlib.suppress(Exception):
                self._repository.save(publication)
            raise PublicationRejected("unpublish_incomplete") from None

    def _compensate(
        self,
        publication: DatasetPublication,
        base_url: str,
        username: str,
        password: str,
        *,
        created_store: bool,
        created_layer: bool,
    ) -> bool:
        compensated = True
        if created_layer and publication.datastore_name and publication.feature_type_name:
            try:
                self._client.delete_feature_type(
                    base_url,
                    username,
                    password,
                    publication.workspace_name,
                    publication.datastore_name,
                    publication.feature_type_name,
                )
            except (
                GeoserverAuthFailed,
                GeoserverRedirect,
                GeoserverTimeout,
                GeoserverUnavailable,
                GeoserverUnexpected,
            ):
                compensated = False
        if created_store and publication.datastore_name:
            try:
                remaining = self._client.list_feature_types(
                    base_url,
                    username,
                    password,
                    publication.workspace_name,
                    publication.datastore_name,
                )
                if not remaining:
                    self._client.delete_datastore(
                        base_url,
                        username,
                        password,
                        publication.workspace_name,
                        publication.datastore_name,
                    )
            except (
                GeoserverAuthFailed,
                GeoserverRedirect,
                GeoserverTimeout,
                GeoserverUnavailable,
                GeoserverUnexpected,
            ):
                compensated = False
        return compensated

    def _require_workspace(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
    ) -> None:
        try:
            exists = self._client.workspace_exists(base_url, username, password, workspace)
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        if not exists:
            raise PublicationRejected("workspace_not_found")

    def _active_instance(self, instance_id: int):
        instance = self._repository.get_instance(instance_id)
        if instance is None:
            raise PublicationRejected("geoserver_not_found")
        unavailable = instance.availability_status != AvailabilityStatus.AVAILABLE.value
        if not instance.is_active or unavailable:
            raise PublicationRejected("geoserver_unavailable")
        return instance

    def _geoserver_auth(self, instance: object) -> tuple[str, str, str]:
        if not instance.username or not instance.credential_reference:
            raise PublicationRejected("credential_unavailable")
        return (
            self._authorized_geoserver(instance.base_url),
            instance.username,
            self._resolve(instance.credential_reference),
        )

    def _authorized_geoserver(self, base_url: str) -> str:
        try:
            return normalize_base_url(base_url, self._geoserver_policy)
        except DestinationNotAllowed as exc:
            raise PublicationRejected("destination_not_allowed") from exc

    def _datastore_host(self, host: str, port: int) -> str:
        try:
            return self._source_policy.authorize(host, port)
        except DestinationNotAllowed as exc:
            raise PublicationRejected("destination_not_allowed") from exc

    def _validated_layer(
        self,
        dataset: object,
        instance_id: int,
        workspace_name: str,
        datastore_name: str,
        layer_name: str,
    ) -> LayerInspection:
        instance = self._active_instance(instance_id)
        workspace = self._existing_name(workspace_name)
        datastore = self._existing_name(datastore_name)
        layer = self._existing_name(layer_name)
        geometry = self._inspect(dataset)
        base_url, username, password = self._geoserver_auth(instance)
        self._require_workspace(base_url, username, password, workspace)
        try:
            store = self._client.get_datastore(base_url, username, password, workspace, datastore)
            feature = self._client.get_feature_type(
                base_url,
                username,
                password,
                workspace,
                datastore,
                layer,
            )
        except (
            GeoserverAuthFailed,
            GeoserverRedirect,
            GeoserverTimeout,
            GeoserverUnavailable,
            GeoserverUnexpected,
        ) as exc:
            raise self._remote_error(exc) from exc
        if store is None or feature is None:
            raise PublicationRejected("layer_missing")
        dbtype = (store.get("dbtype") or "").casefold()
        if dbtype != "postgis":
            raise PublicationRejected("layer_not_postgis")
        database = store.get("database") or ""
        schema = store.get("schema") or ""
        resource = dataset.resource
        source = resource.source
        native = feature.get("nativeName") or ""
        if schema == "" or native == "":
            raise PublicationRejected("layer_origin_mismatch")
        if len(native) > 64 or len(schema) > 64:
            raise PublicationRejected("layer_origin_mismatch")
        if (
            database != source.database_name
            or schema != resource.schema_name
            or native != resource.object_name
        ):
            raise PublicationRejected("layer_origin_mismatch")
        srid = _srs_code(feature.get("srs") or "")
        if srid is None or srid != geometry.srid:
            raise PublicationRejected("srid_mismatch")
        owner = self._repository.find_layer(instance.id, workspace, layer)
        if owner is not None and owner.dataset_id != dataset.id:
            raise PublicationRejected("layer_conflict")
        return LayerInspection(
            workspace_name=workspace,
            datastore_name=datastore,
            layer_name=layer,
            native_name=native,
            srid=srid,
            database_name=database,
            schema_name=schema,
            dbtype="postgis",
            host=store.get("host") or None,
            port=_store_port(store.get("port") or ""),
            username=store.get("user") or None,
        )

    def _name(self, value: str) -> str:
        try:
            return remote_name(value)
        except PublicationNameRejected as exc:
            raise PublicationRejected("publication_name_invalid") from exc

    def _existing_name(self, value: str) -> str:
        try:
            return existing_name(value)
        except PublicationNameRejected as exc:
            raise PublicationRejected("publication_name_invalid") from exc

    def _listed_name(self, value: str) -> str | None:
        try:
            return existing_name(value)
        except PublicationNameRejected:
            return None

    def _store_password(self, password: str, previous: str | None) -> str:
        try:
            self._secrets.ensure_writable()
            if previous is None:
                return self._secrets.put(password)
            return self._secrets.replace(previous, password)
        except MasterKeyUnavailable as exc:
            raise PublicationRejected("master_key_unavailable") from exc

    def _resolve(self, reference: str | None) -> str:
        try:
            return self._secrets.resolve(reference)
        except MasterKeyInvalid as exc:
            raise PublicationRejected("master_key_invalid") from exc
        except MasterKeyUnavailable as exc:
            raise PublicationRejected("master_key_unavailable") from exc
        except CredentialUnavailable as exc:
            raise PublicationRejected("credential_unavailable") from exc

    def _remote_error(self, exc: Exception) -> PublicationRejected:
        if isinstance(exc, GeoserverAuthFailed):
            return PublicationRejected("authentication_failed")
        if isinstance(exc, GeoserverRedirect):
            return PublicationRejected("redirect_not_allowed")
        if isinstance(exc, GeoserverTimeout):
            return PublicationRejected("geoserver_timeout")
        if isinstance(exc, GeoserverUnavailable):
            return PublicationRejected("geoserver_unavailable")
        return PublicationRejected("geoserver_unexpected")


class _RemotePublication:
    """Remote objects read before a verification or an unpublish."""

    def __init__(
        self,
        workspace: bool,
        datastore: dict[str, str] | None,
        feature: dict[str, str] | None,
        layer: dict[str, str] | None,
    ) -> None:
        self.workspace = workspace
        self.datastore = datastore
        self.feature = feature
        self.layer = layer


def _service_item(items: list[OgcServiceResponse], service: str) -> OgcServiceResponse:
    for item in items:
        if item.service == service:
            return item
    return OgcServiceResponse(service=service, status="UNEXPECTED")


def _store_port(value: str) -> int | None:
    if value.isdigit():
        port = int(value)
        return port if 1 <= port <= 65535 else None
    return None


def _srs_code(value: str) -> int | None:
    text = value.strip()
    if text.upper().startswith("EPSG:"):
        text = text.split(":", 1)[1]
    if text.isdigit():
        code = int(text)
        return code if code > 0 else None
    return None


def _datastore_matches(current: dict[str, str], expected: dict[str, str]) -> bool:
    for key, value in expected.items():
        found = current.get(key)
        if found is None or found != value:
            return False
    return True
