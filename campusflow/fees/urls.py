from django.urls import path
from .views import (
    FeeCategoryViewSet,
    FeeStructureViewSet,
    StudentFeeInvoiceViewSet,
    BulkGenerateInvoicesView,
    RecordFeePaymentView,
    FeePaymentListView,
    FeeStudentLookupView,
    StudentDuesView,
    CollectDuesView,
    FeeCounterListView,
    FeeDashboardView,
)

urlpatterns = [
    path('fees/categories/', FeeCategoryViewSet.as_view({'get': 'list', 'post': 'create'}), name='fee-category-list'),
    path('fees/categories/<int:pk>/', FeeCategoryViewSet.as_view({'get': 'retrieve', 'put': 'update', 'delete': 'destroy'}), name='fee-category-detail'),
    path('fees/structures/', FeeStructureViewSet.as_view({'get': 'list', 'post': 'create'}), name='fee-structure-list'),
    path('fees/structures/<int:pk>/', FeeStructureViewSet.as_view({'get': 'retrieve', 'put': 'update', 'delete': 'destroy'}), name='fee-structure-detail'),
    path('fees/invoices/', StudentFeeInvoiceViewSet.as_view({'get': 'list', 'post': 'create'}), name='student-fee-invoice-list'),
    path('fees/invoices/<int:pk>/', StudentFeeInvoiceViewSet.as_view({'get': 'retrieve', 'put': 'update', 'delete': 'destroy'}), name='student-fee-invoice-detail'),
    path('fees/invoices/bulk-generate/', BulkGenerateInvoicesView.as_view(), name='fee-invoice-bulk-generate'),
    path('fees/invoices/<int:invoice_id>/pay/', RecordFeePaymentView.as_view(), name='fee-invoice-pay'),
    path('fees/payments/', FeePaymentListView.as_view(), name='fee-payment-list'),
    path('fees/students/', FeeStudentLookupView.as_view(), name='fee-student-lookup'),
    path('fees/students/<int:user_id>/dues/', StudentDuesView.as_view(), name='fee-student-dues'),
    path('fees/collect-dues/', CollectDuesView.as_view(), name='fee-collect-dues'),
    path('fees/counters/', FeeCounterListView.as_view(), name='fee-counter-list'),
    path('fees/dashboard/', FeeDashboardView.as_view(), name='fee-dashboard'),
]
