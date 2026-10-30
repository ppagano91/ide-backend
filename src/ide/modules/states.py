"""Controlled catalog values stored as VARCHAR and enforced by CHECK constraints.

PostgreSQL enum types were not used. A CHECK constraint is simpler to revise
and keeps the physical type as the VARCHAR lengths already agreed.
"""

from enum import StrEnum


class ObjectType(StrEnum):
    TABLE = "TABLE"
    VIEW = "VIEW"
    MATERIALIZED_VIEW = "MATERIALIZED_VIEW"


class ValidationStatus(StrEnum):
    """Last conclusive validation of a resource or external link.

    A communication failure must not replace one of these values.
    ``ERROR`` means a conclusive inconsistency other than absence.
    """

    PENDING = "PENDING"
    VALID = "VALID"
    NOT_FOUND = "NOT_FOUND"
    ERROR = "ERROR"


class DatasetStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class DatasetVisibility(StrEnum):
    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


class AvailabilityStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"


def sql_in(column: str, members: type[StrEnum]) -> str:
    """Return a SQL ``IN`` predicate for a fixed set of catalog values."""
    literals = ", ".join(f"'{member.value}'" for member in members)
    return f"{column} IN ({literals})"
