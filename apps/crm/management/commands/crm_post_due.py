"""Post scheduled instalments that have come due.

Run from cron, nightly. Nothing here decides what a client owes in the sense
that matters — an unposted instalment is a plan, and the balance is the ledger
— so a night this does not run leaves the books correct, just short of the
charges that were meant to be raised that day. Running it twice is safe: an
instalment carries at most one posted entry, and the second attempt is skipped.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.crm.ledger import post_due_installments


class Command(BaseCommand):
    help = "Post every scheduled instalment that is due and not yet on the ledger."

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            help="Post everything due on or before this ISO date (default: today).",
        )
        parser.add_argument(
            "--quiet-if-empty",
            action="store_true",
            help="Print nothing when there was nothing to do (kinder to cron mail).",
        )

    def handle(self, *args, **options):
        today = options.get("date")
        if today:
            today = timezone.datetime.fromisoformat(today).date()

        entries = post_due_installments(today=today)

        if not entries and options["quiet_if_empty"]:
            return

        for entry in entries:
            self.stdout.write(f"{entry.occurred_on}  {entry.client}  {entry.display_amount}")
        self.stdout.write(self.style.SUCCESS(f"{len(entries)} instalment(s) posted."))
