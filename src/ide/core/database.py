"""Synchronous SQLAlchemy engine and session management.

Importing this module does not open a PostgreSQL connection. The engine is
created on first use, and checkout is the first point that contacts the server.
`Base.metadata.create_all()` is not used; schema changes belong to Alembic.
"""

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from ide.core.config import get_settings

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


class Base(DeclarativeBase):
    """Declarative base for the internal IDE catalog.

    Import ``ide.modules.registry`` to register the catalog tables. This module
    does not call ``create_all()``.
    """


def get_engine() -> Engine:
    """Return the shared engine without connecting."""
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True,
            echo=False,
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
