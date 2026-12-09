"""
URL configuration for campusflow project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include
from tenants.views import (
    TenantCreateAPIView, TenantDetailAPIView, TenantLegalAgreementAPIView,
    SaaSInvoiceListAPIView, SaaSInvoiceApproveAPIView, SaaSInvoiceRejectAPIView
)
from campusflow_app.views.module_permissions import ModuleCatalogView
from rest_framework import permissions
from drf_yasg.views import get_schema_view
from drf_yasg import openapi

schema_view = get_schema_view(
   openapi.Info(
      title="CampusFlow API",
      default_version='v1',
      description="API documentation for CampusFlow Multi-Tenant SaaS",
      contact=openapi.Contact(email="admin@campusflow.com"),
      license=openapi.License(name="BSD License"),
   ),
   public=True,
   permission_classes=(permissions.AllowAny,),
)

urlpatterns = [
    path("admin/", admin.site.urls),
    # SaaS Management Routes (Public Schema only)
    path('api/saas/create-college/', TenantCreateAPIView.as_view(), name='create-college'),
    path('api/saas/colleges/<int:pk>/', TenantDetailAPIView.as_view(), name='college-detail'),
    path('api/saas/colleges/<int:pk>/legal-agreement/', TenantLegalAgreementAPIView.as_view(), name='college-legal-agreement'),
    path('api/saas/module-catalog/', ModuleCatalogView.as_view(), name='saas-module-catalog'),
    path('api/saas/invoices/', SaaSInvoiceListAPIView.as_view(), name='saas_invoice_list'),
    path('api/saas/invoices/<int:pk>/approve/', SaaSInvoiceApproveAPIView.as_view(), name='saas_invoice_approve'),
    path('api/saas/invoices/<int:pk>/reject/', SaaSInvoiceRejectAPIView.as_view(), name='saas_invoice_reject'),
    
    # Swagger Documentation
    path('swagger/', schema_view.with_ui('swagger', cache_timeout=0), name='schema-swagger-ui'),
    path('redoc/', schema_view.with_ui('redoc', cache_timeout=0), name='schema-redoc'),

    path('', include('campusflow_app.urls')),
    path('api/', include('campusflow_app.urls')),
    path('', include('syllabus.urls')),
    path('api/', include('syllabus.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
