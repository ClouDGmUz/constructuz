"""Make stored subscription statuses agree with the clock.

Run from cron, hourly or nightly. Nothing here changes what a team is allowed
to do — :attr:`Subscription.is_usable` already accounts for a period that has
run out, so access is correct even if this never runs. It exists so the admin,
any report and any "your licence expired" notification read true.

Safe to run as often as you like; it is a set of ``UPDATE ... WHERE`` and
touches only rows whose status no longer matches their dates.
"""

from django.core.management.base import BaseCommand

from apps.billing.services import sweep_expired


class Command(BaseCommand):
    help = "Move lapsed subscriptions to past_due / expired / canceled."

    def add_arguments(self, parser):
        parser.add_argument(
            "--quiet-if-empty",
            action="store_true",
            help="Print nothing when there was nothing to do (kinder to cron mail).",
        )

    def handle(self, *args, **options):
        counts = sweep_expired()
        total = sum(counts.values())

        if total == 0 and options["quiet_if_empty"]:
            return

        for name, count in counts.items():
            self.stdout.write(f"{name}: {count}")
        self.stdout.write(self.style.SUCCESS(f"{total} subscription(s) moved."))
