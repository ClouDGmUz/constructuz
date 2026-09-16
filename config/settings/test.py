"""Test settings: fast hashing, in-memory DB, no throttling."""

from .base import *  # noqa: F401,F403
from .base import BASE_DIR, REST_FRAMEWORK

DEBUG = False
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
        "ATOMIC_REQUESTS": True,
    }
}

REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"] = ()
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
MEDIA_ROOT = BASE_DIR / "test-media"

# Deterministic Telegram config; the bot client itself is patched in tests.
TELEGRAM_BOT_TOKEN = "123456:test-token"  # noqa: S105 - not a real credential
TELEGRAM_BOT_USERNAME = "test_login_bot"
TELEGRAM_WEBHOOK_SECRET = "test-webhook-secret"  # noqa: S105
TELEGRAM_REQUIRE_SECRET_HEADER = True
DEFAULT_PHONE_REGION = "UZ"
