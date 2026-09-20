"""Drain the SMS outbox.

Run from cron, every minute or few. Nothing is lost when this does not run: the
messages sit queued, and running it twice is safe because each row is claimed
under a lock and only sent once. Several copies can run at the same time, which
is the point — ``skip_locked`` hands each worker a different slice of the queue.
"""

import time

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.sms.models import SmsMessage
from apps.sms.services import send_due


class Command(BaseCommand):
    help = "Send every queued SMS that is due."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=200, help="Most messages per pass.")
        parser.add_argument(
            "--provider", default="", help="Only drain one provider (default: all)."
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Report what is due without sending."
        )
        parser.add_argument(
            "--watch", action="store_true", help="Keep running instead of exiting after one pass."
        )
        parser.add_argument(
            "--interval", type=float, default=5.0, help="Seconds between passes when watching."
        )
        parser.add_argument(
            "--quiet-if-empty",
            action="store_true",
            help="Print nothing when there was nothing to do (kinder to cron mail).",
        )

    def handle(self, *args, **options):
        if options["dry_run"]:
            due = SmsMessage.objects.filter(
                status=SmsMessage.Status.QUEUED, next_attempt_at__lte=timezone.now()
            )
            if options["provider"]:
                due = due.filter(provider=options["provider"])
            self.stdout.write(f"{due.count()} message(s) due.")
            return

        if options["watch"]:
            self.stdout.write("Watching the SMS outbox. Press Ctrl-C to stop.")
            try:
                while True:
                    self._pass(options)
                    time.sleep(options["interval"])
            except KeyboardInterrupt:
                self.stdout.write("Stopped.")
            return

        self._pass(options)

    def _pass(self, options):
        attempted = send_due(limit=options["limit"], provider_code=options["provider"])
        if not attempted and options["quiet_if_empty"]:
            return
        sent = sum(1 for message in attempted if message.status == SmsMessage.Status.SENT)
        self.stdout.write(self.style.SUCCESS(f"{sent}/{len(attempted)} message(s) sent."))
