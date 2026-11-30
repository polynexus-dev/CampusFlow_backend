# Re-exported from the standalone `hostel` app for backward compatibility.
from hostel.views import (
    can_manage_hostel,
    IsHostelManagerOrReadOnly,
    HOSTEL_PERMS,
    HostelViewSet,
    HostelRoomViewSet,
    HostelAllocationViewSet,
    HostelAllocationPayView,
    HostelPaymentListView,
)

__all__ = [
    "can_manage_hostel",
    "IsHostelManagerOrReadOnly",
    "HOSTEL_PERMS",
    "HostelViewSet",
    "HostelRoomViewSet",
    "HostelAllocationViewSet",
    "HostelAllocationPayView",
    "HostelPaymentListView",
]
