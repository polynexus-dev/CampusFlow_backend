from rest_framework import viewsets
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated

from ..demo_guard import IsNotDemoTenant
from ..models.scholarship import StateScholarshipScheme, StudentScholarshipRecord
from ..serializers import StateScholarshipSchemeSerializer, StudentScholarshipRecordSerializer
from ..permissions import RequiresModule, get_user_group


class IsScholarshipManagerOrStudentReadOnly(BasePermission):
    """Students can view (GET) their own scholarship tracking; only staff can write."""
    message = "Students have read-only access to scholarship records."

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return not (hasattr(request.user, "student_profile") or get_user_group(request.user) == "student")


# No hardcoded admin check: gated purely by the 'scholarship' module (see
# permissions.NON_TEACHING_STAFF_ROLES), so a dedicated Scholarship Officer
# can maintain the scheme catalog and reconcile student records without
# being a College Admin.
SCHOLARSHIP_PERMS = [IsAuthenticated, IsNotDemoTenant, RequiresModule("scholarship"), IsScholarshipManagerOrStudentReadOnly]


class StateScholarshipSchemeViewSet(viewsets.ModelViewSet):
    """Catalog of state/central scholarship schemes the college's students draw on."""
    queryset = StateScholarshipScheme.objects.all()
    serializer_class = StateScholarshipSchemeSerializer
    permission_classes = SCHOLARSHIP_PERMS


class StudentScholarshipRecordViewSet(viewsets.ModelViewSet):
    """
    Reconciliation of state scholarships: sanctioned vs. disbursed vs. actually
    applied as a fee waiver, replacing the free-text
    StudentProfile.scholarship_fee_concession_details field with something
    the Fees module and a CA can actually total up.
    """
    queryset = StudentScholarshipRecord.objects.select_related("student", "scheme", "financial_year", "recorded_by").all()
    serializer_class = StudentScholarshipRecordSerializer
    permission_classes = SCHOLARSHIP_PERMS

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if hasattr(user, "student_profile") or get_user_group(user) == "student":
            qs = qs.filter(student=user)
        else:
            student = self.request.query_params.get("student")
            if student:
                qs = qs.filter(student_id=student)
        financial_year = self.request.query_params.get("financial_year")
        scheme = self.request.query_params.get("scheme")
        if financial_year:
            qs = qs.filter(financial_year_id=financial_year)
        if scheme:
            qs = qs.filter(scheme_id=scheme)
        return qs

    def perform_create(self, serializer):
        serializer.save(recorded_by=self.request.user)
