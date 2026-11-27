from django.db import models
from django.contrib.auth.models import User


class StampDocument(models.Model):
    uploaded_at = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    stamp = models.ImageField(upload_to='stamps', verbose_name='Stamp_image', blank=True, null=True)

    def __str__(self):
        return f"StampDocument {self.id} uploaded at {self.uploaded_at}"


class VerifiedDocument(models.Model):
    document_file = models.FileField(upload_to='verified_documents/', db_index=True)
    document_type = models.CharField(max_length=50)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    verification_date = models.DateTimeField(auto_now_add=True)
    is_verified = models.BooleanField(default=False)
    prediction_status = models.CharField(max_length=20, default='unknown')
    delivery_email = models.EmailField(null=True, blank=True)
    # Extracted at Gate 2 and stored server-side so Gate 3a never trusts the client
    extracted_id_number = models.CharField(max_length=13, null=True, blank=True, db_index=True)

    def __str__(self):
        return f"Verified {self.document_type} on {self.verification_date.strftime('%Y-%m-%d')}"
