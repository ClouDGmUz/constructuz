"""Print a signed webhook call for the manual gateway.

For testing the endpoint and for whoever confirms bank transfers in production.
Signing by hand is where mistakes happen, so this builds the headers with the
same function the gateway verifies with:

    python manage.py billing_sign INV-202609-00001 --amount 29000000

It prints a ready-to-run curl. Nothing is sent from here — the command has no
side effects and does not need the API to be up.
"""

import json
import time
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.billing.gateways.manual import sign
from apps.billing.models import Invoice


class Command(BaseCommand):
    help = "Build a signed manual-gateway webhook request for an invoice."

    def add_arguments(self, parser):
        parser.add_argument("invoice", help="Invoice number, e.g. INV-202609-00001.")
        parser.add_argument(
            "--type",
            default="payment.succeeded",
            help="Event type (default: payment.succeeded).",
        )
        parser.add_argument(
            "--amount",
            type=int,
            default=None,
            help="Minor units settled. Defaults to the invoice total.",
        )
        parser.add_argument("--external-id", default="", help="The payer's reference.")
        parser.add_argument(
            "--url",
            default="http://localhost:8000/api/v1/billing/webhooks/manual/",
            help="Where the curl should post.",
        )

    def handle(self, *args, **options):
        secret = settings.BILLING_WEBHOOK_SECRET
        if not secret:
            raise CommandError(
                "BILLING_WEBHOOK_SECRET is not set. Generate one:\n"
                '  python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )

        invoice = Invoice.objects.filter(number=options["invoice"]).first()
        if invoice is None:
            raise CommandError(f"No invoice numbered {options['invoice']}.")

        payload = {
            "event_id": f"manual-{uuid.uuid4()}",
            "type": options["type"],
            "invoice": invoice.number,
            "external_id": options["external_id"] or f"manual-{invoice.number}",
            "amount": options["amount"] if options["amount"] is not None else invoice.total,
            "currency": invoice.currency,
        }

        body = json.dumps(payload, separators=(",", ":")).encode()
        timestamp = int(time.time())
        signature = sign(body, timestamp, secret)

        self.stdout.write(
            "curl -X POST {url} \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -H 'X-Billing-Timestamp: {ts}' \\\n"
            "  -H 'X-Billing-Signature: {sig}' \\\n"
            "  -d '{body}'".format(
                url=options["url"],
                ts=timestamp,
                sig=signature,
                body=body.decode(),
            )
        )
        self.stderr.write(
            self.style.WARNING(
                "The signature covers the exact bytes above — re-formatting the "
                "body will invalidate it, and it expires in "
                f"{settings.BILLING_WEBHOOK_TOLERANCE}s."
            )
        )
