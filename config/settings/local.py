"""Development settings."""

from .base import *  # noqa: F401,F403
from .base import INSTALLED_APPS, REST_FRAMEWORK, SECRET_KEY, env

DEBUG = True
ALLOWED_HOSTS = ["*"]

# Convenience only: production refuses to start on this value.
SECRET_KEY = SECRET_KEY or "django-insecure-local-development-only"  # noqa: S105

INSTALLED_APPS += ["django_extensions"] if env.bool("USE_DJANGO_EXTENSIONS", False) else []

REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"] = (
    "rest_framework.renderers.JSONRenderer",
    "rest_framework.renderers.BrowsableAPIRenderer",
)

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

CORS_ALLOW_ALL_ORIGINS = True

# Manual testing burns through the production phone_login limit in minutes.
REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"] = {
    **REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
    "phone_login": env("DEV_PHONE_LOGIN_RATE", default="1000/hour"),
}
