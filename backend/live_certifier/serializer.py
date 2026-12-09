
from rest_framework import serializers
from .models import StampDocument
class StampDocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = StampDocument
        fields = ['stamp','uploaded_at']