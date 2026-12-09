# Encryption Scope Investigation Report
**SA Live Certifier System — Django Backend**
**Path:** `/Users/kgaogelomthimkhulu/Desktop/dev/sa-live-certifier-system/backend`

---

## Executive Summary

The system stores significant personal data with **zero encryption** anywhere in the codebase. South African ID numbers (13-digit, biometric-linked), face photos of real people, certified government documents (ID Cards, ID Books, Matric Certificates, Passports, etc.), and delivery email addresses are all stored as plaintext files and plaintext database columns under `media/verified_documents/`. Stamps live unprotected under `media/stamps/`. Temporary copies of uploaded documents and live face captures also land in `temp_uploads/` and `media/` with no protection and are not always cleaned up. The only security layer in place is authentication on the admin/staff endpoints; the citizen-facing upload and verification endpoints are entirely public (no login required).

The `cryptography` package (v46.0.3) is already installed (it is pulled in transitively by `pyhanko`), so symmetric encryption with `cryptography.fernet.Fernet` can be added with no new dependencies.

---

## Findings by Question

### 1. Models (`live_certifier/models.py`)

Two models:

**`StampDocument`** (file: `models.py` lines 4–32)
| Field | Type | Personal data? |
|---|---|---|
| `id` | auto BigInt | No |
| `uploaded_at` | DateTimeField | No |
| `stamp` | ImageField → `media/stamps/` | Sensitive (official stamp image) |
| `country` | CharField | No |
| `province` | CharField | No |
| `municipality` | CharField | No |
| `postal_code` | CharField | No |

**`VerifiedDocument`** (file: `models.py` lines 35–57)
| Field | Type | Personal data? |
|---|---|---|
| `id` | auto BigInt | No |
| `document_file` | FileField → `media/verified_documents/` | **YES — the actual ID/certificate scan** |
| `document_type` | CharField | Indirect (reveals what was submitted) |
| `user` | ForeignKey(User) | Yes (links to Django user) |
| `verification_date` | DateTimeField | Yes (reveals certification activity) |
| `is_verified` | BooleanField | No |
| `prediction_status` | CharField | No |
| `delivery_email` | EmailField | **YES — PII** |
| `extracted_id_number` | CharField(13) | **YES — SA ID number, plaintext in DB** |
| `face_verification_file` | FileField → `media/verified_documents/` | **YES — face photo used for biometric check** |
| `stamp_document` | ForeignKey(StampDocument) | No |

The `extracted_id_number` field stores a 13-digit South African ID number **in cleartext** in the database column, indexed (`db_index=True`), making it trivially queryable.

---

### 2. Views (`live_certifier/views.py`) — What reads/writes files or personal data

| View | Auth required | Personal data handled | Files written |
|---|---|---|---|
| `predict_document` (POST) | **None — public** | Reads uploaded document, extracts SA ID, saves face photo to disk | `media/verified_documents/<uuid>-<filename>` (front), `media/verified_documents/<uuid>-back-<filename>` (back), `media/verified_documents/<uuid>-supporting-<filename>` (supporting ID for certs) |
| `verify` (POST) | **None — public** | Reads live face capture, reads stored document, runs DeepFace biometric comparison | Writes certified PDF to `media/certified_<type>_<timestamp>.pdf`, then overwrites `document_file` on the DB record with the certified PDF; also writes temp stamp image to `media/tmp*.jpg` (cleaned up) and `tempfile` live-face image (cleaned up) |
| `upload_stamp` (POST) | `@login_required` + `@staff_member_required` | Stamp image | `media/stamps/<filename>` via Django ImageField |
| `dashboard` (GET) | `@login_required` + `@staff_member_required` | Renders all `VerifiedDocument` records including `delivery_email`, `extracted_id_number`, `document_file` URLs | None (read-only) |
| `generate_audit_pdf` (GET) | `@login_required` + `@staff_member_required` | All audit records including PII fields | Returns PDF response in-memory (no disk write) |
| `audit_list` (GET API) | `@login_required` + `@staff_member_required` | Returns `delivery_email`, `document_url` per record | None |
| `stamp_addresses` (GET) | **None — public** | Stamp address metadata only | None |
| `health_check` (GET) | **None — public** | None | None |

**Key concern:** `predict_document` and `verify` are fully public. Any actor who can reach the server can upload documents and trigger face verification without logging in.

---

### 3. `live_certifier/utils.py` — ML model (Gate 1 classification)

`utils.py` loads a **ResNet-18 PyTorch model** (`model.pth`) at startup to classify uploaded document images into 9 categories:

```
Birth Certificate, Death Certificate, Drivers License, ID, Marriage Certificate,
Matric Certificate, Sa_Passport, Unsupported Document, Vut qualification
```

The model is loaded once globally into `GLOBAL_MODEL`. `get_prediction(image_bytes)` runs the image through the CNN and returns the class label. This is Gate 1 — it confirms the document type the user selected matches what the AI sees. No personal data is stored or processed by this file beyond the bytes passed to the model.

Stamp generation and certified PDF creation happen entirely in `views.py` (not utils.py):
- `modify_stamp_date()` — OCR's the existing stamp date and overwrites it with today's date using Pillow/Tesseract.
- `merge_images_with_custom_layout()` → `_merge_certificate_layout()` or `_merge_card_layout()` → `_save_as_pdf()` — composites the document image and the stamp onto an A4 canvas and saves as a PDF via FPDF.

---

### 4. Files written to disk

| Location | What is written | Cleaned up? |
|---|---|---|
| `media/verified_documents/<uuid>-<original_name>` | Uploaded ID/certificate images | No — permanent |
| `media/verified_documents/<uuid>-back-<name>` | Back of ID Card / Drivers Licence | No — permanent |
| `media/verified_documents/<uuid>-supporting-<name>` | Supporting ID for certificates | No — permanent |
| `media/verified_documents/certified_<type>_<timestamp>.pdf` | Certified output PDF (then moved to overwrite `document_file` DB field) | Partial — the intermediate file is `os.remove()`d after being saved to Django storage, but the Django-storage copy persists |
| `media/stamps/<filename>` | Official stamp images | No — permanent |
| `media/tmp*.jpg` (via `tempfile.mktemp`) | Temp intermediate image for PDF generation + modified stamp | Yes — `os.remove()` called in `_save_as_pdf` and after `modify_stamp_date` |
| `media/tmp*.png` (via `NamedTemporaryFile`) | Temp PNG when converting PDF to image for OCR | Yes — `os.unlink()` called |
| `tempfile.NamedTemporaryFile` (system temp dir) | Live face capture from webcam | Yes — cleaned in `finally` block |
| `tempfile.NamedTemporaryFile` (system temp dir) | Front/back card images for DeepFace comparison | Yes — cleaned in `finally` |
| `temp_uploads/` (directory, served at `/temp_uploads/` in DEBUG) | Historical upload location — many files found here but no current code writes to it; likely residue from earlier version | No — orphaned files present |
| `logs/livecertifier.log` | Application log (may include ID numbers logged at INFO level) | Rotated (5 MB × 3 backups) |

**Important:** Log statements in `views.py` write extracted SA ID numbers at INFO level:
- `logger.info(f"[Gate 3a] Server re-extracted ID: {server_extracted_id}")` (line ~697)
- `logger.info(f"[Gate 2 PASSED] Valid SA ID extracted: {extracted_id}")` (line ~1750)

These land in `logs/livecertifier.log` in plaintext.

---

### 5. `live_certifier/model.pth` — What is it?

**Yes, this is a document-classification CNN, not a face recognition model.**

It is a ResNet-18 trained to classify South African identity documents. File size is 43 MB (`-rw-r--r-- 43M`). It is loaded in `utils.py`:

```python
model = models.resnet18(pretrained=False)
model.fc = torch.nn.Linear(num_features, NUM_CLASSES)   # 9 output classes
model.load_state_dict(torch.load(MODEL_PATH, map_location=DEVICE))
```

Face recognition is handled separately by **DeepFace ArcFace** (`deepface` package, called in `verify_faces()` in `views.py`). DeepFace downloads its own face models at runtime to `~/.deepface/`.

---

### 6. Does any existing encryption exist?

**No.** A full search for `encrypt`, `decrypt`, `Fernet`, `AES`, `RSA`, `cipher`, `hashlib`, and `bcrypt` across all `.py` files returns zero results (excluding standard Django password hashing, which uses PBKDF2 internally for the `auth_user` table, but that is Django's built-in and covers only user passwords, not any of the document data).

The `cryptography` package (v46.0.3) is present in `requirements.txt` — it was pulled in by `pyhanko` (a PDF signing library that is installed but unused in the current code). `oscrypto` (v1.3.0) is also present. Neither is used.

---

### 7. Authentication and authorisation

**Two authentication classes configured in `settings.py`:**
```python
'DEFAULT_AUTHENTICATION_CLASSES': [
    'rest_framework.authentication.TokenAuthentication',   # for mobile/API
    'rest_framework.authentication.SessionAuthentication', # for browser
],
'DEFAULT_PERMISSION_CLASSES': [
    'rest_framework.permissions.AllowAny',  # public by default
],
```

**Token auth** is available via `POST /api/v1/auth/token/` → returns a DRF token that mobile apps pass as `Authorization: Token <key>`.

**Staff-only endpoints** use the combination of `@login_required` + `@staff_member_required` decorators:
- `upload_stamp` — both web (`/upload-stamp/`) and API (`/api/v1/upload-stamp/`)
- `dashboard` — web (`/dashboard/`)
- `generate_audit_pdf` — web (`/dashboard/generate-pdf/`)
- `audit_list` — API (`/api/v1/audit/`)

**Public endpoints (no auth):**
- `predict_document` — both web (`/predict/`) and API (`/api/v1/predict/`)
- `verify` — both web (`/certify/`) and API (`/api/v1/certify/`)
- `stamp_addresses` — both web and API
- `health_check` — API only
- `home`, `live_verification_page`, `secure_verification` — page renders

**Risk:** `predict_document` stores uploaded documents and their extracted SA ID numbers permanently with no authentication. Any anonymous internet request can inject records and files.

---

### 8. `live_certifier/sa_id_validation.py`

Implements the **South African ID number Luhn-based checksum algorithm**. Pure Python, no I/O, no external calls.

Functions:
- `validateSAID(id)` — returns `True` if the 13-digit number has a valid date component (positions 0–5) and passes the Luhn check. Used in Gate 2 to confirm OCR-extracted IDs are authentic.
- `genControlDigitFor(sid)` — computes the control digit for a 12-digit prefix. Used internally for correction logic.
- `hasValidDate(id)`, `isValidNumberWith13Digits(id)`, `isOdd(number)`, `dateTryParse(date)` — helpers.

No personal data is stored or logged here.

---

### 9. URL endpoints — public vs authenticated

**`livecertifier/urls.py`** (root):
```
/admin/   → Django admin (requires superuser login)
/         → includes live_certifier.urls
```

**`live_certifier/urls.py`** (app):

| URL | View | Auth |
|---|---|---|
| `/` | `home` | Public |
| `/verify/` | `secure_verification` | Public |
| `/live_cam-verification` | `live_verification_page` | Public |
| `/certify/` | `verify` (biometric + PDF) | **Public** |
| `/upload-stamp/` | `upload_stamp` | Staff only |
| `/predict/` | `predict_document` (upload + OCR) | **Public** |
| `/stamp-addresses/` | `stamp_addresses` | Public |
| `/dashboard/` | `dashboard` | Staff only |
| `/dashboard/generate-pdf/` | `generate_audit_pdf` | Staff only |
| `/api/v1/predict/` | `predict_document` | **Public** |
| `/api/v1/certify/` | `verify` | **Public** |
| `/api/v1/stamp-addresses/` | `stamp_addresses` | Public |
| `/api/v1/upload-stamp/` | `upload_stamp` | Staff only |
| `/api/v1/audit/` | `audit_list` | Staff only |
| `/api/v1/auth/token/` | `obtain_auth_token` | Public (returns token on valid credentials) |
| `/api/v1/health/` | `health_check` | Public |

In `DEBUG=True` mode (development), `media/` and `temp_uploads/` are served as static files, meaning anyone who guesses a filename can download stored documents directly.

---

### 10. `backend/.env.example` — expected secrets and keys

```
DJANGO_SECRET_KEY=your-secret-key-here
DJANGO_ENV=development
DEBUG=True
ALLOWED_HOSTS=localhost,127.0.0.1
DATABASE_URL=                        # blank → SQLite; set to postgres:// for production
CORS_ALLOWED_ORIGINS=                # blank → all origins in dev
```

No encryption key is defined anywhere. No `ENCRYPTION_KEY`, `FERNET_KEY`, `FIELD_ENCRYPTION_KEY`, or any equivalent variable exists in the codebase.

---

## Conclusions

### What must be encrypted

Based on the user's request ("stamps and also the files … everything … only decrypted by authorised users"), the following assets need encryption:

1. **Files on disk under `media/verified_documents/`** — uploaded ID documents, face photos, certified PDFs, supporting ID scans. These are the most sensitive: they contain face photos and scans of government-issued identity documents.
2. **Files on disk under `media/stamps/`** — official government stamps; possession enables forgery.
3. **`VerifiedDocument.extracted_id_number`** — plaintext 13-digit SA ID in the database.
4. **`VerifiedDocument.delivery_email`** — plaintext PII in the database.
5. **Log file** — currently logs raw SA ID numbers at INFO level in `logs/livecertifier.log`.

### Recommended implementation approach

**File encryption (at-rest):** Implement a custom Django storage backend (`EncryptedFileSystemStorage`) that wraps Django's default `FileSystemStorage`. On `_save()`, encrypt the file bytes with `cryptography.fernet.Fernet` using a key stored in an environment variable (`FILE_ENCRYPTION_KEY`). On `_open()`, decrypt transparently. This requires no changes to views.py — only the storage class changes. Apply this storage class to `VerifiedDocument.document_file`, `VerifiedDocument.face_verification_file`, and `StampDocument.stamp`.

**Database field encryption:** Use `django-encrypted-fields` (or the `cryptography.fernet` directly in a custom field) to encrypt `extracted_id_number` and `delivery_email` at the field level. The `db_index=True` on `extracted_id_number` will need to be removed (encrypted values cannot be indexed by content).

**Log scrubbing:** Remove or redact SA ID number logging in `views.py` lines ~697 and ~1750 — replace with a masked version (`id[:4] + "*****"` or similar).

**Key management for Railway:** Add `FILE_ENCRYPTION_KEY` and `FIELD_ENCRYPTION_KEY` to Railway's environment variable configuration (not in `.env.example` with actual values). The `.env.example` should document them as required production variables.

**Access control on decryption:** Because file decryption happens in the storage backend, authorised access is enforced by the existing `@login_required` + `@staff_member_required` decorators on `dashboard`, `generate_audit_pdf`, and `audit_list`. The public `verify` and `predict_document` views also need the files — they read them for DeepFace and OCR — so the encrypted storage backend must transparently decrypt on read (the views themselves do not change). Restricting `verify` and `predict_document` to authenticated users is a separate architectural decision the user would need to make.

**What encryption cannot protect:** If `media/` files are served directly by Django/whitenoise (as they are in DEBUG mode), an attacker who obtains a URL can bypass the application entirely and download the raw encrypted bytes — but those bytes are useless without the key. In production on Railway, `DEBUG=False` should be set and media files should be served through the application or a private object store (e.g., Railway volumes or S3), not as directly-accessible static URLs.
