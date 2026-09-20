"""Send the payment reminders that fall today.

Run from cron, once a day. This only decides who to remind and queues the
messages; ``manage.py sms_send`` does the sending, so a slow gateway never
holds this command up. Safe to run as often as you like: a reminder is unique
per instalment and offset, and the queued message carries a matching
idempotency key.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.crm.reminders import run_payment_reminders


class Command(BaseCommand):
    help = "Queue the payment reminders whose offset falls today."

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            help="Remind as if today were this ISO date (default: today).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be queued without sending anything.",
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

        summary = run_payment_reminders(today=today, dry_run=options["dry_run"])

        if options["dry_run"]:
            self.stdout.write(
                self.style.WARNING(f"{summary['queued']} reminder(s) would be queued.")
            )
            return

        if sum(summary.values()) == 0 and options["quiet_if_empty"]:
            return

        self.stdout.write(
            self.style.SUCCESS(
                f"{summary['queued']} queued, {summary['skipped']} skipped, "
                f"{summary['settled']} already settled, {summary['duplicate']} already sent."
            )
        )
