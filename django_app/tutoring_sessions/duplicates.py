"""One lesson, one Session.

A lesson can reach TutorHub more than once: Zoom logs it automatically, and
the Sessions page offers "Log session" on its calendar event. These helpers
spot a session that's already logged for a lesson, so a second one is
refused, and merge the duplicates logged before that check existed.
"""

from collections import defaultdict
from dataclasses import dataclass, field

from django.db import transaction

from .models import Session

NOTE_FIELDS = ("work_covered", "student_actions", "tutor_actions", "next_lesson_focus", "topic_tags")
# Filled in on the kept session from a duplicate when the kept one has none.
_LINK_FIELDS = ("zoom_meeting_uuid", "zoom_summary_raw", "calendar_event_id", "calendar_recurring_id", "calendar_html_link")


def clashing_session(user, student, start, end, calendar_event_id=None, exclude_id=None) -> Session | None:
    """A session the user already has for this lesson: one linked to the same
    calendar event, or one for the same student whose times overlap. None if
    there's no clash. A student can't be in two lessons at once."""
    others = Session.objects.filter(user=user)
    if exclude_id:
        others = others.exclude(id=exclude_id)
    if calendar_event_id:
        linked = others.filter(calendar_event_id=calendar_event_id).first()
        if linked:
            return linked
    return (
        others.filter(student=student, session_start_time__lt=end, session_end_time__gt=start)
        .order_by("session_start_time")
        .first()
    )


@dataclass
class DuplicateGroup:
    keep: Session
    drop: list[Session] = field(default_factory=list)


def find_duplicates(sessions) -> tuple[list[DuplicateGroup], list[tuple[Session, Session]]]:
    """Split sessions into (groups that are the same lesson, overlapping pairs to check by hand).

    The same lesson means the same student at the same start time, or the same
    calendar event. Sessions that only overlap (say 17:15-21:15 and 18:30-20:30)
    might be two real lessons, so they're reported, never merged.
    """
    sessions = sorted(sessions, key=lambda s: s.created_at)

    # Union the sessions that share a slot or a calendar event.
    parent = {s.id: s.id for s in sessions}

    def root(sid):
        while parent[sid] != sid:
            parent[sid] = parent[parent[sid]]
            sid = parent[sid]
        return sid

    first_by_key = {}
    for s in sessions:
        keys = [("slot", s.user_id, s.student_id, s.session_start_time)]
        if s.calendar_event_id:
            keys.append(("event", s.user_id, s.calendar_event_id))
        for key in keys:
            if key in first_by_key:
                parent[root(s.id)] = root(first_by_key[key].id)
            else:
                first_by_key[key] = s

    members = defaultdict(list)
    for s in sessions:
        members[root(s.id)].append(s)
    groups = []
    for group in members.values():
        if len(group) > 1:
            keep = _pick_keeper(group)
            groups.append(DuplicateGroup(keep=keep, drop=[s for s in group if s.id != keep.id]))

    merged = {s.id for g in groups for s in g.drop}
    overlaps = []
    by_student = defaultdict(list)
    for s in sessions:
        if s.id not in merged:
            by_student[(s.user_id, s.student_id)].append(s)
    for student_sessions in by_student.values():
        student_sessions.sort(key=lambda s: s.session_start_time)
        for i, a in enumerate(student_sessions):
            for b in student_sessions[i + 1 :]:
                if b.session_start_time >= a.session_end_time:
                    break
                overlaps.append((a, b))
    return groups, overlaps


def _pick_keeper(group: list[Session]) -> Session:
    """The session Zoom logged (it carries the meeting link and Zoom's history),
    else the first one logged."""
    with_zoom = [s for s in group if s.zoom_meeting_uuid]
    return (with_zoom or group)[0]  # group is oldest first


def merge(group: DuplicateGroup) -> Session:
    """Fold the duplicates into the kept session and delete them. The kept
    session's own notes win; a duplicate only fills in what it's missing.
    Zoom's history moves across so its badge still shows."""
    from zoom_integration.models import ZoomMeetingEvent

    keep = group.keep
    with transaction.atomic():
        for dup in group.drop:
            for name in _LINK_FIELDS:
                if not getattr(keep, name) and getattr(dup, name):
                    setattr(keep, name, getattr(dup, name))
            if not any((getattr(keep, f) or "").strip() for f in NOTE_FIELDS) and not keep.is_no_show:
                for name in NOTE_FIELDS:
                    setattr(keep, name, getattr(dup, name))
            ZoomMeetingEvent.objects.filter(session=dup).update(session=keep)
        Session.objects.filter(id__in=[d.id for d in group.drop]).delete()
        keep.save()
    return keep
