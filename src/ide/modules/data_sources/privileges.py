"""Reject a PostgreSQL role that can reach the internal catalog or escalate.

The statements run on the candidate connection. They read ``pg_catalog`` and
do not grant, revoke, or modify data. A later grant can change the answer, so
callers repeat this check before each sensitive operation.
"""

import psycopg

CATALOG_SCHEMA = "ide_catalog"


class PrivilegeRejected(Exception):
    """The connected role is elevated or can use the internal catalog."""


def assert_restricted(connection: psycopg.Connection, *, catalog_role: str | None) -> None:
    """Raise when the current role is not safe for geographic access."""
    if _true(connection, _ELEVATED, ()):
        raise PrivilegeRejected
    if catalog_role and _true(connection, _ASSUMES_ROLE, (catalog_role,)):
        raise PrivilegeRejected
    if not _true(connection, _CATALOG_SCHEMA_EXISTS, ()):
        return
    if not catalog_role:
        raise PrivilegeRejected
    if _true(connection, _CATALOG_SCHEMA_PRIVILEGE, ()):
        raise PrivilegeRejected
    if _true(connection, _CATALOG_RELATION_PRIVILEGE, ()):
        raise PrivilegeRejected
    path = connection.execute(_SEARCH_PATH).fetchone()
    if path is not None and search_path_includes_catalog(str(path[0])):
        raise PrivilegeRejected


def search_path_includes_catalog(value: str) -> bool:
    """Return whether a PostgreSQL ``search_path`` names the internal schema."""
    for part in value.split(","):
        token = part.strip()
        if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
            token = token[1:-1].replace('""', '"')
        if token.casefold() == CATALOG_SCHEMA:
            return True
    return False


def _true(connection: psycopg.Connection, statement: str, parameters: tuple[object, ...]) -> bool:
    row = connection.execute(statement, parameters or None).fetchone()
    return row is not None and bool(row[0])


_ELEVATED = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_roles AS role
        WHERE (
            role.rolsuper
            OR role.rolcreaterole
            OR role.rolbypassrls
            OR role.rolname IN ('pg_read_all_data', 'pg_write_all_data')
        )
        AND (
            pg_catalog.pg_has_role(CURRENT_USER, role.oid, 'MEMBER')
            OR pg_catalog.pg_has_role(CURRENT_USER, role.oid, 'SET')
        )
    )
"""

_ASSUMES_ROLE = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_roles AS role
        WHERE role.rolname = %s
          AND (
            pg_catalog.pg_has_role(CURRENT_USER, role.oid, 'MEMBER')
            OR pg_catalog.pg_has_role(CURRENT_USER, role.oid, 'SET')
          )
    )
"""

_CATALOG_SCHEMA_EXISTS = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_namespace
        WHERE nspname = 'ide_catalog'
    )
"""

_CATALOG_SCHEMA_PRIVILEGE = """
    SELECT
        pg_catalog.has_schema_privilege(namespace.oid, 'USAGE')
        OR pg_catalog.has_schema_privilege(namespace.oid, 'CREATE')
    FROM pg_catalog.pg_namespace AS namespace
    WHERE namespace.nspname = 'ide_catalog'
"""

_CATALOG_RELATION_PRIVILEGE = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class AS relation
        JOIN pg_catalog.pg_namespace AS namespace
          ON namespace.oid = relation.relnamespace
        WHERE namespace.nspname = 'ide_catalog'
          AND relation.relkind IN ('r', 'v', 'm', 'p', 'f')
          AND (
            pg_catalog.has_table_privilege(relation.oid, 'SELECT')
            OR pg_catalog.has_table_privilege(relation.oid, 'INSERT')
            OR pg_catalog.has_table_privilege(relation.oid, 'UPDATE')
            OR pg_catalog.has_table_privilege(relation.oid, 'DELETE')
            OR pg_catalog.has_table_privilege(relation.oid, 'TRUNCATE')
            OR pg_catalog.has_table_privilege(relation.oid, 'TRIGGER')
            OR pg_catalog.has_any_column_privilege(relation.oid, 'SELECT')
            OR pg_catalog.has_any_column_privilege(relation.oid, 'INSERT')
            OR pg_catalog.has_any_column_privilege(relation.oid, 'UPDATE')
          )
    )
"""

_SEARCH_PATH = "SELECT current_setting('search_path')"
