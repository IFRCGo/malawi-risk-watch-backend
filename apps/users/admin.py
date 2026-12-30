import typing

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.http import HttpRequest
from djangoql.admin import DjangoQLSearchMixin
from djangoql.schema import DjangoQLSchema

from .models import User


class UserQLSchema(DjangoQLSchema):
    """Keeps password hashes and related models out of the search language."""

    include = (User,)

    @typing.override
    def get_fields(self, model: typing.Any) -> list[str]:
        return ["email", "name", "role", "is_active", "is_staff", "is_superuser", "last_login", "created_at"]


@admin.register(User)
class UserAdmin(DjangoQLSearchMixin, BaseUserAdmin):
    djangoql_schema = UserQLSchema
    list_display = ["email", "name", "role", "is_active"]
    list_filter = ["role", "is_active"]
    search_fields = ["email", "name"]
    ordering = ["email"]
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal info", {"fields": ("name", "go_user_id")}),
        ("Permissions", {"fields": ("role", "is_active", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "created_at")}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("email", "password1", "password2", "name", "role")}),)
    readonly_fields = ["created_at", "last_login"]

    @typing.override
    def get_fieldsets(self, request: HttpRequest, obj: User | None = None) -> typing.Any:
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None or obj.is_superuser or obj.role == User.Role.ADMIN:
            return fieldsets
        # Access beyond the role is only for admins. Extra permissions left over
        # from an earlier role stay visible so they can be removed.
        hidden = {"is_superuser"}
        if not (obj.groups.exists() or obj.user_permissions.exists()):
            hidden |= {"groups", "user_permissions"}
        return [
            (title, {**options, "fields": [field for field in options["fields"] if field not in hidden]})
            for title, options in fieldsets
        ]

    @typing.override
    def get_readonly_fields(self, request: HttpRequest, obj: User | None = None) -> list[str]:
        fields = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:  # type: ignore[reportAttributeAccessIssue]
            # Only a superuser may grant access beyond the roles
            fields += ["is_superuser", "groups", "user_permissions"]
        return fields

    @typing.override
    def has_change_permission(self, request: HttpRequest, obj: User | None = None) -> bool:
        # Otherwise an admin could take over a superuser by resetting their password
        if obj is not None and obj.is_superuser and not request.user.is_superuser:  # type: ignore[reportAttributeAccessIssue]
            return False
        return super().has_change_permission(request, obj)
