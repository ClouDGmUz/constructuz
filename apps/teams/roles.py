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

# Clients. A crew that cannot record who it is building for would keep the
# customer list in a phone, so a member may read, create and update clients.
# What a member may not do is decide who owns a relationship or take a client
# out of the list — both are management decisions with no way back through the
# same screen.
CLIENT_VIEW = "client.view"
CLIENT_CREATE = "client.create"
CLIENT_EDIT = "client.edit"
CLIENT_ASSIGN = "client.assign"
CLIENT_ARCHIVE = "client.archive"

# The client ledger: contract sums, instalments, payments received. Leader
# only, by the same reasoning as the billing capabilities below — a foreman has
# no business knowing what a customer is paying, and no way to record that
# money arrived. Granting a member `ledger.view` is one line here if a team
# wants an estimator who can see it.
LEDGER_VIEW = "ledger.view"
LEDGER_MANAGE = "ledger.manage"

# The team's own cash: what is in the drawer, the bank and the card, and where
# it went. Leader only, and for a sharper reason than the client ledger — this
# is the company's money rather than a customer's debt, and a foreman who can
# post an expense can empty a box on paper. A team that wants a bookkeeper who
# records but does not decide grants `cashbox.view` here and nothing else.
CASHBOX_VIEW = "cashbox.view"
CASHBOX_MANAGE = "cashbox.manage"

# The price list: what this team sells and for how much. A member may read it
# and may not change it, which is the one place a member is trusted with money
# figures — and deliberately so. A price list is what the crew quotes from on
# site; a foreman who cannot see the price of a square metre of plaster will
# invent one. Setting a price is a different act entirely: it decides what the
# company earns, so it stays with the leader, like every other decision about
# money in this system.
PRODUCT_VIEW = "product.view"
PRODUCT_MANAGE = "product.manage"

# Suppliers: who the team buys from. A member may read the list for the same
# reason they read the price list — the foreman on site is the one who rings
# the merchant when the sand runs out. Adding, changing or archiving one stays
# with the leader: choosing who the company buys from is a decision about its
# money, even though no amount is recorded here.
SUPPLIER_VIEW = "supplier.view"
SUPPLIER_MANAGE = "supplier.manage"

# What the team owes its suppliers: purchases on credit, payments, returns.
# Leader only, like the client ledger and the cashbox — it is the company's
# debt, and a member who could post a payment could clear a debt on paper. A
# member still sees who the suppliers are; the balances are left off for them.
PAYABLE_VIEW = "payable.view"
PAYABLE_MANAGE = "payable.manage"

# Warehouses and what is in them. A member may read the counts — the foreman
# is the one who needs to know whether there is cement in the yard before
# sending a van to the merchant — but not what the goods cost, which is the
# payables book's business and stays with it. Moving stock (receiving,
# writing off, transferring, a stocktake) is the leader's: a member who could
# write goods off could empty a yard on paper.
STOCK_VIEW = "stock.view"
STOCK_MANAGE = "stock.manage"

# What the team builds: sites, buildings, homes, layouts and the material plan.
# A member reads all of it — the foreman is the one who needs to know which
# floor is which layout and how much rebar the block is meant to take. Changing
# the structure, the prices of a square metre or the norms is the leader's.
ESTATE_VIEW = "estate.view"
ESTATE_MANAGE = "estate.manage"

# Selling homes: reservations and contracts. Leader only, like the client
# ledger the contract is paid through — who bought which flat and for how much
# is the company's money and a customer's private business. A team with a
# sales manager grants `sale.view` and `sale.manage` to them here.
SALE_VIEW = "sale.view"
SALE_MANAGE = "sale.manage"

# Money. Only the leader ever sees prices, invoices or payment state — a member
# has no business knowing what the company pays, and no way to spend it.
BILLING_VIEW = "billing.view"
BILLING_MANAGE = "billing.manage"

# Messaging: connecting an SMS account means holding its credentials and
# spending its balance, so it is the leader's decision, like billing.
SMS_MANAGE = "sms.manage"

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
        CLIENT_VIEW,
        CLIENT_CREATE,
        CLIENT_EDIT,
        CLIENT_ASSIGN,
        CLIENT_ARCHIVE,
        LEDGER_VIEW,
        LEDGER_MANAGE,
        CASHBOX_VIEW,
        CASHBOX_MANAGE,
        PRODUCT_VIEW,
        PRODUCT_MANAGE,
        SUPPLIER_VIEW,
        SUPPLIER_MANAGE,
        PAYABLE_VIEW,
        PAYABLE_MANAGE,
        STOCK_VIEW,
        STOCK_MANAGE,
        ESTATE_VIEW,
        ESTATE_MANAGE,
        SALE_VIEW,
        SALE_MANAGE,
        BILLING_VIEW,
        BILLING_MANAGE,
        SMS_MANAGE,
    }
)

CAPABILITIES: dict[str, frozenset[str]] = {
    Role.LEADER: ALL_CAPABILITIES,
    # A member can see the team and who is in it, keep the client list up to
    # date, read the price list they quote from, and find the suppliers they
    # buy from, see how much of it is in the yard, and see what is being built.
    # Nothing else.
    Role.MEMBER: frozenset(
        {
            TEAM_VIEW,
            MEMBER_VIEW,
            CLIENT_VIEW,
            CLIENT_CREATE,
            CLIENT_EDIT,
            PRODUCT_VIEW,
            SUPPLIER_VIEW,
            STOCK_VIEW,
            ESTATE_VIEW,
        }
    ),
}


def capabilities_for(role: str) -> frozenset[str]:
    """Capabilities granted by ``role``; an unknown role grants nothing."""
    return CAPABILITIES.get(role, frozenset())


def role_can(role: str, capability: str) -> bool:
    return capability in capabilities_for(role)
