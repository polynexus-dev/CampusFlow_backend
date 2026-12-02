from decimal import Decimal
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import generics, status, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from campusflow_app.models.academics import Batch, Program
from campusflow_app.models.profile import StudentProfile
from campusflow_app.permissions import (
    IsNotStudent,
    IsSaaSOrCollegeAdmin,
    RequiresModule,
    get_user_group,
    is_college_admin,
    is_saas_admin,
)
from campusflow_app.services.academic_roster import resolve_student_roster

from .models import (
    FeeCategory,
    FeePayment,
    FeeStructure,
    StudentFeeInvoice,
    StudentFeeInvoiceItem,
)
from .serializers import (
    FeeCategorySerializer,
    FeePaymentSerializer,
    FeeStructureSerializer,
    StudentFeeInvoiceSerializer,
)

User = get_user_model()

FEES_PERMS = [IsAuthenticated, RequiresModule("fees")]
FEES_ADMIN_PERMS = [IsAuthenticated, IsSaaSOrCollegeAdmin, RequiresModule("fees")]


class CanCollectFees(BasePermission):
    """Recording a payment is the Fee Counter's job (plus College Admins)."""
    message = "Only the Fee Counter or a College Admin can record fee payments."

    def has_permission(self, request, view):
        return can_collect_fees(request.user)


def can_collect_fees(user):
    return is_saas_admin(user) or is_college_admin(user) or get_user_group(user) == 'Fee Counter'


def can_oversee_fees(user):
    """Collectors plus the Accounts Officer (read-only oversight)."""
    return can_collect_fees(user) or get_user_group(user) == 'Accounts Officer'


class CanOverseeFees(BasePermission):
    message = "Only the Fee Counter, Accounts Officer or a College Admin can do this."

    def has_permission(self, request, view):
        return can_oversee_fees(request.user)


class OptionalPagePagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 200

    def paginate_queryset(self, queryset, request, view=None):
        if "page" not in request.query_params:
            return None
        return super().paginate_queryset(queryset, request, view)


def _search_terms(qs, query, student_path, extra_fields):
    for word in (query or "").split():
        match = Q()
        for field in ("first_name", "last_name", "username", "student_profile__student_id"):
            match |= Q(**{f"{student_path}__{field}__icontains": word})
        for field in extra_fields:
            match |= Q(**{f"{field}__icontains": word})
        qs = qs.filter(match)
    return qs


def _date_range(qs, params, field):
    from django.utils.dateparse import parse_date
    start = parse_date(params.get("date_from") or "")
    end = parse_date(params.get("date_to") or "")
    if start:
        qs = qs.filter(**{f"{field}__gte": start})
    if end:
        qs = qs.filter(**{f"{field}__lte": end})
    return qs


class FeeCategoryViewSet(viewsets.ModelViewSet):
    queryset = FeeCategory.objects.all().order_by("name")
    serializer_class = FeeCategorySerializer
    permission_classes = FEES_PERMS

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            return [IsAuthenticated(), IsSaaSOrCollegeAdmin(), RequiresModule("fees")()]
        return super().get_permissions()


class FeeStructureViewSet(viewsets.ModelViewSet):
    queryset = FeeStructure.objects.all().prefetch_related("items__category", "department").order_by("-created_at")
    serializer_class = FeeStructureSerializer
    permission_classes = FEES_ADMIN_PERMS


class StudentFeeInvoiceViewSet(viewsets.ModelViewSet):
    serializer_class = StudentFeeInvoiceSerializer
    permission_classes = FEES_PERMS
    pagination_class = OptionalPagePagination

    def get_queryset(self):
        user = self.request.user
        params = self.request.query_params
        qs = StudentFeeInvoice.objects.select_related("student", "student__student_profile", "fee_structure").prefetch_related("items__category").order_by("-created_at")

        if user.groups.filter(name="student").exists():
            qs = qs.filter(student=user)
        else:
            student_id = params.get("student_id")
            if student_id:
                qs = qs.filter(student_id=student_id)

        status_filter = params.get("status")
        if status_filter == "outstanding":
            qs = qs.filter(status__in=[StudentFeeInvoice.STATUS_UNPAID, StudentFeeInvoice.STATUS_PARTIALLY_PAID])
        elif status_filter:
            qs = qs.filter(status=status_filter)

        qs = _search_terms(qs, params.get("q"), "student", ["invoice_number"])
        return _date_range(qs, params, "due_date")

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            return [IsAuthenticated(), IsSaaSOrCollegeAdmin(), RequiresModule("fees")()]
        return super().get_permissions()


class BulkGenerateInvoicesView(APIView):
    permission_classes = FEES_ADMIN_PERMS

    @transaction.atomic
    def post(self, request):
        structure_id = request.data.get("fee_structure_id")
        due_date = request.data.get("due_date")

        if not structure_id or not due_date:
            return Response(
                {"error": "fee_structure_id and due_date are required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            structure = FeeStructure.objects.prefetch_related("items").get(id=structure_id)
        except FeeStructure.DoesNotExist:
            return Response({"error": "Fee structure not found."}, status=status.HTTP_404_NOT_FOUND)

        dept_id = request.data.get("department_id")
        program_id = request.data.get("program_id")
        batch_id = request.data.get("batch_id")
        semester_number = request.data.get("semester_number")
        section_id = request.data.get("section_id")
        legacy_program = request.data.get("program_enrolled_in")
        legacy_batch = request.data.get("batch_academic_year")
        legacy_semester = request.data.get("current_semester_year")

        any_fk_filter_given = bool(program_id or batch_id or semester_number or section_id)

        if program_id and not legacy_program:
            program_obj = Program.objects.filter(pk=program_id).first()
            if program_obj:
                legacy_program = program_obj.short_name or program_obj.code
        if batch_id and not legacy_batch:
            batch_obj = Batch.objects.filter(pk=batch_id).first()
            if batch_obj:
                legacy_batch = batch_obj.name
        if semester_number and not legacy_semester:
            legacy_semester = f"Semester {semester_number}"

        roster_qs, diagnostics = resolve_student_roster(
            department_id=dept_id,
            program_id=program_id, legacy_program=legacy_program,
            batch_id=batch_id, legacy_batch=legacy_batch,
            semester_number=semester_number, legacy_semester=legacy_semester,
            section_id=section_id,
        )

        # Filter by caste_category and admission_type (from request or FeeStructure template)
        caste_category = request.data.get("caste_category") or structure.caste_category
        admission_type = request.data.get("admission_type") or structure.admission_type
        if caste_category:
            roster_qs = roster_qs.filter(caste_category__iexact=str(caste_category).strip())
        if admission_type:
            roster_qs = roster_qs.filter(admission_type__iexact=str(admission_type).strip())

        if not roster_qs.exists():
            return Response(
                {"message": "No students found matching the specified criteria."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if any_fk_filter_given and diagnostics["unresolved_by_fk"] > 0 and not request.data.get("force"):
            return Response(
                {
                    "error": (
                        f"{diagnostics['unresolved_by_fk']} of {diagnostics['matched']} matched "
                        "students have not been individually backfilled onto the selected "
                        "Program/Batch/Semester yet — they still only match via their legacy "
                        "academic fields. Resend with force=true to generate for all matched "
                        "students anyway; nobody is excluded either way, this only confirms you "
                        "are aware some of them still need backfilling."
                    ),
                    "matched": diagnostics["matched"],
                    "unresolved_students_in_scope": diagnostics["unresolved_by_fk"],
                },
                status=status.HTTP_409_CONFLICT,
            )

        generated = 0
        skipped = 0
        total_amount = sum((item.amount for item in structure.items.all()), Decimal("0.00"))
        structure_discount = sum(
            (Decimal(str(d.get("amount", d.get("amt", d.get("amunt", 0))) or 0)) for d in (structure.discount or []) if isinstance(d, dict)),
            Decimal("0.00"),
        )
        discount_amount = min(structure_discount, total_amount)
        initial_status = (
            StudentFeeInvoice.STATUS_PAID
            if total_amount > 0 and discount_amount >= total_amount
            else StudentFeeInvoice.STATUS_UNPAID
        )

        for profile in roster_qs.select_related("user"):
            if StudentFeeInvoice.objects.filter(student=profile.user, fee_structure=structure).exists():
                skipped += 1
                continue

            try:
                with transaction.atomic():
                    invoice = StudentFeeInvoice.objects.create(
                        student=profile.user,
                        fee_structure=structure,
                        due_date=due_date,
                        total_amount=total_amount,
                        discount_amount=discount_amount,
                        discount=structure.discount or [],
                        paid_amount=0,
                        status=initial_status,
                        caste_category=profile.caste_category or structure.caste_category,
                        admission_type=profile.admission_type or structure.admission_type,
                    )
            except IntegrityError:
                skipped += 1
                continue

            for item in structure.items.all():
                StudentFeeInvoiceItem.objects.create(
                    invoice=invoice,
                    category=item.category,
                    amount=item.amount
                )
            generated += 1

        return Response({
            "message": f"Invoice generation completed. Generated: {generated}, Skipped: {skipped}.",
            "generated": generated,
            "skipped": skipped
        }, status=status.HTTP_201_CREATED)


class RecordFeePaymentView(APIView):
    permission_classes = [IsAuthenticated, CanCollectFees, RequiresModule("fees")]

    @transaction.atomic
    def post(self, request, invoice_id):
        try:
            invoice = StudentFeeInvoice.objects.get(id=invoice_id)
        except StudentFeeInvoice.DoesNotExist:
            return Response({"error": "Invoice not found."}, status=status.HTTP_404_NOT_FOUND)

        amount_paid = Decimal(str(request.data.get("amount_paid", 0)))
        method = (request.data.get("payment_method") or request.data.get("payment_mode") or "").strip().lower()

        if amount_paid <= 0:
            return Response({"error": "amount_paid must be greater than zero."}, status=status.HTTP_400_BAD_REQUEST)

        from campusflow_app.models.finance import get_locked_financial_year_for_date
        locked_fy = get_locked_financial_year_for_date(timezone.now().date())
        if locked_fy:
            return Response(
                {"error": f"Financial year {locked_fy.label} is locked. New fee payments cannot be recorded against a closed year."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid_methods = [c[0] for c in FeePayment.METHOD_CHOICES]
        if method not in valid_methods:
            return Response({"error": f"Invalid payment method. Must be one of: {', '.join(valid_methods)}"}, status=status.HTTP_400_BAD_REQUEST)

        remaining = invoice.remaining_balance
        if amount_paid > remaining:
            return Response(
                {"error": f"Payment amount (₹{amount_paid}) exceeds the remaining due balance of ₹{remaining}."},
                status=status.HTTP_400_BAD_REQUEST
            )

        payment = FeePayment.objects.create(
            invoice=invoice,
            amount_paid=amount_paid,
            payment_method=method,
            transaction_reference=request.data.get("transaction_reference", ""),
            remarks=request.data.get("remarks", ""),
            collected_by=request.user
        )

        return Response({
            "message": "Payment recorded successfully.",
            "receipt_number": payment.receipt_number,
            "paid_amount": str(invoice.paid_amount),
            "status": invoice.status,
            "remaining_balance": str(invoice.remaining_balance)
        }, status=status.HTTP_201_CREATED)


class FeePaymentListView(generics.ListAPIView):
    serializer_class = FeePaymentSerializer
    permission_classes = FEES_PERMS
    pagination_class = OptionalPagePagination

    def get_queryset(self):
        user = self.request.user
        params = self.request.query_params
        qs = FeePayment.objects.select_related("invoice__student", "invoice__fee_structure").order_by("-payment_date")

        if user.groups.filter(name="student").exists():
            qs = qs.filter(invoice__student=user)
        else:
            invoice_id = params.get("invoice_id")
            if invoice_id:
                qs = qs.filter(invoice_id=invoice_id)

        method = params.get("method")
        if method:
            qs = qs.filter(payment_method=method)

        qs = _search_terms(
            qs, params.get("q"), "invoice__student",
            ["receipt_number", "invoice__invoice_number", "transaction_reference"],
        )
        return _date_range(qs, params, "payment_date__date")


class FeeDashboardView(APIView):
    permission_classes = [IsAuthenticated, IsNotStudent, RequiresModule("fees")]

    def get(self, request):
        invoices = StudentFeeInvoice.objects.all()

        total_billed = invoices.aggregate(total=Sum('total_amount'))['total'] or Decimal(0)
        total_discount = invoices.aggregate(total=Sum('discount_amount'))['total'] or Decimal(0)
        total_collected = invoices.aggregate(total=Sum('paid_amount'))['total'] or Decimal(0)

        total_expected = total_billed - total_discount
        total_due = max(Decimal(0), total_expected - total_collected)

        category_expected = StudentFeeInvoiceItem.objects.values('category__name').annotate(
            expected=Sum('amount')
        ).order_by('-expected')

        stats = {
            "total_expected": str(total_expected),
            "total_collected": str(total_collected),
            "total_due": str(total_due),
            "total_discount": str(total_discount),
            "category_breakdown": [
                {
                    "category": item['category__name'],
                    "expected": str(item['expected'])
                } for item in category_expected
            ]
        }

        return Response(stats, status=status.HTTP_200_OK)


COUNTER_DUE_CATEGORIES = ("Library Fine", "Clearance Dues", "Certificate Fee", "Miscellaneous")


class FeeStudentLookupView(APIView):
    permission_classes = [IsAuthenticated, CanOverseeFees, RequiresModule("fees")]

    def get(self, request):
        q = (request.query_params.get("search") or "").strip()
        qs = StudentProfile.objects.select_related("user", "department").order_by("student_id")
        if q:
            qs = qs.filter(
                Q(student_id__icontains=q) | Q(user__username__icontains=q)
                | Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
            )
        return Response([
            {"user_id": sp.user_id, "student_id": sp.student_id, "name": sp.user.get_full_name(),
             "department": sp.department.name if sp.department_id else None}
            for sp in qs[:25]
        ])


class StudentDuesView(APIView):
    permission_classes = [IsAuthenticated, CanOverseeFees, RequiresModule("fees")]

    def get(self, request, user_id):
        from campusflow_app.models.clearance import ClearanceItem
        from campusflow_app.models.library import BookIssue

        student = StudentProfile.objects.select_related("user").filter(user_id=user_id).first()
        if not student:
            return Response({"error": "Student not found."}, status=status.HTTP_404_NOT_FOUND)
        invoices = StudentFeeInvoice.objects.filter(student_id=user_id).exclude(status=StudentFeeInvoice.STATUS_PAID)
        fines = BookIssue.objects.filter(student=student, fine_amount__gt=0).select_related("book_copy__book")
        clearance = ClearanceItem.objects.filter(
            request__student=student, desk__linked_module="fees", status=ClearanceItem.STATUS_PENDING,
        ).select_related("desk", "request")
        return Response({
            "student": {"user_id": student.user_id, "student_id": student.student_id, "name": student.user.get_full_name()},
            "unpaid_invoices": [
                {"id": inv.id, "invoice_number": inv.invoice_number, "due_date": inv.due_date,
                 "total_amount": str(inv.total_amount), "paid_amount": str(inv.paid_amount),
                 "remaining_balance": str(inv.remaining_balance), "status": inv.status}
                for inv in invoices
            ],
            "library_fines": [
                {"book_issue_id": bi.id, "book": bi.book_copy.book.title, "barcode": bi.book_copy.barcode,
                 "fine_amount": str(bi.fine_amount), "status": bi.status}
                for bi in fines
            ],
            "pending_fee_clearance": [
                {"item_id": it.id, "desk": it.desk.name, "cycle": it.request.cycle_type,
                 "reference": it.reference_snapshot}
                for it in clearance
            ],
        })


class CollectDuesView(APIView):
    permission_classes = [IsAuthenticated, CanCollectFees, RequiresModule("fees")]

    @transaction.atomic
    def post(self, request):
        from campusflow_app.models.finance import get_locked_financial_year_for_date
        from campusflow_app.models.library import BookIssue

        locked_fy = get_locked_financial_year_for_date(timezone.now().date())
        if locked_fy:
            return Response({"error": f"Financial year {locked_fy.label} is locked."}, status=status.HTTP_400_BAD_REQUEST)

        student = StudentProfile.objects.select_related("user").filter(user_id=request.data.get("student_user_id")).first()
        if not student:
            return Response({"error": "Student not found."}, status=status.HTTP_404_NOT_FOUND)

        category_name = (request.data.get("category") or "").strip()
        if category_name not in COUNTER_DUE_CATEGORIES:
            return Response({"error": f"category must be one of: {', '.join(COUNTER_DUE_CATEGORIES)}"},
                            status=status.HTTP_400_BAD_REQUEST)
        method = (request.data.get("payment_method") or "").strip().lower()
        if method not in [c[0] for c in FeePayment.METHOD_CHOICES]:
            return Response({"error": "Invalid payment method."}, status=status.HTTP_400_BAD_REQUEST)

        book_issue = None
        if request.data.get("book_issue_id"):
            book_issue = BookIssue.objects.select_for_update().filter(
                id=request.data["book_issue_id"], student=student, fine_amount__gt=0,
            ).select_related("book_copy").first()
            if not book_issue:
                return Response({"error": "No unpaid fine on that book issue for this student."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            amount = Decimal(str(request.data.get("amount") or (book_issue.fine_amount if book_issue else 0)))
        except Exception:
            return Response({"error": "amount must be a number."}, status=status.HTTP_400_BAD_REQUEST)
        if amount <= 0:
            return Response({"error": "amount must be greater than zero."}, status=status.HTTP_400_BAD_REQUEST)

        remarks = request.data.get("remarks", "")
        if book_issue:
            remarks = f"Library fine for copy {book_issue.book_copy.barcode} (Rs. {book_issue.fine_amount}). {remarks}".strip()

        category, _ = FeeCategory.objects.get_or_create(name=category_name, defaults={"description": "Collected at the fee counter"})
        invoice = StudentFeeInvoice.objects.create(student=student.user, due_date=timezone.now().date(), total_amount=amount)
        StudentFeeInvoiceItem.objects.create(invoice=invoice, category=category, amount=amount)
        payment = FeePayment.objects.create(
            invoice=invoice, amount_paid=amount, payment_method=method,
            transaction_reference=request.data.get("transaction_reference", ""), remarks=remarks,
            collected_by=request.user,
        )
        if book_issue:
            book_issue.fine_amount = 0
            book_issue.save(update_fields=["fine_amount"])

        return Response({
            "message": f"{category_name} of Rs. {amount} collected.",
            "receipt_number": payment.receipt_number,
            "invoice_number": invoice.invoice_number,
        }, status=status.HTTP_201_CREATED)


class FeeCounterListView(APIView):
    permission_classes = [IsAuthenticated, CanOverseeFees, RequiresModule("fees")]

    def get(self, request):
        if get_user_group(request.user) == 'Fee Counter':
            return Response({"detail": "Only the Accounts Officer or a College Admin can view all counters."},
                            status=status.HTTP_403_FORBIDDEN)
        today = timezone.localdate()
        counters = User.objects.filter(groups__name='Fee Counter').select_related('non_teaching_staff_profile').order_by('username')
        rows = []
        for u in counters:
            payments = FeePayment.objects.filter(collected_by=u)
            todays = payments.filter(payment_date__date=today)
            profile = getattr(u, 'non_teaching_staff_profile', None)
            rows.append({
                "user_id": u.id, "username": u.username, "name": u.get_full_name(), "email": u.email,
                "employee_id": getattr(profile, 'employee_id', None), "is_active": u.is_active,
                "receipts": payments.count(),
                "collected_total": str(payments.aggregate(t=Sum('amount_paid'))['t'] or 0),
                "collected_today": str(todays.aggregate(t=Sum('amount_paid'))['t'] or 0),
            })
        return Response(rows)
