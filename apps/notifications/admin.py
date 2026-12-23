import typing

from django.contrib import admin
from django.db.models import Prefetch, QuerySet
from django.http import HttpRequest

from apps.admin_areas.models import AdminArea

from .models import NotificationLog, NotificationRecipient


@admin.register(NotificationRecipient)
class NotificationRecipientAdmin(admin.ModelAdmin):
    list_display = ["email", "name", "organization", "is_active", "created_at"]
    list_filter = ["is_active"]
    search_fields = ["email", "name", "organization"]
    autocomplete_fields = ["admin_areas"]

    @typing.override
    def get_queryset(self, request: HttpRequest) -> QuerySet[NotificationRecipient]:
        # Boundary polygons are large and never shown here, so leave them out of the prefetch.
        areas = AdminArea.objects.defer("geometry")
        return super().get_queryset(request).prefetch_related(Prefetch("admin_areas", queryset=areas))


@admin.register(NotificationLog)
class NotificationLogAdmin(admin.ModelAdmin):
    list_display = ["recipient_email", "trigger_event", "status", "sent_at"]
    list_filter = ["status"]
    ordering = ["-sent_at"]
