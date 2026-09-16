"""Attach teams to a person the first time their phone is confirmed."""

import logging

from django.dispatch import receiver

from apps.users.signals import phone_confirmed

from .services import accept_pending_invites

logger = logging.getLogger(__name__)


@receiver(phone_confirmed, dispatch_uid="teams.accept_pending_invites")
def _accept_invites_on_confirm(sender, user, **kwargs):
    """Turn pending invites for this number into memberships.

    Failures are logged rather than raised: a problem joining a team must not
    break the sign-in that triggered it.
    """
    try:
        created = accept_pending_invites(user=user)
    except Exception:  # noqa: BLE001 - never break authentication
        logger.exception("Could not accept pending invites for %s", user.pk)
        return

    if created:
        logger.info("%s joined %d team(s) from pending invites", user.pk, len(created))
