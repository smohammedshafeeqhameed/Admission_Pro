"""
Tests for the Admin Dashboard "Staff Users" feature (assign the Campus
Manager / Finance / Executive role to an EXISTING user, picked from a
dropdown) and for the routing it must not disturb.

Run ONLY this module:

    python manage.py test admission_system.tests

(Don't run a bare `python manage.py test`: Django's discovery would also
import the loose test_*.py scripts in the project root and the UTF-16
admission_system/test_view.py, which are scripts, not test cases.)
"""
from unittest import mock

from django.contrib.admin.models import LogEntry, CHANGE
from django.contrib.auth.models import User
from django.test import TestCase, Client
from django.urls import reverse

from .models import (
    College, CREProfile, FinanceProfile, CampusManagerProfile, ExecutiveProfile,
)

PASSWORD = 'Tr1cky-Horse-Battery-77'


def make_college(name='Test College', slug='test-college'):
    return College.objects.create(
        name=name, slug=slug, description='d', website_content='<p>x</p>',
    )


def payload(user, role, **extra):
    data = {'user': user.pk, 'role': role}
    data.update(extra)
    return data


class AdminDashboardButtonTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('boss', 'boss@example.com', PASSWORD)
        self.client.force_login(self.admin)

    def test_system_settings_button_removed_and_staff_link_present(self):
        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'href="/admin/"')
        self.assertNotContains(resp, 'System Admin')
        self.assertContains(resp, reverse('admin_staff_users'))

    def test_existing_admin_dashboard_actions_still_work(self):
        self.assertEqual(self.client.get(reverse('admin_college_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin_export_csv') + '?type=students').status_code, 200)
        cre_user = User.objects.create_user('cre1', 'cre1@example.com', PASSWORD)
        cre = CREProfile.objects.create(user=cre_user)
        resp = self.client.post(reverse('admin_approve_cre'), {'cre_id': cre.id, 'action': 'approve'})
        self.assertRedirects(resp, reverse('admin_dashboard'))
        cre.refresh_from_db()
        self.assertTrue(cre.is_approved)

    def test_django_admin_site_itself_is_unchanged(self):
        # Only the button was removed - /admin/ still works for superusers.
        self.assertEqual(self.client.get('/admin/').status_code, 200)


class StaffUserAccessControlTests(TestCase):
    """Only a superuser may list or assign staff roles."""

    def setUp(self):
        self.college = make_college()
        self.cre = User.objects.create_user('cre', 'cre@example.com', PASSWORD)
        CREProfile.objects.create(user=self.cre, is_approved=True)
        self.fin = User.objects.create_user('fin', 'fin@example.com', PASSWORD)
        FinanceProfile.objects.create(user=self.fin)
        self.cm = User.objects.create_user('cm', 'cm@example.com', PASSWORD)
        CampusManagerProfile.objects.create(user=self.cm, college=self.college)
        self.exe = User.objects.create_user('exe', 'exe@example.com', PASSWORD)
        ExecutiveProfile.objects.create(cre_profile=CREProfile.objects.create(user=self.exe, is_approved=True))
        self.plain = User.objects.create_user('plain', 'plain@example.com', PASSWORD)
        self.staff_not_super = User.objects.create_user('staffy', 's@example.com', PASSWORD, is_staff=True)
        self.target = User.objects.create_user('target', 't@example.com', PASSWORD)

    def _forbidden_users(self):
        return [self.cre, self.fin, self.cm, self.exe, self.plain, self.staff_not_super]

    def test_anonymous_is_redirected_to_login(self):
        for name in ('admin_staff_users', 'admin_staff_user_add'):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse('login'), resp.url)

    def test_non_superusers_cannot_view_or_assign(self):
        for user in self._forbidden_users():
            self.client.force_login(user)
            for name in ('admin_staff_users', 'admin_staff_user_add'):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403, f'{user.username} GET {name}')
            # privilege-escalation attempts: grant someone (or yourself) a role
            for victim in (self.target, user):
                resp = self.client.post(reverse('admin_staff_user_add'), payload(victim, 'finance'))
                self.assertEqual(resp.status_code, 403, f'{user.username} POST')
        self.assertFalse(FinanceProfile.objects.filter(user=self.target).exists())
        self.assertFalse(FinanceProfile.objects.filter(user=self.plain).exists())
        self.assertFalse(hasattr(User.objects.get(pk=self.cre.pk), 'finance_profile'))

    def test_csrf_is_enforced(self):
        admin = User.objects.create_superuser('boss', 'boss@example.com', PASSWORD)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(admin)
        resp = strict.post(reverse('admin_staff_user_add'), payload(self.target, 'finance'))
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(FinanceProfile.objects.filter(user=self.target).exists())


class AssignStaffRoleTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('boss', 'boss@example.com', PASSWORD)
        self.client.force_login(self.admin)
        self.college = make_college()
        self.url = reverse('admin_staff_user_add')
        self.person = User.objects.create_user('person', 'person@example.com', PASSWORD,
                                               first_name='Pat', last_name='Person')

    # ---- the dropdown -----------------------------------------------------
    def test_form_page_renders_with_existing_users_in_dropdown(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Add Staff User')
        self.assertContains(resp, 'person')            # the existing user is selectable
        self.assertContains(resp, self.college.name)
        # no "create a new account" fields any more
        for gone in ('password', 'confirm_password', 'username', 'email'):
            self.assertNotIn(gone, resp.context['form'].fields)

    def test_dropdown_excludes_superusers_and_disabled_accounts(self):
        User.objects.create_user('disabled', 'd@example.com', PASSWORD, is_active=False)
        qs = self.client.get(self.url).context['form'].fields['user'].queryset
        names = set(qs.values_list('username', flat=True))
        self.assertIn('person', names)
        self.assertNotIn('boss', names)       # superuser
        self.assertNotIn('disabled', names)   # inactive

    def test_dropdown_label_shows_existing_roles(self):
        CREProfile.objects.create(user=self.person)
        resp = self.client.get(self.url)
        self.assertContains(resp, 'person (Pat Person) - person@example.com')
        self.assertContains(resp, '[CRE]')

    # ---- assigning each role ---------------------------------------------
    def test_assign_campus_manager(self):
        resp = self.client.post(self.url, payload(self.person, 'campus_manager',
                                                  college=self.college.pk, phone='9876543210'))
        self.assertRedirects(resp, reverse('admin_staff_users'))
        p = User.objects.get(pk=self.person.pk).campus_manager_profile
        self.assertEqual(p.college, self.college)
        self.assertEqual(p.phone, '9876543210')

    def test_assign_finance(self):
        self.client.post(self.url, payload(self.person, 'finance'))
        user = User.objects.get(pk=self.person.pk)
        self.assertTrue(hasattr(user, 'finance_profile'))
        self.assertFalse(hasattr(user, 'campus_manager_profile'))
        self.assertFalse(hasattr(user, 'cre_profile'))   # no CRE profile invented for finance

    def test_assign_executive_to_user_without_cre_profile_creates_approved_one(self):
        self.client.post(self.url, payload(self.person, 'executive', title='Director of Operations'))
        user = User.objects.get(pk=self.person.pk)
        self.assertTrue(user.cre_profile.is_approved)
        self.assertEqual(user.cre_profile.executive_profile.title, 'Director of Operations')

    def test_assign_executive_to_existing_cre_reuses_their_cre_profile(self):
        cre = CREProfile.objects.create(user=self.person, is_approved=False)
        original_cre_id = cre.cre_id
        self.client.post(self.url, payload(self.person, 'executive'))
        user = User.objects.get(pk=self.person.pk)
        self.assertEqual(CREProfile.objects.filter(user=user).count(), 1)
        self.assertEqual(user.cre_profile.cre_id, original_cre_id)      # referral links keep working
        self.assertFalse(user.cre_profile.is_approved)                  # unchanged
        self.assertTrue(hasattr(user.cre_profile, 'executive_profile'))

    def test_existing_cre_can_be_made_finance_and_keeps_cre_profile(self):
        CREProfile.objects.create(user=self.person, is_approved=True)
        self.client.post(self.url, payload(self.person, 'finance'))
        user = User.objects.get(pk=self.person.pk)
        self.assertTrue(hasattr(user, 'finance_profile'))
        self.assertTrue(hasattr(user, 'cre_profile'))

    def test_assignment_never_changes_privileges_or_password(self):
        before_hash = User.objects.get(pk=self.person.pk).password
        for role in ('finance',):
            self.client.post(self.url, payload(self.person, role))
        user = User.objects.get(pk=self.person.pk)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.is_active)
        self.assertEqual(user.password, before_hash)
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(User.objects.count(), 2)   # nobody new was created

    def test_success_message_and_listing(self):
        resp = self.client.post(self.url, payload(self.person, 'finance'), follow=True)
        self.assertContains(resp, 'person is now a Finance Manager')
        self.assertContains(resp, 'Finance Manager')

    def test_audit_log_entry_written(self):
        self.client.post(self.url, payload(self.person, 'finance'))
        entry = LogEntry.objects.get(object_id=str(self.person.pk))
        self.assertEqual(entry.user, self.admin)
        self.assertEqual(entry.action_flag, CHANGE)
        self.assertIn('Finance Manager', entry.change_message)

    # ---- validation -------------------------------------------------------
    def _assert_rejected(self, data, field):
        resp = self.client.post(self.url, data)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(field, resp.context['form'].errors)
        self.assertFalse(FinanceProfile.objects.exists())
        self.assertFalse(CampusManagerProfile.objects.exists())
        self.assertFalse(ExecutiveProfile.objects.exists())
        return resp

    def test_user_and_role_required_and_validated(self):
        self._assert_rejected({'role': 'finance'}, 'user')
        self._assert_rejected({'user': 999999, 'role': 'finance'}, 'user')       # not a real user
        self._assert_rejected(payload(self.person, ''), 'role')
        self._assert_rejected(payload(self.person, 'superuser'), 'role')

    def test_superuser_and_inactive_users_cannot_be_assigned(self):
        self._assert_rejected(payload(self.admin, 'finance'), 'user')
        dead = User.objects.create_user('dead', 'dead@example.com', PASSWORD, is_active=False)
        self._assert_rejected(payload(dead, 'finance'), 'user')

    def test_campus_manager_requires_college(self):
        self._assert_rejected(payload(self.person, 'campus_manager'), 'college')

    def test_invalid_phone(self):
        self._assert_rejected(payload(self.person, 'finance', phone='12ab'), 'phone')

    def test_user_can_hold_only_one_staff_role(self):
        FinanceProfile.objects.create(user=self.person)
        for role in ('finance', 'campus_manager', 'executive'):
            resp = self.client.post(self.url, payload(self.person, role, college=self.college.pk))
            self.assertEqual(resp.status_code, 200)
            self.assertIn('user', resp.context['form'].errors, role)
        self.assertFalse(CampusManagerProfile.objects.exists())
        self.assertFalse(ExecutiveProfile.objects.exists())
        self.assertEqual(FinanceProfile.objects.count(), 1)

    def test_existing_executive_cannot_also_become_campus_manager(self):
        ExecutiveProfile.objects.create(cre_profile=CREProfile.objects.create(user=self.person))
        resp = self.client.post(self.url, payload(self.person, 'campus_manager', college=self.college.pk))
        self.assertIn('user', resp.context['form'].errors)
        self.assertFalse(CampusManagerProfile.objects.exists())

    def test_no_partial_records_if_executive_profile_creation_fails(self):
        with mock.patch.object(ExecutiveProfile.objects, 'create', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.client.post(self.url, payload(self.person, 'executive'))
        self.assertFalse(CREProfile.objects.filter(user=self.person).exists())   # rolled back


class AssignedRolesRouteCorrectlyTests(TestCase):
    """A role assigned from the dashboard must route exactly like one added
    through /admin/ used to."""

    def setUp(self):
        self.admin = User.objects.create_superuser('boss', 'boss@example.com', PASSWORD)
        self.college = make_college()
        self.person = User.objects.create_user('person', 'person@example.com', PASSWORD)

    def _assign_then_login(self, role, **extra):
        self.client.force_login(self.admin)
        self.client.post(reverse('admin_staff_user_add'), payload(self.person, role, **extra))
        self.client.logout()
        return self.client.post(reverse('login'), {'username': 'person', 'password': PASSWORD})

    def test_campus_manager_login_and_dashboard(self):
        resp = self._assign_then_login('campus_manager', college=self.college.pk)
        self.assertRedirects(resp, reverse('campus_manager_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('campus_manager_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin_dashboard')).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin_staff_user_add')).status_code, 403)

    def test_finance_login_and_dashboard(self):
        resp = self._assign_then_login('finance')
        self.assertRedirects(resp, reverse('finance_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('finance_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin_dashboard')).status_code, 403)

    def test_executive_login_and_dashboard(self):
        resp = self._assign_then_login('executive', title='CEO')
        self.assertRedirects(resp, reverse('executive_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('executive_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin_dashboard')).status_code, 403)
        self.assertRedirects(self.client.get(reverse('cre_dashboard')), reverse('executive_dashboard'),
                             fetch_redirect_response=False)

    def test_unapproved_cre_promoted_to_executive_can_sign_in(self):
        CREProfile.objects.create(user=self.person, is_approved=False)
        resp = self._assign_then_login('executive')
        self.assertRedirects(resp, reverse('executive_dashboard'), fetch_redirect_response=False)


class ExistingRegistrationFlowRegressionTests(TestCase):
    """Self-registered CREs must still need admin approval (untouched flow)."""

    def test_cre_signup_still_pending_until_approved(self):
        resp = self.client.post(reverse('register_cre'), {
            'username': 'newcre', 'email': 'newcre@example.com', 'phone': '9876543210',
            'password': PASSWORD, 'confirm_password': PASSWORD,
        })
        self.assertRedirects(resp, reverse('login'), fetch_redirect_response=False)
        self.assertFalse(CREProfile.objects.get(user__username='newcre').is_approved)
        resp = self.client.post(reverse('login'), {'username': 'newcre', 'password': PASSWORD})
        self.assertRedirects(resp, reverse('login'), fetch_redirect_response=False)
