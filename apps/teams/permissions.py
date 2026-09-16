"""DRF permissions driven by the capability table."""

from rest_framework import permissions

from .models import Team


class IsTeamMember(permissions.BasePermission):
    """Caller must belong to the team the view is scoped to."""

    message = "You are not a member of this team."

    def has_object_permission(self, request, view, obj):
        team = obj if isinstance(obj, Team) else getattr(obj, "team", None)
        if team is None:
            return False
        return team.memberships.filter(user=request.user).exists()


class HasTeamCapability(permissions.BasePermission):
    """Checks the capability named by the view.

    The view declares ``required_capability``, or ``capability_map`` keyed by
    HTTP method when the requirement differs between read and write.
    """

    message = "Your role on this team does not allow that."

    def has_object_permission(self, request, view, obj):
        team = obj if isinstance(obj, Team) else getattr(obj, "team", None)
        if team is None:
            return False

        capability = self._required(view, request.method)
        if capability is None:
            return True

        membership = team.memberships.filter(user=request.user).first()
        if membership is None:
            return False
        return membership.can(capability)

    @staticmethod
    def _required(view, method: str) -> str | None:
        """An explicit `required_capability` wins over the per-method map.

        Custom actions set it on the view instance; the plain verbs fall back to
        `capability_map`.
        """
        explicit = getattr(view, "required_capability", None)
        if explicit:
            return explicit
        mapping = getattr(view, "capability_map", None)
        return mapping.get(method) if mapping else None
