"""Encrypts the providers' API keys, so a database copy alone does not leak them.

The encryption key comes from SECRET_KEY. After SECRET_KEY changes the stored
keys cannot be read and have to be typed again in the admin.
"""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _fernet():
    digest = hashlib.sha256(f'blog.ai.provider-key:{settings.SECRET_KEY}'.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value):
    return _fernet().encrypt(value.encode()).decode() if value else ''


def decrypt(value):
    """The key, or '' when there is none or it cannot be read."""
    if not value:
        return ''
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        return ''
