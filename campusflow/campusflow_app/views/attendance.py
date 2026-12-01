"""
Attendance Views
================
Auth rules:

AttendanceMarkView (POST — manually mark someone else's attendance):
  - Only Faculty, Department Head, Administrator, Management, SaaS Admin
  - Students CANNOT manually mark attendance for other students

ViewAllAttendanceView (GET — view all attendance records):
  - Only Faculty and above (not students, not support staff)

LectureCheckinByCodeView (POST — mark attendance via Random Code):
  - Students mark their own attendance using a session-specific code.
"""

import uuid

from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from campusflow_app.serializers import AttendanceSerializer
from ..models.attendance import Attendance
from ..models.location import Location
from ..utils import calculate_distance
from ..models.classroom import Classroom
from ..demo_guard import is_demo_tenant
from django.contrib.auth.models import User
from django.shortcuts import get_object_or_404
from ..models.lecture import Lecture
from ..models.schedule import Schedule
from ..serializers import AttendanceMarkSerializer, LectureAttendanceCodeSerializer
from ..permissions import (
    CanMarkAttendanceManually, IsFacultyOrAbove, RequiresModule,
    get_user_group, is_saas_admin
)
from rest_framework.views import APIView
from django.utils.timezone import now


class AttendanceMarkView(APIView):
    """
    Manually mark a student's attendance on their behalf.
    Only Faculty, Department Heads, and College Admins can do this.
    Students CANNOT manually mark other students' attendance.
    """
    permission_classes = [IsAuthenticated, CanMarkAttendanceManually, RequiresModule("attendance")]

    def get(self, request):
        """
        List students and their attendance status for manual roll call.
        Supports filtering by:
          - department_id: Department ID (e.g. ?department_id=1)
          - section_division / section: Section name (e.g. ?section_division=A)
          - batch_academic_year / batch: Batch year (e.g. ?batch_academic_year=2024-2028)
          - current_semester_year / semester: Semester (e.g. ?semester=3)
          - lecture_id: Check status for a specific conducted lecture (e.g. ?lecture_id=1)
          - schedule_id: Check status for a specific timetable schedule (e.g. ?schedule_id=4)
          - date: Date to check (YYYY-MM-DD, defaults to today)
          - search: Search by student roll number, username, or name
        """
        from ..models.profile import StudentProfile
        from ..services.rbac import scope_students
        from datetime import datetime

        user = request.user
        student_profiles = scope_students(StudentProfile.objects.all(), user).select_related('user', 'department')

        # Filter by department
        dept_id = request.query_params.get('department_id')
        if dept_id:
            student_profiles = student_profiles.filter(department_id=dept_id)

        # Filter by section
        sec = request.query_params.get('section_division') or request.query_params.get('section')
        if sec:
            student_profiles = student_profiles.filter(section_division__iexact=sec.strip())

        # Filter by batch
        batch_name = request.query_params.get('batch_academic_year') or request.query_params.get('batch')
        if batch_name:
            student_profiles = student_profiles.filter(
                Q(batch_academic_year__icontains=batch_name.strip()) |
                Q(batch__name__icontains=batch_name.strip())
            )

        # Filter by semester (supports "4", "sem 4", "Semester 4")
        sem = request.query_params.get('current_semester_year') or request.query_params.get('semester')
        if sem:
            sem_clean = sem.strip()
            num_only = "".join(filter(str.isdigit, sem_clean))
            q_sem = Q(current_semester_year__icontains=sem_clean)
            if num_only:
                q_sem |= Q(current_semester_year__icontains=num_only)
                if num_only.isdigit():
                    q_sem |= Q(section__semester_number=int(num_only))
            student_profiles = student_profiles.filter(q_sem)

        # Search query
        search_query = request.query_params.get('search')
        if search_query:
            student_profiles = student_profiles.filter(
                Q(student_id__icontains=search_query) |
                Q(user__username__icontains=search_query) |
                Q(user__first_name__icontains=search_query) |
                Q(user__last_name__icontains=search_query)
            )

        lecture_id = request.query_params.get('lecture_id')
        schedule_id = request.query_params.get('schedule_id')
        date_str = request.query_params.get('date')

        # Resolve date
        check_date = now().date()
        if date_str:
            try:
                check_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                check_date = now().date()

        # Build attendance lookup
        lecture = Lecture.objects.filter(id=lecture_id).first() if lecture_id else None
        schedule = (
            Schedule.objects.select_related('course__department', 'course_offering__section')
            .filter(id=schedule_id)
            .first()
            if schedule_id else None
        )

        # Apply schedule_id filter to student_profiles (unless explicit filters override)
        if schedule_id:
            if not schedule:
                student_profiles = student_profiles.none()
            else:
                if not dept_id and schedule.course and schedule.course.department_id:
                    student_profiles = student_profiles.filter(department_id=schedule.course.department_id)
                if not sec and schedule.course_offering and schedule.course_offering.section_id:
                    section_obj = schedule.course_offering.section
                    student_profiles = student_profiles.filter(
                        Q(section_id=section_obj.id) | Q(section_division__iexact=section_obj.name[:10])
                    )
                if not sem:
                    if schedule.semester:
                        sched_sem = schedule.semester.strip()
                        sched_num = "".join(filter(str.isdigit, sched_sem))
                        q_sched_sem = Q(current_semester_year__icontains=sched_sem)
                        if sched_num:
                            q_sched_sem |= Q(current_semester_year__icontains=sched_num)
                            if sched_num.isdigit():
                                q_sched_sem |= Q(section__semester_number=int(sched_num))
                        sem_filtered = student_profiles.filter(q_sched_sem)
                        if sem_filtered.exists():
                            student_profiles = sem_filtered
                    elif schedule.course and schedule.course.semester_number:
                        sem_filtered = student_profiles.filter(
                            Q(section__semester_number=schedule.course.semester_number)
                            | Q(current_semester_year__icontains=str(schedule.course.semester_number))
                        )
                        if sem_filtered.exists():
                            student_profiles = sem_filtered

        user_ids = list(student_profiles.values_list('user_id', flat=True))

        att_qs = Attendance.objects.filter(user_id__in=user_ids)
        if lecture and schedule:
            att_qs = att_qs.filter(Q(lecture=lecture) | Q(schedule=schedule, check_in_time__date=check_date))
        elif lecture:
            att_qs = att_qs.filter(lecture=lecture)
        elif schedule:
            sched_att_q = Q(schedule=schedule, check_in_time__date=check_date)
            if schedule.classroom_id:
                matching_lectures = Lecture.objects.filter(
                    classroom_id=schedule.classroom_id,
                    start_time__date=check_date,
                    start_time__time=schedule.start_time,
                    end_time__time=schedule.end_time,
                )
                sched_att_q |= Q(lecture__in=matching_lectures)
            att_qs = att_qs.filter(sched_att_q)
        else:
            att_qs = att_qs.filter(check_in_time__date=check_date)

        # Map user_id -> Attendance (prioritize valid records)
        att_map = {}
        for att in att_qs:
            if att.user_id not in att_map or att.is_geofence_valid:
                att_map[att.user_id] = att

        results = []
        present_count = 0
        absent_count = 0

        for s in student_profiles.order_by('student_id', 'user__first_name'):
            att_record = att_map.get(s.user_id)
            is_present = att_record is not None and att_record.is_geofence_valid
            if is_present:
                present_count += 1
            else:
                absent_count += 1

            results.append({
                "id": s.id,
                "user_id": s.user_id,
                "student_id": s.student_id,
                "first_name": s.user.first_name,
                "last_name": s.user.last_name,
                "full_name": s.user.get_full_name() or s.user.username,
                "username": s.user.username,
                "email": s.user.email,
                "department_id": s.department_id,
                "department_name": s.department.name if s.department else None,
                "section_division": s.section_division,
                "batch_academic_year": s.batch_academic_year,
                "current_semester_year": s.current_semester_year,
                "is_present": is_present,
                "status": "present" if is_present else "absent",
                "attendance_id": att_record.id if att_record else None,
                "check_in_time": att_record.check_in_time.isoformat() if att_record else None,
                "verification_method": att_record.verification_method if att_record else None,
            })

        return Response({
            "total_count": len(results),
            "present_count": present_count,
            "absent_count": absent_count,
            "department_id": int(dept_id) if dept_id and str(dept_id).isdigit() else None,
            "section_division": sec if sec else None,
            "lecture_id": lecture.id if lecture else None,
            "schedule_id": schedule.id if schedule else None,
            "date": str(check_date),
            "results": results
        }, status=status.HTTP_200_OK)

    def post(self, request):
        serializer = AttendanceMarkSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        validated = serializer.validated_data
        single_student_id = validated.get('student_id')
        bulk_student_ids = validated.get('student_ids') or []
        student_ids_to_mark = bulk_student_ids if bulk_student_ids else ([single_student_id] if single_student_id else [])

        lecture_id = validated.get('lecture_id')
        schedule_id = validated.get('schedule_id')
        status_val = validated.get('status', 'present').lower()
        location_id = validated.get('location_id') or 'manual'

        lecture = Lecture.objects.filter(id=lecture_id).first() if lecture_id else None
        schedule = Schedule.objects.filter(id=schedule_id).first() if schedule_id else None

        # ── Handle Marking Absent (Unmarking Attendance) ──
        if status_val == 'absent':
            valid_students = []
            invalid_students = []
            students = User.objects.filter(id__in=student_ids_to_mark)
            student_map = {s.id: s for s in students}

            for sid in student_ids_to_mark:
                student = student_map.get(sid)
                s_group = student.groups.first().name if (student and student.groups.exists()) else None
                if not student or s_group != 'student':
                    invalid_students.append(sid)
                else:
                    valid_students.append(student)

            if not valid_students:
                return Response(
                    {"error": f"Invalid student ID(s): {invalid_students}"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            filter_q = Q(user__in=valid_students)
            if lecture and schedule:
                filter_q &= (Q(lecture=lecture) | Q(schedule=schedule, check_in_time__date=now().date()))
            elif lecture:
                filter_q &= Q(lecture=lecture)
            elif schedule:
                filter_q &= Q(schedule=schedule, check_in_time__date=now().date())
            else:
                filter_q &= Q(check_in_time__date=now().date())

            deleted_count, _ = Attendance.objects.filter(filter_q).delete()

            return Response({
                "message": f"Successfully marked {len(valid_students)} student(s) absent.",
                "unmarked_count": deleted_count,
                "status": "absent",
                "invalid_student_ids": invalid_students if invalid_students else None
            }, status=status.HTTP_200_OK)

        # Resolve location if exists
        location = Location.objects.filter(location_id=location_id).first()

        marked_count = 0
        updated_count = 0
        invalid_students = []

        students = User.objects.filter(id__in=student_ids_to_mark)
        student_map = {s.id: s for s in students}

        for sid in student_ids_to_mark:
            student = student_map.get(sid)
            if not student:
                invalid_students.append(sid)
                continue

            # Ensure student role
            s_group = student.groups.first().name if student.groups.exists() else None
            if s_group != 'student':
                invalid_students.append(sid)
                continue

            if lecture is not None:
                att, created = Attendance.objects.get_or_create(
                    user=student,
                    lecture=lecture,
                    defaults={
                        'schedule': schedule,
                        'is_geofence_valid': True,
                        'verification_method': 'manual'
                    }
                )
                if not created:
                    att.is_geofence_valid = True
                    att.verification_method = 'manual'
                    if schedule and not att.schedule:
                        att.schedule = schedule
                    att.save(update_fields=['is_geofence_valid', 'verification_method', 'schedule'])
                    updated_count += 1
                else:
                    marked_count += 1

            elif schedule is not None:
                # Mark attendance linked directly to the schedule timetable slot
                att, created = Attendance.objects.get_or_create(
                    user=student,
                    schedule=schedule,
                    check_in_time__date=now().date(),
                    defaults={
                        'is_geofence_valid': True,
                        'verification_method': 'manual'
                    }
                )
                if not created:
                    att.is_geofence_valid = True
                    att.verification_method = 'manual'
                    att.save(update_fields=['is_geofence_valid', 'verification_method'])
                    updated_count += 1
                else:
                    marked_count += 1

            elif location and location.is_classroom_entry:
                Attendance.objects.create(user=student, is_geofence_valid=True, verification_method='manual')
                marked_count += 1
            elif location and location.is_premises_entry:
                Attendance.objects.create(user=student, is_geofence_valid=True, verification_method='manual')
                marked_count += 1
            else:
                # Default general manual attendance
                Attendance.objects.create(user=student, is_geofence_valid=True, verification_method='manual')
                marked_count += 1

        total_processed = marked_count + updated_count
        if total_processed == 0 and invalid_students:
            return Response(
                {"error": f"Invalid student ID(s): {invalid_students}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        return Response({
            "message": f"Successfully marked attendance for {total_processed} student(s).",
            "marked_new": marked_count,
            "updated_existing": updated_count,
            "invalid_student_ids": invalid_students if invalid_students else None
        }, status=status.HTTP_201_CREATED if marked_count > 0 else status.HTTP_200_OK)

    def delete(self, request):
        """
        Delete/unmark attendance records (mark absent).
        Supports payload identical to POST with status='absent'.
        """
        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        data['status'] = 'absent'
        request._full_data = data
        return self.post(request)


class AllAttendanceView(APIView):
    """
    View ALL attendance records (for reporting/admin purposes).
    Only Faculty and above can access this — students cannot see other students' records.
    Supports optional filtering by user_id and date.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresModule("attendance")]

    def get(self, request):
        qs = Attendance.objects.all().select_related('user')

        # Optional filters
        user_id = request.query_params.get('user_id')
        date = request.query_params.get('date')

        if user_id:
            qs = qs.filter(user__id=user_id)
        if date:
            qs = qs.filter(check_in_time__date=date)

        # Cap unbounded growth by default (mirrors AuditLogListView) — this
        # table grows fastest (a row per student per lecture, every day), so
        # returning it in full on every call gets linearly slower over time.
        limit = int(request.query_params.get('limit', 200))
        qs = qs.order_by('-check_in_time')[:limit]

        serializer = AttendanceSerializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class LectureCheckinByCodeView(APIView):
    """
    Students mark their attendance by entering the code provided by faculty.
    Validates the code and checks if the student is within the classroom's geofence.
    """
    permission_classes = [IsAuthenticated, RequiresModule("attendance")]

    def post(self, request):
        serializer = LectureAttendanceCodeSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        code = serializer.validated_data['code']
        check_in_lat = serializer.validated_data['latitude']
        check_in_lon = serializer.validated_data['longitude']

        # 1. Find the lecture with this code
        lecture = Lecture.objects.filter(code=code).first()
        if not lecture:
            return Response({"detail": "Invalid attendance code."}, status=status.HTTP_400_BAD_REQUEST)

        # 2. Check if student already marked attendance for this lecture
        if Attendance.objects.filter(user=request.user, lecture=lecture).exists():
            return Response({"detail": "You have already marked attendance for this lecture."}, status=status.HTTP_400_BAD_REQUEST)

        # --- SECURITY: DEVICE LOCKING & ANTI-PROXY ---
        device_id = request.data.get('device_id')
        if not device_id:
            return Response({"detail": "device_id is required to mark attendance."}, status=status.HTTP_400_BAD_REQUEST)

        profile = getattr(request.user, 'student_profile', None)
        if profile and not is_demo_tenant():
            # 2b. Auto-bind device on first attendance if not already bound at login
            if not profile.locked_device_id:
                profile.locked_device_id = device_id
                profile.save()

            # 2c. Enforce Device Locking
            if profile.locked_device_id != device_id:
                return Response(
                    {"detail": "Attendance can only be marked from your registered device. Please contact admin to reset your device lock."},
                    status=status.HTTP_403_FORBIDDEN
                )

        # 2d. Anti-Proxy Logic: Prevent different students from using the same device for the same lecture
        if Attendance.objects.filter(lecture=lecture, device_id=device_id).exclude(user=request.user).exists():
            return Response(
                {"detail": "This device has already been used to mark attendance for another student in this session."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Geofence validation (10m default)
        lecture_lat = lecture.latitude
        lecture_lon = lecture.longitude

        if lecture_lat is None or lecture_lon is None:
            return Response({"detail": "This lecture does not have a geofence set by the faculty yet."}, status=status.HTTP_400_BAD_REQUEST)

        radius = lecture.geofence_radius_m or 10

        distance = calculate_distance(
            float(check_in_lat), float(check_in_lon),
            float(lecture_lat), float(lecture_lon)
        )

        if distance > radius:
            return Response(
                {
                    "detail": f"Geofence validation failed. You are {distance:.2f}m away from the classroom center.",
                    "distance": round(distance, 2),
                    "allowed_radius": radius,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # 4. Issue short-lived verification token (attendance is finalized in Step 3: /mark-attendance/)
        verification_token = uuid.uuid4().hex
        cache_key = f"att_code_verified:{request.user.id}:{lecture.id}"
        cache.set(
            cache_key,
            {
                "token": verification_token,
                "device_id": device_id,
                "code": code,
            },
            timeout=300,
        )

        return Response(
            {
                "detail": "Code and geofence verified. Proceed to liveness & face verification.",
                "verified": True,
                "lecture_id": lecture.id,
                "verification_token": verification_token,
                "distance_meters": round(distance, 2),
                "allowed_radius_meters": radius,
                "expires_in_seconds": 300,
            },
            status=status.HTTP_200_OK,
        )


class VerifyGeofenceView(APIView):
    """
    POST /api/attendance/verify-geofence/
    Checks whether a student's GPS coordinates are within the lecture's 10m geofence.
    """
    permission_classes = [IsAuthenticated, RequiresModule("attendance")]

    def post(self, request):
        lecture_id = request.data.get("lecture_id")
        latitude = request.data.get("latitude")
        longitude = request.data.get("longitude")

        if not lecture_id or latitude is None or longitude is None:
            return Response(
                {"detail": "lecture_id, latitude, and longitude are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            lat = float(latitude)
            lon = float(longitude)
        except (TypeError, ValueError):
            return Response(
                {"detail": "latitude and longitude must be valid numbers."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        lecture = get_object_or_404(Lecture, id=lecture_id)

        if lecture.latitude is None or lecture.longitude is None:
            return Response(
                {"detail": "This lecture does not have a geofence set by the faculty yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_radius = lecture.geofence_radius_m or 10
        distance = calculate_distance(
            lat, lon,
            float(lecture.latitude), float(lecture.longitude),
        )

        return Response(
            {
                "in_geofence": distance <= allowed_radius,
                "distance_meters": round(distance, 2),
                "allowed_radius_meters": allowed_radius,
            },
            status=status.HTTP_200_OK,
        )


class StudentAttendanceSummaryView(APIView):
    """
    GET /api/student/attendance-summary/
    The logged-in student's attendance % for the current term (the same
    calculation the detention rule uses), plus the detention minimum when
    that rule is switched on. Returns percentage=None when there's no
    current term or no lectures held yet.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from ..models.academics import Term
        from ..services.detention import compute_attendance_rate, get_detention_settings

        profile = getattr(request.user, "student_profile", None)
        if profile is None:
            return Response({"error": "Only students have an attendance summary."}, status=status.HTTP_403_FORBIDDEN)

        term = Term.objects.filter(is_current=True).first()
        empty = {"percentage": None, "attended": 0, "held": 0, "term_name": term.name if term else None}
        if term is None or not profile.department_id:
            return Response({**empty, "minimum_required": None}, status=status.HTTP_200_OK)

        rate, attended, held = compute_attendance_rate(profile, term.start_date, term.end_date)
        detention = get_detention_settings()
        return Response({
            "percentage": round(rate, 1) if rate is not None else None,
            "attended": attended,
            "held": held,
            "term_name": term.name,
            "minimum_required": float(detention.minimum_attendance_percent) if detention.is_enabled else None,
        }, status=status.HTTP_200_OK)
