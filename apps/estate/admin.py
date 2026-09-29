from django.contrib import admin

from .models import Building, Layout, LayoutRoom, Reservation, Sale, Site, Unit


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ["name", "team", "district", "archived_at"]
    list_select_related = ["team"]
    search_fields = ["name", "team__name"]
    autocomplete_fields = ["team"]
    readonly_fields = ["created_by", "created_at", "updated_at"]


@admin.register(Building)
class BuildingAdmin(admin.ModelAdmin):
    list_display = ["name", "site", "floors", "stage", "currency", "archived_at"]
    list_filter = ["stage", "currency"]
    list_select_related = ["site"]
    search_fields = ["name", "site__name", "team__name"]
    readonly_fields = ["team", "created_by", "created_at", "updated_at"]


class LayoutRoomInline(admin.TabularInline):
    model = LayoutRoom
    extra = 0


@admin.register(Layout)
class LayoutAdmin(admin.ModelAdmin):
    list_display = ["name", "team", "rooms_count", "area", "archived_at"]
    list_select_related = ["team"]
    search_fields = ["name", "team__name"]
    inlines = [LayoutRoomInline]


@admin.register(Unit)
class UnitAdmin(admin.ModelAdmin):
    list_display = ["number", "building", "floor", "kind", "area", "withheld", "archived_at"]
    list_filter = ["kind", "withheld"]
    list_select_related = ["building__site"]
    search_fields = ["number", "building__name"]
    readonly_fields = ["team", "created_at", "updated_at"]


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    """Read-only: holds are placed and cancelled through the API, under the home's lock."""

    list_display = ["unit", "client", "reserved_until", "cancelled_at"]
    list_select_related = ["unit__building", "client"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    """Read-only: a contract writes a payment schedule, which the admin would skip."""

    list_display = ["unit", "client", "signed_on", "price", "currency", "cancelled_at"]
    list_select_related = ["unit__building", "client"]
    search_fields = ["number", "client__name", "unit__number"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
