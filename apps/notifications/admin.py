import typing

from django.contrib import admin
from django.db.models import Prefetch, QuerySet
from django.http import HttpRequest

from apps.admin_areas.models import AdminArea
from utils.admin import ReadOnlyAdminMixin

from .models import NotificationLog, NotificationRecipient


@admin.register(NotificationRecipient)
class NotificationRecipientAdmin(admin.ModelAdmin):
    list_display = ["email", "name", "organization", "is_active", "created_at"]
    list_filter = ["is_active"]
    search_fields = ["email", "name", "organization"]
    autocomplete_fields = ["admin_areas"]
    readonly_fields = ["added_by"]

    @typing.override
    def get_fields(self, request: HttpRequest, obj: NotificationRecipient | None = None) -> typing.Any:
        fields = super().get_fields(request, obj)
        return fields if obj else [field for field in fields if field != "added_by"]

    @typing.override
    def get_queryset(self, request: HttpRequest) -> QuerySet[NotificationRecipient]:
        # Boundary polygons are large and never shown here, so leave them out of the prefetch.
        areas = AdminArea.objects.defer("geometry")
        return super().get_queryset(request).prefetch_related(Prefetch("admin_areas", queryset=areas))

    @typing.override
    def save_model(self, request: HttpRequest, obj: NotificationRecipient, form: typing.Any, change: bool) -> None:
        if not change:
            obj.added_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(NotificationLog)
class NotificationLogAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ["recipient_email", "trigger_event", "status", "sent_at"]
    list_filter = ["status"]
    ordering = ["-sent_at"]

    @typing.override
    def get_fields(self, request: HttpRequest, obj: NotificationLog | None = None) -> list[typing.Any]:
        # Django links related records even when the user would get a 403
        can_view = request.user.has_perm("notifications.view_notificationrecipient")  # type: ignore[reportAttributeAccessIssue]
        recipient = "recipient" if can_view else "recipient_name"
        return ["trigger_event", recipient, "recipient_email", "status", "sent_at", "provider_message_id", "error"]

    @admin.display(description="Recipient", empty_value="-")
    def recipient_name(self, obj: NotificationLog) -> str | None:
        return str(obj.recipient) if obj.recipient else None
