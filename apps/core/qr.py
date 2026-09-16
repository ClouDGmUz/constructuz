"""QR rendering for the Telegram deep link.

SVG keeps the dependency to ``qrcode`` alone (no Pillow) and scales cleanly in
the browser, so the client can drop the string straight into an ``<img src>``.
"""

from __future__ import annotations

import base64
from io import BytesIO

import qrcode
import qrcode.image.svg


def svg_data_uri(payload: str) -> str:
    """Return ``payload`` encoded as a QR code in a ``data:image/svg+xml`` URI."""
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=10)
    buffer = BytesIO()
    image.save(buffer)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"
