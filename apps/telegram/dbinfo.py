"""Describe the database a process is attached to.

The bot and the API are separate processes that each read ``.env`` once at
startup. Change ``DATABASE_URL`` and restart only one of them and they end up on
different databases: the API writes a login session the bot cannot find, and the
bot answers as though the deep link were unknown. Nothing errors, so the only
symptom is a login that never completes.

Both Telegram commands print this on startup so the mismatch is visible.
"""

from django.db import connection


def describe_database() -> str:
    """One line identifying the current database, with no credentials in it."""
    settings_dict = connection.settings_dict
    engine = settings_dict["ENGINE"].rsplit(".", 1)[-1]
    name = settings_dict.get("NAME") or "?"
    host = settings_dict.get("HOST")

    if not host:
        return f"{engine}:{name}"

    port = settings_dict.get("PORT")
    target = f"{host}:{port}" if port else host
    return f"{engine}://{target}/{name}"
