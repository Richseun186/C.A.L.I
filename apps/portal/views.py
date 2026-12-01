from django.shortcuts import render, redirect
from django.urls import reverse
from django.contrib.auth import authenticate, login, logout, get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib import messages
from django.db.models import Count
from django.utils.dateparse import parse_date
from apps.academics.models import TermSession, StudentProfile
from apps.accounts.models import UserRole, TeacherSection
from apps.accounts.permissions import ADMIN_ROLES
from apps.accounts.utils import (
    generate_access_pin,
    generate_admission_number,
    generate_staff_id,
    generate_staff_password,
)
from apps.results.models import TermResultSummary
from apps.notifications import emails as notifications

User = get_user_model()

# Roles that may be assigned as the class teacher of a class arm.
CLASS_TEACHER_ROLES = ['CLASS_TEACHER', 'HEADMISTRESS', 'PRINCIPAL']
# Roles that can be assigned to a newly added staff member.
STAFF_ROLE_CHOICES = [
    (UserRole.CLASS_TEACHER.value, 'Class Teacher'),
    (UserRole.SUBJECT_TEACHER.value, 'Subject Teacher'),
    (UserRole.HEADMISTRESS.value, 'Headmistress (Primary / Early Years)'),
    (UserRole.PRINCIPAL.value, 'Principal (Secondary)'),
    (UserRole.EXAM_OFFICER.value, 'Exam Officer'),
]
# Identifier prefix embedded in each generated staff ID.
STAFF_ID_PREFIXES = {
    UserRole.CLASS_TEACHER.value: 'TCH',
    UserRole.SUBJECT_TEACHER.value: 'TCH',
    UserRole.HEADMISTRESS.value: 'HMS',
    UserRole.PRINCIPAL.value: 'PRI',
    UserRole.EXAM_OFFICER.value: 'EXM',
}

# Teaching-role checkboxes offered when onboarding by school section.
# Secondary teachers may hold both roles at once (dual role).
SECTION_ROLE_FORM_TEACHER = 'FORM_TEACHER'
SECTION_ROLE_SUBJECT_TEACHER = 'SUBJECT_TEACHER'
SECTION_ROLE_CHOICES = [
    (SECTION_ROLE_FORM_TEACHER, 'Form Teacher (Class Teacher)'),
    (SECTION_ROLE_SUBJECT_TEACHER, 'Subject Teacher'),
]


def _resolve_teaching_roles(section, selected_roles):
    """Map the onboarding checkboxes to a base role plus form/subject flags.

    Primary teachers teach the full Primary subject set, so they are always
    classed as subject teachers (and may additionally be a form teacher).
    Secondary teachers keep exactly the roles the administrator ticked.
    """
    is_form = SECTION_ROLE_FORM_TEACHER in selected_roles
    is_subject = SECTION_ROLE_SUBJECT_TEACHER in selected_roles
    if section == TeacherSection.PRIMARY:
        is_subject = True
    base_role = UserRole.CLASS_TEACHER.value if is_form else UserRole.SUBJECT_TEACHER.value
    return base_role, is_form, is_subject


def _offer_bank_subjects(master_ids):
    """Create or re-activate school Subjects for the given curriculum-bank ids.

    Mirrors the Subject Bank toggle: when an administrator picks a bank subject
    during onboarding, it is offered for its level group so it can be assigned
    to the new teacher without a separate trip to the Subject Bank page.
    """
    from apps.academics.models import MasterSubjectBank, LevelGroup, Subject

    offered = []
    masters = MasterSubjectBank.objects.filter(id__in=master_ids)
    for master in masters:
        level_group = LevelGroup.objects.filter(category=master.level_category).first()
        if level_group is None:
            continue
        subject, created = Subject.objects.get_or_create(
            level_group=level_group,
            name=master.name,
            defaults={
                'code': master.code,
                'department': master.department,
                'master_subject': master,
                'is_active': True,
                'is_elective': not master.is_core,
            },
        )
        if not created and not subject.is_active:
            subject.is_active = True
            subject.master_subject = master
            subject.save(update_fields=['is_active', 'master_subject'])
        offered.append(subject)
    return offered


def landing_view(request):
    if request.user.is_authenticated:
        return redirect('portal:dashboard')
    current_term = TermSession.objects.filter(is_current=True).first()
    return render(request, 'portal/landing.html', {'current_term': current_term})

def portal_login_view(request):
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()

        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            return redirect('portal:dashboard')
        else:
            messages.error(request, "Invalid Admission Number, Phone/Email, or Access PIN. Please verify and try again.")
            return redirect('portal:landing')
    return redirect('portal:landing')

@login_required
def dashboard_view(request):
    user = request.user
    current_term = TermSession.objects.filter(is_current=True).first()

    # Route based on role
    if user.role == 'PARENT':
        # Get all wards linked to this parent
        wards = StudentProfile.objects.filter(parents__parent=user).select_related(
            'user', 'current_arm__school_class__level_group'
        )
        return render(request, 'portal/parent_dashboard.html', {
            'wards': wards,
            'current_term': current_term
        })
    elif user.role == 'STUDENT':
        try:
            student = user.student_profile
            return redirect('results:view-report', term_session_id=current_term.id, student_id=student.id)
        except Exception:
            messages.error(request, "Student profile record not found.")
            return redirect('portal:landing')
    elif user.role in ['CLASS_TEACHER', 'SUBJECT_TEACHER', 'HEADMISTRESS', 'PRINCIPAL', 'EXAM_OFFICER', 'SUPER_ADMIN', 'PROPRIETOR']:
        from apps.assessments.models import ScoreSheet
        from apps.academics.models import SchoolClass
        from apps.finance.models import StudentFeeStatus
        
        is_admin_user = user.role in ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER'] or user.is_staff
        all_sheets = None
        if is_admin_user:
            all_sheets = ScoreSheet.objects.none()
            if current_term:
                all_sheets = ScoreSheet.objects.filter(term_session=current_term).select_related(
                    'subject', 'class_arm__school_class__level_group', 'teacher'
                )
        teacher_sheets = (
            ScoreSheet.objects.filter(teacher=user)
            .select_related('subject', 'class_arm__school_class__level_group')
            .annotate(score_count=Count('scores'))
            if not is_admin_user else None
        )
        student_count = StudentProfile.objects.count() if is_admin_user else 0
        class_count = SchoolClass.objects.count() if is_admin_user else 0

        # Keep the dashboard preview small; the full roster lives in the directory.
        recent_students = []
        if is_admin_user:
            qs = StudentProfile.objects.select_related(
                'user', 'current_arm__school_class__level_group'
            ).prefetch_related('parents__parent').order_by('-user__date_joined')
            recent_students = list(qs[:8])
            fee_map = {}
            if current_term and recent_students:
                for fs in StudentFeeStatus.objects.filter(
                    term_session=current_term,
                    student_id__in=[student.id for student in recent_students],
                ):
                    fee_map[fs.student_id] = fs
            for student in recent_students:
                student.fee_status_record = fee_map.get(student.id)

        return render(request, 'portal/staff_dashboard.html', {
            'current_term': current_term,
            'is_admin_user': is_admin_user,
            'all_sheets': all_sheets,
            'teacher_sheets': teacher_sheets,
            'student_count': student_count,
            'class_count': class_count,
            'recent_students': recent_students,
            'my_arms': user.managed_arms.select_related('school_class__level_group').order_by(
                'school_class__order', 'arm_name'
            ),
        })

    return redirect('portal:landing')


@login_required
def student_directory_view(request):
    """
    Comprehensive School Student & Pupil Directory for Administrators and Teachers.
    Allows searching, filtering by class arm, inspecting fee status, and viewing terminal reports.
    """
    user = request.user
    is_staff_or_teacher = (
        user.is_staff or 
        user.role in ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER', 'CLASS_TEACHER', 'SUBJECT_TEACHER']
    )
    if not is_staff_or_teacher:
        messages.error(request, "Access restricted to school staff and administrators.")
        return redirect('portal:dashboard')

    current_term = TermSession.objects.filter(is_current=True).first()
    from apps.academics.models import StudentProfile, ClassArm
    from apps.finance.models import StudentFeeStatus
    from django.db.models import Q

    students_qs = StudentProfile.objects.select_related(
        'user', 'current_arm__school_class__level_group'
    ).prefetch_related('parents__parent').order_by('current_arm__school_class__name', 'admission_number')

    # Filter by class arm
    arm_filter = request.GET.get('arm', '').strip()
    if arm_filter and arm_filter.isdigit():
        students_qs = students_qs.filter(current_arm_id=int(arm_filter))

    # Search filter
    search_query = request.GET.get('q', '').strip()
    if search_query:
        students_qs = students_qs.filter(
            Q(admission_number__icontains=search_query) |
            Q(user__first_name__icontains=search_query) |
            Q(user__last_name__icontains=search_query) |
            Q(user__phone__icontains=search_query) |
            Q(user__email__icontains=search_query)
        )

    # Pre-fetch fee statuses
    fee_map = {}
    if current_term:
        for fs in StudentFeeStatus.objects.filter(term_session=current_term):
            fee_map[fs.student_id] = fs

    student_list = []
    cleared_count = 0
    pending_count = 0
    for s in students_qs:
        s.fee_status_record = fee_map.get(s.id)
        if s.fee_status_record and s.fee_status_record.has_cleared_fees:
            cleared_count += 1
        else:
            pending_count += 1
        student_list.append(s)

    all_arms = ClassArm.objects.select_related('school_class__level_group').order_by('school_class__order', 'arm_name')

    return render(request, 'portal/student_directory.html', {
        'students': student_list,
        'current_term': current_term,
        'all_arms': all_arms,
        'selected_arm': int(arm_filter) if arm_filter and arm_filter.isdigit() else None,
        'search_query': search_query,
        'total_count': len(student_list),
        'cleared_count': cleared_count,
        'pending_count': pending_count,
        'can_manage_fees': user.is_staff or user.role in ADMIN_ROLES,
    })


@login_required
def class_directory_view(request):
    """
    Academic Classes & Arms Directory.
    Shows class hierarchy, arm teachers, enrolled pupil counts, and active score sheets.
    """
    user = request.user
    is_staff_or_teacher = (
        user.is_staff or 
        user.role in ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER', 'CLASS_TEACHER', 'SUBJECT_TEACHER']
    )
    if not is_staff_or_teacher:
        messages.error(request, "Access restricted to school staff and administrators.")
        return redirect('portal:dashboard')

    current_term = TermSession.objects.filter(is_current=True).first()
    from apps.academics.models import SchoolClass
    from apps.assessments.models import ScoreSheet

    classes = SchoolClass.objects.select_related('level_group').prefetch_related(
        'arms__students__user',
        'arms__class_teacher'
    ).order_by('order', 'name')

    class_data = []
    total_school_students = 0
    for c in classes:
        arms_list = []
        class_student_sum = 0
        for arm in c.arms.all():
            st_count = arm.students.count()
            class_student_sum += st_count
            sheets_count = ScoreSheet.objects.filter(class_arm=arm, term_session=current_term).count() if current_term else 0
            arms_list.append({
                'arm': arm,
                'student_count': st_count,
                'sheets_count': sheets_count,
                'teacher': arm.class_teacher
            })
        total_school_students += class_student_sum
        class_data.append({
            'school_class': c,
            'arms': arms_list,
            'total_students': class_student_sum
        })

    return render(request, 'portal/class_directory.html', {
        'class_data': class_data,
        'current_term': current_term,
        'total_classes': len(class_data),
        'total_school_students': total_school_students,
    })


@login_required
def teacher_directory_view(request):
    """
    Staff Onboarding tool for School Administrators.
    Lists existing teaching staff and adds a new teacher whose staff ID and
    password are generated automatically by the system.

    Teaching staff may be onboarded by school section:
      * Primary   — the teacher teaches every Primary subject automatically.
      * Secondary — the administrator may grant the form-teacher role, the
                    subject-teacher role, or both at once (dual role).
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    from apps.academics.models import ClassArm, Subject, LevelGroupCategory, MasterSubjectBank

    arms = ClassArm.objects.select_related('school_class__level_group').order_by(
        'school_class__order', 'arm_name'
    )
    staff_roles = [value for value, _ in STAFF_ROLE_CHOICES]
    new_credentials = None

    primary_categories = [LevelGroupCategory.EARLY_YEARS, LevelGroupCategory.PRIMARY]
    secondary_categories = [LevelGroupCategory.JSS, LevelGroupCategory.SS]
    primary_arms = [a for a in arms if a.school_class.level_group.category in primary_categories]
    secondary_arms = [a for a in arms if a.school_class.level_group.category in secondary_categories]
    primary_subjects = Subject.objects.filter(
        level_group__category=LevelGroupCategory.PRIMARY, is_active=True
    ).order_by('name')
    secondary_subjects = Subject.objects.filter(
        level_group__category__in=secondary_categories, is_active=True
    ).select_related('level_group').order_by('level_group__category', 'name')

    # Curriculum-bank subjects not yet offered by the school, so the onboarding
    # form can offer-and-assign them in one step.
    offered_master_ids = set(
        Subject.objects.filter(
            level_group__category__in=primary_categories + secondary_categories,
            is_active=True,
            master_subject__isnull=False,
        ).values_list('master_subject_id', flat=True)
    )
    primary_bank_subjects = MasterSubjectBank.objects.filter(
        level_category=LevelGroupCategory.PRIMARY
    ).exclude(id__in=offered_master_ids).order_by('name')
    secondary_bank_subjects = MasterSubjectBank.objects.filter(
        level_category__in=secondary_categories
    ).exclude(id__in=offered_master_ids).order_by('level_category', 'name')

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip() or None
        phone = request.POST.get('phone', '').strip() or None
        section = request.POST.get('section', '').strip()
        arm_id = request.POST.get('class_arm', '').strip()
        arm = ClassArm.objects.filter(id=int(arm_id)).first() if arm_id.isdigit() else None

        error = None
        role = ''
        is_form_teacher = False
        is_subject_teacher = False
        selected_subject_ids = set()
        bank_subject_ids = []
        subjects = Subject.objects.none()

        if section in TeacherSection.values:
            role, is_form_teacher, is_subject_teacher = _resolve_teaching_roles(
                section, request.POST.getlist('teacher_roles')
            )
            bank_subject_ids = [
                int(value) for value in request.POST.getlist('bank_subjects') if value.isdigit()
            ]
            if section == TeacherSection.SECONDARY and not (is_form_teacher or is_subject_teacher):
                error = "Select at least one Secondary role: form teacher, subject teacher, or both."
            elif is_form_teacher and arm is None:
                error = "Choose the class arm this teacher will be the form teacher of."
            elif section == TeacherSection.SECONDARY:
                selected_subject_ids = {
                    int(value) for value in request.POST.getlist('subjects') if value.isdigit()
                }
                if is_subject_teacher and not (selected_subject_ids or bank_subject_ids):
                    error = "Select at least one subject for the subject-teacher role."
            # Primary teachers teach the full Primary set; bank picks are optional.
        else:
            role = request.POST.get('role', '').strip()
            if role not in staff_roles:
                error = "Please select a valid staff role."
            elif arm and role in CLASS_TEACHER_ROLES:
                is_form_teacher = True

        if not first_name or not last_name:
            error = "First name and last name are required."
        elif error is None and email and User.objects.filter(email__iexact=email).exists():
            error = "A user with that email already exists."

        if error:
            messages.error(request, error)
        else:
            staff_id = generate_staff_id(prefix=STAFF_ID_PREFIXES.get(role, 'STF'))
            password = generate_staff_password()
            new_user = User.objects.create_user(
                username=staff_id,
                password=password,
                email=email,
                phone=phone,
                first_name=first_name,
                last_name=last_name,
                role=role,
                is_staff=role in ADMIN_ROLES,
                teacher_section=section if section in TeacherSection.values else '',
                # Optional signature, printed on report cards. Can be added later.
                signature=request.FILES.get('signature'),
            )

            # Offer any curriculum-bank subjects the administrator picked, then
            # work out the final subject set for this teacher.
            offered_subjects = _offer_bank_subjects(bank_subject_ids)
            if section == TeacherSection.PRIMARY:
                # Primary teachers teach every subject offered in the Primary section.
                subjects = Subject.objects.filter(
                    level_group__category=LevelGroupCategory.PRIMARY, is_active=True
                )
            elif section == TeacherSection.SECONDARY:
                selected_subject_ids.update(subject.id for subject in offered_subjects)
                subjects = Subject.objects.filter(
                    id__in=selected_subject_ids,
                    level_group__category__in=secondary_categories,
                    is_active=True,
                )

            # Attach the form-teacher role (class arm) and any subject assignments.
            assigned_arm = None
            if is_form_teacher and arm:
                arm.class_teacher = new_user
                arm.save(update_fields=['class_teacher'])
                assigned_arm = str(arm)
            if subjects:
                new_user.subjects_taught.set(subjects)

            new_credentials = {
                'name': new_user.get_full_name(),
                'role': new_user.get_role_display(),
                'section': new_user.get_teacher_section_display(),
                'identifier_label': 'Staff ID',
                'identifier': staff_id,
                'password': password,
                'assigned_arm': assigned_arm,
                'is_form_teacher': is_form_teacher,
                'subject_count': subjects.count(),
            }
            # Email the new staff member their sign-in details. The email is
            # optional at onboarding, so this is a no-op without an address.
            notifications.send_staff_credentials(
                new_user,
                password,
                login_url=request.build_absolute_uri(reverse('portal:landing')),
            )
            if assigned_arm:
                messages.success(
                    request, f"{new_user.get_full_name()} was added and assigned to {assigned_arm}."
                )
            else:
                messages.success(request, f"{new_user.get_full_name()} was added successfully.")

    teachers = (
        User.objects.filter(role__in=staff_roles)
        .prefetch_related('subjects_taught', 'managed_arms__school_class')
        .order_by('role', 'first_name', 'last_name')
    )

    return render(request, 'portal/teacher_directory.html', {
        'teachers': teachers,
        'arms': arms,
        'primary_arms': primary_arms,
        'secondary_arms': secondary_arms,
        'primary_subjects': primary_subjects,
        'secondary_subjects': secondary_subjects,
        'primary_bank_subjects': primary_bank_subjects,
        'secondary_bank_subjects': secondary_bank_subjects,
        'staff_role_choices': STAFF_ROLE_CHOICES,
        'section_choices': TeacherSection.choices,
        'section_role_choices': SECTION_ROLE_CHOICES,
        'form_teacher_value': SECTION_ROLE_FORM_TEACHER,
        'new_credentials': new_credentials,
    })


@login_required
def update_teacher_signature_view(request, teacher_id):
    """
    Lets an administrator add, replace or remove a staff member's report-card
    signature after onboarding (the signature is optional at onboarding).
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    if request.method != 'POST':
        return redirect('portal:teachers')

    staff_roles = [value for value, _ in STAFF_ROLE_CHOICES]
    teacher = User.objects.filter(id=teacher_id, role__in=staff_roles).first()
    if teacher is None:
        messages.error(request, "Staff member not found.")
        return redirect('portal:teachers')

    if request.POST.get('clear_signature'):
        teacher.signature = None
        teacher.save(update_fields=['signature'])
        messages.success(request, f"Report-card signature removed for {teacher.get_full_name()}.")
    elif request.FILES.get('signature'):
        teacher.signature = request.FILES['signature']
        teacher.save(update_fields=['signature'])
        messages.success(request, f"Report-card signature updated for {teacher.get_full_name()}.")
    else:
        messages.error(request, "Please choose a signature image to upload.")

    return redirect('portal:teachers')


@login_required
def update_teacher_view(request, teacher_id):
    """
    Lets an administrator edit a staff member's record after onboarding:
    name and contact details, role and section, form-teacher assignment,
    subjects taught, and account status (deactivate/reactivate).
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    if request.method != 'POST':
        return redirect('portal:teachers')

    from apps.academics.models import ClassArm, Subject, LevelGroupCategory

    staff_roles = [value for value, _ in STAFF_ROLE_CHOICES]
    teacher = User.objects.filter(id=teacher_id, role__in=staff_roles).first()
    if teacher is None:
        messages.error(request, "Staff member not found.")
        return redirect('portal:teachers')

    first_name = request.POST.get('first_name', '').strip()
    last_name = request.POST.get('last_name', '').strip()
    email = request.POST.get('email', '').strip() or None
    phone = request.POST.get('phone', '').strip() or None
    role = request.POST.get('role', '').strip()
    section = request.POST.get('section', '').strip()
    arm_id = request.POST.get('class_arm', '').strip()
    arm = ClassArm.objects.filter(id=int(arm_id)).first() if arm_id.isdigit() else None

    error = None
    if not first_name or not last_name:
        error = "First name and last name are required."
    elif role not in staff_roles:
        error = "Please select a valid staff role."
    elif email and User.objects.filter(email__iexact=email).exclude(id=teacher.id).exists():
        error = "Another user already has that email address."

    if error:
        messages.error(request, error)
        return redirect('portal:teachers')

    teacher.first_name = first_name
    teacher.last_name = last_name
    teacher.email = email
    teacher.phone = phone
    teacher.role = role
    teacher.teacher_section = section if section in TeacherSection.values else ''
    teacher.is_staff = role in ADMIN_ROLES
    teacher.is_active = request.POST.get('is_active') == 'on'
    teacher.save()

    # Form-teacher assignment: set the chosen arm, release any others.
    if arm is not None:
        arm.class_teacher = teacher
        arm.save(update_fields=['class_teacher'])
    teacher.managed_arms.exclude(id=arm.id if arm else None).update(class_teacher=None)

    # Subjects taught: Primary teachers teach every Primary subject, Secondary
    # teachers keep the subjects the administrator selected.
    if teacher.teacher_section == TeacherSection.PRIMARY:
        teacher.subjects_taught.set(
            Subject.objects.filter(level_group__category=LevelGroupCategory.PRIMARY, is_active=True)
        )
    else:
        selected_subject_ids = {
            int(value) for value in request.POST.getlist('subjects') if value.isdigit()
        }
        teacher.subjects_taught.set(
            Subject.objects.filter(id__in=selected_subject_ids, is_active=True)
        )

    messages.success(request, f"{teacher.get_full_name()} has been updated.")
    return redirect('portal:teachers')


@login_required
def delete_teacher_view(request, teacher_id):
    """Permanently remove a staff member's account from the school records."""
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    if request.method != 'POST':
        return redirect('portal:teachers')

    staff_roles = [value for value, _ in STAFF_ROLE_CHOICES]
    teacher = User.objects.filter(id=teacher_id, role__in=staff_roles).first()
    if teacher is None:
        messages.error(request, "Staff member not found.")
        return redirect('portal:teachers')

    if teacher.id == user.id:
        messages.error(request, "You cannot delete your own account.")
        return redirect('portal:teachers')

    name = teacher.get_full_name()
    # Release any class arms this teacher was the form teacher of before removing them.
    teacher.managed_arms.update(class_teacher=None)
    teacher.delete()
    messages.success(request, f"{name} has been removed from staff records.")
    return redirect('portal:teachers')


@login_required
def student_enroll_view(request):
    """
    Student Enrollment tool for School Administrators.
    Enrolls a new pupil/student and lets the system generate the admission
    number and access PIN automatically.
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    from apps.academics.models import ClassArm, Department

    arms = ClassArm.objects.select_related('school_class__level_group').order_by(
        'school_class__order', 'arm_name'
    )
    new_credentials = None

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        arm_id = request.POST.get('current_arm', '').strip()
        gender = request.POST.get('gender', '').strip()
        department = request.POST.get('department', '').strip() or Department.NONE
        date_of_birth = parse_date(request.POST.get('date_of_birth', '').strip())

        arm = ClassArm.objects.filter(id=int(arm_id)).first() if arm_id.isdigit() else None

        if not first_name or not last_name:
            messages.error(request, "First name and last name are required.")
        elif arm is None:
            messages.error(request, "Please select a valid class arm.")
        elif gender not in ('M', 'F'):
            messages.error(request, "Please select the student's gender.")
        else:
            admission_number = generate_admission_number()
            pin = generate_access_pin()
            student_user = User.objects.create_user(
                username=admission_number,
                password=pin,
                first_name=first_name,
                last_name=last_name,
                role=UserRole.STUDENT,
            )
            profile = StudentProfile.objects.create(
                user=student_user,
                admission_number=admission_number,
                raw_pin=make_password(pin),
                current_arm=arm,
                gender=gender,
                department=department,
                date_of_birth=date_of_birth,
            )
            new_credentials = {
                'name': profile.user.get_full_name(),
                'role': f"Student &bull; {arm}",
                'identifier_label': 'Admission Number',
                'identifier': admission_number,
                'password': pin,
            }
            messages.success(request, f"{profile.user.get_full_name()} was enrolled successfully.")

    return render(request, 'portal/student_enroll.html', {
        'arms': arms,
        'department_choices': Department.choices,
        'new_credentials': new_credentials,
    })


def lockout_view(request, credentials=None):
    return render(request, 'portal/lockout.html', status=429)


@login_required
def school_settings_view(request):
    """
    School Settings tool for School Administrators.
    Manages the school motto, address, logo and the principal/class-teacher
    signatures that are printed on report cards.
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    from apps.academics.models import SchoolSettings

    school = SchoolSettings.get_solo()

    if request.method == 'POST':
        school.name = request.POST.get('name', '').strip()
        school.motto = request.POST.get('motto', '').strip()
        school.address = request.POST.get('address', '').strip()

        image_fields = {
            'logo': 'logo',
            'principal_signature': 'principal_signature',
            'class_teacher_signature': 'class_teacher_signature',
        }
        for field, form_key in image_fields.items():
            if request.POST.get(f'clear_{field}'):
                setattr(school, field, None)
            elif request.FILES.get(form_key):
                setattr(school, field, request.FILES[form_key])

        school.save()
        messages.success(request, "School settings updated successfully.")
        return redirect('portal:settings')

    return render(request, 'portal/school_settings.html', {'school': school})


@login_required
def promotion_view(request):
    """
    End-of-session promotion tool for School Administrators.

    Shows the proposed promotion decision for every pupil assessed in the
    selected academic session. Promotion is performance based (session average
    must meet the pass mark); the administrator may override a "repeat"
    decision and promote a pupil anyway.
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    from apps.academics.models import AcademicSession
    from apps.results.promotion import PASS_MARK, apply_promotion, build_promotion_preview

    sessions = AcademicSession.objects.all().order_by('-start_date')
    current_term = TermSession.objects.filter(is_current=True).first()
    default_session = current_term.session if current_term else sessions.first()

    selected_id = request.POST.get('session') or request.GET.get('session')
    selected_session = sessions.filter(id=selected_id).first() if selected_id else default_session

    if request.method == 'POST':
        if selected_session is None:
            messages.error(request, "Please choose an academic session before promoting.")
            return redirect('portal:promotion')

        applied = apply_promotion(selected_session, request.POST.getlist('force_promote'))
        promoted = sum(
            1 for row in applied
            if row['status'] in ('PROMOTED', 'PROMOTED_ON_TRIAL')
        )
        messages.success(
            request,
            f"Promotion processed for {selected_session.name}: "
            f"{promoted} promoted, {len(applied) - promoted} retained or graduated."
        )
        return redirect(f"{reverse('portal:promotion')}?session={selected_session.id}")

    rows = build_promotion_preview(selected_session) if selected_session else []
    return render(request, 'portal/promotion.html', {
        'sessions': sessions,
        'selected_session': selected_session,
        'rows': rows,
        'pass_mark': PASS_MARK,
    })
