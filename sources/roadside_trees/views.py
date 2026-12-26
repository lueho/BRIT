from django.http import JsonResponse
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_safe
from django.views.generic import TemplateView

from maps.views import CatchmentAutocompleteView, GeoDataSetPublishedFilteredMapView
from sources.roadside_trees.coverage import (
    inventory_coverage,
    inventory_record,
    inventory_revision,
    published_inventories,
)
from sources.roadside_trees.coverage_filters import RoadsideTreeMapFilters
from sources.roadside_trees.filters import HamburgRoadsideTreesFilterSet
from utils.file_export.views import GenericUserCreatedObjectExportView
from utils.views import BreadcrumbContextMixin


@method_decorator(never_cache, name="dispatch")
class PublishedRoadsideTreeMapView(BreadcrumbContextMixin, TemplateView):
    template_name = "roadside_tree_map.html"
    breadcrumb_module_label = "Maps"
    breadcrumb_module_url = reverse_lazy("maps-explorer")
    breadcrumb_page_title = "Roadside trees"

    def get_context_data(self, **kwargs):
        inventories = published_inventories()
        filters = RoadsideTreeMapFilters(inventories, self.request.GET)
        query = {"revision": inventory_revision(inventories)}
        if filters.is_valid():
            query.update(filters.active)
        notices = dict.fromkeys(
            line
            for d in inventories.values()
            for line in d.display_attribution.splitlines()
            if line
        )
        return super().get_context_data(
            **kwargs,
            map_title=self.breadcrumb_page_title,
            explorer_url=self.breadcrumb_module_url,
            inventories=inventories.values(),
            tree_filters=filters,
            notices=notices,
            map_config={
                "coverageUrl": reverse("roadside-tree-coverage", query=query),
                "inventoryRecords": True,
                "inventoryFilters": filters.inventory_filters,
            },
        )


@never_cache
@require_safe
def roadside_tree_coverage(request):
    inventories = published_inventories()
    revision = request.GET.get("revision")
    if revision is not None and revision != inventory_revision(inventories):
        return JsonResponse({"error": "Published inventories changed."}, status=409)
    form = RoadsideTreeMapFilters(inventories, request.GET)
    if not form.is_valid():
        return JsonResponse({"error": "Invalid or unavailable filters."}, status=400)
    inventories, filters = form.select(inventories)
    if "record" in request.GET:
        data = inventory_record(inventories, request.GET["record"], filters)
    elif request.method == "HEAD" and "bbox" not in request.GET:
        # Leaflet already has the overview. Only its publication revision
        # needs checking before it can be drawn again.
        data = {}
    else:
        data = inventory_coverage(inventories, request.GET.get("bbox"), filters)
    response = JsonResponse(data)
    credits = reverse("roadside-tree-map") + "#inventories"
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
