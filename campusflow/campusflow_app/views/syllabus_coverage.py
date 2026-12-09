"""Re-export syllabus coverage & tracker views from the dedicated `syllabus` app."""

from syllabus.views import (  # noqa: F401
    HODOfferingCoverageListView,
    MyOfferingsForCoverageView,
    OfferingCoverageChecklistView,
    SyllabusTrackerTopicsView,
    SyllabusTrackerUpdateView,
)
