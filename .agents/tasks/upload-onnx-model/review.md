# Review: upload ONNX model to Firebase Storage

**Commit:** `dee952a` — feat: upload ONNX model to Firebase Storage, download at startup  
**Verdict:** APPROVED

---

## Constraint verification

### No EncryptedFirebaseStorage
Both `upload_model.py` and `utils.py` call `_get_firebase_bucket()` directly and use
`blob.upload_from_filename` / `blob.download_to_filename`. Neither file imports or invokes
`EncryptedFirebaseStorage`. ✓

### Nothing stored in Postgres
No new model or migration was added. The diff touches only `utils.py`,
`management/commands/upload_model.py`, `.gitignore`, and `railway.toml`. ✓

### Lazy loading preserved
`_session` remains a module-level `None`. `get_prediction()` calls `_load_session()` only when
`_session is None` (utils.py lines 91–92). The added Firebase-download path runs inside
`_load_session()`, so the first-call lazy pattern is unchanged. ✓

### Local dev fallback present
`_load_session()` catches every `Exception` from the Firebase download. On failure it checks
`os.path.exists(MODEL_PATH)` (the on-disk `model.onnx` path relative to the module) and loads
from there if present. Only if both sources are absent does it set `_session = None` and return
(utils.py lines 60–71). ✓

### `--check-only` exits 0 when blob exists; raises `CommandError` when absent
When the blob exists the command calls `raise SystemExit(0)`. `SystemExit` is a `BaseException`,
not an `Exception`, so it is not caught by `run_from_argv`'s `except CommandError` block; it
propagates directly to the shell with exit code 0. ✓

When the blob is absent the command raises `CommandError`. `run_from_argv` catches
`CommandError` and calls `sys.exit(e.returncode)`, where `CommandError.returncode` defaults to 1,
blocking `gunicorn` from starting. ✓

---

## Additional checks

**`sys` import in `upload_model.py`:** `import sys` is present (line 10) but `sys` is never
referenced in the file. This is dead code but causes no correctness or security issue.

**Partial-download resilience:** If `download_to_filename` raises mid-stream it may leave a file
at `/tmp/model.onnx` smaller than 10 MB. On the next call the size check (`> 10 MB`) fails,
so the code retries the Firebase download rather than loading a truncated model. ✓

**`model.onnx` removed from git:** The binary blob is deleted from the repo and added to
`.gitignore`. ✓

**`railway.toml` gate:** `upload_model --check-only` runs before gunicorn in the start command,
so a missing model blocks the boot. ✓

**No new unrequested behavior:** No features beyond those described in the task summary were
added.

---

## Blockers

None.
