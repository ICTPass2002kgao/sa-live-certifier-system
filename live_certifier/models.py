from django.db import models
from django.contrib.auth.models import User
# Create your models here.
class StampDocument(models.Model):
    uploaded_at=models.DateTimeField(auto_now=True,blank=True,null=True)
    stamp = models.ImageField(upload_to='stamps',verbose_name='Stamp_image',blank=True,null=True)

    def __str__(self):
        return f"StampDocument {self.id} uploaded at {self.uploaded_at}"
class VerifiedDocument(models.Model):
    document_file = models.FileField(upload_to='verified_documents/')
    document_type = models.CharField(max_length=50)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    verification_date = models.DateTimeField(auto_now_add=True)
    is_verified = models.BooleanField(default=False)  # Renamed field
    
    # NEW FIELD to track prediction outcomes
    prediction_status = models.CharField(max_length=20, default='unknown')  # e.g., 'correct', 'incorrect'

    def __str__(self):
        return f"Verified {self.document_type} on {self.verification_date.strftime('%Y-%m-%d')}"