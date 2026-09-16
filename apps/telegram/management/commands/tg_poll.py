"""Long-poll Telegram instead of running a webhook.

Local development only: ``getUpdates`` needs no public HTTPS endpoint, so the
full login flow works against ``runserver``. Delete the webhook first
(``manage.py tg_webhook delete``) — Telegram refuses to serve both.
"""

import time

from django.core.management.base import BaseCommand, CommandError

from apps.telegram.client import TelegramError, get_bot
from apps.telegram.dbinfo import describe_database
from apps.telegram.handlers import handle_update


class Command(BaseCommand):
    help = "Poll Telegram for updates (development alternative to the webhook)."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=int, default=25)

    def handle(self, *args, **options):
        bot = get_bot()
        try:
            me = bot.get_me()
        except TelegramError as exc:
            raise CommandError(str(exc)) from exc

        # Printed so a bot pointed at a different database than the API is
        # obvious at a glance rather than looking like an unknown deep link.
        self.stdout.write(f"database: {describe_database()}")
        self.stdout.write(self.style.SUCCESS(f"Polling as @{me.get('username')} — Ctrl+C to stop"))
        offset = None
        while True:
            try:
                updates = bot.get_updates(offset=offset, timeout=options["timeout"])
            except TelegramError as exc:
                self.stderr.write(f"getUpdates failed: {exc}")
                time.sleep(3)
                continue

            for update in updates:
                offset = update["update_id"] + 1
                self.stdout.write(f"update {update['update_id']}")
                handle_update(update)
