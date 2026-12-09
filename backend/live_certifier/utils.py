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
    logger.info('Loading ONNX document-classifier...')
    _session = ort.InferenceSession(MODEL_PATH, providers=['CPUExecutionProvider'])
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
