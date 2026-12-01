import re

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed
from django.contrib import messages
from apps.academics.models import (
    MasterSubjectBank, Subject, LevelGroup, LevelGroupCategory, Department
)

# Roles allowed to configure the school's curriculum and subjects.
ADMIN_ROLES = ['SUPER_ADMIN', 'PROPRIETOR', 'PRINCIPAL', 'HEADMISTRESS', 'EXAM_OFFICER']


def _is_admin(user):
    return user.is_staff or user.role in ADMIN_ROLES

@login_required
def subject_bank_manager(request):
    """
    Curriculum & Subject Bank selector for School Admins.
    Allows toggling which national curriculum subjects CALI Schools offers.
    """
    if not _is_admin(request.user):
        return HttpResponseForbidden("Only school administrators can configure offered subjects.")

    # Get active tab from GET or default to 'SS'
    active_level = request.GET.get('level', LevelGroupCategory.SS)

    # Master subjects for this level group
    master_subjects = MasterSubjectBank.objects.filter(level_category=active_level)

    # Department filter for SS
    dept_filter = request.GET.get('dept', '')
    if dept_filter and active_level == LevelGroupCategory.SS:
        master_subjects = master_subjects.filter(department=dept_filter)

    # Search query
    query = request.GET.get('q', '').strip()
    if query:
        master_subjects = master_subjects.filter(name__icontains=query)

    # Fetch corresponding level group
    level_group = LevelGroup.objects.filter(category=active_level).first()

    # Create mapping of active school subjects
    active_codes = set()
    if level_group:
        active_codes = set(
            Subject.objects.filter(level_group=level_group, is_active=True).values_list('code', flat=True)
        )

    # Annotate master subjects with active status
    subject_items = []
    for ms in master_subjects:
        subject_items.append({
            'master': ms,
            'is_offered': (ms.code in active_codes)
        })

    # The school's own subject records for this level group (national + custom).
    school_subjects = (
        Subject.objects.filter(level_group=level_group).order_by('name') if level_group else Subject.objects.none()
    )

    context = {
        'subject_items': subject_items,
        'school_subjects': school_subjects,
        'active_level': active_level,
        'level_group': level_group,
        'dept_filter': dept_filter,
        'query': query,
        'categories': LevelGroupCategory.choices,
        'total_active_count': len(active_codes),
        'total_bank_count': master_subjects.count()
    }

    return render(request, 'academics/subject_bank.html', context)

@login_required
def toggle_subject_offering(request, master_id):
    """
    HTMX endpoint to activate/deactivate an offered subject in CALI Schools.
    """
    if not _is_admin(request.user):
        return HttpResponseForbidden("Unauthorized")
    # State change: POST only, so it cannot be triggered by a cross-site GET.
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    master = get_object_or_404(MasterSubjectBank, id=master_id)
    level_group = LevelGroup.objects.filter(category=master.level_category).first()

    if not level_group:
        return HttpResponse("Level group not found", status=400)

    # Find or create School Subject record
    subject, created = Subject.objects.get_or_create(
        level_group=level_group,
        name=master.name,
        defaults={
            'code': master.code,
            'department': master.department,
            'master_subject': master,
            'is_active': True,
            'is_elective': not master.is_core
        }
    )

    if not created:
        subject.is_active = not subject.is_active
        subject.master_subject = master
        subject.save(update_fields=['is_active', 'master_subject'])

    return render(request, 'academics/partials/subject_toggle_button.html', {
        'master': master,
        'is_offered': subject.is_active
    })

@login_required
def bulk_activate_core(request, level_cat):
    """
    One-click activate all compulsory/core subjects for a level group.
    """
    if not _is_admin(request.user):
        return HttpResponseForbidden("Unauthorized")
    # State change: POST only, so it cannot be triggered by a cross-site GET.
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    level_group = get_object_or_404(LevelGroup, category=level_cat)
    core_masters = MasterSubjectBank.objects.filter(level_category=level_cat, is_core=True)

    activated = 0
    for ms in core_masters:
        subj, _ = Subject.objects.get_or_create(
            level_group=level_group,
            name=ms.name,
            defaults={
                'code': ms.code,
                'department': ms.department,
                'master_subject': ms,
                'is_active': True,
                'is_elective': False
            }
        )
        if not subj.is_active:
            subj.is_active = True
            subj.save(update_fields=['is_active'])
        activated += 1

    messages.success(request, f"Activated all {activated} compulsory core subjects for {level_group.name}!")
    return redirect(f"/academics/subject-bank/?level={level_cat}")


def _auto_subject_code(name, level_group):
    """Build a short unique code from a subject name (e.g. 'Further Maths' -> FURTHMAT)."""
    base = re.sub(r'[^A-Z0-9]', '', name.upper())[:10] or 'SUBJ'
    code = base
    suffix = 1
    while Subject.objects.filter(level_group=level_group, code=code).exists():
        suffix += 1
        code = f"{base}{suffix}"
    return code[:30]


@login_required
def create_subject(request):
    """Add a new (custom) subject to a level group's curriculum."""
    if not _is_admin(request.user):
        return HttpResponseForbidden("Only school administrators can manage subjects.")
    if request.method != 'POST':
        return redirect('academics:subject-bank')

    level_cat = request.POST.get('level', '').strip()
    redirect_url = f"/academics/subject-bank/?level={level_cat or LevelGroupCategory.SS}"

    level_group = LevelGroup.objects.filter(category=level_cat).first()
    name = request.POST.get('name', '').strip()
    code = request.POST.get('code', '').strip()
    department = request.POST.get('department', Department.NONE).strip() or Department.NONE
    is_elective = request.POST.get('is_elective') == 'on'

    if not level_group:
        messages.error(request, "Please choose a valid level section.")
        return redirect(redirect_url)
    if not name:
        messages.error(request, "Subject name is required.")
        return redirect(redirect_url)
    if Subject.objects.filter(level_group=level_group, name__iexact=name).exists():
        messages.error(request, f"'{name}' already exists for {level_group.name}.")
        return redirect(redirect_url)

    Subject.objects.create(
        level_group=level_group,
        master_subject=None,
        name=name,
        code=code or _auto_subject_code(name, level_group),
        department=department if level_cat == LevelGroupCategory.SS else Department.NONE,
        is_elective=is_elective,
        is_active=True,
    )
    messages.success(request, f"'{name}' has been added to {level_group.name}.")
    return redirect(redirect_url)


@login_required
def delete_subject(request, subject_id):
    """Remove a subject from the school's curriculum."""
    if not _is_admin(request.user):
        return HttpResponseForbidden("Only school administrators can manage subjects.")
    if request.method != 'POST':
        return redirect('academics:subject-bank')

    subject = get_object_or_404(Subject, id=subject_id)
    level_cat = subject.level_group.category
    redirect_url = f"/academics/subject-bank/?level={level_cat}"
    name = subject.name

    # Never destroy recorded assessment data: unoffer the subject instead.
    if subject.score_sheets.exists():
        subject.is_active = False
        subject.save(update_fields=['is_active'])
        messages.error(
            request,
            f"'{name}' has recorded score sheets, so it was unoffered instead of deleted "
            "(existing results are preserved)."
        )
        return redirect(redirect_url)

    subject.delete()
    messages.success(request, f"'{name}' has been removed from the curriculum.")
    return redirect(redirect_url)


@login_required
def edit_subject(request, subject_id):
    """Edit an existing school subject (name, code, department, elective, offered)."""
    if not _is_admin(request.user):
        return HttpResponseForbidden("Only school administrators can manage subjects.")
    if request.method != 'POST':
        return redirect('academics:subject-bank')

    subject = get_object_or_404(Subject, id=subject_id)
    level_cat = subject.level_group.category
    redirect_url = f"/academics/subject-bank/?level={level_cat}"

    name = request.POST.get('name', '').strip()
    code = request.POST.get('code', '').strip()
    is_elective = request.POST.get('is_elective') == 'on'
    is_active = request.POST.get('is_active') == 'on'

    if not name:
        messages.error(request, "Subject name is required.")
        return redirect(redirect_url)
    if Subject.objects.filter(
        level_group=subject.level_group, name__iexact=name
    ).exclude(id=subject.id).exists():
        messages.error(request, f"'{name}' already exists for {subject.level_group.name}.")
        return redirect(redirect_url)

    subject.name = name
    subject.code = code or subject.code
    subject.is_elective = is_elective
    subject.is_active = is_active

    # Department only applies to Senior Secondary subjects.
    department = request.POST.get('department')
    if department in Department.values:
        subject.department = department

    subject.save()
    messages.success(request, f"'{name}' has been updated.")
    return redirect(redirect_url)
