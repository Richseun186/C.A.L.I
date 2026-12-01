"""Publish a term's results and notify guardians that report cards are ready.

Run after a term's score sheets have been approved, e.g.:

    python manage.py publish_results 3
    python manage.py publish_results 3 --arm 12 --no-email

Marking ``TermResultSummary.is_published`` and emailing guardians are kept in
one idempotent step so re-running the command only re-sends notifications,
never creates duplicates.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.academics.models import TermSession
from apps.results.models import TermResultSummary
from apps.notifications import emails as notifications


class Command(BaseCommand):
    help = "Publish a term's results and email the guardians of each pupil."

    def add_arguments(self, parser):
        parser.add_argument('term_session_id', type=int, help="TermSession id to publish.")
        parser.add_argument('--arm', type=int, help="Limit to a single ClassArm id.")
        parser.add_argument(
            '--no-email', action='store_true',
            help="Mark the results published without emailing guardians.",
        )

    def handle(self, *args, **options):
        try:
            term_session = TermSession.objects.get(id=options['term_session_id'])
        except TermSession.DoesNotExist:
            raise CommandError(f"No TermSession with id {options['term_session_id']}.")

        summaries = TermResultSummary.objects.filter(
            term_session=term_session
        ).select_related('student__user')
        if options['arm']:
            summaries = summaries.filter(student__current_arm_id=options['arm'])

        published = 0
        emailed = 0
        for summary in summaries:
            if not summary.is_published:
                summary.is_published = True
                summary.save(update_fields=['is_published'])
            published += 1
            if not options['no_email']:
                emailed += notifications.send_results_published(summary.student, term_session)

        if options['no_email']:
            self.stdout.write(self.style.SUCCESS(
                f"Published results for {published} pupil(s) in {term_session}."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f"Published results for {published} pupil(s) in {term_session}; "
                f"queued {emailed} guardian email(s)."
            ))
