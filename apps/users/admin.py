from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.utils.translation import gettext_lazy as _

from .models import PhoneLoginSession, User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ["-date_joined"]
    list_display = ["phone", "telegram_username", "full_name", "is_phone_verified", "is_staff"]
    list_filter = ["is_phone_verified", "is_staff", "is_superuser", "is_active"]
    search_fields = ["phone", "email", "first_name", "last_name", "telegram_username"]
    readonly_fields = ["date_joined", "last_login", "updated_at", "telegram_id"]
    fieldsets = (
        (None, {"fields": ("phone", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name", "email")}),
        (_("Telegram"), {"fields": ("telegram_id", "telegram_username", "is_phone_verified")}),
        (
            _("Permissions"),
            {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")},
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined", "updated_at")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("phone", "password1", "password2", "is_staff", "is_superuser"),
            },
        ),
    )


@admin.register(PhoneLoginSession)
class PhoneLoginSessionAdmin(admin.ModelAdmin):
    list_display = ["phone", "mode", "status", "attempts", "created_at", "expires_at"]
    list_filter = ["mode", "status"]
    search_fields = ["phone", "nonce", "telegram_id"]
    readonly_fields = [f.name for f in PhoneLoginSession._meta.fields]

    def has_add_permission(self, request):
        return False
