from django.urls import path
from .views import (
    BusRouteListCreateView,
    BusRouteDetailView,
    BusRouteQRView,
    BusRouteRegenQRView,
    BusStopFareListCreateView,
    BusStopFareDetailView,
    BusSubscriptionListCreateView,
    BusSubscriptionDetailView,
    BusSubscriptionPayView,
    BusPaymentListView,
    BusLiveLocationsView,
    BusTrailView,
    BusAttendanceListView,
    BusBoardingScanView,
    BusSummaryStatsView,
    BusConductorScanStudentView,
    BusTripSummaryView,
    StudentIDQRView,
    BusDriverDashboardView,
    BusTripStartView,
    BusTripEndView,
    BusDriverTripStatsView,
)

urlpatterns = [
    path('bus/routes/', BusRouteListCreateView.as_view(), name='bus-route-list'),
    path('bus/routes/<int:pk>/', BusRouteDetailView.as_view(), name='bus-route-detail'),
    path('bus/routes/<int:pk>/qr/', BusRouteQRView.as_view(), name='bus-route-qr'),
    path('bus/routes/<int:pk>/regen-qr/', BusRouteRegenQRView.as_view(), name='bus-route-regen-qr'),

    path('bus/stop-fares/', BusStopFareListCreateView.as_view(), name='bus-stop-fare-list'),
    path('bus/stop-fares/<int:pk>/', BusStopFareDetailView.as_view(), name='bus-stop-fare-detail'),

    path('bus/subscriptions/', BusSubscriptionListCreateView.as_view(), name='bus-subscription-list'),
    path('bus/subscriptions/<int:pk>/', BusSubscriptionDetailView.as_view(), name='bus-subscription-detail'),
    path('bus/subscriptions/<int:pk>/pay/', BusSubscriptionPayView.as_view(), name='bus-subscription-pay'),
    path('bus/payments/', BusPaymentListView.as_view(), name='bus-payment-list'),

    path('bus/live/', BusLiveLocationsView.as_view(), name='bus-live-locations'),
    path('bus/trail/<int:driver_id>/', BusTrailView.as_view(), name='bus-trail'),
    path('bus/attendance/', BusAttendanceListView.as_view(), name='bus-attendance-list'),

    path('bus/scan/', BusBoardingScanView.as_view(), name='bus-boarding-scan'),
    path('bus/summary-stats/', BusSummaryStatsView.as_view(), name='bus-summary-stats'),

    path('bus/conductor/scan-student/', BusConductorScanStudentView.as_view(), name='bus-conductor-scan-student'),
    path('bus/driver/trip/<int:pk>/summary/', BusTripSummaryView.as_view(), name='bus-trip-summary'),
    path('bus/student/<int:pk>/id-card-qr/', StudentIDQRView.as_view(), name='bus-student-id-qr'),

    path('bus/driver/dashboard/', BusDriverDashboardView.as_view(), name='bus-driver-dashboard'),
    path('bus/driver/trip/start/', BusTripStartView.as_view(), name='bus-trip-start'),
    path('bus/driver/trip/end/', BusTripEndView.as_view(), name='bus-trip-end'),
    path('bus/driver/trip-stats/', BusDriverTripStatsView.as_view(), name='bus-trip-stats'),
]
