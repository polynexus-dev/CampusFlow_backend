from django.db import models
from .profile import StudentProfile


class RecruitmentDrive(models.Model):
    STATUS_CHOICES = [
        ('Upcoming', 'Upcoming'),
        ('Active', 'Active'),
        ('Completed', 'Completed'),
    ]

    company_name = models.CharField(max_length=200)
    job_title = models.CharField(max_length=150)
    job_description = models.TextField(blank=True, null=True)
    eligibility_criteria = models.TextField(blank=True, null=True)
    package_lpa = models.DecimalField(max_digits=5, decimal_places=2, help_text="CTC package in Lakhs Per Annum")
    drive_date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Active')
    department = models.ForeignKey(
        "campusflow_app.Department",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recruitment_drives",
    )
    program = models.ForeignKey(
        "campusflow_app.Program",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recruitment_drives",
    )
    batch = models.ForeignKey(
        "campusflow_app.Batch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recruitment_drives",
    )
    semester_number = models.PositiveSmallIntegerField(null=True, blank=True)
    departments = models.ManyToManyField(
        "campusflow_app.Department",
        blank=True,
        related_name="multi_recruitment_drives",
    )
    programs = models.ManyToManyField(
        "campusflow_app.Program",
        blank=True,
        related_name="multi_recruitment_drives",
    )
    batches = models.ManyToManyField(
        "campusflow_app.Batch",
        blank=True,
        related_name="multi_recruitment_drives",
    )
    semester_numbers = models.JSONField(
        default=list,
        blank=True,
        help_text="Optional list of semester numbers, e.g. [7, 8]. Empty means all semesters.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.company_name} - {self.job_title}"


class PlacementApplication(models.Model):
    STATUS_CHOICES = [
        ('Applied', 'Applied'),
        ('Shortlisted', 'Shortlisted'),
        ('Interviewing', 'Interviewing'),
        ('Selected', 'Selected'),
        ('Rejected', 'Rejected'),
    ]

    drive = models.ForeignKey(RecruitmentDrive, on_delete=models.CASCADE, related_name='applications')
    student = models.ForeignKey(StudentProfile, on_delete=models.CASCADE, related_name='placement_applications')
    applied_date = models.DateField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Applied')
    offered_ctc_lpa = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True,
        help_text="Actual CTC (Lakhs Per Annum) offered to this student once Selected — distinct from "
                   "RecruitmentDrive.package_lpa, which is only the advertised package. Feeds the NIRF "
                   "GO median-salary metric, which needs per-student outcomes, not the drive's headline figure.",
    )
    remarks = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('drive', 'student')

    def __str__(self):
        return f"{self.student.student_id} for {self.drive.company_name} ({self.status})"
