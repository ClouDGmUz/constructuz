"""Seed a starter price list.

With ``BILLING_ENFORCED`` on, a deployment with no plans is a deployment where
nobody can do anything — which is the right way round for a paywall, but it
does mean this is a required step, not an optional one. Run it once after
migrating, then edit the prices in the admin.

Idempotent: it matches on ``code`` and updates, so running it again after
changing a price here rolls that change out without duplicating anything.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.billing.models import Plan
from apps.billing.money import Money, format_minor

#: Prices are written in major units and converted, because that is how they
#: arrive from whoever decides them. UZS amounts are illustrative — change them
#: in the admin, or edit here and re-run.
STARTER_PLANS = [
    {
        "code": "trial",
        "name": "Trial",
        "description": "Two weeks, one crew, no card.",
        "price": "0",
        "seat_price": "0",
        "included_seats": 3,
        "max_seats": 3,
        "period": Plan.Period.MONTHLY,
        "trial_days": 14,
        "is_default": True,
        "sort_order": 0,
    },
    {
        "code": "team",
        "name": "Team",
        "description": "A licence for one team, billed monthly, plus whatever seats it needs.",
        "price": "290000",
        "seat_price": "45000",
        "included_seats": 5,
        "max_seats": None,
        "period": Plan.Period.MONTHLY,
        "trial_days": 0,
        "is_default": False,
        "sort_order": 10,
    },
    {
        "code": "team-yearly",
        "name": "Team (yearly)",
        "description": "The same licence, paid a year at a time — two months off.",
        "price": "2900000",
        "seat_price": "450000",
        "included_seats": 5,
        "max_seats": None,
        "period": Plan.Period.YEARLY,
        "trial_days": 0,
        "is_default": False,
        "sort_order": 20,
    },
]


class Command(BaseCommand):
    help = "Create or update the starter billing plans."

    def add_arguments(self, parser):
        parser.add_argument(
            "--currency",
            default="UZS",
            help="Currency the seeded prices are quoted in (default: UZS).",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        currency = options["currency"].upper()

        # Only one plan may be the default, and the constraint enforcing that
        # would reject the new row before the old one was cleared.
        wants_default = {spec["code"] for spec in STARTER_PLANS if spec["is_default"]}
        Plan.objects.filter(is_default=True).exclude(code__in=wants_default).update(
            is_default=False
        )

        for spec in STARTER_PLANS:
            values = dict(spec)
            values["currency"] = currency
            values["price"] = Money.from_major(spec["price"], currency).amount
            values["seat_price"] = Money.from_major(spec["seat_price"], currency).amount
            code = values.pop("code")

            plan, created = Plan.objects.update_or_create(code=code, defaults=values)
            self.stdout.write(
                f"{'created' if created else 'updated'} {plan.code}: "
                f"{format_minor(plan.price, plan.currency)} "
                f"+ {format_minor(plan.seat_price, plan.currency)}/seat, "
                f"{plan.included_seats} included"
            )

        self.stdout.write(self.style.SUCCESS(f"{len(STARTER_PLANS)} plan(s) in place."))
