"""Synchronous SQLAlchemy engine and session management.

Importing this module does not open a PostgreSQL connection. The engine is
created on first use, and checkout is the first point that contacts the server.
`Base.metadata.create_all()` is not used; schema changes belong to Alembic.
"""

from collections.abc import Iterator

from sqlalchemy import MetaData, create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from ide.core.config import get_settings

CATALOG_SCHEMA = "ide_catalog"
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


class Base(DeclarativeBase):
    """Declarative base for the internal IDE catalog.

    Every mapped table belongs to ``ide_catalog``. Import
    ``ide.modules.registry`` to register those tables. This module does not
    call ``create_all()``.
    """

    metadata = MetaData(schema=CATALOG_SCHEMA)


def in_catalog(*constraints: object) -> tuple[object, ...]:
    """Bind one catalog table definition to ``ide_catalog``."""
    return (*constraints, {"schema": CATALOG_SCHEMA})


def include_catalog_object(
    obj: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    """Keep Alembic on the internal catalog and away from geographic tables."""
    if type_ == "table" and name == "alembic_version":
        return False
    return _object_schema(obj) == CATALOG_SCHEMA


def include_catalog_name(
    name: str | None,
    type_: str,
    _parent_names: dict[str, str | None],
) -> bool:
    """Reflect only the internal catalog schema during autogenerate."""
    if type_ == "schema":
        return name == CATALOG_SCHEMA
    return True


def _object_schema(obj: object) -> str | None:
    schema = getattr(obj, "schema", None)
    if isinstance(schema, str) and schema:
        return schema
    table = getattr(obj, "table", None)
    table_schema = getattr(table, "schema", None)
    if isinstance(table_schema, str) and table_schema:
        return table_schema
    return None


def get_engine() -> Engine:
    """Return the shared engine without connecting."""
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True,
            echo=False,
            connect_args={"options": f"-csearch_path={CATALOG_SCHEMA}"},
        )
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    """Return the shared session factory bound to the lazy engine."""
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            expire_on_commit=False,
        )
    return _session_factory


def get_db() -> Iterator[Session]:
    """Yield a synchronous session for one unit of work.

    The caller commits. Closing the session rolls back work that was not committed.
    Future database routes should be declared with `def` so FastAPI runs this
    blocking session in its threadpool.
    """
    session = get_session_factory()()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
