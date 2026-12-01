from django.shortcuts import render, redirect
from django.urls import reverse
from django.contrib.auth import authenticate, login, logout, get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib import messages
from django.db.models import Count
from django.utils.dateparse import parse_date
from apps.academics.models import TermSession, StudentProfile
from apps.accounts.models import UserRole
from apps.accounts.utils import (
    generate_access_pin,
    generate_admission_number,
    generate_staff_id,
    generate_staff_password,
)
from apps.results.models import TermResultSummary

User = get_user_model()

# Roles allowed to use the school administration tools.
ADMIN_ROLES = ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER']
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
            Q(user__phone_number__icontains=search_query) |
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
    """
    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        messages.error(request, "Access restricted to school administrators.")
        return redirect('portal:dashboard')

    from apps.academics.models import ClassArm

    arms = ClassArm.objects.select_related('school_class__level_group').order_by(
        'school_class__order', 'arm_name'
    )
    staff_roles = [value for value, _ in STAFF_ROLE_CHOICES]
    new_credentials = None

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip() or None
        phone = request.POST.get('phone', '').strip() or None
        role = request.POST.get('role', '').strip()
        arm_id = request.POST.get('class_arm', '').strip()
        arm = ClassArm.objects.filter(id=int(arm_id)).first() if arm_id.isdigit() else None

        if not first_name or not last_name:
            messages.error(request, "First name and last name are required.")
        elif role not in staff_roles:
            messages.error(request, "Please select a valid staff role.")
        elif email and User.objects.filter(email__iexact=email).exists():
            messages.error(request, "A user with that email already exists.")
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
                # Optional signature, printed on report cards. Can be added later.
                signature=request.FILES.get('signature'),
            )

            # Optionally attach the new staff member as a class arm's class teacher.
            assigned_arm = None
            if arm and role in CLASS_TEACHER_ROLES:
                arm.class_teacher = new_user
                arm.save(update_fields=['class_teacher'])
                assigned_arm = str(arm)

            new_credentials = {
                'name': new_user.get_full_name(),
                'role': new_user.get_role_display(),
                'identifier_label': 'Staff ID',
                'identifier': staff_id,
                'password': password,
                'assigned_arm': assigned_arm,
            }
            if assigned_arm:
                messages.success(
                    request, f"{new_user.get_full_name()} was added and assigned to {assigned_arm}."
                )
            else:
                messages.success(request, f"{new_user.get_full_name()} was added successfully.")

    teachers = (
        User.objects.filter(role__in=staff_roles)
        .order_by('role', 'first_name', 'last_name')
    )

    return render(request, 'portal/teacher_directory.html', {
        'teachers': teachers,
        'arms': arms,
        'staff_role_choices': STAFF_ROLE_CHOICES,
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
