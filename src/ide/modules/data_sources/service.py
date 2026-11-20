"""Use cases for registered external PostgreSQL connections."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy.exc import IntegrityError

from ide.modules.data_resources.policy import IDENTIFIER, schema_is_reserved
from ide.modules.data_sources.connectivity import (
    ConnectivityFailed,
    ConnectivityReport,
    PostgresConnectivity,
)
from ide.modules.data_sources.destinations import (
    DestinationNotAllowed,
    DestinationPolicy,
    same_database_server,
)
from ide.modules.data_sources.models import DataSource, DataSourceSchema
from ide.modules.data_sources.privileges import PrivilegeRejected
from ide.modules.data_sources.repository import DataSourceRepository
from ide.modules.data_sources.schemas import (
    DataSourceCreate,
    DataSourceUpdate,
    normalized_reference,
)
from ide.modules.data_sources.secrets import (
    CompositeSecretStore,
    CredentialUnavailable,
    EnvSecretResolver,
    MasterKeyInvalid,
    MasterKeyUnavailable,
)

_CONNECTION_FIELDS = frozenset(
    {"host", "port", "database_name", "username", "credential_reference"}
)


class DataSourceRejected(Exception):
    """A use case refused the operation. The router maps ``code`` to HTTP."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class InternalCatalog:
    """Identity of the IDE database and the role that administers its catalog."""

    host: str
    port: int
    database_name: str
    role_name: str | None = None

    @classmethod
    def from_url(cls, database_url: str) -> InternalCatalog:
        parts = urlsplit(database_url)
        return cls(
            host=parts.hostname or "",
            port=parts.port or 5432,
            database_name=parts.path.rsplit("/", 1)[-1],
            role_name=parts.username or None,
        )

    def matches(self, host: str, port: int, database_name: str) -> bool:
        if database_name.casefold() != self.database_name.casefold():
            return False
        if port != self.port:
            return False
        return same_database_server(host, self.host)


class DataSourceService:
    """Register, inspect, verify, and remove external database connections."""

    def __init__(
        self,
        repository: DataSourceRepository,
        policy: DestinationPolicy,
        secrets: EnvSecretResolver | CompositeSecretStore,
        connectivity: PostgresConnectivity,
        catalog: InternalCatalog,
    ) -> None:
        self._repository = repository
        self._policy = policy
        self._secrets = secrets
        self._connectivity = connectivity
        self._catalog = catalog

    def list_sources(self, *, limit: int, offset: int) -> tuple[list[DataSource], int]:
        return self._repository.list_sources(limit=limit, offset=offset)

    def get(self, source_id: int) -> DataSource:
        return self._require(source_id)

    def create(self, data: DataSourceCreate) -> DataSource:
        database_name = data.database_name.strip()
        username = data.username.strip()
        host = self._destination(data.host, data.port)
        password = None if data.password is None else data.password.get_secret_value()
        reference = _reference(data.credential_reference)
        if password is not None:
            self._require_store()
        if self._catalog.matches(host, data.port, database_name):
            if password is not None:
                self._prove_password(host, data.port, database_name, username, password)
            else:
                self._prove(host, data.port, database_name, username, reference)
        stored: str | None = None
        if password is not None:
            stored = self._secrets.put(password)
            reference = stored
        source = DataSource(
            name=data.name.strip(),
            host=host,
            port=data.port,
            database_name=database_name,
            username=username,
            credential_reference=reference,
            is_active=False,
        )
        try:
            return self._add(source)
        except DataSourceRejected:
            if stored is not None:
                self._secrets.delete(stored)
            raise

    def update(self, source_id: int, data: DataSourceUpdate) -> DataSource:
        source = self._require(source_id)
        previous = source.credential_reference
        changes = data.model_dump(exclude_unset=True)
        host = str(changes.get("host", source.host))
        port = int(changes.get("port", source.port))
        database_name = str(changes.get("database_name", source.database_name))
        if "host" in changes or "port" in changes or "database_name" in changes:
            host = self._destination(host, port)
            changes["host"] = host
        if "credential_reference" in changes:
            changes["credential_reference"] = _reference(changes["credential_reference"])
        for field in ("name", "database_name", "username"):
            if field in changes and isinstance(changes[field], str):
                changes[field] = changes[field].strip()
        database_name = str(changes.get("database_name", database_name))
        if _CONNECTION_FIELDS.intersection(changes) and self._catalog.matches(
            host, port, database_name
        ):
            self._prove(
                host,
                port,
                database_name,
                str(changes.get("username", source.username)),
                changes.get("credential_reference", source.credential_reference),
            )
        if _CONNECTION_FIELDS.intersection(changes) and source.is_active:
            source.is_active = False
        for field, value in changes.items():
            setattr(source, field, value)
        try:
            saved = self._repository.save(source)
        except IntegrityError as exc:
            raise DataSourceRejected("name_conflict") from exc
        self._drop_replaced_secret(previous, saved.credential_reference)
        return saved

    def replace_credential(self, source_id: int, password: str) -> DataSource:
        source = self._require(source_id)
        self._destination(source.host, source.port)
        self._require_store()
        if self._catalog.matches(source.host, source.port, source.database_name):
            self._prove_password(
                source.host,
                source.port,
                source.database_name,
                source.username,
                password,
            )
        previous = source.credential_reference
        stored = self._secrets.put(password)
        source.credential_reference = stored
        source.is_active = False
        try:
            saved = self._repository.save(source)
        except Exception:
            self._secrets.delete(stored)
            raise
        self._drop_replaced_secret(previous, saved.credential_reference)
        return saved

    def list_source_schemas(self, source_id: int) -> list[DataSourceSchema]:
        self._require(source_id)
        return self._repository.list_schemas(source_id)

    def set_schema(
        self,
        source_id: int,
        schema_name: str,
        *,
        is_enabled: bool,
    ) -> DataSourceSchema:
        self._require(source_id)
        if IDENTIFIER.fullmatch(schema_name) is None or schema_is_reserved(schema_name):
            raise DataSourceRejected("schema_not_allowed")
        return self._repository.upsert_schema(
            source_id,
            schema_name,
            is_enabled=is_enabled,
        )

    def delete_schema(self, source_id: int, schema_name: str) -> None:
        self._require(source_id)
        if not self._repository.delete_schema(source_id, schema_name):
            raise DataSourceRejected("schema_not_found")

    def verify(self, source_id: int) -> ConnectivityReport:
        source = self._require(source_id)
        self._destination(source.host, source.port)
        return self._check(source, deactivate=True)

    def set_active(self, source_id: int, *, is_active: bool) -> DataSource:
        source = self._require(source_id)
        if is_active:
            self._destination(source.host, source.port)
            self._check(source, deactivate=True)
        source.is_active = is_active
        return self._repository.save(source)

    def delete(self, source_id: int) -> None:
        source = self._require(source_id)
        if self._repository.count_resources(source_id) > 0:
            raise DataSourceRejected("source_in_use")
        reference = source.credential_reference
        try:
            self._repository.delete(source)
        except IntegrityError as exc:
            raise DataSourceRejected("source_in_use") from exc
        self._secrets.delete(reference)

    def _destination(self, host: str, port: int) -> str:
        try:
            return self._policy.authorize(host, port)
        except DestinationNotAllowed as exc:
            raise DataSourceRejected("destination_not_allowed") from exc

    def _prove(
        self,
        host: str,
        port: int,
        database_name: str,
        username: str,
        credential_reference: str | None,
    ) -> None:
        source = DataSource(
            name="privilege-check",
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            credential_reference=credential_reference,
            is_active=False,
        )
        self._check(source, deactivate=False)

    def _prove_password(
        self,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
    ) -> None:
        source = DataSource(
            name="privilege-check",
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            credential_reference=None,
            is_active=False,
        )
        self._check_password(source, password, deactivate=False)

    def _check(self, source: DataSource, *, deactivate: bool) -> ConnectivityReport:
        try:
            password = self._secrets.resolve(source.credential_reference)
        except MasterKeyInvalid as exc:
            raise DataSourceRejected("master_key_invalid") from exc
        except MasterKeyUnavailable as exc:
            raise DataSourceRejected("master_key_unavailable") from exc
        except CredentialUnavailable as exc:
            raise DataSourceRejected("credential_unavailable") from exc
        return self._check_password(source, password, deactivate=deactivate)

    def _check_password(
        self,
        source: DataSource,
        password: str,
        *,
        deactivate: bool,
    ) -> ConnectivityReport:
        try:
            return self._connectivity.check(
                host=source.host,
                port=source.port,
                database_name=source.database_name,
                username=source.username,
                password=password,
                catalog_role=self._catalog.role_name,
            )
        except PrivilegeRejected as exc:
            if deactivate and source.is_active:
                source.is_active = False
                self._repository.save(source)
            raise DataSourceRejected("catalog_role_forbidden") from exc
        except ConnectivityFailed as exc:
            raise DataSourceRejected("connectivity_failed") from exc

    def _require_store(self) -> None:
        try:
            self._secrets.ensure_writable()
        except MasterKeyUnavailable as exc:
            raise DataSourceRejected("master_key_unavailable") from exc

    def _drop_replaced_secret(self, previous: str | None, current: str | None) -> None:
        if previous and previous.startswith("local:") and previous != current:
            self._secrets.delete(previous)

    def _add(self, source: DataSource) -> DataSource:
        try:
            return self._repository.add(source)
        except IntegrityError as exc:
            raise DataSourceRejected("name_conflict") from exc

    def _require(self, source_id: int) -> DataSource:
        source = self._repository.get(source_id)
        if source is None:
            raise DataSourceRejected("not_found")
        return source


def _reference(value: object) -> str | None:
    if value is None:
        return None
    try:
        return normalized_reference(str(value))
    except ValueError as exc:
        raise DataSourceRejected("credential_unavailable") from exc
