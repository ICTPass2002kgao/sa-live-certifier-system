# Review: Authenticated Media Serving — commit 905b39e (re-review)

## Prior Finding

**B1** (from review of commit e3bf912): `SuspiciousFileOperation` not caught in `except (FileNotFoundError, IOError)` on line 2118; staff user sending a path-traversal input received 400 instead of 403.

## Fix Verification

Commit 905b39e makes exactly two changes to `live_certifier/views.py`:

- **Line 24**: `from django.core.exceptions import SuspiciousOperation` added.
- **Line 2119**: except tuple extended to `(FileNotFoundError, IOError, SuspiciousOperation)`.

No other files were modified (`--stat` confirms 1 file, 2 insertions, 1 deletion). The fix matches the correction specified in the prior review exactly.

`SuspiciousFileOperation` inherits from `SuspiciousOperation`, so the broader parent catch is correct and covers all subclasses.

## All Task Requirements — Status

### Requirement 1 — `serve_protected_media` view (views.py lines 2047–2119)

- `@login_required` decorator present (line 2047). Unauthenticated requests redirect to `LOGIN_URL = '/admin/login/'`; this was accepted in the prior review as correct.
- `verified_documents/` branch: non-staff hits `VerifiedDocument.objects.get(document_file=path)`; DoesNotExist and ownership mismatch both return `HttpResponseForbidden`. Staff proceeds directly to `storage.open()`. ✓
- `stamps/` branch: non-staff returns `HttpResponseForbidden` immediately; staff proceeds to `storage.open()`. ✓
- Storage backend: `VerifiedDocument._meta.get_field('document_file').storage` and `StampDocument._meta.get_field('stamp').storage` resolve to `EncryptedFileSystemStorage`. Files opened via model storage field (not `django.views.static.serve` or raw `open()`). ✓
- All failure paths return `HttpResponseForbidden` (403). `except (FileNotFoundError, IOError, SuspiciousOperation)` now covers storage-level failures including path-traversal. ✓
- `Content-Disposition: inline` set for `application/pdf`, `image/jpeg`, `image/png`, `image/gif`, `image/webp`. ✓
- `Content-Type` set via `mimetypes.guess_type(path)`; falls back to `application/octet-stream`. ✓

### Requirement 2 — URL pattern in live_certifier/urls.py

`path('media/<path:path>', views.serve_protected_media, name='protected_media')` is the first entry in `urlpatterns`, before all web_patterns and api_v1_patterns. ✓

### Requirement 3 — static(settings.MEDIA_URL) removed

No `static(settings.MEDIA_URL, ...)` call in `live_certifier/urls.py` or `livecertifier/urls.py`. Comment at line 51 of `urls.py` confirms intentional absence. ✓

### Requirement 4 — settings.py comment near MEDIA_ROOT

`livecertifier/settings.py` lines 143–146:
```python
MEDIA_URL = '/media/'
# Media files are served through serve_protected_media view (live_certifier/views.py),
# not via whitenoise or static(). Whitenoise is NOT configured to serve MEDIA_ROOT.
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')
```
✓

### Requirement 5 — `python manage.py check` exits 0

Commit message records: `python manage.py check -> System check identified no issues (0 silenced)`. ✓

## Blockers

None. Prior B1 is resolved.
