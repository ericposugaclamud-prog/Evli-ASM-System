"""Company logo for asset tags (bottom-left). The uploaded image is re-encoded as PNG with Pillow, which also rejects anything that is not a real image."""
import os

from PIL import Image, UnidentifiedImageError

MAX_BYTES = 2 * 1024 * 1024


class LogoError(ValueError):
    pass


def logo_path(upload_dir):
    return os.path.join(upload_dir, "branding", "company_logo.png")


def _trim(im):
    """Cut transparent or white margins so the logo fills its box on the tag."""
    px = im.load()
    w, h = im.size
    solid = Image.new("L", (w, h))
    sp = solid.load()
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            sp[x, y] = 255 if a > 10 and not (r > 245 and g > 245 and b > 245) else 0
    box = solid.getbbox()
    if not box:
        return im
    pad = max(1, int(min(w, h) * 0.01))
    return im.crop((max(0, box[0] - pad), max(0, box[1] - pad), min(w, box[2] + pad), min(h, box[3] + pad)))


def save_logo(raw, upload_dir):
    if len(raw) > MAX_BYTES:
        raise LogoError("The logo is larger than 2 MB.")
    try:
        im = Image.open(__import__("io").BytesIO(raw))
        if im.format not in ("PNG", "JPEG"):
            raise LogoError("Use a PNG or JPG image for the logo.")
        im = im.convert("RGBA")
    except (UnidentifiedImageError, OSError):
        raise LogoError("That file is not a readable PNG or JPG image.")
    im = _trim(im)
    im.thumbnail((800, 800))
    p = logo_path(upload_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    im.save(p, "PNG", optimize=True)
    return im.size


def remove_logo(upload_dir):
    try:
        os.remove(logo_path(upload_dir))
    except FileNotFoundError:
        pass
