"""Import internal catalog models so Alembic can populate ``Base.metadata``.

Importing this module does not open a database connection and does not start
FastAPI.
"""

from ide.modules.access.models import (
    AccessProfile,
    AppUser,
    PermissionRow,
    ProfilePermission,
    UserProfile,
)
from ide.modules.auth.models import AuthSession, AuthTransaction
from ide.modules.data_resources.models import DataResource, DataResourceColumn
from ide.modules.data_sources.models import DataSource, DataSourceSchema
from ide.modules.datasets.models import Dataset
from ide.modules.geonetwork.models import DatasetMetadata, GeonetworkInstance
from ide.modules.geoserver.models import DatasetPublication, GeoserverInstance

__all__ = [
    "AccessProfile",
    "AppUser",
    "AuthSession",
    "AuthTransaction",
    "DataResource",
    "DataResourceColumn",
    "DataSource",
    "DataSourceSchema",
    "Dataset",
    "DatasetMetadata",
    "DatasetPublication",
    "GeonetworkInstance",
    "GeoserverInstance",
    "PermissionRow",
    "ProfilePermission",
    "UserProfile",
]
