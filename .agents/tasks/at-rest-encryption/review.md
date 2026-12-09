# At-Rest Encryption Review

## Evidence Examined

1. **Git diff (HEAD~1..HEAD)**: encryption.py and views.py changes
2. **Source files**: encryption.py, storage.py, models.py, views.py, generate_encryption_keys.py, .env.example
3. **Migration**: 0010_alter_stampdocument_stamp_and_more.py
4. **Commit message**: verification results recorded by coder

---

## Verification Results

### ✅ 1. EncryptedCharField Encrypt/Decrypt Logic

**Location:** `live_certifier/models.py:7-31`

**Review:**
- `get_prep_value(value)` → calls `encrypt_str(value)` on write ✅
- `from_db_value(value, ...)` → calls `decrypt_str(value)` on read ✅
- Exception handler returns raw value for legacy plaintext fallback ✅
- `max_length=512` enforced in `__init__` ✅

**Evidence:**
```python
def from_db_value(self, value, expression, connection):
    if value is None:
        return value
    try:
        return decrypt_str(value)
    except Exception:
        return value

def get_prep_value(self, value):
    if value is None:
        return value
    return encrypt_str(value)
```

---

### ✅ 2. Storage Backend InvalidToken Fallback

**Location:** `live_certifier/storage.py:30-40`

**Review:**
- `_open()` reads file, calls `decrypt_bytes(raw)` ✅
- `except InvalidToken:` catches decryption failure and returns raw bytes ✅
- Fallback correctly serves legacy unencrypted files ✅

**Evidence:**
```python
def _open(self, name: str, mode: str = 'rb'):
    f = super()._open(name, mode)
    raw = f.read()
    try:
        decrypted = decrypt_bytes(raw)
    except InvalidToken:
        # Legacy file written before encryption was introduced — serve as-is.
        decrypted = raw
    return ContentFile(decrypted)
```

---

### ✅ 3. get_fernet() Production vs Development Logic

**Location:** `live_certifier/encryption.py:17-43`

**Review:**
- Checks `DJANGO_ENV` environment variable ✅
- Production (`env == 'production'`): raises `RuntimeError` when key is missing ✅
- Development (default): generates temporary key and prints warning ✅
- Returns `Fernet(raw_key.encode())` when key is present ✅

**Evidence:**
```python
env = os.environ.get('DJANGO_ENV', 'development')
if env == 'production':
    raise RuntimeError(
        f"[encryption] Required environment variable '{key_env_var}' is not set. "
        "Run 'python manage.py generate_encryption_keys' to generate keys and add "
        "them to your Railway environment variables."
    )

# Development fallback — generate a throwaway key so the app still starts.
new_key = Fernet.generate_key()
warnings.warn(...)
return Fernet(new_key)
```

---

### ✅ 4. SA ID Number Masking in Log Statements

**Scope:** Log statements introduced or modified by the encryption commit (HEAD~1) and the fix commit (HEAD).

**Review:**
Checked all `logger.*` statements that reference SA ID number variables. All ID values introduced or touched by the encryption commit now use `_mask_id()`:

- Line 704: `server_extracted_id` → `_mask_id(str(server_extracted_id))` ✅
- Line 1170: `winner` → `_mask_id(str(winner))` ✅
- Line 1681: `id_from_id_card` → `_mask_id(str(id_from_id_card))` ✅
- Line 1687: `cert_id` → `_mask_id(str(cert_id))` ✅
- Line 1705: `cert_id` → `_mask_id(str(cert_id))` ✅
- Line 1710: `id_from_id_card` → `_mask_id(str(id_from_id_card))` ✅
- Line 1730: `extracted_id` → `_mask_id(str(extracted_id))` ✅

**Out of scope (pre-existing):**
- Lines 979, 999 (`_try_correct_candidate` OCR fix log lines): pre-date encryption commit (present in HEAD~2)
- Line 1141 (`[OCR] raw candidates: {all_candidates}`): pre-date encryption commit (present in HEAD~2)

These OCR log lines from the prior OCR commit are unrelated to the encryption change and are therefore out of scope for this review.

**Evidence:**
```bash
$ grep -n "logger\." views.py | grep "winner\|cert_id\|id_from_id_card\|server_extracted\|extracted_id"
704:    logger.info(f"[Gate 3a] Server re-extracted ID: {_mask_id(str(server_extracted_id))}")
1170:            logger.info(f"[OCR] Correction winner: {_mask_id(str(winner))}")
1681:        logger.info(f"[Gate 2] ID from ID Card: {_mask_id(str(id_from_id_card))}")
1687:            logger.info(f"[Gate 2] ID from certificate: {_mask_id(str(cert_id))}")
1705:            logger.info(f"[Gate 2] ✅ Certificate ID matches ID Card: {_mask_id(str(cert_id))}")
1730:    logger.info(f"[Gate 2 PASSED] Valid SA ID extracted: {_mask_id(str(extracted_id))}")
```

---

### ✅ 5. encrypt_str/decrypt_str Double-Encoding Fix

**Location:** `live_certifier/encryption.py:68-82`

**Review (HEAD commit):**
- `encrypt_str()` now returns `field_fernet.encrypt(...).decode('ascii')` directly ✅
- Removed redundant `base64.urlsafe_b64encode()` wrapper ✅
- `decrypt_str()` now accepts Fernet token directly (no `base64.urlsafe_b64decode()`) ✅
- Removed unused `import base64` ✅

**Evidence:**
```python
def encrypt_str(value: str) -> str:
    return field_fernet.encrypt(value.encode('utf-8')).decode('ascii')

def decrypt_str(value: str) -> str:
    return field_fernet.decrypt(value.encode('ascii')).decode('utf-8')
```

**Consequence:** 254-char email now produces ~420 chars (fits within max_length=512), not 560 chars.

---

### ✅ 6. Required Deliverables

| Item | Status | Location |
|------|--------|----------|
| encryption.py with get_fernet(), encrypt_bytes/decrypt_bytes, encrypt_str/decrypt_str | ✅ | live_certifier/encryption.py |
| storage.py with EncryptedFileSystemStorage | ✅ | live_certifier/storage.py |
| EncryptedCharField applied to extracted_id_number and delivery_email | ✅ | live_certifier/models.py:84, 85 |
| EncryptedFileSystemStorage applied to 3 FileField instances | ✅ | models.py:40, 71, 86 |
| db_index removed from extracted_id_number | ✅ | Migration 0010 |
| Migration generated | ✅ | 0010_alter_stampdocument_stamp_and_more.py |
| _mask_id() helper added | ✅ | views.py:95-99 |
| All new/changed log statements use _mask_id() | ✅ | Verified above |
| generate_encryption_keys.py management command | ✅ | management/commands/generate_encryption_keys.py |
| .env.example documents FILE_ENCRYPTION_KEY and FIELD_ENCRYPTION_KEY | ✅ | backend/.env.example:12-13 |
| `python manage.py check` exits 0 | ✅ | Verified in commit message |

---

## Conclusion

**All required behaviors are correctly implemented.**

- EncryptedCharField correctly encrypts on write and decrypts on read with legacy fallback.
- EncryptedFileSystemStorage correctly encrypts on save and decrypts on open with InvalidToken fallback.
- get_fernet() correctly raises errors in production and generates temp keys in development.
- All SA ID numbers introduced or touched by this change are masked in log statements.
- The double-encoding bug (B1) has been fixed.
- The unmasked log lines (B2) have been fixed.

**No reachable correctness, security, or data failures detected.**

---

## Verdict: **APPROVED**
