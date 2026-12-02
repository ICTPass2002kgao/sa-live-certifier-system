"""
Encrypted file system storage backend.

Drop-in replacement for Django's FileSystemStorage that transparently
encrypts files on write and decrypts on read using Fernet symmetric
encryption (cryptography package, already installed via pyhanko).

Legacy files written before this change (unencrypted bytes) are served
as-is when decryption fails with InvalidToken, ensuring backward
compatibility.
"""

from cryptography.fernet import InvalidToken
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage

from live_certifier.encryption import decrypt_bytes, encrypt_bytes


class EncryptedFileSystemStorage(FileSystemStorage):
    """FileSystemStorage that encrypts on save and decrypts on open."""

    def _save(self, name: str, content) -> str:
        """Encrypt content bytes before writing to disk."""
        raw = content.read()
        encrypted = encrypt_bytes(raw)
        return super()._save(name, ContentFile(encrypted))

    def _open(self, name: str, mode: str = 'rb'):
        """Decrypt file bytes after reading from disk.

        Falls back to raw bytes for legacy unencrypted files.
        """
        f = super()._open(name, mode)
        raw = f.read()
        try:
            decrypted = decrypt_bytes(raw)
        except InvalidToken:
            # Legacy file written before encryption was introduced — serve as-is.
            decrypted = raw
        return ContentFile(decrypted)
