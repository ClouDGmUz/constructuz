"""Register, inspect, or remove the Telegram webhook."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.telegram.client import TelegramError, get_bot
from apps.telegram.dbinfo import describe_database


class Command(BaseCommand):
    help = "Manage the Telegram webhook (set / info / delete)."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["set", "info", "delete"])
        parser.add_argument(
            "--base-url",
            default=settings.TELEGRAM_WEBHOOK_BASE_URL,
            help="Public HTTPS origin of this API, e.g. https://api.example.com",
        )

    def handle(self, *args, **options):
        bot = get_bot()
        action = options["action"]

        try:
            if action == "info":
                self.stdout.write(self.style.SUCCESS(str(bot.get_webhook_info())))
                return

            if action == "delete":
                bot.delete_webhook()
                self.stdout.write(self.style.SUCCESS("Webhook deleted."))
                return

            base = (options["base_url"] or "").rstrip("/")
            if not base:
                raise CommandError("Set TELEGRAM_WEBHOOK_BASE_URL or pass --base-url.")
            if not base.startswith("https://"):
                raise CommandError("Telegram only delivers webhooks over HTTPS.")
            if not settings.TELEGRAM_WEBHOOK_SECRET:
                raise CommandError("TELEGRAM_WEBHOOK_SECRET must be set.")

            url = f"{base}/api/v1/telegram/webhook/{settings.TELEGRAM_WEBHOOK_SECRET}/"
            bot.set_webhook(url, secret_token=settings.TELEGRAM_WEBHOOK_SECRET)
            self.stdout.write(f"database: {describe_database()}")
            self.stdout.write(self.style.SUCCESS(f"Webhook set to {url}"))
        except TelegramError as exc:
            raise CommandError(str(exc)) from exc
