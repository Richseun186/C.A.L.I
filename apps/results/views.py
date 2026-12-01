from decimal import Decimal

from django.conf import settings
from django.template.loader import render_to_string
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from apps.academics.models import StudentProfile, TermSession, LevelGroupCategory, SchoolSettings, ClassArm
from apps.assessments.models import ScoreSheet, StudentScore, StudentSkillRating
from apps.results.models import TermResultSummary
from apps.results.calculation import generate_auto_remarks, get_grade_and_remark, is_position_based
from apps.finance.models import StudentFeeStatus

# Roles allowed to open any class broadsheet.
ADMIN_ROLES = ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER']

@login_required
def view_or_download_report_card(request, term_session_id, student_id, format='html'):
    """
    Unified result delivery endpoint.
    Checks fee clearance -> Renders interactive HTML or prints A4 PDF.
    """
    student = get_object_or_404(
        StudentProfile.objects.select_related(
            'user', 'current_arm__school_class__level_group'
        ),
        id=student_id
    )
    term_session = get_object_or_404(TermSession, id=term_session_id)

    # 1. Authorization Check: Parent or the Student themselves or School Staff
    if request.user.role == 'PARENT':
        if not student.parents.filter(parent=request.user).exists():
            return HttpResponseForbidden("Unauthorized access to this student's report.")
    elif request.user.role == 'STUDENT' and request.user != student.user:
        return HttpResponseForbidden("Unauthorized access.")

    # 2. Strict School Fees Gate (Parents/Students paywalled; Staff/Admin can inspect)
    fee_status = StudentFeeStatus.objects.filter(
        student=student, term_session=term_session
    ).first()

    is_staff_or_admin = (
        request.user.is_staff or 
        request.user.role in ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER', 'CLASS_TEACHER', 'SUBJECT_TEACHER']
    )

    if not is_staff_or_admin:
        if not fee_status or not fee_status.has_cleared_fees:
            return render(request, 'portal/fee_paywall.html', {
                'student': student,
                'term_session': term_session,
                'fee_status': fee_status,
                'paystack_public_key': getattr(settings, 'PAYSTACK_PUBLIC_KEY', '')
            })

    # 3. Retrieve Result Data
    scores = StudentScore.objects.filter(
        score_sheet__term_session=term_session, student=student
    ).select_related('score_sheet__subject').order_by('score_sheet__subject__name')

    summary = TermResultSummary.objects.filter(
        student=student, term_session=term_session
    ).first()

    skills = StudentSkillRating.objects.filter(
        student=student, term_session=term_session
    ).select_related('skill')

    level_group = student.current_arm.school_class.level_group
    category = level_group.category

    # Report mode: Primary & Junior Secondary rank by position; Early Years and
    # Senior Secondary present grades only.
    show_positions = is_position_based(category)

    # School branding (motto, logo, address and signatures) for the report card.
    school = SchoolSettings.get_solo()

    # The class teacher of the student's arm; their personal signature (if any)
    # is printed on the report card, otherwise the school-wide one is used.
    class_teacher = student.current_arm.class_teacher

    # Automated comments fall back to performance-based remarks when none recorded.
    auto_teacher_remark, auto_head_remark = generate_auto_remarks(
        summary.average if summary else 0, category
    )
    class_teacher_remark = (
        summary.class_teacher_remark if (summary and summary.class_teacher_remark) else auto_teacher_remark
    )
    head_teacher_remark = (
        summary.head_teacher_remark if (summary and summary.head_teacher_remark) else auto_head_remark
    )

    # Template selection per Level Group
    template_map = {
        LevelGroupCategory.EARLY_YEARS: 'reports/early_years.html',
        LevelGroupCategory.PRIMARY: 'reports/primary.html',
        LevelGroupCategory.JSS: 'reports/secondary.html',
        LevelGroupCategory.SS: 'reports/secondary.html',
    }
    template_name = template_map.get(category, 'reports/primary.html')

    context = {
        'student': student,
        'term_session': term_session,
        'scores': scores,
        'summary': summary,
        'skills': skills,
        'level_group': level_group,
        'school': school,
        'class_teacher': class_teacher,
        'show_positions': show_positions,
        'class_teacher_remark': class_teacher_remark,
        'head_teacher_remark': head_teacher_remark,
        'is_pdf': (format == 'pdf'),
        'school_logo_url': request.build_absolute_uri('/static/img/cali_logo.png')
    }

    if format == 'html':
        return render(request, template_name, context)

    # PDF Compilation via WeasyPrint (with fallback for Windows dev environments without GTK3)
    try:
        from weasyprint import HTML, CSS
        html_string = render_to_string(template_name, context, request=request)
        base_url = request.build_absolute_uri('/')
        
        pdf_file = HTML(string=html_string, base_url=base_url).write_pdf(
            stylesheets=[
                CSS(string='''
                    @page {
                        size: A4 portrait;
                        margin: 8mm 10mm 8mm 10mm;
                        @bottom-center {
                            content: "CALI Schools Portal • Secure Multi-Term Result • Page " counter(page) " of " counter(pages);
                            font-family: sans-serif;
                            font-size: 8pt;
                            color: #64748b;
                        }
                    }
                ''')
            ]
        )

        response = HttpResponse(pdf_file, content_type='application/pdf')
        filename = f"CALI_Report_{student.admission_number.replace('/', '_')}_{term_session.term}.pdf"
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response
    except (ImportError, OSError):
        # Fallback to high-fidelity printable HTML view with auto-trigger for print dialog
        context['auto_print'] = True
        return render(request, template_name, context)


@login_required
def class_broadsheet_view(request, term_session_id, class_arm_id):
    """
    Master broadsheet for a class arm (form teacher's view).

    Rows are the pupils in the arm; columns are every subject with its total and
    grade. It also shows each pupil's cumulative total, average, class position
    (for position-based sections) and overall grade.
    """
    term_session = get_object_or_404(TermSession, id=term_session_id)
    class_arm = get_object_or_404(
        ClassArm.objects.select_related('school_class__level_group'),
        id=class_arm_id,
    )

    is_admin = request.user.is_staff or request.user.role in ADMIN_ROLES
    is_form_teacher = class_arm.class_teacher_id == request.user.id
    if not (is_admin or is_form_teacher):
        return HttpResponseForbidden("You can only open the broadsheet for your own class.")

    level_group = class_arm.school_class.level_group
    category = level_group.category
    show_positions = is_position_based(category)

    sheets = list(
        ScoreSheet.objects
        .filter(term_session=term_session, class_arm=class_arm)
        .select_related('subject')
        .order_by('subject__name')
    )
    students = list(class_arm.students.select_related('user').order_by('admission_number'))

    score_map = {}
    if sheets and students:
        for score in StudentScore.objects.filter(score_sheet__in=sheets, student__in=students):
            score_map[(score.student_id, score.score_sheet_id)] = score

    rows = []
    for student in students:
        cells = []
        total = Decimal('0.00')
        graded = 0
        for sheet in sheets:
            score = score_map.get((student.id, sheet.id))
            if score is not None:
                total += score.total
                graded += 1
                cells.append({
                    'ca1': score.ca1,
                    'ca2': score.ca2,
                    'exam': score.exam,
                    'total': score.total,
                    'grade': score.grade,
                })
            else:
                cells.append({'ca1': None, 'ca2': None, 'exam': None, 'total': None, 'grade': ''})

        average = round(total / graded, 2) if graded else Decimal('0.00')
        grade, remark = get_grade_and_remark(average, category)
        rows.append({
            'student': student,
            'cells': cells,
            'total': total,
            'average': average,
            'grade': grade,
            'remark': remark,
            'position': None,
        })

    if show_positions:
        ranked = sorted(rows, key=lambda row: row['average'], reverse=True)
        position = 1
        for index, row in enumerate(ranked):
            if index > 0 and row['average'] < ranked[index - 1]['average']:
                position = index + 1
            row['position'] = position
        rows = sorted(rows, key=lambda row: (row['position'], row['student'].admission_number))

    return render(request, 'reports/broadsheet.html', {
        'term_session': term_session,
        'class_arm': class_arm,
        'level_group': level_group,
        'sheets': sheets,
        'rows': rows,
        'show_positions': show_positions,
        'student_count': len(students),
        'school': SchoolSettings.get_solo(),
    })
