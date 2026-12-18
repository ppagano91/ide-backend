"""Read one page of rows from a registered external relation.

Statements are assembled from identifiers that introspection already accepted.
Filter values stay in bound parameters. The session is read-only and does not
scan the internal IDE catalog.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, Protocol

import psycopg
from psycopg import sql

from ide.core.security import redact_sensitive_text
from ide.modules.data_resources.introspection import ConnectivityFailed
from ide.modules.data_sources.privileges import PrivilegeRejected, assert_restricted

logger = logging.getLogger(__name__)

ColumnKind = Literal["value", "geojson"]
Direction = Literal["asc", "desc"]


@dataclass(frozen=True, slots=True)
class RecordColumnPlan:
    """One output column. Geometry is GeoJSON, never WKB."""

    name: str
    kind: ColumnKind
    source_srid: int | None
    output_srid: int | None
    transform: bool


@dataclass(frozen=True, slots=True)
class RecordFilterPlan:
    """One comparison. ``cast_type`` comes from PostgreSQL, not from the client."""

    column: str
    operator: str
    value: object | None
    cast_type: str | None


@dataclass(frozen=True, slots=True)
class RecordRead:
    """A page request whose names were checked against the live relation."""

    schema_name: str
    object_name: str
    columns: tuple[RecordColumnPlan, ...]
    filters: tuple[RecordFilterPlan, ...]
    order: tuple[tuple[str, Direction], ...]
    limit: int
    offset: int


class GeometryReadFailed(Exception):
    """PostGIS could not represent a geometry as GeoJSON."""


class RecordTimeout(Exception):
    """The read exceeded the configured statement timeout."""


class RecordExecutionFailed(Exception):
    """The statement failed after the database had already answered."""


class RecordReader(Protocol):
    """Read one prepared page. Implementations must not write."""

    def read(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        catalog_role: str | None,
        query: RecordRead,
    ) -> tuple[list[tuple[object, ...]], int]:
        """Return the page rows and the filtered total."""


class PostgresRecordReader:
    """Open one short-lived read-only session and return one page."""

    def __init__(self, *, timeout_seconds: int, sslmode: str) -> None:
        self._timeout_seconds = timeout_seconds
        self._sslmode = sslmode

    def read(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        catalog_role: str | None,
        query: RecordRead,
    ) -> tuple[list[tuple[object, ...]], int]:
        statement, parameters = compile_record_query(query)
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
            catalog_role=catalog_role,
        ) as connection:
            try:
                fetched = connection.execute(statement, parameters).fetchall()
            except psycopg.errors.QueryCanceled as exc:
                _log_failure(exc)
                raise RecordTimeout from None
            except psycopg.errors.UndefinedFunction as exc:
                _log_failure(exc)
                raise GeometryReadFailed from None
            except psycopg.errors.InternalError as exc:
                _log_failure(exc)
                if _geometry_message(exc):
                    raise GeometryReadFailed from None
                raise RecordExecutionFailed from None
            except psycopg.OperationalError as exc:
                _log_failure(exc)
                raise ConnectivityFailed from None
            except psycopg.Error as exc:
                _log_failure(exc)
                raise RecordExecutionFailed from None
        return _rows(fetched, len(query.columns))

    @contextmanager
    def _session(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        catalog_role: str | None,
    ) -> Iterator[psycopg.Connection]:
        timeout_ms = self._timeout_seconds * 1000
        try:
            connection = psycopg.connect(
                host=host,
                hostaddr=host,
                port=port,
                dbname=database_name,
                user=username,
                password=password,
                connect_timeout=self._timeout_seconds,
                sslmode=self._sslmode,
                application_name="ide-resource-read",
                options=(f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms}"),
            )
        except psycopg.Error as exc:
            _log_failure(exc)
            raise ConnectivityFailed from None
        try:
            assert_restricted(connection, catalog_role=catalog_role)
            yield connection
        except PrivilegeRejected:
            raise
        except psycopg.Error as exc:
            _log_failure(exc)
            raise ConnectivityFailed from None
        finally:
            connection.close()


def compile_record_query(query: RecordRead) -> tuple[sql.Composable, list[object]]:
    """Build the page statement. ``total`` counts the filtered relation, not the page."""
    fields, field_parameters = _fields(query.columns)
    where, where_parameters = _where(query.filters)
    order = sql.SQL(", ").join(
        sql.SQL("{} {}").format(
            sql.Identifier(name),
            sql.SQL("ASC" if direction == "asc" else "DESC"),
        )
        for name, direction in query.order
    )
    statement = sql.SQL(
        """
        SELECT {selected}
        FROM (
            SELECT count(*) AS ide_total
            FROM {relation}
            {where}
        ) AS total
        LEFT JOIN LATERAL (
            SELECT {fields}, TRUE AS ide_present
            FROM {relation}
            {where}
            ORDER BY {order}
            LIMIT %s OFFSET %s
        ) AS page ON TRUE
        """
    ).format(
        selected=_selected(query.columns),
        fields=fields,
        relation=sql.SQL("{}.{}").format(
            sql.Identifier(query.schema_name),
            sql.Identifier(query.object_name),
        ),
        where=where,
        order=order,
    )
    parameters = [
        *where_parameters,
        *field_parameters,
        *where_parameters,
        query.limit,
        query.offset,
    ]
    return statement, parameters


def _fields(columns: tuple[RecordColumnPlan, ...]) -> tuple[sql.Composable, list[object]]:
    if not columns:
        return sql.SQL("TRUE"), []
    parts: list[sql.Composable] = []
    parameters: list[object] = []
    for column in columns:
        expression = (
            sql.Identifier(column.name) if column.kind == "value" else _geojson(column, parameters)
        )
        parts.append(sql.SQL("{} AS {}").format(expression, sql.Identifier(column.name)))
    return sql.SQL(", ").join(parts), parameters


def _selected(columns: tuple[RecordColumnPlan, ...]) -> sql.Composable:
    if not columns:
        return sql.SQL("total.ide_total, page.ide_present")
    names = sql.SQL(", ").join(sql.Identifier("page", column.name) for column in columns)
    return sql.SQL("{}, total.ide_total, page.ide_present").format(names)


def _geojson(column: RecordColumnPlan, parameters: list[object]) -> sql.Composable:
    attribute = sql.Identifier(column.name)
    geometry = sql.SQL("{}::geometry").format(attribute)
    if column.transform:
        geometry = sql.SQL("ST_Transform({}, %s)").format(geometry)
        parameters.append(column.output_srid)
    # The third argument is options 0: coordinates only, without a CRS lookup.
    return sql.SQL("CASE WHEN {} IS NULL THEN NULL ELSE ST_AsGeoJSON({}, 6, 0) END").format(
        attribute,
        geometry,
    )


def _where(filters: tuple[RecordFilterPlan, ...]) -> tuple[sql.Composable, list[object]]:
    if not filters:
        return sql.SQL(""), []
    parts: list[sql.Composable] = []
    parameters: list[object] = []
    for item in filters:
        clause, values = _predicate(item)
        parts.append(clause)
        parameters.extend(values)
    return sql.SQL("WHERE {}").format(sql.SQL(" AND ").join(parts)), parameters


def _predicate(item: RecordFilterPlan) -> tuple[sql.Composable, list[object]]:
    column = sql.Identifier(item.column)
    if item.operator == "is_null":
        keyword = sql.SQL("IS NULL") if item.value is True else sql.SQL("IS NOT NULL")
        return sql.SQL("{} {}").format(column, keyword), []
    if item.operator == "contains":
        return sql.SQL("{} ILIKE %s ESCAPE '\\'").format(column), [_contains(item.value)]
    operator = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[
        item.operator
    ]
    if item.cast_type is None:
        raise ValueError("A comparison requires a PostgreSQL type.")
    return (
        sql.SQL("{} {} CAST(%s AS {})").format(column, sql.SQL(operator), sql.SQL(item.cast_type)),
        [_cast_text(item.value)],
    )


def _contains(value: object) -> str:
    text = str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{text}%"


def _cast_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _rows(
    fetched: list[tuple[object, ...]],
    width: int,
) -> tuple[list[tuple[object, ...]], int]:
    if not fetched:
        return [], 0
    total = int(fetched[0][width])
    present_index = width + 1
    rows = [tuple(row[:width]) for row in fetched if row[present_index] is True]
    return rows, total


def _geometry_message(exc: BaseException) -> bool:
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    text = str(primary or "").lower()
    markers = ("spatial_ref_sys", "lwgeom", "geojson", "st_transform", "invalid geometry", "geos ")
    return any(marker in text for marker in markers)


def _log_failure(exc: BaseException) -> None:
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    detail = redact_sensitive_text(str(primary or "")).replace("\n", " ")[:180]
    logger.warning(
        "External record read failed error=%s sqlstate=%s detail=%s",
        type(exc).__name__,
        getattr(exc, "sqlstate", None),
        detail,
    )
