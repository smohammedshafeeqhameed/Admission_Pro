"""
Every page that shows the Academic Year dropdown must only show records of the
selected year.

    python manage.py test admission_system
"""
import datetime
import io
from decimal import Decimal
from tempfile import TemporaryDirectory
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import get_resolver, reverse
from django.utils import timezone
from PIL import Image

from .models import (
    AcademicYear, Application, CREProfile, ExecutiveProfile, FinanceProfile,
)
from .test_seats import PASSWORD, SeatTestCase
from .views import AcademicYearFilterMixin

class YearScopeTestCase(SeatTestCase):
    """One admitted, referred student per academic year, all in the same course."""

    def setUp(self):
        super().setUp()
        self.boss = User.objects.create_superuser('boss', 'boss@example.com', PASSWORD)
        self.finance = User.objects.create_user('fin', 'fin@example.com', PASSWORD)
        FinanceProfile.objects.create(user=self.finance)

        exec_user = User.objects.create_user('exec', 'exec@example.com', PASSWORD)
        exec_cre = CREProfile.objects.create(user=exec_user, is_approved=True)
        ExecutiveProfile.objects.create(cre_profile=exec_cre)
        self.executive = exec_user

        cre_user = User.objects.create_user('partner', 'partner@example.com', PASSWORD)
        self.cre = CREProfile.objects.create(user=cre_user, is_approved=True)
        self.cre.allocated_colleges.add(self.college)

        self.old = self.referred(self.last_year, 'Oldbatch')
        self.new = self.referred(self.this_year, 'Newbatch')

    def referred(self, year, name, commission='Not Applied', amount=None):
        """An application admitted into `year`, at the given commission stage."""
        app = self.make_application(referred_by=self.cre, payment_status='Success', amount_paid=1500)
        app.student.name = f'{name} Student'
        app.student.save(update_fields=['name'])
        self.applied_on(app, year.start_date + datetime.timedelta(days=30))
        self.assertTrue(app.admit(year, user=self.manager))
        if commission != 'Not Applied':
            self.move_to(app, commission, amount or Decimal('1000'))
        return app

    def move_to(self, app, status, amount=Decimal('1000')):
        now = timezone.now()
        fields = {'commission_status': status, 'eligible_for_commission': True,
                  'commission_applied_at': now, 'commission_amount': amount}
        if status != 'Pending':
            fields['commission_reviewed_at'] = now
        if status in ('Approved', 'Settled'):
            fields['commission_executive_reviewed_at'] = now
        if status == 'Settled':
            fields['commission_settled_at'] = now
        Application.objects.filter(pk=app.pk).update(**fields)
        app.refresh_from_db()

    def get(self, user, name, year, *args, **params):
        self.client.force_login(user)
        response = self.client.get(reverse(name, args=args), {'academic_year': year.pk, **params})
        self.assertEqual(response.status_code, 200, name)
        return response

    def assert_only(self, response, expected, hidden, where):
        body = response.content.decode()
        for app in expected:
            self.assertIn(app.student.name, body, f'{where}: should list {app.student.name}')
        for app in hidden:
            self.assertNotIn(app.student.name, body, f'{where}: must not list {app.student.name}')


class CommissionPagesTests(YearScopeTestCase):
    """The reported bug: the same students under both academic years."""

    def assert_split(self, status, user, name, *args):
        self.move_to(self.old, status)
        self.move_to(self.new, status)
        self.assert_only(self.get(user, name, self.this_year, *args), [self.new], [self.old], f'{name} {status}')
        self.assert_only(self.get(user, name, self.last_year, *args), [self.old], [self.new], f'{name} {status}')

    def test_finance_commission_desk_every_section(self):
        for status in ('Pending', 'Finance Approved', 'Approved', 'Settled', 'Rejected'):
            with self.subTest(status=status):
                self.assert_split(status, self.finance, 'finance_commission_dashboard')

    def test_executive_commission_cre_detail_every_section(self):
        for status in ('Finance Approved', 'Approved', 'Settled', 'Rejected'):
            with self.subTest(status=status):
                self.assert_split(status, self.executive, 'executive_commission_cre_detail', self.cre.pk)

    def test_finance_cards_count_the_selected_year_only(self):
        self.move_to(self.old, 'Settled')
        self.move_to(self.new, 'Pending')
        context = self.get(self.finance, 'finance_commission_dashboard', self.this_year).context
        self.assertEqual(context['pending_commission_count'], 1)
        self.assertEqual(context['settled_commission_count'], 0)
        context = self.get(self.finance, 'finance_commission_dashboard', self.last_year).context
        self.assertEqual(context['pending_commission_count'], 0)
        self.assertEqual(context['settled_commission_count'], 1)

    def test_finance_cards_follow_the_college_filter(self):
        self.move_to(self.new, 'Settled')
        context = self.get(self.finance, 'finance_commission_dashboard', self.this_year,
                           college=self.other_college.pk).context
        self.assertEqual(context['settled_commission_count'], 0)

    def test_junk_college_parameter_is_404_not_500(self):
        for name in ('finance_commission_dashboard', 'finance_dashboard'):
            self.client.force_login(self.finance)
            for junk in ('abc', '999999', '1' * 40):
                with self.subTest(name=name, junk=junk):
                    self.assertEqual(self.client.get(reverse(name), {'college': junk}).status_code, 404)

    def test_executive_desk_totals_follow_the_year(self):
        self.move_to(self.old, 'Finance Approved', Decimal('700'))
        self.move_to(self.new, 'Finance Approved', Decimal('900'))
        for year, total in ((self.last_year, 700), (self.this_year, 900)):
            context = self.get(self.executive, 'executive_commission_dashboard', year).context
            self.assertEqual(context['awaiting_app_count'], 1)
            self.assertEqual(context['awaiting_total_amount'], total)
            [row] = context['cre_rows']
            self.assertEqual((row.awaiting_count, row.awaiting_total), (1, total))

    def test_requests_waiting_in_other_years_are_pointed_out(self):
        self.move_to(self.old, 'Pending')
        response = self.get(self.finance, 'finance_commission_dashboard', self.this_year)
        self.assertEqual(response.context['other_year_waiting'], [(self.last_year, 1)])
        self.assertContains(response, f'?academic_year={self.last_year.pk}')
        self.assertEqual(
            self.get(self.finance, 'finance_commission_dashboard', self.last_year).context['other_year_waiting'], [])

        self.move_to(self.old, 'Approved')  # ready to settle still needs Finance
        context = self.get(self.finance, 'finance_commission_dashboard', self.this_year).context
        self.assertEqual(context['other_year_waiting'], [(self.last_year, 1)])

        self.move_to(self.old, 'Finance Approved')
        self.assertEqual(
            self.get(self.finance, 'finance_commission_dashboard', self.this_year).context['other_year_waiting'], [])
        for name, args in (('executive_commission_dashboard', ()),
                           ('executive_commission_cre_detail', (self.cre.pk,)),
                           ('executive_dashboard', ())):
            with self.subTest(name=name):
                response = self.get(self.executive, name, self.this_year, *args)
                self.assertEqual(response.context['other_year_waiting'], [(self.last_year, 1)])
                self.assertContains(response, f'?academic_year={self.last_year.pk}')

    def test_executive_tile_matches_the_desk(self):
        self.move_to(self.old, 'Finance Approved')
        for year, expected in ((self.this_year, 0), (self.last_year, 1)):
            tile = self.get(self.executive, 'executive_dashboard', year).context
            desk = self.get(self.executive, 'executive_commission_dashboard', year).context
            self.assertEqual(tile['awaiting_executive_commission_count'], expected)
            self.assertEqual(desk['awaiting_app_count'], expected)


class ActivityFeedTests(YearScopeTestCase):
    def feed(self, year):
        return [item['text'] for item in
                self.get(self.executive, 'executive_dashboard', year).context['activity']]

    def test_feed_shows_the_selected_year_only(self):
        self.move_to(self.old, 'Pending')
        self.move_to(self.new, 'Pending')
        self.move_to(self.old, 'Finance Approved')
        self.move_to(self.new, 'Finance Approved')
        this_year, last_year = ' '.join(self.feed(self.this_year)), ' '.join(self.feed(self.last_year))
        self.assertIn('Newbatch', this_year)
        self.assertNotIn('Oldbatch', this_year)
        self.assertIn('Oldbatch', last_year)
        self.assertNotIn('Newbatch', last_year)

    def test_commission_wording_matches_its_stage(self):
        expected = {
            'Finance Approved': 'Commission approved by Finance for',
            'Approved': 'Commission given final approval for',
            'Settled': 'Commission paid for',
            'Rejected': 'Commission rejected for',
        }
        for status, wording in expected.items():
            with self.subTest(status=status):
                self.move_to(self.new, status)
                [text] = [t for t in self.feed(self.this_year) if t.startswith('Commission')]
                self.assertTrue(text.startswith(wording), text)

    def test_reset_commission_is_not_reported_as_rejected(self):
        self.move_to(self.new, 'Finance Approved')
        self.assertTrue(self.new.unadmit(user=self.manager))
        self.assertFalse([t for t in self.feed(self.this_year) if t.startswith('Commission')])


class EveryFilteredPageTests(YearScopeTestCase):
    """
    Walks the URLconf for views that mix in the year filter, so a new page
    cannot show the dropdown without being checked here.
    """

    def pages(self):
        course, college, cre = self.course.pk, self.college.pk, self.cre.pk
        return {
            'AdminDashboardView': (self.boss, 'admin_dashboard', ()),
            'AdminCREDetailView': (self.boss, 'admin_cre_detail', (cre,)),
            'AdminCollegeListView': (self.boss, 'admin_college_list', ()),
            'AdminCollegeDetailView': (self.boss, 'admin_college_detail', (college,)),
            'AdminCourseStudentListView': (self.boss, 'admin_course_student_list', (course,)),
            'AdminExportCSVView': (self.boss, 'admin_export_csv', ()),
            'FinanceDashboardView': (self.finance, 'finance_dashboard', ()),
            'FinanceCommissionDashboardView': (self.finance, 'finance_commission_dashboard', ()),
            'CampusManagerDashboardView': (self.manager, 'campus_manager_dashboard', ()),
            'CampusManagerExportCSVView': (self.manager, 'campus_manager_export_csv', ()),
            'CampusManagerCourseStudentListView': (self.manager, 'campus_manager_course_student_list', (course,)),
            'DashboardView': (self.cre.user, 'cre_dashboard', ()),
            'ExecutiveDashboardView': (self.executive, 'executive_dashboard', ()),
            'ExecutiveCommissionDashboardView': (self.executive, 'executive_commission_dashboard', ()),
            'ExecutiveCommissionCREDetailView': (self.executive, 'executive_commission_cre_detail', (cre,)),
        }

    def filtered_views(self):
        found = set()
        stack = list(get_resolver().url_patterns)
        while stack:
            pattern = stack.pop()
            stack.extend(getattr(pattern, 'url_patterns', []))
            view = getattr(getattr(pattern, 'callback', None), 'view_class', None)
            if view and issubclass(view, AcademicYearFilterMixin):
                found.add(view.__name__)
        return found

    def test_every_filtered_view_is_covered(self):
        self.assertEqual(self.filtered_views(), set(self.pages()))

    def test_no_page_leaks_a_student_from_another_year(self):
        # Each history/queue section must have something to leak.
        for app, year, tag in ((self.old, self.last_year, 'Oldbatch'), (self.new, self.this_year, 'Newbatch')):
            for status in ('Pending', 'Finance Approved', 'Approved', 'Settled', 'Rejected'):
                self.referred(year, f'{tag} {status}', commission=status)
        for view, (user, name, args) in self.pages().items():
            for year, wrong in ((self.this_year, 'Oldbatch'), (self.last_year, 'Newbatch')):
                with self.subTest(view=view, year=year.name):
                    response = self.get(user, name, year, *args)
                    self.assertNotIn(wrong, response.content.decode())

    def test_single_record_page_has_no_year_dropdown(self):
        response = self.get(self.boss, 'admin_student_detail', self.this_year, self.old.pk)
        self.assertNotContains(response, 'academic-year-dropdown')
        self.assertContains(self.get(self.boss, 'admin_dashboard', self.this_year), 'academic-year-dropdown')

    def test_without_any_academic_year_everything_is_shown(self):
        Application.objects.update(admission_year=None, status='Pending')
        Application.objects.update(commission_status='Pending')
        AcademicYear.objects.all().delete()
        self.client.force_login(self.finance)
        response = self.client.get(reverse('finance_commission_dashboard'))
        self.assert_only(response, [self.old, self.new], [], 'no years configured')
        self.assertEqual(response.context['other_year_waiting'], [])


class PaymentVerificationTests(YearScopeTestCase):
    def setUp(self):
        super().setUp()
        self.app = self.make_application(payment_status='Pending Verification')
        self.client.force_login(self.finance)

    def post(self, action='approve', **data):
        response = self.client.post(reverse('finance_verify_payment'),
                                    {'app_id': self.app.pk, 'action': action, **data})
        self.app.refresh_from_db()
        return response

    def test_approve_records_amount_and_sends_one_receipt(self):
        with mock.patch('admission_system.utils.send_payment_slip_email', return_value=True) as send:
            self.assertRedirects(self.post(amount_paid='1250.5'), reverse('finance_dashboard'),
                                 fetch_redirect_response=False)
            self.post(amount_paid='9999')  # double click
        self.assertEqual((self.app.payment_status, self.app.amount_paid), ('Success', Decimal('1250.50')))
        send.assert_called_once()

    def test_a_stale_reject_cannot_overturn_an_approval(self):
        with mock.patch('admission_system.utils.send_payment_slip_email', return_value=True):
            self.post()
        self.post('reject')
        self.assertEqual((self.app.payment_status, self.app.amount_paid), ('Success', Decimal('1500')))

    def test_reject(self):
        self.post('reject')
        self.assertEqual(self.app.payment_status, 'Rejected')

    def test_bad_amount_changes_nothing(self):
        for raw in ('', 'abc', '-1', 'NaN', 'Infinity', '1e20', '100000000'):
            with self.subTest(raw=raw):
                self.assertEqual(self.post(amount_paid=raw).status_code, 302)
                self.assertEqual(self.app.payment_status, 'Pending Verification')

    def test_bad_id_or_action(self):
        url = reverse('finance_verify_payment')
        for app_id in ('', 'abc', '999999', '1' * 40):
            with self.subTest(app_id=app_id):
                self.assertEqual(self.client.post(url, {'app_id': app_id, 'action': 'approve'}).status_code, 404)
        self.post('delete')
        self.assertEqual(self.app.payment_status, 'Pending Verification')

    def test_only_finance_may_verify(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.post().status_code, 403)
        self.assertEqual(self.app.payment_status, 'Pending Verification')

    def test_payments_to_verify_in_other_years_are_pointed_out(self):
        self.applied_on(self.app, self.last_year.start_date)
        response = self.get(self.finance, 'finance_dashboard', self.this_year)
        self.assertEqual(response.context['other_year_waiting'], [(self.last_year, 1)])


class ApplicationFormDownloadTests(YearScopeTestCase):
    """The PDF holds Aadhaar and family details, so ids must not be guessable into it."""

    def download(self, user=None):
        self.client.logout()
        if user:
            self.client.force_login(user)
        return self.client.get(reverse('download_application_pdf', args=[self.old.pk])).status_code

    def test_anonymous_and_unrelated_users_get_404(self):
        outsider = User.objects.create_user('other', 'other@example.com', PASSWORD)
        CREProfile.objects.create(user=outsider, is_approved=True)
        other_manager = self.make_manager('beta-manager', self.other_college)
        for user in (None, outsider, other_manager):
            with self.subTest(user=user):
                self.assertEqual(self.download(user), 404)

    def test_staff_handling_the_application_may_download(self):
        for user in (self.boss, self.finance, self.executive, self.manager, self.cre.user):
            with self.subTest(user=user.username):
                self.assertEqual(self.download(user), 200)

    def test_browser_that_submitted_it_may_download(self):
        session = self.client.session
        session['own_application_ids'] = [self.old.pk]
        session.save()
        url = reverse('download_application_pdf', args=[self.old.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse('download_application_pdf', args=[self.new.pk])).status_code, 404)

    def test_submitting_the_payment_grants_the_download(self):
        cre_id = str(self.cre.cre_id)
        session = self.client.session
        session['pending_student_data'] = {
            'name': 'Walk In', 'email': 'walk@example.com', 'phone': '9111111111',
            **{field: '' for field in (
                'gender', 'aadhar_number', 'blood_group', 'category', 'permanent_address',
                'correspondence_address', 'state', 'city', 'father_name', 'father_mobile',
                'father_occupation', 'mother_name', 'mother_mobile', 'mother_occupation',
                'guardian_name', 'guardian_mobile')},
            'preferred_contact': 'Father',
        }
        session['pending_application_data'] = {'college': self.college.pk, 'course': self.course.pk,
                                               'referred_by': self.cre.pk, 'addon_course': '', 'source': ''}
        session['pending_college_slug'] = self.college.slug
        session['pending_username'] = self.cre.user.username
        session['pending_cre_id'] = cre_id
        session.save()
        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media,
            STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                      'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
        ):
            image = io.BytesIO()
            Image.new('RGB', (4, 4)).save(image, 'PNG')
            response = self.client.post(reverse('manual_payment'), {
                'transaction_id': '123456789012',
                'payment_screenshot': SimpleUploadedFile('proof.png', image.getvalue(), 'image/png'),
            })
            self.assertEqual(response.status_code, 200)
            app = response.context['app']
            url = reverse('download_application_pdf', args=[app.pk])
            self.assertContains(response, url)
            self.assertEqual(self.client.get(url).status_code, 200)


class DeletedReviewerTests(YearScopeTestCase):
    """Reviewer foreign keys are SET_NULL; the history must still render."""

    def test_history_renders_without_the_reviewer_account(self):
        self.move_to(self.new, 'Settled')  # no reviewed_by, as after deleting that user
        self.get(self.finance, 'finance_commission_dashboard', self.this_year)
        self.get(self.executive, 'executive_commission_cre_detail', self.this_year, self.cre.pk)
        self.get(self.executive, 'executive_dashboard', self.this_year)
