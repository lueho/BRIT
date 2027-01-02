from django.apps import AppConfig

from brit.navigation import SiteLink

from .featured import FEATURED_DESTINATIONS


class WasteAtlasConfig(AppConfig):
    """Configuration for the waste atlas submodule."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "sources.waste_collection.waste_atlas"
    region_boundary_cache_patterns = ("waste_atlas_change_overlay:*",)
    throttled_api_prefixes = ("/waste_collection/waste-atlas/api/",)
    site_links = (
        SiteLink(
            "Waste Atlas",
            "waste-atlas-overview",
            "fa-map-marked-alt",
            10,
            ("waste_atlas",),
        ),
        SiteLink("R Analysis", "r-analysis", "fa-chart-line", 30),
    )
    featured_destinations = FEATURED_DESTINATIONS
    brit_url_mounts = (
        ("waste_collection/waste-atlas/", f"{name}.urls"),
        ("waste_collection/api/waste-atlas/", f"{name}.legacy_urls"),
        ("", f"{name}.project_urls"),
    )
    label = "waste_atlas"
    verbose_name = "Waste Atlas"

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items

        register_sitemap_items(
            ("/waste_collection/waste-atlas/map/", "/r-analysis/", "/projects/brit-eu/")
        )

        # Import so the MAP_CONFIGS cache-invalidation receivers connect.
        from . import map_configs  # noqa: F401
