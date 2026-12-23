from django import forms
import datetime
from django.contrib.auth.models import User
from .models import CREProfile, Application, Course
from .utils import is_username_taken, suggest_unique_username

class CRERegistrationForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput)
    confirm_password = forms.CharField(widget=forms.PasswordInput)
    phone = forms.CharField(max_length=15, required=False)

    class Meta:
        model = User
        fields = ['username', 'email']

    def clean_username(self):
        # Checked here (at submit time) as a server-side backstop for the
        # live AJAX check on the registration page - catches duplicates
        # even if JS is disabled or the username changed between the
        # live check and the final submit.
        username = (self.cleaned_data.get('username') or '').strip()
        if username and is_username_taken(username):
            suggestion = suggest_unique_username(username)
            if suggestion:
                raise forms.ValidationError(
                    f"The username '{username}' is already taken. "
                    f"Try '{suggestion}' instead."
                )
            raise forms.ValidationError(f"The username '{username}' is already taken.")
        return username

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password")
        confirm_password = cleaned_data.get("confirm_password")
        if password and confirm_password and password != confirm_password:
            self.add_error('confirm_password', "Passwords do not match")
        return cleaned_data

import re
from django.core.validators import RegexValidator

from .models import CREProfile, Application, Course, Student, ApplicationSource

class StudentAdmissionForm(forms.ModelForm):
    # Additional fields from Application model or custom ones
    addon_course = forms.ChoiceField(choices=[('', 'Select Add-on Course')], required=False, label="Add-on Course")
    course = forms.ModelChoiceField(queryset=Course.objects.none(), required=True, label="Main Course")
    source = forms.CharField(required=False, label="Reference Source", widget=forms.TextInput(attrs={'placeholder': 'How did you hear about us?'}))
    
    # Documents (to be handled in Application model)
    doc_10th = forms.FileField(required=True, label="10th Marksheet")
    doc_11th = forms.FileField(required=False, label="11th Marksheet")
    doc_12th = forms.FileField(required=False, label="12th Marksheet")
    doc_aadhar = forms.FileField(required=True, label="Aadhaar Card Copy")

    # Passport-size photo (stored on Student, not Application - it's a
    # student identity attribute, reused across colleges/applications).
    photo = forms.ImageField(
        required=True,
        label="Passport Size Photo",
        help_text="JPEG/PNG only, max 2MB, passport-style portrait photo."
    )

    class Meta:
        model = Student
        fields = [
            'name', 'dob', 'gender', 'aadhar_number', 'phone', 'email',
            'blood_group', 'category', 'permanent_address', 'correspondence_address',
            'state', 'city', 'father_name', 'father_mobile', 'father_occupation',
            'mother_name', 'mother_mobile', 'mother_occupation',
            'guardian_name', 'guardian_mobile', 'preferred_contact', 'photo'
        ]
        labels = {
            'father_name': '𝐅𝐚𝐭𝐡𝐞𝐫 𝐧𝐚𝐦𝐞:',
            'father_mobile': '𝐅𝐚𝐭𝐡𝐞𝐫 𝐦𝐨𝐛𝐢𝐥𝐞 𝐧𝐮𝐦𝐛𝐞𝐫 :',
            'father_occupation': '𝐅𝐚𝐭𝐡𝐞𝐫 𝐨𝐜𝐜𝐮𝐩𝐚𝐭𝐢𝐨𝐧:',
            'mother_name': '𝐌𝐨𝐭𝐡𝐞𝐫 𝐧𝐚𝐦𝐞 :',
            'mother_mobile': '𝐌𝐨𝐭𝐡𝐞𝐫 𝐦𝐨𝐛𝐢𝐥𝐞 𝐧𝐮𝐦𝐛𝐞𝐫 :',
            'mother_occupation': '𝐌𝐨𝐭𝐡𝐞𝐫 𝐨𝐜𝐜𝐮𝐩𝐚𝐭𝐢𝐨𝐧:',
            'guardian_name': '𝐆𝐚𝐫𝐝𝐢𝐚𝐧 𝐧𝐚𝐦𝐞:',
            'guardian_mobile': '𝐆𝐚𝐫𝐝𝐢𝐚𝐧 𝐦𝐨𝐛𝐢𝐥𝐞 𝐧𝐮𝐦𝐛𝐞𝐫 :',
            'preferred_contact': '𝐏𝐫𝐞𝐟𝐟𝐞𝐫𝐞𝐬 𝐜𝐨𝐧𝐭𝐚𝐜𝐭 :',
        }
        widgets = {
            'dob': forms.DateInput(attrs={'type': 'date'}),
            'email': forms.EmailInput(attrs={'placeholder': 'name@example.com'}),
            'permanent_address': forms.Textarea(attrs={'rows': 2}),
            'correspondence_address': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        college = kwargs.pop('college', None)
        # Maps doc field name -> storage path already saved in the session
        # from an earlier step/attempt (apply_admission's pending_files).
        # P0 fix: this used to be a single has_files_in_session boolean that
        # made ALL FIVE document fields optional as soon as ANY one of them
        # had a pending file - so if, say, only the 10th marksheet had been
        # uploaded in an earlier attempt, the form would also silently let
        # the student submit with no Aadhaar document and no passport photo.
        # Tracking pending files per-field closes that gap, and also lets us
        # tell the template which specific fields already have a file
        # attached (see the 'data-pending-file' widget attr below), so the
        # file input doesn't appear to have "lost" an upload the user made
        # on a previous step/attempt.
        pending_files = kwargs.pop('pending_files', None) or {}
        super().__init__(*args, **kwargs)

        # Bug report (Neeraj, campusentry_BugList_19_12_2026.pdf, List 1 Test 5:
        # "no button to return forward to the payment step ... only re-uploading
        # a document regains access"). Snapshot which document fields are
        # inherently required by the form schema (doc_10th, doc_aadhar, photo)
        # BEFORE the pending-files loop below clears .required on any field
        # that already has an uploaded file. college_base.html's JS decides
        # whether to auto-reveal the Submit button by checking which file
        # inputs are "required" - but it was reading the live HTML `required`
        # attribute, which this exact loop deliberately strips the moment a
        # file is already pending (so the browser's native validation doesn't
        # block an untouched-but-already-satisfied field). On a return visit
        # where every required document was already uploaded, every file input
        # had `required` stripped, so the JS saw zero "required" inputs and
        # never auto-revealed the button - the button only ever reappeared if
        # the student re-selected a file and fired a 'change' event. Marking
        # these fields with a stable data attribute, independent of the later
        # pending-files override, gives the JS a signal that survives that
        # override.
        for doc_field in ('doc_10th', 'doc_aadhar', 'photo'):
            if doc_field in self.fields and self.fields[doc_field].required:
                self.fields[doc_field].widget.attrs['data-required-doc'] = 'true'

        for doc_field in ('doc_10th', 'doc_11th', 'doc_12th', 'doc_aadhar', 'photo'):
            if doc_field in self.fields and doc_field in pending_files:
                self.fields[doc_field].required = False
                existing_name = str(pending_files[doc_field]).rsplit('/', 1)[-1]
                self.fields[doc_field].widget.attrs['data-pending-file'] = existing_name

        if college:
            self.fields['course'].queryset = college.courses.all()
            self.fields['course'].label_from_instance = lambda obj: f"{obj.name}"
        
        # Enforce mandatory selection for Gender and Aadhar
        self.fields['gender'].required = True
        self.fields['aadhar_number'].required = True

        # P1 fix: Student.dob/permanent_address/state/city/father_name/
        # father_mobile/mother_name/mother_mobile all have blank=True at the
        # model level (so other code, e.g. admin-created records, isn't
        # forced to fill them in) - which meant Django's ModelForm defaults
        # made every one of them optional here too, letting applicants skip
        # straight through the Location and Family steps with those fields
        # empty (bug reports: "No mandatory field validation for Location
        # Details and Family Details"). DOB specifically also silently
        # defeated clean_dob()'s minimum-age check below, since an empty
        # value never reaches it. Made required here, at the form level only
        # - the model stays permissive for other callers.
        self.fields['dob'].required = True
        self.fields['permanent_address'].required = True
        self.fields['state'].required = True
        self.fields['city'].required = True
        self.fields['father_name'].required = True
        self.fields['father_mobile'].required = True
        self.fields['mother_name'].required = True
        self.fields['mother_mobile'].required = True

        # Left optional deliberately (per an earlier, explicit product
        # decision recorded here - not changed, since bug-list Test 5/
        # Test 12/Test 15 asking to make some of these mandatory directly
        # conflicts with that decision and needs a product call, not a
        # unilateral code change):
        #   - blood_group, category: Neeraj Test 5 / Akhil Test 15 ask for
        #     these to be mandatory.
        #   - addon_course: Akhil Test 12 asks for this to be mandatory, but
        #     several courses have no add-ons configured at all, so a blanket
        #     requirement would block applicants to those courses entirely.
        self.fields['blood_group'].required = False
        self.fields['father_occupation'].required = False
        self.fields['mother_occupation'].required = False
        self.fields['correspondence_address'].required = False
        self.fields['category'].required = False
        
        # If we have course data in POST, update addon_course choices to pass validation
        if 'course' in self.data:
            try:
                course_id = int(self.data.get('course'))
                from .models import AddonCourse
                addons = AddonCourse.objects.filter(course_id=course_id)
                self.fields['addon_course'].choices = [('', 'Select Add-on Course')] + [(a.name, a.name) for a in addons]
            except (ValueError, TypeError):
                pass
        elif self.initial.get('course'):
             # Handle initial data if any
             course = self.initial.get('course')
             from .models import AddonCourse
             addons = AddonCourse.objects.filter(course=course)
             self.fields['addon_course'].choices = [('', 'Select Add-on Course')] + [(a.name, a.name) for a in addons]
        
        # Add Tailwind classes to all fields
        for field_name, field in self.fields.items():
            field.widget.attrs.update({
                'class': 'w-full px-4 py-3 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 focus:ring-2 focus:ring-primary focus:border-transparent outline-none transition-all font-medium placeholder-slate-400'
            })
            if field.required:
                field.widget.attrs['required'] = 'required'

        # Set max date for DOB to prevent future dates and ensure minimum age (15 years)
        max_dob = datetime.date.today() - datetime.timedelta(days=15*365)
        self.fields['dob'].widget.attrs['max'] = max_dob.isoformat()

        # Custom placeholders for family profile
        custom_placeholders = {
            'father_name': '𝐅𝐚𝐭𝐡𝐞𝐫 𝐧𝐚𝐦𝐞:',
            'father_mobile': '𝐅𝐚𝐭𝐡𝐞𝐫 𝐦𝐨𝐛𝐢𝐥𝐞 𝐧𝐮𝐦𝐛𝐞𝐫 :',
            'father_occupation': '𝐅𝐚𝐭𝐡𝐞𝐫 𝐨𝐜𝐜𝐮𝐩𝐚𝐭𝐢𝐨𝐧:',
            'mother_name': '𝐌𝐨𝐭𝐡𝐞𝐫 𝐧𝐚𝐦𝐞 :',
            'mother_mobile': '𝐌𝐨𝐭𝐡𝐞𝐫 𝐦𝐨𝐛𝐢𝐥𝐞 𝐧𝐮𝐦𝐛𝐞𝐫 :',
            'mother_occupation': '𝐌𝐨𝐭𝐡𝐞𝐫 𝐨𝐜𝐜𝐮𝐩𝐚𝐭𝐢𝐨𝐧:',
            'guardian_name': '𝐆𝐚𝐫𝐝𝐢𝐚𝐧 𝐧𝐚𝐦𝐞:',
            'guardian_mobile': '𝐆𝐚𝐫𝐝𝐢𝐚𝐧 𝐦𝐨𝐛𝐢𝐥𝐞 𝐧𝐮𝐦𝐛𝐞𝐫 :',
            'preferred_contact': '𝐏𝐫𝐞𝐟𝐟𝐞𝐫𝐞𝐬 𝐜𝐨𝐧𝐭𝐚𝐜𝐭 :',
        }
        for field_name, placeholder_text in custom_placeholders.items():
            if field_name in self.fields:
                self.fields[field_name].widget.attrs['placeholder'] = placeholder_text
            
        # Specific frontend validations
        name_pattern = "^[A-Za-z\\s]+$"
        name_title = "Only letters and spaces are allowed"
        for field_name in ['name', 'father_name', 'mother_name', 'guardian_name']:
            if field_name in self.fields:
                self.fields[field_name].widget.attrs.update({
                    'pattern': name_pattern,
                    'title': name_title,
                    'minlength': '3'
                })

        phone_pattern = "^\\d{10}$"
        phone_title = "Enter a valid 10-digit phone number"
        for field_name in ['phone', 'father_mobile', 'mother_mobile', 'guardian_mobile']:
            if field_name in self.fields:
                self.fields[field_name].widget.attrs.update({
                    'pattern': phone_pattern,
                    'title': phone_title,
                    'minlength': '10',
                    'maxlength': '10',
                    'type': 'tel'
                })

        if 'aadhar_number' in self.fields:
            self.fields['aadhar_number'].widget.attrs.update({
                'pattern': "^\\d{12}$",
                'title': "Enter a valid 12-digit Aadhaar number",
                'minlength': '12',
                'maxlength': '12'
            })

        # P1 fix: State/City accepted numbers and special characters with no
        # validation. clean_state()/clean_city() above are the real
        # (server-side) enforcement; this just gives the same early,
        # in-browser feedback the name/phone/Aadhaar fields already get.
        # Bug report (Neeraj, campusentry_BugList_19_12_2026.pdf, List 1 Test
        # 4): neither field had a minimum length either, so a single
        # character like "A" passed straight through - minlength=2 is a low
        # enough floor to not reject real short place names (e.g. "Goa").
        place_pattern = "^[A-Za-z\\s.'-]+$"
        place_title = "Only letters, spaces, and hyphens are allowed"
        for field_name in ['state', 'city']:
            if field_name in self.fields:
                self.fields[field_name].widget.attrs.update({
                    'pattern': place_pattern,
                    'title': place_title,
                    'minlength': '2',
                })

        # Same bug report, same Test: PERMANENT ADDRESS had no length
        # validation at all (client or server side), so it accepted a single
        # character too. clean_permanent_address() below is the real
        # (server-side) enforcement; this is just the same early, in-browser
        # feedback. 10 characters is a low floor - well short of any real
        # address line - chosen only to catch obviously-too-short input.
        if 'permanent_address' in self.fields:
            self.fields['permanent_address'].widget.attrs.update({
                'minlength': '10',
                'title': 'Enter your full permanent address (at least 10 characters).',
            })

    def clean_dob(self):
        dob = self.cleaned_data.get('dob')
        if dob:
            today = datetime.date.today()
            age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
            if age < 15:
                raise forms.ValidationError("You must be at least 15 years old to apply.")
            # P1 fix: the minimum-age check above had no corresponding upper
            # bound, so an obviously wrong date like 08-02-1842 (bug report)
            # passed straight through - it's "more than 15 years old" too.
            # 100 years is a generous ceiling for an applicant's age.
            if age > 100:
                raise forms.ValidationError("Enter a valid date of birth.")
        return dob

    def clean_state(self):
        # P1 fix (Neeraj, campusentry_BugList_19_12_2026.pdf, List 1 Test 4):
        # a single character like "A" had no length check and passed the
        # pattern check below (it's still just letters), so it was accepted
        # outright. This is the real, server-side enforcement - the
        # minlength='2' widget attr in __init__ is cosmetic/early-feedback
        # only and can't be trusted on its own.
        state = (self.cleaned_data.get('state') or '').strip()
        if state and not re.fullmatch(r"[A-Za-z\s.'-]+", state):
            raise forms.ValidationError("State should only contain letters, spaces, and hyphens.")
        if state and len(state) < 2:
            raise forms.ValidationError("Enter a valid state name.")
        return state

    def clean_city(self):
        # Same bug report, same Test, same reasoning as clean_state() above.
        city = (self.cleaned_data.get('city') or '').strip()
        if city and not re.fullmatch(r"[A-Za-z\s.'-]+", city):
            raise forms.ValidationError("City should only contain letters, spaces, and hyphens.")
        if city and len(city) < 2:
            raise forms.ValidationError("Enter a valid city/town name.")
        return city

    def clean_permanent_address(self):
        # Same bug report, same Test: PERMANENT ADDRESS accepted a single
        # character with no validation at all. This is the real,
        # server-side enforcement - the minlength='10' widget attr in
        # __init__ is cosmetic/early-feedback only and can't be trusted on
        # its own. 10 characters is a low floor, well short of any real
        # address line, chosen only to catch obviously-too-short input.
        address = (self.cleaned_data.get('permanent_address') or '').strip()
        if address and len(address) < 10:
            raise forms.ValidationError("Enter your full permanent address (at least 10 characters).")
        return address

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if email:
            return email.lower()
        return email

    def clean_aadhar_number(self):
        """
        P0 fix: previously nothing stopped the same Aadhaar number being
        submitted for multiple different students - a serious identity/
        duplicate-admission integrity gap (bug report: "Duplicate Aadhaar
        Number Accepted Across Multiple Student Entries"). This enforces
        the 12-digit numeric format server-side (the client-side pattern=
        attr set in __init__ is cosmetic only and can't be trusted on its
        own) and rejects the number if it already belongs to a *different*
        student (matched by email, since Student has no other natural key
        here) - the same student re-applying for another course/college
        with their own Aadhaar number again is fine and expected.
        """
        aadhar_number = (self.cleaned_data.get('aadhar_number') or '').strip()
        if not aadhar_number:
            return aadhar_number

        if not re.fullmatch(r'\d{12}', aadhar_number):
            raise forms.ValidationError("Enter a valid 12-digit Aadhaar number.")

        existing = Student.objects.filter(aadhar_number=aadhar_number)
        this_email = (self.data.get('email') or self.initial.get('email') or '').strip().lower()
        if this_email:
            existing = existing.exclude(email__iexact=this_email)
        if existing.exists():
            raise forms.ValidationError(
                "This Aadhaar number is already registered with another student. "
                "If this is a mistake, please contact the administrator."
            )
        return aadhar_number

    def _clean_10_digit_mobile(self, field_name, required):
        """
        P2 fix: phone/father_mobile/mother_mobile/guardian_mobile only had a
        client-side `pattern` attribute (set in __init__) enforcing 10
        digits - cosmetic only, since it's trivially bypassed (disabled JS,
        browser devtools, or a direct POST) and nothing stopped letters or
        symbols from reaching the database (bug report: "Aadhaar Number and
        Phone Number fields accept alphabetic characters" - Aadhaar itself
        was already covered by clean_aadhar_number above; this closes the
        same gap for every mobile-number field).
        """
        value = (self.cleaned_data.get(field_name) or '').strip()
        if not value:
            if required:
                raise forms.ValidationError("This field is required.")
            return value
        if not re.fullmatch(r'\d{10}', value):
            raise forms.ValidationError("Enter a valid 10-digit phone number.")
        return value

    def clean_phone(self):
        return self._clean_10_digit_mobile('phone', required=True)

    def clean_father_mobile(self):
        return self._clean_10_digit_mobile('father_mobile', required=False)

    def clean_mother_mobile(self):
        return self._clean_10_digit_mobile('mother_mobile', required=False)

    def clean_guardian_mobile(self):
        return self._clean_10_digit_mobile('guardian_mobile', required=False)


# ---------------------------------------------------------------------------
# Admin Control Center -> "Staff Users" -> "Add Staff User"
#
# Picks an EXISTING user from the user table (like the Django /admin/ pages
# do) and assigns them one of three internal roles. No new login is created
# here - the person must already have an account (e.g. they registered as a
# CRE or were created in Django admin).
#
#   * Campus Manager - adds a CampusManagerProfile (tied to one college)
#   * Finance        - adds a FinanceProfile
#   * Executive      - adds an ExecutiveProfile. In this app an Executive is
#                      a CRE account that has been promoted (see
#                      ExecutiveProfile in models.py / is_executive_user in
#                      views.py), so if the user has no CRE profile yet an
#                      approved one is created for them.
#
# Safety rules enforced server-side:
#   * superusers and disabled accounts can't be picked;
#   * a user can hold only ONE of the three staff roles - login routing
#     sends a user to a single dashboard (Executive > Finance > Campus
#     Manager), so a second role would silently do nothing or, worse, hide
#     which privileges the person really has;
#   * this never changes is_staff / is_superuser, so it can't grant access
#     to Django admin or to this Admin Control Center.
# ---------------------------------------------------------------------------
from .models import College
from django.db import transaction


class StaffUserChoiceField(forms.ModelChoiceField):
    """Dropdown label: "username - email" plus whatever roles they already hold."""

    def label_from_instance(self, user):
        label = user.username
        if user.get_full_name():
            label += f" ({user.get_full_name()})"
        if user.email:
            label += f" - {user.email}"
        roles = AdminAssignStaffRoleForm.current_roles(user)
        if roles:
            label += f"  [{', '.join(roles)}]"
        return label


class AdminAssignStaffRoleForm(forms.Form):
    ROLE_CAMPUS_MANAGER = 'campus_manager'
    ROLE_FINANCE = 'finance'
    ROLE_EXECUTIVE = 'executive'
    ROLE_CHOICES = [
        ('', 'Select a role'),
        (ROLE_CAMPUS_MANAGER, 'Campus Manager'),
        (ROLE_FINANCE, 'Finance Manager'),
        (ROLE_EXECUTIVE, 'Executive'),
    ]
    ROLE_LABELS = {value: label for value, label in ROLE_CHOICES if value}

    user = StaffUserChoiceField(
        queryset=User.objects.none(), label="User",
        empty_label="Select a user",
        help_text="Choose an existing account. Superusers and disabled accounts are not listed.",
    )
    role = forms.ChoiceField(choices=ROLE_CHOICES, label="Role")
    # Campus Manager only
    college = forms.ModelChoiceField(
        queryset=College.objects.none(), required=False, label="College",
        empty_label="Select a college",
    )
    # Executive only
    title = forms.CharField(
        max_length=100, required=False, label="Executive title",
        help_text="e.g. 'Chief Executive Officer' - shown on the Executive Portal.",
    )
    phone = forms.CharField(max_length=15, required=False, label="Phone")

    @staticmethod
    def current_roles(user):
        """Human-readable list of the roles a user already holds."""
        roles = []
        if hasattr(user, 'cre_profile'):
            roles.append('CRE')
            if hasattr(user.cre_profile, 'executive_profile'):
                roles.append('Executive')
        if hasattr(user, 'finance_profile'):
            roles.append('Finance')
        if hasattr(user, 'campus_manager_profile'):
            roles.append('Campus Manager')
        return roles

    @staticmethod
    def _staff_roles_held(user):
        """Only the three roles this form manages (CRE is not one of them)."""
        return [r for r in AdminAssignStaffRoleForm.current_roles(user) if r != 'CRE']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['user'].queryset = (
            User.objects.filter(is_active=True, is_superuser=False)
            .select_related('cre_profile__executive_profile', 'finance_profile', 'campus_manager_profile')
            .order_by('username')
        )
        self.fields['college'].queryset = College.objects.order_by('name')
        input_class = (
            'block w-full px-4 py-3 rounded-xl border border-slate-200 dark:border-slate-700 '
            'bg-slate-50 dark:bg-slate-900 text-slate-900 dark:text-white focus:ring-2 '
            'focus:ring-primary focus:border-transparent outline-none transition-all font-medium'
        )
        for field in self.fields.values():
            field.widget.attrs['class'] = input_class

    def clean_phone(self):
        phone = (self.cleaned_data.get('phone') or '').strip()
        if phone and not re.fullmatch(r'\d{10}', phone):
            raise forms.ValidationError("Enter a valid 10-digit phone number.")
        return phone

    def clean_title(self):
        return (self.cleaned_data.get('title') or '').strip()

    def clean(self):
        cleaned = super().clean()
        user = cleaned.get('user')
        role = cleaned.get('role')

        if role == self.ROLE_CAMPUS_MANAGER and not cleaned.get('college'):
            self.add_error('college', "A Campus Manager must be assigned to a college.")

        if user:
            held = self._staff_roles_held(user)
            if held:
                self.add_error(
                    'user',
                    f"{user.username} is already assigned as {', '.join(held)}. "
                    f"A user can hold only one staff role. Remove the existing role first "
                    f"(Django admin -> Profiles) if you want to change it."
                )
        return cleaned

    @transaction.atomic
    def save(self):
        """Attaches the chosen role profile to the existing user, atomically.
        Returns the user. Never touches is_staff / is_superuser / password."""
        from .models import CampusManagerProfile, FinanceProfile, ExecutiveProfile, CREProfile

        data = self.cleaned_data
        user = data['user']
        role = data['role']
        phone = data.get('phone', '')

        if role == self.ROLE_CAMPUS_MANAGER:
            CampusManagerProfile.objects.create(user=user, college=data['college'], phone=phone)
        elif role == self.ROLE_FINANCE:
            FinanceProfile.objects.create(user=user, phone=phone)
        elif role == self.ROLE_EXECUTIVE:
            # Being promoted is itself the approval (see CRELoginView), so a
            # newly-created CRE profile is created approved.
            cre_profile, _ = CREProfile.objects.get_or_create(
                user=user, defaults={'phone': phone, 'is_approved': True}
            )
            ExecutiveProfile.objects.create(cre_profile=cre_profile, title=data.get('title', ''))
        return user
