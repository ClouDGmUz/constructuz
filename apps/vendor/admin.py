from django.contrib import admin

from .models import TeamLicence


@admin.register(TeamLicence)
class TeamLicenceAdmin(admin.ModelAdmin):
    """Read-only: licences come only from the hub, signed. Editing one here
    would not change what the paywall decides anyway, since it re-verifies the
    token, so the form would only mislead."""

    list_display = ["team", "account_id", "plan", "status", "valid_until", "serial", "updated_at"]
    search_fields = ["team__name", "account_id"]
    readonly_fields = [f.name for f in TeamLicence._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
