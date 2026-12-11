import logging
import mimetypes
import os
import base64
from pathlib import Path
import re
import tempfile
import threading
import uuid

import cv2
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse, FileResponse
from django.shortcuts import render
from django.template.loader import get_template
from datetime import date, datetime, timedelta

# InsightFace app singleton — loaded lazily on first verify_faces() call.
_insightface_app = None
_insightface_lock = threading.Lock()

# DeepFace replaced by InsightFace — no TensorFlow dependency.
from django.conf import settings
from django.core.exceptions import SuspiciousOperation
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
    # Try importing lazily — may have been installed after server start
    try:
        import importlib
        _pdf2image = importlib.import_module('pdf2image')
        convert_from_path = _pdf2image.convert_from_path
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


def _mask_id(id_str: str) -> str:
    """Return a masked SA ID number safe for log output."""
    if len(id_str) >= 6:
        return id_str[:4] + '*****' + id_str[-2:]
    return '[masked]'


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

def _open_doc_image(path):
    """
    Opens a document file as a PIL RGBA image.
    Handles both images (JPG, PNG, etc.) and PDFs (converts first page).
    Returns None if the file cannot be opened.
    """
    ext = Path(path).suffix.lower()
    if ext == '.pdf':
        if not PDF2IMAGE_AVAILABLE:
            logger.error(
                "pdf2image / poppler not installed — cannot open PDF for merging. "
                "Install poppler: brew install poppler"
            )
            return None
        try:
            pages = convert_from_path(path, dpi=150, first_page=1, last_page=1)
            return pages[0].convert("RGBA")
        except Exception as e:
            logger.error(f"PDF→image conversion failed for {path}: {e}", exc_info=True)
            return None
    try:
        return Image.open(path).convert("RGBA")
    except Exception as e:
        logger.error(f"Could not open image {path}: {e}", exc_info=True)
        return None


# A4 dimensions in pixels at 150 DPI — good quality, reasonable file size
A4_W_PX = 1240
A4_H_PX = 1754

# Document types that get the full-A4 transparent-stamp layout
# Only actual certificates — documents that are A4 sized and have no photo
CERTIFICATE_TYPES = {"Matric Certificate", "Birth Certificate", "Death Certificate"}


def merge_images_with_custom_layout(doc_front_path, stamp_path, doc_back_path=None, document_type=None):
    """
    Two layouts depending on document type:

    A) ID Card / Drivers License — white canvas, front + back stacked vertically, stamp placed below.
    B) Certificates and single-page docs — full A4, document fills the page, stamp overlaid
       transparently in the bottom-right corner so no document content is hidden.
    """
    try:
        if not stamp_path or not os.path.exists(stamp_path):
            raise FileNotFoundError(f"Stamp image not found at {stamp_path}")

        stamp_raw = Image.open(stamp_path).convert("RGB")

        # ── Layout B: Full A4 with transparent stamp overlay ─────────────────
        if document_type in CERTIFICATE_TYPES:
            return _merge_certificate_layout(doc_front_path, stamp_raw, document_type)

        # ── Layout A: ID Card / Drivers License — stacked layout ─────────────
        return _merge_card_layout(doc_front_path, stamp_raw, doc_back_path, document_type)

    except Exception as e:
        logger.error(f"An error occurred during merging: {str(e)}", exc_info=True)
        return None


def _make_stamp_transparent(stamp_pil):
    """
    Removes the white/near-white background from a stamp image, returning
    an RGBA image where the background is transparent and only the ink remains.
    This allows the stamp to be overlaid on a document without hiding content.
    """
    import numpy as np

    stamp_rgba = stamp_pil.convert("RGBA")
    data = np.array(stamp_rgba, dtype=np.float32)

    r, g, b, a = data[:,:,0], data[:,:,1], data[:,:,2], data[:,:,3]

    brightness  = (r + g + b) / 3.0
    max_channel = np.maximum(np.maximum(r, g), b)
    min_channel = np.minimum(np.minimum(r, g), b)
    saturation  = np.where(max_channel > 0, (max_channel - min_channel) / max_channel, 0)

    is_background = (brightness > 200) & (saturation < 0.25)
    alpha = np.where(is_background, 0, 255).astype(np.uint8)

    # Soften the edge near the threshold
    partial = (brightness >= 170) & (brightness <= 200) & (saturation < 0.25)
    partial_alpha = ((brightness[partial] - 170) / 30.0 * 255).astype(np.uint8)
    alpha[partial] = 255 - partial_alpha

    data[:,:,3] = alpha
    return Image.fromarray(data.astype(np.uint8), "RGBA")


def _merge_certificate_layout(doc_path, stamp_raw, document_type):
    """
    Layout B — Full A4 page. The document fills the page.
    The stamp (transparent background) is overlaid in the TOP-RIGHT corner.
    """
    # Open and scale document to A4
    doc = _open_doc_image(doc_path)
    if doc is None:
        raise ValueError(f"Could not open document: {doc_path}")

    doc_ratio = doc.width / doc.height
    a4_ratio  = A4_W_PX / A4_H_PX

    if doc_ratio > a4_ratio:
        new_w = A4_W_PX
        new_h = int(A4_W_PX / doc_ratio)
    else:
        new_h = A4_H_PX
        new_w = int(A4_H_PX * doc_ratio)

    doc_resized = doc.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # White A4 canvas
    canvas = Image.new("RGBA", (A4_W_PX, A4_H_PX), (255, 255, 255, 255))

    # Centre document on canvas
    paste_x = (A4_W_PX - new_w) // 2
    paste_y = (A4_H_PX - new_h) // 2
    canvas.paste(doc_resized, (paste_x, paste_y), doc_resized)
 
    stamp_target_w = int(A4_W_PX * 0.9)
    stamp_ratio    = stamp_raw.height / stamp_raw.width
    stamp_target_h = int(stamp_target_w * stamp_ratio)
    stamp_resized  = stamp_raw.resize((stamp_target_w, stamp_target_h), Image.Resampling.LANCZOS)
    stamp_rgba     = _make_stamp_transparent(stamp_resized)

    # Place stamp TOP-RIGHT with a margin
    margin  = int(A4_W_PX * 0.04)
    stamp_x = A4_W_PX - stamp_target_w - margin   # right-aligned
    stamp_y = margin                                # top of the page

    # Composite: stamp ink sits ON TOP of the document
    canvas.alpha_composite(stamp_rgba, dest=(stamp_x, stamp_y))

    return _save_as_pdf(canvas.convert("RGB"), document_type)


def _merge_card_layout(doc_front_path, stamp_raw, doc_back_path, document_type):
    """
    Layout A — A4 canvas.
    For ID Card / Drivers License: front card top-centre, back card below it,
    stamp in bottom-right corner (opaque, with today's date).
    For single-page docs (ID Book, Passport): card centred in upper half,
    stamp in bottom-right.
    Everything fits on one A4 page at a readable size.
    """
    import numpy as np

    # A4 canvas — same dimensions as the certificate layout for consistency
    canvas = Image.new("RGB", (A4_W_PX, A4_H_PX), "white")

    # --- Resize helpers ---
    def fit_to_width(img, target_w):
        ratio = target_w / img.width
        return img.resize((target_w, int(img.height * ratio)), Image.Resampling.LANCZOS)

    # Open document images
    doc_front_pil = _open_doc_image(doc_front_path)
    if doc_front_pil is None:
        raise ValueError(f"Could not open document: {doc_front_path}")
    doc_front_pil = doc_front_pil.convert("RGB")

    doc_back_pil = None
    if doc_back_path and os.path.exists(doc_back_path):
        back_img = _open_doc_image(doc_back_path)
        if back_img:
            doc_back_pil = back_img.convert("RGB")

    # Scale stamp to fit bottom section
    stamp_target_w = int(A4_W_PX * 0.65)
    stamp_ratio    = stamp_raw.height / stamp_raw.width
    stamp_h        = int(stamp_target_w * stamp_ratio)
    stamp_resized  = stamp_raw.resize((stamp_target_w, stamp_h), Image.Resampling.LANCZOS)

    margin  = int(A4_W_PX * 0.05)   # 5% margin all sides
    spacing = int(A4_H_PX * 0.03)   # 3% gap between cards

    # Reserve bottom area for stamp
    stamp_zone_h = stamp_h + margin * 2
    card_zone_h  = A4_H_PX - stamp_zone_h

    if doc_back_pil:
        # Two cards — each gets half the card zone minus spacing
        card_target_w = int((A4_W_PX - margin * 2) * 0.60)
        available_h   = (card_zone_h - margin - spacing) // 2

        front_scaled = fit_to_width(doc_front_pil, card_target_w)
        back_scaled  = fit_to_width(doc_back_pil,  card_target_w)

        # Scale down further if height overflows
        if front_scaled.height > available_h:
            r = available_h / front_scaled.height
            front_scaled = front_scaled.resize(
                (int(front_scaled.width * r), available_h), Image.Resampling.LANCZOS)
        if back_scaled.height > available_h:
            r = available_h / back_scaled.height
            back_scaled = back_scaled.resize(
                (int(back_scaled.width * r), available_h), Image.Resampling.LANCZOS)

        # Centre horizontally
        front_x = (A4_W_PX - front_scaled.width) // 2
        front_y = margin
        back_x  = (A4_W_PX - back_scaled.width) // 2
        back_y  = front_y + front_scaled.height + spacing

        canvas.paste(front_scaled, (front_x, front_y))
        canvas.paste(back_scaled,  (back_x,  back_y))

    else:
        # Single card — fits in upper 60% of the page
        card_target_w = int((A4_W_PX - margin * 2) * 0.60)
        available_h   = int(card_zone_h * 0.85)

        front_scaled = fit_to_width(doc_front_pil, card_target_w)
        if front_scaled.height > available_h:
            r = available_h / front_scaled.height
            front_scaled = front_scaled.resize(
                (int(front_scaled.width * r), available_h), Image.Resampling.LANCZOS)

        front_x = (A4_W_PX - front_scaled.width) // 2
        front_y = margin + (available_h - front_scaled.height) // 2  # vertically centre in zone
        canvas.paste(front_scaled, (front_x, front_y))

    # Place stamp bottom-right — transparent background, ink composited on top
    stamp_x    = A4_W_PX - stamp_target_w - margin
    stamp_y    = A4_H_PX - stamp_h - margin
    stamp_rgba = _make_stamp_transparent(stamp_resized)
    # alpha_composite requires an RGBA canvas
    canvas_rgba = canvas.convert("RGBA")
    canvas_rgba.alpha_composite(stamp_rgba, dest=(stamp_x, stamp_y))
    canvas = canvas_rgba.convert("RGB")

    return _save_as_pdf(canvas, document_type)


def _save_as_pdf(image_rgb, document_type):
    """Saves a PIL RGB image as a PDF and returns the output path."""
    with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg', dir=settings.MEDIA_ROOT) as f:
        temp_image_path = f.name

    try:
        image_rgb.save(temp_image_path, quality=92)

        pdf = FPDF()
        pdf.add_page()
        pdf_w = 190
        pdf_h = (image_rgb.height / image_rgb.width) * pdf_w
        pdf.image(temp_image_path, x=10, y=10, w=pdf_w, h=pdf_h)

        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        output_path = os.path.join(settings.MEDIA_ROOT, f"certified_{document_type}_{timestamp}.pdf")
        pdf.output(output_path)
    finally:
        if os.path.exists(temp_image_path):
            os.remove(temp_image_path)

    logger.info(f"PDF created: {output_path}")
    return output_path


def modify_stamp_date(original_stamp_path):
    """
    Finds the date on the stamp using OCR (as separate word tokens — day, month, year)
    and replaces it with today's date, preserving the exact position and size on the stamp.
    """
    with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg', dir=settings.MEDIA_ROOT) as f:
        MODIFIED_STAMP_PATH = f.name

    MONTHS = {'JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'}

    try:
        import numpy as np

        # Open stamp with Pillow (handles all extensions)
        try:
            pil_stamp = Image.open(original_stamp_path).convert("RGB")
            img_cv = cv2.cvtColor(np.array(pil_stamp), cv2.COLOR_RGB2BGR)
        except Exception as pil_err:
            logger.error(f"Pillow could not open stamp at {original_stamp_path}: {pil_err}")
            return original_stamp_path

        # --- Preprocess for OCR ---
        gray = cv2.cvtColor(img_cv, cv2.COLOR_BGR2GRAY)

        # Scale up — Tesseract reads small stamps poorly
        h, w = gray.shape
        scale = max(1, 1500 // w)
        if scale > 1:
            gray_scaled = cv2.resize(gray, (w * scale, h * scale), interpolation=cv2.INTER_CUBIC)
        else:
            gray_scaled = gray
            scale = 1

        _, thresh = cv2.threshold(gray_scaled, 150, 255, cv2.THRESH_BINARY_INV)
        pil_thresh = Image.fromarray(thresh)

        # --- Run Tesseract word-level detection ---
        data = pytesseract.image_to_data(
            pil_thresh,
            output_type=pytesseract.Output.DICT,
            config='--psm 6 --oem 3',
            timeout=15,
        )

        words  = data['text']
        lefts  = data['left']
        tops   = data['top']
        widths = data['width']
        heights= data['height']

        # --- Strategy 1: find three consecutive tokens: DAY  MONTH  YEAR ---
        # Tesseract often reads "15 SEP 2025" as three separate words.
        date_region = None
        for i in range(len(words) - 2):
            w0 = words[i].strip().upper()
            w1 = words[i+1].strip().upper()
            w2 = words[i+2].strip().upper()

            # Normalise common OCR misreads in ALL tokens before checking
            w0_norm = w0.replace('O','0').replace('I','1').replace('S','5').replace('B','8')
            w2_norm = w2.replace('O','0').replace('I','1').replace('S','5').replace('B','8')

            is_day  = bool(re.match(r'^\d{1,2}$', w0_norm)) and 1 <= int(w0_norm) <= 31
            is_mon  = w1 in MONTHS
            # Accept any 4-digit-like sequence in year position — 9995 → normalise first
            is_year = bool(re.match(r'^\d{4}$', w2_norm))

            if is_day and is_mon and is_year:
                # Compute the combined bounding box across all three tokens
                x1 = min(lefts[i], lefts[i+1], lefts[i+2])
                y1 = min(tops[i],  tops[i+1],  tops[i+2])
                x2 = max(lefts[i]+widths[i], lefts[i+1]+widths[i+1], lefts[i+2]+widths[i+2])
                y2 = max(tops[i]+heights[i],  tops[i+1]+heights[i+1], tops[i+2]+heights[i+2])
                date_region = (x1, y1, x2, y2, max(heights[i], heights[i+1], heights[i+2]))
                logger.info(f"[Stamp] Found date tokens: '{w0} {w1} {w2}' at bbox=({x1},{y1},{x2},{y2})")
                break

        # --- Strategy 2: single token "15SEP2025" or "15 SEP 2025" in one word ---
        if not date_region:
            single_pattern = re.compile(
                r'(\d{1,2})\s*(?:SEP|OCT|NOV|DEC|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG)\s*\d{4}',
                re.IGNORECASE
            )
            for i, word in enumerate(words):
                if single_pattern.match(word.strip()):
                    x1 = lefts[i]
                    y1 = tops[i]
                    x2 = lefts[i] + widths[i]
                    y2 = tops[i] + heights[i]
                    date_region = (x1, y1, x2, y2, heights[i])
                    logger.info(f"[Stamp] Found single-token date: '{word}' at bbox=({x1},{y1},{x2},{y2})")
                    break

        if not date_region:
            logger.warning("[Stamp] OCR could not locate the date on the stamp. Returning original.")
            return original_stamp_path

        # Scale coordinates back to original stamp dimensions
        x1, y1, x2, y2, token_h = date_region
        x1 = int(x1 / scale)
        y1 = int(y1 / scale)
        x2 = int(x2 / scale)
        y2 = int(y2 / scale)
        token_h = int(token_h / scale)

        # --- Draw the replacement date on the original stamp ---
        draw = ImageDraw.Draw(pil_stamp)
        current_date_str = datetime.now().strftime('%d %b %Y').upper()

        # Choose font size to fit the token height
        font_size = max(10, int(token_h * 1.05))
        font = None
        for font_name in ['Arial.ttf', 'arial.ttf', 'DejaVuSans.ttf', 'LiberationSans-Regular.ttf']:
            try:
                font = ImageFont.truetype(font_name, size=font_size)
                break
            except IOError:
                continue
        if font is None:
            font = ImageFont.load_default()

        # Wipe the old date with a white rectangle
        padding = 4
        draw.rectangle(
            [max(0, x1 - padding), max(0, y1 - padding),
             min(pil_stamp.width, x2 + padding), min(pil_stamp.height, y2 + padding)],
            fill=(255, 255, 255)
        )

        # Measure the new text
        try:
            bbox = draw.textbbox((0, 0), current_date_str, font=font)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
        except AttributeError:
            text_w, text_h = draw.textsize(current_date_str, font=font)

        # Centre the new date in the wiped region
        cx = (x1 + x2) / 2
        cy = (y1 + y2) / 2
        text_x = cx - text_w / 2
        text_y = cy - text_h / 2

        draw.text((text_x, text_y), current_date_str, fill=(30, 30, 30), font=font)
        logger.info(f"[Stamp] Replaced date with '{current_date_str}' at ({text_x:.0f},{text_y:.0f})")

        pil_stamp.save(MODIFIED_STAMP_PATH, quality=95)
        return MODIFIED_STAMP_PATH

    except Exception as e:
        logger.error(f"Error during stamp date modification: {e}", exc_info=True)
        return original_stamp_path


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
    Gate 3b: InsightFace ArcFace biometric comparison.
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
    stamp_id = request.POST.get('stamp_id')  # ID of the stamp address selected by the user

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

    # Build a consistent lookup key from the URL the frontend sent back.
    # URL-decode first: spaces in filenames are encoded as %20 in the URL
    # but stored with real spaces in the database.
    from urllib.parse import unquote
    lookup_key = 'verified_documents/' + unquote(os.path.basename(uploaded_file_url))

    try:
        audit_record = VerifiedDocument.objects.get(document_file=lookup_key)
    except VerifiedDocument.DoesNotExist:
        return Response(
            {"message": "❌ No record of this document found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    doc_front_path = None
    _doc_front_tmp = None
    try:
        storage = VerifiedDocument._meta.get_field('document_file').storage
        ext = os.path.splitext(audit_record.document_file.name)[1] or '.jpg'
        content = storage.open(audit_record.document_file.name, 'rb')
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(content.read())
            doc_front_path = tmp.name
            _doc_front_tmp = tmp.name
    except Exception as e:
        logger.error(f"Could not download document_file for verification: {e}", exc_info=True)
        return Response({"message": "❌ Could not retrieve document from storage."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    doc_back_path = None
    _doc_back_tmp = None
    if document_type in ["ID Card", "Drivers License"] and uploaded_back_file_url:
        from urllib.parse import unquote as _unquote
        back_lookup = 'verified_documents/' + _unquote(os.path.basename(uploaded_back_file_url))
        try:
            back_record = VerifiedDocument.objects.get(document_file=back_lookup)
            back_ext = os.path.splitext(back_record.document_file.name)[1] or '.jpg'
            back_content = storage.open(back_record.document_file.name, 'rb')
            with tempfile.NamedTemporaryFile(delete=False, suffix=back_ext) as tmp:
                tmp.write(back_content.read())
                doc_back_path = tmp.name
                _doc_back_tmp = tmp.name
        except VerifiedDocument.DoesNotExist:
            logger.warning("Back document record not found. Skipping.")
        except Exception as e:
            logger.warning(f"Could not download back document: {e}")

    # Determine which file to use for face recognition:
    # - For ID documents: the document itself (has the person's photo)
    # - For certificates: the supporting ID document stored at upload time
    face_photo_path = doc_front_path
    id_ocr_path = doc_front_path
    _face_photo_tmp = None
    if audit_record.face_verification_file and audit_record.face_verification_file.name:
        try:
            fv_storage = VerifiedDocument._meta.get_field('face_verification_file').storage
            fv_ext = os.path.splitext(audit_record.face_verification_file.name)[1] or '.jpg'
            fv_content = fv_storage.open(audit_record.face_verification_file.name, 'rb')
            with tempfile.NamedTemporaryFile(delete=False, suffix=fv_ext) as tmp:
                tmp.write(fv_content.read())
                face_photo_path = tmp.name
                id_ocr_path = tmp.name
                _face_photo_tmp = tmp.name
            logger.info(f"[Gate 3] Using supporting ID for face verification: {face_photo_path}")
        except Exception:
            face_photo_path = doc_front_path
            id_ocr_path = doc_front_path
    else:
        # Fallback: check if the client sent face_verification_url (for older records)
        face_ver_url = request.POST.get('face_verification_url', '')
        if face_ver_url:
            from urllib.parse import unquote as _unquote2
            fv_lookup = 'verified_documents/' + _unquote2(os.path.basename(face_ver_url))
            try:
                fv_record = VerifiedDocument.objects.get(document_file=fv_lookup)
                fv2_storage = VerifiedDocument._meta.get_field('document_file').storage
                fv2_ext = os.path.splitext(fv_record.document_file.name)[1] or '.jpg'
                fv2_content = fv2_storage.open(fv_record.document_file.name, 'rb')
                with tempfile.NamedTemporaryFile(delete=False, suffix=fv2_ext) as tmp:
                    tmp.write(fv2_content.read())
                    face_photo_path = tmp.name
                    id_ocr_path = tmp.name
                    _face_photo_tmp = tmp.name
                logger.info(f"[Gate 3] Using client-supplied face file: {face_photo_path}")
            except VerifiedDocument.DoesNotExist:
                face_photo_path = doc_front_path
                id_ocr_path = doc_front_path
            except Exception as e:
                logger.warning(f"Could not download face_verification_url file: {e}")
                face_photo_path = doc_front_path
                id_ocr_path = doc_front_path
        else:
            face_photo_path = doc_front_path
            id_ocr_path = doc_front_path

    # --- Gate 3a: Re-validate the ID from the correct document ---
    id_validation_result = extract_and_validate_id(id_ocr_path)

    if not id_validation_result['success']:
        audit_record.is_verified = False
        audit_record.save()
        return Response(
            {"message": "❌ ID Verification Failed: " + id_validation_result['reason']},
            status=status.HTTP_400_BAD_REQUEST,
        )

    server_extracted_id = id_validation_result['id_number']
    logger.info(f"[Gate 3a] Server re-extracted ID: {_mask_id(str(server_extracted_id))}")

    # Compare against the ID stored in the database at prediction time
    if audit_record.extracted_id_number and audit_record.extracted_id_number != server_extracted_id:
        audit_record.is_verified = False
        audit_record.save()
        return Response(
            {
                "message": (
                    f"❌ ID Mismatch: The ID on the document now ({_mask_id(str(server_extracted_id))}) "
                    f"does not match the ID recorded when the document was uploaded "
                    f"({_mask_id(str(audit_record.extracted_id_number))}). "
                    "This document may have been swapped. Certification denied."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    temp_live_face_path = None
    try:
        # 6.3 — Validate live_face before writing to disk
        valid_live, err_live = validate_upload(live_face_file, ['image/jpeg', 'image/png', 'image/webp'], 5)
        if not valid_live:
            return Response({"message": f"❌ Live face image invalid: {err_live}"}, status=status.HTTP_400_BAD_REQUEST)

        with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as temp_live_face:
            for chunk in live_face_file.chunks():
                temp_live_face.write(chunk)
            temp_live_face_path = temp_live_face.name

        # --- Gate 3b: Face recognition against the correct photo ---
        verification_result = verify_faces(face_photo_path, temp_live_face_path)

        if verification_result:
            audit_record.is_verified = True

            # 1.6 — Use only the stamp from the audit record; never trust caller-supplied stamp_id.
            if audit_record.stamp_document_id:
                stamp_path = get_default_stamp_path(stamp_id=audit_record.stamp_document_id)
            else:
                latest = StampDocument.objects.order_by('-uploaded_at').first()
                stamp_path = get_default_stamp_path(stamp_id=latest.id if latest else None)

            if not stamp_path:
                return Response(
                    {"message": "❌ No stamp found in the system. An admin must upload a stamp at /dashboard/ before documents can be certified."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            try:
                modified_stamp_path = modify_stamp_date(stamp_path)
                try:
                    output_pdf_path = merge_images_with_custom_layout(
                        doc_front_path, modified_stamp_path, doc_back_path, document_type
                    )
                finally:
                    if modified_stamp_path and modified_stamp_path != stamp_path and os.path.exists(modified_stamp_path):
                        os.remove(modified_stamp_path)
            finally:
                # Clean up the temp file downloaded from Firebase
                if stamp_path and os.path.exists(stamp_path):
                    os.remove(stamp_path)

            if not output_pdf_path:
                # Check if the failure is due to missing poppler
                is_pdf = doc_front_path.lower().endswith('.pdf')
                if is_pdf and not PDF2IMAGE_AVAILABLE:
                    return Response(
                        {
                            "message": (
                                "❌ PDF certification requires poppler to be installed on the server. "
                                "Please ask your administrator to run: brew install poppler\n\n"
                                "Alternatively, upload your document as a JPG or PNG image."
                            )
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
                raise Exception("Failed to create the certified PDF document.")

            from django.core.files import File
            with open(output_pdf_path, 'rb') as f:
                audit_record.document_file.save(os.path.basename(output_pdf_path), File(f), save=True)

            message = "✅ Verification Successful! Certified PDF created."
            response_status = status.HTTP_200_OK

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
            {"message": "An unexpected error occurred. Please try again."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    finally:
        if temp_live_face_path and os.path.exists(temp_live_face_path):
            os.unlink(temp_live_face_path)
        for _tmp in (_doc_front_tmp, _doc_back_tmp, _face_photo_tmp):
            if _tmp and os.path.exists(_tmp):
                try:
                    os.unlink(_tmp)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Helper: default stamp path
# ---------------------------------------------------------------------------

def get_default_stamp_path(stamp_id=None):
    """
    Downloads a stamp image from Firebase Storage to a local temp file and
    returns the temp file path. The caller is responsible for deleting it.

    If stamp_id is provided, uses that specific stamp.
    Otherwise uses the newest stamp in the DB.
    Returns None if no stamp exists.
    """
    try:
        stamp_storage = StampDocument._meta.get_field('stamp').storage

        def _download_stamp(stamp_obj):
            """Download stamp from Firebase to a temp file, return the path."""
            if not stamp_obj.stamp or not stamp_obj.stamp.name:
                return None
            try:
                content = stamp_storage.open(stamp_obj.stamp.name, 'rb')
                suffix = os.path.splitext(stamp_obj.stamp.name)[-1] or '.jpg'
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(content.read())
                    return tmp.name
            except Exception as e:
                logger.warning(f"Could not download stamp {stamp_obj.id} from storage: {e}")
                return None

        # Specific stamp requested
        if stamp_id:
            try:
                stamp = StampDocument.objects.get(id=stamp_id)
                path = _download_stamp(stamp)
                if path:
                    return path
                logger.warning(f"Selected stamp {stamp_id} could not be downloaded — falling back to latest.")
            except StampDocument.DoesNotExist:
                logger.warning(f"Stamp id={stamp_id} not found — falling back to latest.")

        # Fall back to newest stamp in DB
        for stamp in StampDocument.objects.order_by('-id'):
            path = _download_stamp(stamp)
            if path:
                return path

        logger.error("No valid stamp found in Firebase Storage.")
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

    # --- PDF support ---
    ext = Path(image_path).suffix.lower()
    if ext == '.pdf':
        if not PDF2IMAGE_AVAILABLE:
            logger.warning("pdf2image is not installed; cannot process PDF.")
            return {**empty, 'error': 'poppler_missing'}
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
            return {**empty, 'error': 'poppler_missing'}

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
                    img, config='--psm 6 --oem 3 -c tessedit_char_whitelist=0123456789',
                    timeout=15,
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
                    txt = pytesseract.image_to_string(variant_img, config=cfg, timeout=15)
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
            logger.info(f"[OCR] Correction winner: {_mask_id(str(winner))}")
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
        error_code = result.get('error', '')

        # Poppler not installed — specific, actionable message
        if error_code == 'poppler_missing':
            return {
                'success': False,
                'reason': (
                    "❌ PDF processing requires poppler to be installed on the server. "
                    "Please upload your document as a JPG or PNG image instead, "
                    "or ask your administrator to run: brew install poppler"
                ),
            }

        return {
            'success': False,
            'reason': (
                "❌ No ID number could be read from the document. "
                "The image quality may be too low or the ID number is not visible. "
                "Please upload a clearer, well-lit photo and try again."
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


def verify_faces(face1_path, face2_path, threshold=0.45):
    """
    Gate 3b: Compares two face images using InsightFace ArcFace (buffalo_sc).

    threshold — cosine similarity minimum to accept as the same person.
      InsightFace returns similarity (higher = more similar), unlike DeepFace
      which returns distance (lower = more similar).
      Default 0.45 is strict for live-face vs ID document.
      Pass 0.30 for card-vs-card comparisons (both printed photos).

    Returns False if no face is detected in either image.
    """
    # Lazy import — onnxruntime + insightface stay out of Django startup memory.
    import cv2
    from insightface.app import FaceAnalysis

    # Module-level singleton so the ONNX models load once per process.
    global _insightface_app
    if _insightface_app is None:
        with _insightface_lock:
            if _insightface_app is None:
                logger.info("Loading InsightFace buffalo_sc model (first request)...")
                _insightface_app = FaceAnalysis(
                    name='buffalo_sc',
                    providers=['CPUExecutionProvider'],
                )
                _insightface_app.prepare(ctx_id=0, det_size=(640, 640))
                logger.info("InsightFace model loaded.")

    try:
        logger.info(f"Starting face verification: doc={face1_path}, live={face2_path}")

        img1 = cv2.imread(face1_path)
        img2 = cv2.imread(face2_path)

        if img1 is None or img2 is None:
            logger.error("verify_faces: could not read one or both image files.")
            return False

        faces1 = _insightface_app.get(img1)
        faces2 = _insightface_app.get(img2)

        if not faces1:
            logger.warning("verify_faces: no face detected in document image.")
            return False
        if not faces2:
            logger.warning("verify_faces: no face detected in live face image.")
            return False

        # Use the highest-confidence face from each image.
        emb1 = faces1[0].normed_embedding
        emb2 = faces2[0].normed_embedding

        # Cosine similarity on L2-normalised embeddings = dot product.
        import numpy as np
        similarity = float(np.dot(emb1, emb2))

        is_same = similarity >= threshold

        logger.info(
            f"InsightFace ArcFace | Similarity: {similarity:.4f} | "
            f"Threshold: {threshold:.4f} | Verified: {is_same}"
        )
        return is_same

    except Exception as e:
        logger.error(f"InsightFace verification error: {e}", exc_info=True)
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
    document_bytes = document.read()
    if not document_bytes:
        return Response(
            {"error": "Uploaded file is empty."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    is_pdf_upload = document.name.lower().endswith('.pdf') or document.content_type == 'application/pdf'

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

    # --- Gate 1: AI document type prediction ---
    # PDFs cannot be classified by the CNN (Pillow can't decode them as images).
    # For PDF uploads we skip the model and trust the user's selection.
    is_pdf_upload = document.name.lower().endswith('.pdf') or document.content_type == 'application/pdf'

    if is_pdf_upload:
        # Skip AI classification for PDFs — the model was trained on images only.
        predicted_value = document_type  # treat as matching
        logger.info(f"[Gate 1] PDF upload detected — skipping AI classification for '{document_type}'")
        is_match = True
    else:
        predicted_value = ml_utils.get_prediction(document_bytes)
        logger.info(f"[Gate 1] AI predicted: '{predicted_value}' for selected type: '{document_type}'")

        if predicted_value.startswith("Error during prediction") or predicted_value == "Model Unavailable - Check startup logs.":
            # Model crashed or not loaded — log it but don't block the user.
            # Fall through and let OCR + face recognition do the real security work.
            logger.warning(f"[Gate 1] Model error — bypassing AI check: {predicted_value}")
            is_match = True
        else:
            expected_type = document_type
            if document_type in ["ID Card", "ID Book"]:
                expected_type = "ID"
            is_match = (expected_type == predicted_value)

    if not is_match:
        # Build a human-readable name for what the AI actually found
        ai_label = predicted_value if predicted_value not in ('Unknown Document', 'Unsupported Document') else 'an unrecognised document type'
        return Response(
            {
                "predicted_value": predicted_value,
                "message": (
                    f"❌ Document type mismatch.\n\n"
                    f"You selected: '{document_type}'\n"
                    f"Our AI identified this as: '{ai_label}'\n\n"
                    f"Please make sure you are uploading the correct document, "
                    f"or select the matching document type from the dropdown."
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

    # --- ID Card front/back consistency check (before saving back) ---
    # For ID Card and Drivers License: compare front face vs back face BEFORE
    # saving anything. If they don't match the card is inconsistent / tampered.
    back_file_url = None
    back_document = request.FILES.get('id_card_back') or request.FILES.get('license_back')

    if back_document and document_type in ["ID Card", "Drivers License"]:
        valid_back, err_back = validate_upload(
            back_document,
            ['image/jpeg', 'image/png', 'image/webp', 'application/pdf'],
            10,
        )
        if not valid_back:
            # Clean up front file and reject
            if os.path.exists(saved_file_path):
                os.remove(saved_file_path)
            default_storage.delete(document_file_name)
            return Response({"error": f"❌ Back image invalid: {err_back}"},
                            status=status.HTTP_400_BAD_REQUEST)

        back_bytes = back_document.read()
        if back_bytes:
            # Write both images to temp files for InsightFace comparison
            front_tmp = None
            back_tmp  = None
            try:
                import tempfile as _tf
                with _tf.NamedTemporaryFile(delete=False, suffix=os.path.splitext(document.name)[1] or '.jpg') as f:
                    f.write(document_bytes)
                    front_tmp = f.name
                with _tf.NamedTemporaryFile(delete=False, suffix=os.path.splitext(back_document.name)[1] or '.jpg') as f:
                    f.write(back_bytes)
                    back_tmp = f.name

                logger.info(f"[Gate 0] Checking ID Card front vs back face consistency")
                faces_consistent = verify_faces(front_tmp, back_tmp, threshold=0.55)

                if not faces_consistent:
                    # Front and back don't belong to the same person — reject entirely
                    if os.path.exists(saved_file_path):
                        os.remove(saved_file_path)
                    default_storage.delete(document_file_name)
                    return Response(
                        {
                            "error": (
                                "❌ ID Card Verification Failed: The face on the front of your ID Card "
                                "does not match the face on the back. "
                                "This ID Card may be tampered with or the wrong back was uploaded. "
                                "Please upload the correct front and back of the same ID Card."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                logger.info("[Gate 0] ✅ ID Card front/back faces are consistent — proceeding")

            except Exception as e:
                logger.warning(f"[Gate 0] Front/back face check failed with exception: {e} — continuing")
                # If InsightFace couldn't detect a face (e.g. back has no readable photo),
                # log the warning but don't block — some ID backs don't have a clear face
            finally:
                if front_tmp and os.path.exists(front_tmp): os.unlink(front_tmp)
                if back_tmp  and os.path.exists(back_tmp):  os.unlink(back_tmp)

            # Both sides are consistent — save the back
            back_file_name = default_storage.save(
                'verified_documents/' + f'{uuid.uuid4()}-back-{back_document.name}',
                ContentFile(back_bytes),
            )
            VerifiedDocument.objects.create(
                document_type=document_type + ' (back)',
                prediction_status='back_image',
                document_file=back_file_name,
                is_verified=False,
            )
            back_file_url = default_storage.url(back_file_name)
            logger.info(f"[Back image saved] {back_file_name}")

    # --- Gate 2: OCR + ID cross-validation for certificates ---
    # For certificates the pipeline is:
    #   Step A: OCR the Certificate → extract ID number
    #   Step B: OCR the ID Card/Book → extract ID number
    #   Step C: Both ID numbers must match
    #   Step D: The matched ID must pass validateSAID() (confirms it's a real SA ID)
    #   Step E: face_verification_file = the ID Card (used for face recognition in Gate 3b)
    #
    # For ID Card / ID Book / Passport: OCR the document directly.

    id_validation_result = extract_and_validate_id(saved_file_path)
    sup_file_name = None
    face_verification_file_name = None  # None → use document_file at Gate 3b

    if document_type in ['Matric Certificate', 'Birth Certificate', 'Death Certificate']:
        # --- Collect supporting ID (mandatory for certificates) ---
        supporting_id_file = (
            request.FILES.get('supporting_id_card_id_card_front') or
            request.FILES.get('supporting_id_book_id_book_photo_page') or
            request.FILES.get('supporting_id_card_front') or
            request.FILES.get('supporting_id_book_photo_page')
        )

        if not supporting_id_file:
            if os.path.exists(saved_file_path):
                os.remove(saved_file_path)
            return Response(
                {
                    "error": (
                        f"❌ To certify a {document_type} you must also upload your "
                        f"ID Card or ID Book. This is required to verify your identity "
                        f"and confirm the certificate belongs to you."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Save the supporting ID
        valid_sup, err_sup = validate_upload(
            supporting_id_file,
            ['image/jpeg', 'image/png', 'image/webp', 'application/pdf'],
            10,
        )
        if not valid_sup:
            if os.path.exists(saved_file_path):
                os.remove(saved_file_path)
            return Response({"error": f"❌ Supporting ID upload invalid: {err_sup}"},
                            status=status.HTTP_400_BAD_REQUEST)

        sup_bytes = supporting_id_file.read()

        # --- Supporting ID Card front/back consistency check (before saving) ---
        # Only applies when the supporting document is an ID Card (not an ID Book)
        supporting_id_type = request.POST.get('supporting_id_type', '')
        sup_back_file = request.FILES.get('supporting_id_card_id_card_back') or \
                        request.FILES.get('supporting_id_card_back')

        if sup_back_file and 'ID Card' in supporting_id_type:
            valid_sup_back, _ = validate_upload(
                sup_back_file,
                ['image/jpeg', 'image/png', 'image/webp', 'application/pdf'],
                10,
            )
            if valid_sup_back:
                sup_back_bytes = sup_back_file.read()
                if sup_back_bytes:
                    import tempfile as _tf2
                    sup_front_tmp = None
                    sup_back_tmp  = None
                    try:
                        with _tf2.NamedTemporaryFile(delete=False, suffix='.jpg') as f:
                            f.write(sup_bytes)
                            sup_front_tmp = f.name
                        with _tf2.NamedTemporaryFile(delete=False, suffix='.jpg') as f:
                            f.write(sup_back_bytes)
                            sup_back_tmp = f.name

                        logger.info("[Gate 0-cert] Checking supporting ID Card front vs back")
                        sup_consistent = verify_faces(sup_front_tmp, sup_back_tmp, threshold=0.55)

                        if not sup_consistent:
                            if os.path.exists(saved_file_path): os.remove(saved_file_path)
                            return Response(
                                {
                                    "error": (
                                        "❌ Supporting ID Card Verification Failed: "
                                        "The face on the front of your ID Card does not match "
                                        "the face on the back. "
                                        "Please upload the correct front and back of the same ID Card."
                                    )
                                },
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                        logger.info("[Gate 0-cert] ✅ Supporting ID Card front/back consistent")

                    except Exception as e:
                        logger.warning(f"[Gate 0-cert] Supporting ID front/back check error: {e} — continuing")
                    finally:
                        if sup_front_tmp and os.path.exists(sup_front_tmp): os.unlink(sup_front_tmp)
                        if sup_back_tmp  and os.path.exists(sup_back_tmp):  os.unlink(sup_back_tmp)

        sup_file_name = default_storage.save(
            'verified_documents/' + f'{uuid.uuid4()}-supporting-{supporting_id_file.name}',
            ContentFile(sup_bytes),
        )
        sup_file_path = default_storage.path(sup_file_name)
        logger.info(f"[Gate 2] Supporting ID saved: {sup_file_name}")

        # --- Step B: OCR the supporting ID Card ---
        id_from_id_card_result = extract_and_validate_id(sup_file_path)
        if not id_from_id_card_result['success']:
            if os.path.exists(saved_file_path): os.remove(saved_file_path)
            if os.path.exists(sup_file_path): os.remove(sup_file_path)
            return Response(
                {
                    "error": (
                        f"❌ Could not read a valid SA ID number from your ID Card/Book. "
                        f"{id_from_id_card_result['reason']}"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        id_from_id_card = id_from_id_card_result['id_number']
        logger.info(f"[Gate 2] ID from ID Card: {_mask_id(str(id_from_id_card))}")

        # --- Step A: OCR the certificate (best-effort — not all certs have clear ID numbers) ---
        cert_id = None
        if id_validation_result['success']:
            cert_id = id_validation_result['id_number']
            logger.info(f"[Gate 2] ID from certificate: {_mask_id(str(cert_id))}")

            # --- Step C: Cross-match certificate ID vs ID Card ID ---
            if cert_id != id_from_id_card:
                if os.path.exists(saved_file_path): os.remove(saved_file_path)
                if os.path.exists(sup_file_path): os.remove(sup_file_path)
                return Response(
                    {
                        "error": (
                            f"❌ ID number mismatch.\n\n"
                            f"The ID number on your {document_type} ({_mask_id(str(cert_id))}) "
                            f"does not match the ID number on your ID Card/Book ({_mask_id(str(id_from_id_card))}).\n\n"
                            f"This certificate does not belong to the uploaded ID document. "
                            f"Certification denied."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            logger.info(f"[Gate 2] ✅ Certificate ID matches ID Card: {_mask_id(str(cert_id))}")
        else:
            # OCR couldn't read the ID from the certificate — accept the ID Card's ID number
            # and log that the cross-check was skipped (certificate may have poor print quality)
            logger.warning(
                f"[Gate 2] Certificate OCR failed — skipping cert vs ID cross-check. "
                f"Using ID Card number: {_mask_id(str(id_from_id_card))}"
            )

        # --- Step D: The ID number from the ID Card IS the validated SA ID ---
        # (extract_and_validate_id already ran validateSAID on it — it passed to get here)
        id_validation_result = id_from_id_card_result

        # --- Step E: Face recognition will use the ID Card (not the certificate) ---
        face_verification_file_name = sup_file_name

    if not id_validation_result['success']:
        if os.path.exists(saved_file_path):
            os.remove(saved_file_path)
        return Response(
            {"error": id_validation_result['reason']},
            status=status.HTTP_400_BAD_REQUEST,
        )

    extracted_id = id_validation_result['id_number']
    logger.info(f"[Gate 2 PASSED] Valid SA ID extracted: {_mask_id(str(extracted_id))}")

    email    = request.POST.get('email')
    stamp_id = request.POST.get('stamp_id')

    # Resolve the stamp ForeignKey if provided
    stamp_doc_instance = None
    if stamp_id:
        try:
            stamp_doc_instance = StampDocument.objects.get(id=stamp_id)
        except StampDocument.DoesNotExist:
            logger.warning(f"stamp_id={stamp_id} not found, will use default stamp.")

    # --- Save the audit record ---
    VerifiedDocument.objects.create(
        document_type=document_type,
        prediction_status='correct',
        document_file=document_file_name,
        is_verified=False,
        delivery_email=email,
        extracted_id_number=extracted_id,
        face_verification_file=face_verification_file_name,
        stamp_document=stamp_doc_instance,
    )

    return Response(
        {
            "predicted_value": "matched",
            "message": "✅ Document verified. Valid SA ID found.",
            "temp_file_url": temp_file_url,
            "temp_back_file_url": back_file_url,
            "extracted_id": extracted_id,
            # For certificates: URL of the supporting ID used for face verification
            "face_verification_url": default_storage.url(face_verification_file_name) if face_verification_file_name else None,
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
        province     = request.POST.get('province', '').strip()
        municipality = request.POST.get('municipality', '').strip()
        postal_code  = request.POST.get('postal_code', '').strip()
        country      = request.POST.get('country', 'South Africa').strip()

        if not province or not municipality or not postal_code:
            return Response(
                {"message": "❌ Province, municipality and postal code are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check uniqueness before saving
        if StampDocument.objects.filter(
            province=province, municipality=municipality, postal_code=postal_code
        ).exists():
            return Response(
                {
                    "message": (
                        f"❌ A stamp for {municipality}, {province} {postal_code} already exists. "
                        "Each office address must be unique."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_stamp = StampDocument(
            stamp=stamp_file,
            country=country,
            province=province,
            municipality=municipality,
            postal_code=postal_code,
        )
        new_stamp.save()

        return Response(
            {
                "message": "✅ Stamp uploaded successfully.",
                "stamp_id":   new_stamp.id,
                "uploaded_at": new_stamp.uploaded_at,
                "stamp_path": new_stamp.stamp.url,
                "address":    new_stamp.full_address,
            },
            status=status.HTTP_201_CREATED,
        )

    except Exception as e:
        logger.error(f"Failed to upload stamp: {e}", exc_info=True)
        return Response(
            {"message": "❌ Failed to upload stamp. Please try again."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ---------------------------------------------------------------------------
# dashboard (item 2 + 16)
# ---------------------------------------------------------------------------

@login_required
@staff_member_required
def dashboard(request):
    """Renders the dashboard with real data and audit reports."""
    stats = VerifiedDocument.objects.aggregate(
        total_docs_uploaded=Count('id'),
        total_successful_predictions=Count('id', filter=Q(prediction_status='correct')),
        total_unsuccessful_predictions=Count('id', filter=Q(prediction_status='incorrect')),
        total_certified_docs=Count('id', filter=Q(is_verified=True)),
        total_failed_verifications=Count('id', filter=Q(is_verified=False)),
    )
    total_docs_uploaded = stats['total_docs_uploaded']
    total_successful_predictions = stats['total_successful_predictions']
    total_unsuccessful_predictions = stats['total_unsuccessful_predictions']
    total_certified_docs = stats['total_certified_docs']
    total_failed_verifications = stats['total_failed_verifications']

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
    audit_reports = VerifiedDocument.objects.all().order_by('-verification_date')[:1000]

    # xhtml2pdf cannot load images via file:// URIs — embed the logo as a
    # base64 data URI so it renders correctly regardless of environment.
    logo_path = os.path.join(settings.BASE_DIR, 'live_certifier', 'static', 'images', 'logo.PNG')
    with open(logo_path, 'rb') as f:
        logo_b64 = base64.b64encode(f.read()).decode('ascii')
    logo_data_uri = f"data:image/png;base64,{logo_b64}"

    context = {
        'audit_reports': audit_reports,
        'generated_at': datetime.now(),
        'logo_data_uri': logo_data_uri,
    }

    template = get_template('audit_report_pdf.html')
    html = template.render(context)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="LiveCertifier_Audit_Report.pdf"'

    pisa_status = pisa.CreatePDF(html, dest=response)

    if pisa_status.err:
        return HttpResponse('PDF generation failed. Please try again.', status=500)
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


# ---------------------------------------------------------------------------
# Stamp addresses API — public endpoint used to populate the address dropdown
# ---------------------------------------------------------------------------

@api_view(['GET'])
def stamp_addresses(request):
    """
    GET /api/v1/stamp-addresses/
    Returns all stamp addresses that have an associated stamp image on disk.
    Used by the certification form to populate the address dropdown.
    """
    stamps = StampDocument.objects.exclude(stamp='').order_by('province', 'municipality')
    data = []
    for s in stamps:
        # Only include stamps that have a name stored in the DB
        try:
            if s.stamp and s.stamp.name:
                data.append({
                    'id': s.id,
                    'country':      s.country,
                    'province':     s.province      or '',
                    'municipality': s.municipality  or '',
                    'postal_code':  s.postal_code   or '',
                    'label':        s.full_address,
                })
        except Exception:
            continue

    return Response({'addresses': data}, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Authenticated media serving — replaces unauthenticated static(settings.MEDIA_URL)
# ---------------------------------------------------------------------------

@login_required
def serve_protected_media(request, path):
    """
    Serves media files with authentication and authorization checks.
    
    - verified_documents/: requires login + (is_staff OR owns the document)
    - stamps/: requires login + is_staff
    
    Files are served through the EncryptedFirebaseStorage backend so decryption
    happens transparently. Never returns 404 to avoid leaking file existence —
    all authorization failures return 403.
    """
    # Determine content type
    content_type, _ = mimetypes.guess_type(path)
    if content_type is None:
        content_type = 'application/octet-stream'
    
    # Set Content-Disposition for PDFs and images
    disposition = 'inline' if content_type in [
        'application/pdf', 'image/jpeg', 'image/png', 'image/gif', 'image/webp'
    ] else 'attachment'
    
    try:
        if path.startswith('verified_documents/'):
            # Staff can access all verified documents; regular users only their own.
            if not request.user.is_staff:
                try:
                    doc = VerifiedDocument.objects.get(document_file=path)
                    if doc.user != request.user:
                        logger.warning(
                            f"User {request.user.username} attempted to access "
                            f"document {path} owned by user {doc.user_id}"
                        )
                        return HttpResponseForbidden("You do not have permission to access this file.")
                except VerifiedDocument.DoesNotExist:
                    logger.warning(
                        f"User {request.user.username} attempted to access "
                        f"non-existent document {path}"
                    )
                    return HttpResponseForbidden("You do not have permission to access this file.")

            # Decrypt via EncryptedFirebaseStorage and read all bytes into memory,
            # then return as HttpResponse. FileResponse requires a real file descriptor
            # (fileno()) for efficient streaming; ContentFile is in-memory only and
            # causes FileResponse to send an empty body. HttpResponse with bytes works
            # correctly for both images and PDFs.
            storage = VerifiedDocument._meta.get_field('document_file').storage
            decrypted_file = storage.open(path, 'rb')
            file_bytes = decrypted_file.read()
            response = HttpResponse(file_bytes, content_type=content_type)
            response['Content-Disposition'] = f'{disposition}; filename="{os.path.basename(path)}"'
            response['Content-Length'] = len(file_bytes)
            return response

        elif path.startswith('verified_documents') or path.startswith('stamps') or path.startswith('stamps/'):
            # Only staff can access stamps.
            # Note: upload_to='stamps' (no trailing slash) means stored names are
            # 'stamps/<filename>' — both 'stamps/' and 'stamps' prefixes are matched.
            if not request.user.is_staff:
                logger.warning(
                    f"Non-staff user {request.user.username} attempted to access stamp {path}"
                )
                return HttpResponseForbidden("You do not have permission to access this file.")

            storage = StampDocument._meta.get_field('stamp').storage
            decrypted_file = storage.open(path, 'rb')
            file_bytes = decrypted_file.read()
            response = HttpResponse(file_bytes, content_type=content_type)
            response['Content-Disposition'] = f'{disposition}; filename="{os.path.basename(path)}"'
            response['Content-Length'] = len(file_bytes)
            return response

        else:
            logger.warning(
                f"User {request.user.username} attempted to access unrecognized media path: {path}"
            )
            return HttpResponseForbidden("You do not have permission to access this file.")

    except (FileNotFoundError, IOError, SuspiciousOperation) as e:
        logger.error(f"File access error for {path}: {e}")
        return HttpResponseForbidden("You do not have permission to access this file.")
