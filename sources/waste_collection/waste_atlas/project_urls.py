from django.urls import path

from .project_views import BritEUResultsView, RAnalysisView, download_r_analysis_client

urlpatterns = [
    path("r-analysis/", RAnalysisView.as_view(), name="r-analysis"),
    path(
        "projects/brit-eu/",
        BritEUResultsView.as_view(),
        name="brit-eu-results",
    ),
    path(
        "r-analysis/BRIT_Datenanalyse.R",
        download_r_analysis_client,
        name="r-analysis-client-download",
    ),
]
