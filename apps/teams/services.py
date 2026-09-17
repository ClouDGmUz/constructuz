"""Team operations.

Every write that touches the leader invariant lives here, runs in a
transaction, and takes a row lock on the team first. The database constraints
are the backstop; these functions are what turn a violation into a clear error
instead of an IntegrityError.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.billing.services import assert_seat_available
from apps.core.phone import normalize_phone

from .models import Invite, Membership, Team
from .roles import Role

User = get_user_model()


class TeamError(Exception):
    """A team operation was refused; ``code`` is machine-readable."""

    def __init__(self, message: str, code: str = "team_error"):
        super().__init__(message)
        self.code = code


@transaction.atomic
def create_team(*, name: str, created_by, description: str = "") -> Team:
    """Create a team and make the creator its leader, atomically.

    A team is never allowed to exist without a leader, so both rows are written
    together or neither is.
    """
    team = Team.objects.create(name=name, description=description, created_by=created_by)
    Membership.objects.create(
        team=team, user=created_by, role=Role.LEADER, added_by=created_by
    )
    return team


@transaction.atomic
def add_member_by_phone(*, team: Team, phone: str, role: str, actor) -> dict:
    """Add a person by phone number.

    Known number -> a membership now. Unknown number -> a pending invite that
    :func:`accept_pending_invites` turns into a membership the first time that
    person signs in.

    Returns ``{"membership": ...}`` or ``{"invite": ...}`` so the caller can
    report which happened.

    Raises :class:`apps.billing.services.PaymentRequired` when the team has no
    seat free. The check is here, in the service, rather than only in the view,
    so every path onto a team goes through it.
    """
    phone = normalize_phone(phone)
    role = _validated_role(role)
    _lock(team)

    # Before the lookup, because both outcomes take a seat: a pending invite
    # reserves one exactly as a membership occupies one.
    assert_seat_available(team)

    if role == Role.LEADER:
        raise TeamError(
            "A team has one leader. Add the person as a member, then transfer.",
            code="leader_exists",
        )

    user = User.objects.filter(phone=phone).first()

    if user is not None:
        existing = Membership.objects.filter(team=team, user=user).first()
        if existing is not None:
            raise TeamError("That person is already on this team.", code="already_member")
        membership = Membership.objects.create(
            team=team, user=user, role=role, added_by=actor
        )
        # Any invite still waiting for this number is now redundant.
        Invite.objects.filter(
            team=team, phone=phone, status=Invite.Status.PENDING
        ).update(
            status=Invite.Status.ACCEPTED, accepted_at=timezone.now(), accepted_by=user
        )
        return {"membership": membership}

    invite, created = Invite.objects.get_or_create(
        team=team,
        phone=phone,
        status=Invite.Status.PENDING,
        defaults={"role": role, "invited_by": actor},
    )
    if not created and invite.role != role:
        invite.role = role
        invite.save(update_fields=["role"])
    return {"invite": invite}


@transaction.atomic
def remove_member(*, team: Team, user, actor) -> None:
    """Remove someone from a team.

    The leader cannot be removed, because that would leave the team with no one
    able to administer it. Transfer first.
    """
    _lock(team)
    membership = Membership.objects.filter(team=team, user=user).first()
    if membership is None:
        raise TeamError("That person is not on this team.", code="not_a_member")
    if membership.is_leader:
        raise TeamError(
            "Transfer leadership before removing the leader.", code="leader_protected"
        )
    membership.delete()


@transaction.atomic
def set_member_role(*, team: Team, user, role: str, actor) -> Membership:
    """Change a member's role.

    Promoting to leader is deliberately not allowed here: it would create a
    second leader. :func:`transfer_leadership` is the one way the role moves.
    """
    role = _validated_role(role)
    _lock(team)

    membership = Membership.objects.filter(team=team, user=user).first()
    if membership is None:
        raise TeamError("That person is not on this team.", code="not_a_member")

    if role == Role.LEADER:
        raise TeamError(
            "Use the transfer endpoint to move leadership.", code="use_transfer"
        )
    if membership.is_leader:
        raise TeamError(
            "The leader cannot be demoted directly. Transfer leadership instead.",
            code="leader_protected",
        )

    if membership.role != role:
        membership.role = role
        membership.save(update_fields=["role"])
    return membership


@transaction.atomic
def transfer_leadership(*, team: Team, to_user, actor) -> Membership:
    """Hand leadership to another member of the same team.

    The outgoing leader becomes an ordinary member. Both rows change inside one
    transaction; the partial unique index would reject any interleaving that
    left two leaders.
    """
    _lock(team)

    current = Membership.objects.filter(team=team, role=Role.LEADER).first()
    incoming = Membership.objects.filter(team=team, user=to_user).first()

    if incoming is None:
        raise TeamError(
            "Add the person to the team before making them leader.", code="not_a_member"
        )
    if current is not None and current.pk == incoming.pk:
        raise TeamError("That person already leads this team.", code="already_leader")

    if current is not None:
        # Step down first: the index allows only one leader row at a time.
        current.role = Role.MEMBER
        current.save(update_fields=["role"])

    incoming.role = Role.LEADER
    incoming.save(update_fields=["role"])
    return incoming


@transaction.atomic
def revoke_invite(*, invite: Invite) -> Invite:
    if not invite.is_pending:
        raise TeamError("That invite is no longer pending.", code="not_pending")
    invite.status = Invite.Status.REVOKED
    invite.save(update_fields=["status"])
    return invite


@transaction.atomic
def accept_pending_invites(*, user) -> list[Membership]:
    """Turn every pending invite for this user's phone into a membership.

    Called when a phone is confirmed through Telegram, so someone invited before
    they had an account lands in their teams on first sign-in.

    No seat check here, deliberately. The seat was reserved when the invite was
    raised — a pending invite already counts against the quota — so converting
    it is net-neutral, and re-checking would refuse the very person the team
    paid to add. It also runs during sign-in, where a refusal would be a
    confusing way to learn about somebody else's billing.
    """
    invites = list(
        Invite.objects.select_for_update()
        .filter(phone=user.phone, status=Invite.Status.PENDING)
        .select_related("team")
    )
    created: list[Membership] = []
    now = timezone.now()

    for invite in invites:
        role = invite.role if invite.role != Role.LEADER else Role.MEMBER
        membership, was_created = Membership.objects.get_or_create(
            team=invite.team,
            user=user,
            defaults={"role": role, "added_by": invite.invited_by},
        )
        if was_created:
            created.append(membership)
        invite.status = Invite.Status.ACCEPTED
        invite.accepted_at = now
        invite.accepted_by = user
        invite.save(update_fields=["status", "accepted_at", "accepted_by"])

    return created


# --- helpers ---------------------------------------------------------------


def _lock(team: Team) -> None:
    """Serialise concurrent writes to one team's membership."""
    Team.objects.select_for_update().filter(pk=team.pk).exists()


def _validated_role(role: str) -> str:
    if role not in Role.values:
        raise TeamError(f"Unknown role '{role}'.", code="invalid_role")
    return role
