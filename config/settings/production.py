"""Production settings.

Every secret is read through :func:`require`, which raises at import time rather
than letting the process boot with a placeholder. A missing bot token would
otherwise silently disable the only sign-in path.
"""

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401,F403
from .base import SMS_DEFAULT_PROVIDER, env

DEBUG = False

INSECURE_PLACEHOLDERS = {
    "",
    "change-me-generate-a-real-one",
    "django-insecure-change-me",
    "django-insecure-local-development-only",
    "dev-only-secret",
}


def require(name: str) -> str:
    """Return a non-empty, non-placeholder setting or refuse to start."""
    value = env(name, default="").strip()
    if value in INSECURE_PLACEHOLDERS:
        raise ImproperlyConfigured(
            f"{name} must be set to a real value in production "
            f"(got {'an empty value' if not value else 'a known placeholder'})."
        )
    return value


SECRET_KEY = require("SECRET_KEY")
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS")
if not ALLOWED_HOSTS or ALLOWED_HOSTS == ["*"]:
    raise ImproperlyConfigured("ALLOWED_HOSTS must name the real hostnames in production.")

# Telegram login is the only sign-in path, so it is mandatory here.
TELEGRAM_BOT_TOKEN = require("TELEGRAM_BOT_TOKEN")
TELEGRAM_BOT_USERNAME = require("TELEGRAM_BOT_USERNAME").lstrip("@")
TELEGRAM_WEBHOOK_SECRET = require("TELEGRAM_WEBHOOK_SECRET")
TELEGRAM_REQUIRE_SECRET_HEADER = True

# SMS is optional — the console provider is a valid choice — but choosing Eskiz
# in production without credentials would queue messages forever, so refuse to
# boot rather than discover that at the first send.
if SMS_DEFAULT_PROVIDER == "eskiz":
    SMS_ESKIZ_EMAIL = require("SMS_ESKIZ_EMAIL")
    SMS_ESKIZ_PASSWORD = require("SMS_ESKIZ_PASSWORD")
    SMS_ESKIZ_FROM = require("SMS_ESKIZ_FROM")

SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", True)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_HSTS_SECONDS = 60 * 60 * 24 * 365
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
X_FRAME_OPTIONS = "DENY"

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
