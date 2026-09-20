"""Message bodies are a whitelist of placeholders, nothing more.

The label used in the admin — ``{{ first_name }}`` — is reimplemented here
rather than borrowing Django's template engine on purpose: an SMS is a single
line of plain text, and a body cannot be allowed to grow ``{% for %}`` loops or
attribute lookups just because the engine understands them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: ``{{ name }}`` with surrounding whitespace tolerated.
PLACEHOLDER_RE = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")


class SmsTemplateError(Exception):
    """A body could not be rendered: a placeholder had no value, or vice versa."""

    code = "sms_template_error"


def extract_variables(body: str) -> list[str]:
    """Every distinct placeholder name used in ``body``, sorted."""
    return sorted(set(PLACEHOLDER_RE.findall(body or "")))


def render_body(body: str, context: Mapping[str, object]) -> str:
    """Substitute ``{{ name }}`` from ``context``.

    A placeholder with no value is an error, not an empty string: a template
    saying ``Dear {{ name }}`` must never quietly send as ``Dear ``.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in context:
            raise SmsTemplateError(f"No value supplied for '{{{{ {name} }}}}'.")
        value = context[name]
        return "" if value is None else str(value)

    return PLACEHOLDER_RE.sub(replace, body or "")
