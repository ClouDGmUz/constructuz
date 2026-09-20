"""Drain the Telegram outbox.

Run from cron, every minute or few. Safe to run repeatedly and concurrently: a
message is claimed under a lock and sent once. Nothing is lost when it does not
run — the rows sit queued.
"""

import time

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.telegram.models import TelegramMessage
from apps.telegram.outbox import send_due


class Command(BaseCommand):
    help = "Send every queued Telegram message that is due."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=200, help="Most messages per pass.")
        parser.add_argument("--watch", action="store_true", help="Keep running.")
        parser.add_argument(
            "--interval", type=float, default=5.0, help="Seconds between passes when watching."
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Report what is due without sending."
        )
        parser.add_argument(
            "--quiet-if-empty",
            action="store_true",
            help="Print nothing when there was nothing to do (kinder to cron mail).",
        )

    def handle(self, *args, **options):
        if options["dry_run"]:
            due = TelegramMessage.objects.filter(
                status=TelegramMessage.Status.QUEUED, next_attempt_at__lte=timezone.now()
            )
            self.stdout.write(f"{due.count()} message(s) due.")
            return

        if options["watch"]:
            self.stdout.write("Watching the Telegram outbox. Press Ctrl-C to stop.")
            try:
                while True:
                    self._pass(options)
                    time.sleep(options["interval"])
            except KeyboardInterrupt:
                self.stdout.write("Stopped.")
            return

        self._pass(options)

    def _pass(self, options):
        attempted = send_due(limit=options["limit"])
        if not attempted and options["quiet_if_empty"]:
            return
        sent = sum(1 for message in attempted if message.status == TelegramMessage.Status.SENT)
        self.stdout.write(self.style.SUCCESS(f"{sent}/{len(attempted)} message(s) sent."))
