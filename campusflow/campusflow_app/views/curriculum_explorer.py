"""Re-export syllabus & NBA curriculum views from the dedicated `syllabus` app."""

from syllabus.views import (  # noqa: F401
    CURRICULUM_PERMS,
    CurriculumCOPOMappingViewSet,
    CurriculumCourseOutcomeViewSet,
    CurriculumCoursePOSummaryView,
    CurriculumCourseViewSet,
    CurriculumExcelImportView,
    CurriculumProgramOutcomeViewSet,
    CurriculumProgramViewSet,
    CurriculumUnitViewSet,
    IsCurriculumEditorOrReadOnly,
)
