"""
Step 2 of 3 (data only).

* Every admitted (or since removed) application gets an admission_year: the
  year its applied_at date falls in, which is where the dashboards already
  showed it. Failing that, the year of admitted_at, then the current year.
* Each course's existing seat number becomes its allocation for the current
  academic year. Earlier/later years start with no number, to be entered by
  the Campus Manager.

If there is data to move but no AcademicYear has ever been configured, a
June-to-May year covering today is created (rename or re-date it in Django
admin if your year runs differently).

Reversible: the current year's seats and the live admitted counts are written
back to the old Course columns.
"""
import datetime
from collections import Counter

from django.db import migrations
from django.db.models import Count
from django.utils import timezone


def _year_containing(years, moment):
    if moment is None:
        return None
    day = timezone.localtime(moment).date()
    return next((y for y in years if y.start_date <= day <= y.end_date), None)


def _current_year(years):
    """Same rule as AcademicYear.get_current(); `years` is newest first."""
    today = timezone.localdate()
    return (
        next((y for y in years if y.start_date <= today <= y.end_date), None)
        or next((y for y in years if y.is_current), None)
        or (years[0] if years else None)
    )


def move_to_academic_years(apps, schema_editor):
    db = schema_editor.connection.alias
    AcademicYear = apps.get_model('admission_system', 'AcademicYear')
    Application = apps.get_model('admission_system', 'Application')
    Course = apps.get_model('admission_system', 'Course')
    CourseSeatAllocation = apps.get_model('admission_system', 'CourseSeatAllocation')

    admitted = Application.objects.using(db).filter(
        status__in=['Admitted', 'Removed'], admission_year__isnull=True
    )
    courses_with_seats = Course.objects.using(db).filter(total_seats__gt=0)
    if not admitted.exists() and not courses_with_seats.exists():
        return  # nothing to move (e.g. a fresh or test database)

    years = list(AcademicYear.objects.using(db).order_by('-start_date'))
    if not years:
        today = timezone.localdate()
        first = today.year if today.month >= 6 else today.year - 1
        years = [AcademicYear.objects.using(db).create(
            name=f"{first}-{first + 1}",
            start_date=datetime.date(first, 6, 1),
            end_date=datetime.date(first + 1, 5, 31),
        )]
        print(f"\n  Created academic year {years[0].name} (1 June - 31 May) to hold existing data.")
    current = _current_year(years)

    moved = Counter()
    for application in admitted.iterator():
        year = (
            _year_containing(years, application.applied_at)
            or _year_containing(years, application.admitted_at)
            or current
        )
        Application.objects.using(db).filter(pk=application.pk).update(admission_year=year)
        moved[year.name] += 1

    copied = 0
    for course in courses_with_seats.iterator():
        _, created = CourseSeatAllocation.objects.using(db).get_or_create(
            course_id=course.pk, academic_year=current,
            defaults={'total_seats': course.total_seats},
        )
        copied += created

    print(f"\n  Seat numbers copied to {current.name}: {copied} course(s).")
    for name, count in sorted(moved.items()):
        print(f"  Admitted/removed students placed in {name}: {count}")


def move_back_to_course(apps, schema_editor):
    db = schema_editor.connection.alias
    AcademicYear = apps.get_model('admission_system', 'AcademicYear')
    Application = apps.get_model('admission_system', 'Application')
    Course = apps.get_model('admission_system', 'Course')
    CourseSeatAllocation = apps.get_model('admission_system', 'CourseSeatAllocation')

    current = _current_year(list(AcademicYear.objects.using(db).order_by('-start_date')))
    if current is not None:
        for allocation in CourseSeatAllocation.objects.using(db).filter(academic_year=current):
            Course.objects.using(db).filter(pk=allocation.course_id).update(total_seats=allocation.total_seats)

    for row in (Application.objects.using(db).filter(status='Admitted')
                .values('course_id').annotate(n=Count('id'))):
        Course.objects.using(db).filter(pk=row['course_id']).update(occupied_seats=row['n'])


class Migration(migrations.Migration):

    dependencies = [
        ('admission_system', '0027_seats_per_academic_year'),
    ]

    operations = [
        migrations.RunPython(move_to_academic_years, move_back_to_course),
    ]
