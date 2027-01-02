from pathlib import Path

from django.http import FileResponse
from django.views.generic import TemplateView

from utils.views import BreadcrumbContextMixin

from .featured import (
    BRIT_EU_ECN_FACTSHEETS,
    BRIT_EU_MAP_LINKS,
    ECN_BRIT_EU_URL,
    ECN_FACTSHEETS_URL,
    FEATURED_DESTINATIONS,
)


class BritEUResultsView(BreadcrumbContextMixin, TemplateView):
    template_name = "brit_eu_results.html"
    breadcrumb_page_title = "BRIT-EU results"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["brit_eu_map_links"] = BRIT_EU_MAP_LINKS
        context["brit_eu_ecn_factsheets"] = BRIT_EU_ECN_FACTSHEETS
        context["ecn_brit_eu_url"] = ECN_BRIT_EU_URL
        context["ecn_factsheets_url"] = ECN_FACTSHEETS_URL
        context["brit_eu_feature"] = next(
            feature for feature in FEATURED_DESTINATIONS if feature["slug"] == "brit-eu"
        )
        return context


class RAnalysisView(BreadcrumbContextMixin, TemplateView):
    template_name = "r_analysis.html"
    breadcrumb_page_title = "R Analysis"


def download_r_analysis_client(request):
    client = Path(__file__).resolve().parent / "static/rscripts/BRIT_Datenanalyse.R"
    return FileResponse(
        client.open("rb"),
        as_attachment=True,
        filename="BRIT_Datenanalyse.R",
        content_type="text/plain; charset=utf-8",
    )
