from datetime import datetime

from rest_framework import serializers

from accounts.ownership import OwnedPrimaryKeyRelatedField
from students.models import Student

from .duplicates import clashing_session
from .models import Session


def done_zoom_events():
    from zoom_integration.models import ZoomMeetingEvent

    return ZoomMeetingEvent.objects.filter(status=ZoomMeetingEvent.Status.DONE).order_by("-updated_at")


class SessionSerializer(serializers.ModelSerializer):
    student = OwnedPrimaryKeyRelatedField(queryset=Student.objects.all())
    minutes = serializers.IntegerField(read_only=True)
    zoom_outcome = serializers.SerializerMethodField(
        help_text=(
            "What TutorHub's Zoom integration did to this session: logged, no_show, notes_filled or linked. "
            "Blank if matched before outcomes were recorded; null if Zoom never touched it."
        )
    )
    zoom_outcome_at = serializers.SerializerMethodField()

    def _zoom_event(self, obj):
        # SessionViewSet prefetches these as done_zoom_events; a freshly saved instance hasn't got them.
        if not hasattr(obj, "done_zoom_events"):
            obj.done_zoom_events = list(done_zoom_events().filter(session=obj)[:1])
        return obj.done_zoom_events[0] if obj.done_zoom_events else None

    def get_zoom_outcome(self, obj) -> str | None:
        event = self._zoom_event(obj)
        return event.outcome if event else None

    def get_zoom_outcome_at(self, obj) -> datetime | None:
        event = self._zoom_event(obj)
        return event.updated_at if event else None

    class Meta:
        model = Session
        fields = [
            "id",
            "student",
            "session_date",
            "session_start_time",
            "session_end_time",
            "minutes",
            "zoom_meeting_uuid",
            "zoom_summary_raw",
            "zoom_outcome",
            "zoom_outcome_at",
            "work_covered",
            "student_actions",
            "tutor_actions",
            "next_lesson_focus",
            "topic_tags",
            "is_no_show",
            "calendar_event_id",
            "calendar_recurring_id",
            "calendar_html_link",
            "ilp_generated_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        start = attrs.get("session_start_time", getattr(self.instance, "session_start_time", None))
        end = attrs.get("session_end_time", getattr(self.instance, "session_end_time", None))
        if start and end and end <= start:
            raise serializers.ValidationError("session_end_time must be after session_start_time")
        self._refuse_duplicate(attrs, start, end)
        return attrs

    def _refuse_duplicate(self, attrs, start, end):
        """One lesson, one session: refuse a second session for a lesson that's
        already logged, say by Zoom, so it isn't billed twice."""
        instance = self.instance
        if instance is not None and not any(
            name in attrs and attrs[name] != getattr(instance, name)
            for name in ("student", "session_start_time", "session_end_time", "calendar_event_id")
        ):
            return  # An edit that doesn't move the session can't create a clash.

        student = attrs.get("student", getattr(instance, "student", None))
        event_id = attrs.get("calendar_event_id", getattr(instance, "calendar_event_id", None))
        if not (student and start and end):
            return
        clash = clashing_session(
            self.context["request"].user, student, start, end, event_id, exclude_id=getattr(instance, "id", None)
        )
        if clash:
            raise serializers.ValidationError(
                f"{student.first_name} {student.last_name} already has a session logged at "
                f"{clash.session_start_time:%H:%M} on {clash.session_start_time:%d %b %Y}. "
                "Open that session to change it instead of logging the lesson again."
            )


class ZoomSummarySerializer(serializers.Serializer):
    summary = serializers.CharField(max_length=20000, help_text="The Zoom AI meeting summary, pasted as text.")


class ZoomParseSerializer(serializers.Serializer):
    work_covered = serializers.CharField(allow_blank=True)
    student_actions = serializers.CharField(allow_blank=True)
    tutor_actions = serializers.CharField(allow_blank=True)
    next_lesson_focus = serializers.CharField(allow_blank=True)
    topic_tags = serializers.CharField(allow_blank=True, help_text="Comma-separated.")


class ZoomFetchedSummarySerializer(serializers.Serializer):
    summary = serializers.CharField(help_text="The meeting's AI Companion summary, as plain text.")
    meeting_uuid = serializers.CharField(help_text="The Zoom meeting occurrence the summary came from.")
