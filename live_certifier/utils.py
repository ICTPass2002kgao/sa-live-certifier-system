# my_document_app/ml_utils.py

import os
import torch
import torch.nn.functional as F
from torchvision import transforms, models
from PIL import Image
from io import BytesIO

# --- CONFIGURATION ---
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model.pth")

CONF_THRESHOLD = 0.7
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")

# NOTE: Since you do not have the datasets/train directory in production, 
# you MUST manually define the classes list in the correct order.
# Replace this with the actual classes from your training!
CLASSES = ["Birth Certificate", "Death Certificate", "Drivers License", "ID", "Marriage Certificate", "Matric Certificate","Sa_Passport","Unsupported Document","Vut qualification"] 
NUM_CLASSES = len(CLASSES)

# --- DATA TRANSFORMS ---
TRANSFORM = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize([0.485, 0.456, 0.406],
                         [0.229, 0.224, 0.225])
])

# --- MODEL LOADING (HAPPENS ONCE WHEN IMPORTED) ---

try:
    print("Loading PyTorch model...")
    # 1. Re-define the model architecture
    model = models.resnet18(pretrained=False)
    num_features = model.fc.in_features
    model.fc = torch.nn.Linear(num_features, NUM_CLASSES)
    
    # 2. Load the saved weights
    model.load_state_dict(torch.load(MODEL_PATH, map_location=DEVICE))
    model.to(DEVICE)
    model.eval()
    
    GLOBAL_MODEL = model
    print("✅ Model loaded successfully.")

except Exception as e:
    print(f"❌ ERROR: Could not load model from {MODEL_PATH}. Check file path and classes.")
    print(f"Details: {e}")
    GLOBAL_MODEL = None


# --- PREDICTION FUNCTION ---

def get_prediction(image_file_data):
    """
    Takes raw image file data, runs prediction, and returns a single predicted class string.
    """
    if GLOBAL_MODEL is None:
        return "Model Unavailable - Check startup logs."

    try:
        # 1. Open the image from the raw file data without saving it to disk
        img = Image.open(BytesIO(image_file_data)).convert("RGB")
        
        # 2. Transform and move to device
        img_tensor = TRANSFORM(img).unsqueeze(0).to(DEVICE)
        
        # 3. Inference
        with torch.no_grad():
            outputs = GLOBAL_MODEL(img_tensor)
            probs = F.softmax(outputs, dim=1)
            max_prob, pred_idx = torch.max(probs, 1)
            
            # 4. Apply confidence threshold
            if max_prob.item() < CONF_THRESHOLD:
                return "Unknown Document"
            else:
                return CLASSES[pred_idx.item()]
                
    except Exception as e:
        print(f"Prediction processing error: {e}")
        return "Error during prediction processing"