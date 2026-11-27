import logging
import os
from pathlib import Path
import re
import tempfile
import uuid

import cv2
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db.models import Count
from django.db.models.functions import TruncDate
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.template.loader import get_template
from datetime import date, datetime, timedelta

from deepface import DeepFace
from django.conf import settings
from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont
import pytesseract

# Point pytesseract at the Homebrew-installed binary explicitly.
# This prevents PATH issues when Django is launched from an IDE or
# a process that doesn't inherit the shell PATH.
_tesseract_candidates = [
    '/opt/homebrew/bin/tesseract',   # Apple Silicon Mac (default Homebrew prefix)
    '/usr/local/bin/tesseract',      # Intel Mac Homebrew prefix
    '/usr/bin/tesseract',            # Linux system install
]
for _t in _tesseract_candidates:
    if os.path.isfile(_t):
        pytesseract.pytesseract.tesseract_cmd = _t
        break
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status

try:
    from django_ratelimit.decorators import ratelimit
    from django_ratelimit.exceptions import Ratelimited
    RATELIMIT_AVAILABLE = True
except ImportError:
    RATELIMIT_AVAILABLE = False

try:
    from pdf2image import convert_from_path
    PDF2IMAGE_AVAILABLE = True
except ImportError:
    PDF2IMAGE_AVAILABLE = False

# ---------------------------------------------------------------------------
# Magic-byte signatures — replaces deprecated imghdr (removed in Python 3.13+)
# ---------------------------------------------------------------------------
_MAGIC_BYTES = {
    b'\xff\xd8\xff': 'image/jpeg',
    b'\x89PNG\r\n\x1a\n': 'image/png',
    b'RIFF': 'image/webp',   # RIFF....WEBP — checked further below
    b'%PDF': 'application/pdf',
    b'GIF87a': 'image/gif',
    b'GIF89a': 'image/gif',
}


def _detect_mime(header: bytes) -> str | None:
    """Return the MIME type from the first bytes of a file, or None."""
    # WebP: bytes 0-3 == RIFF, bytes 8-12 == WEBP
    if header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        return 'image/webp'
    for magic, mime in _MAGIC_BYTES.items():
        if header[:len(magic)] == magic:
            return mime
    return None

from xhtml2pdf import pisa

from . import utils as ml_utils
from .models import StampDocument, VerifiedDocument
from .sa_id_validation import validateSAID

logger = logging.getLogger('live_certifier')


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def validate_upload(file, allowed_types, max_mb):
    """
    Validates an uploaded file's type and size.
    Uses magic-byte detection — does not rely on imghdr (removed in Python 3.13+).
    Returns (True, None) if valid, (False, 'error message') if not.
    """
    if file.size > max_mb * 1024 * 1024:
        return False, f"File exceeds the {max_mb} MB size limit."

    # Content-type header check (browser-supplied, not fully trusted)
    if file.content_type not in allowed_types:
        return False, (
            f"File type '{file.content_type}' is not allowed. "
            f"Accepted types: {', '.join(allowed_types)}."
        )

    # Magic-byte check (trusted)
    header = file.read(512)
    file.seek(0)

    detected_mime = _detect_mime(header)
    if detected_mime is None:
        return False, (
            "Could not determine file type from file contents. "
            "Please upload a valid image (JPG, PNG, WebP) or PDF."
        )

    if detected_mime not in allowed_types:
        return False, (
            f"File contents do not match the declared type. "
            f"Detected: '{detected_mime}'. Allowed: {', '.join(allowed_types)}."
        )

    return True, None


# ---------------------------------------------------------------------------
# Image merging and stamp helpers
# ---------------------------------------------------------------------------

def merge_images_with_custom_layout(doc_front_path, stamp_path, doc_back_path=None, document_type=None):
    """
    Merges images onto a PDF based on document type and applies a dated stamp.
    Returns the path to the generated PDF.
    """
    try:
        if not stamp_path or not os.path.exists(stamp_path):
            raise FileNotFoundError(f"Stamp image not found at {stamp_path}")

        doc_front = Image.open(doc_front_path).convert("RGB")
        stamp_img = Image.open(stamp_path).convert("RGB")

        doc_back = None
        if doc_back_path and os.path.exists(doc_back_path):
            doc_back = Image.open(doc_back_path).convert("RGB")

        MAX_DOC_WIDTH = 500

        def resize_and_preserve_aspect_ratio(image, max_width):
            width, height = image.size
            if width > max_width:
                new_width = max_width
                new_height = int(height * (new_width / width))
                return image.resize((new_width, new_height), Image.Resampling.LANCZOS)
            return image

        doc_front = resize_and_preserve_aspect_ratio(doc_front, MAX_DOC_WIDTH)
        if doc_back:
            doc_back = resize_and_preserve_aspect_ratio(doc_back, MAX_DOC_WIDTH)

        doc_front_size = doc_front.size
        doc_back_size = doc_back.size if doc_back else (0, 0)
        original_stamp_size = stamp_img.size

        old_date_bbox_on_stamp = (150, 150, 320, 180)

        margin = 75
        spacing = 50

        if document_type in ["ID Card", "Drivers License"]:
            total_doc_height = doc_front_size[1] + doc_back_size[1] + spacing
            required_height = total_doc_height + original_stamp_size[1] + (margin * 2) + 200
        else:
            total_doc_height = doc_front_size[1]
            required_height = total_doc_height + original_stamp_size[1] + (margin * 2) + 200

        canvas_width = max(doc_front_size[0], original_stamp_size[0]) + (margin * 2)
        white_bg = Image.new("RGB", (canvas_width, required_height), "white")

        y_front = margin
        white_bg.paste(doc_front, (margin, y_front))

        if doc_back:
            y_back = y_front + doc_front_size[1] + spacing
            white_bg.paste(doc_back, (margin, y_back))
            y_stamp = y_back + doc_back_size[1] + 200
        else:
            y_stamp = y_front + doc_front_size[1] + 200

        white_bg.paste(stamp_img, (white_bg.width - original_stamp_size[0] - margin, y_stamp))

        draw = ImageDraw.Draw(white_bg)
        current_date = datetime.now().strftime("%d-%m-%Y")
        try:
            font = ImageFont.truetype("Arial.ttf", 25)
        except IOError:
            font = ImageFont.load_default()

        draw.text((100, 500), current_date, fill="black", font=font)

        temp_image_path = tempfile.mktemp(suffix='.jpg', dir=settings.MEDIA_ROOT)
        white_bg.save(temp_image_path)
        pdf = FPDF()
        pdf.add_page()
        pdf_width = 190
        pdf_height = (white_bg.height / white_bg.width) * pdf_width
        pdf.image(temp_image_path, x=10, y=10, w=pdf_width, h=pdf_height)
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        output_pdf_path = os.path.join(settings.MEDIA_ROOT, f"certified_{document_type}_{timestamp}.pdf")
        pdf.output(output_pdf_path)
        if os.path.exists(temp_image_path):
            os.remove(temp_image_path)
        logger.info(f"PDF created successfully at: {output_pdf_path}")
        return output_pdf_path

    except Exception as e:
        logger.error(f"An error occurred during merging: {str(e)}", exc_info=True)
        return None


def modify_stamp_date(original_stamp_path):
    """
    Performs OCR, replaces the date with the current date, and saves the modified stamp.
    """
    MODIFIED_STAMP_PATH = tempfile.mktemp(suffix='.jpg', dir=settings.MEDIA_ROOT)

    try:
        import numpy as np
        try:
            pil_stamp = Image.open(original_stamp_path).convert("RGB")
            img = cv2.cvtColor(np.array(pil_stamp), cv2.COLOR_RGB2BGR)
        except Exception as pil_err:
            logger.error(f"Pillow could not open stamp at {original_stamp_path}: {pil_err}")
            return None

        if img is None:
            logger.warning(f"Could not read image from {original_stamp_path}")
            return None

        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        _, thresh = cv2.threshold(gray, 150, 255, cv2.THRESH_BINARY_INV)
        processed_pil_img = Image.fromarray(cv2.cvtColor(thresh, cv2.COLOR_GRAY2BGR))

        text_data = pytesseract.image_to_data(processed_pil_img, output_type=pytesseract.Output.DICT)
        date_pattern = r'^\d{1,2}\s+(?:SEP|OCT|NOV|DEC|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG)\s+\d{4}$'

        date_box = None
        for i, word in enumerate(text_data['text']):
            if re.match(date_pattern, word.strip(), re.IGNORECASE):
                date_box = {
                    'left': text_data['left'][i],
                    'top': text_data['top'][i],
                    'width': text_data['width'][i],
                    'height': text_data['height'][i],
                    'text': word,
                }
                break

        if not date_box:
            logger.warning("OCR failed to find a recognizable date pattern. Skipping replacement.")
            return original_stamp_path

        stamp_pil = Image.open(original_stamp_path).convert("RGB")
        draw = ImageDraw.Draw(stamp_pil)
        current_date_str = datetime.now().strftime('%d %b %Y').upper()

        try:
            font = ImageFont.truetype("arial.ttf", size=int(date_box['height'] * 1.1))
        except IOError:
            font = ImageFont.load_default()

        padding = 5
        x1 = date_box['left'] - padding
        y1 = date_box['top'] - padding
        x2 = date_box['left'] + date_box['width'] + padding
        y2 = date_box['top'] + date_box['height'] + padding

        draw.rectangle([int(x1), int(y1), int(x2), int(y2)], fill=(255, 255, 255))

        x_center = (x1 + x2) / 2
        y_center = (y1 + y2) / 2

        try:
            bbox = draw.textbbox((0, 0), current_date_str, font=font)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
        except AttributeError:
            text_w, text_h = draw.textsize(current_date_str, font=font)

        draw.text(
            (x_center - (text_w / 2), y_center - (text_h / 2)),
            current_date_str,
            fill=(40, 40, 40),
            font=font,
        )

        stamp_pil.save(MODIFIED_STAMP_PATH)
        return MODIFIED_STAMP_PATH

    except Exception as e:
        logger.error(f"Error during OCR/Stamp modification: {e}", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# verify view (Gate 3 & 4)
# ---------------------------------------------------------------------------

def _ratelimit_view(view_func, key, rate):
    """Apply ratelimit decorator only when the library is available."""
    if RATELIMIT_AVAILABLE:
        return ratelimit(key=key, rate=rate, block=True)(view_func)
    return view_func


@api_view(['POST'])
def verify(request):
    """
    PUBLIC endpoint — no login required. Called by any citizen from the live cam page.

    Gate 3a: Re-extracts and validates the SA ID from the stored document,
             then checks it matches the ID stored in the database at upload time.
    Gate 3b: DeepFace ArcFace biometric comparison.
    Gate 4:  Stamp + certified PDF generation.
    """
    if RATELIMIT_AVAILABLE:
        from django_ratelimit.core import is_ratelimited
        limited = is_ratelimited(
            request, group='verify', key='ip', rate='10/m', increment=True
        )
        if limited:
            return Response(
                {"error": "Too many requests. Please wait a moment and try again."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

    live_face_file = request.FILES.get('live_face')
    uploaded_file_url = request.POST.get('uploaded_file_url')
    uploaded_back_file_url = request.POST.get('uploaded_back_file_url')
    document_type = request.POST.get('document_type')

    if not uploaded_file_url:
        return Response(
            {"message": "❌ Missing the uploaded document URL."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not live_face_file or not document_type:
        return Response(
            {"message": "❌ Missing required fields: 'live_face' and 'document_type' are mandatory."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Build a consistent lookup key from the URL the frontend sent back
    lookup_key = 'verified_documents/' + os.path.basename(uploaded_file_url)

    try:
        audit_record = VerifiedDocument.objects.get(document_file=lookup_key)
    except VerifiedDocument.DoesNotExist:
        return Response(
            {"message": "❌ No record of this document found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    doc_front_path = audit_record.document_file.path

    doc_back_path = None
    if document_type in ["ID Card", "Drivers License"] and uploaded_back_file_url:
        back_lookup = 'verified_documents/' + os.path.basename(uploaded_back_file_url)
        try:
            doc_back_path = VerifiedDocument.objects.get(document_file=back_lookup).document_file.path
        except VerifiedDocument.DoesNotExist:
            logger.warning("Back document record not found. Skipping.")

    # --- Gate 3a: Re-validate the ID from the document ---
    # Cross-check against the ID stored in the DB at upload time (not from the client).
    # This prevents a document-swap attack between Gate 2 and Gate 3.
    id_validation_result = extract_and_validate_id(doc_front_path)

    if not id_validation_result['success']:
        audit_record.is_verified = False
        audit_record.save()
        return Response(
            {"message": "❌ ID Verification Failed: " + id_validation_result['reason']},
            status=status.HTTP_400_BAD_REQUEST,
        )

    server_extracted_id = id_validation_result['id_number']
    logger.info(f"[Gate 3a] Server re-extracted ID: {server_extracted_id}")

    # Compare against the ID stored in the database at prediction time
    if audit_record.extracted_id_number and audit_record.extracted_id_number != server_extracted_id:
        audit_record.is_verified = False
        audit_record.save()
        return Response(
            {
                "message": (
                    f"❌ ID Mismatch: The ID on the document now ({server_extracted_id}) "
                    f"does not match the ID recorded when the document was uploaded "
                    f"({audit_record.extracted_id_number}). "
                    "This document may have been swapped. Certification denied."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    temp_live_face_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as temp_live_face:
            for chunk in live_face_file.chunks():
                temp_live_face.write(chunk)
            temp_live_face_path = temp_live_face.name

        # --- Gate 3b: Face recognition ---
        verification_result = verify_faces(doc_front_path, temp_live_face_path)

        if verification_result:
            audit_record.is_verified = True

            stamp_path = get_default_stamp_path()
            if not stamp_path or not os.path.exists(stamp_path):
                return Response(
                    {"message": "❌ No stamp found in the system."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            modified_stamp_path = modify_stamp_date(stamp_path)
            output_pdf_path = merge_images_with_custom_layout(
                doc_front_path, modified_stamp_path, doc_back_path, document_type
            )

            if not output_pdf_path:
                raise Exception("Failed to create the certified PDF document.")

            from django.core.files import File
            with open(output_pdf_path, 'rb') as f:
                audit_record.document_file.save(os.path.basename(output_pdf_path), File(f), save=True)

            message = "✅ Verification Successful! Certified PDF created."
            response_status = status.HTTP_200_OK

            if modified_stamp_path and os.path.exists(modified_stamp_path):
                os.remove(modified_stamp_path)
            if os.path.exists(output_pdf_path):
                os.remove(output_pdf_path)

        else:
            audit_record.is_verified = False
            audit_record.save()
            message = (
                f"❌ Face Verification Failed: The face captured does not match "
                f"the photo on the {document_type}. Certification denied."
            )
            response_status = status.HTTP_400_BAD_REQUEST

        return Response(
            {
                "message": message,
                "pdf_path": request.build_absolute_uri(audit_record.document_file.url) if verification_result else None,
            },
            status=response_status,
        )

    except Exception as e:
        logger.error(f"An error occurred during verification: {e}", exc_info=True)
        return Response(
            {"message": f"An unexpected error occurred: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    finally:
        if temp_live_face_path and os.path.exists(temp_live_face_path):
            os.unlink(temp_live_face_path)


# ---------------------------------------------------------------------------
# Helper: default stamp path
# ---------------------------------------------------------------------------

def get_default_stamp_path():
    """Fetches the path of the latest uploaded stamp from the database."""
    default_stamp_path = os.path.join(
        settings.BASE_DIR, 'static', 'stamps', 'default_stamp.jpg'
    )

    try:
        latest_stamp = StampDocument.objects.latest('id')
        return latest_stamp.stamp.path
    except StampDocument.DoesNotExist:
        if os.path.exists(default_stamp_path):
            logger.info("No stamp found in database. Using default stamp.")
            return default_stamp_path
        else:
            logger.error(
                f"No stamps found in the database and no default stamp exists at {default_stamp_path}"
            )
            return None
    except Exception as e:
        logger.error(f"Error fetching stamp path: {e}", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# OCR — multi-stage production pipeline (item 12)
# ---------------------------------------------------------------------------

def _deskew(image):
    """Rotate the image to correct text skew."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return image
    all_points = []
    for c in contours:
        if cv2.contourArea(c) > 100:
            all_points.extend(c.reshape(-1, 2).tolist())
    if len(all_points) < 5:
        return image
    import numpy as np
    pts = np.array(all_points, dtype=np.float32)
    rect = cv2.minAreaRect(pts)
    angle = rect[-1]
    if angle < -45:
        angle += 90
    if abs(angle) < 0.5:
        return image
    h, w = image.shape[:2]
    M = cv2.getRotationMatrix2D((w // 2, h // 2), angle, 1.0)
    return cv2.warpAffine(image, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def _preprocess_for_ocr(img_cv):
    """
    Returns a preprocessed OpenCV image suitable for Tesseract OCR.
    Applies CLAHE, denoising, adaptive threshold, deskew, sharpening and scaling.
    """
    import numpy as np

    # Grayscale
    gray = cv2.cvtColor(img_cv, cv2.COLOR_BGR2GRAY)

    # CLAHE
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    gray = clahe.apply(gray)

    # Gaussian blur
    gray = cv2.GaussianBlur(gray, (3, 3), 0)

    # Adaptive threshold
    gray = cv2.adaptiveThreshold(
        gray, 255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        blockSize=11, C=2,
    )

    # Back to BGR for deskew (which works on BGR)
    gray_bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    deskewed = _deskew(gray_bgr)
    gray2 = cv2.cvtColor(deskewed, cv2.COLOR_BGR2GRAY)

    # Sharpening
    kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    sharpened = cv2.filter2D(gray2, -1, kernel)

    # Scale up if narrow
    h, w = sharpened.shape
    if w < 1000:
        new_w = 1500
        new_h = int(h * new_w / w)
        sharpened = cv2.resize(sharpened, (new_w, new_h), interpolation=cv2.INTER_CUBIC)

    return sharpened


def _normalise_ocr(text):
    """Replace common OCR misreads with their digit equivalents."""
    return (
        text
        .replace('O', '0').replace('o', '0')
        .replace('I', '1').replace('l', '1')
        .replace('B', '8').replace('S', '5')
        .replace('G', '6').replace('b', '6')
        .replace('Z', '2')
    )


# Visually similar digit substitutions — for each digit, the other digits
# that OCR commonly confuses it with on SA ID documents.
_DIGIT_CONFUSABLES = {
    '0': ['0', '8', '6', '9'],
    '1': ['1', '7', '4'],
    '2': ['2', '7', '1'],
    '3': ['3', '8', '9'],
    '4': ['4', '1', '9'],
    '5': ['5', '6', '8'],
    '6': ['6', '0', '8', '5'],
    '7': ['7', '1', '2'],
    '8': ['8', '0', '3', '6'],
    '9': ['9', '0', '4', '3'],
}


def _try_correct_candidate(candidate: str):
    """
    Given a 13-digit string that failed Luhn validation, systematically try
    replacing each digit with its visually similar alternatives.

    Pass 1: single-digit corrections (fast — 13 × ~3 tries = ~39 checks)
    Pass 2: two-digit corrections (slower — ~39² / 2 = ~760 checks)

    Returns the first corrected string that passes validateSAID(), or None.
    Prefers single-digit corrections over two-digit ones.
    """
    confusables = _DIGIT_CONFUSABLES

    # Pass 1: single-digit
    for pos in range(13):
        orig = candidate[pos]
        for sub in confusables.get(orig, []):
            if sub == orig:
                continue
            corrected = candidate[:pos] + sub + candidate[pos + 1:]
            if validateSAID(corrected):
                logger.info(
                    f"[OCR 1-digit fix] pos={pos}: '{orig}'→'{sub}' "
                    f"'{candidate}' → '{corrected}'"
                )
                return corrected

    # Pass 2: two-digit corrections
    for i in range(13):
        orig_i = candidate[i]
        for sub_i in confusables.get(orig_i, []):
            if sub_i == orig_i:
                continue
            s1 = candidate[:i] + sub_i + candidate[i + 1:]
            for j in range(i + 1, 13):
                orig_j = s1[j]
                for sub_j in confusables.get(orig_j, []):
                    if sub_j == orig_j:
                        continue
                    s2 = s1[:j] + sub_j + s1[j + 1:]
                    if validateSAID(s2):
                        logger.info(
                            f"[OCR 2-digit fix] pos{i}: '{orig_i}'→'{sub_i}', "
                            f"pos{j}: '{orig_j}'→'{sub_j}' "
                            f"'{candidate}' → '{s2}'"
                        )
                        return s2

    return None


def _extract_candidates(text):
    """Extract all plausible 13-digit ID candidates from normalised OCR text."""
    candidates = []
    no_space = text.replace(' ', '').replace('\n', '')

    # Pattern 1: contiguous 13 digits
    for m in re.finditer(r'\b\d{13}\b', no_space):
        candidates.append(m.group())

    # Pattern 2: fragmented 6+4+3
    for m in re.finditer(r'(\d{6})\s*(\d{4})\s*(\d{3})', text):
        joined = m.group(1) + m.group(2) + m.group(3)
        if len(joined) == 13:
            candidates.append(joined)

    # Pattern 3: any run of 13+ digits — try every 13-digit window
    for m in re.finditer(r'\d{13,}', no_space):
        s = m.group()
        for i in range(len(s) - 12):
            candidates.append(s[i:i + 13])

    return candidates


def extract_id_number_from_image(image_path: str):
    """
    Multi-stage OCR pipeline to extract a South African 13-digit ID number.

    Returns:
      {
        'found': bool,
        'id_number': str or None,
        'confidence': 'high' | 'low' | None,
        'raw_candidates': [list of strings],
      }
    """
    empty = {'found': False, 'id_number': None, 'confidence': None, 'raw_candidates': []}

    if not os.path.exists(image_path):
        logger.error(f"Image file not found at {image_path}")
        return empty

    # --- PDF support (item 17) ---
    ext = Path(image_path).suffix.lower()
    if ext == '.pdf':
        if not PDF2IMAGE_AVAILABLE:
            logger.warning("pdf2image is not installed; cannot process PDF.")
            return {
                **empty,
                'error': (
                    'PDF conversion failed. Please upload an image file (JPG or PNG) instead.'
                ),
            }
        try:
            pages = convert_from_path(image_path, dpi=300, first_page=1, last_page=1)
            with tempfile.NamedTemporaryFile(delete=False, suffix='.png') as tmp:
                pages[0].save(tmp.name, 'PNG')
                tmp_path = tmp.name
            result = extract_id_number_from_image(tmp_path)
            os.unlink(tmp_path)
            return result
        except Exception as e:
            logger.error(f"PDF conversion failed: {e}", exc_info=True)
            return {
                **empty,
                'error': (
                    'PDF conversion failed. Please upload an image file (JPG or PNG) instead.'
                ),
            }

    try:
        # Use Pillow to open the image — handles .jpeg, .jpg, .png, .webp and
        # any other extension correctly. cv2.imread() fails silently on .jpeg
        # (four-letter extension) on macOS and some Linux builds.
        import numpy as np
        try:
            pil_open = Image.open(image_path).convert("RGB")
            img_cv = cv2.cvtColor(np.array(pil_open), cv2.COLOR_RGB2BGR)
        except Exception as pil_err:
            logger.error(f"Pillow could not open image at {image_path}: {pil_err}")
            return empty

        if img_cv is None:
            logger.error(f"cv2 could not read image at {image_path}")
            return empty

        # Stage 1: build preprocessed image
        preprocessed = _preprocess_for_ocr(img_cv)
        pre_pil = Image.fromarray(preprocessed)
        orig_pil = pil_open  # reuse the already-opened Pillow image

        # Also try an inverted version — some ID documents have white digits
        # on a dark background (e.g. green ID book spine area)
        inverted = cv2.bitwise_not(preprocessed)
        inv_pil = Image.fromarray(inverted)

        # Pick the best of preprocessed vs original vs inverted
        def _quick_digit_count(img):
            try:
                t = pytesseract.image_to_string(
                    img, config='--psm 6 --oem 3 -c tessedit_char_whitelist=0123456789'
                )
                return sum(c.isdigit() for c in t)
            except Exception:
                return 0

        counts = {
            'preprocessed': _quick_digit_count(pre_pil),
            'original':     _quick_digit_count(orig_pil),
            'inverted':     _quick_digit_count(inv_pil),
        }
        best_key = max(counts, key=counts.get)
        best_pil = {'preprocessed': pre_pil, 'original': orig_pil, 'inverted': inv_pil}[best_key]
        logger.info(f"[OCR] digit counts — {counts} — using '{best_key}'")

        # Run ALL image variants through Stage 2, not just the winner.
        # More input → more candidates → higher chance of a Luhn match.
        image_variants = [pre_pil, orig_pil, inv_pil]

        # Stage 2: multi-config Tesseract across all image variants
        # 3 variants × 4 configs = up to 12 Tesseract passes — maximises candidate coverage
        configs = [
            '--psm 6 --oem 3 -c tessedit_char_whitelist=0123456789',
            '--psm 11 --oem 3 -c tessedit_char_whitelist=0123456789',
            '--psm 6 --oem 3',
            '--psm 4 --oem 3',
        ]
        all_texts = []
        for variant_img in image_variants:
            for cfg in configs:
                try:
                    txt = pytesseract.image_to_string(variant_img, config=cfg)
                    all_texts.append(txt)
                except Exception as e:
                    logger.warning(f"Tesseract config {cfg!r} failed: {e}")

        # Stage 3: collect candidates from all results
        all_candidates = []
        for txt in all_texts:
            norm = _normalise_ocr(txt)
            all_candidates.extend(_extract_candidates(norm))

        logger.info(f"[OCR] raw candidates: {all_candidates}")

        # Stage 4: validate and score
        # First pass — exact Luhn match
        valid_candidates = [c for c in all_candidates if validateSAID(c)]

        if valid_candidates:
            from collections import Counter
            winner = Counter(valid_candidates).most_common(1)[0][0]
            return {
                'found': True,
                'id_number': winner,
                'confidence': 'high',
                'raw_candidates': list(set(all_candidates)),
            }

        # Second pass — single-digit OCR correction
        # Try each unique candidate and attempt to fix one misread digit.
        logger.info(f"[OCR] No exact Luhn match. Attempting single-digit correction on {len(set(all_candidates))} candidates.")
        corrected_candidates = []
        for candidate in set(all_candidates):
            if len(candidate) == 13 and candidate.isdigit():
                fixed = _try_correct_candidate(candidate)
                if fixed:
                    corrected_candidates.append(fixed)

        if corrected_candidates:
            from collections import Counter
            winner = Counter(corrected_candidates).most_common(1)[0][0]
            logger.info(f"[OCR] Correction winner: {winner}")
            return {
                'found': True,
                'id_number': winner,
                'confidence': 'high',
                'raw_candidates': list(set(all_candidates)),
            }

        # No valid candidate even after correction — return best guess
        if all_candidates:
            best_guess = max(all_candidates, key=lambda c: sum(ch.isdigit() for ch in c))
            return {
                'found': True,
                'id_number': best_guess,
                'confidence': 'low',
                'raw_candidates': list(set(all_candidates)),
            }

        return empty

    except Exception as e:
        logger.error(f"An error occurred during OCR: {e}", exc_info=True)
        return empty


# ---------------------------------------------------------------------------
# Gate 2 entry point
# ---------------------------------------------------------------------------

def extract_and_validate_id(image_path: str):
    """
    Gate 2: Extracts a 13-digit SA ID number from the document image and
    validates it using the SA Luhn-based algorithm.

    Returns:
      { 'success': True,  'id_number': '...' }
      { 'success': False, 'reason': '...' }
    """
    result = extract_id_number_from_image(image_path)

    if not result.get('found') or result.get('id_number') is None:
        error_detail = result.get('error', '')
        return {
            'success': False,
            'reason': (
                "❌ No ID number could be read from the document. "
                "The image quality may be too low or the ID number is not visible. "
                "Please upload a clearer, well-lit photo and try again."
                + (f" ({error_detail})" if error_detail else '')
            ),
        }

    raw = result['id_number']

    if not (len(raw) == 13 and raw.isdigit()):
        return {
            'success': False,
            'reason': (
                f"❌ An ID-like sequence was found ({raw}) but it is not a valid "
                "13-digit number. Please upload a clearer image."
            ),
        }

    if result['confidence'] == 'low' or not validateSAID(raw):
        return {
            'success': False,
            'reason': (
                f"❌ The ID number found on this document ({raw}) did not pass "
                "the South African ID validation check. "
                "This may mean the document is not authentic, or the image is too "
                "blurry for accurate reading. Please try again with a clearer photo."
            ),
        }

    return {'success': True, 'id_number': raw}


# ---------------------------------------------------------------------------
# Face verification
# ---------------------------------------------------------------------------

def save_uploaded_file_to_disk(uploaded_file, prefix="file"):
    """Save an uploaded file to disk and return the file path."""
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.jpg', prefix=prefix)

    if hasattr(uploaded_file, 'chunks'):
        for chunk in uploaded_file.chunks():
            temp_file.write(chunk)
    elif hasattr(uploaded_file, 'read'):
        temp_file.write(uploaded_file.read())
    elif isinstance(uploaded_file, str):
        return uploaded_file
    else:
        raise ValueError(f"Unsupported file type: {type(uploaded_file)}")

    temp_file.close()
    return temp_file.name


def verify_faces(face1_path, face2_path):
    """
    Gate 3b: Compares two face images using DeepFace ArcFace.
    Returns True only if the faces are verified as the same person.
    """
    try:
        logger.info(f"Starting face verification: document={face1_path}, live={face2_path}")

        result = DeepFace.verify(
            img1_path=face1_path,
            img2_path=face2_path,
            enforce_detection=False,
            model_name="ArcFace",
            detector_backend="opencv",
        )

        is_same = result['verified']
        distance = result.get('distance', 0)
        threshold = result.get('threshold', 0)

        logger.info(
            f"ArcFace | Distance: {distance:.4f} | Threshold: {threshold:.4f} | Verified: {is_same}"
        )

        return is_same

    except Exception as e:
        logger.error(f"DeepFace error during verification: {e}", exc_info=True)
        return False


def predict_document_type(document_file_object):
    if not document_file_object:
        return "No image file provided."
    try:
        document_data = document_file_object.read()
    except Exception as e:
        return f"Failed to read image data: {e}"
    return ml_utils.get_prediction(document_data)


MODIFIED_STAMP_PATH = None  # Deprecated module-level path — now generated per-request via tempfile


# ---------------------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------------------

def home(request):
    return render(request, "index.html")


def live_verification_page(request):
    return render(request, 'livecam_verification.html')


def secure_verification(request):
    return render(request, "secure-verification.html")


# ---------------------------------------------------------------------------
# predict_document (Gate 1 + Gate 2)
# ---------------------------------------------------------------------------

@api_view(['POST'])
def predict_document(request):
    """
    Gate 1: AI model confirms the document type matches what the user selected.
    Gate 2: OCR extracts the SA ID number and validates it via the Luhn algorithm.

    Marriage Certificate is flagged as not yet implemented.
    """
    if RATELIMIT_AVAILABLE:
        from django_ratelimit.core import is_ratelimited
        limited = is_ratelimited(
            request, group='predict_document', key='ip', rate='10/m', increment=True
        )
        if limited:
            return Response(
                {"error": "Too many requests. Please wait a moment and try again."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

    document = request.FILES.get('document_image')
    document_type = request.POST.get('document_type')

    if not document:
        return Response(
            {"error": "No document image provided. Please upload an image with key 'document_image'."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- File validation ---
    valid, err = validate_upload(
        document,
        ['image/jpeg', 'image/png', 'image/webp', 'application/pdf'],
        10,
    )
    if not valid:
        return Response({"error": err}, status=status.HTTP_400_BAD_REQUEST)

    # --- Read the file bytes ONCE — reused for AI prediction and saving ---
    # validate_upload above reads 512 bytes then seeks back to 0, so the
    # stream is still at the start here. We read all bytes now so neither
    # predict_document_type nor ContentFile() need to touch the stream again.
    document_bytes = document.read()
    if not document_bytes:
        return Response(
            {"error": "Uploaded file is empty."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Marriage Certificate: Coming Soon ---
    if document_type == "Marriage Certificate":
        return Response(
            {
                "error": (
                    "🚧 Marriage Certificate certification is not yet available. "
                    "This feature is coming soon. Please check back later."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Gate 1: AI document type prediction (uses document_bytes, not the stream) ---
    predicted_value = ml_utils.get_prediction(document_bytes)

    if predicted_value == "No image file provided." or predicted_value.startswith("Failed to read"):
        return Response({"error": predicted_value}, status=status.HTTP_400_BAD_REQUEST)

    expected_type = document_type
    if document_type in ["ID Card", "ID Book"]:
        expected_type = "ID"

    is_match = expected_type == predicted_value

    if not is_match:
        return Response(
            {
                "predicted_value": predicted_value,
                "message": (
                    f"❌ Document type mismatch. You selected '{document_type}' "
                    f"but our system identified this as '{predicted_value}'. "
                    "Please upload the correct document."
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Save the file via default_storage (uses document_bytes — stream already exhausted) ---
    document_file_name = default_storage.save(
        'verified_documents/' + f'{uuid.uuid4()}-{document.name}',
        ContentFile(document_bytes),
    )
    saved_file_path = default_storage.path(document_file_name)
    temp_file_url = default_storage.url(document_file_name)

    # --- Gate 2: OCR extraction + SA ID validation ---
    id_validation_result = extract_and_validate_id(saved_file_path)

    if not id_validation_result['success']:
        if os.path.exists(saved_file_path):
            os.remove(saved_file_path)
        return Response(
            {"error": id_validation_result['reason']},
            status=status.HTTP_400_BAD_REQUEST,
        )

    extracted_id = id_validation_result['id_number']
    logger.info(f"[Gate 2 PASSED] Valid SA ID extracted: {extracted_id}")

    email = request.POST.get('email')

    # --- Save the audit record (extracted ID stored server-side for Gate 3a) ---
    VerifiedDocument.objects.create(
        document_type=document_type,
        prediction_status='correct',
        document_file=document_file_name,
        is_verified=False,
        delivery_email=email,
        extracted_id_number=extracted_id,
    )

    return Response(
        {
            "predicted_value": "matched",
            "message": "✅ Document verified. Valid SA ID found.",
            "temp_file_url": temp_file_url,
            "extracted_id": extracted_id,
        },
        status=status.HTTP_200_OK,
    )


# ---------------------------------------------------------------------------
# upload_stamp
# ---------------------------------------------------------------------------

@login_required
@staff_member_required
@api_view(['POST'])
def upload_stamp(request):
    """API endpoint to upload a new stamp image."""
    if RATELIMIT_AVAILABLE:
        from django_ratelimit.core import is_ratelimited
        limited = is_ratelimited(
            request, group='upload_stamp', key='ip', rate='5/m', increment=True
        )
        if limited:
            return Response(
                {"error": "Too many requests. Please wait a moment and try again."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

    stamp_file = request.FILES.get('stamp_image')

    if not stamp_file:
        return Response(
            {"message": "❌ No stamp image provided. Please upload an image with key 'stamp_image'."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    valid, err = validate_upload(
        stamp_file,
        ['image/jpeg', 'image/png', 'image/webp'],
        5,
    )
    if not valid:
        return Response({"error": err}, status=status.HTTP_400_BAD_REQUEST)

    try:
        new_stamp = StampDocument(stamp=stamp_file)
        new_stamp.save()

        return Response(
            {
                "message": "✅ Stamp uploaded successfully.",
                "stamp_id": new_stamp.id,
                "uploaded_at": new_stamp.uploaded_at,
                "stamp_path": new_stamp.stamp.url,
            },
            status=status.HTTP_201_CREATED,
        )

    except Exception as e:
        logger.error(f"Failed to upload stamp: {e}", exc_info=True)
        return Response(
            {"message": f"❌ Failed to upload stamp: {e}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ---------------------------------------------------------------------------
# dashboard (item 2 + 16)
# ---------------------------------------------------------------------------

@login_required
@staff_member_required
def dashboard(request):
    """Renders the dashboard with real data and audit reports."""
    total_docs_uploaded = VerifiedDocument.objects.count()
    total_successful_predictions = VerifiedDocument.objects.filter(prediction_status='correct').count()
    total_unsuccessful_predictions = VerifiedDocument.objects.filter(prediction_status='incorrect').count()
    total_certified_docs = VerifiedDocument.objects.filter(is_verified=True).count()
    total_failed_verifications = VerifiedDocument.objects.filter(is_verified=False).count()

    total_verifications = total_certified_docs + total_failed_verifications
    success_rate = (total_certified_docs / total_verifications) * 100 if total_verifications > 0 else 0

    today = date.today()
    last_week = today - timedelta(days=6)

    certifications_by_day = (
        VerifiedDocument.objects.filter(
            verification_date__date__range=[last_week, today]
        )
        .annotate(day=TruncDate('verification_date'))
        .values('day')
        .annotate(count=Count('id'))
        .order_by('day')
    )

    chart_labels = [
        (last_week + timedelta(days=i)).strftime('%a, %b %d') for i in range(7)
    ]
    chart_data = [0] * 7
    date_to_index = {
        day.strftime('%a, %b %d'): i
        for i, day in enumerate([last_week + timedelta(days=i) for i in range(7)])
    }
    for item in certifications_by_day:
        day_str = item['day'].strftime('%a, %b %d')
        if day_str in date_to_index:
            chart_data[date_to_index[day_str]] = item['count']

    # Paginated audit report (20 per page)
    all_reports = VerifiedDocument.objects.all().order_by('-verification_date')
    paginator = Paginator(all_reports, 20)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    stamps = StampDocument.objects.all().order_by('-uploaded_at')

    context = {
        'total_docs_uploaded': total_docs_uploaded,
        'total_successful_predictions': total_successful_predictions,
        'total_unsuccessful_predictions': total_unsuccessful_predictions,
        'total_certified_docs': total_certified_docs,
        'success_rate': round(success_rate, 2),
        'total_failed_verifications': total_failed_verifications,
        'chart_labels': chart_labels,
        'chart_data': chart_data,
        'page_obj': page_obj,
        'stamps': stamps,
    }
    return render(request, 'dashboard.html', context)


# ---------------------------------------------------------------------------
# generate_audit_pdf (item 2 + 6)
# ---------------------------------------------------------------------------

@login_required
@staff_member_required
def generate_audit_pdf(request):
    """Generates a PDF report of all certified documents."""
    audit_reports = VerifiedDocument.objects.all().order_by('-verification_date')

    context = {
        'audit_reports': audit_reports,
        'generated_at': datetime.now(),
    }

    template = get_template('audit_report_pdf.html')
    html = template.render(context)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="LiveCertifier_Audit_Report.pdf"'

    pisa_status = pisa.CreatePDF(html, dest=response)

    if pisa_status.err:
        return HttpResponse('We had some errors <pre>' + html + '</pre>')
    return response


# ---------------------------------------------------------------------------
# Mobile API — health check
# ---------------------------------------------------------------------------

@api_view(['GET'])
def health_check(request):
    """
    GET /api/v1/health/
    Returns 200 OK with system status. Mobile apps use this to confirm the
    server is reachable before starting a certification flow.
    """
    from . import utils as _utils
    return Response({
        "status": "ok",
        "model_loaded": _utils.GLOBAL_MODEL is not None,
        "version": "1.0.0",
    }, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Mobile API — audit list (staff only)
# ---------------------------------------------------------------------------

@login_required
@staff_member_required
@api_view(['GET'])
def audit_list(request):
    """
    GET /api/v1/audit/?page=1
    Returns paginated audit records as JSON for a mobile admin dashboard.
    Requires Authorization: Token <staff-token> header.
    """
    all_records = VerifiedDocument.objects.all().order_by('-verification_date')
    paginator = Paginator(all_records, 20)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    data = []
    for r in page_obj:
        data.append({
            'id': r.id,
            'document_type': r.document_type,
            'verification_date': r.verification_date.isoformat(),
            'is_verified': r.is_verified,
            'prediction_status': r.prediction_status,
            'delivery_email': r.delivery_email,
            'document_url': request.build_absolute_uri(r.document_file.url) if r.document_file else None,
        })

    return Response({
        'count': paginator.count,
        'num_pages': paginator.num_pages,
        'current_page': page_obj.number,
        'results': data,
    }, status=status.HTTP_200_OK)
