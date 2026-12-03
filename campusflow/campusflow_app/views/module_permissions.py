from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, BasePermission
from django.db import connection, transaction
from tenants.models import Tenant
from campusflow_app.demo_guard import IsNotDemoTenant
from campusflow_app.models import TenantModulePermission
from campusflow_app.permissions import IsSaaSAdmin, IsCollegeAdmin, get_user_group, get_user_role_name
from campusflow_app.services.rbac import ACTIONS, module_actions_for

# Default modules hierarchy list for validation
ALL_ERP_MODULES = [
    "management", "administrator", "principal", "department", "room", "staff",
    "student", "attendance", "schedule", "leave", "payroll",
    "exams", "analytics", "announcements", "audit-logs", "assignments",
    "fees", "bus-tracking", "hostel", "tpo", "library", "inventory", "valuation", "ai-valuation",
    "at-risk-prediction", "admissions", "timetable-generation", "syllabus-tracker",
    "compliance-center", "ledger", "audit-portal", "scholarship", "clearance",
    # Deliberately absent from PREMIUM_MODULES below: the academic calendar and
    # curriculum are foundational — exams and schedules are stamped with a term,
    # and credits drive SGPA and graduation checks — so they must work without a
    # per-tenant subscription change.
    "academics", "curriculum", "transcript",
    # Gap-closure Phase 1 (Docs/college_gap_closure_plan.md): core, not
    # premium. Certificates are daily office work, and LMS + rubrics are
    # table stakes that are bundled into the per-student price.
    "certificates", "lms", "rubrics",
    # Controls & Settings
    "module-permissions", "permission-billing", "subscription-billing", "settings",
]

# Single shared definition — this used to be defined three times inline
# (list/get, post, MyAllowedModulesView.get), which is exactly the kind of
# thing that drifts out of sync when one call site gets a new module and the
# others don't. "audit-portal" deliberately lives here too, even though only
# the `CA` group can ever hold it (see RESTRICTED_ROLES below) — being
# premium-gated and being role-restricted are independent checks.
PREMIUM_MODULES = {
    "attendance", "leave", "payroll", "exams", "assignments",
    "fees", "bus-tracking", "hostel", "tpo", "library", "inventory", "valuation", "ai-valuation", "announcements",
    "at-risk-prediction", "admissions", "timetable-generation", "syllabus-tracker",
    "compliance-center", "ledger", "audit-portal", "scholarship", "clearance",
}

# What the SaaS Admin's "Manage Subscribed Modules" screen shows, in display
# order. Only PREMIUM_MODULES are gated by Tenant.subscribed_modules; every other
# module is core and always on, so a checkbox for one would do nothing. The
# frontend builds its checkboxes from ModuleCatalogView instead of its own
# copy, so adding a premium module here is all it takes to make it toggleable.
PREMIUM_MODULE_LABELS = {
    "attendance": "Attendance Tracker",
    "leave": "Leave Management",
    "payroll": "Payroll & Salaries",
    "exams": "Examinations Control",
    "assignments": "Assignments Upload",
    "announcements": "Announcements & Broadcasts",
    "fees": "Fee Collection",
    "scholarship": "Scholarships",
    "clearance": "Clearance (No-Dues)",
    "ledger": "Accounts Ledger",
    "admissions": "Admissions",
    "bus-tracking": "Real-Time Bus Tracking",
    "hostel": "Hostel Allocations",
    "tpo": "Training & Placements",
    "library": "Library Management",
    "inventory": "Inventory & Store",
    "valuation": "Digital Valuation Cockpit",
    "ai-valuation": "AI Valuation",
    "at-risk-prediction": "At-Risk Prediction",
    "timetable-generation": "Timetable Generation",
    "syllabus-tracker": "Syllabus Tracker",
    "compliance-center": "Compliance Center (NAAC/NBA/AICTE)",
    "audit-portal": "CA Audit Portal",
}
assert set(PREMIUM_MODULE_LABELS) == PREMIUM_MODULES, "label every premium module"

MODULE_CATEGORIES_TREE = [
    {
        "id": "user_directories",
        "name": "User Directories",
        "icon": "Users",
        "modules": [
            {"code": "management", "name": "Management", "description": "College management accounts and governance."},
            {"code": "administrator", "name": "Administrator", "description": "College administrator accounts and system access."},
            {"code": "principal", "name": "Principal", "description": "Principal directory and institutional oversight."},
            {"code": "staff", "name": "Staff", "description": "Teaching and non-teaching staff directory."},
            {"code": "student", "name": "Student", "description": "Student directory, profiles, and enrollment records."},
        ],
    },
    {
        "id": "academic_settings",
        "name": "Academic Settings",
        "icon": "Layers",
        "modules": [
            {"code": "academics", "name": "Academic Year", "description": "Academic years, terms, programs, batches, and sections."},
            {"code": "curriculum", "name": "Curriculum", "description": "Regulations, courses, and curriculum structure."},
            {"code": "department", "name": "Department", "description": "Academic departments and HOD assignments."},
            {"code": "room", "name": "Room", "description": "Classrooms, labs, and campus room directory."},
            {"code": "exams", "name": "Examinations", "description": "Exam schedules, paper setting, hall allocation, and results."},
            {"code": "syllabus-tracker", "name": "Syllabus", "description": "Course-wise syllabus topic tracking and pace monitoring."},
            {"code": "assignments", "name": "Assignments", "description": "Coursework assignments, file attachments, and submissions."},
            {"code": "lms", "name": "Learning Content", "description": "Course modules and digital learning resources."},
            {"code": "rubrics", "name": "Rubrics", "description": "Assessment rubrics and structured grading criteria."},
        ],
    },
    {
        "id": "daily_operations",
        "name": "Daily Operations",
        "icon": "Clock",
        "modules": [
            {"code": "attendance", "name": "Attendance", "description": "Daily classroom attendance, biometric face scans, and geofencing."},
            {"code": "schedule", "name": "Schedule", "description": "Class timetables, daily periods, and substitutions."},
            {"code": "timetable-generation", "name": "Timetable Generation", "description": "Automated conflict-free timetable generation and draft review."},
            {"code": "leave", "name": "Leave Management", "description": "Staff and student leave applications and approvals."},
            {"code": "payroll", "name": "Payroll & Salaries", "description": "Staff salary structures, monthly payroll runs, and payslips."},
        ],
    },
    {
        "id": "campus_erp",
        "name": "Campus ERP",
        "icon": "Building2",
        "modules": [
            {"code": "fees", "name": "Fees & Collections", "description": "Fee categories, structures, invoices, discounts, and receipts."},
            {"code": "scholarship", "name": "Scholarships", "description": "State and central scholarship schemes and disbursement tracking."},
            {"code": "clearance", "name": "Clearance (No-Dues)", "description": "Multi-desk periodic and final-exit No-Dues clearance workflows."},
            {"code": "certificates", "name": "Certificates", "description": "Bonafide, transfer, and character certificate generation."},
            {"code": "bus-tracking", "name": "Real-Time Bus Tracking", "description": "College buses, routes, stops, trips, and live GPS tracking."},
            {"code": "hostel", "name": "Hostel Allocations", "description": "Hostel buildings, rooms, bed allocations, and mess."},
            {"code": "ledger", "name": "Financial Ledger", "description": "Financial years, chart of accounts, vouchers, and general ledger."},
            {"code": "tpo", "name": "Placements", "description": "Recruitment drives, company visits, and student applications."},
            {"code": "admissions", "name": "Admissions", "description": "Admission leads, enquiries, and student onboarding."},
            {"code": "library", "name": "Library Management", "description": "Book catalog, copies, barcode issues, returns, and fines."},
            {"code": "inventory", "name": "Inventory & Store", "description": "Campus assets, lab equipment, stock levels, and store requests."},
            {"code": "valuation", "name": "Digital Valuation", "description": "On-screen digital answer-script evaluation and marksheets."},
            {"code": "ai-valuation", "name": "AI Valuation", "description": "AI-assisted grading suggestions for descriptive answers."},
            {"code": "at-risk-prediction", "name": "AI-Risk Students", "description": "Early warning analytics for students at academic or attendance risk."},
            {"code": "transcript", "name": "Student Transcripts", "description": "SGPA/CGPA computation and official transcripts."},
        ],
    },
    {
        "id": "compliance_accreditation",
        "name": "Compliance & Accreditation",
        "icon": "ShieldCheck",
        "modules": [
            {"code": "compliance-center", "name": "Compliance Center", "description": "NAAC, NBA SAR, NIRF, and AICTE compliance evidence and exports."},
            {"code": "audit-portal", "name": "CA Engagement", "description": "Read-only Chartered Accountant portal for vouchers and audit exports."},
        ],
    },
    {
        "id": "controls_settings",
        "name": "Controls & Settings",
        "icon": "Settings",
        "modules": [
            {"code": "announcements", "name": "Announcements", "description": "College notices and broadcasts via WhatsApp, SMS, and Email."},
            {"code": "analytics", "name": "Analytics", "description": "Institutional KPIs, attendance trends, and department performance."},
            {"code": "audit-logs", "name": "Audit Logs", "description": "System-wide activity and security audit trail."},
            {"code": "module-permissions", "name": "Module Permissions", "description": "Role-based module access assignment."},
            {"code": "permission-billing", "name": "Permission & Billing", "description": "Module permission and billing controls."},
            {"code": "subscription-billing", "name": "Subscription Billing", "description": "Tenant subscription plans, invoices, and billing cycle."},
            {"code": "settings", "name": "Settings", "description": "College profile, academic rules, and general settings."},
        ],
    },
]


def build_module_access_payload(tenant=None):
    """Build categorized module permissions payload (categories + categories_tree) for a tenant."""
    active_set = set(tenant.subscribed_modules or []) if tenant is not None else set()
    categories = {}
    categories_tree = []
    total_active = 0
    total_count = 0

    for cat in MODULE_CATEGORIES_TREE:
        cat_active_codes = []
        cat_modules = []
        for mod in cat["modules"]:
            is_active = mod["code"] in active_set
            total_count += 1
            if is_active:
                total_active += 1
                cat_active_codes.append(mod["code"])
            cat_modules.append({
                "code": mod["code"],
                "name": mod["name"],
                "description": mod["description"],
                "is_premium": mod["code"] in PREMIUM_MODULES,
                "is_active": is_active,
            })

        if cat_active_codes:
            categories[cat["name"]] = cat_active_codes

        categories_tree.append({
            "id": cat["id"],
            "name": cat["name"],
            "icon": cat["icon"],
            "total_active": len(cat_active_codes),
            "total_modules": len(cat_modules),
            "modules": cat_modules,
        })

    payload = {
        "active_count": total_active,
        "total_count": total_count,
        "categories": categories,
        "categories_tree": categories_tree,
    }
    if tenant is not None:
        payload.update({
            "school_id": tenant.id,
            "school_name": tenant.name,
            "schema_name": tenant.schema_name,
            "is_head_office": False,
        })
    return payload

# Modules that only their one designated role may ever be granted, regardless
# of what a College Admin submits via RoleModulePermissionView. `audit-portal`
# is the CA's entire module namespace (see Docs/compliance_and_audit_portal_plan.md
# §1.1) — the CA is simply never granted fees/payroll/inventory, so nothing
# needs a partial-write check; the flip side is that no *other* role should
# ever be handed audit-portal either, even by an Admin's mistake.
RESTRICTED_ROLE_MODULES = {
    "audit-portal": "CA",
}

ROLE_DEFAULT_MODULES = {
    "SaaS Admin": [
        "dashboard", "settings", "profile", "tenants", "colleges", "subscriptions", "module-permissions"
    ],
    "Management": ALL_ERP_MODULES,
    "Administrator": ALL_ERP_MODULES,
    "Department Head": [
        "dashboard", "department", "room", "staff", "student", "attendance",
        "schedule", "settings", "leave", "exams", "analytics", "announcements",
        "assignments", "tpo", "library", "valuation", "ai-valuation", "at-risk-prediction", "admissions",
        "timetable-generation", "syllabus-tracker", "clearance",
        "academics", "curriculum", "transcript", "certificates", "lms", "rubrics"
    ],
    # Deliberately small: a College Admin widens it per college from Module
    # Assignment (the 'Principal' group shows up there automatically). Kept to
    # modules whose APIs already accept Principal via is_faculty_or_above /
    # is_hm_or_above, so nothing in the sidebar leads to a 403.
    "Principal": [
        "dashboard", "settings", "schedule", "leave", "announcements", "exams", "analytics",
        "certificates", "lms", "rubrics"
    ],
    # "staff"/"student": faculty add Support Staff and students to their own
    # department (see views/users.py DEPARTMENT_CREATABLE_ROLES).
    "Faculty": [
        "dashboard", "staff", "student", "attendance", "schedule", "settings", "leave", "exams",
        "announcements", "analytics", "assignments", "valuation", "ai-valuation",
        "at-risk-prediction", "transcript", "syllabus-tracker", "clearance", "lms", "rubrics"
    ],
    # Plain Support Staff (lab assistants, clerks, drivers): their own leave,
    # announcements, labs/rooms and lab equipment. Library/Hostel belong to the
    # dedicated Librarian / Hostel Warden roles below, not every support account.
    "Support Staff": [
        "dashboard", "room", "settings", "leave", "announcements", "inventory"
    ],
    # Functional non-teaching roles below: each gets only its own operational
    # module (plus the same baseline as Support Staff) rather than the whole
    # Support Staff bucket, so granting one clerk's job doesn't also hand the
    # same access to every other non-teaching employee. See
    # permissions.NON_TEACHING_STAFF_ROLES.
    "Librarian": ["dashboard", "settings", "leave", "announcements", "library", "clearance"],
    "Hostel Warden": ["dashboard", "settings", "leave", "announcements", "hostel", "clearance"],
    "Store Manager": ["dashboard", "settings", "leave", "announcements", "inventory"],
    "Placement Officer": ["dashboard", "settings", "leave", "announcements", "tpo"],
    "Fee Counter": ["dashboard", "settings", "leave", "announcements", "fees", "clearance"],
    "Transport Coordinator": ["dashboard", "settings", "leave", "announcements", "bus-tracking"],
    "Payroll Officer": ["dashboard", "settings", "leave", "announcements", "payroll"],
    "Admissions Officer": ["dashboard", "settings", "leave", "announcements", "admissions"],
    "Scholarship Officer": ["dashboard", "settings", "leave", "announcements", "scholarship"],
    # Sees every fee invoice/payment and the payroll register (read-only — the
    # APIs enforce it); books it all in the ledger. See views/fees.py, payroll.py.
    # New team roles: canteen workers, bus drivers and conductors.
    "Canteen Staff": ["dashboard", "settings", "leave", "announcements"],
    "Driver": ["dashboard", "settings", "leave", "announcements", "bus-tracking"],
    "Conductor": ["dashboard", "settings", "leave", "announcements", "bus-tracking"],
    "Accounts Officer": ["dashboard", "settings", "leave", "announcements", "ledger", "fees", "payroll", "clearance"],
    "student": [
        "dashboard", "attendance", "schedule", "settings", "exams", "announcements",
        "assignments", "fees", "bus-tracking", "hostel", "tpo", "library", "transcript", "clearance",
        "certificates", "lms", "rubrics", "scholarship"
    ],
    # CA is deliberately never given anything beyond its own read-only report
    # namespace — no fees/payroll/inventory, so there's nothing to accidentally
    # expose. Web-only by convention (same boundary as Management/Administrator
    # in Docs/mobile_app_scope.md); there is no mobile-auth gate to also update
    # yet, so this is the one place that boundary currently lives.
    "CA": ["dashboard", "settings", "audit-portal"],
}



class TenantSubscriptionView(APIView):
    """
    SaaS Admin level: Manage modules subscribed by a Tenant.
    GET /api/tenant/subscriptions/<int:tenant_id>/
    POST /api/tenant/subscriptions/<int:tenant_id>/
    """
    permission_classes = [IsAuthenticated, IsSaaSAdmin]

    def get(self, request, tenant_id):
        try:
            tenant = Tenant.objects.get(id=tenant_id)
        except Tenant.DoesNotExist:
            return Response({"error": "Tenant not found."}, status=status.HTTP_404_NOT_FOUND)

        return Response({
            "tenant_id": tenant.id,
            "tenant_name": tenant.name,
            "subscribed_modules": tenant.subscribed_modules or [],
            **build_module_access_payload(tenant),
        })

    def post(self, request, tenant_id):
        try:
            tenant = Tenant.objects.get(id=tenant_id)
        except Tenant.DoesNotExist:
            return Response({"error": "Tenant not found."}, status=status.HTTP_404_NOT_FOUND)

        modules = request.data.get("subscribed_modules", [])
        if not isinstance(modules, list):
            return Response({"error": "subscribed_modules must be a list."}, status=status.HTTP_400_BAD_REQUEST)

        # Validate modules
        invalid_modules = [m for m in modules if m not in ALL_ERP_MODULES]
        if invalid_modules:
            return Response(
                {"error": f"Invalid modules: {', '.join(invalid_modules)}. Valid modules: {', '.join(ALL_ERP_MODULES)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        tenant.subscribed_modules = modules
        tenant.save()

        return Response({
            "message": "Tenant subscriptions updated successfully.",
            "subscribed_modules": tenant.subscribed_modules
        })


class ModuleCatalogView(APIView):
    """
    SaaS Admin: the modules a tenant's subscription can switch on or off.
    GET /api/saas/module-catalog/
    """
    permission_classes = [IsAuthenticated, IsSaaSAdmin]

    def get(self, request):
        catalog = build_module_access_payload()
        return Response({
            "modules": [{"key": key, "label": label} for key, label in PREMIUM_MODULE_LABELS.items()],
            "restricted_role_modules": RESTRICTED_ROLE_MODULES,
            "total_count": catalog["total_count"],
            "categories_tree": catalog["categories_tree"],
        })


class CanManageModulePermissions(BasePermission):
    """
    Permission class allowing access to primary College Admins (Management, Administrator),
    OR any user role that has been explicitly allocated the 'module-assignment' permission.
    """
    def has_permission(self, request, view):
        user = request.user
        if not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        group_name = get_user_group(user)
        if not group_name:
            return False
        if group_name in ('Management', 'Administrator'):
            return True
        try:
            perm = TenantModulePermission.objects.get(group_name=group_name)
            return "module-assignment" in (perm.allowed_modules or [])
        except TenantModulePermission.DoesNotExist:
            return False


class RoleModulePermissionView(APIView):
    """
    College Admin level: Manage active modules for each user role.
    GET /api/tenant/module-permissions/
    POST /api/tenant/module-permissions/
    """
    permission_classes = [IsAuthenticated, CanManageModulePermissions, IsNotDemoTenant]

    def get(self, request):
        # Subscribed pool for current tenant
        tenant = connection.tenant
        subscribed = getattr(tenant, 'subscribed_modules', None) or []

        from django.contrib.auth.models import Group
        roles = [g.name for g in Group.objects.all().order_by('name')]
        data = []

        subscribed_lower_map = {m.lower().replace(" ", "-"): m for m in subscribed}

        for role in roles:
            # Read-only lookup — this is a GET, it must not silently create a
            # permanent empty-list row for every role on first page view (that
            # row would then read back as "explicitly zero modules" instead of
            # "unconfigured", since `not allowed` below can't tell a real saved
            # empty list apart from a role nobody has touched yet). Matches the
            # read-only .get()/except pattern get_effective_allowed_modules
            # already uses for the exact same lookup.
            perm = TenantModulePermission.objects.filter(group_name=role).first()
            allowed = perm.allowed_modules if perm else None
            if not allowed:
                allowed = ROLE_DEFAULT_MODULES.get(role) or []
                
            # Filter allowed: 
            # 1. Keep core modules (non-premium)
            # 2. Keep premium modules ONLY if they are subscribed
            filtered_allowed = []
            for m in allowed:
                m_norm = m.lower().replace(" ", "-")
                if m_norm not in PREMIUM_MODULES:
                    filtered_allowed.append(m)
                elif m_norm in subscribed_lower_map:
                    filtered_allowed.append(subscribed_lower_map[m_norm])
                    
            data.append({
                "group_name": role,
                "allowed_modules": filtered_allowed
            })

        return Response({
            "subscribed_modules": subscribed,
            "role_permissions": data,
            # So the admin UI can grey out / explain a checkbox instead of
            # letting an admin check a box that RoleModulePermissionView.post
            # will silently strip right back out on save (see
            # RESTRICTED_ROLE_MODULES above) — e.g. only CA may ever hold
            # "audit-portal", no matter what's submitted for another role.
            "restricted_role_modules": RESTRICTED_ROLE_MODULES,
        })

    def post(self, request):
        group_name = request.data.get("group_name")
        allowed_modules = request.data.get("allowed_modules", [])

        if not group_name:
            return Response({"error": "group_name is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(allowed_modules, list):
            return Response({"error": "allowed_modules must be a list."}, status=status.HTTP_400_BAD_REQUEST)

        # Lock organization admin roles from modification by delegated managers
        if group_name in ('Management', 'Administrator'):
            requesting_group = get_user_group(request.user)
            if not request.user.is_superuser and requesting_group not in ('Management', 'Administrator'):
                return Response(
                    {"error": "Permissions for organization admin roles (Management, Administrator) can only be modified by primary admins themselves."}, 
                    status=status.HTTP_403_FORBIDDEN
                )

        from django.contrib.auth.models import Group
        if not Group.objects.filter(name=group_name).exists():
            return Response({"error": f"Invalid group_name. Role '{group_name}' does not exist."}, status=status.HTTP_400_BAD_REQUEST)

        # Intersect with currently subscribed modules to prevent bypass (case-insensitive)
        tenant = connection.tenant
        subscribed = getattr(tenant, 'subscribed_modules', None) or []
        subscribed_lower_map = {m.lower().replace(" ", "-"): m for m in subscribed}

        # Get existing permission object
        perm, _ = TenantModulePermission.objects.get_or_create(group_name=group_name)
        existing_allowed = perm.allowed_modules
        if existing_allowed is None:
            existing_allowed = ROLE_DEFAULT_MODULES.get(group_name) or []
            
        # Retain any existing modules that are NOT part of the editable premium modules (e.g. core modules)
        new_allowed = []
        for m in existing_allowed:
            m_norm = m.lower().replace(" ", "-")
            if m_norm not in PREMIUM_MODULES:
                new_allowed.append(m)
                
        # Add the validated premium modules sent from frontend — except a
        # RESTRICTED_ROLE_MODULES entry, which only its one designated role
        # (e.g. `audit-portal` -> only `CA`) may ever hold, no matter what's
        # submitted here.
        for m in allowed_modules:
            m_norm = m.lower().replace(" ", "-")
            restricted_to = RESTRICTED_ROLE_MODULES.get(m_norm)
            if restricted_to and group_name != restricted_to:
                continue
            if m_norm in subscribed_lower_map:
                new_allowed.append(subscribed_lower_map[m_norm])

        perm.allowed_modules = list(set(new_allowed))
        # This screen switches whole modules on and off, so a toggle overrides
        # whatever actions the role had in that module: off is none, and on from
        # off is everything. Absent modules already mean everything.
        granted = {m.lower().replace(" ", "-") for m in perm.allowed_modules}
        for module, actions in perm.module_actions.items():
            if module not in PREMIUM_MODULES:
                continue
            if module not in granted:
                perm.module_actions[module] = []
            elif "view" not in actions:
                perm.module_actions[module] = list(ACTIONS)
        perm.save()

        return Response({
            "message": f"Module permissions updated for role {group_name}.",
            "group_name": group_name,
            "allowed_modules": perm.allowed_modules
        })


def get_effective_allowed_modules(user):
    """
    Resolves the final, normalized (lowercase/dash-separated) set of module
    keys a user's role may access — combining TenantModulePermission (or
    ROLE_DEFAULT_MODULES when a tenant hasn't configured that role yet) with
    the tenant's subscribed_modules.

    This is the single source of truth for "what can this role touch":
    MyAllowedModulesView uses it to decide what to show in the sidebar, and
    RequiresModule (permissions.py) uses the exact same function to decide
    whether to actually allow an API call — so the two can never drift apart.
    Returns a set for cheap `in` checks from RequiresModule.
    """
    if user.is_superuser:
        return {
            "dashboard", "settings", "profile", "tenants", "colleges", "subscriptions", "module-permissions"
        }

    group_name = get_user_role_name(user)
    if not group_name:
        return {"dashboard", "settings", "profile"}

    modules = get_role_modules(group_name)
    # Clearance follows the flows, not only the role: anyone a flow routes
    # sign-offs to may open their inbox (the views still limit them to their
    # own items). Only while the college subscribes to clearance.
    if "clearance" not in modules and _tenant_subscribes("clearance"):
        from ..services.clearance import is_clearance_approver
        if is_clearance_approver(user):
            modules.add("clearance")
    return modules


def _tenant_subscribes(module_key):
    subscribed = getattr(connection.tenant, 'subscribed_modules', None) or []
    return module_key in {m.lower().replace(" ", "-") for m in subscribed}


def get_role_modules(group_name):
    """The module keys a role holds in this tenant — see get_effective_allowed_modules."""
    subscribed = getattr(connection.tenant, 'subscribed_modules', None) or []
    perm = TenantModulePermission.objects.filter(group_name=group_name).first()

    default_allowed = (
        ROLE_DEFAULT_MODULES.get(group_name)
        or (perm and ROLE_DEFAULT_MODULES.get(perm.based_on))
        or ["dashboard", "settings", "profile"]
    )
    allowed = (perm.allowed_modules if perm else None) or default_allowed

    subscribed_lower = {m.lower().replace(" ", "-") for m in subscribed}

    final_modules = set()

    # 1. Process database allowed list
    for m in allowed:
        m_norm = m.lower().replace(" ", "-")
        if m_norm not in PREMIUM_MODULES:
            final_modules.add(m_norm)
        elif m_norm in subscribed_lower:
            final_modules.add(m_norm)

    # 2. Always guarantee all default core modules for the role
    for m in default_allowed:
        m_norm = m.lower().replace(" ", "-")
        if m_norm not in PREMIUM_MODULES:
            final_modules.add(m_norm)

    # Always guarantee core basic views
    final_modules.update({"dashboard", "settings", "profile"})

    # A module in RESTRICTED_ROLE_MODULES (e.g. "audit-portal" -> "CA") may
    # only ever end up granted to its one designated role -- mirrors the
    # guard RoleModulePermissionView.post already applies when a College
    # Admin explicitly edits a role's modules. Without this here too,
    # subscribing the tenant to that module was enough to also hand it to
    # every role whose ROLE_DEFAULT_MODULES/ALL_ERP_MODULES happens to list
    # it (e.g. Administrator/Management via ALL_ERP_MODULES), even though
    # nothing ever explicitly granted it to them.
    for module, restricted_to in RESTRICTED_ROLE_MODULES.items():
        if group_name != restricted_to:
            final_modules.discard(module)

    # Taking a role's view action away takes the module away, core ones included.
    if perm:
        for module, actions in perm.module_actions.items():
            if "view" not in actions:
                final_modules.discard(module)

    return final_modules


class MyAllowedModulesView(APIView):
    """
    Returns the user's role, default role modules, tenant subscribed modules,
    and final effective allowed modules + actions for the authenticated user.
    GET /api/user/allowed-modules/
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        role = "SaaS Admin" if user.is_superuser else (get_user_group(user) or "None")

        # Subscribed modules of the college tenant
        tenant = getattr(connection, "tenant", None)
        subscribed_modules = getattr(tenant, "subscribed_modules", None) or []

        # Default modules for this role
        group_name = get_user_role_name(user) if not user.is_superuser else "SaaS Admin"
        perm = TenantModulePermission.objects.filter(group_name=group_name).first() if not user.is_superuser else None

        default_modules = (
            ROLE_DEFAULT_MODULES.get(role)
            or (perm and ROLE_DEFAULT_MODULES.get(perm.based_on))
            or ["dashboard", "settings", "profile"]
        )

        # Core free modules for this role (non-premium foundational modules)
        core_free_modules = [
            m for m in default_modules
            if m.lower().replace(" ", "-") not in PREMIUM_MODULES
        ]
        # Always guarantee core basics
        for basic in ["dashboard", "settings", "profile"]:
            if basic not in core_free_modules:
                core_free_modules.append(basic)

        allowed_modules = get_effective_allowed_modules(user)

        return Response({
            "role": role,
            "is_superuser": user.is_superuser,
            "core_free_modules": sorted(list(set(core_free_modules))),
            "subscribed_modules": sorted(list(set(subscribed_modules))),
            "allowed_modules": sorted(list(allowed_modules)),
            # The frontend (usePermissions) hides buttons from this; keep it.
            "module_actions": module_actions_for(user),
        }, status=status.HTTP_200_OK)


class CustomRolesView(APIView):
    """
    College Admin level: Manage custom role groups within a Tenant.
    GET /api/tenant/roles/  - List all roles
    POST /api/tenant/roles/ - Create a new custom role
    """
    permission_classes = [IsAuthenticated, CanManageModulePermissions, IsNotDemoTenant]

    def get(self, request):
        from django.contrib.auth.models import Group
        groups = Group.objects.all().order_by('name')
        return Response({
            "roles": [g.name for g in groups]
        })

    def post(self, request):
        from django.contrib.auth.models import Group
        role_name = request.data.get("role_name", "").strip()

        if not role_name:
            return Response({"error": "role_name is required."}, status=status.HTTP_400_BAD_REQUEST)

        if len(role_name) < 2 or len(role_name) > 50:
            return Response({"error": "Role name must be between 2 and 50 characters."}, status=status.HTTP_400_BAD_REQUEST)

        # Check duplicates case-insensitively
        if Group.objects.filter(name__iexact=role_name).exists():
            return Response({"error": f"Role '{role_name}' already exists."}, status=status.HTTP_400_BAD_REQUEST)

        # Create role Group
        group = Group.objects.create(name=role_name)

        # Initialize tenant permissions with core basics default list
        TenantModulePermission.objects.get_or_create(
            group_name=group.name,
            defaults={"allowed_modules": ["dashboard", "settings", "profile"]}
        )

        return Response({
            "message": f"Custom role '{group.name}' created successfully.",
            "role_name": group.name
        }, status=status.HTTP_201_CREATED)

