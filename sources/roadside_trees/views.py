import logging

from django.http import HttpResponseRedirect, JsonResponse
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_safe
from django.views.generic import TemplateView

from maps.views import CatchmentAutocompleteView, GeoDataSetPublishedFilteredMapView
from sources.roadside_trees.coverage import (
    CoverageBusy,
    dataset_coverage,
    dataset_record,
    dataset_revision,
    published_datasets,
)
from sources.roadside_trees.coverage_filters import RoadsideTreeMapFilters
from sources.roadside_trees.filters import HamburgRoadsideTreesFilterSet
from utils.file_export.views import GenericUserCreatedObjectExportView
from utils.views import BreadcrumbContextMixin

logger = logging.getLogger(__name__)


def _dataset_query(query):
    """Accept the former filter name in shared map and coverage links."""
    if "inventory" not in query:
        return query
    params = query.copy()
    params.setdefault("dataset", params["inventory"])
    del params["inventory"]
    return params


@method_decorator(never_cache, name="dispatch")
class PublishedRoadsideTreeMapView(BreadcrumbContextMixin, TemplateView):
    template_name = "roadside_tree_map.html"
    breadcrumb_module_label = "Maps"
    breadcrumb_module_url = reverse_lazy("maps-explorer")
    breadcrumb_page_title = "Roadside trees"

    def get(self, request, *args, **kwargs):
        if "inventory" in request.GET:
            url = reverse("roadside-tree-map", query=_dataset_query(request.GET))
            return HttpResponseRedirect(url)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        datasets = published_datasets()
        filters = RoadsideTreeMapFilters(datasets, self.request.GET)
        query = {"revision": dataset_revision(datasets)}
        if filters.is_valid():
            query.update(filters.active)
        notices = dict.fromkeys(
            line
            for d in datasets.values()
            for line in d.display_attribution.splitlines()
            if line
        )
        return super().get_context_data(
            **kwargs,
            map_title=self.breadcrumb_page_title,
            explorer_url=self.breadcrumb_module_url,
            datasets=datasets.values(),
            tree_filters=filters,
            notices=notices,
            map_config={
                "coverageUrl": reverse("roadside-tree-coverage", query=query),
                "multiDataset": True,
                "datasetFilters": filters.dataset_filters,
            },
        )


@never_cache
@require_safe
def roadside_tree_coverage(request):
    datasets = published_datasets()
    revision = request.GET.get("revision")
    if revision is not None and revision != dataset_revision(datasets):
        return JsonResponse({"error": "Published datasets changed."}, status=409)
    form = RoadsideTreeMapFilters(datasets, _dataset_query(request.GET))
    if not form.is_valid():
        return JsonResponse({"error": "Invalid or unavailable filters."}, status=400)
    datasets, filters = form.select(datasets)
    if "record" in request.GET:
        data = dataset_record(datasets, request.GET["record"], filters)
    elif request.method == "HEAD" and "bbox" not in request.GET:
        # Leaflet already has the overview. Only its publication revision
        # needs checking before it can be drawn again.
        data = {}
    else:
        try:
            data = dataset_coverage(datasets, request.GET.get("bbox"), filters)
        except CoverageBusy as exc:
            logger.warning("Roadside tree coverage search refused: %s", exc)
            response = JsonResponse(
                {"error": str(exc)}, status=503, headers={"Retry-After": "10"}
            )
            # Anyone can trigger this. Keep it out of the admin error emails.
            response._has_been_logged = True
            return response
    response = JsonResponse(data)
    credits = reverse("roadside-tree-map") + "#datasets"
    response["Link"] = f'<{request.build_absolute_uri(credits)}>; rel="describedby"'
    return response


class RoadsideTreesPublishedMapView(GeoDataSetPublishedFilteredMapView):
    model_name = "HamburgRoadsideTrees"
    template_name = "hamburg_roadside_trees_map.html"
    filterset_class = HamburgRoadsideTreesFilterSet
    features_layer_api_basename = "api-hamburg-roadside-trees"
    map_title = "Roadside Trees"


@method_decorator(xframe_options_exempt, name="dispatch")
class RoadsideTreesPublishedMapIframeView(GeoDataSetPublishedFilteredMapView):
    model_name = "HamburgRoadsideTrees"
    template_name = "hamburg_roadside_trees_map_iframe.html"
    filterset_class = HamburgRoadsideTreesFilterSet
    features_layer_api_basename = "api-hamburg-roadside-trees"
    map_title = "Roadside Trees"

    def post_process_map_config(self, map_config):
        map_config = super().post_process_map_config(map_config)
        map_config["applyFilterToFeatures"] = True
        return map_config


class HamburgRoadsideTreesListFileExportView(GenericUserCreatedObjectExportView):
    model_label = "roadside_trees.HamburgRoadsideTrees"


class HamburgRoadsideTreeCatchmentAutocompleteView(CatchmentAutocompleteView):
    geodataset_model_name = "HamburgRoadsideTrees"


__all__ = [
    "PublishedRoadsideTreeMapView",
    "roadside_tree_coverage",
    "RoadsideTreesPublishedMapView",
    "RoadsideTreesPublishedMapIframeView",
    "HamburgRoadsideTreesListFileExportView",
    "HamburgRoadsideTreeCatchmentAutocompleteView",
]
