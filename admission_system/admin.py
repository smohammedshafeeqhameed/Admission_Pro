import csv
from django.http import HttpResponse
from django.contrib import admin
from django.db.models import Count, IntegerField, OuterRef, Subquery
from django.db.models.functions import Coalesce
from .models import College, Course, CREProfile, FinanceProfile, Student, Application, ApplicationSource, AddonCourse, CampusManagerProfile, ExecutiveProfile, AcademicYear, CourseSeatAllocation


def _seats_filled():
    """Admitted students for each CourseSeatAllocation row, counted live."""
    admitted = (
        Application.objects
        .filter(course_id=OuterRef('course_id'), admission_year_id=OuterRef('academic_year_id'), status='Admitted')
        .values('course_id')
        .annotate(n=Count('id'))
        .values('n')
    )
    return Coalesce(Subquery(admitted, output_field=IntegerField()), 0)

# ... (rest of the code)

@admin.register(CampusManagerProfile)
class CampusManagerProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'college', 'phone')
    list_filter = ('college',)
    search_fields = ('user__username', 'phone')

@admin.register(ExecutiveProfile)
class ExecutiveProfileAdmin(admin.ModelAdmin):
    """
    This is the only place Executive access is granted or revoked: pick
    an existing CRE Profile (search box below, backed by
    CREProfileAdmin.search_fields) and save. That CRE's own account is
    immediately promoted - no separate login, no separate user to create.
    Deleting the row here revokes it immediately.
    """
    list_display = ('cre_username', 'title')
    search_fields = ('cre_profile__user__username', 'title')
    autocomplete_fields = ('cre_profile',)

    @admin.display(description='CRE Account')
    def cre_username(self, obj):
        return obj.cre_profile.user.username

@admin.action(description="Export Selected as CSV")
def export_as_csv(modeladmin, request, queryset):
    meta = modeladmin.model._meta
    field_names = [field.name for field in meta.fields]

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename={meta}.csv'
    writer = csv.writer(response)

    writer.writerow(field_names)
    for obj in queryset:
        row = writer.writerow([getattr(obj, field) for field in field_names])

    return response

@admin.register(College)
class CollegeAdmin(admin.ModelAdmin):
    list_display = ('name', 'theme_color', 'slug', 'phone', 'website', 'created_at')
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}
    fieldsets = (
        ('Basic Info', {
            'fields': ('name', 'slug', 'description', 'website_content'),
        }),
        ('Application Form Letterhead', {
            'description': "Shown on the printable admission application form students download: logo, theme color and these contact details, so each college's form looks like its own letterhead.",
            'fields': ('logo_url', 'theme_color', 'affiliation', 'address', 'phone', 'email', 'website'),
        }),
        ('Payment Settings', {
            'fields': ('upi_id', 'upi_payee_name', 'payment_qr_image', 'bank_details'),
        }),
    )

class CourseSeatAllocationInline(admin.TabularInline):
    """Seats per academic year, edited on the course's own page."""
    model = CourseSeatAllocation
    extra = 0
    fields = ('academic_year', 'total_seats', 'filled_display')
    readonly_fields = ('filled_display',)
    ordering = ('-academic_year__start_date',)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('academic_year', 'course__college').annotate(filled=_seats_filled())

    @admin.display(description='Filled')
    def filled_display(self, obj):
        return getattr(obj, 'filled', 0)


@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    # 'category' added for the Jai Bharath "Programs We Offer" filter tabs
    # (P1 fix) - editable right here in the list so categories can be
    # assigned to every Jai Bharath course in one pass without opening each
    # course's own edit page.
    list_display = ('name', 'college', 'category')
    list_filter = ('college', 'category')
    list_editable = ('category',)
    search_fields = ('name', 'college__name')
    inlines = [CourseSeatAllocationInline]


@admin.register(CourseSeatAllocation)
class CourseSeatAllocationAdmin(admin.ModelAdmin):
    """
    All seat numbers in one list: filter by academic year and college, then
    edit them in place - the quickest way to set up a new intake.
    """
    list_display = ('course_name', 'college_name', 'academic_year', 'total_seats', 'filled_display')
    list_display_links = ('course_name',)
    list_editable = ('total_seats',)
    list_filter = ('academic_year', 'course__college')
    search_fields = ('course__name', 'course__college__name')
    ordering = ('-academic_year__start_date', 'course__college__name', 'course__name')
    autocomplete_fields = ('course',)

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related('course__college', 'academic_year')
            .annotate(filled=_seats_filled())
        )

    @admin.display(description='Course', ordering='course__name')
    def course_name(self, obj):
        return obj.course.name

    @admin.display(description='College', ordering='course__college__name')
    def college_name(self, obj):
        return obj.course.college.name

    @admin.display(description='Filled', ordering='filled')
    def filled_display(self, obj):
        return obj.filled

@admin.register(CREProfile)
class CREProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'cre_id', 'phone')
    search_fields = ('user__username', 'cre_id')
    filter_horizontal = ('allocated_colleges',)

    def save_model(self, request, obj, form, change):
        # Stashed so the m2m_changed signal (models.py) can build an
        # absolute referral-link URL when allocated_colleges is saved
        # just after this, via form.save_m2m() in save_related().
        obj._notification_request = request
        super().save_model(request, obj, form, change)

@admin.register(Student)
class StudentAdmin(admin.ModelAdmin):
    list_display = ('photo_thumbnail', 'name', 'email', 'phone')
    search_fields = ('name', 'email')
    actions = [export_as_csv]
    readonly_fields = ('photo_preview',)
    fields = ('photo', 'photo_preview', 'name', 'email', 'phone', 'dob', 'gender', 'aadhar_number',
              'blood_group', 'category', 'permanent_address', 'correspondence_address', 'state', 'city',
              'father_name', 'father_mobile', 'father_occupation',
              'mother_name', 'mother_mobile', 'mother_occupation',
              'guardian_name', 'guardian_mobile', 'preferred_contact')

    @admin.display(description='Photo')
    def photo_thumbnail(self, obj):
        from django.utils.html import format_html
        if obj.photo:
            return format_html('<img src="{}" style="width:36px;height:36px;border-radius:50%;object-fit:cover;" />', obj.photo.url)
        return "—"

    @admin.display(description='Photo Preview')
    def photo_preview(self, obj):
        from django.utils.html import format_html
        if obj.photo:
            return format_html('<img src="{}" style="width:160px;height:160px;border-radius:12px;object-fit:cover;" />', obj.photo.url)
        return "No photo uploaded"

@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    list_display = ('student', 'college', 'course', 'referred_by', 'closed_by', 'status', 'admission_year', 'payment_status', 'eligible_for_commission', 'commission_status', 'commission_amount', 'applied_at')
    list_select_related = ('student', 'college', 'course__college', 'referred_by__user', 'closed_by', 'admission_year')
    list_filter = ('college', 'status', 'admission_year', 'payment_status', 'eligible_for_commission', 'commission_status', 'referred_by', 'applied_at')
    search_fields = ('student__name', 'referred_by__user__username')
    actions = [export_as_csv]

@admin.register(FinanceProfile)
class FinanceProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'phone')
    search_fields = ('user__username',)

@admin.register(ApplicationSource)
class ApplicationSourceAdmin(admin.ModelAdmin):
    list_display = ('name',)

@admin.register(AddonCourse)
class AddonCourseAdmin(admin.ModelAdmin):
    list_display = ('name', 'course')

@admin.register(AcademicYear)
class AcademicYearAdmin(admin.ModelAdmin):
    list_display = ('name', 'start_date', 'end_date', 'is_currently_active', 'is_current')
    ordering = ('-start_date',)
    list_editable = ('is_current',)

    @admin.display(description='Active Now?', boolean=True)
    def is_currently_active(self, obj):
        # The year actually picked by AcademicYear.get_current() right now -
        # i.e. what the portal's "Current Academic Year" default resolves
        # to - as distinct from the manually-set `is_current` fallback flag.
        return obj == AcademicYear.get_current()