import logging

from django.db import models
from django.contrib.auth.models import User

from live_certifier.encryption import decrypt_str, encrypt_str
from live_certifier.storage import EncryptedFirebaseStorage

logger = logging.getLogger('live_certifier')


class EncryptedCharField(models.CharField):
    """CharField that transparently encrypts on write and decrypts on read.

    The underlying column stores Fernet-encrypted, base64-encoded ciphertext.
    max_length is fixed at 512 to accommodate the ciphertext overhead.

    WARNING: These fields cannot be used in ORM filter/exclude/get queries.
    Fernet encryption is non-deterministic — the same plaintext produces a
    different ciphertext on every write, so an encrypted query value will never
    match any stored row.
    """

    def __init__(self, *args, **kwargs):
        kwargs['max_length'] = 512
        super().__init__(*args, **kwargs)

    def from_db_value(self, value, expression, connection):
        if value is None:
            return value
        try:
            return decrypt_str(value)
        except Exception:
            # Return raw value if it cannot be decrypted (e.g. legacy plaintext).
            logger.warning(
                "EncryptedCharField decryption failed — returning raw value. Check FIELD_ENCRYPTION_KEY."
            )
            return value

    def get_prep_value(self, value):
        if value is None:
            return value
        return encrypt_str(value)


class StampDocument(models.Model):
    uploaded_at  = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    stamp        = models.ImageField(
        upload_to='stamps',
        verbose_name='Stamp_image',
        blank=True,
        null=True,
        storage=EncryptedFirebaseStorage(),
    )

    # Address fields — uniquely identify each stamp's issuing office
    country      = models.CharField(max_length=100, default='South Africa')
    province     = models.CharField(max_length=100, blank=True, null=True)
    municipality = models.CharField(max_length=150, blank=True, null=True)
    postal_code  = models.CharField(max_length=10,  blank=True, null=True)

    class Meta:
        # Each combination of province + municipality + postal_code must be unique
        # (a single office has one stamp per location)
        constraints = [
            models.UniqueConstraint(
                fields=['province', 'municipality', 'postal_code'],
                name='unique_stamp_address'
            )
        ]

    @property
    def full_address(self):
        """Human-readable address label shown in dropdowns."""
        parts = [p for p in [self.municipality, self.province, self.postal_code, self.country] if p]
        return ', '.join(parts)

    def __str__(self):
        return f"Stamp {self.id} — {self.full_address}"


class VerifiedDocument(models.Model):
    document_file        = models.FileField(
        upload_to='verified_documents/',
        db_index=True,
        storage=EncryptedFirebaseStorage(),
    )
    document_type        = models.CharField(max_length=50)
    user                 = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    verification_date    = models.DateTimeField(auto_now_add=True)
    is_verified          = models.BooleanField(default=False)
    prediction_status    = models.CharField(max_length=20, default='unknown')
    delivery_email       = EncryptedCharField(
        null=True, blank=True,
        help_text="Encrypted. Cannot be used in ORM filter/exclude/get queries.",
    )
    extracted_id_number  = EncryptedCharField(
        null=True, blank=True,
        help_text="Encrypted. Cannot be used in ORM filter/exclude/get queries.",
    )
    face_verification_file = models.FileField(
        upload_to='verified_documents/', null=True, blank=True,
        help_text="File used for face recognition. Set to supporting ID for certificates.",
        storage=EncryptedFirebaseStorage(),
    )
    # Which stamp (office/address) was selected by the user at upload time
    stamp_document       = models.ForeignKey(
        StampDocument, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="The stamp address selected by the user during certification."
    )

    def __str__(self):
        return f"Verified {self.document_type} on {self.verification_date.strftime('%Y-%m-%d')}"
