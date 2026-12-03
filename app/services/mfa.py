"""Multi-factor authentication: RFC 6238 time-based one-time passwords (Google/Microsoft Authenticator, Authy, ...), standard library only.

* The shared secret is stored ENCRYPTED (Fernet, key from the same protected key file as the e-mail password) - never in clear text.
* A code can be used once (the last accepted time-step is stored), +/-1 step (30 s) of clock drift is tolerated.
* 8 single-use recovery codes are stored as salted hashes.
"""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from urllib.parse import quote

from werkzeug.security import check_password_hash, generate_password_hash

STEP = 30
DIGITS = 6


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _code(secret_b32, counter):
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8), casefold=True)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    return str((struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** DIGITS)).zfill(DIGITS)


def totp_now(secret_b32, at=None):
    return _code(secret_b32, int((at if at is not None else time.time()) // STEP))


def verify(secret_b32, code, last_step=0, at=None, window=1):
    """Returns the accepted time-step (int) or None. A step <= last_step is refused (a code cannot be replayed)."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != DIGITS:
        return None
    now_step = int((at if at is not None else time.time()) // STEP)
    for step in range(now_step - window, now_step + window + 1):
        if step > last_step and hmac.compare_digest(_code(secret_b32, step), code):
            return step
    return None


def otpauth_uri(secret_b32, username, issuer):
    return "otpauth://totp/%s:%s?secret=%s&issuer=%s&algorithm=SHA1&digits=%d&period=%d" % (quote(issuer), quote(username), secret_b32, quote(issuer), DIGITS, STEP)


# ---- secret encryption (same protected key file as services/mail.py)
def _fernet():
    from .mail import _fernet as f
    return f()


def encrypt_secret(secret_b32):
    return _fernet().encrypt(secret_b32.encode()).decode()


def decrypt_secret(token):
    return _fernet().decrypt(token.encode()).decode()


# ---- recovery codes
def make_recovery_codes(n=8):
    plain = ["%s-%s" % (secrets.token_hex(2), secrets.token_hex(2)) for _ in range(n)]
    return plain, json.dumps([generate_password_hash(c) for c in plain])


def consume_recovery(stored_json, code):
    """Returns the new JSON list without the used code, or None when the code is not valid."""
    code = (code or "").strip().lower()
    try:
        hashes = json.loads(stored_json or "[]")
    except ValueError:
        return None
    for i, h in enumerate(hashes):
        if check_password_hash(h, code):
            return json.dumps(hashes[:i] + hashes[i + 1:])
    return None
