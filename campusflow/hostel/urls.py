from django.urls import path
from .views import (
    HostelViewSet,
    HostelRoomViewSet,
    HostelAllocationViewSet,
    HostelAllocationPayView,
    HostelPaymentListView,
)

urlpatterns = [
    path('hostels/', HostelViewSet.as_view({'get': 'list', 'post': 'create'}), name='hostel-list'),
    path('hostels/<int:pk>/', HostelViewSet.as_view({'get': 'retrieve', 'put': 'update', 'patch': 'partial_update', 'delete': 'destroy'}), name='hostel-detail'),
    path('hostel-rooms/', HostelRoomViewSet.as_view({'get': 'list', 'post': 'create'}), name='hostelroom-list'),
    path('hostel-rooms/<int:pk>/', HostelRoomViewSet.as_view({'get': 'retrieve', 'put': 'update', 'patch': 'partial_update', 'delete': 'destroy'}), name='hostelroom-detail'),
    path('hostel-allocations/', HostelAllocationViewSet.as_view({'get': 'list', 'post': 'create'}), name='hostelallocation-list'),
    path('hostel-allocations/<int:pk>/', HostelAllocationViewSet.as_view({'get': 'retrieve', 'put': 'update', 'patch': 'partial_update', 'delete': 'destroy'}), name='hostelallocation-detail'),
    path('hostel-allocations/<int:pk>/pay/', HostelAllocationPayView.as_view(), name='hostelallocation-pay'),
    path('hostel-payments/', HostelPaymentListView.as_view(), name='hostel-payment-list'),
]
