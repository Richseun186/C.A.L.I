import json
import hmac
import hashlib
from decimal import Decimal

import requests
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.shortcuts import redirect
from django.contrib import messages

from apps.finance.models import StudentFeeStatus, PaymentTransaction

PAYSTACK_VERIFY_URL = 'https://api.paystack.co/transaction/verify/'


@transaction.atomic
def _record_successful_payment(reference, amount_naira, student_id, term_session_id):
    """
    Credit a verified Paystack payment to the student's fee record exactly once.

    PaymentTransaction.reference is unique, so a retried webhook or a browser
    callback arriving after the webhook is recognised as a duplicate and
    ignored instead of crediting the fee record a second time.
    Returns True when newly recorded, False when it was a duplicate delivery.

    Wrapped in a transaction so that if the fee record cannot be credited the
    transaction row is rolled back too — otherwise the payment would be marked
    received, block every retry as a duplicate, and never reach the fee record.
    """
    transaction, created = PaymentTransaction.objects.get_or_create(
        reference=reference,
        defaults={
            'student_id': student_id,
            'term_session_id': term_session_id,
            'amount': amount_naira,
            'channel': 'PAYSTACK',
            'is_successful': True,
        },
    )
    if not created:
        return False

    fee_record = StudentFeeStatus.objects.get(
        student_id=student_id, term_session_id=term_session_id
    )
    fee_record.total_paid += amount_naira
    fee_record.save()
    return True


@csrf_exempt
def paystack_webhook(request):
    """
    Receives and validates Paystack IPN webhooks.
    Automatically clears fees and unlocks result viewing.
    """
    if request.method != 'POST':
        return HttpResponse(status=405)

    signature = request.headers.get('x-paystack-signature')
    secret_key = getattr(settings, 'PAYSTACK_SECRET_KEY', '').encode('utf-8')

    if not secret_key:
        return HttpResponse(status=500)

    computed = hmac.new(secret_key, request.body, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(computed, signature or ''):
        return HttpResponse(status=400)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return HttpResponse(status=400)

    if payload.get('event') == 'charge.success':
        data = payload.get('data', {})
        reference = data.get('reference')
        amount_naira = Decimal(str(data.get('amount', 0))) / 100
        metadata = data.get('metadata', {}) or {}
        student_id = metadata.get('student_id')
        term_session_id = metadata.get('term_session_id')

        if reference and student_id and term_session_id:
            try:
                _record_successful_payment(reference, amount_naira, student_id, term_session_id)
            except Exception:
                return HttpResponse(status=500)

    return HttpResponse(status=200)


def verify_payment_callback(request):
    """
    Handles the browser return after a Paystack popup payment.

    The reference is confirmed against Paystack's verify API before any fee
    record is credited, so a fabricated or reused reference cannot unlock a
    result on its own.
    """
    reference = request.GET.get('reference')
    if not reference:
        messages.error(request, "Missing payment reference.")
        return redirect('portal:dashboard')

    secret_key = getattr(settings, 'PAYSTACK_SECRET_KEY', '')
    if not secret_key:
        messages.error(request, "Payment verification is not configured.")
        return redirect('portal:dashboard')

    try:
        response = requests.get(
            f"{PAYSTACK_VERIFY_URL}{reference}",
            headers={'Authorization': f'Bearer {secret_key}'},
            timeout=10,
        )
        payload = response.json()
    except (requests.RequestException, ValueError):
        messages.error(request, "We couldn't reach Paystack to verify this payment. Please try again.")
        return redirect('portal:dashboard')

    data = payload.get('data') or {}
    if not payload.get('status') or data.get('status') != 'success':
        messages.error(request, "That payment could not be verified as successful.")
        return redirect('portal:dashboard')

    metadata = data.get('metadata') or {}
    student_id = metadata.get('student_id')
    term_session_id = metadata.get('term_session_id')

    if not (student_id and term_session_id):
        messages.error(request, "Payment verified, but the linked student record is missing.")
        return redirect('portal:dashboard')

    amount_naira = Decimal(str(data.get('amount', 0))) / 100

    try:
        newly_recorded = _record_successful_payment(reference, amount_naira, student_id, term_session_id)
    except Exception:
        messages.error(request, "Payment verified, but the fee record could not be updated. Please contact the bursary.")
        return redirect('portal:dashboard')

    if newly_recorded:
        messages.success(request, f"Payment verified (Ref: {reference}). Terminal result unlocked.")
    else:
        messages.info(request, f"Payment (Ref: {reference}) was already recorded.")
    return redirect('portal:dashboard')
