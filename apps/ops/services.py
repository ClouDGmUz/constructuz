"""Operator-side licence changes.

The customer flow bills for everything it grants: ``subscribe``,
``purchase_seats`` and ``renew`` all raise an invoice, and only paying one moves
the entitlement. These functions are the opposite — an operator changing what a
team is entitled to *without* an invoice: a comp, a support correction, a plan
the sales team agreed out of band.

That makes them the most dangerous writes in the console, so they are kept apart
from the billing services, guarded, and logged. The rules they do not break:
a quota may never fall below the seats already in use, a lifetime licence has no
period to extend, and cancel/resume still go through the billing services so a
scheduled stop voids the same open invoices it always did.
"""

from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.billing.models import Plan, Subscription, add_months
from apps.billing.services import BillingError, subscription_for
from apps.billing.services import cancel as billing_cancel
from apps.billing.services import resume as billing_resume
from apps.teams.models import Invite, Membership, Team
from apps.teams.roles import Role
from apps.teams.services import TeamError, create_team, remove_member

logger = logging.getLogger(__name__)
User = get_user_model()


class ProvisionError(Exception):
    """Putting a customer on the product was refused; ``code`` says why."""

    def __init__(self, message: str, code: str = "provision_failed", http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _actor_id(actor) -> str | None:
    return str(getattr(actor, "pk", "") or "") or None


@transaction.atomic
def change_plan(*, subscription: Subscription, plan: Plan, actor=None) -> Subscription:
    """Move a subscription onto another plan.

    The period is left alone: a plan decides what the team is entitled to, not
    how long they have paid for. Seats are raised to the new plan's floor if
    that is higher, and never lowered below what is already in use.
    """
    if not plan.is_active:
        raise BillingError("That plan is no longer on sale.", code="plan_inactive")

    previous = subscription.plan
    if previous.pk == plan.pk:
        return subscription

    seats = max(subscription.seats, plan.included_seats, subscription.seats_used)
    if plan.max_seats is not None:
        seats = min(seats, plan.max_seats)

    subscription.plan = plan
    subscription.seats = seats
    subscription.save(update_fields=["plan", "seats"])

    logger.info(
        "Subscription %s moved from %s to %s by %s",
        subscription.pk,
        previous.code,
        plan.code,
        _actor_id(actor),
    )
    return subscription


@transaction.atomic
def set_seats(*, subscription: Subscription, seats: int, actor=None) -> Subscription:
    """Set the seat quota directly.

    Refuses to go below the seats already taken — members plus invites still
    holding a place — because the alternative is a licence that claims fewer
    seats than it has people, and the next sync would have to evict someone.
    """
    used = subscription.seats_used
    if seats < used:
        raise BillingError(
            f"{used} seats are already in use, so the quota cannot go below that.",
            code="seats_in_use",
        )

    plan = subscription.plan
    if plan.max_seats is not None and seats > plan.max_seats:
        raise BillingError(
            f"This plan allows at most {plan.max_seats} seats.",
            code="over_max_seats",
        )

    subscription.seats = seats
    subscription.save(update_fields=["seats"])

    logger.info(
        "Subscription %s seats set to %s by %s", subscription.pk, seats, _actor_id(actor)
    )
    return subscription


@transaction.atomic
def extend_period(*, subscription: Subscription, months: int, actor=None) -> Subscription:
    """Push the paid-up date out, granting access without payment.

    Counted from the later of now and the current end, so extending a licence
    that lapsed last month adds the whole period rather than quietly swallowing
    the gap. A lapsed or unpaid licence becomes active — the point of the grant
    is that the team can work.
    """
    plan = subscription.plan
    if plan.is_lifetime:
        raise BillingError("A lifetime licence has no period to extend.", code="not_extendable")

    now = timezone.now()
    base = subscription.current_period_end
    if base is None or base < now:
        base = now

    subscription.current_period_end = add_months(base, months)
    if subscription.current_period_start is None or subscription.current_period_start > base:
        subscription.current_period_start = base

    fields = ["current_period_end", "current_period_start"]
    if subscription.status in {
        Subscription.Status.TRIALING,
        Subscription.Status.EXPIRED,
        Subscription.Status.INCOMPLETE,
        Subscription.Status.PAST_DUE,
    }:
        subscription.status = Subscription.Status.ACTIVE
        fields.append("status")

    subscription.save(update_fields=fields)

    logger.info(
        "Subscription %s extended by %s months by %s", subscription.pk, months, _actor_id(actor)
    )
    return subscription


def cancel_at_period_end(*, subscription: Subscription, actor=None) -> Subscription:
    """Stop the licence renewing; the team keeps the time it has paid for."""
    result = billing_cancel(team=subscription.team, at_period_end=True)
    logger.info("Subscription %s cancelled at period end by %s", subscription.pk, _actor_id(actor))
    return result


def resume(*, subscription: Subscription, actor=None) -> Subscription:
    """Undo a scheduled cancellation that has not taken effect yet."""
    result = billing_resume(team=subscription.team)
    logger.info("Subscription %s resumed by %s", subscription.pk, _actor_id(actor))
    return result


@transaction.atomic
def provision_account(
    *,
    phone: str,
    company_name: str,
    first_name: str = "",
    last_name: str = "",
    description: str = "",
    actor=None,
):
    """Put a customer on the product: an account, a team, and a leader.

    The only way in. Confirming a phone number in Telegram does not create an
    account — the bot refuses a number nobody has provisioned — so the product
    cannot be signed up for, only sold.

    Shared by the console's provisioning form and by approving an access
    request, which is the same act with the fields already filled in.

    A number that already leads a team is refused: two companies behind one
    login is a support call nobody wants, and the operator almost certainly
    meant a different number.
    """
    user = User.objects.filter(phone=phone).first()

    if user is not None and Membership.objects.filter(user=user, role=Role.LEADER).exists():
        raise ProvisionError(
            "That number already leads a team.", code="already_leads_a_team", http_status=409
        )

    created = user is None
    if created:
        user = User.objects.create(
            phone=phone,
            first_name=first_name,
            last_name=last_name,
        )
        # No password: this account signs in through Telegram, and a password
        # nobody set is a password nobody can lose.
        user.set_unusable_password()
        user.save(update_fields=["password"])
    elif first_name or last_name:
        user.first_name = first_name or user.first_name
        user.last_name = last_name or user.last_name
        user.save(update_fields=["first_name", "last_name"])

    team = create_team(name=company_name, created_by=user, description=description)

    logger.info(
        "Provisioned %s for %s (new account: %s) by %s",
        team.name,
        user.phone,
        created,
        _actor_id(actor),
    )
    return user, team, created


@transaction.atomic
def create_user_account(
    *,
    phone: str,
    first_name: str = "",
    last_name: str = "",
    email: str | None = None,
    actor=None,
):
    """Add an account by hand. No company, no team, no password.

    The console's own way onto the product, and deliberately not provisioning:
    an account and a company are different things, and adding somebody so a
    support call can find them should not require inventing a team for them to
    lead. The account works the moment its owner confirms the number in
    Telegram; a crew's leader can then put them on it through the usual invite.

    A password is never set — the login is Telegram, and a password nobody chose
    is a password nobody can lose.
    """
    if User.objects.filter(phone=phone).exists():
        raise ProvisionError(
            "An account with that number already exists.",
            code="phone_taken",
            http_status=409,
        )
    if email and User.objects.filter(email=email).exists():
        raise ProvisionError(
            "Another account already uses that email.",
            code="email_taken",
            http_status=409,
        )

    user = User(phone=phone, first_name=first_name, last_name=last_name, email=email or None)
    user.set_unusable_password()
    try:
        user.save()
    except IntegrityError as exc:
        # The unique indexes decide under a race; this only keeps the refusal
        # readable instead of a 500.
        raise ProvisionError(
            "An account with that number already exists.",
            code="phone_taken",
            http_status=409,
        ) from exc

    logger.info("Created account %s by %s", user.phone, _actor_id(actor))
    return user


@transaction.atomic
def create_team_for_user(*, user, name: str, description: str = "", actor=None) -> Team:
    """Give an existing account a team of its own, with them leading it.

    The same act as :func:`provision_account`, minus creating the account, and
    it keeps that function's one refusal: a number that already leads a team is
    turned away, because two companies behind one login is a support call
    nobody wants and the operator almost certainly meant a different person.
    """
    if Membership.objects.filter(user=user, role=Role.LEADER).exists():
        raise ProvisionError(
            "That account already leads a team.", code="already_leads_a_team", http_status=409
        )

    team = create_team(name=name, created_by=user, description=description)
    logger.info("Team %s created for %s by %s", team.pk, user.pk, _actor_id(actor))
    return team


@transaction.atomic
def attach_to_team(*, user, team: Team, role: str = Role.MEMBER, actor=None) -> Membership:
    """Put an existing account on an existing team.

    The operator's counterpart to a leader inviting somebody, and it differs in
    the one way the console always differs: the paywall does not apply. A team
    that has not paid, or has lapsed, can still be corrected by hand — but the
    seat quota still holds, because ``set_seats`` refuses to drop a quota below
    the seats in use and an operator adding a member past it would break that
    invariant from the other side. Sell or comp the seats first.

    Leadership is not on offer here: a team already has a leader, and the role
    moves only through the transfer endpoint.
    """
    if role != Role.MEMBER:
        raise ProvisionError(
            "A team has one leader. Add the person as a member, then transfer.",
            code="leader_exists",
        )

    # Lock the team, so two operators adding the last seat cannot both win.
    Team.objects.select_for_update().filter(pk=team.pk).first()

    if Membership.objects.filter(team=team, user=user).exists():
        raise ProvisionError(
            "That account is already on this team.", code="already_member", http_status=409
        )

    subscription = subscription_for(team)
    if subscription is not None and subscription.seats_available < 1:
        raise ProvisionError(
            f"This team has paid for {subscription.seats} seat(s) and is using "
            f"{subscription.seats_used}. Raise the seat count first.",
            code="seat_limit_reached",
            http_status=409,
        )

    membership = Membership.objects.create(team=team, user=user, role=role, added_by=actor)
    # A number invited to this team and not yet accepted is now redundant.
    Invite.objects.filter(team=team, phone=user.phone, status=Invite.Status.PENDING).update(
        status=Invite.Status.ACCEPTED, accepted_at=timezone.now(), accepted_by=user
    )
    logger.info("Account %s added to team %s by %s", user.pk, team.pk, _actor_id(actor))
    return membership


@transaction.atomic
def detach_from_team(*, user, team: Team, actor=None) -> None:
    """Take an account off a team.

    Delegates to the teams service, so the leader stays protected here exactly
    as it is for a customer: removing the leader would leave the team with
    nobody able to administer it, and transfer comes first.
    """
    try:
        remove_member(team=team, user=user, actor=actor)
    except TeamError as exc:
        raise ProvisionError(str(exc), code=exc.code, http_status=409) from exc
    logger.info("Account %s removed from team %s by %s", user.pk, team.pk, _actor_id(actor))
