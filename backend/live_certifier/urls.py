import os
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from rest_framework.authtoken.views import obtain_auth_token
from . import views

# ---------------------------------------------------------------------------
# Web browser routes (existing)
# ---------------------------------------------------------------------------
web_patterns = [
    path("", views.home, name="home"),
    path("verify/", views.secure_verification, name="verify"),
    path("live_cam-verification", views.live_verification_page, name="livecam_verification"),
    path("certify/", views.verify, name="certify-document"),
    path("upload-stamp/", views.upload_stamp, name="upload_stamp"),
    path("predict/", views.predict_document, name="predict_document"),
    path("stamp-addresses/", views.stamp_addresses, name="stamp_addresses"),
    path('dashboard/', views.dashboard, name='dashboard'),
    path('dashboard/generate-pdf/', views.generate_audit_pdf, name='generate_audit_pdf'),
]

# ---------------------------------------------------------------------------
# Mobile API routes — versioned at /api/v1/
# All endpoints return JSON. No CSRF required (use Authorization: Token <key>
# for staff endpoints; public endpoints need no auth at all).
# ---------------------------------------------------------------------------
api_v1_patterns = [
    # Public — no authentication needed
    path('predict/',          views.predict_document,  name='api-predict'),
    path('certify/',          views.verify,            name='api-certify'),
    path('stamp-addresses/',  views.stamp_addresses,   name='api-stamp-addresses'),

    # Staff only — requires Authorization: Token <key> header
    path('upload-stamp/', views.upload_stamp,    name='api-upload-stamp'),
    path('audit/',        views.audit_list,      name='api-audit-list'),

    # Auth — POST {"username": "...", "password": "..."} → {"token": "..."}
    path('auth/token/', obtain_auth_token,       name='api-token-obtain'),

    # Health check — GET /api/v1/health/ → {"status": "ok"}
    path('health/', views.health_check,          name='api-health'),
]

urlpatterns = [
    # Authenticated media serving — must come before any catch-all patterns
    path('media/<path:path>', views.serve_protected_media, name='protected_media'),
] + web_patterns + [
    path('api/v1/', include(api_v1_patterns)),
] + static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
# Note: static(settings.MEDIA_URL, ...) is intentionally absent.
# Media files are served through serve_protected_media view (live_certifier/views.py).
