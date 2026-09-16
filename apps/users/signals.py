"""Signals emitted by the users app."""

import django.dispatch

# Sent when a phone number has been proven to belong to the account, i.e. after
# Telegram vouches for a shared contact. Receivers get `user` and `telegram_id`.
#
# A signal rather than a direct call so the Telegram app does not have to know
# which other apps care about a new account.
phone_confirmed = django.dispatch.Signal()
