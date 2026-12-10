"""
At-rest encryption utilities for the SA Live Certifier system.

Two Fernet instances are created at import time:
  file_fernet  — encrypts/decrypts file bytes (FILE_ENCRYPTION_KEY)
  field_fernet — encrypts/decrypts database field values (FIELD_ENCRYPTION_KEY)

In production (DJANGO_ENV=production) a missing key is a hard error.
In development a new key is generated on-the-fly and a warning is printed.
"""

import os
import warnings

from cryptography.fernet import Fernet


def get_fernet(key_env_var: str) -> Fernet:
    """Return a Fernet instance keyed by the named environment variable.

    Raises RuntimeError in production when the variable is absent.
    In development, generates a temporary key and prints a warning.
    """
    raw_key = os.environ.get(key_env_var)
    if raw_key:
        return Fernet(raw_key.encode() if isinstance(raw_key, str) else raw_key)

    env = os.environ.get('DJANGO_ENV', '')
    if env == 'development':
        # Development fallback — generate a throwaway key so the app still starts.
        new_key = Fernet.generate_key()
        warnings.warn(
            f"[encryption] '{key_env_var}' is not set. Generated a temporary key for this "
            "process only. Data encrypted now will NOT be readable after a restart. "
            "Run 'python manage.py generate_encryption_keys' and set the variable.",
            stacklevel=2,
        )
        return Fernet(new_key)

    raise RuntimeError(
        f"[encryption] Required environment variable '{key_env_var}' is not set. "
        "Run 'python manage.py generate_encryption_keys' to generate keys and add "
        "them to your Railway environment variables."
    )


# Module-level singletons — imported by storage.py and models.py
file_fernet: Fernet = get_fernet('FILE_ENCRYPTION_KEY')
field_fernet: Fernet = get_fernet('FIELD_ENCRYPTION_KEY')


# ---------------------------------------------------------------------------
# File helpers (used by EncryptedFirebaseStorage)
# ---------------------------------------------------------------------------

def encrypt_bytes(data: bytes) -> bytes:
    """Encrypt raw bytes with file_fernet."""
    return file_fernet.encrypt(data)


def decrypt_bytes(data: bytes) -> bytes:
    """Decrypt raw bytes with file_fernet."""
    return file_fernet.decrypt(data)


# ---------------------------------------------------------------------------
# Field helpers (used by EncryptedCharField)
# ---------------------------------------------------------------------------

def encrypt_str(value: str) -> str:
    """Encrypt a string and return an ASCII-safe token for CharField storage.

    Fernet.encrypt() already returns a URL-safe base64 token, so no additional
    encoding is needed.  A 254-char input produces ~420 chars, which fits within
    max_length=512.
    """
    return field_fernet.encrypt(value.encode('utf-8')).decode('ascii')


def decrypt_str(value: str) -> str:
    """Decrypt a Fernet token string back to plaintext."""
    return field_fernet.decrypt(value.encode('ascii')).decode('utf-8')
