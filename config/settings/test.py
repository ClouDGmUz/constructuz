"""Test settings: fast hashing, in-memory DB, no throttling."""

from .base import *  # noqa: F401,F403
from .base import BASE_DIR, REST_FRAMEWORK, env

DEBUG = False
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Fixed, so the suite is self-contained.
#
# base.py reads SECRET_KEY from the environment or a .env, which is right for
# every real deployment and wrong here: it made a test run depend on whoever
# ran it already having a .env on disk. It passed on a laptop and failed the
# moment CI checked out a bare tree. Nothing signed with this key outlives the
# process that made it.
SECRET_KEY = "test-secret-key-not-used-outside-the-suite"  # noqa: S105

# SQLite in memory by default, so a local run costs nothing to set up.
#
# CI sets TEST_DATABASE_URL to a real Postgres, and so can you. That run is the
# one that means something: several guarantees in this codebase are only as
# good as the engine enforcing them — the partial unique indexes on clients and
# cashboxes, the check constraints that hold both sign conventions, and the
# ``select_for_update(skip_locked=True)`` the outbox workers share a queue
# with. SQLite will happily agree with all of it and prove none of it.
_test_database_url = env("TEST_DATABASE_URL", default="")

if _test_database_url:
    DATABASES = {"default": env.db_url_config(_test_database_url)}
    DATABASES["default"]["ATOMIC_REQUESTS"] = True
else:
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
