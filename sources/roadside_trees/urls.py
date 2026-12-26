from django.urls import include, path

from sources.roadside_trees.router import router
from sources.roadside_trees.views import (
    HamburgRoadsideTreeCatchmentAutocompleteView,
    HamburgRoadsideTreesListFileExportView,
    PublishedRoadsideTreeMapView,
    RoadsideTreesPublishedMapIframeView,
    RoadsideTreesPublishedMapView,
    roadside_tree_coverage,
)

urlpatterns = [
    path(
        "roadside_trees/map/all/",
        PublishedRoadsideTreeMapView.as_view(),
        name="roadside-tree-map",
    ),
    path(
        "roadside_trees/coverage/",
        roadside_tree_coverage,
        name="roadside-tree-coverage",
    ),
    path(
        "roadside_trees/map/",
        RoadsideTreesPublishedMapView.as_view(),
        name="HamburgRoadsideTrees",
    ),
    path(
        "roadside_trees/map/iframe/",
        RoadsideTreesPublishedMapIframeView.as_view(),
        name="HamburgRoadsideTreesIframe",
    ),
    path(
        "roadside_trees/export/",
        HamburgRoadsideTreesListFileExportView.as_view(),
        name="hamburgroadsidetrees-export",
    ),
    path(
        "roadside_trees/catchment_autocomplete/",
        HamburgRoadsideTreeCatchmentAutocompleteView.as_view(),
        name="hamburgroadsidetrees-catchment-autocomplete",
    ),
    path("api/", include(router.urls)),
]
