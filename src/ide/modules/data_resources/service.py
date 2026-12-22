"""Use cases for discovering and registering external relations."""

import logging
import re
from base64 import b64encode
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from json import JSONDecodeError, loads

from sqlalchemy.exc import IntegrityError

from ide.modules.data_resources.introspection import (
    ColumnFact,
    ConnectivityFailed,
    DiscoveredRelation,
    GeometryFact,
    KeyFact,
    PostgresIntrospector,
    PrivilegeRejected,
    RelationDetail,
    SpatialCatalogUnavailable,
)
from ide.modules.data_resources.models import DataResource, DataResourceColumn
from ide.modules.data_resources.policy import IDENTIFIER, schema_is_reserved
from ide.modules.data_resources.records import (
    GeometryReadFailed,
    RecordColumnPlan,
    RecordExecutionFailed,
    RecordFilterPlan,
    RecordRead,
    RecordReader,
    RecordTimeout,
)
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import (
    ColumnConfigPatch,
    ColumnConfigUpdate,
    DataResourceCreate,
    RecordFilter,
)
from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy
from ide.modules.data_sources.models import DataSource
from ide.modules.data_sources.secrets import (
    CredentialUnavailable,
    MasterKeyInvalid,
    MasterKeyUnavailable,
    SecretStore,
)
from ide.modules.data_sources.service import InternalCatalog
from ide.modules.states import ValidationStatus

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PresentedColumn:
    """One live column joined with its optional presentation row."""

    fact: ColumnFact
    geometry: GeometryFact | None
    in_primary_key: bool
    in_foreign_key: bool
    display_names: dict[str, str] | None
    display_order: int | None
    is_visible: bool
    is_editable: bool
    is_required: bool | None
    is_primary_geometry: bool
    structurally_editable: bool
    configured: bool


@dataclass(frozen=True, slots=True)
class ColumnListing:
    """Physical columns of a registered resource and the stored display SRID."""

    resource: DataResource
    object_type: str
    columns: tuple[PresentedColumn, ...]


@dataclass(frozen=True, slots=True)
class QueryableResource:
    """Catalog fields a reader needs to choose a resource."""

    id: int
    schema_name: str
    object_name: str
    object_type: str
    source_name: str
    is_active: bool
    available: bool


class DataResourceRejected(Exception):
    """A use case refused the operation. The router maps ``code`` to HTTP."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ListedColumn:
    """One visible column in presentation order."""

    name: str
    ordinal: int
    display_order: int | None
    display_names: dict[str, str] | None
    is_primary_geometry: bool
    geometry_srid: int | None


@dataclass(frozen=True, slots=True)
class ListedRecord:
    """One external row. Values follow the column list."""

    values: tuple[tuple[str, object], ...]


@dataclass(frozen=True, slots=True)
class RecordListing:
    """A page read from the external relation."""

    columns: tuple[ListedColumn, ...]
    items: tuple[ListedRecord, ...]
    limit: int
    offset: int
    total: int
    pagination_stable: bool


_CASTABLE = re.compile(r"^[a-z0-9_ ]+(?:\([0-9]+(?:,[0-9]+)?\))?(?:\[\])?$")
_MAX_FILTERS = 20
_MAX_GEOJSON_CHARS = 1_000_000


class DataResourceService:
    """Discover external relations and register them without changing them."""

    def __init__(
        self,
        repository: DataResourceRepository,
        policy: DestinationPolicy,
        secrets: SecretStore,
        introspector: PostgresIntrospector,
        catalog: InternalCatalog,
        records: RecordReader,
    ) -> None:
        self._repository = repository
        self._policy = policy
        self._secrets = secrets
        self._introspector = introspector
        self._catalog = catalog
        self._records = records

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

    def list_queryable(
        self,
        *,
        source_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[QueryableResource], int]:
        rows, total = self._repository.list_resources(
            source_id=source_id,
            limit=limit,
            offset=offset,
        )
        return [self._queryable(row) for row in rows], total

    def get_queryable(self, resource_id: int) -> QueryableResource:
        return self._queryable(self._require_resource(resource_id))

    def _queryable(self, resource: DataResource) -> QueryableResource:
        source = self._repository.get_source(resource.source_id)
        enabled = set(self._repository.enabled_schema_names(resource.source_id))
        available = (
            resource.is_active
            and source is not None
            and source.is_active
            and resource.schema_name in enabled
        )
        return QueryableResource(
            id=resource.id,
            schema_name=resource.schema_name,
            object_name=resource.object_name,
            object_type=resource.object_type,
            source_name="" if source is None else source.name,
            is_active=resource.is_active,
            available=available,
        )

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

    def list_columns(self, resource_id: int) -> ColumnListing:
        resource, detail = self._structure(resource_id)
        stored = {row.column_name: row for row in self._repository.list_columns(resource.id)}
        return ColumnListing(
            resource=resource,
            object_type=detail.object_type,
            columns=tuple(_present(detail, fact, stored.get(fact.name)) for fact in detail.columns),
        )

    def configure_column(
        self,
        resource_id: int,
        column_name: str,
        data: ColumnConfigUpdate,
    ) -> PresentedColumn:
        resource, detail = self._structure(resource_id)
        return self._save_column(resource, detail, column_name, data)

    def patch_column(
        self,
        resource_id: int,
        column_name: str,
        data: ColumnConfigPatch,
    ) -> PresentedColumn:
        resource, detail = self._structure(resource_id)
        if _column_fact(detail, column_name) is None:
            raise DataResourceRejected("column_not_found")
        stored = self._repository.get_column(resource.id, column_name)
        try:
            replacement = _patched_config(stored, data)
        except ValueError as exc:
            raise DataResourceRejected("display_names_invalid") from exc
        return self._save_column(resource, detail, column_name, replacement)

    def set_resource_active(self, resource_id: int, *, is_active: bool) -> DataResource:
        resource = self._require_resource(resource_id)
        if not is_active:
            self._reject_exposed_resource(resource.id)
            resource.is_active = False
            return self._repository.save(resource)
        resource, outcome = self.verify(resource_id)
        if outcome != "valid":
            exposed = self._repository.has_publication_for_resource(resource.id)
            if outcome in {"not_found", "incompatible"} and resource.is_active and not exposed:
                resource.is_active = False
                self._repository.save(resource)
            if outcome == "unavailable":
                raise DataResourceRejected("connectivity_failed")
            if outcome == "not_found":
                raise DataResourceRejected("object_not_found")
            raise DataResourceRejected("resource_not_valid")
        resource.is_active = True
        return self._repository.save(resource)

    def list_records(
        self,
        resource_id: int,
        *,
        limit: int,
        offset: int,
        sort_by: str | None,
        sort_order: str,
        filters: tuple[RecordFilter, ...],
    ) -> RecordListing:
        if len(filters) > _MAX_FILTERS:
            raise DataResourceRejected("filter_not_allowed")
        resource = self._require_resource(resource_id)
        if not resource.is_active:
            raise DataResourceRejected("resource_inactive")
        source = self._active_source(resource.source_id)
        self._schema(source.id, resource.schema_name, self._enabled(source.id))
        detail = self._lookup(source, resource.schema_name, resource.object_name)
        if detail is None:
            raise DataResourceRejected("object_not_found")
        if detail.object_type != resource.object_type:
            raise DataResourceRejected("resource_not_valid")
        stored = {row.column_name: row for row in self._repository.list_columns(resource.id)}
        presented = tuple(_present(detail, fact, stored.get(fact.name)) for fact in detail.columns)
        visible = tuple(
            sorted(
                (column for column in presented if column.is_visible),
                key=lambda column: (
                    column.display_order is None,
                    column.display_order or 0,
                    column.fact.ordinal,
                ),
            )
        )
        stable = _stable_columns(presented, detail)
        order = _record_order(presented, stable, sort_by, sort_order)
        planned_filters = tuple(_record_filter(presented, item) for item in filters)
        columns = self._readable_geometries(
            source,
            tuple(_record_column(column, resource.display_srid) for column in visible),
        )
        query = RecordRead(
            schema_name=resource.schema_name,
            object_name=resource.object_name,
            columns=columns,
            filters=planned_filters,
            order=order,
            limit=limit,
            offset=offset,
        )
        try:
            fetched, total = self._read_page(source, query)
        except GeometryReadFailed as exc:
            raise DataResourceRejected("geometry_unavailable") from exc
        except RecordTimeout as exc:
            raise DataResourceRejected("query_timeout") from exc
        except RecordExecutionFailed as exc:
            raise DataResourceRejected("record_read_failed") from exc
        items = tuple(
            ListedRecord(
                values=tuple(
                    (column.name, _cell(column, row[index] if index < len(row) else None))
                    for index, column in enumerate(columns)
                )
            )
            for row in fetched
        )
        return RecordListing(
            columns=tuple(
                ListedColumn(
                    name=column.fact.name,
                    ordinal=column.fact.ordinal,
                    display_order=column.display_order,
                    display_names=column.display_names,
                    is_primary_geometry=column.is_primary_geometry,
                    geometry_srid=None if column.geometry is None else column.geometry.srid,
                )
                for column in visible
            ),
            items=items,
            limit=limit,
            offset=offset,
            total=total,
            pagination_stable=bool(stable),
        )

    def set_display_srid(self, resource_id: int, display_srid: int | None) -> DataResource:
        resource = self._require_resource(resource_id)
        source = self._active_source(resource.source_id)
        self._schema(source.id, resource.schema_name, self._enabled(source.id))
        if display_srid is not None:
            self._confirm_srid(source, display_srid)
        resource.display_srid = display_srid
        return self._repository.save(resource)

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

    def _readable_geometries(
        self,
        source: DataSource,
        columns: tuple[RecordColumnPlan, ...],
    ) -> tuple[RecordColumnPlan, ...]:
        """Keep stored coordinates when PostGIS cannot transform the source SRID."""
        required = {
            srid
            for column in columns
            if column.transform
            for srid in (column.source_srid, column.output_srid)
            if srid is not None
        }
        missing = self._missing_srids(source, required)
        if not missing:
            return columns
        logger.warning(
            "Geometry transform skipped because an SRID is absent from spatial_ref_sys srids=%s",
            ",".join(str(srid) for srid in sorted(missing)),
        )
        adjusted: list[RecordColumnPlan] = []
        for column in columns:
            blocked = column.transform and (
                column.source_srid in missing or column.output_srid in missing
            )
            if blocked:
                adjusted.append(
                    RecordColumnPlan(
                        column.name,
                        column.kind,
                        column.source_srid,
                        column.source_srid,
                        False,
                    )
                )
            else:
                adjusted.append(column)
        return tuple(adjusted)

    def _missing_srids(self, source: DataSource, srids: set[int]) -> set[int]:
        if not srids:
            return set()
        password = self._password(source)
        target = self._target(source, password)
        missing: set[int] = set()
        for srid in srids:

            def lookup(srid: int = srid) -> bool:
                return self._introspector.spatial_reference_exists(**target, srid=srid)

            try:
                available = self._discover(source, lookup)
            except SpatialCatalogUnavailable:
                available = False
            if not available:
                missing.add(srid)
        return missing

    def _read_page(
        self,
        source: DataSource,
        query: RecordRead,
    ) -> tuple[list[tuple[object, ...]], int]:
        password = self._password(source)
        return self._discover(
            source,
            lambda: self._records.read(**self._target(source, password), query=query),
        )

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
        if self._repository.has_publication_for_source(source.id):
            return
        source.is_active = False
        self._repository.save_source(source)

    def _reject_exposed_resource(self, resource_id: int) -> None:
        if self._repository.has_publication_for_resource(resource_id):
            raise DataResourceRejected("publication_exposed")

    def _save_column(
        self,
        resource: DataResource,
        detail: RelationDetail,
        column_name: str,
        data: ColumnConfigUpdate,
    ) -> PresentedColumn:
        fact = _column_fact(detail, column_name)
        if fact is None:
            raise DataResourceRejected("column_not_found")
        geometry = _geometry(detail, column_name)
        if data.is_primary_geometry and geometry is None:
            raise DataResourceRejected("geometry_not_spatial")
        if data.is_editable and not _structurally_editable(detail.object_type, fact):
            raise DataResourceRejected("column_not_editable")
        if data.is_primary_geometry:
            current = self._repository.primary_geometry(resource.id)
            if current is not None and current.column_name != column_name:
                raise DataResourceRejected("primary_geometry_conflict")
        row = self._repository.get_column(resource.id, column_name)
        created = row is None
        if row is None:
            row = DataResourceColumn(resource_id=resource.id, column_name=column_name)
        _apply_config(row, data)
        try:
            saved = (
                self._repository.add_column(row) if created else self._repository.save_column(row)
            )
        except IntegrityError as exc:
            raise DataResourceRejected("primary_geometry_conflict") from exc
        return _present(detail, fact, saved)

    def _structure(self, resource_id: int) -> tuple[DataResource, RelationDetail]:
        resource = self._require_resource(resource_id)
        source = self._active_source(resource.source_id)
        self._schema(source.id, resource.schema_name, self._enabled(source.id))
        detail = self._lookup(source, resource.schema_name, resource.object_name)
        if detail is None:
            raise DataResourceRejected("object_not_found")
        return resource, detail

    def _confirm_srid(self, source: DataSource, srid: int) -> None:
        password = self._password(source)

        def lookup() -> bool:
            return self._introspector.spatial_reference_exists(
                **self._target(source, password),
                srid=srid,
            )

        try:
            available = self._discover(source, lookup)
        except SpatialCatalogUnavailable as exc:
            raise DataResourceRejected("srid_unavailable") from exc
        if not available:
            raise DataResourceRejected("srid_not_found")

    def _require_resource(self, resource_id: int) -> DataResource:
        resource = self._repository.get(resource_id)
        if resource is None:
            raise DataResourceRejected("not_found")
        return resource


def _now() -> datetime:
    return datetime.now(UTC)


def _stable_columns(
    presented: tuple[PresentedColumn, ...],
    detail: RelationDetail,
) -> tuple[str, ...]:
    """Return columns that order every row. Nullable unique keys need NULLS NOT DISTINCT."""
    keys: list[KeyFact] = []
    if detail.primary_key is not None and detail.primary_key.columns:
        keys.append(detail.primary_key)
    keys.extend(key for key in detail.unique_keys if key.columns)
    indexed = {column.fact.name: column for column in presented}
    for key in keys:
        primary = key is detail.primary_key
        names: list[str] = []
        for name in key.columns:
            column = indexed.get(name)
            if column is None or column.geometry is not None or not column.fact.orderable:
                names = []
                break
            if column.fact.nullable and not primary and not key.nulls_not_distinct:
                names = []
                break
            names.append(name)
        if names:
            return tuple(names)
    return ()


def _record_order(
    presented: tuple[PresentedColumn, ...],
    stable: tuple[str, ...],
    sort_by: str | None,
    sort_order: str,
) -> tuple[tuple[str, str], ...]:
    direction = "desc" if sort_order == "desc" else "asc"
    order: list[tuple[str, str]] = []
    if sort_by is not None:
        match = next((column for column in presented if column.fact.name == sort_by), None)
        if match is None:
            raise DataResourceRejected("column_not_found")
        if match.geometry is not None or not match.fact.orderable:
            raise DataResourceRejected("sort_not_allowed")
        order.append((sort_by, direction))
    elif not stable:
        raise DataResourceRejected("unstable_order")
    key_direction = direction if sort_by is None else "asc"
    for name in stable:
        if all(existing != name for existing, _direction in order):
            order.append((name, key_direction))
    return tuple(order)


def _record_filter(presented: tuple[PresentedColumn, ...], item: RecordFilter) -> RecordFilterPlan:
    match = next((column for column in presented if column.fact.name == item.column), None)
    if match is None:
        raise DataResourceRejected("column_not_found")
    if match.geometry is not None:
        raise DataResourceRejected("filter_not_allowed")
    if item.operator == "is_null":
        return RecordFilterPlan(item.column, item.operator, item.value, None)
    if item.operator == "contains":
        if not _textual(match.fact.data_type):
            raise DataResourceRejected("filter_not_allowed")
        return RecordFilterPlan(item.column, item.operator, item.value, None)
    if not match.fact.orderable or _CASTABLE.fullmatch(match.fact.data_type) is None:
        raise DataResourceRejected("filter_not_allowed")
    return RecordFilterPlan(item.column, item.operator, item.value, match.fact.data_type)


def _record_column(column: PresentedColumn, display_srid: int | None) -> RecordColumnPlan:
    if column.geometry is None:
        return RecordColumnPlan(column.fact.name, "value", None, None, False)
    source_srid = column.geometry.srid
    if source_srid is None or display_srid is None or display_srid == source_srid:
        return RecordColumnPlan(column.fact.name, "geojson", source_srid, source_srid, False)
    return RecordColumnPlan(column.fact.name, "geojson", source_srid, display_srid, True)


def _textual(data_type: str) -> bool:
    return data_type in {"text", "name", "citext"} or data_type.startswith("character")


def _cell(column: RecordColumnPlan, raw: object) -> object:
    if column.kind == "value" or raw is None:
        return _json_value(raw)
    text = raw if isinstance(raw, str) else str(raw)
    if len(text) > _MAX_GEOJSON_CHARS:
        return {"srid": column.output_srid, "geojson": None, "omitted": "too_large"}
    try:
        geojson = loads(text)
    except JSONDecodeError as exc:
        raise DataResourceRejected("geometry_unavailable") from exc
    return {"srid": column.output_srid, "geojson": geojson}


def _json_value(raw: object) -> object:
    if isinstance(raw, datetime | date):
        return raw.isoformat()
    if isinstance(raw, Decimal):
        return str(raw)
    if isinstance(raw, bytes):
        return b64encode(raw).decode("ascii")
    return raw


def _column_fact(detail: RelationDetail, column_name: str) -> ColumnFact | None:
    return next((column for column in detail.columns if column.name == column_name), None)


def _patched_config(
    stored: DataResourceColumn | None,
    patch: ColumnConfigPatch,
) -> ColumnConfigUpdate:
    """Apply the fields the client sent on top of the stored preference or the defaults."""
    changes = patch.model_dump(exclude_unset=True)
    names = None if stored is None else stored.display_names
    order = None if stored is None else stored.display_order
    visible = True if stored is None else stored.is_visible
    editable = False if stored is None else stored.is_editable
    required = None if stored is None else stored.is_required
    primary = False if stored is None else stored.is_primary_geometry
    if "display_names" in changes:
        names = _merge_display_names(names, changes["display_names"])
    if "display_order" in changes:
        order = changes["display_order"]
    if "is_visible" in changes:
        visible = bool(changes["is_visible"])
    if "is_editable" in changes:
        editable = bool(changes["is_editable"])
    if "is_required" in changes:
        required = changes["is_required"]
    if "is_primary_geometry" in changes:
        primary = bool(changes["is_primary_geometry"])
    return ColumnConfigUpdate(
        display_names=names,
        display_order=order,
        is_visible=visible,
        is_editable=editable,
        is_required=required,
        is_primary_geometry=primary,
    )


def _merge_display_names(
    current: dict[str, str] | None,
    patch: dict[str, str | None] | None,
) -> dict[str, str] | None:
    """Replace every label, or merge one object. A null label removes that language."""
    if patch is None:
        return None
    merged = dict(current or {})
    for language, label in patch.items():
        if label is None:
            merged.pop(language, None)
        else:
            merged[language] = label
    if not merged:
        return None
    if len(merged) > 8:
        raise ValueError("Display names must contain between 1 and 8 labels.")
    return merged


def _geometry(detail: RelationDetail, column_name: str) -> GeometryFact | None:
    return next((item for item in detail.geometries if item.name == column_name), None)


def _structurally_editable(object_type: str, fact: ColumnFact) -> bool:
    """Return whether a later editor could write the column without a special override.

    Views and materialized views stay read-only. Generated columns and
    ``GENERATED ALWAYS`` identity columns are rejected. This does not grant
    ``UPDATE`` and does not inspect the current role's privileges.
    """
    if object_type != "TABLE":
        return False
    return not (fact.generated or fact.identity == "always")


def _apply_config(row: DataResourceColumn, data: ColumnConfigUpdate) -> None:
    row.display_names = data.display_names
    row.display_order = data.display_order
    row.is_visible = data.is_visible
    row.is_editable = data.is_editable
    row.is_required = data.is_required
    row.is_primary_geometry = data.is_primary_geometry


def _present(
    detail: RelationDetail,
    fact: ColumnFact,
    stored: DataResourceColumn | None,
) -> PresentedColumn:
    primary = () if detail.primary_key is None else detail.primary_key.columns
    return PresentedColumn(
        fact=fact,
        geometry=_geometry(detail, fact.name),
        in_primary_key=fact.name in primary,
        in_foreign_key=any(fact.name in key.columns for key in detail.foreign_keys),
        display_names=None if stored is None else stored.display_names,
        display_order=None if stored is None else stored.display_order,
        is_visible=True if stored is None else stored.is_visible,
        is_editable=False if stored is None else stored.is_editable,
        is_required=None if stored is None else stored.is_required,
        is_primary_geometry=False if stored is None else stored.is_primary_geometry,
        structurally_editable=_structurally_editable(detail.object_type, fact),
        configured=stored is not None,
    )
