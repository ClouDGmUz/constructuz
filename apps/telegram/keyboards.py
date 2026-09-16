"""Reply markup payloads sent to Telegram."""


def share_contact_keyboard(button_text: str = "📱 Share my phone number") -> dict:
    """A one-shot keyboard whose only button returns the user's verified contact."""
    return {
        "keyboard": [[{"text": button_text, "request_contact": True}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
        "input_field_placeholder": "Tap the button below",
    }


def remove_keyboard() -> dict:
    return {"remove_keyboard": True}
