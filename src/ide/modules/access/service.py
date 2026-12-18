"""User and profile administration. Identity claims do not change privileges."""

from ide.modules.access.models import AccessProfile, AppUser
from ide.modules.access.repository import AccessRepository
from ide.modules.access.schemas import (
    PermissionResponse,
    ProfileCreate,
    ProfileResponse,
    ProfileSummary,
    ProfileUpdate,
    UserPage,
    UserResponse,
)
from ide.modules.auth.identity import Permission


class AccessRejected(Exception):
    """An access-administration operation that the catalog rejected."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AccessService:
    """Maintain users and profiles. The last administrator cannot be removed."""

    def __init__(self, repository: AccessRepository) -> None:
        self._repository = repository

    def list_users(
        self,
        *,
        query: str | None,
        active: bool | None,
        limit: int,
        offset: int,
    ) -> UserPage:
        rows, total = self._repository.list_users(
            query=query,
            active=active,
            limit=limit,
            offset=offset,
        )
        return UserPage(
            items=[self._user(row) for row in rows],
            limit=limit,
            offset=offset,
            total=total,
        )

    def get_user(self, user_id: int) -> UserResponse:
        return self._user(self._require_user(user_id))

    def set_user_active(self, user_id: int, active: bool) -> UserResponse:
        user = self._require_user(user_id)
        before = self._repository.active_admin_ids()
        previous = user.is_active
        user.is_active = active
        try:
            self._guard_last_admin(before)
        except AccessRejected:
            user.is_active = previous
            raise
        self._repository.commit()
        return self._user(self._require_user(user_id))

    def assign_profile(
        self,
        user_id: int,
        profile_id: int,
        caller: frozenset[Permission],
    ) -> UserResponse:
        self._require_user(user_id)
        profile = self._require_profile(profile_id)
        self._require_grantable(profile, caller)
        self._repository.assign_profile(user_id, profile_id)
        self._repository.commit()
        return self._user(self._require_user(user_id))

    def remove_profile(self, user_id: int, profile_id: int) -> UserResponse:
        self._require_user(user_id)
        self._require_profile(profile_id)
        before = self._repository.active_admin_ids()
        if not self._repository.remove_profile(user_id, profile_id):
            raise AccessRejected("not_found")
        try:
            self._guard_last_admin(before)
        except AccessRejected:
            self._repository.assign_profile(user_id, profile_id)
            raise
        self._repository.commit()
        return self._user(self._require_user(user_id))

    def list_profiles(self) -> list[ProfileResponse]:
        return [self._profile(row) for row in self._repository.list_profiles()]

    def get_profile(self, profile_id: int) -> ProfileResponse:
        return self._profile(self._require_profile(profile_id))

    def create_profile(self, payload: ProfileCreate) -> ProfileResponse:
        if self._repository.find_profile_code(payload.code) is not None:
            raise AccessRejected("profile_code_conflict")
        profile = AccessProfile(
            code=payload.code,
            name=payload.name,
            description=payload.description,
            is_active=True,
        )
        self._repository.add_profile(profile)
        self._repository.commit()
        return self._profile(self._require_profile(profile.id))

    def update_profile(self, profile_id: int, payload: ProfileUpdate) -> ProfileResponse:
        profile = self._require_profile(profile_id)
        if payload.name is not None:
            profile.name = payload.name
        if payload.description is not None or "description" in payload.model_fields_set:
            profile.description = payload.description
        before = self._repository.active_admin_ids()
        previous_active = profile.is_active
        if payload.is_active is not None:
            profile.is_active = payload.is_active
        try:
            self._guard_last_admin(before)
        except AccessRejected:
            profile.is_active = previous_active
            raise
        self._repository.commit()
        return self._profile(self._require_profile(profile_id))

    def assign_permission(
        self,
        profile_id: int,
        code: str,
        caller: frozenset[Permission],
    ) -> ProfileResponse:
        self._require_profile(profile_id)
        permission = self._require_permission(code)
        granted = _permission(code)
        if granted not in caller:
            raise AccessRejected("permission_escalation")
        self._repository.assign_permission(profile_id, permission.id)
        self._repository.commit()
        return self._profile(self._require_profile(profile_id))

    def remove_permission(self, profile_id: int, code: str) -> ProfileResponse:
        self._require_profile(profile_id)
        permission = self._require_permission(code)
        before = self._repository.active_admin_ids()
        if not self._repository.remove_permission(profile_id, permission.id):
            raise AccessRejected("not_found")
        try:
            self._guard_last_admin(before)
        except AccessRejected:
            self._repository.assign_permission(profile_id, permission.id)
            raise
        self._repository.commit()
        return self._profile(self._require_profile(profile_id))

    def list_permissions(self) -> list[PermissionResponse]:
        return [
            PermissionResponse(code=row.code, name=row.name)
            for row in self._repository.list_permissions()
        ]

    def _guard_last_admin(self, before: set[int]) -> None:
        if before and not self._repository.active_admin_ids():
            raise AccessRejected("last_admin")

    def _require_grantable(self, profile: AccessProfile, caller: frozenset[Permission]) -> None:
        held = {
            permission
            for item in profile.permissions
            if (permission := _permission(item.code))
        }
        if not held <= caller:
            raise AccessRejected("permission_escalation")

    def _require_user(self, user_id: int) -> AppUser:
        user = self._repository.get_user(user_id)
        if user is None:
            raise AccessRejected("not_found")
        return user

    def _require_profile(self, profile_id: int) -> AccessProfile:
        profile = self._repository.get_profile(profile_id)
        if profile is None:
            raise AccessRejected("not_found")
        return profile

    def _require_permission(self, code: str):
        permission = self._repository.get_permission(code)
        if permission is None or _permission(code) is None:
            raise AccessRejected("permission_unknown")
        return permission

    def _user(self, user: AppUser) -> UserResponse:
        return UserResponse(
            id=user.id,
            issuer=user.issuer,
            subject=user.subject,
            display_name=user.display_name,
            email=user.email,
            is_active=user.is_active,
            profiles=[
                ProfileSummary(
                    id=profile.id,
                    code=profile.code,
                    name=profile.name,
                    is_active=profile.is_active,
                )
                for profile in sorted(user.profiles, key=lambda item: item.id)
            ],
            permissions=sorted(
                permission.value for permission in self._repository.effective_permissions(user.id)
            )
            if user.is_active
            else [],
            created_at=user.created_at,
            updated_at=user.updated_at,
        )

    def _profile(self, profile: AccessProfile) -> ProfileResponse:
        return ProfileResponse(
            id=profile.id,
            code=profile.code,
            name=profile.name,
            description=profile.description,
            is_active=profile.is_active,
            permissions=sorted(item.code for item in profile.permissions),
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )


def _permission(code: str) -> Permission | None:
    try:
        return Permission(code)
    except ValueError:
        return None
