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

# SMS stays on the console provider so tests never touch the network. The Eskiz
# credentials are set only so a provider test can construct it without patching
# settings; its transport is patched in the test itself.
SMS_DEFAULT_PROVIDER = "console"
SMS_ESKIZ_EMAIL = "test@example.com"
SMS_ESKIZ_PASSWORD = "test-password"  # noqa: S105 - not a real credential
SMS_ESKIZ_FROM = "TEST"

# The paywall is off by default here so that tests of everything else do not
# have to seed a price list. The billing tests turn it back on explicitly with
# `override_settings(BILLING_ENFORCED=True)`, which is also the only honest way
# to test a wall — a suite that never runs with it on proves nothing about it.
BILLING_ENFORCED = False
BILLING_WEBHOOK_SECRET = "test-billing-secret"  # noqa: S105 - not a real credential
BILLING_GRACE_DAYS = 3
