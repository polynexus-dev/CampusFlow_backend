# ── Standard Library Imports ──────────────────────────────────────────────────
import datetime
import hmac
import math
import random
import secrets
import uuid

# ── Django Core Imports ──────────────────────────────────────────────────────
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import connection, transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt

# ── Third-Party Framework Imports ─────────────────────────────────────────────
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import generics, permissions, status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView

# ── Local App-Specific Imports ────────────────────────────────────────────────
from ..models.audit import log_account_event
from ..models.profile import (
    AdministratorProfile,
    DepartmentHeadProfile,
    ManagementProfile,
    NonTeachingStaffProfile,
    PrincipalProfile,
    StudentProfile,
    TeachingStaffProfile,
)
from ..demo_guard import IsNotDemoTenant, demo_block_response, is_demo_tenant
from ..permissions import (
    RequiresAction,
    CanCreateCollegeAdmin,
    DepartmentExistsForUserCreation,
    IsCollegeAdmin,
    IsFacultyOrAbove,
    IsNotStudent,
    IsSaaSAdmin,
    IsSaaSOrCollegeAdmin,
    NON_TEACHING_STAFF_ROLES,
    SUPERVISOR_ROLE,
    get_user_group,
    is_college_admin,
    is_faculty_or_above,
    is_saas_admin,
    is_supervisor,
)
from ..services import whatsapp
from ..services.rbac import scope_students
from ..serializers import (
    LogoutSerializer,
    MyTokenObtainPairSerializer,
    OTPLoginSerializer,
    UserRegistrationSerializer,
    find_login_user,
    login_otp_identifier,
)
from ..utils import mask_sensitive_field
from ..throttling import AuthScopedRateThrottle
from ..captcha import CaptchaRequired, captcha_enabled, captcha_failed_payload, request_passes_captcha
from rest_framework.exceptions import AuthenticationFailed, ValidationError as DRFValidationError
from rest_framework.throttling import BaseThrottle


# ── One-time codes ───────────────────────────────────────────────────────────
# Keys are scoped to the college schema (the cache is shared by every tenant),
# a code dies after OTP_MAX_ATTEMPTS wrong guesses, and at most
# OTP_MAX_ISSUED_PER_HOUR codes can be sent to one email per purpose per hour.
# Together with the per-IP throttles on these views, that makes guessing a
# 6-digit code impractical (it used to allow unlimited guesses for 10 minutes).
OTP_TTL_SECONDS = 600
OTP_MAX_ATTEMPTS = 5
OTP_MAX_ISSUED_PER_HOUR = 5
GENERIC_OTP_SENT = "If an account exists for this email, a verification code has been sent."


class OtpRateLimited(Exception):
    pass


def _otp_key(purpose, email):
    return f"otp:{purpose}:{connection.schema_name}:{email}"


def issue_otp(purpose, email):
    issued_key = f"otp_issued:{purpose}:{connection.schema_name}:{email}"
    issued = cache.get(issued_key) or 0
    if issued >= OTP_MAX_ISSUED_PER_HOUR:
        raise OtpRateLimited()
    cache.set(issued_key, issued + 1, timeout=3600)
    code = f"{secrets.randbelow(1_000_000):06d}"
    cache.set(_otp_key(purpose, email), {"code": code, "attempts": 0}, timeout=OTP_TTL_SECONDS)
    return code


def check_otp(purpose, email, provided):
    """True (and the code is consumed) only for a correct, unexpired code."""
    key = _otp_key(purpose, email)
    entry = cache.get(key)
    if not isinstance(entry, dict):
        return False
    if hmac.compare_digest(entry["code"], str(provided or "")):
        cache.delete(key)
        return True
    entry["attempts"] += 1
    if entry["attempts"] >= OTP_MAX_ATTEMPTS:
        cache.delete(key)
    else:
        cache.set(key, entry, timeout=OTP_TTL_SECONDS)
    return False


def otp_rate_limited_response():
    return Response(
        {"error": "Too many codes requested for this email. Please try again in an hour."},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


# ── OTP delivery: WhatsApp first, email fallback ─────────────────────────────
# WhatsApp is only a delivery channel; the code itself always comes from
# issue_otp() and is checked with check_otp() against the user's email key,
# whichever channel carried it.

class OtpDeliveryFailed(Exception):
    pass


def send_email_otp(email, subject, text, html_template=None, context=None):
    """Send by email, as HTML from `html_template` when given. Raises on failure."""
    if html_template:
        try:
            from django.core.mail import EmailMultiAlternatives
            from django.template.loader import render_to_string

            msg = EmailMultiAlternatives(subject=subject, body=text, from_email=None, to=[email])
            msg.attach_alternative(render_to_string(html_template, context or {}), "text/html")
            msg.send()
            return
        except Exception:
            pass  # retry as plain text below
    send_mail(subject, text, None, [email], fail_silently=False)


def otp_phones(user, phone=None):
    """
    WhatsApp numbers to send `user`'s code to. Demo accounts (username starts
    with a DEMO_USERNAME_PREFIXES prefix) always go to DEMO_OTP_PHONES, so the
    team receives every demo code; everyone else gets `phone` or the number
    on their profile.
    """
    if settings.DEMO_OTP_PHONES and user.username.lower().startswith(settings.DEMO_USERNAME_PREFIXES):
        return list(settings.DEMO_OTP_PHONES)
    if phone is None:
        phone = getattr(get_user_profile_by_user(user), 'contact_number', None)
    return [phone] if phone else []


def deliver_otp(user, code, phone=None, *, subject, text, html_template=None):
    """
    Send `code` on WhatsApp to the numbers from otp_phones(), falling back to
    email. Returns "whatsapp" (if at least one number got it) or "email";
    raises OtpDeliveryFailed if neither channel worked.
    """
    if whatsapp.is_enabled():
        sent = False
        for number in otp_phones(user, phone):
            try:
                whatsapp.send_otp(number, code)
                sent = True
            except (whatsapp.WhatsAppError, ValueError):
                pass  # logged by the service; try the next number / email
        if sent:
            return "whatsapp"
    try:
        send_email_otp(user.email, subject, text, html_template, {'otp_code': code})
        return "email"
    except Exception as e:
        raise OtpDeliveryFailed() from e


def resolve_student_by_phone(phone):
    """
    Find the student on this college's schema whose contact number is `phone`.
    Returns (user, error_response); user is None when there isn't exactly
    one match. Phone lookups need a college schema: on the public schema we
    can't tell which college to search, so the caller must send an email.
    """
    try:
        normalized = whatsapp.normalize_phone(phone)
    except ValueError as e:
        return None, Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
    if connection.schema_name == 'public':
        return None, Response(
            {"error": "Please use your college email, or open the app from your college's address."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    matches = list(
        StudentProfile.objects.filter(contact_number__in=whatsapp.phone_variants(normalized))
        .select_related('user')[:2]
    )
    return (matches[0].user if len(matches) == 1 else None), None


def route_to_tenant_by_email(email):
    """
    On the public schema, switch this request to the college whose permitted
    email domain matches `email`. Returns an error Response, or None when the
    request is now (or already was) on a college schema.
    """
    if connection.schema_name != 'public':
        return None
    if not email or '@' not in email:
        return Response({"error": "A valid email address is required."}, status=status.HTTP_400_BAD_REQUEST)
    from tenants.models import Tenant
    target_tenant = Tenant.objects.filter(permitted_email_domain=email.split('@')[-1]).first()
    if not target_tenant:
        return Response(
            {"error": f"No college registration is configured for the email domain '@{email.split('@')[-1]}'."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    connection.set_tenant(target_tenant)
    return None


def password_error_response(password, user=None):
    try:
        validate_password(password, user=user)
    except DjangoValidationError as e:
        return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
    return None


LOGIN_CAPTCHA_WINDOW_SECONDS = 15 * 60
# A whole campus can share one IP, so the per-IP bar is much higher than the
# per-username one.
LOGIN_CAPTCHA_IP_MULTIPLIER = 7


def _login_captcha_keys(request, username):
    ip = BaseThrottle().get_ident(request) or "unknown"
    return (
        (f"login_captcha:user:{username.lower()}", settings.LOGIN_CAPTCHA_AFTER_FAILURES),
        (f"login_captcha:ip:{ip}", settings.LOGIN_CAPTCHA_AFTER_FAILURES * LOGIN_CAPTCHA_IP_MULTIPLIER),
    )


def _login_needs_captcha(keys):
    return any((cache.get(key) or 0) >= limit for key, limit in keys)


@method_decorator(csrf_exempt, name='dispatch')
class MyObtainTokenPairView(TokenObtainPairView):
    """
    POST {username, password, cap_token?}. After a few failed attempts for a
    username (or many from one IP) the reply carries "captcha_required": true
    and further attempts need a Cap token (see campusflow_app/captcha.py).
    """
    serializer_class = MyTokenObtainPairSerializer
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request, *args, **kwargs):
        username = str(request.data.get('username', '')).strip()
        keys = _login_captcha_keys(request, username)
        if captcha_enabled() and _login_needs_captcha(keys) and not request_passes_captcha(request):
            return Response(captcha_failed_payload(), status=status.HTTP_400_BAD_REQUEST)

        try:
            response = super().post(request, *args, **kwargs)
        except (DRFValidationError, AuthenticationFailed) as exc:
            # Failed logins arrive as exceptions; count them, then let DRF
            # build the usual error reply.
            response = self.handle_exception(exc)
            if 'redirect_domain' not in str(response.data):
                for key, _ in keys:
                    cache.set(key, (cache.get(key) or 0) + 1, timeout=LOGIN_CAPTCHA_WINDOW_SECONDS)
                if captcha_enabled() and _login_needs_captcha(keys) and isinstance(response.data, dict):
                    response.data['captcha_required'] = True
            return response

        if response.status_code == status.HTTP_200_OK:
            cache.delete(keys[0][0])
        return response


class LoginOTPRequestView(APIView):
    """
    OTP login, step 1: POST {username} (username or email, as for /login/).
    Sends a one-time login code to the WhatsApp number on the user's profile,
    or to their email if there's no number or WhatsApp fails.
    Step 2 is POST /login/otp/verify/ {username, otp}.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp'

    def post(self, request):
        username = str(request.data.get('username', '')).strip()
        if not username:
            return Response({"error": "username is required."}, status=status.HTTP_400_BAD_REQUEST)

        # Same reply whether or not the account exists, so this endpoint
        # can't be used to discover usernames.
        sent = {"message": "If an account exists for this username, a login code has been sent."}
        user, _ = find_login_user(username)
        if not user or not user.is_active:
            return Response(sent, status=status.HTTP_200_OK)

        try:
            otp_code = issue_otp("login", login_otp_identifier(user))
        except OtpRateLimited:
            return otp_rate_limited_response()
        try:
            deliver_otp(
                user, otp_code,
                subject="Your CampusNexus login code",
                text=f"Your CampusNexus login code is: {otp_code}\n\nIt expires in 10 minutes. "
                     "If you didn't try to log in, ignore this email.",
            )
        except OtpDeliveryFailed:
            return Response({"error": "Failed to send login code. Please try again later."},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(sent, status=status.HTTP_200_OK)


@method_decorator(csrf_exempt, name='dispatch')
class LoginOTPVerifyView(TokenObtainPairView):
    """
    OTP login, step 2: POST {username, otp, device_id?}. Returns exactly what
    /login/ returns (tokens, role, tenant, profile, ...).
    """
    serializer_class = OTPLoginSerializer
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp_verify'


class VerifyTokenView(APIView):
    """
    POST {token} -> 200 if it's a valid, unexpired access token issued for the
    college this request is routed to; 401 otherwise. The web app's
    ProtectedRoute relies on this (it used to accept any non-empty string).
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, *args, **kwargs):
        from rest_framework_simplejwt.exceptions import TokenError
        from rest_framework_simplejwt.tokens import AccessToken

        token = request.data.get('token')
        if not token:
            return Response({'error': 'Token is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            access = AccessToken(token)
        except TokenError:
            return Response({'error': 'Invalid or expired token.'}, status=status.HTTP_401_UNAUTHORIZED)

        # A token from one college must not validate on another's schema.
        if connection.schema_name != 'public' and access.get('tenant_schema') != connection.schema_name:
            return Response({'error': 'Token was issued for a different college.'}, status=status.HTTP_401_UNAUTHORIZED)
        return Response({'message': 'Token is valid.'}, status=status.HTTP_200_OK)


class RequestOTPView(APIView):
    """
    Generate and send an OTP to the user's email for verification.
    If role is 'student', it checks if the email domain is allowed.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        role = request.data.get('role', '').strip()

        if not email:
            return Response({"error": "Email is required."}, status=status.HTTP_400_BAD_REQUEST)

        # ── Domain Check for Students & Faculty ──
        # Any role that belongs to the college should ideally use the official domain.
        if role in ('student', 'Faculty', 'Support Staff', 'Department Head'):
            tenant = getattr(connection, 'tenant', None)
            permitted_domain = getattr(tenant, 'permitted_email_domain', None)
            if tenant and permitted_domain:
                if not email.endswith(f"@{permitted_domain}"):
                    return Response(
                        {"error": f"Registration for '{role}' is only allowed with @{permitted_domain} emails."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

        error = route_to_tenant_by_email(email)
        if error:
            return error
        try:
            otp_code = issue_otp("verify", email)
        except OtpRateLimited:
            return otp_rate_limited_response()

        # Send Email via Brevo (SMTP)
        try:
            subject = "Your CampusFlow Verification Code"
            message = f"Your OTP for registration is: {otp_code}\n\nThis code will expire in 10 minutes."
            send_mail(
                subject,
                message,
                None, # Uses DEFAULT_FROM_EMAIL
                [email],
                fail_silently=False,
            )
            return Response({"message": f"OTP sent successfully to {email}."}, status=status.HTTP_200_OK)
        except Exception:
            return Response({"error": "Failed to send email. Please try again later."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# Staff roles a HOD / Faculty member may add to their own department.
DEPARTMENT_CREATABLE_ROLES = {
    'Department Head': ('Faculty', 'Support Staff'),
    'Faculty': ('Support Staff',),
}

# Coordinator roles that always run a team, so they may add its members:
# the Accounts Officer opens fee counters, the Transport Coordinator hires
# drivers and conductors.
OFFICE_CREATABLE_ROLES = {
    'Accounts Officer': ('Fee Counter',),
    'Transport Coordinator': ('Driver', 'Conductor'),
}

# Teams whose in-charge (NonTeachingStaffProfile.is_in_charge, set by a College
# Admin) may add more members of the same team.
TEAM_CREATABLE_ROLES = {
    'Librarian': ('Librarian',),
    'Support Staff': ('Support Staff',),
    'Canteen Staff': ('Canteen Staff',),
    'Hostel Warden': ('Hostel Warden',),
}


def team_creatable_roles(user):
    """Staff roles a non-admin may add to the team they run (see the two maps above)."""
    group = get_user_group(user)
    roles = OFFICE_CREATABLE_ROLES.get(group, ())
    profile = getattr(user, 'non_teaching_staff_profile', None)
    if profile and profile.is_in_charge:
        roles = roles + TEAM_CREATABLE_ROLES.get(group, ())
    return roles


class MyTeamView(APIView):
    """
    GET /api/team/members/ — for a team in-charge / coordinator: the roles they
    may add and the current members of those roles (their department's only,
    when the in-charge belongs to one). Members are added via /api/register/staff/.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        roles = team_creatable_roles(request.user)
        if not roles:
            return Response({"detail": "You don't run a team."}, status=status.HTTP_403_FORBIDDEN)
        members = NonTeachingStaffProfile.objects.filter(user__groups__name__in=roles).select_related('user', 'department')
        own = getattr(request.user, 'non_teaching_staff_profile', None)
        if own and own.department_id:
            members = members.filter(department_id=own.department_id)
        return Response({
            "creatable_roles": list(roles),
            "members": [
                {"id": p.id, "user_id": p.user_id, "username": p.user.username, "name": p.user.get_full_name(),
                 "email": p.user.email, "role": get_user_group(p.user), "designation": p.designation,
                 "employee_id": p.employee_id, "department": p.department.name if p.department_id else None,
                 "status": p.status, "is_in_charge": p.is_in_charge}
                for p in members.order_by('user__username')
            ],
        })


def own_department_id(user, roles=('Department Head', 'Faculty')):
    """
    Department a non-admin creator is confined to, or None if they may not
    create users at all. Hierarchy for account creation:
      College Admin (Management/Administrator/Supervisor) -> anyone, any department
      Department Head -> Faculty, Support Staff + students, own department only
      Faculty         -> Support Staff + students, own department only
    (Functional office roles - Librarian, Fee Counter, Payroll Officer, ... -
    carry college-wide fee/payroll access, so only College Admins create them.)
    """
    group = get_user_group(user)
    if group not in roles:
        return None
    if group == 'Department Head':
        profile = getattr(user, 'department_head_profile', None)
    else:
        profile = getattr(user, 'teaching_staff_profile', None)
    return profile.department_id if profile else None


class StudentRegistrationView(generics.CreateAPIView):
    """
    Student registration by College Admins (any department), or by a
    Department Head / Faculty member (their own department only — forced
    server-side). See own_department_id() for the hierarchy.
    Requires phone_number. The OTP is sent via WhatsApp (falls back to email if WhatsApp is unavailable).
    """
    serializer_class = UserRegistrationSerializer
    permission_classes = [IsAuthenticated, RequiresAction("student")]

    def post(self, request, *args, **kwargs):
        # Force the role to 'student' to prevent role escalation
        data = request.data.copy()
        data['role'] = 'student'

        if not (is_saas_admin(request.user) or is_college_admin(request.user)):
            dept_id = own_department_id(request.user)
            if not dept_id:
                return Response({"detail": "Only College Admins, Heads of Department or Faculty can add students."},
                                status=status.HTTP_403_FORBIDDEN)
            data['department_id'] = dept_id

        email = data.get('email', '').strip().lower()
        phone_number = data.get('phone_number', '').strip()

        # ── Phone number is required ──
        if not phone_number:
            return Response({"error": "phone_number is required for student registration."}, status=status.HTTP_400_BAD_REQUEST)

        # Validate phone early (before creating the user)
        try:
            normalized_phone = whatsapp.normalize_phone(phone_number)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # ── Auto-tenant routing by email domain ──
        if connection.schema_name == 'public':
            if not email or '@' not in email:
                return Response({"error": "A valid email address is required for registration."}, status=status.HTTP_400_BAD_REQUEST)
            email_domain = email.split('@')[-1]

            from tenants.models import Tenant
            target_tenant = Tenant.objects.filter(permitted_email_domain=email_domain).first()
            if not target_tenant:
                return Response(
                    {"error": f"No college registration is configured for the email domain '@{email_domain}'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            connection.set_tenant(target_tenant)

        # ── Domain Check ──
        tenant = getattr(connection, 'tenant', None)
        permitted_domain = getattr(tenant, 'permitted_email_domain', None)
        if tenant and permitted_domain:
            if not email.endswith(f"@{permitted_domain}"):
                return Response(
                    {"error": f"Student registration must use @{permitted_domain} emails."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # ── Department Check ──
        from ..models.department import Department
        if not Department.objects.exists():
            return Response(
                {"error": "Student registration is currently closed: no departments exist."},
                status=status.HTTP_400_BAD_REQUEST
            )

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        new_user = serializer.save()

        # ── Save phone number to StudentProfile ──
        try:
            profile = new_user.student_profile
            profile.contact_number = normalized_phone
            profile.save(update_fields=['contact_number'])
        except Exception:
            pass

        is_demo = is_demo_tenant() or connection.schema_name == 'demo'
        if is_demo:
            return Response(
                {
                    "message": "Registration successful! Demo account auto-activated.",
                    "username": new_user.username,
                    "email": new_user.email,
                    "role": "student",
                    "auto_activated": True
                },
                status=status.HTTP_201_CREATED
            )

        # ── Generate OTP (stored in cache, keyed by email) ──
        try:
            otp_code = issue_otp("verify", new_user.email.lower())
        except OtpRateLimited:
            return otp_rate_limited_response()

        # ── Send OTP: WhatsApp first, email fallback ──
        # Best effort: the account exists either way, and resend-otp can
        # deliver a new code.
        try:
            channel = deliver_otp(
                new_user, otp_code, normalized_phone,
                subject="Verify your CampusFlow Account",
                text=f"Hello {new_user.first_name},\n\nYour student verification code is: {otp_code}",
            )
            channel = "WhatsApp" if channel == "whatsapp" else "email"
        except OtpDeliveryFailed:
            channel = "email"
        return Response(
            {
                "message": f"Student registration successful. OTP sent via {channel}.",
                "username": new_user.username,
                "email": new_user.email,
                "phone_number": normalized_phone,
                "role": "student",
                "otp_channel": channel
            },
            status=status.HTTP_201_CREATED
        )


class StaffRegistrationView(generics.CreateAPIView):
    """
    Restricted registration for Faculty, Support Staff, and Department Heads.
    Performed by a College Admin (Management/Administrator), or within their own
    department by a HOD (Faculty, Support Staff) or Faculty (Support Staff) -
    see own_department_id() and DEPARTMENT_CREATABLE_ROLES.
    """
    serializer_class = UserRegistrationSerializer
    permission_classes = [IsAuthenticated, RequiresAction("staff")]

    def post(self, request, *args, **kwargs):
        role = request.data.get('role', '').strip()
        user = request.user

        # ── Who may create ──
        # HOD/Faculty may add the roles below them, only into their own
        # department — the department is forced server-side, whatever the form sent.
        created_in_department = False
        if not (is_saas_admin(user) or is_college_admin(user)) and role in team_creatable_roles(user):
            # Team in-charge / coordinator adding to their own team; a departmental
            # in-charge's members join that same department.
            data = request.data.copy()
            own = getattr(user, 'non_teaching_staff_profile', None)
            if own and own.department_id:
                data['department_id'] = own.department_id
            created_in_department = True  # vouched for by the creator: approved straight away
        elif not (is_saas_admin(user) or is_college_admin(user)):
            dept_id = own_department_id(user)
            if not dept_id:
                return Response({"detail": IsCollegeAdmin.message}, status=status.HTTP_403_FORBIDDEN)
            allowed_roles = DEPARTMENT_CREATABLE_ROLES[get_user_group(user)]
            if role not in allowed_roles:
                return Response(
                    {"error": f"You can only add {' or '.join(allowed_roles)} to your department."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            data = request.data.copy()
            data['department_id'] = dept_id
            created_in_department = True
        else:
            data = request.data

        # ── Role Validation ──
        valid_staff_roles = ('Faculty', 'Department Head', 'Principal', 'Administrator', 'Management', 'Supervisor', *NON_TEACHING_STAFF_ROLES)
        if role not in valid_staff_roles:
            return Response(
                {"error": f"Invalid role for staff registration. Must be one of: {', '.join(valid_staff_roles)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ── Higher Level Role Gating ──
        if role == 'Management' and not is_saas_admin(user):
            return Response({"error": "Only SaaS Admin can create Management accounts."}, status=status.HTTP_403_FORBIDDEN)

        # Supervisor cannot create Management accounts
        if role == 'Supervisor' and not (is_saas_admin(user) or get_user_group(user) == 'Management'):
            return Response({"error": "Only SaaS Admin or Management can create Supervisor accounts."}, status=status.HTTP_403_FORBIDDEN)
        
        if role == 'Administrator' and not (is_saas_admin(user) or get_user_group(user) == 'Management'):
            return Response({"error": "Insufficient permissions to create Administrator accounts."}, status=status.HTTP_403_FORBIDDEN)

        # Principal outranks HODs and approves their leave, so an Administrator
        # (office staff) can't appoint one — same gate as Administrator itself.
        if role == 'Principal' and not (is_saas_admin(user) or get_user_group(user) == 'Management'):
            return Response({"error": "Only Management can create a Principal account."}, status=status.HTTP_403_FORBIDDEN)

        # ── Domain Check ──
        email = request.data.get('email', '').strip().lower()
        tenant = getattr(connection, 'tenant', None)
        permitted_domain = getattr(tenant, 'permitted_email_domain', None)
        if tenant and permitted_domain:
            if not email.endswith(f"@{permitted_domain}"):
                return Response(
                    {"error": f"Staff email must end with @{permitted_domain}."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # ── Department Check ──
        roles_requiring_dept = ('Faculty', 'Department Head')
        if role in roles_requiring_dept:
            from ..models.department import Department
            if not Department.objects.exists():
                return Response({"error": f"A department must exist to create a {role}."}, status=status.HTTP_400_BAD_REQUEST)

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        new_user = serializer.save()

        # A College Admin / HOD created this account and set its password, so it's
        # already vetted — activate it now instead of waiting on an emailed OTP
        # (sent best-effort, so a lost email left the account unable to log in).
        if not new_user.is_active:
            new_user.is_active = True
            new_user.save(update_fields=['is_active'])
        # Faculty/Support Staff normally wait for HOD/Admin approval; someone
        # added by their own department's HOD or faculty is approved by definition.
        if created_in_department:
            TeachingStaffProfile.objects.filter(user=new_user).update(status='active')
            NonTeachingStaffProfile.objects.filter(user=new_user).update(status='active')

        # Find employee_id from profile
        employee_id = None
        for prof_attr in ('teaching_staff_profile', 'non_teaching_staff_profile', 'department_head_profile', 'administrator_profile', 'management_profile', 'principal_profile'):
            prof = getattr(new_user, prof_attr, None)
            if prof and hasattr(prof, 'employee_id'):
                employee_id = prof.employee_id
                break

        return Response(
            {
                "message": f"{role} account created successfully.",
                "username": new_user.username,
                "role": role,
                "employee_id": employee_id
            },
            status=status.HTTP_201_CREATED
        )


class VerifyAccountView(APIView):
    """
    Verify the OTP and activate the student account.
    Identify the account by email, or by phone_number (the student's number
    on file). The code is the same whether it arrived on WhatsApp or email.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp_verify'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        otp_provided = request.data.get('otp', '').strip()
        phone = request.data.get('phone_number', '').strip()

        if not otp_provided:
            return Response({"error": "otp is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not email and not phone:
            return Response({"error": "email or phone_number is required."}, status=status.HTTP_400_BAD_REQUEST)

        if email:
            error = route_to_tenant_by_email(email)
            if error:
                return error
            user = User.objects.filter(email=email).first()
        else:
            user, error = resolve_student_by_phone(phone)
            if error:
                return error

        if not user or not check_otp("verify", user.email.lower(), otp_provided):
            return Response({"error": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)

        # ── Activate account ──
        profile = get_user_profile_by_user(user)
        user_group = get_user_group(user)

        if user.is_active and getattr(profile, 'status', None) == 'active':
            return Response({"message": "Account is already active."}, status=status.HTTP_200_OK)

        user.is_active = True
        user.save()

        # If student account is pending administrator approval, keep profile.status as 'pending'
        if user_group == 'student' and profile:
            if profile.status == 'pending':
                return Response(
                    {
                        "message": "OTP verified successfully! Your account is pending administrator approval before you can log in.",
                        "status": "pending"
                    },
                    status=status.HTTP_200_OK
                )
            elif profile.status == 'pending_guardian':
                return Response(
                    {
                        "message": "OTP verified successfully! Awaiting parental/guardian consent.",
                        "status": "pending_guardian"
                    },
                    status=status.HTTP_200_OK
                )
            else:
                profile.status = 'active'
                profile.save()

        return Response({"message": "Account activated successfully! You can now log in."}, status=status.HTTP_200_OK)


class ResendOTPView(APIView):
    """
    Resend the activation OTP via WhatsApp (if a phone is on file) or email.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        phone = request.data.get('phone_number', '').strip()

        if not email and not phone:
            return Response({"error": "email or phone_number is required."}, status=status.HTTP_400_BAD_REQUEST)

        if email:
            error = route_to_tenant_by_email(email)
            if error:
                return error
            user = User.objects.filter(email=email).first()
        else:
            user, error = resolve_student_by_phone(phone)
            if error:
                return error

        # Same reply whether or not the account exists, so this endpoint
        # can't be used to discover registered emails or numbers.
        if not user or user.is_active:
            return Response({"message": GENERIC_OTP_SENT}, status=status.HTTP_200_OK)

        try:
            otp_code = issue_otp("verify", user.email.lower())
        except OtpRateLimited:
            return otp_rate_limited_response()

        try:
            deliver_otp(
                user, otp_code,
                subject="Verify your CampusFlow Account",
                text=f"Your verification code is: {otp_code}",
            )
        except OtpDeliveryFailed:
            return Response({"error": "Failed to send OTP."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({"message": GENERIC_OTP_SENT}, status=status.HTTP_200_OK)


class StudentOnboardRequestOTPView(APIView):
    """
    Onboarding: Request a 6-digit OTP for pre-created student accounts.
    Accepts phone_number or email. The code goes to the student's WhatsApp
    number on file when there is one, otherwise to their email.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        phone = request.data.get('phone_number', '').strip()

        if not email and not phone:
            return Response({"error": "phone_number or email is required."}, status=status.HTTP_400_BAD_REQUEST)

        if email:
            error = route_to_tenant_by_email(email)
            if error:
                return error
            user = User.objects.filter(email=email).first()
            if not user or not hasattr(user, 'student_profile'):
                return Response(
                    {"error": "This email is not pre-registered. Please contact your college administrator."},
                    status=status.HTTP_404_NOT_FOUND
                )
        else:
            user, error = resolve_student_by_phone(phone)
            if error:
                return error
            if not user:
                return Response(
                    {"error": "This phone number is not pre-registered. Please contact your college administrator."},
                    status=status.HTTP_404_NOT_FOUND
                )

        try:
            otp_code = issue_otp("onboard", user.email.lower())
        except OtpRateLimited:
            return otp_rate_limited_response()

        try:
            channel = deliver_otp(
                user, otp_code,
                subject="Verify your CampusNexus Account",
                text=f"Welcome to CampusNexus. Your verification code is: {otp_code}",
                html_template='emails/student_onboarding_otp.html',
            )
        except OtpDeliveryFailed:
            return Response({"error": "Failed to send OTP. Please try again later."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if channel == "whatsapp":
            return Response({"message": "OTP sent successfully to your WhatsApp."}, status=status.HTTP_200_OK)
        return Response({"message": "OTP sent successfully to your college email."}, status=status.HTTP_200_OK)


class StudentOnboardVerifyPasswordView(APIView):
    """
    Onboarding: Verify OTP, set new password, and log user in (returning JWT token).
    Accepts phone_number or email to identify the student.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp_verify'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        otp_provided = request.data.get('otp', '').strip()
        password = request.data.get('password', '')
        confirm_password = request.data.get('confirm_password', '')
        phone = request.data.get('phone_number', '').strip()

        if not otp_provided:
            return Response({"error": "OTP is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not email and not phone:
            return Response({"error": "email or phone_number is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not password or not confirm_password:
            return Response({"error": "Password and confirmation are required."}, status=status.HTTP_400_BAD_REQUEST)
        if password != confirm_password:
            return Response({"error": "Passwords do not match."}, status=status.HTTP_400_BAD_REQUEST)

        if email:
            error = route_to_tenant_by_email(email)
            if error:
                return error
            user = User.objects.filter(email=email).first()
        else:
            user, error = resolve_student_by_phone(phone)
            if error:
                return error

        if not user or not hasattr(user, 'student_profile'):
            return Response({"error": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)

        error = password_error_response(password, user)
        if error:
            return error

        if not check_otp("onboard", user.email.lower(), otp_provided):
            return Response({"error": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)

        student_profile = user.student_profile

        # Update Password and Activate User
        user.set_password(password)
        user.is_active = True
        user.save()

        # Under DPDP Act: Update General Consent Flags during onboarding
        from django.utils import timezone
        student_profile.consent_given = True
        student_profile.consent_timestamp = timezone.now()
        student_profile.consent_version = 'v1.0'
        student_profile.save(update_fields=['consent_given', 'consent_timestamp', 'consent_version'])


        # Automatically log the student in and return JWT tokens for seamless access
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = RefreshToken.for_user(user)
        refresh['tenant_schema'] = connection.schema_name

        return Response({
            "message": "Onboarding completed successfully! Welcome to CampusNexus.",
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "email": user.email,
            "username": user.username,
            "role": "student"
        }, status=status.HTTP_200_OK)


class ForgotPasswordRequestOTPView(APIView):
    """
    Password Recovery: Step 1: Send a password reset OTP over college email.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        if not email:
            return Response({"error": "Email is required."}, status=status.HTTP_400_BAD_REQUEST)

        # ── Auto-tenant routing by email domain ──
        if connection.schema_name == 'public':
            if '@' not in email:
                return Response({"error": "A valid email address is required."}, status=status.HTTP_400_BAD_REQUEST)
            email_domain = email.split('@')[-1]
            
            from tenants.models import Tenant
            target_tenant = Tenant.objects.filter(permitted_email_domain=email_domain).first()
            if not target_tenant:
                return Response(
                    {"error": f"No college registration is configured for the email domain '@{email_domain}'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            connection.set_tenant(target_tenant)

        if is_demo_tenant():
            return demo_block_response()

        # Same reply whether or not the account exists, so this endpoint
        # can't be used to discover registered emails.
        user = User.objects.filter(email=email).first()
        if not user:
            return Response({"message": GENERIC_OTP_SENT}, status=status.HTTP_200_OK)

        try:
            otp_code = issue_otp("forgot", email)
        except OtpRateLimited:
            return otp_rate_limited_response()

        # Send Email
        try:
            from django.core.mail import EmailMultiAlternatives
            from django.template.loader import render_to_string

            context = {'otp_code': otp_code}
            html_content = render_to_string('emails/forgot_password_otp.html', context)
            text_content = f"CampusNexus Password Reset verification code: {otp_code}"

            msg = EmailMultiAlternatives(
                subject="Reset your CampusNexus Password",
                body=text_content,
                from_email=None,
                to=[email]
            )
            msg.attach_alternative(html_content, "text/html")
            msg.send()

            return Response({"message": GENERIC_OTP_SENT}, status=status.HTTP_200_OK)
        except Exception as e:
            try:
                send_mail(
                    "Reset your CampusNexus Password",
                    f"CampusNexus Password Reset verification code: {otp_code}",
                    None,
                    [email]
                )
                return Response({"message": GENERIC_OTP_SENT}, status=status.HTTP_200_OK)
            except Exception:
                return Response({"error": "Failed to send email. Please try again later."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ForgotPasswordVerifyOTPView(APIView):
    """
    Password Recovery: Step 2: Verify OTP and return a temporary single-use Reset Token.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp_verify'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        otp_provided = request.data.get('otp', '').strip()

        if not email or not otp_provided:
            return Response({"error": "Email and OTP are required."}, status=status.HTTP_400_BAD_REQUEST)

        # ── Auto-tenant routing by email domain ──
        if connection.schema_name == 'public':
            if '@' not in email:
                return Response({"error": "A valid email address is required."}, status=status.HTTP_400_BAD_REQUEST)
            email_domain = email.split('@')[-1]
            
            from tenants.models import Tenant
            target_tenant = Tenant.objects.filter(permitted_email_domain=email_domain).first()
            if not target_tenant:
                return Response(
                    {"error": f"No college registration is configured for the email domain '@{email_domain}'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            connection.set_tenant(target_tenant)

        if is_demo_tenant():
            return demo_block_response()

        if not check_otp("forgot", email, otp_provided):
            return Response({"error": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)

        # Generate a secure single-use reset token
        reset_token = secrets.token_urlsafe(32)
        cache.set(f"reset_token:{connection.schema_name}:{email}", reset_token, timeout=600)

        return Response({
            "message": "OTP verified successfully. You can now set your new password.",
            "reset_token": reset_token
        }, status=status.HTTP_200_OK)


class ForgotPasswordResetView(APIView):
    """
    Password Recovery: Step 3: Complete password reset using the token.
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = 'otp_verify'

    def post(self, request):
        email = request.data.get('email', '').strip().lower()
        reset_token = request.data.get('reset_token', '').strip()
        password = request.data.get('password', '')
        confirm_password = request.data.get('confirm_password', '')

        if not email or not reset_token or not password or not confirm_password:
            return Response({"error": "All parameters (email, reset_token, password, confirm_password) are required."}, status=status.HTTP_400_BAD_REQUEST)
        if password != confirm_password:
            return Response({"error": "Passwords do not match."}, status=status.HTTP_400_BAD_REQUEST)

        # ── Auto-tenant routing by email domain ──
        if connection.schema_name == 'public':
            if '@' not in email:
                return Response({"error": "A valid email address is required."}, status=status.HTTP_400_BAD_REQUEST)
            email_domain = email.split('@')[-1]
            
            from tenants.models import Tenant
            target_tenant = Tenant.objects.filter(permitted_email_domain=email_domain).first()
            if not target_tenant:
                return Response(
                    {"error": f"No college registration is configured for the email domain '@{email_domain}'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            connection.set_tenant(target_tenant)

        if is_demo_tenant():
            return demo_block_response()

        # Verify the reset token
        token_key = f"reset_token:{connection.schema_name}:{email}"
        cached_token = cache.get(token_key)
        if not cached_token or not hmac.compare_digest(cached_token, reset_token):
            return Response({"error": "Invalid, expired, or compromised reset token."}, status=status.HTTP_400_BAD_REQUEST)

        # Get User
        user = User.objects.filter(email=email).first()
        if not user:
            return Response({"error": "Invalid, expired, or compromised reset token."}, status=status.HTTP_400_BAD_REQUEST)

        error = password_error_response(password, user)
        if error:
            return error

        # Update Password
        user.set_password(password)
        user.save()

        # Single use
        cache.delete(token_key)

        return Response({"message": "Password reset completed successfully. You can now log in with your new password."}, status=status.HTTP_200_OK)



class ResetDeviceLockView(APIView):
    """
    Allow Faculty, Department Heads, or Management to reset a student's device lock.
    This is used when a student gets a new phone and needs to re-bind their account.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove]

    def post(self, request):
        student_id_str = request.data.get('student_id', '').strip()
        
        if not student_id_str:
            return Response({"error": "student_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        
        # Find the student profile by their student_id (e.g. STU001)
        profile = StudentProfile.objects.filter(student_id=student_id_str).first()
        if not profile:
            return Response({"error": f"Student with ID '{student_id_str}' not found."}, status=status.HTTP_404_NOT_FOUND)
        
        profile.locked_device_id = None
        profile.save()
        
        return Response(
            {
                "message": f"Device lock reset successfully for student {profile.user.get_full_name()} ({student_id_str}).",
                "student": profile.user.username
            },
            status=status.HTTP_200_OK
        )


class RequestBiometricResetView(APIView):
    """
    Allow a student to submit a request to reset their biometric data / device lock.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not hasattr(request.user, 'student_profile'):
            return Response({"error": "Only students can view reset requests."}, status=status.HTTP_400_BAD_REQUEST)
        
        profile = request.user.student_profile
        from ..models.device_reset import DeviceResetRequest
        
        latest_request = DeviceResetRequest.objects.filter(student=profile).order_by('-requested_at').first()
        if not latest_request:
            return Response({"has_request": False, "status": None}, status=status.HTTP_200_OK)
        
        return Response({
            "has_request": True,
            "status": latest_request.status,
            "requested_at": latest_request.requested_at,
            "reason": latest_request.reason
        }, status=status.HTTP_200_OK)

    def post(self, request):
        if not hasattr(request.user, 'student_profile'):
            return Response({"error": "Only students can submit biometric reset requests."}, status=status.HTTP_400_BAD_REQUEST)
        
        profile = request.user.student_profile
        reason = request.data.get('reason', 'Request biometric reset').strip()

        from ..models.device_reset import DeviceResetRequest
        
        # Check if there is already a pending request
        existing_request = DeviceResetRequest.objects.filter(student=profile, status='pending').first()
        if existing_request:
            return Response(
                {"error": "You already have a pending biometric reset request. Please wait for review or contact your HOD/Admin."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Create a new reset request
        DeviceResetRequest.objects.create(
            student=profile,
            reason=reason,
            status='pending'
        )

        return Response(
            {"message": "Biometric reset request submitted successfully. Please wait for HOD/Admin review."},
            status=status.HTTP_201_CREATED
        )


class LogoutAPIView(generics.GenericAPIView):
    serializer_class = LogoutSerializer
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        log_account_event(request.user, 'LOGOUT', request=request, object_repr=f"{request.user.username} logged out")
        return Response(status=status.HTTP_204_NO_CONTENT)


# ─────────────────────────────────────────────────────────────────────────────
# Profile Views
# ─────────────────────────────────────────────────────────────────────────────

class ManagementUserProfileView(APIView):
    """View all Management profiles. Only Management or SaaS Admin can access."""
    permission_classes = [IsAuthenticated, IsSaaSOrCollegeAdmin]

    def get(self, request):
        user = request.user
        group = get_user_group(user)

        # Non-superuser must specifically be Management to list all management profiles
        if not is_saas_admin(user) and group != 'Management':
            return Response(
                {"detail": "Only Management users or SaaS Admin can view management profiles."},
                status=status.HTTP_403_FORBIDDEN
            )

        if request.query_params.get('count_only') == 'true':
            return Response({"count": ManagementProfile.objects.count()}, status=status.HTTP_200_OK)

        management_profiles = ManagementProfile.objects.all().select_related('user', 'department')

        result = []
        for prof in management_profiles:
            result.append({
                "user": {
                    "username": prof.user.username, "email": prof.user.email,
                    "first_name": prof.user.first_name, "last_name": prof.user.last_name
                },
                "role": "Management",
                "employee_id": prof.employee_id,
                "department": prof.department.name if prof.department else None,
                "middle_name": prof.middle_name, "date_of_birth": prof.date_of_birth,
                "gender": prof.gender, "aadhaar_number": prof.aadhaar_number,
                "emergency_contact_name": prof.emergency_contact_name,
                "emergency_contact_relationship": prof.emergency_contact_relationship,
                "emergency_contact_phone": prof.emergency_contact_phone,
                "contact_number": prof.contact_number,
                "current_address_line1": prof.current_address_line1,
                "current_address_line2": prof.current_address_line2,
                "current_city": prof.current_city, "current_district": prof.current_district,
                "current_state": prof.current_state, "current_pincode": prof.current_pincode,
                "permanent_address_line1": prof.permanent_address_line1,
                "permanent_address_line2": prof.permanent_address_line2,
                "permanent_city": prof.permanent_city,
                "permanent_district": prof.permanent_district,
                "permanent_state": prof.permanent_state,
                "permanent_pincode": prof.permanent_pincode,
                "date_of_joining": prof.date_of_joining, "designation": prof.designation,
                "employee_type": prof.employee_type,
                "bank_account_number": prof.bank_account_number,
                "pan_number": prof.pan_number, "staff_role": prof.staff_role,
                "status": prof.status,
                "profile_picture": prof.profile_picture.url if prof.profile_picture else None,
                "assigned_responsibilities": prof.assigned_responsibilities,
                "office_location_details": prof.office_location_details,
            })
        return Response(result, status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group != 'Management':
            return Response({"detail": "You do not have permission to edit management profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.data.get('id') or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = ManagementProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = ManagementProfile.objects.get(id=employee_id)
        except (ManagementProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Management profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        profile_field_names = [
            'middle_name', 'date_of_birth', 'gender', 'aadhaar_number',
            'emergency_contact_name', 'emergency_contact_relationship', 'emergency_contact_phone',
            'contact_number', 'current_address_line1', 'current_address_line2',
            'current_city', 'current_district', 'current_state', 'current_pincode',
            'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
            'permanent_district', 'permanent_state', 'permanent_pincode',
            'date_of_joining', 'designation', 'employee_type',
            'bank_account_number', 'pan_number', 'staff_role', 'status',
            'assigned_responsibilities', 'office_location_details'
        ]
        return helper_update_employee_profile(profile, request, profile_field_names)

    def delete(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group != 'Management':
            return Response({"detail": "You do not have permission to delete management profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.query_params.get('id') or request.query_params.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = ManagementProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = ManagementProfile.objects.get(id=employee_id)
        except (ManagementProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Management profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        return helper_delete_employee_profile(profile)


class AdministratorUserProfileView(APIView):
    """View all Administrator profiles. Only Management or SaaS Admin can access."""
    permission_classes = [IsAuthenticated, IsSaaSOrCollegeAdmin]

    def get(self, request):
        user = request.user
        group = get_user_group(user)

        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response(
                {"detail": "You do not have permission to view administrator profiles."},
                status=status.HTTP_403_FORBIDDEN
            )

        if request.query_params.get('count_only') == 'true':
            return Response({"count": AdministratorProfile.objects.count()}, status=status.HTTP_200_OK)

        admin_profiles = AdministratorProfile.objects.all().select_related('user', 'department')

        result = []
        for prof in admin_profiles:
            result.append({
                "user": {
                    "username": prof.user.username, "email": prof.user.email,
                    "first_name": prof.user.first_name, "last_name": prof.user.last_name
                },
                "role": "Administrator",
                "employee_id": prof.employee_id,
                "department": prof.department.name if prof.department else None,
                "middle_name": prof.middle_name, "date_of_birth": prof.date_of_birth,
                "gender": prof.gender, "aadhaar_number": prof.aadhaar_number,
                "emergency_contact_name": prof.emergency_contact_name,
                "emergency_contact_relationship": prof.emergency_contact_relationship,
                "emergency_contact_phone": prof.emergency_contact_phone,
                "contact_number": prof.contact_number,
                "current_address_line1": prof.current_address_line1,
                "current_address_line2": prof.current_address_line2,
                "current_city": prof.current_city, "current_district": prof.current_district,
                "current_state": prof.current_state, "current_pincode": prof.current_pincode,
                "permanent_address_line1": prof.permanent_address_line1,
                "permanent_address_line2": prof.permanent_address_line2,
                "permanent_city": prof.permanent_city,
                "permanent_district": prof.permanent_district,
                "permanent_state": prof.permanent_state,
                "permanent_pincode": prof.permanent_pincode,
                "date_of_joining": prof.date_of_joining, "designation": prof.designation,
                "employee_type": prof.employee_type,
                "bank_account_number": prof.bank_account_number,
                "pan_number": prof.pan_number, "staff_role": prof.staff_role,
                "status": prof.status,
                "profile_picture": prof.profile_picture.url if prof.profile_picture else None,
                "assigned_responsibilities": prof.assigned_responsibilities,
            })
        return Response(result, status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to edit administrator profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.data.get('id') or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = AdministratorProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = AdministratorProfile.objects.get(id=employee_id)
        except (AdministratorProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Administrator profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        profile_field_names = [
            'middle_name', 'date_of_birth', 'gender', 'aadhaar_number',
            'emergency_contact_name', 'emergency_contact_relationship', 'emergency_contact_phone',
            'contact_number', 'current_address_line1', 'current_address_line2',
            'current_city', 'current_district', 'current_state', 'current_pincode',
            'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
            'permanent_district', 'permanent_state', 'permanent_pincode',
            'date_of_joining', 'designation', 'employee_type',
            'bank_account_number', 'pan_number', 'staff_role', 'status',
            'assigned_responsibilities'
        ]
        return helper_update_employee_profile(profile, request, profile_field_names)

    def delete(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to delete administrator profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.query_params.get('id') or request.query_params.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = AdministratorProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = AdministratorProfile.objects.get(id=employee_id)
        except (AdministratorProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Administrator profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        return helper_delete_employee_profile(profile)


class PrincipalUserProfileView(APIView):
    """
    List/edit/remove Principal profiles.
    GET: any College Admin. PUT/DELETE: Management or SaaS Admin only — the
    same people who may create a Principal (see StaffRegistrationView).
    """
    permission_classes = [IsAuthenticated, IsSaaSOrCollegeAdmin]

    PROFILE_FIELDS = [
        'middle_name', 'date_of_birth', 'gender', 'aadhaar_number',
        'emergency_contact_name', 'emergency_contact_relationship', 'emergency_contact_phone',
        'contact_number', 'current_address_line1', 'current_address_line2',
        'current_city', 'current_district', 'current_state', 'current_pincode',
        'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
        'permanent_district', 'permanent_state', 'permanent_pincode',
        'date_of_joining', 'designation', 'employee_type',
        'bank_account_number', 'pan_number', 'staff_role', 'status',
        'assigned_responsibilities',
    ]

    def _can_manage(self, user):
        return is_saas_admin(user) or get_user_group(user) == 'Management'

    def _get_profile(self, employee_id):
        profile = PrincipalProfile.objects.filter(employee_id=employee_id).first()
        if not profile:
            try:
                profile = PrincipalProfile.objects.get(id=employee_id)
            except (PrincipalProfile.DoesNotExist, ValueError, TypeError):
                return None
        return profile

    def get(self, request):
        if request.query_params.get('count_only') == 'true':
            return Response({"count": PrincipalProfile.objects.count()}, status=status.HTTP_200_OK)

        result = []
        for prof in PrincipalProfile.objects.all().select_related('user'):
            item = {
                "user": {
                    "username": prof.user.username, "email": prof.user.email,
                    "first_name": prof.user.first_name, "last_name": prof.user.last_name
                },
                "role": "Principal",
                "employee_id": prof.employee_id,
                "department": None,
                "profile_picture": prof.profile_picture.url if prof.profile_picture else None,
            }
            for field in self.PROFILE_FIELDS:
                item[field] = getattr(prof, field)
            result.append(item)
        return Response(result, status=status.HTTP_200_OK)

    def put(self, request):
        if not self._can_manage(request.user):
            return Response({"detail": "Only Management can edit Principal profiles."}, status=status.HTTP_403_FORBIDDEN)
        employee_id = request.data.get('id') or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
        profile = self._get_profile(employee_id)
        if not profile:
            return Response({"error": "Principal profile not found."}, status=status.HTTP_404_NOT_FOUND)
        return helper_update_employee_profile(profile, request, self.PROFILE_FIELDS)

    def delete(self, request):
        if not self._can_manage(request.user):
            return Response({"detail": "Only Management can remove a Principal."}, status=status.HTTP_403_FORBIDDEN)
        employee_id = request.query_params.get('id') or request.query_params.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
        profile = self._get_profile(employee_id)
        if not profile:
            return Response({"error": "Principal profile not found."}, status=status.HTTP_404_NOT_FOUND)
        return helper_delete_employee_profile(profile)


class HODCanListMixin:
    """
    GET is also open to a Department Head or Faculty member (their Staff page),
    scoped by _staff_list_scope() to their own department. PUT/DELETE keep the
    view's College-Admin-only permission_classes.
    """
    def get_permissions(self):
        if self.request.method == 'GET':
            return [IsAuthenticated(), RequiresAction("staff")()]
        return super().get_permissions()


# Fields a HOD/Faculty member may see for staff OUTSIDE their own department when
# browsing the college-wide directory (?scope=all) — enough to find and
# contact someone, none of the PII (Aadhaar, PAN, bank, addresses, DOB).
STAFF_DIRECTORY_FIELDS = (
    'id', 'user', 'role', 'employee_id', 'department', 'department_id',
    'designation', 'staff_role', 'status', 'contact_number',
)


def _hod_visible(rows, dept_id):
    """For a department-scoped caller, trim rows outside their department to STAFF_DIRECTORY_FIELDS."""
    if not dept_id:
        return rows
    return [r if r.get('department_id') == dept_id else {k: r[k] for k in STAFF_DIRECTORY_FIELDS if k in r} for r in rows]


def _staff_list_scope(user):
    """
    Returns (allowed, dept_id). dept_id is set when the caller is a Department
    Head or Faculty member, meaning the listing is limited to their department.
    """
    if is_saas_admin(user) or get_user_group(user) in ('Management', 'Administrator'):
        return True, None
    dept_id = own_department_id(user)
    return (True, dept_id) if dept_id else (False, None)


class TeachingStaffUserProfileView(HODCanListMixin, APIView):
    """View all Teaching Staff profiles. College Admins see all; HOD/Faculty see their own department."""
    permission_classes = [IsAuthenticated, IsSaaSOrCollegeAdmin]

    def get(self, request):
        allowed, dept_id = _staff_list_scope(request.user)
        if not allowed:
            return Response(
                {"detail": "You do not have permission to view teaching staff profiles."},
                status=status.HTTP_403_FORBIDDEN
            )
        # HOD/Faculty get their own department by default; ?scope=all opens the
        # college-wide directory, trimmed by _hod_visible() below.
        college_wide = request.query_params.get('scope') == 'all'
        scoped = TeachingStaffProfile.objects.filter(department_id=dept_id) if dept_id and not college_wide else TeachingStaffProfile.objects.all()

        if request.query_params.get('count_only') == 'true':
            return Response({"count": scoped.count()}, status=status.HTTP_200_OK)

        teaching_staff_profiles = scoped.select_related('user', 'department')

        result = []
        for prof in teaching_staff_profiles:
            result.append({
                "id": prof.id,
                "user": {
                    "username": prof.user.username, "email": prof.user.email,
                    "first_name": prof.user.first_name, "last_name": prof.user.last_name
                },
                "role": "Faculty",
                "employee_id": prof.employee_id,
                "department": prof.department.name if prof.department else None,
                "department_id": prof.department_id,
                "middle_name": prof.middle_name, "date_of_birth": prof.date_of_birth,
                "gender": prof.gender, "blood_group": prof.blood_group,
                "aadhaar_number": prof.aadhaar_number, "nationality": prof.nationality,
                "emergency_contact_name": prof.emergency_contact_name,
                "emergency_contact_relationship": prof.emergency_contact_relationship,
                "emergency_contact_phone": prof.emergency_contact_phone,
                "contact_number": prof.contact_number,
                "alternate_phone_number": prof.alternate_phone_number,
                "current_address_line1": prof.current_address_line1,
                "current_address_line2": prof.current_address_line2,
                "current_city": prof.current_city, "current_district": prof.current_district,
                "current_state": prof.current_state, "current_pincode": prof.current_pincode,
                "permanent_address_line1": prof.permanent_address_line1,
                "permanent_address_line2": prof.permanent_address_line2,
                "permanent_city": prof.permanent_city,
                "permanent_district": prof.permanent_district,
                "permanent_state": prof.permanent_state,
                "permanent_pincode": prof.permanent_pincode,
                "date_of_joining": prof.date_of_joining, "designation": prof.designation,
                "aicte_faculty_id": prof.aicte_faculty_id, "aicte_cadre": prof.aicte_cadre,
                "qualifications": prof.qualifications, "specializations": prof.specializations,
                "experience_years": prof.experience_years, "employee_type": prof.employee_type,
                "bank_account_number": prof.bank_account_number,
                "pan_number": prof.pan_number, "epf_esi_details": prof.epf_esi_details,
                "staff_role": prof.staff_role, "status": prof.status,
                "profile_picture": prof.profile_picture.url if prof.profile_picture else None,
                "office_room_number": prof.office_room_number,
                "research_interests": prof.research_interests,
                "publications_link": prof.publications_link,
                "replacement_availability_preferences": prof.replacement_availability_preferences,
            })
        return Response(_hod_visible(result, dept_id), status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to edit teaching staff profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.data.get('id') or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = TeachingStaffProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = TeachingStaffProfile.objects.get(id=employee_id)
        except (TeachingStaffProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Faculty profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        profile_field_names = [
            'middle_name', 'date_of_birth', 'gender', 'blood_group', 'aadhaar_number', 'nationality',
            'emergency_contact_name', 'emergency_contact_relationship', 'emergency_contact_phone',
            'contact_number', 'alternate_phone_number', 'current_address_line1', 'current_address_line2',
            'current_city', 'current_district', 'current_state', 'current_pincode',
            'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
            'permanent_district', 'permanent_state', 'permanent_pincode',
            'date_of_joining', 'designation', 'qualifications', 'specializations',
            'experience_years', 'employee_type', 'bank_account_number', 'pan_number',
            'epf_esi_details', 'staff_role', 'status', 'office_room_number',
            'research_interests', 'publications_link', 'replacement_availability_preferences',
            'aicte_faculty_id', 'aicte_cadre',
        ]
        return helper_update_employee_profile(profile, request, profile_field_names)

    def delete(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to delete teaching staff profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.query_params.get('id') or request.query_params.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = TeachingStaffProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = TeachingStaffProfile.objects.get(id=employee_id)
        except (TeachingStaffProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Faculty profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        return helper_delete_employee_profile(profile)


# Staff roles whose day job involves looking students up without being
# faculty (e.g. the Scholarship Officer adding a scholarship record).
STUDENT_LOOKUP_MODULES = {"scholarship", "fees", "library", "hostel", "clearance", "certificates", "tpo", "admissions", "bus-tracking", "rubrics"}


class StudentLookupView(APIView):
    """
    GET /api/students/lookup/?search=<text>
    Minimal student search for pickers: id, user_id, student_id, name and
    department only (no PII). Open to Faculty-and-above, plus non-teaching
    staff whose role has one of STUDENT_LOOKUP_MODULES — the full
    student/user/ list stays Faculty-and-above.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Q
        from .module_permissions import get_effective_allowed_modules

        user = request.user
        if get_user_group(user) in ('student', 'guardian') or not (
            is_faculty_or_above(user) or STUDENT_LOOKUP_MODULES & get_effective_allowed_modules(user)
        ):
            return Response({"error": "You do not have permission to look up students."}, status=status.HTTP_403_FORBIDDEN)

        search = (request.query_params.get('search') or '').strip()
        if len(search) < 2:
            return Response({"results": []}, status=status.HTTP_200_OK)

        qs = StudentProfile.objects.select_related('user', 'department').filter(
            Q(student_id__icontains=search) | Q(user__username__icontains=search)
            | Q(user__first_name__icontains=search) | Q(user__last_name__icontains=search)
            | Q(user__email__icontains=search)
        )
        qs = scope_students(qs, user)[:25]
        return Response({"results": [{
            "id": s.id,
            "user_id": s.user_id,
            "student_id": s.student_id,
            "name": s.user.get_full_name() or s.user.username,
            "department": s.department.name if s.department else None,
        } for s in qs]}, status=status.HTTP_200_OK)


class StudentUserProfileView(APIView):
    """
    View all Student profiles.
    Students cannot list other students — only Faculty and above can.
    """
    permission_classes = [IsAuthenticated, IsFacultyOrAbove, RequiresAction("student")]

    def get(self, request):
        user = request.user
        visible_students = scope_students(StudentProfile.objects.all(), user)

        if request.query_params.get('count_only') == 'true':
            return Response({"count": visible_students.count()}, status=status.HTTP_200_OK)

        student_profiles = visible_students.select_related('user', 'department')

        is_admin = is_saas_admin(user) or get_user_group(user) in ('Management', 'Administrator')

        search_query = request.query_params.get('search')
        if search_query:
            from django.db.models import Q
            student_profiles = student_profiles.filter(
                Q(student_id__icontains=search_query) |
                Q(user__username__icontains=search_query) |
                Q(user__first_name__icontains=search_query) |
                Q(user__last_name__icontains=search_query) |
                Q(user__email__icontains=search_query) |
                Q(department__name__icontains=search_query) |
                Q(contact_number__icontains=search_query)
            )

        # Filters by department, section, batch, and semester
        dept_id = request.query_params.get('department_id')
        if dept_id:
            student_profiles = student_profiles.filter(department_id=dept_id)

        sec = request.query_params.get('section_division') or request.query_params.get('section')
        if sec:
            student_profiles = student_profiles.filter(section_division__iexact=sec.strip())

        batch_name = request.query_params.get('batch_academic_year') or request.query_params.get('batch')
        if batch_name:
            student_profiles = student_profiles.filter(batch_academic_year__icontains=batch_name.strip())

        sem = request.query_params.get('current_semester_year') or request.query_params.get('semester')
        if sem:
            student_profiles = student_profiles.filter(current_semester_year__icontains=sem.strip())

        # Get pagination parameters
        page = request.query_params.get('page')
        page_size = request.query_params.get('page_size')

        total_count = student_profiles.count()

        try:
            page = int(page) if page else 1
            page_size = int(page_size) if page_size else 10
        except ValueError:
            page = 1
            page_size = 10
        
        start = (page - 1) * page_size
        end = start + page_size
        student_profiles = student_profiles[start:end]

        result = []
        for stud in student_profiles:
            result.append({
                "id": stud.id,
                "user_id": stud.user.id,
                "user": {
                    "username": stud.user.username, "email": stud.user.email,
                    "first_name": stud.user.first_name, "last_name": stud.user.last_name
                },
                "role": "Student",
                "student_id": stud.student_id,
                "department": stud.department.name if stud.department else None,
                "department_id": stud.department.id if stud.department else None,
                "middle_name": stud.middle_name, "date_of_birth": stud.date_of_birth,
                "gender": stud.gender, "blood_group": stud.blood_group,
                "aadhaar_number": stud.aadhaar_number if is_admin else mask_sensitive_field(stud.aadhaar_number), "nationality": stud.nationality,
                "religion": stud.religion, "category": stud.category, "caste_category": stud.caste_category,
                "disability_status": stud.disability_status,
                "disability_details": stud.disability_details,
                "emergency_contact_name": stud.emergency_contact_name,
                "emergency_contact_relationship": stud.emergency_contact_relationship,
                "emergency_contact_phone": stud.emergency_contact_phone,
                "contact_number": stud.contact_number,
                "alternate_phone_number": stud.alternate_phone_number,
                "current_address_line1": stud.current_address_line1,
                "current_address_line2": stud.current_address_line2,
                "current_city": stud.current_city, "current_district": stud.current_district,
                "current_state": stud.current_state, "current_pincode": stud.current_pincode,
                "permanent_address_line1": stud.permanent_address_line1,
                "permanent_address_line2": stud.permanent_address_line2,
                "permanent_city": stud.permanent_city,
                "permanent_district": stud.permanent_district,
                "permanent_state": stud.permanent_state,
                "permanent_pincode": stud.permanent_pincode,
                "admission_date": stud.admission_date,
                "admission_number": stud.admission_number,
                "admission_type": stud.admission_type,
                "program_enrolled_in": stud.program_enrolled_in if stud.program_enrolled_in else None,
                "batch_academic_year": stud.batch_academic_year,
                "current_semester_year": stud.current_semester_year,
                "section_division": stud.section_division,
                "previous_school_college": stud.previous_school_college,
                "tenth_marksheet_percentage": stud.tenth_marksheet_percentage,
                "twelfth_marksheet_percentage": stud.twelfth_marksheet_percentage,
                "status": stud.status,
                "profile_picture": stud.profile_picture.url if stud.profile_picture else None,
                "biometric_id": stud.biometric_id,
                "hostel_transport_details": stud.hostel_transport_details,
                "scholarship_fee_concession_details": stud.scholarship_fee_concession_details,
                "medical_conditions_allergies": stud.medical_conditions_allergies,
                "extracurricular_interests": stud.extracurricular_interests,
            })
        return Response({
            "total_count": total_count,
            "page": page,
            "page_size": page_size,
            "results": result
        }, status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator', 'Department Head'):
            return Response({"detail": "You do not have permission to edit student profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        student_id = request.data.get('id') or request.data.get('student_id')
        if not student_id:
            return Response({"error": "Student profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        visible_students = scope_students(StudentProfile.objects.all(), user)
        try:
            profile = visible_students.filter(student_id=student_id).first()
            if not profile:
                profile = visible_students.get(id=student_id)
        except (StudentProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Student profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        if group == 'Department Head' and not is_saas_admin(user):
            hod_profile = getattr(user, 'department_head_profile', None)
            if not hod_profile or hod_profile.department != profile.department:
                return Response({"detail": "You can only edit student profiles from your own department."}, status=status.HTTP_403_FORBIDDEN)

        user_data = request.data.get('user', {})
        django_user = profile.user

        new_email = user_data.get('email')
        new_username = user_data.get('username')
        identity_changing = (new_email and new_email != django_user.email) or \
            (new_username and new_username != django_user.username)
        if identity_changing and is_demo_tenant():
            return demo_block_response()

        if new_email and new_email != django_user.email:
            if User.objects.filter(email=new_email).exclude(id=django_user.id).exists():
                return Response({"error": "A user with this email already exists."}, status=status.HTTP_400_BAD_REQUEST)
            django_user.email = new_email

        if new_username and new_username != django_user.username:
            if User.objects.filter(username=new_username).exclude(id=django_user.id).exists():
                return Response({"error": "A user with this username already exists."}, status=status.HTTP_400_BAD_REQUEST)
            django_user.username = new_username
            
        if 'first_name' in user_data:
            django_user.first_name = user_data['first_name']
        if 'last_name' in user_data:
            django_user.last_name = user_data['last_name']

        # Synchronize Django User is_active status with frontend edits
        if 'is_active' in user_data:
            is_act = user_data['is_active']
            django_user.is_active = (is_act.lower() == 'true') if isinstance(is_act, str) else bool(is_act)
        elif 'is_active' in request.data:
            is_act = request.data['is_active']
            django_user.is_active = (is_act.lower() == 'true') if isinstance(is_act, str) else bool(is_act)
        elif 'status' in request.data:
            django_user.is_active = (request.data['status'].lower() == 'active')

        django_user.save()

        profile_field_names = [
            'middle_name', 'contact_number', 'date_of_birth', 'gender', 'blood_group',
            'aadhaar_number', 'nationality', 'emergency_contact_name',
            'emergency_contact_relationship', 'emergency_contact_phone', 'alternate_phone_number',
            'current_address_line1', 'current_address_line2', 'current_city',
            'current_district', 'current_state', 'current_pincode',
            'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
            'permanent_district', 'permanent_state', 'permanent_pincode',
            'religion', 'category', 'caste_category', 'disability_status', 'disability_details',
            'admission_date', 'admission_number', 'admission_type', 'batch_academic_year', 'current_semester_year',
            'section_division', 'previous_school_college', 'tenth_marksheet_percentage',
            'twelfth_marksheet_percentage', 'biometric_id', 'hostel_transport_details',
            'scholarship_fee_concession_details', 'medical_conditions_allergies',
            'extracurricular_interests', 'status'
        ]
        
        for field in profile_field_names:
            if field in request.data:
                val = request.data[field]
                # Parse frontend string values for boolean and nullable fields
                if field == 'disability_status' and isinstance(val, str):
                    if val.lower() == 'true':
                        val = True
                    elif val.lower() == 'false':
                        val = False
                    elif val.lower() in ('none', 'null', ''):
                        val = None
                elif field in ('date_of_birth', 'admission_date') and val in ('', 'null', 'None'):
                    val = None
                elif field in ('tenth_marksheet_percentage', 'twelfth_marksheet_percentage') and val in ('', 'null', 'None'):
                    val = None
                setattr(profile, field, val)
                
        dept_id = request.data.get('department_id')
        if dept_id:
            from ..models.department import Department
            try:
                profile.department = Department.objects.get(id=dept_id)
            except Department.DoesNotExist:
                return Response({"error": "Department not found."}, status=status.HTTP_400_BAD_REQUEST)
                
        profile.save()
        return Response({"message": "Student profile updated successfully."}, status=status.HTTP_200_OK)

    def delete(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to delete student profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        student_id = request.query_params.get('id') or request.query_params.get('student_id')
        if not student_id:
            return Response({"error": "Student profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        visible_students = scope_students(StudentProfile.objects.all(), user)
        try:
            profile = visible_students.filter(student_id=student_id).first()
            if not profile:
                profile = visible_students.get(id=student_id)
        except (StudentProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Student profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        django_user = profile.user
        django_user.delete()
        
        return Response({"message": "Student profile deleted successfully."}, status=status.HTTP_200_OK)


class DepartmentHeadUserProfileView(HODCanListMixin, APIView):
    """View all Department Head profiles. College Admins see all; HOD/Faculty see their own department's HOD."""
    permission_classes = [IsAuthenticated, IsSaaSOrCollegeAdmin]

    def get(self, request):
        allowed, dept_id = _staff_list_scope(request.user)
        if not allowed:
            return Response(
                {"detail": "You do not have permission to view department head profiles."},
                status=status.HTTP_403_FORBIDDEN
            )
        # HOD/Faculty get their own department by default; ?scope=all opens the
        # college-wide directory, trimmed by _hod_visible() below.
        college_wide = request.query_params.get('scope') == 'all'
        scoped = DepartmentHeadProfile.objects.filter(department_id=dept_id) if dept_id and not college_wide else DepartmentHeadProfile.objects.all()

        if request.query_params.get('count_only') == 'true':
            return Response({"count": scoped.count()}, status=status.HTTP_200_OK)

        profiles = scoped.select_related('user', 'department')

        result = []
        for prof in profiles:
            result.append({
                "id": prof.id,
                "user": {
                    "username": prof.user.username, "email": prof.user.email,
                    "first_name": prof.user.first_name, "last_name": prof.user.last_name
                },
                "role": "Department Head",
                "employee_id": prof.employee_id,
                "department": prof.department.name if prof.department else None,
                "department_id": prof.department_id,
                "middle_name": prof.middle_name, "date_of_birth": prof.date_of_birth,
                "gender": prof.gender, "aadhaar_number": prof.aadhaar_number,
                "emergency_contact_name": prof.emergency_contact_name,
                "emergency_contact_relationship": prof.emergency_contact_relationship,
                "emergency_contact_phone": prof.emergency_contact_phone,
                "contact_number": prof.contact_number,
                "current_address_line1": prof.current_address_line1, "current_address_line2": prof.current_address_line2,
                "current_city": prof.current_city, "current_district": prof.current_district,
                "current_state": prof.current_state, "current_pincode": prof.current_pincode,
                "permanent_address_line1": prof.permanent_address_line1, "permanent_address_line2": prof.permanent_address_line2,
                "permanent_city": prof.permanent_city, "permanent_district": prof.permanent_district,
                "permanent_state": prof.permanent_state, "permanent_pincode": prof.permanent_pincode,
                "date_of_joining": prof.date_of_joining, "designation": prof.designation,
                "employee_type": prof.employee_type, "bank_account_number": prof.bank_account_number,
                "pan_number": prof.pan_number, "staff_role": prof.staff_role, "status": prof.status,
                "profile_picture": prof.profile_picture.url if prof.profile_picture else None,
            })
        return Response(_hod_visible(result, dept_id), status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to edit department head profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.data.get('id') or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = DepartmentHeadProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = DepartmentHeadProfile.objects.get(id=employee_id)
        except (DepartmentHeadProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Department Head profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        profile_field_names = [
            'middle_name', 'date_of_birth', 'gender', 'aadhaar_number',
            'emergency_contact_name', 'emergency_contact_relationship', 'emergency_contact_phone',
            'contact_number', 'current_address_line1', 'current_address_line2',
            'current_city', 'current_district', 'current_state', 'current_pincode',
            'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
            'permanent_district', 'permanent_state', 'permanent_pincode',
            'date_of_joining', 'designation', 'employee_type',
            'bank_account_number', 'pan_number', 'staff_role', 'status'
        ]
        return helper_update_employee_profile(profile, request, profile_field_names)

    def delete(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to delete department head profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.query_params.get('id') or request.query_params.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = DepartmentHeadProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = DepartmentHeadProfile.objects.get(id=employee_id)
        except (DepartmentHeadProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Department Head profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        return helper_delete_employee_profile(profile)


class NonTeachingStaffUserProfileView(HODCanListMixin, APIView):
    """View all Support Staff profiles. College Admins see all; HOD/Faculty see their own department."""
    permission_classes = [IsAuthenticated, IsSaaSOrCollegeAdmin]

    def get(self, request):
        allowed, dept_id = _staff_list_scope(request.user)
        if not allowed:
            return Response(
                {"detail": "You do not have permission to view support staff profiles."},
                status=status.HTTP_403_FORBIDDEN
            )
        # HOD/Faculty get their own department by default; ?scope=all opens the
        # college-wide directory, trimmed by _hod_visible() below.
        college_wide = request.query_params.get('scope') == 'all'
        scoped = NonTeachingStaffProfile.objects.filter(department_id=dept_id) if dept_id and not college_wide else NonTeachingStaffProfile.objects.all()

        if request.query_params.get('count_only') == 'true':
            return Response({"count": scoped.count()}, status=status.HTTP_200_OK)

        profiles = scoped.select_related('user', 'department').prefetch_related('user__groups')

        result = []
        for prof in profiles:
            result.append({
                "id": prof.id,
                "user": {
                    "username": prof.user.username, "email": prof.user.email,
                    "first_name": prof.user.first_name, "last_name": prof.user.last_name
                },
                # Covers Support Staff plus every functional non-teaching role
                # (Librarian, Hostel Warden, ...) — label each with their
                # actual group instead of hardcoding 'Support Staff'.
                "role": get_user_group(prof.user) or "Support Staff",
                "employee_id": prof.employee_id,
                "department": prof.department.name if prof.department else None,
                "department_id": prof.department_id,
                "middle_name": prof.middle_name, "date_of_birth": prof.date_of_birth,
                "gender": prof.gender, "aadhaar_number": prof.aadhaar_number,
                "emergency_contact_name": prof.emergency_contact_name,
                "emergency_contact_relationship": prof.emergency_contact_relationship,
                "emergency_contact_phone": prof.emergency_contact_phone,
                "contact_number": prof.contact_number,
                "current_address_line1": prof.current_address_line1, "current_address_line2": prof.current_address_line2,
                "current_city": prof.current_city, "current_district": prof.current_district,
                "current_state": prof.current_state, "current_pincode": prof.current_pincode,
                "permanent_address_line1": prof.permanent_address_line1, "permanent_address_line2": prof.permanent_address_line2,
                "permanent_city": prof.permanent_city, "permanent_district": prof.permanent_district,
                "permanent_state": prof.permanent_state, "permanent_pincode": prof.permanent_pincode,
                "date_of_joining": prof.date_of_joining, "designation": prof.designation,
                "employee_type": prof.employee_type, "bank_account_number": prof.bank_account_number,
                "pan_number": prof.pan_number, "staff_role": prof.staff_role, "status": prof.status,
                "profile_picture": prof.profile_picture.url if prof.profile_picture else None,
                "assigned_responsibilities": prof.assigned_responsibilities,
                "is_in_charge": prof.is_in_charge,
            })
        return Response(_hod_visible(result, dept_id), status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to edit support staff profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.data.get('id') or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = NonTeachingStaffProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = NonTeachingStaffProfile.objects.get(id=employee_id)
        except (NonTeachingStaffProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Support Staff profile not found."}, status=status.HTTP_404_NOT_FOUND)

        # is_in_charge lets this person add members to their own team (see TEAM_CREATABLE_ROLES).
        profile_field_names = ['is_in_charge',
            'middle_name', 'date_of_birth', 'gender', 'aadhaar_number',
            'emergency_contact_name', 'emergency_contact_relationship', 'emergency_contact_phone',
            'contact_number', 'current_address_line1', 'current_address_line2',
            'current_city', 'current_district', 'current_state', 'current_pincode',
            'permanent_address_line1', 'permanent_address_line2', 'permanent_city',
            'permanent_district', 'permanent_state', 'permanent_pincode',
            'date_of_joining', 'designation', 'employee_type',
            'bank_account_number', 'pan_number', 'staff_role', 'status',
            'assigned_responsibilities'
        ]
        return helper_update_employee_profile(profile, request, profile_field_names)

    def delete(self, request):
        user = request.user
        group = get_user_group(user)
        if not is_saas_admin(user) and group not in ('Management', 'Administrator'):
            return Response({"detail": "You do not have permission to delete support staff profiles."}, status=status.HTTP_403_FORBIDDEN)
            
        employee_id = request.query_params.get('id') or request.query_params.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee profile id is required."}, status=status.HTTP_400_BAD_REQUEST)
            
        try:
            profile = NonTeachingStaffProfile.objects.filter(employee_id=employee_id).first()
            if not profile:
                profile = NonTeachingStaffProfile.objects.get(id=employee_id)
        except (NonTeachingStaffProfile.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Support Staff profile not found."}, status=status.HTTP_404_NOT_FOUND)
            
        return helper_delete_employee_profile(profile)


class UserProfileView(APIView):
    """Return the requesting user's own profile."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        usergroup = get_user_group(user)

        # Get tenant info
        tenant = getattr(connection, 'tenant', None)
        tenant_name = getattr(tenant, 'name', None) or (tenant.schema_name if tenant and hasattr(tenant, 'schema_name') else None)
        tenant_logo = None
        if tenant and hasattr(tenant, 'logo') and tenant.logo:
            try:
                tenant_logo = request.build_absolute_uri(tenant.logo.url)
            except (ValueError, AttributeError):
                pass

        profile_data = {}

        if usergroup == 'student':
            profile = StudentProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Student profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "student_id": profile.student_id,
                "department": profile.department.name if profile.department else None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender, "blood_group": profile.blood_group,
                "aadhaar_number": mask_sensitive_field(profile.aadhaar_number), "nationality": profile.nationality,
                "religion": profile.religion, "category": profile.category,
                "disability_status": profile.disability_status, "disability_details": profile.disability_details,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number, "alternate_phone_number": profile.alternate_phone_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "admission_date": profile.admission_date, "admission_number": profile.admission_number,
                "program_enrolled_in": profile.program_enrolled_in if profile.program_enrolled_in else None,
                "batch_academic_year": profile.batch_academic_year, "current_semester_year": profile.current_semester_year,
                "section_division": profile.section_division, "previous_school_college": profile.previous_school_college,
                "tenth_marksheet_percentage": profile.tenth_marksheet_percentage,
                "twelfth_marksheet_percentage": profile.twelfth_marksheet_percentage,
                "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
                "biometric_id": profile.biometric_id, "hostel_transport_details": profile.hostel_transport_details,
                "scholarship_fee_concession_details": profile.scholarship_fee_concession_details,
                "medical_conditions_allergies": profile.medical_conditions_allergies,
                "extracurricular_interests": profile.extracurricular_interests,
            }

        elif usergroup == 'Faculty':
            profile = TeachingStaffProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Faculty profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "employee_id": profile.employee_id,
                "department": profile.department.name if profile.department else None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender, "blood_group": profile.blood_group,
                "aadhaar_number": profile.aadhaar_number, "nationality": profile.nationality,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number, "alternate_phone_number": profile.alternate_phone_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "date_of_joining": profile.date_of_joining, "designation": profile.designation,
                "qualifications": profile.qualifications, "specializations": profile.specializations,
                "experience_years": profile.experience_years, "employee_type": profile.employee_type,
                "bank_account_number": mask_sensitive_field(profile.bank_account_number), "pan_number": mask_sensitive_field(profile.pan_number),
                "epf_esi_details": profile.epf_esi_details, "staff_role": profile.staff_role, "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
                "office_room_number": profile.office_room_number, "research_interests": profile.research_interests,
                "publications_link": profile.publications_link,
                "replacement_availability_preferences": profile.replacement_availability_preferences,
            }
            # Mask Aadhaar on profile_data
            profile_data["aadhaar_number"] = mask_sensitive_field(profile.aadhaar_number)

        elif usergroup in NON_TEACHING_STAFF_ROLES:
            profile = NonTeachingStaffProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": f"{usergroup} profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "employee_id": profile.employee_id,
                "department": profile.department.name if profile.department else None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender, "aadhaar_number": profile.aadhaar_number,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "date_of_joining": profile.date_of_joining, "designation": profile.designation,
                "employee_type": profile.employee_type, "bank_account_number": mask_sensitive_field(profile.bank_account_number),
                "pan_number": mask_sensitive_field(profile.pan_number), "staff_role": profile.staff_role, "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
                "assigned_responsibilities": profile.assigned_responsibilities,
            }
            # Mask Aadhaar
            profile_data["aadhaar_number"] = mask_sensitive_field(profile.aadhaar_number)

        elif usergroup == 'Management':
            profile = ManagementProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Management profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "employee_id": profile.employee_id,
                "department": profile.department.name if profile.department else None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender, "aadhaar_number": profile.aadhaar_number,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "date_of_joining": profile.date_of_joining, "designation": profile.designation,
                "employee_type": profile.employee_type, "bank_account_number": profile.bank_account_number,
                "pan_number": profile.pan_number, "staff_role": profile.staff_role, "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
                "assigned_responsibilities": profile.assigned_responsibilities,
                "office_location_details": profile.office_location_details,
            }

        elif usergroup == 'Administrator':
            profile = AdministratorProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Administrator profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "employee_id": profile.employee_id,
                "department": profile.department.name if profile.department else None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender, "aadhaar_number": profile.aadhaar_number,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "date_of_joining": profile.date_of_joining, "designation": profile.designation,
                "employee_type": profile.employee_type, "bank_account_number": mask_sensitive_field(profile.bank_account_number),
                "pan_number": mask_sensitive_field(profile.pan_number), "staff_role": profile.staff_role, "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
                "assigned_responsibilities": profile.assigned_responsibilities,
            }
            # Mask Aadhaar
            profile_data["aadhaar_number"] = mask_sensitive_field(profile.aadhaar_number)

        elif usergroup == 'Principal':
            profile = PrincipalProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Principal profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "employee_id": profile.employee_id,
                "department": None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "date_of_joining": profile.date_of_joining, "designation": profile.designation,
                "employee_type": profile.employee_type, "bank_account_number": mask_sensitive_field(profile.bank_account_number),
                "pan_number": mask_sensitive_field(profile.pan_number), "staff_role": profile.staff_role, "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
                "assigned_responsibilities": profile.assigned_responsibilities,
                "aadhaar_number": mask_sensitive_field(profile.aadhaar_number),
            }

        elif usergroup == 'Department Head':
            profile = DepartmentHeadProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Department Head profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "employee_id": profile.employee_id,
                "department": profile.department.name if profile.department else None,
                "middle_name": profile.middle_name, "date_of_birth": profile.date_of_birth,
                "gender": profile.gender, "aadhaar_number": profile.aadhaar_number,
                "emergency_contact_name": profile.emergency_contact_name,
                "emergency_contact_relationship": profile.emergency_contact_relationship,
                "emergency_contact_phone": profile.emergency_contact_phone,
                "contact_number": profile.contact_number,
                "current_address_line1": profile.current_address_line1, "current_address_line2": profile.current_address_line2,
                "current_city": profile.current_city, "current_district": profile.current_district,
                "current_state": profile.current_state, "current_pincode": profile.current_pincode,
                "permanent_address_line1": profile.permanent_address_line1, "permanent_address_line2": profile.permanent_address_line2,
                "permanent_city": profile.permanent_city, "permanent_district": profile.permanent_district,
                "permanent_state": profile.permanent_state, "permanent_pincode": profile.permanent_pincode,
                "date_of_joining": profile.date_of_joining, "designation": profile.designation,
                "employee_type": profile.employee_type, "bank_account_number": mask_sensitive_field(profile.bank_account_number),
                "pan_number": mask_sensitive_field(profile.pan_number), "staff_role": profile.staff_role, "status": profile.status,
                "profile_picture": profile.profile_picture.url if profile.profile_picture else None,
            }
            # Mask Aadhaar
            profile_data["aadhaar_number"] = mask_sensitive_field(profile.aadhaar_number)

        elif usergroup == 'guardian':
            from ..models.profile import GuardianProfile
            profile = GuardianProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Guardian profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "guardian_id": profile.guardian_id,
                "contact_number": profile.contact_number,
                "alternate_phone_number": profile.alternate_phone_number,
                "address": profile.address,
                "status": profile.status,
            }

        elif usergroup == 'CA':
            from ..models.audit_portal import AuditorProfile
            profile = AuditorProfile.objects.filter(user=user).first()
            if not profile:
                return Response({"detail": "Auditor profile not found."}, status=status.HTTP_404_NOT_FOUND)
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": usergroup, "tenant": tenant_name,
                "firm_name": profile.firm_name,
                "icai_membership_number": profile.icai_membership_number,
                "contact_number": profile.contact_number,
                "status": profile.status,
            }

        elif is_saas_admin(user):
            # SaaS Admin has no profile record in tenant — return basic user info
            profile_data = {
                "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name},
                "role": "SaaS Admin",
                "is_superuser": True,
                "tenant": tenant_name,
            }

        else:
            return Response({"detail": "User group not recognized."}, status=status.HTTP_400_BAD_REQUEST)

        # Retrieve consent status and user/profile ID formatting safely
        try:
            profile_obj = locals().get('profile', None)
            if profile_obj:
                profile_data["user_id"] = user.id
                profile_data["profile"] = {
                    "id": profile_obj.id,
                    "department_id": profile_obj.department.id if hasattr(profile_obj, 'department') and profile_obj.department else None,
                }
                if hasattr(profile_obj, 'consent_given'):
                    profile_data["consent_given"] = profile_obj.consent_given
                else:
                    profile_data["consent_given"] = True
            else:
                profile_data["consent_given"] = True
        except Exception:
            profile_data["consent_given"] = True

        profile_data["tenant_logo"] = tenant_logo

        # Surface any bus driver/conductor "additional charge" so the mobile app
        # can gate the Conductor Panel on the actual BusRoute assignment.
        if usergroup and usergroup != 'student':
            from django.db.models import Q
            from campusflow_app.models import BusRoute
            assigned_route = BusRoute.objects.filter(
                Q(driver=user) | Q(conductor=user), is_active=True
            ).first()
            profile_data["is_bus_driver"] = bool(assigned_route and assigned_route.driver_id == user.id)
            profile_data["is_bus_conductor"] = bool(assigned_route and assigned_route.conductor_id == user.id)
            profile_data["bus_route_id"] = assigned_route.id if assigned_route else None

        profile_data["tenant_type"] = getattr(tenant, "tenant_type", "college")
        return Response(profile_data, status=status.HTTP_200_OK)

    def put(self, request):
        user = request.user
        profile = get_user_profile_by_user(user)
        
        if not profile and not is_saas_admin(user):
            return Response({"detail": "Profile not found."}, status=status.HTTP_404_NOT_FOUND)

        if profile:
            contact_number = request.data.get('contact_number')
            if contact_number is not None:
                profile.contact_number = contact_number
                
            alternate_phone_number = request.data.get('alternate_phone_number')
            if alternate_phone_number is not None and hasattr(profile, 'alternate_phone_number'):
                profile.alternate_phone_number = alternate_phone_number
                
            profile.save()

        user_data = request.data.get('user', {})
        if isinstance(user_data, dict):
            first_name = user_data.get('first_name')
            if first_name is not None:
                user.first_name = first_name
            last_name = user_data.get('last_name')
            if last_name is not None:
                user.last_name = last_name
            user.save()

        return Response({"message": "Profile updated successfully."}, status=status.HTTP_200_OK)



# ─────────────────────────────────────────────────────────────────────────────
# Hierarchical Approval Views
# ─────────────────────────────────────────────────────────────────────────────

def get_user_profile_by_user(user):
    """Helper to get the profile object for any user based on their group or profile relations."""
    group = get_user_group(user)
    if group == 'student': return getattr(user, 'student_profile', None)
    if group == 'Faculty': return getattr(user, 'teaching_staff_profile', None)
    if group in NON_TEACHING_STAFF_ROLES: return getattr(user, 'non_teaching_staff_profile', None)
    if group == 'Management': return getattr(user, 'management_profile', None)
    if group == 'Administrator': return getattr(user, 'administrator_profile', None)
    if group == 'Principal': return getattr(user, 'principal_profile', None)
    if group == 'Department Head': return getattr(user, 'department_head_profile', None)
    if group == 'CA': return getattr(user, 'auditor_profile', None)
    if group == 'guardian': return getattr(user, 'guardian_profile', None)

    # Fallback to direct reverse relations if group is not set on the user yet
    for attr in ('teaching_staff_profile', 'department_head_profile', 'non_teaching_staff_profile', 'student_profile', 'management_profile', 'administrator_profile', 'principal_profile', 'auditor_profile', 'guardian_profile'):
        profile = getattr(user, attr, None)
        if profile is not None:
            return profile
    return None

def helper_update_employee_profile(profile, request, profile_field_names):
    user_data = request.data.get('user', {})
    django_user = profile.user

    new_email = user_data.get('email')
    new_username = user_data.get('username')
    identity_changing = (new_email and new_email != django_user.email) or \
        (new_username and new_username != django_user.username)
    if identity_changing and is_demo_tenant():
        return demo_block_response()

    if new_email and new_email != django_user.email:
        if User.objects.filter(email=new_email).exclude(id=django_user.id).exists():
            return Response({"error": "A user with this email already exists."}, status=status.HTTP_400_BAD_REQUEST)
        django_user.email = new_email

    if new_username and new_username != django_user.username:
        if User.objects.filter(username=new_username).exclude(id=django_user.id).exists():
            return Response({"error": "A user with this username already exists."}, status=status.HTTP_400_BAD_REQUEST)
        django_user.username = new_username
        
    if 'first_name' in user_data:
        django_user.first_name = user_data['first_name']
    if 'last_name' in user_data:
        django_user.last_name = user_data['last_name']

    if 'is_active' in user_data:
        is_act = user_data['is_active']
        django_user.is_active = (is_act.lower() == 'true') if isinstance(is_act, str) else bool(is_act)
    elif 'is_active' in request.data:
        is_act = request.data['is_active']
        django_user.is_active = (is_act.lower() == 'true') if isinstance(is_act, str) else bool(is_act)
    elif 'status' in request.data:
        django_user.is_active = (request.data['status'].lower() == 'active')

    django_user.save()

    for field in profile_field_names:
        if field in request.data:
            val = request.data[field]
            if field in ('date_of_birth', 'date_of_joining') and val in ('', 'null', 'None'):
                val = None
            elif field == 'experience_years' and val in ('', 'null', 'None'):
                val = None
            setattr(profile, field, val)

    dept_id = request.data.get('department_id')
    if dept_id and hasattr(profile, 'department'):
        from ..models.department import Department
        try:
            profile.department = Department.objects.get(id=dept_id)
        except Department.DoesNotExist:
            return Response({"error": "Department not found."}, status=status.HTTP_400_BAD_REQUEST)

    profile.save()
    return Response({"message": f"{profile.__class__.__name__} updated successfully."}, status=status.HTTP_200_OK)

def helper_delete_employee_profile(profile):
    django_user = profile.user
    django_user.delete()
    return Response({"message": f"{profile.__class__.__name__} deleted successfully."}, status=status.HTTP_200_OK)


class PendingApprovalsView(APIView):
    """
    List all users pending approval based on the requester's permissions.
    Hierarchy:
    - Admin/Management: See all pending HODs, Faculty, and Support.
    - HOD: See pending Faculty and Support in their own department.
    """
    permission_classes = [IsAuthenticated, IsNotStudent]

    def get(self, request):
        user = request.user
        user_group = get_user_group(user)
        is_admin = is_saas_admin(user) or user_group in ('Management', 'Administrator')
        is_hod = user_group == 'Department Head'
        
        hod_dept = None
        if is_hod:
            hod_profile = getattr(user, 'department_head_profile', None)
            if hod_profile:
                hod_dept = hod_profile.department

        pending_users = []

        # Helper to format user data
        def format_pending(profile, role):
            dept_name = None
            if hasattr(profile, 'department') and profile.department:
                dept_name = profile.department.name
            return {
                "user_id": profile.user.id,
                "username": profile.user.username,
                "email": profile.user.email,
                "full_name": profile.user.get_full_name(),
                "role": role,
                "department": dept_name,
                "employee_id": getattr(profile, 'employee_id', None) or getattr(profile, 'student_id', None),
                "student_id": getattr(profile, 'student_id', None),
                "date_joined": profile.user.date_joined
            }

        # 1. If Admin: Collect everything pending
        if is_admin:
            for p in DepartmentHeadProfile.objects.filter(status='pending'):
                pending_users.append(format_pending(p, 'Department Head'))
            for p in TeachingStaffProfile.objects.filter(status='pending'):
                pending_users.append(format_pending(p, 'Faculty'))
            for p in NonTeachingStaffProfile.objects.filter(status='pending'):
                # Non-teaching covers Support Staff plus every functional role
                # (Librarian, Hostel Warden, ...) — label with the user's actual
                # group rather than hardcoding 'Support Staff' for all of them.
                pending_users.append(format_pending(p, get_user_group(p.user) or 'Support Staff'))
            for p in StudentProfile.objects.filter(status='pending'):
                pending_users.append(format_pending(p, 'Student'))

        # 2. If HOD: Collect Faculty, Support, and Students in their department
        elif is_hod and hod_dept:
            for p in TeachingStaffProfile.objects.filter(status='pending', department=hod_dept):
                pending_users.append(format_pending(p, 'Faculty'))
            for p in NonTeachingStaffProfile.objects.filter(status='pending', department=hod_dept):
                pending_users.append(format_pending(p, get_user_group(p.user) or 'Support Staff'))
            for p in StudentProfile.objects.filter(status='pending', department=hod_dept):
                pending_users.append(format_pending(p, 'Student'))
        
        else:
            return Response({"detail": "You do not have permission to view pending approvals."}, status=status.HTTP_403_FORBIDDEN)

        return Response(pending_users, status=status.HTTP_200_OK)


class ApproveUserView(APIView):
    """
    Approve or Reject a pending user registration.
    - HOD: Approved by Admin.
    - Faculty: Approved by HOD.
    - Support Staff / other non-teaching roles: Approved by Admin or HOD.
    - Student: Approved/Rejected by Admin or Department HOD.
    """
    permission_classes = [IsAuthenticated, IsNotStudent]

    def post(self, request):
        target_user_id = request.data.get('user_id')
        action = request.data.get('action') # 'approve' or 'reject'
        
        if not target_user_id or action not in ('approve', 'reject'):
            return Response({"error": "user_id and action ('approve'/'reject') are required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            target_user = User.objects.get(id=target_user_id)
        except User.DoesNotExist:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        target_group = get_user_group(target_user)
        target_profile = get_user_profile_by_user(target_user)

        if not target_group and target_profile:
            if hasattr(target_user, 'teaching_staff_profile'):
                target_group = 'Faculty'
            elif hasattr(target_user, 'department_head_profile'):
                target_group = 'Department Head'
            elif hasattr(target_user, 'non_teaching_staff_profile'):
                target_group = getattr(target_user.non_teaching_staff_profile, 'staff_role', 'Support Staff') or 'Support Staff'
            elif hasattr(target_user, 'student_profile'):
                target_group = 'student'
            elif hasattr(target_user, 'management_profile'):
                target_group = 'Management'
            elif hasattr(target_user, 'administrator_profile'):
                target_group = 'Administrator'

        is_student_target = target_group == 'student'
        if not target_profile:
            return Response({"error": "User profile not found."}, status=status.HTTP_400_BAD_REQUEST)
        if target_profile.status != 'pending':
            return Response({"error": "User is not in a pending state."}, status=status.HTTP_400_BAD_REQUEST)

        # Requester info
        requester = request.user
        req_group = get_user_group(requester)
        is_admin = is_saas_admin(requester) or req_group in ('Management', 'Administrator')
        is_hod = req_group == 'Department Head'
        
        hod_dept = None
        if is_hod:
            hod_profile = getattr(requester, 'department_head_profile', None)
            if hod_profile:
                hod_dept = hod_profile.department

        # Hierarchy Enforcement
        authorized = False
        
        if target_group == 'Department Head':
            # HOD needs from Admin
            if is_admin:
                authorized = True
        
        elif target_group == 'Faculty':
            # Faculty from HOD
            if is_hod and target_profile.department == hod_dept:
                authorized = True
            elif is_admin: # Admins can always override
                authorized = True
        
        elif target_group in NON_TEACHING_STAFF_ROLES or target_group == 'Support Staff':
            # Support Staff and every functional non-teaching role
            # (Librarian, Hostel Warden, ...) from Admin or HOD
            if is_admin:
                authorized = True
            elif is_hod and target_profile.department == hod_dept:
                authorized = True
        
        elif is_student_target:
            # Students can be approved/rejected by Admins or their HOD
            if is_admin:
                authorized = True
            elif is_hod and getattr(target_profile, 'department', None) == hod_dept:
                authorized = True

        # Supervisor cannot approve/reject Management accounts
        if authorized and target_group == 'Management' and get_user_group(requester) == 'Supervisor':
            return Response(
                {"error": "Supervisors cannot approve or reject Management accounts."},
                status=status.HTTP_403_FORBIDDEN
            )

        if not authorized:
            return Response(
                {"error": f"You do not have permission to {action} this '{target_group}' user."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Perform Action
        if action == 'approve':
            target_profile.status = 'active'
            target_user.is_active = True
            if target_group:
                from django.contrib.auth.models import Group
                group_obj, _ = Group.objects.get_or_create(name=target_group)
                target_user.groups.add(group_obj)
            msg = f"User {target_user.username} has been approved."
        else:  # reject
            target_profile.status = 'rejected'
            target_user.is_active = False
            msg = f"User {target_user.username} has been rejected."
        
        target_user.save()
        target_profile.save()
        return Response({"message": msg, "status": target_profile.status}, status=status.HTTP_200_OK)


class CollegeEmployeesListView(APIView):
    """
    List all non-student, non-superuser users in the current tenant schema.
    Only accessible by non-student roles.
    """
    permission_classes = [IsAuthenticated, IsNotStudent]

    def get(self, request):
        from django.contrib.auth.models import User
        # Exclude students and superusers
        # prefetch_related avoids one extra query per employee (N+1)
        employees = User.objects.exclude(groups__name='student').exclude(is_superuser=True).prefetch_related('groups', 'teaching_staff_profile')
        data = []
        for e in employees:
            employee_groups = e.groups.all()
            group_name = employee_groups[0].name if employee_groups else "No Role"
            teaching_staff_profile_id = None
            if hasattr(e, 'teaching_staff_profile') and e.teaching_staff_profile:
                teaching_staff_profile_id = e.teaching_staff_profile.id
            data.append({
                "id": e.id,
                "teaching_staff_profile_id": teaching_staff_profile_id,
                "username": e.username,
                "email": e.email,
                "first_name": e.first_name,
                "last_name": e.last_name,
                "role": group_name
            })
        return Response(data, status=status.HTTP_200_OK)


class UserPermissionsDetailView(APIView):
    """
    Retrieve or update direct permissions for a specific employee.
    Only accessible by College Admins.
    """
    permission_classes = [IsAuthenticated, IsCollegeAdmin]

    def get(self, request, user_id):
        from django.contrib.auth.models import User
        try:
            user = User.objects.exclude(groups__name='student').exclude(is_superuser=True).get(id=user_id)
        except User.DoesNotExist:
            return Response({"error": "Employee not found."}, status=status.HTTP_404_NOT_FOUND)

        # Get direct user permissions codenames
        direct_perms = list(user.user_permissions.values_list('codename', flat=True))
        return Response({"permissions": direct_perms}, status=status.HTTP_200_OK)

    def post(self, request, user_id):
        from django.contrib.auth.models import User, Permission
        try:
            user = User.objects.exclude(groups__name='student').exclude(is_superuser=True).get(id=user_id)
        except User.DoesNotExist:
            return Response({"error": "Employee not found."}, status=status.HTTP_404_NOT_FOUND)

        permissions_list = request.data.get('permissions', [])
        # Clear current direct permissions and assign new ones
        user.user_permissions.clear()
        for perm_codename in permissions_list:
            try:
                # Retrieve permission from database by codename
                perm = Permission.objects.get(codename=perm_codename)
                user.user_permissions.add(perm)
            except Permission.DoesNotExist:
                pass

        return Response({"message": "Permissions updated successfully."}, status=status.HTTP_200_OK)


class ActiveTenantSettingsView(APIView):
    """
    GET  /api/tenant/settings/       — Get active tenant details (College Admin / Management)
    PATCH /api/tenant/settings/      — Update active tenant details (logo, name, email, SMTP, ERP, etc.)

    Restricted to College Admins: this payload includes SMTP and ERP credentials
    (email_smtp_password, erp_auth_token), which must not be exposed to Faculty/Students.
    """
    permission_classes = [IsAuthenticated, IsCollegeAdmin, IsNotDemoTenant]

    def get(self, request):
        from django.db import connection
        tenant = getattr(connection, 'tenant', None)
        if not tenant or not getattr(tenant, 'pk', None) or tenant.schema_name == 'public':
            return Response({"error": "No tenant context found."}, status=status.HTTP_400_BAD_REQUEST)

        from tenants.serializers import TenantListSerializer
        serializer = TenantListSerializer(tenant)
        return Response(serializer.data)

    def patch(self, request):
        from django.db import connection
        tenant = getattr(connection, 'tenant', None)
        if not tenant or not getattr(tenant, 'pk', None) or tenant.schema_name == 'public':
            return Response({"error": "No tenant context found."}, status=status.HTTP_400_BAD_REQUEST)

        from tenants.serializers import TenantUpdateSerializer
        serializer = TenantUpdateSerializer(tenant, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserDataErasureView(APIView):
    """
    Scrubs all user PII data, deletes biometric face templates, and deactivates the user account
    in compliance with Section 12 (Right to Erasure) of the DPDP Act, 2023.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        group = get_user_group(user)
        profile = get_user_profile_by_user(user)

        if not profile:
            return Response({"error": "Profile not found."}, status=status.HTTP_404_NOT_FOUND)

        # 1. Delete biometric face templates (if student)
        if group == 'student':
            from ..models.face_embedding import FaceEmbedding
            embeddings = FaceEmbedding.objects.filter(student=profile)
            for emb in embeddings:
                if emb.image:
                    try:
                        emb.image.delete(save=False)
                    except Exception:
                        pass
                emb.delete()
            
            # Nullify student PII
            profile.aadhaar_number = None
            profile.middle_name = None
            profile.contact_number = None
            profile.alternate_phone_number = None
            profile.current_address_line1 = None
            profile.current_address_line2 = None
            profile.permanent_address_line1 = None
            profile.permanent_address_line2 = None
            profile.parent_guardian_name = None
            profile.parent_guardian_email = None
            profile.medical_conditions_allergies = None
            profile.status = 'deleted'
            profile.save()

        elif group == 'Faculty':
            profile.aadhaar_number = None
            profile.pan_number = None
            profile.bank_account_number = None
            profile.contact_number = None
            profile.alternate_phone_number = None
            profile.current_address_line1 = None
            profile.current_address_line2 = None
            profile.permanent_address_line1 = None
            profile.permanent_address_line2 = None
            profile.status = 'deleted'
            profile.save()

        elif group in ('Management', 'Administrator', 'Principal', 'Department Head', *NON_TEACHING_STAFF_ROLES):
            profile.aadhaar_number = None
            profile.pan_number = None
            profile.bank_account_number = None
            profile.contact_number = None
            profile.current_address_line1 = None
            profile.permanent_address_line1 = None
            profile.status = 'deleted'
            profile.save()

        # 2. Deactivate Django auth user
        user.email = f"deleted_{user.id}@campusflow.invalid"
        user.first_name = "Deleted"
        user.last_name = "User"
        user.is_active = False
        user.save()

        # Record in AuditLog
        from ..models.audit import AuditLog
        AuditLog.objects.create(
            user=None,
            action='DELETE',
            model_name='User',
            object_id=str(user.id),
            object_repr=f"User requested data erasure (DPDP Compliance)",
            changes={"is_active": {"old": True, "new": False}, "status": {"old": "active", "new": "deleted"}},
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
            endpoint=request.path[:500]
        )

        return Response({"message": "Your personal data has been successfully erased, and your account has been deactivated in compliance with DPDP Act, 2023."}, status=status.HTTP_200_OK)


class UserWithdrawConsentView(APIView):
    """
    Allows a user to withdraw consent under Section 6 of the DPDP Act.
    This locks the account and sets status to pending until consent is re-granted.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        profile = get_user_profile_by_user(user)

        if not profile:
            return Response({"error": "Profile not found."}, status=status.HTTP_404_NOT_FOUND)

        profile.consent_given = False
        profile.consent_timestamp = None
        profile.status = 'pending'
        profile.save()

        from ..models.audit import AuditLog
        AuditLog.objects.create(
            user=user,
            action='UPDATE',
            model_name=profile.__class__.__name__,
            object_id=str(profile.pk),
            object_repr=f"User withdrew privacy consent",
            changes={"consent_given": {"old": True, "new": False}, "status": {"old": "active", "new": "pending"}},
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
            endpoint=request.path[:500]
        )

        return Response({"message": "Consent successfully withdrawn. Your account has been locked."}, status=status.HTTP_200_OK)


class UserGrantConsentView(APIView):
    """
    Allows a user to grant data privacy consent under the DPDP Act.
    If the account was locked (pending status) due to consent withdrawal,
    this re-activates it.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        profile = get_user_profile_by_user(user)

        if not profile:
            return Response({"error": "Profile not found."}, status=status.HTTP_404_NOT_FOUND)

        if not getattr(profile, 'consent_given', False):
            profile.consent_given = True
            from django.utils import timezone
            profile.consent_timestamp = timezone.now()
            profile.consent_version = 'v1.0'
            
            # Re-activate user status if pending
            if getattr(profile, 'status', None) == 'pending':
                profile.status = 'active'
                
            profile.save()

            from ..models.audit import AuditLog
            AuditLog.objects.create(
                user=user,
                action='UPDATE',
                model_name=profile.__class__.__name__,
                object_id=str(profile.pk),
                object_repr="User granted privacy consent",
                changes={"consent_given": {"old": False, "new": True}, "status": {"old": "pending", "new": "active"}},
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
                endpoint=request.path[:500]
            )
            return Response({"message": "Consent successfully registered and account activated."}, status=status.HTTP_200_OK)
        
        return Response({"message": "Consent already given."}, status=status.HTTP_200_OK)


class RolesListView(APIView):
    """
    Returns a flat list of all available roles in the system.
    Accessible by any authenticated user.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        roles = [
            "Faculty",
            "Department Head",
            "Principal",
            *NON_TEACHING_STAFF_ROLES,
            "Supervisor",
            "Management",
            "Administrator",
            "student",
        ]
        return Response({"roles": roles}, status=status.HTTP_200_OK)


class CasteCategoryViewSet(viewsets.ModelViewSet):
    """
    CRUD for Caste Categories (used in student registration dropdowns).
    - GET: any authenticated user (filter ?active_only=true).
    - POST/PUT/PATCH/DELETE: College Admin / SaaS Admin only.
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from ..serializers import CasteCategorySerializer
        return CasteCategorySerializer

    def get_queryset(self):
        from ..models.profile import CasteCategory
        qs = CasteCategory.objects.all()
        active_only = self.request.query_params.get("active_only")
        if active_only and active_only.lower() in ("true", "1"):
            qs = qs.filter(is_active=True)
        return qs

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy"):
            return [IsAuthenticated(), IsSaaSOrCollegeAdmin()]
        return [IsAuthenticated()]


class AdmissionTypeViewSet(viewsets.ModelViewSet):
    """
    CRUD for Admission Types (used in student registration dropdowns).
    - GET: any authenticated user (filter ?active_only=true).
    - POST/PUT/PATCH/DELETE: College Admin / SaaS Admin only.
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from ..serializers import AdmissionTypeSerializer
        return AdmissionTypeSerializer

    def get_queryset(self):
        from ..models.profile import AdmissionType
        qs = AdmissionType.objects.all()
        active_only = self.request.query_params.get("active_only")
        if active_only and active_only.lower() in ("true", "1"):
            qs = qs.filter(is_active=True)
        return qs

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy"):
            return [IsAuthenticated(), IsSaaSOrCollegeAdmin()]
        return [IsAuthenticated()]
