"""Deployment allow-list for schemas that may be discovered or registered.

The list is deployment configuration. An API caller cannot change it.
Reserved schemas are rejected even if an administrator names them.
"""

from __future__ import annotations

import re

IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
RESERVED_SCHEMAS = frozenset(
    {
        "ide_catalog",
        "information_schema",
        "pg_catalog",
        "pg_toast",
    }
)


class SchemaNotAllowed(Exception):
    """The schema is reserved or is not on the deployment allow-list."""


def schema_is_reserved(name: str) -> bool:
    """Return whether a schema must never be discovered or registered."""
    return name in RESERVED_SCHEMAS or name.startswith("pg_")


def parse_allowed_schemas(entries: tuple[str, ...]) -> tuple[str, ...]:
    """Validate and return the deployment schema allow-list."""
    allowed: set[str] = set()
    for entry in entries:
        if IDENTIFIER.fullmatch(entry) is None or schema_is_reserved(entry):
            raise ValueError("A data resource schema is reserved or is not an identifier.")
        allowed.add(entry)
    return tuple(sorted(allowed))


class SchemaPolicy:
    """Allow only configured, non-reserved schema names."""

    def __init__(self, allowed: frozenset[str]) -> None:
        self._allowed = allowed

    @classmethod
    def from_entries(cls, entries: tuple[str, ...]) -> SchemaPolicy:
        return cls(frozenset(parse_allowed_schemas(entries)))

    def authorize(self, name: str) -> str:
        """Return the schema when discovery and registration may use it."""
        if IDENTIFIER.fullmatch(name) is None or schema_is_reserved(name):
            raise SchemaNotAllowed
        if name not in self._allowed:
            raise SchemaNotAllowed
        return name

    @property
    def allowed(self) -> tuple[str, ...]:
        return tuple(sorted(self._allowed))
