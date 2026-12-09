"""
Database-backed Curriculum & Syllabus CRUD APIs
==============================================
Provides full CRUD (GET, POST, PUT, PATCH, DELETE) directly against the tenant's
PostgreSQL tables (Program, Regulation, Course, SyllabusTopic, CourseOutcome,
ProgramOutcome), using `program_code` as the common filter/join key across all
5 views (Summary/Programs, Courses, Syllabus Units, Course Outcomes, Program Outcomes).
"""

from collections import defaultdict
import re

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils.dateparse import parse_date
from openpyxl import load_workbook
from rest_framework import status, viewsets
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    Course,
    CourseOffering,
    CourseOutcome,
    Department,
    POCOMapping,
    Program,
    ProgramOutcome,
    Regulation,
    SyllabusCoverageEntry,
    SyllabusTopic,
)
from .serializers import (
    COPOMappingSerializer,
    CourseOfferingCoverageSerializer,
    CourseOutcomeSerializer,
    CourseSerializer,
    MATRIX_PO_COLS,
    ProgramOutcomeSerializer,
    ProgramSummarySerializer,
    SyllabusUnitSerializer,
    compute_offering_pace,
)
from campusflow_app.permissions import (
    IsFacultyOrAbove,
    IsHMOrAbove,
    RequiresModule,
    is_college_admin,
    is_hm_or_above,
)


class IsCurriculumEditorOrReadOnly(BasePermission):
    """Any authenticated user with the `curriculum` module may read; Faculty/HOD/Admin may write."""

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return IsFacultyOrAbove().has_permission(request, view)


CURRICULUM_PERMS = [IsAuthenticated, RequiresModule("curriculum"), IsCurriculumEditorOrReadOnly]


def _resolve_program(data):
    prog_id = data.get("program") or data.get("program_id")
    if prog_id:
        return Program.objects.select_related("department").filter(pk=prog_id).first()
    prog_code = (data.get("program_code") or "").strip()
    if prog_code:
        return Program.objects.select_related("department").filter(code__iexact=prog_code).first()
    return None


def _resolve_course(data):
    course_id = data.get("course") or data.get("course_id")
    if course_id:
        return Course.objects.select_related("regulation__program", "department").filter(pk=course_id).first()
    course_code = (data.get("course_code") or "").strip()
    if not course_code:
        return None
    qs = Course.objects.select_related("regulation__program", "department").filter(course_code__iexact=course_code)
    prog_code = (data.get("program_code") or "").strip()
    if prog_code:
        qs = qs.filter(regulation__program__code__iexact=prog_code)
    reg_code = (data.get("regulation") or "").strip()
    if reg_code:
        qs = qs.filter(regulation__code__iexact=reg_code)
    return qs.first()


class CurriculumProgramViewSet(viewsets.ViewSet):
    """
    GET/POST   /api/curriculum/programs/   (and alias /api/curriculum/summary/)
    GET/PUT/PATCH/DELETE /api/curriculum/programs/<id>/
    """
    permission_classes = CURRICULUM_PERMS

    def _serialize(self, prog):
        return ProgramSummarySerializer(prog).data

    def list(self, request):
        qs = Program.objects.select_related("department").prefetch_related("regulations").order_by("code")
        params = request.query_params
        if params.get("program_code"):
            qs = qs.filter(code__iexact=params["program_code"].strip())
        if params.get("department"):
            dept = params["department"].strip()
            qs = qs.filter(Q(department_id=dept) if dept.isdigit() else Q(department__code__iexact=dept))
        if params.get("level"):
            qs = qs.filter(level__iexact=params["level"].strip())
        if params.get("q"):
            q = params["q"].strip()
            qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q) | Q(department__name__icontains=q))
        return Response([self._serialize(p) for p in qs], status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        prog = Program.objects.select_related("department").prefetch_related("regulations").filter(pk=pk).first()
        if not prog:
            return Response({"error": "Program not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._serialize(prog), status=status.HTTP_200_OK)

    def create(self, request):
        data = request.data
        code = (data.get("program_code") or data.get("code") or "").strip()
        name = (data.get("program_name") or data.get("name") or "").strip()
        dept_val = data.get("department") or data.get("department_id")
        if not code or not name or not dept_val:
            return Response({"error": "program_code, program_name, and department are required."}, status=status.HTTP_400_BAD_REQUEST)

        dept = (
            Department.objects.filter(pk=dept_val).first()
            if str(dept_val).isdigit()
            else Department.objects.filter(Q(code__iexact=str(dept_val)) | Q(name__iexact=str(dept_val))).first()
        )
        if not dept:
            return Response({"error": "Department not found."}, status=status.HTTP_404_NOT_FOUND)

        if Program.objects.filter(code__iexact=code).exists():
            return Response({"error": f"Program with code '{code}' already exists."}, status=status.HTTP_400_BAD_REQUEST)

        prog = Program.objects.create(
            code=code,
            name=name,
            short_name=(data.get("short_name") or name[:50]).strip(),
            level=(data.get("level") or "ug").lower(),
            department=dept,
            duration_years=data.get("duration_years", 4),
            total_terms=data.get("semesters") or data.get("total_terms") or 8,
            total_credits_required=data.get("total_credits_required"),
            is_active=data.get("is_active", True),
        )
        return Response(self._serialize(prog), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        prog = Program.objects.filter(pk=pk).first()
        if not prog:
            return Response({"error": "Program not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data
        if data.get("program_code") or data.get("code"):
            prog.code = (data.get("program_code") or data.get("code")).strip()
        if data.get("program_name") or data.get("name"):
            prog.name = (data.get("program_name") or data.get("name")).strip()
        if "short_name" in data:
            prog.short_name = data["short_name"]
        if "level" in data:
            prog.level = data["level"].lower()
        if "semesters" in data or "total_terms" in data:
            prog.total_terms = data.get("semesters", data.get("total_terms"))
        if "duration_years" in data:
            prog.duration_years = data["duration_years"]
        if "is_active" in data:
            prog.is_active = data["is_active"]
        prog.save()
        return Response(self._serialize(prog), status=status.HTTP_200_OK)

    def update(self, request, pk=None):
        return self.partial_update(request, pk=pk)

    def destroy(self, request, pk=None):
        prog = Program.objects.filter(pk=pk).first()
        if not prog:
            return Response({"error": "Program not found."}, status=status.HTTP_404_NOT_FOUND)
        prog.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurriculumCourseViewSet(viewsets.ViewSet):
    """
    GET/POST   /api/curriculum/courses/
    GET/PUT/PATCH/DELETE /api/curriculum/courses/<id>/
    """
    permission_classes = CURRICULUM_PERMS

    def _serialize(self, c):
        return CourseSerializer(c).data

    def list(self, request):
        qs = (
            Course.objects
            .select_related("department", "regulation", "regulation__program")
            .annotate(units_cnt=Count("syllabus_topics", distinct=True), cos_cnt=Count("course_outcomes", distinct=True))
            .order_by("regulation__program__code", "regulation__code", "semester_number", "course_code")
        )
        params = request.query_params
        if params.get("program_code"):
            qs = qs.filter(regulation__program__code__iexact=params["program_code"].strip())
        if params.get("regulation"):
            qs = qs.filter(regulation__code__iexact=params["regulation"].strip())
        if params.get("semester"):
            qs = qs.filter(semester_number=params["semester"])
        if params.get("course_code"):
            qs = qs.filter(course_code__iexact=params["course_code"].strip())
        if params.get("department"):
            dept = params["department"].strip()
            qs = qs.filter(Q(department_id=dept) if dept.isdigit() else Q(department__code__iexact=dept))
        if params.get("q"):
            q = params["q"].strip()
            qs = qs.filter(Q(course_code__icontains=q) | Q(course_name__icontains=q))
        return Response([self._serialize(c) for c in qs], status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        c = Course.objects.select_related("department", "regulation", "regulation__program").filter(pk=pk).first()
        if not c:
            return Response({"error": "Course not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._serialize(c), status=status.HTTP_200_OK)

    def create(self, request):
        data = request.data
        course_code = (data.get("course_code") or "").strip()
        course_name = (data.get("course_name") or "").strip()
        if not course_code or not course_name:
            return Response({"error": "course_code and course_name are required."}, status=status.HTTP_400_BAD_REQUEST)

        reg = None
        if data.get("regulation_id"):
            reg = Regulation.objects.select_related("program__department").filter(pk=data["regulation_id"]).first()
        else:
            prog = _resolve_program(data)
            if prog:
                reg_code = (data.get("regulation") or "SPPU-2024").strip()
                reg, _ = Regulation.objects.get_or_create(
                    program=prog,
                    code=reg_code,
                    defaults={"name": reg_code, "effective_from_year": 2024, "status": "active"},
                )
        if not reg:
            return Response({"error": "Valid program_code (or regulation_id) is required."}, status=status.HTTP_400_BAD_REQUEST)

        if Course.objects.filter(regulation=reg, course_code__iexact=course_code).exists():
            return Response({"error": f"Course '{course_code}' already exists in regulation '{reg.code}'."}, status=status.HTTP_400_BAD_REQUEST)

        ms = data.get("marking_scheme") or {}
        c = Course.objects.create(
            regulation=reg,
            department=reg.program.department,
            course_code=course_code,
            course_name=course_name,
            semester_number=data.get("semester") or data.get("semester_number") or 1,
            course_type=data.get("course_type") or "core",
            credits=data.get("credits", 3),
            lecture_hours=data.get("lecture_hours", 0),
            tutorial_hours=data.get("tutorial_hours", 0),
            practical_hours=data.get("practical_hours", 0),
            cce_marks=data.get("cce_marks", ms.get("cce_marks", 0)),
            end_sem_marks=data.get("end_sem_marks", ms.get("end_sem_marks", 0)),
            term_work_marks=data.get("term_work_marks", ms.get("term_work_marks", 0)),
            practical_marks=data.get("practical_marks", ms.get("practical_marks", 0)),
            oral_marks=data.get("oral_marks", ms.get("oral_marks", 0)),
            total_marks=data.get("total_marks", ms.get("total_marks", 0)),
            canonical_code=data.get("canonical_code") or course_code,
        )
        return Response(self._serialize(c), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        c = Course.objects.filter(pk=pk).first()
        if not c:
            return Response({"error": "Course not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data
        ms = data.get("marking_scheme") or {}
        for field in (
            "course_code", "course_name", "course_type", "credits",
            "lecture_hours", "tutorial_hours", "practical_hours",
            "cce_marks", "end_sem_marks", "term_work_marks",
            "practical_marks", "oral_marks", "total_marks",
        ):
            if field in data:
                setattr(c, field, data[field])
            elif field in ms:
                setattr(c, field, ms[field])
        if "semester" in data or "semester_number" in data:
            c.semester_number = data.get("semester", data.get("semester_number"))
        c.save()
        return Response(self._serialize(c), status=status.HTTP_200_OK)

    def update(self, request, pk=None):
        return self.partial_update(request, pk=pk)

    def destroy(self, request, pk=None):
        c = Course.objects.filter(pk=pk).first()
        if not c:
            return Response({"error": "Course not found."}, status=status.HTTP_404_NOT_FOUND)
        c.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurriculumUnitViewSet(viewsets.ViewSet):
    """
    GET/POST   /api/curriculum/units/
    GET/PUT/PATCH/DELETE /api/curriculum/units/<id>/
    """
    permission_classes = CURRICULUM_PERMS

    def _serialize(self, t):
        return SyllabusUnitSerializer(t).data

    def list(self, request):
        qs = (
            SyllabusTopic.objects
            .select_related("course", "course__regulation", "course__regulation__program", "course_outcome")
            .order_by("course__regulation__program__code", "course__regulation__code", "course__semester_number", "course__course_code", "order")
        )
        params = request.query_params
        if params.get("program_code"):
            qs = qs.filter(course__regulation__program__code__iexact=params["program_code"].strip())
        if params.get("regulation"):
            qs = qs.filter(course__regulation__code__iexact=params["regulation"].strip())
        if params.get("semester"):
            qs = qs.filter(course__semester_number=params["semester"])
        if params.get("course_code"):
            qs = qs.filter(course__course_code__iexact=params["course_code"].strip())
        if params.get("course"):
            qs = qs.filter(course_id=params["course"])
        if params.get("q"):
            q = params["q"].strip()
            qs = qs.filter(Q(name__icontains=q) | Q(description__icontains=q) | Q(course__course_code__icontains=q))
        return Response([self._serialize(t) for t in qs], status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        t = SyllabusTopic.objects.select_related("course__regulation__program", "course_outcome").filter(pk=pk).first()
        if not t:
            return Response({"error": "Syllabus unit not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._serialize(t), status=status.HTTP_200_OK)

    def create(self, request):
        data = request.data
        course = _resolve_course(data)
        if not course:
            return Response({"error": "Valid course (or program_code + course_code) is required."}, status=status.HTTP_400_BAD_REQUEST)
        title = (data.get("unit_title") or data.get("name") or "").strip()
        if not title:
            return Response({"error": "unit_title is required."}, status=status.HTTP_400_BAD_REQUEST)
        if SyllabusTopic.objects.filter(course=course, name=title).exists():
            return Response({"error": f"Unit '{title}' already exists for course '{course.course_code}'."}, status=status.HTTP_400_BAD_REQUEST)

        co_obj = None
        if data.get("course_outcome_id"):
            co_obj = CourseOutcome.objects.filter(pk=data["course_outcome_id"], course=course).first()
        elif data.get("mapped_co"):
            co_obj = CourseOutcome.objects.filter(course=course, code__iexact=str(data["mapped_co"]).strip()).first()

        t = SyllabusTopic.objects.create(
            course=course,
            name=title,
            order=data.get("unit_order", data.get("order", 1)),
            description=data.get("description", ""),
            course_outcome=co_obj,
        )
        return Response(self._serialize(t), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        t = SyllabusTopic.objects.select_related("course").filter(pk=pk).first()
        if not t:
            return Response({"error": "Syllabus unit not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data
        if data.get("unit_title") or data.get("name"):
            t.name = (data.get("unit_title") or data.get("name")).strip()
        if "unit_order" in data or "order" in data:
            t.order = data.get("unit_order", data.get("order"))
        if "description" in data:
            t.description = data["description"]
        if "course_outcome_id" in data:
            t.course_outcome_id = data["course_outcome_id"]
        elif "mapped_co" in data:
            co_obj = CourseOutcome.objects.filter(course=t.course, code__iexact=str(data["mapped_co"]).strip()).first() if data["mapped_co"] else None
            t.course_outcome = co_obj
        t.save()
        return Response(self._serialize(t), status=status.HTTP_200_OK)

    def update(self, request, pk=None):
        return self.partial_update(request, pk=pk)

    def destroy(self, request, pk=None):
        t = SyllabusTopic.objects.filter(pk=pk).first()
        if not t:
            return Response({"error": "Syllabus unit not found."}, status=status.HTTP_404_NOT_FOUND)
        t.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurriculumCourseOutcomeViewSet(viewsets.ViewSet):
    """
    GET/POST   /api/curriculum/course-outcomes/
    GET/PUT/PATCH/DELETE /api/curriculum/course-outcomes/<id>/
    """
    permission_classes = CURRICULUM_PERMS

    def _serialize(self, co):
        return CourseOutcomeSerializer(co).data

    def list(self, request):
        qs = (
            CourseOutcome.objects
            .select_related("course", "course__regulation", "course__regulation__program")
            .prefetch_related("po_mappings__program_outcome")
            .order_by("course__regulation__program__code", "course__regulation__code", "course__semester_number", "course__course_code", "order", "code")
        )
        params = request.query_params
        if params.get("program_code"):
            qs = qs.filter(course__regulation__program__code__iexact=params["program_code"].strip())
        if params.get("regulation"):
            qs = qs.filter(course__regulation__code__iexact=params["regulation"].strip())
        if params.get("semester"):
            qs = qs.filter(course__semester_number=params["semester"])
        if params.get("course_code"):
            qs = qs.filter(course__course_code__iexact=params["course_code"].strip())
        if params.get("course"):
            qs = qs.filter(course_id=params["course"])
        if params.get("q"):
            q = params["q"].strip()
            qs = qs.filter(Q(code__icontains=q) | Q(statement__icontains=q) | Q(course__course_code__icontains=q))
        return Response([self._serialize(co) for co in qs], status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        co = (
            CourseOutcome.objects
            .select_related("course__regulation__program")
            .prefetch_related("po_mappings__program_outcome")
            .filter(pk=pk)
            .first()
        )
        if not co:
            return Response({"error": "Course outcome not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._serialize(co), status=status.HTTP_200_OK)

    def _apply_po_matrix(self, co, po_matrix):
        if not isinstance(po_matrix, dict) or not co.course.regulation_id:
            return
        prog_id = co.course.regulation.program_id
        for po_code, val in po_matrix.items():
            code = str(po_code or "").strip().upper()
            if not code:
                continue
            po_obj = ProgramOutcome.objects.filter(program_id=prog_id, code__iexact=code).first()
            if not po_obj:
                continue
            if val in (None, "", 0):
                POCOMapping.objects.filter(course_outcome=co, program_outcome=po_obj).delete()
            elif int(val) in (1, 2, 3):
                POCOMapping.objects.update_or_create(
                    course_outcome=co,
                    program_outcome=po_obj,
                    defaults={"strength": int(val)},
                )

    def create(self, request):
        data = request.data
        course = _resolve_course(data)
        if not course:
            return Response({"error": "Valid course (or program_code + course_code) is required."}, status=status.HTTP_400_BAD_REQUEST)
        code = (data.get("co_code") or data.get("code") or "").strip().upper()
        statement = (data.get("co_statement") or data.get("statement") or "").strip()
        if not code or not statement:
            return Response({"error": "co_code and co_statement are required."}, status=status.HTTP_400_BAD_REQUEST)
        if CourseOutcome.objects.filter(course=course, code__iexact=code).exists():
            return Response({"error": f"'{code}' already exists for course '{course.course_code}'."}, status=status.HTTP_400_BAD_REQUEST)

        co = CourseOutcome.objects.create(
            course=course,
            code=code,
            statement=statement,
            bloom_level=data.get("bloom_level", ""),
            order=data.get("order", 1),
        )
        if "po_matrix" in data:
            self._apply_po_matrix(co, data.get("po_matrix"))
        return Response(self._serialize(co), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        co = CourseOutcome.objects.filter(pk=pk).first()
        if not co:
            return Response({"error": "Course outcome not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data
        if data.get("co_code") or data.get("code"):
            co.code = (data.get("co_code") or data.get("code")).strip().upper()
        if data.get("co_statement") or data.get("statement"):
            co.statement = (data.get("co_statement") or data.get("statement")).strip()
        if "bloom_level" in data:
            co.bloom_level = data["bloom_level"]
        if "order" in data:
            co.order = data["order"]
        co.save()
        if "po_matrix" in data:
            self._apply_po_matrix(co, data.get("po_matrix"))
        return Response(self._serialize(co), status=status.HTTP_200_OK)

    def update(self, request, pk=None):
        return self.partial_update(request, pk=pk)

    def destroy(self, request, pk=None):
        co = CourseOutcome.objects.filter(pk=pk).first()
        if not co:
            return Response({"error": "Course outcome not found."}, status=status.HTTP_404_NOT_FOUND)
        co.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurriculumProgramOutcomeViewSet(viewsets.ViewSet):
    """
    GET/POST   /api/curriculum/program-outcomes/
    GET/PUT/PATCH/DELETE /api/curriculum/program-outcomes/<id>/
    """
    permission_classes = CURRICULUM_PERMS

    def _serialize(self, po):
        return ProgramOutcomeSerializer(po).data

    def list(self, request):
        qs = ProgramOutcome.objects.select_related("program").order_by("program__code", "kind", "order", "code")
        params = request.query_params
        if params.get("program_code"):
            qs = qs.filter(program__code__iexact=params["program_code"].strip())
        if params.get("program"):
            qs = qs.filter(program_id=params["program"])
        if params.get("kind"):
            qs = qs.filter(kind__iexact=params["kind"].strip())
        if params.get("q"):
            q = params["q"].strip()
            qs = qs.filter(Q(code__icontains=q) | Q(statement__icontains=q))
        return Response([self._serialize(po) for po in qs], status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        po = ProgramOutcome.objects.select_related("program").filter(pk=pk).first()
        if not po:
            return Response({"error": "Program outcome not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._serialize(po), status=status.HTTP_200_OK)

    def create(self, request):
        data = request.data
        prog = _resolve_program(data)
        if not prog:
            return Response({"error": "Valid program (or program_code) is required."}, status=status.HTTP_400_BAD_REQUEST)
        kind = (data.get("kind") or "po").lower()
        code = (data.get("code") or "").strip().upper()
        statement = (data.get("statement") or "").strip()
        if not code or not statement:
            return Response({"error": "code and statement are required."}, status=status.HTTP_400_BAD_REQUEST)
        if ProgramOutcome.objects.filter(program=prog, kind=kind, code__iexact=code).exists():
            return Response({"error": f"'{code}' already exists for program '{prog.code}'."}, status=status.HTTP_400_BAD_REQUEST)

        po = ProgramOutcome.objects.create(
            program=prog,
            kind=kind,
            code=code,
            statement=statement,
            order=data.get("order", 1),
        )
        return Response(self._serialize(po), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        po = ProgramOutcome.objects.filter(pk=pk).first()
        if not po:
            return Response({"error": "Program outcome not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data
        if "kind" in data:
            po.kind = data["kind"].lower()
        if "code" in data:
            po.code = data["code"].strip().upper()
        if "statement" in data:
            po.statement = data["statement"].strip()
        if "order" in data:
            po.order = data["order"]
        po.save()
        return Response(self._serialize(po), status=status.HTTP_200_OK)

    def update(self, request, pk=None):
        return self.partial_update(request, pk=pk)

    def destroy(self, request, pk=None):
        po = ProgramOutcome.objects.filter(pk=pk).first()
        if not po:
            return Response({"error": "Program outcome not found."}, status=status.HTTP_404_NOT_FOUND)
        po.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _sheet_rows(wb, sheet_name):
    """Yield normalized dict rows from an openpyxl sheet, keyed by lowercase stripped headers."""
    if sheet_name not in wb.sheetnames:
        return
    ws = wb[sheet_name]
    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        return
    headers = [str(h or "").strip().lower() for h in header_row]
    for row in rows_iter:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        yield {headers[i]: row[i] for i in range(min(len(headers), len(row))) if headers[i]}


def _to_int(val, default=0):
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _to_float(val, default=0.0):
    if val is None or str(val).strip() == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


class CurriculumExcelImportView(APIView):
    """
    POST /api/curriculum/import-excel/
    Upload a syllabus `.xlsx` file (Summary, Courses, Syllabus_Units,
    Course_Outcomes, Program_Outcomes) and automatically upsert everything
    into the current tenant's PostgreSQL database.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("curriculum")]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        upload = request.FILES.get("file")
        if not upload:
            return Response({"error": "Excel file (`file`) is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not upload.name.lower().endswith((".xlsx", ".xlsm")):
            return Response({"error": "Only .xlsx / .xlsm Excel files are supported."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            wb = load_workbook(upload, data_only=True, read_only=True)
        except Exception as exc:
            return Response({"error": f"Failed to read Excel workbook: {exc}"}, status=status.HTTP_400_BAD_REQUEST)

        counts = {
            "departments_created": 0,
            "programs_upserted": 0,
            "regulations_created": 0,
            "courses_upserted": 0,
            "program_outcomes_upserted": 0,
            "course_outcomes_upserted": 0,
            "syllabus_units_upserted": 0,
            "co_po_mappings_upserted": 0,
        }

        prog_cache = {}
        dept_cache = {}
        reg_cache = {}
        course_cache = {}
        co_cache = {}
        po_cache = {}

        def get_or_create_dept(dept_name):
            name = str(dept_name or "General").strip()
            if name in dept_cache:
                return dept_cache[name]
            code = "".join(ch for ch in name.upper() if ch.isalnum())[:10] or "GEN"
            dept = Department.objects.filter(Q(name__iexact=name) | Q(code__iexact=code)).first()
            if not dept:
                dept = Department.objects.create(name=name, code=code)
                counts["departments_created"] += 1
            dept_cache[name] = dept
            return dept

        def get_or_create_reg(prog, reg_code):
            rc = str(reg_code or "SPPU-2024").strip()[:30]
            key = (prog.id, rc)
            if key in reg_cache:
                return reg_cache[key]
            reg, created = Regulation.objects.get_or_create(
                program=prog,
                code=rc,
                defaults={"name": rc, "effective_from_year": 2024, "status": "active"},
            )
            if created:
                counts["regulations_created"] += 1
            reg_cache[key] = reg
            return reg

        with transaction.atomic():
            # 1. Summary sheet -> Departments, Programs, Regulations
            for row in _sheet_rows(wb, "Summary"):
                p_code = str(row.get("program code") or row.get("program_code") or "").strip()[:20]
                p_name = str(row.get("program name") or row.get("program_name") or "").strip()[:200]
                if not p_code or not p_name:
                    continue
                dept = get_or_create_dept(row.get("department"))
                level = str(row.get("level") or "ug").strip().lower()
                if level not in ("ug", "pg", "diploma", "phd", "certificate"):
                    level = "ug"
                sems = _to_int(row.get("semesters"), 8) or 8
                total_cr = _to_float(row.get("total credits") or row.get("total_credits"), 0)

                prog, _ = Program.objects.update_or_create(
                    code=p_code,
                    defaults={
                        "name": p_name,
                        "short_name": p_name[:50],
                        "department": dept,
                        "level": level,
                        "total_terms": sems,
                        "duration_years": max(1, sems // 2),
                        "total_credits_required": total_cr or None,
                        "is_active": True,
                    },
                )
                prog_cache[p_code.upper()] = prog
                counts["programs_upserted"] += 1

                regs_raw = str(row.get("regulations") or "")
                for rc in [r.strip() for r in regs_raw.split(",") if r.strip()]:
                    get_or_create_reg(prog, rc)

            # 2. Courses sheet -> Courses
            for row in _sheet_rows(wb, "Courses"):
                p_code = str(row.get("program code") or row.get("program_code") or "").strip().upper()
                c_code = str(row.get("course code") or row.get("course_code") or "").strip()[:20]
                c_name = str(row.get("course name") or row.get("course_name") or "").strip()[:255]
                if not c_code or not c_name:
                    continue

                prog = prog_cache.get(p_code) or Program.objects.select_related("department").filter(code__iexact=p_code).first()
                if not prog:
                    dept = get_or_create_dept(row.get("department"))
                    p_name = str(row.get("program name") or p_code).strip()[:200]
                    prog = Program.objects.create(code=p_code or "GEN", name=p_name, short_name=p_name[:50], department=dept)
                    prog_cache[prog.code.upper()] = prog
                    counts["programs_upserted"] += 1

                dept = get_or_create_dept(row.get("department")) if row.get("department") else prog.department
                reg_code = str(row.get("regulation") or "SPPU-2024").strip()
                reg = get_or_create_reg(prog, reg_code)

                ctype = str(row.get("course type") or row.get("course_type") or "core").strip().lower()
                if ctype not in dict(Course.TYPE_CHOICES):
                    ctype = Course.TYPE_CORE

                course, _ = Course.objects.update_or_create(
                    regulation=reg,
                    course_code=c_code,
                    defaults={
                        "course_name": c_name,
                        "department": dept,
                        "semester_number": _to_int(row.get("semester"), 1) or 1,
                        "course_type": ctype,
                        "credits": _to_float(row.get("credits"), 3.0),
                        "lecture_hours": _to_int(row.get("lecture (l)") or row.get("lecture_hours"), 0),
                        "tutorial_hours": _to_int(row.get("tutorial (t)") or row.get("tutorial_hours"), 0),
                        "practical_hours": _to_int(row.get("practical (p)") or row.get("practical_hours"), 0),
                        "cce_marks": _to_int(row.get("cce marks") or row.get("cce_marks"), 0),
                        "end_sem_marks": _to_int(row.get("endsem marks") or row.get("end_sem_marks"), 0),
                        "term_work_marks": _to_int(row.get("termwork marks") or row.get("term_work_marks"), 0),
                        "practical_marks": _to_int(row.get("practical marks") or row.get("practical_marks"), 0),
                        "oral_marks": _to_int(row.get("oral marks") or row.get("oral_marks"), 0),
                        "total_marks": _to_int(row.get("total marks") or row.get("total_marks"), 0),
                        "canonical_code": c_code,
                    },
                )
                course_cache[(prog.code.upper(), reg.code.upper(), c_code.upper())] = course
                course_cache[(prog.code.upper(), "", c_code.upper())] = course
                counts["courses_upserted"] += 1

            # 3. Program_Outcomes sheet -> ProgramOutcome
            for idx, row in enumerate(_sheet_rows(wb, "Program_Outcomes"), start=1):
                p_code = str(row.get("program code") or row.get("program_code") or "").strip().upper()
                po_code = str(row.get("code") or "").strip().upper()[:10]
                stmt = str(row.get("statement") or "").strip()
                if not p_code or not po_code or not stmt:
                    continue
                prog = prog_cache.get(p_code) or Program.objects.filter(code__iexact=p_code).first()
                if not prog:
                    continue
                kind = str(row.get("kind") or "po").strip().lower()
                if kind not in ("po", "pso", "peo"):
                    kind = "po"
                po_obj, _ = ProgramOutcome.objects.update_or_create(
                    program=prog,
                    kind=kind,
                    code=po_code,
                    defaults={"statement": stmt, "order": idx},
                )
                po_cache[(prog.id, po_code)] = po_obj
                counts["program_outcomes_upserted"] += 1

            def find_course(p_code, reg_code, c_code):
                key = (p_code.upper(), reg_code.upper(), c_code.upper())
                if key in course_cache:
                    return course_cache[key]
                fallback_key = (p_code.upper(), "", c_code.upper())
                if fallback_key in course_cache:
                    return course_cache[fallback_key]
                qs = Course.objects.filter(course_code__iexact=c_code)
                if p_code:
                    qs = qs.filter(regulation__program__code__iexact=p_code)
                if reg_code:
                    qs = qs.filter(regulation__code__iexact=reg_code)
                obj = qs.first()
                if obj:
                    course_cache[key] = obj
                return obj

            # 4. Course_Outcomes sheet -> CourseOutcome
            for idx, row in enumerate(_sheet_rows(wb, "Course_Outcomes"), start=1):
                p_code = str(row.get("program code") or row.get("program_code") or "").strip()
                reg_code = str(row.get("regulation") or "").strip()
                c_code = str(row.get("course code") or row.get("course_code") or "").strip()
                co_code = str(row.get("co code") or row.get("co_code") or "").strip().upper()[:10]
                stmt = str(row.get("co statement") or row.get("co_statement") or "").strip()
                if not c_code or not co_code or not stmt:
                    continue
                course = find_course(p_code, reg_code, c_code)
                if not course:
                    continue
                co_obj, _ = CourseOutcome.objects.update_or_create(
                    course=course,
                    code=co_code,
                    defaults={"statement": stmt, "order": idx},
                )
                co_cache[(course.id, co_code)] = co_obj
                counts["course_outcomes_upserted"] += 1

            # 5. Syllabus_Units sheet -> SyllabusTopic
            for row in _sheet_rows(wb, "Syllabus_Units"):
                p_code = str(row.get("program code") or row.get("program_code") or "").strip()
                reg_code = str(row.get("regulation") or "").strip()
                c_code = str(row.get("course code") or row.get("course_code") or "").strip()
                u_title = str(row.get("unit title") or row.get("unit_title") or "").strip()[:255]
                if not c_code or not u_title:
                    continue
                course = find_course(p_code, reg_code, c_code)
                if not course:
                    continue
                mapped_co_code = str(row.get("mapped co") or row.get("mapped_co") or "").strip().upper()
                linked_co = co_cache.get((course.id, mapped_co_code))
                if linked_co is None and mapped_co_code:
                    linked_co = CourseOutcome.objects.filter(course=course, code__iexact=mapped_co_code).first()

                SyllabusTopic.objects.update_or_create(
                    course=course,
                    name=u_title,
                    defaults={
                        "order": _to_int(row.get("unit order") or row.get("unit_order"), 1),
                        "description": str(row.get("description") or "").strip(),
                        "course_outcome": linked_co,
                    },
                )
                counts["syllabus_units_upserted"] += 1

            # 6. CO_PO_Mapping sheet -> POCOMapping
            for row in _sheet_rows(wb, "CO_PO_Mapping"):
                p_code = str(row.get("program code") or row.get("program_code") or "").strip().upper()
                reg_code = str(row.get("regulation") or "").strip()
                c_code = str(row.get("course code") or row.get("course_code") or "").strip()
                co_code = str(row.get("co code") or row.get("co_code") or "").strip().upper()
                po_code = str(row.get("po/pso code") or row.get("po_code") or row.get("po/pso_code") or "").strip().upper()
                strength = _to_int(row.get("strength (1-3)") or row.get("strength"), 0)
                if not c_code or not co_code or not po_code or strength not in (1, 2, 3):
                    continue

                course = find_course(p_code, reg_code, c_code)
                if not course or not course.regulation_id:
                    continue

                co_obj = co_cache.get((course.id, co_code))
                if co_obj is None:
                    co_obj = CourseOutcome.objects.filter(course=course, code__iexact=co_code).first()
                if not co_obj:
                    continue

                prog_id = course.regulation.program_id
                po_obj = po_cache.get((prog_id, po_code))
                if po_obj is None:
                    po_obj = ProgramOutcome.objects.filter(program_id=prog_id, code__iexact=po_code).first()
                    if po_obj:
                        po_cache[(prog_id, po_code)] = po_obj
                if not po_obj:
                    continue

                POCOMapping.objects.update_or_create(
                    course_outcome=co_obj,
                    program_outcome=po_obj,
                    defaults={"strength": strength},
                )
                counts["co_po_mappings_upserted"] += 1

        wb.close()
        return Response(
            {"message": "Syllabus Excel imported successfully into database.", "counts": counts},
            status=status.HTTP_200_OK,
        )


MATRIX_PO_COLS = [f"PO{i}" for i in range(1, 13)] + ["PSO1", "PSO2", "PSO3"]


class CurriculumCOPOMappingViewSet(viewsets.ViewSet):
    """
    GET/POST           /api/curriculum/co-po-mappings/
    GET/PUT/PATCH/DEL  /api/curriculum/co-po-mappings/<id>/
    """
    permission_classes = CURRICULUM_PERMS

    def _serialize(self, m):
        return COPOMappingSerializer(m).data

    def list(self, request):
        qs = POCOMapping.objects.select_related(
            "course_outcome__course__regulation__program",
            "program_outcome",
        ).order_by(
            "course_outcome__course__regulation__program__code",
            "course_outcome__course__course_code",
            "course_outcome__order",
            "program_outcome__code",
        )
        params = request.query_params
        if params.get("program_code"):
            qs = qs.filter(course_outcome__course__regulation__program__code__iexact=params["program_code"].strip())
        if params.get("regulation"):
            qs = qs.filter(course_outcome__course__regulation__code__iexact=params["regulation"].strip())
        if params.get("semester"):
            qs = qs.filter(course_outcome__course__semester_number=params["semester"])
        if params.get("course_id"):
            qs = qs.filter(course_outcome__course_id=params["course_id"])
        if params.get("course_code"):
            qs = qs.filter(course_outcome__course__course_code__iexact=params["course_code"].strip())
        if params.get("co_code"):
            qs = qs.filter(course_outcome__code__iexact=params["co_code"].strip())
        if params.get("po_code"):
            qs = qs.filter(program_outcome__code__iexact=params["po_code"].strip())
        if params.get("strength"):
            qs = qs.filter(strength=params["strength"])
        return Response([self._serialize(m) for m in qs], status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        m = POCOMapping.objects.select_related(
            "course_outcome__course__regulation__program",
            "program_outcome",
        ).filter(pk=pk).first()
        if not m:
            return Response({"error": "CO-PO mapping not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._serialize(m), status=status.HTTP_200_OK)

    def create(self, request):
        data = request.data
        strength = _to_int(data.get("strength"), 0)
        if strength not in (1, 2, 3):
            return Response({"error": "strength must be 1, 2, or 3."}, status=status.HTTP_400_BAD_REQUEST)

        co_obj = None
        po_obj = None
        if data.get("course_outcome_id") and data.get("program_outcome_id"):
            co_obj = CourseOutcome.objects.select_related("course__regulation__program").filter(pk=data["course_outcome_id"]).first()
            po_obj = ProgramOutcome.objects.filter(pk=data["program_outcome_id"]).first()
        else:
            course = None
            if data.get("course_id"):
                course = Course.objects.select_related("regulation__program").filter(pk=data["course_id"]).first()
            elif data.get("course_code"):
                qs = Course.objects.select_related("regulation__program").filter(course_code__iexact=data["course_code"].strip())
                if data.get("program_code"):
                    qs = qs.filter(regulation__program__code__iexact=data["program_code"].strip())
                if data.get("regulation"):
                    qs = qs.filter(regulation__code__iexact=data["regulation"].strip())
                course = qs.first()
            if course and data.get("co_code") and data.get("po_code"):
                co_obj = CourseOutcome.objects.filter(course=course, code__iexact=data["co_code"].strip()).first()
                if course.regulation_id:
                    po_obj = ProgramOutcome.objects.filter(
                        program_id=course.regulation.program_id,
                        code__iexact=data["po_code"].strip(),
                    ).first()

        if not co_obj or not po_obj:
            return Response(
                {"error": "Valid course_outcome and program_outcome (or program_code/course_code/co_code/po_code) are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        m, created = POCOMapping.objects.update_or_create(
            course_outcome=co_obj,
            program_outcome=po_obj,
            defaults={"strength": strength},
        )
        return Response(self._serialize(m), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def partial_update(self, request, pk=None):
        m = POCOMapping.objects.filter(pk=pk).first()
        if not m:
            return Response({"error": "CO-PO mapping not found."}, status=status.HTTP_404_NOT_FOUND)
        if "strength" in request.data:
            strength = _to_int(request.data.get("strength"), 0)
            if strength not in (1, 2, 3):
                return Response({"error": "strength must be 1, 2, or 3."}, status=status.HTTP_400_BAD_REQUEST)
            m.strength = strength
            m.save()
        return Response(self._serialize(m), status=status.HTTP_200_OK)

    def update(self, request, pk=None):
        return self.partial_update(request, pk=pk)

    def destroy(self, request, pk=None):
        m = POCOMapping.objects.filter(pk=pk).first()
        if not m:
            return Response({"error": "CO-PO mapping not found."}, status=status.HTTP_404_NOT_FOUND)
        m.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurriculumCoursePOSummaryView(APIView):
    """
    GET /api/curriculum/course-po-summary/
    Mirrors the Course_PO_Summary sheet: course-level average CO-PO articulation matrix.
    """
    permission_classes = CURRICULUM_PERMS

    def get(self, request):
        co_qs = (
            CourseOutcome.objects
            .select_related("course__regulation__program")
            .prefetch_related("po_mappings__program_outcome")
            .order_by(
                "course__regulation__program__code",
                "course__regulation__code",
                "course__semester_number",
                "course__course_code",
            )
        )
        params = request.query_params
        if params.get("program_code"):
            co_qs = co_qs.filter(course__regulation__program__code__iexact=params["program_code"].strip())
        if params.get("regulation"):
            co_qs = co_qs.filter(course__regulation__code__iexact=params["regulation"].strip())
        if params.get("semester"):
            co_qs = co_qs.filter(course__semester_number=params["semester"])
        if params.get("course_id"):
            co_qs = co_qs.filter(course_id=params["course_id"])
        if params.get("course_code"):
            co_qs = co_qs.filter(course__course_code__iexact=params["course_code"].strip())

        course_meta = {}
        course_agg = defaultdict(lambda: defaultdict(list))
        for co in co_qs:
            c = co.course
            if c.id not in course_meta:
                course_meta[c.id] = c
            for m in co.po_mappings.all():
                course_agg[c.id][m.program_outcome.code.upper()].append(m.strength)

        rows = []
        for cid, c in course_meta.items():
            reg = c.regulation
            prog = reg.program if reg else None
            po_avgs = {}
            all_vals = []
            for col in MATRIX_PO_COLS:
                lst = course_agg[cid].get(col, [])
                if lst:
                    avg = round(sum(lst) / len(lst), 2)
                    po_avgs[col] = avg
                    all_vals.append(avg)
                else:
                    po_avgs[col] = None
            rows.append({
                "course_id": c.id,
                "program_code": prog.code if prog else None,
                "regulation": reg.code if reg else None,
                "semester": c.semester_number,
                "course_code": c.course_code,
                "course_name": c.course_name,
                "po_averages": po_avgs,
                "overall_avg": round(sum(all_vals) / len(all_vals), 2) if all_vals else 0.0,
            })
        return Response(rows, status=status.HTTP_200_OK)


def _serialize_offering(offering, include_pace=True):
    return CourseOfferingCoverageSerializer(offering, context={"include_pace": include_pace}).data


def _resolve_offering_for_course(user, course_id, offering_id=None):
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


class MyOfferingsForCoverageView(APIView):
    """GET /api/syllabus-coverage/my-offerings/"""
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
    """GET/POST /api/syllabus-coverage/offerings/<offering_id>/"""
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

        entries_by_topic = {e.topic_id: e for e in SyllabusCoverageEntry.objects.filter(offering=offering)}
        topics = SyllabusTopic.objects.filter(course_id=offering.course_id).order_by("order", "name")
        rows = [
            {
                "topic_id": topic.id,
                "topic_name": topic.name,
                "topic_order": topic.order,
                "status": entries_by_topic[topic.id].status if topic.id in entries_by_topic else SyllabusCoverageEntry.STATUS_NOT_STARTED,
                "covered_on": entries_by_topic[topic.id].covered_on.isoformat() if topic.id in entries_by_topic and entries_by_topic[topic.id].covered_on else None,
                "remarks": entries_by_topic[topic.id].remarks if topic.id in entries_by_topic else "",
                "updated_at": entries_by_topic[topic.id].updated_at.isoformat() if topic.id in entries_by_topic else None,
            }
            for topic in topics
        ]
        return Response({
            "offering": _serialize_offering(offering, include_pace=False),
            "pace": compute_offering_pace(offering),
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

        entry, _ = SyllabusCoverageEntry.objects.update_or_create(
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
            "pace": compute_offering_pace(offering),
        }, status=status.HTTP_200_OK)


class HODOfferingCoverageListView(APIView):
    """GET /api/syllabus-coverage/department-offerings/?term_id="""
    permission_classes = [IsAuthenticated, IsHMOrAbove, RequiresModule("syllabus-tracker")]

    def get(self, request):
        qs = CourseOffering.objects.filter(is_active=True).select_related("course", "term", "batch", "section", "faculty")
        if not is_college_admin(request.user):
            departments = getattr(request.user, "departments_led", None)
            dept_ids = list(departments.values_list("id", flat=True)) if departments is not None else []
            qs = qs.filter(course__department_id__in=dept_ids)

        term_id = request.query_params.get("term_id")
        qs = qs.filter(term_id=term_id) if term_id else qs.filter(term__is_current=True)
        offerings = qs.order_by("course__course_code")
        return Response({"offerings": [_serialize_offering(o) for o in offerings]}, status=status.HTTP_200_OK)


class SyllabusTrackerTopicsView(APIView):
    """
    GET /api/syllabus-tracker/?course_id=<id>&offering_id=<optional>
    - With course_id: returns syllabus topics for that course with completion status.
    - Without course_id: returns course-wise syllabus coverage summary (filterable by program_code, semester).
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("syllabus-tracker")]

    def get(self, request):
        course_id = request.query_params.get("course_id")
        offering_id = request.query_params.get("offering_id")
        if not course_id:
            qs = (
                Course.objects
                .select_related("regulation", "regulation__program")
                .annotate(total_topics=Count("syllabus_topics", distinct=True))
                .filter(total_topics__gt=0)
                .order_by("regulation__program__code", "semester_number", "course_code")
            )
            params = request.query_params
            if params.get("program_code"):
                qs = qs.filter(regulation__program__code__iexact=params["program_code"].strip())
            if params.get("semester"):
                qs = qs.filter(semester_number=params["semester"])

            covered_by_course = dict(
                SyllabusCoverageEntry.objects
                .filter(status=SyllabusCoverageEntry.STATUS_COVERED)
                .values("topic__course_id")
                .annotate(cnt=Count("topic_id", distinct=True))
                .values_list("topic__course_id", "cnt")
            )
            courses_summary = []
            for c in qs:
                covered = covered_by_course.get(c.id, 0)
                pct = round((covered / c.total_topics) * 100, 1) if c.total_topics else 0.0
                courses_summary.append({
                    "course_id": c.id,
                    "program_code": c.regulation.program.code if c.regulation_id else None,
                    "regulation": c.regulation.code if c.regulation_id else None,
                    "semester": c.semester_number,
                    "course_code": c.course_code,
                    "course_name": c.course_name,
                    "total_topics": c.total_topics,
                    "covered_topics": covered,
                    "coverage_percentage": pct,
                })
            return Response({"courses": courses_summary, "results": courses_summary}, status=status.HTTP_200_OK)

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
    """POST /api/syllabus-tracker/update/"""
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

        new_status = request.data.get("status")
        if new_status not in dict(SyllabusCoverageEntry.STATUS_CHOICES):
            new_status = (
                SyllabusCoverageEntry.STATUS_COVERED
                if bool(is_completed)
                else SyllabusCoverageEntry.STATUS_NOT_STARTED
            )

        parsed_date = None
        if completion_date:
            parsed_date = parse_date(str(completion_date))
            if parsed_date is None:
                return Response({"error": "completion_date must be YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)
        elif new_status == SyllabusCoverageEntry.STATUS_COVERED:
            parsed_date = date.today()

        entry, _ = SyllabusCoverageEntry.objects.update_or_create(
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
            "id": topic.id,
            "topic_id": topic.id,
            "offering_id": offering.id,
            "status": entry.status,
            "is_completed": entry.status == SyllabusCoverageEntry.STATUS_COVERED,
            "completion_date": entry.covered_on.isoformat() if entry.covered_on else None,
            "remarks": entry.remarks,
            "pace": compute_offering_pace(offering),
        }, status=status.HTTP_200_OK)
