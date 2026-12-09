from django.urls import path

from .views import (
    CurriculumCOPOMappingViewSet,
    CurriculumCourseOutcomeViewSet,
    CurriculumCoursePOSummaryView,
    CurriculumCourseViewSet,
    CurriculumExcelImportView,
    CurriculumProgramOutcomeViewSet,
    CurriculumProgramViewSet,
    CurriculumUnitViewSet,
)

urlpatterns = [
    path("curriculum/import-excel/", CurriculumExcelImportView.as_view(), name="curriculum-import-excel"),
    path("curriculum/summary/", CurriculumProgramViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-summary"),
    path("curriculum/summary/<int:pk>/", CurriculumProgramViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-summary-detail"),
    path("curriculum/programs/", CurriculumProgramViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-program-list"),
    path("curriculum/programs/<int:pk>/", CurriculumProgramViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-program-detail"),
    path("curriculum/courses/", CurriculumCourseViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-course-list"),
    path("curriculum/courses/<int:pk>/", CurriculumCourseViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-course-detail"),
    path("curriculum/units/", CurriculumUnitViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-unit-list"),
    path("curriculum/units/<int:pk>/", CurriculumUnitViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-unit-detail"),
    path("curriculum/course-outcomes/", CurriculumCourseOutcomeViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-co-list"),
    path("curriculum/course-outcomes/<int:pk>/", CurriculumCourseOutcomeViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-co-detail"),
    path("curriculum/program-outcomes/", CurriculumProgramOutcomeViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-po-list"),
    path("curriculum/program-outcomes/<int:pk>/", CurriculumProgramOutcomeViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-po-detail"),
    path("curriculum/co-po-mappings/", CurriculumCOPOMappingViewSet.as_view({"get": "list", "post": "create"}), name="curriculum-copo-list"),
    path("curriculum/co-po-mappings/<int:pk>/", CurriculumCOPOMappingViewSet.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}), name="curriculum-copo-detail"),
    path("curriculum/course-po-summary/", CurriculumCoursePOSummaryView.as_view(), name="curriculum-course-po-summary"),
]
