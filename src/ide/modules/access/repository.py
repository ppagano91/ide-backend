"""Persistence for users, profiles, and functional permissions."""

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from ide.modules.access.models import (
    AccessProfile,
    AppUser,
    PermissionRow,
    ProfilePermission,
    UserProfile,
)
from ide.modules.auth.identity import ADMIN_PERMISSIONS, Permission


class AccessRepository:
    """Read and write catalog authorization without storing tokens."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def provision(
        self,
        *,
        issuer: str,
        subject: str,
        display_name: str | None,
        email: str | None,
    ) -> AppUser:
        """Create the user on first login. Later logins only refresh presentation data."""
        user = self.find_identity(issuer, subject)
        if user is None:
            user = AppUser(
                issuer=issuer,
                subject=subject,
                display_name=display_name,
                email=email,
                is_active=True,
            )
            self._session.add(user)
            try:
                self._session.flush()
            except IntegrityError:
                self._session.rollback()
                user = self.find_identity(issuer, subject)
                if user is None:
                    raise
        if display_name is not None:
            user.display_name = display_name
        if email is not None:
            user.email = email
        self._session.flush()
        return user

    def find_identity(self, issuer: str, subject: str) -> AppUser | None:
        statement = select(AppUser).where(AppUser.issuer == issuer, AppUser.subject == subject)
        return self._session.scalar(statement)

    def effective_permissions(self, user_id: int) -> frozenset[Permission]:
        statement = (
            select(PermissionRow.code)
            .join(ProfilePermission, ProfilePermission.permission_id == PermissionRow.id)
            .join(AccessProfile, AccessProfile.id == ProfilePermission.profile_id)
            .join(UserProfile, UserProfile.profile_id == AccessProfile.id)
            .where(
                UserProfile.user_id == user_id,
                AccessProfile.is_active.is_(True),
            )
        )
        known = {permission.value: permission for permission in Permission}
        granted: set[Permission] = set()
        for code in self._session.scalars(statement):
            permission = known.get(code)
            if permission is not None:
                granted.add(permission)
        return frozenset(granted)

    def list_users(
        self,
        *,
        query: str | None,
        active: bool | None,
        limit: int,
        offset: int,
    ) -> tuple[list[AppUser], int]:
        statement = select(AppUser).options(selectinload(AppUser.profiles))
        counted = select(func.count()).select_from(AppUser)
        if active is not None:
            statement = statement.where(AppUser.is_active.is_(active))
            counted = counted.where(AppUser.is_active.is_(active))
        if query:
            pattern = f"%{_escape_like(query)}%"
            matched = or_(
                AppUser.display_name.ilike(pattern, escape="\\"),
                AppUser.email.ilike(pattern, escape="\\"),
                AppUser.subject.ilike(pattern, escape="\\"),
            )
            statement = statement.where(matched)
            counted = counted.where(matched)
        statement = statement.order_by(AppUser.id).offset(offset).limit(limit)
        total = int(self._session.scalar(counted) or 0)
        return list(self._session.scalars(statement).unique()), total

    def get_user(self, user_id: int) -> AppUser | None:
        statement = (
            select(AppUser)
            .options(selectinload(AppUser.profiles))
            .where(AppUser.id == user_id)
        )
        return self._session.scalar(statement)

    def list_profiles(self) -> list[AccessProfile]:
        statement = (
            select(AccessProfile)
            .options(selectinload(AccessProfile.permissions))
            .order_by(AccessProfile.id)
        )
        return list(self._session.scalars(statement).unique())

    def get_profile(self, profile_id: int) -> AccessProfile | None:
        statement = (
            select(AccessProfile)
            .options(selectinload(AccessProfile.permissions))
            .where(AccessProfile.id == profile_id)
        )
        return self._session.scalar(statement)

    def find_profile_code(self, code: str) -> AccessProfile | None:
        return self._session.scalar(select(AccessProfile).where(AccessProfile.code == code))

    def list_permissions(self) -> list[PermissionRow]:
        return list(self._session.scalars(select(PermissionRow).order_by(PermissionRow.code)))

    def get_permission(self, code: str) -> PermissionRow | None:
        return self._session.scalar(select(PermissionRow).where(PermissionRow.code == code))

    def add_profile(self, profile: AccessProfile) -> None:
        self._session.add(profile)
        self._session.flush()

    def assign_profile(self, user_id: int, profile_id: int) -> None:
        exists = self._session.get(UserProfile, (user_id, profile_id))
        if exists is None:
            self._session.add(UserProfile(user_id=user_id, profile_id=profile_id))
            self._session.flush()

    def remove_profile(self, user_id: int, profile_id: int) -> bool:
        row = self._session.get(UserProfile, (user_id, profile_id))
        if row is None:
            return False
        self._session.delete(row)
        self._session.flush()
        return True

    def assign_permission(self, profile_id: int, permission_id: int) -> None:
        exists = self._session.get(ProfilePermission, (profile_id, permission_id))
        if exists is None:
            self._session.add(
                ProfilePermission(profile_id=profile_id, permission_id=permission_id)
            )
            self._session.flush()

    def remove_permission(self, profile_id: int, permission_id: int) -> bool:
        row = self._session.get(ProfilePermission, (profile_id, permission_id))
        if row is None:
            return False
        self._session.delete(row)
        self._session.flush()
        return True

    def active_admin_ids(self) -> set[int]:
        """Active users whose active profiles grant both access-administration permissions."""
        admins: set[int] = set()
        users = self._session.scalars(select(AppUser).where(AppUser.is_active.is_(True)))
        for user in users:
            if self.effective_permissions(user.id) >= ADMIN_PERMISSIONS:
                admins.add(user.id)
        return admins

    def commit(self) -> None:
        self._session.commit()

    def rollback(self) -> None:
        self._session.rollback()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
