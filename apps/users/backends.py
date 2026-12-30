import typing

from django.contrib.auth.backends import BaseBackend

from .models import User, UserRole

_REVIEWER_PERMISSIONS = frozenset(
    {
        "pipeline.view_arctriggerevent",
        "notifications.view_notificationlog",
    },
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    UserRole.VIEWER: frozenset(),
    UserRole.REVIEWER: _REVIEWER_PERMISSIONS,
    UserRole.ADMIN: _REVIEWER_PERMISSIONS
    | {
        "notifications.view_notificationrecipient",
        "notifications.add_notificationrecipient",
        "notifications.change_notificationrecipient",
        "notifications.delete_notificationrecipient",
        "pipeline.view_arcingestionrun",
        "pipeline.view_jbaingestionrun",
        # Needed by the recipient form's admin area picker
        "admin_areas.view_adminarea",
        # No delete: deactivate users instead, so reviews keep their reviewer
        "users.view_user",
        "users.add_user",
        "users.change_user",
    },
}


class RolePermissionBackend(BaseBackend):
    """Grants the Django permissions that come with ``User.role``.

    Only adds permissions; logging in is still handled by ModelBackend.
    """

    @typing.override
    def get_user_permissions(self, user_obj: typing.Any, obj: typing.Any = None) -> set[str]:
        if not isinstance(user_obj, User) or not user_obj.is_active or obj is not None:
            return set()
        return set(ROLE_PERMISSIONS.get(user_obj.role, frozenset()))

    def has_module_perms(self, user_obj: typing.Any, app_label: str) -> bool:
        return any(perm.startswith(f"{app_label}.") for perm in self.get_user_permissions(user_obj))
