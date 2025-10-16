import os
from django.urls import path,include
from django.conf import settings
from django.conf.urls.static import static
from . import views  

urlpatterns = [ 
    path("", views.home, name="home"),
    path("verify/", views.secure_verification, name="verify"),
    path("live_cam-verification",views.live_verification_page,name = "livecam_verification"),
    path("certify/", views.verify, name="certify-document"),
    path("upload-stamp/", views.upload_stamp, name="upload_stamp"),
    path("predict/", views.predict_document, name="predict_document"),
    path('dashboard/', views.dashboard, name='dashboard'),
    path('dashboard/generate-pdf/', views.generate_audit_pdf, name='generate_audit_pdf'),
]+ static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)


if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(
        settings.MEDIA_URL, 
        document_root=settings.MEDIA_ROOT
    )
    # Add this line to serve your temp_uploads directory
    urlpatterns += static('/temp_uploads/', document_root=os.path.join(settings.BASE_DIR, 'temp_uploads'))