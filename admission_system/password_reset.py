"""
Email-based password recovery for every portal user (CRE, Campus Manager,
Finance Manager, Executive, Admin).

The login page's "Recovery?" link used to be a dead ``href="#"`` and no
reset routes existed at all. This module wires Django's battle-tested
reset machinery (signed, single-use, expiring tokens) to AdmissionPro's own
templates and adds the guard rails a public, unauthenticated endpoint needs:

* The response never reveals whether an email address has an account
  (identical redirect for known / unknown / inactive / throttled / SMTP
  failure), so the form cannot be used to enumerate users.
* An SMTP outage is logged and swallowed instead of turning into a 500.
* Requests are throttled per email address and per client IP so the form
  cannot be used to mail-bomb someone or burn the SMTP quota.
* Accounts without a usable password or with ``is_active=False`` never
  receive a link (Django's ``get_users`` already filters them out).

Flow: /password-reset/ -> email -> /reset/<uidb64>/<token>/ -> /reset/done/
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from django import forms
from django.conf import settings
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.views import (
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.template import loader
from django.urls import reverse_lazy

logger = logging.getLogger(__name__)

# Throttle windows (seconds) and limits. The per-email limit protects a
# victim's inbox; the per-IP limit protects the SMTP quota.
THROTTLE_WINDOW_SECONDS = 3600
MAX_REQUESTS_PER_EMAIL = 3
MAX_REQUESTS_PER_IP = 20

_INPUT_CLASSES = (
    "block w-full px-5 py-4 border border-slate-200 dark:border-slate-700 "
    "rounded-2xl bg-slate-50 dark:bg-slate-800 text-slate-900 dark:text-white "
    "placeholder-slate-400 focus:outline-none focus:ring-4 focus:ring-primary/10 "
    "focus:border-primary transition-all font-medium"
)


class RecoveryRequestForm(PasswordResetForm):
    """Asks for the account's email and mails an HTML + plain-text reset link."""

    email = forms.EmailField(
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "autocomplete": "email",
                "autofocus": True,
                "placeholder": "you@example.com",
                "class": _INPUT_CLASSES,
                "id": "id_email",
            }
        ),
    )

    def send_mail(
        self,
        subject_template_name: str,
        email_template_name: str,
        context: dict[str, Any],
        from_email: str | None,
        to_email: str,
        html_email_template_name: str | None = None,
    ) -> None:
        subject = "".join(
            loader.render_to_string(subject_template_name, context).splitlines()
        )
        body = loader.render_to_string(email_template_name, context)
        message = EmailMultiAlternatives(subject, body, from_email, [to_email])
        if html_email_template_name:
            message.attach_alternative(
                loader.render_to_string(html_email_template_name, context),
                "text/html",
            )
        try:
            message.send(fail_silently=False)
        except Exception:  # SMTP down, bad credentials, missing From, ...
            # Deliberately not re-raised: the page must look identical whether
            # or not the address exists. The user id (not the address) is
            # logged so ops can diagnose without leaking PII.
            logger.exception(
                "Password recovery email could not be sent (user id %s)",
                getattr(context.get("user"), "pk", None),
            )


def _client_ip(request: HttpRequest) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    first_hop = forwarded.split(",")[0].strip()
    return first_hop or request.META.get("REMOTE_ADDR", "") or "unknown"


def _over_limit(key: str, limit: int) -> bool:
    """Count one hit against ``key``; True once the count exceeds ``limit``."""
    cache.add(key, 0, THROTTLE_WINDOW_SECONDS)
    try:
        count = cache.incr(key)
    except ValueError:  # key expired between add() and incr()
        cache.set(key, 1, THROTTLE_WINDOW_SECONDS)
        count = 1
    return count > limit


class RecoveryRequestView(PasswordResetView):
    template_name = "admission_system/password_reset_form.html"
    form_class = RecoveryRequestForm
    email_template_name = "admission_system/password_reset_email.txt"
    html_email_template_name = "admission_system/password_reset_email.html"
    subject_template_name = "admission_system/password_reset_subject.txt"
    success_url = reverse_lazy("password_reset_done")

    def form_valid(self, form: RecoveryRequestForm) -> HttpResponse:
        email = form.cleaned_data["email"].strip().lower()
        email_key = "pwreset:email:" + hashlib.sha256(email.encode()).hexdigest()
        ip_key = "pwreset:ip:" + hashlib.sha256(_client_ip(self.request).encode()).hexdigest()

        if _over_limit(email_key, MAX_REQUESTS_PER_EMAIL) or _over_limit(ip_key, MAX_REQUESTS_PER_IP):
            logger.warning("Password recovery request throttled (ip %s)", _client_ip(self.request))
            # Same response as success: do not reveal the throttle to a prober.
            return HttpResponseRedirect(self.get_success_url())

        self.extra_email_context = {
            "site_url": (getattr(settings, "SITE_URL", "") or "").rstrip("/"),
            "valid_minutes": settings.PASSWORD_RESET_TIMEOUT // 60,
        }
        return super().form_valid(form)


class RecoverySentView(PasswordResetDoneView):
    template_name = "admission_system/password_reset_done.html"


class RecoveryConfirmView(PasswordResetConfirmView):
    template_name = "admission_system/password_reset_confirm.html"
    success_url = reverse_lazy("password_reset_complete")
    post_reset_login = False  # send them to the normal login page afterwards


class RecoveryCompleteView(PasswordResetCompleteView):
    template_name = "admission_system/password_reset_complete.html"
