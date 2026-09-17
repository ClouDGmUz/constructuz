"""Teams, membership, and pending invites.

Invariants the database enforces, rather than trusting application code:

- a person appears at most once in a team (``unique_member_per_team``)
- a team has at most one leader (``one_leader_per_team``, a partial unique index)
- a phone has at most one *pending* invite per team (``one_pending_invite``)

"Exactly one leader" is the pair of this partial index and
:func:`apps.teams.services.create_team`, which always creates the leader
membership in the same transaction as the team.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel

from .roles import Role, capabilities_for, role_can


class Team(BaseModel):
    name = models.CharField(_("name"), max_length=120)
    description = models.TextField(_("description"), blank=True)
    is_active = models.BooleanField(_("active"), default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="teams_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("team")
        verbose_name_plural = _("teams")
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def leader(self):
        """The leading member, or None while a team is mid-transfer."""
        membership = self.memberships.filter(role=Role.LEADER).select_related("user").first()
        return membership.user if membership else None

    def membership_for(self, user) -> Membership | None:
        if not user or not user.is_authenticated:
            return None
        return self.memberships.filter(user=user).first()


class Membership(BaseModel):
    """One person's place in one team."""

    team = models.ForeignKey(Team, related_name="memberships", on_delete=models.CASCADE)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="memberships", on_delete=models.CASCADE
    )
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.MEMBER)
    joined_at = models.DateTimeField(default=timezone.now)

    # Kept for audit: who put this person on the team.
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="memberships_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("membership")
        verbose_name_plural = _("memberships")
        ordering = ["role", "joined_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "user"], name="unique_member_per_team"
            ),
            # Partial index: many members, but only ever one leader.
            models.UniqueConstraint(
                fields=["team"],
                condition=models.Q(role="leader"),
                name="one_leader_per_team",
            ),
        ]
        indexes = [models.Index(fields=["user", "role"])]

    def __str__(self) -> str:
        return f"{self.user} in {self.team} ({self.role})"

    @property
    def is_leader(self) -> bool:
        return self.role == Role.LEADER

    @property
    def capabilities(self) -> frozenset[str]:
        return capabilities_for(self.role)

    def can(self, capability: str) -> bool:
        """Whether this membership grants ``capability``."""
        return role_can(self.role, capability)


class Invite(BaseModel):
    """A place held for a phone number that has no account yet.

    Accepted automatically the first time that number signs in through
    Telegram — see :mod:`apps.teams.signals`.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        ACCEPTED = "accepted", _("Accepted")
        REVOKED = "revoked", _("Revoked")

    team = models.ForeignKey(Team, related_name="invites", on_delete=models.CASCADE)
    phone = models.CharField(max_length=20, db_index=True)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.MEMBER)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)

    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="invites_sent",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="invites_accepted",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("invite")
        verbose_name_plural = _("invites")
        ordering = ["-created_at"]
        constraints = [
            # Re-inviting a number that is already waiting is a no-op, not a
            # second row. Revoked and accepted invites stay as history.
            models.UniqueConstraint(
                fields=["team", "phone"],
                condition=models.Q(status="pending"),
                name="one_pending_invite",
            ),
        ]
        indexes = [models.Index(fields=["phone", "status"])]

    def __str__(self) -> str:
        return f"{self.phone} -> {self.team} ({self.status})"

    @property
    def is_pending(self) -> bool:
        return self.status == self.Status.PENDING

# See the note in apps/billing/models.py: a module-level name so the generated
# client enum for this choice set can be pinned.
InviteStatus = Invite.Status
