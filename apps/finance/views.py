from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect

from apps.academics.models import StudentProfile, TermSession
from apps.finance.models import StudentFeeStatus
from apps.accounts.permissions import ADMIN_ROLES
from apps.notifications import emails as notifications


@login_required
def toggle_fee_clearance(request, student_id):
    """
    Flip a pupil's paid/unpaid flag for the current term.

    Fees are recorded by hand rather than through an online gateway: an
    administrator marks a pupil settled or outstanding from the student
    directory, and that flag drives the directory and dashboard displays.
    """
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    user = request.user
    if not (user.is_staff or user.role in ADMIN_ROLES):
        return HttpResponseForbidden("Access restricted to school administrators.")

    student = get_object_or_404(StudentProfile, id=student_id)

    current_term = TermSession.objects.filter(is_current=True).first()
    if current_term is None:
        messages.error(request, "No current term is set, so fees cannot be recorded.")
        return redirect('portal:students')

    fee_record, _ = StudentFeeStatus.objects.get_or_create(
        student=student,
        term_session=current_term,
        defaults={'total_billed': 0, 'total_paid': 0},
    )
    fee_record.has_cleared_fees = not fee_record.has_cleared_fees
    fee_record.save()

    # Email the pupil's guardians so they know the fee status changed.
    notifications.send_fee_clearance_update(student, fee_record.has_cleared_fees)

    state = "paid" if fee_record.has_cleared_fees else "unpaid"
    messages.success(request, f"{student.user.get_full_name()} marked as fees {state}.")
    return redirect('portal:students')
