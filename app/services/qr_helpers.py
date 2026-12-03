"""Small wrapper so routes render a QR code to inline SVG without importing the QR encoder everywhere."""
from .. import qr as _qr


def svg(text, border=2):
    return _qr.to_svg(text, border=border)
