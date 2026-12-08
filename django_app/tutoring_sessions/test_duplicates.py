from datetime import datetime, timedelta, timezone
from io import StringIO

from django.core.management import call_command
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import User
from students.models import Student
from zoom_integration.models import ZoomMeetingEvent

from .duplicates import find_duplicates, merge
from .models import Session

LESSON = datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc)


def make_user(email="tutor@example.com"):
    return User.objects.create_user(email=email, password="x", first_name="A", last_name="B")


def make_session(user, student, start=LESSON, minutes=90, **fields):
    return Session.objects.create(
        user=user, student=student, session_date=start, session_start_time=start,
        session_end_time=start + timedelta(minutes=minutes), **fields,
    )


class RefuseDuplicateTests(APITestCase):
    """A lesson Zoom already logged can't be logged again from its calendar event."""

    def setUp(self):
        self.user = make_user()
        self.student = Student.objects.create(user=self.user, first_name="Sam", last_name="Smith")
        self.client.force_authenticate(self.user)
        self.zoom_logged = make_session(self.user, self.student, zoom_meeting_uuid="abc==")

    def _post(self, start=LESSON, minutes=90, **extra):
        return self.client.post(
            reverse("session-list"),
            {
                "student": str(self.student.id),
                "session_date": start.isoformat(),
                "session_start_time": start.isoformat(),
                "session_end_time": (start + timedelta(minutes=minutes)).isoformat(),
                **extra,
            },
        )

    def test_logging_the_same_lesson_again_is_refused(self):
        response = self._post(calendar_event_id="evt-1")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already has a session logged at 14:30 on 02 Dec 2026", response.json()["non_field_errors"][0])
        self.assertEqual(Session.objects.count(), 1)

    def test_an_overlapping_lesson_for_the_same_student_is_refused(self):
        response = self._post(start=LESSON + timedelta(minutes=30))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_second_session_for_the_same_calendar_event_is_refused(self):
        make_session(self.user, self.student, start=LESSON - timedelta(days=7), calendar_event_id="evt-1")
        response = self._post(start=LESSON + timedelta(days=1), calendar_event_id="evt-1")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_back_to_back_lessons_are_allowed(self):
        response = self._post(start=LESSON + timedelta(minutes=90), minutes=60)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_another_student_at_the_same_time_is_allowed(self):
        other = Student.objects.create(user=self.user, first_name="Alex", last_name="Jones")
        response = self._post(student=str(other.id))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_another_accounts_session_is_no_clash(self):
        other_user = make_user("other@example.com")
        other_student = Student.objects.create(user=other_user, first_name="Sam", last_name="Smith")
        self.client.force_authenticate(other_user)
        response = self._post(student=str(other_student.id))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_editing_a_sessions_notes_is_not_a_clash_with_itself(self):
        response = self.client.patch(reverse("session-detail", args=[self.zoom_logged.id]), {"work_covered": "Vectors"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_moving_a_session_onto_another_is_refused(self):
        later = make_session(self.user, self.student, start=LESSON + timedelta(hours=4))
        response = self.client.patch(
            reverse("session-detail", args=[later.id]),
            {"session_start_time": LESSON.isoformat(), "session_end_time": (LESSON + timedelta(hours=1)).isoformat()},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class MergeDuplicatesTests(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.student = Student.objects.create(user=self.user, first_name="Sam", last_name="Smith")

    def test_zoom_session_is_kept_and_takes_the_calendar_link_and_zoom_history(self):
        zoom = make_session(self.user, self.student, zoom_meeting_uuid="abc==", work_covered="Zoom notes")
        by_hand = make_session(
            self.user, self.student, calendar_event_id="evt-1", calendar_html_link="https://cal/evt-1", work_covered="Hand notes",
        )
        event = ZoomMeetingEvent.objects.create(
            user=self.user, student=self.student, meeting_uuid="abc==", meeting_id="1", session=by_hand, source=ZoomMeetingEvent.Source.WEBHOOK,
        )

        groups, overlaps = find_duplicates(Session.objects.all())
        self.assertEqual([(g.keep, g.drop) for g in groups], [(zoom, [by_hand])])
        self.assertEqual(overlaps, [])

        kept = merge(groups[0])
        self.assertEqual(list(Session.objects.all()), [kept])
        self.assertEqual(kept.calendar_event_id, "evt-1")
        self.assertEqual(kept.calendar_html_link, "https://cal/evt-1")
        self.assertEqual(kept.work_covered, "Zoom notes")
        event.refresh_from_db()
        self.assertEqual(event.session, kept)

    def test_notes_come_from_the_duplicate_when_the_kept_one_has_none(self):
        make_session(self.user, self.student, zoom_meeting_uuid="abc==")
        make_session(self.user, self.student, work_covered="Hand notes", topic_tags="vectors")
        kept = merge(find_duplicates(Session.objects.all())[0][0])
        self.assertEqual((kept.work_covered, kept.topic_tags), ("Hand notes", "vectors"))

    def test_same_calendar_event_is_one_lesson(self):
        first = make_session(self.user, self.student, calendar_event_id="evt-1")
        make_session(self.user, self.student, calendar_event_id="evt-1")
        groups, _ = find_duplicates(Session.objects.all())
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].keep, first)

    def test_overlaps_with_different_starts_are_reported_not_merged(self):
        make_session(self.user, self.student, start=LESSON, minutes=240)
        make_session(self.user, self.student, start=LESSON + timedelta(minutes=75))
        groups, overlaps = find_duplicates(Session.objects.all())
        self.assertEqual(groups, [])
        self.assertEqual(len(overlaps), 1)

    def test_separate_lessons_are_left_alone(self):
        make_session(self.user, self.student)
        make_session(self.user, self.student, start=LESSON + timedelta(hours=4))
        other = Student.objects.create(user=self.user, first_name="Alex", last_name="Jones")
        make_session(self.user, other)
        self.assertEqual(find_duplicates(Session.objects.all()), ([], []))

    def test_command_only_reports_without_apply(self):
        make_session(self.user, self.student, zoom_meeting_uuid="abc==")
        make_session(self.user, self.student, calendar_event_id="evt-1")
        out = StringIO()

        call_command("merge_duplicate_sessions", stdout=out)
        self.assertEqual(Session.objects.count(), 2)
        self.assertIn("1 duplicated lessons, 1 sessions to delete", out.getvalue())

        call_command("merge_duplicate_sessions", "--apply", stdout=out)
        self.assertEqual(Session.objects.count(), 1)
