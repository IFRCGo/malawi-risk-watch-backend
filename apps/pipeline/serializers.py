import typing

from django.utils import timezone
from rest_framework import serializers

from apps.admin_areas.models import AdminArea
from apps.notifications.tasks import send_arc_trigger_notifications
from apps.pipeline.models import ArcTriggerEvent, DatasetValueType, GridShape, TriggerEventStatus


class ReviewTriggerEventSerializer(serializers.Serializer):
    """Validates a confirm or reject action on an ARC trigger event."""

    ACTION_CONFIRM = "confirm"
    ACTION_REJECT = "reject"
    ACTION_CHOICES = [
        (ACTION_CONFIRM, "Confirm"),
        (ACTION_REJECT, "Reject"),
    ]

    action = serializers.ChoiceField(choices=ACTION_CHOICES)
    review_notes = serializers.CharField(required=False, allow_blank=True, default="")

    @typing.override
    def validate(self, attrs: dict) -> dict:
        if not self.context["request_user"].can_review:
            raise serializers.ValidationError("You do not have permission to review trigger events.")

        event: ArcTriggerEvent = self.context["event"]
        if event.status != TriggerEventStatus.PENDING_REVIEW:
            raise serializers.ValidationError(
                f"Trigger event is not pending review (current status: {event.status}).",
            )
        return attrs

    def save(self) -> ArcTriggerEvent:  # type: ignore[override]
        from django.db import transaction

        data: dict = self.validated_data  # type: ignore[reportAssignmentType]
        event: ArcTriggerEvent = self.context["event"]
        reviewer = self.context["request_user"]
        action = data["action"]
        review_notes = data.get("review_notes") or None

        new_status = TriggerEventStatus.CONFIRMED if action == self.ACTION_CONFIRM else TriggerEventStatus.REJECTED

        event.status = new_status
        event.reviewed_by = reviewer
        event.reviewed_at = timezone.now()
        event.review_notes = review_notes
        event.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_notes"])

        if new_status == TriggerEventStatus.CONFIRMED:
            transaction.on_commit(lambda: send_arc_trigger_notifications.delay(event.pk))  # type: ignore[reportFunctionMemberAccess]

        return event


def _validate_unique_grids(grids: list[dict]) -> list[dict]:
    keys = [(grid["shape"], grid["size_km"]) for grid in grids]
    if len(set(keys)) != len(keys):
        raise serializers.ValidationError("Each shape and size may appear only once.")
    return grids


class GridSpecSerializer(serializers.Serializer):
    shape = serializers.ChoiceField(choices=GridShape.choices)
    size_km = serializers.FloatField(min_value=0.1, max_value=100)


class GridSummarySerializer(GridSpecSerializer):
    min_count = serializers.IntegerField(min_value=1)
    count = serializers.IntegerField(min_value=0)
    suppressed_count = serializers.IntegerField(min_value=0)


class GriddedLayerColumnsSerializer(serializers.Serializer):
    latitude = serializers.CharField()
    longitude = serializers.CharField()
    value = serializers.CharField()


class GriddedLayerFieldsSerializer(serializers.Serializer):
    """What a gridded layer is, as shown to users; shared by the spec and the bundled file."""

    key = serializers.SlugField()
    title = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True, default="")
    source_url = serializers.URLField(required=False, allow_blank=True, default="")
    admin_area = serializers.SlugRelatedField(slug_field="pcode", queryset=AdminArea.objects.all())
    value_label = serializers.CharField()
    value_type = serializers.ChoiceField(choices=DatasetValueType.choices)
    count_label = serializers.CharField()


class GriddedLayerSpecSerializer(GriddedLayerFieldsSerializer):
    """Validates a ``build_gridded_layer`` spec: the layer plus how to read and grid its points."""

    columns = GriddedLayerColumnsSerializer()
    min_count = serializers.IntegerField(min_value=1, default=10)
    grids = GridSpecSerializer(many=True, allow_empty=False)

    def validate_admin_area(self, admin_area: AdminArea) -> AdminArea:
        if admin_area.geometry is None:
            raise serializers.ValidationError(
                f"'{admin_area.pcode}' has no boundary. Run load_admin_boundaries first.",
            )
        return admin_area

    def validate_grids(self, grids: list[dict]) -> list[dict]:
        return _validate_unique_grids(grids)


class GriddedLayerBundleSerializer(GriddedLayerFieldsSerializer):
    """Validates the ``layer`` member of a bundled gridded layer file."""

    source_file_name = serializers.CharField()
    generated_at = serializers.DateTimeField()
    grids = GridSummarySerializer(many=True, allow_empty=False)

    def validate_grids(self, grids: list[dict]) -> list[dict]:
        return _validate_unique_grids(grids)
