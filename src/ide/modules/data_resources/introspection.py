"""Read-only PostgreSQL and PostGIS catalog introspection.

The session is not the internal IDE engine. Statements read system catalogs
and do not scan business tables. The configured database role must not be
elevated and must not be able to use ``ide_catalog``.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg

logger = logging.getLogger(__name__)

_KIND = {"r": "TABLE", "v": "VIEW", "m": "MATERIALIZED_VIEW"}
_RESERVED = ("ide_catalog", "information_schema", "pg_catalog", "pg_toast")


class ConnectivityFailed(Exception):
    """The external database could not be reached or did not answer."""


class PrivilegeRejected(Exception):
    """The database role is elevated or can use the internal catalog."""


@dataclass(frozen=True, slots=True)
class DiscoveredRelation:
    """One table or view visible to the database role."""

    schema_name: str
    object_name: str
    object_type: str


@dataclass(frozen=True, slots=True)
class ColumnFact:
    """One column as described by PostgreSQL, not by reading its values."""

    name: str
    data_type: str
    nullable: bool
    ordinal: int


@dataclass(frozen=True, slots=True)
class KeyFact:
    """A primary key, including a composite key."""

    name: str
    columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ForeignKeyFact:
    """A foreign key, including a composite key."""

    name: str
    columns: tuple[str, ...]
    referenced_schema: str
    referenced_table: str
    referenced_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GeometryFact:
    """A geometry or geography column. Missing typmod leaves type and SRID empty."""

    name: str
    storage: str
    geometry_type: str | None
    srid: int | None
    dimensions: int | None


@dataclass(frozen=True, slots=True)
class RelationDetail:
    """Catalog facts for one visible relation."""

    schema_name: str
    object_name: str
    object_type: str
    columns: tuple[ColumnFact, ...]
    primary_key: KeyFact | None
    foreign_keys: tuple[ForeignKeyFact, ...]
    geometries: tuple[GeometryFact, ...]


class PostgresIntrospector:
    """Open one short-lived read-only session and read the PostgreSQL catalogs."""

    def __init__(self, *, timeout_seconds: int, sslmode: str) -> None:
        self._timeout_seconds = timeout_seconds
        self._sslmode = sslmode

    def list_schemas(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        allowed_schemas: tuple[str, ...],
        limit: int,
        offset: int,
    ) -> tuple[list[str], int]:
        """Return one page of allowed schemas the role can use."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
        ) as connection:
            _reject_unsafe_role(connection)
            total = connection.execute(
                _SCHEMA_COUNT, (list(allowed_schemas), list(_RESERVED))
            ).fetchone()
            rows = connection.execute(
                _SCHEMAS,
                (list(allowed_schemas), list(_RESERVED), limit, offset),
            ).fetchall()
        count = int(total[0]) if total is not None else 0
        return [str(row[0]) for row in rows], count

    def list_relations(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        allowed_schemas: tuple[str, ...],
        schema_name: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DiscoveredRelation], int]:
        """Return one page of tables, views, and materialized views."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
        ) as connection:
            _reject_unsafe_role(connection)
            parameters = (list(allowed_schemas), list(_RESERVED), schema_name, schema_name)
            total = connection.execute(_RELATION_COUNT, parameters).fetchone()
            rows = connection.execute(_RELATIONS, (*parameters, limit, offset)).fetchall()
        count = int(total[0]) if total is not None else 0
        return [_relation(row) for row in rows], count

    def describe(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        schema_name: str,
        object_name: str,
    ) -> RelationDetail | None:
        """Return one visible relation, or none when it is absent or hidden."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
        ) as connection:
            _reject_unsafe_role(connection)
            found = connection.execute(_FIND_RELATION, (schema_name, object_name)).fetchone()
            if found is None:
                return None
            relation_id = found[0]
            postgis = bool(connection.execute(_POSTGIS_TYPMODs).fetchone()[0])
            columns = tuple(_column(row) for row in connection.execute(_COLUMNS, (relation_id,)))
            primary = connection.execute(_PRIMARY_KEY, (relation_id,)).fetchone()
            foreign_keys = tuple(
                _foreign_key(row) for row in connection.execute(_FOREIGN_KEYS, (relation_id,))
            )
            geometry_sql = _GEOMETRIES_POSTGIS if postgis else _GEOMETRIES_PLAIN
            geometries = tuple(
                _geometry(row) for row in connection.execute(geometry_sql, (relation_id,))
            )
        return RelationDetail(
            schema_name=schema_name,
            object_name=object_name,
            object_type=_KIND[str(found[1])],
            columns=columns,
            primary_key=None if primary is None else KeyFact(str(primary[0]), tuple(primary[1])),
            foreign_keys=foreign_keys,
            geometries=geometries,
        )

    @contextmanager
    def _session(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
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
                application_name="ide-resource-discovery",
                options=(f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms}"),
            )
        except psycopg.Error as exc:
            _log_failure(exc)
            raise ConnectivityFailed from None
        try:
            yield connection
        except psycopg.Error as exc:
            _log_failure(exc)
            raise ConnectivityFailed from None
        finally:
            connection.close()


def _reject_unsafe_role(connection: psycopg.Connection) -> None:
    elevated = connection.execute(_ELEVATED_ROLE).fetchone()
    if elevated is not None and bool(elevated[0]):
        raise PrivilegeRejected
    catalog = connection.execute(_CATALOG_SCHEMA_PRIVILEGE).fetchone()
    if catalog is not None and bool(catalog[0]):
        raise PrivilegeRejected
    table = connection.execute(_CATALOG_TABLE_PRIVILEGE).fetchone()
    if table is not None and bool(table[0]):
        raise PrivilegeRejected


def _relation(row: tuple[object, ...]) -> DiscoveredRelation:
    return DiscoveredRelation(str(row[0]), str(row[1]), _KIND[str(row[2])])


def _column(row: tuple[object, ...]) -> ColumnFact:
    return ColumnFact(str(row[0]), str(row[1]), bool(row[3]), int(row[2]))


def _foreign_key(row: tuple[object, ...]) -> ForeignKeyFact:
    return ForeignKeyFact(
        name=str(row[0]),
        columns=tuple(str(column) for column in row[1]),
        referenced_schema=str(row[2]),
        referenced_table=str(row[3]),
        referenced_columns=tuple(str(column) for column in row[4]),
    )


def _geometry(row: tuple[object, ...]) -> GeometryFact:
    geometry_type = None if row[2] is None else str(row[2])
    srid = None if row[3] is None else int(row[3])
    dimensions = None if row[4] is None else int(row[4])
    return GeometryFact(str(row[0]), str(row[1]), geometry_type, srid, dimensions)


def _log_failure(exc: BaseException) -> None:
    logger.warning("External catalog introspection failed error=%s", type(exc).__name__)


_SCHEMA_FILTER = """
    n.nspname = ANY(%s)
    AND n.nspname <> ALL(%s)
    AND n.nspname NOT LIKE 'pg\\_%%' ESCAPE '\\'
    AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
"""

_SCHEMA_COUNT = f"""
    SELECT count(*)
    FROM pg_catalog.pg_namespace AS n
    WHERE {_SCHEMA_FILTER}
"""

_SCHEMAS = f"""
    SELECT n.nspname
    FROM pg_catalog.pg_namespace AS n
    WHERE {_SCHEMA_FILTER}
    ORDER BY n.nspname
    LIMIT %s OFFSET %s
"""

_RELATION_FILTER = f"""
    c.relkind IN ('r', 'v', 'm')
    AND {_SCHEMA_FILTER}
    AND (%s::text IS NULL OR n.nspname = %s)
    AND pg_catalog.has_table_privilege(c.oid, 'SELECT')
"""

_RELATION_COUNT = f"""
    SELECT count(*)
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE {_RELATION_FILTER}
"""

_RELATIONS = f"""
    SELECT n.nspname, c.relname, c.relkind
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE {_RELATION_FILTER}
    ORDER BY n.nspname, c.relname
    LIMIT %s OFFSET %s
"""

_FIND_RELATION = """
    SELECT c.oid, c.relkind
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = %s
      AND c.relname = %s
      AND c.relkind IN ('r', 'v', 'm')
      AND n.nspname NOT IN ('ide_catalog', 'information_schema', 'pg_catalog', 'pg_toast')
      AND n.nspname NOT LIKE 'pg\\_%%' ESCAPE '\\'
      AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
      AND pg_catalog.has_table_privilege(c.oid, 'SELECT')
"""

_COLUMNS = """
    SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnum, NOT a.attnotnull
    FROM pg_catalog.pg_attribute AS a
    WHERE a.attrelid = %s
      AND a.attnum > 0
      AND NOT a.attisdropped
    ORDER BY a.attnum
"""

_PRIMARY_KEY = """
    SELECT con.conname, array_agg(att.attname ORDER BY key.ord)
    FROM pg_catalog.pg_constraint AS con
    JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS key(attnum, ord) ON true
    JOIN pg_catalog.pg_attribute AS att
      ON att.attrelid = con.conrelid AND att.attnum = key.attnum
    WHERE con.contype = 'p'
      AND con.conrelid = %s
    GROUP BY con.conname
"""

_FOREIGN_KEYS = """
    SELECT
        con.conname,
        array_agg(src.attname ORDER BY pair.ord),
        ref_namespace.nspname,
        ref_class.relname,
        array_agg(dst.attname ORDER BY pair.ord)
    FROM pg_catalog.pg_constraint AS con
    JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS pair(src_att, dst_att, ord)
      ON true
    JOIN pg_catalog.pg_attribute AS src
      ON src.attrelid = con.conrelid AND src.attnum = pair.src_att
    JOIN pg_catalog.pg_attribute AS dst
      ON dst.attrelid = con.confrelid AND dst.attnum = pair.dst_att
    JOIN pg_catalog.pg_class AS ref_class ON ref_class.oid = con.confrelid
    JOIN pg_catalog.pg_namespace AS ref_namespace ON ref_namespace.oid = ref_class.relnamespace
    WHERE con.contype = 'f'
      AND con.conrelid = %s
    GROUP BY con.conname, ref_namespace.nspname, ref_class.relname
    ORDER BY con.conname
"""

_GEOMETRIES_PLAIN = """
    SELECT a.attname, t.typname, NULL::text, NULL::integer, NULL::integer
    FROM pg_catalog.pg_attribute AS a
    JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
    WHERE a.attrelid = %s
      AND a.attnum > 0
      AND NOT a.attisdropped
      AND t.typname IN ('geometry', 'geography')
    ORDER BY a.attnum
"""

_GEOMETRIES_POSTGIS = """
    SELECT
        a.attname,
        t.typname,
        CASE WHEN a.atttypmod >= 0 THEN postgis_typmod_type(a.atttypmod) END,
        CASE WHEN a.atttypmod >= 0 THEN NULLIF(postgis_typmod_srid(a.atttypmod), 0) END,
        CASE WHEN a.atttypmod >= 0 THEN postgis_typmod_dims(a.atttypmod) END
    FROM pg_catalog.pg_attribute AS a
    JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
    WHERE a.attrelid = %s
      AND a.attnum > 0
      AND NOT a.attisdropped
      AND t.typname IN ('geometry', 'geography')
    ORDER BY a.attnum
"""

_POSTGIS_TYPMODs = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_proc
        WHERE proname = 'postgis_typmod_type'
    )
"""

_ELEVATED_ROLE = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_roles AS role
        WHERE role.rolsuper
          AND pg_catalog.pg_has_role(current_user, role.oid, 'MEMBER')
    )
"""

_CATALOG_SCHEMA_PRIVILEGE = """
    SELECT
        pg_catalog.has_schema_privilege(namespace.oid, 'USAGE')
        OR pg_catalog.has_schema_privilege(namespace.oid, 'CREATE')
    FROM pg_catalog.pg_namespace AS namespace
    WHERE namespace.nspname = 'ide_catalog'
"""

_CATALOG_TABLE_PRIVILEGE = """
    SELECT
        pg_catalog.has_table_privilege(relation.oid, 'SELECT')
        OR pg_catalog.has_table_privilege(relation.oid, 'INSERT')
        OR pg_catalog.has_table_privilege(relation.oid, 'UPDATE')
        OR pg_catalog.has_table_privilege(relation.oid, 'DELETE')
    FROM pg_catalog.pg_class AS relation
    JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
    WHERE namespace.nspname = 'ide_catalog'
      AND relation.relname = 'data_source'
      AND relation.relkind = 'r'
"""
