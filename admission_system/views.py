import os
import re
from decimal import Decimal, InvalidOperation
from django.shortcuts import render, redirect, get_object_or_404
from django.db.models import Q, Count, Sum, Min, QuerySet
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone
from datetime import timedelta
from django.views import View
from django.views.generic import CreateView, TemplateView
from django.contrib.auth.views import LoginView, LogoutView
from django.contrib.auth import login, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.urls import reverse, reverse_lazy
from django.contrib import messages
from .forms import CRERegistrationForm, StudentAdmissionForm, AdminAssignStaffRoleForm
from .models import CREProfile, College, Application, Student, Course
from .models import AcademicYear, CourseSeatAllocation, SeatsFullError
from .seats import SeatSummary, college_seat_summaries, seat_summaries, seat_summaries_by_year
from .utils import academic_year_q as _academic_year_q
import csv
from django.http import HttpResponse, Http404
import boto3
from django.conf import settings
from django.utils.text import slugify
from django.http import JsonResponse
from .models import AddonCourse, CampusManagerProfile, FinanceProfile, ExecutiveProfile
import logging
from django.db import IntegrityError
from django.template.loader import get_template
from .utils import is_username_taken, suggest_unique_username

logger = logging.getLogger(__name__)

# Upper bound for a course's seats in one year - far above any real intake,
# and stops an absurd number from overflowing the database column.
MAX_SEATS_PER_COURSE = 10000


class CampusManagerRequiredMixin(UserPassesTestMixin):
    def test_func(self):
        return hasattr(self.request.user, 'campus_manager_profile')

def get_addon_courses(request):
    course_id = request.GET.get('course_id')
    if course_id:
        addons = AddonCourse.objects.filter(course_id=course_id).values('id', 'name')
        return JsonResponse(list(addons), safe=False)
    return JsonResponse([], safe=False)

class SuperuserRequiredMixin(UserPassesTestMixin):
    def test_func(self):
        return self.request.user.is_superuser

class ExecutiveRequiredMixin(UserPassesTestMixin):
    def test_func(self):
        # Executive access is granted purely by linking a CREProfile to an
        # ExecutiveProfile from the Django admin (see ExecutiveProfile in
        # models.py) - deliberately not tied to is_superuser, and not
        # checked on request.user directly, since there is no separate
        # Executive login: it's always "this CRE account, promoted".
        return is_executive_user(self.request.user)


def is_executive_user(user):
    """
    True iff `user` is a CRE account whose CREProfile has been linked to
    an ExecutiveProfile from the Django admin. Shared by
    ExecutiveRequiredMixin, the login/dashboard redirect logic, and the
    CRE-approval gate below (an executive doesn't need separate CRE
    approval - being promoted here is itself the approval).
    """
    cre_profile = getattr(user, 'cre_profile', None)
    return bool(cre_profile and hasattr(cre_profile, 'executive_profile'))

class AcademicYearFilterMixin:
    """
    Resolves the globally-selected Academic Year (see
    utils.resolve_selected_academic_year) once per request and:

    - exposes it as `self.academic_year` (an AcademicYear or None) so a
      view's get_context_data/get can scope its own querysets with
      `self.academic_year_q(...)`;
    - injects `academic_years` (all, for the dropdown), `selected_academic_year`,
      and `current_academic_year_id` into the template context, so the
      Academic Year filter in base.html has what it needs on every
      portal page that mixes this in.

    Mix this into any dashboard/portal View or TemplateView; it does not
    change behaviour for a view that doesn't call academic_year_q.
    """
    def dispatch(self, request, *args, **kwargs):
        from .models import AcademicYear
        from .utils import resolve_selected_academic_year
        self.academic_year = resolve_selected_academic_year(request)
        self.current_academic_year = AcademicYear.get_current()
        return super().dispatch(request, *args, **kwargs)

    def academic_year_q(self, prefix=''):
        """Q() for the applications of the selected year - see utils.academic_year_q."""
        return _academic_year_q(self.academic_year, prefix)

    def year_applications(self) -> QuerySet[Application]:
        """
        Applications of the selected year. A page that shows the year filter
        must build every list, count and total from this (or from
        academic_year_q) - test_year_scope fails if one of them does not.
        """
        return Application.objects.filter(self.academic_year_q())

    def waiting_in_other_years(self, waiting: QuerySet[Application]) -> list[tuple[AcademicYear, int]]:
        """
        [(year, count)] of the requests in `waiting` that belong to a year other
        than the selected one, so filtering by year never silently hides work
        that still needs someone to act on it.
        """
        if not self.academic_year:
            return []
        years = [year for year in AcademicYear.objects.all() if year.pk != self.academic_year.pk]
        if not years:
            return []
        counts = waiting.aggregate(**{
            f'year_{year.pk}': Count('id', filter=_academic_year_q(year)) for year in years
        })
        return [(year, counts[f'year_{year.pk}']) for year in years if counts[f'year_{year.pk}']]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .models import AcademicYear
        context['academic_years'] = AcademicYear.objects.all()
        context['selected_academic_year'] = self.academic_year
        context['current_academic_year_id'] = self.current_academic_year.id if self.current_academic_year else None
        return context

class AdminDashboardView(AcademicYearFilterMixin, SuperuserRequiredMixin, TemplateView):
    template_name = 'admission_system/admin_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        search_query = self.request.GET.get('search', '')
        college_id = self.request.GET.get('college', '')

        cres = CREProfile.objects.select_related('user').prefetch_related('allocated_colleges').order_by('-user__date_joined')

        if search_query:
            cres = cres.filter(
                Q(user__username__icontains=search_query) |
                Q(phone__icontains=search_query) |
                Q(user__email__icontains=search_query)
            )

        if college_id:
            cres = cres.filter(allocated_colleges__id=college_id)

        pending_cres = CREProfile.objects.filter(is_approved=False).select_related('user').order_by('-user__date_joined')

        # Students/applications are scoped to the selected academic year
        # (see utils.academic_year_q); CRE/college counts are catalog
        # totals and stay global - they aren't a per-year "performance"
        # metric the way enrollments/revenue are.
        total_students = Student.objects.filter(self.academic_year_q('applications__')).distinct().count()
        total_applications = Application.objects.filter(self.academic_year_q()).count()

        context.update({
            'total_students': total_students,
            'total_cres': CREProfile.objects.count(),
            'total_colleges': College.objects.count(),
            'total_applications': total_applications,
            'all_cres': cres.distinct(),
            'pending_cres': pending_cres,
            'pending_count': pending_cres.count(),
            'all_colleges': College.objects.all(),
            'search_query': search_query,
            'selected_college': int(college_id) if college_id and college_id.isdigit() else None,
            'is_dashboard': True
        })
        return context

class AdminAllocateCollegeView(SuperuserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        cre_id = request.POST.get('cre_id')
        college_ids = request.POST.getlist('colleges')
        cre_profile = get_object_or_404(CREProfile, id=cre_id)
        # Stashed so the m2m_changed signal (models.py) can build an
        # absolute referral-link URL for the allocation email/WhatsApp
        # notification; see get_cre_referral_link in utils.py.
        cre_profile._notification_request = request
        cre_profile.allocated_colleges.set(college_ids)
        messages.success(request, f"Colleges updated for {cre_profile.user.username}")
        return redirect('admin_dashboard')

class AdminApproveCREView(SuperuserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        cre_id = request.POST.get('cre_id')
        action = request.POST.get('action') # 'approve' or 'suspend'
        cre_profile = get_object_or_404(CREProfile, id=cre_id)
        
        if action == 'approve':
            cre_profile.is_approved = True
            messages.success(request, f"Partner {cre_profile.user.username} approved successfully!")
        else:
            cre_profile.is_approved = False
            messages.warning(request, f"Partner {cre_profile.user.username} suspended.")
            
        cre_profile.save()
        return redirect('admin_dashboard')

class AdminStaffUserListView(SuperuserRequiredMixin, TemplateView):
    """
    Admin Control Center -> Staff Users. Lists every Campus Manager,
    Finance Manager and Executive account, with a button to add more
    (AdminCreateStaffUserView). Read-only; superuser only.
    """
    template_name = 'admission_system/admin_staff_users.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        rows = []
        for p in CampusManagerProfile.objects.select_related('user', 'college'):
            rows.append({'role': 'Campus Manager', 'user': p.user, 'phone': p.phone, 'detail': p.college.name})
        for p in FinanceProfile.objects.select_related('user'):
            rows.append({'role': 'Finance Manager', 'user': p.user, 'phone': p.phone, 'detail': ''})
        for p in ExecutiveProfile.objects.select_related('cre_profile__user'):
            rows.append({'role': 'Executive', 'user': p.cre_profile.user, 'phone': p.cre_profile.phone, 'detail': p.title})
        rows.sort(key=lambda r: r['user'].date_joined, reverse=True)
        context['staff_rows'] = rows
        return context


class AdminCreateStaffUserView(SuperuserRequiredMixin, View):
    """
    Admin Control Center -> Staff Users -> Add Staff User. Picks an
    existing user from a dropdown and assigns them the Campus Manager,
    Finance Manager or Executive role (see AdminAssignStaffRoleForm for
    exactly what each role adds). Mirrors what was previously done by
    adding a profile row in the Django /admin/ site.
    """
    template_name = 'admission_system/admin_staff_user_form.html'

    def get(self, request, *args, **kwargs):
        initial = {}
        if request.GET.get('role') in AdminAssignStaffRoleForm.ROLE_LABELS:
            initial['role'] = request.GET['role']
        return render(request, self.template_name, {'form': AdminAssignStaffRoleForm(initial=initial)})

    def post(self, request, *args, **kwargs):
        form = AdminAssignStaffRoleForm(request.POST)
        if form.is_valid():
            try:
                user = form.save()
            except IntegrityError:
                # Lost a race with another request assigning the same role.
                form.add_error('user', "This user was just assigned a role by another request. Please reload.")
            else:
                role_label = AdminAssignStaffRoleForm.ROLE_LABELS[form.cleaned_data['role']]
                self._audit(request, user, role_label)
                messages.success(
                    request,
                    f"{user.username} is now a {role_label}. "
                    f"They will see their new dashboard the next time they sign in."
                )
                return redirect('admin_staff_users')
        return render(request, self.template_name, {'form': form})

    @staticmethod
    def _audit(request, user, role_label):
        """Leave a trail of who granted which privileged role: Django's
        admin history (LogEntry) plus the application log. Never allowed to
        fail the request - the role itself is already saved by now."""
        try:
            from django.contrib.admin.models import LogEntry, CHANGE
            LogEntry.objects.log_actions(
                user_id=request.user.pk,
                queryset=[user],
                action_flag=CHANGE,
                change_message=f"Assigned {role_label} role via Admin Dashboard.",
                single_object=True,
            )
        except Exception:
            logger.exception("Could not write admin history entry for staff role on user %s", user.pk)
        logger.info("User %r assigned role %s by superuser %r", user.username, role_label, request.user.username)


class AdminCREDetailView(AcademicYearFilterMixin, SuperuserRequiredMixin, TemplateView):
    template_name = 'admission_system/admin_cre_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cre_id = self.kwargs.get('pk')
        cre_profile = None
        if cre_id:
            cre_profile = get_object_or_404(CREProfile, id=cre_id)

        # All referrals (students applied through this CRE), scoped to the
        # selected academic year
        referrals = Application.objects.filter(
            self.academic_year_q(), referred_by=cre_profile
        ).select_related('student', 'college', 'course').order_by('-applied_at')
        
        context.update({
            'cre': cre_profile,
            'referrals': referrals,
            'total_referrals': referrals.count(),
            'successful_referrals': referrals.filter(payment_status='Success').count(),
            'pending_referrals': referrals.filter(payment_status__in=['Pending', 'Pending Verification']).count(),
            'is_dashboard': True
        })
        return context

class HowItWorksView(TemplateView):
    template_name = 'admission_system/how_it_works.html'

class BenefitsView(TemplateView):
    template_name = 'admission_system/benefits.html'

class SupportView(TemplateView):
    template_name = 'admission_system/support.html'

class AdminCollegeListView(AcademicYearFilterMixin, SuperuserRequiredMixin, TemplateView):
    template_name = 'admission_system/admin_college_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # student_count is a per-year "seat" metric (applications in the
        # selected academic year); course_count is a catalog total and
        # stays global.
        colleges = College.objects.annotate(
            student_count=Count(
                'applications', distinct=True,
                filter=self.academic_year_q('applications__')
            ),
            course_count=Count('courses', distinct=True)
        )
        context['colleges'] = colleges
        context['is_dashboard'] = True
        return context

class AdminCollegeDetailView(AcademicYearFilterMixin, SuperuserRequiredMixin, TemplateView):
    template_name = 'admission_system/admin_college_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        college_id = self.kwargs.get('pk')
        college = get_object_or_404(College, id=college_id)
        courses = list(college.courses.all().annotate(
            applicant_count=Count('applications', filter=self.academic_year_q('applications__')),
            admitted_count=Count(
                'applications',
                filter=Q(applications__status='Admitted') & self.academic_year_q('applications__')
            )
        ))
        seats = seat_summaries([course.id for course in courses], self.academic_year)
        for course in courses:
            course.seats = seats[course.id]

        context.update({
            'college': college,
            'courses': courses,
            'total_students': Application.objects.filter(
                self.academic_year_q(), college=college
            ).count(),
            'is_dashboard': True
        })
        return context

class AdminCourseStudentListView(AcademicYearFilterMixin, SuperuserRequiredMixin, TemplateView):
    template_name = 'admission_system/admin_course_student_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        course_id = self.kwargs.get('course_id')
        course = get_object_or_404(Course, id=course_id)

        applications = Application.objects.filter(
            self.academic_year_q(), course=course
        ).select_related(
            'student', 'college', 'referred_by__user', 'closed_by', 'removed_by', 'admission_year'
        ).order_by('-applied_at')

        context.update({
            'course': course,
            'college': course.college,
            'seats': seat_summaries([course.id], self.academic_year)[course.id],
            'applications': applications,
            'total_enrollments': applications.count(),
            'successful_enrollments': applications.filter(payment_status='Success').count(),
            'pending_enrollments': applications.filter(payment_status='Pending').count(),
            'admitted_count': applications.filter(status='Admitted').count(),
            'is_dashboard': True
        })
        return context

class AdminStudentDetailView(SuperuserRequiredMixin, TemplateView):
    template_name = 'admission_system/admin_student_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        app_id = self.kwargs.get('app_id')
        application = get_object_or_404(Application.objects.select_related('student', 'college', 'course', 'referred_by__user', 'admission_year'), id=app_id)
        
        context.update({
            'app': application,
            'student': application.student,
            'is_dashboard': True,
            # One record: a year dropdown would suggest it can filter this page.
            'hide_academic_year_filter': True,
        })
        return context

@login_required
def download_application_document(request, app_id, doc_field):
    if not request.user.is_superuser:
        messages.error(request, "Permission denied.")
        return redirect('home')
        
    application = get_object_or_404(Application, id=app_id)
    doc_file = getattr(application, doc_field, None)
    
    if not doc_file or not hasattr(doc_file, 'name') or not doc_file.name:
        messages.error(request, "File not found.")
        return redirect('admin_student_detail', app_id=app_id)

    # Friendly name for the download
    ext = doc_file.name.split('.')[-1]
    name_slug = slugify(application.student.name)
    doc_label = doc_field.replace('doc_', '').replace('_', ' ')
    filename = f"{name_slug}_{doc_label}.{ext}"

    from django.core.files.storage import default_storage
    try:
        url = default_storage.url(
            doc_file.name,
            parameters={'ResponseContentDisposition': f'attachment; filename="{filename}"'}
        )
        return redirect(url)
    except Exception as e:
        messages.error(request, f"Error generating download link: {e}")
        return redirect('admin_student_detail', app_id=app_id)


@login_required
def download_student_photo(request, app_id):
    """
    Forces a download of the student's passport-size photo. Scoped through
    the Application (app_id) - same as download_application_document - so
    Super Admin reaches it from the student profile page, even though the
    photo itself lives on Student, not Application.
    """
    if not request.user.is_superuser:
        messages.error(request, "Permission denied.")
        return redirect('home')

    application = get_object_or_404(Application, id=app_id)
    photo_file = application.student.photo

    if not photo_file or not hasattr(photo_file, 'name') or not photo_file.name:
        messages.error(request, "No photo on file for this student.")
        return redirect('admin_student_detail', app_id=app_id)

    ext = photo_file.name.split('.')[-1]
    name_slug = slugify(application.student.name)
    filename = f"{name_slug}_passport_photo.{ext}"

    from django.core.files.storage import default_storage
    try:
        url = default_storage.url(
            photo_file.name,
            parameters={'ResponseContentDisposition': f'attachment; filename="{filename}"'}
        )
        return redirect(url)
    except Exception as e:
        messages.error(request, f"Error generating download link: {e}")
        return redirect('admin_student_detail', app_id=app_id)

class FinanceRequiredMixin(UserPassesTestMixin):
    def test_func(self):
        return self.request.user.is_superuser or hasattr(self.request.user, 'finance_profile')

def _college_from_query(request) -> College | None:
    """The College named by ?college=<id>, None without one, 404 for anything else."""
    raw = request.GET.get('college', '')
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        raise Http404("Unknown institution.")
    return get_object_or_404(College, pk=int(raw))


class FinanceDashboardView(AcademicYearFilterMixin, FinanceRequiredMixin, TemplateView):
    template_name = 'admission_system/finance_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        college = _college_from_query(self.request)
        ay_q = self.academic_year_q()

        # Use a base queryset with select_related to avoid additional student/college/course lookups
        base_apps = self.year_applications().select_related('student', 'college', 'course')
        unverified = Application.objects.filter(payment_status='Pending Verification')

        # Pending verifications - prioritize these
        pending_apps = base_apps.filter(payment_status='Pending Verification')

        # History - limit to last 50 for performance
        history_apps = base_apps.exclude(payment_status__in=['Pending', 'Pending Verification']).order_by('-applied_at')

        if college:
            pending_apps = pending_apps.filter(college=college)
            history_apps = history_apps.filter(college=college)
            unverified = unverified.filter(college=college)
            context['active_college'] = college

        # Global Stats - Single aggregate query, scoped to the selected academic year
        stats = Application.objects.filter(ay_q, payment_status='Success').aggregate(
            total_revenue=Sum('amount_paid'),
            total_verified=Count('id')
        )
        total_revenue = stats['total_revenue'] or 0
        total_verified = stats['total_verified'] or 0

        # College Breakdown - Optimized with conditional annotation to replace N+1 loop
        verified_q = Q(applications__payment_status='Success') & self.academic_year_q('applications__')
        colleges_with_stats = College.objects.annotate(
            revenue=Sum('applications__amount_paid', filter=verified_q),
            app_count=Count('applications', filter=verified_q)
        ).order_by('name')
        
        colleges_data = [
            {
                'college': college,
                'revenue': college.revenue or 0,
                'count': college.app_count
            }
            for college in colleges_with_stats
        ]
            
        context.update({
            'pending_apps': pending_apps,
            'history_apps': history_apps[:50],
            'pending_count': pending_apps.count(),
            'is_dashboard': True,
            'total_verified': total_verified,
            'total_revenue': total_revenue,
            'colleges_data': colleges_data,
            'all_colleges': colleges_with_stats,
            'other_year_waiting': self.waiting_in_other_years(unverified),
        })
        return context


class FinanceCommissionDashboardView(AcademicYearFilterMixin, FinanceRequiredMixin, TemplateView):
    """
    Separate dashboard (inside the Finance Manager portal) listing every
    commission application submitted by a CRE - i.e. every Application
    with commission_status != 'Not Applied'. Pending ones surface first
    for review/approve/reject; once approved here they move to
    'Finance Approved' and sit in a read-only "Awaiting Executive
    Approval" section - Finance's own approval is a recommendation, not
    the final word (see Application.finance_approve_commission in
    models.py). Once the Executive gives the final sign-off from their
    own Commission Desk, an application lands back here as 'Approved'
    in the actionable "Ready to Settle" section, where the Finance
    Manager uploads the payment receipt/bill once the CRE has actually
    been paid (see Application.settle_commission in models.py). Only
    'Settled' and 'Rejected' applications - the truly terminal states -
    reach History below.

    Every list and card shows the selected Academic Year only (the year the
    student was admitted into). Requests still waiting on Finance in other
    years are pointed out above the lists.
    """
    template_name = 'admission_system/finance_commission_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        college = _college_from_query(self.request)

        base_apps = self.year_applications().select_related(
            'student', 'college', 'course', 'referred_by__user',
            'commission_reviewed_by', 'commission_executive_reviewed_by', 'commission_settled_by',
        ).exclude(commission_status='Not Applied')
        # What Finance still has to act on, in any year.
        waiting = Application.objects.filter(commission_status__in=['Pending', 'Approved'])

        if college:
            base_apps = base_apps.filter(college=college)
            waiting = waiting.filter(college=college)
            context['active_college'] = college

        pending_apps = base_apps.filter(commission_status='Pending').order_by('commission_applied_at')
        awaiting_executive_apps = base_apps.filter(commission_status='Finance Approved').order_by('commission_reviewed_at')
        ready_to_settle_apps = base_apps.filter(commission_status='Approved').order_by('commission_executive_reviewed_at')
        reviewed_apps = base_apps.filter(commission_status__in=['Settled', 'Rejected']).order_by('-commission_reviewed_at')

        counts = base_apps.aggregate(
            pending=Count('id', filter=Q(commission_status='Pending')),
            awaiting=Count('id', filter=Q(commission_status='Finance Approved')),
            approved=Count('id', filter=Q(commission_status='Approved')),
            settled=Count('id', filter=Q(commission_status='Settled')),
            rejected=Count('id', filter=Q(commission_status='Rejected')),
        )

        context.update({
            'pending_commission_apps': pending_apps,
            'awaiting_executive_apps': awaiting_executive_apps,
            'ready_to_settle_apps': ready_to_settle_apps,
            'reviewed_commission_apps': reviewed_apps[:50],
            'pending_commission_count': counts['pending'],
            'awaiting_executive_count': counts['awaiting'],
            'approved_commission_count': counts['approved'],
            'settled_commission_count': counts['settled'],
            'rejected_commission_count': counts['rejected'],
            'other_year_waiting': self.waiting_in_other_years(waiting),
            'all_colleges': College.objects.all().order_by('name'),
            'is_dashboard': True,
        })
        return context


class FinanceCommissionActionView(FinanceRequiredMixin, View):
    """
    Handles the Approve/Reject buttons on the Commission Applications
    dashboard. Delegates to Application.finance_approve_commission() /
    reject_commission() (models.py) so a Pending-only guard can't drift
    between call sites. Approving requires an "amount" field in the POST
    body - the payout entered by the Finance Manager in the "Approve
    Commission" pop-up (see finance_commission_dashboard.html) - which is
    recorded as Application.commission_amount. Approving here does not
    finalise the payout: it moves the application to 'Finance Approved'
    and onto the Executive's own Commission Desk for the last sign-off.
    """
    def post(self, request, *args, **kwargs):
        application = get_object_or_404(Application.objects.select_related('student'), id=kwargs.get('app_id'))
        action = request.POST.get('action')

        if application.commission_status != 'Pending':
            messages.info(request, f"The commission application for {application.student.name} has already been reviewed.")
        elif action == 'approve':
            raw_amount = (request.POST.get('amount') or '').strip()
            try:
                amount = Decimal(raw_amount)
                if amount <= 0:
                    raise InvalidOperation
            except InvalidOperation:
                messages.error(request, "Enter a valid commission amount (greater than 0) before approving.")
                return redirect('finance_commission_dashboard')

            application.finance_approve_commission(user=request.user, amount=amount)
            messages.success(request, f"₹{amount} commission for {application.student.name} sent to the Executive for final approval.")
        elif action == 'reject':
            application.reject_commission(user=request.user)
            messages.warning(request, f"Commission rejected for {application.student.name}.")

        return redirect('finance_commission_dashboard')


class FinanceCommissionSettleView(FinanceRequiredMixin, View):
    """
    Handles the "Upload Receipt & Settle" action in the "Ready to
    Settle" section of the Commission Applications dashboard - the
    final step of the commission workflow. Only acts on an application
    the Executive has already given final sign-off to
    (commission_status == 'Approved'; see
    Application.executive_approve_commission in models.py), and
    requires a receipt/bill file in the request, which is what proves
    the CRE has actually been paid. Delegates the state change to
    Application.settle_commission() (models.py), which moves it to the
    truly terminal 'Settled' state - shown consistently from here on
    to the CRE, the Executive and the Finance Manager alike.
    """
    def post(self, request, *args, **kwargs):
        application = get_object_or_404(Application.objects.select_related('student'), id=kwargs.get('app_id'))
        receipt = request.FILES.get('receipt')

        if application.commission_status != 'Approved':
            messages.info(request, f"The commission application for {application.student.name} has already moved on.")
        elif not receipt:
            messages.error(request, "Attach the payment receipt or bill before settling this commission.")
        else:
            application.settle_commission(user=request.user, receipt=receipt)
            messages.success(request, f"Commission for {application.student.name} marked as settled. The transaction is now complete.")

        return redirect('finance_commission_dashboard')


class CampusManagerDashboardView(AcademicYearFilterMixin, CampusManagerRequiredMixin, TemplateView):
    template_name = 'admission_system/campus_manager_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        manager_profile = self.request.user.campus_manager_profile
        college = manager_profile.college

        # Base Querysets for this campus, scoped to the selected academic year
        campus_apps = Application.objects.filter(
            self.academic_year_q(), college=college
        ).select_related('student', 'course', 'referred_by__user', 'closed_by', 'admission_year')
        success_apps = campus_apps.filter(payment_status='Success')

        # Stats
        total_apps = campus_apps.count()
        total_paid = success_apps.count()
        total_revenue = success_apps.aggregate(Sum('amount_paid'))['amount_paid__sum'] or 0

        # Course-wise breakdown: one grouped query for all courses
        paid = Q(payment_status='Success')
        per_course = {
            row['course_id']: row
            for row in campus_apps.values('course_id').annotate(
                total=Count('id'),
                paid=Count('id', filter=paid),
                revenue=Sum('amount_paid', filter=paid),
            )
        }
        courses = list(college.courses.all())
        seats = seat_summaries([course.id for course in courses], self.academic_year)
        courses_data = []
        for course in courses:
            stats = per_course.get(course.id, {})
            courses_data.append({
                'course': course,
                'seats': seats[course.id],
                'total': stats.get('total', 0),
                'paid': stats.get('paid', 0),
                'revenue': stats.get('revenue') or 0,
            })

        context.update({
            'college': college,
            'campus_apps': campus_apps.order_by('-applied_at'),
            'total_apps': total_apps,
            'total_paid': total_paid,
            'total_revenue': total_revenue,
            'courses_data': courses_data,
            'is_dashboard': True
        })
        return context

class CampusManagerExportCSVView(AcademicYearFilterMixin, CampusManagerRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        manager_profile = request.user.campus_manager_profile
        college = manager_profile.college
        course_id = request.GET.get('course_id')

        # Matches whichever academic year is currently selected on the
        # dashboard (resolved from the session by AcademicYearFilterMixin),
        # so the export always lines up with what's on screen.
        apps = Application.objects.filter(
            self.academic_year_q(), college=college
        ).select_related('student', 'course', 'referred_by__user', 'admission_year')
        
        if course_id:
            apps = apps.filter(course_id=course_id)
            course_name = apps.first().course.name if apps.exists() else 'students'
            safe_name = "".join([c for c in course_name if c.isalpha() or c.isdigit() or c==' ']).rstrip()
            filename = f"{college.slug}_{safe_name.replace(' ', '_').lower()}_enrollments.csv"
        else:
            filename = f"{college.slug}_student_report.csv"
            
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        writer = csv.writer(response)
        writer.writerow([
            'Name', 'Email', 'Phone', 'DOB', 'Gender', 'Aadhar Number', 'Blood Group',
            'Category', 'City', 'State', 'Father Name', 'Father Mobile', 
            'Course', 'Addon Course', 'Referred By', 'Reference', 'Payment Status', 'Applied Date',
            'Admission Status', 'Admitted Academic Year'
        ])
        
        for app in apps:
            writer.writerow([
                app.student.name, 
                app.student.email,
                app.student.phone, 
                app.student.dob,
                app.student.gender,
                app.student.aadhar_number,
                app.student.blood_group,
                app.student.category,
                app.student.city,
                app.student.state,
                app.student.father_name,
                app.student.father_mobile,
                app.course.name,
                app.addon_course,
                app.referred_by.user.username if app.referred_by else "Direct",
                app.source,
                app.payment_status,
                app.applied_at.strftime('%Y-%m-%d %H:%M'),
                app.status,
                app.admission_year.name if app.admission_year else ''
            ])
            
        return response

class CampusManagerCourseStudentListView(AcademicYearFilterMixin, CampusManagerRequiredMixin, TemplateView):
    """
    The dedicated Student List View opened by clicking a Course/Department
    card on the Campus Manager dashboard. Scoped to the manager's own
    college via get_object_or_404(..., college=manager_profile.college) so
    a manager can't view (or admit into) another campus's course by
    guessing a course_id in the URL.

    Seat numbers are those of the academic year selected in the filter bar.
    """
    template_name = 'admission_system/campus_manager_course_student_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        manager_profile = self.request.user.campus_manager_profile
        course = get_object_or_404(Course, id=self.kwargs.get('course_id'), college=manager_profile.college)

        applications = Application.objects.filter(
            self.academic_year_q(), course=course
        ).select_related(
            'student', 'referred_by__user', 'closed_by', 'removed_by', 'admission_year'
        ).order_by('-applied_at')

        # Every configured year with its seat numbers, for the Admit dialog.
        academic_years = list(AcademicYear.objects.all())
        by_year = seat_summaries_by_year(course.id, academic_years)
        year_options = [{'year': year, 'seats': by_year[year.pk]} for year in academic_years]

        seats = by_year.get(self.academic_year.pk, SeatSummary()) if self.academic_year else SeatSummary()

        # When this year has no seats yet, show the last year's number as a hint.
        previous_allocation = None
        if self.academic_year and not seats.is_tracked:
            previous_allocation = (
                CourseSeatAllocation.objects
                .filter(
                    course=course, total_seats__gt=0,
                    academic_year__start_date__lt=self.academic_year.start_date,
                )
                .select_related('academic_year')
                .order_by('-academic_year__start_date')
                .first()
            )

        context.update({
            'course': course,
            'college': manager_profile.college,
            'applications': applications,
            'total_applications': applications.count(),
            'admitted_count': applications.filter(status='Admitted').count(),
            'seats': seats,
            'year_options': year_options,
            'has_open_year': any(not option['seats'].is_full for option in year_options),
            'previous_allocation': previous_allocation,
            'max_seats': MAX_SEATS_PER_COURSE,
            'is_dashboard': True
        })
        return context


def _posted_academic_year(request, field):
    """The AcademicYear whose id was POSTed in `field`, or None if missing/invalid."""
    raw = (request.POST.get(field) or '').strip()
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        return None
    return AcademicYear.objects.filter(pk=int(raw)).first()


def _back_to_course(request, course_id):
    """
    Returns to the course's student list, keeping the academic year that was
    on screen when the form was submitted (posted as `view_year`), even if the
    filter was changed in another tab in the meantime.
    """
    url = reverse('campus_manager_course_student_list', kwargs={'course_id': course_id})
    year = _posted_academic_year(request, 'view_year')
    return redirect(f"{url}?academic_year={year.pk}" if year else url)


class CampusManagerUpdateSeatsView(CampusManagerRequiredMixin, View):
    """
    Lets a Campus Manager set the seat capacity of one of their courses for
    one academic year. The year comes from the form (the one shown on screen),
    never from the session, so a stale tab can't write to a different year.
    """
    def post(self, request, *args, **kwargs):
        manager_profile = request.user.campus_manager_profile
        course = get_object_or_404(Course, id=kwargs.get('course_id'), college=manager_profile.college)

        academic_year = _posted_academic_year(request, 'view_year')
        if academic_year is None:
            messages.error(request, "Choose an academic year before setting seats.")
            return _back_to_course(request, course.id)

        raw_value = request.POST.get('total_seats', '').strip()
        try:
            total_seats = int(raw_value)
        except (TypeError, ValueError):
            total_seats = -1
        if not 0 <= total_seats <= MAX_SEATS_PER_COURSE:
            messages.error(request, f"Enter a number of seats between 0 and {MAX_SEATS_PER_COURSE}.")
            return _back_to_course(request, course.id)

        CourseSeatAllocation.set_seats(course, academic_year, total_seats)
        logger.info(
            "Seats for course %s in %s set to %s by user %s",
            course.pk, academic_year.name, total_seats, request.user.pk,
        )

        filled = seat_summaries([course.id], academic_year)[course.id].filled
        if total_seats == 0:
            messages.success(request, f"Seat limit removed for {course.name} in {academic_year.name}.")
        elif total_seats < filled:
            messages.warning(
                request,
                f"{course.name}: capacity for {academic_year.name} set to {total_seats}, which is below the "
                f"{filled} students already admitted. No more students can be admitted until it is raised."
            )
        else:
            messages.success(request, f"Seats for {course.name} in {academic_year.name} set to {total_seats}.")

        return _back_to_course(request, course.id)


class CampusManagerAdmitStudentView(CampusManagerRequiredMixin, View):
    """
    Handles the "Admit" dialog on the course student list: admits the student
    into the academic year chosen there. The seat check and the status change
    live in Application.admit() (models.py).
    """
    def post(self, request, *args, **kwargs):
        manager_profile = request.user.campus_manager_profile
        application = get_object_or_404(
            Application.objects.select_related('course', 'student'),
            id=kwargs.get('app_id'), college=manager_profile.college
        )
        name = application.student.name

        academic_year = _posted_academic_year(request, 'admission_year')
        if application.status == 'Admitted':
            messages.info(request, f"{name} is already admitted.")
        elif academic_year is None:
            messages.error(request, f"Choose the academic year to admit {name} into.")
        else:
            try:
                admitted = application.admit(academic_year=academic_year, user=request.user)
            except SeatsFullError as exc:
                messages.error(
                    request,
                    f"No seats left in {application.course.name} for {academic_year.name} "
                    f"(all {exc.total_seats} filled). Raise the seats for that year or choose another year."
                )
            else:
                if admitted:
                    text = f"{name} has been admitted to {application.course.name} for {academic_year.name}."
                    view_year = _posted_academic_year(request, 'view_year')
                    if view_year and view_year != academic_year:
                        text += f" Switch the Academic Year filter to {academic_year.name} to see them."
                    messages.success(request, text)
                else:
                    messages.info(request, f"{name} is already admitted.")

        return _back_to_course(request, application.course_id)


class CampusManagerChangeAdmissionYearView(CampusManagerRequiredMixin, View):
    """Moves an admitted student to a different academic year."""
    def post(self, request, *args, **kwargs):
        manager_profile = request.user.campus_manager_profile
        application = get_object_or_404(
            Application.objects.select_related('course', 'student'),
            id=kwargs.get('app_id'), college=manager_profile.college
        )
        name = application.student.name

        academic_year = _posted_academic_year(request, 'admission_year')
        if application.status != 'Admitted':
            messages.info(request, f"{name} is not currently admitted.")
        elif academic_year is None:
            messages.error(request, f"Choose the academic year to move {name} to.")
        else:
            try:
                moved = application.change_admission_year(academic_year)
            except SeatsFullError as exc:
                messages.error(
                    request,
                    f"No seats left in {application.course.name} for {academic_year.name} "
                    f"(all {exc.total_seats} filled). {name} has not been moved."
                )
            else:
                if moved:
                    logger.info(
                        "Application %s moved to %s by user %s",
                        application.pk, academic_year.name, request.user.pk,
                    )
                    messages.success(request, f"{name} has been moved to {academic_year.name}.")
                else:
                    messages.info(request, f"{name} is already admitted for {academic_year.name}.")

        return _back_to_course(request, application.course_id)


class CampusManagerRemoveStudentView(CampusManagerRequiredMixin, View):
    """
    Handles the "Remove" button that appears once a student is Admitted -
    covers cases like a student taking a transfer certificate and leaving
    the course. Delegates to Application.unadmit() (models.py) so the
    seat-freeing logic lives in exactly one place, same as admit().
    """
    def post(self, request, *args, **kwargs):
        manager_profile = request.user.campus_manager_profile
        application = get_object_or_404(
            Application.objects.select_related('course', 'student'),
            id=kwargs.get('app_id'), college=manager_profile.college
        )

        if application.unadmit(user=request.user):
            messages.success(
                request,
                f"{application.student.name} has been removed from {application.course.name}. "
                f"The seat for {application.admission_year.name} is available again."
            )
        else:
            messages.info(request, f"{application.student.name} is not currently admitted.")

        return _back_to_course(request, application.course_id)


class CampusManagerMarkCommissionEligibleView(CampusManagerRequiredMixin, View):
    """
    Handles the "Eligible for Commission" button on the course student
    list - shown next to an Admitted application. Delegates to
    Application.mark_eligible_for_commission() (models.py) so the same
    eligibility rules (must be Admitted, can't double-mark) live in one
    place. Marking an application eligible is what makes the "Apply for
    Commission" button appear on the referring CRE's dashboard.
    """
    def post(self, request, *args, **kwargs):
        manager_profile = request.user.campus_manager_profile
        application = get_object_or_404(
            Application.objects.select_related('course', 'student', 'referred_by__user'),
            id=kwargs.get('app_id'), college=manager_profile.college
        )

        if application.status != 'Admitted':
            messages.error(request, f"{application.student.name} must be admitted before being marked eligible for commission.")
        elif application.eligible_for_commission:
            messages.info(request, f"{application.student.name} is already eligible for commission.")
        else:
            application.mark_eligible_for_commission(user=request.user)
            if application.referred_by:
                messages.success(
                    request,
                    f"{application.student.name} marked eligible for commission. "
                    f"{application.referred_by.user.username} can now apply for commission from their dashboard."
                )
            else:
                messages.success(request, f"{application.student.name} marked eligible for commission.")

        return _back_to_course(request, application.course_id)


def _verified_amount(raw: str) -> Decimal | None:
    """The amount typed by Finance as a Decimal that fits amount_paid, else None."""
    try:
        amount = Decimal(raw.strip())
        if not amount.is_finite() or not 0 <= amount < 100_000_000:
            return None
        return amount.quantize(Decimal('0.01'))
    except InvalidOperation:
        return None


class VerifyPaymentActionView(FinanceRequiredMixin, View):
    """
    Approve/Reject on the Finance dashboard. Only a payment that is still
    'Pending Verification' can be decided, so a double click or a stale page
    can't overturn an earlier decision or send a second receipt.
    """
    def post(self, request, *args, **kwargs):
        from .utils import send_payment_slip_email

        app_id = request.POST.get('app_id', '')
        if not (app_id.isascii() and app_id.isdigit()) or len(app_id) > 18:
            raise Http404("Unknown application.")
        app = get_object_or_404(Application.objects.select_related('student', 'college', 'course'), id=int(app_id))

        action = request.POST.get('action')
        if action not in ('approve', 'reject'):
            return redirect('finance_dashboard')

        amount = None
        if action == 'approve':
            amount = _verified_amount(request.POST.get('amount_paid', '1500'))
            if amount is None:
                messages.error(request, f"Enter a valid amount before approving {app.student.name}'s payment.")
                return redirect('finance_dashboard')

        with transaction.atomic():
            app._lock_and_reload()
            if app.payment_status != 'Pending Verification':
                messages.info(request, f"The payment for {app.student.name} has already been reviewed.")
                return redirect('finance_dashboard')
            if action == 'approve':
                app.payment_status = 'Success'
                app.amount_paid = amount
                app.save(update_fields=['payment_status', 'amount_paid'])
            else:
                app.payment_status = 'Rejected'
                app.save(update_fields=['payment_status'])

        if action == 'reject':
            messages.warning(request, f"Payment rejected for {app.student.name}")
        # The receipt goes out only after the approval is committed.
        elif send_payment_slip_email(app):
            messages.success(request, f"Payment verified for {app.student.name}. Receipt email sent to {app.student.email}.")
        else:
            messages.success(request, f"Payment verified for {app.student.name}.")
            messages.warning(request, f"Could not send receipt email to {app.student.email}. Please check email settings.")

        return redirect('finance_dashboard')

class AdminExportCSVView(AcademicYearFilterMixin, SuperuserRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        export_type = request.GET.get('type', 'students')
        course_id = request.GET.get('course_id')

        if export_type == 'students':
            # Matches whichever academic year is currently selected on the
            # dashboard (resolved from the session by AcademicYearFilterMixin).
            apps = Application.objects.select_related(
                'student', 'college', 'course', 'referred_by__user', 'admission_year'
            ).filter(self.academic_year_q())
            
            response = HttpResponse(content_type='text/csv')
            if course_id:
                apps = apps.filter(course_id=course_id)
                course_name = apps.first().course.name if apps.exists() else 'students'
                safe_name = "".join([c for c in course_name if c.isalpha() or c.isdigit() or c==' ']).rstrip()
                filename = f"{safe_name.replace(' ', '_').lower()}_enrollments.csv"
                response['Content-Disposition'] = f'attachment; filename="{filename}"'
            else:
                response['Content-Disposition'] = 'attachment; filename="students_report.csv"'
                
            writer = csv.writer(response)
            writer.writerow([
                'Name', 'Email', 'Phone', 'DOB', 'Gender', 'Aadhar Number', 'Blood Group',
                'Category', 'City', 'State', 'Father Name', 'Father Mobile', 'Applied College', 
                'Applied Course', 'Addon Course', 'Referred By', 'Reference', 'Payment Status', 'Applied Date',
                'Admission Status', 'Admitted Academic Year'
            ])
            
            for app in apps:
                writer.writerow([
                    app.student.name, 
                    app.student.email, 
                    app.student.phone,
                    app.student.dob,
                    app.student.gender,
                    app.student.aadhar_number,
                    app.student.blood_group,
                    app.student.category,
                    app.student.city,
                    app.student.state,
                    app.student.father_name,
                    app.student.father_mobile,
                    app.college.name, 
                    app.course.name, 
                    app.addon_course,
                    app.referred_by.user.username if app.referred_by else 'Direct',
                    app.source,
                    app.payment_status,
                    app.applied_at.strftime('%Y-%m-%d'),
                    app.status,
                    app.admission_year.name if app.admission_year else ''
                ])
            return response
        
        return redirect('admin_dashboard')

class CRERegistrationView(CreateView):
    template_name = 'admission_system/register.html'
    form_class = CRERegistrationForm
    success_url = reverse_lazy('cre_dashboard')

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect('cre_dashboard')
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        user = form.save(commit=False)
        user.set_password(form.cleaned_data['password'])
        user.save()
        CREProfile.objects.create(
            user=user,
            phone=form.cleaned_data.get('phone', '')
        )
        messages.success(self.request, "Account created successfully! Please wait for administrator approval before logging in.")
        return redirect('login')

class CRELoginView(LoginView):
    template_name = 'admission_system/login.html'
    redirect_authenticated_user = True

    def form_valid(self, form):
        remember_me = self.request.POST.get('remember_me')
        user = form.get_user()
        
        # Check if it's a CRE and if they are approved. A CRE promoted to
        # Executive (see ExecutiveProfile) skips this gate - being linked
        # there from the Django admin is itself the approval.
        cre_profile = getattr(user, 'cre_profile', None)
        if (cre_profile and not cre_profile.is_approved
                and not user.is_superuser and not is_executive_user(user)):
            from django.contrib.auth import logout
            logout(self.request)
            messages.error(self.request, "Your account is pending approval from the administrator.")
            return redirect('login')
            
        if not remember_me:
            # Set session to expire when browser closes
            self.request.session.set_expiry(0)
        else:
            # Set session to expire in 2 weeks
            self.request.session.set_expiry(1209600)  # 14 days in seconds
        return super().form_valid(form)

    def get_success_url(self):
        if is_executive_user(self.request.user):
            return reverse_lazy('executive_dashboard')
        if self.request.user.is_superuser:
            return reverse_lazy('admin_dashboard')
        if hasattr(self.request.user, 'finance_profile'):
            return reverse_lazy('finance_dashboard')
        if hasattr(self.request.user, 'campus_manager_profile'):
            return reverse_lazy('campus_manager_dashboard')
        return reverse_lazy('cre_dashboard')

class DashboardView(AcademicYearFilterMixin, LoginRequiredMixin, TemplateView):
    def get_template_names(self):
        if self.request.user.is_superuser:
            # We could have a separate admin dashboard if needed
            return ['admission_system/dashboard.html']
        return ['admission_system/dashboard.html']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        cre_profile = getattr(user, 'cre_profile', None)
        
        # If it's a superuser without a profile, create one for testing
        if not cre_profile and user.is_superuser:
            cre_profile, created = CREProfile.objects.get_or_create(user=user)
        
        if not cre_profile:
            context['no_profile'] = True
            return context

        if user.is_superuser:
            colleges = College.objects.all()
        else:
            colleges = cre_profile.allocated_colleges.all()
            
        referrals = Application.objects.filter(
            self.academic_year_q(), referred_by=cre_profile
        ).order_by('-applied_at')

        context.update({
            'cre_profile': cre_profile,
            'colleges': colleges,
            'referrals': referrals,
            'total_referrals': referrals.count(),
            'base_url': self.request.build_absolute_uri('/')[:-1],
            'is_cre': True,
            'is_dashboard': True
        })
        return context

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            # Resolved once, up front: an Executive is a CRE account whose
            # CREProfile has been linked to an ExecutiveProfile from the
            # Django admin - checked before the finance/campus-manager
            # branches and before the CRE-approval gate below, since being
            # promoted here is itself the approval (see is_executive_user).
            cre_profile = getattr(request.user, 'cre_profile', None)
            if cre_profile and hasattr(cre_profile, 'executive_profile'):
                return redirect('executive_dashboard')

            if hasattr(request.user, 'finance_profile'):
                return redirect('finance_dashboard')

            if hasattr(request.user, 'campus_manager_profile'):
                return redirect('campus_manager_dashboard')

            if cre_profile and not cre_profile.is_approved and not request.user.is_superuser:
                from django.contrib.auth import logout
                logout(request)
                messages.error(request, "Your account is pending approval. Please contact the administrator.")
                return redirect('login')

            if not cre_profile and not request.user.is_superuser:
                messages.error(request, "This account is not registered as a CRE.")
                return render(request, 'admission_system/home.html', {'error': True})

        return super().dispatch(request, *args, **kwargs)


class CREApplyCommissionView(LoginRequiredMixin, View):
    """
    Handles the "Apply for Commission" button on the CRE dashboard's
    referral list. Only visible/actionable for the CRE who actually made
    the referral (filtered by referred_by=request.user.cre_profile below,
    so a CRE can't apply for commission on someone else's referral), and
    only once the Campus Manager has marked that application eligible.
    Delegates the actual state change to Application.apply_for_commission()
    (models.py), which is what puts it on the Finance Manager's Commission
    Applications dashboard.
    """
    def post(self, request, *args, **kwargs):
        cre_profile = getattr(request.user, 'cre_profile', None)
        if not cre_profile:
            messages.error(request, "Only CRE accounts can apply for commission.")
            return redirect('cre_dashboard')

        application = get_object_or_404(
            Application.objects.select_related('student'),
            id=kwargs.get('app_id'), referred_by=cre_profile
        )

        if not application.eligible_for_commission:
            messages.error(request, f"{application.student.name} has not been marked eligible for commission yet.")
        elif application.commission_status == 'Pending':
            messages.info(request, f"Your commission application for {application.student.name} is already pending review.")
        elif application.commission_status == 'Finance Approved':
            messages.info(request, f"Your commission application for {application.student.name} has been approved by Finance and is awaiting the Executive's final sign-off.")
        elif application.commission_status == 'Approved':
            messages.info(request, f"Your commission application for {application.student.name} has already been approved.")
        elif application.commission_status == 'Settled':
            messages.info(request, f"The commission for {application.student.name} has already been settled - the transaction is complete.")
        else:
            application.apply_for_commission()
            messages.success(request, f"Commission application for {application.student.name} submitted. The finance team will review it.")

        return redirect('cre_dashboard')


class ExecutiveDashboardView(AcademicYearFilterMixin, ExecutiveRequiredMixin, TemplateView):
    """
    The Executive Portal: one network-wide command center for whoever
    holds ExecutiveProfile (a CRE account promoted from the Django admin
    - see ExecutiveProfile in models.py) to see every institution,
    student, application, rupee and partner across the whole platform at
    a glance.

    Deliberately read-only and self-contained: every action (approving a
    partner, verifying a payment, admitting a student, approving a
    commission) still happens on the existing Admin / Finance / Campus
    Manager portals, but this page does not link out to them - an
    Executive-promoted CRE has no access to those role-gated views. This
    view only aggregates what those already record, scoped by the same
    selected Academic Year as every other dashboard (see
    AcademicYearFilterMixin).
    """
    template_name = 'admission_system/executive_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        apps_qs = self.year_applications()

        # ---- Headline KPIs -------------------------------------------------
        total_students = Student.objects.filter(
            self.academic_year_q('applications__')
        ).distinct().count()
        total_applications = apps_qs.count()
        total_admitted = apps_qs.filter(status='Admitted').count()
        total_removed = apps_qs.filter(status='Removed').count()
        verified_revenue = apps_qs.filter(payment_status='Success').aggregate(
            total=Sum('amount_paid'))['total'] or 0
        pending_verification_count = apps_qs.filter(payment_status='Pending Verification').count()
        approved_commission_payout = apps_qs.filter(commission_status='Approved').aggregate(
            total=Sum('commission_amount'))['total'] or 0
        pending_commission_count = apps_qs.filter(commission_status='Pending').count()
        # Same year rule as the Commission Desk, so this tile always matches it.
        awaiting_executive_commission_count = apps_qs.filter(commission_status='Finance Approved').count()
        other_year_waiting = self.waiting_in_other_years(
            Application.objects.filter(commission_status='Finance Approved'))

        total_colleges = College.objects.count()
        total_partners = CREProfile.objects.count()
        pending_partner_approvals = CREProfile.objects.filter(is_approved=False).count()

        # Seats are per academic year, so these describe the selected year only.
        college_seats = college_seat_summaries(self.academic_year)
        total_seats = sum(summary.total for summary in college_seats.values())
        occupied_seats = sum(summary.filled for summary in college_seats.values())
        seat_utilization_pct = round((occupied_seats / total_seats) * 100, 1) if total_seats else 0

        attention_count = pending_partner_approvals + pending_verification_count + pending_commission_count

        # ---- Monthly trend (applications, admits, verified revenue) -------
        # Same applications as the headline KPIs, grouped by the month they
        # applied; falls back to the trailing 12 months when no Academic Year
        # has been configured.
        if self.academic_year:
            trend_qs = apps_qs
        else:
            today = timezone.localdate()
            trend_qs = Application.objects.filter(
                applied_at__date__gte=today.replace(day=1) - timedelta(days=365),
                applied_at__date__lte=today,
            )

        monthly = list(
            trend_qs.annotate(month=TruncMonth('applied_at'))
            .values('month')
            .annotate(
                applications=Count('id'),
                revenue=Sum('amount_paid', filter=Q(payment_status='Success')),
                admitted=Count('id', filter=Q(status='Admitted')),
            )
            .order_by('month')
        )
        trend_labels = [m['month'].strftime('%b %Y') for m in monthly]
        trend_applications = [m['applications'] for m in monthly]
        trend_revenue = [float(m['revenue'] or 0) for m in monthly]
        trend_admitted = [m['admitted'] for m in monthly]

        # ---- Payment status breakdown --------------------------------------
        payment_status_colors = {
            'Success': '#0ca30c',
            'Pending': '#fab219',
            'Pending Verification': '#3987e5',
            'Failed': '#d03b3b',
            'Rejected': '#ec835a',
        }
        payment_breakdown = list(
            apps_qs.values('payment_status').annotate(count=Count('id')).order_by('-count')
        )
        max_payment_count = max((row['count'] for row in payment_breakdown), default=0)
        for row in payment_breakdown:
            row['color'] = payment_status_colors.get(row['payment_status'], '#9085e9')
            row['pct'] = round((row['count'] / max_payment_count) * 100, 1) if max_payment_count else 0

        # ---- Institution-wise breakdown -------------------------------------
        # Looped rather than one heavily-annotated queryset: each college
        # needs independent Sum()/Count() aggregates across two different
        # related sets (applications and courses), which a single annotated
        # queryset would fan out/duplicate across. Institution count is
        # small, so this stays cheap.
        institutions = []
        for college in College.objects.all():
            college_apps = apps_qs.filter(college=college)
            seats = college_seats.get(college.id, SeatSummary())
            institutions.append({
                'college': college,
                'total_applications': college_apps.count(),
                'admitted': college_apps.filter(status='Admitted').count(),
                'revenue': college_apps.filter(payment_status='Success').aggregate(
                    total=Sum('amount_paid'))['total'] or 0,
                'total_seats': seats.total,
                'occupied_seats': seats.filled,
                'utilization_pct': round((seats.filled / seats.total) * 100, 1) if seats.total else 0,
            })
        institutions.sort(key=lambda d: d['revenue'], reverse=True)
        max_institution_revenue = max((d['revenue'] for d in institutions), default=0) or 1
        for d in institutions:
            d['revenue_pct'] = round((d['revenue'] / max_institution_revenue) * 100, 1)

        # ---- Partner (CRE) leaderboard --------------------------------------
        referred_and_paid = Q(referrals__payment_status='Success') & self.academic_year_q('referrals__')
        leaderboard = (
            CREProfile.objects.select_related('user')
            .annotate(
                successful_referrals=Count('referrals', filter=referred_and_paid),
                revenue_generated=Sum('referrals__amount_paid', filter=referred_and_paid),
            )
            .filter(successful_referrals__gt=0)
            .order_by('-revenue_generated')[:8]
        )

        # ---- Admission funnel -------------------------------------------------
        payment_success_count = apps_qs.filter(payment_status='Success').count()
        funnel_stage_colors = ['#86b6ef', '#2a78d6', '#184f95']
        funnel_raw = [
            ('Applied', total_applications),
            ('Payment Verified', payment_success_count),
            ('Admitted', total_admitted),
        ]
        funnel_max = funnel_raw[0][1] or 1
        funnel = [
            {
                'label': label, 'value': value,
                'pct': round((value / funnel_max) * 100, 1),
                'color': funnel_stage_colors[i],
            }
            for i, (label, value) in enumerate(funnel_raw)
        ]
        funnel_labels = [f['label'] for f in funnel]
        funnel_values = [f['value'] for f in funnel]

        leaderboard_list = list(leaderboard)
        max_leaderboard_revenue = max((float(cre.revenue_generated or 0) for cre in leaderboard_list), default=0) or 1
        for rank, cre in enumerate(leaderboard_list, start=1):
            cre.rank = rank
            cre.revenue_value = float(cre.revenue_generated or 0)
            cre.revenue_pct = round((cre.revenue_value / max_leaderboard_revenue) * 100, 1)
        leaderboard_names = [cre.user.username for cre in leaderboard_list]
        leaderboard_revenue = [cre.revenue_value for cre in leaderboard_list]
        leaderboard_referrals = [cre.successful_referrals for cre in leaderboard_list]

        # ---- Live activity feed -------------------------------------------
        # Merges three real, timestamped event sources network-wide
        # (nothing fabricated) and shows the most recent across all of them.
        # bg/fg are precomputed here (rather than branching in the template)
        # so the template only ever writes one unconditional style value.
        tone_styles = {
            'good': ('rgba(12,163,12,0.14)', '#0ca30c'),
            'serious': ('rgba(236,131,90,0.14)', '#ec835a'),
            'info': ('rgba(57,135,229,0.14)', '#3987e5'),
        }

        def _activity_item(at, icon, tone, text, by):
            bg, fg = tone_styles[tone]
            return {'at': at, 'icon': icon, 'text': text, 'by': by, 'bg': bg, 'fg': fg}

        # Admissions and commissions are those of the selected year; partners
        # joining the network are not tied to an academic year.
        activity = []
        for app in (apps_qs.filter(status='Admitted', admitted_at__isnull=False)
                    .select_related('student', 'college', 'closed_by').order_by('-admitted_at')[:6]):
            activity.append(_activity_item(
                app.admitted_at, 'user-check', 'good',
                f"{app.student.name} admitted to {app.college.name}",
                app.closed_by.username if app.closed_by else None,
            ))

        # status -> (icon, tone, wording)
        commission_stages = {
            'Finance Approved': ('badge-check', 'info', 'Commission approved by Finance for'),
            'Approved': ('badge-check', 'good', 'Commission given final approval for'),
            'Settled': ('wallet', 'good', 'Commission paid for'),
            'Rejected': ('badge-x', 'serious', 'Commission rejected for'),
        }
        commission_events = (
            apps_qs.filter(commission_status__in=list(commission_stages), commission_reviewed_at__isnull=False)
            # The time of the latest step the request has reached.
            .annotate(event_at=Coalesce(
                'commission_settled_at', 'commission_executive_reviewed_at', 'commission_reviewed_at'))
            .select_related(
                'student', 'commission_reviewed_by', 'commission_executive_reviewed_by', 'commission_settled_by')
            .order_by('-event_at')[:6]
        )
        for app in commission_events:
            icon, tone, wording = commission_stages[app.commission_status]
            text = f"{wording} {app.student.name}"
            if app.commission_status != 'Rejected' and app.commission_amount is not None:
                text += f" (₹{app.commission_amount})"
            actor = app.commission_settled_by or app.commission_executive_reviewed_by or app.commission_reviewed_by
            activity.append(_activity_item(
                app.event_at, icon, tone, text, actor.username if actor else None))

        for cre in CREProfile.objects.select_related('user').order_by('-user__date_joined')[:6]:
            activity.append(_activity_item(
                cre.user.date_joined, 'user-plus', 'info',
                f"{cre.user.username} joined the partner network",
                None,
            ))
        activity.sort(key=lambda a: a['at'], reverse=True)
        activity = activity[:10]

        context.update({
            'is_dashboard': True,
            'is_executive': True,
            'total_students': total_students,
            'total_applications': total_applications,
            'total_admitted': total_admitted,
            'total_removed': total_removed,
            'verified_revenue': verified_revenue,
            'approved_commission_payout': approved_commission_payout,
            'pending_commission_count': pending_commission_count,
            'awaiting_executive_commission_count': awaiting_executive_commission_count,
            'other_year_waiting': other_year_waiting,
            'pending_verification_count': pending_verification_count,
            'total_colleges': total_colleges,
            'total_partners': total_partners,
            'pending_partner_approvals': pending_partner_approvals,
            'attention_count': attention_count,
            'total_seats': total_seats,
            'occupied_seats': occupied_seats,
            'seat_utilization_pct': seat_utilization_pct,
            'trend_labels': trend_labels,
            'trend_applications': trend_applications,
            'trend_revenue': trend_revenue,
            'trend_admitted': trend_admitted,
            'payment_breakdown': payment_breakdown,
            'institutions': institutions,
            'leaderboard': leaderboard_list,
            'leaderboard_names': leaderboard_names,
            'leaderboard_revenue': leaderboard_revenue,
            'leaderboard_referrals': leaderboard_referrals,
            'funnel': funnel,
            'funnel_labels': funnel_labels,
            'funnel_values': funnel_values,
            'payment_success_count': payment_success_count,
            'activity': activity,
        })
        return context


class ExecutiveCommissionDashboardView(AcademicYearFilterMixin, ExecutiveRequiredMixin, TemplateView):
    """
    The Executive's Commission Desk: the final sign-off stage of the
    commission workflow. By the time an application lands here, Finance
    has already reviewed it and set the payout amount
    (commission_status == 'Finance Approved' - see
    Application.finance_approve_commission in models.py); nothing is
    payable until the Executive also signs off.

    Lists every CRE who currently has at least one application waiting
    at this stage - grouped by CRE, not a flat list of applications,
    since the Executive reviews a partner's whole outstanding book at
    once. Click into a CRE (see ExecutiveCommissionCREDetailView) for
    the itemised list to actually approve or reject.

    Shows the selected Academic Year only (the year the student was admitted
    into). Requests waiting in other years are pointed out on the page.
    """
    template_name = 'admission_system/executive_commission_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Annotate over the full (unfiltered) 'referrals' relation, with the
        # 'Finance Approved' condition applied inside each aggregate's own
        # filter= - not as an outer .filter(referrals__...) on the base
        # queryset beforehand. Pre-filtering the base queryset by the same
        # relation the aggregates also reference creates a second join,
        # which inflates Count/Sum beyond the correct per-CRE totals.
        # Matches the same pattern already used for the leaderboard above.
        awaiting_filter = Q(referrals__commission_status='Finance Approved') & self.academic_year_q('referrals__')
        cre_rows = (
            CREProfile.objects.select_related('user')
            .annotate(
                awaiting_count=Count('referrals', filter=awaiting_filter, distinct=True),
                awaiting_total=Sum('referrals__commission_amount', filter=awaiting_filter),
                oldest_awaiting_at=Min('referrals__commission_reviewed_at', filter=awaiting_filter),
            )
            .filter(awaiting_count__gt=0)
            .order_by('oldest_awaiting_at')
        )

        pending_apps = self.year_applications().filter(commission_status='Finance Approved')

        context.update({
            'other_year_waiting': self.waiting_in_other_years(
                Application.objects.filter(commission_status='Finance Approved')),
            'cre_rows': cre_rows,
            'awaiting_cre_count': cre_rows.count(),
            'awaiting_app_count': pending_apps.count(),
            'awaiting_total_amount': pending_apps.aggregate(total=Sum('commission_amount'))['total'] or 0,
            'is_dashboard': True,
            'is_executive': True,
        })
        return context


class ExecutiveCommissionCREDetailView(AcademicYearFilterMixin, ExecutiveRequiredMixin, TemplateView):
    """
    Drill-down from ExecutiveCommissionDashboardView: every commission
    application from one specific CRE, split into the ones awaiting the
    Executive's final sign-off (commission_status == 'Finance Approved'
    - actionable, with Approve/Reject buttons) and that CRE's own past
    commission history (Approved/Settled/Rejected - read-only context;
    'Approved' here just means the Finance Manager hasn't uploaded the
    payment receipt and settled it yet - see
    Application.settle_commission in models.py).

    Both lists show the selected Academic Year only, like
    ExecutiveCommissionDashboardView above.
    """
    template_name = 'admission_system/executive_commission_cre_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cre_profile = get_object_or_404(CREProfile.objects.select_related('user'), id=kwargs.get('cre_id'))

        cre_apps = self.year_applications().filter(referred_by=cre_profile)

        awaiting_apps = cre_apps.filter(
            commission_status='Finance Approved'
        ).select_related('student', 'college', 'course', 'commission_reviewed_by').order_by('commission_reviewed_at')

        history_apps = cre_apps.filter(
            commission_status__in=['Approved', 'Settled', 'Rejected']
        ).select_related(
            'student', 'college', 'course', 'commission_reviewed_by', 'commission_executive_reviewed_by',
            'commission_settled_by',
        ).order_by('-commission_reviewed_at')[:25]

        context.update({
            'cre_profile': cre_profile,
            'awaiting_apps': awaiting_apps,
            'awaiting_total': awaiting_apps.aggregate(total=Sum('commission_amount'))['total'] or 0,
            'history_apps': history_apps,
            'other_year_waiting': self.waiting_in_other_years(
                Application.objects.filter(referred_by=cre_profile, commission_status='Finance Approved')),
            'is_dashboard': True,
            'is_executive': True,
        })
        return context


class ExecutiveCommissionActionView(ExecutiveRequiredMixin, View):
    """
    Handles the Approve/Reject buttons on the Executive's Commission
    Desk (CRE detail page). Delegates to
    Application.executive_approve_commission() /
    executive_reject_commission() (models.py), which only act on
    applications still at the 'Finance Approved' stage, so a double
    click or a stale page can't double-process one. Always redirects
    back to the CRE detail page the action was taken from.
    """
    def post(self, request, *args, **kwargs):
        application = get_object_or_404(
            Application.objects.select_related('student', 'referred_by'), id=kwargs.get('app_id')
        )
        action = request.POST.get('action')

        if application.commission_status != 'Finance Approved':
            messages.info(request, f"The commission application for {application.student.name} has already moved on.")
        elif action == 'approve':
            application.executive_approve_commission(user=request.user)
            messages.success(request, f"Final approval given for {application.student.name}'s ₹{application.commission_amount} commission.")
        elif action == 'reject':
            application.executive_reject_commission(user=request.user)
            messages.warning(request, f"Commission rejected for {application.student.name}.")

        return redirect('executive_commission_cre_detail', cre_id=application.referred_by_id)


from .forms import StudentAdmissionForm
from .models import FinanceProfile

def apply_admission(request, college_slug, username, cre_id):
    college = get_object_or_404(College, slug=college_slug)
    # username is validated against the CRE's actual account here so a
    # mismatched/stale username in the URL doesn't silently attribute the
    # referral to the wrong CRE.
    referrer = get_object_or_404(CREProfile, cre_id=cre_id, user__username=username)

    # If this CRE has since been deallocated from this college, the referral
    # link is dead. Checked live against allocated_colleges (not a separate
    # blacklist), so re-allocating the college instantly revives the link.
    # Superuser CRE profiles (auto-created for dashboard testing) are exempt
    # since they aren't given real per-college allocations.
    if not referrer.user.is_superuser and not referrer.allocated_colleges.filter(pk=college.pk).exists():
        raise Http404("This referral link is no longer active.")

    # P1 fix: a validation error used to always visually appear attached to
    # Step 1 of the wizard, whichever step the failing field actually lives
    # on, because nothing told the template which step to show. Each college
    # template's own JS now reads this field name, finds it in the rendered
    # (bound) form, and jumps to whichever step actually contains it -
    # entirely in the DOM, so it works regardless of how a given template
    # groups fields into steps (they're not identical across all 14).
    first_error_field = ''

    # Retrieve pending data from session
    pending_student_data = request.session.get('pending_student_data')
    # Per-field map (doc_field -> stored path), not just a boolean - see the
    # P0 fix note on StudentAdmissionForm.__init__ for why this matters.
    pending_files_in_session = request.session.get('pending_files') or {}

    if request.method == 'POST':
        form = StudentAdmissionForm(request.POST, request.FILES, college=college, pending_files=pending_files_in_session)
        if form.is_valid():
            # Save student data to session
            student_data = {
                'email': form.cleaned_data['email'],
                'dob': form.cleaned_data['dob'].isoformat() if form.cleaned_data['dob'] else None,
                'gender': form.cleaned_data['gender'],
                'aadhar_number': form.cleaned_data['aadhar_number'],
                'blood_group': form.cleaned_data['blood_group'],
                'category': form.cleaned_data['category'],
                'permanent_address': form.cleaned_data['permanent_address'],
                'correspondence_address': form.cleaned_data['correspondence_address'],
                'state': form.cleaned_data['state'],
                'city': form.cleaned_data['city'],
                'father_name': form.cleaned_data['father_name'],
                'father_mobile': form.cleaned_data['father_mobile'],
                'father_occupation': form.cleaned_data['father_occupation'],
                'mother_name': form.cleaned_data['mother_name'],
                'mother_mobile': form.cleaned_data['mother_mobile'],
                'mother_occupation': form.cleaned_data['mother_occupation'],
                'guardian_name': form.cleaned_data['guardian_name'],
                'guardian_mobile': form.cleaned_data['guardian_mobile'],
                'preferred_contact': form.cleaned_data['preferred_contact'],
                'name': form.cleaned_data['name'],
                'phone': form.cleaned_data['phone'],
            }
            
            # Check for existing application before proceeding
            student = Student.objects.filter(email=student_data['email']).first()
            if not student:
                student = Student.objects.filter(phone=student_data['phone']).first()
                
            if student:
                course = form.cleaned_data['course']
                existing_app = Application.objects.filter(student=student, college=college, course=course).first()
                if existing_app:
                    if existing_app.payment_status == 'Success':
                        messages.success(request, f"You have already successfully applied for {course.name} at {college.name}.")
                        return redirect('apply_admission', college_slug=college.slug, username=username, cre_id=cre_id)
                    elif existing_app.payment_status == 'Pending Verification':
                        if existing_app.referred_by and existing_app.referred_by.cre_id != referrer.cre_id:
                            messages.error(request, f"This student is already registered through another partner for {course.name}. Duplicate registrations across different partners are not allowed.")
                            return redirect('apply_admission', college_slug=college.slug, username=username, cre_id=cre_id)
                        messages.warning(request, "Your previous payment for this course is currently being verified. Please do not pay again.")
                        return redirect('apply_admission', college_slug=college.slug, username=username, cre_id=cre_id)

                    if existing_app.referred_by and existing_app.referred_by.cre_id != referrer.cre_id:
                        messages.error(request, f"This student was previously registered through another partner. Please contact the administrator for cross-partner transfers.")
                        return redirect('apply_admission', college_slug=college.slug, username=username, cre_id=cre_id)

            # Save application data to session
            course = form.cleaned_data['course']
            source = form.cleaned_data.get('source', '')
            
            application_data = {
                'college': college.id,
                'course': course.id,
                'addon_course': form.cleaned_data['addon_course'],
                'source': source,
                'referred_by': referrer.id,
            }
            
            # Handle file uploads (save temporarily to default storage, keep path in session)
            from django.core.files.storage import default_storage
            from django.core.files.base import ContentFile
            import os
            
            file_paths = request.session.get('pending_files', {})
            
            for doc_field in ['doc_10th', 'doc_11th', 'doc_12th', 'doc_aadhar', 'photo']:
                uploaded_file = form.cleaned_data.get(doc_field)
                if uploaded_file:
                    # Clean up old file if replacing
                    if doc_field in file_paths and default_storage.exists(file_paths[doc_field]):
                        default_storage.delete(file_paths[doc_field])

                    file_name = default_storage.save(f"temp/{uploaded_file.name}", ContentFile(uploaded_file.read()))
                    file_paths[doc_field] = file_name

            request.session['pending_student_data'] = student_data
            request.session['pending_application_data'] = application_data
            request.session['pending_files'] = file_paths
            request.session['pending_college_slug'] = college_slug
            request.session['pending_username'] = username
            request.session['pending_cre_id'] = str(cre_id)
            
            return redirect('manual_payment')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{form.fields[field].label}: {error}")
            if form.errors:
                first_error_field = next(iter(form.errors))
    else:
        # Pre-fill form if session data exists
        initial_data = {}
        if pending_student_data:
            initial_data.update(pending_student_data)
        
        pending_app_data = request.session.get('pending_application_data')
        if pending_app_data:
            initial_data['course'] = pending_app_data.get('course')
            initial_data['addon_course'] = pending_app_data.get('addon_course')
            initial_data['source'] = pending_app_data.get('source')
            
        form = StudentAdmissionForm(college=college, initial=initial_data, pending_files=pending_files_in_session)

    courses = college.courses.all()
    
    template_slug = college.slug.lower()
    if template_slug == 'jbc':
        template_slug = 'jbcmet'
        
    template_name = f'admission_system/college_{template_slug}.html'
    try:
        from django.template.loader import get_template
        get_template(template_name)
    except:
        template_name = 'admission_system/college_static.html'

    return render(request, template_name, {
        'college': college,
        'courses': courses,
        'username': username,
        'cre_id': cre_id,
        'form': form,
        'first_error_field': first_error_field,
    })

from django.db import transaction

# Session key: ids of the applications submitted from this browser.
_OWN_APPLICATIONS_KEY = 'own_application_ids'


def manual_payment(request):
    pending_student_data = request.session.get('pending_student_data')
    pending_application_data = request.session.get('pending_application_data')
    pending_files = request.session.get('pending_files', {})
    college_slug = request.session.get('pending_college_slug')
    username = request.session.get('pending_username')
    cre_id = request.session.get('pending_cre_id')

    if not all([pending_student_data, pending_application_data, college_slug, username, cre_id]):
        messages.error(request, "No pending application found. Please fill out the admission form first.")
        return redirect('home')

    college = get_object_or_404(College, slug=college_slug)
    course = get_object_or_404(Course, id=pending_application_data['course'])

    if request.method == "POST":
        transaction_id = (request.POST.get('transaction_id') or '').strip()
        payment_screenshot = request.FILES.get('payment_screenshot')

        # P1 fix: the field was described to users as "a 12-digit numeric
        # code received after payment" but nothing enforced that - any
        # length or characters (including letters/special characters) was
        # accepted and saved as the payment's transaction reference,
        # defeating the whole point of being able to match it against the
        # actual UPI/bank statement during verification.
        if transaction_id and payment_screenshot and not re.fullmatch(r'\d{12}', transaction_id):
            messages.error(request, "Enter a valid 12-digit UPI Transaction ID (numbers only).")
            return render(request, 'admission_system/manual_payment.html', {
                'college': college,
                'course': course,
                'college_slug': college_slug,
                'username': username,
                'cre_id': cre_id,
                'upi_id': college.upi_id or settings.UPI_ID,
                'upi_payee_name': college.upi_payee_name or settings.UPI_PAYEE_NAME
            })

        if transaction_id and payment_screenshot:
            if Application.objects.filter(transaction_id=transaction_id).exists():
                messages.error(request, "This Transaction ID has already been used. Please provide the unique ID for this payment.")
                return render(request, 'admission_system/manual_payment.html', {
                    'college': college,
                    'course': course,
                    'college_slug': college_slug,
                    'username': username,
                    'cre_id': cre_id,
                    'upi_id': college.upi_id or settings.UPI_ID,
                    'upi_payee_name': college.upi_payee_name or settings.UPI_PAYEE_NAME
                })

            try:
                with transaction.atomic():
                    # 1. Save/Update Student
                    email = pending_student_data['email']
                    student, created = Student.objects.update_or_create(
                        email=email,
                        defaults={
                            'name': pending_student_data['name'],
                            'phone': pending_student_data['phone'],
                            'dob': pending_student_data.get('dob') if pending_student_data.get('dob') else None,
                            'gender': pending_student_data.get('gender'),
                            'aadhar_number': pending_student_data.get('aadhar_number'),
                            'blood_group': pending_student_data.get('blood_group'),
                            'category': pending_student_data.get('category'),
                            'permanent_address': pending_student_data.get('permanent_address'),
                            'correspondence_address': pending_student_data.get('correspondence_address'),
                            'state': pending_student_data.get('state'),
                            'city': pending_student_data.get('city'),
                            'father_name': pending_student_data.get('father_name'),
                            'father_mobile': pending_student_data.get('father_mobile'),
                            'father_occupation': pending_student_data.get('father_occupation'),
                            'mother_name': pending_student_data.get('mother_name'),
                            'mother_mobile': pending_student_data.get('mother_mobile'),
                            'mother_occupation': pending_student_data.get('mother_occupation'),
                            'guardian_name': pending_student_data.get('guardian_name'),
                            'guardian_mobile': pending_student_data.get('guardian_mobile'),
                            'preferred_contact': pending_student_data.get('preferred_contact'),
                        }
                    )

                    # 1b. Attach the passport-size photo to the Student record
                    # (not Application - it's a student identity attribute).
                    # Staged earlier in apply_admission() the same way the
                    # 10th/11th/12th/Aadhar docs are, as a temp file in
                    # default_storage, keyed by field name in pending_files.
                    from django.core.files.storage import default_storage as _default_storage
                    from django.core.files import File as _File
                    import os as _os
                    photo_path = pending_files.get('photo')
                    if photo_path and _default_storage.exists(photo_path):
                        with _default_storage.open(photo_path) as f:
                            student.photo.save(_os.path.basename(photo_path), _File(f))
                        _default_storage.delete(photo_path)
                        student.save()

                    # 2. Check for duplicate successful application just in case
                    if Application.objects.filter(student=student, college=college, course=course, payment_status='Success').exists():
                        messages.error(request, f"You have already successfully applied for {course.name} at {college.name}.")
                        return redirect('apply_admission', college_slug=college_slug, username=username, cre_id=cre_id)

                    # 3. Resolve ForeignKey objects
                    referrer = None
                    cre_profile_id = pending_application_data.get('referred_by')
                    if cre_profile_id:
                        referrer = get_object_or_404(CREProfile, id=cre_profile_id)

                        # Second checkpoint: the CRE may have been deallocated
                        # from this college after the student filled the form
                        # but before paying. Block the save rather than let a
                        # dead link's submission slip through at the last step.
                        if not referrer.user.is_superuser and not referrer.allocated_colleges.filter(pk=college.pk).exists():
                            for key in ['pending_student_data', 'pending_application_data', 'pending_files', 'pending_college_slug', 'pending_username', 'pending_cre_id']:
                                if key in request.session:
                                    del request.session[key]
                            messages.error(request, "This referral link is no longer active. Please contact the institution directly.")
                            return redirect('home')

                    source = pending_application_data.get('source')

                    # 4. Save/Update Application
                    app, _ = Application.objects.update_or_create(
                        student=student, college=college, course=course,
                        defaults={
                            'addon_course': pending_application_data.get('addon_course'),
                            'source': source,
                            'referred_by': referrer,
                            'payment_status': 'Pending Verification',
                            'transaction_id': transaction_id,
                            'payment_screenshot': payment_screenshot,
                        }
                    )
                    
                    # Process files from default_storage
                    from django.core.files.storage import default_storage
                    from django.core.files import File
                    import os
                    for doc_field in ['doc_10th', 'doc_11th', 'doc_12th', 'doc_aadhar']:
                        file_path = pending_files.get(doc_field)
                        if file_path and default_storage.exists(file_path):
                            with default_storage.open(file_path) as f:
                                getattr(app, doc_field).save(os.path.basename(file_path), File(f))
                            default_storage.delete(file_path)
                    
                    app.save()

                # Clear pending data from session on success
                for key in ['pending_student_data', 'pending_application_data', 'pending_files', 'pending_college_slug', 'pending_username', 'pending_cre_id']:
                    if key in request.session:
                        del request.session[key]

                # Lets this browser download the form it has just submitted.
                own_ids = request.session.get(_OWN_APPLICATIONS_KEY, [])
                request.session[_OWN_APPLICATIONS_KEY] = [*own_ids, app.pk][-20:]

                return render(request, 'admission_system/success.html', {'college': college, 'app': app, 'username': username, 'cre_id': cre_id})

            except Exception as e:
                messages.error(request, f"An error occurred while saving your application: {e}")
                return render(request, 'admission_system/manual_payment.html', {
                    'college': college,
                    'course': course,
                    'college_slug': college_slug,
                    'username': username,
                    'cre_id': cre_id,
                    'upi_id': college.upi_id or settings.UPI_ID,
                    'upi_payee_name': college.upi_payee_name or settings.UPI_PAYEE_NAME
                })
        else:
            messages.error(request, "Please provide both Transaction ID and the Payment Screenshot.")

    return render(request, 'admission_system/manual_payment.html', {
        'college': college,
        'course': course,
        'college_slug': college_slug,
        'username': username,
        'cre_id': cre_id,
        'upi_id': college.upi_id or settings.UPI_ID,
        'upi_payee_name': college.upi_payee_name or settings.UPI_PAYEE_NAME
    })

def home(request):
    if request.user.is_authenticated and hasattr(request.user, 'cre_profile'):
        return redirect('cre_dashboard')
    return render(request, 'admission_system/home.html')


# P1 fix: every "Privacy Policy" / "Terms of Service" link across the site
# (the generic base.html footer, every per-college college_base.html
# footer, and college_elims.html's own footer) used a bare href="#"
# placeholder - there was no privacy_policy/terms_of_service view or
# template anywhere, so the link just jumped to the top of whichever page
# it was on (read by testers as "does nothing"/"redirects to About", since
# the top of a college page is its #about hero section). These two simple
# views give the links somewhere real to go.
def privacy_policy(request):
    return render(request, 'admission_system/privacy_policy.html')


def terms_of_service(request):
    return render(request, 'admission_system/terms_of_service.html')


# P2 fix: the admission form's multi-step flow (see apply_admission below)
# already lets a student re-open the form and shows a "Already uploaded: X"
# note next to each document field instead of re-asking for the file - but
# the note was text-only, with no way to actually see what was uploaded
# before submitting. This view serves that one pending file back for
# preview/"View". It only ever reads a path this same session itself wrote
# into request.session['pending_files'] a moment earlier in apply_admission,
# for one of the fixed field names the form uses - there's no way to pass in
# an arbitrary path, and no other session can reach another session's files.
# Same default_storage.url() + redirect pattern as
# download_application_document/download_student_photo above, so this works
# the same whether default_storage is local disk (redirects to the /media/
# path) or S3 (redirects to a presigned URL) - no need to stream the file's
# bytes through this view ourselves either way.
_PENDING_FILE_FIELDS = ('doc_10th', 'doc_11th', 'doc_12th', 'doc_aadhar', 'photo')


def preview_pending_file(request, field_name):
    from django.core.files.storage import default_storage

    if field_name not in _PENDING_FILE_FIELDS:
        raise Http404("Unknown field")

    file_path = request.session.get('pending_files', {}).get(field_name)
    if not file_path or not default_storage.exists(file_path):
        raise Http404("No pending file for this field")

    return redirect(default_storage.url(file_path))


def check_username(request):
    """API endpoint for live username-availability checking on the CRE
    registration form. Called as the user types/leaves the username
    field, so a duplicate is caught right away instead of only after
    the whole form is submitted. If the username is taken, a free
    alternative is suggested using a regex-based numeric-suffix scheme
    (see utils.suggest_unique_username)."""
    username = request.GET.get('username', '').strip()

    if not username:
        return JsonResponse({'available': None})

    if is_username_taken(username):
        suggestion = suggest_unique_username(username)
        message = f"'{username}' is already taken."
        if suggestion:
            message += f" Try '{suggestion}'."
        return JsonResponse({
            'available': False,
            'suggestion': suggestion,
            'message': message,
        })

    return JsonResponse({'available': True, 'message': f"'{username}' is available."})


def check_duplicate_application(request):
    """API endpoint to check if a student with the given aadhar number
    has already applied for the same course at the same college."""
    aadhar_number = request.GET.get('aadhar_number', '').strip()
    course_id = request.GET.get('course_id', '').strip()
    college_slug = request.GET.get('college_slug', '').strip()

    if not aadhar_number or not course_id or not college_slug:
        return JsonResponse({'exists': False})

    try:
        college = College.objects.get(slug=college_slug)
    except College.DoesNotExist:
        return JsonResponse({'exists': False})

    existing = Application.objects.filter(
        student__aadhar_number=aadhar_number,
        course_id=course_id,
        college=college,
    ).select_related('student', 'course').first()

    if existing:
        return JsonResponse({
            'exists': True,
            'student_name': existing.student.name,
            'course_name': existing.course.name,
            'payment_status': existing.payment_status,
            'message': f"A student with this Aadhar number has already applied for {existing.course.name} at {college.name}. (Status: {existing.payment_status})"
        })

    return JsonResponse({'exists': False})

def _pdf_link_callback(uri, rel):
    """
    xhtml2pdf's link_callback: resolves an <img src="..."> URI to something
    it can actually read.

    - An absolute http(s) URL (the student's photo when stored on S3, where
      Student.photo.url returns a full, signed S3 URL) is passed through
      unchanged - xhtml2pdf fetches it over the network itself.
    - A local MEDIA_URL-relative path (photo stored on local FileSystemStorage
      in dev, where .url() returns e.g. "/media/student_photos/x.jpg") is
      resolved to an absolute filesystem path under MEDIA_ROOT, since
      xhtml2pdf can't resolve a site-relative URL on its own.
    """
    if uri.startswith('http://') or uri.startswith('https://'):
        return uri

    # P1 fix: STATIC_URL is 'static/' (no leading slash, Django's own
    # default), but every locally-hosted College.logo_url in the database
    # is stored *with* a leading slash ('/static/admission_system/...'),
    # since that's what both {% static %} and manual entry produce.
    # uri.startswith(settings.STATIC_URL) was therefore comparing
    # "/static/..." against "static/" and always failing, so the URI fell
    # through to the final `return uri` unresolved - a bare site-relative
    # path xhtml2pdf can't read from disk - and the logo silently went
    # missing from the downloaded/printed application PDF ("Logo missing
    # in application form output", reported against Jai Bharath, but the
    # same gap affects every college whose logo_url is a local static path
    # rather than an external http(s) URL: Yeldo Mar, ELIMS, Al Azhar,
    # MES-Kunnukara). Stripping a leading slash from both the URI and each
    # setting before comparing makes the match work regardless of which
    # form either one happens to use.
    normalized_uri = uri.lstrip('/')
    media_url = settings.MEDIA_URL.lstrip('/')
    static_url = settings.STATIC_URL.lstrip('/')

    if normalized_uri.startswith(media_url):
        path = os.path.join(settings.MEDIA_ROOT, normalized_uri[len(media_url):])
    elif normalized_uri.startswith(static_url):
        path = os.path.join(settings.STATIC_ROOT, normalized_uri[len(static_url):])
    else:
        return uri

    return path


def _may_download_application(request, app: Application) -> bool:
    """
    The form carries Aadhaar, address and family phone numbers: only the
    browser that submitted it, or the staff who handle it, may download it.
    """
    if app.pk in request.session.get(_OWN_APPLICATIONS_KEY, []):
        return True
    user = request.user
    if not user.is_authenticated:
        return False
    if user.is_superuser or hasattr(user, 'finance_profile') or is_executive_user(user):
        return True
    manager = getattr(user, 'campus_manager_profile', None)
    if manager:
        return manager.college_id == app.college_id
    cre_profile = getattr(user, 'cre_profile', None)
    return bool(cre_profile and app.referred_by_id == cre_profile.pk)


def download_application_pdf(request, app_id):
    app = get_object_or_404(Application.objects.select_related('student', 'college', 'course'), id=app_id)
    if not _may_download_application(request, app):
        # Same answer as a missing id, so ids can't be probed.
        raise Http404("No application found.")
    template_path = 'admission_system/pdf_template.html'
    context = {'app': app}

    # Create a Django response object, and specify content_type as pdf
    response = HttpResponse(content_type='application/pdf')
    # if you want to download it, uncomment below
    response['Content-Disposition'] = f'attachment; filename="Application_Form_{app.student.name.replace(" ", "_")}.pdf"'

    # find the template and render it.
    template = get_template(template_path)
    html = template.render(context)

    # create a pdf
    from xhtml2pdf import pisa
    pisa_status = pisa.CreatePDF(
       html, dest=response, link_callback=_pdf_link_callback)

    # if error then show some funny view
    if pisa_status.err:
       return HttpResponse('We had some errors <pre>' + html + '</pre>')
    return response
