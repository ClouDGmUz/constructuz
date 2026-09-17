import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from apps.billing.admin import InvoiceAdmin
from apps.billing.models import Invoice, Payment, Plan, Subscription
from apps.billing.services import subscribe
from apps.teams.services import create_team

pytestmark = pytest.mark.django_db


def _request(user):
    request = RequestFactory().post("/admin/billing/invoice/")
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def test_admin_mark_paid_grants_the_entitlement(user):
    plan = Plan.objects.create(
        code="team", name="Team", price=29_000_000, seat_price=4_500_000, included_seats=5
    )
    team = create_team(name="Crew", created_by=user)
    invoice = subscribe(team=team, plan=plan, seats=7, actor=user)

    admin = InvoiceAdmin(Invoice, AdminSite())
    admin.action_mark_paid(_request(user), Invoice.objects.filter(pk=invoice.pk))

    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.PAID
    subscription = Subscription.objects.get(team=team)
    assert subscription.status == Subscription.Status.ACTIVE
    assert subscription.seats == 7

    payment = Payment.objects.get()
    # Recorded as hand-settled, so it is never mistaken for a gateway confirmation.
    assert payment.external_id.startswith("admin:")


def test_admin_mark_paid_is_idempotent(user):
    plan = Plan.objects.create(code="team", name="Team", price=100, included_seats=5)
    team = create_team(name="Crew", created_by=user)
    invoice = subscribe(team=team, plan=plan, seats=6, actor=user)

    admin = InvoiceAdmin(Invoice, AdminSite())
    for _ in range(3):
        admin.action_mark_paid(_request(user), Invoice.objects.filter(pk=invoice.pk))

    assert Subscription.objects.get(team=team).seats == 6
