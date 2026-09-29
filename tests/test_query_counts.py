"""Query counts that must not grow with the number of rows.

Every test here asks one question of a list endpoint: **does it cost more
queries to return ten rows than to return one?** If it does, it is an N+1, and
an N+1 is invisible on a laptop with three clients and fatal on a tenant with
three thousand.

The assertion is deliberately *not* a hard number. ``assertNumQueries(7)``
breaks every time somebody adds a legitimate query and teaches the next person
to bump the constant without reading why it moved — which is exactly how a real
regression gets waved through. Comparing a small page against a larger one
instead pins the only property that actually matters, and stays true through
any honest refactor.

When one of these fails, the fix is nearly always a ``select_related`` for a
forward FK, a ``prefetch_related`` for a reverse one, or an annotation in place
of a per-row property.
"""

from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.billing.models import Invoice, InvoiceLine, Plan
from apps.billing.money import Money
from apps.billing.services import mark_invoice_paid, subscribe
from apps.cashbox.services import (
    create_cashbox,
    create_reason,
    record_expense,
    record_income,
)
from apps.crm.ledger import add_installment, create_schedule, record_payment
from apps.crm.models import LedgerEntryKind
from apps.crm.services import add_contact, add_note, create_client
from apps.estate import services as estate
from apps.products.services import create_product
from apps.sms.models import SmsMessage
from apps.suppliers.ledger import record_entry as record_supplier_entry
from apps.suppliers.services import create_supplier
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team
from apps.warehouse.services import create_warehouse
from apps.warehouse.stock import adjust as stock_adjust
from apps.warehouse.stock import transfer as stock_transfer
from apps.warehouse.stock import write_off as stock_write_off

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"

UZS_1M = 100_000_000


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone=LEADER_PHONE, first_name="Lead")


@pytest.fixture
def staff(db):
    return User.objects.create_user(phone="+998900000001", is_staff=True)


@pytest.fixture
def team(leader):
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone=MEMBER_PHONE, role=Role.MEMBER, actor=leader)
    return team


@pytest.fixture
def plan(db) -> Plan:
    return Plan.objects.create(
        code="team",
        name="Team",
        currency="UZS",
        price=Money.from_major("290000", "UZS").amount,
        seat_price=Money.from_major("45000", "UZS").amount,
        included_seats=5,
        period=Plan.Period.MONTHLY,
    )


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def count_queries(client, url, params=None) -> int:
    """Queries one GET costs. Asserts it actually answered first.

    A 404 or a 403 is cheap and constant, and would sail through every
    comparison below while proving nothing at all.
    """
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url, params or {})
    assert response.status_code == 200, f"{url} answered {response.status_code}"
    return len(captured)


def assert_flat(client, url, seed, *, params=None, first=1, then=8):
    """Seed ``first`` rows, measure, seed up to ``then``, measure again.

    The two counts must match. ``seed(n)`` creates n more rows and is called
    twice, so it has to be additive rather than absolute.
    """
    seed(first)
    small = count_queries(client, url, params)

    seed(then - first)
    large = count_queries(client, url, params)

    assert small == large, (
        f"{url} costs {small} queries for {first} row(s) and {large} for {then}. "
        "Something in the serializer or the view is querying per row."
    )


# --- clients ----------------------------------------------------------------


def test_the_client_list_does_not_query_per_client(api_client, team, leader):
    """The heaviest list in the product, and the one that grows fastest."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            client_obj = create_client(team=team, actor=leader, name=f"Mijoz {index}")
            # Contacts and notes are both reverse relations the row renders.
            add_contact(client=client_obj, name=f"Aloqa {index}", phone="")
            add_note(client=client_obj, author=leader, body="Qo'ng'iroq qilindi", kind="call")

    assert_flat(
        auth(api_client, leader),
        reverse("crm:client-list", kwargs={"team_pk": team.pk}),
        seed,
    )


def test_a_client_ledger_does_not_query_per_entry(api_client, team, leader):
    """`is_banked` walks each entry's cashbox rows; without the prefetch that is an N+1."""
    client_obj = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    box = create_cashbox(team=team, actor=leader, name="Main cash")

    def seed(n):
        for _ in range(n):
            # Half of them banked, so the reverse relation is populated on some
            # rows and empty on others — the shape that hides a lazy load.
            entry = record_payment(client=client_obj, amount=UZS_1M, currency="UZS", actor=leader)
            record_payment(
                client=client_obj,
                amount=UZS_1M,
                currency="UZS",
                actor=leader,
                cashbox=box,
            )
            assert entry.kind == LedgerEntryKind.PAYMENT

    assert_flat(
        auth(api_client, leader),
        reverse("crm:ledger-list", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk}),
        seed,
        first=1,
        then=5,
    )


# --- the cashbox ------------------------------------------------------------


def test_the_cashbox_list_does_not_query_per_box(api_client, team, leader):
    """Each row carries a balance; annotated, not counted per box."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            box = create_cashbox(team=team, actor=leader, name=f"Kassa {index}")
            record_income(cashbox=box, amount=UZS_1M, reason="other")
            record_expense(cashbox=box, amount=UZS_1M // 2, reason="fuel")

    assert_flat(
        auth(api_client, leader),
        reverse("cashbox:cashbox-list", kwargs={"team_pk": team.pk}),
        seed,
    )


def test_cashbox_entries_do_not_query_per_movement(api_client, team, leader):
    box = create_cashbox(team=team, actor=leader, name="Main cash")

    def seed(n):
        for _ in range(n):
            record_expense(cashbox=box, amount=UZS_1M, reason="materials")

    assert_flat(
        auth(api_client, leader),
        reverse("cashbox:entry-list", kwargs={"team_pk": team.pk, "cashbox_pk": box.pk}),
        seed,
    )


def test_the_reasons_catalogue_does_not_query_per_reason(api_client, team, leader):
    """A picker is built from one list, however long a team's list grows."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            create_reason(team=team, name=f"Reason {next(counter)}", direction="out")

    assert_flat(
        auth(api_client, leader),
        reverse("cashbox:reasons", kwargs={"team_pk": team.pk}),
        seed,
    )


def test_the_supplier_list_does_not_query_per_supplier(api_client, team, leader):
    """Each row names who added it, which is one join, not one query a row."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            create_supplier(team=team, actor=leader, name=f"Supplier {next(counter)}")

    assert_flat(
        auth(api_client, leader),
        reverse("suppliers:supplier-list", kwargs={"team_pk": team.pk}),
        seed,
    )


def test_a_suppliers_book_does_not_query_per_entry(api_client, team, leader):
    """Each row names its author, its reversal and the box it left, all joined."""
    supplier = create_supplier(team=team, actor=leader, name="Qum karyeri")
    box = create_cashbox(team=team, actor=leader, name="Drawer")
    record_income(cashbox=box, amount=10**12, reason="sales", actor=leader)

    def seed(n):
        for _ in range(n):
            record_supplier_entry(
                supplier=supplier,
                kind="payment",
                amount=1000,
                currency="UZS",
                cashbox=box,
                cashbox_reason="materials",
                actor=leader,
            )

    assert_flat(
        auth(api_client, leader),
        reverse("suppliers:entry-list", kwargs={"team_pk": team.pk, "supplier_pk": supplier.pk}),
        seed,
    )


def test_a_suppliers_invoice_lines_are_not_queried_per_entry(api_client, team, leader):
    """Each invoice lists its goods and where they went, prefetched with the page."""
    supplier = create_supplier(team=team, actor=leader, name="Qurilish Mollari")
    yard = create_warehouse(team=team, actor=leader, name="Main yard")
    cement = create_product(team=team, actor=leader, name="Cement M400", unit="piece", price=0)

    def seed(n):
        for _ in range(n):
            record_supplier_entry(
                supplier=supplier,
                kind="purchase",
                currency="UZS",
                warehouse=yard,
                lines=[{"product": cement, "quantity": 2, "unit_price": 1000}],
                actor=leader,
            )

    assert_flat(
        auth(api_client, leader),
        reverse("suppliers:entry-list", kwargs={"team_pk": team.pk, "supplier_pk": supplier.pk}),
        seed,
    )


def test_the_stock_book_does_not_query_per_movement(api_client, team, leader):
    """Each row names its warehouse, product, supplier and transfer partner, all joined."""
    supplier = create_supplier(team=team, actor=leader, name="Qurilish Mollari")
    yard = create_warehouse(team=team, actor=leader, name="Main yard")
    site = create_warehouse(team=team, actor=leader, name="Site")
    cement = create_product(team=team, actor=leader, name="Cement M400", unit="piece", price=0)

    def seed(n):
        for _ in range(n):
            record_supplier_entry(
                supplier=supplier,
                kind="purchase",
                currency="UZS",
                warehouse=yard,
                lines=[{"product": cement, "quantity": 2, "unit_price": 1000}],
                actor=leader,
            )
            stock_transfer(source=yard, destination=site, product=cement, quantity=1)

    assert_flat(
        auth(api_client, leader),
        reverse("warehouse:movement-list", kwargs={"team_pk": team.pk}),
        seed,
    )


def test_the_team_stock_does_not_query_per_product(api_client, team, leader):
    """Counts are one grouped query, whatever the number of products and places."""
    yard = create_warehouse(team=team, actor=leader, name="Main yard")
    site = create_warehouse(team=team, actor=leader, name="Site")
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            product = create_product(
                team=team, actor=leader, name=f"Material {next(counter)}", unit="kg", price=0
            )
            stock_adjust(warehouse=yard, product=product, counted=5)
            stock_adjust(warehouse=site, product=product, counted=3)

    assert_flat(
        auth(api_client, leader),
        reverse("warehouse:team-stock", kwargs={"team_pk": team.pk}),
        seed,
    )


def test_the_cash_summary_does_not_query_per_box(api_client, team, leader):
    """One team, many boxes, one page — `cashbox_positions` annotates."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            box = create_cashbox(team=team, actor=leader, name=f"Kassa {index}")
            record_income(cashbox=box, amount=UZS_1M, reason="other")

    assert_flat(
        auth(api_client, leader),
        reverse("cashbox:summary", kwargs={"team_pk": team.pk}),
        seed,
    )


# --- the dashboard ----------------------------------------------------------


def test_my_clients_does_not_query_per_client(api_client, team, leader):
    """Cross-team, so each row has to name its team without fetching it again."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            create_client(team=team, actor=leader, name=f"Mijoz {next(counter)}")

    assert_flat(auth(api_client, leader), reverse("my-clients"), seed)


# --- billing ----------------------------------------------------------------


def test_the_invoice_list_does_not_query_per_invoice(api_client, team, leader, plan):
    """Every invoice renders its lines and its payments."""
    subscription = subscribe(team=team, plan=plan, actor=leader).subscription
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            invoice = Invoice.objects.create(
                subscription=subscription,
                plan=plan,
                number=f"INV-Q-{index:05d}",
                kind=Invoice.Kind.RENEWAL,
                currency="UZS",
                total=plan.price,
            )
            InvoiceLine.objects.create(
                invoice=invoice,
                kind=InvoiceLine.Kind.LICENCE,
                description="Licence",
                quantity=1,
                unit_amount=plan.price,
                amount=plan.price,
            )
            mark_invoice_paid(invoice=invoice, gateway="manual", external_id="")

    assert_flat(
        auth(api_client, leader),
        reverse("billing:invoice-list", kwargs={"team_pk": team.pk}),
        seed,
        first=1,
        then=4,
    )


# --- SMS --------------------------------------------------------------------


def test_the_sms_log_does_not_query_per_message(api_client, team, leader):
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            SmsMessage.objects.create(
                team=team,
                to_phone="+998901234567",
                body=f"Xabar {next(counter)}",
                status=SmsMessage.Status.SENT,
            )

    assert_flat(
        auth(api_client, leader),
        reverse("sms-team:message-list", kwargs={"team_pk": team.pk}),
        seed,
    )


# --- the operator console ---------------------------------------------------


def test_the_ops_subscription_list_does_not_query_per_tenant(api_client, staff, plan):
    """Reads across every tenant, so an N+1 here scales with the whole book."""
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            owner = User.objects.create_user(phone=f"+9989011{index:05d}")
            other = create_team(name=f"Jamoa {index}", created_by=owner)
            invoice = subscribe(team=other, plan=plan, actor=owner)
            mark_invoice_paid(invoice=invoice, gateway="manual", external_id="")

    assert_flat(auth(api_client, staff), reverse("ops:subscription-list"), seed, first=1, then=5)


def test_the_ops_invoice_list_does_not_query_per_invoice(api_client, staff, plan):
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            owner = User.objects.create_user(phone=f"+9989022{index:05d}")
            other = create_team(name=f"Jamoa {index}", created_by=owner)
            subscribe(team=other, plan=plan, actor=owner)

    assert_flat(auth(api_client, staff), reverse("ops:invoice-list"), seed, first=1, then=5)


# --- the calendar -----------------------------------------------------------


def test_the_calendar_does_not_query_per_instalment(api_client, team, leader):
    """Every due date in a window, across every team the caller is on."""
    from apps.crm.ledger import add_installment, create_schedule

    client_obj = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    schedule = create_schedule(
        client=client_obj,
        actor=leader,
        title="Villa",
        starts_on=date.today(),
        ends_on=date.today() + timedelta(days=300),
    )
    counter = iter(range(1, 1000))

    def seed(n):
        for _ in range(n):
            add_installment(
                schedule=schedule,
                due_on=date.today() + timedelta(days=next(counter)),
                amount=UZS_1M,
            )

    assert_flat(
        auth(api_client, leader),
        reverse("my-calendar"),
        seed,
        params={"days": "400"},
    )


def test_a_client_balance_does_not_query_per_schedule(api_client, team, leader):
    """A long contract collects a schedule per phase; the balance must not slow with each."""
    client_obj = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            index = next(counter)
            start = date(2026, 1, 1) + timedelta(days=40 * index)
            schedule = create_schedule(
                client=client_obj, actor=leader, starts_on=start, ends_on=start
            )
            installment = add_installment(schedule=schedule, due_on=start, amount=UZS_1M)
            # Part-paid, so every schedule has allocations to find.
            record_payment(
                client=client_obj,
                amount=UZS_1M // 2,
                currency="UZS",
                installment=installment,
                actor=leader,
            )

    assert_flat(
        auth(api_client, leader),
        reverse("crm:client-balance", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk}),
        seed,
        first=1,
        then=5,
    )


# --- estate -----------------------------------------------------------------


def _block(team, leader):
    site = estate.create_site(team=team, actor=leader, name="Sector 1")
    building = estate.create_building(
        team=team, actor=leader, site=site, name="Block A", floors=50, price_per_m2=UZS_1M
    )
    layout = estate.create_layout(team=team, name="2 rooms", area="65")
    return building, layout


def _flats(building, layout):
    """``seed(n)``: add n more floors of two flats each, and sell one flat a floor."""
    buyer = create_client(team=building.team, actor=None, name="Buyer")
    floors = iter(range(1, 51))

    def seed(n):
        for _ in range(n):
            floor = next(floors)
            flats = estate.generate_units(
                building=building,
                floor_from=floor,
                floor_to=floor,
                layouts=[layout, layout],
                numbering="by_floor",
            )
            estate.sell_unit(unit=flats[0], client=buyer)
            estate.reserve_unit(unit=flats[1], client=buyer, reserved_until=date.today())

    return seed


def test_the_unit_list_does_not_query_per_home(api_client, team, leader):
    """Status and price are annotations, not a query per row."""
    building, layout = _block(team, leader)
    assert_flat(
        auth(api_client, leader),
        reverse("estate:unit-list", kwargs={"team_pk": team.pk}),
        _flats(building, layout),
    )


def test_the_chessboard_does_not_query_per_home(api_client, team, leader):
    building, layout = _block(team, leader)
    assert_flat(
        auth(api_client, leader),
        reverse("estate:building-chessboard", kwargs={"team_pk": team.pk, "pk": building.pk}),
        _flats(building, layout),
    )


def test_the_building_summary_does_not_query_per_sale(api_client, team, leader):
    building, layout = _block(team, leader)
    assert_flat(
        auth(api_client, leader),
        reverse("estate:building-summary", kwargs={"team_pk": team.pk, "pk": building.pk}),
        _flats(building, layout),
    )


def test_the_sales_list_does_not_query_per_contract(api_client, team, leader):
    building, layout = _block(team, leader)
    assert_flat(
        auth(api_client, leader),
        reverse("estate:sale-list", kwargs={"team_pk": team.pk}),
        _flats(building, layout),
    )


def test_the_material_plan_does_not_query_per_product(api_client, team, leader):
    building, layout = _block(team, leader)
    estate.generate_units(building=building, floor_from=1, floor_to=3, layouts=[layout])
    yard = create_warehouse(team=team, actor=leader, name="Main yard")
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            product = create_product(
                team=team, actor=leader, name=f"Material {next(counter)}", unit="kg", price=100
            )
            estate.set_norm(product=product, quantity="5", layout=layout)
            estate.set_norm(product=product, quantity="7", building=building)
            stock_adjust(warehouse=yard, product=product, counted=20)
            stock_write_off(warehouse=yard, product=product, quantity=2, building=building)

    assert_flat(
        auth(api_client, leader),
        reverse("estate:building-materials", kwargs={"team_pk": team.pk, "pk": building.pk}),
        seed,
    )


# --- reports ----------------------------------------------------------------


def test_the_receivables_report_does_not_query_per_client(api_client, team, leader):
    counter = iter(range(1000))
    start = date.today() - timedelta(days=40)

    def seed(n):
        for _ in range(n):
            client_obj = create_client(team=team, actor=leader, name=f"Debtor {next(counter)}")
            schedule = create_schedule(
                client=client_obj, actor=leader, starts_on=start, ends_on=start
            )
            add_installment(schedule=schedule, due_on=start, amount=UZS_1M)
            record_payment(client=client_obj, amount=UZS_1M // 4, currency="UZS", actor=leader)

    assert_flat(
        auth(api_client, leader), reverse("reports:receivables", kwargs={"team_pk": team.pk}), seed
    )


def test_the_collections_report_does_not_query_per_instalment(api_client, team, leader):
    client_obj = create_client(team=team, actor=leader, name="Buyer")
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            day = date.today() - timedelta(days=60) + timedelta(days=17 * next(counter))
            schedule = create_schedule(client=client_obj, actor=leader, starts_on=day, ends_on=day)
            installment = add_installment(schedule=schedule, due_on=day, amount=UZS_1M)
            record_payment(
                client=client_obj, amount=UZS_1M, currency="UZS", installment=installment
            )

    assert_flat(
        auth(api_client, leader), reverse("reports:collections", kwargs={"team_pk": team.pk}), seed
    )


def test_the_sales_report_does_not_query_per_sale_or_building(api_client, team, leader):
    site = estate.create_site(team=team, name="Sector")
    layout = estate.create_layout(team=team, name="Flat", area="50")
    buyer = create_client(team=team, actor=leader, name="Buyer")
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            building = estate.create_building(
                team=team, site=site, name=f"Block {next(counter)}", floors=2, price_per_m2=UZS_1M
            )
            homes = estate.generate_units(
                building=building, floor_from=1, floor_to=1, layouts=[layout, layout]
            )
            estate.sell_unit(unit=homes[0], client=buyer)

    assert_flat(
        auth(api_client, leader), reverse("reports:sales", kwargs={"team_pk": team.pk}), seed
    )


def test_the_payables_report_does_not_query_per_supplier(api_client, team, leader):
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            supplier = create_supplier(team=team, actor=leader, name=f"Merchant {next(counter)}")
            record_supplier_entry(
                supplier=supplier, kind="purchase", amount=UZS_1M, currency="UZS", actor=leader
            )

    assert_flat(
        auth(api_client, leader), reverse("reports:payables", kwargs={"team_pk": team.pk}), seed
    )


def test_the_procurement_report_does_not_query_per_product(api_client, team, leader):
    site = estate.create_site(team=team, name="Sector")
    building = estate.create_building(team=team, site=site, name="Block", floors=3)
    layout = estate.create_layout(team=team, name="Flat", area="50")
    estate.generate_units(building=building, floor_from=1, floor_to=3, layouts=[layout])
    yard = create_warehouse(team=team, actor=leader, name="Yard")
    counter = iter(range(1000))

    def seed(n):
        for _ in range(n):
            product = create_product(
                team=team, actor=leader, name=f"Material {next(counter)}", unit="kg", price=100
            )
            estate.set_norm(product=product, quantity="5", layout=layout)
            stock_adjust(warehouse=yard, product=product, counted=20)
            stock_write_off(warehouse=yard, product=product, quantity=2, building=building)

    assert_flat(
        auth(api_client, leader), reverse("reports:procurement", kwargs={"team_pk": team.pk}), seed
    )
