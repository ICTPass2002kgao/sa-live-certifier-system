"""
Management command to upload the ONNX document-classifier model to Firebase Storage.

Usage:
    python manage.py upload_model              # upload the model
    python manage.py upload_model --check-only # verify the model exists (for CI/deploy gates)
"""

import os
import sys

from django.core.management.base import BaseCommand, CommandError

from live_certifier.storage import _get_firebase_bucket

LOCAL_MODEL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    '..', '..', 'model.onnx',
)
FIREBASE_MODEL_PATH = 'models/model.onnx'


class Command(BaseCommand):
    help = 'Upload the ONNX model to Firebase Storage, or check that it is already there.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--check-only',
            action='store_true',
            default=False,
            help='Only verify the model exists in Firebase Storage; do not upload.',
        )

    def handle(self, *args, **options):
        bucket = _get_firebase_bucket()
        blob = bucket.blob(FIREBASE_MODEL_PATH)

        if options['check_only']:
            if blob.exists():
                self.stdout.write('Model already in Firebase, skipping upload')
                raise SystemExit(0)
            else:
                raise CommandError(
                    f'Model not found in Firebase Storage at {FIREBASE_MODEL_PATH}. '
                    'Run "python manage.py upload_model" to upload it before deploying.'
                )

        # Normal upload mode.
        local_path = os.path.normpath(LOCAL_MODEL_PATH)
        if not os.path.exists(local_path):
            raise CommandError(f'Local model file not found: {local_path}')

        self.stdout.write(f'Uploading model.onnx to Firebase Storage...')
        blob.upload_from_filename(local_path, timeout=300)
        self.stdout.write(f'Upload complete: {FIREBASE_MODEL_PATH}')
        self.stdout.write(f'Final blob path: {blob.name}')
