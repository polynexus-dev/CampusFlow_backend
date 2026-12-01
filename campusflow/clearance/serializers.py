"""
Clearance (No-Dues) Views
=========================
- College Admin: offices (desks), cadence, college-wide flows, oversight.
- HOD: their department's flows (subject-wise, mentor, HOD sign-off), launch
  and progress for them, and their department's requests.
- Approvers (Librarian, Fee Counter, subject teacher, mentor, HOD...): an
  inbox of the items routed to them; clear or reject after checking.
- Students: their requests step by step, resubmit a rejected step, apply to
  flows that allow it, the certificate.
Rules live in services/clearance.py.
"""

from django.contrib.auth.models import Group, User
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django_tenants.utils import get_tenant_model, schema_context
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from campusflow_app.demo_guard import IsNotDemoTenant
from campusflow_app.models.academics import AcademicYear, Program, Term
from .models import (
    ClearanceDesk, ClearanceFlow, ClearanceFlowStep, ClearanceItem, ClearanceRequest, ClearanceSettings,
)
from campusflow_app.models.department import Department
from campusflow_app.models.profile import StudentProfile
from campusflow_app.permissions import IsCollegeAdmin, RequiresModule, is_college_admin, is_hm_or_above
from .services import (
    ClearanceActionError, act_on_item, bulk_generate_clearance_requests, can_act_on_item,
    clearance_status, create_request_for_flow, department_ids_led_by, ensure_default_flow,
    get_clearance_settings, is_clearance_overseer, items_assigned_to, launch_flow,
    refresh_snapshot, resolve_cycle, resubmit_item,
    clearance_pdf, clearance_verification_path, receive_submission, submit_to_department,
)

CLEARANCE_PERMS = [IsAuthenticated, IsNotDemoTenant, RequiresModule("clearance")]
CLEARANCE_ADMIN_PERMS = [IsAuthenticated, IsNotDemoTenant, IsCollegeAdmin, RequiresModule("clearance")]


def _student_of(user):
    return getattr(user, "student_profile", None)


def _can_manage_flow(user, flow):
    """College Admin: any flow. HOD: their own department's flows only."""
    if is_college_admin(user):
        return True
    return bool(flow.department_id) and flow.department_id in department_ids_led_by(user)


def _name(user):
    return (user.get_full_name() or user.username) if user else None


# ─────────────────────────────────────────────────────────────────────────────
# Serializers
# ─────────────────────────────────────────────────────────────────────────────

class ClearanceDeskSerializer(serializers.ModelSerializer):
    # By role name, not Group PK, so the frontend reuses GET /tenant/roles/.
    responsible_group = serializers.SlugRelatedField(slug_field="name", queryset=Group.objects.all())

    class Meta:
        model = ClearanceDesk
        fields = [
            "id", "name", "code", "responsible_group",
            "linked_module", "order", "is_active", "created_at",
        ]


class ClearanceSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClearanceSettings
        fields = ["id", "cadence", "updated_at"]


class ClearanceFlowStepSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)
    desk = serializers.PrimaryKeyRelatedField(queryset=ClearanceDesk.objects.all(), required=False, allow_null=True)
    approver_user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    desk_name = serializers.CharField(source="desk.name", read_only=True, default=None)
    approver_user_name = serializers.SerializerMethodField()

    class Meta:
        model = ClearanceFlowStep
        fields = [
            "id", "order", "title", "instructions", "approver_type",
            "desk", "desk_name", "approver_user", "approver_user_name", "linked_module",
        ]

    def get_approver_user_name(self, obj):
        return _name(obj.approver_user)

    def validate(self, attrs):
        kind = attrs.get("approver_type")
        if kind == ClearanceFlowStep.APPROVER_DESK:
            desk = attrs.get("desk")
            if desk is None:
                raise serializers.ValidationError({"desk": "Pick the office that signs this step."})
            if not desk.is_active:
                raise serializers.ValidationError({"desk": f"The {desk.name} desk is inactive."})
        else:
            attrs["desk"] = None
        if kind == ClearanceFlowStep.APPROVER_SPECIFIC_USER:
            if attrs.get("approver_user") is None:
                raise serializers.ValidationError({"approver_user": "Pick the person who signs this step."})
        else:
            attrs["approver_user"] = None
        return attrs


def _step_signature(steps):
    """Comparable form of a step list, to tell a real change from a re-save."""
    def key(s):
        get = s.get if isinstance(s, dict) else (lambda f: getattr(s, f))
        desk = get("desk")
        user = get("approver_user")
        return (
            int(get("order") or 1), get("title"), get("instructions") or "", get("approver_type"),
            getattr(desk, "pk", desk), getattr(user, "pk", user), get("linked_module") or "none",
        )
    return sorted(key(s) for s in steps)


class ClearanceFlowSerializer(serializers.ModelSerializer):
    steps = ClearanceFlowStepSerializer(many=True)
    department = serializers.PrimaryKeyRelatedField(queryset=Department.objects.all(), required=False, allow_null=True)
    applies_to_programs = serializers.PrimaryKeyRelatedField(queryset=Program.objects.all(), many=True, required=False)
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)
    created_by_name = serializers.SerializerMethodField()
    request_count = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()

    class Meta:
        model = ClearanceFlow
        fields = [
            "id", "name", "description", "department", "department_name", "purpose", "approval_mode",
            "status", "allow_student_apply", "applies_to_programs", "applies_to_semesters",
            "steps", "created_by_name", "request_count", "can_edit", "created_at", "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def get_created_by_name(self, obj):
        return _name(obj.created_by)

    def get_request_count(self, obj):
        return obj.num_requests if hasattr(obj, "num_requests") else obj.requests.count()

    def get_can_edit(self, obj):
        request = self.context.get("request")
        return bool(request) and _can_manage_flow(request.user, obj)

    def validate_applies_to_semesters(self, value):
        if not isinstance(value, list) or not all(isinstance(v, int) and 1 <= v <= 20 for v in value):
            raise serializers.ValidationError("Give a list of semester numbers, e.g. [7, 8].")
        return sorted(set(value))

    def validate(self, attrs):
        user = self.context["request"].user
        instance = self.instance
        department = attrs.get("department", instance.department if instance else None)

        if not is_college_admin(user):
            led = department_ids_led_by(user)
            if department is None and len(led) == 1:
                department = Department.objects.get(pk=next(iter(led)))
                attrs["department"] = department
            if department is None or department.pk not in led:
                raise serializers.ValidationError(
                    {"department": "A Department Head can only build flows for their own department."}
                )
            steps = attrs.get("steps") or []
            if any(s["approver_type"] not in ClearanceFlowStep.DEPARTMENT_APPROVER_TYPES for s in steps):
                raise serializers.ValidationError({
                    "steps": "Department flows use department steps (subject teachers, mentor, HOD, a named "
                             "person). College offices like Library and Fees belong in the college-wide flow."
                })

        new_status = attrs.get("status", instance.status if instance else ClearanceFlow.STATUS_DRAFT)
        steps = attrs.get("steps", None)
        step_count = len(steps) if steps is not None else (instance.steps.count() if instance else 0)
        if new_status == ClearanceFlow.STATUS_PUBLISHED and step_count == 0:
            raise serializers.ValidationError({"steps": "Add at least one step before publishing."})

        if instance and steps is not None and instance.requests.exists():
            if _step_signature(steps) != _step_signature(list(instance.steps.all())):
                raise serializers.ValidationError({
                    "steps": "This flow has already been launched, so its steps can't change. "
                             "Close it and create a new flow instead."
                })
            attrs.pop("steps")
        return attrs

    def _write_steps(self, flow, steps):
        flow.steps.all().delete()
        for step in steps:
            step.pop("id", None)
            if step.get("desk") and step.get("linked_module", "none") == "none":
                step["linked_module"] = step["desk"].linked_module
            ClearanceFlowStep.objects.create(flow=flow, **step)

    @transaction.atomic
    def create(self, validated_data):
        steps = validated_data.pop("steps", [])
        programs = validated_data.pop("applies_to_programs", [])
        flow = ClearanceFlow.objects.create(created_by=self.context["request"].user, **validated_data)
        flow.applies_to_programs.set(programs)
        self._write_steps(flow, steps)
        return flow

    @transaction.atomic
    def update(self, instance, validated_data):
        steps = validated_data.pop("steps", None)
        programs = validated_data.pop("applies_to_programs", None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        if programs is not None:
            instance.applies_to_programs.set(programs)
        if steps is not None:
            self._write_steps(instance, steps)
        return instance


class ClearanceItemSerializer(serializers.ModelSerializer):
    title = serializers.CharField(source="display_title", read_only=True)
    # desk_name is kept (= title) for the mobile app and older screens.
    desk_name = serializers.CharField(source="display_title", read_only=True)
    desk_code = serializers.CharField(source="desk.code", read_only=True, default=None)
    desk_responsible_group = serializers.CharField(source="approver_group.name", read_only=True, default=None)
    approver_name = serializers.SerializerMethodField()
    instructions = serializers.CharField(source="step.instructions", read_only=True, default="")
    approver_type = serializers.CharField(source="step.approver_type", read_only=True, default="desk")
    cleared_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ClearanceItem
        fields = [
            "id", "request", "step", "step_order", "title", "desk", "desk_name", "desk_code",
            "desk_responsible_group", "approver", "approver_name", "approver_type", "offering",
            "instructions", "status", "remarks", "student_note", "resubmit_count", "reference_snapshot",
            "cleared_by", "cleared_by_name", "cleared_at", "created_at",
        ]
        read_only_fields = fields

    def get_approver_name(self, obj):
        if obj.approver_id:
            return _name(obj.approver)
        return obj.approver_group.name if obj.approver_group_id else None

    def get_cleared_by_name(self, obj):
        return _name(obj.cleared_by)


class ClearanceRequestSerializer(serializers.ModelSerializer):
    items = ClearanceItemSerializer(many=True, read_only=True)
    student_name = serializers.CharField(source="student.user.get_full_name", read_only=True)
    student_display_id = serializers.CharField(source="student.student_id", read_only=True)
    department_name = serializers.CharField(source="student.department.name", read_only=True, default=None)
    flow_name = serializers.SerializerMethodField()
    approval_mode = serializers.CharField(source="flow.approval_mode", read_only=True, default="parallel")
    term_name = serializers.CharField(source="term.name", read_only=True, default=None)
    academic_year_name = serializers.CharField(source="academic_year.name", read_only=True, default=None)
    received_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ClearanceRequest
        fields = [
            "id", "student", "student_name", "student_display_id", "department_name",
            "flow", "flow_name", "approval_mode", "cycle_type",
            "term", "term_name", "academic_year", "academic_year_name",
            "status", "generated_by", "items", "created_at", "completed_at",
            "submitted_at", "submission_note", "received_at", "received_by_name",
        ]

    def get_received_by_name(self, obj):
        return _name(obj.received_by) if obj.received_by_id else None

    def get_flow_name(self, obj):
        return obj.flow.name if obj.flow_id else obj.get_cycle_type_display()


class InboxItemSerializer(ClearanceItemSerializer):
    student_name = serializers.CharField(source="request.student.user.get_full_name", read_only=True)
    student_display_id = serializers.CharField(source="request.student.student_id", read_only=True)
    department_name = serializers.CharField(source="request.student.department.name", read_only=True, default=None)
    flow_name = serializers.SerializerMethodField()
    cycle_type = serializers.CharField(source="request.cycle_type", read_only=True)
    term_name = serializers.CharField(source="request.term.name", read_only=True, default=None)
    academic_year_name = serializers.CharField(source="request.academic_year.name", read_only=True, default=None)

    class Meta(ClearanceItemSerializer.Meta):
        fields = ClearanceItemSerializer.Meta.fields + [
            "student_name", "student_display_id", "department_name", "flow_name",
            "cycle_type", "term_name", "academic_year_name",
        ]
        read_only_fields = fields

    def get_flow_name(self, obj):
        return obj.request.flow.name if obj.request.flow_id else obj.request.get_cycle_type_display()


ITEM_RELATED = (
    "request__student__user", "request__student__department", "request__flow", "request__term",
    "request__academic_year", "step", "desk", "approver", "approver_group", "cleared_by",
)


