from django.core.management.base import BaseCommand

from tutoring_sessions.duplicates import find_duplicates, merge
from tutoring_sessions.models import Session


def _describe(session: Session) -> str:
    source = "Zoom" if session.zoom_meeting_uuid else "by hand"
    return (
        f"{session.id} {session.session_start_time:%Y-%m-%d %H:%M}-{session.session_end_time:%H:%M} "
        f"(logged {source} {session.created_at:%Y-%m-%d %H:%M})"
    )


class Command(BaseCommand):
    help = (
        "Find sessions logged twice for the same lesson (same student and start time, or the same "
        "calendar event) and merge each set into one. Reports only, unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Merge the duplicates. Without it nothing changes.")

    def handle(self, *args, **options):
        sessions = Session.objects.select_related("student")
        groups, overlaps = find_duplicates(sessions)

        for group in groups:
            student = group.keep.student
            self.stdout.write(f"{student.first_name} {student.last_name}:")
            self.stdout.write(f"  keep   {_describe(group.keep)}")
            for dup in group.drop:
                self.stdout.write(f"  delete {_describe(dup)}")

        for a, b in overlaps:
            self.stdout.write(
                f"Check by hand, overlapping but not merged: {a.student.first_name} {a.student.last_name} "
                f"{_describe(a)} and {_describe(b)}"
            )

        dropped = sum(len(g.drop) for g in groups)
        if not options["apply"]:
            self.stdout.write(f"{len(groups)} duplicated lessons, {dropped} sessions to delete. Run with --apply to merge.")
            return
        for group in groups:
            merge(group)
        self.stdout.write(self.style.SUCCESS(f"Merged {len(groups)} duplicated lessons, deleted {dropped} sessions."))
