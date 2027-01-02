"""
Tests for email-based password recovery (admission_system.password_reset).

Run ONLY this module:

    python manage.py test admission_system.test_password_reset
"""
import re
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import CREProfile
from .password_reset import MAX_REQUESTS_PER_EMAIL

OLD_PASSWORD = 'Old-Horse-Battery-11'
NEW_PASSWORD = 'Brand-New-Staple-42'


def extract_reset_path(message):
    """Pull the /reset/<uid>/<token>/ path out of an email's plain body."""
    match = re.search(r'https?://[^/\s]+(/reset/[^/\s]+/[^/\s]+/)', message.body)
    assert match, f'no reset link in email body:\n{message.body}'
    return match.group(1)


@override_settings(SITE_URL='')
class PasswordRecoveryTests(TestCase):
    def setUp(self):
        cache.clear()  # throttle counters live in the cache
        self.user = User.objects.create_user('cre_anita', 'anita@example.com', OLD_PASSWORD)

    def tearDown(self):
        cache.clear()

    # -- the original bug ---------------------------------------------------
    def test_login_page_recovery_link_is_real(self):
        resp = self.client.get(reverse('login'))
        self.assertContains(resp, f'href="{reverse("password_reset")}"')
        self.assertNotContains(resp, 'href="#"\n                        class="font-black text-primary hover:opacity-80')

    def test_request_page_renders(self):
        resp = self.client.get(reverse('password_reset'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="email"')

    # -- requesting a link --------------------------------------------------
    def test_known_email_sends_html_and_text_mail_with_username(self):
        resp = self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.assertRedirects(resp, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ['anita@example.com'])
        self.assertIn('password', msg.subject.lower())
        self.assertIn('cre_anita', msg.body)
        self.assertIn('60 minutes', msg.body)
        self.assertEqual(msg.alternatives[0][1], 'text/html')
        self.assertIn('Choose a new password', msg.alternatives[0][0])

    def test_email_match_is_case_insensitive(self):
        self.client.post(reverse('password_reset'), {'email': '  ANITA@Example.COM '})
        self.assertEqual(len(mail.outbox), 1)

    def test_unknown_email_gets_identical_response_and_no_mail(self):
        resp = self.client.post(reverse('password_reset'), {'email': 'nobody@example.com'})
        self.assertRedirects(resp, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 0)

    def test_inactive_user_gets_no_mail(self):
        self.user.is_active = False
        self.user.save()
        resp = self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.assertRedirects(resp, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 0)

    def test_user_without_usable_password_gets_no_mail(self):
        self.user.set_unusable_password()
        self.user.save()
        self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.assertEqual(len(mail.outbox), 0)

    def test_accounts_sharing_an_email_each_get_a_link(self):
        User.objects.create_user('cre_second', 'anita@example.com', OLD_PASSWORD)
        self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.assertEqual(len(mail.outbox), 2)
        bodies = ' '.join(m.body for m in mail.outbox)
        self.assertIn('cre_anita', bodies)
        self.assertIn('cre_second', bodies)

    def test_invalid_or_empty_email_shows_form_error(self):
        for bad in ('', 'not-an-email', 'a' * 300 + '@example.com'):
            resp = self.client.post(reverse('password_reset'), {'email': bad})
            self.assertEqual(resp.status_code, 200, bad[:20])
            self.assertTrue(resp.context['form'].errors, bad[:20])
        self.assertEqual(len(mail.outbox), 0)

    def test_get_request_sends_nothing(self):
        self.client.get(reverse('password_reset'))
        self.client.get(reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 0)

    def test_smtp_failure_does_not_500_or_reveal_anything(self):
        with mock.patch('django.core.mail.message.EmailMultiAlternatives.send',
                        side_effect=OSError('smtp down')):
            with self.assertLogs('admission_system.password_reset', level='ERROR'):
                resp = self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.assertRedirects(resp, reverse('password_reset_done'))

    @override_settings(SITE_URL='https://admissions.example.org/')
    def test_site_url_setting_is_used_for_the_link_when_set(self):
        self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.assertIn('https://admissions.example.org/reset/', mail.outbox[0].body)
        self.assertNotIn('//reset/', mail.outbox[0].body)

    # -- throttling ---------------------------------------------------------
    def test_per_email_throttle_caps_mail_but_looks_the_same(self):
        for _ in range(MAX_REQUESTS_PER_EMAIL + 3):
            resp = self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
            self.assertRedirects(resp, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), MAX_REQUESTS_PER_EMAIL)

    def test_throttle_is_per_email_not_global(self):
        User.objects.create_user('cre_bala', 'bala@example.com', OLD_PASSWORD)
        for _ in range(MAX_REQUESTS_PER_EMAIL + 1):
            self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        self.client.post(reverse('password_reset'), {'email': 'bala@example.com'})
        self.assertEqual(mail.outbox[-1].to, ['bala@example.com'])

    # -- using the link -----------------------------------------------------
    def _request_link(self):
        self.client.post(reverse('password_reset'), {'email': 'anita@example.com'})
        return extract_reset_path(mail.outbox[-1])

    def _open_set_password_page(self, path):
        """Django swaps the token for a 'set-password' session URL on first GET."""
        first = self.client.get(path)
        self.assertEqual(first.status_code, 302)
        return first['Location']

    def test_full_flow_changes_password_and_login_works(self):
        path = self._request_link()
        set_url = self._open_set_password_page(path)
        page = self.client.get(set_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'name="new_password1"')

        resp = self.client.post(set_url, {'new_password1': NEW_PASSWORD, 'new_password2': NEW_PASSWORD})
        self.assertRedirects(resp, reverse('password_reset_complete'))
        self.assertContains(self.client.get(reverse('password_reset_complete')), reverse('login'))

        self.assertFalse(self.client.login(username='cre_anita', password=OLD_PASSWORD))
        self.assertTrue(self.client.login(username='cre_anita', password=NEW_PASSWORD))

    def test_reset_does_not_log_the_user_in(self):
        path = self._request_link()
        set_url = self._open_set_password_page(path)
        self.client.post(set_url, {'new_password1': NEW_PASSWORD, 'new_password2': NEW_PASSWORD})
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_link_cannot_be_reused_after_success(self):
        path = self._request_link()
        set_url = self._open_set_password_page(path)
        self.client.post(set_url, {'new_password1': NEW_PASSWORD, 'new_password2': NEW_PASSWORD})
        again = self.client.get(path)
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.context['validlink'])
        self.assertContains(again, reverse('password_reset'))

    def test_old_link_dies_when_a_newer_reset_changes_the_password(self):
        path = self._request_link()
        self.user.set_password('Some-Other-Pass-99')
        self.user.save()
        resp = self.client.get(path)
        self.assertFalse(resp.context['validlink'])

    def test_tampered_token_and_garbage_uid_are_rejected(self):
        path = self._request_link()
        tampered = path[:-3] + ('aaa' if not path[:-1].endswith('aaa') else 'bbb') + '/'
        self.assertFalse(self.client.get(tampered).context['validlink'])
        self.assertFalse(self.client.get('/reset/!!!/not-a-token/').context['validlink'])
        self.assertFalse(self.client.get('/reset/MjAwMDAw/set-password/').context['validlink'])

    def test_expired_link_is_rejected(self):
        path = self._request_link()
        with override_settings(PASSWORD_RESET_TIMEOUT=-1):
            resp = self.client.get(path)
        self.assertFalse(resp.context['validlink'])
        self.assertContains(resp, 'expired')

    def test_weak_and_mismatched_passwords_rejected_and_link_survives(self):
        path = self._request_link()
        set_url = self._open_set_password_page(path)
        weak = self.client.post(set_url, {'new_password1': '12345678', 'new_password2': '12345678'})
        self.assertEqual(weak.status_code, 200)
        self.assertTrue(weak.context['form'].errors['new_password2'])
        short = self.client.post(set_url, {'new_password1': 'aB3$', 'new_password2': 'aB3$'})
        self.assertTrue(short.context['form'].errors)
        mismatch = self.client.post(set_url, {'new_password1': NEW_PASSWORD, 'new_password2': 'Different-Pass-77'})
        self.assertTrue(mismatch.context['form'].errors['new_password2'])
        # Nothing changed; link still usable for a correct attempt.
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(OLD_PASSWORD))
        ok =self.client.post(set_url, {'new_password1': NEW_PASSWORD, 'new_password2': NEW_PASSWORD})
        self.assertRedirects(ok, reverse('password_reset_complete'))

    def test_password_similar_to_username_is_rejected(self):
        path = self._request_link()
        set_url = self._open_set_password_page(path)
        resp = self.client.post(set_url, {'new_password1': 'cre_anita1', 'new_password2': 'cre_anita1'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['form'].errors)

    # -- interaction with the existing approval gate ------------------------
    def test_unapproved_cre_can_reset_but_still_hits_approval_gate_on_login(self):
        CREProfile.objects.create(user=self.user, is_approved=False)
        path = self._request_link()
        set_url = self._open_set_password_page(path)
        self.client.post(set_url, {'new_password1': NEW_PASSWORD, 'new_password2': NEW_PASSWORD})
        resp = self.client.post(reverse('login'), {'username': 'cre_anita', 'password': NEW_PASSWORD}, follow=True)
        self.assertContains(resp, 'pending approval')
        self.assertNotIn('_auth_user_id', self.client.session)
