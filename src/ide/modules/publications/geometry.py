"""Read the native geometry and SRID of a registered resource."""

from dataclasses import dataclass
from typing import Protocol

from ide.modules.data_resources.introspection import (
    ConnectivityFailed,
    PostgresIntrospector,
    SpatialCatalogUnavailable,
)
from ide.modules.data_resources.models import DataResource
from ide.modules.data_sources.models import DataSource


class GeometryRejected(Exception):
    """The resource cannot be published with its current geometry."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class PublishableGeometry:
    """Native geometry chosen for publication. ``display_srid`` is not used."""

    column_name: str
    geometry_type: str
    srid: int


class GeometryInspector(Protocol):
    """Inspect the live resource without changing it."""

    def inspect(
        self,
        source: DataSource,
        resource: DataResource,
        password: str,
        catalog_role: str | None,
    ) -> PublishableGeometry:
        """Return the publishable geometry or reject the resource."""


class CatalogGeometryInspector:
    """Use PostGIS catalog facts from the IDE connection."""

    def __init__(self, introspector: PostgresIntrospector) -> None:
        self._introspector = introspector

    def inspect(
        self,
        source: DataSource,
        resource: DataResource,
        password: str,
        catalog_role: str | None,
    ) -> PublishableGeometry:
        try:
            detail = self._introspector.describe(
                host=source.host,
                port=source.port,
                database_name=source.database_name,
                username=source.username,
                password=password,
                schema_name=resource.schema_name,
                object_name=resource.object_name,
                catalog_role=catalog_role,
            )
        except ConnectivityFailed as exc:
            raise GeometryRejected("connectivity_failed") from exc
        if detail is None:
            raise GeometryRejected("resource_not_valid")
        geometries = [item for item in detail.geometries if item.geometry_type]
        if not geometries:
            raise GeometryRejected("geometry_missing")
        primary = next(
            (column.column_name for column in resource.columns if column.is_primary_geometry),
            None,
        )
        chosen = None
        if primary is not None:
            chosen = next((item for item in geometries if item.name == primary), None)
            if chosen is None:
                raise GeometryRejected("geometry_missing")
        elif len(geometries) == 1:
            chosen = geometries[0]
        else:
            raise GeometryRejected("geometry_ambiguous")
        if chosen.srid is None or chosen.srid <= 0 or chosen.geometry_type is None:
            raise GeometryRejected("srid_invalid")
        try:
            known = self._introspector.spatial_reference_exists(
                host=source.host,
                port=source.port,
                database_name=source.database_name,
                username=source.username,
                password=password,
                srid=chosen.srid,
                catalog_role=catalog_role,
            )
        except SpatialCatalogUnavailable as exc:
            raise GeometryRejected("srid_unavailable") from exc
        except ConnectivityFailed as exc:
            raise GeometryRejected("connectivity_failed") from exc
        if not known:
            raise GeometryRejected("srid_invalid")
        return PublishableGeometry(chosen.name, chosen.geometry_type, chosen.srid)
