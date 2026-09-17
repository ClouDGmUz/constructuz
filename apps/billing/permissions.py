"""The paywall, as a DRF permission.

Attach :class:`HasActiveSubscription` to any team-scoped view that should be
behind the wall. By default it guards the unsafe verbs only: a team whose
licence lapsed can still read its own data — and so can still see the invoice
it needs to pay — but cannot change anything. Set ``paywall_methods`` on the
view to widen or narrow that.

It answers **402 Payment Required**, not 403. The distinction matters to a
client: 403 means "you are the wrong person", which no amount of paying fixes,
while 402 means "this team owes money" and points at a screen worth showing.
"""

from __future__ import annotations

from rest_framework import permissions
from rest_framework.exceptions import APIException

from .services import BillingError, assert_team_active


class PaymentRequiredError(APIException):
    """402, carrying the billing error's machine-readable code."""

    status_code = 402
    default_detail = "This team's subscription does not cover that."
    default_code = "payment_required"

    def __init__(self, exc: BillingError):
        super().__init__(str(exc))
        # apps.core.exceptions reads ``default_code`` off the exception when it
        # builds the error envelope, so the specific reason survives.
        self.default_code = exc.code


def raise_payment_required(exc: BillingError) -> None:
    """Translate a service-layer refusal into the HTTP answer for it."""
    raise PaymentRequiredError(exc) from exc


class HasActiveSubscription(permissions.BasePermission):
    """The team behind this object must be paid up."""

    #: Verbs the wall applies to. Reads are deliberately left open.
    default_paywall_methods = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def has_object_permission(self, request, view, obj) -> bool:
        methods = getattr(view, "paywall_methods", self.default_paywall_methods)
        if request.method not in methods:
            return True

        team = _team_of(obj)
        if team is None:
            return True

        try:
            assert_team_active(team)
        except BillingError as exc:
            raise_payment_required(exc)
        return True


def _team_of(obj):
    """The team an object belongs to: itself, or whatever it hangs off."""
    if obj.__class__.__name__ == "Team":
        return obj
    return getattr(obj, "team", None)
