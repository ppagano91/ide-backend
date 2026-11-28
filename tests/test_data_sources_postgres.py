"""PostgreSQL checks for data source persistence.

The default test run skips this module. Set IDE_CATALOG_TEST_USE_APP_DATABASE=1
to run it against the local IDE database. Writes are rolled back, and the
connectivity probe never opens a socket.
"""

import os
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from ide.modules.data_sources.connectivity import ConnectivityReport
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.repository import DataSourceRepository
from ide.modules.data_sources.schemas import DataSourceCreate
from ide.modules.data_sources.secrets import CredentialUnavailable
from ide.modules.data_sources.service import DataSourceRejected, DataSourceService, InternalCatalog
from test_catalog_postgres import CATALOG_TABLES, _local_database_url

pytestmark = pytest.mark.skipif(
    os.environ.get("IDE_CATALOG_TEST_USE_APP_DATABASE") != "1",
    reason="Set IDE_CATALOG_TEST_USE_APP_DATABASE=1 to check the local IDE database.",
)


class _Secrets:
    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._next = 0

    def ensure_writable(self) -> None:
        return None

    def put(self, secret: str) -> str:
        self._next += 1
        reference = f"local:{self._next:032x}"
        self._values[reference] = secret
        return reference

    def replace(self, reference: str, secret: str) -> str:
        if reference not in self._values:
            raise CredentialUnavailable
        self._values[reference] = secret
        return reference

    def resolve(self, reference: str | None) -> str:
        if reference is None or reference not in self._values:
            raise CredentialUnavailable
        return self._values[reference]

    def delete(self, reference: str | None) -> None:
        if reference is not None:
            self._values.pop(reference, None)


class _Probe:
    def check(self, **_kwargs: object) -> ConnectivityReport:
        return ConnectivityReport(server_version="18.4", postgis_available=False)


@pytest.fixture
def connection() -> Iterator[Connection]:
    database_url = _local_database_url()
    parts = urlsplit(database_url)
    if parts.hostname not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database is not a local IDE database.")
    if parts.path.rsplit("/", 1)[-1] != "ide":
        pytest.skip("Refusing to test a database whose name is not ide.")
    engine = create_engine(database_url, pool_pre_ping=True)
    with engine.connect() as probe:
        tables = set(
            probe.execute(
                text("select tablename from pg_tables where schemaname = 'ide_catalog'")
            ).scalars()
        )
        try:
            revision = (
                probe.execute(text("select version_num from ide_catalog.alembic_version"))
                .scalars()
                .all()
            )
        except ProgrammingError:
            revision = []
    unexpected = tables - CATALOG_TABLES - {"alembic_version"}
    if unexpected or not CATALOG_TABLES.issubset(tables):
        engine.dispose()
        pytest.skip("The local database does not contain only the catalog schema.")
    if revision != ["0003_source_schemas"]:
        engine.dispose()
        pytest.skip("The local database is not at revision 0003_source_schemas.")

    with engine.connect() as db_connection:
        transaction = db_connection.begin()
        try:
            yield db_connection
        finally:
            transaction.rollback()
    engine.dispose()


@pytest.fixture
def catalog(connection: Connection) -> tuple[DataSourceService, Session]:
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        autoflush=False,
        expire_on_commit=False,
    )
    service = DataSourceService(
        DataSourceRepository(session),
        DestinationPolicy.from_entries(("203.0.113.10:5432",)),
        _Secrets(),  # type: ignore[arg-type]
        _Probe(),  # type: ignore[arg-type]
        InternalCatalog("127.0.0.1", 5432, "ide"),
    )
    return service, session


def test_catalog_rejects_duplicate_names_and_sources_in_use(
    catalog: tuple[DataSourceService, Session],
) -> None:
    service, session = catalog
    created = service.create(
        DataSourceCreate(
            name="cadastre",
            host="203.0.113.10",
            port=5432,
            database_name="geo",
            username="reader",
            password=SecretStr("stored-secret"),
        )
    )
    assert created.is_active is False
    assert created.credential_reference is not None
    assert created.credential_reference.startswith("local:")
    assert created.id > 0
    with pytest.raises(DataSourceRejected) as caught:
        service.create(
            DataSourceCreate(
                name="cadastre",
                host="203.0.113.10",
                port=5432,
                database_name="other",
                username="reader",
                password=SecretStr("other-secret"),
            )
        )
    assert caught.value.code == "name_conflict"

    session.execute(
        text(
            """
            INSERT INTO ide_catalog.data_resource (source_id, schema_name, object_name, object_type)
            VALUES (:source_id, 'public', 'roads', 'TABLE')
            """
        ),
        {"source_id": created.id},
    )
    session.commit()
    with pytest.raises(DataSourceRejected) as blocked:
        service.delete(created.id)
    assert blocked.value.code == "source_in_use"
    assert service.get(created.id).name == "cadastre"
