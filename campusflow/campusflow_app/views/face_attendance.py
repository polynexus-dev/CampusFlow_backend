import base64
import logging
import secrets
import numpy as np
from celery.exceptions import TimeoutError as CeleryTimeoutError
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.shortcuts import get_object_or_404
from datetime import timedelta
from ..demo_guard import is_demo_tenant
from ..utils import calculate_distance
from ..models.attendance_session import AttendanceSession
from ..models.manual_attendance_request import ManualAttendanceRequest
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from django.conf import settings as django_settings

from ..face_utils import (
    blend_embedding,
    compare_embeddings,
    extract_embedding_with_pose,
)
from ..tasks import run_face_pipeline
from ..models.face_embedding import FaceEmbedding, FaceEmbeddingSample
from ..models.attendance_log import FaceAttendanceLog
from ..models.lecture import Lecture
from ..models.location import Location
from ..models.attendance import Attendance
from ..models.profile import StudentProfile
from ..permissions import RequiresModule
from ..serializers import (
    FaceRegistrationSerializer,
    MarkAttendanceSerializer,
    StaffMarkAttendanceSerializer,
    FaceAttendanceLogSerializer,
    AttendanceResultSerializer,
)

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# Permissions
# ──────────────────────────────────────────────────────────────────────────────
class IsStudent(permissions.BasePermission):
    """Allow access only to users with a student profile."""

    def has_permission(self, request, view):
        return (
            request.user.is_authenticated
            and hasattr(request.user, "student_profile")
        )


class IsFacultyOrHOD(permissions.BasePermission):
    """Allow access to Faculty or Department Head (HOD) users."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        if hasattr(user, "teaching_staff_profile") or hasattr(user, "department_head_profile"):
            return True
        return user.groups.filter(name__in=["Faculty", "Department Head"]).exists()


class IsStudentOrStaff(permissions.BasePermission):
    """Allow access to Students, Faculty, or Department Heads."""

    def has_permission(self, request, view):
        return IsStudent().has_permission(request, view) or IsFacultyOrHOD().has_permission(request, view)


# ──────────────────────────────────────────────────────────────────────────────
# Face Registration (3-Angle Upload)
# ──────────────────────────────────────────────────────────────────────────────
class FaceRegistrationView(APIView):
    """
    POST /api/register-face/ (and POST /api/staff/register-face/)

    Accept three face images (front, left, right), extract ArcFace
    embeddings, and store them in the database for Students, Faculty, or HOD.
    """

    permission_classes = [IsStudentOrStaff, RequiresModule("attendance")]

    @transaction.atomic
    def post(self, request):
        # ── Enforce Biometric Consent Check under DPDP Act ──
        consent_given = request.data.get("biometric_consent_given")
        if consent_given not in [True, "true", "True", 1, "1"]:
            return Response(
                {"error": "Biometric consent is required under the DPDP Act, 2023 to enroll and process face templates."},
                status=status.HTTP_400_BAD_REQUEST
            )

        serializer = FaceRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        student = getattr(request.user, "student_profile", None)
        staff_profile = getattr(request.user, "teaching_staff_profile", None)
        hod_profile = getattr(request.user, "department_head_profile", None)

        if not student and not staff_profile and not hod_profile and not IsFacultyOrHOD().has_permission(request, self):
            return Response(
                {"error": "User profile not found. Please register profile first."},
                status=status.HTTP_404_NOT_FOUND,
            )

        angles = ["front", "left", "right"]
        results = {}
        errors = []

        for angle in angles:
            image_file = serializer.validated_data[angle]
            image_bytes = image_file.read()

            try:
                embedding, yaw, pitch, roll = extract_embedding_with_pose(image_bytes)
            except ValueError as e:
                errors.append({"angle": angle, "error": str(e)})
                continue

            if yaw is not None:
                logger.info(
                    "POSE LOG | angle=%-5s | yaw=%+6.1f° pitch=%+5.1f° roll=%+5.1f°",
                    angle, yaw, pitch or 0.0, roll or 0.0,
                )

            if student:
                FaceEmbedding.objects.update_or_create(
                    student=student,
                    angle=angle,
                    defaults={"embedding": embedding.tolist()},
                )
            else:
                FaceEmbedding.objects.update_or_create(
                    user=request.user,
                    angle=angle,
                    defaults={"embedding": embedding.tolist()},
                )
            results[angle] = "✓ Embedding stored"

        if errors:
            # transaction.atomic rolls back database updates if view returns error status
            transaction.set_rollback(True)
            return Response(
                {
                    "error": "Face registration partially failed.",
                    "details": errors,
                    "successful": results,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if student:
            student.is_face_registered = True
            student.save(update_fields=["is_face_registered"])
        if staff_profile:
            staff_profile.is_face_registered = True
            staff_profile.save(update_fields=["is_face_registered"])
        if hod_profile:
            hod_profile.is_face_registered = True
            hod_profile.save(update_fields=["is_face_registered"])

        # ── Log the explicit Biometric Consent event ──
        from ..models.face_embedding import BiometricConsentLog
        from ipware import get_client_ip
        ip_addr, _ = get_client_ip(request)
        BiometricConsentLog.objects.create(
            student=student,
            user=None if student else request.user,
            consent_given=True,
            consent_version="v1.0",
            ip_address=ip_addr,
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:500]
        )

        logger.info(
            "Face registration complete and consent logged for %s (user_id=%d)",
            student.student_id if student else request.user.username,
            request.user.id,
        )

        return Response(
            {
                "message": "Face registration successful. All 3 angles stored and biometric consent logged.",
                "angles": results,
            },
            status=status.HTTP_201_CREATED,
        )


# ──────────────────────────────────────────────────────────────────────────────
# Liveness Challenge
# ──────────────────────────────────────────────────────────────────────────────
_CHALLENGE_TYPES = ["blink", "nod", "turn_left", "turn_right"]
_CHALLENGE_TTL   = 300  # seconds (5 minutes)


class LivenessChallengeView(APIView):
    """
    GET /api/liveness-challenge/

    Issue a random, single-use liveness challenge for the upcoming attendance capture.
    """

    permission_classes = [IsStudentOrStaff, RequiresModule("attendance")]

    def get(self, request):
        challenge_type = secrets.choice(_CHALLENGE_TYPES)
        challenge_id   = secrets.token_urlsafe(32)
        cache.set(f"liveness:{challenge_id}", challenge_type, timeout=_CHALLENGE_TTL)

        student = getattr(request.user, "student_profile", None)
        actor = student.student_id if student else request.user.username
        logger.info(
            "Liveness challenge issued — user=%s, type=%s, id=%s",
            actor,
            challenge_type,
            challenge_id,
        )
        return Response({"challenge_id": challenge_id, "challenge_type": challenge_type})


# ──────────────────────────────────────────────────────────────────────────────
# Attendance Verification
# ──────────────────────────────────────────────────────────────────────────────
class MarkAttendanceView(APIView):
    """
    POST /api/mark-attendance/

    Accept a live selfie photo and lecture ID. Extract the face embedding,
    run liveness checks, compare against stored embeddings, and record
    the attendance log.
    """

    permission_classes = [IsStudent, RequiresModule("attendance")]

    def post(self, request):
        serializer = MarkAttendanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        lecture_id         = serializer.validated_data["lecture_id"]
        photo              = serializer.validated_data["photo"]
        photo_bytes        = photo.read()
        photo_prev         = serializer.validated_data.get("photo_prev")
        photo_prev_bytes   = photo_prev.read() if photo_prev else None
        challenge_id       = serializer.validated_data["challenge_id"]
        latitude           = serializer.validated_data["latitude"]
        longitude          = serializer.validated_data["longitude"]
        verification_token = serializer.validated_data.get("verification_token")
        device_id          = serializer.validated_data.get("device_id") or request.data.get("device_id")

        # ── Validate student profile ──────────────────────────────────────
        try:
            student = request.user.student_profile
        except StudentProfile.DoesNotExist:
            return Response(
                {"error": "Student profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not student.is_face_registered:
            return Response(
                {"error": "Face not registered. Please complete face registration first."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ── Validate lecture ──────────────────────────────────────────────
        try:
            lecture = Lecture.objects.get(id=lecture_id)
        except Lecture.DoesNotExist:
            return Response(
                {"error": "Lecture not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # ── Validate active session window (Bypassed for Demo Tenant) ───────
        is_demo = is_demo_tenant() or connection.schema_name == 'demo'

        if not is_demo:
            session = AttendanceSession.objects.filter(lecture=lecture).first()
            if not session or not session.is_active:
                return Response(
                    {"error": "Attendance window is not active. Please wait for the lecturer to start the attendance period."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            elapsed = timezone.now() - session.started_at
            limit = timedelta(minutes=session.duration_minutes)
            if elapsed > limit:
                session.is_active = False
                session.save()
                return Response(
                    {"error": "Attendance window has expired. Please request manual attendance from the lecturer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # ── Check for duplicate attendance ─────────────────────────────────
        if Attendance.objects.filter(user=request.user, lecture=lecture).exists():
            return Response(
                {"error": "Attendance already marked for this lecture."},
                status=status.HTTP_409_CONFLICT,
            )

        # ── Step 0a: Require Step 2 code-verification token ───────────────
        code_cache_key = f"att_code_verified:{request.user.id}:{lecture.id}"
        verified_code_data = cache.get(code_cache_key)
        if not verified_code_data or not verification_token or verified_code_data.get("token") != verification_token:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "message": "Lecture code verification missing or expired. Please verify the code via /api/attendance/lecture-checkin/ first.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ── Step 0b: Enforce 10m geofence ─────────────────────────────────
        if lecture.latitude is None or lecture.longitude is None:
            return Response(
                {"error": "This lecture does not have a geofence set by the faculty yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_radius = lecture.geofence_radius_m or 10
        distance = calculate_distance(
            float(latitude), float(longitude),
            float(lecture.latitude), float(lecture.longitude),
        )
        if distance > allowed_radius:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "message": f"Geofence validation failed. You are {distance:.2f}m away from the classroom center.",
                    "distance_meters": round(distance, 2),
                    "allowed_radius_meters": allowed_radius,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # ── Step 1: Validate challenge token (single-use) ─────────────────
        # Consumed up front (before the CPU pipeline runs) so a single
        # challenge can't be replayed across retries — this already matched
        # the pre-existing behavior for motion-check failures, so client
        # retry flows already fetch a fresh challenge after any failed
        # attempt.
        challenge_type = cache.get(f"liveness:{challenge_id}")
        if not challenge_type:
            logger.warning(
                "CHALLENGE INVALID — student=%s, challenge_id=%s",
                student.student_id, challenge_id,
            )
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": "Liveness challenge expired or already used. Please try again.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        cache.delete(f"liveness:{challenge_id}")

        # ── Step 2: Liveness + motion + embedding extraction ──────────────
        # Runs as one Celery task on a separate worker pool instead of
        # inline on this request thread — this is the CPU-bound (InsightFace
        # inference) part of the pipeline, and the thing most likely to back
        # up under a morning attendance-rush burst. The HTTP contract is
        # unchanged: we still block for the result, just off-process.
        photo_b64 = base64.b64encode(photo_bytes).decode("ascii")
        photo_prev_b64 = base64.b64encode(photo_prev_bytes).decode("ascii") if photo_prev_bytes else None
        try:
            pipeline_result = run_face_pipeline.delay(
                photo_b64, photo_prev_b64, challenge_type,
            ).get(timeout=django_settings.FACE_PIPELINE_TASK_TIMEOUT)
        except CeleryTimeoutError:
            logger.error(
                "Face pipeline task timed out — student=%s, lecture=%d",
                student.student_id, lecture.id,
            )
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": (
                        "Attendance verification is taking longer than usual due to "
                        "high load. Please try again, or ask your lecturer to mark "
                        "you manually."
                    ),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if not pipeline_result["liveness_passed"]:
            logger.warning(
                "Liveness FAILED — student=%s, lecture=%d, reason=%s",
                student.student_id, lecture.id, pipeline_result["liveness_msg"],
            )
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": f"Liveness check failed: {pipeline_result['liveness_msg']}",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not pipeline_result["motion_ok"]:
            logger.warning(
                "Motion liveness FAILED — student=%s, lecture=%d, reason=%s",
                student.student_id, lecture.id, pipeline_result["motion_msg"],
            )
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": f"Liveness check failed: {pipeline_result['motion_msg']}",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        motion_score = pipeline_result.get("motion_score", 0.0)
        logger.info(
            "Motion liveness OK — student=%s, challenge=%s, score=%.3f",
            student.student_id, challenge_type, motion_score,
        )

        if pipeline_result["embedding_error"]:
            return Response(
                {"error": pipeline_result["embedding_error"]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        live_embedding = np.array(pipeline_result["embedding"], dtype=np.float32)

        # ── Step 5: Retrieve stored embeddings ────────────────────────────
        stored_records = list(FaceEmbedding.objects.filter(student=student))
        stored_embeddings = [
            np.array(record.embedding, dtype=np.float32)
            for record in stored_records
        ]

        if not stored_embeddings:
            return Response(
                {"error": "No stored face embeddings found. Please re-register."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ── Step 6: Compare embeddings ────────────────────────────────────
        is_match, best_score, best_index = compare_embeddings(live_embedding, stored_embeddings)

        # ── Step 7: Record result ─────────────────────────────────────────
        is_verified = is_match  # liveness/motion already confirmed above (else we'd have returned)

        # ── Step 7b: Adaptive template learning ───────────────────────────
        # Only very confident, already-verified matches are allowed to nudge
        # the stored template — this bounds how much any single capture can
        # move it and keeps a spoofed/borderline match from poisoning it.
        if is_verified and django_settings.FACE_ADAPTIVE_LEARNING_ENABLED:
            self._adapt_template(
                stored_records[best_index], live_embedding, best_score, student,
            )

        with transaction.atomic():
            FaceAttendanceLog.objects.update_or_create(
                student=student,
                lecture=lecture,
                defaults={
                    "confidence_score": best_score,
                    "is_verified": is_verified,
                    "liveness_passed": True,
                },
            )

            if is_verified:
                # Consume the Step 2 code-verification token (single-use)
                cache.delete(code_cache_key)
                # Also create standard attendance check-in record
                resolved_device_id = device_id or verified_code_data.get("device_id") or "Face Verification"
                Attendance.objects.get_or_create(
                    user=request.user,
                    lecture=lecture,
                    defaults={
                        "device_id": resolved_device_id,
                        "is_geofence_valid": True,
                        "verification_method": "face_geofence"
                    }
                )
                message = f"Attendance verified successfully (confidence: {best_score:.2%})."
                resp_status = status.HTTP_200_OK
            else:
                message = (
                    f"Face verification failed (confidence: {best_score:.2%}). "
                    "The photo does not match the registered face."
                )
                resp_status = status.HTTP_400_BAD_REQUEST

        logger.info(
            "Attendance attempt — student=%s, lecture=%d, verified=%s, score=%.4f",
            student.student_id,
            lecture.id,
            is_verified,
            best_score,
        )

        result = AttendanceResultSerializer(
            {
                "success": is_verified,
                "is_verified": is_verified,
                "confidence_score": best_score,
                "liveness_passed": True,
                "message": message,
            }
        )
        return Response(result.data, status=resp_status)

    @staticmethod
    def _adapt_template(matched_record, live_embedding, confidence_score, student):
        """
        Real-time adaptive learning step, run after a verified, high-confidence
        attendance match.

        1. If confidence >= FACE_ADAPTIVE_LEARNING_THRESHOLD, nudge the matched
           FaceEmbedding via a small, bounded EMA blend (alpha shrinks as
           sample_count grows, so the template converges rather than drifting
           indefinitely toward whatever was captured most recently).
        2. Always persist a FaceEmbeddingSample for this capture so the monthly
           fine_tune_face_embeddings command has raw material for a more
           robust, outlier-rejecting consolidation later.
        """
        threshold = django_settings.FACE_ADAPTIVE_LEARNING_THRESHOLD
        if confidence_score < threshold:
            return

        try:
            max_alpha = django_settings.FACE_ADAPTIVE_LEARNING_MAX_ALPHA
            alpha = min(max_alpha, 1.0 / (matched_record.sample_count + 1))

            old_embedding = np.array(matched_record.embedding, dtype=np.float32)
            new_embedding = blend_embedding(old_embedding, live_embedding, alpha)

            matched_record.embedding = new_embedding.tolist()
            matched_record.sample_count += 1
            matched_record.save(update_fields=["embedding", "sample_count", "updated_at"])

            logger.info(
                "Adaptive template update — student=%s, angle=%s, alpha=%.3f, "
                "sample_count=%d, confidence=%.4f",
                student.student_id, matched_record.angle, alpha,
                matched_record.sample_count, confidence_score,
            )
        except Exception:
            # Adaptive learning is a best-effort enhancement — never fail
            # attendance marking because of it.
            logger.exception(
                "Adaptive template update failed — student=%s, angle=%s",
                student.student_id, matched_record.angle,
            )

        try:
            FaceEmbeddingSample.objects.create(
                student=student,
                angle=matched_record.angle,
                embedding=live_embedding.tolist(),
                confidence_score=confidence_score,
            )
        except Exception:
            logger.exception(
                "Failed to persist FaceEmbeddingSample — student=%s", student.student_id,
            )


# ──────────────────────────────────────────────────────────────────────────────
# Attendance History
# ──────────────────────────────────────────────────────────────────────────────
class AttendanceHistoryView(generics.ListAPIView):
    """
    GET /api/attendance-history/

    Return the student's attendance verification history logs.
    """

    serializer_class = FaceAttendanceLogSerializer
    permission_classes = [permissions.IsAuthenticated, RequiresModule("attendance")]

    def get_queryset(self):
        user = self.request.user

        # Cap unbounded growth by default (mirrors AuditLogListView /
        # AllAttendanceView) — this table grows a row per verification
        # attempt per student per lecture, so returning it in full gets
        # linearly slower as history accumulates over semesters.
        limit = min(int(self.request.query_params.get('limit', 200)), 1000)

        # If student, restrict to own profile
        if user.groups.filter(name="student").exists():
            student = getattr(user, 'student_profile', None)
            return FaceAttendanceLog.objects.filter(student=student).select_related(
                "lecture", "student__user"
            ).order_by('-timestamp')[:limit]

        # Admin or Faculty can pass student_id query param
        student_id = self.request.query_params.get("student_id")
        if student_id:
            return FaceAttendanceLog.objects.filter(student_id=student_id).select_related(
                "lecture", "student__user"
            ).order_by('-timestamp')[:limit]

        return FaceAttendanceLog.objects.all().select_related(
            "lecture", "student__user"
        ).order_by('-timestamp')[:limit]


class StudentRequestManualAttendanceView(APIView):
    """
    POST /api/student/request-manual-attendance/
    Allows a student to request manual attendance review from the lecturer.
    """
    permission_classes = [permissions.IsAuthenticated, IsStudent, RequiresModule("attendance")]

    def post(self, request):
        lecture_id = request.data.get("lecture_id")
        reason = request.data.get("reason", "Missed/Failed biometric match").strip()

        if not lecture_id:
            return Response({"error": "lecture_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        lecture = get_object_or_404(Lecture, id=lecture_id)
        student = request.user.student_profile

        # Check if already marked present
        if Attendance.objects.filter(user=request.user, lecture=lecture).exists():
            return Response(
                {"error": "You are already marked present for this lecture."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check for existing request
        existing_request = ManualAttendanceRequest.objects.filter(student=student, lecture=lecture).first()
        if existing_request:
            return Response(
                {"error": f"A request already exists with status: '{existing_request.status}'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        ManualAttendanceRequest.objects.create(
            student=student,
            lecture=lecture,
            reason=reason,
            status='pending'
        )

        return Response(
            {"message": "Manual attendance request submitted to the lecturer."},
            status=status.HTTP_201_CREATED
        )


class StudentManualRequestStatusView(APIView):
    """
    GET /api/student/manual-request-status/?lecture_id=...
    Checks the status of the student's manual attendance request for a specific lecture.
    """
    permission_classes = [permissions.IsAuthenticated, IsStudent, RequiresModule("attendance")]

    def get(self, request):
        lecture_id = request.query_params.get("lecture_id")
        if not lecture_id:
            return Response({"error": "lecture_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        lecture = get_object_or_404(Lecture, id=lecture_id)
        student = request.user.student_profile

        req = ManualAttendanceRequest.objects.filter(student=student, lecture=lecture).first()
        if not req:
            return Response({"has_request": False, "status": None}, status=status.HTTP_200_OK)

        return Response({
            "has_request": True,
            "status": req.status,
            "reason": req.reason,
            "requested_at": req.requested_at
        }, status=status.HTTP_200_OK)


class StaffMarkAttendanceView(APIView):
    """
    POST /api/staff/mark-attendance/

    Separate face + geofence attendance endpoint for Faculty and HOD.
    Does NOT require an active lecture attendance window or lecture code —
    marks daily attendance as soon as the user is within a campus geofence
    location and passes liveness + face verification.
    """

    permission_classes = [IsFacultyOrHOD, RequiresModule("attendance")]

    def post(self, request):
        serializer = StaffMarkAttendanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        photo            = serializer.validated_data["photo"]
        photo_bytes      = photo.read()
        photo_prev       = serializer.validated_data.get("photo_prev")
        photo_prev_bytes = photo_prev.read() if photo_prev else None
        challenge_id     = serializer.validated_data["challenge_id"]
        latitude         = float(serializer.validated_data["latitude"])
        longitude        = float(serializer.validated_data["longitude"])
        location_id      = serializer.validated_data.get("location_id")
        device_id        = serializer.validated_data.get("device_id") or request.data.get("device_id") or "Face Verification"

        # ── 1. Ensure face is registered for this user ────────────────────
        stored_records = list(FaceEmbedding.objects.filter(user=request.user))
        if not stored_records:
            return Response(
                {"error": "Face not registered. Please complete face registration first via /api/staff/register-face/."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ── 2. Prevent duplicate daily staff attendance ───────────────────
        today = timezone.localdate()
        if Attendance.objects.filter(user=request.user, lecture__isnull=True, check_in_time__date=today).exists():
            return Response(
                {"error": "Attendance already marked for today."},
                status=status.HTTP_409_CONFLICT,
            )

        # ── 3. Resolve geofence location (no attendance window required) ──
        if location_id:
            loc_q = Q(location_id=location_id)
            if str(location_id).isdigit():
                loc_q |= Q(id=int(location_id))
            target_location = Location.objects.filter(loc_q).first()
            if not target_location:
                return Response(
                    {"error": f"Location '{location_id}' not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            candidates = [target_location]
        else:
            candidates = list(Location.objects.filter(is_premises_entry=True))
            if not candidates:
                candidates = list(Location.objects.all())

        if not candidates:
            return Response(
                {"error": "No campus geofence location configured. Please contact admin."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        nearest_location = None
        nearest_distance = None
        for loc in candidates:
            dist = calculate_distance(latitude, longitude, float(loc.latitude), float(loc.longitude))
            if nearest_distance is None or dist < nearest_distance:
                nearest_distance = dist
                nearest_location = loc

        allowed_radius = nearest_location.geofence_radius_meters
        if nearest_distance > allowed_radius:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "message": (
                        f"Geofence validation failed. You are {nearest_distance:.2f}m away "
                        f"from {nearest_location.name} (allowed: {allowed_radius}m)."
                    ),
                    "location_name": nearest_location.name,
                    "distance_meters": round(nearest_distance, 2),
                    "allowed_radius_meters": allowed_radius,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # ── 4. Validate single-use liveness challenge ─────────────────────
        challenge_type = cache.get(f"liveness:{challenge_id}")
        if not challenge_type:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": "Liveness challenge expired or already used. Please try again.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        cache.delete(f"liveness:{challenge_id}")

        # ── 5. Run liveness + motion + embedding extraction via Celery ────
        photo_b64 = base64.b64encode(photo_bytes).decode("ascii")
        photo_prev_b64 = base64.b64encode(photo_prev_bytes).decode("ascii") if photo_prev_bytes else None
        try:
            pipeline_result = run_face_pipeline.delay(
                photo_b64, photo_prev_b64, challenge_type,
            ).get(timeout=django_settings.FACE_PIPELINE_TASK_TIMEOUT)
        except CeleryTimeoutError:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": "Attendance verification timed out. Please try again.",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if not pipeline_result["liveness_passed"]:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": f"Liveness check failed: {pipeline_result['liveness_msg']}",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not pipeline_result["motion_ok"]:
            return Response(
                {
                    "success": False,
                    "is_verified": False,
                    "confidence_score": 0.0,
                    "liveness_passed": False,
                    "message": f"Liveness check failed: {pipeline_result['motion_msg']}",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if pipeline_result["embedding_error"]:
            return Response(
                {"error": pipeline_result["embedding_error"]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        live_embedding = np.array(pipeline_result["embedding"], dtype=np.float32)
        stored_embeddings = [np.array(record.embedding, dtype=np.float32) for record in stored_records]

        is_match, best_score, _ = compare_embeddings(live_embedding, stored_embeddings)
        is_verified = is_match

        with transaction.atomic():
            FaceAttendanceLog.objects.create(
                user=request.user,
                location=nearest_location,
                confidence_score=best_score,
                is_verified=is_verified,
                liveness_passed=True,
            )

            if is_verified:
                Attendance.objects.create(
                    user=request.user,
                    device_id=device_id,
                    is_geofence_valid=True,
                    verification_method="face_geofence",
                )
                message = f"Staff attendance marked successfully at {nearest_location.name} (confidence: {best_score:.2%})."
                resp_status = status.HTTP_200_OK
            else:
                message = (
                    f"Face verification failed (confidence: {best_score:.2%}). "
                    "The photo does not match the registered face."
                )
                resp_status = status.HTTP_400_BAD_REQUEST

        return Response(
            {
                "success": is_verified,
                "is_verified": is_verified,
                "confidence_score": round(float(best_score), 4),
                "liveness_passed": True,
                "location_name": nearest_location.name,
                "distance_meters": round(nearest_distance, 2),
                "allowed_radius_meters": allowed_radius,
                "message": message,
            },
            status=resp_status,
        )
