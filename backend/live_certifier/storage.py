"""
Firebase Storage backend with at-rest Fernet encryption.

Files are encrypted before upload and decrypted after download.
The local filesystem is not used for permanent storage — all files
live in Firebase Storage under gs://live-certifier.firebasestorage.app.

Legacy files written to local disk before this change are served via
the fallback path using Django's default FileSystemStorage.
"""

import mimetypes
import os
import threading

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage
from django.utils.deconstruct import deconstructible
from google.api_core import retry as api_retry
from google.api_core import exceptions as google_exceptions

from live_certifier.encryption import decrypt_bytes, encrypt_bytes


_firebase_lock = threading.Lock()


def _get_firebase_bucket():
    """Return the initialised Firebase Storage bucket (singleton)."""
    import json
    import firebase_admin
    from firebase_admin import credentials, storage as fb_storage

    app_name = 'live_certifier_storage'
    with _firebase_lock:
        try:
            app = firebase_admin.get_app(app_name)
        except ValueError:
            # Support three ways to supply credentials:
            # 1. FIREBASE_CREDENTIALS_JSON — the full JSON string as an env var (Railway option B)
            # 2. FIREBASE_CREDENTIALS_PATH — path to the JSON file on disk
            # 3. Fallback — live-certifier-firebase.json next to manage.py (local dev)
            cred_json = os.environ.get('FIREBASE_CREDENTIALS_JSON', '')
            if cred_json.strip().startswith('{'):
                cred = credentials.Certificate(json.loads(cred_json))
            else:
                cred_path = os.environ.get(
                    'FIREBASE_CREDENTIALS_PATH',
                    os.path.join(settings.BASE_DIR, 'live-certifier-firebase.json'),
                )
                cred = credentials.Certificate(cred_path)
            app = firebase_admin.initialize_app(
                cred,
                {'storageBucket': os.environ.get(
                    'FIREBASE_STORAGE_BUCKET',
                    'live-certifier.firebasestorage.app',
                )},
                name=app_name,
            )
    return fb_storage.bucket(app=app)


@deconstructible
class EncryptedFirebaseStorage(Storage):
    """
    Django Storage backend that:
      1. Encrypts file bytes with Fernet before uploading to Firebase Storage.
      2. Downloads and decrypts transparently on open().
      3. Falls back to local FileSystemStorage for legacy unencrypted files.

    All Firebase calls carry an explicit timeout so a slow or stalled
    Google connection fails fast instead of blocking a Django request for
    the full 120 s default retry window.
    """

    # Hard deadline for every Firebase network call (seconds).
    _TIMEOUT = 30
    # Retry policy that respects the same deadline.
    _RETRY = api_retry.Retry(deadline=30)

    def __init__(self):
        self._local_fallback = FileSystemStorage()

    # ------------------------------------------------------------------
    # Core Storage interface
    # ------------------------------------------------------------------

    def save(self, name, content, max_length=None):
        """Seek to 0 before encrypting so partially-read streams upload fully."""
        if hasattr(content, 'seek'):
            content.seek(0)
        return super().save(name, content, max_length=max_length)

    def _save(self, name, content):
        """Encrypt and upload to Firebase Storage."""
        if hasattr(content, 'seek'):
            content.seek(0)
        raw = content.read()

        if not raw:
            raise ValueError(
                f"[EncryptedFirebaseStorage] Cannot save empty content for: {name}"
            )

        encrypted = encrypt_bytes(raw)
        content_type, _ = mimetypes.guess_type(name)

        bucket = _get_firebase_bucket()
        blob = bucket.blob(name)
        blob.upload_from_string(
            encrypted,
            content_type=content_type or 'application/octet-stream',
            timeout=self._TIMEOUT,
            retry=self._RETRY,
        )
        return name

    def _open(self, name, mode='rb'):
        """Download from Firebase Storage and decrypt."""
        bucket = _get_firebase_bucket()
        blob = bucket.blob(name)

        try:
            encrypted = blob.download_as_bytes(timeout=self._TIMEOUT)
        except google_exceptions.NotFound:
            # Blob not in Firebase — try local disk for pre-Firebase files.
            try:
                f = self._local_fallback._open(name, mode)
                raw = f.read()
                try:
                    return ContentFile(decrypt_bytes(raw))
                except InvalidToken:
                    return ContentFile(raw)
            except FileNotFoundError:
                raise FileNotFoundError(
                    f"File not found in Firebase or local storage: {name}"
                )

        try:
            decrypted = decrypt_bytes(encrypted)
        except InvalidToken:
            # Legacy blob stored before encryption was introduced.
            decrypted = encrypted

        return ContentFile(decrypted)

    def delete(self, name):
        """Delete from Firebase Storage."""
        bucket = _get_firebase_bucket()
        blob = bucket.blob(name)
        try:
            blob.delete(timeout=self._TIMEOUT)
        except Exception:
            pass

    def exists(self, name):
        """Return True if the blob exists in Firebase Storage."""
        bucket = _get_firebase_bucket()
        return bucket.blob(name).exists(timeout=self._TIMEOUT)

    def url(self, name):
        """
        Return the internal Django media URL.
        Files are served through serve_protected_media (auth-gated),
        never via a public Firebase URL.
        """
        return f"{settings.MEDIA_URL}{name}"

    def size(self, name):
        """Return the blob size in bytes."""
        bucket = _get_firebase_bucket()
        blob = bucket.blob(name)
        blob.reload(timeout=self._TIMEOUT)
        return blob.size

    def listdir(self, path):
        """List blobs under a path prefix."""
        bucket = _get_firebase_bucket()
        blobs = bucket.list_blobs(prefix=path, timeout=self._TIMEOUT)
        return [], [b.name for b in blobs]

    def get_available_name(self, name, max_length=None):
        """
        Always return the name as-is — Firebase blobs overwrite naturally.
        Never call exists() here: it costs a network round-trip and causes
        Django's deduplication loop to append random suffixes to names that
        already exist in the bucket.
        """
        return name
