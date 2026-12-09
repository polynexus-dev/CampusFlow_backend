"""DRF Serializers for the Syllabus & NBA Curriculum app."""

from datetime import date

from django.db.models import Count, Sum
from rest_framework import serializers

from .models import (
    Course,
    CourseOffering,
    CourseOutcome,
    POCOMapping,
    Program,
    ProgramOutcome,
    SyllabusCoverageEntry,
    SyllabusTopic,
)

MATRIX_PO_COLS = [f"PO{i}" for i in range(1, 13)] + ["PSO1", "PSO2", "PSO3"]


class ProgramSummarySerializer(serializers.ModelSerializer):
    program_code = serializers.CharField(source="code")
    program_name = serializers.CharField(source="name")
    department = serializers.CharField(source="department.name", read_only=True, default=None)
    level = serializers.SerializerMethodField()
    duration_years = serializers.FloatField()
    semesters = serializers.IntegerField(source="total_terms")
    regulations = serializers.SerializerMethodField()
    regulation_list = serializers.SerializerMethodField()
    courses_count = serializers.SerializerMethodField()
    total_credits = serializers.SerializerMethodField()

    class Meta:
        model = Program
        fields = [
            "id",
            "program_code",
            "program_name",
            "short_name",
            "department_id",
            "department",
            "level",
            "duration_years",
            "semesters",
            "regulations",
            "regulation_list",
            "courses_count",
            "total_credits",
            "is_active",
        ]

    def get_level(self, obj):
        return obj.level.upper()

    def get_regulation_list(self, obj):
        return list(obj.regulations.order_by("code").values_list("code", flat=True))

    def get_regulations(self, obj):
        return ", ".join(self.get_regulation_list(obj))

    def _course_agg(self, obj):
        if not hasattr(obj, "_cached_course_agg"):
            obj._cached_course_agg = Course.objects.filter(regulation__program=obj).aggregate(
                cnt=Count("id"), total_cr=Sum("credits")
            )
        return obj._cached_course_agg

    def get_courses_count(self, obj):
        return self._course_agg(obj)["cnt"] or 0

    def get_total_credits(self, obj):
        return float(self._course_agg(obj)["total_cr"] or 0)


class CourseSerializer(serializers.ModelSerializer):
    department = serializers.CharField(source="department.name", read_only=True, default=None)
    program_code = serializers.SerializerMethodField()
    program_name = serializers.SerializerMethodField()
    regulation = serializers.SerializerMethodField()
    semester = serializers.IntegerField(source="semester_number")
    credits = serializers.SerializerMethodField()
    marking_scheme = serializers.SerializerMethodField()
    units_count = serializers.SerializerMethodField()
    cos_count = serializers.SerializerMethodField()

    class Meta:
        model = Course
        fields = [
            "id",
            "department_id",
            "department",
            "program_code",
            "program_name",
            "regulation_id",
            "regulation",
            "semester",
            "course_code",
            "course_name",
            "course_type",
            "credits",
            "lecture_hours",
            "tutorial_hours",
            "practical_hours",
            "marking_scheme",
            "units_count",
            "cos_count",
        ]

    def get_program_code(self, obj):
        return obj.regulation.program.code if obj.regulation_id else None

    def get_program_name(self, obj):
        return obj.regulation.program.name if obj.regulation_id else None

    def get_regulation(self, obj):
        return obj.regulation.code if obj.regulation_id else None

    def get_credits(self, obj):
        return float(obj.credits) if obj.credits is not None else 0

    def get_marking_scheme(self, obj):
        return {
            "cce_marks": obj.cce_marks,
            "end_sem_marks": obj.end_sem_marks,
            "term_work_marks": obj.term_work_marks,
            "practical_marks": obj.practical_marks,
            "oral_marks": obj.oral_marks,
            "total_marks": obj.total_marks,
        }

    def get_units_count(self, obj):
        return getattr(obj, "units_cnt", None) if hasattr(obj, "units_cnt") else obj.syllabus_topics.count()

    def get_cos_count(self, obj):
        return getattr(obj, "cos_cnt", None) if hasattr(obj, "cos_cnt") else obj.course_outcomes.count()


class SyllabusUnitSerializer(serializers.ModelSerializer):
    program_code = serializers.SerializerMethodField()
    regulation = serializers.SerializerMethodField()
    semester = serializers.IntegerField(source="course.semester_number", read_only=True)
    course_code = serializers.CharField(source="course.course_code", read_only=True)
    course_name = serializers.CharField(source="course.course_name", read_only=True)
    unit_order = serializers.IntegerField(source="order")
    unit_title = serializers.CharField(source="name")
    mapped_co = serializers.SerializerMethodField()

    class Meta:
        model = SyllabusTopic
        fields = [
            "id",
            "program_code",
            "regulation",
            "semester",
            "course_id",
            "course_code",
            "course_name",
            "unit_order",
            "unit_title",
            "mapped_co",
            "course_outcome_id",
            "description",
        ]

    def get_program_code(self, obj):
        return obj.course.regulation.program.code if obj.course.regulation_id else None

    def get_regulation(self, obj):
        return obj.course.regulation.code if obj.course.regulation_id else None

    def get_mapped_co(self, obj):
        return obj.course_outcome.code if obj.course_outcome_id else None


class CourseOutcomeSerializer(serializers.ModelSerializer):
    program_code = serializers.SerializerMethodField()
    regulation = serializers.SerializerMethodField()
    semester = serializers.IntegerField(source="course.semester_number", read_only=True)
    course_code = serializers.CharField(source="course.course_code", read_only=True)
    course_name = serializers.CharField(source="course.course_name", read_only=True)
    co_code = serializers.CharField(source="code")
    co_statement = serializers.CharField(source="statement")
    po_matrix = serializers.SerializerMethodField()
    avg_strength = serializers.SerializerMethodField()

    class Meta:
        model = CourseOutcome
        fields = [
            "id",
            "program_code",
            "regulation",
            "semester",
            "course_id",
            "course_code",
            "course_name",
            "co_code",
            "co_statement",
            "bloom_level",
            "order",
            "po_matrix",
            "avg_strength",
        ]

    def get_program_code(self, obj):
        return obj.course.regulation.program.code if obj.course.regulation_id else None

    def get_regulation(self, obj):
        return obj.course.regulation.code if obj.course.regulation_id else None

    def _compute_matrix(self, obj):
        if not hasattr(obj, "_cached_po_matrix"):
            po_map = {col: None for col in MATRIX_PO_COLS}
            vals = []
            for m in obj.po_mappings.all():
                code = m.program_outcome.code.upper()
                po_map[code] = m.strength
                vals.append(m.strength)
            obj._cached_po_matrix = po_map
            obj._cached_avg_strength = round(sum(vals) / len(vals), 2) if vals else 0.0
        return obj._cached_po_matrix, obj._cached_avg_strength

    def get_po_matrix(self, obj):
        return self._compute_matrix(obj)[0]

    def get_avg_strength(self, obj):
        return self._compute_matrix(obj)[1]


class ProgramOutcomeSerializer(serializers.ModelSerializer):
    program_code = serializers.CharField(source="program.code", read_only=True)
    program_name = serializers.CharField(source="program.name", read_only=True)
    kind = serializers.SerializerMethodField()

    class Meta:
        model = ProgramOutcome
        fields = [
            "id",
            "program_id",
            "program_code",
            "program_name",
            "kind",
            "code",
            "statement",
            "order",
        ]

    def get_kind(self, obj):
        return obj.kind.upper()


class COPOMappingSerializer(serializers.ModelSerializer):
    program_code = serializers.SerializerMethodField()
    regulation = serializers.SerializerMethodField()
    semester = serializers.IntegerField(source="course_outcome.course.semester_number", read_only=True)
    course_id = serializers.IntegerField(source="course_outcome.course_id", read_only=True)
    course_code = serializers.CharField(source="course_outcome.course.course_code", read_only=True)
    course_name = serializers.CharField(source="course_outcome.course.course_name", read_only=True)
    co_code = serializers.CharField(source="course_outcome.code", read_only=True)
    po_code = serializers.CharField(source="program_outcome.code", read_only=True)
    po_kind = serializers.CharField(source="program_outcome.kind", read_only=True)

    class Meta:
        model = POCOMapping
        fields = [
            "id",
            "program_code",
            "regulation",
            "semester",
            "course_id",
            "course_code",
            "course_name",
            "course_outcome_id",
            "co_code",
            "program_outcome_id",
            "po_code",
            "po_kind",
            "strength",
        ]

    def get_program_code(self, obj):
        reg = obj.course_outcome.course.regulation
        return reg.program.code if reg else None

    def get_regulation(self, obj):
        reg = obj.course_outcome.course.regulation
        return reg.code if reg else None


def compute_offering_pace(offering):
    topics_total = SyllabusTopic.objects.filter(course_id=offering.course_id).count()
    entries = SyllabusCoverageEntry.objects.filter(offering=offering)
    topics_covered = entries.filter(status=SyllabusCoverageEntry.STATUS_COVERED).count()
    topics_in_progress = entries.filter(status=SyllabusCoverageEntry.STATUS_IN_PROGRESS).count()

    coverage_pct = round((topics_covered / topics_total) * 100, 1) if topics_total else 0.0

    term = getattr(offering, "term", None)
    if term and term.start_date and term.end_date:
        total_days = (term.end_date - term.start_date).days
        elapsed_days = (date.today() - term.start_date).days
        expected_pct = round(max(0.0, min(1.0, elapsed_days / total_days)) * 100, 1) if total_days > 0 else 0.0
    else:
        expected_pct = 0.0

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


class CourseOfferingCoverageSerializer(serializers.ModelSerializer):
    offering_id = serializers.IntegerField(source="id", read_only=True)
    course_code = serializers.CharField(source="course.course_code", read_only=True, default="")
    course_name = serializers.CharField(source="course.course_name", read_only=True, default="")
    semester = serializers.SerializerMethodField()
    term_name = serializers.SerializerMethodField()
    batch_name = serializers.CharField(source="batch.name", read_only=True, default=None)
    section_name = serializers.CharField(source="section.name", read_only=True, default=None)
    faculty_name = serializers.SerializerMethodField()

    class Meta:
        model = CourseOffering
        fields = [
            "id",
            "offering_id",
            "course_id",
            "course_code",
            "course_name",
            "semester",
            "term_id",
            "term_name",
            "batch_name",
            "section_name",
            "faculty_name",
        ]

    def get_semester(self, obj):
        course = getattr(obj, "course", None)
        if course and course.semester_number is not None:
            return f"Semester {course.semester_number}"
        return str(obj.term) if obj.term_id else None

    def get_term_name(self, obj):
        return str(obj.term) if obj.term_id else None

    def get_faculty_name(self, obj):
        if not obj.faculty_id:
            return None
        return obj.faculty.get_full_name() or obj.faculty.username

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get("include_pace", True):
            data.update(compute_offering_pace(instance))
        return data
