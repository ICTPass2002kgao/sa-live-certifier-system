# live_certifier/utils.py
#
# Document-type classifier using the exported ONNX model.
# No PyTorch or TensorFlow dependency — onnxruntime only.

import logging
import os
from io import BytesIO

import numpy as np
from PIL import Image

logger = logging.getLogger('live_certifier')

MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'model.onnx')
MODEL_FIREBASE_PATH = 'models/model.onnx'
LOCAL_CACHE_PATH = '/tmp/model.onnx'
CONF_THRESHOLD = 0.7

CLASSES = [
    'Birth Certificate',
    'Death Certificate',
    'Drivers License',
    'ID',
    'Marriage Certificate',
    'Matric Certificate',
    'Sa_Passport',
    'Unsupported Document',
    'Vut qualification',
]

# Lazy singleton — loaded on first call to get_prediction().
_session = None


def _load_session():
    global _session
    import onnxruntime as ort

    model_to_load = None

    # 1. Use the local cache if it already looks complete (> 10 MB).
    if os.path.exists(LOCAL_CACHE_PATH) and os.path.getsize(LOCAL_CACHE_PATH) > 10 * 1024 * 1024:
        logger.info('Using cached ONNX model at %s', LOCAL_CACHE_PATH)
        model_to_load = LOCAL_CACHE_PATH
    else:
        # 2. Try downloading from Firebase Storage.
        try:
            from live_certifier.storage import _get_firebase_bucket
            logger.info('Downloading ONNX model from Firebase Storage...')
            tmp_path = LOCAL_CACHE_PATH + '.tmp'
            _get_firebase_bucket().blob(MODEL_FIREBASE_PATH).download_to_filename(
                tmp_path, timeout=120
            )
            # Validate the download by loading it as an ONNX session before promoting.
            try:
                ort.InferenceSession(tmp_path, providers=['CPUExecutionProvider'])
            except Exception as val_err:
                logger.error('Downloaded model failed integrity check: %s', val_err)
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                raise RuntimeError('Model download failed integrity check') from val_err
            os.replace(tmp_path, LOCAL_CACHE_PATH)
            cached_size = os.path.getsize(LOCAL_CACHE_PATH)
            logger.info('Downloaded ONNX model to %s (%d bytes)', LOCAL_CACHE_PATH, cached_size)
            logger.info('ONNX model downloaded successfully.')
            model_to_load = LOCAL_CACHE_PATH
        except Exception as exc:
            logger.warning('Firebase download failed: %s', exc)
            # 3. Fall back to the on-disk copy bundled with the app.
            if os.path.exists(MODEL_PATH):
                logger.info('Falling back to on-disk model at %s', MODEL_PATH)
                model_to_load = MODEL_PATH
            else:
                logger.error(
                    'Model not available: Firebase download failed and no on-disk model found at %s',
                    MODEL_PATH,
                )
                _session = None
                return

    _session = ort.InferenceSession(model_to_load, providers=['CPUExecutionProvider'])
    logger.info('ONNX model loaded.')


def _preprocess(image_bytes: bytes) -> np.ndarray:
    """Resize, normalise, and return a (1, 3, 224, 224) float32 array."""
    img = Image.open(BytesIO(image_bytes)).convert('RGB').resize((224, 224))
    arr = np.array(img, dtype=np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std  = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    arr = (arr - mean) / std
    return arr.transpose(2, 0, 1)[np.newaxis]  # (1, 3, 224, 224)


def get_prediction(image_file_data: bytes) -> str:
    """Classify a document image. Loads the ONNX model on first call."""
    if image_file_data[:4] == b'%PDF':
        return 'PDF Document'

    if _session is None:
        _load_session()

    if _session is None:
        return 'Model Unavailable - Check startup logs.'

    try:
        tensor = _preprocess(image_file_data)
        logits = _session.run(['output'], {'input': tensor})[0][0]
        probs  = np.exp(logits) / np.exp(logits).sum()
        idx    = int(np.argmax(probs))
        conf   = float(probs[idx])

        if conf < CONF_THRESHOLD:
            return 'Unknown Document'
        return CLASSES[idx]

    except Exception as e:
        logger.error(f'ONNX prediction error: {e}', exc_info=True)
        return 'Error during prediction processing'


# Compatibility shim — views.py health check reads ml_utils.GLOBAL_MODEL
GLOBAL_MODEL = property(lambda self: _session)
