from django.db import transaction

from apps.academics.models import LevelGroupCategory, SchoolClass, StudentProfile
from apps.results.models import PromotionStatus, TermResultSummary

# Minimum session average required for automatic promotion.
PASS_MARK = 40.0

# Order in which pupils advance across the school's sections.
CATEGORY_SEQUENCE = [
    LevelGroupCategory.EARLY_YEARS,
    LevelGroupCategory.PRIMARY,
    LevelGroupCategory.JSS,
    LevelGroupCategory.SS,
]

STATUS_LABELS = dict(PromotionStatus.choices)


def next_school_class(school_class):
    """Return the class a pupil moves to after ``school_class``.

    Pupils move to the next class within their section; the final class of a
    section advances to the first class of the following section
    (Early Years -> Primary -> JSS -> SS). Returns ``None`` for the last class
    in the school, meaning the pupil graduates.
    """
    if school_class is None:
        return None

    following = (
        SchoolClass.objects
        .filter(level_group=school_class.level_group, order__gt=school_class.order)
        .order_by('order', 'name')
        .first()
    )
    if following:
        return following

    try:
        index = CATEGORY_SEQUENCE.index(school_class.level_group.category)
    except (ValueError, AttributeError):
        return None

    for category in CATEGORY_SEQUENCE[index + 1:]:
        candidate = (
            SchoolClass.objects
            .filter(level_group__category=category)
            .order_by('order', 'name')
            .first()
        )
        if candidate:
            return candidate
    return None


def target_arm_for(student):
    """Return the ClassArm in the next class that mirrors the pupil's current arm."""
    current_arm = student.current_arm
    if current_arm is None:
        return None

    next_class = next_school_class(current_arm.school_class)
    if next_class is None:
        return None  # No further class — the pupil graduates.

    arm = next_class.arms.filter(arm_name=current_arm.arm_name).first()
    if arm is None:
        arm = next_class.arms.order_by('arm_name').first()
    return arm


def session_summaries(student, session):
    return TermResultSummary.objects.filter(student=student, term_session__session=session)


def session_average(student, session):
    """Mean term average across every term the pupil was assessed in the session."""
    averages = list(session_summaries(student, session).values_list('average', flat=True))
    if not averages:
        return None
    return sum(averages) / len(averages)


def propose_status(student, average):
    """Decide a pupil's standing from their session average."""
    if student.current_arm and next_school_class(student.current_arm.school_class) is None:
        return PromotionStatus.GRADUATED
    if average is None:
        return PromotionStatus.PENDING
    if average >= PASS_MARK:
        return PromotionStatus.PROMOTED
    return PromotionStatus.REPEAT


def _target_class_label(student):
    if student.current_arm is None:
        return '—'
    next_class = next_school_class(student.current_arm.school_class)
    return next_class.name if next_class else 'Graduates'


def build_promotion_preview(session):
    """Return the proposed promotion decision for every pupil assessed in ``session``."""
    students = (
        StudentProfile.objects
        .filter(term_summaries__term_session__session=session)
        .select_related('user', 'current_arm__school_class__level_group')
        .distinct()
        .order_by('current_arm__school_class__order', 'admission_number')
    )

    rows = []
    for student in students:
        average = session_average(student, session)
        status = propose_status(student, average)
        rows.append({
            'student': student,
            'average': round(average, 2) if average is not None else None,
            'current_class': student.current_arm.school_class.name if student.current_arm else '—',
            'current_arm': student.current_arm.arm_name if student.current_arm else '—',
            'proposed_status': status,
            'proposed_label': STATUS_LABELS.get(status, status),
            'target_class': _target_class_label(student),
        })
    return rows


@transaction.atomic
def apply_promotion(session, force_promote_student_ids=()):
    """Apply promotion decisions for ``session`` and record them on the result.

    ``force_promote_student_ids`` lets an administrator override the automatic
    "repeat" decision and promote a pupil anyway.
    """
    force_ids = {int(identifier) for identifier in force_promote_student_ids}
    final_term = session.terms.order_by('-term').first()

    applied = []
    students = (
        StudentProfile.objects
        .filter(term_summaries__term_session__session=session)
        .select_related('current_arm__school_class__level_group')
        .distinct()
    )

    for student in students:
        average = session_average(student, session)
        status = propose_status(student, average)

        if status == PromotionStatus.REPEAT and student.id in force_ids:
            status = PromotionStatus.PROMOTED

        if status in (PromotionStatus.PROMOTED, PromotionStatus.PROMOTED_ON_TRIAL):
            next_arm = target_arm_for(student)
            if next_arm is not None:
                student.current_arm = next_arm
                student.save(update_fields=['current_arm'])

        summary = (
            TermResultSummary.objects.filter(student=student, term_session=final_term).first()
            or session_summaries(student, session).order_by('-term_session__term').first()
        )
        if summary is not None:
            summary.promotion_status = status
            summary.save(update_fields=['promotion_status'])

        applied.append({'student': student, 'status': status})

    return applied
