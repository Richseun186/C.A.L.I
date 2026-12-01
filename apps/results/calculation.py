from decimal import Decimal
from django.db import transaction
from django.db.models import Sum, Avg, Count
from apps.assessments.models import StudentScore
from apps.results.models import TermResultSummary
from apps.academics.models import LevelGroupCategory

# Sections that report on class standing (positions / rankings):
# Primary and Junior Secondary. Early Years and Senior Secondary report on
# grades only (Early Years uses developmental ratings; SS uses the WAEC scale).
POSITION_BASED_CATEGORIES = {LevelGroupCategory.PRIMARY, LevelGroupCategory.JSS}


def is_position_based(level_category) -> bool:
    """True when the level group's report card should show positions/rankings."""
    return level_category in POSITION_BASED_CATEGORIES


def get_grade_and_remark(score: Decimal, level_category: str) -> tuple[str, str]:
    """
    Computes Grade and Official Remark according to Nigerian national standards.
    - Early Years: Descriptive ratings
    - Primary & JSS: Standard A-F Scale
    - SS: WAEC Standard 9-Point Scale (A1 to F9)
    """
    s = float(score)

    if level_category == LevelGroupCategory.EARLY_YEARS:
        if s >= 85: return ('EX', 'Exceeding Expectations')
        if s >= 70: return ('ME', 'Meeting Expectations')
        if s >= 50: return ('DV', 'Developing')
        return ('EM', 'Emerging / Needs Support')

    elif level_category in [LevelGroupCategory.PRIMARY, LevelGroupCategory.JSS]:
        if s >= 80: return ('A', 'Distinction')
        if s >= 70: return ('B', 'Very Good')
        if s >= 60: return ('C', 'Credit')
        if s >= 50: return ('P', 'Pass')
        return ('F', 'Fail')

    else:  # Senior Secondary (WAEC scale)
        if s >= 75: return ('A1', 'Excellent')
        if s >= 70: return ('B2', 'Very Good')
        if s >= 65: return ('B3', 'Good')
        if s >= 60: return ('C4', 'Credit')
        if s >= 55: return ('C5', 'Credit')
        if s >= 50: return ('C6', 'Credit')
        if s >= 45: return ('D7', 'Pass')
        if s >= 40: return ('E8', 'Pass')
        return ('F9', 'Fail')

def generate_auto_remarks(average, level_category):
    """
    Generates automated class-teacher and head-teacher comments from a student's
    term average. Returns a (class_teacher_remark, head_teacher_remark) tuple.
    Used on report cards when no manual remark has been recorded.
    """
    avg = float(average or 0)

    if level_category == LevelGroupCategory.EARLY_YEARS:
        if avg >= 85:
            return (
                "An excellent and enthusiastic learner who participates joyfully in all activities.",
                "Outstanding developmental progress across all early learning areas.",
            )
        if avg >= 70:
            return (
                "A cheerful pupil showing good progress in rhymes, numbers and social play.",
                "Satisfactory progress across foundational literacy and numeracy milestones.",
            )
        if avg >= 50:
            return (
                "A willing learner who is gradually developing core skills. Keep encouraging.",
                "Fair progress noted; continued practice at home will consolidate learning.",
            )
        return (
            "Needs extra support and encouragement to participate in daily learning activities.",
            "More attention and guided practice are required at this stage.",
        )

    # Primary, Junior and Senior Secondary.
    if avg >= 75:
        return (
            "An outstanding and highly disciplined pupil. A truly excellent result — keep it up!",
            "Excellent performance. Promoted with distinction.",
        )
    if avg >= 60:
        return (
            "A very good result. Shows great promise; a little more effort will yield excellence.",
            "Very good performance. Promoted.",
        )
    if avg >= 45:
        return (
            "A fair performance. More consistency and better study habits are encouraged.",
            "Fair result. Promoted; should improve next term.",
        )
    return (
        "A weak result. Needs closer attention and additional support at school and at home.",
        "Performance is below expectation. Improvement is required.",
    )

@transaction.atomic
def calculate_subject_positions(score_sheet):
    """
    Computes subject rankings for a given subject score sheet.
    """
    scores = list(
        StudentScore.objects.filter(score_sheet=score_sheet).order_by('-total')
    )
    rank = 1
    for i, s in enumerate(scores):
        if i > 0 and s.total < scores[i - 1].total:
            rank = i + 1
        s.subject_position = rank

    StudentScore.objects.bulk_update(scores, ['subject_position'])

@transaction.atomic
def calculate_class_term_summary(class_arm, term_session):
    """
    Aggregates student overall totals, averages, and class rankings.
    """
    # Single aggregated query instead of one query per student (N+1).
    student_aggs = dict(
        StudentScore.objects.filter(
            score_sheet__term_session=term_session,
            student__class_arms__class_arm=class_arm,
        )
        .values('student_id')
        .annotate(total_sum=Sum('total'), avg_score=Avg('total'))
        .values_list('student_id', 'total_sum', 'avg_score')
    )

    students = list(class_arm.students.all())
    summaries = []

    for student in students:
        total_sum, avg_score = student_aggs.get(student.id, (None, None))

        summary, _ = TermResultSummary.objects.get_or_create(
            student=student,
            term_session=term_session
        )
        summary.total_score = total_sum or Decimal('0.00')
        summary.average = round(avg_score or Decimal('0.00'), 2)
        summary.out_of = len(students)
        summary.save()
        summaries.append(summary)

    # Sort descending by average and assign rank
    summaries.sort(key=lambda x: x.average, reverse=True)
    pos = 1
    for idx, summ in enumerate(summaries):
        if idx > 0 and summ.average < summaries[idx - 1].average:
            pos = idx + 1
        summ.class_position = pos
        summ.save(update_fields=['class_position', 'out_of'])
