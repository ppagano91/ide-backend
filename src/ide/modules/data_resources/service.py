"""Use cases for discovering and registering external relations."""

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from ide.modules.data_resources.introspection import (
    ConnectivityFailed,
    DiscoveredRelation,
    PostgresIntrospector,
    PrivilegeRejected,
    RelationDetail,
)
from ide.modules.data_resources.models import DataResource
from ide.modules.data_resources.policy import IDENTIFIER, schema_is_reserved
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import DataResourceCreate
from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy
from ide.modules.data_sources.models import DataSource
from ide.modules.data_sources.secrets import (
    CompositeSecretStore,
    CredentialUnavailable,
    EnvSecretResolver,
    MasterKeyInvalid,
    MasterKeyUnavailable,
)
from ide.modules.data_sources.service import InternalCatalog
from ide.modules.states import ValidationStatus


class DataResourceRejected(Exception):
    """A use case refused the operation. The router maps ``code`` to HTTP."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DataResourceService:
    """Discover external relations and register them without changing them."""

    def __init__(
        self,
        repository: DataResourceRepository,
        policy: DestinationPolicy,
        secrets: EnvSecretResolver | CompositeSecretStore,
        introspector: PostgresIntrospector,
        catalog: InternalCatalog,
    ) -> None:
        self._repository = repository
        self._policy = policy
        self._secrets = secrets
        self._introspector = introspector
        self._catalog = catalog

    def list_registered(
        self,
        *,
        source_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DataResource], int]:
        return self._repository.list_resources(source_id=source_id, limit=limit, offset=offset)

    def get_registered(self, resource_id: int) -> DataResource:
        return self._require_resource(resource_id)

    def list_schemas(
        self,
        source_id: int,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[str], int]:
        source = self._active_source(source_id)
        allowed = self._enabled(source.id)
        if not allowed:
            return [], 0
        password = self._password(source)
        return self._discover(
            source,
            lambda: self._introspector.list_schemas(
                **self._target(source, password),
                allowed_schemas=allowed,
                limit=limit,
                offset=offset,
            ),
        )

    def list_discovered(
        self,
        source_id: int,
        *,
        schema_name: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DiscoveredRelation], int]:
        source = self._active_source(source_id)
        allowed = self._enabled(source.id)
        if schema_name is not None:
            self._schema(source.id, schema_name, allowed)
        if not allowed:
            return [], 0
        password = self._password(source)
        return self._discover(
            source,
            lambda: self._introspector.list_relations(
                **self._target(source, password),
                allowed_schemas=allowed,
                schema_name=schema_name,
                limit=limit,
                offset=offset,
            ),
        )

    def describe(self, source_id: int, schema_name: str, object_name: str) -> RelationDetail:
        source = self._active_source(source_id)
        self._schema(source.id, schema_name, self._enabled(source.id))
        detail = self._lookup(source, schema_name, object_name)
        if detail is None:
            raise DataResourceRejected("object_not_found")
        return detail

    def register(self, data: DataResourceCreate) -> DataResource:
        source = self._active_source(data.source_id)
        self._schema(source.id, data.schema_name, self._enabled(source.id))
        if (
            self._repository.find_identity(source.id, data.schema_name, data.object_name)
            is not None
        ):
            raise DataResourceRejected("resource_conflict")
        detail = self._lookup(source, data.schema_name, data.object_name)
        if detail is None:
            raise DataResourceRejected("object_not_found")
        now = _now()
        resource = DataResource(
            source_id=source.id,
            schema_name=detail.schema_name,
            object_name=detail.object_name,
            object_type=detail.object_type,
            is_active=False,
            validation_status=ValidationStatus.VALID.value,
            last_checked_at=now,
            last_verified_at=now,
        )
        try:
            return self._repository.add(resource)
        except IntegrityError as exc:
            raise DataResourceRejected("resource_conflict") from exc

    def verify(self, resource_id: int) -> tuple[DataResource, str]:
        resource = self._require_resource(resource_id)
        source = self._active_source(resource.source_id)
        self._schema(source.id, resource.schema_name, self._enabled(source.id))
        try:
            detail = self._lookup(source, resource.schema_name, resource.object_name)
        except DataResourceRejected as exc:
            if exc.code == "connectivity_failed":
                resource.last_checked_at = _now()
                return self._repository.save(resource), "unavailable"
            if exc.code == "discovery_forbidden":
                resource.last_checked_at = _now()
                self._repository.save(resource)
            raise
        now = _now()
        resource.last_checked_at = now
        resource.last_verified_at = now
        if detail is None:
            resource.validation_status = ValidationStatus.NOT_FOUND.value
            return self._repository.save(resource), "not_found"
        if detail.object_type != resource.object_type:
            resource.validation_status = ValidationStatus.ERROR.value
            return self._repository.save(resource), "incompatible"
        resource.validation_status = ValidationStatus.VALID.value
        return self._repository.save(resource), "valid"

    def _lookup(
        self, source: DataSource, schema_name: str, object_name: str
    ) -> RelationDetail | None:
        password = self._password(source)
        return self._discover(
            source,
            lambda: self._introspector.describe(
                **self._target(source, password),
                schema_name=schema_name,
                object_name=object_name,
            ),
        )

    def _active_source(self, source_id: int) -> DataSource:
        source = self._repository.get_source(source_id)
        if source is None:
            raise DataResourceRejected("source_not_found")
        if not source.is_active:
            raise DataResourceRejected("source_inactive")
        try:
            canonical = self._policy.authorize(source.host, source.port)
        except DestinationNotAllowed as exc:
            raise DataResourceRejected("destination_not_allowed") from exc
        if canonical != source.host:
            raise DataResourceRejected("destination_not_allowed")
        return source

    def _enabled(self, source_id: int) -> tuple[str, ...]:
        return tuple(self._repository.enabled_schema_names(source_id))

    def _schema(self, source_id: int, name: str, allowed: tuple[str, ...]) -> None:
        del source_id
        if IDENTIFIER.fullmatch(name) is None or schema_is_reserved(name) or name not in allowed:
            raise DataResourceRejected("schema_not_allowed")

    def _password(self, source: DataSource) -> str:
        try:
            return self._secrets.resolve(source.credential_reference)
        except MasterKeyInvalid as exc:
            raise DataResourceRejected("master_key_invalid") from exc
        except MasterKeyUnavailable as exc:
            raise DataResourceRejected("master_key_unavailable") from exc
        except CredentialUnavailable as exc:
            raise DataResourceRejected("credential_unavailable") from exc

    def _target(self, source: DataSource, password: str) -> dict[str, object]:
        return {
            "host": source.host,
            "port": source.port,
            "database_name": source.database_name,
            "username": source.username,
            "password": password,
            "catalog_role": self._catalog.role_name,
        }

    def _discover[T](self, source: DataSource, action: Callable[[], T]) -> T:
        try:
            return action()
        except ConnectivityFailed as exc:
            raise DataResourceRejected("connectivity_failed") from exc
        except PrivilegeRejected as exc:
            self._deactivate(source)
            raise DataResourceRejected("discovery_forbidden") from exc

    def _deactivate(self, source: DataSource) -> None:
        if not source.is_active:
            return
        source.is_active = False
        self._repository.save_source(source)

    def _require_resource(self, resource_id: int) -> DataResource:
        resource = self._repository.get(resource_id)
        if resource is None:
            raise DataResourceRejected("not_found")
        return resource


def _now() -> datetime:
    return datetime.now(UTC)
