from django.apps import AppConfig


class CashboxConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.cashbox"
    label = "cashbox"
    verbose_name = "Cashbox"

    def ready(self) -> None:
        from . import signals  # noqa: F401
