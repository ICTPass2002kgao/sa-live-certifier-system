# SA Live Certifier — Security & Code Quality Review

**Reviewed:** backend/live_certifier/ + backend/livecertifier/settings.py + requirements.txt + railway.toml + nixpacks.toml  
**Date:** 2025  

---

## Executive Summary

The codebase has solid foundations — Fernet encryption for files and DB fields, authentication guards on staff endpoints, magic-byte file validation, and masked ID logging. However, several issues could expose PII, allow certification bypass, or cause production outages. The highest-priority items are: a raw SA ID number returned to any unauthenticated client in an error message, a CORS wildcard that activates silently in production when one env-var is missing, the InsightFace singleton that is not thread-safe under concurrent requests, dead/unreachable code inside `_open_doc_image`, and `tempfile.mktemp` race conditions.

---

## 1. SECURITY

### 1.1 Raw SA ID Number Leaked to Unauthenticated Clients
**Severity: HIGH**  
**File:** `live_certifier/views.py` lines 719–722

```python
f"❌ ID Mismatch: The ID on the document now ({server_extracted_id}) "
f"does not match the ID recorded when the document was uploaded "
f"({audit_record.extracted_id_number}). "
```

Both `server_extracted_id` and `audit_record.extracted_id_number` are full 13-digit SA ID numbers returned verbatim in the HTTP 400 response body from the public, unauthenticated `certify/` / `api/v1/certify/` endpoint. Any caller who submits a document and swaps it between predict and verify will receive both ID numbers in the error message. SA ID numbers contain date of birth, sex, and citizenship — their exposure is a POPIA violation.

**Fix:** Replace both variables with `_mask_id(str(...))` in that response string, the same way they are masked in the log at line 710.

---

### 1.2 Raw SA ID Numbers Leaked in Certificate Mismatch Error
**Severity: HIGH**  
**File:** `live_certifier/views.py` lines 1714–1715

```python
f"The ID number on your {document_type} ({cert_id}) "
f"does not match the ID number on your ID Card/Book ({id_from_id_card}).\n\n"
```

This response from the public `predict/` endpoint returns the full ID numbers from both the certificate and the ID card. Same POPIA risk as 1.1.

**Fix:** Mask both: `_mask_id(str(cert_id))` and `_mask_id(str(id_from_id_card))`.

---

### 1.3 Raw Exception Message Returned to Client in `verify` View
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` line 800

```python
{"message": f"An unexpected error occurred: {str(e)}"},
```

The outer except in the `verify` view returns `str(e)` directly. Firebase errors, file-system errors, and ONNX errors can include internal paths, bucket names, or service account details. The error is logged correctly at line 798; the response should be a generic message.

**Fix:** Return `{"message": "An unexpected error occurred. Please try again."}` and keep only the `logger.error` call.

---

### 1.4 Raw Exception in `upload_stamp` Error Response
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` line 1868 (approximately)

```python
{"message": f"❌ Failed to upload stamp: {e}"},
```

The exception string — which may contain Firebase paths or OS errors — is returned to the caller. `upload_stamp` is staff-only so the blast radius is smaller, but internal paths should not appear in HTTP responses.

**Fix:** Return a fixed string; log the detail.

---

### 1.5 CORS Wildcard Silently Active in Production
**Severity: HIGH**  
**File:** `livecertifier/settings.py` lines 202–209

```python
if DJANGO_ENV == 'production' and _cors_origins_env:
    CORS_ALLOWED_ORIGINS = [...]
    CORS_ALLOW_ALL_ORIGINS = False
else:
    CORS_ALLOW_ALL_ORIGINS = True   # ← also reached when env=production but var is empty
```

The else branch executes when `DJANGO_ENV=production` but `CORS_ALLOWED_ORIGINS` is not set. If that variable is ever missing from Railway, the server accepts cross-origin requests from any origin — including malicious ones — with no warning. The condition should be `if DJANGO_ENV != 'production'` for the permissive path, with an explicit error or at minimum a loud warning when in production without the variable set.

**Fix:**
```python
if DJANGO_ENV == 'production':
    if _cors_origins_env:
        CORS_ALLOWED_ORIGINS = [o.strip() for o in _cors_origins_env.split(',') if o.strip()]
        CORS_ALLOW_ALL_ORIGINS = False
    else:
        import warnings
        warnings.warn("CORS_ALLOWED_ORIGINS is not set in production — CORS is DISABLED (all origins blocked).")
        CORS_ALLOW_ALL_ORIGINS = False
        CORS_ALLOWED_ORIGINS = []
else:
    CORS_ALLOW_ALL_ORIGINS = True
```

---

### 1.6 stamp_id IDOR: User Can Select Any Stamp
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` line 740

```python
stamp_path = get_default_stamp_path(stamp_id=audit_record.stamp_document_id or stamp_id)
```

`stamp_id` comes directly from the POST body (line 630). When the audit record has no `stamp_document_id` stored (e.g. older records, or records where `predict_document` was called without a valid stamp selection), any unauthenticated user can certify their document with any stamp by supplying `stamp_id=<id>`. An attacker can enumerate stamp IDs (they are small integers) to pick whatever office address they want to appear on the certified PDF.

**Fix:** Remove the user-supplied `stamp_id` from the `verify` view entirely. The correct stamp should come only from `audit_record.stamp_document`, set at predict time by the authenticated workflow. If `audit_record.stamp_document_id` is None, fall back to the latest DB stamp — not to a caller-supplied value.

---

### 1.7 Stamp URL Returned in `upload_stamp` Response (Internal Firebase URL)
**Severity: LOW**  
**File:** `live_certifier/views.py` line 1862

```python
"stamp_path": new_stamp.stamp.url,
```

The URL returned is the internal media URL (`/media/stamps/<name>`), which the `serve_protected_media` view will then gate with `@login_required`. This is acceptable, but the response includes the storage path of the stamp, which reveals naming conventions. Consider omitting `stamp_path` or returning only the stamp ID (already returned).

---

### 1.8 DEBUG Default Is True
**Severity: HIGH**  
**File:** `livecertifier/settings.py` line 32

```python
DEBUG = os.environ.get('DEBUG', 'True') == 'True'
```

The default is `'True'`. If `DEBUG` is not explicitly set in Railway's environment variables, Django runs in debug mode in production, which exposes full stack traces (including local variable values, which may contain decrypted PII) in HTML error pages returned to any HTTP client.

**Fix:** Change the default to `'False'`:
```python
DEBUG = os.environ.get('DEBUG', 'False') == 'True'
```

---

### 1.9 `audit_list` Response Includes `delivery_email` Without Encryption Note
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 2023 (audit_list)

```python
'delivery_email': r.delivery_email,
```

`delivery_email` is an `EncryptedCharField`. When accessed via the ORM, `from_db_value` decrypts it, so the plaintext email is serialized into the JSON API response. This is by design for a staff-only endpoint, but it means the email is transmitted in plaintext JSON over the network. Confirm TLS is enforced (it is, via `SECURE_SSL_REDIRECT` in production) and ensure the endpoint's SessionAuthentication does not allow unauthenticated access — the `@login_required` + `@staff_member_required` decorators look correct.

---

### 1.10 `generate_audit_pdf` Passes `audit_reports` QuerySet (All Records) to Template with No Pagination
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 1950–1972

```python
audit_reports = VerifiedDocument.objects.all().order_by('-verification_date')
```

This passes every record to xhtml2pdf. At scale this will exhaust memory and produce a timeout-500 to the user. Additionally, the error path at line 1972 returns raw HTML in the response body:

```python
return HttpResponse('We had some errors <pre>' + html + '</pre>')
```

The `html` string contains all decrypted email addresses from the audit report as rendered HTML. If xhtml2pdf fails, that PII-containing HTML is returned as the HTTP response.

**Fix:** Replace the error path with a simple error message. Add a date-range filter or hard limit to the query.

---

### 1.11 `SECURE_PROXY_SSL_HEADER` Not Set
**Severity: MEDIUM**  
**File:** `livecertifier/settings.py`

Railway terminates TLS at a proxy and forwards requests over HTTP to Gunicorn. Without `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')`, Django cannot determine the original scheme, so `request.is_secure()` always returns False, and `SECURE_SSL_REDIRECT` redirects into an infinite loop (or is effectively disabled). Railway sets `X-Forwarded-Proto`.

**Fix:** Add to the production block:
```python
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
```

---

### 1.12 `predict/` and `certify/` Carry No CSRF on Web Routes
**Severity: LOW**  
**File:** `live_certifier/urls.py` lines 15, 17 / `live_certifier/views.py`

The `@api_view` decorator from DRF uses `SessionAuthentication`, which enforces CSRF when a session cookie is present. For the browser-based flow (non-API routes at `/predict/` and `/certify/`), this works correctly. The public API routes at `/api/v1/predict/` and `/api/v1/certify/` are exempt from CSRF by design (token-authenticated). No change required, but worth noting explicitly.

---

## 2. ENCRYPTION

### 2.1 Encryption Keys Default to `development` Even on Railway Without `DJANGO_ENV`
**Severity: HIGH**  
**File:** `live_certifier/encryption.py` lines 24–34

```python
env = os.environ.get('DJANGO_ENV', 'development')
if env == 'production':
    raise RuntimeError(...)
# else: generate a throwaway key
```

If Railway's environment variables include `FILE_ENCRYPTION_KEY` and `FIELD_ENCRYPTION_KEY` but `DJANGO_ENV` is not set (or set to anything other than `'production'`), the code silently generates a fresh throwaway key every process restart. All existing encrypted data in the database and Firebase become permanently unreadable, with no error shown to users — they will see decryption failures surfaced as corrupted or empty field values.

**Fix:** Treat any missing key as a hard error regardless of `DJANGO_ENV`. The dev-only warning is only safe if you are willing to lose all data on restart:
```python
raw_key = os.environ.get(key_env_var)
if not raw_key:
    raise RuntimeError(f"Required environment variable '{key_env_var}' is not set.")
```
If a true dev-convenience fallback is desired, scope it explicitly to `DJANGO_ENV == 'development'` and set `DJANGO_ENV=production` in Railway unconditionally.

---

### 2.2 `EncryptedCharField` from_db_value Silently Returns Ciphertext on Decryption Failure
**Severity: MEDIUM**  
**File:** `live_certifier/models.py` lines 20–25

```python
except Exception:
    return value  # returns raw ciphertext token
```

If the `FIELD_ENCRYPTION_KEY` changes (see 2.1), `from_db_value` returns the base64 ciphertext token as the field value instead of raising. Any code that compares or uses this "ID number" will silently accept garbage. The view at `views.py:713` compares `audit_record.extracted_id_number` against a re-extracted value — if decryption fails, the ciphertext never matches any real ID, so every verify call for older records will permanently fail with no useful error.

**Fix:** Log the exception so the team can detect key mismatches in production. The silent return may be intentional for migration (the comment says "legacy plaintext"), but it needs a log entry:
```python
except Exception:
    logger.warning("EncryptedCharField decryption failed — returning raw value. Check FIELD_ENCRYPTION_KEY.")
    return value
```

---

### 2.3 `EncryptedCharField` Cannot Be Filtered or Indexed — No Warning
**Severity: MEDIUM**  
**File:** `live_certifier/models.py` — `EncryptedCharField`

`get_prep_value` encrypts on write, so every row stores a different ciphertext even for identical plaintexts (Fernet is non-deterministic). `VerifiedDocument.objects.filter(extracted_id_number='...')` or `filter(delivery_email='...')` will never find any rows — the ORM encrypts the query value with a new nonce, producing a ciphertext that matches nothing. There is no guard or warning.

Currently no such filter exists in the views, so this is not an active bug, but it is a correctness trap for future development.

**Fix:** Add a docstring note to both `EncryptedCharField` and to `VerifiedDocument.extracted_id_number` warning that these fields cannot be used in filter/exclude/get queries.

---

### 2.4 Firebase Singleton `_get_firebase_bucket()` Is Not Thread-Safe
**Severity: HIGH**  
**File:** `live_certifier/storage.py` lines 23–49

```python
try:
    app = firebase_admin.get_app(app_name)
except ValueError:
    # ... initialize_app(...)
```

With Gunicorn `--workers 1 --preload`, there is one process, but `--preload` loads the application once before forking workers. If ever the worker count is raised to >1, two threads (or two forked workers before `--preload`) can both reach `get_app` simultaneously, both see `ValueError`, and both call `initialize_app`, which raises because the app is already initialised by the time the second call runs. This produces a 500 for all concurrent requests at first use.

The current `--workers 1` in `railway.toml` avoids the problem, but it is a silent fragility: raising to 2 workers will break storage without any obvious connection to the worker count change.

**Fix:** Protect initialization with a module-level `threading.Lock`:
```python
import threading
_firebase_lock = threading.Lock()

def _get_firebase_bucket():
    with _firebase_lock:
        try:
            app = firebase_admin.get_app(app_name)
        except ValueError:
            app = firebase_admin.initialize_app(...)
    return fb_storage.bucket(app=app)
```

---

### 2.5 Model Download in `utils.py` Has No Integrity Check
**Severity: MEDIUM**  
**File:** `live_certifier/utils.py` lines 42–49

```python
_get_firebase_bucket().blob(MODEL_FIREBASE_PATH).download_to_filename(
    LOCAL_CACHE_PATH, timeout=120
)
```

After download, the code checks only that `os.path.getsize > 10 MB`. A partial download (network failure mid-stream) or a corrupted file in Firebase Storage would produce a file that passes the size check but causes `ort.InferenceSession` to crash on the next request with an opaque ONNX error. There is no SHA-256 or other integrity check.

**Fix:** Download to a `.tmp` file, attempt to load it as an ONNX session, and only rename it to `LOCAL_CACHE_PATH` on success:
```python
tmp_path = LOCAL_CACHE_PATH + '.tmp'
blob.download_to_filename(tmp_path, timeout=120)
ort.InferenceSession(tmp_path, providers=['CPUExecutionProvider'])  # test it
os.replace(tmp_path, LOCAL_CACHE_PATH)
```

---

## 3. FIREBASE STORAGE

### 3.1 `_open` Silently Falls Back to Local Disk on Any Firebase Error
**Severity: MEDIUM**  
**File:** `live_certifier/storage.py` lines 86–99

```python
except Exception:
    # Blob not in Firebase — try local disk for pre-Firebase files.
    try:
        f = self._local_fallback._open(name, mode)
        ...
```

The bare `except Exception` swallows all Firebase errors — not just "blob not found" (which would be `google.api_core.exceptions.NotFound`). A Firebase authentication failure, rate-limit error, or network timeout causes a silent fallback to local disk. On Railway, local disk is ephemeral, so the fallback returns `FileNotFoundError`, but the real error (e.g. a misconfigured bucket name or expired credential) is hidden in the log at the wrong level and will be hard to diagnose.

**Fix:** Catch `google.api_core.exceptions.NotFound` specifically for the legitimate legacy case; re-raise all other Firebase exceptions so they surface as 500s and appear in Railway's error monitoring.

---

### 3.2 Error Messages from Firebase Can Leak Internal Bucket Paths
**Severity: LOW**  
**File:** `live_certifier/views.py` line 800 (interacts with storage.py)

The verify view's outer except re-raises Firebase storage errors as `str(e)` in the response (see issue 1.3). Firebase error messages typically include the full GCS URI (`gs://live-certifier.firebasestorage.app/...`). Fixing 1.3 resolves this.

---

## 4. DJANGO / PYTHON QUALITY

### 4.1 `tempfile.mktemp()` Is a Race Condition (TOCTOU)
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 422, 447

```python
temp_image_path = tempfile.mktemp(suffix='.jpg', dir=settings.MEDIA_ROOT)
MODIFIED_STAMP_PATH = tempfile.mktemp(suffix='.jpg', dir=settings.MEDIA_ROOT)
```

`tempfile.mktemp()` is deprecated since Python 3.0 and is explicitly listed in the Python docs as unsafe: it returns a name, but the file does not exist yet. Between the name generation and the first write, another process (or a symlink attack) can create a file at that path. Under concurrent load, two requests can receive the same name. The correct replacement is `tempfile.NamedTemporaryFile(delete=False, ...)`.

**Fix:** Replace both with `tempfile.NamedTemporaryFile`:
```python
with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg', dir=settings.MEDIA_ROOT) as f:
    temp_image_path = f.name
```

---

### 4.2 `modified_stamp_path` Not Cleaned Up When `merge_images_with_custom_layout` Raises
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 747–776

```python
modified_stamp_path = modify_stamp_date(stamp_path)
output_pdf_path = merge_images_with_custom_layout(...)   # can raise

# ... later ...
if modified_stamp_path and os.path.exists(modified_stamp_path):
    os.remove(modified_stamp_path)   # only reached on success path
```

If `merge_images_with_custom_layout` raises an exception (e.g., Pillow can't open the document), the outer `except Exception` at line 797 is triggered, the `finally` block only cleans `temp_live_face_path`, and `modified_stamp_path` is never deleted. Over time this fills `MEDIA_ROOT` with orphaned stamp JPEGs.

**Fix:** Move `modified_stamp_path` cleanup into a `try/finally`:
```python
modified_stamp_path = modify_stamp_date(stamp_path)
try:
    output_pdf_path = merge_images_with_custom_layout(...)
    ...
    # on success: remove output_pdf_path
finally:
    if modified_stamp_path and modified_stamp_path != stamp_path and os.path.exists(modified_stamp_path):
        os.remove(modified_stamp_path)
```

---

### 4.3 `_save_as_pdf` Does Not Clean `temp_image_path` on Exception
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 422–436

```python
temp_image_path = tempfile.mktemp(suffix='.jpg', dir=settings.MEDIA_ROOT)
image_rgb.save(temp_image_path, quality=92)
pdf = FPDF()
...
pdf.output(output_path)         # can raise
if os.path.exists(temp_image_path):
    os.remove(temp_image_path)  # not reached if pdf.output() raises
```

If `pdf.output()` or any FPDF call raises, `temp_image_path` leaks.

**Fix:** Wrap in `try/finally`:
```python
try:
    image_rgb.save(temp_image_path, quality=92)
    ...
    pdf.output(output_path)
finally:
    if os.path.exists(temp_image_path):
        os.remove(temp_image_path)
```

---

### 4.4 Dead / Orphaned Code Block Inside `_open_doc_image`
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 176–202 (approximately)

After the final `return None` in `_open_doc_image`, the file contains the full body of what appears to be an early copy of `_make_stamp_transparent` — a docstring followed by numpy code. Because it appears after a `return` statement at module level it is never executed, but it clutters the file, makes static analysis tools flag false positives, and suggests the function was accidentally pasted twice.

**Fix:** Delete lines 176–202 (the orphaned block from `"""Removes the white/near-white background...` through the `return Image.fromarray(...)` call that follows the final `return None` of `_open_doc_image`).

---

### 4.5 `generate_audit_pdf` Loads All Records Without Pagination — Memory Risk
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 1950–1951

```python
audit_reports = VerifiedDocument.objects.all().order_by('-verification_date')
```

This is a staff-only endpoint, but on a database with thousands of rows it will load all records into Python memory, then render a large HTML string, then pass it to xhtml2pdf. With encrypted field access (`from_db_value` runs for every row), this is expensive. The paginated dashboard query at line 1920 shows the right pattern — apply it here too, or add a date-range query parameter.

---

### 4.6 Dashboard Makes Five Separate COUNT Queries
**Severity: LOW**  
**File:** `live_certifier/views.py` lines 1884–1888

```python
total_docs_uploaded = VerifiedDocument.objects.count()
total_successful_predictions = VerifiedDocument.objects.filter(prediction_status='correct').count()
total_unsuccessful_predictions = VerifiedDocument.objects.filter(prediction_status='incorrect').count()
total_certified_docs = VerifiedDocument.objects.filter(is_verified=True).count()
total_failed_verifications = VerifiedDocument.objects.filter(is_verified=False).count()
```

Five round-trips to the database for one page load. Use a single aggregation query:
```python
from django.db.models import Count, Q
stats = VerifiedDocument.objects.aggregate(
    total=Count('id'),
    successful=Count('id', filter=Q(prediction_status='correct')),
    unsuccessful=Count('id', filter=Q(prediction_status='incorrect')),
    certified=Count('id', filter=Q(is_verified=True)),
    failed=Count('id', filter=Q(is_verified=False)),
)
```

---

### 4.7 `stamp_addresses` View Calls `os.path.exists` For Every Stamp
**Severity: LOW**  
**File:** `live_certifier/views.py` lines 2047–2060

```python
for s in stamps:
    if s.stamp and s.stamp.name and os.path.exists(s.stamp.path):
```

Stamps are stored in Firebase, not on local disk. `s.stamp.path` calls Django's `FileField.path` which returns the local filesystem path for a file that may not be there. The correct check for a Firebase-backed storage is `storage.exists(name)`, but that costs a network call per stamp. With more stamps this loop will be slow or produce misleading results.

**Fix:** Remove the `os.path.exists` check; trust that the stamp name is set in the DB as the indicator that the file was successfully uploaded. Or call `storage.exists(s.stamp.name)` with appropriate error handling.

---

### 4.8 `verify` View: `audit_record.document_file.path` Called on a Firebase-Backed Field
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 657, 665, 688

```python
doc_front_path = audit_record.document_file.path
```

`FileField.path` calls the storage backend's `path()` method. `EncryptedFirebaseStorage` does not override `path()`, so Django falls back to the base `Storage.path()`, which raises `NotImplementedError` for non-filesystem storages. If the Firebase-backed file was never cached to disk, this call crashes with a 500.

Currently the app likely works because saved files land in `MEDIA_ROOT` via `default_storage` (which is the default `FileSystemStorage` for Django unless overridden), but `VerifiedDocument.document_file` has `storage=EncryptedFirebaseStorage()`. Check whether `default_storage.save(...)` in `predict_document` bypasses the model's storage and writes to local disk instead of Firebase — if so, the encryption is not applied to `document_file` at predict time.

**Fix (investigation needed):** Add `DEFAULT_FILE_STORAGE = 'live_certifier.storage.EncryptedFirebaseStorage'` to settings, or ensure all saves explicitly pass the storage instance. Then replace `.path` calls with decrypted-bytes reads via `storage.open(name)`.

---

## 5. DEPLOYMENT / RAILWAY

### 5.1 `DEBUG` Defaults to `True` in Production
*(See issue 1.8 above.)*

---

### 5.2 `SECURE_PROXY_SSL_HEADER` Not Configured
*(See issue 1.11 above.)*

---

### 5.3 `nixpacks.toml` Is Missing `zlib` and `libjpeg` for Pillow on Linux
**Severity: MEDIUM**  
**File:** `nixpacks.toml`

The current packages are:
```
python312, gcc, tesseract, poppler_utils, libGL, glib
```

Pillow on Linux requires `zlib` and `libjpeg` (or `libjpeg_turbo`) to process JPEGs and PNGs. Without them, `pip install pillow` will either build without JPEG/PNG support (silent, produces errors at runtime) or fail to build. The `opencv-python-headless` wheel also expects `libglib2.0` and `libGL` (already listed) but also `libSM`, `libXext` on some builds.

**Fix:** Add to nixpacks.toml:
```toml
nixPkgs = [
  "python312",
  "gcc",
  "tesseract",
  "poppler_utils",
  "libGL",
  "glib",
  "zlib",
  "libjpeg",
  "libSM",
  "libXext",
]
```

---

### 5.4 Railway Start Command Runs `upload_model --check-only` — Will Fail on Cold Start
**Severity: MEDIUM**  
**File:** `railway.toml` line 5

```
python manage.py upload_model --check-only
```

This command is part of the sequential start chain. If `upload_model` is a custom management command that is not present in the codebase (not found in the reviewed files), or if it fails (e.g. Firebase credentials not yet loaded, model missing from bucket), the entire start command chain aborts and Gunicorn never starts. A failed health check then triggers restarts up to `maxRetries=3`, after which the deployment is permanently stuck.

**Fix:** Either confirm `upload_model` is a command defined in the codebase and handle its failure gracefully (exit 0 on check-only), or remove it from the start command and use the lazy load in `utils.py` as the sole model-loading path.

---

### 5.5 `--workers 1` Limits Throughput
**Severity: LOW**  
**File:** `railway.toml` line 5

A single Gunicorn worker processes one request at a time. Face verification with InsightFace (CPU ONNX inference) can take several seconds. Any concurrent request is queued. This is a deliberate constraint to avoid the InsightFace thread-safety problem (see 6.1) and the Firebase singleton race (see 2.4). Once those issues are fixed, raise to 2–4 workers with `--worker-class=gthread` or switch to async workers.

---

### 5.6 `SECURE_HSTS_PRELOAD` Not Set
**Severity: LOW**  
**File:** `livecertifier/settings.py` lines 174–175

`SECURE_HSTS_INCLUDE_SUBDOMAINS = True` is set but `SECURE_HSTS_PRELOAD = True` is not. This is minor — HSTS will function correctly without preload, but preload strengthens the protection. Add if the domain is intended for submission to the HSTS preload list.

---

## 6. INSIGHTFACE INTEGRATION

### 6.1 `_insightface_app` Singleton Is Not Thread-Safe
**Severity: HIGH**  
**File:** `live_certifier/views.py` lines 1303–1311

```python
global _insightface_app
if _insightface_app is None:
    logger.info("Loading InsightFace buffalo_sc model (first request)...")
    _insightface_app = FaceAnalysis(...)
    _insightface_app.prepare(ctx_id=0, det_size=(640, 640))
```

Under `--workers 1 --preload`, the singleton is effectively safe because `--preload` initialises the app before the single worker forks. However, two concurrent requests (even with one worker using async or threading) will both see `_insightface_app is None` simultaneously, causing double initialisation. The `FaceAnalysis.prepare()` call loads ONNX models from disk — running it twice concurrently can corrupt the shared model state.

**Fix:** Use a module-level `threading.Lock` to guard initialisation:
```python
import threading
_insightface_lock = threading.Lock()

def verify_faces(...):
    global _insightface_app
    if _insightface_app is None:
        with _insightface_lock:
            if _insightface_app is None:  # double-checked locking
                _insightface_app = FaceAnalysis(...)
                _insightface_app.prepare(ctx_id=0, det_size=(640, 640))
```

---

### 6.2 Threshold Docstring / Code Mismatch
**Severity: LOW**  
**File:** `live_certifier/views.py` lines 1288–1295

The docstring says `Default 0.35 is strict for live-face vs ID document`, but the actual default parameter is `threshold=0.45`. The comment is stale from a previous version. This is a correctness hazard for anyone reading the code to understand the security boundary.

**Fix:** Update the docstring to say `Default 0.45`.

---

### 6.3 Temp Live-Face File Has No Extension Validation
**Severity: MEDIUM**  
**File:** `live_certifier/views.py` lines 729–732

```python
with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as temp_live_face:
    for chunk in live_face_file.chunks():
        temp_live_face.write(chunk)
```

The `live_face` file is not passed through `validate_upload()` before writing. Any file — including a crafted binary — is written to disk and passed to `cv2.imread`. OpenCV's imread is relatively robust, but the lack of magic-byte validation means a non-image file will produce a silent `None` return (line 1320 catches that), but malformed files specifically crafted to exploit OpenCV parsers are not screened.

**Fix:** Call `validate_upload(live_face_file, ['image/jpeg', 'image/png', 'image/webp'], 5)` before writing the temp file.

---

## Summary Table

| # | Severity | Category | File | Issue |
|---|----------|----------|------|-------|
| 1.1 | HIGH | Security / PII | views.py:719–722 | Raw SA ID number in 400 response |
| 1.2 | HIGH | Security / PII | views.py:1714–1715 | Raw SA ID numbers in cert mismatch error |
| 1.3 | MEDIUM | Security | views.py:800 | Raw exception string in response |
| 1.4 | MEDIUM | Security | views.py:~1868 | Raw exception in upload_stamp response |
| 1.5 | HIGH | Security / CORS | settings.py:202–209 | CORS wildcard in production when env var missing |
| 1.6 | MEDIUM | Security / IDOR | views.py:740 | User-supplied stamp_id used in verify |
| 1.8 | HIGH | Security | settings.py:32 | DEBUG defaults to True |
| 1.11 | MEDIUM | Security | settings.py | SECURE_PROXY_SSL_HEADER missing |
| 2.1 | HIGH | Encryption | encryption.py:24–34 | Throwaway key if DJANGO_ENV not set |
| 2.2 | MEDIUM | Encryption | models.py:20–25 | Silent ciphertext return on decryption failure |
| 2.4 | HIGH | Firebase | storage.py:23–49 | firebase_admin init not thread-safe |
| 2.5 | MEDIUM | Firebase | utils.py:42–49 | No integrity check on model download |
| 3.1 | MEDIUM | Firebase | storage.py:86–99 | All Firebase errors fall back to disk silently |
| 4.1 | MEDIUM | Quality | views.py:422,447 | tempfile.mktemp() race condition |
| 4.2 | MEDIUM | Quality | views.py:747–776 | modified_stamp_path leaks on exception |
| 4.3 | MEDIUM | Quality | views.py:422–436 | temp_image_path leaks on pdf.output() raise |
| 4.4 | MEDIUM | Quality | views.py:176–202 | Dead code block inside _open_doc_image |
| 4.8 | MEDIUM | Quality | views.py:657,665 | .path called on Firebase-backed FileField |
| 5.3 | MEDIUM | Deployment | nixpacks.toml | Missing zlib, libjpeg for Pillow on Linux |
| 5.4 | MEDIUM | Deployment | railway.toml | upload_model --check-only blocks startup |
| 6.1 | HIGH | InsightFace | views.py:1303–1311 | Singleton init not thread-safe |
| 6.3 | MEDIUM | InsightFace | views.py:729–732 | live_face file not validated before disk write |

---

## Priority Fix Order

1. **1.1, 1.2** — PII leak of SA ID numbers: mask them immediately.
2. **1.8** — `DEBUG=True` default: change default to `False`.
3. **1.5** — CORS wildcard: fix the production condition.
4. **2.1** — Encryption key fallback: harden or remove the throwaway key.
5. **1.11** — Add `SECURE_PROXY_SSL_HEADER` for Railway.
6. **2.4 + 6.1** — Thread-safety locks for Firebase init and InsightFace init.
7. **1.3, 1.4** — Strip exception strings from HTTP responses.
8. **4.1, 4.2, 4.3** — Temp file race conditions and leaks.
9. **4.8** — Investigate `.path` on Firebase-backed fields (may mean documents are not being encrypted).
10. **5.3, 5.4** — nixpacks.toml packages and railway.toml start command.
