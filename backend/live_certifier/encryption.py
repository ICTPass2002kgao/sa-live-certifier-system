"""
At-rest encryption utilities for the SA Live Certifier system.

Two Fernet instances are created at import time:
  file_fernet  — encrypts/decrypts file bytes (FILE_ENCRYPTION_KEY)
  field_fernet — encrypts/decrypts database field values (FIELD_ENCRYPTION_KEY)

In production (DJANGO_ENV=production) a missing key is a hard error.
In development a new key is generated on-the-fly and a warning is printed.
"""

import base64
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

    env = os.environ.get('DJANGO_ENV', 'development')
    if env == 'production':
        raise RuntimeError(
            f"[encryption] Required environment variable '{key_env_var}' is not set. "
            "Run 'python manage.py generate_encryption_keys' to generate keys and add "
            "them to your Railway environment variables."
        )

    # Development fallback — generate a throwaway key so the app still starts.
    new_key = Fernet.generate_key()
    warnings.warn(
        f"[encryption] '{key_env_var}' is not set. Generated a temporary key for this "
        "process only. Data encrypted now will NOT be readable after a restart. "
        "Run 'python manage.py generate_encryption_keys' and set the variable.",
        stacklevel=2,
    )
    return Fernet(new_key)


# Module-level singletons — imported by storage.py and models.py
file_fernet: Fernet = get_fernet('FILE_ENCRYPTION_KEY')
field_fernet: Fernet = get_fernet('FIELD_ENCRYPTION_KEY')


# ---------------------------------------------------------------------------
# File helpers (used by EncryptedFileSystemStorage)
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
    """Encrypt a string and return a URL-safe base64 string safe for CharField storage."""
    ciphertext = field_fernet.encrypt(value.encode('utf-8'))
    return base64.urlsafe_b64encode(ciphertext).decode('ascii')


def decrypt_str(value: str) -> str:
    """Decrypt a base64-encoded ciphertext string back to plaintext."""
    ciphertext = base64.urlsafe_b64decode(value.encode('ascii'))
    return field_fernet.decrypt(ciphertext).decode('utf-8')
