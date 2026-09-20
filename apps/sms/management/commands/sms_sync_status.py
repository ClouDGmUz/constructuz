"""Refresh delivery status and cost for recently sent messages.

Eskiz accepts a send with ``waiting`` and only later knows whether the message
was delivered, how many parts it took, and what it cost. The delivery callback
covers the first of those when it is configured; this command is the belt to
that braces — it asks the provider directly, so a report is complete even when
no callback was ever pointed at us.

Run from cron every few minutes. Safe to run as often as you like: it only ever
writes what the provider reports, and a message already delivered is skipped.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.sms.models import SmsMessage
from apps.sms.providers.base import SmsError
from apps.sms.services import provider_for_message


class Command(BaseCommand):
    help = "Poll the gateway for delivery status and cost of recently sent SMS."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=500, help="Most messages per pass.")
        parser.add_argument("--days", type=int, default=3, help="How far back to look.")
        parser.add_argument(
            "--quiet-if-empty",
            action="store_true",
            help="Print nothing when there was nothing to do (kinder to cron mail).",
        )

    def handle(self, *args, **options):
        since = timezone.now() - timedelta(days=options["days"])
        pending = list(
            SmsMessage.objects.filter(
                sent_at__gte=since,
                delivered_at__isnull=True,
                provider_message_id__gt="",
            )
            .exclude(status=SmsMessage.Status.FAILED)
            .select_related("provider_config", "team")
            .order_by("sent_at")[: options["limit"]]
        )

        if not pending:
            if not options["quiet_if_empty"]:
                self.stdout.write("Nothing to sync.")
            return

        updated = 0
        for message in pending:
            try:
                provider = provider_for_message(message)
                result = provider.status_detail(message.provider_message_id)
            except SmsError as exc:
                # A single unreadable message must not stop the pass.
                self.stderr.write(f"{message.pk}: {exc}")
                continue
            if not result.status and result.parts is None and result.cost is None:
                continue
            message.mark_synced(result)
            updated += 1

        self.stdout.write(self.style.SUCCESS(f"{updated}/{len(pending)} message(s) updated."))
