"""
Syllabus Coverage Tracking
==========================
Per-CourseOffering checklist of which SyllabusTopics have actually been
taught, plus a naive term-elapsed-time pace comparison. Deliberately not an
approval workflow (unlike ResultCorrectionRequest) — a faculty member
updating their own checklist doesn't need HOD sign-off; the HOD role here
is an observer of the department-wide picture, not an approver of each row.

This is Phase 1 only: coverage tracking. No single/blended faculty score,
no cross-signal aggregation with StudentRiskScore/CO-PO attainment, no AI
narrative — those are explicitly deferred (see Docs/ plan discussion).
"""

from datetime import date

from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CourseOffering, SyllabusCoverageEntry, SyllabusTopic
from ..permissions import IsFacultyOrAbove, IsHMOrAbove, RequiresModule, is_college_admin, is_hm_or_above


def _compute_offering_pace(offering):
    """
    Shared by the checklist view's summary header and the HOD list view's
    per-row pace figure — same _compute_*(subject) convention as
    views/progress.py, so this stays reusable from a future Celery task
    without duplicating the aggregation logic.
    """
    topics_total = SyllabusTopic.objects.filter(course_id=offering.course_id).count()
    entries = SyllabusCoverageEntry.objects.filter(offering=offering)
    topics_covered = entries.filter(status=SyllabusCoverageEntry.STATUS_COVERED).count()
    topics_in_progress = entries.filter(status=SyllabusCoverageEntry.STATUS_IN_PROGRESS).count()

    coverage_pct = round((topics_covered / topics_total) * 100, 1) if topics_total else 0.0

    term = getattr(offering, "term", None)
    if term and term.start_date and term.end_date:
        total_days = (term.end_date - term.start_date).days
        elapsed_days = (date.today() - term.start_date).days
        if total_days > 0:
            expected_pct = round(max(0.0, min(1.0, elapsed_days / total_days)) * 100, 1)
        else:
            expected_pct = 0.0
    else:
        expected_pct = 0.0

    # +-10 point tolerance band — a deliberate Phase 1 simplification (naive
    # linear pace against term-elapsed time; real syllabi aren't uniformly
    # paced, e.g. labs/projects cluster at term-end).
    diff = coverage_pct - expected_pct
    if diff >= 10:
        pace_status = "Ahead"
    elif diff <= -10:
        pace_status = "Behind"
    else:
        pace_status = "On Track"

    return {
        "topics_total": topics_total,
        "topics_covered": topics_covered,
        "topics_in_progress": topics_in_progress,
        "coverage_pct": coverage_pct,
        "total_topics": topics_total,
        "completed_topics": topics_covered,
        "coverage_percentage": coverage_pct,
        "expected_pct": expected_pct,
        "pace_status": pace_status,
    }


def _serialize_offering(offering, include_pace=True):
    course = getattr(offering, "course", None)
    semester_val = None
    if course and course.semester_number is not None:
        semester_val = f"Semester {course.semester_number}"
    elif offering.term_id:
        semester_val = str(offering.term)

    data = {
        "id": offering.id,
        "offering_id": offering.id,
        "course_id": offering.course_id,
        "course_code": course.course_code if course else "",
        "course_name": course.course_name if course else "",
        "semester": semester_val,
        "term_id": offering.term_id,
        "term_name": str(offering.term) if offering.term_id else None,
        "batch_name": offering.batch.name if offering.batch_id else None,
        "section_name": offering.section.name if offering.section_id else None,
        "faculty_name": (
            offering.faculty.get_full_name() or offering.faculty.username
        ) if offering.faculty_id else None,
    }
    if include_pace:
        data.update(_compute_offering_pace(offering))
    return data


class MyOfferingsForCoverageView(APIView):
    """
    GET /api/syllabus-coverage/my-offerings/
    The requesting faculty member's own active course offerings for the
    current term, each with a coverage-pace summary — the offering picker
    a faculty member uses to open a checklist. Not a general CourseOffering
    listing endpoint; deliberately self-scoped only.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("syllabus-tracker")]

    def get(self, request):
        offerings = list(
            CourseOffering.objects
            .filter(faculty=request.user, is_active=True, term__is_current=True)
            .select_related("course", "term", "batch", "section", "faculty")
            .order_by("course__course_code")
        )
        if not offerings:
            offerings = list(
                CourseOffering.objects
                .filter(faculty=request.user, is_active=True)
                .select_related("course", "term", "batch", "section", "faculty")
                .order_by("course__course_code")
            )
        serialized = [_serialize_offering(o) for o in offerings]
        return Response({"offerings": serialized, "results": serialized}, status=status.HTTP_200_OK)


class OfferingCoverageChecklistView(APIView):
    """
    GET  /api/syllabus-coverage/offerings/<offering_id>/
    POST /api/syllabus-coverage/offerings/<offering_id>/
    Payload (POST): {topic_id, status, covered_on?, remarks?}

    GET returns every SyllabusTopic on the offering's course, left-joined
    with any existing coverage entry (a topic with none yet reads as
    not_started) — the checklist auto-derives from SyllabusTopic, no
    separate provisioning step. POST upserts one (offering, topic) row.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("syllabus-tracker")]

    def _get_offering_or_403(self, request, offering_id):
        try:
            offering = CourseOffering.objects.select_related("course", "term", "batch", "section", "faculty").get(pk=offering_id)
        except CourseOffering.DoesNotExist:
            return None, Response({"error": "Course offering not found."}, status=status.HTTP_404_NOT_FOUND)

        if offering.faculty_id != request.user.id and not is_hm_or_above(request.user):
            return None, Response(
                {"error": "You can only view or update coverage for your own course offerings."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return offering, None

    def get(self, request, offering_id):
        offering, error = self._get_offering_or_403(request, offering_id)
        if error:
            return error

        entries_by_topic = {
            e.topic_id: e for e in SyllabusCoverageEntry.objects.filter(offering=offering)
        }
        topics = SyllabusTopic.objects.filter(course_id=offering.course_id).order_by("order", "name")

        rows = []
        for topic in topics:
            entry = entries_by_topic.get(topic.id)
            rows.append({
                "topic_id": topic.id,
                "topic_name": topic.name,
                "topic_order": topic.order,
                "status": entry.status if entry else SyllabusCoverageEntry.STATUS_NOT_STARTED,
                "covered_on": entry.covered_on.isoformat() if entry and entry.covered_on else None,
                "remarks": entry.remarks if entry else "",
                "updated_at": entry.updated_at.isoformat() if entry else None,
            })

        return Response({
            "offering": _serialize_offering(offering, include_pace=False),
            "pace": _compute_offering_pace(offering),
            "topics": rows,
        }, status=status.HTTP_200_OK)

    def post(self, request, offering_id):
        offering, error = self._get_offering_or_403(request, offering_id)
        if error:
            return error

        topic_id = request.data.get("topic_id")
        new_status = request.data.get("status")
        covered_on = request.data.get("covered_on")
        remarks = request.data.get("remarks", "")

        if not topic_id or not new_status:
            return Response({"error": "topic_id and status are required."}, status=status.HTTP_400_BAD_REQUEST)
        if new_status not in dict(SyllabusCoverageEntry.STATUS_CHOICES):
            return Response({"error": "Invalid status."}, status=status.HTTP_400_BAD_REQUEST)

        parsed_covered_on = None
        if covered_on:
            parsed_covered_on = parse_date(covered_on)
            if parsed_covered_on is None:
                return Response({"error": "covered_on must be a valid date (YYYY-MM-DD)."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            topic = SyllabusTopic.objects.get(pk=topic_id, course_id=offering.course_id)
        except SyllabusTopic.DoesNotExist:
            return Response({"error": "This topic does not belong to the offering's course."}, status=status.HTTP_400_BAD_REQUEST)

        entry, _created = SyllabusCoverageEntry.objects.update_or_create(
            offering=offering, topic=topic,
            defaults={
                "status": new_status,
                "covered_on": parsed_covered_on,
                "remarks": remarks,
                "updated_by": request.user,
            },
        )

        return Response({
            "topic_id": topic.id,
            "status": entry.status,
            "covered_on": entry.covered_on.isoformat() if entry.covered_on else None,
            "remarks": entry.remarks,
            "pace": _compute_offering_pace(offering),
        }, status=status.HTTP_200_OK)


class HODOfferingCoverageListView(APIView):
    """
    GET /api/syllabus-coverage/department-offerings/?term_id=
    Active course offerings in the HOD's own department this term (all
    departments for College/SaaS Admin), each with a coverage-pace summary
    — the department-wide dashboard. Defaults to the current term if
    term_id isn't given.
    """
    permission_classes = [IsAuthenticated, IsHMOrAbove, RequiresModule("syllabus-tracker")]

    def get(self, request):
        qs = (
            CourseOffering.objects
            .filter(is_active=True)
            .select_related("course", "term", "batch", "section", "faculty")
        )

        if not is_college_admin(request.user):
            departments = getattr(request.user, "departments_led", None)
            dept_ids = list(departments.values_list("id", flat=True)) if departments is not None else []
            qs = qs.filter(course__department_id__in=dept_ids)

        term_id = request.query_params.get("term_id")
        if term_id:
            qs = qs.filter(term_id=term_id)
        else:
            qs = qs.filter(term__is_current=True)

        offerings = qs.order_by("course__course_code")
        return Response({"offerings": [_serialize_offering(o) for o in offerings]}, status=status.HTTP_200_OK)


def _resolve_offering_for_course(user, course_id, offering_id=None):
    """Resolve the active CourseOffering for a course_id (preferring current term and faculty's own)."""
    if offering_id:
        return CourseOffering.objects.select_related("course", "term", "batch", "section").filter(
            pk=offering_id, course_id=course_id
        ).first()

    qs = CourseOffering.objects.select_related("course", "term", "batch", "section").filter(
        course_id=course_id, is_active=True
    )
    offering = qs.filter(faculty=user, term__is_current=True).first()
    if offering:
        return offering
    offering = qs.filter(faculty=user).first()
    if offering:
        return offering
    return qs.filter(term__is_current=True).first() or qs.first()


class SyllabusTrackerTopicsView(APIView):
    """
    GET /api/syllabus-tracker/?course_id=<id>&offering_id=<optional>
    Returns syllabus topics for a course along with completion status for the
    faculty's active offering.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("syllabus-tracker")]

    def get(self, request):
        course_id = request.query_params.get("course_id")
        offering_id = request.query_params.get("offering_id")
        if not course_id:
            return Response({"error": "course_id query parameter is required."}, status=status.HTTP_400_BAD_REQUEST)

        offering = _resolve_offering_for_course(request.user, course_id, offering_id=offering_id)
        entries_by_topic = (
            {e.topic_id: e for e in SyllabusCoverageEntry.objects.filter(offering=offering)}
            if offering else {}
        )

        topics = SyllabusTopic.objects.filter(course_id=course_id).order_by("order", "name")
        results = []
        for topic in topics:
            entry = entries_by_topic.get(topic.id)
            topic_status = entry.status if entry else SyllabusCoverageEntry.STATUS_NOT_STARTED
            is_completed = topic_status == SyllabusCoverageEntry.STATUS_COVERED
            completion_date = entry.covered_on.isoformat() if entry and entry.covered_on else None
            results.append({
                "id": topic.id,
                "topic_id": topic.id,
                "name": topic.name,
                "topic_name": topic.name,
                "order": topic.order,
                "is_completed": is_completed,
                "status": topic_status,
                "completion_date": completion_date,
                "covered_on": completion_date,
                "remarks": entry.remarks if entry else "",
            })

        return Response({
            "course_id": int(course_id) if str(course_id).isdigit() else course_id,
            "offering_id": offering.id if offering else None,
            "topics": results,
            "results": results,
        }, status=status.HTTP_200_OK)


class SyllabusTrackerUpdateView(APIView):
    """
    POST /api/syllabus-tracker/update/
    Payload: { topic_id, is_completed, completion_date?, offering_id?, remarks? }
    Updates completion status for a syllabus topic on the faculty's offering.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("syllabus-tracker")]

    def post(self, request):
        topic_id = request.data.get("topic_id")
        is_completed = request.data.get("is_completed")
        completion_date = request.data.get("completion_date") or request.data.get("covered_on")
        offering_id = request.data.get("offering_id")
        remarks = request.data.get("remarks", "")

        if not topic_id:
            return Response({"error": "topic_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            topic = SyllabusTopic.objects.get(pk=topic_id)
        except SyllabusTopic.DoesNotExist:
            return Response({"error": "Syllabus topic not found."}, status=status.HTTP_404_NOT_FOUND)

        offering = _resolve_offering_for_course(request.user, topic.course_id, offering_id=offering_id)
        if not offering:
            return Response(
                {"error": "No active course offering found for this topic's course."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if offering.faculty_id != request.user.id and not is_hm_or_above(request.user):
            return Response(
                {"error": "You can only update coverage for your own course offerings."},
                status=status.HTTP_403_FORBIDDEN,
            )

        explicit_status = request.data.get("status")
        if explicit_status and explicit_status in dict(SyllabusCoverageEntry.STATUS_CHOICES):
            new_status = explicit_status
        elif is_completed in (True, "true", "True", 1, "1"):
            new_status = SyllabusCoverageEntry.STATUS_COVERED
        else:
            new_status = SyllabusCoverageEntry.STATUS_NOT_STARTED

        parsed_date = None
        if completion_date:
            parsed_date = parse_date(str(completion_date))
            if parsed_date is None:
                return Response(
                    {"error": "completion_date must be a valid date (YYYY-MM-DD)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif new_status == SyllabusCoverageEntry.STATUS_COVERED:
            parsed_date = date.today()

        entry, _created = SyllabusCoverageEntry.objects.update_or_create(
            offering=offering,
            topic=topic,
            defaults={
                "status": new_status,
                "covered_on": parsed_date,
                "remarks": remarks,
                "updated_by": request.user,
            },
        )

        return Response({
            "topic_id": topic.id,
            "offering_id": offering.id,
            "is_completed": entry.status == SyllabusCoverageEntry.STATUS_COVERED,
            "status": entry.status,
            "completion_date": entry.covered_on.isoformat() if entry.covered_on else None,
            "pace": _compute_offering_pace(offering),
        }, status=status.HTTP_200_OK)
