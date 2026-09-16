"""Reusable object-level permissions."""

from rest_framework import permissions


class IsOwnerOrReadOnly(permissions.BasePermission):
    """Write access only for the object's ``owner`` (or ``user``) field."""

    owner_field = "owner"

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        owner = getattr(obj, self.owner_field, None) or getattr(obj, "user", None)
        return owner == request.user


class IsSelf(permissions.BasePermission):
    """Allows acting only on the requesting user's own record."""

    def has_object_permission(self, request, view, obj):
        return obj == request.user
