# live_certifier/utils.py

import logging
import os
from io import BytesIO

logger = logging.getLogger('live_certifier')

# --- CONFIGURATION ---
MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model.pth")
CONF_THRESHOLD = 0.7

CLASSES = [
    "Birth Certificate",
    "Death Certificate",
    "Drivers License",
    "ID",
    "Marriage Certificate",
    "Matric Certificate",
    "Sa_Passport",
    "Unsupported Document",
    "Vut qualification",
]
NUM_CLASSES = len(CLASSES)

# --- LAZY MODEL STATE ---
# Nothing is imported or loaded at module import time.
# The model and transforms are created on the first call to get_prediction().
_model = None
_transform = None
_device = None


def _load_model():
    """Load PyTorch + torchvision on first use, not at import time."""
    global _model, _transform, _device

    import torch
    import torch.nn.functional as F
    from torchvision import transforms, models

    _device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    _transform = transforms.Compose([
        transforms.Resize((224, 224)),
        transforms.ToTensor(),
        transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
    ])

    try:
        logger.info("Loading PyTorch document-classification model...")
        model = models.resnet18(weights=None)
        num_features = model.fc.in_features
        model.fc = torch.nn.Linear(num_features, NUM_CLASSES)
        model.load_state_dict(torch.load(MODEL_PATH, map_location=_device))
        model.to(_device)
        model.eval()
        _model = model
        logger.info("PyTorch model loaded successfully.")
    except Exception as e:
        logger.error(f"Could not load model from {MODEL_PATH}: {e}")
        _model = None


def get_prediction(image_file_data):
    """
    Classify a document image. Returns a class label string.
    Loads the model on first call — subsequent calls reuse the loaded model.
    """
    global _model, _transform, _device

    # Detect PDF by magic bytes — Pillow cannot classify PDFs
    if image_file_data[:4] == b'%PDF':
        return "PDF Document"

    if _model is None and _transform is None:
        _load_model()

    if _model is None:
        return "Model Unavailable - Check startup logs."

    try:
        import torch
        import torch.nn.functional as F
        from PIL import Image

        img = Image.open(BytesIO(image_file_data)).convert("RGB")
        img_tensor = _transform(img).unsqueeze(0).to(_device)

        with torch.no_grad():
            outputs = _model(img_tensor)
            probs = F.softmax(outputs, dim=1)
            max_prob, pred_idx = torch.max(probs, 1)

            if max_prob.item() < CONF_THRESHOLD:
                return "Unknown Document"
            return CLASSES[pred_idx.item()]

    except Exception as e:
        logger.error(f"Prediction error: {e}", exc_info=True)
        return "Error during prediction processing"


# Keep GLOBAL_MODEL as a property so existing references in views.py still work
class _ModelProxy:
    @property
    def GLOBAL_MODEL(self):
        return _model

import sys
sys.modules[__name__].__class__ = type(
    '_UtilsModule',
    (type(sys.modules[__name__]),),
    {'GLOBAL_MODEL': property(lambda self: _model)}
)
