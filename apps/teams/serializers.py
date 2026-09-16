"""Team serializers."""

from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.core.phone import normalize_phone
from apps.users.serializers import UserSerializer

from .models import Invite, Membership, Team
from .roles import ASSIGNABLE_ROLES, Role


class PhoneField(serializers.CharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            return normalize_phone(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0]) from exc


class MembershipSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    capabilities = serializers.SerializerMethodField()

    class Meta:
        model = Membership
        fields = ["id", "user", "role", "capabilities", "joined_at"]
        read_only_fields = fields

    def get_capabilities(self, obj: Membership) -> list[str]:
        return sorted(obj.capabilities)


class InviteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Invite
        fields = ["id", "phone", "role", "status", "created_at", "accepted_at"]
        read_only_fields = fields


class TeamSerializer(serializers.ModelSerializer):
    """A team as seen by one of its members."""

    member_count = serializers.SerializerMethodField()
    my_role = serializers.SerializerMethodField()
    my_capabilities = serializers.SerializerMethodField()
    leader = serializers.SerializerMethodField()

    class Meta:
        model = Team
        fields = [
            "id",
            "name",
            "description",
            "is_active",
            "leader",
            "member_count",
            "my_role",
            "my_capabilities",
            "created_at",
        ]
        read_only_fields = ["id", "is_active", "created_at"]

    def get_member_count(self, obj: Team) -> int:
        # Annotated by the viewset; fall back for single-object writes.
        annotated = getattr(obj, "member_count", None)
        return annotated if annotated is not None else obj.memberships.count()

    def get_leader(self, obj: Team) -> dict | None:
        leader = obj.leader
        return UserSerializer(leader).data if leader else None

    def _membership(self, obj: Team) -> Membership | None:
        request = self.context.get("request")
        return obj.membership_for(request.user) if request else None

    def get_my_role(self, obj: Team) -> str | None:
        membership = self._membership(obj)
        return membership.role if membership else None

    def get_my_capabilities(self, obj: Team) -> list[str]:
        membership = self._membership(obj)
        return sorted(membership.capabilities) if membership else []


class TeamWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Team
        fields = ["name", "description"]


class AddMemberSerializer(serializers.Serializer):
    """Adds by phone, so someone can be put on a crew before they sign up."""

    phone = PhoneField(max_length=20)
    role = serializers.ChoiceField(choices=ASSIGNABLE_ROLES, default=Role.MEMBER)


class SetRoleSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=ASSIGNABLE_ROLES)


class TransferLeadershipSerializer(serializers.Serializer):
    user_id = serializers.UUIDField(help_text="An existing member of this team.")


class AddMemberResultSerializer(serializers.Serializer):
    """Which of the two outcomes happened."""

    result = serializers.ChoiceField(choices=["added", "invited"])
    membership = MembershipSerializer(required=False)
    invite = InviteSerializer(required=False)
