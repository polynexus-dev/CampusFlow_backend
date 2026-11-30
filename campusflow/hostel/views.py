from decimal import Decimal
from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import BasePermission, IsAuthenticated, SAFE_METHODS
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from .models import Hostel, HostelRoom, HostelAllocation
from .serializers import HostelSerializer, HostelRoomSerializer, HostelAllocationSerializer
from campusflow_app.permissions import RequiresModule, is_saas_or_college_admin, get_user_group


def can_manage_hostel(user):
    return (
        is_saas_or_college_admin(user) or
        get_user_group(user) in ('Hostel Warden', 'Accounts Officer', 'Fee Counter')
    )


class IsHostelManagerOrReadOnly(BasePermission):
    """
    Allows read permissions to any authenticated user with hostel module access (including students),
    but restricts writes (POST, PUT, PATCH, DELETE) to Hostel Warden, Accounts, Fee Counter, or Admins.
    """
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return can_manage_hostel(request.user)


HOSTEL_PERMS = [IsAuthenticated, RequiresModule("hostel"), IsHostelManagerOrReadOnly]


class HostelViewSet(viewsets.ModelViewSet):
    """
    GET /api/hostels/
    POST /api/hostels/ (Single create, or bulk create hostel with rooms directly!)
    Query params:
      ?gender_type=Boys|Girls|Co-ed
      ?vacant_only=true (only hostels with vacant beds)
    """
    queryset = Hostel.objects.prefetch_related('rooms__allocations').all().order_by('-created_at')
    serializer_class = HostelSerializer
    permission_classes = HOSTEL_PERMS

    def get_queryset(self):
        qs = super().get_queryset()
        gender = self.request.query_params.get('gender_type')
        if gender:
            qs = qs.filter(gender_type__iexact=gender)

        vacant_only = self.request.query_params.get('vacant_only')
        if vacant_only and vacant_only.lower() in ('true', '1'):
            qs = qs.annotate(
                active_allocations_count=Count('rooms__allocations', filter=Q(rooms__allocations__status='Allocated'))
            )
            vacant_ids = [h.id for h in qs if h.vacant_beds > 0]
            qs = qs.filter(id__in=vacant_ids)
        return qs

    @transaction.atomic
    def perform_create(self, serializer):
        hostel = serializer.save()
        rooms_data = self.request.data.get('rooms', [])
        if isinstance(rooms_data, list) and rooms_data:
            for r in rooms_data:
                if isinstance(r, dict) and r.get('room_number'):
                    HostelRoom.objects.update_or_create(
                        hostel=hostel,
                        room_number=str(r['room_number']).strip(),
                        defaults={
                            'capacity': int(r.get('capacity', 4)),
                            'rent_per_semester': Decimal(str(r.get('rent_per_semester') or r.get('rent') or 25000.00)),
                        }
                    )


class HostelRoomViewSet(viewsets.ModelViewSet):
    """
    GET /api/hostel-rooms/
    Returns ALL rooms by default (both full and vacant).
    POST /api/hostel-rooms/ (Single or bulk room creation)
    """
    queryset = HostelRoom.objects.select_related('hostel').prefetch_related('allocations__student__user').all().order_by('hostel__name', 'room_number')
    serializer_class = HostelRoomSerializer
    permission_classes = HOSTEL_PERMS

    def get_queryset(self):
        qs = super().get_queryset()
        params = self.request.query_params

        hostel_id = params.get('hostel')
        if hostel_id:
            qs = qs.filter(hostel_id=hostel_id)

        gender = params.get('gender_type')
        if gender:
            qs = qs.filter(hostel__gender_type__iexact=gender)

        search = params.get('search')
        if search:
            qs = qs.filter(room_number__icontains=search.strip())

        vacant_only = params.get('vacant_only')
        if vacant_only and vacant_only.lower() in ('true', '1'):
            qs = qs.annotate(
                active_count=Count('allocations', filter=Q(allocations__status='Allocated'))
            ).filter(active_count__lt=F('capacity'))

        return qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        if "rooms" in request.data:
            hostel_id = request.data.get("hostel") or request.data.get("hostel_id")
            rooms_list = request.data.get("rooms", [])

            if not hostel_id:
                return Response({"hostel": ["Hostel ID is required for bulk room assignment."]}, status=status.HTTP_400_BAD_REQUEST)

            try:
                hostel = Hostel.objects.get(pk=hostel_id)
            except Hostel.DoesNotExist:
                return Response({"hostel": ["Hostel not found."]}, status=status.HTTP_404_NOT_FOUND)

            if not isinstance(rooms_list, list) or not rooms_list:
                return Response({"rooms": ["A non-empty list of rooms is required."]}, status=status.HTTP_400_BAD_REQUEST)

            created_rooms = []
            for r in rooms_list:
                room_num = str(r.get("room_number") or r.get("number") or "").strip()
                if not room_num:
                    continue
                cap = int(r.get("capacity", 4))
                rent = Decimal(str(r.get("rent_per_semester") or r.get("rent") or 25000.00))

                room_obj, _ = HostelRoom.objects.update_or_create(
                    hostel=hostel,
                    room_number=room_num,
                    defaults={
                        "capacity": cap,
                        "rent_per_semester": rent
                    }
                )
                created_rooms.append(room_obj)

            serializer = self.get_serializer(created_rooms, many=True)
            return Response({
                "message": f"Successfully created/updated {len(created_rooms)} rooms in {hostel.name}.",
                "hostel_id": hostel.id,
                "hostel_name": hostel.name,
                "rooms": serializer.data
            }, status=status.HTTP_201_CREATED)

        return super().create(request, *args, **kwargs)


class HostelAllocationViewSet(viewsets.ModelViewSet):
    """
    CRUD for Hostel Allocations.
    """
    queryset = HostelAllocation.objects.select_related('student__user', 'room__hostel').all().order_by('-allocated_date')
    serializer_class = HostelAllocationSerializer
    permission_classes = HOSTEL_PERMS

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        student_profile = getattr(user, 'student_profile', None)

        if student_profile is not None and not can_manage_hostel(user):
            return qs.filter(student=student_profile)

        params = self.request.query_params
        hostel_id = params.get('hostel')
        room_id = params.get('room')
        alloc_status = params.get('status')
        student_search = params.get('search')

        if hostel_id:
            qs = qs.filter(room__hostel_id=hostel_id)
        if room_id:
            qs = qs.filter(room_id=room_id)
        if alloc_status:
            qs = qs.filter(status=alloc_status)
        if student_search:
            s = student_search.strip()
            qs = qs.filter(
                Q(student__student_id__icontains=s) |
                Q(student__user__first_name__icontains=s) |
                Q(student__user__last_name__icontains=s) |
                Q(student__user__username__icontains=s) |
                Q(room__room_number__icontains=s)
            )
        return qs

    def _sync_room_occupancy(self, room):
        if room:
            active_count = room.allocations.filter(status='Allocated').count()
            room.occupied_beds = active_count
            room.save(update_fields=['occupied_beds'])

    @transaction.atomic
    def perform_create(self, serializer):
        allocation = serializer.save()
        self._sync_room_occupancy(allocation.room)

    @transaction.atomic
    def perform_update(self, serializer):
        previous_room = self.get_object().room
        allocation = serializer.save()

        if allocation.status == 'Vacated' and not allocation.vacated_date:
            allocation.vacated_date = timezone.localdate()
            allocation.save(update_fields=['vacated_date'])

        self._sync_room_occupancy(allocation.room)
        if previous_room and previous_room.id != allocation.room.id:
            self._sync_room_occupancy(previous_room)

    @transaction.atomic
    def perform_destroy(self, instance):
        room = instance.room
        instance.delete()
        self._sync_room_occupancy(room)


# ─────────────────────────────────────────────────────────────────────────────
# Hostel Fee Payments (Handled inside Hostel app, synced with Fees ledger)
# ─────────────────────────────────────────────────────────────────────────────

class HostelAllocationPayView(APIView):
    """
    POST /api/hostel-allocations/<id>/pay/
    Collects hostel room rent directly against a HostelAllocation.
    Automatically finds or creates a 'Hostel Fee' invoice and records the FeePayment receipt.
    Payload:
      {
        "amount_paid": "20000.00",   (optional: defaults to remaining balance)
        "payment_method": "upi",     (cash | upi | card | net_banking | online)
        "transaction_reference": "UPI-HOSTEL-12345",
        "remarks": "Hostel room rent payment"
      }
    """
    permission_classes = HOSTEL_PERMS

    def post(self, request, pk):
        from campusflow_app.models.finance import get_locked_financial_year_for_date
        from fees.models import FeeCategory, StudentFeeInvoice, StudentFeeInvoiceItem, FeePayment

        locked_fy = get_locked_financial_year_for_date(timezone.now().date())
        if locked_fy:
            return Response(
                {"error": f"Financial year {locked_fy.label} is locked."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            allocation = HostelAllocation.objects.select_related("student__user", "room__hostel").get(pk=pk)
        except HostelAllocation.DoesNotExist:
            return Response({"error": "Hostel allocation not found."}, status=status.HTTP_404_NOT_FOUND)

        method = (request.data.get("payment_method") or request.data.get("payment_mode") or "cash").strip().lower()
        valid_methods = [c[0] for c in FeePayment.METHOD_CHOICES]
        if method not in valid_methods:
            return Response(
                {"error": f"Invalid payment method. Must be one of: {', '.join(valid_methods)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            invoice = (
                StudentFeeInvoice.objects.select_for_update()
                .filter(student=allocation.student.user, items__category__name__icontains="Hostel")
                .exclude(status=StudentFeeInvoice.STATUS_PAID)
                .order_by("created_at")
                .first()
            )

            if not invoice:
                total_payable = Decimal(str(allocation.final_rent or allocation.room.rent_per_semester or 0))
                if total_payable <= 0:
                    raw_amt = request.data.get("amount_paid")
                    if not raw_amt or Decimal(str(raw_amt)) <= 0:
                        return Response(
                            {"error": "Allocation has 0 payable rent. Pass a positive amount_paid."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    total_payable = Decimal(str(raw_amt))

                hostel_category = FeeCategory.objects.filter(name__icontains="Hostel").first()
                if not hostel_category:
                    hostel_category = FeeCategory.objects.create(
                        name="Hostel Fee",
                        description="Hostel room rent and maintenance",
                    )

                invoice = StudentFeeInvoice.objects.create(
                    student=allocation.student.user,
                    due_date=timezone.localdate(),
                    total_amount=total_payable,
                    discount_amount=Decimal("0.00"),
                    paid_amount=Decimal("0.00"),
                    status=StudentFeeInvoice.STATUS_UNPAID,
                )
                StudentFeeInvoiceItem.objects.create(
                    invoice=invoice,
                    category=hostel_category,
                    amount=total_payable,
                )

            remaining = Decimal(str(invoice.remaining_balance))
            raw_paid = request.data.get("amount_paid")
            try:
                amount_paid = Decimal(str(raw_paid)) if raw_paid is not None else remaining
            except Exception:
                return Response({"error": "amount_paid must be a valid number."}, status=status.HTTP_400_BAD_REQUEST)

            if amount_paid <= 0:
                return Response({"error": "amount_paid must be greater than zero."}, status=status.HTTP_400_BAD_REQUEST)

            if amount_paid > remaining:
                return Response(
                    {"error": f"Payment amount (₹{amount_paid}) exceeds remaining balance of ₹{remaining}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            remarks = request.data.get("remarks") or f"Hostel fee for {allocation.room.hostel.name} - Room {allocation.room.room_number}"
            payment = FeePayment.objects.create(
                invoice=invoice,
                amount_paid=amount_paid,
                payment_method=method,
                transaction_reference=request.data.get("transaction_reference", ""),
                remarks=remarks,
                collected_by=request.user,
            )

        alloc_data = HostelAllocationSerializer(allocation).data
        return Response({
            "message": "Hostel fee payment recorded successfully.",
            "receipt_number": payment.receipt_number,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "amount_paid": str(amount_paid),
            "payment_method": method,
            "allocated_fee": alloc_data["allocated_fee"],
            "paid_fee": alloc_data["paid_fee"],
            "balance_fee": alloc_data["balance_fee"],
            "payment_status": alloc_data["payment_status"],
            "last_payment_date": alloc_data["last_payment_date"],
        }, status=status.HTTP_201_CREATED)


class HostelPaymentListView(APIView):
    """
    GET /api/hostel-payments/?student_id=&method=
    Lists all hostel fee payment receipts. Students see only their own; wardens/accountants/admins see all.
    """
    permission_classes = HOSTEL_PERMS

    def get(self, request):
        from fees.models import FeePayment

        qs = (
            FeePayment.objects.filter(invoice__items__category__name__icontains="Hostel")
            .select_related("invoice__student", "collected_by")
            .distinct()
            .order_by("-payment_date")
        )

        student_profile = getattr(request.user, "student_profile", None)
        if student_profile is not None and not can_manage_hostel(request.user):
            qs = qs.filter(invoice__student=request.user)
        else:
            student_id = request.query_params.get("student_id")
            if student_id:
                qs = qs.filter(invoice__student__student_profile__id=student_id)

        method = request.query_params.get("method")
        if method:
            qs = qs.filter(payment_method=method)

        return Response([
            {
                "id": p.id,
                "receipt_number": p.receipt_number,
                "invoice_id": p.invoice_id,
                "invoice_number": p.invoice.invoice_number,
                "user_id": p.invoice.student_id,
                "student_name": p.invoice.student.get_full_name() or p.invoice.student.username,
                "amount_paid": str(p.amount_paid),
                "payment_method": p.payment_method,
                "transaction_reference": p.transaction_reference,
                "payment_date": p.payment_date.strftime("%Y-%m-%d %H:%M:%S"),
                "remarks": p.remarks,
                "collected_by": p.collected_by.get_full_name() or p.collected_by.username if p.collected_by else None,
            }
            for p in qs
        ])
