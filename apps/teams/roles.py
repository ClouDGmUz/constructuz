"""Roles and what each one may do.

Capabilities are *derived* from the role, never stored per member. There is one
table, so a permission cannot drift out of sync with the role that granted it,
and adding a role means adding one entry here rather than a migration.
"""

from django.db import models
from django.utils.translation import gettext_lazy as _


class Role(models.TextChoices):
    LEADER = "leader", _("Leader")
    MEMBER = "member", _("Member")


# Roles a write endpoint will accept. Leadership is never set through a role
# field; it moves only through the transfer endpoint, which keeps the
# one-leader-per-team invariant in a single place.
ASSIGNABLE_ROLES = [(Role.MEMBER.value, Role.MEMBER.label)]


# --- capabilities ----------------------------------------------------------

TEAM_VIEW = "team.view"
TEAM_EDIT = "team.edit"
TEAM_DELETE = "team.delete"
TEAM_TRANSFER = "team.transfer"

MEMBER_VIEW = "member.view"
MEMBER_ADD = "member.add"
MEMBER_REMOVE = "member.remove"
MEMBER_SET_ROLE = "member.set_role"

INVITE_VIEW = "invite.view"
INVITE_REVOKE = "invite.revoke"

# Money. Only the leader ever sees prices, invoices or payment state — a member
# has no business knowing what the company pays, and no way to spend it.
BILLING_VIEW = "billing.view"
BILLING_MANAGE = "billing.manage"

ALL_CAPABILITIES = frozenset(
    {
        TEAM_VIEW,
        TEAM_EDIT,
        TEAM_DELETE,
        TEAM_TRANSFER,
        MEMBER_VIEW,
        MEMBER_ADD,
        MEMBER_REMOVE,
        MEMBER_SET_ROLE,
        INVITE_VIEW,
        INVITE_REVOKE,
        BILLING_VIEW,
        BILLING_MANAGE,
    }
)

CAPABILITIES: dict[str, frozenset[str]] = {
    Role.LEADER: ALL_CAPABILITIES,
    # A member can see the team and who is in it, and nothing else.
    Role.MEMBER: frozenset({TEAM_VIEW, MEMBER_VIEW}),
}


def capabilities_for(role: str) -> frozenset[str]:
    """Capabilities granted by ``role``; an unknown role grants nothing."""
    return CAPABILITIES.get(role, frozenset())


def role_can(role: str, capability: str) -> bool:
    return capability in capabilities_for(role)
