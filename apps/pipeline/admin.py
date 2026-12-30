import typing

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from djangoql.admin import DjangoQLSearchMixin
from djangoql.schema import DjangoQLSchema

from apps.admin_areas.models import AdminArea
from apps.notifications.models import NotificationRecipient
from apps.pipeline.serializers import ReviewTriggerEventSerializer
from utils.admin import ReadOnlyAdminMixin

from .models import (
    ArcIngestionRun,
    ArcRainfallObservation,
    ArcTriggerEvent,
    Dataset,
    DatasetGrid,
    DatasetMetric,
    FloodForecastFile,
    FloodForecastImpact,
    JbaIngestionRun,
    TriggerEventStatus,
)


class IngestionRunQLSchema(DjangoQLSchema):
    """Stops searches from reaching users through the ingested districts."""

    include = (JbaIngestionRun, ArcIngestionRun)


@admin.register(JbaIngestionRun)
class JbaIngestionRunAdmin(ReadOnlyAdminMixin, DjangoQLSearchMixin, admin.ModelAdmin):
    djangoql_schema = IngestionRunQLSchema
    list_display = ["run_date", "status", "files_expected", "files_processed", "started_at"]
    list_filter = ["status"]
    ordering = ["-run_date"]


@admin.register(FloodForecastFile)
class FloodForecastFileAdmin(ReadOnlyAdminMixin, DjangoQLSearchMixin, admin.ModelAdmin):
    list_display = ["forecast_issue_date", "forecast_target_date", "ingestion_run", "created_at"]
    ordering = ["-forecast_issue_date"]


@admin.register(FloodForecastImpact)
class FloodForecastImpactAdmin(ReadOnlyAdminMixin, DjangoQLSearchMixin, admin.ModelAdmin):
    list_display = ["forecast_issue_date", "forecast_target_date", "admin_area", "band_5_mean"]
    ordering = ["-forecast_issue_date"]


@admin.register(ArcIngestionRun)
class ArcIngestionRunAdmin(ReadOnlyAdminMixin, DjangoQLSearchMixin, admin.ModelAdmin):
    djangoql_schema = IngestionRunQLSchema
    list_display = ["run_date", "status", "rows_expected", "rows_processed", "started_at"]
    list_filter = ["status"]
    ordering = ["-run_date"]


@admin.register(ArcRainfallObservation)
class ArcRainfallObservationAdmin(ReadOnlyAdminMixin, DjangoQLSearchMixin, admin.ModelAdmin):
    list_display = ["observation_date", "admin_area", "rainfall", "cell_trigger", "ingested_at"]
    list_filter = ["cell_trigger"]
    ordering = ["-observation_date"]


@admin.register(ArcTriggerEvent)
class ArcTriggerEventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    """Read-only: an event changes only through the review page and the notification task."""

    list_display = ["trigger_date", "status", "review_link", "triggered_admin_areas_count", "reviewed_by", "created_at"]
    list_filter = ["status"]
    ordering = ["-trigger_date"]

    @typing.override
    def get_fields(self, request: HttpRequest, obj: ArcTriggerEvent | None = None) -> list[typing.Any]:
        # Django links related records even when the user would get a 403
        can_view_users = request.user.has_perm("users.view_user")  # type: ignore[reportAttributeAccessIssue]
        return [
            "trigger_date",
            "status",
            "review_link",
            "affected_districts",
            "reviewed_by" if can_view_users else "reviewed_by_name",
            "reviewed_at",
            "review_notes",
            "email_sent_at",
            "created_at",
        ]

    @admin.display(description="Affected districts", empty_value="-")
    def affected_districts(self, obj: ArcTriggerEvent) -> str:
        areas = AdminArea.objects.filter(pk__in=obj.affected_admin_areas or [])
        return ", ".join(areas.order_by("name").values_list("name", flat=True))

    @admin.display(description="Reviewed by", empty_value="-")
    def reviewed_by_name(self, obj: ArcTriggerEvent) -> str | None:
        return str(obj.reviewed_by) if obj.reviewed_by else None

    @admin.display(description="Review")
    def review_link(self, obj: ArcTriggerEvent) -> str:
        if obj.status == TriggerEventStatus.PENDING_REVIEW:
            url = reverse("admin:pipeline_arctriggerevent_review", args=[obj.pk])
            return format_html(
                '<a href="{}">{} area(s) — Review</a>',
                url,
                obj.triggered_admin_areas_count,
            )
        return "—"

    @typing.override
    def get_urls(self) -> list:
        urls = super().get_urls()
        custom = [
            path(
                "<int:pk>/review/",
                self.admin_site.admin_view(self.review_view),
                name="pipeline_arctriggerevent_review",
            ),
        ]
        return custom + urls

    def review_view(self, request: HttpRequest, pk: int) -> TemplateResponse | HttpResponseRedirect:
        # admin_view only checks is_staff
        if not request.user.can_review:  # type: ignore[reportAttributeAccessIssue]
            raise PermissionDenied

        event = get_object_or_404(ArcTriggerEvent, pk=pk)
        changelist_url = reverse("admin:pipeline_arctriggerevent_changelist")
        is_actionable = event.status == TriggerEventStatus.PENDING_REVIEW

        affected = event.affected_admin_areas or []
        recipients = (
            NotificationRecipient.objects.filter(is_active=True, admin_areas__in=affected)
            .distinct()
            .order_by("name", "email")
            if affected
            else NotificationRecipient.objects.none()
        )
        observations = (
            ArcRainfallObservation.objects.filter(
                observation_date=event.trigger_date,
                admin_area_id__in=affected,
            )
            .select_related("admin_area")
            .order_by("admin_area__name")
            if affected
            else ArcRainfallObservation.objects.none()
        )

        if request.method == "POST":
            if not is_actionable:
                self.message_user(
                    request,
                    f"Trigger event {event.trigger_date} is not pending review and cannot be actioned.",
                    level=messages.WARNING,
                )
                return HttpResponseRedirect(changelist_url)

            serializer = ReviewTriggerEventSerializer(
                data={
                    "action": request.POST.get("action", ""),
                    "review_notes": request.POST.get("review_notes", ""),
                },
                context={"event": event, "request_user": request.user},
            )
            if serializer.is_valid():
                serializer.save()
                action_label = "confirmed" if serializer.validated_data["action"] == "confirm" else "rejected"  # type: ignore[reportAttributeAccessIssue]
                self.message_user(request, f"Trigger event {event.trigger_date} has been {action_label}.")
                return HttpResponseRedirect(changelist_url)

            error_text = "; ".join(f"{k}: {', '.join(v)}" for k, v in serializer.errors.items())
            self.message_user(request, f"Review failed: {error_text}", level=messages.ERROR)

        context = {
            **self.admin_site.each_context(request),
            "opts": ArcTriggerEvent._meta,
            "event": event,
            "recipients": recipients,
            "observations": observations,
            "is_actionable": is_actionable,
            "title": f"Review Trigger Event — {event.trigger_date}",
            "subtitle": str(event),
        }
        return TemplateResponse(request, "admin/pipeline/arctriggerevent/review.html", context)


class DatasetMetricInline(admin.TabularInline):
    model = DatasetMetric
    extra = 0
    can_delete = False
    readonly_fields = ["column", "label", "value_type", "position"]

    @typing.override
    def has_add_permission(self, request: HttpRequest, obj: Dataset | None = None) -> bool:
        return False


class DatasetGridInline(admin.TabularInline):
    model = DatasetGrid
    extra = 0
    can_delete = False
    readonly_fields = ["shape", "size_km", "min_count", "count", "suppressed_count", "file"]

    @typing.override
    def has_add_permission(self, request: HttpRequest, obj: Dataset | None = None) -> bool:
        return False


@admin.register(Dataset)
class DatasetAdmin(DjangoQLSearchMixin, admin.ModelAdmin):
    """Read-only: datasets are written by load_hdx_data and load_gridded_layers."""

    list_display = ["title", "key", "kind", "data_updated_at"]
    list_filter = ["kind"]
    ordering = ["title"]
    inlines = [DatasetMetricInline, DatasetGridInline]

    @typing.override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    @typing.override
    def has_change_permission(self, request: HttpRequest, obj: Dataset | None = None) -> bool:
        return False
