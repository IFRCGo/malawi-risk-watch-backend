import typing

from strawberry.permission import BasePermission
from strawberry.types import Info


class IsAuthenticated(BasePermission):
    message = "User is not authenticated."

    @typing.override
    def has_permission(self, source: typing.Any, info: Info, **_: typing.Any) -> bool:
        user = info.context.request.user
        return bool(user and user.is_authenticated)


class IsReviewerOrAbove(BasePermission):
    message = "Reviewer access required."

    @typing.override
    def has_permission(self, source: typing.Any, info: Info, **_: typing.Any) -> bool:
        user = info.context.request.user
        if not (user and user.is_authenticated):
            return False
        return user.can_review


class IsAdmin(BasePermission):
    message = "Admin access required."

    @typing.override
    def has_permission(self, source: typing.Any, info: Info, **_: typing.Any) -> bool:
        user = info.context.request.user
        if not (user and user.is_authenticated):
            return False
        return user.is_app_admin
