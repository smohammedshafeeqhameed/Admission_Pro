from django.db import models, transaction
from django.db.models import F
from django.contrib.auth.models import User
from django.utils import timezone
import uuid
from .validators import validate_photo

class College(models.Model):
    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(unique=True)
    description = models.TextField()
    website_content = models.TextField(help_text="HTML content for the college static page")
    theme_color = models.CharField(max_length=7, default="#6366f1", help_text="HEX color code for institutional branding")
    logo_url = models.URLField(blank=True, null=True, help_text="URL to the institution's logo")

    # Letterhead details shown on the printable admission application form
    # (download_application_pdf / pdf_template.html). All optional so the
    # form still renders cleanly for a college that hasn't filled these in.
    affiliation = models.CharField(max_length=255, blank=True, null=True, help_text="e.g. 'Affiliated to Mahatma Gandhi University' - shown under the college name on the application form")
    address = models.TextField(blank=True, null=True, help_text="Full postal address, shown on the application form letterhead")
    phone = models.CharField(max_length=100, blank=True, null=True, help_text="Contact phone number(s), shown on the application form")
    email = models.EmailField(blank=True, null=True, help_text="Admissions contact email, shown on the application form")
    website = models.URLField(blank=True, null=True, help_text="College website, shown on the application form")

    # Custom Payment Settings
    upi_id = models.CharField(max_length=255, blank=True, null=True, help_text="Specific UPI ID for this college (e.g., college@sbi)")
    upi_payee_name = models.CharField(max_length=255, blank=True, null=True, help_text="Payee name for UPI (e.g., ABC College)")
    payment_qr_image = models.ImageField(upload_to="college_qrs/", blank=True, null=True, help_text="Upload static QR code image (if empty, dynamic QR is shown using UPI ID)")
    bank_details = models.TextField(blank=True, null=True, help_text="Bank Account Number, IFSC Code, Account Name, etc.")

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    def contact_line(self):
        """Phone / email / website joined for the application-form letterhead; blank parts are skipped."""
        parts = [p for p in [self.phone, self.email, self.website] if p]
        return "   |   ".join(parts)

class Course(models.Model):
    # P1 fix: Jai Bharath's "Programs We Offer" page has category filter tabs
    # (B.Tech Engineering / Diploma / Management) that used to match against
    # `course.name|slice:'1:6'` - a fake category key sliced from the course
    # name, which essentially never matched the real tab keys (btech/diploma/
    # mgmt), so every filter but "All Programs" showed a blank grid. This is
    # the real field that filter now reads. Only Jai Bharath's template
    # (college_jbcmet.html) currently has a category-filter UI, so every
    # other college's courses are expected to stay blank - add more choices
    # here first if another college's template grows the same kind of filter.
    CATEGORY_CHOICES = [
        ('', '— No category —'),
        ('btech', 'B.Tech Engineering'),
        ('diploma', 'Diploma'),
        ('mgmt', 'Management'),
    ]

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='courses')
    name = models.CharField(max_length=255)
    description = models.TextField()
    category = models.CharField(
        max_length=20, blank=True, default='', choices=CATEGORY_CHOICES,
        help_text="Used by Jai Bharath's 'Programs We Offer' filter tabs (B.Tech/Diploma/Management). Leave blank for colleges that don't have this filter."
    )

    class Meta:
        unique_together = ('college', 'name')

    def __str__(self):
        return f"{self.name} - {self.college.name}"

class AddonCourse(models.Model):
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='addon_courses')
    name = models.CharField(max_length=255)

    class Meta:
        # P0 hardening: bug reports found the same add-on duplicated under
        # one course (e.g. BCA KTU at Al Azhar). No duplicates exist in the
        # data today, but nothing stopped it from happening again - this
        # constraint matches the one Course already has on (college, name).
        unique_together = ('course', 'name')

    def __str__(self):
        return f"{self.name} (Addon for {self.course.name})"

class CREProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='cre_profile')
    cre_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    phone = models.CharField(max_length=15, blank=True)
    is_approved = models.BooleanField(default=False, help_text="Admin approval status for dashboard access")
    allocated_colleges = models.ManyToManyField(College, blank=True, related_name='assigned_cres')
    
    def __str__(self):
        return f"CRE: {self.user.username}"

class FinanceProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='finance_profile')
    phone = models.CharField(max_length=15, blank=True)
    
    def __str__(self):
        return f"Finance Manager: {self.user.username}"

class CampusManagerProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='campus_manager_profile')
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='managers')
    phone = models.CharField(max_length=15, blank=True)

    def __str__(self):
        return f"Campus Manager: {self.user.username} ({self.college.name})"

class ExecutiveProfile(models.Model):
    """
    Promotes an existing CRE account to Executive: a network-wide,
    read-only analytics command center that sees every institution,
    student and rupee at once.

    Deliberately keyed to CREProfile, not User - there is no separate
    Executive login. The Django super admin grants this entirely from
    /admin/: open "Executive Profiles" -> "Add", pick the CRE Profile to
    promote, and save. The moment that row exists, that CRE's own account
    is redirected to the Executive Portal instead of its normal referral
    dashboard (see ExecutiveRequiredMixin and the login/dispatch routing
    in views.py); deleting the row revokes it immediately. This is not
    related to is_superuser and does not appear anywhere in the Admin
    Control Center - it is a separate portal for a separate purpose.
    """
    cre_profile = models.OneToOneField(CREProfile, on_delete=models.CASCADE, related_name='executive_profile')
    title = models.CharField(
        max_length=100, blank=True,
        help_text="e.g. 'Chief Executive Officer', 'Director of Operations' - shown on the Executive Portal."
    )

    def __str__(self):
        return f"Executive: {self.cre_profile.user.username}"

class Student(models.Model):
    GENDER_CHOICES = [('', '----------'), ('M', 'Male'), ('F', 'Female'), ('O', 'Other')]
    BLOOD_GROUP_CHOICES = [('', '----------'), ('A+', 'A+'), ('A-', 'A-'), ('B+', 'B+'), ('B-', 'B-'), ('O+', 'O+'), ('O-', 'O-'), ('AB+', 'AB+'), ('AB-', 'AB-')]
    # P2 fix: "Category"/"Social Category" was a bare free-text field with no
    # dropdown, label help, or placeholder (bug report: users "don't know
    # what to enter") - the live data showed exactly that confusion, with
    # students submitting values like "Good" instead of an actual category.
    # These are the standard Indian admission/reservation categories; swap
    # this list if the institution uses different terminology.
    CATEGORY_CHOICES = [('', '----------'), ('General', 'General / OC'), ('OBC', 'OBC'), ('SC', 'SC'), ('ST', 'ST'), ('EWS', 'EWS'), ('Other', 'Other')]

    name = models.CharField(max_length=255)
    email = models.EmailField()
    phone = models.CharField(max_length=15)
    dob = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=1, choices=GENDER_CHOICES, null=True, blank=True)
    aadhar_number = models.CharField(max_length=12, null=True, blank=True)
    blood_group = models.CharField(max_length=3, choices=BLOOD_GROUP_CHOICES, null=True, blank=True)
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, null=True, blank=True)
    
    permanent_address = models.TextField(null=True, blank=True)
    correspondence_address = models.TextField(null=True, blank=True)
    state = models.CharField(max_length=100, null=True, blank=True)
    city = models.CharField(max_length=100, null=True, blank=True)
    
    father_name = models.CharField(max_length=255, null=True, blank=True)
    father_mobile = models.CharField(max_length=15, null=True, blank=True)
    father_occupation = models.CharField(max_length=255, null=True, blank=True)
    
    mother_name = models.CharField(max_length=255, null=True, blank=True)
    mother_mobile = models.CharField(max_length=15, null=True, blank=True)
    mother_occupation = models.CharField(max_length=255, null=True, blank=True)
    
    guardian_name = models.CharField(max_length=255, null=True, blank=True)
    guardian_mobile = models.CharField(max_length=15, null=True, blank=True)
    preferred_contact = models.CharField(max_length=50, choices=[('Student', 'Student'), ('Parent', 'Parent'), ('Guardian', 'Guardian')], default='Student')

    # Passport-size photo, shown across the Super Admin portal. Nullable so
    # existing students (applied before this field existed) don't break;
    # the application form makes it mandatory for new submissions.
    photo = models.ImageField(
        upload_to='student_photos/',
        null=True, blank=True,
        validators=[validate_photo],
        help_text="Passport-size photo (JPEG/PNG, max 2MB, passport-style portrait dimensions)"
    )

    def __str__(self):
        return self.name

class ApplicationSource(models.Model):
    name = models.CharField(max_length=255, unique=True)

    def __str__(self):
        return self.name

from django.core.exceptions import ValidationError


class AcademicYear(models.Model):
    """
    A single academic year/session (e.g. "2026-2027"), configured by the
    Django admin with a start and end date. This is the global period
    used across every portal dashboard to slice performance data: cards,
    seat/enrollment counts, revenue, and student lists are all scoped by
    matching Application.applied_at against [start_date, end_date].

    See utils.resolve_selected_academic_year and
    views.AcademicYearFilterMixin for how a request's selected year is
    resolved and applied to querysets.
    """
    name = models.CharField(max_length=20, unique=True, help_text='e.g. "2026-2027"')
    start_date = models.DateField(help_text="First day of this academic year.")
    end_date = models.DateField(help_text="Last day of this academic year.")
    is_current = models.BooleanField(
        default=False,
        help_text=(
            "Manual fallback only. The portal automatically treats the "
            "academic year whose start/end date contains today as current; "
            "this flag is only used as a fallback when no year's date range "
            "covers today (e.g. a gap between two years)."
        )
    )

    class Meta:
        ordering = ['-start_date']

    def __str__(self):
        return self.name

    def clean(self):
        if self.start_date and self.end_date and self.start_date >= self.end_date:
            raise ValidationError({'end_date': "End date must be after the start date."})
        if self.start_date and self.end_date:
            overlapping = AcademicYear.objects.filter(
                start_date__lte=self.end_date,
                end_date__gte=self.start_date,
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)
            clash = overlapping.first()
            if clash:
                raise ValidationError(
                    f"This date range overlaps with another academic year ({clash})."
                )

    @classmethod
    def get_current(cls):
        """
        The 'current' academic year: the one whose [start_date, end_date]
        contains today, if any; otherwise the one manually flagged
        is_current=True; otherwise the most recently-started year;
        otherwise None if no academic years have been configured yet.
        """
        today = timezone.localdate()
        ay = cls.objects.filter(start_date__lte=today, end_date__gte=today).first()
        if ay:
            return ay
        ay = cls.objects.filter(is_current=True).first()
        if ay:
            return ay
        return cls.objects.order_by('-start_date').first()


class SeatsFullError(Exception):
    """Raised when a course has no free seat left in the chosen academic year."""

    def __init__(self, academic_year, total_seats):
        self.academic_year = academic_year
        self.total_seats = total_seats
        super().__init__(f"All {total_seats} seats for {academic_year} are filled.")


class CourseSeatAllocation(models.Model):
    """
    Seat capacity of one course in one academic year. Every intake gets its
    own row, so setting next year's seats never changes this year's.

    Only the capacity is stored. The number of seats *filled* is always
    counted live from Application (status='Admitted' with this
    admission_year - see seats.py), so there is no running counter that
    can drift out of step with the applications.

    No row, or total_seats=0, means seats aren't tracked for that course in
    that year, so admissions are not limited.
    """
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='seat_allocations')
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.CASCADE, related_name='seat_allocations')
    total_seats = models.PositiveIntegerField(
        default=0,
        help_text="Intake capacity for this course in this academic year. 0 = not tracked (no limit)."
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # No default ordering on purpose: it would leak into the GROUP BY of
        # the seat aggregates in seats.py.
        constraints = [
            models.UniqueConstraint(fields=['course', 'academic_year'], name='uniq_seats_per_course_year'),
        ]

    def __str__(self):
        return f"{self.course} - {self.academic_year}: {self.total_seats} seats"

    @classmethod
    def set_seats(cls, course, academic_year, total_seats):
        """Creates or updates the capacity of `course` for `academic_year`."""
        allocation, _ = cls.objects.update_or_create(
            course=course, academic_year=academic_year,
            defaults={'total_seats': total_seats},
        )
        return allocation

    @classmethod
    def set_initial_seats(cls, course, total_seats):
        """
        For seed scripts: gives `course` its capacity for the current academic
        year only if none is set yet, so re-running a script never overwrites
        a number a Campus Manager has since changed. Does nothing (returns
        None) when no academic year has been configured.
        """
        academic_year = AcademicYear.get_current()
        if academic_year is None:
            print(f"  No academic year configured - seats not set for {course.name}.")
            return None
        allocation, _ = cls.objects.get_or_create(
            course=course, academic_year=academic_year,
            defaults={'total_seats': total_seats},
        )
        return allocation

    @classmethod
    def ensure_seat_free(cls, course_id, academic_year):
        """
        Raises SeatsFullError if the course has no free seat that year.

        Must be called inside transaction.atomic(). The no-op UPDATE locks the
        allocation row (Postgres) or the database (SQLite) until commit, so two
        campus managers admitting at the same moment are processed one after
        the other and can't both take the last seat.
        """
        rows = cls.objects.filter(course_id=course_id, academic_year=academic_year)
        if not rows.update(total_seats=F('total_seats')):
            return  # seats not set up for this year: no limit
        total_seats = rows.values_list('total_seats', flat=True).get()
        if total_seats == 0:
            return  # 0 = not tracked
        filled = Application.objects.filter(
            course_id=course_id, admission_year=academic_year, status='Admitted'
        ).count()
        if filled >= total_seats:
            raise SeatsFullError(academic_year, total_seats)


class Application(models.Model):
    PAYMENT_STATUS_CHOICES = [
        ('Pending', 'Pending'),
        ('Pending Verification', 'Pending Verification'),
        ('Success', 'Success'),
        ('Failed', 'Failed'),
        ('Rejected', 'Rejected')
    ]

    STATUS_CHOICES = [
        ('Applied', 'Applied'),
        ('Admitted', 'Admitted'),
        ('Removed', 'Removed'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='applications')
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name='applications')
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='applications')
    addon_course = models.CharField(max_length=255, blank=True, null=True)
    source = models.CharField(max_length=255, null=True, blank=True, verbose_name="Reference Source")
    referred_by = models.ForeignKey(CREProfile, on_delete=models.SET_NULL, null=True, related_name='referrals')
    applied_at = models.DateTimeField(auto_now_add=True)

    # Admission status, set by the Campus Manager portal's "Admit" action
    # (see admit() below). closed_by is the staff member (typically the
    # campus manager) who performed that action - the "Counselor / Staff
    # member responsible for closing the lead".
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Applied')
    closed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='closed_applications',
        help_text="Staff member who admitted/closed this application."
    )
    admitted_at = models.DateTimeField(null=True, blank=True)
    admission_year = models.ForeignKey(
        AcademicYear, on_delete=models.PROTECT, null=True, blank=True,
        related_name='admissions', verbose_name='Admitted into academic year',
        help_text="The intake this student was admitted into. Chosen by the Campus Manager when admitting."
    )
    removed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='removed_applications',
        help_text="Staff member who removed this student from the course (e.g. after a TC)."
    )
    removed_at = models.DateTimeField(null=True, blank=True)
    
    # Documents
    doc_10th = models.FileField(upload_to='documents/10th/', null=True, blank=True)
    doc_11th = models.FileField(upload_to='documents/11th/', null=True, blank=True)
    doc_12th = models.FileField(upload_to='documents/12th/', null=True, blank=True)
    doc_aadhar = models.FileField(upload_to='documents/aadhar/', null=True, blank=True)
    
    # Payment
    payment_status = models.CharField(max_length=25, choices=PAYMENT_STATUS_CHOICES, default='Pending')
    transaction_id = models.CharField(max_length=100, blank=True, null=True, unique=True, help_text="Google Pay Transaction Ref ID")
    payment_screenshot = models.ImageField(upload_to='payments/screenshots/', null=True, blank=True, help_text="Screenshot of the successful payment")
    amount_paid = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)

    # Commission workflow (three gates before a payout is truly done -
    # Finance's own approval is never the last word on its own):
    #   1. Campus Manager marks an Admitted application "Eligible for
    #      Commission" (mark_eligible_for_commission below). This is what
    #      makes the "Apply for Commission" button appear for the
    #      referring CRE on their dashboard.
    #   2. The CRE who referred the student clicks "Apply for Commission"
    #      (apply_for_commission below), moving commission_status to
    #      'Pending' and sending it to the Finance Manager's Commission
    #      Applications dashboard.
    #   3. The Finance Manager reviews it and either rejects it outright
    #      (reject_commission below, -> 'Rejected') or sets the payout
    #      amount and approves it (finance_approve_commission below,
    #      -> 'Finance Approved'). This is a recommendation, not a final
    #      approval - the application now moves to the Executive's
    #      Commission Desk instead of being payable yet.
    #   4. The Executive gives (or withholds) the final sign-off
    #      (executive_approve_commission / executive_reject_commission
    #      below). Only executive_approve_commission moves it to
    #      'Approved' - payable, but not yet paid - which is what
    #      surfaces back on the Finance Manager's own Commission
    #      Applications dashboard, in a "Ready to Settle" queue.
    #   5. The Finance Manager actually pays the CRE out-of-band, then
    #      uploads the payment receipt/bill as proof
    #      (settle_commission below), moving commission_status to
    #      'Settled' - the true terminal state. This is what shows the
    #      transaction as fully completed to the CRE, the Executive and
    #      the Finance Manager alike.
    COMMISSION_STATUS_CHOICES = [
        ('Not Applied', 'Not Applied'),
        ('Pending', 'Pending Finance Review'),
        ('Finance Approved', 'Pending Executive Approval'),
        ('Approved', 'Approved'),
        ('Settled', 'Settled'),
        ('Rejected', 'Rejected'),
    ]

    eligible_for_commission = models.BooleanField(
        default=False,
        help_text="Set by the Campus Manager once a student is admitted. Makes the 'Apply for Commission' action visible to the referring CRE."
    )
    eligible_for_commission_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='commission_eligibility_marks',
        help_text="Campus Manager who marked this application eligible for commission."
    )
    eligible_for_commission_at = models.DateTimeField(null=True, blank=True)

    commission_status = models.CharField(max_length=20, choices=COMMISSION_STATUS_CHOICES, default='Not Applied')
    commission_applied_at = models.DateTimeField(null=True, blank=True)
    commission_reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='commission_reviews',
        help_text="Finance Manager who approved/rejected this commission application at the Finance stage."
    )
    commission_reviewed_at = models.DateTimeField(null=True, blank=True)
    commission_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Amount set by the Finance Manager to be paid to the referring CRE, entered when approving the commission application. Unchanged by the Executive's later sign-off."
    )
    commission_executive_reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='commission_executive_reviews',
        help_text="Executive who gave the final approval/rejection, after Finance's own approval. Only set once the application has reached 'Finance Approved'."
    )
    commission_executive_reviewed_at = models.DateTimeField(null=True, blank=True)
    commission_receipt = models.FileField(
        upload_to='commission/receipts/', null=True, blank=True,
        help_text="Payment receipt / bill uploaded by the Finance Manager as proof the CRE has actually been paid. Set when the commission is settled."
    )
    commission_settled_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='commission_settlements',
        help_text="Finance Manager who uploaded the payment receipt and marked this commission as settled."
    )
    commission_settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('student', 'college', 'course')
        indexes = [
            models.Index(fields=['course', 'admission_year', 'status'], name='app_course_year_status_idx'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(status='Admitted') | models.Q(admission_year__isnull=False),
                name='admitted_app_has_admission_year',
                violation_error_message="An admitted application needs an academic year.",
            ),
        ]

    def clean(self):
        # 1. Ensure the course belongs to the selected college
        if self.course and self.college and self.course.college != self.college:
            raise ValidationError({
                'course': f"The selected course '{self.course.name}' does not belong to '{self.college.name}'."
            })
        
        # 2. Duplicate Check
        if not self.pk:
            if Application.objects.filter(student=self.student, college=self.college, course=self.course).exists():
                raise ValidationError("This student has already applied for this course at this college.")

        # 3. Admitting through Django admin must respect that year's seats too
        if self.status == 'Admitted' and self.course_id:
            if not self.admission_year_id:
                raise ValidationError({'admission_year': "Choose the academic year the student is admitted into."})
            holds_this_seat_already = self.pk and Application.objects.filter(
                pk=self.pk, status='Admitted',
                course_id=self.course_id, admission_year_id=self.admission_year_id,
            ).exists()
            if not holds_this_seat_already:
                try:
                    with transaction.atomic():
                        CourseSeatAllocation.ensure_seat_free(self.course_id, self.admission_year)
                except SeatsFullError as exc:
                    raise ValidationError({'admission_year': str(exc)})

    def __str__(self):
        return f"{self.student.name} -> {self.college.name} ({self.course.name})"

    def _lock_and_reload(self):
        """
        Must be called inside transaction.atomic(). Locks this row with a no-op
        UPDATE and reloads it, so the checks that follow see what is really in
        the database rather than what this instance held when it was fetched.
        """
        Application.objects.filter(pk=self.pk).update(status=F('status'))
        self.refresh_from_db()

    def admit(self, academic_year, user=None):
        """
        Admits this student into `academic_year`, using one of the course's
        seats for that year.

        Returns False without doing anything if the application is already
        admitted (e.g. a double-submitted form). Raises SeatsFullError if the
        course has no free seat that year.
        """
        if academic_year is None:
            raise ValueError("An academic year is required to admit a student.")
        with transaction.atomic():
            self._lock_and_reload()
            if self.status == 'Admitted':
                return False
            CourseSeatAllocation.ensure_seat_free(self.course_id, academic_year)
            self.status = 'Admitted'
            self.admission_year = academic_year
            self.closed_by = user
            self.admitted_at = timezone.now()
            # Clear any earlier removal record - this is a fresh admit (or a
            # re-admit of a previously Removed application), so the old
            # "Removed By" details no longer describe the current state.
            self.removed_by = None
            self.removed_at = None
            self.save(update_fields=[
                'status', 'admission_year', 'closed_by', 'admitted_at', 'removed_by', 'removed_at',
            ])
        return True

    def change_admission_year(self, academic_year):
        """
        Moves an already-admitted student to another intake (e.g. the wrong
        year was picked). Who admitted them and when stays as it was, and so
        does any commission progress.

        Returns False if the student isn't currently admitted or is already in
        that year. Raises SeatsFullError if the target year is full.
        """
        if academic_year is None:
            raise ValueError("An academic year is required.")
        with transaction.atomic():
            self._lock_and_reload()
            if self.status != 'Admitted' or self.admission_year_id == academic_year.pk:
                return False
            CourseSeatAllocation.ensure_seat_free(self.course_id, academic_year)
            self.admission_year = academic_year
            self.save(update_fields=['admission_year'])
        return True

    def unadmit(self, user=None):
        """
        Reverses admit() - for when an admitted student leaves the course
        (e.g. takes a transfer certificate). Setting status to 'Removed' is
        what frees the seat, since filled seats are counted live.
        admission_year is kept, so the removal stays in that year's history.

        Returns False without doing anything if the application isn't
        currently Admitted, so this can't be used to free a seat that
        was never actually taken.

        closed_by/admitted_at are left untouched so "Admitted By" stays
        visible as history even after removal; removed_by/removed_at
        record who performed the removal and when, for a "Removed By"
        column alongside it.

        BUGFIX (P0): removal used to leave eligible_for_commission=True and
        commission_status untouched, so a referring CRE could still click
        "Apply for Commission" (or an already-Pending one would keep moving
        through Finance/Executive review) for a student who had in fact been
        removed from the course. We now revoke eligibility immediately and
        reset an in-flight (not-yet-Settled) commission application back to
        'Not Applied'. A commission that has already reached 'Settled' (the
        CRE has actually been paid) is left alone - that is a completed
        financial record, and any clawback for it is a manual Finance/
        Executive decision, not something a removal silently triggers.
        apply_for_commission() below also re-checks status == 'Admitted' as
        a second line of defense.
        """
        with transaction.atomic():
            self._lock_and_reload()
            if self.status != 'Admitted':
                return False
            self.status = 'Removed'
            self.removed_by = user
            self.removed_at = timezone.now()
            update_fields = ['status', 'removed_by', 'removed_at']
            if self.eligible_for_commission:
                self.eligible_for_commission = False
                update_fields.append('eligible_for_commission')
            if self.commission_status not in ('Not Applied', 'Settled'):
                self.commission_status = 'Not Applied'
                update_fields.append('commission_status')
            self.save(update_fields=update_fields)
        return True

    def mark_eligible_for_commission(self, user=None):
        """
        Campus Manager action: flags this (already Admitted) application as
        eligible for commission, which is what makes the "Apply for
        Commission" button appear on the referring CRE's dashboard.

        Returns False without doing anything if the application isn't
        currently Admitted, or if it's already marked eligible, so the
        button can't be double-submitted into clobbering the original
        marked-by/marked-at record.
        """
        if self.status != 'Admitted' or self.eligible_for_commission:
            return False
        self.eligible_for_commission = True
        self.eligible_for_commission_by = user
        self.eligible_for_commission_at = timezone.now()
        self.save(update_fields=['eligible_for_commission', 'eligible_for_commission_by', 'eligible_for_commission_at'])
        return True

    def apply_for_commission(self):
        """
        CRE action: submits this application's commission for Finance
        Manager review. Only possible once the Campus Manager has marked
        it eligible, and only from the 'Not Applied' or 'Rejected' state
        (a Rejected application can be re-submitted; one already in
        Pending, Finance Approved or Approved can't be re-applied for).
        Also clears any stale executive review fields from a previous,
        since-rejected cycle, so a re-submission starts the two-stage
        approval clean.

        Re-checks status == 'Admitted' (P0 defense-in-depth, alongside the
        eligible_for_commission reset in unadmit() above): eligibility is
        normally only set while Admitted and is cleared on removal, but this
        guard means even a stale/cached eligible_for_commission=True can
        never be used to start a commission application for a student who
        isn't currently Admitted.
        """
        if self.status != 'Admitted' or not self.eligible_for_commission or self.commission_status not in ('Not Applied', 'Rejected'):
            return False
        self.commission_status = 'Pending'
        self.commission_applied_at = timezone.now()
        self.commission_reviewed_by = None
        self.commission_reviewed_at = None
        self.commission_executive_reviewed_by = None
        self.commission_executive_reviewed_at = None
        self.commission_receipt = None
        self.commission_settled_by = None
        self.commission_settled_at = None
        self.save(update_fields=[
            'commission_status', 'commission_applied_at',
            'commission_reviewed_by', 'commission_reviewed_at',
            'commission_executive_reviewed_by', 'commission_executive_reviewed_at',
            'commission_receipt', 'commission_settled_by', 'commission_settled_at',
        ])
        return True

    def finance_approve_commission(self, user=None, amount=None):
        """
        Finance Manager action: approves a Pending commission application,
        recording the payout amount entered in the approval pop-up as
        commission_amount. This is a recommendation, not the final word -
        it moves the application to 'Finance Approved' and onto the
        Executive's Commission Desk for final sign-off
        (executive_approve_commission / executive_reject_commission
        below), rather than straight to the terminal 'Approved' state.
        """
        if self.commission_status != 'Pending':
            return False
        self.commission_status = 'Finance Approved'
        self.commission_reviewed_by = user
        self.commission_reviewed_at = timezone.now()
        self.commission_amount = amount
        self.save(update_fields=['commission_status', 'commission_reviewed_by', 'commission_reviewed_at', 'commission_amount'])
        return True

    def reject_commission(self, user=None):
        """Finance Manager action: rejects a Pending commission application outright, without it ever reaching the Executive."""
        if self.commission_status != 'Pending':
            return False
        self.commission_status = 'Rejected'
        self.commission_reviewed_by = user
        self.commission_reviewed_at = timezone.now()
        self.save(update_fields=['commission_status', 'commission_reviewed_by', 'commission_reviewed_at'])
        return True

    def executive_approve_commission(self, user=None):
        """
        Executive action: final sign-off on a commission application
        Finance has already approved (commission_status ==
        'Finance Approved'). Moves it to 'Approved' - the terminal,
        payable state - at the same commission_amount Finance set; the
        Executive confirms the amount rather than re-entering it. This is
        what makes the application show as fully approved back on the
        Finance Manager's own Commission Applications dashboard.
        """
        if self.commission_status != 'Finance Approved':
            return False
        self.commission_status = 'Approved'
        self.commission_executive_reviewed_by = user
        self.commission_executive_reviewed_at = timezone.now()
        self.save(update_fields=['commission_status', 'commission_executive_reviewed_by', 'commission_executive_reviewed_at'])
        return True

    def executive_reject_commission(self, user=None):
        """
        Executive action: rejects a commission application Finance had
        already approved (commission_status == 'Finance Approved'),
        e.g. on further scrutiny. Goes straight to 'Rejected' rather than
        back to Finance, the same terminal state a direct Finance
        rejection reaches.
        """
        if self.commission_status != 'Finance Approved':
            return False
        self.commission_status = 'Rejected'
        self.commission_executive_reviewed_by = user
        self.commission_executive_reviewed_at = timezone.now()
        self.save(update_fields=['commission_status', 'commission_executive_reviewed_by', 'commission_executive_reviewed_at'])
        return True

    def settle_commission(self, user=None, receipt=None):
        """
        Finance Manager action: the final step. Uploads the payment
        receipt/bill proving the CRE has actually been paid out, for a
        commission application the Executive has already given final
        sign-off to (commission_status == 'Approved'). Moves it to
        'Settled' - the true terminal state - which is what shows the
        transaction as completed consistently to the CRE (their own
        dashboard), the Executive (Commission Desk history) and the
        Finance Manager (Commission Applications history) alike.
        """
        if self.commission_status != 'Approved':
            return False
        self.commission_status = 'Settled'
        self.commission_settled_by = user
        self.commission_settled_at = timezone.now()
        if receipt is not None:
            self.commission_receipt = receipt
        self.save(update_fields=[
            'commission_status', 'commission_settled_by', 'commission_settled_at', 'commission_receipt',
        ])
        return True


from django.db.models.signals import m2m_changed
from django.dispatch import receiver


@receiver(m2m_changed, sender=CREProfile.allocated_colleges.through)
def _notify_cre_on_college_allocation(sender, instance, action, pk_set, **kwargs):
    """
    Fires whenever colleges are added to a CRE's allocated_colleges -
    whether that happens via the custom admin-dashboard "Allocate" view
    (AdminAllocateCollegeView) or the Django /admin/ CREProfile page's
    college picker (filter_horizontal). Sends the CRE an email + WhatsApp
    message with their referral link for each newly-added college.

    Both call sites stash the current request on the CREProfile instance
    as `_notification_request` before saving, so the referral link can be
    built as an absolute URL; it's optional (see
    utils.get_cre_referral_link's SITE_URL fallback).
    """
    if action != 'post_add' or not pk_set:
        return
    from .utils import notify_cre_college_allocated
    request = getattr(instance, '_notification_request', None)
    for college in College.objects.filter(pk__in=pk_set):
        notify_cre_college_allocated(instance, college, request=request)
