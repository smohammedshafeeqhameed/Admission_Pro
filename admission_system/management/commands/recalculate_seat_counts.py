"""
Seat usage report, per course and academic year.

This command used to repair Course.occupied_seats, a stored counter that could
drift from the applications. That counter no longer exists: filled seats are
now counted live from admitted applications, so there is nothing to repair.
The command is kept (read-only) so that any scheduled job calling it keeps
working, and it points out courses that have more admitted students than seats.

Usage:
    python manage.py recalculate_seat_counts
"""
from django.core.management.base import BaseCommand
from django.db.models import Count

from admission_system.models import Application, CourseSeatAllocation


class Command(BaseCommand):
    help = "Report seats filled per course and academic year (read-only)."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help="Accepted for backward compatibility; the command never writes.",
        )

    def handle(self, *args, **options):
        filled = {
            (row['course_id'], row['admission_year_id']): row['n']
            for row in Application.objects.filter(status='Admitted')
            .values('course_id', 'admission_year_id').annotate(n=Count('id'))
        }
        allocations = (
            CourseSeatAllocation.objects
            .select_related('course__college', 'academic_year')
            .order_by('academic_year__start_date', 'course__college__name', 'course__name')
        )

        over = 0
        for allocation in allocations:
            count = filled.get((allocation.course_id, allocation.academic_year_id), 0)
            line = (
                f"{allocation.academic_year.name} | {allocation.course.college.name} / "
                f"{allocation.course.name}: {count} of {allocation.total_seats or 'unlimited'} filled"
            )
            if allocation.total_seats and count > allocation.total_seats:
                over += 1
                self.stdout.write(self.style.WARNING(f"{line}  <-- over capacity"))
            else:
                self.stdout.write(line)

        if over:
            self.stdout.write(self.style.WARNING(f"{over} course(s) have more admitted students than seats."))
        else:
            self.stdout.write(self.style.SUCCESS("No course is over capacity."))
