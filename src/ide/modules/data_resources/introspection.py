"""Read-only PostgreSQL and PostGIS catalog introspection.

The session is not the internal IDE engine. Statements read system catalogs
and do not scan business tables. The configured database role must not be
elevated and must not be able to use ``ide_catalog``.
"""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

import psycopg
from psycopg import sql

from ide.modules.data_sources.privileges import PrivilegeRejected, assert_restricted

logger = logging.getLogger(__name__)

_KIND = {"r": "TABLE", "v": "VIEW", "m": "MATERIALIZED_VIEW"}
_RESERVED = ("ide_catalog", "information_schema", "pg_catalog", "pg_toast")


class ConnectivityFailed(Exception):
    """The external database could not be reached or did not answer."""


class SpatialCatalogUnavailable(Exception):
    """PostGIS ``spatial_ref_sys`` is absent or the role cannot read it."""


_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


@dataclass(frozen=True, slots=True)
class DiscoveredRelation:
    """One table or view visible to the database role."""

    schema_name: str
    object_name: str
    object_type: str


@dataclass(frozen=True, slots=True)
class ColumnFact:
    """One column as described by PostgreSQL, not by reading its values.

    ``default_value`` is the ordinary column default. A generated or identity
    column leaves it empty; those facts are ``generated`` and ``identity``.
    """

    name: str
    data_type: str
    nullable: bool
    ordinal: int
    default_value: str | None = None
    generated: bool = False
    identity: Literal["always", "by_default"] | None = None
    orderable: bool = True


@dataclass(frozen=True, slots=True)
class KeyFact:
    """A primary key or a unique index that can order every row.

    ``nulls_not_distinct`` is true when PostgreSQL treats nulls as equal in
    that unique index. A nullable key is a total order only in that case.
    """

    name: str
    columns: tuple[str, ...]
    nulls_not_distinct: bool = False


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
    unique_keys: tuple[KeyFact, ...] = ()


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
        catalog_role: str | None = None,
    ) -> tuple[list[str], int]:
        """Return one page of allowed schemas the role can use."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
            catalog_role=catalog_role,
        ) as connection:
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
        catalog_role: str | None = None,
    ) -> tuple[list[DiscoveredRelation], int]:
        """Return one page of tables, views, and materialized views."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
            catalog_role=catalog_role,
        ) as connection:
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
        catalog_role: str | None = None,
    ) -> RelationDetail | None:
        """Return one visible relation, or none when it is absent or hidden."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
            catalog_role=catalog_role,
        ) as connection:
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
            unique_keys = tuple(
                KeyFact(str(row[0]), tuple(row[1]), bool(row[2]))
                for row in connection.execute(_UNIQUE_KEYS, (relation_id,))
            )
        return RelationDetail(
            schema_name=schema_name,
            object_name=object_name,
            object_type=_KIND[str(found[1])],
            columns=columns,
            primary_key=None if primary is None else KeyFact(str(primary[0]), tuple(primary[1])),
            foreign_keys=foreign_keys,
            geometries=geometries,
            unique_keys=unique_keys,
        )

    def spatial_reference_exists(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        srid: int,
        catalog_role: str | None = None,
    ) -> bool:
        """Return whether PostGIS lists this SRID. Do not transform geometries."""
        with self._session(
            host=host,
            port=port,
            database_name=database_name,
            username=username,
            password=password,
            catalog_role=catalog_role,
        ) as connection:
            located = connection.execute(_SPATIAL_REF_SYS).fetchone()
            if located is None or _IDENTIFIER.fullmatch(str(located[0])) is None:
                raise SpatialCatalogUnavailable
            statement = sql.SQL(
                "SELECT EXISTS (SELECT 1 FROM {}.spatial_ref_sys WHERE srid = %s)"
            ).format(sql.Identifier(str(located[0])))
            found = connection.execute(statement, (srid,)).fetchone()
        return bool(found is not None and found[0])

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
                application_name="ide-resource-discovery",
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


def _relation(row: tuple[object, ...]) -> DiscoveredRelation:
    return DiscoveredRelation(str(row[0]), str(row[1]), _KIND[str(row[2])])


def _column(row: tuple[object, ...]) -> ColumnFact:
    generated = bool(row[5])
    identity: Literal["always", "by_default"] | None
    if row[6] == "always":
        identity = "always"
    elif row[6] == "by_default":
        identity = "by_default"
    else:
        identity = None
    default_value = None if row[4] is None or generated or identity is not None else str(row[4])
    return ColumnFact(
        str(row[0]),
        str(row[1]),
        bool(row[3]),
        int(row[2]),
        default_value,
        generated,
        identity,
        bool(row[7]),
    )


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
    SELECT
        a.attname,
        pg_catalog.format_type(a.atttypid, a.atttypmod),
        a.attnum,
        NOT a.attnotnull,
        pg_catalog.pg_get_expr(d.adbin, d.adrelid),
        a.attgenerated <> '',
        CASE a.attidentity
            WHEN 'a' THEN 'always'
            WHEN 'd' THEN 'by_default'
            ELSE NULL
        END,
        EXISTS (
            SELECT 1
            FROM pg_catalog.pg_opclass AS opc
            JOIN pg_catalog.pg_am AS am ON am.oid = opc.opcmethod
            WHERE am.amname = 'btree'
              AND opc.opcintype = a.atttypid
        )
    FROM pg_catalog.pg_attribute AS a
    LEFT JOIN pg_catalog.pg_attrdef AS d
      ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE a.attrelid = %s
      AND a.attnum > 0
      AND NOT a.attisdropped
    ORDER BY a.attnum
"""

_SPATIAL_REF_SYS = """
    SELECT n.nspname
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE c.relname = 'spatial_ref_sys'
      AND c.relkind = 'r'
      AND pg_catalog.has_table_privilege(c.oid, 'SELECT')
    ORDER BY n.nspname = 'public' DESC, n.nspname
    LIMIT 1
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

_UNIQUE_KEYS = """
    SELECT c.relname, array_agg(a.attname ORDER BY k.ord), i.indnullsnotdistinct
    FROM pg_catalog.pg_index AS i
    JOIN pg_catalog.pg_class AS c ON c.oid = i.indexrelid
    JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON k.attnum > 0
    JOIN pg_catalog.pg_attribute AS a
      ON a.attrelid = i.indrelid AND a.attnum = k.attnum
    WHERE i.indrelid = %s
      AND i.indisunique
      AND i.indisvalid
      AND i.indisready
      AND i.indislive
      AND NOT i.indisprimary
      AND i.indpred IS NULL
      AND i.indexprs IS NULL
      AND (
          i.indnullsnotdistinct
          OR NOT EXISTS (
              SELECT 1
              FROM unnest(i.indkey) AS missing(attnum)
              JOIN pg_catalog.pg_attribute AS col
                ON col.attrelid = i.indrelid AND col.attnum = missing.attnum
              WHERE missing.attnum > 0
                AND NOT col.attnotnull
          )
      )
    GROUP BY c.relname, i.indnullsnotdistinct
    ORDER BY count(*), c.relname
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
