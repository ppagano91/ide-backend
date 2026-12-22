"""Use cases for registering and checking GeoServer instances."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy
from ide.modules.data_sources.secrets import (
    CredentialUnavailable,
    MasterKeyInvalid,
    MasterKeyUnavailable,
    SecretStore,
)
from ide.modules.geoserver.client import (
    GeoserverAuthFailed,
    GeoserverClient,
    GeoserverProbe,
    GeoserverRedirect,
    GeoserverTimeout,
    GeoserverUnavailable,
    GeoserverUnexpected,
)
from ide.modules.geoserver.destinations import normalize_base_url
from ide.modules.geoserver.models import GeoserverInstance
from ide.modules.geoserver.repository import GeoserverRepository
from ide.modules.geoserver.schemas import GeoserverAccessResponse, GeoserverCreate, GeoserverUpdate
from ide.modules.publications.ogc import discover_instance_access
from ide.modules.states import AvailabilityStatus


class GeoserverRejected(Exception):
    """A GeoServer administration rule failed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class GeoserverService:
    """Register instances, store credentials, and read the remote catalog."""

    def __init__(
        self,
        repository: GeoserverRepository,
        policy: DestinationPolicy,
        secrets: SecretStore,
        client: GeoserverClient,
    ) -> None:
        self._repository = repository
        self._policy = policy
        self._secrets = secrets
        self._client = client

    def list_instances(self, *, limit: int, offset: int) -> tuple[list[GeoserverInstance], int]:
        return self._repository.list_instances(limit=limit, offset=offset)

    def get(self, instance_id: int) -> GeoserverInstance:
        instance = self._repository.get(instance_id)
        if instance is None:
            raise GeoserverRejected("not_found")
        return instance

    def create(self, payload: GeoserverCreate) -> GeoserverInstance:
        base_url = self._authorized_url(payload.base_url)
        self._ensure_unique(payload.name, base_url)
        reference = self._store_secret(payload.password.get_secret_value())
        instance = GeoserverInstance(
            name=payload.name,
            base_url=base_url,
            username=payload.username,
            credential_reference=reference,
            is_active=False,
            availability_status=AvailabilityStatus.UNKNOWN.value,
        )
        try:
            return self._repository.add(instance)
        except IntegrityError as exc:
            self._secrets.delete(reference)
            raise GeoserverRejected("name_conflict") from exc
        except Exception:
            self._secrets.delete(reference)
            raise

    def update(self, instance_id: int, payload: GeoserverUpdate) -> GeoserverInstance:
        instance = self.get(instance_id)
        if payload.name is None and payload.base_url is None and payload.username is None:
            raise GeoserverRejected("validation_error")
        connection_changed = False
        if payload.name is not None and payload.name != instance.name:
            if self._repository.find_name(payload.name) is not None:
                raise GeoserverRejected("name_conflict")
            instance.name = payload.name
        if payload.base_url is not None:
            base_url = self._authorized_url(payload.base_url)
            if base_url != instance.base_url:
                existing = self._repository.find_url(base_url)
                if existing is not None and existing.id != instance.id:
                    raise GeoserverRejected("url_conflict")
                instance.base_url = base_url
                connection_changed = True
        if payload.username is not None and payload.username != instance.username:
            instance.username = payload.username
            connection_changed = True
        if connection_changed:
            instance.is_active = False
            instance.availability_status = AvailabilityStatus.UNKNOWN.value
        return self._repository.save(instance)

    def replace_credential(self, instance_id: int, password: str) -> GeoserverInstance:
        instance = self.get(instance_id)
        previous = instance.credential_reference
        instance.credential_reference = self._store_secret(password, previous)
        instance.is_active = False
        instance.availability_status = AvailabilityStatus.UNKNOWN.value
        saved = self._repository.save(instance)
        if previous is not None and previous != saved.credential_reference:
            self._secrets.delete(previous)
        return saved

    def verify(self, instance_id: int) -> GeoserverProbe:
        instance = self.get(instance_id)
        try:
            probe = self._probe(instance)
        except GeoserverRejected:
            instance.is_active = False
            instance.availability_status = AvailabilityStatus.UNAVAILABLE.value
            instance.last_checked_at = datetime.now(UTC)
            self._repository.save(instance)
            raise
        instance.availability_status = AvailabilityStatus.AVAILABLE.value
        instance.last_checked_at = datetime.now(UTC)
        self._repository.save(instance)
        return probe

    def set_active(self, instance_id: int, *, is_active: bool) -> GeoserverInstance:
        instance = self.get(instance_id)
        if not is_active:
            instance.is_active = False
            return self._repository.save(instance)
        self.verify(instance_id)
        instance = self.get(instance_id)
        instance.is_active = True
        return self._repository.save(instance)

    def access(self, instance_id: int) -> GeoserverAccessResponse:
        instance = self.get(instance_id)
        base_url = self._authorized_url(instance.base_url)
        found = discover_instance_access(self._client, base_url)
        return GeoserverAccessResponse(
            web_url=found["web_url"],
            ogc_api_status=str(found["ogc_api_status"]),
            api_url=found["api_url"],
            documentation_url=found["documentation_url"],
            openapi_url=found["openapi_url"],
        )

    def list_workspaces(self, instance_id: int) -> list[str]:
        instance = self.get(instance_id)
        username, password = self._credentials(instance)
        base_url = self._authorized_url(instance.base_url)
        try:
            return self._client.list_workspaces(base_url, username, password)
        except GeoserverAuthFailed as exc:
            raise GeoserverRejected("authentication_failed") from exc
        except GeoserverRedirect as exc:
            raise GeoserverRejected("redirect_not_allowed") from exc
        except GeoserverTimeout as exc:
            raise GeoserverRejected("geoserver_timeout") from exc
        except GeoserverUnavailable as exc:
            raise GeoserverRejected("connectivity_failed") from exc
        except GeoserverUnexpected as exc:
            raise GeoserverRejected("geoserver_unexpected") from exc

    def _probe(self, instance: GeoserverInstance) -> GeoserverProbe:
        username, password = self._credentials(instance)
        base_url = self._authorized_url(instance.base_url)
        try:
            return self._client.probe(base_url, username, password)
        except GeoserverAuthFailed as exc:
            raise GeoserverRejected("authentication_failed") from exc
        except GeoserverRedirect as exc:
            raise GeoserverRejected("redirect_not_allowed") from exc
        except GeoserverTimeout as exc:
            raise GeoserverRejected("geoserver_timeout") from exc
        except GeoserverUnavailable as exc:
            raise GeoserverRejected("connectivity_failed") from exc
        except GeoserverUnexpected as exc:
            raise GeoserverRejected("geoserver_unexpected") from exc

    def _credentials(self, instance: GeoserverInstance) -> tuple[str, str]:
        if not instance.username or not instance.credential_reference:
            raise GeoserverRejected("credential_unavailable")
        try:
            password = self._secrets.resolve(instance.credential_reference)
        except MasterKeyInvalid as exc:
            raise GeoserverRejected("master_key_invalid") from exc
        except MasterKeyUnavailable as exc:
            raise GeoserverRejected("master_key_unavailable") from exc
        except CredentialUnavailable as exc:
            raise GeoserverRejected("credential_unavailable") from exc
        return instance.username, password

    def _authorized_url(self, value: str) -> str:
        try:
            return normalize_base_url(value, self._policy)
        except DestinationNotAllowed as exc:
            raise GeoserverRejected("destination_not_allowed") from exc

    def _ensure_unique(self, name: str, base_url: str) -> None:
        if self._repository.find_name(name) is not None:
            raise GeoserverRejected("name_conflict")
        if self._repository.find_url(base_url) is not None:
            raise GeoserverRejected("url_conflict")

    def _store_secret(self, password: str, previous: str | None = None) -> str:
        try:
            self._secrets.ensure_writable()
            if previous is None:
                return self._secrets.put(password)
            return self._secrets.replace(previous, password)
        except MasterKeyUnavailable as exc:
            raise GeoserverRejected("master_key_unavailable") from exc
