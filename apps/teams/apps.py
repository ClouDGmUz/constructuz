from django.apps import AppConfig


class TeamsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.teams"
    label = "teams"

    def ready(self):
        # Connects the receiver that attaches pending invites on first sign-in.
        from . import signals  # noqa: F401
