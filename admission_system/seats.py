"""
Read-side helpers for academic-year seat numbers.

Capacity comes from CourseSeatAllocation; "filled" is always counted from the
applications themselves, so the two can never disagree. A fixed, small number
of queries is used however many courses or colleges are asked about.
"""
from dataclasses import dataclass

from django.db.models import Count, Sum

from .models import Application, CourseSeatAllocation


@dataclass(frozen=True)
class SeatSummary:
    total: int = 0
    filled: int = 0

    @property
    def is_tracked(self) -> bool:
        return self.total > 0

    @property
    def available(self) -> int:
        """Never negative, even if capacity was lowered below the admitted count."""
        return max(self.total - self.filled, 0)

    @property
    def is_full(self) -> bool:
        return self.is_tracked and self.filled >= self.total

    @property
    def percent_filled(self) -> float:
        return min(round(self.filled / self.total * 100, 1), 100) if self.total else 0


def seat_summaries(course_ids, academic_year) -> dict[int, SeatSummary]:
    """{course_id: SeatSummary} for one academic year."""
    course_ids = list(course_ids)
    if academic_year is None:
        return {course_id: SeatSummary() for course_id in course_ids}

    totals = dict(
        CourseSeatAllocation.objects
        .filter(academic_year=academic_year, course_id__in=course_ids)
        .values_list('course_id', 'total_seats')
    )
    filled = dict(
        Application.objects
        .filter(admission_year=academic_year, status='Admitted', course_id__in=course_ids)
        .values('course_id').annotate(n=Count('id'))
        .values_list('course_id', 'n')
    )
    return {
        course_id: SeatSummary(totals.get(course_id, 0), filled.get(course_id, 0))
        for course_id in course_ids
    }


def seat_summaries_by_year(course_id, academic_years) -> dict[int, SeatSummary]:
    """{academic_year_id: SeatSummary} for one course - used by the year picker."""
    totals = dict(
        CourseSeatAllocation.objects
        .filter(course_id=course_id)
        .values_list('academic_year_id', 'total_seats')
    )
    filled = dict(
        Application.objects
        .filter(course_id=course_id, status='Admitted')
        .values('admission_year_id').annotate(n=Count('id'))
        .values_list('admission_year_id', 'n')
    )
    return {
        year.pk: SeatSummary(totals.get(year.pk, 0), filled.get(year.pk, 0))
        for year in academic_years
    }


def college_seat_summaries(academic_year) -> dict[int, SeatSummary]:
    """
    {college_id: SeatSummary} for one academic year, counting only courses
    whose seats are set, so that utilisation can't exceed 100% just because
    some course has admissions but no capacity entered. Colleges with no
    seats set are absent from the result.
    """
    if academic_year is None:
        return {}
    totals = dict(
        CourseSeatAllocation.objects
        .filter(academic_year=academic_year, total_seats__gt=0)
        .values('course__college_id').annotate(n=Sum('total_seats'))
        .values_list('course__college_id', 'n')
    )
    filled = dict(
        Application.objects
        .filter(
            admission_year=academic_year, status='Admitted',
            # one filter() call, so both conditions apply to the same allocation row
            course__seat_allocations__academic_year=academic_year,
            course__seat_allocations__total_seats__gt=0,
        )
        .values('course__college_id').annotate(n=Count('id'))
        .values_list('course__college_id', 'n')
    )
    return {
        college_id: SeatSummary(total, filled.get(college_id, 0))
        for college_id, total in totals.items()
    }
