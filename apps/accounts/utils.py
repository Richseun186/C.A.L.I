"""Helpers for auto-generating staff IDs, admission numbers, and login secrets.

Used by the CALI Admin Console when an administrator adds a teacher or enrolls a
student, so no identifier or password ever has to be typed by hand.
"""
import secrets
import string

from django.utils import timezone

# Excludes easily-confused characters (0/O, 1/I/L) so generated passwords can be
# read aloud or copied from screen without ambiguity.
STAFF_PASSWORD_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
STAFF_PASSWORD_LENGTH = 8


def _next_sequence(values, prefix):
    """Return the next 3-digit sequence given existing zero-padded identifiers."""
    last = values.first()
    if last:
        try:
            return int(last.rsplit("/", 1)[-1]) + 1
        except (ValueError, IndexError):
            pass
    return 1


def generate_staff_id(prefix="STF", year=None):
    """Return the next unique staff username, e.g. ``CALI/STF/2026/001``."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    year = year or timezone.now().year
    id_prefix = f"CALI/{prefix}/{year}/"
    existing = (
        User.objects.filter(username__startswith=id_prefix)
        .order_by("-username")
        .values_list("username", flat=True)
    )
    sequence = _next_sequence(existing, id_prefix)
    return f"{id_prefix}{sequence:03d}"


def generate_admission_number(year=None):
    """Return the next unique admission number, e.g. ``CALI/2026/001``."""
    from apps.academics.models import StudentProfile

    year = year or timezone.now().year
    prefix = f"CALI/{year}/"
    existing = (
        StudentProfile.objects.filter(admission_number__startswith=prefix)
        .order_by("-admission_number")
        .values_list("admission_number", flat=True)
    )
    sequence = _next_sequence(existing, prefix)
    return f"{prefix}{sequence:03d}"


def generate_access_pin(length=6):
    """Return a numeric one-time PIN used for student portal access."""
    return "".join(secrets.choice(string.digits) for _ in range(length))


def generate_staff_password():
    """Return a random, readable password for a newly created staff account."""
    return "".join(
        secrets.choice(STAFF_PASSWORD_ALPHABET) for _ in range(STAFF_PASSWORD_LENGTH)
    )
