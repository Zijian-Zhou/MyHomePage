"""Encryption at rest for API keys and tokens.

``EncryptedTextField`` stores ``enc:v1:<Fernet token>`` in the database and gives the
application the plain value. Fernet = AES-128-CBC + HMAC-SHA256 with a random IV, so
the same secret encrypts differently every time and any tampering is detected.

Key: HKDF-SHA256 over ``FIELD_ENCRYPTION_KEY`` (environment) or, when that is not set,
``SECRET_KEY``. For rotation the previous values can still decrypt: every
``SECRET_KEY_FALLBACKS`` entry, ``FIELD_ENCRYPTION_OLD_KEYS`` and - once a dedicated
``FIELD_ENCRYPTION_KEY`` is introduced - ``SECRET_KEY`` itself. New writes always use
the current key.

Values without the ``enc:v1:`` prefix are legacy plain text and are read as they are
(the migration encrypts them). A value that cannot be decrypted with any known key
(e.g. a backup restored on a server with a different SECRET_KEY) reads as empty and
has to be entered again.
"""
import logging

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db import models
import base64

logger = logging.getLogger(__name__)

PREFIX = 'enc:v1:'
_HKDF_SALT = b'myHomePage.field-encryption'
_HKDF_INFO = b'fernet-v1'
_cache = {}


def _derive(secret):
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=_HKDF_SALT, info=_HKDF_INFO).derive(
        str(secret).encode('utf-8'))
    return base64.urlsafe_b64encode(key)


def _secrets():
    primary = (getattr(settings, 'FIELD_ENCRYPTION_KEY', '') or '').strip() or settings.SECRET_KEY
    older = list(getattr(settings, 'FIELD_ENCRYPTION_OLD_KEYS', []) or [])
    older += list(getattr(settings, 'SECRET_KEY_FALLBACKS', []) or [])
    if primary != settings.SECRET_KEY:
        older.append(settings.SECRET_KEY)
    ordered = []
    for secret in [primary] + older:
        if secret and secret not in ordered:
            ordered.append(secret)
    return tuple(ordered)


def _fernet():
    secrets = _secrets()
    fernet = _cache.get(secrets)
    if fernet is None:
        fernet = MultiFernet([Fernet(_derive(s)) for s in secrets])
        _cache.clear()
        _cache[secrets] = fernet
    return fernet


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(value):
    if value is None or value == '' or is_encrypted(value):
        return value
    return PREFIX + _fernet().encrypt(str(value).encode('utf-8')).decode('ascii')


def decrypt(value):
    if not is_encrypted(value):
        return value
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode('ascii')).decode('utf-8')
    except (InvalidToken, ValueError):
        logger.warning('An encrypted field could not be decrypted with the configured keys; treating it as empty.')
        return ''


class EncryptedTextField(models.TextField):
    """A text column whose value is encrypted in the database (see module docstring)."""

    description = 'Text encrypted at rest (Fernet)'

    def from_db_value(self, value, expression, connection):
        return decrypt(value)

    def to_python(self, value):
        # Also used by loaddata: backups carry the ciphertext.
        return decrypt(super().to_python(value))

    def get_prep_value(self, value):
        return encrypt(super().get_prep_value(value))

    def formfield(self, **kwargs):
        from django import forms
        kwargs.setdefault('widget', forms.TextInput)
        return super().formfield(**kwargs)


def encrypted_field_names(model):
    return [f.name for f in model._meta.concrete_fields if isinstance(f, EncryptedTextField)]
