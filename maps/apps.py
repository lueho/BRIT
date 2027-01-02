import importlib
import re

from django.apps import AppConfig

from brit.navigation import ModuleLink
from utils.object_management.registry import owned, reviewable


class MapsConfig(AppConfig):
    name = "maps"
    review_related_fields = ("catchment",)
    region_boundary_cache_patterns = ("region_geojson:*", "catchment_geojson:*")
    throttled_api_prefixes = (
        "/maps/api/nuts_region/geojson/",
        "/maps/api/region/geojson/",
        "/maps/api/region/version/",
        "/maps/api/catchment/geojson/",
        "/maps/api/catchment/version/",
    )
    throttled_api_patterns = (re.compile(r"/maps/geodatasets/\d+/features\.geojson"),)
    module_link = ModuleLink(
        label="Maps",
        url_name="maps_list",
        icon="fa-globe-europe",
        order=10,
        app_labels=("maps", "population", "nuts_import", "lau_import"),
        image_path="img/maps_cover_card.png",
        image_alt="Maps Module Cover Image",
        description=(
            "Explore maps of sources of bioresources found in the implemented case "
            "studies. You can filter and find out more about the spatial "
            "distribution of potential resources."
        ),
    )
    brit_url_mounts = (
        ("maps/", "maps.urls"),
        ("nuts/", "maps.nuts_import.urls"),
        ("lau/", "maps.lau_import.urls"),
    )
    object_policies = {
        "catchment": reviewable(),
        "catchmentrevision": reviewable(contributor=False),
        "categoricalattribute": reviewable(),
        "geodataset": reviewable(),
        "geodatasetcolumnpolicy": owned("dataset", administrator_managed=True),
        "geodatasetruntimeconfiguration": owned("dataset", administrator_managed=True),
        "georeferencedcatchment": owned("catchment_ptr"),
        "georeferencednutsregion": owned("nutsregion_ptr"),
        "georeferencedregion": owned("region_ptr"),
        "lauregion": reviewable(contributor=False),
        "location": reviewable(),
        "mapconfiguration": reviewable(contributor=False),
        "maplayerconfiguration": reviewable(contributor=False),
        "maplayerstyle": reviewable(contributor=False),
        "nutsregion": reviewable(contributor=False),
        "region": reviewable(),
        "regionattributetextvalue": reviewable(
            parent_path="region", published_attachment="read"
        ),
        "regionattributevalue": reviewable(
            parent_path="region", published_attachment="read"
        ),
        "regionboundary": reviewable(contributor=False),
        "regionproperty": reviewable(),
    }

    def ready(self):
        importlib.import_module("maps.signals")
        from brit.sitemap_registry import register_sitemap_items
        from maps.sitemap import SITEMAP_ITEMS
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Maps",
            url_name="maps-explorer",
        )

        register_sitemap_items(SITEMAP_ITEMS)
