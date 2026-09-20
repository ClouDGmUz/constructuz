"""Seed the default payment-reminder templates.

Run once after migrating. A missing template is not fatal — the reminder worker
records a skip and tries again — but seeding gives the feature sensible Uzbek
copy out of the box. Existing templates are left alone, so this is safe to run
again after editing them in the admin.

The codes come from ``settings.CRM_REMINDER_TEMPLATES``, so an override in the
environment is honoured.
"""

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.sms.models import SmsTemplate

BODIES = {
    "before": {
        "name": "To'lov eslatmasi",
        "body": (
            "Assalomu alaykum, {{ client_name }}! {{ due_date }} sanasida "
            "{{ amount }} to'lov muddati keladi. Yana {{ days_left }} kun qoldi."
        ),
        "variables": ["client_name", "amount", "due_date", "days_left"],
    },
    "due": {
        "name": "To'lov kuni",
        "body": (
            "Assalomu alaykum, {{ client_name }}! Bugun {{ due_date }} sanasida "
            "{{ amount }} to'lov muddati. Iltimos, to'lovni amalga oshiring."
        ),
        "variables": ["client_name", "amount", "due_date"],
    },
    "overdue": {
        "name": "Muddati o'tgan to'lov",
        "body": (
            "Assalomu alaykum, {{ client_name }}! {{ due_date }} sanasidagi "
            "{{ amount }} to'lov muddati {{ days_overdue }} kun oldin o'tdi. "
            "Iltimos, tezroq to'lang."
        ),
        "variables": ["client_name", "amount", "due_date", "days_overdue"],
    },
}


class Command(BaseCommand):
    help = "Create the default payment-reminder SMS templates if they are missing."

    def handle(self, *args, **options):
        created = 0
        for slot, spec in BODIES.items():
            code = settings.CRM_REMINDER_TEMPLATES[slot]
            _, was_created = SmsTemplate.objects.get_or_create(
                code=code,
                defaults={
                    "name": spec["name"],
                    "body": spec["body"],
                    "variables": spec["variables"],
                    "is_active": True,
                },
            )
            if was_created:
                created += 1
                self.stdout.write(f"created {code}")
            else:
                self.stdout.write(f"{code} already exists, left alone")

        self.stdout.write(self.style.SUCCESS(f"{created} template(s) created."))
