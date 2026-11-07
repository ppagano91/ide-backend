"""Use cases for registered external PostgreSQL connections."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy.exc import IntegrityError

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
from ide.modules.data_sources.models import DataSource
from ide.modules.data_sources.repository import DataSourceRepository
from ide.modules.data_sources.schemas import (
    DataSourceCreate,
    DataSourceUpdate,
    normalized_reference,
)
from ide.modules.data_sources.secrets import CredentialUnavailable, EnvSecretResolver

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
    """Identity of the IDE database, which cannot be registered as a source."""

    host: str
    port: int
    database_name: str

    @classmethod
    def from_url(cls, database_url: str) -> InternalCatalog:
        parts = urlsplit(database_url)
        return cls(
            host=parts.hostname or "",
            port=parts.port or 5432,
            database_name=parts.path.rsplit("/", 1)[-1],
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
        secrets: EnvSecretResolver,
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
        host = self._authorize(data.host, data.port, data.database_name)
        source = DataSource(
            name=data.name.strip(),
            host=host,
            port=data.port,
            database_name=data.database_name.strip(),
            username=data.username.strip(),
            credential_reference=_reference(data.credential_reference),
            is_active=False,
        )
        return self._add(source)

    def update(self, source_id: int, data: DataSourceUpdate) -> DataSource:
        source = self._require(source_id)
        changes = data.model_dump(exclude_unset=True)
        host = str(changes.get("host", source.host))
        port = int(changes.get("port", source.port))
        database_name = str(changes.get("database_name", source.database_name))
        if "host" in changes or "port" in changes or "database_name" in changes:
            host = self._authorize(host, port, database_name)
            changes["host"] = host
        if "credential_reference" in changes:
            changes["credential_reference"] = _reference(changes["credential_reference"])
        for field in ("name", "database_name", "username"):
            if field in changes and isinstance(changes[field], str):
                changes[field] = changes[field].strip()
        if _CONNECTION_FIELDS.intersection(changes) and source.is_active:
            source.is_active = False
        for field, value in changes.items():
            setattr(source, field, value)
        try:
            return self._repository.save(source)
        except IntegrityError as exc:
            raise DataSourceRejected("name_conflict") from exc

    def verify(self, source_id: int) -> ConnectivityReport:
        source = self._require(source_id)
        self._authorize(source.host, source.port, source.database_name)
        return self._check(source)

    def set_active(self, source_id: int, *, is_active: bool) -> DataSource:
        source = self._require(source_id)
        if is_active:
            self._authorize(source.host, source.port, source.database_name)
            self._check(source)
        source.is_active = is_active
        return self._repository.save(source)

    def delete(self, source_id: int) -> None:
        source = self._require(source_id)
        if self._repository.count_resources(source_id) > 0:
            raise DataSourceRejected("source_in_use")
        try:
            self._repository.delete(source)
        except IntegrityError as exc:
            raise DataSourceRejected("source_in_use") from exc

    def _authorize(self, host: str, port: int, database_name: str) -> str:
        try:
            canonical = self._policy.authorize(host, port)
        except DestinationNotAllowed as exc:
            raise DataSourceRejected("destination_not_allowed") from exc
        if self._catalog.matches(canonical, port, database_name):
            raise DataSourceRejected("internal_catalog_forbidden")
        return canonical

    def _check(self, source: DataSource) -> ConnectivityReport:
        try:
            password = self._secrets.resolve(source.credential_reference)
        except CredentialUnavailable as exc:
            raise DataSourceRejected("credential_unavailable") from exc
        try:
            return self._connectivity.check(
                host=source.host,
                port=source.port,
                database_name=source.database_name,
                username=source.username,
                password=password,
            )
        except ConnectivityFailed as exc:
            raise DataSourceRejected("connectivity_failed") from exc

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
