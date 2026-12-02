"""
Management command: generate_encryption_keys

Generates two fresh Fernet keys and prints instructions for adding them to
Railway environment variables.

Usage:
    python manage.py generate_encryption_keys
"""

from cryptography.fernet import Fernet
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Generate FILE_ENCRYPTION_KEY and FIELD_ENCRYPTION_KEY Fernet keys."

    def handle(self, *args, **options):
        file_key = Fernet.generate_key().decode()
        field_key = Fernet.generate_key().decode()

        self.stdout.write(self.style.SUCCESS("\n=== SA Live Certifier — Encryption Key Generator ===\n"))

        self.stdout.write("Add the following environment variables to your Railway project:\n")
        self.stdout.write(f"  FILE_ENCRYPTION_KEY={file_key}")
        self.stdout.write(f"  FIELD_ENCRYPTION_KEY={field_key}")

        self.stdout.write(
            "\nSteps:\n"
            "  1. Open your Railway project dashboard.\n"
            "  2. Go to your backend service → Variables.\n"
            "  3. Add FILE_ENCRYPTION_KEY and FIELD_ENCRYPTION_KEY with the values above.\n"
            "  4. Redeploy the service.\n"
        )

        self.stdout.write(
            self.style.WARNING(
                "\n⚠️  WARNING: Existing data will NOT be re-encrypted automatically.\n"
                "   Files and database fields written before these keys were set remain\n"
                "   in plaintext. The storage backend will serve them as-is (backward\n"
                "   compatibility mode). Only new writes are encrypted.\n"
                "   To encrypt legacy data, write a one-off migration script that reads\n"
                "   and re-saves each record.\n"
            )
        )
