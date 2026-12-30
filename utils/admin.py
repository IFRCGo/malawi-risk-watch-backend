import typing

from django.http import HttpRequest


class ReadOnlyAdminMixin:
    """For records only the system writes: viewable with permission, never edited by hand."""

    def has_add_permission(self, request: HttpRequest, obj: typing.Any = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: typing.Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: typing.Any = None) -> bool:
        return False
