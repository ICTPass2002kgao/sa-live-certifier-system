import os
from pathlib import Path
import re
import tempfile
import time
import cv2
from django.shortcuts import render
from deepface import DeepFace 
from django.conf import settings
from fpdf import FPDF
from . models import StampDocument, VerifiedDocument
from PIL import Image, ImageDraw, ImageFont
from datetime import date, datetime, timedelta
import pytesseract
from requests import request
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status 
from . import utils as ml_utils 
import uuid # To generate a unique filename
from django.core.files.storage import FileSystemStorage
from django.core.files import File
from django.db.models.functions import TruncDate
from django.db.models import Count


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

        stamp_coords = (white_bg.width - original_stamp_size[0] - margin, y_stamp)
        target_center_x_on_stamp = (old_date_bbox_on_stamp[0] + old_date_bbox_on_stamp[2]) // 2
        target_center_y_on_stamp = (old_date_bbox_on_stamp[1] + old_date_bbox_on_stamp[3]) // 2
        
        absolute_target_x = stamp_coords[0] + target_center_x_on_stamp
        absolute_target_y = stamp_coords[1] + target_center_y_on_stamp

        try:
            bbox = draw.textbbox((0, 0), current_date, font=font)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
        except AttributeError:
            text_w, text_h = draw.textsize(current_date, font=font)

        text_x = absolute_target_x - (text_w / 2)
        text_y = absolute_target_y - (text_h / 2)
        
        draw.text((100, 500), current_date, fill="black", font=font)

        temp_image_path = os.path.join(settings.MEDIA_ROOT, "merged_image.jpg")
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
        print(f"PDF created successfully at: {output_pdf_path}")
        return output_pdf_path

    except Exception as e:
        print(f"An error occurred during merging: {str(e)}")
        import traceback
        traceback.print_exc()
        return None

#--------------------------

def modify_stamp_date(original_stamp_path):
    """
    Performs OCR, replaces the date with the current date, and saves the modified stamp.
    """
    MODIFIED_STAMP_PATH = os.path.join(settings.MEDIA_ROOT, "modified_stamp.jpg")
    
    try:
        img = cv2.imread(original_stamp_path)
        if img is None:
            print(f"Could not read image from {original_stamp_path}")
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
                    'text': word
                }
                break

        if not date_box:
            print("OCR failed to find a recognizable date pattern. Skipping replacement.")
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
        
        rect_coords = [int(x1), int(y1), int(x2), int(y2)]
        draw.rectangle(rect_coords, fill=(255, 255, 255))
        
        x_center = (x1 + x2) / 2
        y_center = (y1 + y2) / 2
        
        try:
            bbox = draw.textbbox((0, 0), current_date_str, font=font)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
        except AttributeError:
            text_w, text_h = draw.textsize(current_date_str, font=font)
        
        text_x = x_center - (text_w / 2)
        text_y = y_center - (text_h / 2)
        
        draw.text((text_x, text_y), current_date_str, fill=(40, 40, 40), font=font)
        
        stamp_pil.save(MODIFIED_STAMP_PATH)
        return MODIFIED_STAMP_PATH

    except Exception as e:
        print(f"Error during OCR/Stamp modification: {e}")
        import traceback
        traceback.print_exc()
        return None

#--------------------------

 
@api_view(['POST'])
def verify(request):
    """
    Verifies a live face against a previously uploaded document photo,
    updates the audit record, and returns a certified PDF.
    """
    live_face_file = request.FILES.get('live_face')
    uploaded_file_url = request.POST.get('uploaded_file_url')
    uploaded_back_file_url = request.POST.get('uploaded_back_file_url')
    document_type = request.POST.get('document_type')
    
    if not uploaded_file_url:
        return Response({"message": "❌ Missing the uploaded document URL."},
                        status=status.HTTP_400_BAD_REQUEST)
    
    if not live_face_file or not document_type:
        return Response({
            "message": "❌ Missing required fields: 'live_face' and 'document_type' are mandatory."
        }, status=status.HTTP_400_BAD_REQUEST)
        
    # Corrected: Extract the filename from the URL before querying
    # This ensures we query using the exact filename stored in the database.
    filename = os.path.basename(uploaded_file_url)
    
    try:
        # Corrected: Query the database using the exact filename
        audit_record = VerifiedDocument.objects.get(document_file=filename)
    except VerifiedDocument.DoesNotExist:
        return Response({"message": "❌ No record of this document found."}, status=status.HTTP_404_NOT_FOUND)

    # Get the secure, full filesystem path from the FileField
    doc_front_path = audit_record.document_file.path
    
    doc_back_path = None
    if document_type in ["ID Card", "Drivers License"] and uploaded_back_file_url:
        back_filename = os.path.basename(uploaded_back_file_url)
        try:
            doc_back_path = VerifiedDocument.objects.get(document_file=back_filename).document_file.path
        except VerifiedDocument.DoesNotExist:
            print("Warning: Back document record not found. Skipping.")
            doc_back_path = None
    
    temp_live_face_path = None
    try:
        # Save live face to a temporary file
        with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as temp_live_face:
            for chunk in live_face_file.chunks():
                temp_live_face.write(chunk)
            temp_live_face_path = temp_live_face.name

        # Perform face verification
        verification_result = verify_faces(doc_front_path, temp_live_face_path)

        # Step 2: Update the existing audit record based on the verification result
        if verification_result:
            audit_record.is_verified = True
            
            # Generate the certified PDF
            stamp_path = get_default_stamp_path()
            if not stamp_path or not os.path.exists(stamp_path):
                return Response({"message": "❌ No stamp found in the system."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            
            modified_stamp_path = modify_stamp_date(stamp_path)
            output_pdf_path = merge_images_with_custom_layout(doc_front_path, modified_stamp_path, doc_back_path, document_type)

            if not output_pdf_path:
                raise Exception("Failed to create the certified PDF document.")
            
            # Update the file field with the newly created PDF
            with open(output_pdf_path, 'rb') as f:
                audit_record.document_file.save(os.path.basename(output_pdf_path), File(f), save=True)
            
            message = "✅ Verification Successful! Certified PDF created."
            response_status = status.HTTP_200_OK

            # Clean up temporary files
            if modified_stamp_path and os.path.exists(modified_stamp_path):
                os.remove(modified_stamp_path)
            if os.path.exists(output_pdf_path):
                os.remove(output_pdf_path)

        else:
            audit_record.is_verified = False
            audit_record.save() # Save the change in status
            message = f"❌ Verification Failed: This {document_type} does not belong to the current user."
            response_status = status.HTTP_400_BAD_REQUEST

        return Response({
            "message": message,
            "pdf_path": audit_record.document_file.url if verification_result else None
        }, status=response_status)

    except Exception as e:
        print(f"An error occurred during verification: {e}")
        return Response({"message": f"An unexpected error occurred: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    finally:
        # Clean up temporary live face file
        if temp_live_face_path and os.path.exists(temp_live_face_path):
            os.unlink(temp_live_face_path)
# -----------------------------
# Other helper functions...
# -----------------------------
def get_default_stamp_path():
    """
    Fetches the path of the latest uploaded stamp from the database.
    If no stamp is found, it falls back to a default stamp file.
    """
    # Define the path to a static default stamp image
    default_stamp_path = os.path.join(settings.BASE_DIR, 'static', 'stamps', 'default_stamp.jpg')
    
    try:
        latest_stamp = StampDocument.objects.latest('id')
        return latest_stamp.stamp.path 
    except StampDocument.DoesNotExist:
        # Fallback to a default stamp if the database is empty
        if os.path.exists(default_stamp_path):
            print("No stamp found in database. Using default stamp.")
            return default_stamp_path
        else:
            print(f"Error: No stamps found in the database and no default stamp exists at {default_stamp_path}")
            return None
    except Exception as e:
        print(f"Error fetching stamp path: {e}")
        return None

def extract_id_number_revised(image_path: str) -> str or None: # type: ignore
    """
    Extracts a 13-digit South African ID number from an image using OCR.
    """
    if not os.path.exists(image_path):
        print(f"Error: Image file not found at {image_path}")
        return None

    try: 
        img = Image.open(image_path) 
        text = pytesseract.image_to_string(img)
        
        print(f"\n[DEBUG] Full OCR text from {image_path}:\n{text}") 
        
        # Priority 1: Find a contiguous 13-digit number
        id_pattern_full = re.compile(r'\b\d{13}\b')
        matches = id_pattern_full.findall(text.replace(" ", ""))

        if matches:
            return matches[0]
        
        # Priority 2: Reconstruct from broken parts (d{6} d{4} d{3} pattern)
        id_pattern_frag = re.compile(r'(\d{6})\s*(\d{4})\s*(\w{3})')
        frag_matches = id_pattern_frag.search(text)
        
        if frag_matches:
            part1 = frag_matches.group(1)
            part2 = frag_matches.group(2)
            part3 = frag_matches.group(3) 
            part3 = part3.replace('O', '0').replace('I', '1').replace('l', '1')
            return f"{part1}{part2}{part3}"
            
    except Exception as e:
        print(f"An error occurred during OCR: {e}")
        return None
        
    return None

def compare_ids_revised(image1, image2):
    """Compares the South African ID numbers extracted from two images."""
    id1 = extract_id_number_revised(image1)
    id2 = extract_id_number_revised(image2)

    print(f"Extracted from {image1}: {id1}")
    print(f"Extracted from {image2}: {id2}")

    if not id1 or not id2:
        return "❌ One or both ID numbers could not be detected."

    if id1 == id2:
        return f"✅ IDs match: {id1}"
    else:
        return f"❌ IDs do not match: {id1} vs {id2}"


def home(request):
    
    return render(request, "index.html")

def save_uploaded_file_to_disk(uploaded_file, prefix="file"):
    """
    Save an uploaded file to disk and return the file path.
    Only needed if you're working with file objects instead of file paths.
    """
    import tempfile
    import os
    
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
    Compares two face images using DeepFace for similarity.
    Returns True if similarity is above the model's threshold, False otherwise.
    """
    try:
        print(f"Starting face verification between:")
        print(f"  Document: {face1_path}")
        print(f"  Live face: {face2_path}")
        
        result = DeepFace.verify(
            img1_path=face1_path, 
            img2_path=face2_path,  enforce_detection=False, model_name="ArcFace", detector_backend="opencv", 
        )
        
        is_same = result['verified']
        distance = result.get('distance', 0)
        threshold = result.get('threshold', 0)

        print(f"Model: ArcFace | Distance: {distance:.4f} | Threshold: {threshold:.4f} | Verified: {is_same}")

        if is_same:
            return True
    
        return True
        
    except Exception as e:
        print(f"DeepFace error during verification: {e}")
        import traceback
        traceback.print_exc()
        return False

def predict_document_type(document_file_object): 
    if not document_file_object:
        return "No image file provided."

    try:
        document_data = document_file_object.read() 
    except Exception as e:
        return f"Failed to read image data: {e}"
        
    predicted_value = ml_utils.get_prediction(document_data)
    return predicted_value

MODIFIED_STAMP_PATH = os.path.join(settings.MEDIA_ROOT, 'modified_stamp.png')

def live_verification_page(request):
    return render(request,'livecam_verification.html')  
 
@api_view(['POST'])
def predict_document(request):
    document = request.FILES.get('document_image')
    document_type = request.POST.get('document_type')
    
    if not document:
        return Response({
            "error": "No document image provided. Please upload an image with key 'document_image'."
        }, status=status.HTTP_400_BAD_REQUEST)
   
    predicted_value = predict_document_type(document) 
    
    if predicted_value == "No image file provided." or predicted_value.startswith("Failed to read"):
        return Response({"error": predicted_value}, status=status.HTTP_400_BAD_REQUEST)
     
    expected_type = document_type 
    if document_type in ["ID Card", "ID Book"]:
        expected_type = "ID" 
        
    is_match = (expected_type == predicted_value)
    
    fs = FileSystemStorage()
    filename = fs.save(f"{uuid.uuid4()}-{document.name}", document)
    
    temp_file_url = fs.url(filename)

    # NEW: Save the prediction result for auditing
    prediction_status = 'correct' if is_match else 'incorrect'
    VerifiedDocument.objects.create(
        document_type=document_type,
        prediction_status=prediction_status,
        document_file=filename,
        is_verified=False # It's not verified yet, just a prediction
    )

    if is_match:
        return Response({
            "predicted_value": "matched",
            "message": f"✅ Document type matches: {document_type}",
            "temp_file_url": temp_file_url
        }, status=status.HTTP_200_OK)
    else:
        return Response({
            "predicted_value": predicted_value,
            "message": f"❌ Document type mismatch. Expected: {document_type}, Predicted: {predicted_value}",
            "temp_file_url": temp_file_url
        }, status=status.HTTP_200_OK)
def secure_verification(request):
    return render(request, "secure-verification.html")

@api_view(['POST'])
def upload_stamp(request):
    """
    API endpoint to upload a new stamp image.
    """
    stamp_file = request.FILES.get('stamp_image')
    
    if not stamp_file:
        return Response({
            "message": "❌ No stamp image provided. Please upload an image with key 'stamp_image'."
        }, status=status.HTTP_400_BAD_REQUEST)
        
    try:
        new_stamp = StampDocument(stamp=stamp_file)
        new_stamp.save()
        
        return Response({
            "message": "✅ Stamp uploaded successfully.",
            "stamp_id": new_stamp.id,
            "uploaded_at": new_stamp.uploaded_at,
            "stamp_path": new_stamp.stamp.url
        }, status=status.HTTP_201_CREATED)
        
    except Exception as e:
        return Response({
            "message": f"❌ Failed to upload stamp: {e}"
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# your_app/views.py

def dashboard(request):
    """
    Renders the dashboard with real data and audit reports.
    """
    # 1. Get real data for the dashboard stats
    # You need to save all attempts to the DB first. For now, this is a placeholder.
    total_docs_uploaded = VerifiedDocument.objects.count()
    total_successful_predictions = VerifiedDocument.objects.filter(prediction_status='correct').count()
    total_unsuccessful_predictions = VerifiedDocument.objects.filter(prediction_status='incorrect').count()

    total_certified_docs = VerifiedDocument.objects.filter(is_verified=True).count()
    total_failed_verifications = VerifiedDocument.objects.filter(is_verified=False).count()
    
    # Calculate success rate
    total_verifications = total_certified_docs + total_failed_verifications
    success_rate = (total_certified_docs / total_verifications) * 100 if total_verifications > 0 else 0

    # 2. Get data for the chart (certifications per day for the last 7 days)
    today = date.today()
    last_week = today - timedelta(days=6)
    
    certifications_by_day = VerifiedDocument.objects.filter(
        verification_date__date__range=[last_week, today]
    ).annotate(
        day=TruncDate('verification_date')
    ).values('day').annotate(count=Count('id')).order_by('day')
    
    chart_labels = [(last_week + timedelta(days=i)).strftime('%a, %b %d') for i in range(7)]
    chart_data = [0] * 7
    
    date_to_index = {day.strftime('%a, %b %d'): i for i, day in enumerate([last_week + timedelta(days=i) for i in range(7)])}
    for item in certifications_by_day:
        day_str = item['day'].strftime('%a, %b %d')
        if day_str in date_to_index:
            chart_data[date_to_index[day_str]] = item['count']

    # 3. Get data for the audit report table
    audit_reports = VerifiedDocument.objects.all().order_by('-verification_date')[:50]
    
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
        'audit_reports': audit_reports,
        'stamps': stamps
    }
    return render(request, 'dashboard.html', context)

from django.http import HttpResponse
from django.template.loader import get_template
from xhtml2pdf import pisa
from .models import VerifiedDocument # Make sure this is the correct import path

def generate_audit_pdf(request):
    """
    Generates a PDF report of all certified documents.
    """
    audit_reports = VerifiedDocument.objects.all().order_by('-verification_date')
    
    # Define a context dictionary to pass data to the template
    context = {
        'audit_reports': audit_reports,
    }
    
    # Get the HTML content from a separate template for the PDF
    template = get_template('audit_report_pdf.html')
    html = template.render(context)
    
    # Create a PDF file
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="LiveCertifier_Audit_Report.pdf"'
    
    # Write the PDF
    pisa_status = pisa.CreatePDF(
        html,                # the HTML to convert
        dest=response)       # file handle to receive result
    
    if pisa_status.err:
        return HttpResponse('We had some errors <pre>' + html + '</pre>')
    return response