"""Give a new team whatever the price list says a new team gets.

Done with a signal rather than a call inside ``teams.services.create_team`` so
that billing stays a layer the teams app knows nothing about: dropping this app
from ``INSTALLED_APPS`` leaves teams working, and turning ``BILLING_ENFORCED``
off leaves the product working too.

The sender is named lazily, as a string, so this module does not import the
teams app during startup.
"""

import logging

from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(post_save, sender="teams.Team", dispatch_uid="billing.provision_new_team")
def _provision_new_team(sender, instance, created, **kwargs):
    """Start the trial, if there is a default plan to start it on.

    Runs inside whatever transaction created the team, so a team creation that
    rolls back takes its subscription with it. ``provision_for_new_team`` is
    itself atomic, which means a failure here unwinds to a savepoint and leaves
    the enclosing transaction usable.

    Failures are logged, never raised: a price list that is missing or
    misconfigured must not stop someone creating a team. With the paywall on
    they simply land walled, and buying a licence fixes it.
    """
    if not created:
        return

    from .services import provision_for_new_team

    try:
        provision_for_new_team(instance, actor=instance.created_by)
    except Exception:  # noqa: BLE001 - team creation must not fail on billing
        logger.exception("Could not provision billing for team %s", instance.pk)
