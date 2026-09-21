"""Give a new team the catalogue its first movement will need.

Done with a signal rather than a call inside ``teams.services.create_team``,
matching ``apps/billing/signals.py``: the teams app stays a layer that knows
nothing about cash, and dropping this app from ``INSTALLED_APPS`` leaves teams
working.

The sender is named lazily, as a string, so this module does not import the
teams app during startup.

**Failures are raised, not logged.** Billing can afford to swallow its own:
a team with no subscription still works, it just lands walled. A team with no
reasons cannot record a single movement, because every movement must name one
— so a seeding failure has to take the team creation down with it rather than
leave a team that looks fine and cannot be used.
"""

from django.db.models.signals import post_save
from django.dispatch import receiver


@receiver(post_save, sender="teams.Team", dispatch_uid="cashbox.seed_new_team_reasons")
def _seed_new_team_reasons(sender, instance, created, **kwargs):
    """Copy the starting catalogue onto a team the moment it exists.

    Runs inside whatever transaction created the team, so a creation that rolls
    back takes the catalogue with it.
    """
    if not created:
        return

    from .services import seed_reasons

    seed_reasons(instance)
