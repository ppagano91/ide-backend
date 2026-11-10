"""On-demand connectivity check for one external PostgreSQL database.

The check opens a short-lived read-only session to a literal IP. It does not
use the internal catalog engine and does not change the remote database.
"""

import logging
from dataclasses import dataclass

import psycopg

from ide.modules.data_sources.privileges import PrivilegeRejected, assert_restricted

logger = logging.getLogger(__name__)

_VERSION_QUERY = "SELECT current_setting('server_version')"
_POSTGIS_QUERY = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE proname = 'postgis_version')"
)


class ConnectivityFailed(Exception):
    """The external database could not be reached or did not answer."""


@dataclass(frozen=True, slots=True)
class ConnectivityReport:
    """Non-sensitive result of a successful connectivity check."""

    server_version: str
    postgis_available: bool


class PostgresConnectivity:
    """Open and close one PostgreSQL session for a connectivity check."""

    def __init__(self, *, timeout_seconds: int, sslmode: str) -> None:
        self._timeout_seconds = timeout_seconds
        self._sslmode = sslmode

    def check(
        self,
        *,
        host: str,
        port: int,
        database_name: str,
        username: str,
        password: str,
        catalog_role: str | None = None,
    ) -> ConnectivityReport:
        """Connect to the authorized IP, reject an unsafe role, and disconnect."""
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
                application_name="ide-data-source-check",
                options=(f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms}"),
            )
        except psycopg.Error as exc:
            _log_failure(exc)
            raise ConnectivityFailed from None
        try:
            assert_restricted(connection, catalog_role=catalog_role)
            version_row = connection.execute(_VERSION_QUERY).fetchone()
            postgis_row = connection.execute(_POSTGIS_QUERY).fetchone()
        except PrivilegeRejected:
            raise
        except psycopg.Error as exc:
            _log_failure(exc)
            raise ConnectivityFailed from None
        finally:
            connection.close()
        version = ""
        if version_row is not None and version_row[0] is not None:
            version = str(version_row[0])[:64]
        return ConnectivityReport(
            server_version=version,
            postgis_available=bool(postgis_row and postgis_row[0]),
        )


def _log_failure(exc: BaseException) -> None:
    logger.warning("External database check failed error=%s", type(exc).__name__)
