"""
Bus Tracking Views
==================

REST API for the CampusNexus Bus Module.
"""

from datetime import timedelta
from decimal import Decimal
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from campusflow_app.permissions import (
    RequiresModule,
    get_user_group,
    is_saas_or_college_admin,
)
from campusflow_app.services.notifications import notify_guardians_of_student
from campusflow_app.services.qr_branding import render_branded_qr

from .models import (
    BusAttendance,
    BusLocation,
    BusRoute,
    BusScanEvent,
    BusStopFare,
    BusSubscription,
    BusTrail,
    BusTrip,
)
from .serializers import (
    BusAttendanceSerializer,
    BusLiveLocationSerializer,
    BusRouteSerializer,
    BusStopFareSerializer,
    BusSubscriptionSerializer,
)

BUS_PERMS = [IsAuthenticated, RequiresModule("bus-tracking")]


def is_transport_or_accountant(user):
    """College Admins, Transport Coordinator, Accounts Officer, and Fee Counter can manage transport & subscriptions."""
    group = get_user_group(user)
    return is_saas_or_college_admin(user) or group in ('Transport Coordinator', 'Accounts Officer', 'Fee Counter')


def is_transport_manager(user):
    """College Admins and the Transport Coordinator run the fleet (routes, passes, QR codes, oversight)."""
    return is_transport_or_accountant(user)


class IsTransportManager(BasePermission):
    message = "Only the Transport Coordinator, Accountant, or a College Admin can manage transport."

    def has_permission(self, request, view):
        return is_transport_manager(request.user)


BUS_ADMIN_PERMS = [IsAuthenticated, IsTransportManager, RequiresModule("bus-tracking")]


# ─────────────────────────────────────────────────────────────────────────────
# QR Code generation (Admin)
# ─────────────────────────────────────────────────────────────────────────────

class BusRouteQRView(APIView):
    permission_classes = BUS_ADMIN_PERMS

    def get(self, request, pk):
        try:
            route = BusRoute.objects.get(pk=pk)
        except BusRoute.DoesNotExist:
            return Response({"error": "Route not found."}, status=status.HTTP_404_NOT_FOUND)

        png_bytes = render_branded_qr(
            payload=str(route.qr_token),
            title_text="CAMPUSNEXUS TRANSIT BOARDING PASS",
        )

        response = HttpResponse(png_bytes, content_type="image/png")
        response["Content-Disposition"] = f'attachment; filename="bus_qr_{route.id}.png"'
        return response


class StudentIDQRView(APIView):
    permission_classes = BUS_PERMS

    def get(self, request, pk):
        from campusflow_app.models import StudentProfile

        try:
            profile = StudentProfile.objects.select_related("user").get(pk=pk)
        except StudentProfile.DoesNotExist:
            return Response({"error": "Student not found."}, status=status.HTTP_404_NOT_FOUND)

        if profile.user_id != request.user.id and not is_transport_manager(request.user):
            return Response({"error": "You are not authorized to view this student's ID card."}, status=status.HTTP_403_FORBIDDEN)

        png_bytes = render_branded_qr(
            payload=str(profile.qr_token),
            title_text="CAMPUSNEXUS STUDENT ID CARD",
        )

        response = HttpResponse(png_bytes, content_type="image/png")
        response["Content-Disposition"] = f'attachment; filename="student_id_qr_{profile.id}.png"'
        return response


class BusRouteRegenQRView(APIView):
    permission_classes = BUS_ADMIN_PERMS

    def post(self, request, pk):
        try:
            route = BusRoute.objects.get(pk=pk)
        except BusRoute.DoesNotExist:
            return Response({"error": "Route not found."}, status=status.HTTP_404_NOT_FOUND)

        route.regenerate_qr_token()
        return Response({
            "message": f"QR token regenerated for '{route.name}'. Old printed QR codes are now invalid.",
            "new_qr_token": str(route.qr_token),
        })


# ─────────────────────────────────────────────────────────────────────────────
# Bus Stop Fare (Location-wise rate decided by Accountant)
# ─────────────────────────────────────────────────────────────────────────────

class BusStopFareListCreateView(generics.ListCreateAPIView):
    serializer_class = BusStopFareSerializer
    permission_classes = BUS_ADMIN_PERMS

    def get_queryset(self):
        qs = BusStopFare.objects.select_related("route", "created_by").order_by("route__name", "stop_name")
        route_id = self.request.query_params.get("route_id")
        term = self.request.query_params.get("term")
        stop_name = self.request.query_params.get("stop_name")
        if route_id:
            qs = qs.filter(route_id=route_id)
        if term:
            qs = qs.filter(term=term)
        if stop_name:
            qs = qs.filter(stop_name__icontains=stop_name)
        return qs

    def create(self, request, *args, **kwargs):
        if "fares" in request.data:
            route_id = request.data.get("route") or request.data.get("route_id")
            term = request.data.get("term", "")
            fares_list = request.data.get("fares", [])

            if not route_id:
                return Response({"error": "route ID is required for bulk fare assignment."}, status=status.HTTP_400_BAD_REQUEST)

            try:
                route = BusRoute.objects.get(pk=route_id)
            except BusRoute.DoesNotExist:
                return Response({"error": "Route not found."}, status=status.HTTP_404_NOT_FOUND)

            created_objects = []
            for item in fares_list:
                stop_name = item.get("stop_name") or item.get("name")
                amt = item.get("standard_amount") or item.get("amount")
                if not stop_name or amt is None:
                    continue
                item_term = item.get("term", term)
                obj, _ = BusStopFare.objects.update_or_create(
                    route=route,
                    stop_name=stop_name.strip(),
                    term=item_term,
                    defaults={
                        "standard_amount": Decimal(str(amt)),
                        "created_by": request.user if request.user.is_authenticated else None,
                    }
                )
                created_objects.append(obj)

            serializer = self.get_serializer(created_objects, many=True)
            return Response({
                "message": f"Successfully configured fares for {len(created_objects)} stops on {route.name}.",
                "route_id": route.id,
                "term": term,
                "fares": serializer.data
            }, status=status.HTTP_201_CREATED)

        return super().create(request, *args, **kwargs)


class BusStopFareDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = BusStopFareSerializer
    permission_classes = BUS_ADMIN_PERMS
    queryset = BusStopFare.objects.select_related("route", "created_by")


# ─────────────────────────────────────────────────────────────────────────────
# Subscription management (Accountant / Admin)
# ─────────────────────────────────────────────────────────────────────────────

class BusSubscriptionListCreateView(generics.ListCreateAPIView):
    serializer_class = BusSubscriptionSerializer
    permission_classes = BUS_PERMS

    def get_queryset(self):
        user = self.request.user
        qs = BusSubscription.objects.select_related(
            "user", "route", "created_by",
            "user__student_profile", "user__teaching_staff_profile", "user__non_teaching_staff_profile"
        ).order_by("-created_at")

        if not is_transport_or_accountant(user):
            return qs.filter(user=user)

        route_id = self.request.query_params.get("route_id")
        user_id = self.request.query_params.get("user_id")
        sub_status = self.request.query_params.get("status")
        search = self.request.query_params.get("search")
        if route_id:
            qs = qs.filter(route_id=route_id)
        if user_id:
            qs = qs.filter(user_id=user_id)
        if sub_status:
            qs = qs.filter(status=sub_status)
        if search:
            from django.db.models import Q
            s = search.strip()
            qs = qs.filter(
                Q(user__username__icontains=s) |
                Q(user__first_name__icontains=s) |
                Q(user__last_name__icontains=s) |
                Q(boarding_stop__icontains=s) |
                Q(user__student_profile__student_id__icontains=s) |
                Q(user__teaching_staff_profile__employee_id__icontains=s) |
                Q(user__non_teaching_staff_profile__employee_id__icontains=s)
            )
        return qs

    def create(self, request, *args, **kwargs):
        if not is_transport_or_accountant(request.user):
            return Response(
                {"error": "Only accountants or transport managers can assign bus subscriptions."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().create(request, *args, **kwargs)


class BusSubscriptionDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = BusSubscriptionSerializer
    permission_classes = BUS_ADMIN_PERMS

    def get_queryset(self):
        return BusSubscription.objects.select_related(
            "user", "route", "created_by",
            "user__student_profile", "user__teaching_staff_profile", "user__non_teaching_staff_profile"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Bus Fee Payments (Handled inside Bus app, synced with Fees ledger)
# ─────────────────────────────────────────────────────────────────────────────

class BusSubscriptionPayView(APIView):
    """
    POST /api/bus/subscriptions/<id>/pay/
    Collects bus subscription fee directly against a BusSubscription.
    Automatically finds or creates a 'Bus Fee' invoice and records the FeePayment receipt.
    Payload:
      {
        "amount_paid": "14000.00",   (optional: defaults to remaining balance)
        "payment_method": "upi",     (cash | upi | card | net_banking | online)
        "transaction_reference": "UPI-BUS-12345",
        "remarks": "Bus fee for Wardha Road"
      }
    """
    permission_classes = BUS_ADMIN_PERMS

    def post(self, request, pk):
        from django.db import transaction
        from campusflow_app.models.finance import get_locked_financial_year_for_date
        from fees.models import FeeCategory, StudentFeeInvoice, StudentFeeInvoiceItem, FeePayment

        locked_fy = get_locked_financial_year_for_date(timezone.now().date())
        if locked_fy:
            return Response(
                {"error": f"Financial year {locked_fy.label} is locked."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            subscription = BusSubscription.objects.select_related("user", "route").get(pk=pk)
        except BusSubscription.DoesNotExist:
            return Response({"error": "Bus subscription not found."}, status=status.HTTP_404_NOT_FOUND)

        method = (request.data.get("payment_method") or request.data.get("payment_mode") or "cash").strip().lower()
        valid_methods = [c[0] for c in FeePayment.METHOD_CHOICES]
        if method not in valid_methods:
            return Response(
                {"error": f"Invalid payment method. Must be one of: {', '.join(valid_methods)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # 1. Find existing unpaid/partial Bus Fee invoice for this user, or create one
            invoice = (
                StudentFeeInvoice.objects.select_for_update()
                .filter(student=subscription.user, items__category__name__icontains="Bus")
                .exclude(status=StudentFeeInvoice.STATUS_PAID)
                .order_by("created_at")
                .first()
            )

            if not invoice:
                total_payable = Decimal(str(subscription.final_amount or 0))
                if total_payable <= 0:
                    raw_amt = request.data.get("amount_paid")
                    if not raw_amt or Decimal(str(raw_amt)) <= 0:
                        return Response(
                            {"error": "Subscription has 0 payable amount. Pass a positive amount_paid."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    total_payable = Decimal(str(raw_amt))

                bus_category = FeeCategory.objects.filter(name__icontains="Bus").first()
                if not bus_category:
                    bus_category = FeeCategory.objects.create(
                        name="Bus Fee",
                        description="College bus transport subscription fee",
                    )

                invoice = StudentFeeInvoice.objects.create(
                    student=subscription.user,
                    due_date=subscription.valid_until or timezone.localdate(),
                    total_amount=total_payable,
                    discount_amount=Decimal("0.00"),
                    paid_amount=Decimal("0.00"),
                    status=StudentFeeInvoice.STATUS_UNPAID,
                )
                StudentFeeInvoiceItem.objects.create(
                    invoice=invoice,
                    category=bus_category,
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

            remarks = request.data.get("remarks") or f"Bus fee for {subscription.route.name} ({subscription.boarding_stop or 'Route Pass'})"
            payment = FeePayment.objects.create(
                invoice=invoice,
                amount_paid=amount_paid,
                payment_method=method,
                transaction_reference=request.data.get("transaction_reference", ""),
                remarks=remarks,
                collected_by=request.user,
            )

        sub_data = BusSubscriptionSerializer(subscription).data
        return Response({
            "message": "Bus fee payment recorded successfully.",
            "receipt_number": payment.receipt_number,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "amount_paid": str(amount_paid),
            "payment_method": method,
            "allocated_fee": sub_data["allocated_fee"],
            "paid_fee": sub_data["paid_fee"],
            "balance_fee": sub_data["balance_fee"],
            "payment_status": sub_data["payment_status"],
            "last_payment_date": sub_data["last_payment_date"],
        }, status=status.HTTP_201_CREATED)


class BusPaymentListView(APIView):
    """
    GET /api/bus/payments/?user_id=&method=
    Lists all bus fee payment receipts. Students/faculty see only their own; admins/accountants see all.
    """
    permission_classes = BUS_PERMS

    def get(self, request):
        from fees.models import FeePayment

        qs = (
            FeePayment.objects.filter(invoice__items__category__name__icontains="Bus")
            .select_related("invoice__student", "collected_by")
            .distinct()
            .order_by("-payment_date")
        )

        if not is_transport_or_accountant(request.user):
            qs = qs.filter(invoice__student=request.user)
        else:
            user_id = request.query_params.get("user_id")
            if user_id:
                qs = qs.filter(invoice__student_id=user_id)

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


# ─────────────────────────────────────────────────────────────────────────────
# Bus Boarding QR Scan (Student)
# ─────────────────────────────────────────────────────────────────────────────

class BusBoardingScanView(APIView):
    permission_classes = BUS_PERMS

    def post(self, request):
        qr_token = request.data.get("qr_token")
        device_id = request.data.get("device_id")

        if not qr_token:
            return Response(
                {"error": "qr_token is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            route = BusRoute.objects.get(qr_token=qr_token, is_active=True)
        except BusRoute.DoesNotExist:
            return Response(
                {"error": "Invalid or inactive QR code. Please contact admin."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        subscription = BusSubscription.objects.filter(
            user=request.user, route=route
        ).first()

        if not subscription:
            return Response(
                {
                    "error": "Access Denied. You are not subscribed to this bus route.",
                    "route": route.name,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if not subscription.is_valid:
            return Response(
                {
                    "error": f"Your bus subscription for '{route.name}' is {subscription.status}. "
                             f"Please contact admin to renew.",
                    "status": subscription.status,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        today = timezone.localdate()
        already_boarded = BusAttendance.objects.filter(
            user=request.user,
            route=route,
            scanned_at__date=today,
        ).exists()

        if already_boarded:
            return Response(
                {
                    "message": "You have already boarded this bus today.",
                    "route": route.name,
                    "already_boarded": True,
                },
                status=status.HTTP_200_OK,
            )

        BusAttendance.objects.create(
            user=request.user,
            route=route,
            device_id=device_id or "",
        )

        return Response(
            {
                "message": f"Welcome aboard! Boarding confirmed for '{route.name}'.",
                "route": route.name,
                "boarded_at": timezone.now().isoformat(),
                "student_name": request.user.get_full_name() or request.user.username,
            },
            status=status.HTTP_201_CREATED,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Conductor scans a STUDENT's ID card (board / alight)
# ─────────────────────────────────────────────────────────────────────────────

class BusConductorScanStudentView(APIView):
    permission_classes = BUS_PERMS

    def post(self, request):
        from campusflow_app.models import StudentProfile

        trip_id = request.data.get("trip_id")
        raw_code = request.data.get("student_qr_token") or ""
        direction = request.data.get("direction")
        stop_name = request.data.get("stop_name", "")
        authorized_pickup_confirmed = bool(request.data.get("authorized_pickup_confirmed"))

        if direction not in (BusScanEvent.DIRECTION_BOARD, BusScanEvent.DIRECTION_ALIGHT):
            return Response({"error": "direction must be 'board' or 'alight'."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            trip = BusTrip.objects.select_related("route").get(pk=trip_id)
        except (BusTrip.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Trip not found."}, status=status.HTTP_404_NOT_FOUND)

        if trip.ended_at is not None:
            return Response({"error": "This trip has already ended."}, status=status.HTTP_400_BAD_REQUEST)

        route = trip.route
        is_conductor_or_driver = route is not None and request.user.id in (route.driver_id, route.conductor_id)
        if not is_conductor_or_driver and not is_transport_manager(request.user):
            return Response({"error": "You are not the assigned driver/conductor for this trip."}, status=status.HTTP_403_FORBIDDEN)

        def record(status_value, student=None):
            return BusScanEvent.objects.create(
                trip=trip,
                route=route,
                student=student,
                scanned_by=request.user,
                direction=direction,
                status=status_value,
                stop_name=stop_name,
                raw_code=raw_code,
            )

        import uuid as uuid_lib
        try:
            token = uuid_lib.UUID(str(raw_code))
            profile = StudentProfile.objects.select_related("user").get(qr_token=token)
        except (StudentProfile.DoesNotExist, ValueError, TypeError):
            record(BusScanEvent.STATUS_UNREADABLE)
            return Response(
                {"status": BusScanEvent.STATUS_UNREADABLE, "message": "Could not read this ID card. Try manual entry."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        student_user = profile.user

        subscription = BusSubscription.objects.filter(user=student_user, route=route).first() if route else None
        other_route_sub = (
            BusSubscription.objects.filter(user=student_user).exclude(route=route).first()
            if not subscription else None
        )

        if not subscription:
            if other_route_sub:
                record(BusScanEvent.STATUS_WRONG_ROUTE, student=student_user)
                return Response(
                    {
                        "status": BusScanEvent.STATUS_WRONG_ROUTE,
                        "message": f"{student_user.get_full_name() or student_user.username} is subscribed to a different route: {other_route_sub.route.name}.",
                        "student_name": student_user.get_full_name() or student_user.username,
                        "subscribed_route": other_route_sub.route.name,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            record(BusScanEvent.STATUS_NOT_SUBSCRIBED, student=student_user)
            return Response(
                {"status": BusScanEvent.STATUS_NOT_SUBSCRIBED, "message": "This student is not subscribed to any bus route."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not subscription.is_valid:
            record(BusScanEvent.STATUS_NOT_SUBSCRIBED, student=student_user)
            return Response(
                {"status": BusScanEvent.STATUS_NOT_SUBSCRIBED, "message": f"Subscription is {subscription.status}.", "sub_status": subscription.status},
                status=status.HTTP_403_FORBIDDEN,
            )

        already = BusScanEvent.objects.filter(
            trip=trip, student=student_user, direction=direction,
            status__in=[BusScanEvent.STATUS_BOARDED, BusScanEvent.STATUS_ALIGHTED],
        ).exists()
        if already:
            record(BusScanEvent.STATUS_ALREADY_SCANNED, student=student_user)
            return Response(
                {"status": BusScanEvent.STATUS_ALREADY_SCANNED, "message": "Already scanned for this trip.", "student_name": student_user.get_full_name() or student_user.username},
                status=status.HTTP_200_OK,
            )

        if direction == BusScanEvent.DIRECTION_ALIGHT and not authorized_pickup_confirmed:
            record(BusScanEvent.STATUS_NO_AUTHORIZED_PICKUP, student=student_user)
            return Response(
                {
                    "status": BusScanEvent.STATUS_NO_AUTHORIZED_PICKUP,
                    "message": f"No authorised pickup at stop. {student_user.get_full_name() or student_user.username} stays on the bus.",
                    "student_name": student_user.get_full_name() or student_user.username,
                },
                status=status.HTTP_200_OK,
            )

        final_status = BusScanEvent.STATUS_BOARDED if direction == BusScanEvent.DIRECTION_BOARD else BusScanEvent.STATUS_ALIGHTED
        record(final_status, student=student_user)

        class_label = " · ".join(filter(None, [profile.current_semester_year, profile.section_division]))
        notify_guardians_of_student(
            profile,
            title=f"{student_user.get_full_name() or student_user.username} {'boarded' if final_status == BusScanEvent.STATUS_BOARDED else 'alighted'} the bus",
            body=f"{stop_name} · {timezone.now().strftime('%I:%M %p')} · Route {route.name if route else ''}",
            category=f"bus_{'boarding' if final_status == BusScanEvent.STATUS_BOARDED else 'alighting'}",
            data={"trip_id": trip.id, "student_id": profile.id, "stop_name": stop_name},
        )

        return Response(
            {
                "status": final_status,
                "message": f"{'Boarded' if final_status == BusScanEvent.STATUS_BOARDED else 'Alighted'} · {timezone.now().strftime('%I:%M %p')}",
                "student_name": student_user.get_full_name() or student_user.username,
                "class_label": class_label,
                "stop_name": stop_name,
            },
            status=status.HTTP_201_CREATED,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Bus Attendance Log (Admin)
# ─────────────────────────────────────────────────────────────────────────────

class BusAttendanceListView(generics.ListAPIView):
    serializer_class = BusAttendanceSerializer
    permission_classes = BUS_ADMIN_PERMS

    def get_queryset(self):
        qs = BusAttendance.objects.select_related("user", "route").order_by("-scanned_at")
        route_id = self.request.query_params.get("route_id")
        date_str = self.request.query_params.get("date")
        user_id = self.request.query_params.get("user_id")

        if route_id:
            qs = qs.filter(route_id=route_id)
        if user_id:
            qs = qs.filter(user_id=user_id)
        if date_str:
            from datetime import datetime
            try:
                date = datetime.strptime(date_str, "%Y-%m-%d").date()
                qs = qs.filter(scanned_at__date=date)
            except ValueError:
                pass

        limit = min(int(self.request.query_params.get('limit', 200)), 1000)
        return qs[:limit]


# ─────────────────────────────────────────────────────────────────────────────
# Live & Trail
# ─────────────────────────────────────────────────────────────────────────────

class BusLiveLocationsView(generics.ListAPIView):
    serializer_class = BusLiveLocationSerializer
    permission_classes = BUS_PERMS

    def get_queryset(self):
        return BusLocation.objects.none()

    def list(self, request, *args, **kwargs):
        from django.db.models import Q

        routes = BusRoute.objects.filter(is_active=True).select_related("driver")

        if not is_transport_manager(request.user):
            today = timezone.localdate()
            subscribed_route_ids = BusSubscription.objects.filter(
                user=request.user,
                status=BusSubscription.STATUS_ACTIVE,
                valid_from__lte=today,
            ).filter(
                Q(valid_until__isnull=True) | Q(valid_until__gte=today)
            ).values_list("route_id", flat=True)
            routes = routes.filter(id__in=subscribed_route_ids)

        cutoff = timezone.now() - timedelta(hours=12)

        buses = []
        for r in routes:
            loc = BusLocation.objects.filter(route=r, updated_at__gte=cutoff).first()
            if loc:
                serializer = self.get_serializer(loc)
                buses.append({**serializer.data, "is_live": True})
            else:
                first_stop = r.stops[0] if r.stops else {"name": "Terminus", "lat": 21.1458, "lng": 79.0882}
                try:
                    lat = float(first_stop.get("lat", 21.1458))
                    lng = float(first_stop.get("lng", 79.0882))
                except (ValueError, TypeError):
                    lat, lng = 21.1458, 79.0882

                buses.append({
                    "driver_id": str(r.driver.id) if r.driver else "none",
                    "driver_name": r.driver.get_full_name() or r.driver.username if r.driver else "Unassigned",
                    "lat": lat,
                    "lng": lng,
                    "trail": [[lat, lng]],
                    "distance_km": 0.0,
                    "route": {
                        "id": r.id,
                        "name": r.name,
                        "stops": r.stops
                    },
                    "last_seen": timezone.now().isoformat(),
                    "is_live": False,
                })
        return Response(buses)


# ─────────────────────────────────────────────────────────────────────────────
# Route Views
# ─────────────────────────────────────────────────────────────────────────────

class BusRouteListCreateView(generics.ListCreateAPIView):
    serializer_class = BusRouteSerializer
    permission_classes = BUS_ADMIN_PERMS

    def get_queryset(self):
        return BusRoute.objects.select_related("driver", "conductor").order_by("-created_at")


class BusRouteDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = BusRouteSerializer
    permission_classes = BUS_ADMIN_PERMS

    def get_queryset(self):
        return BusRoute.objects.select_related("driver", "conductor")


class BusTrailView(generics.ListAPIView):
    permission_classes = BUS_PERMS

    def get(self, request, driver_id, *args, **kwargs):
        from django.contrib.auth import get_user_model
        User = get_user_model()

        if str(request.user.id) != str(driver_id) and not is_transport_manager(request.user):
            return Response({"error": "You are not authorized to view this driver's trail."}, status=status.HTTP_403_FORBIDDEN)

        try:
            driver = User.objects.get(id=driver_id)
        except User.DoesNotExist:
            return Response({"error": "Driver not found."}, status=status.HTTP_404_NOT_FOUND)

        date_str = request.query_params.get("date")
        if date_str:
            from datetime import datetime
            try:
                date = datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                return Response({"error": "Invalid date format. Use YYYY-MM-DD."}, status=400)
            trails = BusTrail.objects.filter(user=driver, timestamp__date=date).order_by("timestamp")
        else:
            loc = BusLocation.objects.filter(user=driver).first()
            active_route = loc.route if loc else None
            if active_route:
                trails = BusTrail.objects.filter(user=driver, route=active_route).order_by("timestamp")
            else:
                cutoff = timezone.now() - timedelta(hours=12)
                trails = BusTrail.objects.filter(user=driver, timestamp__gte=cutoff).order_by("timestamp")

        coords = [[t.lat, t.lng] for t in trails]

        return Response({
            "driver_id": driver_id,
            "driver_name": driver.get_full_name() or driver.username,
            "point_count": len(coords),
            "trail": coords,
        })


class BusDriverDashboardView(APIView):
    permission_classes = BUS_PERMS

    def get(self, request):
        from django.db.models import Q

        driver = request.user
        route = BusRoute.objects.filter(
            Q(driver=driver) | Q(conductor=driver), is_active=True
        ).first()

        if not route:
            return Response(
                {"error": "No active route assigned to your driver/conductor account."},
                status=status.HTTP_404_NOT_FOUND
            )

        active_subs = BusSubscription.objects.filter(route=route, status=BusSubscription.STATUS_ACTIVE).select_related("user")
        expected_user_ids = active_subs.values_list("user_id", flat=True)

        today = timezone.localdate()
        boarded_attendance = BusAttendance.objects.filter(route=route, scanned_at__date=today)
        boarded_user_ids = set(boarded_attendance.values_list("user_id", flat=True))

        expected_total = len(expected_user_ids)
        boarded_total = len(boarded_user_ids)
        absent_total = max(0, expected_total - boarded_total)

        fee_serializer = BusSubscriptionSerializer()
        passengers = []
        for sub in active_subs:
            role = get_user_group(sub.user) or "Unknown"
            entry = {
                "user_id": sub.user.id,
                "name": sub.user.get_full_name() or sub.user.username,
                "role": role,
                "boarding_stop": sub.boarding_stop,
                "boarded_today": sub.user_id in boarded_user_ids,
            }
            if role.lower() == "student":
                metrics = fee_serializer._get_bus_fee_metrics(sub)
                entry["balance_fee"] = metrics["balance"]
                entry["fee_status"] = "pending" if metrics["balance"] > 0 else "paid"
            else:
                entry["balance_fee"] = None
                entry["fee_status"] = "payroll_deduction"
            passengers.append(entry)

        total_pending_bus_dues = round(
            sum(p["balance_fee"] for p in passengers if p["fee_status"] == "pending"), 2
        )

        stops_breakdown = []
        stops_list = route.stops if isinstance(route.stops, list) else []

        for stop in stops_list:
            stop_name = stop.get("name", "")
            lat = stop.get("lat")
            lng = stop.get("lng")

            stop_subs = active_subs.filter(boarding_stop=stop_name)
            stop_expected = stop_subs.count()

            stop_boarded = boarded_attendance.filter(user_id__in=stop_subs.values_list("user_id", flat=True)).count()
            stop_absent = max(0, stop_expected - stop_boarded)

            stops_breakdown.append({
                "name": stop_name,
                "lat": lat,
                "lng": lng,
                "expected": stop_expected,
                "boarded": stop_boarded,
                "absent": stop_absent
            })

        return Response({
            "route_id": route.id,
            "route_name": route.name,
            "qr_token": str(route.qr_token),
            "expected_total": expected_total,
            "boarded_total": boarded_total,
            "absent_total": absent_total,
            "stops": stops_breakdown,
            "passengers": passengers,
            "total_pending_bus_dues": total_pending_bus_dues,
        })


class BusSummaryStatsView(APIView):
    permission_classes = BUS_PERMS

    def get(self, request):
        total_routes = BusRoute.objects.filter(is_active=True).count()
        active_subs = BusSubscription.objects.filter(status=BusSubscription.STATUS_ACTIVE)
        total_subscribers = active_subs.count()

        student_subscribers = active_subs.filter(user__groups__name='student').distinct().count()
        employee_subscribers = max(0, total_subscribers - student_subscribers)

        total_drivers = BusRoute.objects.filter(is_active=True, driver__isnull=False).values("driver").distinct().count()

        cutoff = timezone.now() - timedelta(hours=12)
        active_buses_live = BusLocation.objects.filter(updated_at__gte=cutoff).count()

        return Response({
            "total_routes": total_routes,
            "total_subscribers": total_subscribers,
            "student_subscribers": student_subscribers,
            "employee_subscribers": employee_subscribers,
            "total_drivers": total_drivers,
            "active_buses_live": active_buses_live
        })


# ─────────────────────────────────────────────────────────────────────────────
# Driver Trip Logging & Stats
# ─────────────────────────────────────────────────────────────────────────────

class BusTripStartView(APIView):
    permission_classes = BUS_PERMS

    def post(self, request):
        from django.db.models import Q

        BusTrip.objects.filter(driver=request.user, ended_at__isnull=True).update(ended_at=timezone.now())

        route = BusRoute.objects.filter(
            Q(driver=request.user) | Q(conductor=request.user), is_active=True
        ).first()
        trip = BusTrip.objects.create(driver=request.user, route=route)
        return Response(
            {"trip_id": trip.id, "started_at": trip.started_at.isoformat()},
            status=status.HTTP_201_CREATED,
        )


class BusTripEndView(APIView):
    permission_classes = BUS_PERMS

    def post(self, request):
        trip = BusTrip.objects.filter(driver=request.user, ended_at__isnull=True).order_by("-started_at").first()
        if not trip:
            return Response({"error": "No active trip to end."}, status=status.HTTP_400_BAD_REQUEST)

        trail_qs = BusTrail.objects.filter(user=request.user, timestamp__gte=trip.started_at).order_by("timestamp")
        if trip.route:
            trail_qs = trail_qs.filter(route=trip.route)
        coords = [[t.lat, t.lng] for t in trail_qs]

        import math

        def haversine(la1, ln1, la2, ln2):
            la1, ln1, la2, ln2 = map(math.radians, [la1, ln1, la2, ln2])
            a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((ln2 - ln1) / 2) ** 2
            return 2 * math.asin(math.sqrt(a)) * 6_371_000

        distance_km = 0.0
        if len(coords) >= 2:
            total_m = sum(
                haversine(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
                for i in range(len(coords) - 1)
            )
            distance_km = round(total_m / 1000.0, 2)

        trip.ended_at = timezone.now()
        trip.distance_km = distance_km

        from campusflow_app.models import StudentProfile

        expected_count = boarded_count = missing_count = 0
        if trip.route:
            expected_subs = BusSubscription.objects.filter(
                route=trip.route, status=BusSubscription.STATUS_ACTIVE
            ).select_related("user")
            expected_user_ids = set(expected_subs.values_list("user_id", flat=True))
            boarded_user_ids = set(
                BusScanEvent.objects.filter(
                    trip=trip, direction=BusScanEvent.DIRECTION_BOARD, status=BusScanEvent.STATUS_BOARDED
                ).values_list("student_id", flat=True)
            )
            missing_user_ids = expected_user_ids - boarded_user_ids

            expected_count = len(expected_user_ids)
            boarded_count = len(boarded_user_ids)
            missing_count = len(missing_user_ids)

            if missing_user_ids:
                missing_profiles = StudentProfile.objects.filter(user_id__in=missing_user_ids).select_related("user")
                for profile in missing_profiles:
                    BusScanEvent.objects.create(
                        trip=trip,
                        route=trip.route,
                        student=profile.user,
                        scanned_by=None,
                        direction=BusScanEvent.DIRECTION_BOARD,
                        status=BusScanEvent.STATUS_MISSING,
                    )
                    notify_guardians_of_student(
                        profile,
                        title=f"{profile.user.get_full_name() or profile.user.username} did not board the bus",
                        body=f"Route {trip.route.name} · trip ended {trip.ended_at.strftime('%I:%M %p')}",
                        category="bus_missing",
                        data={"trip_id": trip.id, "student_id": profile.id},
                    )

        trip.expected_count = expected_count
        trip.boarded_count = boarded_count
        trip.missing_count = missing_count
        trip.save(update_fields=["ended_at", "distance_km", "expected_count", "boarded_count", "missing_count"])

        return Response({
            "trip_id": trip.id,
            "ended_at": trip.ended_at.isoformat(),
            "distance_km": trip.distance_km,
            "expected_count": trip.expected_count,
            "boarded_count": trip.boarded_count,
            "missing_count": trip.missing_count,
        })


class BusDriverTripStatsView(APIView):
    permission_classes = BUS_PERMS

    def get(self, request):
        from django.db.models import Count, Sum

        now = timezone.now()
        week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        completed = BusTrip.objects.filter(driver=request.user, ended_at__isnull=False)
        week_agg = completed.filter(started_at__gte=week_start).aggregate(count=Count("id"), distance=Sum("distance_km"))
        month_agg = completed.filter(started_at__gte=month_start).aggregate(count=Count("id"), distance=Sum("distance_km"))

        return Response({
            "trips_this_week": week_agg["count"] or 0,
            "distance_this_week_km": round(week_agg["distance"] or 0.0, 2),
            "trips_this_month": month_agg["count"] or 0,
            "distance_this_month_km": round(month_agg["distance"] or 0.0, 2),
        })


class BusTripSummaryView(APIView):
    permission_classes = BUS_PERMS

    def get(self, request, pk):
        try:
            trip = BusTrip.objects.select_related("route", "driver").get(pk=pk)
        except BusTrip.DoesNotExist:
            return Response({"error": "Trip not found."}, status=status.HTTP_404_NOT_FOUND)

        is_conductor_or_driver = trip.route is not None and request.user.id in (trip.route.driver_id, trip.route.conductor_id)
        if not is_conductor_or_driver and not is_transport_manager(request.user):
            return Response({"error": "You are not authorized to view this trip."}, status=status.HTTP_403_FORBIDDEN)

        missing_events = BusScanEvent.objects.filter(
            trip=trip, status=BusScanEvent.STATUS_MISSING
        ).select_related("student")

        missing_students = []
        for event in missing_events:
            sub = BusSubscription.objects.filter(user=event.student, route=trip.route).first()
            profile = getattr(event.student, "student_profile", None)
            class_label = " · ".join(filter(None, [
                getattr(profile, "current_semester_year", None),
                getattr(profile, "section_division", None),
            ])) if profile else ""
            missing_students.append({
                "student_id": event.student_id,
                "name": event.student.get_full_name() or event.student.username,
                "class_label": class_label,
                "stop_name": sub.boarding_stop if sub else "",
            })

        return Response({
            "trip_id": trip.id,
            "route_name": trip.route.name if trip.route else None,
            "trip_type": trip.trip_type,
            "started_at": trip.started_at.isoformat(),
            "ended_at": trip.ended_at.isoformat() if trip.ended_at else None,
            "expected_count": trip.expected_count,
            "boarded_count": trip.boarded_count,
            "missing_count": trip.missing_count,
            "missing_students": missing_students,
        })
