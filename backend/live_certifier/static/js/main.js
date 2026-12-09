document.addEventListener('DOMContentLoaded', () => {

    // --- Document-Specific Upload Templates ---
    const uploadTemplates = {
        'ID Card': { upload: true, files: 2, names: ['id_card_front', 'id_card_back'], icons: ['fas fa-id-card', 'fas fa-id-card'], labels: ['FRONT SIDE', 'BACK SIDE'] },
        'License': { upload: true, files: 2, names: ['license_front', 'license_back'], icons: ['fas fa-address-card', 'fas fa-address-card'], labels: ['FRONT SIDE', 'BACK SIDE'] },
        'ID Book': { upload: true, files: 1, names: ['id_book_photo_page'], icons: ['fas fa-book-open'], labels: ['Photo Page'] },
        'Sa_Passport': { upload: true, files: 1, names: ['passport_photo_page'], icons: ['fas fa-globe-africa'], labels: ['Photo Page'] },
        'Matric Certificate': { upload: true, files: 1, names: ['matric_certificate'], icons: ['fas fa-graduation-cap'], labels: ['Matric Certificate'] },
        'Marriage Certificate': { upload: true, files: 1, names: ['marriage_certificate'], icons: ['fas fa-ring'], labels: ['Marriage Certificate'] },
    };

    // --- UPDATED TOAST NOTIFICATION FUNCTION USING BOOTSTRAP 5 HTML ---
    function showToast(message, type = 'primary', duration = 4000) {
        const container = document.getElementById('toast-container');
        if (!container) {
            console.error("Toast container not found. Falling back to console log:", message);
            return;
        }

        // Create the Bootstrap toast element
        const toastEl = document.createElement('div');
        toastEl.className = `toast align-items-center text-bg-${type} border-0`;
        toastEl.setAttribute('role', 'alert');
        toastEl.setAttribute('aria-live', 'assertive');
        toastEl.setAttribute('aria-atomic', 'true');
        toastEl.setAttribute('data-bs-autohide', 'false'); // Disable auto-hide to control with JS

        toastEl.innerHTML = `
            <div class="d-flex">
                <div class="toast-body">
                    ${message}
                </div>
                <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast" aria-label="Close"></button>
            </div>
        `;

        container.appendChild(toastEl);

        // Use Bootstrap's native Toast class to show the toast
        const bsToast = new bootstrap.Toast(toastEl, { autohide: false }); // Use a variable name for the instance
        bsToast.show();

        // Automatically hide the toast after the specified duration
        setTimeout(() => {
            bsToast.hide();
        }, duration);
    }
    
    // --- Main function to update cards based on selection ---
    function updateUploadCards() {
        const primaryType = document.getElementById('document-type').value;
        const supportingIdType = document.getElementById('supporting-id-type').value;
        const uploadContainer = document.getElementById('upload-cards-container');
        const idSelectionDiv = document.getElementById('id-type-selection');

        document.querySelectorAll('.dynamic-upload-card').forEach(card => card.remove());

        const primaryCard = document.getElementById('primary-upload-card');
        const primaryLabelP = primaryCard.querySelector('label p');
        const primaryIcon = primaryCard.querySelector('label i');
        const primaryDocInfo = uploadTemplates[primaryType];
        
        primaryLabelP.textContent = `Upload ${primaryDocInfo.labels[0]} (Click to select)`;
        primaryIcon.className = primaryDocInfo.icons[0];

        const isCertificate = ['Matric Certificate', 'Marriage Certificate'].includes(primaryType);
        idSelectionDiv.style.display = isCertificate ? 'block' : 'none';

        if (primaryDocInfo.files > 1) {
            const card = document.createElement('div');
            card.className = 'upload-card dynamic-upload-card';
            card.innerHTML = `<label for="upload-${primaryDocInfo.names[1]}">
                <i class="${primaryDocInfo.icons[1]}"></i>
                <p>Upload ${primaryDocInfo.labels[1]} (Click to select)</p>
                <input type="file" id="upload-${primaryDocInfo.names[1]}" name="${primaryDocInfo.names[1]}" accept="image/*,.pdf" required>
            </label>`;
            uploadContainer.appendChild(card);
        }

        if (isCertificate) {
            let idDoc = supportingIdType === 'ID Card' ? uploadTemplates['ID Card'] : uploadTemplates['ID Book'];
            let idNamePrefix = supportingIdType === 'ID Card' ? 'supporting_id_card' : 'supporting_id_book';

            const separator = document.createElement('h4');
            separator.className = 'dynamic-upload-card';
            separator.style = "color:white; margin: 15px 0;";
            separator.textContent = `Required Supporting ID: ${supportingIdType}`;
            uploadContainer.appendChild(separator);

            for (let i = 0; i < idDoc.files; i++) {
                const name = `${idNamePrefix}_${idDoc.names[i]}`;
                const label = `Supporting ${idDoc.labels[i]}`;

                const card = document.createElement('div');
                card.className = 'upload-card dynamic-upload-card';
                card.innerHTML = `<label for="upload-${name}">
                    <i class="${idDoc.icons[i]}"></i>
                    <p>Upload ${label} (Click to select)</p>
                    <input type="file" id="upload-${name}" name="${name}" accept="image/*,.pdf" required>
                </label>`;
                uploadContainer.appendChild(card);
            }
        }

        attachFileChangeListeners(uploadContainer);
    }
    
    // --- File Change Listener Helper (Visual Feedback) ---
    function attachFileChangeListeners(container) {
        container.querySelectorAll('input[type="file"]').forEach(input => {
            const label = input.closest('.upload-card');
            if (!label.getAttribute('data-default-text')) {
                 label.setAttribute('data-default-text', label.querySelector('p').textContent);
            }
            input.removeEventListener('change', onFileChange); 
            input.addEventListener('change', onFileChange);
        });
    }

    function onFileChange() {
        const label = this.closest('.upload-card');
        const defaultText = label.getAttribute('data-default-text');
        if (this.files.length > 0) {
            label.style.borderColor = 'lime';
            label.classList.add('file-selected');
            label.querySelector('p').textContent = `File Selected: ${this.files[0].name}`;
        } else {
            label.style.borderColor = 'rgba(0, 191, 255, 0.5)';
            label.classList.remove('file-selected');
            label.querySelector('p').textContent = defaultText;
        }
    }

// --- AJAX Form Submission Handler (predict_document) ---
async function handleCertificationSubmit(event) {
    event.preventDefault(); 
    const form = event.currentTarget;
    const submitButton = form.querySelector('.submit-btn');
    const originalButtonHtml = submitButton.innerHTML; 
    const endpoint = form.getAttribute('action'); 
    const requiredFiles = form.querySelectorAll('input[type="file"][required]');
    
    const allFilesSelected = Array.from(requiredFiles).every(input => input.files.length > 0);
    
    if (!allFilesSelected || !form.checkValidity()) {
        showToast('Please select ALL required documents and complete the email field.', 'warning');
        return;
    }

    const formData = new FormData(form);
    const primaryFileCheck = formData.get('document_image');
    const primaryFileInput = document.getElementById('primary-document-file');

    if (!primaryFileCheck || !primaryFileInput.files.length) {
        showToast('CRITICAL ERROR: File not attached! Please select a file for the primary document.', 'danger', 8000);
        return; 
    }

    // ── Show progress overlay ──────────────────────────────────
    const overlay   = document.getElementById('progress-overlay');
    const pBar      = document.getElementById('p-bar');
    const pBarLabel = document.getElementById('p-bar-label');

    const STEPS = ['ps-upload', 'ps-ai', 'ps-ocr', 'ps-id', 'ps-ready'];
    const PROGRESS = [10, 30, 60, 85, 100];
    const LABELS = [
        'Uploading your document…',
        'AI model classifying document…',
        'OCR reading ID number…',
        'Validating SA ID…',
        'All checks passed! Redirecting…',
    ];

    function activateStep(index) {
        STEPS.forEach((id, i) => {
            const el = document.getElementById(id);
            if (!el) return;
            if (i < index)       el.className = 'p-step done';
            else if (i === index) el.className = 'p-step active';
            else                  el.className = 'p-step waiting';

            // swap icon for done/active states
            const icon = el.querySelector('.p-step-icon i');
            const icons = ['fa-cloud-upload-alt','fa-brain','fa-search','fa-id-card','fa-check-circle'];
            if (i < index)        icon.className = 'fas fa-check';
            else if (i === index) icon.className = `fas ${icons[i]} p-spin`;
            else                  icon.className = `fas ${icons[i]}`;
        });
        pBar.style.width      = PROGRESS[index] + '%';
        pBarLabel.textContent = LABELS[index];
    }

    function errorStep(index, message) {
        const el = document.getElementById(STEPS[index]);
        if (el) {
            el.className = 'p-step error';
            el.querySelector('.p-step-icon i').className = 'fas fa-times';
            el.querySelector('.p-step-desc').textContent = message;
        }
        pBarLabel.textContent = '❌ ' + message;
    }

    function hideOverlay() {
        if (overlay) overlay.classList.remove('active');
    }

    if (overlay) overlay.classList.add('active');
    submitButton.disabled = true;

    // Step 0 — uploading
    activateStep(0);

    try {
        // Step 1 — AI + OCR + ID all happen server-side in one request.
        // We animate through steps 1→2→3 with small delays so the user
        // can see each stage light up while the server works.
        const aiTimer  = setTimeout(() => activateStep(1), 400);
        const ocrTimer = setTimeout(() => activateStep(2), 1800);
        const idTimer  = setTimeout(() => activateStep(3), 3200);

        const response = await fetch(endpoint, {
            method: 'POST',
            body: formData,
            headers: { 'X-CSRFToken': formData.get('csrfmiddlewaretoken') }
        });

        clearTimeout(aiTimer);
        clearTimeout(ocrTimer);
        clearTimeout(idTimer);

        const data = await response.json();

        if (response.ok && data.predicted_value === "matched") {
            // All server steps done — mark through to step 3 then show step 4
            activateStep(3);
            setTimeout(() => {
                activateStep(4);
                // mark all done
                STEPS.forEach(id => {
                    const el = document.getElementById(id);
                    if (el) {
                        el.className = 'p-step done';
                        el.querySelector('.p-step-icon i').className = 'fas fa-check';
                    }
                });
                pBar.style.width = '100%';
            }, 400);

            const email           = formData.get('email');
            const docType         = formData.get('document_type');
            const tempFileUrl     = data.temp_file_url;
            const extractedId     = data.extracted_id || '';
            const tempBackFileUrl = data.temp_back_file_url || '';
            const faceVerificationUrl = data.face_verification_url || '';

            sessionStorage.setItem('delivery_email',         email);
            sessionStorage.setItem('uploaded_file_url',      tempFileUrl);
            sessionStorage.setItem('document_type',          docType);
            sessionStorage.setItem('extracted_id',           extractedId);
            sessionStorage.setItem('uploaded_back_file_url', tempBackFileUrl);
            sessionStorage.setItem('face_verification_url',  faceVerificationUrl);

            setTimeout(() => {
                hideOverlay();
                window.location.href = '/live_cam-verification';
            }, 1200);

        } else {
            // Figure out which step failed from the error message
            const msg = data.error || data.message || 'Submission failed.';
            const lower = msg.toLowerCase();
            let failedStep = 1; // default: AI classification
            if (lower.includes('id number') || lower.includes('ocr') || lower.includes('could not be read')) failedStep = 2;
            if (lower.includes('validation') || lower.includes('luhn') || lower.includes('did not pass')) failedStep = 3;

            activateStep(failedStep);
            setTimeout(() => {
                errorStep(failedStep, msg);
                submitButton.disabled = false;
                // Hide overlay after a moment so user can see the error then read toast
                setTimeout(() => {
                    hideOverlay();
                    showToast(msg, 'danger', 7000);
                }, 1800);
            }, 300);
        }

    } catch (error) {
        errorStep(0, error.message);
        setTimeout(() => {
            hideOverlay();
            showToast(`Submission Failed: ${error.message}`, 'danger');
            submitButton.disabled = false;
        }, 1500);
    }
}
    // --- Main Event Listeners ---
    const primarySelect = document.getElementById('document-type');
    const supportingSelect = document.getElementById('supporting-id-type');
    const certificationForm = document.getElementById('certification-form');
    
    if (certificationForm) {
        updateUploadCards(); 

        primarySelect.addEventListener('change', function () {
            if (this.value === 'Marriage Certificate') {
                showToast(
                    '🚧 Marriage Certificate is coming soon and is not yet available. Please select another document type.',
                    'warning',
                    5000
                );
                // Reset to ID Book
                this.value = 'ID Book';
                updateUploadCards();
                return;
            }
            updateUploadCards();
        });

        supportingSelect.addEventListener('change', updateUploadCards); 
        certificationForm.addEventListener('submit', handleCertificationSubmit);
    }
});