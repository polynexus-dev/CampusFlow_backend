from decimal import Decimal, InvalidOperation

from django.db.models import Count
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from ..models.assignment import Assignment
from ..models.department import Department
from ..models.course import Course
from ..models.outcomes import CourseOutcome
from ..permissions import IsFacultyOrAbove, RequiresModule, get_user_group, is_college_admin
from ..utils.tenant_utils import ensure_tenant_schema
from ..utils.file_validation import validate_attachment
from ..services.notifications import notify_guardians_of_course_roster

ASSIGNMENT_PERMS = [IsAuthenticated, RequiresModule("assignments")]


def _parse_obe_fields(data, course):
    """Validate the optional OBE fields (course_outcome_id, max_marks).

    Returns (fields_dict, error). Only keys present in `data` appear in
    fields_dict, so a PUT that omits them leaves the stored values alone.
    The CO must belong to the assignment's course, otherwise its marks
    would land in another course's attainment."""
    fields = {}
    if 'course_outcome_id' in data:
        co_id = data.get('course_outcome_id')
        if co_id in (None, '', 'null'):
            fields['course_outcome'] = None
        else:
            co = CourseOutcome.objects.filter(id=co_id, course=course).first()
            if co is None:
                return None, "course_outcome_id must be a course outcome of this assignment's course."
            fields['course_outcome'] = co
    if 'max_marks' in data:
        raw = data.get('max_marks')
        if raw in (None, '', 'null'):
            fields['max_marks'] = None
        else:
            try:
                value = Decimal(str(raw))
            except InvalidOperation:
                return None, "max_marks must be a number."
            if value <= 0:
                return None, "max_marks must be greater than zero."
            fields['max_marks'] = value
    return fields, None


def _obe_payload(a):
    return {
        "course_outcome_id": a.course_outcome_id,
        "course_outcome_code": a.course_outcome.code if a.course_outcome_id else None,
        "max_marks": str(a.max_marks) if a.max_marks is not None else None,
    }


class AssignmentListCreateView(APIView):
    """
    GET: List assignments. Filtered automatically for students by their department.
    POST: Create a new assignment (Faculty/HOD/Admin only, supports file attachments).
    """
    permission_classes = ASSIGNMENT_PERMS
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        ensure_tenant_schema(request)
        user = request.user
        user_group = get_user_group(user)
        qs = Assignment.objects.all().select_related('department', 'course', 'created_by', 'course_outcome')

        # Filters
        dept_id = request.query_params.get('department_id')
        course_id = request.query_params.get('course_id')

        if dept_id:
            qs = qs.filter(department_id=dept_id)
        if course_id:
            qs = qs.filter(course_id=course_id)

        # Students can only see assignments in their department
        if user_group == 'student':
            profile = getattr(user, 'student_profile', None)
            if profile and profile.department:
                qs = qs.filter(department=profile.department)
            else:
                qs = qs.none()
        # Faculty see the assignments they posted; HODs/Admins keep the full list
        elif user_group == 'Faculty':
            qs = qs.filter(created_by=user)

        is_staff_view = user_group != 'student'
        if is_staff_view:
            qs = qs.annotate(submission_count=Count('submissions'))

        data = []
        for a in qs:
            item = {
                "id": a.id,
                "title": a.title,
                "description": a.description,
                "department_id": a.department_id,
                "department_name": a.department.name,
                "course_id": a.course_id,
                "course_code": a.course.course_code,
                "course_name": a.course.course_name,
                "due_date": a.due_date.isoformat(),
                "attachment": request.build_absolute_uri(a.attachment.url) if a.attachment else None,
                "created_by": a.created_by.get_full_name() or a.created_by.username,
                "created_at": a.created_at.isoformat(),
                **_obe_payload(a),
            }
            if is_staff_view:
                item["submission_count"] = a.submission_count
            data.append(item)
        return Response(data, status=status.HTTP_200_OK)

    def post(self, request):
        if not IsFacultyOrAbove().has_permission(request, self):
            return Response({"error": "Only Faculty or Admins can post assignments."}, status=status.HTTP_403_FORBIDDEN)

        title = request.data.get('title', '').strip()
        description = request.data.get('description', '').strip()
        due_date_raw = request.data.get('due_date')
        dept_id = request.data.get('department_id')
        course_id = request.data.get('course_id')
        attachment = request.FILES.get('attachment')
        notify_parents = str(request.data.get('notify_parents', False)).lower() in ('true', '1')

        if not title or not description or not due_date_raw or not dept_id or not course_id:
            return Response({"error": "title, description, due_date, department_id, and course_id are required."}, status=status.HTTP_400_BAD_REQUEST)

        # This view is multipart/form-only (parser_classes below), so
        # due_date always arrives as a raw string — DateTimeField does not
        # parse it until the DB round-trip on save(), leaving the in-memory
        # value a plain string in the meantime. assignment.due_date.strftime()
        # a few lines down would otherwise crash on every notify_parents=True
        # request (AttributeError: 'str' object has no attribute 'strftime').
        due_date = parse_datetime(due_date_raw)
        if due_date is None:
            return Response({"error": "due_date must be a valid ISO-8601 datetime."},
                            status=status.HTTP_400_BAD_REQUEST)

        attachment_error = validate_attachment(attachment)
        if attachment_error:
            return Response({"error": attachment_error}, status=status.HTTP_400_BAD_REQUEST)

        try:
            dept = Department.objects.get(id=dept_id)
            course = Course.objects.get(id=course_id)
        except (Department.DoesNotExist, Course.DoesNotExist) as e:
            return Response({"error": "Invalid department or course selection."}, status=status.HTTP_400_BAD_REQUEST)

        obe_fields, obe_error = _parse_obe_fields(request.data, course)
        if obe_error:
            return Response({"error": obe_error}, status=status.HTTP_400_BAD_REQUEST)

        assignment = Assignment.objects.create(
            title=title,
            description=description,
            department=dept,
            course=course,
            due_date=due_date,
            attachment=attachment,
            notify_parents=notify_parents,
            created_by=request.user,
            **obe_fields,
        )

        if notify_parents:
            notify_guardians_of_course_roster(
                course.id, dept.id,
                title=f"New homework: {title}",
                body=f"{course.course_name} · due {assignment.due_date.strftime('%Y-%m-%d %H:%M')}",
                category="homework",
                data={"assignment_id": assignment.id},
            )

        return Response({
            "message": "Assignment created successfully.",
            "id": assignment.id
        }, status=status.HTTP_201_CREATED)


class AssignmentDetailView(APIView):
    """
    GET: Retrieve single assignment details.
    PUT/DELETE: Update or delete assignment (Owner or Admin only).
    """
    permission_classes = ASSIGNMENT_PERMS
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request, pk):
        try:
            a = Assignment.objects.select_related('department', 'course', 'created_by', 'course_outcome').get(id=pk)
        except Assignment.DoesNotExist:
            return Response({"error": "Assignment not found."}, status=status.HTTP_404_NOT_FOUND)

        return Response({
            "id": a.id,
            "title": a.title,
            "description": a.description,
            "department_id": a.department_id,
            "department_name": a.department.name,
            "course_id": a.course_id,
            "course_code": a.course.course_code,
            "course_name": a.course.course_name,
            "due_date": a.due_date.isoformat(),
            "attachment": request.build_absolute_uri(a.attachment.url) if a.attachment else None,
            "created_by_id": a.created_by_id,
            "created_by": a.created_by.get_full_name() or a.created_by.username,
            "created_at": a.created_at.isoformat(),
            **_obe_payload(a),
        }, status=status.HTTP_200_OK)

    def put(self, request, pk):
        try:
            a = Assignment.objects.get(id=pk)
        except Assignment.DoesNotExist:
            return Response({"error": "Assignment not found."}, status=status.HTTP_404_NOT_FOUND)

        # Permission check: Owner or Admin
        if a.created_by != request.user and not is_college_admin(request.user):
            return Response({"error": "You are not authorized to update this assignment."}, status=status.HTTP_403_FORBIDDEN)

        a.title = request.data.get('title', a.title)
        a.description = request.data.get('description', a.description)
        a.due_date = request.data.get('due_date', a.due_date)
        
        if 'department_id' in request.data:
            try:
                a.department = Department.objects.get(id=request.data['department_id'])
            except Department.DoesNotExist:
                pass
        
        if 'course_id' in request.data:
            try:
                a.course = Course.objects.get(id=request.data['course_id'])
            except Course.DoesNotExist:
                pass

        if 'attachment' in request.FILES:
            attachment_error = validate_attachment(request.FILES['attachment'])
            if attachment_error:
                return Response({"error": attachment_error}, status=status.HTTP_400_BAD_REQUEST)
            a.attachment = request.FILES['attachment']

        obe_fields, obe_error = _parse_obe_fields(request.data, a.course)
        if obe_error:
            return Response({"error": obe_error}, status=status.HTTP_400_BAD_REQUEST)
        for field, value in obe_fields.items():
            setattr(a, field, value)

        a.save()
        return Response({"message": "Assignment updated."}, status=status.HTTP_200_OK)

    def delete(self, request, pk):
        try:
            a = Assignment.objects.get(id=pk)
        except Assignment.DoesNotExist:
            return Response({"error": "Assignment not found."}, status=status.HTTP_404_NOT_FOUND)

        if a.created_by != request.user and not is_college_admin(request.user):
            return Response({"error": "You are not authorized to delete this assignment."}, status=status.HTTP_403_FORBIDDEN)

        a.delete()
        return Response({"message": "Assignment deleted."}, status=status.HTTP_200_OK)
