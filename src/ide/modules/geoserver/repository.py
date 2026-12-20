"""Persistence for registered GeoServer instances."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ide.modules.geoserver.models import GeoserverInstance


class GeoserverRepository:
    """Store GeoServer instances in the internal catalog."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_instances(self, *, limit: int, offset: int) -> tuple[list[GeoserverInstance], int]:
        total = self._session.scalar(select(func.count()).select_from(GeoserverInstance))
        rows = self._session.scalars(
            select(GeoserverInstance).order_by(GeoserverInstance.id).limit(limit).offset(offset)
        ).all()
        return list(rows), int(total or 0)

    def get(self, instance_id: int) -> GeoserverInstance | None:
        return self._session.get(GeoserverInstance, instance_id)

    def find_name(self, name: str) -> GeoserverInstance | None:
        return self._session.scalar(select(GeoserverInstance).where(GeoserverInstance.name == name))

    def find_url(self, base_url: str) -> GeoserverInstance | None:
        return self._session.scalar(
            select(GeoserverInstance).where(GeoserverInstance.base_url == base_url)
        )

    def add(self, instance: GeoserverInstance) -> GeoserverInstance:
        self._session.add(instance)
        self._session.commit()
        self._session.refresh(instance)
        return instance

    def save(self, instance: GeoserverInstance) -> GeoserverInstance:
        self._session.commit()
        self._session.refresh(instance)
        return instance
