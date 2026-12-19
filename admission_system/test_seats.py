"""
Tests for seats per course per academic year.

    python manage.py test admission_system.tests admission_system.test_seats
"""
import csv
import datetime
import io
import threading
from unittest import skipUnless

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import (
    AcademicYear, Application, CampusManagerProfile, College, Course,
    CourseSeatAllocation, CREProfile, ExecutiveProfile, FinanceProfile,
    SeatsFullError, Student,
)
from .seats import college_seat_summaries, seat_summaries, seat_summaries_by_year
from .utils import academic_year_q

PASSWORD = 'Tr1cky-Horse-Battery-77'


def june_year(first):
    return AcademicYear.objects.create(
        name=f'{first}-{first + 1}',
        start_date=datetime.date(first, 6, 1),
        end_date=datetime.date(first + 1, 5, 31),
    )


def this_intake():
    """First calendar year of the June-May year containing today."""
    today = timezone.localdate()
    return today.year if today.month >= 6 else today.year - 1


class SeatTestCase(TestCase):
    def setUp(self):
        first = this_intake()
        self.last_year = june_year(first - 1)
        self.this_year = june_year(first)
        self.next_year = june_year(first + 1)

        self.college = College.objects.create(name='Alpha', slug='alpha', description='d', website_content='x')
        self.other_college = College.objects.create(name='Beta', slug='beta', description='d', website_content='x')
        self.course = Course.objects.create(college=self.college, name='BBA', description='d')
        self.other_course = Course.objects.create(college=self.other_college, name='BCA', description='d')

        self.manager = self.make_manager('manager', self.college)
        self.n = 0

    def make_manager(self, username, college):
        user = User.objects.create_user(username, f'{username}@example.com', PASSWORD)
        CampusManagerProfile.objects.create(user=user, college=college)
        return user

    def make_application(self, course=None, **extra):
        self.n += 1
        course = course or self.course
        student = Student.objects.create(
            name=f'Student {self.n}', email=f's{self.n}@example.com', phone=f'90000{self.n:05d}',
        )
        return Application.objects.create(student=student, college=course.college, course=course, **extra)

    def applied_on(self, application, date):
        moment = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
        Application.objects.filter(pk=application.pk).update(applied_at=moment)
        application.refresh_from_db()
        return application

    def seats(self, year, course=None):
        course = course or self.course
        return seat_summaries([course.id], year)[course.id]

    def messages_of(self, response):
        return [(m.level_tag, m.message) for m in response.context['messages']]


class AdmissionModelTests(SeatTestCase):
    def test_admit_records_year_and_closer(self):
        app = self.make_application()
        self.assertTrue(app.admit(self.next_year, user=self.manager))
        app.refresh_from_db()
        self.assertEqual(
            (app.status, app.admission_year, app.closed_by), ('Admitted', self.next_year, self.manager)
        )
        self.assertIsNotNone(app.admitted_at)

    def test_each_year_has_its_own_seats(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 1)
        CourseSeatAllocation.set_seats(self.course, self.next_year, 2)
        self.make_application().admit(self.this_year)

        with self.assertRaises(SeatsFullError) as caught:
            self.make_application().admit(self.this_year)
        self.assertEqual(caught.exception.total_seats, 1)

        self.assertTrue(self.make_application().admit(self.next_year))
        self.assertEqual((self.seats(self.this_year).filled, self.seats(self.this_year).available), (1, 0))
        self.assertEqual((self.seats(self.next_year).filled, self.seats(self.next_year).available), (1, 1))

    def test_a_year_without_seats_has_no_limit(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 1)
        CourseSeatAllocation.set_seats(self.course, self.next_year, 0)
        for year in (self.next_year, self.next_year, self.last_year, self.last_year):
            self.assertTrue(self.make_application().admit(year))
        self.assertFalse(self.seats(self.next_year).is_tracked)
        self.assertFalse(self.seats(self.next_year).is_full)

    def test_a_stale_copy_cannot_admit_twice(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 5)
        app = self.make_application()
        stale = Application.objects.get(pk=app.pk)
        self.assertTrue(app.admit(self.this_year))
        self.assertFalse(stale.admit(self.next_year))
        app.refresh_from_db()
        self.assertEqual(app.admission_year, self.this_year)
        self.assertEqual(self.seats(self.this_year).filled, 1)
        self.assertEqual(self.seats(self.next_year).filled, 0)

    def test_admit_needs_a_year(self):
        with self.assertRaises(ValueError):
            self.make_application().admit(None)

    def test_unadmit_frees_the_seat_and_allows_another_year(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 1)
        app = self.make_application()
        app.admit(self.this_year)
        self.assertTrue(app.unadmit(user=self.manager))
        self.assertFalse(app.unadmit(user=self.manager))
        self.assertEqual(app.admission_year, self.this_year)  # history is kept
        self.assertEqual(self.seats(self.this_year).available, 1)
        self.assertTrue(app.admit(self.next_year))
        self.assertEqual(app.admission_year, self.next_year)

    def test_change_year_moves_the_seat_and_nothing_else(self):
        CourseSeatAllocation.set_seats(self.course, self.next_year, 1)
        app = self.make_application()
        app.admit(self.this_year, user=self.manager)
        app.refresh_from_db()
        admitted_at = app.admitted_at

        self.assertFalse(app.change_admission_year(self.this_year))
        self.assertTrue(app.change_admission_year(self.next_year))
        app.refresh_from_db()
        self.assertEqual(
            (app.admission_year, app.admitted_at, app.closed_by), (self.next_year, admitted_at, self.manager)
        )
        self.assertEqual(self.seats(self.this_year).filled, 0)
        self.assertEqual(self.seats(self.next_year).filled, 1)

    def test_change_year_into_a_full_year_is_refused(self):
        CourseSeatAllocation.set_seats(self.course, self.next_year, 1)
        self.make_application().admit(self.next_year)
        app = self.make_application()
        app.admit(self.this_year)
        with self.assertRaises(SeatsFullError):
            app.change_admission_year(self.next_year)
        app.refresh_from_db()
        self.assertEqual(app.admission_year, self.this_year)

    def test_change_year_needs_an_admitted_student(self):
        self.assertFalse(self.make_application().change_admission_year(self.next_year))

    def test_database_refuses_an_admitted_row_without_a_year(self):
        app = self.make_application()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Application.objects.filter(pk=app.pk).update(status='Admitted')

    def test_database_refuses_two_seat_rows_for_one_course_and_year(self):
        CourseSeatAllocation.objects.create(course=self.course, academic_year=self.this_year, total_seats=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CourseSeatAllocation.objects.create(course=self.course, academic_year=self.this_year, total_seats=2)

    def test_a_year_with_admitted_students_cannot_be_deleted(self):
        CourseSeatAllocation.set_seats(self.course, self.last_year, 3)
        self.make_application().admit(self.this_year)
        with self.assertRaises(ProtectedError):
            self.this_year.delete()
        self.last_year.delete()  # only seat numbers -> they go with the year
        self.assertFalse(CourseSeatAllocation.objects.filter(total_seats=3).exists())

    def test_admin_form_validation(self):
        app = self.make_application()
        app.status = 'Admitted'
        with self.assertRaisesMessage(ValidationError, 'academic year'):
            app.full_clean(exclude=["referred_by"])

        CourseSeatAllocation.set_seats(self.course, self.this_year, 1)
        app.admission_year = self.this_year
        app.full_clean(exclude=["referred_by"])
        app.save()
        app.full_clean(exclude=["referred_by"])  # re-saving the student who holds the last seat is fine

        second = self.make_application()
        second.status, second.admission_year = 'Admitted', self.this_year
        with self.assertRaisesMessage(ValidationError, 'filled'):
            second.full_clean(exclude=["referred_by"])

    def test_seed_helper_never_overwrites_an_edited_number(self):
        CourseSeatAllocation.set_initial_seats(self.course, 60)
        self.assertEqual(self.seats(self.this_year).total, 60)
        CourseSeatAllocation.set_seats(self.course, self.this_year, 45)
        CourseSeatAllocation.set_initial_seats(self.course, 60)
        self.assertEqual(self.seats(self.this_year).total, 45)

    def test_summaries(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 4)
        CourseSeatAllocation.set_seats(self.other_course, self.next_year, 9)
        self.make_application().admit(self.this_year)
        by_year = seat_summaries_by_year(self.course.id, [self.this_year, self.next_year])
        self.assertEqual((by_year[self.this_year.pk].total, by_year[self.this_year.pk].filled), (4, 1))
        self.assertEqual(by_year[self.next_year.pk].total, 0)
        self.assertEqual(list(college_seat_summaries(self.this_year)), [self.college.id])
        self.assertEqual(college_seat_summaries(None), {})


class EffectiveYearTests(SeatTestCase):
    """An admitted student belongs to the year admitted into, others to the year applied."""

    def ids(self, year):
        return set(Application.objects.filter(academic_year_q(year)).values_list('pk', flat=True))

    def test_filter(self):
        waiting = self.applied_on(self.make_application(), self.this_year.start_date)
        early = self.applied_on(self.make_application(), self.this_year.end_date)
        early.admit(self.next_year)
        removed = self.applied_on(self.make_application(), self.last_year.start_date)
        removed.admit(self.this_year)
        removed.unadmit()

        self.assertEqual(self.ids(self.this_year), {waiting.pk, removed.pk})
        self.assertEqual(self.ids(self.next_year), {early.pk})
        self.assertEqual(self.ids(self.last_year), set())
        self.assertEqual(self.ids(None), {waiting.pk, early.pk, removed.pk})


class CampusManagerViewTests(SeatTestCase):
    def setUp(self):
        super().setUp()
        self.app = self.make_application()
        self.client.force_login(self.manager)

    def admit_url(self, app=None):
        return reverse('campus_manager_admit_student', args=[(app or self.app).pk])

    def list_url(self, year=None):
        url = reverse('campus_manager_course_student_list', args=[self.course.pk])
        return f'{url}?academic_year={year.pk}' if year else url

    def post_endpoints(self):
        return [
            (self.admit_url(), {'admission_year': self.this_year.pk}),
            (reverse('campus_manager_change_admission_year', args=[self.app.pk]), {'admission_year': self.next_year.pk}),
            (reverse('campus_manager_remove_student', args=[self.app.pk]), {}),
            (reverse('campus_manager_update_seats', args=[self.course.pk]),
             {'total_seats': '5', 'view_year': self.this_year.pk}),
        ]

    def assert_untouched(self):
        self.app.refresh_from_db()
        self.assertEqual((self.app.status, self.app.admission_year), ('Applied', None))
        self.assertFalse(CourseSeatAllocation.objects.exists())

    def test_anonymous_and_other_roles_cannot_post(self):
        self.client.logout()
        for url, data in self.post_endpoints():
            self.assertEqual(self.client.post(url, data).status_code, 302, url)
        cre = User.objects.create_user('cre', 'cre@example.com', PASSWORD)
        CREProfile.objects.create(user=cre, is_approved=True)
        self.client.force_login(cre)
        for url, data in self.post_endpoints():
            self.assertEqual(self.client.post(url, data).status_code, 403, url)
        self.assert_untouched()

    def test_another_colleges_manager_gets_404(self):
        self.client.force_login(self.make_manager('outsider', self.other_college))
        for url, data in self.post_endpoints():
            self.assertEqual(self.client.post(url, data).status_code, 404, url)
        self.assertEqual(self.client.get(self.list_url()).status_code, 404)
        self.assert_untouched()

    def test_actions_are_post_only(self):
        for url, _ in self.post_endpoints():
            self.assertEqual(self.client.get(url).status_code, 405, url)

    def test_admit_into_the_chosen_year(self):
        resp = self.client.post(
            self.admit_url(), {'admission_year': self.next_year.pk, 'view_year': self.this_year.pk}
        )
        self.assertRedirects(resp, self.list_url(self.this_year))
        self.app.refresh_from_db()
        self.assertEqual((self.app.status, self.app.admission_year), ('Admitted', self.next_year))

    def test_admit_message_says_where_the_student_went(self):
        resp = self.client.post(
            self.admit_url(), {'admission_year': self.next_year.pk, 'view_year': self.this_year.pk}, follow=True
        )
        (level, message), = self.messages_of(resp)
        self.assertEqual(level, 'success')
        self.assertIn(f'Switch the Academic Year filter to {self.next_year.name}', message)

    def test_admit_rejects_a_missing_or_bad_year(self):
        for value in (None, '', 'abc', '-1', '1.5', '²', '9' * 40, '999999'):
            data = {} if value is None else {'admission_year': value, 'view_year': value}
            resp = self.client.post(self.admit_url(), data, follow=True)
            self.assertEqual(resp.status_code, 200, value)
            self.assertEqual(self.messages_of(resp)[0][0], 'error', value)
        self.assert_untouched()

    def test_admit_into_a_full_year_is_refused(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 1)
        self.make_application().admit(self.this_year)
        resp = self.client.post(self.admit_url(), {'admission_year': self.this_year.pk}, follow=True)
        (level, message), = self.messages_of(resp)
        self.assertEqual(level, 'error')
        self.assertIn('No seats left', message)
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, 'Applied')

    def test_double_submit_admits_once(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 3)
        for _ in range(2):
            self.client.post(self.admit_url(), {'admission_year': self.this_year.pk})
        self.assertEqual(self.seats(self.this_year).filled, 1)

    def test_change_year_and_remove(self):
        self.app.admit(self.this_year)
        url = reverse('campus_manager_change_admission_year', args=[self.app.pk])
        self.client.post(url, {'admission_year': self.next_year.pk})
        self.app.refresh_from_db()
        self.assertEqual(self.app.admission_year, self.next_year)

        resp = self.client.post(reverse('campus_manager_remove_student', args=[self.app.pk]), follow=True)
        self.assertIn(self.next_year.name, self.messages_of(resp)[0][1])
        self.assertEqual(self.seats(self.next_year).filled, 0)

    def test_update_seats_changes_only_the_year_on_screen(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 40)
        # The session filter says "this year"; the form was rendered for next year.
        self.client.get(self.list_url(self.this_year))
        url = reverse('campus_manager_update_seats', args=[self.course.pk])
        resp = self.client.post(url, {'total_seats': '55', 'view_year': self.next_year.pk})
        self.assertRedirects(resp, self.list_url(self.next_year))
        self.assertEqual(self.seats(self.next_year).total, 55)
        self.assertEqual(self.seats(self.this_year).total, 40)

    def test_update_seats_rejects_bad_input(self):
        url = reverse('campus_manager_update_seats', args=[self.course.pk])
        for value in ('', 'abc', '-1', '2.5', '10001', '9' * 40):
            resp = self.client.post(url, {'total_seats': value, 'view_year': self.this_year.pk}, follow=True)
            self.assertEqual(self.messages_of(resp)[0][0], 'error', value)
        resp = self.client.post(url, {'total_seats': '5'}, follow=True)  # no year at all
        self.assertEqual(self.messages_of(resp)[0][0], 'error')
        self.assert_untouched()

    def test_lowering_seats_below_filled_warns_and_blocks(self):
        for _ in range(2):
            self.make_application().admit(self.this_year)
        url = reverse('campus_manager_update_seats', args=[self.course.pk])
        resp = self.client.post(url, {'total_seats': '1', 'view_year': self.this_year.pk}, follow=True)
        self.assertEqual(self.messages_of(resp)[0][0], 'warning')
        self.assertContains(resp, 'bg-amber-50')
        with self.assertRaises(SeatsFullError):
            self.app.admit(self.this_year)

    def test_course_page_states(self):
        resp = self.client.get(self.list_url(self.this_year))
        self.assertContains(resp, 'are not set, so admissions for this year have no limit')
        self.assertContains(resp, 'id="year-dialog"')
        self.assertContains(resp, f'<option value="{self.next_year.pk}"')

        CourseSeatAllocation.set_seats(self.course, self.this_year, 1)
        resp = self.client.get(self.list_url(self.next_year))
        self.assertContains(resp, f'({self.this_year.name} had 1 seats.)')

        self.app.admit(self.this_year)
        resp = self.client.get(self.list_url(self.this_year))
        self.assertContains(resp, 'This course is full for')
        self.assertContains(resp, f'Admitted {self.this_year.name}')
        self.assertContains(resp, 'data-year-dialog="move"')

    def test_admitted_student_is_listed_under_the_admission_year(self):
        self.app.admit(self.next_year)
        self.assertNotContains(self.client.get(self.list_url(self.this_year)), self.app.student.email)
        self.assertContains(self.client.get(self.list_url(self.next_year)), self.app.student.email)

    def test_course_page_without_any_academic_year(self):
        AcademicYear.objects.all().delete()
        resp = self.client.get(self.list_url())
        self.assertContains(resp, 'No academic year has been set up yet')
        self.assertContains(resp, 'disabled title="No academic year has been set up"')

    def test_huge_year_in_the_url_does_not_crash(self):
        self.assertEqual(self.client.get(self.list_url() + '?academic_year=' + '9' * 40).status_code, 200)

    def test_dashboard_numbers_and_query_count(self):
        CourseSeatAllocation.set_seats(self.course, self.this_year, 3)
        self.app.admit(self.this_year)
        url = reverse('campus_manager_dashboard') + f'?academic_year={self.this_year.pk}'
        resp = self.client.get(url)
        data, = resp.context['courses_data']
        self.assertEqual((data['seats'].available, data['seats'].total, data['total']), (2, 3, 1))
        self.assertContains(resp, f'Admitted {self.this_year.name}')

        with CaptureQueriesContext(connection) as one_course:
            self.client.get(url)
        for i in range(8):
            course = Course.objects.create(college=self.college, name=f'C{i}', description='d')
            CourseSeatAllocation.set_seats(course, self.this_year, 10)
            self.make_application(course).admit(self.this_year)
        with CaptureQueriesContext(connection) as nine_courses:
            self.client.get(url)
        self.assertEqual(len(nine_courses), len(one_course))

    def test_export_has_admission_columns(self):
        self.app.admit(self.next_year)
        resp = self.client.get(reverse('campus_manager_export_csv') + f'?academic_year={self.next_year.pk}')
        header, row = list(csv.reader(io.StringIO(resp.content.decode())))
        self.assertEqual(header[-2:], ['Admission Status', 'Admitted Academic Year'])
        self.assertEqual(row[-2:], ['Admitted', self.next_year.name])


class OtherPortalTests(SeatTestCase):
    def setUp(self):
        super().setUp()
        CourseSeatAllocation.set_seats(self.course, self.this_year, 4)
        CourseSeatAllocation.set_seats(self.course, self.next_year, 10)
        self.app = self.make_application()
        self.app.admit(self.this_year)
        self.boss = User.objects.create_superuser('boss', 'boss@example.com', PASSWORD)
        self.client.force_login(self.boss)

    def get(self, name, *args, year=None):
        url = reverse(name, args=args)
        resp = self.client.get(f'{url}?academic_year={(year or self.this_year).pk}')
        self.assertEqual(resp.status_code, 200, name)
        return resp

    def test_super_admin_pages(self):
        self.get('admin_dashboard')
        self.get('admin_college_list')
        resp = self.get('admin_college_detail', self.college.pk)
        self.assertContains(resp, '3 / 4')
        resp = self.get('admin_college_detail', self.college.pk, year=self.next_year)
        self.assertContains(resp, '10 / 10')
        resp = self.get('admin_course_student_list', self.course.pk)
        self.assertContains(resp, f'Admitted {self.this_year.name}')
        self.assertEqual((resp.context['seats'].available, resp.context['seats'].total), (3, 4))
        self.assertContains(self.get('admin_student_detail', self.app.pk), 'Admitted Into')
        resp = self.get('admin_export_csv')
        self.assertIn(f'Admitted,{self.this_year.name}', resp.content.decode())

    def test_finance_dashboard(self):
        user = User.objects.create_user('fin', 'fin@example.com', PASSWORD)
        FinanceProfile.objects.create(user=user)
        self.client.force_login(user)
        self.get('finance_dashboard')

    def test_executive_dashboard_uses_the_selected_years_seats(self):
        user = User.objects.create_user('exe', 'exe@example.com', PASSWORD)
        ExecutiveProfile.objects.create(cre_profile=CREProfile.objects.create(user=user, is_approved=True))
        self.client.force_login(user)
        resp = self.get('executive_dashboard')
        self.assertEqual((resp.context['occupied_seats'], resp.context['total_seats']), (1, 4))
        self.assertContains(resp, 'Seats not set')  # the college with none
        resp = self.get('executive_dashboard', year=self.next_year)
        self.assertEqual((resp.context['occupied_seats'], resp.context['total_seats']), (0, 10))

    def test_cre_dashboard(self):
        user = User.objects.create_user('cre', 'cre@example.com', PASSWORD)
        CREProfile.objects.create(user=user, is_approved=True)
        self.client.force_login(user)
        self.get('cre_dashboard')

    def test_django_admin_seat_screens(self):
        allocation = CourseSeatAllocation.objects.get(academic_year=self.this_year)
        for url in (
            reverse('admin:admission_system_courseseatallocation_changelist'),
            reverse('admin:admission_system_courseseatallocation_change', args=[allocation.pk]),
            reverse('admin:admission_system_courseseatallocation_add'),
            reverse('admin:admission_system_course_changelist'),
            reverse('admin:admission_system_course_change', args=[self.course.pk]),
            reverse('admin:admission_system_application_changelist'),
            reverse('admin:admission_system_application_change', args=[self.app.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class SeatMigrationTests(TransactionTestCase):
    """0027-0029 carry existing seat numbers and admissions over, and back."""

    before = [('admission_system', '0026_course_category')]
    after = [('admission_system', '0029_remove_course_seat_counters')]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def seed_old_data(self, apps, with_years=True):
        College_ = apps.get_model('admission_system', 'College')
        Course_ = apps.get_model('admission_system', 'Course')
        Student_ = apps.get_model('admission_system', 'Student')
        Application_ = apps.get_model('admission_system', 'Application')
        Year = apps.get_model('admission_system', 'AcademicYear')

        first = this_intake()
        if with_years:
            for y in (first - 1, first):
                Year.objects.create(
                    name=f'{y}-{y + 1}', start_date=datetime.date(y, 6, 1), end_date=datetime.date(y + 1, 5, 31)
                )
        college = College_.objects.create(name='Old', slug='old', description='d', website_content='x')
        course = Course_.objects.create(college=college, name='BBA', description='d', total_seats=60, occupied_seats=9)
        rows = {}
        for i, (status, applied) in enumerate([
            ('Admitted', datetime.date(first - 1, 7, 1)),
            ('Admitted', datetime.date(first, 7, 1)),
            ('Admitted', datetime.date(first - 5, 7, 1)),  # before any configured year
            ('Removed', datetime.date(first - 1, 7, 1)),
            ('Applied', datetime.date(first - 1, 7, 1)),
        ]):
            student = Student_.objects.create(name=f's{i}', email=f'm{i}@example.com', phone=f'8000{i}')
            app = Application_.objects.create(student=student, college=college, course=course, status=status)
            moment = timezone.make_aware(datetime.datetime.combine(applied, datetime.time(12, 0)))
            Application_.objects.filter(pk=app.pk).update(applied_at=moment)
            rows[i] = app.pk
        return course.pk, rows, first

    def test_forwards_and_backwards(self):
        course_id, rows, first = self.seed_old_data(self.migrate(self.before))

        apps = self.migrate(self.after)
        Application_ = apps.get_model('admission_system', 'Application')
        Allocation = apps.get_model('admission_system', 'CourseSeatAllocation')
        year_of = {
            i: getattr(Application_.objects.get(pk=pk).admission_year, 'name', None) for i, pk in rows.items()
        }
        previous, current = f'{first - 1}-{first}', f'{first}-{first + 1}'
        # Row 2 applied before any configured year: falls back to the current one.
        self.assertEqual(year_of, {0: previous, 1: current, 2: current, 3: previous, 4: None})
        self.assertEqual(
            list(Allocation.objects.values_list('course_id', 'academic_year__name', 'total_seats')),
            [(course_id, current, 60)],
        )

        apps = self.migrate(self.before)
        course = apps.get_model('admission_system', 'Course').objects.get(pk=course_id)
        self.assertEqual((course.total_seats, course.occupied_seats), (60, 3))

    def test_without_any_academic_year_one_is_created(self):
        _, rows, first = self.seed_old_data(self.migrate(self.before), with_years=False)
        apps = self.migrate(self.after)
        year = apps.get_model('admission_system', 'AcademicYear').objects.get()
        self.assertEqual(year.name, f'{first}-{first + 1}')
        admitted = apps.get_model('admission_system', 'Application').objects.filter(status='Admitted')
        self.assertEqual({a.admission_year_id for a in admitted}, {year.pk})


@skipUnless(connection.vendor == 'postgresql', 'needs real row locks (PostgreSQL)')
class ConcurrentAdmitTests(TransactionTestCase):
    """Many managers clicking "Admit" at the same instant."""

    WORKERS = 12

    def setUp(self):
        self.year = june_year(this_intake())
        self.other_year = june_year(this_intake() + 1)
        college = College.objects.create(name='Alpha', slug='alpha', description='d', website_content='x')
        self.course = Course.objects.create(college=college, name='BBA', description='d')
        self.applications = []
        for i in range(self.WORKERS):
            student = Student.objects.create(name=f'c{i}', email=f'c{i}@example.com', phone=f'7000{i:05d}')
            self.applications.append(
                Application.objects.create(student=student, college=college, course=self.course).pk
            )

    def run_together(self, jobs):
        barrier = threading.Barrier(len(jobs))
        results = []

        def work(job):
            try:
                barrier.wait(timeout=30)
                results.append(job())
            except SeatsFullError:
                results.append('full')
            except Exception as exc:  # surfaced by the assertions below
                results.append(repr(exc))
            finally:
                connections['default'].close()

        threads = [threading.Thread(target=work, args=(job,)) for job in jobs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        return results

    def test_the_last_seats_are_never_oversold(self):
        CourseSeatAllocation.set_seats(self.course, self.year, 3)
        results = self.run_together([
            (lambda pk=pk: Application.objects.get(pk=pk).admit(self.year)) for pk in self.applications
        ])
        self.assertEqual(sorted(map(str, results)), ['True'] * 3 + ['full'] * (self.WORKERS - 3))
        self.assertEqual(seat_summaries([self.course.pk], self.year)[self.course.pk].filled, 3)

    def test_one_student_is_admitted_only_once(self):
        pk = self.applications[0]
        results = self.run_together([
            (lambda year=year: Application.objects.get(pk=pk).admit(year))
            for year in [self.year, self.other_year] * 4
        ])
        self.assertEqual(sorted(map(str, results)), ['False'] * 7 + ['True'])

    def test_moving_and_admitting_share_the_same_seat_limit(self):
        CourseSeatAllocation.set_seats(self.course, self.other_year, 2)
        movers, newcomers = self.applications[:4], self.applications[4:8]
        for pk in movers:
            Application.objects.get(pk=pk).admit(self.year)
        results = self.run_together(
            [(lambda pk=pk: Application.objects.get(pk=pk).change_admission_year(self.other_year)) for pk in movers]
            + [(lambda pk=pk: Application.objects.get(pk=pk).admit(self.other_year)) for pk in newcomers]
        )
        self.assertEqual(sorted(map(str, results)), ['True'] * 2 + ['full'] * 6)
