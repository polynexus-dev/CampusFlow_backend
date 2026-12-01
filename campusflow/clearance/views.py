from django.contrib.auth.models import User
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django_tenants.utils import get_tenant_model, schema_context
from rest_framework import status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from campusflow_app.models.academics import AcademicYear, Term
from campusflow_app.models.profile import StudentProfile
from campusflow_app.permissions import RequiresModule, is_college_admin, is_hm_or_above

from .models import (
    ClearanceDesk,
    ClearanceFlow,
    ClearanceItem,
    ClearanceRequest,
)
from .serializers import (
    CLEARANCE_ADMIN_PERMS,
    CLEARANCE_PERMS,
    ITEM_RELATED,
    ClearanceDeskSerializer,
    ClearanceFlowSerializer,
    ClearanceItemSerializer,
    ClearanceRequestSerializer,
    ClearanceSettingsSerializer,
    InboxItemSerializer,
    _can_manage_flow,
    _name,
    _student_of,
)
from .services import (
    ClearanceActionError,
    act_on_item,
    bulk_generate_clearance_requests,
    can_act_on_item,
    clearance_pdf,
    clearance_status,
    clearance_verification_path,
    create_request_for_flow,
    department_ids_led_by,
    ensure_default_flow,
    get_clearance_settings,
    is_clearance_overseer,
    items_assigned_to,
    launch_flow,
    receive_submission,
    refresh_snapshot,
    resolve_cycle,
    resubmit_item,
    submit_to_department,
)

# ─────────────────────────────────────────────────────────────────────────────
# Desks & cadence (College Admin)
# ─────────────────────────────────────────────────────────────────────────────

class ClearanceDeskViewSet(viewsets.ModelViewSet):
    """CRUD the per-college list of offices (Library, Hostel, Fees, ...)."""
    queryset = ClearanceDesk.objects.select_related("responsible_group").all()
    serializer_class = ClearanceDeskSerializer
    permission_classes = CLEARANCE_PERMS

    def get_permissions(self):
        # Reading the office list is needed by anyone building a flow; changing it is admin-only.
        perms = CLEARANCE_PERMS if self.request.method in ("GET", "HEAD", "OPTIONS") else CLEARANCE_ADMIN_PERMS
        return [permission() for permission in perms]

    def perform_destroy(self, instance):
        # Items and flow steps reference desks (PROTECT); deactivate instead.
        instance.is_active = False
        instance.save(update_fields=["is_active"])


class ClearanceSettingsView(APIView):
    """GET the cadence (anyone with the module). PATCH: College Admin only."""
    permission_classes = CLEARANCE_PERMS

    def get(self, request):
        return Response(ClearanceSettingsSerializer(get_clearance_settings()).data)

    def patch(self, request):
        if not is_college_admin(request.user):
            return Response({"error": "Only a College Admin can change the clearance cadence."}, status=status.HTTP_403_FORBIDDEN)
        serializer = ClearanceSettingsSerializer(get_clearance_settings(), data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


# ─────────────────────────────────────────────────────────────────────────────
# Flows (College Admin: college-wide + any; HOD: own department)
# ─────────────────────────────────────────────────────────────────────────────

class ClearanceFlowViewSet(viewsets.ModelViewSet):
    serializer_class = ClearanceFlowSerializer
    permission_classes = CLEARANCE_PERMS

    def get_queryset(self):
        user = self.request.user
        qs = (
            ClearanceFlow.objects.select_related("department", "created_by")
            .prefetch_related("steps__desk", "steps__approver_user", "applies_to_programs")
            .annotate(num_requests=Count("requests", distinct=True))
        )
        if is_clearance_overseer(user):
            pass
        elif department_ids_led_by(user):
            qs = qs.filter(Q(department__isnull=True) | Q(department_id__in=department_ids_led_by(user)))
        else:
            # Everyone else (approvers) may read published flows for context.
            qs = qs.filter(status=ClearanceFlow.STATUS_PUBLISHED)
        params = self.request.query_params
        if params.get("department"):
            qs = qs.filter(department_id=params["department"])
        if params.get("scope") == "college":
            qs = qs.filter(department__isnull=True)
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("purpose"):
            qs = qs.filter(purpose=params["purpose"])
        return qs.order_by("department__name", "name")

    def _require_builder(self):
        user = self.request.user
        if not (is_college_admin(user) or department_ids_led_by(user)):
            return Response(
                {"error": "Only a College Admin or a Department Head can build clearance flows."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def create(self, request, *args, **kwargs):
        if _student_of(request.user) is not None:
            return Response({"error": "Students can't build clearance flows."}, status=status.HTTP_403_FORBIDDEN)
        denied = self._require_builder()
        if denied:
            return denied
        response = super().create(request, *args, **kwargs)
        return self._send_on_publish(response, was_published=False)

    def update(self, request, *args, **kwargs):
        flow = self.get_object()
        if not _can_manage_flow(request.user, flow):
            return Response({"error": "You can't edit this flow."}, status=status.HTTP_403_FORBIDDEN)
        was_published = flow.status == ClearanceFlow.STATUS_PUBLISHED
        response = super().update(request, *args, **kwargs)
        return self._send_on_publish(response, was_published)

    def _send_on_publish(self, response, was_published):
        """
        Publishing sends the flow: every eligible student gets a request at
        once, so it shows under their Clearance without a separate Launch.
        Flows students apply for themselves (TC, final exit) are not pushed
        to everyone. Launch stays for late joiners or a narrower send.
        """
        if response.status_code >= 300 or was_published or response.data.get("status") != ClearanceFlow.STATUS_PUBLISHED:
            return response
        flow = ClearanceFlow.objects.get(pk=response.data["id"])
        if flow.allow_student_apply:
            return response
        term, academic_year, error = _cycle_from_payload(flow, {})
        if error:
            response.data["launched"] = {"created": 0, "skipped_existing": 0, "error": error.data["error"]}
            return response
        created, skipped = launch_flow(flow, term=term, academic_year=academic_year, generated_by=self.request.user)
        response.data["launched"] = {"created": created, "skipped_existing": skipped}
        response.data["request_count"] = created + skipped
        return response

    def destroy(self, request, *args, **kwargs):
        flow = self.get_object()
        if not _can_manage_flow(request.user, flow):
            return Response({"error": "You can't delete this flow."}, status=status.HTTP_403_FORBIDDEN)
        if flow.requests.exists():
            return Response(
                {"error": "This flow has requests. Close it instead, so their history is kept."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        flow.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ClearanceApproverCandidatesView(APIView):
    """GET /clearance/approver-candidates/?q= — staff to pick for a "specific person" step."""
    permission_classes = CLEARANCE_PERMS

    def get(self, request):
        if not (is_college_admin(request.user) or department_ids_led_by(request.user)):
            return Response({"error": "Only flow builders can search staff."}, status=status.HTTP_403_FORBIDDEN)
        q = (request.query_params.get("q") or "").strip()
        users = User.objects.filter(is_active=True, student_profile__isnull=True).exclude(groups__name="student")
        if q:
            users = users.filter(Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(username__icontains=q))
        users = users.prefetch_related("groups").order_by("first_name", "username")[:25]
        return Response([
            {"id": u.id, "name": _name(u), "role": next((g.name for g in u.groups.all()), None)}
            for u in users
        ])


def _cycle_from_payload(flow, data):
    """(term, academic_year, error_response) for a launch/apply payload."""
    if flow.purpose != ClearanceFlow.PURPOSE_PERIODIC:
        return None, None, None
    term = academic_year = None
    if data.get("term_id"):
        term = get_object_or_404(Term, pk=data["term_id"])
    if data.get("academic_year_id"):
        academic_year = get_object_or_404(AcademicYear, pk=data["academic_year_id"])
    term, academic_year = resolve_cycle(flow.purpose, term, academic_year)
    if term is None and academic_year is None:
        cadence = get_clearance_settings().cadence
        need = "term_id" if cadence == ClearanceSettings.CADENCE_SEMESTER_END else "academic_year_id"
        return None, None, Response(
            {"error": f"{need} is required: no current {'term' if need == 'term_id' else 'academic year'} is set."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return term, academic_year, None


class ClearanceFlowLaunchView(APIView):
    """
    POST /clearance/flows/<id>/launch/
    {term_id | academic_year_id (periodic only; defaults to current),
     department_id?, program_id?, semester?, student_ids?}
    Creates a request for every eligible student; existing ones are skipped.
    """
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        flow = get_object_or_404(ClearanceFlow, pk=pk)
        if not _can_manage_flow(request.user, flow):
            return Response({"error": "You can't launch this flow."}, status=status.HTTP_403_FORBIDDEN)
        if flow.status != ClearanceFlow.STATUS_PUBLISHED:
            return Response({"error": "Publish the flow before launching it."}, status=status.HTTP_400_BAD_REQUEST)

        term, academic_year, error = _cycle_from_payload(flow, request.data)
        if error:
            return error
        student_ids = request.data.get("student_ids") or None
        if student_ids is not None and not isinstance(student_ids, list):
            return Response({"error": "student_ids must be a list."}, status=status.HTTP_400_BAD_REQUEST)

        created, skipped = launch_flow(
            flow, term=term, academic_year=academic_year, generated_by=request.user,
            department_id=request.data.get("department_id") or None,
            program_id=request.data.get("program_id") or None,
            semester=request.data.get("semester") or None,
            student_ids=student_ids,
        )
        return Response({"created": created, "skipped_existing": skipped}, status=status.HTTP_201_CREATED)


class ClearanceFlowProgressView(APIView):
    """GET /clearance/flows/<id>/progress/?term=&academic_year= — where students are stuck."""
    permission_classes = CLEARANCE_PERMS

    def get(self, request, pk):
        flow = get_object_or_404(ClearanceFlow, pk=pk)
        if not (_can_manage_flow(request.user, flow) or is_clearance_overseer(request.user)):
            return Response({"error": "You can't view this flow's progress."}, status=status.HTTP_403_FORBIDDEN)

        requests_qs = ClearanceRequest.objects.filter(flow=flow)
        if request.query_params.get("term"):
            requests_qs = requests_qs.filter(term_id=request.query_params["term"])
        if request.query_params.get("academic_year"):
            requests_qs = requests_qs.filter(academic_year_id=request.query_params["academic_year"])
        by_status = dict(requests_qs.values_list("status").annotate(n=Count("id")))

        items = ClearanceItem.objects.filter(request__in=requests_qs)
        steps = []
        for step in flow.steps.all():
            counts = dict(items.filter(step=step).values_list("status").annotate(n=Count("id")))
            steps.append({
                "step_id": step.id, "order": step.order, "title": step.title,
                "approver_type": step.approver_type,
                "waiting": counts.get("waiting", 0), "pending": counts.get("pending", 0),
                "rejected": counts.get("rejected", 0), "cleared": counts.get("cleared", 0),
            })
        approvers = (
            items.filter(status=ClearanceItem.STATUS_PENDING)
            .values("approver__first_name", "approver__last_name", "approver__username", "approver_group__name")
            .annotate(pending=Count("id")).order_by("-pending")[:15]
        )
        return Response({
            "flow": flow.id,
            "total": sum(by_status.values()),
            "cleared": by_status.get("cleared", 0),
            "pending": by_status.get("pending", 0),
            "rejected": by_status.get("rejected", 0),
            "steps": steps,
            "pending_by_approver": [
                {
                    "approver": (f"{a['approver__first_name']} {a['approver__last_name']}".strip()
                                 or a["approver__username"] or a["approver_group__name"] or "Unassigned"),
                    "pending": a["pending"],
                }
                for a in approvers
            ],
        })


class ClearanceFlowApplyView(APIView):
    """POST /clearance/flows/<id>/apply/ — a student starts a flow that allows it."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        student = _student_of(request.user)
        if student is None:
            return Response({"error": "Only a student can apply."}, status=status.HTTP_403_FORBIDDEN)
        flow = get_object_or_404(ClearanceFlow, pk=pk)
        if flow.status != ClearanceFlow.STATUS_PUBLISHED or not flow.allow_student_apply or not flow.applies_to(student):
            return Response({"error": "This clearance isn't open for you to apply."}, status=status.HTTP_400_BAD_REQUEST)
        term, academic_year, error = _cycle_from_payload(flow, {})
        if error:
            return error
        request_obj, created = create_request_for_flow(
            flow, student, term=term, academic_year=academic_year, generated_by=request.user,
        )
        if not created:
            return Response(
                {"error": "You have already applied for this clearance.", "request_id": request_obj.id},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(ClearanceRequestSerializer(request_obj).data, status=status.HTTP_201_CREATED)


class MyClearanceFlowsView(APIView):
    """GET /clearance/me/flows/ — flows a student may apply to themselves."""
    permission_classes = CLEARANCE_PERMS

    def get(self, request):
        student = _student_of(request.user)
        if student is None:
            return Response({"error": "Only a student account has clearance flows."}, status=status.HTTP_403_FORBIDDEN)
        flows = ClearanceFlow.objects.filter(
            status=ClearanceFlow.STATUS_PUBLISHED, allow_student_apply=True,
        ).filter(Q(department__isnull=True) | Q(department_id=student.department_id)).prefetch_related("applies_to_programs")
        applied = set(ClearanceRequest.objects.filter(student=student).values_list("flow_id", flat=True))
        return Response([
            {
                "id": f.id, "name": f.name, "description": f.description, "purpose": f.purpose,
                "department_name": f.department.name if f.department_id else None,
                "already_applied": f.id in applied,
            }
            for f in flows if f.applies_to(student)
        ])


# ─────────────────────────────────────────────────────────────────────────────
# Requests
# ─────────────────────────────────────────────────────────────────────────────

class ClearanceRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """
    A student sees their own; an overseer (Admin/Principal) everything; an HOD
    their department's; any other approver the requests that have an item
    routed to them. Filters: department, term, status, cycle_type, flow, q.
    """
    serializer_class = ClearanceRequestSerializer
    permission_classes = CLEARANCE_PERMS

    def get_queryset(self):
        user = self.request.user
        qs = (
            ClearanceRequest.objects
            .select_related("student__user", "student__department", "term", "academic_year", "flow")
            .prefetch_related("items__desk", "items__step", "items__approver", "items__approver_group", "items__cleared_by")
            .order_by("-created_at")
        )
        student = _student_of(user)
        if student is not None:
            return qs.filter(student=student)

        if not is_clearance_overseer(user):
            led = department_ids_led_by(user)
            mine = Q(items__in=items_assigned_to(user))
            qs = qs.filter(Q(student__department_id__in=led) | mine if led else mine).distinct()

        params = self.request.query_params
        if params.get("department"):
            qs = qs.filter(student__department_id=params["department"])
        if params.get("term"):
            qs = qs.filter(term_id=params["term"])
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("cycle_type"):
            qs = qs.filter(cycle_type=params["cycle_type"])
        if params.get("flow"):
            qs = qs.filter(flow_id=params["flow"])
        if params.get("q"):
            q = params["q"].strip()
            qs = qs.filter(
                Q(student__student_id__icontains=q) | Q(student__user__first_name__icontains=q)
                | Q(student__user__last_name__icontains=q)
            )
        return qs


class ClearanceBulkGenerateView(APIView):
    """Legacy: launch the college-wide default periodic flow. Prefer flows/<id>/launch/."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request):
        if not (is_college_admin(request.user) or is_hm_or_above(request.user)):
            return Response(
                {"error": "Only a College Admin or HOD can generate clearance requests."},
                status=status.HTTP_403_FORBIDDEN,
            )
        flow = ensure_default_flow(ClearanceFlow.PURPOSE_PERIODIC)
        term, academic_year, error = _cycle_from_payload(flow, request.data)
        if error:
            return error
        created, skipped = bulk_generate_clearance_requests(
            term=term, academic_year=academic_year,
            department_id=request.data.get("department_id"), generated_by=request.user,
        )
        return Response({"created": created, "skipped_existing": skipped}, status=status.HTTP_201_CREATED)


class FinalExitClearanceRequestView(APIView):
    """Legacy: start the college-wide final-exit flow for one student (or yourself)."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request):
        student_profile = _student_of(request.user)
        student_id = request.data.get("student_id")
        if student_profile is not None and not student_id:
            student = student_profile
        elif is_college_admin(request.user) or is_hm_or_above(request.user):
            if not student_id:
                return Response({"error": "student_id is required."}, status=status.HTTP_400_BAD_REQUEST)
            student = get_object_or_404(StudentProfile, pk=student_id)
        else:
            return Response(
                {"error": "Only a student (for themself) or a College Admin/HOD can request final-exit clearance."},
                status=status.HTTP_403_FORBIDDEN,
            )
        flow = ensure_default_flow(ClearanceFlow.PURPOSE_FINAL_EXIT)
        if student_profile is not None and not flow.allow_student_apply:
            return Response({"error": "Final-exit clearance is started by the college office."}, status=status.HTTP_403_FORBIDDEN)
        request_obj, created = create_request_for_flow(flow, student, generated_by=request.user)
        if not created:
            return Response(
                {"error": "A final-exit clearance request already exists for this student.", "request_id": request_obj.id},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(ClearanceRequestSerializer(request_obj).data, status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
# Approver inbox & item actions
# ─────────────────────────────────────────────────────────────────────────────

class ClearanceInboxView(APIView):
    """
    GET /clearance/inbox/?status=pending|rejected|cleared|all&flow=&q=
    The items routed to me (my role's desk, my subjects, my mentees, my HOD steps).
    """
    permission_classes = CLEARANCE_PERMS

    def get(self, request):
        qs = items_assigned_to(request.user).select_related(*ITEM_RELATED).order_by("created_at")
        wanted = request.query_params.get("status", ClearanceItem.STATUS_PENDING)
        if wanted != "all":
            qs = qs.filter(status=wanted)
        if request.query_params.get("flow"):
            qs = qs.filter(request__flow_id=request.query_params["flow"])
        if request.query_params.get("q"):
            q = request.query_params["q"].strip()
            qs = qs.filter(
                Q(request__student__student_id__icontains=q) | Q(request__student__user__first_name__icontains=q)
                | Q(request__student__user__last_name__icontains=q)
            )
        return Response(InboxItemSerializer(qs[:500], many=True).data)


class ClearanceInboxSummaryView(APIView):
    """GET /clearance/inbox/summary/ — counts for the dashboard card."""
    permission_classes = [IsAuthenticated, RequiresModule("clearance")]

    def get(self, request):
        if _student_of(request.user) is not None:
            return Response({"pending": 0, "rejected": 0})
        counts = dict(items_assigned_to(request.user).values_list("status").annotate(n=Count("id")))
        return Response({"pending": counts.get("pending", 0), "rejected": counts.get("rejected", 0)})


def _can_view_item(user, item):
    student = _student_of(user)
    if student is not None:
        return item.request.student_id == student.pk
    return can_act_on_item(user, item)


class ClearanceItemDetailView(APIView):
    """GET /clearance/items/<id>/ — the item, its history, the rest of the request; dues refreshed."""
    permission_classes = CLEARANCE_PERMS

    def get(self, request, pk):
        item = get_object_or_404(ClearanceItem.objects.select_related(*ITEM_RELATED), pk=pk)
        if not _can_view_item(request.user, item):
            return Response({"error": "You can't view this item."}, status=status.HTTP_403_FORBIDDEN)
        if _student_of(request.user) is None and item.status == ClearanceItem.STATUS_PENDING:
            refresh_snapshot(item)
        data = InboxItemSerializer(item).data
        data["can_act"] = item.status == ClearanceItem.STATUS_PENDING and can_act_on_item(request.user, item)
        data["history"] = [
            {"action": log.action, "by": _name(log.actor), "remarks": log.remarks, "at": log.created_at}
            for log in item.logs.select_related("actor")
        ]
        data["request_items"] = [
            {"id": i.id, "title": i.display_title, "status": i.status, "step_order": i.step_order}
            for i in item.request.items.select_related("desk")
        ]
        return Response(data)


def _act(request, pk, decision):
    item = get_object_or_404(ClearanceItem.objects.select_related(*ITEM_RELATED), pk=pk)
    if not can_act_on_item(request.user, item):
        return Response(
            {"error": "You are not authorized to act on this clearance item."},
            status=status.HTTP_403_FORBIDDEN,
        )
    try:
        item = act_on_item(item, request.user, decision, (request.data.get("remarks") or "").strip())
    except ClearanceActionError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(ClearanceItemSerializer(item).data, status=status.HTTP_200_OK)


class ClearanceItemClearView(APIView):
    """POST /clearance/items/<id>/clear/"""
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        return _act(request, pk, ClearanceItem.STATUS_CLEARED)


class ClearanceItemRejectView(APIView):
    """POST /clearance/items/<id>/reject/ — remarks required."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        return _act(request, pk, ClearanceItem.STATUS_REJECTED)


class ClearanceItemResubmitView(APIView):
    """POST /clearance/items/<id>/resubmit/ {note} — the student, after fixing a rejected step."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        item = get_object_or_404(ClearanceItem.objects.select_related(*ITEM_RELATED), pk=pk)
        student = _student_of(request.user)
        if student is None or item.request.student_id != student.pk:
            return Response({"error": "Only the student can resubmit their own item."}, status=status.HTTP_403_FORBIDDEN)
        try:
            item = resubmit_item(item, request.user, (request.data.get("note") or "").strip())
        except ClearanceActionError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ClearanceItemSerializer(item).data)


# ─────────────────────────────────────────────────────────────────────────────
# Eligibility & certificate
# ─────────────────────────────────────────────────────────────────────────────

def _clearance_status_response(student, request):
    cycle_type = request.query_params.get("cycle", ClearanceFlow.PURPOSE_PERIODIC)
    term_id = request.query_params.get("term")
    term = get_object_or_404(Term, pk=term_id) if term_id else None

    is_cleared, requests, missing = clearance_status(student, cycle_type, term=term)
    blocking = [r for r in requests if r.status != ClearanceRequest.STATUS_CLEARED]
    primary = blocking[0] if blocking else (max(requests, key=lambda r: r.created_at) if requests else None)
    return Response({
        "is_cleared": is_cleared,
        "cycle_type": cycle_type,
        "request": ClearanceRequestSerializer(primary).data if primary else None,
        "requests": ClearanceRequestSerializer(requests, many=True).data,
        "not_started_flows": [{"id": f.id, "name": f.name} for f in missing],
    }, status=status.HTTP_200_OK)


def _clearance_certificate_response(student):
    is_cleared, requests, _ = clearance_status(student, ClearanceFlow.PURPOSE_FINAL_EXIT)
    if not is_cleared or not requests:
        return Response(
            {"error": "No fully-cleared final-exit clearance found for this student."},
            status=status.HTTP_404_NOT_FOUND,
        )
    items = ClearanceItem.objects.filter(request__in=requests).select_related("desk", "cleared_by").order_by("request_id", "step_order", "id")
    return Response({
        "student_id": student.student_id,
        "student_name": student.user.get_full_name() or student.user.username,
        "department": student.department.name if student.department else None,
        "cleared_on": max(r.completed_at for r in requests if r.completed_at) if any(r.completed_at for r in requests) else None,
        "desks": [
            {
                "desk": item.display_title,
                "cleared_by": _name(item.cleared_by),
                "cleared_at": item.cleared_at,
                "remarks": item.remarks,
            }
            for item in items
        ],
    }, status=status.HTTP_200_OK)


class StudentClearanceStatusView(APIView):
    """GET /clearance/students/<id>/status/?cycle=periodic&term=<id> — a student may only view their own."""
    permission_classes = [IsAuthenticated, RequiresModule("clearance")]

    def get(self, request, pk):
        student = get_object_or_404(StudentProfile, pk=pk)
        requester_profile = _student_of(request.user)
        if requester_profile is not None and requester_profile.pk != student.pk:
            return Response({"error": "You can only view your own clearance status."}, status=status.HTTP_403_FORBIDDEN)
        return _clearance_status_response(student, request)


class ClearanceCertificateView(APIView):
    """GET /clearance/students/<id>/certificate/ — once final-exit clearance is complete."""
    permission_classes = [IsAuthenticated, RequiresModule("clearance")]

    def get(self, request, pk):
        student = get_object_or_404(StudentProfile, pk=pk)
        requester_profile = _student_of(request.user)
        if requester_profile is not None and requester_profile.pk != student.pk:
            return Response({"error": "You can only view your own certificate."}, status=status.HTTP_403_FORBIDDEN)
        return _clearance_certificate_response(student)


class MyClearanceStatusView(APIView):
    """GET /clearance/me/status/?cycle=periodic&term=<id>"""
    permission_classes = [IsAuthenticated, RequiresModule("clearance")]

    def get(self, request):
        student = _student_of(request.user)
        if student is None:
            return Response({"error": "Only a student account has a clearance status."}, status=status.HTTP_403_FORBIDDEN)
        return _clearance_status_response(student, request)


class MyClearanceCertificateView(APIView):
    """GET /clearance/me/certificate/"""
    permission_classes = [IsAuthenticated, RequiresModule("clearance")]

    def get(self, request):
        student = _student_of(request.user)
        if student is None:
            return Response({"error": "Only a student account has a clearance certificate."}, status=status.HTTP_403_FORBIDDEN)
        return _clearance_certificate_response(student)


# ─────────────────────────────────────────────────────────────────────────────
# No-Dues PDF, submission to the department, public verification
# ─────────────────────────────────────────────────────────────────────────────

REQUEST_RELATED = ("student__user", "student__department", "flow", "term", "academic_year", "received_by")


def _can_handle_submission(user, request_obj):
    """The student's HOD, or a College Admin / Principal."""
    return is_clearance_overseer(user) or request_obj.student.department_id in department_ids_led_by(user)


class ClearanceRequestPdfView(APIView):
    """GET /clearance/requests/<id>/pdf/ — the No-Dues PDF, only once every step is cleared."""
    permission_classes = CLEARANCE_PERMS

    def get(self, request, pk):
        request_obj = get_object_or_404(ClearanceRequest.objects.select_related(*REQUEST_RELATED), pk=pk)
        student = _student_of(request.user)
        if student is not None:
            if request_obj.student_id != student.pk:
                return Response({"error": "You can only download your own clearance."}, status=status.HTTP_403_FORBIDDEN)
        elif not _can_handle_submission(request.user, request_obj):
            return Response({"error": "You can't download this clearance."}, status=status.HTTP_403_FORBIDDEN)
        if request_obj.status != ClearanceRequest.STATUS_CLEARED:
            return Response(
                {"error": "The No-Dues PDF is available once every step is cleared."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        verify_url = request.build_absolute_uri(clearance_verification_path(request_obj))
        response = HttpResponse(clearance_pdf(request_obj, verify_url), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="NoDues_{request_obj.student.student_id}_{request_obj.id}.pdf"'
        return response


class ClearanceRequestSubmitView(APIView):
    """POST /clearance/requests/<id>/submit/ {note} — the student submits their cleared No-Dues to their department."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        request_obj = get_object_or_404(ClearanceRequest.objects.select_related(*REQUEST_RELATED), pk=pk)
        student = _student_of(request.user)
        if student is None or request_obj.student_id != student.pk:
            return Response({"error": "Only the student can submit their own No-Dues."}, status=status.HTTP_403_FORBIDDEN)
        try:
            submit_to_department(request_obj, request.user, (request.data.get("note") or "").strip())
        except ClearanceActionError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ClearanceRequestSerializer(request_obj).data)


class ClearanceSubmissionsView(APIView):
    """
    GET /clearance/submissions/?status=waiting|received|all&q=
    No-Dues submitted by students: an HOD sees their department's, an overseer all.
    """
    permission_classes = CLEARANCE_PERMS

    def get(self, request):
        qs = (
            ClearanceRequest.objects.filter(submitted_at__isnull=False)
            .select_related(*REQUEST_RELATED)
            .prefetch_related("items__desk", "items__step", "items__approver", "items__approver_group", "items__cleared_by")
            .order_by("-submitted_at")
        )
        if not is_clearance_overseer(request.user):
            led = department_ids_led_by(request.user)
            if not led:
                return Response({"error": "Only a Department Head or College Admin receives No-Dues."}, status=status.HTTP_403_FORBIDDEN)
            qs = qs.filter(student__department_id__in=led)
        wanted = request.query_params.get("status", "waiting")
        if wanted == "waiting":
            qs = qs.filter(received_at__isnull=True)
        elif wanted == "received":
            qs = qs.filter(received_at__isnull=False)
        if request.query_params.get("q"):
            q = request.query_params["q"].strip()
            qs = qs.filter(
                Q(student__student_id__icontains=q) | Q(student__user__first_name__icontains=q)
                | Q(student__user__last_name__icontains=q)
            )
        return Response(ClearanceRequestSerializer(qs[:500], many=True).data)


class ClearanceRequestReceiveView(APIView):
    """POST /clearance/requests/<id>/receive/ — the department confirms it has the No-Dues."""
    permission_classes = CLEARANCE_PERMS

    def post(self, request, pk):
        request_obj = get_object_or_404(ClearanceRequest.objects.select_related(*REQUEST_RELATED), pk=pk)
        if not _can_handle_submission(request.user, request_obj):
            return Response({"error": "Only the student's HOD or a College Admin can receive this."}, status=status.HTTP_403_FORBIDDEN)
        try:
            receive_submission(request_obj, request.user)
        except ClearanceActionError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ClearanceRequestSerializer(request_obj).data)


class ClearanceVerifyView(APIView):
    """
    GET /clearance/verify/<schema>/<token>/ — no login. What someone sees after
    scanning the QR on a No-Dues PDF: enough to confirm it is genuine.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, schema, token):
        tenant = get_tenant_model().objects.filter(schema_name=schema, is_active=True).first()
        if tenant is None or schema == "public":
            return Response({"valid": False, "error": "Clearance not found."}, status=status.HTTP_404_NOT_FOUND)
        with schema_context(schema):
            request_obj = (
                ClearanceRequest.objects.select_related("student__user", "student__department", "flow")
                .filter(verification_token=token).first()
            )
            if request_obj is None:
                return Response({"valid": False, "error": "Clearance not found."}, status=status.HTTP_404_NOT_FOUND)
            student = request_obj.student
            cleared = request_obj.status == ClearanceRequest.STATUS_CLEARED
            return Response({
                "valid": cleared,
                "status": "cleared" if cleared else "no longer cleared",
                "institution": tenant.name,
                "clearance": request_obj.flow.name if request_obj.flow_id else request_obj.get_cycle_type_display(),
                "student_name": student.user.get_full_name() or student.user.username,
                "student_id": student.student_id,
                "department": student.department.name if student.department_id else None,
                "cleared_on": request_obj.completed_at,
            })
