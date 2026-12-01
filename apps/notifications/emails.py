"""Transactional email helpers for CALI Schools.

Each helper renders a plain-text template and hands it to Django's configured
email backend. Sending is best-effort: a mail outage must never break an admin
action, so failures are logged and swallowed instead of being raised into the
request/command cycle.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


def _send(subject, template, context, recipients):
    """Render ``template`` and email it to ``recipients``; return the count sent.

    Returns 0 (without sending) when there are no usable recipients, and logs
    any delivery error rather than raising it.
    """
    recipients = [address for address in (recipients or []) if address]
    if not recipients:
        return 0

    body = render_to_string(template, {
        'site_url': getattr(settings, 'SITE_BASE_URL', ''),
        **context,
    })
    try:
        message = EmailMultiAlternatives(
            subject, body, getattr(settings, 'DEFAULT_FROM_EMAIL', None), recipients
        )
        message.send(fail_silently=False)
    except Exception:
        logger.exception("Failed to send notification %r to %s", subject, recipients)
        return 0
    return len(recipients)


def guardian_email_addresses(student):
    """Return the email addresses of every guardian linked to ``student``."""
    return list(
        student.parents.filter(parent__email__isnull=False)
        .exclude(parent__email='')
        .values_list('parent__email', flat=True)
    )


def send_staff_credentials(staff_user, password, login_url=None):
    """Email a newly onboarded staff member their sign-in credentials."""
    if not staff_user.email:
        return 0
    return _send(
        subject="Your CALI Schools staff account",
        template='emails/staff_credentials.txt',
        context={
            'user': staff_user,
            'password': password,
            'login_url': login_url or getattr(settings, 'SITE_BASE_URL', ''),
        },
        recipients=[staff_user.email],
    )


def send_fee_clearance_update(student, cleared):
    """Notify a pupil's guardians that their fee status was recorded."""
    return _send(
        subject=f"School fees update for {student.user.get_full_name()}",
        template='emails/fee_clearance.txt',
        context={'student': student, 'cleared': cleared},
        recipients=guardian_email_addresses(student),
    )


def send_results_published(student, term_session):
    """Notify a pupil's guardians that a term's results are available."""
    return _send(
        subject=f"Results published for {student.user.get_full_name()}",
        template='emails/results_published.txt',
        context={'student': student, 'term_session': term_session},
        recipients=guardian_email_addresses(student),
    )
