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
from ide.modules.publications.repository import PublicationRepository
from ide.modules.publications.schemas import (
    LayerInspection,
    LayerSummary,
    PublicationCreate,
    PublicationLink,
    PublicationServices,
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


class PublicationService:
    """Validate, publish, and verify one dataset layer."""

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

    def get(self, publication_id: int) -> DatasetPublication:
        publication = self._repository.get(publication_id)
        if publication is None:
            raise PublicationRejected("publication_not_found")
        return publication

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
            self._confirm_layer(publication, base_url, username, password)
        except PublicationRejected as exc:
            publication.last_checked_at = datetime.now(UTC)
            publication.last_error_code = exc.code
            if publication.validation_status != ValidationStatus.VALID.value:
                publication.validation_status = ValidationStatus.ERROR.value
            self._repository.save(publication)
            raise
        now = datetime.now(UTC)
        publication.validation_status = ValidationStatus.VALID.value
        publication.last_checked_at = now
        publication.last_verified_at = now
        publication.last_error_code = None
        return self._repository.save(publication)

    def services(self, publication_id: int) -> PublicationServices:
        publication = self.get(publication_id)
        if publication.validation_status != ValidationStatus.VALID.value:
            raise PublicationRejected("publication_not_ready")
        instance = self._repository.get_instance(publication.geoserver_id)
        if instance is None:
            raise PublicationRejected("geoserver_not_found")
        base_url = self._authorized_geoserver(instance.base_url)
        qualified = f"{publication.workspace_name}:{publication.layer_name}"
        wms = f"{base_url}/{publication.workspace_name}/wms?service=WMS&request=GetCapabilities"
        wfs = f"{base_url}/{publication.workspace_name}/wfs?service=WFS&request=GetCapabilities"
        try:
            wms_ok = self._client.service_lists_layer(
                base_url,
                publication.workspace_name,
                publication.layer_name,
                "WMS",
            )
            wfs_ok = self._client.service_lists_layer(
                base_url,
                publication.workspace_name,
                publication.layer_name,
                "WFS",
            )
        except (GeoserverTimeout, GeoserverUnavailable, GeoserverRedirect, GeoserverUnexpected):
            wms_ok = False
            wfs_ok = False
        return PublicationServices(
            qualified_name=qualified,
            wms_url=wms,
            wfs_url=wfs,
            wms_available=wms_ok,
            wfs_available=wfs_ok,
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
        if not publication.datastore_name or not publication.feature_type_name:
            raise PublicationRejected("publication_not_ready")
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
        if current is None:
            raise PublicationRejected("layer_missing")
        if current.get("srs"):
            code = _srs_code(current["srs"])
            if code != publication.native_srid:
                raise PublicationRejected("srid_invalid")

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
